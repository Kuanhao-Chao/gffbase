"""`IngestStats.stages`: where ingest time goes, per stage."""

from __future__ import annotations

import time

import pytest
from gffbase._options import IngestOptions
from gffbase.ingest import from_file

GFF3 = (
    "chr1\tt\tgene\t1\t100\t.\t+\t.\tID=g1\n"
    "chr1\tt\tmRNA\t1\t100\t.\t+\t.\tID=t1;Parent=g1\n"
    "chr1\tt\texon\t1\t50\t.\t+\t.\tID=e1;Parent=t1\n"
)
GTF = 'chr1\tt\texon\t1\t50\t.\t+\t.\tgene_id "G"; transcript_id "T";\n'


def _stats(tmp_path, text, name, **kw):
    path = tmp_path / name
    path.write_text(text)
    t0 = time.perf_counter()
    _, stats = from_file(str(path), ":memory:", **kw)
    return stats, time.perf_counter() - t0


def test_every_stage_is_timed_in_order(tmp_path):
    stats, wall = _stats(tmp_path, GFF3, "a.gff3")
    assert list(stats.stages)[:3] == ["setup", "parse", "append"]
    assert "edges" in stats.stages and "gtf_inference" not in stats.stages
    assert {"closure", "indexes", "stats"} <= set(stats.stages)
    assert all(v >= 0 for v in stats.stages.values())
    # The stages partition the build: nothing large goes uncharged.
    assert sum(stats.stages.values()) <= wall


def test_a_gtf_reports_its_inference_stage(tmp_path):
    stats, _ = _stats(tmp_path, GTF, "a.gtf")
    assert "gtf_inference" in stats.stages and "edges" not in stats.stages


def test_strict_mode_reports_validation(tmp_path):
    stats, _ = _stats(tmp_path, GFF3, "a.gff3", options=IngestOptions(mode="strict"))
    assert "validate" in stats.stages


def test_the_trace_prints_each_stage(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GFFBASE_INGEST_TRACE", "1")
    stats, _ = _stats(tmp_path, GFF3, "a.gff3")
    err = capsys.readouterr().err
    for stage in stats.stages:
        assert f"gffbase ingest: {stage} " in err


def test_no_trace_by_default(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GFFBASE_INGEST_TRACE", raising=False)
    _stats(tmp_path, GFF3, "a.gff3")
    assert "gffbase ingest:" not in capsys.readouterr().err


def _threads(tmp_path, **kw):
    path = tmp_path / "t.gff3"
    path.write_text(GFF3)
    con, _ = from_file(str(path), ":memory:", **kw)
    return int(con.execute("SELECT current_setting('threads')").fetchone()[0])


def test_ingest_uses_at_most_eight_threads_by_default(tmp_path, monkeypatch):
    """Threads past a handful bought MANE no time and cost 1.2 GiB of RSS."""
    import os

    from gffbase._dbutil import DEFAULT_THREADS

    monkeypatch.delenv("GFFBASE_THREADS", raising=False)
    monkeypatch.delenv("GFFUTILS2_THREADS", raising=False)
    assert _threads(tmp_path) == min(DEFAULT_THREADS, os.cpu_count() or 1)


def test_the_environment_and_pragmas_override_the_thread_default(tmp_path, monkeypatch):
    monkeypatch.setenv("GFFBASE_THREADS", "3")
    assert _threads(tmp_path) == 3
    options = IngestOptions(pragmas={"threads": 2})
    assert _threads(tmp_path, options=options) == 2


# ---------------------------------------------------------------------------
# The memory budget
# ---------------------------------------------------------------------------


def _limit(con) -> int:
    from gffbase.ingest import _setting_bytes

    return _setting_bytes(con.execute("SELECT current_setting('memory_limit')").fetchone()[0])


def test_a_file_ingest_runs_under_the_budget_and_hands_back_duckdbs_limit(tmp_path, monkeypatch):
    import duckdb
    from gffbase import ingest

    default = _limit(duckdb.connect())
    seen = []
    real = ingest._add_features_primary_key
    monkeypatch.setattr(
        ingest, "_add_features_primary_key", lambda con: (seen.append(_limit(con)), real(con))
    )
    path = tmp_path / "a.gff3"
    path.write_text(GFF3)
    con, _ = from_file(str(path), str(tmp_path / "a.duckdb"))
    assert seen == [pytest.approx(ingest.INGEST_MEMORY_LIMIT, rel=0.01)]
    assert _limit(con) == pytest.approx(default, rel=0.01)


def test_release_hands_back_a_limit_duckdb_applies(tmp_path, monkeypatch):
    """DuckDB 1.x's `RESET memory_limit` reports the default but leaves the
    last limit in force, so what ran after `release` -- validation, the
    stats, the checkpoint at close -- ran at the budget's limit. GENCODE's
    INV-15a took 21 s rather than 1 under DuckDB 1.5.5."""
    import duckdb
    from gffbase import ingest

    monkeypatch.setattr(ingest, "INGEST_MEMORY_LIMIT", 32 * 2**20)
    dbfn = str(tmp_path / "r.duckdb")
    con = duckdb.connect(dbfn)
    budget = ingest._MemoryBudget(con, dbfn, None)
    assert budget.active
    con.execute("SELECT 1").fetchone()
    budget.release()
    # One aggregate state of 80 MB, which cannot spill: it needs the limit
    # DuckDB reports, not the 32 MiB the budget held.
    assert con.execute("SELECT len(list(range)) FROM range(10000000)").fetchone() == (10_000_000,)


@pytest.mark.parametrize("case", ["in_memory", "caller_chose"])
def test_the_budget_stays_out_of_the_way(case, tmp_path, monkeypatch):
    import duckdb
    from gffbase import ingest

    seen = []
    real = ingest._add_features_primary_key
    monkeypatch.setattr(
        ingest, "_add_features_primary_key", lambda con: (seen.append(_limit(con)), real(con))
    )
    path = tmp_path / "a.gff3"
    path.write_text(GFF3)
    if case == "in_memory":
        from_file(str(path), ":memory:")
        assert seen == [pytest.approx(_limit(duckdb.connect()), rel=0.01)]
    else:
        from_file(
            str(path),
            str(tmp_path / "a.duckdb"),
            options=IngestOptions(pragmas={"memory_limit": "3GB"}),
        )
        # DuckDB reports sizes to 0.1 GiB ("2.7 GiB" for 3 GB).
        assert seen == [pytest.approx(3 * 10**9, rel=0.05)]


def test_a_step_that_runs_out_is_retried_with_twice_the_limit(tmp_path, caplog):
    import logging

    import duckdb
    from gffbase.ingest import INGEST_MEMORY_LIMIT, _MemoryBudget

    con = duckdb.connect(str(tmp_path / "b.duckdb"))
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    attempts = []

    def step():
        attempts.append(_limit(con))
        if len(attempts) < 3:
            raise duckdb.OutOfMemoryException("out of memory")
        return "done"

    with caplog.at_level(logging.INFO, logger="gffbase.ingest"):
        assert budget.run(step) == "done"
    assert attempts == [pytest.approx(INGEST_MEMORY_LIMIT * k, rel=0.01) for k in (1, 2, 4)]
    assert "raising DuckDB's memory limit" in caplog.text


def test_running_out_at_the_ceiling_is_an_error(tmp_path):
    import duckdb
    from gffbase.ingest import _MemoryBudget

    con = duckdb.connect(str(tmp_path / "c.duckdb"))
    budget = _MemoryBudget(con, str(tmp_path / "c.duckdb"), None)

    def step():
        raise duckdb.OutOfMemoryException("out of memory")

    with pytest.raises(duckdb.OutOfMemoryException, match=r"\(its default\)") as info:
        budget.run(step)
    assert budget.limit == budget.ceiling
    # Not DuckDB's text alone: where it spills, and what to change.
    assert str(tmp_path / "c.duckdb.tmp") in str(info.value)
    assert "pragmas={'temp_directory'" in str(info.value)
    assert str(info.value.__cause__) == "out of memory"


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConnection:
    """Just enough of a DuckDB connection for `_MemoryBudget`.

    `current_setting(...)` reads answer from `settings`. `fail` maps a
    statement's first word(s) and its occurrence (1 for its first run) to the
    exception that run raises -- which is how a database DuckDB invalidated
    behaves: one statement runs out of memory, and the ones after it fail.
    `log` lists what ran, on this connection and on its cursors, which are
    connections of their own to the same database.
    """

    KINDS = ("BEGIN", "COMMIT", "ROLLBACK", "CHECKPOINT", "SET memory_limit")

    def __init__(self, settings: dict, fail: dict):
        self.settings = settings
        self.fail = fail
        self.seen: dict[str, int] = {}
        self.log: list[tuple[str, str]] = []
        self.name = "main"

    def cursor(self):
        other = _FakeConnection(self.settings, self.fail)
        other.seen, other.log, other.name = self.seen, self.log, "second"
        return other

    def close(self):
        self.log.append((self.name, "close"))

    def execute(self, sql, params=None):
        import re

        setting = re.fullmatch(r"SELECT current_setting\('(\w+)'\)", sql)
        if setting:
            return _Rows([(self.settings[setting.group(1)],)])
        kind = next((k for k in self.KINDS if sql.startswith(k)), sql)
        self.seen[kind] = self.seen.get(kind, 0) + 1
        self.log.append((self.name, sql))
        exc = self.fail.get((kind, self.seen[kind]))
        if exc is not None:
            raise exc
        return _Rows([])


def _settings(tmp_path) -> dict:
    return {
        "memory_limit": "4.0 GiB",
        "temp_directory": str(tmp_path / "b.duckdb.tmp"),  # not created until DuckDB spills
        "max_temp_directory_size": "90% of available disk space",
    }


INVALIDATED = (
    "FATAL Error: Failed: database has been invalidated because of a previous fatal error."
)


def test_an_invalidated_database_after_running_out_is_reported_as_running_out(tmp_path):
    """F11, as T14d hit it on a nearly full disk: a step ran out, the rollback
    before its retry ran out too, DuckDB invalidated the database, and what
    surfaced was the next BEGIN's FatalException -- nothing about memory,
    the disk, or what to change."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    con = _FakeConnection(
        _settings(tmp_path),
        {
            ("ROLLBACK", 1): duckdb.OutOfMemoryException("Out of Memory Error: rollback"),
            ("BEGIN", 2): duckdb.FatalException(INVALIDATED),
        },
    )
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    first = duckdb.OutOfMemoryException("Out of Memory Error: failed to offload data block")

    def step():
        raise first

    with pytest.raises(duckdb.OutOfMemoryException) as info:
        budget.stage(step, {})
    message = str(info.value)
    assert info.value.__cause__ is first
    assert "at a memory limit of 1.0 GiB" in message  # the retry's, below the 4.0 GiB default
    assert "invalidated the database" in message and INVALIDATED in message
    assert f"spills to {tmp_path / 'b.duckdb.tmp'}, on a disk with " in message
    assert " GiB free (max_temp_directory_size: 90% of available disk space)" in message
    assert "pragmas={'temp_directory'" in message and "pragmas={'memory_limit'" in message


def test_a_step_whose_rollback_needs_more_memory_is_still_retried(tmp_path, monkeypatch):
    """A rollback reads back what the step spilled. At the limit the step ran
    out at, it ran out as well, and DuckDB invalidated the database: ingest
    stopped where twice the limit would have done. Real DuckDB, because the
    fix rests on what DuckDB lets a second connection do meanwhile."""
    import duckdb
    from gffbase import ingest

    monkeypatch.setattr(ingest, "INGEST_MEMORY_LIMIT", 40 * 2**20)
    dbfn = str(tmp_path / "rollback.duckdb")
    con = duckdb.connect(dbfn)
    con.execute("SET threads = 4")
    con.execute(
        "CREATE TABLE t AS SELECT i AS id, (i % 7)::INTEGER AS seg, 'v' || i AS v "
        "FROM range(3000000) r(i)"
    )
    con.execute("CHECKPOINT")
    before = con.execute("SELECT COUNT(*), SUM(seg), MAX(v) FROM t").fetchone()
    # Room to spill for a while, so that there is something to read back.
    con.execute("SET max_temp_directory_size = '30MB'")
    budget = ingest._MemoryBudget(con, dbfn, None)
    assert budget.active
    limits = []

    def step():
        limits.append(budget.limit)
        if len(limits) == 1:
            con.execute("UPDATE t SET v = v || 'x', seg = seg + 1")
        return con.execute("SELECT COUNT(*), SUM(seg), MAX(v) FROM t").fetchone()

    assert budget.stage(step, {}) == before
    assert limits == [40 * 2**20, 80 * 2**20]
    assert _limit(con) == pytest.approx(80 * 2**20, rel=0.01)
    con.close()


def test_the_rollback_before_a_retry_runs_with_all_the_memory_there_is(tmp_path):
    """A failed transaction takes no statement but ROLLBACK, so a second
    connection raises the limit, which is the whole database's. The retry then
    starts at twice the limit that ran out, not at everything."""
    import duckdb
    from gffbase.ingest import INGEST_MEMORY_LIMIT, _MemoryBudget

    con = _FakeConnection(_settings(tmp_path), {})
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    attempts = []

    def short_once():
        attempts.append(budget.limit)
        if len(attempts) == 1:
            raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")

    con.log.clear()
    budget.stage(short_once, {})
    assert attempts == [INGEST_MEMORY_LIMIT, 2 * INGEST_MEMORY_LIMIT]
    assert con.log == [
        ("main", "BEGIN TRANSACTION"),
        ("second", f"SET memory_limit = '{4 * 2**30}B'"),
        ("second", "close"),
        ("main", "ROLLBACK"),
        ("main", f"SET memory_limit = '{2 * INGEST_MEMORY_LIMIT}B'"),
        ("main", "BEGIN TRANSACTION"),
        ("main", "COMMIT"),
    ]


def test_a_retry_keeps_the_full_limit_when_duckdb_cannot_lower_it(tmp_path):
    """Lowering the limit makes DuckDB write out what no longer fits, and it
    refuses when it cannot, on a full disk for example. The retry then has
    more memory than planned, which is no reason to stop."""
    import duckdb
    from gffbase.ingest import INGEST_MEMORY_LIMIT, _MemoryBudget

    con = _FakeConnection(
        _settings(tmp_path),
        # 1 is the budget's own start, 2 the raise before the rollback.
        {("SET memory_limit", 3): duckdb.OutOfMemoryException("Failed to change memory limit")},
    )
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    attempts = []

    def short_once():
        attempts.append(budget.limit)
        if len(attempts) == 1:
            raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")
        return "done"

    assert budget.stage(short_once, {}) == "done"
    assert attempts == [INGEST_MEMORY_LIMIT, budget.ceiling]


def test_a_checkpoint_that_runs_out_is_reported_as_running_out(tmp_path):
    """A checkpoint that runs out is a FatalException outright, and putting
    the step limit back then fails as well; that second failure must not
    replace the error that explains the first."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    con = _FakeConnection(
        _settings(tmp_path),
        {
            ("CHECKPOINT", 1): duckdb.FatalException(
                INVALIDATED + ' Original error: "Out of Memory Error: could not allocate block"'
            ),
            ("SET memory_limit", 3): duckdb.FatalException(INVALIDATED),
        },
    )
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    with pytest.raises(duckdb.OutOfMemoryException, match=r"of 4\.0 GiB \(its default\)"):
        budget.checkpoint()


def test_a_fatal_error_unrelated_to_memory_is_left_alone(tmp_path):
    import duckdb
    from gffbase.ingest import _MemoryBudget

    budget = _MemoryBudget(
        _FakeConnection(_settings(tmp_path), {}), str(tmp_path / "b.duckdb"), None
    )

    def step():
        raise duckdb.FatalException("FATAL Error: I/O error writing block")

    with pytest.raises(duckdb.FatalException, match="I/O error"):
        budget.run(step)


@pytest.mark.parametrize("later", ["run", "stage", "checkpoint"])
def test_a_fatal_error_after_a_recovered_shortage_is_left_alone(tmp_path, later):
    """Running out in one step and recovering says nothing about a fatal error
    in a later one. A step that ran out and succeeded at twice the limit left
    its error behind, and the next FatalException -- here a full disk while
    checkpointing -- was reported as running out of memory, with advice about
    `memory_limit` and the old error as its cause."""
    import duckdb
    from gffbase.ingest import INGEST_MEMORY_LIMIT, _MemoryBudget

    disk_full = duckdb.FatalException(
        "FATAL Error: Failed to create checkpoint because of error: "
        "Could not write file: No space left on device"
    )
    con = _FakeConnection(_settings(tmp_path), {("CHECKPOINT", 1): disk_full})
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    attempts = []

    def short_once():
        attempts.append(budget.limit)
        if len(attempts) == 1:
            raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")
        return "done"

    assert budget.stage(short_once, {}) == "done"
    assert attempts == [INGEST_MEMORY_LIMIT, 2 * INGEST_MEMORY_LIMIT]

    def fails():
        raise disk_full

    with pytest.raises(duckdb.FatalException, match="No space left on device") as info:
        if later == "run":
            budget.run(fails)
        elif later == "stage":
            budget.stage(fails, {})
        else:
            budget.checkpoint()
    assert info.value is disk_full


def test_free_space_is_unknown_when_no_part_of_the_path_exists(monkeypatch):
    """A temp directory on a drive that does not exist (Windows) leaves no
    directory to measure; the error then says "unknown free space"."""
    import os

    from gffbase.ingest import _free_space

    monkeypatch.setattr(os.path, "isdir", lambda path: False)
    assert _free_space(os.path.join("no", "such", "place")) is None


def test_running_out_with_spilling_off_says_so(tmp_path):
    """With `temp_directory` empty DuckDB cannot spill at all, and the error
    has to say that -- not name a directory and a disk that do not exist."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    settings = {**_settings(tmp_path), "temp_directory": ""}
    budget = _MemoryBudget(_FakeConnection(settings, {}), str(tmp_path / "b.duckdb"), None)
    budget.limit = budget.ceiling

    def step():
        raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")

    with pytest.raises(duckdb.OutOfMemoryException) as info:
        budget.run(step)
    message = str(info.value)
    assert "Spilling to disk is off (temp_directory is empty)" in message
    assert "spills to" not in message
    assert "pragmas={'temp_directory'" in message and "pragmas={'memory_limit'" in message


def test_without_a_budget_running_out_is_duckdbs_own_error(tmp_path):
    """An in-memory database, or a caller's own `memory_limit`, leaves the
    budget inactive: a step that runs out is not retried, and the caller gets
    DuckDB's exception itself, since there is no gffbase limit to explain."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    budget = _MemoryBudget(_FakeConnection(_settings(tmp_path), {}), ":memory:", None)
    assert not budget.active
    first = duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")
    calls = []

    def step():
        calls.append(1)
        raise first

    with pytest.raises(duckdb.OutOfMemoryException) as info:
        budget.run(step)
    assert info.value is first
    assert calls == [1]


def test_a_commit_that_runs_out_is_retried_and_any_other_is_not(tmp_path):
    """DuckDB reports running out while committing as a TransactionException
    that says so; the budget treats it as running out. Any other
    TransactionException -- a write conflict, say -- is no reason to retry."""
    import duckdb
    from gffbase.ingest import INGEST_MEMORY_LIMIT, _MemoryBudget

    budget = _MemoryBudget(
        _FakeConnection(_settings(tmp_path), {}), str(tmp_path / "b.duckdb"), None
    )
    attempts = []

    def short_once():
        attempts.append(budget.limit)
        if len(attempts) == 1:
            raise duckdb.TransactionException(
                "TransactionContext Error: Failed to commit: Out of Memory Error: could not allocate"
            )
        return "done"

    assert budget.run(short_once) == "done"
    assert attempts == [INGEST_MEMORY_LIMIT, 2 * INGEST_MEMORY_LIMIT]

    conflict = duckdb.TransactionException("TransactionContext Error: Conflict on update!")

    def conflicting():
        raise conflict

    with pytest.raises(duckdb.TransactionException) as info:
        budget.run(conflicting)
    assert info.value is conflict


def test_a_stage_that_fails_for_another_reason_is_rolled_back_and_raised(tmp_path):
    """A stage runs in a transaction. When it fails for a reason other than
    memory, the transaction is rolled back -- leaving nothing half-done for
    the caller's own error handling -- and the error is the stage's own."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    con = _FakeConnection(_settings(tmp_path), {})
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    conflict = duckdb.TransactionException("TransactionContext Error: Conflict on update!")
    state = {"rows": 1}

    def step():
        state["rows"] = 2
        raise conflict

    with pytest.raises(duckdb.TransactionException) as info:
        budget.stage(step, state)
    assert info.value is conflict
    assert con.seen.get("ROLLBACK") == 1
    assert con.seen.get("COMMIT") is None


def test_a_fatal_error_inside_a_stage_after_running_out_is_reported_as_running_out(tmp_path):
    """The step itself, or the SET that raises the limit for its retry, can be
    what meets an invalidated database. Either way the error has to name the
    shortage that caused it."""
    import duckdb
    from gffbase.ingest import _MemoryBudget

    con = _FakeConnection(
        _settings(tmp_path), {("SET memory_limit", 2): duckdb.FatalException(INVALIDATED)}
    )
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    first = duckdb.OutOfMemoryException("Out of Memory Error: failed to offload data block")

    def step():
        raise first

    with pytest.raises(duckdb.OutOfMemoryException, match="invalidated the database") as info:
        budget.run(step)
    assert info.value.__cause__ is first

    con = _FakeConnection(_settings(tmp_path), {})
    budget = _MemoryBudget(con, str(tmp_path / "b.duckdb"), None)
    calls = []

    def short_then_fatal():
        calls.append(1)
        if len(calls) == 1:
            raise first
        raise duckdb.FatalException(INVALIDATED)

    with pytest.raises(duckdb.OutOfMemoryException, match="invalidated the database") as info:
        budget.stage(short_then_fatal, {})
    assert info.value.__cause__ is first


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("805.7 GiB", int(805.7 * 2**30)),
        ("976.5 MiB", int(976.5 * 2**20)),
        ("512 KB", 512_000),
        ("3GB", 3 * 10**9),
        ("unlimited", None),
    ],
)
def test_duckdb_size_settings_are_read(text, expected):
    from gffbase.ingest import _setting_bytes

    assert _setting_bytes(text) == expected


GTF_TWO = (
    'chr1\tt\texon\t1\t50\t.\t+\t.\tgene_id "G"; transcript_id "T1";\n'
    'chr1\tt\texon\t80\t100\t.\t+\t.\tgene_id "G"; transcript_id "T2";\n'
    'chr1\tt\texon\t200\t300\t.\t+\t.\tgene_id "H"; transcript_id "T3";\n'
)


def _dump(con):
    """Every row of the tables a stage writes, as sets -- `bbox` aside, which
    exists only when the R-tree was built."""
    has_bbox = con.execute(
        "SELECT count(*) FROM duckdb_columns() WHERE table_name = 'features' "
        "AND column_name = 'bbox'"
    ).fetchone()[0]
    out = {}
    for table in ("features", "attributes", "edges", "closure", "autoincrements"):
        select = "* EXCLUDE (bbox)" if table == "features" and has_bbox else "*"
        out[table] = sorted(map(repr, con.execute(f"SELECT {select} FROM {table}").fetchall()))
    return out


def test_gtf_inference_that_runs_out_is_rolled_back_and_rerun(tmp_path, monkeypatch, caplog):
    """A multi-statement step cannot just be called again: it is rolled back,
    its counters restored, and rerun with more memory -- to the same result."""
    import logging

    import duckdb
    from gffbase import ingest

    path = tmp_path / "a.gtf"
    path.write_text(GTF_TWO)
    clean, _ = from_file(str(path), str(tmp_path / "clean.duckdb"))
    expected = _dump(clean)

    real = ingest._synthesize_genes
    calls = []

    def once_out_of_memory(*args, **kwargs):
        calls.append(1)
        n = real(*args, **kwargs)
        if len(calls) == 1:  # after its writes, so the rollback has work to do
            raise duckdb.OutOfMemoryException("out of memory")
        return n

    monkeypatch.setattr(ingest, "_synthesize_genes", once_out_of_memory)
    with caplog.at_level(logging.INFO, logger="gffbase.ingest"):
        con, _ = from_file(str(path), str(tmp_path / "retried.duckdb"))
    assert len(calls) == 2
    assert "raising DuckDB's memory limit" in caplog.text
    assert _dump(con) == expected


def test_no_automatic_checkpoint_while_the_budget_holds(tmp_path, monkeypatch):
    """A checkpoint that runs out of memory is a FatalException, which no
    retry can recover from; the one checkpoint happens at close."""
    from gffbase import ingest

    seen = []
    real = ingest._add_features_primary_key

    def spy(con):
        seen.append(con.execute("SELECT current_setting('checkpoint_threshold')").fetchone()[0])
        return real(con)

    monkeypatch.setattr(ingest, "_add_features_primary_key", spy)
    path = tmp_path / "a.gff3"
    path.write_text(GFF3)
    con, _ = from_file(str(path), str(tmp_path / "a.duckdb"))
    assert "GiB" in seen[0] and float(seen[0].split()[0]) > 900
    assert con.execute("SELECT current_setting('checkpoint_threshold')").fetchone()[0] == "16.0 MiB"


def test_a_handle_opened_on_a_file_uses_the_same_default(tmp_path, monkeypatch):
    """DuckDB's own default is every core, which a per-call query pays for."""
    import os

    from gffbase import FeatureDB
    from gffbase._dbutil import DEFAULT_THREADS

    path = tmp_path / "a.gff3"
    path.write_text(GFF3)
    con, _ = from_file(str(path), str(tmp_path / "a.duckdb"))
    con.close()

    def opened():
        db = FeatureDB(str(tmp_path / "a.duckdb"), read_only=True)
        try:
            return int(db.conn.execute("SELECT current_setting('threads')").fetchone()[0])
        finally:
            db.close()

    monkeypatch.delenv("GFFBASE_THREADS", raising=False)
    monkeypatch.delenv("GFFUTILS2_THREADS", raising=False)
    assert opened() == min(DEFAULT_THREADS, os.cpu_count() or 1)
    monkeypatch.setenv("GFFBASE_THREADS", "2")
    assert opened() == 2


def test_a_fatal_error_building_the_rtree_is_not_a_reason_to_go_without(tmp_path):
    """`_finalize_rtree` falls back to the B-tree on an ordinary error, but a
    FatalException means DuckDB invalidated the database; it has to reach
    `_MemoryBudget.run`, not be taken for "no R-tree"."""
    import duckdb
    from gffbase.ingest import _finalize_rtree

    class Invalidated:
        def execute(self, sql, params=None):
            raise duckdb.FatalException(INVALIDATED)

    class NoSpatial:
        def execute(self, sql, params=None):
            raise duckdb.CatalogException("Catalog Error: unknown index type RTREE")

    with pytest.raises(duckdb.FatalException):
        _finalize_rtree(Invalidated())
    assert _finalize_rtree(NoSpatial()) is False


def test_strict_validation_runs_with_duckdbs_own_limit(tmp_path, monkeypatch):
    """Validation only reads, so the budget has nothing to protect there --
    and under 512 MiB its checks spilled: GENCODE's took 33 s rather than 5,
    and INV-6 could not run at all. It used to inherit the limit fusion had
    raised to 4 GiB; fusion no longer needs to raise it."""
    import duckdb
    from gffbase import ingest, validate

    seen = []
    real = validate.validate_db

    def spy(con, *args, **kwargs):
        seen.append(_limit(con))
        return real(con, *args, **kwargs)

    monkeypatch.setattr(validate, "validate_db", spy)
    path = tmp_path / "v.gff3"
    path.write_text(GFF3)
    from_file(str(path), str(tmp_path / "v.duckdb"), options=IngestOptions(mode="strict"))
    assert seen == [pytest.approx(_limit(duckdb.connect()), rel=0.01)]
    assert seen[0] > ingest.INGEST_MEMORY_LIMIT


def _most_rows_in_one_step(plan: dict) -> int:
    """The largest row count any operator of an analyzed plan put out."""
    own = int(plan.get("operator_cardinality") or 0)
    return max([own, *map(_most_rows_in_one_step, plan.get("children", []))])


def test_inferring_gtf_parents_never_pairs_rows_by_chromosome_alone(tmp_path, monkeypatch):
    """The statement that inserts the inferred genes joined exons, attributes
    and the map of parents in one go, and left the order to DuckDB. For lines
    with six attributes, 1.x joined exons to genes on sequence and strand
    first: 650,000 rows for the 1,000 genes here, and four times as many for
    twice the genes.

    Counted in rows rather than seconds, so that it holds on any machine."""
    import json
    import re

    from gffbase import ingest, schema

    genes = 1000
    path = tmp_path / "exons.gtf"
    path.write_text(
        "".join(
            f"chr{g % 20 + 1}\ts\texon\t{g * 50 + 1 + i * 700}\t{g * 50 + 91 + i * 700}\t.\t+\t.\t"
            f'gene_id "g{g}"; transcript_id "t{g}"; gene_name "GENE{g}"; '
            f'transcript_name "TR{g}-201"; tag "basic"; note "segment {i} of {g}";\n'
            for g in range(genes)
            for i in range(12)
        )
    )
    most = {}

    def analyzed(name, sql, params):
        real = getattr(ingest, name)

        def run(con, subfeature, *args):
            select = sql[re.search(r"^(WITH|SELECT)\b", sql, re.M).start() :]
            plan = con.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {select}", params).fetchone()[1]
            plan = json.loads(plan)
            most[name] = _most_rows_in_one_step(plan[0] if isinstance(plan, list) else plan)
            return real(con, subfeature, *args)

        monkeypatch.setattr(ingest, name, run)

    analyzed(
        "_synthesize_transcripts",
        schema.GTF_SYNTHESIZE_TRANSCRIPTS,
        ["transcript_id", "exon", "test"],
    )
    analyzed("_synthesize_genes", schema.GTF_SYNTHESIZE_GENES, ["gene_id", "exon", "test"])
    con, stats = from_file(str(path), str(tmp_path / "exons.duckdb"))
    assert con.execute(
        "SELECT featuretype, COUNT(*) FROM features GROUP BY 1 ORDER BY 1"
    ).fetchall() == [("exon", 12 * genes), ("gene", genes), ("transcript", genes)]
    # Every exon and every inferred transcript once is 13,000.
    assert set(most) == {"_synthesize_transcripts", "_synthesize_genes"}
    assert max(most.values()) <= 14 * genes, most
