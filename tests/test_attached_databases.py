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
"""A caller's connection with other databases attached.

`FeatureDB`, `migrate_v1_to_v2` and `coalesce_multipart` all take a connection
the caller opened, and a caller comparing two annotations may well have the
other one attached to it. DuckDB's catalog functions -- `duckdb_tables()`,
`duckdb_indexes()`, `duckdb_columns()` -- list every attached database, so a
lookup by table name alone answered for the other database as well: the
validator ran a check on a column only the other one had, the migration
skipped adding columns the other one already had, and coalescing replayed the
other one's indexes on this one's `attributes`.

Each test attaches a database that differs in the one way its lookup can be
fooled by, and checks what the caller sees.
"""

from __future__ import annotations

import gzip
import shutil
from pathlib import Path

import duckdb
import pytest
from gffbase import FeatureDB, SchemaVersionError, create_db
from gffbase import ingest as ingest_module
from gffbase.migrate import coalesce_multipart, migrate_v1_to_v2
from gffbase.validate import validate_db

#: A real v1 database, as `test_migrate` uses.
V1_DB = Path(__file__).parent / "data" / "v1" / "schema_v1.duckdb.gz"

SPLIT_CDS = (
    "##gff-version 3\n"
    "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=x\n"
    "chr1\trs\tCDS\t800\t900\t.\t+\t2\tID=x\n"
)


@pytest.fixture
def v1_db(tmp_path) -> Path:
    path = tmp_path / "v1.duckdb"
    with gzip.open(V1_DB, "rb") as src, open(path, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return path


def _build(path: Path, text: str, **kwargs) -> Path:
    src = path.with_suffix(".gff3")
    src.write_text(text)
    create_db(str(src), str(path), **kwargs).conn.close()
    return path


def _attach(con, path: Path, alias: str = "other") -> None:
    con.execute(f"ATTACH '{path}' AS {alias}")


def test_validation_judges_this_database_not_an_attached_one(tmp_path, monkeypatch):
    """A database built without an R-tree has no `bbox` column, so its
    `bbox_matches` check is skipped -- even while one that has one is
    attached. Answering for both, the validator ran the check here and
    reported it as a violation: "check could not run"."""
    with_rtree = _build(tmp_path / "rtree.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    other = duckdb.connect(str(with_rtree))
    has_bbox = other.execute(
        "SELECT COUNT(*) FROM duckdb_columns() WHERE table_name = 'features' AND column_name = 'bbox'"
    ).fetchone()[0]
    other.close()
    if not has_bbox:
        pytest.skip("the spatial extension is unavailable, so no database here has an R-tree")
    monkeypatch.setenv("GFFBASE_TEST_DISABLE_RTREE", "1")
    plain = _build(tmp_path / "plain.duckdb", SPLIT_CDS, merge_strategy="create_unique")

    con = duckdb.connect(str(plain))
    _attach(con, with_rtree)
    report = validate_db(con)
    assert not report.violations, report.violations
    assert any("bbox_matches" in s for s in report.skipped)
    con.close()


def test_opening_judges_this_database_not_an_attached_one(tmp_path):
    """An empty database is not a gffbase one, whatever is attached to the
    connection it arrives on."""
    gffbase_db = _build(tmp_path / "g.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    con = duckdb.connect(str(tmp_path / "empty.duckdb"))
    _attach(con, gffbase_db)
    with pytest.raises(SchemaVersionError, match="not a gffbase database"):
        FeatureDB(con)
    con.close()


def test_the_r_tree_is_looked_for_in_this_database(tmp_path):
    """`region()` takes the R-tree path only when this database has the index.
    One that lost it, opened on a connection where another database has one,
    used to be judged by the other's."""
    lost = _build(tmp_path / "lost.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    kept = _build(tmp_path / "kept.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    con = duckdb.connect(str(lost))
    try:
        con.execute("LOAD spatial")
    except duckdb.Error:
        pytest.skip("the spatial extension is unavailable")
    if not con.execute(
        "SELECT COUNT(*) FROM duckdb_indexes() WHERE index_name = 'features_rtree'"
    ).fetchone()[0]:
        pytest.skip("no R-tree was built here")
    con.execute("DROP INDEX features_rtree")
    _attach(con, kept)
    db = FeatureDB(con)
    assert db._rtree_built is False
    assert [f.id for f in db.region(("chr1", 150, 160))] == ["x"]
    con.close()


def test_the_migration_adds_columns_this_database_lacks(tmp_path, v1_db):
    """A v1 database opened next to a v2 one: every column v2 adds must be
    added here. Seeing the v2 database's columns, the migration skipped them
    and then failed on the first statement that needed one."""
    current = _build(tmp_path / "v2.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    con = duckdb.connect(str(v1_db))
    _attach(con, current)
    result = migrate_v1_to_v2(v1_db, con=con)
    assert result.changed is True
    columns = {
        row[0]
        for row in con.execute(
            "SELECT column_name FROM duckdb_columns() "
            "WHERE database_name = current_database() AND table_name = 'features'"
        ).fetchall()
    }
    assert {"raw_id", "occ", "n_segments"} <= columns
    con.close()
    db = FeatureDB(str(v1_db))
    assert not validate_db(db, level="full").violations
    db.close()


def test_coalescing_rebuilds_attributes_from_this_database_alone(tmp_path, monkeypatch):
    """Dropping redundant segment rows copies `attributes` and rebuilds its
    indexes from the catalog. With another database attached, the catalog
    also listed that one's: its index was replayed on this `attributes`."""
    path = _build(tmp_path / "db.duckdb", SPLIT_CDS, merge_strategy="create_unique")
    other = duckdb.connect(str(tmp_path / "other.duckdb"))
    other.execute("CREATE TABLE attributes(feature_id VARCHAR, key VARCHAR, value VARCHAR)")
    other.execute("CREATE INDEX other_idx ON attributes(key)")
    other.close()

    dropped = []
    original = ingest_module._drop_redundant_attribute_rows
    monkeypatch.setattr(
        ingest_module,
        "_drop_redundant_attribute_rows",
        lambda con: (dropped.append(True), original(con))[1],
    )
    db = FeatureDB(str(path))
    _attach(db.conn, tmp_path / "other.duckdb")
    assert coalesce_multipart(db) == 1
    assert dropped, "the two segments repeat one column 9, so the redundant rows go"

    indexes = db.conn.execute(
        "SELECT index_name FROM duckdb_indexes() "
        "WHERE database_name = current_database() AND table_name = 'attributes'"
    ).fetchall()
    assert ("other_idx",) not in indexes
    assert [f.id for f in db.all_features()] == ["x"]
    assert db["x"].attributes["ID"] == ["x"]
    assert not validate_db(db, level="full").violations
    db.close()
