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
"""How big a prefetch window is.

A relation call on a feature an open stream holds is answered, with its
neighbours', by one query (`FeatureDB._from_window`). The window doubles
while a loop uses what it fetched and shrinks to a quarter when it does not,
so a dense loop reaches the largest window and a sparse loop -- one call per
many features -- stops paying for neighbours it never asks about. The test
files elsewhere hold fewer features than the first window, so neither change
ever happened in them.

Answers are the per-call path's either way; the state machine in
`test_prefetch_state_machine.py` checks that under every interleaving.
"""

from __future__ import annotations

from gffbase import create_db
from gffbase.interface import FeatureDB

N_GENES = 300


def _gff() -> str:
    lines = ["##gff-version 3"]
    for g in range(N_GENES):
        start = 1 + g * 1000
        lines.append(f"chr1\tt\tgene\t{start}\t{start + 900}\t.\t+\t.\tID=g{g}")
        lines.append(f"chr1\tt\tmRNA\t{start}\t{start + 900}\t.\t+\t.\tID=t{g};Parent=g{g}")
    return "\n".join(lines) + "\n"


def _per_call(db, gene_id: str) -> list[str]:
    """An id from a list, not a stream: the per-call path."""
    return [c.id for c in db.children(gene_id, level=1)]


def test_a_dense_loop_grows_its_window():
    db = create_db(_gff(), ":memory:", from_string=True)
    expected = {f"g{g}": _per_call(db, f"g{g}") for g in range(N_GENES)}
    got = {}
    for gene in db.features_of_type("gene"):
        got[gene.id] = [c.id for c in db.children(gene, level=1)]
    assert got == expected
    assert max(db._window_size.values()) > FeatureDB._WINDOW_FIRST
    assert max(db._window_size.values()) <= FeatureDB._WINDOW_MAX
    db.close()


def test_a_sparse_loop_shrinks_its_window():
    db = create_db(_gff(), ":memory:", from_string=True)
    got = {}
    for i, gene in enumerate(db.features_of_type("gene")):
        if i % 25 == 0:
            got[gene.id] = [c.id for c in db.children(gene, level=1)]
    assert got == {f"g{g}": [f"t{g}"] for g in range(0, N_GENES, 25)}
    assert db._window_size
    assert max(db._window_size.values()) < FeatureDB._WINDOW_FIRST
    db.close()


def test_a_type_no_child_has_is_answered_empty_from_the_window():
    db = create_db(_gff(), ":memory:", from_string=True)
    got = [list(db.children(g, featuretype="CDS")) for g in db.features_of_type("gene")]
    assert got == [[]] * N_GENES
    db.close()


def test_a_type_no_parent_at_that_level_has_is_answered_empty_from_the_window():
    """An mRNA's level-1 parent is a gene, so asking for an exon there finds
    nothing, without a query over an empty list of ids."""
    db = create_db(_gff(), ":memory:", from_string=True)
    got = [list(db.parents(t, level=1, featuretype="exon")) for t in db.features_of_type("mRNA")]
    assert got == [[]] * N_GENES
    assert [p.id for p in db.parents("t0", level=1, featuretype="gene")] == ["g0"]
    db.close()
