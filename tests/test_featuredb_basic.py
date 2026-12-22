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
"""Phase 5 — basic FeatureDB surface tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from gffbase import Feature, FeatureNotFoundError, create_db

DATA = Path(__file__).parent / "data"


@pytest.fixture
def hier_db():
    return create_db(str(DATA / "hierarchy.gff3"), ":memory:")


@pytest.fixture
def gtf_db():
    return create_db(str(DATA / "synthesize.gtf"), ":memory:")


def test_getitem_returns_feature(hier_db):
    f = hier_db["g1"]
    assert isinstance(f, Feature)
    assert f.id == "g1"
    assert f.featuretype == "gene"
    assert f.start == 100
    assert f.end == 1000


def test_getitem_missing_raises(hier_db):
    with pytest.raises(FeatureNotFoundError):
        _ = hier_db["does-not-exist"]


def test_contains(hier_db):
    assert "g1" in hier_db
    assert "nope" not in hier_db


def test_count_features_of_type(hier_db):
    assert hier_db.count_features_of_type("gene") == 1
    assert hier_db.count_features_of_type("mRNA") == 2
    assert hier_db.count_features_of_type("exon") == 3
    assert hier_db.count_features_of_type() == 8


def test_featuretypes(hier_db):
    types = sorted(hier_db.featuretypes())
    assert types == ["CDS", "exon", "gene", "mRNA"]


def test_seqids(gtf_db):
    seqs = sorted(gtf_db.seqids())
    assert seqs == ["chr1", "chr2"]


def test_features_of_type_returns_generator(hier_db):
    import types

    gen = hier_db.features_of_type("exon")
    assert isinstance(gen, types.GeneratorType)
    feats = list(gen)
    assert len(feats) == 3
    assert all(f.featuretype == "exon" for f in feats)


def test_all_features(hier_db):
    feats = list(hier_db.all_features())
    assert len(feats) == 8
    # Default order_by is file_order, ascending.
    assert [f.id for f in feats] == ["g1", "t1", "e1", "e2", "c1", "c2", "t2", "e3"]


def test_all_features_filter_strand(gtf_db):
    pos = list(gtf_db.all_features(strand="+", featuretype="exon"))
    neg = list(gtf_db.all_features(strand="-", featuretype="exon"))
    assert len(pos) == 3
    assert len(neg) == 2


@pytest.mark.parametrize(
    ("featuretype", "expected"),
    [
        (None, ["t1", "e1", "e2", "c1", "c2"]),
        ("exon", ["e1", "e2"]),
        (["exon", "CDS"], ["e1", "e2", "c1", "c2"]),
        (("mRNA",), ["t1"]),
    ],
)
def test_attribute_search_narrows_by_one_featuretype_or_several(hier_db, featuretype, expected):
    """`featuretype` narrows `attribute_search` as it does every other query:
    a name, or a list or tuple of them. Results come in file order."""
    assert [f.id for f in hier_db.attribute_search("t1", featuretype=featuretype)] == expected


@pytest.mark.parametrize("order_by", [[], ()])
def test_an_empty_order_by_means_file_order(hier_db, order_by):
    assert [f.id for f in hier_db.all_features(order_by=order_by)] == [
        f.id for f in hier_db.all_features()
    ]


@pytest.mark.parametrize("bad", [42, 4.5, ["g1"]])
def test_a_relation_call_on_something_not_an_id_is_a_type_error(hier_db, bad):
    with pytest.raises(TypeError, match="expected a feature id string or Feature"):
        list(hier_db.children(bad))


def test_a_limit_naming_only_a_sequence_keeps_what_lies_on_it(hier_db):
    every = [f.id for f in hier_db.children("g1", level=None)]
    assert [f.id for f in hier_db.children("g1", level=None, limit="chr1")] == every
    assert list(hier_db.children("g1", level=None, limit="chr2")) == []
