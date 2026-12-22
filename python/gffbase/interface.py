# ---------------------------------------------------------------------------
# Author: Kuan-Hao Chao <kuanhao.chao@gmail.com>
# Copyright 2026 Kuan-Hao Chao
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ---------------------------------------------------------------------------
"""``FeatureDB`` — drop-in successor to ``gffutils.FeatureDB``.

Wraps a DuckDB connection produced by ``gffbase.ingest.from_file`` (or opened
from an on-disk ``.duckdb`` file) and exposes the legacy public surface.

Two routing decisions are made dynamically:

* ``region()`` dispatches to an R-tree-backed query when ``meta.rtree_built``
  is true, and otherwise filters a scan of ``features`` (the "B-tree path" of
  the tests, though no index serves it). Both return the same features.
* ``children()`` / ``parents()`` read from the materialized closure table
  when the requested ``level`` lies within ``meta.max_depth``, and fall back
  to a dynamic recursive CTE when a deeper traversal is requested.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import warnings
from collections.abc import Iterable, Iterator, Sequence
from typing import Any, NamedTuple, Union

import duckdb

from gffbase._dbutil import (
    CATALOG_SCOPE,
    apply_settings,
    connect,
    default_threads,
    fetch_one,
    refuse_foreign,
    refuse_sqlite,
    register,
    scalar,
    scalar_or,
    to_arrow,
    to_pandas,
    to_polars,
    transaction_id,
)
from gffbase.exceptions import (
    ClosedDatabaseError,
    FeatureNotFoundError,
    ReadOnlyError,
    SchemaVersionError,
)
from gffbase.feature import _DB_ROW_FIELDS, Feature, db_row_projection, feature_from_row
from gffbase.modes import (
    DERIVED_SOURCE,
    MODE_COMPAT,
    ON_ERROR_RAISE,
    VALIDATION_GFFUTILS,
    VALIDATION_NCBI,
)
from gffbase.schema import SCHEMA_VERSION, WRITE_INDEXES, keeps_spaces

_log = logging.getLogger("gffbase.interface")

# Selection clause for FeatureDB -> Feature reconstruction. Derived from
# `feature._DB_ROW_FIELDS` rather than restated, so the projection and the
# positional unpacking in `feature_from_row` cannot drift apart.
#: What the query APIs accept as a genomic window: `"seqid:start-end"`, a
#: `(seqid, start, end)` tuple, or a `Feature` whose own coordinates are used.
RegionLike = Union[str, tuple, "Feature"]

#: A feature, or the id of one.
FeatureLike = Union[str, "Feature"]

_SELECT_FEATURE = db_row_projection()

#: From this many anchor ids up, `children_batched` and `parents_batched` read
#: them from a staged Arrow table, as a hash semi-join, rather than from an
#: `IN (?, ?, ...)` list, which DuckDB tests against every row it scans. Where
#: the two cross depends on the DuckDB line. DuckDB 1.x turns a long list into
#: a join of its own and filters the `features` scan with it, which a staged
#: table does not get, so staging pays only from about 5,000 ids there; under
#: DuckDB 2 it pays from about 500. Measured on MANE and GENCODE at gffbase's
#: default 8 threads, through both relation paths and both directions: from
#: these sizes up, no batch was more than 7% slower, and at 20,000 ids the
#: closure path was 2-4x faster on GENCODE under 2.0.1 (1.2-2.3x under 1.5.5).
_STAGED_ANCHORS_MIN = 500 if int(duckdb.__version__.split(".")[0]) >= 2 else 5000


class _Anchors(NamedTuple):
    """A batch's anchor ids as SQL: the operand of an `IN`, bound with
    `params`."""

    sql: str
    params: list


def _with_coordinates(features):
    """Drop features that have no coordinates.

    A GFF row may legally carry `.` in columns 4 and 5, so `start`/`end` are
    nullable. Every caller of this helper performs a *coordinate-space*
    operation -- sorting by position, computing a gap, merging overlaps -- and
    a feature outside coordinate space is simply not in the input domain of
    those operations. Filtering here keeps the whole database usable when a
    single row lacks coordinates; the alternative, raising, would make
    `merge_all()` unusable on any file containing one (WormBase emits them).

    Without this, each of these paths raised
    `TypeError: '<' not supported between instances of 'int' and 'NoneType'`
    from deep inside a sort key.
    """
    return [f for f in features if f.start is not None and f.end is not None]


def _uncovered(blocks, covered):
    """The parts of `blocks` that no interval in `covered` overlaps.

    Both are 1-based closed `(start, end)` intervals. The result is in block
    order, so with blocks sorted by start it is too.
    """
    covered = sorted(covered)
    out = []
    for start, end in blocks:
        pos = start
        for c_start, c_end in covered:
            if c_start > end:
                break
            if c_end < pos:
                continue
            if c_start > pos:
                out.append((pos, c_start - 1))
            pos = max(pos, c_end + 1)
        if pos <= end:
            out.append((pos, end))
    return out


#: Sort keys `order_by` accepts, mapped to the SQL that implements each.
#:
#: This is a WHITELIST, and it restores the documented contract rather than
#: narrowing it: gffutils specifies that "the string or tuple items must be in:
#: 'seqid', 'source', 'featuretype', 'start', 'end', 'score', 'strand',
#: 'frame', 'attributes', 'extra'". gffbase used to fall through to
#: interpolating anything else straight into the SQL "for power users", which
#: on DuckDB is a live injection: DuckDB executes trailing statements, so
#: `order_by="start ASC; DROP TABLE attributes; SELECT ..."` dropped the table
#: and still returned rows. gffutils has the same interpolation and is saved
#: only by SQLite refusing more than one statement per execute.
#:
#: `{q}` is the table qualifier, empty for an unjoined query.
_ORDER_BY_COLUMNS = {
    # Not in the oracle's documented list, but a real column that callers do
    # sort by, and safe: an omission there rather than a rule.
    "id": "{q}id",
    "seqid": "{q}seqid",
    "source": "{q}source",
    "featuretype": "{q}featuretype",
    "start": "{q}start",
    "end": '{q}"end"',
    # TRY_CAST, not a bare column: `score` is VARCHAR because GFF3 allows `.`
    # and the oracle stores column 6 as text. Comparing it as text ranked
    # `10 < 100 < 1e3 < 2.5 < 9`, so "the highest-scoring features" came back
    # wrong with nothing raised. TRY_CAST yields NULL for `.` and for any
    # non-numeric value, and DuckDB's NULLS LAST default then puts unscored
    # features at the end, which is what a caller asking to sort by score
    # means. gffutils has the same defect; this is a deliberate divergence.
    "score": "TRY_CAST({q}score AS DOUBLE)",
    "strand": "{q}strand",
    "frame": "{q}frame",
    # The oracle's names for the two blob columns.
    "attributes": "{q}attributes_blob",
    "extra": "{q}extra_blob",
    # gffbase extensions: `file_order` is the default sort, and `length` sorts
    # by span rather than by position.
    "file_order": "{q}file_order",
    "length": '({q}"end" - {q}start)',
}


def _order_clause(order_by, reverse: bool, qualifier: str = "") -> str:
    """Build an ORDER BY clause from a whitelisted sort key, or several.

    Accepts a single name, a tuple or list of names, or a comma-separated
    string. All three were nominally supported and only the first worked: a
    tuple was interpolated as a Python repr, which DuckDB parses as a constant
    struct and so silently sorted by nothing, and a list raised
    `TypeError: unhashable type: 'list'` from a set membership test.

    `reverse` applies to EVERY key. gffutils appends the direction once, which
    in SQL reverses only the last key -- almost certainly not what a caller
    asking for descending order means. Since multi-key sorting did not work at
    all here before, there is no behaviour to preserve, and reproducing that in
    new code would be copying a defect.
    """
    q = f"{qualifier}." if qualifier else ""
    if order_by is None:
        names = ["file_order"]
    elif isinstance(order_by, str):
        names = [part.strip() for part in order_by.split(",") if part.strip()]
    elif isinstance(order_by, tuple | list):
        names = [str(part).strip() for part in order_by]
    else:
        raise TypeError(
            f"order_by must be a string, tuple or list of column names; got {type(order_by)!r}"
        )
    if not names:
        names = ["file_order"]

    direction = "DESC" if reverse else "ASC"
    parts = []
    for name in names:
        try:
            template = _ORDER_BY_COLUMNS[name]
        except KeyError:
            raise ValueError(
                f"cannot order by {name!r}; order_by accepts {', '.join(sorted(_ORDER_BY_COLUMNS))}"
            ) from None
        parts.append(f"{template.format(q=q)} {direction}")
    # Append `id` unless the caller already sorted by it. None of the columns
    # above is unique -- features share a start, a featuretype, a score, and
    # even `file_order` repeats, because GTF synthesis stamps a synthesized
    # parent with MIN(file_order) of its children. DuckDB sorts in parallel and
    # does not preserve ties, so without a unique final key the same query over
    # the same data returns a different order run to run.
    #
    # ASC always, independent of `reverse`: the tiebreak exists to be stable,
    # not to be meaningful, and flipping it with the user's key would make
    # `reverse=True` something other than the exact reverse of the forward
    # order for tied rows.
    #
    # `region_batched` already did this and explains why at its own ORDER BY.
    #
    # `file_order` comes first, because a tiebreak has to be stable AND it may
    # as well agree with the oracle. gffutils orders tied rows by rowid, which
    # is the order they appeared in the file; breaking ties by `id` instead put
    # `FBgn0031208:3` ahead of `exon_2` at the same start, purely because `F`
    # sorts before `e`. Same six exons, same coordinates, different sequence --
    # the kind of difference that only shows up once someone's output does.
    # `id` still follows, because `file_order` is not unique: GTF synthesis
    # stamps a synthesized parent with MIN(file_order) of its children.
    if "id" not in names:
        if "file_order" not in names:
            parts.append(f"{q}file_order ASC")
        parts.append(f"{q}id ASC")
    return ", ".join(parts)


#: Sentinel for "this feature merged with nothing".
#:
#: Empty tuple rather than `None` or `[]` so that `if merged.children:` is the
#: discriminator, exactly as upstream. `merge()` used to set `children`
#: unconditionally, which made that test useless -- every feature looked
#: merged, so `merge_all` could not tell a real merge from a pass-through.
no_children: tuple = ()


def assign_child(parent, child):
    """Default `child_func` for `add_relation`: point the child at the parent.

    Returns the child, because `add_relation` writes back what the callback
    returns rather than relying on mutation.
    """
    child.attributes["Parent"] = parent["ID"]
    return child


def _finalize_merge(feature, feature_children):
    """Stamp a merged feature with its provenance, or mark it a pass-through.

    A genuine merge takes the comma-joined set of its components' sources, so
    the result says where it came from. A run of one is not a merge and gets
    `no_children`.
    """
    if len(feature_children) > 1:
        feature.source = ",".join(sorted({child.source for child in feature_children}))
        feature.children = list(feature_children)
    else:
        feature.children = no_children
    return feature


def _require_feature_id(obj) -> str:
    """Coerce a `Feature`-or-id argument to a primary-key string.

    A `Feature` built by hand (rather than loaded from a database) has
    `id is None`. Passing one to a query used to reach SQL as a NULL bind and
    silently match nothing; this reports the mistake instead.
    """
    fid = obj.id if isinstance(obj, Feature) else obj
    if fid is None:
        raise ValueError(
            "feature has no database id -- pass an id string, or a Feature "
            "obtained from this database"
        )
    if not isinstance(fid, str):
        raise TypeError(f"expected a feature id string or Feature; got {type(obj)!r}")
    return fid


_SQLITE_ONLY_WARNED: set[str] = set()


def _warn_if_sqlite_only(text_factory, default_encoding) -> None:
    """Say, once per process, that a sqlite3-only option has no effect.

    gffutils hands `text_factory` to sqlite3 and uses `default_encoding` to
    decode byte strings out of it. DuckDB stores and returns UTF-8 `str`, so
    neither has anything to act on; accepting a non-default value silently
    would let a caller believe it had.
    """
    for name, value, default in (
        ("text_factory", text_factory, str),
        ("default_encoding", default_encoding, "utf-8"),
    ):
        is_default = (
            value is default
            if name == "text_factory"
            else str(value).lower().replace("_", "-") in ("utf-8", "utf8")
        )
        if value is None or is_default or name in _SQLITE_ONLY_WARNED:
            continue
        _SQLITE_ONLY_WARNED.add(name)
        warnings.warn(
            f"{name}={value!r} has no effect in gffbase: it configures gffutils' "
            "sqlite3 connection, and DuckDB always stores and returns UTF-8 str.",
            UserWarning,
            stacklevel=3,
        )


#: Where `file_order` and `featuretype` sit in a feature row.
_FILE_ORDER = _DB_ROW_FIELDS.index("file_order")
_FEATURETYPE = _DB_ROW_FIELDS.index("featuretype")


class _Chunk:
    """The ids a live feature stream holds in memory.

    The next relation call is likely to be about one of them -- the canonical
    loop is `for gene in db.features_of_type("gene"): db.children(gene)` --
    so a call on one is answered, with its neighbours', by one query.
    """

    __slots__ = ("ids", "orders", "pos", "windows")

    def __init__(self, ids: list[str], orders: list):
        self.ids = ids
        #: Each id's `file_order`.
        self.orders = orders
        self.pos = {fid: n for n, fid in enumerate(ids)}
        self.windows: dict = {}

    def span(self, start: int, stop: int) -> tuple[int, int] | None:
        """The file_order span from `ids[start]` up to, not including, the
        id after `ids[stop - 1]` -- where a GFF puts the descendants of that
        run of features -- or None when the run is not in file order.

        At the end of the chunk there is no next id; the last one is given
        half again the average spacing of the others. A guess is safe here:
        whatever the span misses is looked up by id.
        """
        orders = self.orders
        run = orders[start : stop + 1]
        if any(o is None for o in run) or any(a >= b for a, b in zip(run, run[1:], strict=False)):
            return None
        if stop < len(orders):
            return run[0], run[-1] - 1
        if len(run) < 2:
            return None
        spacing = (run[-1] - run[0]) / (len(run) - 1)
        return run[0], run[-1] + int(spacing * 1.5)


class _Window:
    """Prefetched answers for a run of a chunk's ids, for one call shape.

    `child` holds every feature the window answered with, in order, as a
    chunk of its own: the loop nested inside this one asks about them, and
    its window can then run on past a single anchor's answer.
    """

    __slots__ = ("epoch", "size", "rows", "hits", "child")

    def __init__(self, epoch: int, size: int, rows: dict, child: _Chunk | None):
        self.epoch, self.size, self.rows, self.hits = epoch, size, rows, 0
        self.child = child


def _mutates(method):
    """Mark a method that writes: prefetched answers made before it are
    stale, and none is made while it runs."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        self._epoch += 1
        self._writing += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            self._writing -= 1
            self._epoch += 1

    return wrapper


class FeatureDB:
    """Drop-in successor to ``gffutils.FeatureDB``."""

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(
        self,
        dbfn,
        default_encoding: str = "utf-8",
        keep_order: bool = False,
        pragmas: dict | None = None,
        sort_attribute_values: bool = False,
        text_factory=str,
        upgrade: str = "auto",
        read_only: bool = False,
        _own_conn: bool | None = None,
    ):
        # These four come FIRST, before anything that can raise. `__del__`
        # runs on a half-constructed object too, and reading an attribute that
        # was never assigned would raise a second exception during garbage
        # collection, masking the first.
        self._closed = False
        self._owns_conn = False
        self._seg_cursor: duckdb.DuckDBPyConnection | None = None
        self._stream_cursors: set[duckdb.DuckDBPyConnection] = set()
        self._idle_cursors: list[duckdb.DuckDBPyConnection] = []
        self._read_only = bool(read_only)
        # Automatic prefetch: id -> the live chunk holding it; a write counter.
        self._live: dict[str, _Chunk] = {}
        self._window_size: dict[tuple, int] = {}
        self._epoch = 0
        self._writing = 0
        # The caller's open transaction a write went into, until it ends.
        self._caller_txid: int | None = None

        if upgrade not in ("auto", "never", "error"):
            raise ValueError(f"upgrade must be 'auto', 'never' or 'error'; got {upgrade!r}")
        # A read-only handle cannot migrate: the upgrade is DDL. Coerce rather
        # than relying on DuckDB to refuse the write -- `_try_migrate` catches
        # `duckdb.Error` and falls through to v1 compatibility mode, so the
        # attempt would only produce a confusing log line on the way to the
        # same place. `upgrade="error"` is left alone: the caller asked to be
        # told about a v1 database, and they still are.
        if self._read_only and upgrade == "auto":
            upgrade = "never"
        self._upgrade = upgrade
        self.default_encoding = default_encoding
        _warn_if_sqlite_only(text_factory, default_encoding)
        #: Specification violations tolerated while building this database.
        #: Populated under `mode="compat"`; empty for a reopened database,
        #: which has no record of how it was built.
        self.warnings: list[dict] = []
        self.keep_order = keep_order
        self.sort_attribute_values = sort_attribute_values
        self.text_factory = text_factory
        self._analyzed_flag = False

        # Resolve dbfn → connection.
        #
        # Ownership decides what `close()` is allowed to close. gffbase must
        # never close a connection the caller opened and still holds a
        # reference to -- but it MUST close one it opened itself, or
        # `with create_db(...) as db:` would leak the handle it was written to
        # release. `_own_conn` lets `create_db` transfer ownership explicitly
        # rather than making the rule depend on which branch ran.
        threads: int | None = None
        if isinstance(dbfn, duckdb.DuckDBPyConnection):
            self.conn = dbfn
            self.dbfn = ":existing-connection:"
            self._owns_conn = bool(_own_conn)
        elif (
            isinstance(dbfn, tuple)
            and len(dbfn) == 2
            and isinstance(dbfn[0], duckdb.DuckDBPyConnection)
        ):
            # (con, IngestStats) — used internally by `create_db`.
            self.conn = dbfn[0]
            self.dbfn = ":existing-connection:"
            self.warnings = list(getattr(dbfn[1], "warnings", []) or [])
            self._owns_conn = True if _own_conn is None else bool(_own_conn)
        elif isinstance(dbfn, str | os.PathLike):
            # `os.PathLike`, not just `str`: the error below says "dbfn must be
            # a path" and this branch used to reject an actual `pathlib.Path`,
            # which is what a caller reaches for first. `create_db` already
            # accepted one, so the two entry points disagreed about their own
            # documented type.
            self.dbfn = os.fspath(dbfn)
            # Reject an embedded NUL before ANY filesystem call. DuckDB is C++
            # and takes the string as a C string, so it stops at the NUL:
            # `FeatureDB("a\0b.duckdb")` created a file called `a` -- a
            # different path than the one asked for. The stray-file cleanup
            # below then called `os.unlink` with the original path, which
            # raises `ValueError` rather than `OSError`, so it escaped the
            # `except` and left the truncated file behind under a confusing
            # error. Anything building a path from untrusted input could write
            # to a location the caller never named.
            if "\x00" in self.dbfn:
                raise ValueError(
                    f"database path contains an embedded NUL byte: {self.dbfn!r}. "
                    "Paths are passed to DuckDB as C strings, which would "
                    "silently truncate at the NUL and open a different file."
                )
            # Whether the file was there BEFORE we connected. DuckDB creates a
            # database on connect, so after the call it always exists and the
            # question can no longer be asked -- which is how a typo'd filename
            # used to end up as an empty database plus a confusing
            # `CatalogException` from the first query against it.
            existed = os.path.exists(self.dbfn)
            if self._read_only and not existed:
                raise FileNotFoundError(
                    f"no such database: {self.dbfn}. read_only=True cannot create one; "
                    "build it with create_db() first."
                )
            # A connection this handle opened gets gffbase's thread default,
            # as an ingest's does; one the caller passed in keeps theirs.
            threads = default_threads()
            self.conn = connect(self.dbfn, read_only=self._read_only)
            self._owns_conn = True if _own_conn is None else bool(_own_conn)
            if not existed:
                # Undo the file DuckDB just made, so a mistyped path does not
                # litter the working directory with empty databases.
                self.conn.close()
                self._closed = True
                for path in (self.dbfn, self.dbfn + ".wal"):
                    try:
                        os.unlink(path)
                    except (OSError, ValueError):
                        # ValueError too: a path Python refuses to even look at
                        # must not turn best-effort cleanup into the exception
                        # the caller sees instead of the real diagnosis.
                        pass
                raise FileNotFoundError(
                    f"no such database: {self.dbfn}. To create one, use "
                    f"create_db(source, {self.dbfn!r}); FeatureDB() only opens "
                    "databases that already exist."
                )
        else:
            raise TypeError(
                f"dbfn must be a path, DuckDB connection, or (con, stats) tuple; got {type(dbfn)!r}"
            )

        try:
            self._load(pragmas, threads)
        except BaseException:
            # The traceback keeps this half-made handle alive for as long as
            # anything holds the exception, a notebook showing it included.
            # Left open, its connection would keep the file locked against
            # the very fix the message asks for.
            self.close()
            raise

    def _load(self, pragmas: dict | None, threads: int | None) -> None:
        """Check the database `conn` is on, and read what the handle needs."""
        refuse_sqlite(self.conn, self.dbfn)
        if threads is not None:
            self.conn.execute(f"PRAGMA threads = {threads}")
        if pragmas:
            self.set_pragmas(pragmas)

        # Recover provenance from `meta`.
        meta = self._read_meta()
        self._apply_schema_version(meta)
        self.dialect = self._parse_dialect(meta.get("dialect"))
        self.fmt = meta.get("fmt", "gff3")
        # How this database was built. Absent from anything written before the
        # key existed, and absent from a v1 database; both were compat, which
        # is what the default says.
        self.mode = meta.get("mode", MODE_COMPAT)
        self.validation = meta.get("validation", VALIDATION_GFFUTILS)
        self.on_error = meta.get("on_error", ON_ERROR_RAISE)
        self._keep_spaces = keeps_spaces(meta)
        self._rtree_built = meta.get("rtree_built", "false").lower() == "true"
        self._max_depth = int(meta.get("max_depth", "8"))
        # Defensive: confirm the R-tree index actually exists in this DB.
        if self._rtree_built:
            self._rtree_built = self._has_rtree_index()
        # If the R-tree was built at ingest time, the spatial extension's
        # functions (ST_Intersects, ST_MakeEnvelope, …) must be loaded into
        # the current connection — they are NOT auto-loaded by DuckDB just
        # because the index exists. If the load fails (offline HPC node, etc),
        # fall back to the scan path, which returns the same features.
        if self._rtree_built:
            try:
                self.conn.execute("LOAD spatial")
            except duckdb.Error:
                try:
                    self.conn.execute("INSTALL spatial")
                    self.conn.execute("LOAD spatial")
                except duckdb.Error:
                    self._rtree_built = False

        # Closure-cache vs dynamic-CTE dispatcher. Read the corpus's
        # true hierarchy depth once at open; fall back to a live MAX(depth)
        # query if older DBs don't carry the meta row.
        cmd_meta = meta.get("closure_max_depth")
        if cmd_meta is not None:
            self._closure_max_depth = int(cmd_meta)
        else:
            try:
                self._closure_max_depth = int(
                    scalar_or(self.conn, "SELECT MAX(depth) FROM closure", 0)
                )
            except duckdb.Error:
                self._closure_max_depth = 0

        # Load the seqid → y-band map so `_region_sql_rtree` can
        # produce a tightly-bounded ST_MakeEnvelope at query time. Empty when
        # no R-tree was built (we fall back to the B-tree path anyway).
        self._seqid_y_map: dict = {}
        if self._rtree_built:
            try:
                rows = self.conn.execute("SELECT seqid, seqid_y FROM seqid_map").fetchall()
                self._seqid_y_map = {s: int(y) for s, y in rows}
            except duckdb.Error:
                # Older DBs without the map — fall back to B-tree to be safe.
                self._rtree_built = False

        # Directives
        self.directives = [
            row[0]
            for row in self.conn.execute("SELECT directive FROM directives ORDER BY seq").fetchall()
        ]

    @staticmethod
    def _parse_dialect(raw):
        if not raw:
            return {"fmt": "gff3"}
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return {"fmt": "gff3"}

    def _read_meta(self) -> dict:
        try:
            rows = self.conn.execute("SELECT key, value FROM meta").fetchall()
            return {k: v for k, v in rows}
        except duckdb.Error:
            return {}

    def _apply_schema_version(self, meta: dict) -> None:
        """Classify the database's schema version and configure for it.

        The version was written from the first release and never read, so until
        now a mismatch surfaced as whatever the first query happened to hit --
        a missing-column error, or a plausible wrong answer from a query that
        did not touch the new columns. This is the gate.

        * ``"2"`` -- current. Proceed.
        * missing / ``"1"`` -- degrade to *v1 shim mode*. Every v2 addition is
          additive, so a v1 database answers every v1 query correctly; the only
          thing it cannot do is represent a multipart feature. Setting
          ``_n_multipart = 0`` makes each query builder take exactly the branch
          that emits v1 SQL, so the shim costs nothing and needs no special
          cases downstream. `gffbase.migrate` (Stage D) upgrades in place.
        * anything else -- ``SchemaVersionError``. A newer database may have
          moved data this build would silently misread, and an unparseable
          version cannot be reasoned about at all.
        """
        raw = meta.get("schema_version")
        self._v1_shim = False

        if raw is None:
            # The caller's own connection may be a database they are building.
            refuse_foreign(self.conn, self.dbfn, finished=self.dbfn != ":existing-connection:")

        if raw is None or raw == "1":
            # `None` covers both a genuine v1 database and one built before the
            # version was recorded at all; neither has the v2 tables.
            if self._upgrade == "error":
                raise SchemaVersionError(
                    f"{self.dbfn} uses schema v1 and upgrade='error' was requested. "
                    "Pass upgrade='auto' to migrate it in place, or 'never' to open "
                    "it read-compatible."
                )
            if self._upgrade == "auto" and self._try_migrate():
                self._schema_version = int(SCHEMA_VERSION)
                self._n_multipart = self._read_n_multipart(self._read_meta())
                return
            self._v1_shim = True
            self._schema_version = 1
            self._n_multipart = 0
            _log.info(
                "database %s uses schema v1; opening in compatibility mode. "
                "Run gffbase.migrate.migrate_v1_to_v2() to upgrade in place.",
                self.dbfn,
            )
            return

        if raw != SCHEMA_VERSION:
            raise SchemaVersionError(
                f"{self.dbfn} has schema_version {raw!r}, but this gffbase "
                f"reads version {SCHEMA_VERSION!r}. A database written by a "
                "newer gffbase cannot be read safely; upgrade gffbase."
            )

        self._schema_version = int(SCHEMA_VERSION)
        self._n_multipart = self._read_n_multipart(meta)

    def _try_migrate(self) -> bool:
        """Upgrade a v1 database in place. False if the connection cannot.

        The migration is purely additive and changes no query result, which is
        what makes doing it automatically at open acceptable. A read-only
        connection -- or any other reason DDL is refused -- is not an error
        here: the shim reads a v1 database perfectly well, so degrading is
        strictly better than refusing to open.
        """
        from gffbase.migrate import migrate_v1_to_v2

        try:
            result = migrate_v1_to_v2(self.dbfn, con=self.conn)
        except duckdb.Error as exc:
            _log.info(
                "could not upgrade %s in place (%s); opening in v1 compatibility mode",
                self.dbfn,
                exc,
            )
            return False
        return bool(result)

    def _read_n_multipart(self, meta: dict) -> int:
        """How many features span more than one input line.

        Gates the segment-overlap conjunct in every query builder, so it is
        read once at open rather than per query. Falls back to counting when
        the meta row is absent -- a database built by an early v2 build, or one
        a caller mutated directly -- because guessing zero there would silently
        drop segments from `region()`.
        """
        recorded = meta.get("n_multipart")
        if recorded is not None:
            try:
                return int(recorded)
            except ValueError:
                pass
        try:
            return int(scalar(self.conn, "SELECT COUNT(*) FROM features WHERE n_segments > 1"))
        except duckdb.Error:
            return 0

    def _has_rtree_index(self) -> bool:
        try:
            rows = self.conn.execute(
                "SELECT index_name FROM duckdb_indexes() "
                "WHERE table_name = 'features' AND index_name = 'features_rtree' "
                f"AND {CATALOG_SCOPE}"
            ).fetchall()
            return bool(rows)
        except duckdb.Error:
            return False

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    def schema(self) -> str:
        """The database schema as SQL text.

        A METHOD, not a property: gffutils documents `db.schema()` and callers
        write it that way. Exposing it as a property meant the documented call
        raised `TypeError: 'str' object is not callable`.
        """
        self._require_open("schema")
        rows = self.conn.execute("""
            SELECT sql FROM duckdb_tables() WHERE database_name = current_database()
            UNION ALL
            SELECT sql FROM duckdb_views()  WHERE database_name = current_database()
        """).fetchall()
        return "\n".join(r[0] for r in rows if r[0])

    @property
    def _analyzed(self) -> bool:
        return self._analyzed_flag

    @property
    def read_only(self) -> bool:
        """True if this handle refuses writes."""
        return self._read_only

    @property
    def closed(self) -> bool:
        """True once `close()` has run."""
        return self._closed

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    #
    # DuckDB takes an EXCLUSIVE lock on the database file for the life of a
    # writable connection, and gffbase had no way to release it: no `close`,
    # no `__enter__`/`__exit__`, no `__del__`. So the file could not be
    # replaced while a handle existed (fatal on Windows), and a pool of worker
    # processes could not read one annotation database at all -- which is the
    # shape of every PyTorch `DataLoader` job this library is built for.

    def _require_open(self, op: str) -> None:
        if self._closed:
            raise ClosedDatabaseError(
                f"{op}() on a closed FeatureDB: the connection was released by close(). "
                "Open a new FeatureDB, or use `with FeatureDB(path) as db:` to scope it."
            )
        if self._caller_txid is not None:
            self._settle()

    def _require_writable(self, op: str) -> None:
        self._require_open(op)
        if self._read_only:
            raise ReadOnlyError(
                f"{op}() writes, but this FeatureDB was opened with read_only=True. "
                "Reopen it without read_only to modify the database."
            )
        txid = transaction_id(self.conn)
        if txid is not None:
            self._caller_txid = txid

    def _require_v2(self, op: str) -> None:
        """Refuse a write a v1 database opened as it is cannot take.

        Such a file lacks the tables and columns v2 writes keep in step
        (`segments`, `id_conflicts`, `raw_id`, ...), so the write would fail
        part-way or leave two schemas mixed in one file.
        """
        if self._v1_shim:
            raise SchemaVersionError(
                f"{op}() needs a schema v2 database and {self.dbfn} is v1. Upgrade it "
                "with gffbase.migrate.migrate_v1_to_v2(), or reopen with upgrade='auto'."
            )

    @contextlib.contextmanager
    def _write_transaction(self) -> Iterator[None]:
        """Make a write all or nothing.

        A write is several statements, and one failing part-way -- a full
        disk, an interrupt during the closure rebuild -- must not leave half
        of it behind: features gone but their edges kept, or the closure
        emptied and never rebuilt. Inside a transaction the caller opened the
        write joins it, and the caller's commit or rollback decides (see
        `_settle`). Call after `_require_writable`, which notes that
        transaction.
        """
        if self._caller_txid is not None:
            yield
            return
        saved = (self._closure_max_depth, self._n_multipart, dict(self._seqid_y_map))
        self.conn.execute("BEGIN TRANSACTION")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            # Suppressed: DuckDB rolls back a COMMIT that fails (a full disk)
            # itself, and refuses everything on a connection it has
            # invalidated. The error to report is the one that caused it.
            with contextlib.suppress(duckdb.Error):
                self.conn.execute("ROLLBACK")
            # Refreshed from rows that no longer exist.
            self._closure_max_depth, self._n_multipart, self._seqid_y_map = saved
            raise

    def _settle(self) -> None:
        """Re-read the state a write refreshed, once the caller's transaction
        it went into has ended.

        A write refreshes what this handle keeps to route queries -- the
        deepest closure level, the multipart count, the seqid bands -- from
        the rows it leaves. Inside a transaction the caller opened, those rows
        last only if the caller commits, and nothing tells gffbase which way
        it went. So when `txid_current()` has moved on, the state is read
        again from `meta`, which a rollback restores with everything else,
        and answers prefetched inside the transaction are dropped. Left as it
        was, a rolled-back delete of the last multipart feature read the
        restored one as a single segment, and a rolled-back delete that made
        the hierarchy shallower cut `children(level=None)` short.
        """
        try:
            txid = scalar_or(self.conn, "SELECT txid_current()", None)
        except duckdb.Error:
            # A transaction a failed statement aborted refuses everything but
            # ROLLBACK, which this check must not stand in the way of. The
            # next call asks again.
            return
        if txid == self._caller_txid:
            return
        self._caller_txid = None
        self._epoch += 1
        meta = self._read_meta()
        depth = meta.get("closure_max_depth")
        if depth is None:
            depth = scalar_or(self.conn, "SELECT MAX(depth) FROM closure", 0)
        self._closure_max_depth = int(depth)
        if not self._v1_shim:
            self._n_multipart = self._read_n_multipart(meta)
        if self._rtree_built:
            rows = self.conn.execute("SELECT seqid, seqid_y FROM seqid_map").fetchall()
            self._seqid_y_map = {s: int(y) for s, y in rows}

    def _ensure_write_indexes(self) -> None:
        """Build the indexes only writes use (see `schema.WRITE_INDEXES`).

        Asked on every write that deletes or rewrites attribute rows by
        feature id rather than remembered, so a caller's rolled-back
        transaction cannot leave a handle believing an index exists.
        """
        self.conn.execute(WRITE_INDEXES)

    def close(self) -> None:
        """Release the DuckDB connection. Idempotent.

        The lazily-created segment cursor and the cursor behind every
        suspended feature iterator are closed whether or not the connection is
        owned -- gffbase created them via `conn.cursor()`, so gffbase closes
        them. Resuming such an iterator afterwards raises
        `ClosedDatabaseError`. The connection itself is closed only when this
        handle opened it: a caller who passed their own connection in still
        holds it afterwards.
        """
        if self._closed:
            return
        self._closed = True
        for cur in [*self._stream_cursors, *self._idle_cursors]:
            try:
                cur.close()
            except duckdb.Error:  # pragma: no cover - already dead
                pass
        self._stream_cursors.clear()
        self._idle_cursors.clear()
        if self._seg_cursor is not None:
            try:
                self._seg_cursor.close()
            except duckdb.Error:  # pragma: no cover - already dead
                pass
            self._seg_cursor = None
        if self._owns_conn:
            try:
                self.conn.close()
            except duckdb.Error:  # pragma: no cover - already dead
                pass

    def __enter__(self) -> FeatureDB:
        self._require_open("__enter__")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        # Returns None, so an exception raised inside the block propagates.
        self.close()

    def __del__(self) -> None:
        # `getattr` with a True default: on a FeatureDB whose `__init__`
        # raised before `_closed` was set, this must be a no-op rather than a
        # second exception during collection.
        try:
            if not getattr(self, "_closed", True):
                self.close()
        except Exception:  # pragma: no cover - interpreter teardown
            pass

    # ------------------------------------------------------------------
    # Dunders
    # ------------------------------------------------------------------

    def validate(self, level: str = "fast", **kwargs):
        """Check this database's structural invariants.

        See :func:`gffbase.validate.validate_db`. Run automatically at the end
        of a strict-mode ingest; worth running by hand after `update()`,
        `delete()` or `coalesce_multipart()`, which are the operations that can
        leave the two halves of a discontinuous feature disagreeing.
        """
        from gffbase.validate import validate_db

        return validate_db(self, level=level, **kwargs)

    def _build_feature(self, row, segments=None) -> Feature:
        """The one place a database row becomes a `Feature`.

        Both construction sites route through here so the database-wide
        rendering settings cannot reach one and miss the other -- they used to
        be stored on `FeatureDB` and never passed on at all, which made
        `keep_order` and `sort_attribute_values` silently inert.
        """
        return feature_from_row(
            row,
            dialect=self.dialect,
            keep_order=self.keep_order,
            sort_attribute_values=self.sort_attribute_values,
            segments=segments,
            # Read column 9 the way this database's ingest did.
            compat_quotes=self.validation == VALIDATION_GFFUTILS,
            keep_spaces=self._keep_spaces,
        )

    def __getitem__(self, key) -> Feature:
        self._require_open("query")
        target_id = _require_feature_id(key)
        if self._prefetch_allowed():
            rows = self._from_window(
                target_id, ("getitem",), lambda ids, _span: self._prefetch_by_id(ids)
            )
            if rows:
                return self._build_feature(rows[0])
        # Project `n_segments` only where a multipart feature can exist, so a
        # v1 shim database -- which has no such column -- still answers, and so
        # the overwhelmingly common single-segment lookup costs no extra query.
        extra = ", n_segments" if self._n_multipart else ""
        row = fetch_one(
            self.conn, f"SELECT {_SELECT_FEATURE}{extra} FROM features WHERE id = ?", [target_id]
        )
        if row is None:
            raise FeatureNotFoundError(target_id)
        if not extra:
            return self._build_feature(row)

        row, n_segments = row[:-1], row[-1]
        if n_segments <= 1:
            return self._build_feature(row)
        # A lazy loader rather than an eager fetch: `db[id]` is often used to
        # read a coordinate or an attribute, and those need no segments at all.
        segments = self._prefetch_segments([target_id]).get(target_id, [])
        return self._build_feature(row, segments)

    def __contains__(self, key) -> bool:
        self._require_open("query")
        target_id = key.id if isinstance(key, Feature) else key
        return (
            fetch_one(self.conn, "SELECT 1 FROM features WHERE id = ? LIMIT 1", [target_id])
            is not None
        )

    # ------------------------------------------------------------------
    # Counts and distinct-value iterators
    # ------------------------------------------------------------------

    def count_features_of_type(self, featuretype: str | None = None) -> int:
        """Count features, optionally of one type.

        Args:
            featuretype: Restrict the count to this GFF column-3 value
                (`"gene"`, `"exon"`, …). `None` counts every feature.

        Returns:
            The number of matching features. A discontinuous feature counts
            once, however many input lines it was built from.

        Example::

            db.count_features_of_type()          # 6
            db.count_features_of_type("exon")    # 3
        """
        self._require_open("count_features_of_type")
        if featuretype is None:
            return scalar(self.conn, "SELECT COUNT(*) FROM features")
        return scalar(
            self.conn, "SELECT COUNT(*) FROM features WHERE featuretype = ?", [featuretype]
        )

    def featuretypes(self) -> Iterator[str]:
        """Yield every distinct featuretype in the database, alphabetically.

        Yields:
            Each distinct GFF column-3 value, once.

        Example::

            sorted(db.featuretypes())   # ['CDS', 'exon', 'gene', 'mRNA']
        """
        self._require_open("featuretypes")
        for (ft,) in self.conn.execute(
            "SELECT DISTINCT featuretype FROM features ORDER BY featuretype"
        ).fetchall():
            yield ft

    def seqids(self) -> Iterator[str]:
        """Yield every distinct sequence id in the database, alphabetically.

        Useful for checking naming convention before a `region()` query --
        `chr1`, `1` and `NC_000001.11` are three different sequences as far as
        the database is concerned, and GENCODE, Ensembl and RefSeq each pick a
        different one.

        Yields:
            Each distinct GFF column-1 value, once.
        """
        self._require_open("seqids")
        for (s,) in self.conn.execute(
            "SELECT DISTINCT seqid FROM features ORDER BY seqid"
        ).fetchall():
            yield s

    # ------------------------------------------------------------------
    # Scans (all_features / features_of_type)
    # ------------------------------------------------------------------

    def all_features(
        self,
        limit: RegionLike | None = None,
        strand: str | None = None,
        featuretype: str | list[str] | None = None,
        order_by: str | None = None,
        reverse: bool = False,
        completely_within: bool = False,
    ) -> Iterator[Feature]:
        """Iterate over every feature in the database.

        Args:
            limit: Restrict to a genomic region, as `"seqid:start-end"` or a
                `(seqid, start, end)` tuple. `None` scans everything.
            strand: Restrict to `"+"`, `"-"` or `"."`.
            featuretype: One featuretype, or a list of them.
            order_by: Column to sort by. One of `id`, `seqid`, `source`,
                `featuretype`, `start`, `end`, `score`, `strand`, `frame`,
                `attributes`, `extra`, `file_order`, `length`. Anything else
                raises `ValueError` -- this is a whitelist, not a SQL fragment.
            reverse: Sort descending.
            completely_within: With `limit`, return only features contained
                entirely inside the region rather than merely overlapping it.

        Yields:
            `Feature` objects in `file_order` unless `order_by` says otherwise.

        Raises:
            ValueError: `order_by` names something outside the whitelist.

        Example::

            for feature in db.all_features(featuretype="exon", order_by="start"):
                print(feature.id, feature.start)
        """
        sql, params = self._build_scan_sql(
            base_where=[],
            base_params=[],
            limit=limit,
            strand=strand,
            featuretype=featuretype,
            order_by=order_by,
            reverse=reverse,
            completely_within=completely_within,
        )
        yield from self._yield_features(sql, params)

    #: gffutils' name for `all_features`. It is a plain alias there too
    #: (`method = all_features`), and ported code does call it.
    def method(self, *args, **kwargs) -> Iterator[Feature]:
        """Alias for `all_features`, kept because gffutils defines one."""
        return self.all_features(*args, **kwargs)

    def features_of_type(
        self,
        featuretype: str | list[str],
        limit: RegionLike | None = None,
        strand: str | None = None,
        order_by: str | None = None,
        reverse: bool = False,
        completely_within: bool = False,
    ) -> Iterator[Feature]:
        """Iterate over every feature of one type (or several).

        Equivalent to `all_features(featuretype=...)`; both exist because
        gffutils has both.

        Args:
            featuretype: One featuretype (`"exon"`), or a list of them.
            limit: Restrict to a genomic region -- see `all_features`.
            strand: Restrict to `"+"`, `"-"` or `"."`.
            order_by: Column to sort by -- see `all_features` for the
                permitted names.
            reverse: Sort descending.
            completely_within: With `limit`, require full containment.

        Yields:
            Matching `Feature` objects.

        Example::

            genes = list(db.features_of_type("gene"))
            both = list(db.features_of_type(["exon", "CDS"]))
        """
        yield from self.all_features(
            limit=limit,
            strand=strand,
            featuretype=featuretype,
            order_by=order_by,
            reverse=reverse,
            completely_within=completely_within,
        )

    def _segment_overlap(self, start, end, *, qualifier: str = ""):
        """Recheck conjunct for a region *overlap* query. ``([], [])`` when not
        needed, which is the overwhelmingly common case.

        A multipart feature's stored coordinates are the envelope over its
        segments, so an envelope-based overlap test is a *superset* of the true
        answer: a feature whose two segments straddle the query region matches
        on its envelope while overlapping nothing. GFF3 semantics are that a
        discontinuous feature overlaps a region when any of its segments does,
        so those have to be filtered back out.

        Three properties make this nearly free:

        * It is omitted entirely when no feature in the database is multipart
          -- every GTF corpus, all of GENCODE, every database migrated from v1
          -- and the emitted SQL is then byte-identical to v1's.
        * `n_segments = 1` short-circuits the `EXISTS`, so even in a database
          that does have multipart features the subquery is evaluated only for
          the handful of rows that need it.
        * It is a separate top-level conjunct, so `ST_Intersects` stays a
          top-level conjunct too and the planner still picks the R-tree.

        Not needed for ``completely_within``: an envelope lies inside the
        region exactly when all of its segments do, so the envelope test is
        already exact there.
        """
        if not self._n_multipart or start is None or end is None:
            return [], []
        q = f"{qualifier}." if qualifier else ""
        return (
            [
                f"({q}n_segments = 1 OR EXISTS ("
                f"SELECT 1 FROM segments s WHERE s.feature_id = {q}id "
                'AND s.start <= ? AND s."end" >= ?))'
            ],
            [end, start],
        )

    def _build_scan_sql(
        self,
        *,
        base_where,
        base_params,
        limit,
        strand,
        featuretype,
        order_by,
        reverse,
        completely_within,
    ):
        where = list(base_where)
        params = list(base_params)
        # `limit` (legacy) accepts a region triple. Reuse `region()`'s parser.
        if limit is not None:
            rseqid, rstart, rend = self._normalize_region_args(limit, None, None, None)
            if rseqid is not None:
                where.append("seqid = ?")
                params.append(rseqid)
            if rstart is not None and rend is not None:
                if completely_within:
                    where.append('start >= ? AND "end" <= ?')
                    params.extend([rstart, rend])
                else:
                    where.append('start <= ? AND "end" >= ?')
                    params.extend([rend, rstart])
                    seg_where, seg_params = self._segment_overlap(rstart, rend)
                    where.extend(seg_where)
                    params.extend(seg_params)
        if strand is not None:
            where.append("strand = ?")
            params.append(strand)
        if featuretype is not None:
            if isinstance(featuretype, list | tuple | set):
                placeholders = ",".join("?" * len(featuretype))
                where.append(f"featuretype IN ({placeholders})")
                params.extend(featuretype)
            else:
                where.append("featuretype = ?")
                params.append(featuretype)

        sql = f"SELECT {_SELECT_FEATURE} FROM features"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY " + self._order_clause(order_by, reverse)
        return sql, params

    @staticmethod
    def _order_clause(order_by, reverse: bool) -> str:
        return _order_clause(order_by, reverse)

    # ------------------------------------------------------------------
    # region() — smart R-tree vs B-tree dispatch
    # ------------------------------------------------------------------

    def region(
        self,
        region=None,
        seqid: str | None = None,
        start: int | None = None,
        end: int | None = None,
        strand: str | None = None,
        featuretype: str | list[str] | None = None,
        completely_within: bool = False,
    ) -> Iterator[Feature]:
        """Features overlapping a genomic interval.

        The interval can be given as a string, a tuple, or the three keyword
        arguments::

            db.region("chr1:1000-2000")
            db.region(("chr1", 1000, 2000))
            db.region(seqid="chr1", start=1000, end=2000)

        Parameters
        ----------
        region : str or tuple
            `"chrom:start-stop"`, or `(chrom, start, stop)`.
        seqid, start, end : optional
            The same interval, spelled out. Mutually exclusive with `region`.
        strand : {"+", "-", "."}, optional
            Restrict to one orientation.
        featuretype : str or list of str, optional
            Restrict to one or several types.
        completely_within : bool
            False (default) returns anything that OVERLAPS the interval; True
            returns only features contained entirely within it.

        The R-tree answers the query when one was built and the interval is
        fully specified; otherwise a scan of `features` does. Both return the
        same features (`tests/test_spatial_parity.py` checks it), so the choice
        changes only the speed.

        A feature with no coordinates (a GFF row carrying `.` in columns 4 and
        5) is not in coordinate space and is never returned.
        """
        rseqid, rstart, rend = self._normalize_region_args(region, seqid, start, end)
        # Decide path.
        use_rtree = (
            self._rtree_built and rseqid is not None and rstart is not None and rend is not None
        )
        if use_rtree:
            sql, params = self._region_sql_rtree(
                rseqid, rstart, rend, strand, featuretype, completely_within
            )
        else:
            sql, params = self._region_sql_btree(
                rseqid, rstart, rend, strand, featuretype, completely_within
            )
        yield from self._yield_features(sql, params)

    def _region_sql_rtree(self, seqid, start, end, strand, featuretype, completely_within):
        # Each seqid lives in its own y-band, so the R-tree query
        # envelope is tight on both axes — no cross-chromosome candidates.
        seqid_y = self._seqid_y_map.get(seqid)
        if seqid_y is None:
            # Unknown seqid (e.g., not in this DB). Fall through to a query
            # that returns no rows but is still valid.
            return self._region_sql_btree(seqid, start, end, strand, featuretype, completely_within)
        where = ["seqid = ?", "ST_Intersects(bbox, ST_MakeEnvelope(?, ?, ?, ?))"]
        params = [seqid, start, seqid_y, end, seqid_y + 1]
        if completely_within:
            where.append('start >= ? AND "end" <= ?')
            params.extend([start, end])
        if strand is not None:
            where.append("strand = ?")
            params.append(strand)
        if featuretype is not None:
            if isinstance(featuretype, list | tuple | set):
                ph = ",".join("?" * len(featuretype))
                where.append(f"featuretype IN ({ph})")
                params.extend(featuretype)
            else:
                where.append("featuretype = ?")
                params.append(featuretype)

        seg_where, seg_params = (
            ([], []) if completely_within else self._segment_overlap(start, end, qualifier="f")
        )
        if not seg_where:
            sql = (
                f"SELECT {_SELECT_FEATURE} FROM features WHERE {' AND '.join(where)} "
                "ORDER BY start, id"
            )
            return sql, params

        # The multipart recheck cannot sit in the SAME WHERE clause as
        # `ST_Intersects`. DuckDB's R-tree scan optimizer builds a projection
        # map for the index scan, and any subquery sharing that clause throws
        # its column numbering out -- the planner then aborts with
        # `INTERNAL Error: Failed to bind column reference "file_order"`,
        # taking down every region query against a database that holds a
        # discontinuous feature. It is not about how the correlation is
        # written: qualified, unqualified and rewritten-as-a-semi-join all
        # fail identically, and the B-tree path is unaffected.
        #
        # Wrapping the spatial scan in a derived table and applying the
        # recheck outside keeps the two apart. `EXPLAIN` confirms the plan
        # still contains `RTREE_INDEX_SCAN (Index: features_rtree)`, so the
        # index is doing the same work -- the recheck just filters its output
        # instead of being fused into it.
        inner_cols = f"{_SELECT_FEATURE}, n_segments"
        sql = (
            f"SELECT {_SELECT_FEATURE} FROM ("
            f"SELECT {inner_cols} FROM features WHERE {' AND '.join(where)}"
            f") AS f WHERE {' AND '.join(seg_where)} ORDER BY f.start, f.id"
        )
        return sql, params + seg_params

    def _region_sql_btree(self, seqid, start, end, strand, featuretype, completely_within):
        where = []
        params = []
        if seqid is not None:
            where.append("seqid = ?")
            params.append(seqid)
        # LEAST/GREATEST rather than start/"end" throughout the positional
        # comparisons below.
        #
        # Compat mode accepts a reversed row (`end < start`) -- it is a
        # warning, and `sanitize_gff_file` exists to repair one. The R-tree
        # path has always normalized such a row, because `ST_MakeEnvelope`
        # orders its own corners, and INV-8 asserts exactly that. The B-tree
        # path compared the raw columns, so the two paths disagreed about the
        # same row in the same database: for `1000..500` queried at 60..200,
        # `"end" >= 60` is false and the B-tree returned nothing while the
        # R-tree returned the feature. Widen the query to 1..1000 and both
        # returned it, which is why a narrow-query test missed this.
        #
        # Normalizing here rather than nulling the envelope keeps the reversed
        # row reachable. A user who wrote `1000 500` meant 500..1000, and
        # dropping it silently would lose data the file plainly contains.
        #
        # The cost is zone-map pruning on `start` for this fallback path.
        # That is worth paying for two paths that agree; reversed rows are
        # malformed and vanishingly rare, but a query that answers differently
        # depending on whether an extension loaded is a correctness bug.
        lo, hi = 'LEAST(start, "end")', 'GREATEST(start, "end")'
        if start is not None and end is not None:
            if completely_within:
                where.append(f"{lo} >= ? AND {hi} <= ?")
                params.extend([start, end])
            else:
                # Standard overlap: feature.start <= region.end AND feature.end >= region.start
                where.append(f"{lo} <= ? AND {hi} >= ?")
                params.extend([end, start])
                seg_where, seg_params = self._segment_overlap(start, end)
                where.extend(seg_where)
                params.extend(seg_params)
        elif start is not None:
            where.append(f"{lo} >= ?")
            params.append(start)
        elif end is not None:
            where.append(f"{hi} <= ?")
            params.append(end)
        if strand is not None:
            where.append("strand = ?")
            params.append(strand)
        if featuretype is not None:
            if isinstance(featuretype, list | tuple | set):
                ph = ",".join("?" * len(featuretype))
                where.append(f"featuretype IN ({ph})")
                params.extend(featuretype)
            else:
                where.append("featuretype = ?")
                params.append(featuretype)
        sql = f"SELECT {_SELECT_FEATURE} FROM features"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # `start` alone is not a total order; see `_order_clause`.
        sql += " ORDER BY start, id"
        return sql, params

    @staticmethod
    def _normalize_region_args(region, seqid, start, end):
        """Return ``(seqid, start, end)`` triple from any of the four legacy
        input shapes."""
        if region is not None and any(v is not None for v in (seqid, start, end)):
            raise ValueError("pass either `region` or seqid/start/end, not both")
        if region is None:
            return seqid, start, end
        if isinstance(region, str):
            # "chr:start-end" or "chr:start-end:strand"
            chrom_rest = region.split(":", 1)
            if len(chrom_rest) == 1:
                return chrom_rest[0], None, None
            chrom, rest = chrom_rest
            if "-" in rest:
                s, e = rest.split("-", 1)
                # strip optional ":strand" suffix.
                if ":" in e:
                    e = e.split(":", 1)[0]
                return chrom, int(s), int(e)
            return chrom, None, None
        if isinstance(region, tuple):
            if len(region) == 3:
                return region[0], int(region[1]), int(region[2])
            if len(region) == 2:
                return region[0], None, None
            raise ValueError(f"region tuple must be (seqid, start, end); got {region!r}")
        if isinstance(region, Feature):
            return region.seqid, region.start, region.end
        raise TypeError(f"unsupported region type: {type(region)!r}")

    # ------------------------------------------------------------------
    # Vectorized batched spatial API.
    # ------------------------------------------------------------------

    def to_table(
        self,
        featuretype: str | list[str] | None = None,
        *,
        format: str = "arrow",
        limit: RegionLike | None = None,
        strand: str | None = None,
        order_by: str | None = None,
        reverse: bool = False,
        completely_within: bool = False,
    ) -> Any:
        """Return the whole database (or a slice of it) as one table.

        The columnar counterpart to `all_features()`: same filters, but the
        result is a `pyarrow.Table` / `pandas.DataFrame` / `polars.DataFrame`
        instead of a stream of `Feature` objects, and no `Feature` is
        constructed at any layer.

        For "give me every exon as a dataframe", the row-by-row API pays a
        Python object per row -- millions of them on a whole-genome corpus --
        and that allocation dominates everything else. This is one query and
        one hand-off.

        Args:
            featuretype: One featuretype, or a list of them. `None` is
                everything.
            format: `"arrow"` (default, zero-copy), `"df"` for pandas, or
                `"polars"`.
            limit: Restrict to a genomic region, as `"seqid:start-end"` or a
                `(seqid, start, end)` tuple.
            strand: Restrict to `"+"`, `"-"` or `"."`.
            order_by: Column to sort by -- the same whitelist `all_features`
                accepts.
            reverse: Sort descending.
            completely_within: With `limit`, require full containment.

        Returns:
            A table in the shape named by ``format``, one row per feature.

        Columns are those of the ``features`` table::

            id, seqid, source, featuretype, start, end, score, strand,
            frame, file_order

        Raises:
            ValueError: `order_by` names something outside the whitelist, or
                `format` is not one of the three.
            ImportError: `format="df"`/`"polars"` without that package.

        Example::

            exons = db.to_table("exon", format="arrow")
            df = db.to_table(["exon", "CDS"], format="df", limit="chr1:1-10000")

        Note:
            Attributes are not included: they are a long-form table, so
            flattening them would either invent a column per key or collapse
            multi-valued keys. Query the `attributes` table with `execute()`
            when you need them.
        """
        self._require_open("to_table")
        sql, params = self._build_scan_sql(
            base_where=[],
            base_params=[],
            limit=limit,
            strand=strand,
            featuretype=featuretype,
            order_by=order_by,
            reverse=reverse,
            completely_within=completely_within,
        )
        return self._materialize_batched(sql, params, format=format)

    def region_batched(
        self,
        regions,
        featuretype: str | list[str] | None = None,
        completely_within: bool = False,
        format: str = "arrow",
        explode_segments: bool = False,
        on_invalid: str = "raise",
    ):
        """Bulk overlap query. Performs a SINGLE spatial JOIN between every
        input region and the features table, returning a column-oriented
        result that maps each query (`query_idx`) back to its overlapping
        features.

        `query_idx` indexes `regions` as you passed it. That is the whole
        contract of the column -- it is how a caller reassembles per-query
        groups without re-issuing N queries.

        Parameters
        ----------
        regions : iterable of (seqid, start, end) | str | Feature
            Each item is normalized through `_normalize_region_args`; the
            same four input shapes accepted by `region()` are accepted here.
        featuretype : str | list[str] | None
            Optional `features.featuretype` filter applied to all regions.
        completely_within : bool
            If True, only features fully contained in the region are returned
            (default False — overlap is sufficient).
        format : "arrow" | "df" | "polars"
            Return shape (default `"arrow"`).
        on_invalid : {"raise", "skip"}
            What to do with an item that does not normalize to a region.
            ``"raise"`` (default) raises `ValueError` naming the offending
            position and value. ``"skip"`` drops it while leaving every other
            item's `query_idx` at its position in `regions`, so the gap is
            visible rather than silently closed up.

        explode_segments : bool
            Emit one row per physical INPUT LINE rather than one per logical
            feature, adding a `seg_idx` column. A discontinuous feature then
            contributes a row per segment, each with its own coordinates,
            score and phase -- which is what a caller writing a coverage track
            or exporting to a line-oriented format actually needs.

            Offered on the tabular APIs only, never on ``region()`` /
            ``children()`` / ``all_features()``: those must keep yielding
            ``Feature`` objects, and letting ``FeatureSegment`` rows leak into
            them would corrupt legacy consumers.

        Result columns::

            query_idx, query_seqid, query_start, query_end, id, seqid, source,
            featuretype, start, end, score, strand, frame, file_order
            -- plus seg_idx when explode_segments is set.
        """
        self._require_open("region_batched")
        if on_invalid not in {"raise", "skip"}:
            raise ValueError(f"on_invalid must be 'raise' or 'skip'; got {on_invalid!r}")

        # `query_idx` carries the item's position in `regions`, NOT its
        # position among the ones that survived normalization. Those two used
        # to be the same expression -- `range(len(rows))` over the filtered
        # list -- so a single unparseable region silently shifted every later
        # query's index by one, and the caller mapped whole result groups onto
        # the wrong input. Nothing raised, and the answer stayed plausible.
        rows = []
        for idx, r in enumerate(regions):
            if isinstance(r, tuple) and len(r) == 3 and all(v is not None for v in r):
                seqid, rs, re_ = r[0], int(r[1]), int(r[2])
            else:
                seqid, rs, re_ = self._normalize_region_args(r, None, None, None)
            if seqid is None or rs is None or re_ is None:
                if on_invalid == "raise":
                    raise ValueError(
                        f"regions[{idx}] = {r!r} does not describe a region "
                        "(need a 'seqid:start-end' string, a (seqid, start, end) "
                        "tuple, or a Feature). Pass on_invalid='skip' to drop it "
                        "and keep the remaining query_idx values aligned to the input."
                    )
                continue
            rows.append((idx, seqid, int(rs), int(re_)))
        if not rows:
            return self._empty_region_batched(format, explode_segments)

        import pyarrow as pa

        regions_table = pa.table(
            {
                "query_idx": [r[0] for r in rows],
                "query_seqid": [r[1] for r in rows],
                "query_start": [r[2] for r in rows],
                "query_end": [r[3] for r in rows],
            }
        )
        register(self.conn, "__staging_regions", regions_table)
        try:
            # The R-tree path uses the seqid_y-encoded envelope so that
            # DuckDB's spatial index segregates chromosomes.
            # B-tree fallback is identical SQL minus the ST_Intersects
            # predicate.
            ft_where, ft_params = self._featuretype_filter(featuretype, qualifier="f")
            ft_clause = (" AND " + " AND ".join(ft_where)) if ft_where else ""
            within_clause = (
                ' AND f.start >= q.query_start AND f."end" <= q.query_end'
                if completely_within
                else ""
            )
            # Same envelope-superset recheck as `_segment_overlap`, but
            # correlated against the staged query columns rather than bound
            # parameters. Empty -- and so byte-identical to v1 -- unless this
            # database actually holds a multipart feature. `sg`, not `s`: the
            # R-tree arm already binds `s` to the seqid lookup.
            # Exploding replaces the logical projection with `segments_all`,
            # which yields exactly one row per physical input line. The join to
            # `features` stays -- it is what carries the R-tree predicate -- so
            # the spatial index is still doing the selection and the extra join
            # only expands the rows it found.
            src = "sa" if explode_segments else "f"
            seg_cols = ", sa.seg_idx" if explode_segments else ""
            # `(query_idx, start)` alone is not a total order: two features
            # sharing a start came back in whatever order the join happened to
            # produce, which differed between the logical and exploded forms of
            # the same query. `id` makes it deterministic, and `seg_idx` keeps a
            # feature's own lines in file order.
            seg_order = ", sa.seg_idx" if explode_segments else ""
            explode_join = ""
            if explode_segments:
                bounds = (
                    'sa.start >= q.query_start AND sa."end" <= q.query_end'
                    if completely_within
                    else 'sa.start <= q.query_end AND sa."end" >= q.query_start'
                )
                explode_join = " JOIN segments_all sa ON sa.feature_id = f.id AND " + bounds

            seg_clause = ""
            if self._n_multipart and not completely_within and not explode_segments:
                seg_clause = (
                    " AND (f.n_segments = 1 OR EXISTS ("
                    "SELECT 1 FROM segments sg WHERE sg.feature_id = f.id "
                    'AND sg.start <= q.query_end AND sg."end" >= q.query_start))'
                )

            if self._rtree_built and self._seqid_y_map:
                # Inline the seqid → seqid_y map as a small VALUES table so
                # the JOIN can prune by chromosome inside the R-tree.
                values_pairs = ",".join(
                    f"(?, {y})" for y in (self._seqid_y_map[s] for s in self._seqid_y_map)
                )
                seqid_y_params = list(self._seqid_y_map.keys())
                sql = f"""
                    WITH seqid_lookup(seqid, seqid_y) AS (
                        VALUES {values_pairs}
                    )
                    SELECT
                        q.query_idx, q.query_seqid, q.query_start, q.query_end,
                        f.id, {src}.seqid, {src}.source, {src}.featuretype,
                        {src}.start, {src}."end" AS "end",
                        {src}.score, {src}.strand, {src}.frame, {src}.file_order{seg_cols}
                    FROM __staging_regions q
                    JOIN seqid_lookup s ON s.seqid = q.query_seqid
                    JOIN features f
                      ON f.seqid = q.query_seqid
                      AND ST_Intersects(
                          f.bbox,
                          ST_MakeEnvelope(q.query_start, s.seqid_y,
                                          q.query_end,   s.seqid_y + 1)){explode_join}
                    WHERE 1=1{within_clause}{seg_clause}{ft_clause}
                    ORDER BY q.query_idx, {src}.start, f.id{seg_order}
                """
                params = list(seqid_y_params) + ft_params
            else:
                sql = f"""
                    SELECT
                        q.query_idx, q.query_seqid, q.query_start, q.query_end,
                        f.id, {src}.seqid, {src}.source, {src}.featuretype,
                        {src}.start, {src}."end" AS "end",
                        {src}.score, {src}.strand, {src}.frame, {src}.file_order{seg_cols}
                    FROM __staging_regions q
                    JOIN features f
                      ON f.seqid = q.query_seqid
                      AND f.start <= q.query_end
                      AND f."end"  >= q.query_start{explode_join}
                    WHERE 1=1{within_clause}{seg_clause}{ft_clause}
                    ORDER BY q.query_idx, {src}.start, f.id{seg_order}
                """
                params = list(ft_params)

            return self._materialize_batched(sql, params, format=format)
        finally:
            try:
                self.conn.unregister("__staging_regions")
            except Exception:
                pass

    def _empty_region_batched(self, format: str, explode_segments: bool = False):
        import pyarrow as pa

        schema = pa.schema(
            [
                ("query_idx", pa.int64()),
                ("query_seqid", pa.string()),
                ("query_start", pa.int64()),
                ("query_end", pa.int64()),
                ("id", pa.string()),
                ("seqid", pa.string()),
                ("source", pa.string()),
                ("featuretype", pa.string()),
                ("start", pa.int64()),
                ("end", pa.int64()),
                ("score", pa.string()),
                ("strand", pa.string()),
                ("frame", pa.string()),
                ("file_order", pa.int64()),
            ]
            # An empty result must have the SAME columns as a populated one,
            # or a caller reading `seg_idx` breaks exactly when nothing matched.
            + ([("seg_idx", pa.int32())] if explode_segments else [])
        )
        empty = pa.table({name: [] for name in schema.names}, schema=schema)
        fmt = format.lower()
        if fmt == "arrow":
            return empty
        if fmt in ("df", "pandas"):
            try:
                return empty.to_pandas()
            except ModuleNotFoundError as e:  # pragma: no cover - optional pandas/polars absent
                raise ImportError(
                    "format='df' requires the optional pandas package "
                    "(pip install 'gffbase[pandas]')"
                ) from e
        if fmt == "polars":
            try:
                import polars as pl
            except ImportError as e:  # pragma: no cover - optional polars absent
                raise ImportError(
                    "format='polars' requires the optional polars package "
                    "(pip install 'gffbase[polars]')"
                ) from e
            return pl.from_arrow(empty)
        raise ValueError(f"format must be one of 'arrow' | 'df' | 'polars'; got {format!r}")

    # ------------------------------------------------------------------
    # children() / parents() — closure cache + dynamic CTE fallback
    # ------------------------------------------------------------------

    def children(
        self,
        id,
        level: int | None = None,
        featuretype: str | list[str] | None = None,
        order_by=None,
        reverse: bool = False,
        limit=None,
        completely_within: bool = False,
    ) -> Iterator[Feature]:
        """Descendants of a feature, in hierarchy order.

        Parameters
        ----------
        id : str or Feature
            The anchor. A `Feature` built by hand has `id is None` and is
            rejected rather than silently matching nothing.
        level : int, optional
            Only descendants exactly this many steps down -- 1 is direct
            children. None (default) walks the whole subtree.
        featuretype : str or list of str, optional
        order_by : str or sequence of str, optional
            A whitelisted sort key; anything else raises `ValueError` naming
            the accepted set. See `docs/source/content/advisory_sql_injection.rst` for
            why this is not a free-text field.
        reverse : bool
            Applies to every key, not just the last.
        limit : str or tuple, optional
            Restrict to a genomic interval, as `region()` accepts it.
        completely_within : bool
            With `limit`, require containment rather than overlap.

        Reads from the materialized closure table when `level` is within the
        database's recorded depth, and falls back to a recursive CTE when a
        deeper walk is asked for. Both are cycle-safe: a `Parent` graph
        containing a loop is traversed once, not until the depth budget runs
        out.
        """
        target_id = _require_feature_id(id)
        yield from self._relation_query(
            target_id,
            level,
            featuretype,
            order_by,
            reverse,
            limit,
            completely_within,
            direction="children",
        )

    def parents(
        self,
        id,
        level: int | None = None,
        featuretype: str | list[str] | None = None,
        order_by=None,
        reverse: bool = False,
        completely_within: bool = False,
        limit=None,
    ) -> Iterator[Feature]:
        """Ancestors of a feature, in hierarchy order.

        The mirror of :meth:`children`, taking the same arguments and making
        the same routing decision. `level=1` is direct parents.

        GFF3 permits a feature to name several ``Parent`` attributes, so the hierarchy is
        a DAG rather than a tree and one ancestor can be reachable by more
        than one path. Each is returned once.
        """
        target_id = _require_feature_id(id)
        yield from self._relation_query(
            target_id,
            level,
            featuretype,
            order_by,
            reverse,
            limit,
            completely_within,
            direction="parents",
        )

    # ------------------------------------------------------------------
    # Vectorized batched API.
    #
    # The row-by-row `children()` / `parents()` / `region()` generators
    # carry per-row Python overhead that dominates wall time on small
    # GENCODE-scale queries. The methods below replace the
    # per-id loop with a single bulk SQL query and return the result as a
    # zero-copy PyArrow `Table` (or pandas / polars DataFrame), letting
    # downstream ML pipelines consume the data column-wise without ever
    # materializing a Python `Feature` object.
    # ------------------------------------------------------------------

    def children_batched(
        self,
        feature_ids,
        level: int | None = None,
        featuretype: str | list[str] | None = None,
        format: str = "arrow",
        explode_segments: bool = False,
    ):
        """Bulk children lookup. Returns the descendants of ALL `feature_ids`
        in a single vectorized DuckDB query.

        The rows come in no particular order. Sort them by `anchor` and
        `start`, say, if the order matters: a query over millions of rows
        should not pay for one nobody asked for.

        Parameters
        ----------
        feature_ids : iterable of str | Feature
            Anchors. May contain `Feature` objects or raw ID strings.
        level : int | None
            None → all descendants (closure cache when materialized,
            otherwise dynamic CTE). Integer → exact-depth point lookup.
        featuretype : str | list[str] | None
            Optional filter on `features.featuretype`.
        format : "arrow" | "df" | "polars"
            Return shape (default ``"arrow"`` -- ``pyarrow.Table``).
        explode_segments : bool
            Emit one row per physical INPUT LINE rather than one per logical
            feature, adding a ``seg_idx`` column. Tabular APIs only -- see
            :meth:`region_batched`.

        Result columns::

            anchor (the parent ID supplied), descendant_id, seqid, source,
            featuretype, start, end, score, strand, frame, file_order, depth
            -- plus seg_idx when
        `explode_segments`.
        """
        return self._batched_relation(
            feature_ids,
            level=level,
            featuretype=featuretype,
            direction="children",
            format=format,
            explode_segments=explode_segments,
        )

    def parents_batched(
        self,
        feature_ids,
        level: int | None = None,
        featuretype: str | list[str] | None = None,
        format: str = "arrow",
        explode_segments: bool = False,
    ):
        """Bulk parents lookup. Mirrors `children_batched` but walks the
        closure / edges in the reverse direction."""
        return self._batched_relation(
            feature_ids,
            level=level,
            featuretype=featuretype,
            direction="parents",
            format=format,
            explode_segments=explode_segments,
        )

    def _batched_relation(
        self,
        feature_ids,
        *,
        level: int | None,
        featuretype,
        direction: str,
        format: str,
        explode_segments: bool = False,
    ):
        self._require_open("query")
        ids = self._coerce_id_list(feature_ids)
        if not ids:
            return self._empty_batched_result(
                format,
                "children" if direction == "children" else "parents",
                explode_segments,
            )

        # Decide cache vs dynamic through the SAME dispatcher the row-by-row
        # path uses, passing the whole anchor list so "does any anchor
        # overflow?" is one query rather than one per anchor.
        #
        # This used to be a local re-implementation that dropped the
        # `_has_overflow` arm entirely, so for `level=None` on a hierarchy
        # deeper than `max_depth` it chose the closure cache where
        # `_dispatch_relation` would have chosen the dynamic CTE. The cache
        # only reaches `max_depth`, so `children_batched(ids, level=None)`
        # silently returned a truncated set while `children(id, level=None)`
        # returned all of it -- the two APIs disagreeing about the same
        # question, with no error on either side. Two copies of a decision is
        # how they drift; there is one copy now.
        with self._anchor_set(ids) as anchors:
            use_dynamic = self._dispatch_relation(level, anchors, direction)
            sql, params = self._batched_relation_sql(
                anchors,
                use_dynamic=use_dynamic,
                level=level,
                featuretype=featuretype,
                direction=direction,
                explode_segments=explode_segments,
            )
            return self._materialize_batched(sql, params, format=format)

    @contextlib.contextmanager
    def _anchor_set(self, ids: list[str]) -> Iterator[_Anchors]:
        """`ids` as the operand of an `IN`: one `?` each, or from
        `_STAGED_ANCHORS_MIN` up, a staged table, unregistered on the way out.

        One name serves every call: a handle is used by one thread at a time
        (see "One handle, one thread" in the docs), and a call reads its
        result to the end before it returns.
        """
        if len(ids) < _STAGED_ANCHORS_MIN:
            yield _Anchors("(" + ",".join("?" * len(ids)) + ")", list(ids))
            return
        import pyarrow as pa

        # Staging comes before the batch's first query. A batch with fewer
        # anchors replaces a result the caller left unread with that query;
        # DuckDB 2 refuses to stage while one is, so staging replaces it too.
        register(
            self.conn,
            "__staging_anchors",
            pa.table({"id": pa.array(ids, type=pa.string())}),
            replace_unread=True,
        )
        try:
            yield _Anchors("(SELECT id FROM __staging_anchors)", [])
        finally:
            with contextlib.suppress(duckdb.Error):
                self.conn.unregister("__staging_anchors")

    def _batched_relation_sql(
        self,
        anchors: _Anchors,
        *,
        use_dynamic: bool,
        level: int | None,
        featuretype,
        direction: str,
        explode_segments: bool,
    ) -> tuple[str, list]:
        """The SQL and parameters of a batched relation query."""
        ft_where, ft_params = self._featuretype_filter(featuretype, qualifier="f")
        ft_clause = (" AND " + " AND ".join(ft_where)) if ft_where else ""

        # `segments_all` yields one row per physical input line and, for a
        # singleton feature, exactly that feature's own row -- so swapping the
        # joined relation is the whole of "explode". `id` becomes `feature_id`
        # there, since a row is now a line rather than a feature.
        rel = "segments_all" if explode_segments else "features"
        id_col = "feature_id" if explode_segments else "id"
        seg_cols = ", f.seg_idx" if explode_segments else ""

        if direction == "children":
            anchor_alias, descendant_alias = "ancestor", "descendant"
            edge_anchor_col, edge_descendant_col = "parent", "child"
        else:
            anchor_alias, descendant_alias = "descendant", "ancestor"
            edge_anchor_col, edge_descendant_col = "child", "parent"

        if use_dynamic:
            # Recursive CTE seeded by every anchor in the batch.
            max_walk = level if level is not None else max(64, self._max_depth * 4)
            depth_filter = " AND w.depth = ?" if level is not None else ""
            cte = f"""
                WITH RECURSIVE walk(anchor, id, depth, seen) AS (
                    SELECT {edge_anchor_col}, {edge_descendant_col}, 1,
                           [{edge_anchor_col}, {edge_descendant_col}]
                    FROM edges WHERE {edge_anchor_col} IN {anchors.sql}
                    UNION ALL
                    SELECT w.anchor, e.{edge_descendant_col}, w.depth + 1,
                           list_append(w.seen, e.{edge_descendant_col})
                    FROM walk w
                    JOIN edges e ON e.{edge_anchor_col} = w.id
                    -- As in schema.build_closure: no node twice on one path.
                    WHERE w.depth < ? AND NOT list_contains(w.seen, e.{edge_descendant_col})
                )
                SELECT
                    w.anchor       AS anchor,
                    f.{id_col}     AS descendant_id,
                    f.seqid, f.source, f.featuretype,
                    f.start, f."end" AS "end",
                    f.score, f.strand, f.frame, f.file_order, w.depth{seg_cols}
                FROM walk w
                JOIN {rel} f ON f.{id_col} = w.id
                WHERE 1=1{depth_filter}{ft_clause}
            """
            params: list = [*anchors.params, max_walk]
            if level is not None:
                params.append(level)
            params.extend(ft_params)
        else:
            # Closure cache hit — single set-based JOIN.
            depth_filter = " AND c.depth = ?" if level is not None else ""
            cte = f"""
                SELECT
                    c.{anchor_alias}     AS anchor,
                    f.{id_col}            AS descendant_id,
                    f.seqid, f.source, f.featuretype,
                    f.start, f."end" AS "end",
                    f.score, f.strand, f.frame, f.file_order, c.depth{seg_cols}
                FROM closure c
                JOIN {rel} f ON f.{id_col} = c.{descendant_alias}
                WHERE c.{anchor_alias} IN {anchors.sql}{depth_filter}{ft_clause}
            """
            params = list(anchors.params)
            if level is not None:
                params.append(level)
            params.extend(ft_params)

        return cte, params

    @staticmethod
    def _coerce_id_list(feature_ids) -> list[str]:
        """Normalize a heterogeneous iterable of (id-string | Feature) into a
        list of strings."""
        out: list[str] = []
        for item in feature_ids:
            if isinstance(item, Feature):
                out.append(_require_feature_id(item))
            elif isinstance(item, str):
                out.append(item)
            else:
                raise TypeError(f"feature_ids may contain only str or Feature; got {type(item)!r}")
        return out

    def _materialize_batched(self, sql: str, params: list, *, format: str):
        """Run `sql` and return the result as Arrow, pandas or polars.

        The format, and the optional library it needs, are checked before the
        query runs: a refusal after it would leave the result open, which on
        DuckDB 2 makes the connection refuse `register()` until it is read.

        Arrow comes straight from DuckDB's result as one `pyarrow.Table` --
        no Python object per row (`_dbutil.to_arrow`). pandas is DuckDB's own
        conversion; polars is built from the Arrow table, as DuckDB's `pl()`
        was before 2.0 removed it from `execute()` results.
        """
        self._require_open("query")
        fmt = format.lower()
        if fmt not in ("arrow", "df", "pandas", "polars"):
            raise ValueError(f"format must be one of 'arrow' | 'df' | 'polars'; got {format!r}")
        if fmt in ("df", "pandas"):
            try:
                import pandas  # noqa: F401 - availability check only
            except ImportError as e:
                raise ImportError(
                    "format='df' requires the optional pandas package "
                    "(pip install 'gffbase[pandas]')"
                ) from e
        elif fmt == "polars":
            try:
                import polars  # noqa: F401 - availability check only
            except ImportError as e:
                raise ImportError(
                    "format='polars' requires the optional polars package "
                    "(pip install 'gffbase[polars]')"
                ) from e
        result = self.conn.execute(sql, params)
        if fmt == "arrow":
            return to_arrow(result)
        if fmt == "polars":
            return to_polars(result)
        return to_pandas(result)

    def _empty_batched_result(self, format: str, direction: str, explode_segments: bool = False):
        """Return a properly-typed empty result when the input id list is
        empty. Avoids issuing a SQL query at all."""
        import pyarrow as pa

        schema = pa.schema(
            [
                ("anchor", pa.string()),
                ("descendant_id", pa.string()),
                ("seqid", pa.string()),
                ("source", pa.string()),
                ("featuretype", pa.string()),
                ("start", pa.int64()),
                ("end", pa.int64()),
                ("score", pa.string()),
                ("strand", pa.string()),
                ("frame", pa.string()),
                ("file_order", pa.int64()),
                ("depth", pa.int16()),
            ]
            + ([("seg_idx", pa.int32())] if explode_segments else [])
        )
        empty = pa.table({name: [] for name in schema.names}, schema=schema)
        fmt = format.lower()
        if fmt == "arrow":
            return empty
        if fmt in ("df", "pandas"):
            try:
                return empty.to_pandas()
            except ModuleNotFoundError as e:  # pragma: no cover - optional pandas/polars absent
                raise ImportError(
                    "format='df' requires the optional pandas package "
                    "(pip install 'gffbase[pandas]')"
                ) from e
        if fmt == "polars":
            try:
                import polars as pl
            except ImportError as e:  # pragma: no cover - optional polars absent
                raise ImportError(
                    "format='polars' requires the optional polars package "
                    "(pip install 'gffbase[polars]')"
                ) from e
            return pl.from_arrow(empty)
        raise ValueError(f"format must be one of 'arrow' | 'df' | 'polars'; got {format!r}")

    def _relation_query(
        self,
        target_id: str,
        level: int | None,
        featuretype,
        order_by,
        reverse: bool,
        limit,
        completely_within: bool,
        direction: str,
    ):
        # Guarded here rather than only in `_yield_features`: the dispatcher
        # queries the database to decide which path to take, so it reaches the
        # connection before any row is yielded.
        self._require_open("query")
        if (
            order_by is None
            and not reverse
            and limit is None
            and not completely_within
            and self._prefetch_allowed()
            and (
                (level is not None and 1 <= level <= self._max_depth)
                # level=None stays exact only when nothing can lie past the closure.
                or (level is None and 0 < self._closure_max_depth < self._max_depth)
            )
        ):
            ft = (
                tuple(sorted(set(featuretype)))
                if isinstance(featuretype, list | tuple | set)
                else featuretype
            )
            rows = self._from_window(
                target_id,
                (direction, level, ft),
                lambda anchors, span: self._prefetch_relatives(
                    anchors, direction, level, featuretype, span
                ),
            )
            if rows is not None:
                yield from self._yield_rows(rows)
                return
        # Smart cache-vs-dynamic dispatcher.
        use_dynamic = self._dispatch_relation(level, target_id, direction)
        if use_dynamic:
            sql, params = self._relation_sql_dynamic(
                target_id,
                level,
                featuretype,
                order_by,
                reverse,
                limit,
                completely_within,
                direction,
            )
        else:
            ids = self._relative_ids(target_id, level, direction)
            if not ids:
                return
            sql, params = self._features_by_ids_sql(
                ids, featuretype, order_by, reverse, limit, completely_within
            )
        yield from self._yield_features(sql, params)

    def _relative_ids(self, target_id: str, level: int | None, direction: str) -> list[str]:
        """The ids `level` steps from `target_id`, from one single-table lookup.

        DuckDB uses a single-column index only when that column's equality is
        the scan's whole filter, and it never uses a multi-column one; the
        closure join this replaced scanned the whole closure on every call
        (MANE: 4.7 ms at 8 threads, 10 ms at 1). `level=1` reads `edges`, the
        cheaper table -- its rows are exactly the closure's depth-1 rows -- and
        any other level filters the closure's depths here rather than in SQL.
        """
        if direction == "children":
            edge_sql = "SELECT child FROM edges WHERE parent = ?"
            closure_sql = "SELECT descendant, depth FROM closure WHERE ancestor = ?"
        else:
            edge_sql = "SELECT parent FROM edges WHERE child = ?"
            closure_sql = "SELECT ancestor, depth FROM closure WHERE descendant = ?"
        if level == 1:
            rows = self.conn.execute(edge_sql, [target_id]).fetchall()
            return list(dict.fromkeys(r[0] for r in rows))
        rows = self.conn.execute(closure_sql, [target_id]).fetchall()
        return [r[0] for r in rows if level is None or r[1] == level]

    #: Ids per statement when prefetching. Each is an index lookup however
    #: many there are, but a statement's cost grows with its length.
    _ID_GROUP = 1024

    def _features_by_ids_sql(self, ids, featuretype, order_by, reverse, limit, completely_within):
        """Features with these ids, filtered and ordered as a relation query
        asks, in SQL that keeps the primary-key index lookup.

        A placeholder per id: a literal `IN` list is an index lookup at every
        size tried (4,096 on GENCODE), while one list parameter,
        `IN (SELECT UNNEST(?))`, became a full scan of all six million
        features even for 64 ids. An extra predicate on the scan would turn
        the lookup into a full scan too, so the filters apply to a
        MATERIALIZED set of the matched rows.
        """
        match, params = f"id IN ({','.join('?' * len(ids))})", list(ids)
        where: list[str] = []
        feat_where, feat_params = self._featuretype_filter(featuretype)
        where.extend(feat_where)
        params.extend(feat_params)
        lim_where, lim_params = self._limit_filter(limit, completely_within)
        where.extend(lim_where)
        params.extend(lim_params)
        select = self._select_feature_aliased("f")
        order = self._order_clause_qualified(order_by, reverse, "f")
        if not where:
            return f"SELECT {select} FROM features f WHERE f.{match} ORDER BY {order}", params
        return (
            f"WITH m AS MATERIALIZED (SELECT * FROM features WHERE {match}) "
            f"SELECT {select} FROM m f WHERE {' AND '.join(where)} ORDER BY {order}",
            params,
        )

    def _dispatch_relation(
        self, level: int | None, target_id: str | Sequence[str] | _Anchors, direction: str
    ) -> bool:
        """Return True iff the caller should be served by the dynamic CTE.

        `target_id` is one id for the row-by-row APIs and the whole anchor
        set for the batched ones; both go through here so the two can never
        answer the same question differently.

        Decision matrix:

        +-------+------------------+-------------------+--------------+
        | level | closure_max_depth| has_overflow?     | path         |
        +=======+==================+===================+==============+
        | None  | == 0 (no edges)  | n/a               | dynamic CTE  |
        | None  | >= 1             | no                | closure cache|
        | None  | >= 1             | yes               | dynamic CTE  |
        | int   | <= max_depth     | n/a               | closure cache|
        | int   | >  max_depth     | n/a               | dynamic CTE  |
        +-------+------------------+-------------------+--------------+

        Measured on GENCODE (depth 2, 2000 genes / 274k descendants): forced
        cache 18.35 s vs forced dynamic 66.82 s -- the cache wins by 3.85×
        when the corpus's hierarchy fits inside it.

        Cache is preferred whenever it can serve the request; dynamic is the
        correctness fallback for traversals that extend past `max_depth`.
        """
        if level is not None:
            return level > self._max_depth
        # level is None.
        if self._closure_max_depth == 0:
            return True  # closure is empty; dynamic walks edges
        # A closure shallower than its budget holds every path whole, so
        # nothing can lie past it -- and the probe below is a join, which
        # costs more than the lookup it guards.
        if self._closure_max_depth < self._max_depth:
            return False
        # Cache covers most of the tree; check for overflow past the boundary.
        return self._has_overflow(target_id, direction)

    def _has_overflow(self, target_id: str | Sequence[str] | _Anchors, direction: str) -> bool:
        """Are there descendants/ancestors past max_depth?

        `target_id` may be one id or many. For a batch the question is "does
        ANY anchor overflow", because the whole batch is served by one query
        and the cached path would truncate every anchor that does -- so one
        overflowing anchor sends the batch down the dynamic CTE. Asking it as
        a single `IN` query keeps the batched dispatcher at one round trip
        rather than one per anchor.
        """
        if isinstance(target_id, _Anchors):
            anchors = target_id
        else:
            ids = [target_id] if isinstance(target_id, str) else list(target_id)
            if not ids:
                return False
            anchors = _Anchors("(" + ",".join("?" * len(ids)) + ")", ids)
        if direction == "children":
            sql = f"""
                SELECT EXISTS (
                    SELECT 1 FROM edges e
                    JOIN closure c ON c.descendant = e.parent
                    WHERE c.ancestor IN {anchors.sql} AND c.depth = ?
                )
            """
        else:
            sql = f"""
                SELECT EXISTS (
                    SELECT 1 FROM edges e
                    JOIN closure c ON c.ancestor = e.child
                    WHERE c.descendant IN {anchors.sql} AND c.depth = ?
                )
            """
        return bool(scalar_or(self.conn, sql, False, [*anchors.params, self._max_depth]))

    def _relation_sql_dynamic(
        self,
        target_id,
        level,
        featuretype,
        order_by,
        reverse,
        limit,
        completely_within,
        direction,
    ):
        # Dynamic recursive CTE walks the edges table directly.
        if direction == "children":
            base_where = "parent = ?"
            recurse_join = "JOIN edges e ON e.parent = w.id"
            select_col = "child"
        else:
            base_where = "child = ?"
            recurse_join = "JOIN edges e ON e.child = w.id"
            select_col = "parent"

        # Walk depth bound: requested `level` if given, else a generous cap.
        max_walk = level if level is not None else max(64, self._max_depth * 4)

        cte = f"""
            WITH RECURSIVE walk(id, depth, seen) AS (
                SELECT {select_col}, 1, [{select_col}] FROM edges WHERE {base_where}
                UNION ALL
                SELECT e.{select_col}, w.depth + 1, list_append(w.seen, e.{select_col})
                FROM walk w
                {recurse_join}
                -- As in schema.build_closure: no node twice on one path. This
                -- is the deeper of the two walks -- it runs to depth 64 when
                -- no level is given -- so a cycle here was the most expensive
                -- one to hit.
                WHERE w.depth < ? AND NOT list_contains(w.seen, e.{select_col})
            )
        """
        where = ["1=1"]
        params: list = [target_id, max_walk]
        if level is not None:
            where.append("w.depth = ?")
            params.append(level)
        feat_where, feat_params = self._featuretype_filter(featuretype, qualifier="f")
        where.extend(feat_where)
        params.extend(feat_params)
        lim_where, lim_params = self._limit_filter(limit, completely_within, qualifier="f")
        where.extend(lim_where)
        params.extend(lim_params)

        sql = (
            f"{cte} "
            f"SELECT {self._select_feature_aliased('f')} "
            f"FROM walk w JOIN features f ON f.id = w.id "
            f"WHERE {' AND '.join(where)} "
            f"ORDER BY {self._order_clause_qualified(order_by, reverse, 'f')}"
        )
        return sql, params

    @staticmethod
    def _select_feature_aliased(alias: str) -> str:
        """The same projection as `_SELECT_FEATURE`, qualified by `alias`."""
        return db_row_projection(alias)

    @staticmethod
    def _featuretype_filter(featuretype, *, qualifier: str = "f"):
        if featuretype is None:
            return [], []
        if isinstance(featuretype, list | tuple | set):
            ph = ",".join("?" * len(featuretype))
            return [f"{qualifier}.featuretype IN ({ph})"], list(featuretype)
        return [f"{qualifier}.featuretype = ?"], [featuretype]

    def _limit_filter(self, limit, completely_within: bool, *, qualifier: str = "f"):
        if limit is None:
            return [], []
        rseqid, rstart, rend = self._normalize_region_args(limit, None, None, None)
        where = []
        params = []
        if rseqid is not None:
            where.append(f"{qualifier}.seqid = ?")
            params.append(rseqid)
        if rstart is not None and rend is not None:
            if completely_within:
                where.append(f'{qualifier}.start >= ? AND {qualifier}."end" <= ?')
                params.extend([rstart, rend])
            else:
                where.append(f'{qualifier}.start <= ? AND {qualifier}."end" >= ?')
                params.extend([rend, rstart])
                seg_where, seg_params = self._segment_overlap(rstart, rend, qualifier=qualifier)
                where.extend(seg_where)
                params.extend(seg_params)
        return where, params

    @staticmethod
    def _order_clause_qualified(order_by, reverse, qualifier):
        return _order_clause(order_by, reverse, qualifier)

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------

    @_mutates
    def delete(
        self, features: FeatureLike | Iterable[FeatureLike], make_backup: bool = True, **kwargs
    ) -> FeatureDB:
        """Delete features, and everything that referenced them.

        Removes the rows from `features`, `attributes`, `segments` and `edges`,
        and the records of how their ids were resolved, then rebuilds the
        transitive closure so no path through a deleted node survives --
        deleting a transcript really does remove its exons from its gene's
        descendants. All or nothing: a failure part-way leaves the database as
        it was, or, inside a transaction you opened, leaves the outcome to
        your commit or rollback.

        Args:
            features: A feature id, a `Feature`, or an iterable of either.
            make_backup: Accepted for gffutils compatibility and currently
                ignored; no `.bak` is written.

        Returns:
            `self`, so calls can be chained.

        Raises:
            ReadOnlyError: The database was opened with `read_only=True`.
            SchemaVersionError: The database is schema v1, opened with
                `upgrade="never"`.

        Example::

            db.delete("transcript_1")
            db.delete([f.id for f in db.features_of_type("CDS")])
        """
        self._require_writable("delete")
        self._require_v2("delete")
        ids = self._coerce_ids(features)
        if not ids:
            return self
        self._ensure_write_indexes()
        placeholders = ",".join("?" * len(ids))
        with self._write_transaction():
            self.conn.execute(f"DELETE FROM features WHERE id IN ({placeholders})", ids)
            self.conn.execute(f"DELETE FROM attributes WHERE feature_id IN ({placeholders})", ids)
            # `segments` too. Without this the segment rows outlive their
            # feature, and `segments_all` joins them straight back -- so every
            # physical-level consumer (`export_sqlite`, the validator,
            # `explode_segments`) would keep reporting lines of a feature the
            # caller deleted.
            self.conn.execute(f"DELETE FROM segments WHERE feature_id IN ({placeholders})", ids)
            self.conn.execute(
                f"DELETE FROM edges WHERE parent IN ({placeholders}) OR child IN ({placeholders})",
                ids + ids,
            )
            # How each id was resolved at ingest. Left behind, a record names
            # a feature that no longer exists, `validate` reports it (INV-13),
            # and a strict database's `update()`, which validates before it
            # commits, refused every later update.
            self.conn.execute(
                f"DELETE FROM id_conflicts WHERE resolved_id IN ({placeholders})", ids
            )
            self.conn.execute(f"DELETE FROM duplicates WHERE new_id IN ({placeholders})", ids)
            # Rebuild the closure rather than deleting the rows that mention
            # these ids. Deleting only those rows leaves behind every
            # *transitive* row that merely ROUTED THROUGH a deleted node:
            # remove the mRNA from gene -> mRNA -> exon and the depth-2
            # `gene -> exon` row survives, because it names neither the mRNA
            # as ancestor nor as descendant. So `children(gene, level=None)`
            # kept yielding exons of a transcript that no longer existed.
            # `update()` already rebuilds for the same reason; deletion needs
            # it at least as much.
            self._rebuild_closure()
            self._refresh_depth_meta()
        return self

    def _rebuild_closure(self) -> None:
        """Recompute the transitive closure from `edges`.

        The single place that knows how; `update()`, `delete()` and
        `add_relations()` all route through it so none of them can rebuild it
        slightly differently.
        """
        from gffbase.schema import build_closure

        self.conn.execute("DELETE FROM closure")
        build_closure(self.conn, self._max_depth)

    def _refresh_depth_meta(self) -> None:
        """Re-read the corpus statistics the dispatcher decides on.

        `_closure_max_depth` and `_n_multipart` are read once when the handle
        opens, and the dispatcher trusts them for the handle's whole lifetime.
        Any mutation can invalidate both, so every mutator has to say so --
        otherwise `children(level=None)` keeps routing on the shape the
        database had before the write. The `meta` rows are updated too, so a
        handle opened later agrees with this one.
        """
        self._closure_max_depth = int(scalar_or(self.conn, "SELECT MAX(depth) FROM closure", 0))
        updates = [("closure_max_depth", str(self._closure_max_depth))]

        # A v1 database has no `n_segments` column, and shim mode pins
        # `_n_multipart` to 0 on purpose so every query builder emits v1 SQL.
        # Recomputing it here would raise on the missing column, and writing
        # a v2 meta key into a v1 file would make it lie about its own shape.
        if not self._v1_shim:
            self._n_multipart = int(
                scalar_or(self.conn, "SELECT COUNT(*) FROM features WHERE n_segments > 1", 0)
            )
            updates.append(("n_multipart", str(self._n_multipart)))

        for key, value in updates:
            self.conn.execute("DELETE FROM meta WHERE key = ?", [key])
            self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", [key, value])

    @_mutates
    def update(self, data, make_backup: bool = True, **kwargs) -> FeatureDB:
        """Add features to an existing database, as `create_db` would have.

        The new data goes through the same pipeline as `create_db`, with this
        database's dialect: ids come from `id_spec` (the `ID` attribute for
        GFF3, `gene_id`/`transcript_id` for GTF genes and transcripts, an
        autoincremented `<featuretype>_<n>` otherwise), `Parent` attributes
        become edges, and a GTF's missing genes and transcripts are inferred.
        A new row whose id is already in the database is resolved by
        `merge_strategy`, which defaults to raising `DuplicateIDError`. The
        transitive closure is then rebuilt.

        Args:
            data: A GFF3/GTF path, the text itself with `from_string=True`,
                another `FeatureDB`, or an iterable of `Feature` /
                `ParsedFeature` objects. Nothing to add returns immediately.
            make_backup: Accepted for gffutils compatibility and ignored; no
                `.bak` is written.
            **kwargs: The `create_db` options that apply to new data:
                `id_spec`, `merge_strategy`, `transform`,
                `force_merge_fields`, `checklines`, `force_dialect_check`,
                `from_string`, `disable_infer_genes`,
                `disable_infer_transcripts`, `infer_gene_extent`,
                `gtf_transcript_key`, `gtf_gene_key`, `gtf_subfeature` and
                `verbose`. As gffutils warns, pass the same inference options
                the database was created with.

        Returns:
            `self`, so calls can be chained.

        Raises:
            ReadOnlyError: The database was opened with `read_only=True`.
            DuplicateIDError: A new feature's id is taken and
                `merge_strategy="error"` (the default).
            TypeError: An unknown keyword, or an item that is neither a
                `Feature` nor a `ParsedFeature`.

        Example::

            introns = list(db.create_introns())
            db.update(introns)
        """
        from gffbase import _update
        from gffbase._options import IngestOptions

        self._require_writable("update")
        unknown = sorted(set(kwargs) - _update.UPDATE_KWARGS)
        if unknown:
            raise TypeError(f"update() got unexpected keyword argument(s): {unknown}")
        self._require_v2("update")
        options = IngestOptions(
            **kwargs,
            dialect=None if kwargs.get("force_dialect_check") else dict(self.dialect),
            mode=self.mode,
            validation=self.validation,
            on_error=self.on_error,
        )
        options.keep_spaces = self._keep_spaces
        path, cleanup = _update.source_path(data, options.from_string)
        if path is None:
            return self
        try:
            autoinc = dict(self.conn.execute("SELECT base, n FROM autoincrements").fetchall())
            stage = _update.stage(path, options, autoinc)
        finally:
            cleanup()
        if stage is None:
            return self
        # Before the transaction, so the index outlives a rollback.
        self._ensure_write_indexes()
        try:
            with self._write_transaction():
                _update.merge(self, stage, options)
                self._rebuild_closure()
                self._refresh_depth_meta()
                if options.resolved_mode.validation == VALIDATION_NCBI:
                    # A strict database promises it passes validation; an
                    # update must not quietly break that.
                    from gffbase.validate import validate_db

                    validate_db(self.conn, level="fast", raise_on_error=True)
        finally:
            stage.close()
        return self

    def _append_features(self, data: Iterable) -> FeatureDB:
        """Write features under the ids they already carry.

        gffutils' private `_insert` stores `feature.id` as it stands and adds
        no relations; `merge_all` depends on that, because it names each
        merged feature itself and links the components explicitly. `update()`
        derives ids from `id_spec` instead, so it cannot serve here.
        """
        self._require_writable("_insert")
        self._require_v2("_insert")
        from gffbase.feature import ParsedFeature
        from gffbase.ingest import _ArrowBatchBuilder

        # The builder stamps seqid_y (and bbox, when the R-tree is live)
        # inline from this map, and gives an unseen seqid the next band. Read
        # it from `seqid_map` rather than `_seqid_y_map`, which is only loaded
        # when there is an R-tree -- otherwise a new seqid was banded from
        # zero, on top of the first chromosome.
        seqid_map = dict(self.conn.execute("SELECT seqid, seqid_y FROM seqid_map").fetchall())
        known = set(seqid_map)
        builder = _ArrowBatchBuilder(seqid_map, has_spatial=bool(self._rtree_built))
        order = scalar_or(self.conn, "SELECT COALESCE(MAX(file_order), 0) FROM features", 0)

        for feat in data:
            if not isinstance(feat, Feature):
                raise TypeError(f"_insert() takes a Feature, not {type(feat).__name__}")
            order += 1
            blob = (
                feat._attributes_blob
                if feat._attributes_blob is not None
                else feat._format_attributes().encode("utf-8")
            )
            pairs = [(k, v, i) for k, vs in feat.attributes.items() for i, v in enumerate(vs)]
            pf = ParsedFeature(
                seqid=feat.seqid,
                source=feat.source,
                featuretype=feat.featuretype,
                start=feat.start,
                end=feat.end,
                score=feat.score,
                strand=feat.strand,
                frame=feat.frame,
                attributes_blob=blob,
                attributes_pairs=pairs,
                extra=list(feat.extra),
            )
            builder.append(feat.id or f"{feat.featuretype}_{order}", pf, order)
        with self._write_transaction():
            builder.flush_into(self.conn)
            new_bands = [(k, v) for k, v in seqid_map.items() if k not in known]
            if new_bands:
                self.conn.executemany(
                    "INSERT INTO seqid_map (seqid, seqid_y) VALUES (?, ?)", new_bands
                )
            if self._rtree_built:
                self._seqid_y_map = seqid_map
            # Rebuild from edges, then re-read the statistics the dispatcher
            # routes on -- an insert can introduce the first multipart feature.
            self._rebuild_closure()
            self._refresh_depth_meta()
        return self

    def add_relation(
        self, parent, child, level: int = 1, parent_func=None, child_func=None
    ) -> FeatureDB:
        """Link one parent to one child.

        `parent_func` / `child_func` receive `(parent, child)`, and whatever
        they RETURN is written back to the database. That is upstream's
        contract and the reason `assign_child` returns the child: the callback
        exists to edit an attribute (`Parent=`) that then has to be persisted.
        Previously the return value was discarded and nothing was written, so
        `child_func=assign_child` set an attribute on a throwaway object.

        A string id is resolved to a `Feature` first, so callbacks fire whether
        the caller passed objects or ids -- they used to be skipped silently
        for ids.

        A feature with several segments shows the attributes of its first. An
        attribute the callback sets or removes is set or removed on every
        segment, and the others stay as each segment has them. Its `start`,
        `end`, `score` and `frame` differ between segments, so changing one of
        them raises `ValueError`. Returning a feature the database does not
        have raises `FeatureNotFoundError`. Either way nothing is stored.
        """
        return self.add_relations(
            [(parent, child)], level=level, parent_func=parent_func, child_func=child_func
        )

    @_mutates
    def add_relations(self, pairs, level: int = 1, parent_func=None, child_func=None) -> FeatureDB:
        """`add_relation` for many pairs, with ONE closure rebuild.

        Deriving the closure costs a recursive CTE over every edge, so doing it
        per pair makes a bulk operation quadratic. `merge_all` links every
        component of every merged feature and is the caller that made this
        necessary.
        """
        self._require_writable("add_relations")
        if level != 1:
            # gffutils stores the level on the relation row. gffbase stores
            # direct edges only and derives every deeper level from them, so
            # a level-2 relation written here would read back as a direct
            # parent -- `children(level=1)` returning a grandchild. It was
            # accepted and ignored, which did exactly that.
            raise ValueError(
                f"add_relation(level={level!r}): gffbase stores direct parent-child "
                "relations and derives deeper levels from them. Add the relations "
                "between adjacent levels (level=1) instead."
            )
        pairs = list(pairs)
        if not pairs:
            return self

        edges: list[list[str]] = []
        touched: dict[str, Feature] = {}
        for parent, child in pairs:
            parent = self[parent] if isinstance(parent, str) else parent
            child = self[child] if isinstance(child, str) else child
            edges.append([_require_feature_id(parent), _require_feature_id(child)])
            if parent_func is not None:
                updated = parent_func(parent, child)
                if updated is not None:
                    touched[_require_feature_id(updated)] = updated
            if child_func is not None:
                updated = child_func(parent, child)
                if updated is not None:
                    touched[_require_feature_id(updated)] = updated

        if touched:
            # Before the transaction, so the index outlives a rollback.
            self._ensure_write_indexes()
        with self._write_transaction():
            self.conn.executemany("INSERT INTO edges(parent, child) VALUES (?, ?)", edges)
            for feature in touched.values():
                self._write_back(feature)
            self._rebuild_closure()
            self._refresh_depth_meta()
        return self

    @_mutates
    def _insert(self, feature: Feature) -> FeatureDB:
        """Write one NEW feature into the database.

        The oracle's private seam, reproduced because `merge_all` needs it and
        because a successor is expected to have an equivalent. Like the
        oracle's, it keeps `feature.id` and adds no relations.
        """
        return self._append_features([feature])

    def _write_back(self, feature: Feature) -> None:
        """Persist edits to a feature that is ALREADY in the database.

        `update()` appends, and `features.id` is a primary key, so it cannot
        stand in for this: re-inserting an existing feature is a constraint
        violation, not an update. Rewrites the scalar columns, replaces the
        long-form attribute rows, and refreshes the derived bbox so the R-tree
        cannot go stale behind the B-tree (INV-8).
        """
        fid = _require_feature_id(feature)
        extra = ", n_segments" if self._n_multipart else ""
        stored = fetch_one(
            self.conn, f"SELECT {_SELECT_FEATURE}{extra} FROM features WHERE id = ?", [fid]
        )
        if stored is None:
            # The UPDATE below would match nothing, and the INSERT after it
            # would leave attribute rows that belong to no feature.
            raise FeatureNotFoundError(fid)
        self._ensure_write_indexes()
        if extra and stored[-1] > 1:
            blob = self._write_back_segments(feature, stored[:-1])
        else:
            blob = feature._format_attributes().encode("utf-8")
            self.conn.execute("DELETE FROM attributes WHERE feature_id = ?", [fid])
            rows = [
                [fid, key, value, idx]
                for key, values in feature.attributes.items()
                for idx, value in enumerate(values)
            ]
            if rows:
                self.conn.executemany(
                    "INSERT INTO attributes(feature_id, key, value, idx) VALUES (?, ?, ?, ?)", rows
                )
        self.conn.execute(
            'UPDATE features SET seqid = ?, source = ?, featuretype = ?, start = ?, "end" = ?, '
            "score = ?, strand = ?, frame = ?, attributes_blob = ? WHERE id = ?",
            [
                feature.seqid,
                feature.source,
                feature.featuretype,
                feature.start,
                feature.end,
                feature.score,
                feature.strand,
                feature.frame,
                blob,
                fid,
            ],
        )
        if feature.seqid != stored[1]:
            self._move_to_sequence(fid, feature.seqid)
        if self._rtree_built:
            self.conn.execute(
                'UPDATE features SET bbox = CASE WHEN start IS NULL OR "end" IS NULL THEN NULL '
                'ELSE ST_MakeEnvelope(start, seqid_y, "end", seqid_y + 1) END WHERE id = ?',
                [fid],
            )

    def _write_back_segments(self, feature: Feature, row) -> bytes:
        """Carry the edits to a multipart feature over to its segments, and
        return the column 9 to store on the feature: segment 0's.

        `feature.attributes` are segment 0's, so storing them as they are would
        lose what the other segments have of their own. The edit is what
        differs from the stored `row`, and that is applied to each segment.
        """
        fid = feature.id
        parts = self.conn.execute(
            'SELECT feature_id, seg_idx, start, "end", score, frame, '
            "attributes_blob, extra_blob, file_order "
            "FROM segments WHERE feature_id = ? ORDER BY seg_idx",
            [fid],
        ).fetchall()
        stored = self._build_feature(row, parts)
        for column in ("start", "end", "score", "frame"):
            if getattr(feature, column) != getattr(stored, column):
                raise ValueError(
                    f"add_relation() cannot change the {column} of {fid!r}, which has "
                    f"{len(parts)} segments, each with its own."
                )
        # From `items()`, whose values are lists whatever `always_return_list` is.
        old, new = dict(stored.attributes.items()), dict(feature.attributes.items())
        changed = {key: values for key, values in new.items() if old.get(key) != values}
        removed = [key for key in old if key not in new]
        if not changed and not removed:
            return bytes(row[9])

        blobs = []
        for segment in stored.segments:
            for key in removed:
                segment.attributes.pop(key, None)
            for key, values in changed.items():
                segment.attributes[key] = list(values)
            blobs.append(segment._format_attributes().encode("utf-8"))
        self.conn.executemany(
            "UPDATE segments SET attributes_blob = ?, attrs_same_as_seg0 = ? "
            "WHERE feature_id = ? AND seg_idx = ?",
            [[blob, blob == blobs[0], fid, i] for i, blob in enumerate(blobs)],
        )
        self.conn.execute("DELETE FROM attributes WHERE feature_id = ?", [fid])
        rows = [
            [fid, key, value, idx, i]
            for i, segment in enumerate(stored.segments)
            if i == 0 or blobs[i] != blobs[0]
            for key, values in segment.attributes.items()
            for idx, value in enumerate(values)
        ]
        if rows:
            self.conn.executemany(
                "INSERT INTO attributes(feature_id, key, value, idx, seg_idx) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        return blobs[0]

    def _move_to_sequence(self, fid: str, seqid: str) -> None:
        """File a feature under the band of `seqid`, giving a sequence the
        database has not seen the next one, as ingest does."""
        band = scalar_or(self.conn, "SELECT seqid_y FROM seqid_map WHERE seqid = ?", None, [seqid])
        if band is None:
            band = scalar(self.conn, "SELECT COALESCE(MAX(seqid_y), -1) + 1 FROM seqid_map")
            self.conn.execute("INSERT INTO seqid_map (seqid, seqid_y) VALUES (?, ?)", [seqid, band])
        if self._rtree_built:
            self._seqid_y_map[seqid] = int(band)
        self.conn.execute("UPDATE features SET seqid_y = ? WHERE id = ?", [band, fid])
        if self._n_multipart:
            self.conn.execute("UPDATE segments SET seqid_y = ? WHERE feature_id = ?", [band, fid])

    @staticmethod
    def _coerce_ids(features) -> list[str]:
        if isinstance(features, str):
            return [features]
        if isinstance(features, Feature):
            return [_require_feature_id(features)]
        if isinstance(features, FeatureDB):
            return [_require_feature_id(f) for f in features.all_features()]
        out: list[str] = []
        for f in features:
            if isinstance(f, str):
                out.append(f)
            elif isinstance(f, Feature):
                out.append(_require_feature_id(f))
        return out

    # ------------------------------------------------------------------
    # Synthesis / convenience
    # ------------------------------------------------------------------

    def interfeatures(
        self,
        features,
        new_featuretype=None,
        merge_attributes: bool = True,
        numeric_sort: bool = False,
        dialect=None,
        attribute_func=None,
        update_attributes=None,
    ):
        """The gaps between consecutive features.

        `attribute_func` takes ONE argument -- an attribute mapping -- and
        returns one, matching the oracle. It is applied to each neighbour's
        attributes *before* they are merged, not to the merged result. The
        previous three-argument `(prev, cur, attrs)` form meant any gffutils
        caller passing a callback got a `TypeError`.
        """
        from gffbase.helpers import merge_attributes as _merge_attrs

        if attribute_func is None:

            def attribute_func(a):
                return a

        feats = _with_coordinates(features)
        last = None
        for cur in feats:
            if last is None:
                last = cur
                continue
            if cur.seqid != last.seqid:
                # A gap between two different sequences is not a gap. Without
                # this the pair produced a feature spanning nothing, stamped
                # with the previous sequence's name.
                last = cur
                continue

            new_start = last.end + 1
            new_end = cur.start - 1
            if new_end < new_start:
                last = cur
                continue

            if merge_attributes:
                attrs = _merge_attrs(
                    attribute_func(dict(last.attributes)),
                    attribute_func(dict(cur.attributes)),
                    numeric_sort=numeric_sort,
                )
            else:
                attrs = {}
            if update_attributes:
                attrs.update(update_attributes)

            # A feature may not carry several IDs, so a merged pair's two IDs
            # become one hyphenated id rather than a multi-valued attribute.
            if len(attrs.get("ID", [])) > 1:
                attrs["ID"] = ["-".join(attrs["ID"])]

            yield Feature(
                seqid=last.seqid,
                source=self.derived_source,
                featuretype=(
                    new_featuretype
                    if new_featuretype is not None
                    else f"inter_{last.featuretype}_{cur.featuretype}"
                ),
                start=new_start,
                end=new_end,
                score=".",
                # Where the flanks disagree the gap has no orientation. This
                # used to inherit the left flank's strand unconditionally.
                strand=cur.strand if last.strand == cur.strand else ".",
                attributes=attrs,
                dialect=dialect or self.dialect,
            )
            last = cur

    @property
    def derived_source(self) -> str:
        """`source` for features this database derives rather than reads.

        `gffutils_derived` under compat so ported scripts that filter on it
        keep working; `gffbase_derived` under strict, which reports honest
        provenance.
        """
        return DERIVED_SOURCE.get(self.mode, DERIVED_SOURCE[MODE_COMPAT])

    def merge(self, features, merge_criteria=None, multiline: bool = False):
        """Collapse runs of features that satisfy every criterion.

        Consumes `features` **in the order given**. That is the oracle's
        contract and it matters: `merge_all` supplies a specific
        `merge_order`, and re-sorting here (which this used to do) silently
        discarded it.

        A feature that merged with nothing is yielded unchanged with
        `children` set to `no_children`, so a caller can tell a real merge from
        a pass-through by truthiness. `merge_all` depends on exactly that.
        """
        from gffbase import merge_criteria as mc

        if merge_criteria is None:
            merge_criteria = (mc.seqid, mc.overlap_end_inclusive, mc.strand, mc.feature_type)
        elif not isinstance(merge_criteria, list | tuple):
            merge_criteria = [merge_criteria]

        accum: Feature | None = None
        components: list[Feature] = []

        for f in _with_coordinates(features):
            if accum is None:
                # A feature that fails its own criteria can never merge with
                # anything, so pass it straight through rather than opening a
                # run with it. Without this pre-pass such a feature was
                # silently accumulated into the next run.
                if all(pred(f, f, components) for pred in merge_criteria):
                    accum, components = f, [f]
                else:
                    yield _finalize_merge(f, no_children)
                continue

            if not components:
                # `accum` came from a previous run's tail and has not been
                # checked against its own criteria yet.
                if all(pred(accum, accum, components) for pred in merge_criteria):
                    components.append(accum)
                else:
                    yield _finalize_merge(accum, no_children)
                    accum = f
                    continue

            if not all(pred(accum, f, components) for pred in merge_criteria):
                yield _finalize_merge(accum, components)
                accum, components = f, []
                continue

            if len(components) == 1:
                # About to merge for real, so stop mutating the caller's
                # feature and take a copy with an identity of its own.
                accum = self._clone_for_merge(accum)
                new_id = self._next_autoincrement_id(accum.featuretype)
                accum.id = new_id
                accum.attributes["ID"] = new_id
            components.append(f)

            # Ambiguity flags: where the components disagree, say so rather
            # than silently keeping the first one's value.
            if f.seqid not in accum.seqid.split(","):
                accum.seqid += "," + f.seqid
            if f.strand != accum.strand:
                accum.strand = "."
            if f.frame != accum.frame:
                accum.frame = "."
            if f.featuretype != accum.featuretype:
                accum.featuretype = "sequence_feature"
            # Both ends, not just the far one: with a caller-chosen
            # `merge_order` the run is not necessarily start-sorted, and only
            # extending `end` quietly truncated the merged feature.
            if f.start < accum.start:
                accum.start = f.start
            if f.end > accum.end:
                accum.end = f.end

        if accum is not None:
            yield _finalize_merge(accum, components)

    def _next_autoincrement_id(self, featuretype: str) -> str:
        """`<featuretype>_<n>`, the oracle's scheme for a synthesized id.

        Counters live in the `autoincrements` table so that ids stay unique
        across sessions -- an in-memory counter would restart at 1 on reopen
        and collide with what a previous run wrote.
        """
        n = scalar_or(self.conn, "SELECT n FROM autoincrements WHERE base = ?", 0, [featuretype])
        while True:
            n += 1
            candidate = f"{featuretype}_{n}"
            if not self.__contains__(candidate):
                break
        self.conn.execute(
            "INSERT OR REPLACE INTO autoincrements(base, n) VALUES (?, ?)", [featuretype, n]
        )
        return candidate

    @staticmethod
    def _clone_for_merge(f: Feature) -> Feature:
        return Feature(
            seqid=f.seqid,
            source=f.source,
            featuretype=f.featuretype,
            start=f.start,
            end=f.end,
            score=f.score,
            strand=f.strand,
            frame=f.frame,
            attributes={k: list(v) for k, v in f.attributes.items()},
            dialect=f.dialect,
        )

    def merge_all(
        self,
        merge_order=("seqid", "featuretype", "strand", "start"),
        merge_criteria=None,
        featuretypes_groups=(None,),
        exclude_components: bool = False,
    ) -> list[Feature]:
        """Merge everything in the database and **write the results back**.

        Three things were wrong here and all three were silent. The method
        returned every input feature including ones that merged with nothing,
        so a caller could not tell what had actually been merged; it persisted
        nothing, despite documenting that "the resulting records are added to
        the database"; and it accepted `exclude_components` and ignored it, so
        asking for the components to be removed did nothing at all.
        """
        if not len(featuretypes_groups):
            # An empty tuple used to mean "merge nothing" and return []. The
            # oracle reads it as "no featuretype filter".
            featuretypes_groups = (None,)

        result: list[Feature] = []
        for group in featuretypes_groups:
            merged_in_group = [
                merged
                for merged in self.merge(
                    self.all_features(featuretype=group, order_by=merge_order),
                    merge_criteria=merge_criteria,
                )
                if merged.children
            ]
            # One batched append, not `_insert` per feature. `_insert`
            # delegates to `_append_features`, which ends by rebuilding the
            # transitive closure -- a DELETE plus a recursive CTE over the
            # whole `edges` table -- and re-reading the corpus depth
            # statistics. Doing that once per merged feature made `merge_all`
            # O(n_merged x full closure rebuild).
            #
            # The `add_relations` call a few lines below already avoids
            # exactly this, and says so; the insert loop above it did not.
            if merged_in_group:
                self._append_features(merged_in_group)
                result.extend(merged_in_group)

            if exclude_components:
                self.delete(
                    [c for merged in merged_in_group for c in merged.children],
                    make_backup=False,
                )
            else:
                # One batched call, not one per child: `add_relation` re-derives
                # the closure each time, so the oracle's per-child loop would
                # make this O(children x full rebuild).
                self.add_relations(
                    [(merged, child) for merged in merged_in_group for child in merged.children],
                    level=1,
                    child_func=assign_child,
                )
        return result

    def create_introns(
        self,
        exon_featuretype: str = "exon",
        grandparent_featuretype: str | None = "gene",
        parent_featuretype: str | None = None,
        new_featuretype: str = "intron",
        merge_attributes: bool = True,
        numeric_sort: bool = False,
    ) -> Iterator[Feature]:
        """Introns, computed **per transcript**.

        `grandparent_featuretype="gene"` descends one level first and computes
        the gaps within each transcript separately. Treating the gene as the
        direct anchor -- which this used to do -- pools the exons of every
        isoform into one sorted list, so the "introns" of a multi-isoform gene
        were computed across transcript boundaries and were not introns of
        anything.
        """
        for anchor in self._exon_anchors(grandparent_featuretype, parent_featuretype):
            exons = self.children(anchor, level=1, featuretype=exon_featuretype, order_by="start")
            yield from self.interfeatures(
                exons,
                new_featuretype=new_featuretype,
                merge_attributes=merge_attributes,
                numeric_sort=numeric_sort,
                dialect=self.dialect,
            )

    def _exon_anchors(self, grandparent_featuretype, parent_featuretype) -> Iterator[Feature]:
        """The features whose direct exon children form one transcript.

        Shared by `create_introns` and `create_splice_sites` so the two cannot
        drift apart on the grouping question.
        """
        if bool(grandparent_featuretype) == bool(parent_featuretype):
            raise ValueError(
                "exactly one of `grandparent_featuretype` or `parent_featuretype` "
                "should be provided"
            )
        if grandparent_featuretype:
            for gene in self.features_of_type(grandparent_featuretype):
                yield from self.children(gene, level=1)
        else:
            yield from self.features_of_type(parent_featuretype)

    def create_splice_sites(
        self,
        exon_featuretype: str = "exon",
        grandparent_featuretype: str | None = "gene",
        parent_featuretype: str | None = None,
        merge_attributes: bool = True,
        numeric_sort: bool = False,
    ) -> Iterator[Feature]:
        """The two-base splice sites flanking each intron.

        A splice site is a dinucleotide -- GT at the donor, AG at the acceptor
        -- so these are 2 bp features, not the 1 bp ones this used to emit.
        They are typed by their position in the transcript rather than in the
        genome, so the left site of a minus-strand transcript is its 3' site.

        Emission order is every left site, then every right site, matching the
        oracle; the intron's merged attributes are carried through with the ID
        prefixed by the featuretype so the two sites of one intron differ.
        """
        for side in ("left", "right"):
            for anchor in self._exon_anchors(grandparent_featuretype, parent_featuretype):
                exons = self.children(
                    anchor, level=1, featuretype=exon_featuretype, order_by="start"
                )
                if anchor.strand == "+":
                    featuretype = (
                        "five_prime_cis_splice_site"
                        if side == "left"
                        else "three_prime_cis_splice_site"
                    )
                elif anchor.strand == "-":
                    featuretype = (
                        "three_prime_cis_splice_site"
                        if side == "left"
                        else "five_prime_cis_splice_site"
                    )
                else:
                    # No orientation, so neither end is 5' or 3'.
                    featuretype = "splice_site"

                for site in self.interfeatures(
                    exons,
                    new_featuretype=featuretype,
                    merge_attributes=merge_attributes,
                    numeric_sort=numeric_sort,
                    dialect=self.dialect,
                ):
                    if side == "left":
                        site.end = site.start + 1
                    else:
                        site.start = site.end - 1
                    if site.attributes.get("ID"):
                        site.attributes["ID"] = [f"{featuretype}_{site.attributes['ID'][0]}"]
                    yield site

    def children_bp(
        self,
        feature: FeatureLike,
        child_featuretype: str = "exon",
        merge: bool = False,
        merge_criteria: Sequence | None = None,
        **kwargs,
    ) -> int:
        """Total base pairs covered by a feature's children.

        Args:
            feature: The parent, as an id or a `Feature`.
            child_featuretype: Which children to measure.
            merge: Merge overlapping children first, so shared bases are
                counted once. Without it, overlapping children double-count.
            merge_criteria: Predicates controlling what may merge; see
                `gffbase.merge_criteria`. Defaults to same seqid, strand and
                featuretype with inclusive overlap.

        Returns:
            The summed length in base pairs.

        Raises:
            ValueError: The removed `ignore_strand` argument was passed.
            TypeError: Any other unexpected keyword argument.

        Example::

            db.children_bp("transcript_1", child_featuretype="exon", merge=True)
        """
        if kwargs:
            # Accepting and ignoring these was worse than refusing them:
            # `ignore_strand` was removed upstream precisely because it gave
            # the wrong answer, and silently dropping it returns a number that
            # looks right.
            if "ignore_strand" in kwargs:
                raise ValueError(
                    "'ignore_strand' has been deprecated; please use merge_criteria to "
                    "control how features should be merged. E.g., leave out the mc.strand "
                    "criteria to ignore strand."
                )
            raise TypeError(f"children_bp() got unexpected keyword arguments {list(kwargs)}")

        kids = self.children(feature, featuretype=child_featuretype, order_by="start")
        if merge:
            kids = self.merge(kids, merge_criteria=merge_criteria)
        total = 0
        for k in kids:
            if k.start is not None and k.end is not None:
                total += k.end - k.start + 1
        return total

    def bed12(
        self,
        feature: FeatureLike,
        block_featuretype: Sequence[str] = ("exon",),
        thick_featuretype: Sequence[str] = ("CDS",),
        thin_featuretype: Sequence[str] | None = None,
        name_field: str = "ID",
        color: str | None = None,
    ) -> str:
        """Render a feature and its children as one BED12 line.

        Args:
            feature: The parent, as an id or a `Feature`.
            block_featuretype: Child types that become BED blocks (exons).
            thick_featuretype: Child types that define the thick region
                (coding sequence): it runs from the first one's start to the
                last one's end.
            thin_featuretype: Child types that define the thin region
                (untranslated sequence), in place of `thick_featuretype`,
                which must then be None. The thick region is then the block
                bases that none of them covers.
            name_field: Attribute used for BED column 4; `.` when the
                feature has no such attribute.
            color: RGB string for column 9, e.g. `"255,0,0"`.

        Returns:
            A tab-separated BED12 line, without a trailing newline.

        Raises:
            ValueError: Both `thick_featuretype` and `thin_featuretype` were
                given, the feature has no coordinates, or its blocks do not
                start at its start and end at its end.

        Note:
            A feature with no thick children, or no thin ones, is emitted as
            entirely thick. One whose thin children cover every block has no
            thick part: thickStart and thickEnd are both chromStart.
            `blockSizes` and `blockStarts` carry no trailing comma.

        Example::

            print(db.bed12("transcript_1"))
        """
        if thick_featuretype and thin_featuretype:
            raise ValueError("Can only specify one of `thick_featuretype` or `thin_featuretype`")
        if isinstance(feature, str):
            feature = self[feature]
        # Ordered by start in SQL, whose tiebreak is file order -- the oracle's
        # order for two blocks sharing a start. A Python sort on
        # `(start, end)` put the shorter of two such exons first, and the
        # BED12 block lists came out in a different order from gffutils'.
        blocks = _with_coordinates(
            self.children(feature, featuretype=list(block_featuretype), order_by="start")
        )
        if feature.start is None or feature.end is None:
            raise ValueError(
                f"cannot build a BED12 record for {feature.id!r}: "
                "feature has no start/end coordinates"
            )
        chrom_start = feature.start - 1
        chrom_end = feature.end

        # BED12 requires blockCount to equal the number of entries in
        # blockSizes and blockStarts, so a block with missing coordinates has
        # to drop out of all three together, not just the two lists --
        # `_with_coordinates` above drops it.
        sized = [(b.start, b.end) for b in blocks]
        if not sized:
            # A feature with no block children is one block: itself.
            sized = [(feature.start, feature.end)]
        # The blocks must span the feature. BED12's blockStarts are offsets
        # from chromStart and the last block has to reach chromEnd, so a
        # feature whose children do not span it produces a structurally
        # invalid line -- one that names a range it does not cover.
        #
        # gffutils refuses this ("Start of first exon (%s) does not match start
        # of feature (%s)"), and it is right to: the usual cause is asking for
        # a `block_featuretype` the feature does not have all of, and silently
        # emitting a wrong line sends it downstream into a genome browser.
        first_start, last_end = sized[0][0], sized[-1][1]
        if first_start != feature.start:
            raise ValueError(
                f"Start of first exon ({first_start}) does not match start of "
                f"feature ({feature.start})"
            )
        if last_end != feature.end:
            raise ValueError(
                f"End of last exon ({last_end}) does not match end of feature ({feature.end})"
            )

        if thin_featuretype:
            # The caller names the untranslated parts, so the thick span is
            # the block bases none of them covers. gffutils documents a
            # shortcut instead -- thickStart at the first thin row's end,
            # thickEnd before the last one's start -- which holds only with
            # one thin row at each end: a UTR on one side only gave an
            # inverted span, and a UTR split across exons, a row per exon in
            # a GTF, put the span in the wrong place. Subtracting segments
            # rather than spans keeps a fused UTR exact whatever its shape.
            thin = _with_coordinates(
                self.children(feature, featuretype=list(thin_featuretype), order_by="start")
            )
            if thin:
                untranslated = [
                    (s.start, s.end) for f in thin for s in _with_coordinates(f.segments)
                ]
                coding = _uncovered(sized, untranslated)
                if coding:
                    thick_start = min(s for s, _ in coding) - 1
                    thick_end = max(e for _, e in coding)
                else:
                    # Every block base is thin. UCSC's BED definition: "When
                    # there is no thick part, thickStart and thickEnd are
                    # usually set to the chromStart position."
                    thick_start = thick_end = chrom_start
            else:
                thick_start, thick_end = feature.start, feature.end
        else:
            thick = _with_coordinates(
                self.children(feature, featuretype=list(thick_featuretype), order_by="start")
            )
            if thick:
                thick_start, thick_end = thick[0].start - 1, thick[-1].end
            else:
                # No CDS: the oracle marks the whole feature thick, using its
                # 1-based start. Collapsing both to `chrom_start` -- which this
                # did -- renders an entirely thin feature, the opposite claim.
                thick_start, thick_end = feature.start, feature.end

        try:
            name_value = feature.attributes[name_field][0]
        except (KeyError, IndexError):
            name_value = "."
        score = feature.score if feature.score not in (".", "") else "0"
        # `.` is a legal BED strand and means "unstranded". Rewriting it to `+`
        # asserts an orientation the source did not have.
        strand = feature.strand if feature.strand in ("+", "-") else "."
        rgb = (color or "0,0,0").replace(" ", "").strip()
        block_count = len(sized)
        # No trailing comma. UCSC tolerates one, but the oracle emits none and
        # a differential comparison sees every line as different.
        block_sizes = ",".join(str(end - start + 1) for start, end in sized)
        block_starts = ",".join(str((start - 1) - chrom_start) for start, _end in sized)
        return "\t".join(
            str(x)
            for x in (
                feature.seqid,
                chrom_start,
                chrom_end,
                name_value,
                score,
                strand,
                thick_start,
                thick_end,
                rgb,
                block_count,
                block_sizes,
                block_starts,
            )
        )

    def iter_by_parent_childs(
        self,
        featuretype: str = "gene",
        level: int | None = None,
        order_by: str | None = None,
        reverse: bool = False,
        completely_within: bool = False,
    ) -> Iterator[list[Feature]]:
        """Group the database by parent, yielding one list per parent.

        Args:
            featuretype: The parent featuretype to group by.
            level: How deep to collect children. `None` takes the whole
                subtree; `1` takes direct children only.
            order_by: Column to sort parents by -- see `all_features`.
            reverse: Sort parents descending.
            completely_within: Passed through to the child query.

        Yields:
            A list per parent, the parent first followed by its children.

        Example::

            for group in db.iter_by_parent_childs("gene"):
                gene, children = group[0], group[1:]
        """
        for parent in self.features_of_type(featuretype, order_by=order_by, reverse=reverse):
            kids = list(
                self.children(
                    parent,
                    level=level,
                    order_by=order_by,
                    reverse=reverse,
                    completely_within=completely_within,
                )
            )
            yield [parent, *kids]

    # ------------------------------------------------------------------
    # Escape hatch + maintenance
    # ------------------------------------------------------------------

    def attribute_search(self, text: str, featuretype=None) -> Iterator[Feature]:
        """Features with an attribute VALUE matching `text`, case-insensitively.

        `text` is SQL `LIKE` syntax, so `%` and `_` are wildcards; a bare
        string matches as a substring, which is what a caller searching for an
        accession expects.

        gffutils' CLI calls `db.attribute_search(...)`, but no such method
        exists anywhere in gffutils -- only in that call site and in an
        obsolete test file -- so `gffutils-cli search` raises `AttributeError`
        on every invocation. This is a working implementation rather than a
        port of one.

        The search is over the long-form `attributes` table, not over the raw
        column-9 blob, so it matches DECODED values: searching for `a;b` finds
        a feature whose source said `a%3Bb`.
        """
        pattern = text if any(ch in text for ch in "%_") else f"%{text}%"
        params: list = [pattern]
        clause = ""
        if featuretype:
            if isinstance(featuretype, str):
                clause = " AND f.featuretype = ?"
                params.append(featuretype)
            else:
                types = list(featuretype)
                clause = f" AND f.featuretype IN ({','.join('?' * len(types))})"
                params.extend(types)

        sql = (
            f"SELECT {self._select_feature_aliased('f')} FROM features f "
            "WHERE EXISTS (SELECT 1 FROM attributes a WHERE a.feature_id = f.id "
            f"AND lower(a.value) LIKE lower(?)){clause} ORDER BY f.file_order"
        )
        yield from self._yield_features(sql, params)

    @_mutates
    def execute(self, query: str):
        """Execute arbitrary SQL. Returns DuckDB's relation cursor.
        SQLite-style queries against ``features_compat`` and ``relations_compat``
        views are supported; see ``compat_views.sql``.

        Deliberately NOT guarded against ``read_only``: this is the escape
        hatch, the SQL is the caller's, and DuckDB's own refusal names the
        statement it rejected, which is more use here than a generic message
        from us.
        """
        self._require_open("execute")
        return self.conn.execute(query.rstrip(";"))

    @_mutates
    def analyze(self) -> None:
        """Refresh DuckDB's planner statistics for this database.

        Worth running once after a large `update()`; the planner otherwise
        keeps costing queries against the shape the database had at ingest.

        Raises:
            ReadOnlyError: The database was opened with `read_only=True`.
        """
        # ANALYZE writes statistics into the database, so it is a mutation.
        self._require_writable("analyze")
        self.conn.execute("ANALYZE")
        self._analyzed_flag = True

    def set_pragmas(self, pragmas: dict) -> None:
        """Apply DuckDB settings, ignoring pragmas that only SQLite has.

        Legacy callers pass `constants.default_pragmas` -- `synchronous`,
        `journal_mode`, `main.page_size`, `main.cache_size` -- none of which
        DuckDB has. Those are skipped, which is what makes a gffutils script
        run here unchanged.

        Both the name and the value used to be interpolated straight into the
        statement, and the whole loop body sat inside `except duckdb.Error:
        continue`. DuckDB executes trailing statements, so

            db.set_pragmas({"threads": "1; DROP TABLE attributes"})

        dropped the table -- and because the exception was swallowed, a
        payload that *failed* was silent too. Names are now matched against
        DuckDB's own settings catalog and values rendered as SQL literals, so
        nothing a caller supplies reaches the parser as syntax.

        Matching the live catalog rather than a hardcoded list means the check
        tracks whatever DuckDB build is installed, instead of going stale and
        rejecting settings a newer version added.
        """
        apply_settings(self.conn, pragmas)

    # ------------------------------------------------------------------
    # Internal: row → Feature streaming
    # ------------------------------------------------------------------

    #: Rows pulled from DuckDB per round trip, and the boundary at which
    #: segments are prefetched.
    _CHUNK = 10_000

    #: Finished stream cursors kept open for reuse (see `_yield_features`).
    _MAX_IDLE_CURSORS = 4

    def _segment_cursor(self):
        """A cursor of our own for segment prefetches.

        A DuckDB connection holds ONE result set: running a query on it
        discards whatever the previous `execute` was still streaming. So
        prefetching segments on `self.conn` in the middle of `_yield_features`
        silently truncated iteration at the first chunk boundary -- the
        FlyBase 50k corpus came back as 10 069 lines instead of 49 981, and
        nothing raised. `cursor()` gives an independent connection to the same
        database, so the two queries no longer interfere.
        """
        # Guarded so a post-close call fails with a name and a remedy rather
        # than resurrecting a cursor on a connection that is already gone.
        self._require_open("query")
        if self._seg_cursor is None:
            self._seg_cursor = self.conn.cursor()
        return self._seg_cursor

    # ------------------------------------------------------------------
    # Automatic prefetch
    # ------------------------------------------------------------------

    #: Whether relation calls and `db[id]` may be answered from a prefetch.
    #: Tests turn it off to compare; nothing else should.
    _PREFETCH = True
    #: Anchors in the first window, and the most in any.
    _WINDOW_FIRST = 32
    _WINDOW_MAX = 1024

    def _enter_chunk(self, ids: list[str], previous: _Chunk | None, orders: list) -> _Chunk:
        """Record a stream's newly fetched chunk as live, retiring its last."""
        self._leave_chunk(previous)
        chunk = _Chunk(ids, orders)
        live = self._live
        for fid in ids:
            live[fid] = chunk
        return chunk

    def _leave_chunk(self, chunk: _Chunk | None) -> None:
        if chunk is None:
            return
        live = self._live
        for fid in chunk.ids:
            if live.get(fid) is chunk:
                del live[fid]
        for window in chunk.windows.values():
            self._leave_chunk(window.child)
        chunk.windows.clear()

    def _yield_rows(self, rows) -> Iterator[Feature]:
        """Features from prefetched rows. (They are already live: the window
        that answered registered all of its answers.)"""
        for row in rows:
            self._require_stream_open()
            yield self._build_feature(row)

    def _prefetch_allowed(self) -> bool:
        return self._PREFETCH and not self._writing and not self._n_multipart and not self._v1_shim

    def _from_window(self, target_id: str, key: tuple, fetch) -> list | None:
        """`target_id`'s answer from a prefetched window, fetching one if
        needed; None when the id is in no live chunk.

        A window covers the anchors from `target_id` on in its chunk. Windows
        grow while they are used and shrink when they are not, so a sparse
        loop -- one call per thousand genes -- does not pay for neighbours it
        never asks about.
        """
        chunk = self._live.get(target_id)
        if chunk is None:
            return None
        window = chunk.windows.get(key)
        if window is None or window.epoch != self._epoch or target_id not in window.rows:
            if window is None or window.epoch != self._epoch:
                # A new chunk starts where the last one of this shape left
                # off: the chunk inside a nested loop is replaced every time
                # the outer window moves, and restarting at the first size
                # kept its windows small for good.
                size = self._window_size.get(key, self._WINDOW_FIRST)
            elif window.hits * 4 < window.size:
                size = max(8, window.size // 4)
            else:
                size = min(self._WINDOW_MAX, window.size * 2)
            self._window_size[key] = size
            start = chunk.pos[target_id]
            stop = min(start + size, len(chunk.ids))
            rows = fetch(chunk.ids[start:stop], chunk.span(start, stop))
            if window is not None:
                self._leave_chunk(window.child)
            if key[0] == "getitem":
                child = None
            else:
                answered = [row for anchor_rows in rows.values() for row in anchor_rows]
                child = self._enter_chunk(
                    [r[0] for r in answered], None, [r[_FILE_ORDER] for r in answered]
                )
            window = _Window(self._epoch, size, rows, child)
            chunk.windows[key] = window
        window.hits += 1
        return window.rows[target_id]

    #: The share of a file_order span that must be wanted rows before the
    #: span is scanned rather than its rows looked up one by one.
    _SPAN_DENSITY = 0.2

    def _prefetch_relatives(self, anchors, direction, level, featuretype, span=None) -> dict:
        """anchor -> its relation rows, for many anchors in few queries, in
        exactly the order and multiplicity the per-call path returns."""
        if direction == "children":
            edge_cols, closure_cols = ("parent", "child"), ("ancestor", "descendant")
        else:
            edge_cols, closure_cols = ("child", "parent"), ("descendant", "ancestor")
        ph = ",".join("?" * len(anchors))
        if level == 1:
            pairs = self.conn.execute(
                f"SELECT {edge_cols[0]}, {edge_cols[1]} FROM edges WHERE {edge_cols[0]} IN ({ph})",
                list(anchors),
            ).fetchall()
        else:
            pairs = [
                (a, r)
                for a, r, depth in self.conn.execute(
                    f"SELECT {closure_cols[0]}, {closure_cols[1]}, depth FROM closure "
                    f"WHERE {closure_cols[0]} IN ({ph})",
                    list(anchors),
                ).fetchall()
                if level is None or depth == level
            ]
        owners: dict[str, list[str]] = {}
        for anchor, rel in dict.fromkeys(pairs):
            owners.setdefault(rel, []).append(anchor)
        out: dict[str, list] = {a: [] for a in anchors}
        if direction == "children" and span is not None and owners:
            rows = self._rows_by_span(owners, span, featuretype)
        else:
            rows = self._rows_by_ids(list(owners), featuretype)
        for row in rows:
            for anchor in owners[row[0]]:
                out[anchor].append(row)
        return out

    def _rows_by_span(self, wanted: dict, span: tuple[int, int], featuretype) -> list:
        """The rows of `wanted` ids, reading the file_order `span` in one pass
        when they fill enough of it.

        A row fetched by id is a random read of every column -- 50 us on
        GENCODE, most of it the attribute blob -- while a scan of a file_order
        range reads rows in stored order at a few us each: a window of 1,024
        transcripts' exons, 19,670 rows, took 1,018 ms by id and 68 ms by
        span. Ids the span does not hold are looked up by id.
        """
        lo, hi = span
        if len(wanted) < self._SPAN_DENSITY * (hi - lo + 1):
            return self._rows_by_ids(list(wanted), featuretype)
        sql = (
            f"SELECT {self._select_feature_aliased('f')} FROM features f "
            "WHERE f.file_order BETWEEN ? AND ?"
        )
        rows = [r for r in self.conn.execute(sql, [lo, hi]).fetchall() if r[0] in wanted]
        # The featuretype applies after the id match, not in the scan: a
        # wanted row of another type is in the span, not missing from it, and
        # asking for it by id again cost more than the scan (GENCODE: 11,692
        # CDS and UTR rows re-read for a window of exons).
        found = {r[0] for r in rows}
        missing = [fid for fid in wanted if fid not in found]
        if featuretype is not None:
            types = {featuretype} if isinstance(featuretype, str) else set(featuretype)
            rows = [r for r in rows if r[_FEATURETYPE] in types]
        if missing:
            rows.extend(self._rows_by_ids(missing, featuretype))
        rows.sort(key=lambda r: (r[_FILE_ORDER] is None, r[_FILE_ORDER], r[0]))
        return rows

    def _rows_by_ids(self, ids: list[str], featuretype=None) -> list:
        """Feature rows for these ids -- only those of `featuretype`, if
        given -- in the order the per-call path returns them.

        In groups of `_ID_GROUP`, each an index lookup. With a featuretype,
        a narrow first pass picks the ids that match, so the attribute blob
        -- the costly column to fetch by row -- is read only for rows that
        are returned (a transcript's exons, not its CDS and UTRs too).
        """
        rows: list = []
        for start in range(0, len(ids), self._ID_GROUP):
            group = ids[start : start + self._ID_GROUP]
            if featuretype is not None:
                where, params = self._featuretype_filter(featuretype, qualifier="m")
                group = [
                    r[0]
                    for r in self.conn.execute(
                        "WITH m AS MATERIALIZED (SELECT id, featuretype FROM features "
                        f"WHERE id IN ({','.join('?' * len(group))})) "
                        f"SELECT id FROM m WHERE {' AND '.join(where)}",
                        group + params,
                    ).fetchall()
                ]
                if not group:
                    continue
            sql, params = self._features_by_ids_sql(group, None, None, False, None, False)
            rows.extend(self.conn.execute(sql, params).fetchall())
        if len(ids) > self._ID_GROUP:
            # Each group came back ordered; order their union the same way
            # (`ORDER BY file_order, id`, NULLs last).
            rows.sort(key=lambda r: (r[_FILE_ORDER] is None, r[_FILE_ORDER], r[0]))
        return rows

    def _prefetch_by_id(self, ids) -> dict:
        """id -> [its row], for `db[id]` over a window of a live chunk."""
        out: dict[str, list] = {fid: [] for fid in ids}
        for row in self._rows_by_ids(list(ids)):
            out[row[0]].append(row)
        return out

    def _prefetch_segments(self, ids: list[str]) -> dict[str, list]:
        """Segment rows for a whole chunk of features, keyed by feature id.

        One query per chunk rather than one per feature: `MultipartFeature`
        would otherwise lazily load its own segments and iterating a corpus
        with 345 discontinuous features would be 345 extra round trips.

        Only multipart features have rows in `segments`, so the result is
        empty for every ordinary feature and the returned map doubles as the
        test for which rows need upgrading.
        """
        rows = (
            self._segment_cursor()
            .execute(
                'SELECT feature_id, seg_idx, start, "end", score, frame, '
                "attributes_blob, extra_blob, file_order "
                "FROM segments WHERE feature_id IN (SELECT UNNEST(?::VARCHAR[])) "
                "ORDER BY feature_id, seg_idx",
                [ids],
            )
            .fetchall()
        )
        out: dict[str, list] = {}
        for row in rows:
            out.setdefault(row[0], []).append(row)
        return out

    def _require_stream_open(self) -> None:
        if self._closed:
            raise ClosedDatabaseError(
                "iteration resumed on a closed FeatureDB: close() released the "
                "connection this iterator was reading from. Finish the loop before "
                "closing, or materialize it with list() first."
            )

    def _yield_features(self, sql: str, params: list) -> Iterator[Feature]:
        """Stream `Feature` objects for `sql`, `_CHUNK` rows per round trip.

        Every stream runs on a cursor of its own. A DuckDB connection holds
        ONE result set, so streaming on `self.conn` meant that any query issued
        while the generator was suspended -- `db.children(gene)` inside
        `for gene in db.features_of_type("gene")`, the canonical gffutils
        loop, or a second iterator advanced alternately with this one --
        discarded the rows not yet fetched, and the loop ended at its first
        chunk boundary without raising. `create_introns`,
        `create_splice_sites` and `iter_by_parent_childs` nest that way
        internally and were truncated too.

        `cursor()` opens an independent connection to the same database. It
        is cheap to open (~8 us) but its first query pays ~60 us of warm-up,
        about 2 % of a `children()` call, so a finished stream hands its
        cursor to a small free list instead of closing it. The hand-back
        happens in `finally`, which runs on exhaustion, on `break` (the
        generator is closed) and when an abandoned generator is collected;
        `close()` closes every cursor, busy or idle. One consequence: a
        stream does not see writes made on `self.conn` in a transaction that
        has not committed, a caller's or the one a write runs in
        (`_write_transaction`). No gffbase write reads through a stream.
        """
        self._require_open("query")
        cur = self._idle_cursors.pop() if self._idle_cursors else self.conn.cursor()
        self._stream_cursors.add(cur)
        chunk = None
        try:
            cur.execute(sql, params)
            # `_n_multipart` is read once at open. At zero -- every GTF corpus,
            # all of GENCODE, every database migrated from v1 -- this whole
            # path costs one attribute test per chunk of 10 000 rows.
            multipart = bool(self._n_multipart)
            while True:
                self._require_stream_open()
                rows = cur.fetchmany(self._CHUNK)
                if not rows:
                    return
                chunk = self._enter_chunk(
                    [r[0] for r in rows], chunk, [r[_FILE_ORDER] for r in rows]
                )
                segments = self._prefetch_segments([r[0] for r in rows]) if multipart else {}
                for row in rows:
                    # A chunk already in memory must not outlive close() either.
                    self._require_stream_open()
                    yield self._build_feature(row, segments.get(row[0]))
        finally:
            self._leave_chunk(chunk)
            self._stream_cursors.discard(cur)
            if not self._closed and len(self._idle_cursors) < self._MAX_IDLE_CURSORS:
                # A pending result set, if the loop stopped early, is simply
                # discarded by the cursor's next execute().
                self._idle_cursors.append(cur)
            else:
                try:
                    cur.close()
                except duckdb.Error:  # pragma: no cover - connection already gone
                    pass
