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
"""Phase 5 — `export_sqlite` round-trip."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from gffbase import create_db, export_sqlite

DATA = Path(__file__).parent / "data"


def test_export_sqlite_writes_legacy_tables(tmp_path):
    db = create_db(str(DATA / "hierarchy.gff3"), ":memory:")
    out = tmp_path / "exported.db"
    export_sqlite(db.conn, str(out))
    assert out.exists()

    sq = sqlite3.connect(str(out))
    try:
        # Legacy schema must have features, relations, meta, directives.
        tables = sorted(
            r[0] for r in sq.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )
        assert "features" in tables
        assert "relations" in tables
        assert "meta" in tables
        assert "directives" in tables

        n_features = sq.execute("SELECT COUNT(*) FROM features").fetchone()[0]
        assert n_features == 8

        # Relations match closure.
        n_rel = sq.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
        assert n_rel > 0

        # Bin column was populated.
        bins = sq.execute("SELECT bin FROM features WHERE id='e1'").fetchone()
        assert bins[0] is not None
    finally:
        sq.close()


def test_export_refuses_overwrite(tmp_path):
    db = create_db(str(DATA / "hierarchy.gff3"), ":memory:")
    out = tmp_path / "exported.db"
    export_sqlite(db.conn, str(out))
    with pytest.raises(ValueError):
        export_sqlite(db.conn, str(out))
    # force=True overwrites
    export_sqlite(db.conn, str(out), force=True)


def test_a_discontinuous_feature_is_exported_as_gffutils_would_have_built_it(tmp_path):
    """gffutils cannot hold a discontinuous feature: from the same file,
    `merge_strategy="create_unique"` gives every line a feature of its own,
    the first under the shared ID and the next as `<ID>_1`, and records the
    rename in `duplicates`. The export flattens a fused feature into exactly
    that, stepping past a generated id the file already uses (`cds1_1` here).
    Read with sqlite3 alone, so it runs everywhere; the parity tier opens the
    export with gffutils itself."""
    gff = (
        "##gff-version 3\n"
        "chr1\trs\tgene\t100\t990\t.\t+\t.\tID=g1\n"
        "chr1\trs\tmRNA\t100\t990\t.\t+\t.\tID=t1;Parent=g1\n"
        "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=cds1;Parent=t1\n"
        "chr1\trs\tCDS\t800\t900\t.\t+\t2\tID=cds1;Parent=t1\n"
        "chr1\trs\tCDS\t950\t990\t.\t+\t0\tID=cds1_1;Parent=t1\n"
    )
    db = create_db(gff, ":memory:", from_string=True, mode="strict")
    assert len(db["cds1"].segments) == 2
    out = tmp_path / "legacy.db"
    export_sqlite(db.conn, str(out))
    con = sqlite3.connect(out)
    try:
        cds = con.execute(
            "SELECT id, start, end, frame FROM features WHERE featuretype = 'CDS' ORDER BY start"
        ).fetchall()
        assert cds == [
            ("cds1", 100, 200, "0"),
            ("cds1_2", 800, 900, "2"),
            ("cds1_1", 950, 990, "0"),
        ]
        assert con.execute("SELECT idspecid, newid FROM duplicates").fetchall() == [
            ("cds1", "cds1_2")
        ]
        parents = con.execute(
            "SELECT parent, level FROM relations WHERE child = 'cds1_2' ORDER BY level"
        ).fetchall()
        assert parents == [("t1", 1), ("g1", 2)]
    finally:
        con.close()
