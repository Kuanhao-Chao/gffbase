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
import threading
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
ON_DUCKDB_1 = duckdb.__version__.startswith("1.")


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
# DuckDB 2's Arrow advisory: silenced for gffbase's own call, on any thread
# ---------------------------------------------------------------------------


class _AdvisingResult:
    """Stands in for a DuckDB 2 `execute()` result: `to_arrow_table()` raises
    the copy advisory from its caller's frame -- as DuckDB does, so the warning
    is attributed to `gffbase._dbutil` -- after `release` is set, which lets a
    test hold conversions open and overlap them in a set order. Each call's
    text is distinct, so no warning registry can hide one."""

    def __init__(self, n, release=None):
        self.n = n
        self.inside = threading.Event()
        self.release = release

    def to_arrow_table(self):
        self.inside.set()
        if self.release is not None:
            assert self.release.wait(timeout=30)
        advisory = f"{_dbutil._DBAPI_ARROW_ADVISORY} (call {self.n})"
        warnings.warn(advisory, UserWarning, stacklevel=2)
        return pa.table({"n": [self.n]})


def _converting(result):
    thread = threading.Thread(target=_dbutil.to_arrow, args=(result,))
    thread.start()
    assert result.inside.wait(timeout=30)
    return thread


def test_a_thread_finishing_does_not_unsilence_another():
    """`catch_warnings()` put back the filter list it found on entry, so when
    an earlier conversion finished first it took the later one's filter with
    it: the advisory reached the later thread's caller, and that thread's exit
    then restored the earlier filter for good."""
    first_release, second_release = threading.Event(), threading.Event()
    first = _AdvisingResult(1, first_release)
    second = _AdvisingResult(2, second_release)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        before = list(warnings.filters)
        try:
            one = _converting(first)
            two = _converting(second)
            first_release.set()
            one.join(timeout=30)
        finally:
            first_release.set()
            second_release.set()
        two.join(timeout=30)
        after = list(warnings.filters)
    assert not [str(w.message) for w in caught]
    assert after == before


def test_threads_converting_at_once_leave_other_filters_alone():
    """Filters added while gffbase converts results on other threads must
    survive, and gffbase's own must not stay behind."""
    release = threading.Event()
    results = [_AdvisingResult(n, release) for n in range(6)]
    tables = {}

    def convert(result):
        tables[result.n] = _dbutil.to_arrow(result).to_pydict()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        before = list(warnings.filters)
        workers = [threading.Thread(target=convert, args=(r,)) for r in results]
        for worker in workers:
            worker.start()
        try:
            for result in results:
                assert result.inside.wait(timeout=30)
            warnings.filterwarnings("ignore", message="added while gffbase converts")
        finally:
            release.set()
            for worker in workers:
                worker.join(timeout=30)
        after = list(warnings.filters)
    assert tables == {n: {"n": [n]} for n in range(6)}
    assert not [str(w.message) for w in caught]
    assert [f for f in before if f not in after] == []
    assert [f[1].pattern for f in after if f not in before] == ["added while gffbase converts"]


def test_the_advisory_is_silenced_only_where_gffbase_raises_it():
    """While gffbase converts a result on one thread, the same advice raised
    anywhere else -- here, by the caller's own code -- still gets through."""
    release = threading.Event()
    held = _AdvisingResult(0, release)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            worker = _converting(held)
            warnings.warn(
                f"{_dbutil._DBAPI_ARROW_ADVISORY} (the caller's own)", UserWarning, stacklevel=1
            )
        finally:
            release.set()
        worker.join(timeout=30)
    assert [str(w.message) for w in caught] == [
        f"{_dbutil._DBAPI_ARROW_ADVISORY} (the caller's own)"
    ]


@pytest.mark.skipif(ON_DUCKDB_1, reason="DuckDB < 2.0 has no Arrow advisory")
def test_a_callers_own_arrow_conversion_still_gets_duckdbs_advice():
    con = duckdb.connect()
    release = threading.Event()
    held = _AdvisingResult(0, release)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            worker = _converting(held)
            con.execute("SELECT 1 AS a").to_arrow_table()
        finally:
            release.set()
        worker.join(timeout=30)
    assert [w for w in caught if _dbutil._DBAPI_ARROW_ADVISORY in str(w.message)]


def test_the_advisory_stays_silenced_under_error_filters_and_context_aware_warnings():
    """`-W error` must not turn gffbase's own advisory into an exception, and
    under Python 3.14's `-X context_aware_warnings` -- where filters belong to
    a thread's context -- every thread's conversion stays silent too. Older
    Pythons ignore the `-X` option, so there the second run repeats the first."""
    code = textwrap.dedent(
        """
        import threading, warnings
        import pyarrow as pa
        from gffbase import _dbutil

        class Advising:
            def __init__(self, n, barrier):
                self.n, self.barrier = n, barrier
            def to_arrow_table(self):
                self.barrier.wait(timeout=30)
                advisory = f"{_dbutil._DBAPI_ARROW_ADVISORY} (call {self.n})"
                warnings.warn(advisory, UserWarning, stacklevel=2)
                return pa.table({"n": [self.n]})

        before = list(warnings.filters)
        barrier = threading.Barrier(4)
        tables, errors = {}, []
        def convert(n):
            try:
                tables[n] = _dbutil.to_arrow(Advising(n, barrier)).to_pydict()
            except Exception as exc:
                errors.append(repr(exc))
        workers = [threading.Thread(target=convert, args=(n,)) for n in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
        assert not errors, errors
        assert tables == {n: {"n": [n]} for n in range(4)}, tables
        assert list(warnings.filters) == before
        print("ok")
        """
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    for flags in ([], ["-X", "context_aware_warnings=1"]):
        proc = subprocess.run(
            [sys.executable, *flags, "-W", "error::UserWarning", "-c", code],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            env=env,
            timeout=120,
        )
        assert proc.returncode == 0 and proc.stdout.strip() == "ok", (flags, proc.stderr)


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


@needs_open_result_rule
def test_register_can_replace_an_unread_result_as_a_query_would():
    con = duckdb.connect()
    con.execute("SELECT 42")  # never read
    _dbutil.register(con, "__x", pa.table({"a": [1]}), replace_unread=True)
    assert con.execute("SELECT a FROM __x").fetchall() == [(1,)]


def test_a_staged_batch_replaces_an_unread_result_as_its_first_query_would(db, monkeypatch):
    """A batch over the threshold stages its anchors before its first query,
    and DuckDB 2 refuses to stage while a result is unread. A batch below the
    threshold replaces an unread result with its first query; so must one
    above it."""
    from gffbase import interface

    monkeypatch.setattr(interface, "_STAGED_ANCHORS_MIN", 1)
    db.execute("SELECT * FROM features")  # never read
    assert db.children_batched(["g1", "t1"]).num_rows == 7 + 4
    assert_connection_free(db.conn)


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
# A new file's storage format: portable under DuckDB 2, chosen by pragmas
# ---------------------------------------------------------------------------


def _storage_version(path) -> str:
    con = duckdb.connect(str(path), read_only=True)
    try:
        return _dbutil.scalar(
            con,
            "SELECT tags['storage_version'] FROM duckdb_databases() "
            "WHERE database_name = current_database()",
        )
    finally:
        con.close()


def _plain_file(path, **config) -> str:
    """The storage version DuckDB itself gives a new file, with `config`."""
    con = duckdb.connect(str(path), config=config) if config else duckdb.connect(str(path))
    con.execute("CREATE TABLE t AS SELECT 1 AS a")
    con.close()
    return _storage_version(path)


def test_the_portable_format_is_the_newest_the_oldest_supported_duckdb_reads():
    """`PORTABLE_STORAGE_VERSION` must be readable by the DuckDB floor in
    pyproject.toml, and should move with it: a newer floor reads newer formats."""
    import tomllib

    from packaging.requirements import Requirement
    from packaging.version import Version

    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    duck = next(r for r in map(Requirement, project["dependencies"]) if r.name == "duckdb")
    floor = min(Version(spec.version) for spec in duck.specifier if spec.operator == ">=")
    portable = Version(_dbutil.PORTABLE_STORAGE_VERSION.removeprefix("v"))
    assert portable <= floor
    assert (portable.major, portable.minor) == (floor.major, floor.minor)


def test_a_new_file_is_portable_under_duckdb_2_and_duckdbs_default_under_1(tmp_path):
    """Left to itself, DuckDB 2 writes its own format, which no DuckDB 1.x
    opens; DuckDB 1.x's default is already readable by every supported DuckDB."""
    create_db(str(DATA / "hierarchy.gff3"), str(tmp_path / "built.duckdb")).close()
    expected = (
        _plain_file(tmp_path / "plain.duckdb")
        if ON_DUCKDB_1
        else f"{_dbutil.PORTABLE_STORAGE_VERSION}+"
    )
    assert _storage_version(tmp_path / "built.duckdb") == expected


@pytest.mark.parametrize("version", ["v1.2.0", "latest"])
def test_pragmas_choose_a_new_files_storage_format(tmp_path, version):
    """DuckDB reads `storage_compatibility_version` only while it creates a
    file; set afterwards, as `pragmas=` used to be, it changed nothing."""
    create_db(
        str(DATA / "hierarchy.gff3"),
        str(tmp_path / "built.duckdb"),
        pragmas={"storage_compatibility_version": version},
    ).close()
    expected = _plain_file(tmp_path / "plain.duckdb", storage_compatibility_version=version)
    assert _storage_version(tmp_path / "built.duckdb") == expected


def test_writes_keep_a_files_storage_format(tmp_path):
    """DuckDB keeps a file's format when it writes to it, so a portable file
    stays portable through `update()` -- and an older file, older."""
    path = str(tmp_path / "built.duckdb")
    create_db(
        str(DATA / "hierarchy.gff3"), path, pragmas={"storage_compatibility_version": "v1.2.0"}
    ).close()
    db = gffbase.FeatureDB(path)
    db.update([feature_from_line("chrZ\tsrc\tgene\t1\t100\t.\t+\t.\tID=later")])
    db.conn.execute("CHECKPOINT")
    db.close()
    assert _storage_version(path) == "v1.2.0+"
    assert "later" in gffbase.FeatureDB(path, read_only=True)


def test_an_unknown_storage_version_is_refused_and_leaves_no_file(tmp_path):
    with pytest.raises(duckdb.InvalidInputException, match="v9.9.9"):
        create_db(
            str(DATA / "hierarchy.gff3"),
            str(tmp_path / "built.duckdb"),
            pragmas={"storage_compatibility_version": "v9.9.9"},
        )
    assert sorted(path.name for path in tmp_path.iterdir()) == []


def test_an_in_memory_database_ignores_the_storage_setting():
    db = create_db(
        str(DATA / "hierarchy.gff3"),
        ":memory:",
        pragmas={"storage_compatibility_version": "v1.2.0"},
    )
    assert "g1" in db


# ---------------------------------------------------------------------------
# A database built under DuckDB 2 is one-way: 1.x cannot read its storage
# ---------------------------------------------------------------------------

BUILT_BY_DUCKDB_2 = DATA / "duckdb2" / "hierarchy.duckdb.gz"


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
    # The fixture must stay in DuckDB 2's own format, or the 1.x test above
    # proves nothing: regenerated without `storage_compatibility_version`
    # 'latest', gffbase now writes a file DuckDB 1.x opens.
    assert _storage_version(built_by_duckdb_2) == "v2.0.0+"
    db = gffbase.FeatureDB(built_by_duckdb_2, read_only=True)
    assert {f.id for f in db.children("g1", level=1)} == {"t1", "t2"}
    assert db.children_batched(["g1"]).num_rows == 7
    assert gffbase.validate_db(db).ok
