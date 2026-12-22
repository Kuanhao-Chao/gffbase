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
"""A database built by a published release opens, answers and can be changed.

The compatibility policy promises it. `tests/data/releases/` has databases that
the wheels on PyPI built, and each is compared with one built now from the same
file. (`test_migrate.py` covers the schema before that, v1.)
"""

from __future__ import annotations

import gzip
from pathlib import Path

import gffbase
import pytest

RELEASES = Path(__file__).parent / "data" / "releases"
SOURCE = RELEASES / "source.gff3"
BUILT = sorted(p.name for p in RELEASES.glob("*.duckdb.gz"))
OPTIONS = {"compat": {"merge_strategy": "create_unique"}, "strict": {"mode": "strict"}}


def _mode(name: str) -> str:
    return name.split("-")[1].split(".")[0]


@pytest.fixture(params=BUILT)
def released(request, tmp_path) -> tuple[str, str]:
    """(path of the unpacked database, its mode)"""
    path = tmp_path / "released.duckdb"
    path.write_bytes(gzip.decompress((RELEASES / request.param).read_bytes()))
    return str(path), _mode(request.param)


def _answers(db: gffbase.FeatureDB) -> dict:
    features = {f.id: f for f in db.all_features()}
    return {
        "lines": {i: str(f) for i, f in features.items()},
        "attributes": {
            i: {k: list(v) for k, v in f.attributes.items()} for i, f in features.items()
        },
        "children": {i: sorted(c.id for c in db.children(i)) for i in features},
        "parents": {i: sorted(p.id for p in db.parents(i)) for i in features},
        "regions": [
            sorted(f.id for f in db.region(seqid=seqid, start=start, end=end))
            for seqid, start, end in (("chr1", 300, 500), ("chr1", 801, 900), ("chr2", 1, 60))
        ],
        "batched": sorted(
            (row["anchor"], row["descendant_id"], row["depth"])
            for row in db.children_batched(["g1", "g2"]).to_pylist()
        ),
    }


def test_there_is_a_database_from_each_release_and_mode():
    assert {(n.split("-")[0], _mode(n)) for n in BUILT} == {
        (version, mode) for version in ("0.2.1", "0.3.0") for mode in OPTIONS
    }


def test_a_released_database_answers_like_one_built_now(released):
    path, mode = released
    with (
        gffbase.FeatureDB(path, read_only=True) as old,
        gffbase.create_db(str(SOURCE), ":memory:", **OPTIONS[mode]) as new,
    ):
        assert _answers(old) == _answers(new)
        report = gffbase.validate_db(old, level="full")
        assert report.ok, report.violations


def test_a_released_database_can_be_changed(released, tmp_path):
    path, _ = released
    extra = tmp_path / "extra.gff3"
    extra.write_text(
        "##gff-version 3\nchr1\tref\tmRNA\t100\t500\t.\t+\t.\tID=t9;Parent=g1\n", encoding="utf-8"
    )
    with gffbase.FeatureDB(path) as db:
        db.update(str(extra))
        db.delete("t3")
        assert {f.id for f in db.children("g1", level=1)} == {"t1", "t9"}
        assert {f.id for f in db.children("g2", level=1)} == {"t2"}
    with gffbase.FeatureDB(path, read_only=True) as db:
        assert "t9" in db and "t3" not in db
        assert [f.id for f in db.region(seqid="chr1", start=450, end=500, featuretype="mRNA")]
        report = gffbase.validate_db(db, level="full")
        assert report.ok, report.violations
