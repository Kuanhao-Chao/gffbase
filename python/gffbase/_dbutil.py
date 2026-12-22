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
"""Small shared helpers for talking to DuckDB.

Every query result gffbase reads, and every table it stages, goes through this
module (`tests/test_duckdb_compat.py` enforces it), for two reasons:

- **Reading to the end.** DuckDB 2.0 keeps an `execute()` result open until a
  fetch comes back empty -- `fetchone()` on a one-row result does not get
  there -- and while one is open the connection refuses `register()` and
  relation reads (`ResourceInUseException`). DuckDB 1.x had no such rule. So
  the helpers here read whole results, and a query that could match more than
  one row says ``LIMIT 1`` itself.
- **One API across versions.** DuckDB 2.0 removed `fetch_arrow_table()` and
  `pl()` from `execute()` results; 1.4 has no `to_arrow_table()` there. The
  converters below use whichever name the installed DuckDB has.

The helpers also make the no-row case explicit: the old
``con.execute(...).fetchone()[0]`` idiom raised ``TypeError: 'NoneType'
object is not subscriptable`` instead of anything a caller can act on.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sys
import threading
import warnings
from typing import Any, cast

import duckdb

_log = logging.getLogger("gffbase")


#: DuckDB threads for a connection gffbase opens. DuckDB's default is every
#: core; ingest is mostly serial and a per-call query pays for them all. MANE
#: ingest took 38.2 s at 8 threads and 38.4 s at 128, with peak RSS 1.53 vs
#: 2.70 GiB; a prefetched gene loop ran 0.074 ms/call at 8 and 0.089 at 128.
#: A lone point lookup is fastest on one, but a prefetch window needs four or
#: more (a 1,000-row fetch by id: 83 ms on one thread, 28 ms on four).
DEFAULT_THREADS = 8


def default_threads() -> int:
    """`GFFBASE_THREADS` if set (or its old name, `GFFUTILS2_THREADS`), else
    `DEFAULT_THREADS` capped at the machine's cores."""
    threads = os.environ.get("GFFBASE_THREADS") or os.environ.get("GFFUTILS2_THREADS")
    if threads:
        # `int()` first: the value is interpolated into SQL, so it must not
        # be able to carry syntax (docs/source/content/advisory_sql_injection.rst).
        return int(threads)
    return max(1, min(DEFAULT_THREADS, os.cpu_count() or 1))


def _execute(con: duckdb.DuckDBPyConnection, sql: str, params: list | None):
    return con.execute(sql, params) if params is not None else con.execute(sql)


def fetch_all(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> list:
    """Every row of `sql`. The result is read to its end."""
    return _execute(con, sql, params).fetchall()


def fetch_one(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> Any:
    """The first row of `sql` as a tuple, or ``None`` if there is none.

    Reads the whole result rather than calling `fetchone()`, which leaves it
    open on DuckDB 2 (see the module docstring). A query that can match more
    than one row must say ``LIMIT 1`` itself.
    """
    rows = fetch_all(con, sql, params)
    return rows[0] if rows else None


def scalar(con: duckdb.DuckDBPyConnection, sql: str, params: list | None = None) -> Any:
    """Return the first column of the first row.

    Raises ``duckdb.Error`` if the query returned no rows at all, which is a
    programming error for the aggregate queries this is used with (``COUNT(*)``
    and friends always produce exactly one row).
    """
    rows = fetch_all(con, sql, params)
    if not rows:
        raise duckdb.Error(f"query returned no rows where exactly one was expected: {sql!r}")
    return rows[0][0]


def scalar_or(
    con: duckdb.DuckDBPyConnection,
    sql: str,
    default: Any,
    params: list | None = None,
) -> Any:
    """Like :func:`scalar`, but return ``default`` when there is no row.

    Also returns ``default`` when the row exists but the value is SQL NULL, so
    callers do not have to distinguish "no rows" from "one NULL row" -- for
    ``MAX(...)`` over an empty table those mean the same thing.
    """
    rows = fetch_all(con, sql, params)
    if not rows or rows[0][0] is None:
        return default
    return rows[0][0]


#: The start of the `UserWarning` DuckDB 2 raises for Arrow output from an
#: `execute()` result.
_DBAPI_ARROW_ADVISORY = "Arrow output on a DB-API result"

#: The one filter that silences that advisory: its message, raised from this
#: module -- DuckDB attributes a warning to the Python frame that called it,
#: which for gffbase's conversions is `to_arrow` below -- and nothing else. A
#: caller's own `to_arrow_table()` still gets DuckDB's advice.
_ADVISORY_FILTER = (
    "ignore",
    re.compile(re.escape(_DBAPI_ARROW_ADVISORY), re.IGNORECASE),
    UserWarning,
    re.compile(re.escape(__name__) + r"\Z"),
    0,
)
_advisory_lock = threading.Lock()
_advisory_holders = 0


def _warning_filters() -> list[Any]:
    # Looked up on every use: `catch_warnings()` replaces the module's list.
    # typeshed declares it a Sequence; it is the list the warnings machinery
    # reads.
    return cast("list[Any]", warnings.filters)


def _drop_advisory_filter() -> None:
    try:
        _warning_filters().remove(_ADVISORY_FILTER)
    except ValueError:  # not there: a caller's catch_warnings() swapped the list
        pass


@contextlib.contextmanager
def _advisory_silenced():
    """Silence DuckDB 2's Arrow advisory for gffbase's own conversions, from
    any number of threads at once.

    This used to be `warnings.catch_warnings()`, which saves the whole filter
    list on entry and puts it back on exit -- global state, not thread-safe.
    Two threads converting at once could restore each other's lists: the
    advisory reached one of them (an exception under ``-W error``), gffbase's
    filter stayed behind for good, or filters added meanwhile were undone.
    Instead, each caller moves `_ADVISORY_FILTER` to the front of the list and
    the last one out removes it, touching nothing else. The registry version
    is left alone: the filter only ever silences this module's advisory.

    Under ``-X context_aware_warnings`` (Python 3.14 on), filters belong to the
    thread's context, `catch_warnings()` is thread-safe, and a change to the
    global list would not be seen inside a caller's own `catch_warnings()`, so
    that is used instead.
    """
    global _advisory_holders
    if getattr(sys.flags, "context_aware_warnings", False):
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=_ADVISORY_FILTER[1].pattern,
                category=UserWarning,
                module=_ADVISORY_FILTER[3].pattern,
            )
            yield
        return
    with _advisory_lock:
        _drop_advisory_filter()
        _warning_filters().insert(0, _ADVISORY_FILTER)
        _advisory_holders += 1
    try:
        yield
    finally:
        with _advisory_lock:
            _advisory_holders -= 1
            if not _advisory_holders:
                _drop_advisory_filter()


def to_arrow(result):
    """The rest of an `execute()` result as a `pyarrow.Table`, read to its end.

    `to_arrow_table()` where DuckDB has it (1.5 on); 1.4 has only
    `fetch_arrow_table()`, which 2.0 removed.

    DuckDB 2 warns that Arrow output from an `execute()` result makes an extra
    copy and recommends `con.sql(query).to_arrow_table()`. gffbase stays on
    `execute()` deliberately: every batched query binds parameters, and with
    parameters `con.sql()` materializes eagerly on 1.x. On MANE, a
    5,000-anchor `children_batched` took 346 ms that way against 61 ms here
    (and 87 against 70 ms on 2.0.1). The advisory is silenced for this call
    only, and safely from several threads (`_advisory_silenced`).
    """
    method = getattr(result, "to_arrow_table", None)
    if method is None:  # DuckDB 1.4
        return result.fetch_arrow_table()
    with _advisory_silenced():
        return method()


def to_pandas(result):
    """The rest of an `execute()` result as a pandas DataFrame, read to its end."""
    return result.df()


def to_polars(result):
    """The rest of an `execute()` result as a polars DataFrame, read to its end.

    Built from `to_arrow`, as DuckDB's own `pl()` was before 2.0 removed it
    from `execute()` results.
    """
    import polars as pl

    return pl.from_arrow(to_arrow(result))


#: DuckDB 2's exception for a connection that still holds an unread result.
#: 1.x has neither the rule nor the class, so this is empty there and the
#: `except` below catches nothing.
_RESOURCE_IN_USE: tuple[type[Exception], ...] = tuple(
    cls for cls in (getattr(duckdb, "ResourceInUseException", None),) if cls is not None
)


def register(
    con: duckdb.DuckDBPyConnection, name: str, data, *, replace_unread: bool = False
) -> None:
    """`con.register(name, data)`, with DuckDB 2's open-result refusal explained.

    gffbase reads every result it starts to its end, so when DuckDB 2 refuses
    this, the open result is the caller's -- in practice a `FeatureDB.execute()`
    result that was only partly read. DuckDB's own message cannot say that.

    With `replace_unread`, that result is replaced instead, as the next query
    would replace it: for a call that stages data before its first query, so
    that it treats an unread result as a call starting with a query does.
    """
    try:
        con.register(name, data)
    except _RESOURCE_IN_USE as exc:
        if replace_unread:
            fetch_all(con, "SELECT 1")
            con.register(name, data)
            return
        raise type(exc)(
            f"gffbase could not stage {name!r}: the connection still holds an "
            "unfinished result from an earlier execute() -- usually a "
            "FeatureDB.execute() result that was not read to its end. Read it to "
            "the end (for example with fetchall()), discard it with "
            "db.conn.complete(), or run queries you only partly read on their own "
            f"cursor (db.conn.cursor()). DuckDB: {exc}"
        ) from exc


#: Confines a query on DuckDB's catalog functions -- `duckdb_tables()`,
#: `duckdb_indexes()`, `duckdb_columns()` -- to the database and schema an
#: unqualified table name resolves to. A connection a caller hands gffbase may
#: have other databases attached, a second gffbase database among them, and a
#: lookup by table name alone answers for every one of them at once.
CATALOG_SCOPE = "database_name = current_database() AND schema_name = current_schema()"


#: The storage format of a database file gffbase creates under DuckDB 2: the
#: newest one DuckDB 1.4.1, the oldest DuckDB gffbase supports, can read. Left
#: to itself DuckDB 2 writes its own format, which no 1.x release opens; under
#: 1.x, DuckDB's default is already readable by every supported DuckDB, so it
#: is left alone there. On MANE this format answered identically on 1.4.1,
#: 1.5.5 and 2.0.1, as fast as DuckDB 2's own, in a file 6% larger.
PORTABLE_STORAGE_VERSION = "v1.4.0"

#: The DuckDB setting that picks a new file's storage format. DuckDB reads it
#: only while creating a file -- set any later, it changes nothing about the
#: file -- so `create` passes it when connecting.
STORAGE_SETTING = "storage_compatibility_version"


def storage_version_for(path: str, settings: dict | None = None) -> str | None:
    """The `storage_compatibility_version` a new database at `path` gets.

    The one in `settings` (`create_db(pragmas=...)`) if there is one;
    otherwise `PORTABLE_STORAGE_VERSION` under DuckDB 2, and ``None`` -- DuckDB's
    own default -- under 1.x or for an in-memory database, which has no file.
    """
    if path == ":memory:":
        return None
    for key, value in (settings or {}).items():
        if str(key).lower() == STORAGE_SETTING:
            return str(value)
    if int(duckdb.__version__.split(".")[0]) >= 2:
        return PORTABLE_STORAGE_VERSION
    return None


def create(path: str, settings: dict | None = None) -> duckdb.DuckDBPyConnection:
    """Connect to the database file about to be created at `path`, or to an
    in-memory database, in the storage format `storage_version_for` picks.

    DuckDB keeps a file's format when it later writes to it, so a file built
    portable stays portable through `update()`, `gffbase migrate` and
    coalescing under DuckDB 2.
    """
    version = storage_version_for(path, settings)
    if version is None:
        return duckdb.connect(path)
    return duckdb.connect(path, config={STORAGE_SETTING: version})


#: What DuckDB says when a database file is in a newer storage format than it
#: can read (1.4 through 2.0 all use this wording).
_NEWER_STORAGE = "Trying to read a database file with version number"


def connect(path: str, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open the database file at `path`.

    A file a newer DuckDB wrote -- in practice, one built under DuckDB 2.x in
    its own storage format and opened under 1.x -- fails in DuckDB
    with "version number 999, but we can only read versions between 64 and
    68". That is raised here as a `SchemaVersionError` that says what happened
    and what to do.
    """
    try:
        return duckdb.connect(path, read_only=read_only)
    except duckdb.IOException as exc:
        if _NEWER_STORAGE not in str(exc):
            raise
        from gffbase.exceptions import SchemaVersionError

        raise SchemaVersionError(
            f"{path} was written by a newer DuckDB than the installed {duckdb.__version__} "
            "can read -- in practice, by DuckDB 2 in its own storage format, which "
            "DuckDB 1.x cannot open. Upgrade DuckDB here (pip install --upgrade "
            "'duckdb>=2.0.1'), or rebuild the database from its annotation file: "
            "GFFBase builds files every supported DuckDB can open, under DuckDB 2 too, "
            "unless create_db(pragmas={'storage_compatibility_version': ...}) asks for "
            "another format."
        ) from exc


def refuse_sqlite(con: duckdb.DuckDBPyConnection, name: str) -> None:
    """Raise `SchemaVersionError` when `con`'s database is a SQLite file.

    DuckDB opens one through its sqlite extension, and gffutils' tables include
    a `features` and a `meta`, so to every check after this one a gffutils
    database looks like a gffbase database from before versions were recorded:
    one to upgrade in place. Call it before anything that may write.
    """
    kind = scalar_or(
        con,
        "SELECT type FROM duckdb_databases() WHERE database_name = current_database()",
        None,
    )
    if kind != "sqlite":
        return
    from gffbase.exceptions import SchemaVersionError

    raise SchemaVersionError(
        f"{name} is a SQLite database, such as gffutils writes, and gffbase opens only "
        "its own DuckDB files. Nothing in it was changed. Build a gffbase database from "
        "the annotation file it came from: create_db(source, dbfn)."
    )


def refuse_foreign(con: duckdb.DuckDBPyConnection, name: str, *, finished: bool = True) -> None:
    """Raise `SchemaVersionError` when `con`'s database is not a gffbase one, or
    is one that was never finished. For a database that records no version.

    Without this, a mistyped file name fails on whichever query runs first:
    `Table with name directives does not exist!`.

    Unfinished means the tables are there and `features` and `meta` are both
    empty, which is what a failed ingest used to leave on disk: writing `meta`
    is the last step of a build. ``finished=False`` allows it, for a connection
    whose owner may still be filling the tables.
    """
    from gffbase.exceptions import SchemaVersionError

    # All of them: a file from another program may well have a `features` table.
    expected = ("features", "attributes", "edges", "meta")
    found = scalar(
        con,
        "SELECT COUNT(*) FROM information_schema.tables "
        f"WHERE table_name IN {expected} "
        "AND table_catalog = current_database() AND table_schema = current_schema()",
    )
    if found < len(expected):
        raise SchemaVersionError(
            f"{name} is not a gffbase database: it is missing the expected "
            "tables. If you meant to create one, use create_db(source, dbfn)."
        )
    if not finished:
        return
    if scalar(con, "SELECT COUNT(*) FROM meta") or scalar(con, "SELECT COUNT(*) FROM features"):
        return
    raise SchemaVersionError(
        f"{name} has gffbase tables but no metadata at all, so it is an "
        "incomplete database -- an ingest that failed part-way, or a file "
        "truncated afterwards. Rebuild it with create_db(); opening it would "
        "silently hand back an empty database that reports itself as current."
    )


#: DuckDB releases gffbase must not be used with, and why.
_KNOWN_BAD_DUCKDB = {
    "2.0.0": (
        "DuckDB 2.0.0 can miss rows holding NULL values when it filters tables in "
        "database files written by DuckDB 1.x -- as every gffbase database built "
        "under DuckDB 1.x is, and its tables hold NULLs -- so queries can silently "
        "return too few features. DuckDB 2.0.1 fixes it: "
        "pip install --upgrade 'duckdb>=2.0.1'."
    ),
}


def warn_if_known_bad_duckdb(version: str | None = None) -> None:
    """Warn once, at import, when the installed DuckDB is a known-bad release.

    `pyproject.toml` excludes 2.0.0, but a pinned lockfile, a conda
    environment or `--no-deps` can still put it under gffbase.
    """
    reason = _KNOWN_BAD_DUCKDB.get(version or duckdb.__version__)
    if reason:
        warnings.warn(reason, RuntimeWarning, stacklevel=2)


def _sql_literal(value) -> str:
    """Render a Python scalar as a DuckDB literal.

    `SET`/`PRAGMA` take no bind parameters, so a setting's value has to be
    written into the statement text. This is the one place that is allowed to
    happen, and it happens by construction rather than by interpolation:
    booleans and numbers have no syntax to escape, and a string is
    single-quoted with its own quotes doubled, which is the only escape SQL
    string literals have.
    """
    if isinstance(value, bool):
        # Before the int branch: bool is a subclass of int, and DuckDB spells
        # its booleans `true`/`false`, not `1`/`0`.
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"cannot use {value!r} as a setting value")
        return repr(value)
    text = str(value).replace("'", "''")
    return f"'{text}'"


def apply_settings(con: duckdb.DuckDBPyConnection, settings: dict) -> None:
    """Apply DuckDB settings, skipping names DuckDB does not have.

    Legacy callers pass `constants.default_pragmas` -- `synchronous`,
    `journal_mode`, `main.page_size`, `main.cache_size` -- none of which
    DuckDB has. Those are skipped, which is what makes a gffutils script run
    here unchanged.

    Names are matched against DuckDB's own settings catalog and values
    rendered by `_sql_literal`, so nothing a caller supplies reaches the
    parser as syntax (see docs/source/content/advisory_sql_injection.rst).
    Matching the live catalog rather than a hardcoded list tracks whatever
    DuckDB build is installed.
    """
    known = {row[0] for row in con.execute("SELECT name FROM duckdb_settings()").fetchall()}
    for key, value in settings.items():
        name = str(key)
        if name not in known:
            _log.debug("skipping setting %r: not a DuckDB setting", name)
            continue
        # `name` is echoed from the catalog, so it cannot carry syntax.
        con.execute(f"SET {name} = {_sql_literal(value)}")


def transaction_id(con: duckdb.DuckDBPyConnection) -> int | None:
    """The id of the explicit transaction `con` is inside, or None.

    DuckDB exposes no such flag, and probing with `BEGIN` is not an option: a
    failed statement inside a transaction aborts it, so the probe would
    destroy the caller's transaction it was meant to respect. Instead: in
    autocommit mode every statement runs in a transaction of its own, so two
    consecutive `txid_current()` calls differ; inside an explicit transaction
    they return the same id.
    """
    first = fetch_one(con, "SELECT txid_current()")
    second = fetch_one(con, "SELECT txid_current()")
    if first is None or second is None or first[0] != second[0]:
        return None
    return int(first[0])


def in_transaction(con: duckdb.DuckDBPyConnection) -> bool:
    """True if `con` is inside an explicit transaction."""
    return transaction_id(con) is not None
