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
"""Upgrading a schema v1 database in place.

Two separate operations, deliberately not combined:

:func:`migrate_v1_to_v2`
    Structural only -- `ADD COLUMN`, `CREATE TABLE`, `CREATE VIEW`. It must
    never change what any query returns, so it does not attempt to recognise
    v1's `x_1` / `x_2` rows as segments of one discontinuous feature. An
    in-place upgrade that silently merged 18 features into 17 would be a data
    change wearing a migration's clothes.

:func:`coalesce_multipart`
    The opt-in second step that does exactly that, reusing the ingest resolve
    pass. It changes results, which is why the caller has to ask for it.

What the migration deliberately does NOT do is backfill `raw_id`. NULL there
means "this database predates the column, and the id column 9 originally
carried is unknown" -- which is the truth. Setting `raw_id = id` would be a
lie precisely for the rows that matter: the ones `create_unique` renamed.
`meta.raw_id_valid` records it, and the resolve pass skips NULL `raw_id`, so a
migrated database is simply inert for fusion until `coalesce_multipart` runs.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from dataclasses import dataclass, field

import duckdb

from gffbase._dbutil import (
    CATALOG_SCOPE,
    connect,
    in_transaction,
    refuse_foreign,
    refuse_sqlite,
    scalar,
    scalar_or,
)
from gffbase.exceptions import SchemaVersionError
from gffbase.schema import SCHEMA_VERSION, SEGMENTS_ALL_VIEW, build_closure

_log = logging.getLogger("gffbase.migrate")

#: Columns v2 adds to `features`, with the type and default each needs so an
#: existing row remains valid without being rewritten.
_FEATURE_COLUMNS = (
    ("raw_id", "VARCHAR", None),
    ("occ", "INTEGER", "0"),
    ("n_segments", "INTEGER", "1"),
    ("id_origin", "VARCHAR", "'attribute'"),
)

_ATTRIBUTE_COLUMNS = (
    ("seg_idx", "INTEGER", "0"),
    ("ord", "INTEGER", "0"),
)

#: Tables v2 adds. Written out here rather than sliced out of `schema.DDL`
#: because a migration has to keep working against the shape it was written
#: for, even if the create-time DDL later gains a column.
_NEW_TABLES = """
CREATE TABLE IF NOT EXISTS segments (
    feature_id      VARCHAR NOT NULL,
    seg_idx         INTEGER NOT NULL,
    start           BIGINT,
    "end"           BIGINT,
    score           VARCHAR,
    frame           VARCHAR,
    attributes_blob BLOB NOT NULL,
    extra_blob      BLOB,
    file_order      BIGINT NOT NULL,
    attrs_same_as_seg0 BOOLEAN NOT NULL DEFAULT TRUE,
    seqid_y         BIGINT
);

CREATE TABLE IF NOT EXISTS id_conflicts (
    raw_id          VARCHAR NOT NULL,
    resolved_id     VARCHAR NOT NULL,
    kind            VARCHAR NOT NULL,
    file_order      BIGINT,
    detail          VARCHAR
);
"""

#: `features_compat` is redefined onto `segments_all`, matching a fresh v2
#: database. With nothing multipart the two definitions are identical row for
#: row, so this changes no result.
_COMPAT_VIEW = """
CREATE OR REPLACE VIEW features_compat AS
    SELECT feature_id AS id, seqid, source, featuretype, start, "end",
           score, strand, frame,
           CAST(attributes_blob AS VARCHAR) AS attributes,
           CAST(extra_blob      AS VARCHAR) AS extra,
           0 AS bin
    FROM segments_all;
"""


@dataclass
class MigrationResult:
    """What a migration did, for logging and for tests to assert on."""

    #: Version found before the migration ran.
    from_version: str
    #: Version now recorded.
    to_version: str
    #: False when the database was already current -- the idempotent re-run.
    changed: bool = False
    #: Structures actually created, in the order they were applied.
    applied: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.changed


def _read_version(con: duckdb.DuckDBPyConnection) -> str | None:
    try:
        return scalar_or(con, "SELECT value FROM meta WHERE key = 'schema_version'", None)
    except duckdb.Error:
        return None


def _existing_columns(con: duckdb.DuckDBPyConnection, table: str) -> set[str]:
    rows = con.execute(
        f"SELECT column_name FROM duckdb_columns() WHERE table_name = ? AND {CATALOG_SCOPE}",
        [table],
    ).fetchall()
    return {r[0] for r in rows}


def _add_columns(con, table: str, columns, applied: list[str]) -> None:
    """`ADD COLUMN` for anything missing.

    Checked against the catalogue rather than relying on `IF NOT EXISTS`,
    because that clause is what makes the operation idempotent and it is worth
    being able to report exactly which columns were added.
    """
    present = _existing_columns(con, table)
    for name, sql_type, default in columns:
        if name in present:
            continue
        clause = f" DEFAULT {default}" if default is not None else ""
        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}{clause}")
        applied.append(f"{table}.{name}")


def _roll_back(con: duckdb.DuckDBPyConnection) -> None:
    """ROLLBACK, on the way out with another error.

    Suppressed when it fails: DuckDB has already rolled back a COMMIT that
    failed (a full disk), and the error to report is that one.
    """
    with contextlib.suppress(duckdb.Error):
        con.execute("ROLLBACK")


def migrate_v1_to_v2(target, *, con: duckdb.DuckDBPyConnection | None = None) -> MigrationResult:
    """Upgrade a schema v1 database to v2, in place.

    `target` may be a path or an open connection. The whole upgrade runs in one
    transaction, so a database is never left half-migrated; and it is
    idempotent, so running it against a database that is already v2 is a no-op
    that reports ``changed=False`` rather than an error.

    Every statement is additive. No feature row's data is altered, and a
    caller's queries return exactly what they returned before -- which is the
    property that makes this safe to run automatically at open.
    """
    owned = False
    if con is None:
        if isinstance(target, duckdb.DuckDBPyConnection):
            con = target
        else:
            # DuckDB would create the file, and a mistyped path would leave an
            # empty database behind.
            if not os.path.exists(target):
                raise FileNotFoundError(f"no such database: {os.fspath(target)}")
            con = connect(os.fspath(target))
            owned = True

    name = "this connection" if con is target else str(target)
    try:
        refuse_sqlite(con, name)
        found = _read_version(con)
        if found is None:
            refuse_foreign(con, name, finished=owned)
        current = found if found is not None else "1"

        if current == SCHEMA_VERSION:
            return MigrationResult(from_version=current, to_version=current, changed=False)
        if current != "1":
            raise SchemaVersionError(
                f"cannot migrate schema version {current!r}: this gffbase upgrades "
                f"v1 to v{SCHEMA_VERSION} only"
            )

        applied: list[str] = []
        # One transaction: a database is never left half-upgraded, so a failure
        # mid-way leaves a still-valid v1 database rather than something no
        # version of gffbase can read.
        con.execute("BEGIN TRANSACTION")
        try:
            _add_columns(con, "features", _FEATURE_COLUMNS, applied)
            _add_columns(con, "attributes", _ATTRIBUTE_COLUMNS, applied)
            con.execute(_NEW_TABLES)
            applied.extend(["segments", "id_conflicts"])
            con.execute("CREATE INDEX IF NOT EXISTS segments_fid ON segments(feature_id)")
            con.execute(SEGMENTS_ALL_VIEW)
            con.execute(_COMPAT_VIEW)
            applied.extend(["segments_all", "features_compat"])
            con.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("n_multipart", "0"),
                    # `raw_id` is left NULL rather than backfilled to `id`; see
                    # the module docstring. This records that, so
                    # `coalesce_multipart` and the validator can tell a
                    # migrated database from a natively-built one.
                    ("raw_id_valid", "false"),
                    # v1 relied on physical insertion order to reproduce
                    # attribute key order, which no SQL engine guarantees, so
                    # `ord` cannot be recovered. The raw blob is intact, and
                    # that is where key order should be read from.
                    ("attributes_ord_valid", "false"),
                ],
            )
            con.execute("COMMIT")
        except BaseException:
            _roll_back(con)
            raise

        _log.info("migrated %s from schema v1 to v%s", target, SCHEMA_VERSION)
        return MigrationResult(
            from_version="1", to_version=SCHEMA_VERSION, changed=True, applied=applied
        )
    finally:
        if owned:
            con.close()


# ---------------------------------------------------------------------------
# The opt-in second step
# ---------------------------------------------------------------------------

#: `IdSpecResolver._autoincrement` renders `f"{base}_{n}"`, so this is its
#: inverse -- the only trace a v1 database keeps of a `create_unique` rename.
_AUTOINCREMENT_SUFFIX = re.compile(r"^(?P<base>.+)_(?P<n>[1-9]\d*)$")


def _reconstruct_raw_ids(con) -> int:
    """Recover `raw_id` for rows a v1 `create_unique` renamed. Returns the count.

    Two sources, in order of trust:

    1. `duplicates`, which gffutils and gffbase both populate on the
       merge-to-create_unique fallback. It records the rename directly.
    2. The `_N` suffix, which is all `create_unique` leaves behind otherwise.
       Applied only when a feature with the bare base id also exists, since
       that is the signature of the rename -- `_autoincrement` never issues
       `x_1` unless `x` was already taken.

    Rule 2 can still misfire on a file that genuinely names a feature `x_1`
    alongside one named `x`. That is exactly why coalescing is an explicit,
    separately-invoked call and not part of the upgrade.
    """
    # Start from the identity, then override only the rows a rename touched.
    con.execute("UPDATE features SET raw_id = id WHERE raw_id IS NULL")

    ids = {r[0] for r in con.execute("SELECT id FROM features").fetchall()}
    renames: dict[str, str] = {}

    # Source 2 first, so the authoritative source can overwrite it.
    for fid in ids:
        m = _AUTOINCREMENT_SUFFIX.match(fid)
        if m and m.group("base") in ids:
            renames[fid] = m.group("base")

    try:
        for original_id, new_id in con.execute(
            "SELECT original_id, new_id FROM duplicates"
        ).fetchall():
            if new_id in ids:
                renames[new_id] = original_id
    except duckdb.Error:
        pass  # a database old enough to lack the table has nothing to recover

    if renames:
        con.executemany(
            "UPDATE features SET raw_id = ? WHERE id = ?",
            [(base, fid) for fid, base in renames.items()],
        )
    recovered = len(renames)

    # `occ` follows from `raw_id`: file order within the group.
    con.execute(
        """
        UPDATE features SET occ = r.rn
        FROM (
            SELECT id, ROW_NUMBER() OVER (PARTITION BY raw_id ORDER BY file_order, id) - 1 AS rn
            FROM features
        ) r
        WHERE features.id = r.id
        """
    )
    return recovered


def _load_spatial_if_indexed(con) -> None:
    """Load the spatial extension when `features` has gffbase's R-tree index.

    Until it is loaded DuckDB refuses to modify a table whose index type it
    does not know. A FeatureDB loads it when it opens the file; a plain
    connection has not.
    """
    has_rtree = scalar_or(
        con,
        "SELECT count(*) FROM duckdb_indexes() WHERE table_name = 'features' "
        f"AND index_name = 'features_rtree' AND {CATALOG_SCOPE}",
        0,
    )
    if has_rtree:
        from gffbase.ingest import _try_load_spatial

        _try_load_spatial(con)


def coalesce_multipart(db, *, on_multipart_conflict: str = "error") -> int:
    """Re-fuse rows a v1 `create_unique` split apart. Returns the count fused.

    Deliberately NOT part of :func:`migrate_v1_to_v2`: it changes query
    results, merging what were N features into one, and an in-place upgrade
    must never do that behind a caller's back.

    Reuses the ingest resolve pass, so the GFF3 predicate applies unchanged --
    segments must share seqid, source, featuretype and strand, and a run that
    does not is reported rather than fused.

    The relations follow the rows: v1 built `edges` and `closure` from the
    split ids, so an edge naming a row this fuses away or renames is pointed
    at the row's new id, and the closure is rebuilt. Like the migration, it
    runs in one transaction (unless the caller already has one open), so a
    database is never left half-coalesced.
    """
    from gffbase._options import IngestOptions
    from gffbase.ingest import resolve_multipart

    con = db.conn if hasattr(db, "conn") else db
    if con is db:
        _load_spatial_if_indexed(con)
    if hasattr(db, "_require_writable"):
        # Notes a transaction the caller has open, so that the handle reads
        # back the routing state set below once that transaction ends.
        db._require_writable("coalesce_multipart")
    version = _read_version(con) or "1"
    if version != SCHEMA_VERSION:
        raise SchemaVersionError(
            f"coalesce_multipart() needs a schema v{SCHEMA_VERSION} database and this one is "
            f"v{version}. gffbase.migrate.migrate_v1_to_v2() upgrades a v1 database."
        )
    own_transaction = not in_transaction(con)
    if own_transaction:
        con.execute("BEGIN TRANSACTION")
    try:
        _reconstruct_raw_ids(con)
        _record_run_rows(con)
        options = IngestOptions(mode="strict", on_multipart_conflict=on_multipart_conflict)
        n = resolve_multipart(
            con, options, {}, has_spatial=_has_bbox(con), attributes_filed_by_line=True
        )
        closure_rebuilt = _repoint_relations(con)
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) SELECT 'n_multipart', "
            "CAST(COUNT(*) AS VARCHAR) FROM features WHERE n_segments > 1"
        )
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('raw_id_valid', 'true')")
        if own_transaction:
            con.execute("COMMIT")
    except BaseException:
        if own_transaction:
            _roll_back(con)
        raise

    if hasattr(db, "_n_multipart"):
        db._n_multipart = int(
            scalar_or(con, "SELECT COUNT(*) FROM features WHERE n_segments > 1", 0)
        )
    if closure_rebuilt and hasattr(db, "_closure_max_depth"):
        db._closure_max_depth = int(scalar_or(con, "SELECT MAX(depth) FROM closure", 0))
    return n


def _record_run_rows(con) -> None:
    """Note `(id, file_order)` for every row the resolve pass may fuse away
    or rename: each member of a run of rows sharing a `raw_id`, and each row
    whose id is not its `raw_id`, which `_canonicalize_surrogates` can rename.

    A row's `file_order` survives both changes -- a renamed row keeps it, and
    a fused-away row's moves to its `segments` row -- so it, not the old
    `raw_id`, is what finds the row afterwards: a conflict split gives the
    rows it splits off a new `raw_id`.
    """
    con.execute("DROP TABLE IF EXISTS __coalesce_rows")
    con.execute(
        """
        CREATE TEMP TABLE __coalesce_rows AS
        SELECT id, file_order FROM features
        WHERE id <> raw_id
           OR raw_id IN (SELECT raw_id FROM features GROUP BY raw_id HAVING COUNT(*) > 1)
        """
    )


def _repoint_relations(con) -> bool:
    """Point `edges` at the ids rows have after the resolve pass, and rebuild
    the closure if either named a row that moved. Returns whether it did.

    Left alone, both kept naming rows that no longer exist. After a plain
    fusion that showed in `relations_compat`, `execute()`, `export_sqlite()`
    and validation (the v1 fixture kept `('t1', 'cds1_1')`); after a conflict
    split it was a wrong answer, because the renamed row's only edge named
    its old id and it dropped out of its parent's `children()`.

    A row whose `file_order` matches more than one current id is left
    unmapped rather than guessed at; validation reports its edge (INV-6).
    """
    con.execute("DROP TABLE IF EXISTS __coalesce_moves")
    con.execute(
        """
        CREATE TEMP TABLE __coalesce_moves AS
        SELECT r.id AS old_id, MIN(cur.id) AS new_id
        FROM __coalesce_rows r
        JOIN (
            SELECT id, file_order FROM features
            UNION
            SELECT feature_id, file_order FROM segments
        ) cur ON cur.file_order = r.file_order
        WHERE r.id NOT IN (SELECT id FROM features)
        GROUP BY r.id
        HAVING COUNT(DISTINCT cur.id) = 1
        """
    )
    moved = "SELECT old_id FROM __coalesce_moves"
    stale_edges = scalar(
        con, f"SELECT COUNT(*) FROM edges WHERE parent IN ({moved}) OR child IN ({moved})"
    )
    stale_closure = scalar(
        con,
        f"SELECT COUNT(*) FROM closure WHERE ancestor IN ({moved}) OR descendant IN ({moved})",
    )
    if stale_edges:
        con.execute("DROP TABLE IF EXISTS __coalesce_edges")
        con.execute(
            """
            CREATE TEMP TABLE __coalesce_edges AS
            SELECT DISTINCT COALESCE(mp.new_id, e.parent) AS parent,
                            COALESCE(mc.new_id, e.child) AS child
            FROM edges e
            LEFT JOIN __coalesce_moves mp ON mp.old_id = e.parent
            LEFT JOIN __coalesce_moves mc ON mc.old_id = e.child
            WHERE mp.old_id IS NOT NULL OR mc.old_id IS NOT NULL
            """
        )
        con.execute(f"DELETE FROM edges WHERE parent IN ({moved}) OR child IN ({moved})")
        # The fused feature usually has the edge already, from its first
        # segment, so it is not added twice. An edge between two parts of one
        # feature relates nothing and is dropped, not kept as a self-edge.
        con.execute(
            """
            INSERT INTO edges (parent, child)
            SELECT parent, child FROM __coalesce_edges n
            WHERE parent <> child
              AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.parent = n.parent AND e.child = n.child)
            ORDER BY parent, child
            """
        )
        con.execute("DROP TABLE __coalesce_edges")

    rebuilt = bool(stale_edges or stale_closure)
    if rebuilt:
        # Rebuilt, not patched: fusing two nodes can create paths that neither
        # had -- a parent of one now reaches the children of the other. Never
        # shallower than it was: without `meta.max_depth`, which every gffbase
        # release writes but a database built elsewhere may lack, the depth
        # would fall back to ingest's default and lose the rows below it.
        depth = max(
            _closure_depth(con), int(scalar(con, "SELECT COALESCE(MAX(depth), 0) FROM closure"))
        )
        con.execute("DELETE FROM closure")
        build_closure(con, depth)
        con.execute(
            "INSERT OR REPLACE INTO meta(key, value) SELECT 'closure_max_depth', "
            "CAST(COALESCE(MAX(depth), 0) AS VARCHAR) FROM closure"
        )
    con.execute("DROP TABLE __coalesce_moves")
    con.execute("DROP TABLE __coalesce_rows")
    return rebuilt


def _closure_depth(con) -> int:
    """The depth the closure is built to: `meta.max_depth`, else ingest's default."""
    from gffbase.ingest import DEFAULT_MAX_DEPTH

    value = scalar_or(con, "SELECT value FROM meta WHERE key = 'max_depth'", None)
    return int(value) if value is not None else DEFAULT_MAX_DEPTH


def _has_bbox(con) -> bool:
    return "bbox" in _existing_columns(con, "features")
