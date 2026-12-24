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
"""Synthesis (interfeatures, merge, create_introns, create_splice_sites,
bed12, children_bp, iter_by_parent_childs) and mutation
(update / delete / add_relation) coverage."""

from __future__ import annotations

from pathlib import Path

import pytest
from gffbase import Feature, FeatureNotFoundError, create_db
from gffbase import merge_criteria as mc

DATA = Path(__file__).parent / "data"


@pytest.fixture
def hier_db():
    return create_db(str(DATA / "hierarchy.gff3"), ":memory:")


# ---------------------------------------------------------------------------
# interfeatures
# ---------------------------------------------------------------------------


def test_interfeatures_yields_gaps(hier_db):
    exons = sorted(hier_db.children("t1", featuretype="exon"), key=lambda f: f.start)
    inters = list(hier_db.interfeatures(exons, new_featuretype="intron"))
    assert len(inters) == len(exons) - 1
    for inter in inters:
        assert inter.featuretype == "intron"
    # First gap should sit between exon 1 (100..200) and exon 2 (500..600).
    assert inters[0].start == 201
    assert inters[0].end == 499


def test_interfeatures_finds_no_gap_between_two_sequences(hier_db):
    """Features on different sequences have no gap between them; only the
    pair on chr2 does."""
    feats = [_feat(start=100, end=200), _feat(seqid="chr2", start=500, end=600)]
    feats.append(_feat(seqid="chr2", start=800, end=900))
    gaps = list(hier_db.interfeatures(feats, new_featuretype="intergenic"))
    assert [(g.seqid, g.start, g.end) for g in gaps] == [("chr2", 601, 799)]


def test_interfeatures_skips_zero_length_gaps(hier_db):
    f1 = Feature(seqid="chr1", start=1, end=10, dialect={"fmt": "gff3"}, attributes={"ID": "a"})
    f2 = Feature(seqid="chr1", start=11, end=20, dialect={"fmt": "gff3"}, attributes={"ID": "b"})
    inters = list(hier_db.interfeatures([f1, f2]))
    assert inters == []


def test_interfeatures_merge_attributes_dedupe(hier_db):
    a = Feature(
        seqid="chr1", start=1, end=10, attributes={"k": ["v1", "v2"]}, dialect={"fmt": "gff3"}
    )
    b = Feature(
        seqid="chr1", start=20, end=30, attributes={"k": ["v2", "v3"]}, dialect={"fmt": "gff3"}
    )
    inters = list(hier_db.interfeatures([a, b]))
    assert inters[0].attributes["k"] == ["v1", "v2", "v3"]


def test_interfeatures_attribute_func_called(hier_db):
    """`attribute_func` is UNARY and runs on each flank's attributes.

    It used to take `(prev, cur, attrs)` and run once on the merged result,
    which meant any callback written against gffutils raised `TypeError`. It
    now matches the oracle: one argument, one return, applied to each
    neighbour *before* the merge -- so a callback can rewrite a flank's
    attributes and see the rewrite carried into the gap.
    """
    a = Feature(seqid="chr1", start=1, end=10, attributes={"k": "a"}, dialect={"fmt": "gff3"})
    b = Feature(seqid="chr1", start=20, end=30, attributes={"k": "b"}, dialect={"fmt": "gff3"})
    seen = []

    def cb(attrs):
        seen.append(dict(attrs))
        return {**attrs, "custom": ["yes"]}

    out = list(hier_db.interfeatures([a, b], attribute_func=cb))
    # Once per flank, not once per gap.
    assert len(seen) == 2
    assert seen == [{"k": ["a"]}, {"k": ["b"]}]
    assert out[0].attributes["custom"] == ["yes"]
    # Both flanks' values survive the merge, deduplicated and sorted.
    assert out[0].attributes["k"] == ["a", "b"]


def test_interfeatures_update_attributes(hier_db):
    a = Feature(seqid="chr1", start=1, end=10, attributes={"a": "1"}, dialect={"fmt": "gff3"})
    b = Feature(seqid="chr1", start=20, end=30, attributes={"b": "2"}, dialect={"fmt": "gff3"})
    out = list(hier_db.interfeatures([a, b], update_attributes={"forced": ["yes"]}))
    assert out[0].attributes["forced"] == ["yes"]


def test_interfeatures_empty_input(hier_db):
    assert list(hier_db.interfeatures([])) == []


# ---------------------------------------------------------------------------
# merge / merge_all
# ---------------------------------------------------------------------------


def test_merge_overlapping_features(hier_db):
    feats = [
        Feature(
            seqid="chr1", featuretype="exon", strand="+", start=1, end=100, dialect={"fmt": "gff3"}
        ),
        Feature(
            seqid="chr1", featuretype="exon", strand="+", start=50, end=150, dialect={"fmt": "gff3"}
        ),
        Feature(
            seqid="chr1",
            featuretype="exon",
            strand="+",
            start=300,
            end=400,
            dialect={"fmt": "gff3"},
        ),
    ]
    merged = list(hier_db.merge(feats))
    assert len(merged) == 2
    assert merged[0].start == 1 and merged[0].end == 150
    assert len(merged[0].children) == 2
    assert merged[1].start == 300


def test_merge_empty_input(hier_db):
    assert list(hier_db.merge([])) == []


def test_merge_with_custom_criteria(hier_db):
    feats = [
        Feature(
            seqid="chr1", featuretype="exon", strand="+", start=1, end=10, dialect={"fmt": "gff3"}
        ),
        Feature(
            seqid="chr1", featuretype="CDS", strand="+", start=5, end=15, dialect={"fmt": "gff3"}
        ),
    ]
    # Default criteria require same featuretype → no merge.
    out_default = list(hier_db.merge(feats))
    assert len(out_default) == 2
    # Drop featuretype criterion → both merge.
    out_relaxed = list(
        hier_db.merge(feats, merge_criteria=(mc.seqid, mc.overlap_end_inclusive, mc.strand))
    )
    assert len(out_relaxed) == 1


def _feat(seqid="chr1", featuretype="exon", start=1, end=10, strand="+", frame=".", source="s"):
    return Feature(
        seqid=seqid,
        source=source,
        featuretype=featuretype,
        start=start,
        end=end,
        strand=strand,
        frame=frame,
        dialect={"fmt": "gff3"},
    )


def _exons_only(acc, cur, components):
    """A criterion that refuses a feature outright: only exons merge."""
    return cur.featuretype == "exon"


def test_merge_takes_a_single_criterion_as_well_as_a_sequence(hier_db):
    feats = [_feat(start=1, end=10), _feat(start=5, end=20)]
    (merged,) = hier_db.merge(feats, merge_criteria=mc.overlap_end_inclusive)
    assert (merged.start, merged.end) == (1, 20)


def test_a_feature_that_fails_its_own_criteria_passes_through_alone(hier_db):
    """A feature its own criteria refuse never opens a run, wherever it falls:
    first in the input, or as the feature that ended the previous run. Were
    it to open one, the exon after the CDS here would merge into it."""
    criteria = (mc.seqid, mc.overlap_end_inclusive, _exons_only)
    exon1 = _feat(start=100, end=200)
    cds = _feat(featuretype="CDS", start=150, end=250)
    exon2 = _feat(start=240, end=400)
    for feats in ([cds, exon2], [exon1, cds, exon2]):
        out = list(hier_db.merge(feats, merge_criteria=criteria))
        assert [(f.featuretype, f.start, f.end) for f in out] == [
            (f.featuretype, f.start, f.end) for f in feats
        ]
        assert all(f.children == () for f in out)


def test_a_merge_of_features_that_disagree_says_so(hier_db):
    """Where the components disagree the merged feature does not keep the
    first one's value: the seqids are listed, strand and frame become `.`
    and the type becomes `sequence_feature`. The sources are joined, and both
    ends extend, so the input need not be sorted by start."""
    feats = [
        _feat(seqid="chr1", featuretype="CDS", start=50, end=80, strand="+", frame="0", source="b"),
        _feat(
            seqid="chr2", featuretype="exon", start=10, end=60, strand="-", frame="1", source="a"
        ),
    ]
    (merged,) = hier_db.merge(feats, merge_criteria=lambda acc, cur, components: True)
    assert (merged.seqid, merged.strand, merged.frame) == ("chr1,chr2", ".", ".")
    assert (merged.featuretype, merged.source) == ("sequence_feature", "a,b")
    assert (merged.start, merged.end) == (10, 80)
    assert [c.start for c in merged.children] == [50, 10]
    # The caller's features are left as they were.
    assert (feats[0].seqid, feats[0].start, feats[0].strand) == ("chr1", 50, "+")


def test_merge_all_reads_an_empty_featuretype_list_as_no_filter():
    """An empty `featuretypes_groups` used to merge nothing and return [];
    gffutils reads it as "no featuretype filter"."""
    from gffbase import example_filename

    def run(groups):
        db = create_db(example_filename("hierarchy.gff3"), ":memory:")
        merged = sorted(
            (f.featuretype, f.start, f.end) for f in db.merge_all(featuretypes_groups=groups)
        )
        stored = sorted((f.id, f.start, f.end) for f in db.all_features())
        db.close()
        return merged, stored

    assert run(()) == run((None,))
    assert run(())[0]


def test_merge_all_returns_list(hier_db):
    out = hier_db.merge_all(featuretypes_groups=("exon",))
    assert isinstance(out, list)
    # Three exons in hierarchy.gff3 (e1, e2, e3); e1 / e2 don't overlap; e3 distinct.
    assert len(out) >= 1


# ---------------------------------------------------------------------------
# create_introns / create_splice_sites
# ---------------------------------------------------------------------------


def test_create_introns_grandparent(hier_db):
    introns = list(hier_db.create_introns(grandparent_featuretype="gene"))
    # Expect at least one intron from t1's two exons.
    assert any(f.featuretype == "intron" for f in introns)


def test_create_introns_parent(hier_db):
    introns = list(hier_db.create_introns(grandparent_featuretype=None, parent_featuretype="mRNA"))
    assert any(f.featuretype == "intron" for f in introns)


def test_create_introns_requires_one_anchor(hier_db):
    with pytest.raises(ValueError):
        list(hier_db.create_introns(grandparent_featuretype="gene", parent_featuretype="mRNA"))
    with pytest.raises(ValueError):
        list(hier_db.create_introns(grandparent_featuretype=None, parent_featuretype=None))


def test_create_splice_sites(hier_db):
    """Splice sites are 2 bp and typed by their position in the transcript.

    They used to be 1 bp and always typed `splice_site`. A splice site is a
    dinucleotide (GT donor, AG acceptor), so a 1 bp feature names half of one;
    and the type carries the biology -- the left site of a minus-strand
    transcript is its 3' site, not its 5'.
    """
    sites = list(hier_db.create_splice_sites(grandparent_featuretype="gene"))
    assert len(sites) >= 2
    assert all(len(f) == 2 for f in sites), [len(f) for f in sites]
    assert all(
        f.featuretype
        in {"five_prime_cis_splice_site", "three_prime_cis_splice_site", "splice_site"}
        for f in sites
    )
    # A stranded transcript gets both a donor and an acceptor, never two of
    # the same kind.
    stranded = [f for f in sites if f.strand in "+-"]
    if stranded:
        assert {f.featuretype for f in stranded} == {
            "five_prime_cis_splice_site",
            "three_prime_cis_splice_site",
        }
    # All left sites precede all right sites.
    assert len({f.featuretype for f in sites[: len(sites) // 2]}) <= 1


@pytest.mark.parametrize(
    ("strand", "left", "right"),
    [
        ("+", "five_prime_cis_splice_site", "three_prime_cis_splice_site"),
        ("-", "three_prime_cis_splice_site", "five_prime_cis_splice_site"),
        (".", "splice_site", "splice_site"),
    ],
)
def test_splice_sites_are_typed_by_the_transcripts_strand(strand, left, right):
    """An intron's donor (5') site is at its 5' end in the transcript: its left
    end on the plus strand, its right end on the minus strand. Unstranded,
    neither end can be named. The sites are the intron's first two and last
    two bases."""
    gff = (
        "##gff-version 3\n"
        f"chr1\ts\tgene\t100\t1000\t.\t{strand}\t.\tID=g\n"
        f"chr1\ts\tmRNA\t100\t1000\t.\t{strand}\t.\tID=t;Parent=g\n"
        f"chr1\ts\texon\t100\t200\t.\t{strand}\t.\tID=e1;Parent=t\n"
        f"chr1\ts\texon\t500\t600\t.\t{strand}\t.\tID=e2;Parent=t\n"
    )
    db = create_db(gff, ":memory:", from_string=True)
    sites = list(db.create_splice_sites(grandparent_featuretype="gene"))
    assert [(f.featuretype, f.start, f.end, f.strand) for f in sites] == [
        (left, 201, 202, strand),
        (right, 498, 499, strand),
    ]


# ---------------------------------------------------------------------------
# bed12 / children_bp / iter_by_parent_childs
# ---------------------------------------------------------------------------


#: BED12 requires the blocks to span the feature: blockStarts are offsets from
#: chromStart and the last block must reach chromEnd. `hierarchy.gff3` declares
#: its transcripts 100..1000 while their exons stop at 600, which no real
#: annotation does -- 5000/5000 MANE transcripts span their exons exactly -- so
#: bed12 gets its own coherent fixture rather than reshaping a file fifteen
#: other test modules depend on.
BED12_SRC = (
    "##gff-version 3\n"
    "chr1\tsrc\tgene\t100\t600\t.\t+\t.\tID=g1;Name=geneA\n"
    "chr1\tsrc\tmRNA\t100\t600\t.\t+\t.\tID=t1;Parent=g1\n"
    "chr1\tsrc\texon\t100\t200\t.\t+\t.\tID=e1;Parent=t1\n"
    "chr1\tsrc\texon\t500\t600\t.\t+\t.\tID=e2;Parent=t1\n"
    "chr1\tsrc\tCDS\t120\t200\t.\t+\t0\tID=c1;Parent=t1\n"
    "chr1\tsrc\tCDS\t500\t580\t.\t+\t2\tID=c2;Parent=t1\n"
    # No CDS children, for the whole-feature-thick case.
    "chr1\tsrc\tmRNA\t100\t300\t.\t+\t.\tID=t2;Parent=g1\n"
    "chr1\tsrc\texon\t100\t300\t.\t+\t.\tID=e3;Parent=t2\n"
)


@pytest.fixture
def bed12_db(tmp_path):
    src = tmp_path / "bed12.gff3"
    src.write_text(BED12_SRC)
    return create_db(str(src), str(tmp_path / "bed12.duckdb"), force=True)


def test_bed12_basic(bed12_db):
    line = bed12_db.bed12("t1")
    cols = line.split("\t")
    assert len(cols) == 12
    assert cols[0] == "chr1"
    assert cols[3] in {"t1", "."}
    # block_count = 2 exons
    assert cols[9] == "2"


def test_bed12_with_feature_object(bed12_db):
    feat = bed12_db["t1"]
    line = bed12_db.bed12(feat)
    assert line.split("\t")[0] == "chr1"


def test_bed12_no_cds_marks_the_whole_feature_thick(bed12_db):
    """With no CDS children, thickStart/thickEnd span the feature.

    This used to collapse both to `chromStart`, which renders the feature
    entirely THIN -- the opposite claim, and one a genome browser draws
    differently. The oracle uses the feature's own (1-based) start and its
    stop, and that asymmetry with `chromStart` is deliberate upstream.
    """
    feat = bed12_db["t2"]
    cols = bed12_db.bed12("t2").split("\t")
    assert int(cols[6]) == feat.start
    assert int(cols[7]) == feat.end
    assert int(cols[6]) != int(cols[7]), "a thick span of zero is not 'no CDS'"


def test_bed12_has_no_trailing_comma(bed12_db):
    """UCSC tolerates one; the oracle emits none, so every line differed."""
    cols = bed12_db.bed12("t1").split("\t")
    assert not cols[10].endswith(",")
    assert not cols[11].endswith(",")
    assert len(cols[10].split(",")) == int(cols[9])
    assert len(cols[11].split(",")) == int(cols[9])


def test_bed12_refuses_both_thick_and_thin(bed12_db):
    with pytest.raises(ValueError, match="only specify one"):
        bed12_db.bed12("t1", thick_featuretype=["CDS"], thin_featuretype=["UTR"])


UTRS = ["five_prime_UTR", "three_prime_UTR"]

#: Rows under one transcript on exons 100..200 and 500..600, and the thick
#: span (BED coordinates) the UTRs leave. Each layout carries the CDS that the
#: UTRs leave over, so the thin path can be checked against the CDS path.
UTR_LAYOUTS = {
    "a UTR row at each end": (
        [("five_prime_UTR", 100, 119), ("CDS", 120, 200), ("CDS", 500, 580)]
        + [("three_prime_UTR", 581, 600)],
        (119, 580),
    ),
    "a 5' UTR in two rows": (
        [("five_prime_UTR", 100, 200), ("five_prime_UTR", 500, 509), ("CDS", 510, 580)]
        + [("three_prime_UTR", 581, 600)],
        (509, 580),
    ),
    "a 5' UTR only": (
        [("five_prime_UTR", 100, 119), ("CDS", 120, 200), ("CDS", 500, 600)],
        (119, 600),
    ),
    "a 3' UTR only": (
        [("CDS", 100, 200), ("CDS", 500, 580), ("three_prime_UTR", 581, 600)],
        (99, 580),
    ),
    "a 5' UTR that ends with its exon": (
        [("five_prime_UTR", 100, 200), ("CDS", 500, 580), ("three_prime_UTR", 581, 600)],
        (499, 580),
    ),
}


def _utr_db(rows, strand="+"):
    lines = [
        "##gff-version 3",
        f"chr1\ts\tmRNA\t100\t600\t.\t{strand}\t.\tID=t",
        f"chr1\ts\texon\t100\t200\t.\t{strand}\t.\tParent=t",
        f"chr1\ts\texon\t500\t600\t.\t{strand}\t.\tParent=t",
    ]
    lines += [f"chr1\ts\t{ft}\t{s}\t{e}\t.\t{strand}\t.\tParent=t" for ft, s, e in rows]
    return create_db("\n".join(lines) + "\n", ":memory:", from_string=True)


def _thick(line):
    cols = line.split("\t")
    return int(cols[6]), int(cols[7])


@pytest.mark.parametrize("strand", ["+", "-"])
@pytest.mark.parametrize("layout", list(UTR_LAYOUTS))
def test_bed12_thick_span_from_utrs_is_what_they_leave_uncovered(layout, strand):
    """`thin_featuretype` names the untranslated parts, so the thick span is
    the block bases no thin row covers -- the CDS span, when UTRs and CDS
    tile the exons. gffutils documents a shortcut instead (thickStart at the
    first thin row's end, thickEnd before the last one's start), which is
    right only with one UTR row at each end: a UTR on one side only gives an
    inverted span, and a UTR split across exons puts the span in the wrong
    place. 255 of MANE v1.5's 19,051 transcripts with UTRs took the shortcut's
    wrong answer even with each UTR fused into one row, and a GTF has a row
    per exon."""
    rows, expected = UTR_LAYOUTS[layout]
    db = _utr_db(rows, strand)
    thin = _thick(db.bed12("t", thick_featuretype=None, thin_featuretype=UTRS))
    assert thin == expected
    assert thin == _thick(db.bed12("t"))


def test_bed12_with_utrs_covering_every_base_has_no_thick_part():
    """BED's convention for a feature with no thick part: thickStart and
    thickEnd both at chromStart."""
    db = _utr_db([("five_prime_UTR", 100, 200), ("five_prime_UTR", 500, 600)])
    assert _thick(db.bed12("t", thick_featuretype=None, thin_featuretype=UTRS)) == (99, 99)


def test_bed12_with_no_thin_rows_is_entirely_thick_as_without_cds():
    """No UTR rows, nothing thin: the same whole-feature span the CDS path
    gives a transcript with no CDS, the oracle's."""
    db = _utr_db([])
    assert _thick(db.bed12("t", thick_featuretype=None, thin_featuretype=UTRS)) == (100, 600)
    assert _thick(db.bed12("t")) == (100, 600)


def test_bed12_thick_span_from_a_fused_utr_uses_its_segments():
    """In strict mode, rows that share an ID are one feature with a segment
    per row. A 5' UTR split across exons spans an intron, which no block
    contains, so its span would serve; a `UTR` whose one ID is used at both
    ends spans the whole CDS, so only its segments give the right answer."""
    head = (
        "##gff-version 3\n"
        "chr1\ts\tmRNA\t100\t600\t.\t+\t.\tID=t\n"
        "chr1\ts\texon\t100\t200\t.\t+\t.\tID=e1;Parent=t\n"
        "chr1\ts\texon\t500\t600\t.\t+\t.\tID=e2;Parent=t\n"
    )
    split_5prime = (
        "chr1\ts\tfive_prime_UTR\t100\t200\t.\t+\t.\tID=u5;Parent=t\n"
        "chr1\ts\tfive_prime_UTR\t500\t509\t.\t+\t.\tID=u5;Parent=t\n"
        "chr1\ts\tCDS\t510\t580\t.\t+\t0\tID=c;Parent=t\n"
        "chr1\ts\tthree_prime_UTR\t581\t600\t.\t+\t.\tID=u3;Parent=t\n"
    )
    one_id_both_ends = (
        "chr1\ts\tUTR\t100\t119\t.\t+\t.\tID=u;Parent=t\n"
        "chr1\ts\tCDS\t120\t200\t.\t+\t0\tID=c;Parent=t\n"
        "chr1\ts\tCDS\t500\t580\t.\t+\t2\tID=c;Parent=t\n"
        "chr1\ts\tUTR\t581\t600\t.\t+\t.\tID=u;Parent=t\n"
    )
    for body, fused, thin, expected in (
        (split_5prime, "u5", UTRS, (509, 580)),
        (one_id_both_ends, "u", ["UTR"], (119, 580)),
    ):
        db = create_db(head + body, ":memory:", from_string=True, mode="strict")
        assert len(db[fused].segments) == 2
        assert _thick(db.bed12("t", thick_featuretype=None, thin_featuretype=thin)) == expected
        assert _thick(db.bed12("t")) == expected


def test_children_bp_sums_exon_lengths(hier_db):
    # t1: exon e1 = 100..200 (101 bp), e2 = 500..600 (101 bp)
    bp = hier_db.children_bp("t1", child_featuretype="exon")
    assert bp == 202


def test_children_bp_with_merge_dedupe(hier_db):
    bp_no_merge = hier_db.children_bp("t1", child_featuretype="exon")
    bp_merge = hier_db.children_bp("t1", child_featuretype="exon", merge=True)
    # Non-overlapping exons: merge doesn't shrink total bp.
    assert bp_merge == bp_no_merge


def test_children_bp_refuses_keywords_it_does_not_take(hier_db):
    """gffutils removed `ignore_strand` because it gave the wrong answer, and
    dropping it silently would return a number that looks right. Both
    libraries refuse it with the same message; any other unknown keyword is a
    TypeError naming it."""
    with pytest.raises(ValueError, match="'ignore_strand' has been deprecated"):
        hier_db.children_bp("t1", ignore_strand=True)
    with pytest.raises(TypeError, match="featuretype"):
        hier_db.children_bp("t1", featuretype="exon")


def test_iter_by_parent_childs(hier_db):
    groups = list(hier_db.iter_by_parent_childs(featuretype="gene"))
    assert len(groups) == 1
    parent, *kids = groups[0]
    assert parent.id == "g1"
    assert len(kids) >= 5


# ---------------------------------------------------------------------------
# delete / add_relation / update
# ---------------------------------------------------------------------------


def test_delete_by_id(hier_db):
    hier_db.delete("e1")
    with pytest.raises(FeatureNotFoundError):
        _ = hier_db["e1"]


def test_delete_by_feature_object(hier_db):
    f = hier_db["e1"]
    hier_db.delete(f)
    with pytest.raises(FeatureNotFoundError):
        _ = hier_db["e1"]


def test_delete_iterable_of_ids(hier_db):
    hier_db.delete(["e1", "e2"])
    with pytest.raises(FeatureNotFoundError):
        _ = hier_db["e1"]
    with pytest.raises(FeatureNotFoundError):
        _ = hier_db["e2"]


def test_delete_iterable_of_features(hier_db):
    feats = [hier_db["e1"], hier_db["e2"]]
    hier_db.delete(feats)
    assert "e1" not in hier_db
    assert "e2" not in hier_db


def test_delete_empty_iterable_is_noop(hier_db):
    hier_db.delete([])
    assert "g1" in hier_db


def test_delete_of_a_middle_node_leaves_no_orphaned_closure_rows(hier_db):
    """Deleting a transcript must take its exons out of the gene's descendants.

    `delete()` used to remove only the closure rows that NAMED the deleted id
    as ancestor or descendant. A depth-2 row like `g1 -> e1` names neither --
    it merely routed *through* the transcript -- so it survived, and
    `children(g1, level=None)` kept returning exons of a transcript that no
    longer existed. The closure is rebuilt from `edges` now, which is what
    `update()` already did.
    """
    # t1's own children, which reach g1 only THROUGH t1. (t2's exon e3 is a
    # sibling branch and must survive -- deleting t1 says nothing about it.)
    orphaned_by_the_delete = {f.id for f in hier_db.children("t1", level=None)}
    assert orphaned_by_the_delete == {"e1", "e2", "c1", "c2"}, "precondition"

    before = {f.id for f in hier_db.children("g1", level=None)}
    assert {"t1"} | orphaned_by_the_delete <= before, "precondition: g1 reaches them all"

    hier_db.delete("t1")

    after = {f.id for f in hier_db.children("g1", level=None)}
    assert "t1" not in after
    still_reachable = after & orphaned_by_the_delete
    assert not still_reachable, (
        f"{sorted(still_reachable)} reached g1 only through the deleted t1, but are "
        "still reachable -- the depth-2 closure rows that routed through t1 survived"
    )
    assert "e3" in after, "t2's exon is a sibling branch and must be untouched"

    # And the stored closure must match a closure derived from scratch.
    stale = hier_db.execute(
        "SELECT COUNT(*) FROM closure c "
        "WHERE NOT EXISTS (SELECT 1 FROM features f WHERE f.id = c.ancestor) "
        "   OR NOT EXISTS (SELECT 1 FROM features f WHERE f.id = c.descendant)"
    ).fetchone()[0]
    assert stale == 0, f"{stale} closure rows reference a deleted feature"


def test_deleting_a_fused_feature_drops_its_resolution_record():
    """Strict mode records each fused run in `id_conflicts`. Deleting the
    feature drops its record too. Left behind, the record named a feature
    that no longer existed, `validate` reported it (INV-13), and a strict
    database's `update()`, which validates before it commits, refused every
    later update."""
    db = create_db(
        "##gff-version 3\n"
        "chr1\ts\tmRNA\t100\t900\t.\t+\t.\tID=t1\n"
        "chr1\ts\tCDS\t100\t200\t.\t+\t0\tID=cds1;Parent=t1\n"
        "chr1\ts\tCDS\t800\t900\t.\t+\t2\tID=cds1;Parent=t1\n",
        ":memory:",
        from_string=True,
        mode="strict",
    )
    assert db.conn.execute("SELECT kind FROM id_conflicts").fetchall() == [("multipart",)]
    db.delete("cds1")
    assert db.conn.execute("SELECT count(*) FROM id_conflicts").fetchone()[0] == 0
    assert not db.validate().violations
    db.update("chr1\ts\texon\t100\t200\t.\t+\t.\tID=e1;Parent=t1\n", from_string=True)
    assert [c.id for c in db.children("t1")] == ["e1"]


def test_deleting_a_renamed_duplicate_drops_its_duplicates_row():
    db = create_db(
        "##gff-version 3\n"
        "chr1\ts\tgene\t100\t900\t.\t+\t.\tID=g1\n"
        "chr1\ts\tgene\t1100\t1900\t.\t+\t.\tID=g1\n",
        ":memory:",
        from_string=True,
        merge_strategy="merge",
    )
    assert db.conn.execute("SELECT original_id, new_id FROM duplicates").fetchall() == [
        ("g1", "g1_1")
    ]
    db.delete("g1_1")
    assert db.conn.execute("SELECT count(*) FROM duplicates").fetchone()[0] == 0
    assert not db.validate().violations


@pytest.mark.parametrize("write", ["delete", "add_relations", "_insert"])
def test_a_write_that_fails_part_way_leaves_the_database_as_it_was(hier_db, monkeypatch, write):
    """A write is several statements. One failing part-way -- here, right
    after the closure rebuild and the refresh every write ends with -- must
    not leave the rest applied: features gone but their edges kept, or the
    closure emptied and never rebuilt. The handle's routing state goes back
    too, having been refreshed from rows the rollback undid."""

    def snapshot():
        return tuple(
            hier_db.conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
            for table in ("features", "attributes", "edges", "closure", "seqid_map", "meta")
        )

    def state():
        return hier_db._closure_max_depth, hier_db._n_multipart, dict(hier_db._seqid_y_map)

    before, routing = snapshot(), state()
    refresh = hier_db._refresh_depth_meta

    def refresh_then_fail():
        refresh()
        raise RuntimeError("interrupted")

    monkeypatch.setattr(hier_db, "_refresh_depth_meta", refresh_then_fail)
    new_gene = Feature(
        seqid="chrNew",
        source="s",
        featuretype="gene",
        start=1,
        end=9,
        strand="+",
        id="n1",
        attributes={"ID": ["n1"]},
    )
    action = {
        "delete": lambda: hier_db.delete(["t1", "t2"]),
        "add_relations": lambda: hier_db.add_relations([("g1", "e3")]),
        "_insert": lambda: hier_db._insert(new_gene),
    }[write]
    with pytest.raises(RuntimeError, match="interrupted"):
        action()
    monkeypatch.undo()
    assert snapshot() == before
    assert state() == routing
    assert not hier_db.validate().violations


def test_mutation_refreshes_the_depth_the_dispatcher_routes_on(hier_db):
    """`_closure_max_depth` is read once at open and the dispatcher trusts it.

    A mutation can change the corpus's real depth, so every mutator has to
    re-read it -- and persist it, so a handle opened later agrees. Neither
    `update()` nor `delete()` did.
    """
    hier_db.delete("t1")
    live = hier_db.execute("SELECT COALESCE(MAX(depth), 0) FROM closure").fetchone()[0]
    assert hier_db._closure_max_depth == live
    persisted = hier_db.execute("SELECT value FROM meta WHERE key = 'closure_max_depth'").fetchone()
    assert persisted is not None and int(persisted[0]) == live


def test_add_relation_creates_edge_and_closure(hier_db):
    # Insert a synthetic feature first.
    hier_db.conn.execute(
        'INSERT INTO features (id, seqid, source, featuretype, start, "end", '
        "score, strand, frame, attributes_blob, extra_blob, file_order, is_synthetic) "
        "VALUES ('orphan', 'chr1', 'test', 'leaf', 100, 200, '.', '+', '.', NULL, NULL, NULL, FALSE)"
    )
    hier_db.add_relation("g1", "orphan")
    # closure includes the new edge at depth 1
    rows = hier_db.conn.execute(
        "SELECT depth FROM closure WHERE ancestor='g1' AND descendant='orphan'"
    ).fetchall()
    assert (1,) in rows


def test_add_relation_with_callbacks(hier_db):
    seen = {}

    def parent_cb(p, c):
        seen["parent_called"] = True

    def child_cb(p, c):
        seen["child_called"] = True

    hier_db.conn.execute(
        'INSERT INTO features (id, seqid, source, featuretype, start, "end", '
        "score, strand, frame, attributes_blob, extra_blob, file_order, is_synthetic) "
        "VALUES ('cb', 'chr1', 'test', 'leaf', 100, 200, '.', '+', '.', NULL, NULL, NULL, FALSE)"
    )
    parent = hier_db["g1"]
    child = hier_db["cb"]
    hier_db.add_relation(parent, child, parent_func=parent_cb, child_func=child_cb)
    assert seen.get("parent_called") and seen.get("child_called")


def test_a_relation_callback_that_returns_a_feature_has_it_written_back(hier_db):
    """`parent_func` and `child_func` get `(parent, child)`, and a feature
    either returns is written back: the gffutils idiom of stamping the
    parent's id on the child. Writing back an emptied attribute set empties
    it in the database too."""

    def assign_child(parent, child):
        child.attributes["transcript_id"] = [parent.id]
        return child

    def tag_parent(parent, child):
        parent.attributes["shared_exon"] = [child.id]
        return parent

    hier_db.add_relation("t1", "e3", parent_func=tag_parent, child_func=assign_child)
    assert hier_db["e3"].attributes["transcript_id"] == ["t1"]
    assert hier_db["t1"].attributes["shared_exon"] == ["e3"]
    assert "e3" in [c.id for c in hier_db.children("t1", level=1)]

    def clear(parent, child):
        child.attributes = {}
        return child

    hier_db.add_relation("t2", "e1", child_func=clear)
    assert dict(hier_db["e1"].attributes) == {}
    assert not hier_db.validate().violations


SPLIT_CDS = (
    "##gff-version 3\n"
    "chr1\ts\tgene\t100\t900\t.\t+\t.\tID=g1\n"
    "chr1\ts\tmRNA\t100\t900\t.\t+\t.\tID=t1;Parent=g1\n"
    "chr1\ts\tCDS\t100\t200\t.\t+\t0\tID=c1;Parent=t1;part=one\n"
    "chr1\ts\tCDS\t800\t900\t.\t+\t2\tID=c1;Parent=t1;part=two\n"
    "chr2\ts\tgene\t100\t900\t.\t+\t.\tID=g2\n"
)


def test_an_edit_to_a_multipart_feature_reaches_every_segment():
    """`child_func` sees the feature, whose attributes are its first line's.
    What it changed is changed on every line; what it left alone stays as each
    line had it. The other lines' attribute rows used to be deleted, and none
    of the lines got the edit."""

    def annotate(parent, child):
        child.attributes["Note"] = ["checked"]
        del child.attributes["Parent"]
        return child

    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    db.add_relation("g1", "c1", child_func=annotate)
    cds = db["c1"]
    assert dict(cds.attributes) == {"ID": ["c1"], "part": ["one"], "Note": ["checked"]}
    assert [dict(s.attributes) for s in cds.segments] == [
        {"ID": ["c1"], "part": ["one"], "Note": ["checked"]},
        {"ID": ["c1"], "part": ["two"], "Note": ["checked"]},
    ]
    assert [(s.start, s.end, s.frame) for s in cds.segments] == [(100, 200, "0"), (800, 900, "2")]
    assert not db.validate(level="full").violations


def test_an_edit_with_bare_attribute_values_is_stored_whole(monkeypatch):
    """With `always_return_list` off, a one-value attribute reads as a plain
    string, which was written back one character at a time."""
    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    monkeypatch.setattr("gffbase.constants.always_return_list", False)

    def annotate(parent, child):
        child.attributes["Note"] = "abc"
        return child

    db.add_relation("g1", "c1", child_func=annotate)
    monkeypatch.undo()
    assert [s.attributes["Note"] for s in db["c1"].segments] == [["abc"], ["abc"]]
    assert not db.validate(level="full").violations


def test_an_edit_can_make_the_segments_of_a_feature_alike():
    def same_part(parent, child):
        child.attributes["part"] = ["any"]
        return child

    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    db.add_relation("g1", "c1", child_func=same_part)
    assert [s.attributes["part"] for s in db["c1"].segments] == [["any"], ["any"]]
    assert not db.validate(level="full").violations


def test_a_callback_that_edits_no_attribute_leaves_column_9_alone():
    def rename_source(parent, child):
        assert child.attributes["part"] == ["one"]  # reading is not editing
        child.source = "curated"
        return child

    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    before = [s.to_line().split("\t")[8] for s in db["c1"].segments]
    db.add_relation("g1", "c1", child_func=rename_source)
    assert [s.to_line().split("\t")[8] for s in db["c1"].segments] == before
    assert {s.source for s in db["c1"].segments} == {"curated"}
    assert not db.validate(level="full").violations


@pytest.mark.parametrize(
    "column, value", [("start", 50), ("end", 950), ("frame", "1"), ("score", "7")]
)
def test_a_callback_cannot_change_what_each_segment_has_of_its_own(column, value):
    """`start` and `end` span the segments, and `score` and `frame` are the
    first one's, so there is no saying which line an edit is for."""

    def edit(parent, child):
        setattr(child, column, value)
        return child

    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    with pytest.raises(ValueError, match=f"{column} of 'c1', which has 2 segments"):
        db.add_relation("g1", "c1", child_func=edit)
    assert [c.id for c in db.children("g1", level=1)] == ["t1"], "the relation was kept"
    assert not db.validate(level="full").violations


@pytest.mark.parametrize("seqid", ["chr2", "chr9"])
@pytest.mark.parametrize("fid", ["t1", "c1"])
def test_a_feature_moved_to_another_sequence_is_found_there(fid, seqid):
    """The R-tree files features by sequence. A moved one kept its old place
    there, so `region()` on the new sequence did not return it."""

    def move(parent, child):
        child.seqid = seqid
        return child

    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    db.add_relation("g2", fid, child_func=move)
    assert fid in [f.id for f in db.region(f"{seqid}:1-1000")]
    assert fid not in [f.id for f in db.region("chr1:1-1000")]
    batched = db.region_batched([(seqid, 1, 1000)]).to_pylist()
    assert fid in [row["id"] for row in batched]
    assert not db.validate(level="full").violations


def test_a_callback_that_returns_a_feature_the_database_lacks_changes_nothing(hier_db):
    def rename(parent, child):
        child.id = "nope"
        return child

    with pytest.raises(FeatureNotFoundError, match="nope"):
        hier_db.add_relation("g1", "e1", child_func=rename)
    assert "e1" not in [c.id for c in hier_db.children("g1", level=1)]
    assert not hier_db.validate().violations


def test_a_merged_feature_gets_an_id_no_feature_has():
    """A merge names its result `<featuretype>_<n>`, stepping past an id the
    file already uses."""
    db = create_db(
        "##gff-version 3\n"
        "chr1\ts\texon\t100\t200\t.\t+\t.\tID=exon_1\n"
        "chr1\ts\texon\t150\t300\t.\t+\t.\tID=exon_b\n",
        ":memory:",
        from_string=True,
    )
    (merged,) = db.merge(list(db.features_of_type("exon", order_by="start")))
    assert merged.id == "exon_2"
    assert [c.id for c in merged.children] == ["exon_1", "exon_b"]


def test_inserting_on_a_new_sequence_gives_it_a_band_of_its_own(hier_db):
    """`_insert` -- gffutils' private API, which `merge_all` also uses -- on a
    seqid the database has not seen. Every sequence has a band of its own in
    `seqid_map`, which the R-tree's boxes are built on, so a new one needs a
    new band: on the first chromosome's, `region()` there would see it."""
    before = dict(hier_db.conn.execute("SELECT seqid, seqid_y FROM seqid_map").fetchall())
    on_chr1 = sorted(f.id for f in hier_db.region(("chr1", 150, 160)))
    hier_db._insert(
        Feature(
            seqid="chrNew",
            source="s",
            featuretype="gene",
            start=150,
            end=160,
            strand="+",
            id="newgene",
            attributes={"ID": ["newgene"]},
        )
    )
    bands = dict(hier_db.conn.execute("SELECT seqid, seqid_y FROM seqid_map").fetchall())
    assert set(bands) == set(before) | {"chrNew"}
    assert bands["chrNew"] not in before.values()
    assert [f.id for f in hier_db.region(("chrNew", 150, 160))] == ["newgene"]
    assert sorted(f.id for f in hier_db.region(("chr1", 150, 160))) == on_chr1
    assert not hier_db.validate().violations


def test_inserting_anything_but_a_feature_is_a_type_error_and_writes_nothing(hier_db):
    """`_insert` takes a `Feature`, as gffutils' does. A line of text or a
    dict is refused before anything is written."""
    before = hier_db.count_features_of_type()
    for bad in ("chr1\ts\tgene\t1\t9\t.\t+\t.\tID=x", {"id": "x"}):
        with pytest.raises(TypeError, match="takes a Feature"):
            hier_db._insert(bad)
    assert hier_db.count_features_of_type() == before


def test_update_appends_features(hier_db):
    new_feat = Feature(
        seqid="chr1",
        source="test",
        featuretype="exon",
        start=10000,
        end=10500,
        score=".",
        strand="+",
        frame=".",
        attributes={"ID": "newx"},
        dialect={"fmt": "gff3"},
        id="newx",
    )
    hier_db.update([new_feat])
    assert "newx" in hier_db
    assert hier_db["newx"].start == 10000
