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
"""Upgrading a schema v1 database.

Everything here runs against `tests/data/v1/schema_v1.duckdb.gz` -- a REAL
database written by the gffbase code that predates v2, not a v2 database
stripped back to a v1 shape. That distinction matters: a reconstruction tests
the migration against my model of v1, and this tests it against v1.

The property the migration has to have is narrow and absolute: **no query may
answer differently afterwards**. It is run automatically when a v1 database is
opened, so a migration that quietly changed a result would change it under
callers who never asked for anything. Re-fusing v1's `x_1` rows into
discontinuous features is a result change, which is why it lives in a separate,
explicitly-invoked `coalesce_multipart`.
"""

from __future__ import annotations

import gzip
import shutil
from pathlib import Path

import duckdb
import pytest
from gffbase import FeatureDB, SchemaVersionError, create_db
from gffbase.migrate import coalesce_multipart, migrate_v1_to_v2
from gffbase.validate import validate_db

from tests._commit_fails import CommitFails

V1_DIR = Path(__file__).parent / "data" / "v1"
V1_SOURCE = V1_DIR / "schema_v1_source.gff3"


@pytest.fixture
def v1_db(tmp_path) -> Path:
    """A writable copy of the real v1 database."""
    path = tmp_path / "v1.duckdb"
    with gzip.open(V1_DIR / "schema_v1.duckdb.gz", "rb") as src, open(path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return path


def _snapshot(db) -> dict:
    """Everything a caller can observe, for a before/after comparison."""
    ids = sorted(f.id for f in db.all_features())
    return {
        "lines": [str(f) for f in db.all_features()],
        "ids": ids,
        "featuretypes": sorted(db.featuretypes()),
        "counts": {t: db.count_features_of_type(t) for t in sorted(db.featuretypes())},
        "children": {i: sorted(f.id for f in db.children(i)) for i in ids},
        "parents": {i: sorted(f.id for f in db.parents(i)) for i in ids},
        "region": sorted(f.id for f in db.region(("chr1", 1, 1000))),
        "attributes": {i: dict(db[i].attributes) for i in ids},
    }


# ---------------------------------------------------------------------------
# The fixture really is v1
# ---------------------------------------------------------------------------


def test_the_fixture_is_a_genuine_v1_database(v1_db):
    """If this ever stops being true, every test below is testing nothing."""
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        assert meta["schema_version"] == "1"
        columns = {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = 'features'"
            ).fetchall()
        }
        assert not (columns & {"raw_id", "occ", "n_segments", "id_origin"})
        tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        assert "segments" not in tables
    finally:
        con.close()


def test_the_fixture_shows_what_v1_did_with_a_discontinuous_feature(v1_db):
    """Two lines shared `ID=cds1`, so v1 could only make two features. That is
    the state `coalesce_multipart` has to recognise."""
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        ids = [r[0] for r in con.execute("SELECT id FROM features ORDER BY file_order").fetchall()]
    finally:
        con.close()
    assert ids == ["g1", "t1", "cds1", "cds1_1", "e1"]


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def test_migrating_reports_what_it_did(v1_db):
    result = migrate_v1_to_v2(v1_db)
    assert result.from_version == "1"
    assert result.to_version == "2"
    assert result.changed is True
    assert bool(result) is True
    assert "features.n_segments" in result.applied
    assert "segments" in result.applied
    assert "segments_all" in result.applied


def test_migrating_twice_is_a_no_op(v1_db):
    assert migrate_v1_to_v2(v1_db).changed is True
    again = migrate_v1_to_v2(v1_db)
    assert again.changed is False
    assert again.applied == []
    assert bool(again) is False


def test_the_migrated_database_has_the_v2_shape(v1_db):
    migrate_v1_to_v2(v1_db)
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        columns = {
            r[0]
            for r in con.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = 'features'"
            ).fetchall()
        }
        assert {"raw_id", "occ", "n_segments", "id_origin"} <= columns
        tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        assert {"segments", "id_conflicts"} <= tables
        views = {
            r[0]
            for r in con.execute(
                "SELECT view_name FROM duckdb_views() WHERE NOT internal"
            ).fetchall()
        }
        assert "segments_all" in views
        assert dict(con.execute("SELECT key, value FROM meta").fetchall())["schema_version"] == "2"
    finally:
        con.close()


def test_no_query_answers_differently_after_migrating(v1_db, tmp_path):
    """The property that makes automatic migration at open acceptable."""
    reference = tmp_path / "reference.duckdb"
    shutil.copy(v1_db, reference)

    shim = FeatureDB(str(reference), upgrade="never")
    assert shim._v1_shim is True, "the reference must be read WITHOUT migrating"
    before = _snapshot(shim)
    shim.conn.close()

    migrate_v1_to_v2(v1_db)
    after_db = FeatureDB(str(v1_db))
    assert after_db._v1_shim is False
    after = _snapshot(after_db)

    for key in before:
        assert before[key] == after[key], f"{key} changed across the migration"


def test_the_migration_leaves_raw_id_null_rather_than_guessing(v1_db):
    """NULL means "the id column 9 originally carried is unknown", which is the
    truth. `raw_id = id` would be a lie for exactly the rows that matter: the
    ones `create_unique` renamed, where the original id was something else."""
    migrate_v1_to_v2(v1_db)
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        assert con.execute("SELECT COUNT(*) FROM features WHERE raw_id IS NOT NULL").fetchone() == (
            0,
        )
        meta = dict(con.execute("SELECT key, value FROM meta").fetchall())
        assert meta["raw_id_valid"] == "false"
        assert meta["attributes_ord_valid"] == "false"
    finally:
        con.close()


def test_a_migrated_database_is_inert_for_fusion_until_asked(v1_db):
    """The resolve pass skips NULL `raw_id`, so opening a migrated v1 database
    cannot spontaneously merge anything."""
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    assert db._n_multipart == 0
    assert db.conn.execute("SELECT COUNT(*) FROM segments").fetchone() == (0,)
    assert sorted(f.id for f in db.all_features()) == ["cds1", "cds1_1", "e1", "g1", "t1"]


def test_migrating_a_v2_database_is_a_no_op(tmp_path):
    src = tmp_path / "s.gff3"
    src.write_text("##gff-version 3\nchr1\trs\tgene\t1\t9\t.\t+\t.\tID=g1\n")
    path = tmp_path / "v2.duckdb"
    create_db(str(src), str(path)).conn.close()
    result = migrate_v1_to_v2(path)
    assert result.changed is False
    assert result.from_version == "2"


def test_migrating_a_newer_database_is_refused(tmp_path):
    src = tmp_path / "s.gff3"
    src.write_text("##gff-version 3\nchr1\trs\tgene\t1\t9\t.\t+\t.\tID=g1\n")
    path = tmp_path / "v3.duckdb"
    create_db(str(src), str(path)).conn.close()
    con = duckdb.connect(str(path))
    con.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    con.close()
    with pytest.raises(SchemaVersionError, match="upgrades"):
        migrate_v1_to_v2(path)


def test_migrating_accepts_an_open_connection(v1_db):
    con = duckdb.connect(str(v1_db))
    try:
        assert migrate_v1_to_v2(con).changed is True
        assert dict(con.execute("SELECT key, value FROM meta").fetchall())["schema_version"] == "2"
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Automatic upgrade at open
# ---------------------------------------------------------------------------


def test_opening_a_v1_database_upgrades_it_by_default(v1_db):
    db = FeatureDB(str(v1_db))
    assert db._v1_shim is False
    assert db._schema_version == 2
    db.conn.close()
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        assert dict(con.execute("SELECT key, value FROM meta").fetchall())["schema_version"] == "2"
    finally:
        con.close()


def test_upgrade_never_leaves_the_file_alone(v1_db):
    db = FeatureDB(str(v1_db), upgrade="never")
    assert db._v1_shim is True
    db.conn.close()
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        assert dict(con.execute("SELECT key, value FROM meta").fetchall())["schema_version"] == "1"
    finally:
        con.close()


@pytest.mark.parametrize("write", ["update", "delete", "_insert"])
def test_a_v1_database_left_unmigrated_refuses_writes_it_cannot_take(v1_db, write):
    """`upgrade="never"` reads a v1 database as it is. A write that keeps v2
    tables in step refuses up front, says how to upgrade, and leaves the
    file at v1 with nothing changed. `delete()` used to remove the features
    and their attributes and then fail on the missing `segments` table,
    leaving their edges and closure rows behind."""
    db = FeatureDB(str(v1_db), upgrade="never")
    feature = next(db.all_features())

    def counts():
        return [
            db.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("features", "attributes", "edges", "closure")
        ]

    before = counts()
    action = {
        "update": lambda: db.update([feature]),
        "delete": lambda: db.delete(feature.id),
        "_insert": lambda: db._insert(feature),
    }[write]
    with pytest.raises(SchemaVersionError, match="migrate_v1_to_v2"):
        action()
    assert counts() == before
    db.conn.close()
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        assert dict(con.execute("SELECT key, value FROM meta").fetchall())["schema_version"] == "1"
    finally:
        con.close()


def test_upgrade_error_refuses_to_open(v1_db):
    with pytest.raises(SchemaVersionError, match="upgrade='error'"):
        FeatureDB(str(v1_db), upgrade="error")


def test_an_invalid_upgrade_mode_is_rejected(v1_db):
    with pytest.raises(ValueError, match="upgrade must be"):
        FeatureDB(str(v1_db), upgrade="sometimes")


def test_a_read_only_connection_degrades_to_shim_mode_rather_than_crashing(v1_db):
    """DDL is impossible there, and refusing to open would be worse than
    reading it: the shim answers every v1 query correctly."""
    con = duckdb.connect(str(v1_db), read_only=True)
    try:
        db = FeatureDB(con)
        assert db._v1_shim is True
        assert db._n_multipart == 0
        assert sorted(f.id for f in db.all_features()) == ["cds1", "cds1_1", "e1", "g1", "t1"]
    finally:
        con.close()


# ---------------------------------------------------------------------------
# coalesce_multipart -- the opt-in result change
# ---------------------------------------------------------------------------


def test_coalescing_refuses_nothing_and_re_fuses_the_split_cds(v1_db):
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    assert coalesce_multipart(db) == 1
    assert sorted(f.id for f in db.all_features()) == ["cds1", "e1", "g1", "t1"]
    assert db.conn.execute(
        'SELECT seg_idx, start, "end", frame FROM segments ORDER BY seg_idx'
    ).fetchall() == [(0, 100, 200, "0"), (1, 800, 900, "2")]


@pytest.mark.parametrize("plain", [False, True], ids=["handle", "connection"])
def test_coalescing_a_v1_database_says_to_upgrade_it_first(v1_db, plain):
    """It used to fail on DuckDB's `Referenced column "raw_id" not found`."""
    target = duckdb.connect(str(v1_db)) if plain else FeatureDB(str(v1_db), upgrade="never")
    con = target if plain else target.conn
    before = con.execute("SELECT * FROM features ORDER BY id").fetchall()
    with pytest.raises(SchemaVersionError, match=r"migrate_v1_to_v2\(\) upgrades"):
        coalesce_multipart(target)
    assert con.execute("SELECT * FROM features ORDER BY id").fetchall() == before


def test_a_relation_callback_writes_back_on_a_v1_database(v1_db):
    """`add_relation` stores nothing v1 lacks, so it works on one opened as it
    is, and what it stored survives the upgrade."""

    def move(parent, child):
        child.seqid = "chr9"
        child.attributes["Note"] = ["moved"]
        return child

    with FeatureDB(str(v1_db), upgrade="never") as db:
        db.add_relation("g1", "e1", child_func=move)
        assert [f.id for f in db.region("chr9:1-1000")] == ["e1"]
    with FeatureDB(str(v1_db)) as db:
        assert [f.id for f in db.region("chr9:1-1000")] == ["e1"]
        assert db["e1"].attributes["Note"] == ["moved"]
        assert not db.validate(level="full").violations


def test_coalescing_reaches_the_same_state_as_a_native_strict_ingest(v1_db):
    """The strongest claim available for the migration path: a v1 database
    upgraded and coalesced is indistinguishable from one built by today's code
    from the same source file."""
    migrate_v1_to_v2(v1_db)
    migrated = FeatureDB(str(v1_db))
    coalesce_multipart(migrated)

    native = create_db(str(V1_SOURCE), ":memory:", mode="strict")

    assert sorted(str(f) for f in migrated.all_features()) == sorted(
        str(f) for f in native.all_features()
    )
    assert (
        migrated.conn.execute(
            'SELECT feature_id, seg_idx, start, "end", frame FROM segments ORDER BY feature_id, seg_idx'
        ).fetchall()
        == native.conn.execute(
            'SELECT feature_id, seg_idx, start, "end", frame FROM segments ORDER BY feature_id, seg_idx'
        ).fetchall()
    )
    # The relations too. Leaving these out is how fusing `cds1_1` away while
    # its v1 edge and closure rows stayed behind went unnoticed.
    for sql in (
        "SELECT parent, child FROM edges ORDER BY ALL",
        "SELECT ancestor, descendant, depth FROM closure ORDER BY ALL",
    ):
        assert migrated.conn.execute(sql).fetchall() == native.conn.execute(sql).fetchall(), sql


def _ghost_relations(db) -> dict:
    """Relation rows naming an id that is not a feature, per table."""
    found = {}
    for table, a, b in (
        ("edges", "parent", "child"),
        ("closure", "ancestor", "descendant"),
        ("relations_compat", "parent", "child"),
    ):
        rows = db.conn.execute(
            f"SELECT {a}, {b} FROM {table} WHERE {a} NOT IN (SELECT id FROM features) "
            f"OR {b} NOT IN (SELECT id FROM features) ORDER BY ALL"
        ).fetchall()
        if rows:
            found[table] = rows
    return found


def test_coalescing_leaves_no_relation_naming_a_fused_away_id(v1_db):
    """v1 built `edges` and `closure` from the split ids, and fusing `cds1_1`
    into `cds1` left `('t1', 'cds1_1')` behind. The query API never showed it
    -- it looks each id up again -- but `relations_compat`, `execute()` and
    `export_sqlite()` did, and full validation warned (INV-6)."""
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    coalesce_multipart(db)
    assert _ghost_relations(db) == {}
    report = validate_db(db, level="full")
    assert not report.violations, [str(v) for v in report.violations]
    meta = dict(db.conn.execute("SELECT key, value FROM meta").fetchall())
    assert meta["closure_max_depth"] == "2"
    assert db._closure_max_depth == 2


def test_coalescing_tolerates_a_leftover_staging_table(v1_db):
    """Inside a transaction the caller owns, a failed coalesce is the
    caller's to roll back -- and a caller that commits instead leaves the
    connection's temp tables behind. The next coalesce must not trip on them:
    each one is dropped before it is created, `__coalesce_edges` included."""
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    db.conn.execute("CREATE TEMP TABLE __coalesce_edges AS SELECT 'p' AS parent, 'c' AS child")
    assert coalesce_multipart(db) == 1
    assert _ghost_relations(db) == {}
    assert not validate_db(db, level="full").violations


def test_coalescing_repoints_relations_at_rows_a_conflict_split_renamed(tmp_path):
    """Under `on_multipart_conflict="split"` the resolve pass also RENAMES
    rows. The start_codon below shares `ID=x` with a CDS run; it is split off
    and renamed `x_2` -> `x_3`. Its edge has to follow it -- not stay on
    `x_2`, where `children("t1")` lost the feature, and not move to `x` by
    way of the old `raw_id`, which would make it part of the CDS."""
    src = tmp_path / "s.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tmRNA\t1\t1000\t.\t+\t.\tID=t1\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x;Parent=t1\n"
        "chr1\trs\tCDS\t300\t400\t.\t+\t0\tID=x;Parent=t1\n"
        "chr1\trs\tstart_codon\t800\t900\t.\t+\t0\tID=x;Parent=t1\n"
    )
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path), merge_strategy="create_unique").conn.close()
    db = FeatureDB(str(path))
    assert coalesce_multipart(db, on_multipart_conflict="split") == 1
    kids = sorted((f.featuretype, f.n_segments) for f in db.children("t1", level=1))
    assert kids == [("CDS", 2), ("start_codon", 1)]
    assert _ghost_relations(db) == {}
    report = validate_db(db, level="full")
    assert not report.violations, [str(v) for v in report.violations]


def test_coalescing_keeps_a_closure_deeper_than_the_default(tmp_path):
    """A database whose `meta` has no `max_depth` -- none written by a gffbase
    release, but one built elsewhere or edited -- had its closure rebuilt to
    ingest's default of 8 when coalescing changed it, so relations it held
    deeper than that vanished from `closure`, and from `relations_compat` and
    `export_sqlite()` with it. The rebuild keeps at least the depth it found."""
    src = tmp_path / "deep.gff3"
    lines = ["##gff-version 3"]
    for i in range(10):
        parent = f";Parent=n{i - 1}" if i else ""
        lines.append(f"chr1\trs\tregion\t1\t1000\t.\t+\t.\tID=n{i}{parent}")
    lines += [
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x;Parent=n9",
        "chr1\trs\tCDS\t300\t400\t.\t+\t0\tID=x;Parent=n9",
    ]
    src.write_text("\n".join(lines) + "\n")
    path = tmp_path / "deep.duckdb"
    from gffbase._options import IngestOptions
    from gffbase.ingest import from_file

    con, _ = from_file(
        str(src), str(path), options=IngestOptions(merge_strategy="create_unique"), max_depth=12
    )
    con.execute("DELETE FROM meta WHERE key = 'max_depth'")
    assert con.execute("SELECT MAX(depth) FROM closure").fetchall() == [(10,)]
    con.close()

    db = FeatureDB(str(path))
    assert coalesce_multipart(db) == 1
    closure = set(db.conn.execute("SELECT ancestor, descendant, depth FROM closure").fetchall())
    assert {("n0", "x", 10), ("n0", "n9", 9), ("n1", "x", 9)} <= closure
    assert not [row for row in closure if "x_1" in row[:2]]
    report = validate_db(db, level="full")
    assert not report.violations, [str(v) for v in report.violations]


def test_coalescing_makes_the_multipart_feature_readable_as_one(v1_db):
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    coalesce_multipart(db)
    f = db["cds1"]
    assert f.is_multipart is True
    assert f.n_segments == 2
    assert (f.start, f.end) == (100, 900)
    assert f.covered_length == 202
    assert f.to_lines() == [
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=cds1;Parent=t1",
        "chr1\trs\tCDS\t800\t900\t.\t+\t2\tID=cds1;Parent=t1",
    ]


def test_coalescing_updates_the_recorded_counts(v1_db):
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    coalesce_multipart(db)
    meta = dict(db.conn.execute("SELECT key, value FROM meta").fetchall())
    assert meta["n_multipart"] == "1"
    assert meta["raw_id_valid"] == "true"
    # The live object has to see it too, or its query builders keep emitting
    # the v1 SQL that ignores segments.
    assert db._n_multipart == 1


def test_coalescing_is_idempotent(v1_db):
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    assert coalesce_multipart(db) == 1
    before = sorted(str(f) for f in db.all_features())
    assert coalesce_multipart(db) == 0
    assert sorted(str(f) for f in db.all_features()) == before
    assert db.conn.execute("SELECT COUNT(*) FROM segments").fetchone() == (2,)


def test_coalescing_only_strips_a_suffix_when_the_base_id_exists(tmp_path):
    """`_autoincrement` never issues `x_1` unless `x` was taken, so a suffixed
    id with no bare counterpart is a real id and must be left alone.

    Two of them, deliberately: with one, dropping the guard is harmless because
    a group of one is not a run. With two, dropping it silently fuses two
    unrelated features into one -- which is data loss, not a heuristic miss.
    """
    src = tmp_path / "s.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tgene\t1\t9\t.\t+\t.\tID=sample_1\n"
        "chr1\trs\tgene\t20\t29\t.\t+\t.\tID=sample_2\n"
    )
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path)).conn.close()
    db = FeatureDB(str(path))
    assert coalesce_multipart(db) == 0
    assert sorted(f.id for f in db.all_features()) == ["sample_1", "sample_2"]
    assert db.conn.execute("SELECT COUNT(*) FROM segments").fetchone() == (0,)


def test_coalescing_does_strip_the_suffix_when_the_base_id_is_present(tmp_path):
    """The other half of the rule: `x` alongside `x_1` IS the create_unique
    signature, and those must be recognised."""
    src = tmp_path / "s.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x\n"
        "chr1\trs\tCDS\t800\t900\t.\t+\t2\tID=x\n"
    )
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path), merge_strategy="create_unique").conn.close()
    db = FeatureDB(str(path))
    assert sorted(f.id for f in db.all_features()) == ["x", "x_1"]
    assert coalesce_multipart(db) == 1
    assert [f.id for f in db.all_features()] == ["x"]


def test_coalescing_files_later_segments_under_the_feature_that_survives(tmp_path):
    """Rule 2 also reads a literal `x_1` that PRECEDES an `x` as a rename, so
    the run's first line -- the row fusion keeps -- is `x_1`, not its `raw_id`.
    `x`'s attribute rows were filed under `x`, the id fusion deletes, and were
    left naming no feature: `x_1` lost its second segment's column 9."""
    src = tmp_path / "s.gff3"
    rows = [
        ("chr1", "rs", "mRNA", "1", "1000", ".", "+", ".", "ID=t"),
        ("chr1", "rs", "CDS", "100", "200", ".", "+", "0", "ID=x_1;Parent=t;note=first"),
        ("chr1", "rs", "CDS", "800", "900", ".", "+", "2", "ID=x;Parent=t;note=second"),
    ]
    src.write_text("##gff-version 3\n" + "".join("\t".join(r) + "\n" for r in rows))
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path)).conn.close()
    db = FeatureDB(str(path))
    assert coalesce_multipart(db) == 1
    assert [f.id for f in db.features_of_type("CDS")] == ["x_1"]
    orphans = db.conn.execute(
        "SELECT feature_id, seg_idx, key FROM attributes "
        "WHERE feature_id NOT IN (SELECT id FROM features)"
    ).fetchall()
    assert orphans == []
    assert [s.attributes["note"] for s in db["x_1"].segments] == [["first"], ["second"]]
    assert not validate_db(db, level="full").violations


def test_coalescing_respects_the_multipart_predicate(tmp_path):
    """It reuses the ingest resolve pass, so a run whose rows disagree on a
    constrained column is reported rather than fused."""
    from gffbase import MultipartConstraintError

    src = tmp_path / "s.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x\n"
        "chr1\trs\tstart_codon\t800\t900\t.\t+\t0\tID=x\n"
    )
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path), merge_strategy="create_unique").conn.close()
    db = FeatureDB(str(path))
    with pytest.raises(MultipartConstraintError, match="featuretype differs"):
        coalesce_multipart(db)


def test_a_refused_coalesce_leaves_the_database_as_it_was(tmp_path):
    """One transaction, as the migration is. Before, each step committed on
    its own, so a run refused by the predicate still left behind the
    `raw_id`s reconstructed on the way to it."""
    from gffbase import MultipartConstraintError

    src = tmp_path / "s.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tmRNA\t1\t1000\t.\t+\t.\tID=t1\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x;Parent=t1\n"
        "chr1\trs\tstart_codon\t800\t900\t.\t+\t0\tID=x;Parent=t1\n"
    )
    path = tmp_path / "db.duckdb"
    create_db(str(src), str(path), merge_strategy="create_unique").conn.close()
    db = FeatureDB(str(path))
    db.conn.execute("UPDATE features SET raw_id = NULL")  # as a migrated v1 file has it

    def state():
        return [
            db.conn.execute(sql).fetchall()
            for sql in (
                'SELECT id, raw_id, start, "end", n_segments FROM features ORDER BY id',
                "SELECT * FROM edges ORDER BY ALL",
                "SELECT * FROM closure ORDER BY ALL",
                "SELECT * FROM segments ORDER BY ALL",
                "SELECT * FROM meta ORDER BY ALL",
            )
        ]

    before = state()
    with pytest.raises(MultipartConstraintError):
        coalesce_multipart(db)
    assert state() == before
    # ...and the connection is usable, not stuck in an aborted transaction.
    assert db["x"].featuretype == "CDS"


def test_rolling_back_a_coalesce_leaves_the_handle_answering_as_before(v1_db):
    """Coalescing sets what the handle routes on (`_n_multipart`). Inside a
    transaction the caller then rolls back, that must not outlive the rows."""
    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    before, routing = _snapshot(db), (db._n_multipart, db._closure_max_depth)
    db.conn.execute("BEGIN TRANSACTION")
    assert coalesce_multipart(db) == 1
    db.conn.execute("ROLLBACK")
    assert _snapshot(db) == before
    assert (db._n_multipart, db._closure_max_depth) == routing


def test_a_connection_can_be_coalesced_as_well_as_a_handle(v1_db):
    """The file has an R-tree, which DuckDB will not let a connection modify
    `features` under until the spatial extension is loaded; a FeatureDB
    loads it on open, and coalescing a plain connection does the same."""
    migrate_v1_to_v2(v1_db)
    con = duckdb.connect(str(v1_db))
    try:
        assert coalesce_multipart(con) == 1
        assert con.execute("SELECT count(*) FROM features WHERE n_segments > 1").fetchone()[0] == 1
    finally:
        con.close()


def test_coalescing_takes_a_rename_from_the_duplicates_table(tmp_path):
    """`merge` falls back to renaming rows that differ, and records the
    rename in `duplicates`; coalescing reads the original id from there."""
    db = create_db(
        "##gff-version 3\n"
        "chr1\trs\tmRNA\t1\t1000\t.\t+\t.\tID=t1\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=cds;Parent=t1\n"
        "chr1\trs\tCDS\t800\t900\t.\t+\t2\tID=cds;Parent=t1\n",
        str(tmp_path / "db.duckdb"),
        from_string=True,
        merge_strategy="merge",
    )
    assert db.conn.execute("SELECT original_id, new_id FROM duplicates").fetchall() == [
        ("cds", "cds_1")
    ]
    assert coalesce_multipart(db) == 1
    assert [(s.start, s.end) for s in db["cds"].segments] == [(100, 200), (800, 900)]
    assert [c.id for c in db.children("t1")] == ["cds"]


def test_the_cli_says_what_a_migration_applied(v1_db, capsys):
    from gffbase.cli import main

    assert main(["migrate", str(v1_db)]) == 0
    err = capsys.readouterr().err
    assert "schema: 1 -> 2" in err
    assert "applied: " in err


def test_a_connection_to_a_database_without_an_r_tree_is_coalesced_too(tmp_path, monkeypatch):
    """Without the index there is no extension to load first."""
    monkeypatch.setenv("GFFBASE_TEST_DISABLE_RTREE", "1")
    path = tmp_path / "no_rtree.duckdb"
    create_db(str(V1_SOURCE), str(path), merge_strategy="create_unique").close()
    con = duckdb.connect(str(path))
    try:
        indexes = "SELECT count(*) FROM duckdb_indexes() WHERE index_name = 'features_rtree'"
        assert con.execute(indexes).fetchone()[0] == 0
        assert coalesce_multipart(con) == 1
    finally:
        con.close()


def test_a_coalesce_that_fails_inside_the_callers_transaction_is_left_to_the_caller(
    v1_db, monkeypatch
):
    """gffbase rolls back only a transaction it opened itself."""
    import gffbase.migrate as migrate

    migrate_v1_to_v2(v1_db)
    db = FeatureDB(str(v1_db))
    before = _snapshot(db)

    def fail(con):
        raise RuntimeError("repointing failed")

    monkeypatch.setattr(migrate, "_repoint_relations", fail)
    db.conn.execute("BEGIN TRANSACTION")
    with pytest.raises(RuntimeError, match="repointing failed"):
        coalesce_multipart(db)
    db.conn.execute("ROLLBACK")  # the caller's transaction is still open
    assert _snapshot(db) == before
    db.close()


def test_a_v1_handle_rolls_back_relations_added_inside_the_callers_transaction(v1_db):
    """A v1 database read as it is still takes `add_relations()`. After a
    rollback the handle reads its routing state again, with no v2 column to
    read, and from `closure` itself when `meta` has no depth, as files from
    before that key do not."""
    db = FeatureDB(str(v1_db), upgrade="never")
    db.conn.execute("DELETE FROM meta WHERE key = 'closure_max_depth'")
    db.conn.execute("BEGIN TRANSACTION")
    db.add_relations([("g1", "e1")])
    assert sorted(c.id for c in db.children("g1", level=1)) == ["e1", "t1"]
    db.conn.execute("ROLLBACK")
    assert sorted(c.id for c in db.children("g1", level=1)) == ["t1"]
    assert db._closure_max_depth == 2
    db.add_relations([("g1", "e1")])
    assert sorted(c.id for c in db.children("g1", level=1)) == ["e1", "t1"]
    db.conn.close()


@pytest.mark.parametrize("upgraded", [False, True], ids=["migrate", "coalesce"])
def test_a_commit_that_fails_is_reported_as_itself(v1_db, upgraded):
    """DuckDB has already rolled back a COMMIT that fails, so the ROLLBACK
    after it failed too, and its "no transaction is active" was the error the
    caller saw."""
    if upgraded:
        migrate_v1_to_v2(v1_db)
    con = duckdb.connect(str(v1_db))
    call = coalesce_multipart if upgraded else migrate_v1_to_v2
    with pytest.raises(duckdb.IOException, match="no space left"):
        call(CommitFails(con)) if upgraded else call(v1_db, con=CommitFails(con))
    con.close()


@pytest.mark.parametrize("upgraded", [False, True], ids=["migrate", "coalesce"])
def test_an_interrupt_leaves_no_transaction_open(v1_db, monkeypatch, upgraded):
    """Ctrl-C is not an `Exception`, and left the caller's connection inside
    the transaction gffbase had opened."""
    import gffbase.migrate as migrate

    if upgraded:
        migrate_v1_to_v2(v1_db)

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(migrate, "_repoint_relations" if upgraded else "_add_columns", interrupt)
    con = duckdb.connect(str(v1_db))
    with pytest.raises(KeyboardInterrupt):
        coalesce_multipart(con) if upgraded else migrate_v1_to_v2(v1_db, con=con)
    con.execute("BEGIN TRANSACTION")
    con.execute("ROLLBACK")
    con.close()
