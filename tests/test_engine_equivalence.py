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
"""Differential test: the Rust and Python engines must produce identical
output for the same input. Skipped automatically if the Rust extension is
not built.
"""

from __future__ import annotations

import pytest
from gffbase import native_available, parse_gff
from gffbase.parser import parse_bytes


@pytest.mark.skipif(not native_available(), reason="Rust extension not built")
def test_engines_agree_on_gff3(gff3_path):
    py_feats = list(parse_gff(gff3_path, engine="python"))
    rs_feats = list(parse_gff(gff3_path, engine="rust"))
    assert len(py_feats) == len(rs_feats)
    for a, b in zip(py_feats, rs_feats, strict=True):
        assert a.seqid == b.seqid
        assert a.source == b.source
        assert a.featuretype == b.featuretype
        assert a.start == b.start
        assert a.end == b.end
        assert a.strand == b.strand
        assert a.attributes_blob == b.attributes_blob
        assert a.attributes_pairs == b.attributes_pairs


@pytest.mark.skipif(not native_available(), reason="Rust extension not built")
def test_engines_agree_on_gtf(gtf_path):
    py_feats = list(parse_gff(gtf_path, engine="python"))
    rs_feats = list(parse_gff(gtf_path, engine="rust"))
    assert len(py_feats) == len(rs_feats)
    for a, b in zip(py_feats, rs_feats, strict=True):
        assert a.attributes_pairs == b.attributes_pairs


_ENGINES = [
    "python",
    pytest.param(
        "rust", marks=pytest.mark.skipif(not native_available(), reason="Rust extension not built")
    ),
]


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize(
    "suffix, line",
    [
        (".gtf", 'chr1\ts\texon\t1\t10\t.\t+\t.\tgene_id "g1" ; transcript_id "t1" ;\n'),
        (".gff3", "chr1\ts\tgene\t1\t10\t.\t+\t.\tID=g1 ; Name=x\n"),
    ],
)
def test_a_semicolon_spaced_on_both_sides_is_the_separator_recorded(tmp_path, engine, suffix, line):
    """gffutils tests ` ; ` before `; `. Both engines tested `; ` first, which
    every ` ; ` column also contains, so the wider separator was never
    recorded and a feature edited in such a file was written back with `; `."""
    from gffbase import detect_dialect

    path = tmp_path / f"spaced{suffix}"
    path.write_text(line)
    assert detect_dialect(str(path), engine=engine)["field separator"] == " ; "


@pytest.mark.parametrize("engine", _ENGINES)
def test_the_space_before_a_spaced_semicolon_is_separator_not_value(tmp_path, engine):
    """gffutils splits `ID=g1 ; Name=x` on ` ; ` and reads the ID as `g1`.
    Both engines kept the space before `;` as value data, so the ID was `g1 `
    and `db["g1"]` raised FeatureNotFoundError. One space goes with the
    separator, as gffutils has it; strict mode still keeps every byte."""
    path = tmp_path / "spaced.gff3"
    path.write_text("chr1\ts\tgene\t1\t10\t.\t+\t.\tID=g1 ; Note=a  ; Name=x ;\n")
    compat = list(parse_gff(str(path), engine=engine, validation="gffutils", strict=False))
    assert compat[0].attributes_pairs == [("ID", "g1", 0), ("Note", "a ", 0), ("Name", "x", 0)]
    strict = list(parse_gff(str(path), engine=engine))
    assert strict[0].attributes_pairs[0] == ("ID", "g1 ", 0)

    # As 0.3 read it, for `update()` on a database that 0.3 built.
    text = path.read_bytes()
    for records in (
        parse_gff(str(path), engine=engine, validation="gffutils", _keep_spaces=True),
        parse_bytes(text, engine=engine, validation="gffutils", _keep_spaces=True),
    ):
        pairs = [record.attributes_pairs for record in records]
        assert pairs == [[("ID", "g1 ", 0), ("Note", "a  ", 0), ("Name", "x ", 0)]]


def test_a_file_with_spaced_semicolons_reads_and_writes_as_gffutils_does(tmp_path):
    from gffbase import create_db

    path = tmp_path / "spaced.gff3"
    path.write_text(
        "chr1\ts\tgene\t1\t10\t.\t+\t.\tID=g1 ; Name=x\n"
        "chr1\ts\tmRNA\t1\t10\t.\t+\t.\tID=t1 ; Parent=g1 ; Name=y\n"
    )
    db = create_db(str(path), ":memory:")
    assert [c.id for c in db.children("g1")] == ["t1"]
    gene = db["g1"]
    gene.attributes["Name"] = ["z"]
    assert str(gene).split("\t")[8] == "ID=g1 ; Name=z"
