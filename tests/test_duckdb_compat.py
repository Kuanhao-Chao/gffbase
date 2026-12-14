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
"""gffbase on every DuckDB it accepts, 1.4.1 through 2.x.

DuckDB 2.0 removed `fetch_arrow_table()` and `pl()` from `execute()` results,
and added an open-result rule: while a SELECT's result has not been read to
its end -- `fetchone()` on a one-row result does not get there -- the
connection refuses `register()` and relation reads with
`ResourceInUseException`. On 2.0.1, 71 tests failed for these two reasons.

These tests pin what has to hold on every version. On 1.x the open-result
checks pass trivially; CI runs them on DuckDB 1.4.1, 1.5 and 2.x.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path

import duckdb
import gffbase
import pyarrow as pa
import pytest
from gffbase import _dbutil, create_db
from gffbase.feature import feature_from_line

DATA = Path(__file__).parent / "data"
REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = Path(gffbase.__file__).parent

#: DuckDB 2's exception for the open-result rule; absent on 1.x.
RESOURCE_IN_USE = getattr(duckdb, "ResourceInUseException", None)
needs_open_result_rule = pytest.mark.skipif(
    RESOURCE_IN_USE is None, reason="DuckDB < 2.0 has no open-result rule"
)


@pytest.fixture
def db():
    return create_db(str(DATA / "hierarchy.gff3"), ":memory:")


def assert_connection_free(con) -> None:
    """`register()` is what DuckDB 2 refuses while a result is left open."""
    con.register("__probe", pa.table({"a": [1]}))
    con.unregister("__probe")


# ---------------------------------------------------------------------------
# The _dbutil helpers read every result to its end
# ---------------------------------------------------------------------------

HELPERS = {
    "scalar": lambda con: _dbutil.scalar(con, "SELECT 42"),
    "scalar_or": lambda con: _dbutil.scalar_or(con, "SELECT NULL", 0),
    "fetch_one": lambda con: _dbutil.fetch_one(con, "SELECT 1, 2"),
    "fetch_one_many_rows": lambda con: _dbutil.fetch_one(con, "SELECT * FROM range(5) LIMIT 1"),
    "fetch_all": lambda con: _dbutil.fetch_all(con, "SELECT * FROM range(3)"),
    "in_transaction": lambda con: _dbutil.in_transaction(con),
    "to_arrow": lambda con: _dbutil.to_arrow(con.execute("SELECT * FROM range(5000)")),
}


@pytest.mark.parametrize("name", sorted(HELPERS))
def test_every_helper_leaves_the_connection_free(name):
    con = duckdb.connect()
    HELPERS[name](con)
    assert_connection_free(con)


def test_fetch_one_returns_the_first_row_or_none():
    con = duckdb.connect()
    assert _dbutil.fetch_one(con, "SELECT ?, 'x'", [7]) == (7, "x")
    assert _dbutil.fetch_one(con, "SELECT 1 WHERE false") is None
    assert _dbutil.fetch_all(con, "SELECT * FROM range(3)") == [(0,), (1,), (2,)]


def test_to_arrow_returns_a_table_and_never_warns():
    # DuckDB 2 warns that Arrow output from an `execute()` result makes an
    # extra copy. gffbase takes that path on purpose -- the relation API it
    # recommends is 5.6x slower on 1.x with bound parameters -- so the
    # advisory must not reach gffbase's callers.
    con = duckdb.connect()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        table = _dbutil.to_arrow(con.execute("SELECT 1 AS a, 'x' AS b"))
    assert isinstance(table, pa.Table)
    assert table.to_pydict() == {"a": [1], "b": ["x"]}


def test_to_polars_and_to_pandas_match_the_arrow_rows():
    con = duckdb.connect()
    sql = "SELECT range AS n, 'r' || range AS s FROM range(4)"
    pl = pytest.importorskip("polars")
    frame = _dbutil.to_polars(con.execute(sql))
    assert isinstance(frame, pl.DataFrame)
    assert frame.to_dicts() == [{"n": i, "s": f"r{i}"} for i in range(4)]
    pd = pytest.importorskip("pandas")
    df = _dbutil.to_pandas(con.execute(sql))
    assert isinstance(df, pd.DataFrame)
    assert df["n"].tolist() == [0, 1, 2, 3]
    assert_connection_free(con)


# ---------------------------------------------------------------------------
# Every batched call, in every format, on every version
# ---------------------------------------------------------------------------

BATCHED = {
    "children_batched": lambda db, fmt: db.children_batched(["g1", "t1"], format=fmt),
    "parents_batched": lambda db, fmt: db.parents_batched(["e1", "c1"], format=fmt),
    "region_batched": lambda db, fmt: db.region_batched(
        [("chr1", 100, 300), "chr1:500-600"], format=fmt
    ),
    "to_table": lambda db, fmt: db.to_table(format=fmt),
}


@pytest.mark.parametrize("call", sorted(BATCHED))
def test_every_format_returns_the_same_rows(db, call):
    arrow = BATCHED[call](db, "arrow")
    assert isinstance(arrow, pa.Table)
    assert arrow.num_rows > 0
    assert_connection_free(db.conn)

    pl = pytest.importorskip("polars")
    frame = BATCHED[call](db, "polars")
    assert isinstance(frame, pl.DataFrame)
    assert frame.columns == arrow.column_names
    assert frame.to_dicts() == pl.from_arrow(arrow).to_dicts()
    assert_connection_free(db.conn)

    pd = pytest.importorskip("pandas")
    df = BATCHED[call](db, "df")
    assert isinstance(df, pd.DataFrame)
    assert list(df.columns) == arrow.column_names
    assert len(df) == arrow.num_rows
    key = arrow.column_names[1]  # descendant_id / query_seqid / id ...
    assert df[key].tolist() == arrow.column(key).to_pylist()
    assert_connection_free(db.conn)


@pytest.mark.parametrize("call", sorted(BATCHED))
def test_a_bad_format_is_refused_before_any_query_runs(db, call):
    with pytest.raises(ValueError, match="format must be one of"):
        BATCHED[call](db, "csv")
    assert_connection_free(db.conn)


@pytest.mark.parametrize("module, fmt", [("polars", "polars"), ("pandas", "df")])
@pytest.mark.parametrize("call", sorted(BATCHED))
def test_a_missing_frame_library_is_reported_before_any_query_runs(
    db, call, module, fmt, monkeypatch
):
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(ImportError, match=f"gffbase\\[{module}\\]"):
        BATCHED[call](db, fmt)
    assert_connection_free(db.conn)


# ---------------------------------------------------------------------------
# Writes through a live handle
# ---------------------------------------------------------------------------


def test_update_emits_no_dbapi_copy_warning(db):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        db.update([feature_from_line("chr1\tsrc\texon\t700\t800\t.\t+\t.\tID=e9;Parent=t2")])
    assert "e9" in db
    noise = [str(w.message) for w in caught if "DB-API" in str(w.message)]
    assert not noise, noise
    assert_connection_free(db.conn)


def test_merge_all_then_register_still_works(db):
    db.merge_all(featuretypes_groups=(["exon"],))
    assert_connection_free(db.conn)


# ---------------------------------------------------------------------------
# A caller's unread `execute()` result
# ---------------------------------------------------------------------------


@needs_open_result_rule
def test_staging_behind_an_unread_result_gets_an_actionable_error(db):
    """`region_batched` stages its regions before it runs any query, so a
    result the caller left open is still open when it gets there."""
    db.execute("SELECT * FROM features")  # never read
    with pytest.raises(RESOURCE_IN_USE, match=r"FeatureDB\.execute\(\)") as info:
        db.region_batched([("chr1", 1, 1000)])
    assert isinstance(info.value.__cause__, RESOURCE_IN_USE)
    assert "'__staging_regions'" in str(info.value)
    assert "complete()" in str(info.value)
    # Reading the caller's result to its end is enough to go on.
    db.conn.fetchall()
    assert db.region_batched([("chr1", 1, 1000)]).num_rows > 0


@needs_open_result_rule
def test_the_hint_is_raised_by_register_itself():
    con = duckdb.connect()
    con.execute("SELECT 42").fetchone()  # one row read, result still open
    with pytest.raises(RESOURCE_IN_USE, match="could not stage '__x'"):
        _dbutil.register(con, "__x", pa.table({"a": [1]}))
    con.fetchall()
    _dbutil.register(con, "__x", pa.table({"a": [1]}))


QUERY_FIRST_CALLS = {
    "children_batched": lambda db: db.children_batched(["g1"]),
    "to_table": lambda db: db.to_table(),
    "update": lambda db: db.update(
        [feature_from_line("chr1\tsrc\texon\t700\t800\t.\t+\t.\tID=e9;Parent=t2")]
    ),
    "merge_all": lambda db: db.merge_all(featuretypes_groups=(["exon"],)),
}


@pytest.mark.parametrize("call", sorted(QUERY_FIRST_CALLS))
def test_calls_that_query_first_replace_an_unread_result(db, call):
    """A DB-API `execute()` replaces whatever result the connection held -- on
    every DuckDB version -- so a call whose first step is a query never meets
    the rule, and leaves the connection free behind it."""
    db.execute("SELECT * FROM features")  # never read
    QUERY_FIRST_CALLS[call](db)
    assert_connection_free(db.conn)


# ---------------------------------------------------------------------------
# Guard: result handling goes through `_dbutil`
# ---------------------------------------------------------------------------

#: DB-API result reads and conversions whose behaviour differs between DuckDB
#: 1.x and 2.x, plus `register()`, which 2.x refuses while a result is open.
#: `_dbutil` is the one module allowed to call them, so every SELECT is read
#: to its end and every conversion uses a method the installed DuckDB has.
GUARDED = {
    "fetchone",
    "fetch_arrow_table",
    "to_arrow_table",
    "fetch_record_batch",
    "to_arrow_reader",
    "arrow",
    "pl",
    "df",
    "fetchdf",
    "fetch_df",
    "register",
}


def test_duckdb_result_handling_goes_through_dbutil():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "_dbutil.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in GUARDED
            ):
                offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno}: .{node.func.attr}()")
    assert not offenders, (
        "call these through gffbase._dbutil (fetch_one/scalar/to_arrow/register...):\n"
        + "\n".join(offenders)
    )


# ---------------------------------------------------------------------------
# DuckDB 2.0.0 is excluded: it could miss rows with NULLs in 1.x-written files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "version, warns", [("2.0.0", True), ("2.0.1", False), ("1.5.5", False), ("1.4.1", False)]
)
def test_only_duckdb_2_0_0_is_warned_about(version, warns):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _dbutil.warn_if_known_bad_duckdb(version)
    hits = [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert bool(hits) is warns
    if warns:
        assert "2.0.1" in str(hits[0].message)


def test_importing_gffbase_under_duckdb_2_0_0_warns():
    code = textwrap.dedent(
        """
        import warnings
        import duckdb
        duckdb.__version__ = "2.0.0"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            import gffbase
        print([str(w.message) for w in caught if w.category is RuntimeWarning])
        """
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "NULL" in proc.stdout and "2.0.1" in proc.stdout, proc.stdout


# ---------------------------------------------------------------------------
# A database built under DuckDB 2 is one-way: 1.x cannot read its storage
# ---------------------------------------------------------------------------

BUILT_BY_DUCKDB_2 = DATA / "duckdb2" / "hierarchy.duckdb.gz"
ON_DUCKDB_1 = duckdb.__version__.startswith("1.")


@pytest.fixture
def built_by_duckdb_2(tmp_path) -> str:
    import gzip

    path = tmp_path / "hierarchy.duckdb"
    path.write_bytes(gzip.decompress(BUILT_BY_DUCKDB_2.read_bytes()))
    return str(path)


@pytest.mark.skipif(not ON_DUCKDB_1, reason="DuckDB 2 reads its own files")
@pytest.mark.parametrize(
    "open_it",
    [
        lambda path: gffbase.FeatureDB(path, read_only=True),
        lambda path: gffbase.FeatureDB(path),
        lambda path: gffbase.migrate_v1_to_v2(path),
    ],
    ids=["read_only", "writable", "migrate"],
)
def test_duckdb_1_says_why_it_cannot_open_a_duckdb_2_file(built_by_duckdb_2, open_it):
    from gffbase.exceptions import SchemaVersionError

    with pytest.raises(SchemaVersionError, match="newer DuckDB") as info:
        open_it(built_by_duckdb_2)
    assert "duckdb>=2.0.1" in str(info.value)
    assert isinstance(info.value.__cause__, duckdb.IOException)


@pytest.mark.skipif(ON_DUCKDB_1, reason="DuckDB 1.x cannot read this file")
def test_duckdb_2_opens_and_queries_its_own_file(built_by_duckdb_2):
    db = gffbase.FeatureDB(built_by_duckdb_2, read_only=True)
    assert {f.id for f in db.children("g1", level=1)} == {"t1", "t2"}
    assert db.children_batched(["g1"]).num_rows == 7
    assert gffbase.validate_db(db).ok
