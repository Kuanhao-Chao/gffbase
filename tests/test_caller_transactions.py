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
"""Writes inside a transaction the caller opened.

`update()` joins a transaction the caller already has open, and `delete()`
and `add_relations()` run inside one as plain statements, so the caller's
COMMIT or ROLLBACK decides what stays. A write also refreshes what the
handle keeps in memory to route queries -- the deepest closure level,
whether any feature is multipart, the seqid bands -- from rows the caller
may then roll back. After either outcome the handle must answer as a
freshly opened one does.
"""

from __future__ import annotations

import duckdb
import pytest
from gffbase import FeatureDB, create_db, ingest

from tests._commit_fails import CommitFails

SPLIT_CDS = (
    "##gff-version 3\n"
    "chr1\ts\tgene\t100\t900\t.\t+\t.\tID=g1\n"
    "chr1\ts\tmRNA\t100\t900\t.\t+\t.\tID=t1;Parent=g1\n"
    "chr1\ts\tCDS\t100\t200\t.\t+\t0\tID=cds1;Parent=t1\n"
    "chr1\ts\tCDS\t800\t900\t.\t+\t2\tID=cds1;Parent=t1\n"
)


def _answers(db):
    """The multipart CDS, a query in its intron, and the whole gene."""
    return (
        [(s.start, s.end) for s in db["cds1"].segments],
        sorted(f.id for f in db.region(("chr1", 300, 700))),
        sorted(f.id for f in db.children("g1", level=None)),
    )


def _state(db):
    return db._closure_max_depth, db._n_multipart, dict(db._seqid_y_map)


@pytest.fixture
def split_db():
    db = create_db(SPLIT_CDS, ":memory:", from_string=True, mode="strict")
    assert _answers(db) == ([(100, 200), (800, 900)], ["g1", "t1"], ["cds1", "t1"])
    return db


def test_rolling_back_a_delete_brings_the_multipart_feature_back_whole(split_db):
    """Deleting the only multipart feature leaves nothing multipart. Were
    that remembered after the rollback, the CDS would read as one segment
    and a query in its intron would return it."""
    before = _answers(split_db)
    split_db.conn.execute("BEGIN TRANSACTION")
    split_db.delete("cds1")
    assert "cds1" not in split_db
    split_db.conn.execute("ROLLBACK")
    assert _answers(split_db) == before
    assert _state(split_db) == _state(FeatureDB(split_db.conn))


def test_a_rollback_issued_through_execute_is_seen_too(split_db):
    before = _answers(split_db)
    split_db.execute("BEGIN TRANSACTION")
    split_db.delete("cds1")
    assert split_db.execute("SELECT count(*) FROM features").fetchone()[0] == 2
    split_db.execute("ROLLBACK")
    assert split_db.execute("SELECT count(*) FROM features").fetchone()[0] == 3
    assert _answers(split_db) == before


def test_committing_a_delete_keeps_it(split_db):
    split_db.conn.execute("BEGIN TRANSACTION")
    split_db.delete("cds1")
    split_db.conn.execute("COMMIT")
    assert "cds1" not in split_db
    assert sorted(f.id for f in split_db.region(("chr1", 300, 700))) == ["g1", "t1"]
    assert _state(split_db) == _state(FeatureDB(split_db.conn))


def test_rolling_back_an_update_restores_the_routing_state(split_db):
    """An update that adds a sequence and a second multipart feature, rolled
    back: the handle forgets both."""
    before = _state(split_db)
    split_db.conn.execute("BEGIN TRANSACTION")
    split_db.update(
        "chr2\ts\tCDS\t10\t20\t.\t-\t0\tID=cds2\nchr2\ts\tCDS\t50\t60\t.\t-\t0\tID=cds2\n",
        from_string=True,
    )
    assert "cds2" in split_db
    split_db.conn.execute("ROLLBACK")
    assert "cds2" not in split_db
    assert _state(split_db) == before == _state(FeatureDB(split_db.conn))


@pytest.fixture
def chain_db(tmp_path):
    """g -> t1 -> t2 -> leaf, with the closure cut at depth 2, so the whole
    subtree of `g` is past what the cache holds."""
    src = tmp_path / "chain.gff3"
    src.write_text(
        "##gff-version 3\n"
        "chr1\trs\tgene\t1\t1000\t.\t+\t.\tID=g\n"
        "chr1\trs\tmRNA\t1\t1000\t.\t+\t.\tID=t1;Parent=g\n"
        "chr1\trs\tmRNA\t1\t1000\t.\t+\t.\tID=t2;Parent=t1\n"
        "chr1\trs\texon\t100\t200\t.\t+\t.\tID=leaf;Parent=t2\n"
    )
    out = tmp_path / "chain.duckdb"
    con, _stats = ingest.from_file(str(src), dbfn=str(out), force=True, max_depth=2)
    con.close()
    db = FeatureDB(str(out))
    yield db
    db.close()


def test_rolling_back_a_delete_does_not_cut_a_deep_query_short(chain_db):
    """Deleting `t1` leaves a closure one level deep. Were that remembered
    after the rollback, the dispatcher would trust the cache, which stops at
    depth 2, and `leaf` would be missing from the subtree of `g`."""
    everything = ["leaf", "t1", "t2"]
    assert sorted(f.id for f in chain_db.children("g", level=None)) == everything
    chain_db.conn.execute("BEGIN TRANSACTION")
    chain_db.delete("t1")
    chain_db.conn.execute("ROLLBACK")
    assert sorted(f.id for f in chain_db.children("g", level=None)) == everything


def test_answers_prefetched_inside_the_transaction_are_not_reused():
    """A loop's first relation call prefetches its neighbours' answers too.
    Made inside the transaction, they describe rows the rollback undid, so a
    loop that runs on past the rollback must not be answered from them."""
    db = create_db(
        "##gff-version 3\n"
        "chr1\ts\tgene\t100\t900\t.\t+\t.\tID=g1\n"
        "chr1\ts\tmRNA\t100\t900\t.\t+\t.\tID=t1;Parent=g1\n"
        "chr1\ts\tgene\t1100\t1900\t.\t+\t.\tID=g2\n"
        "chr1\ts\tmRNA\t1100\t1900\t.\t+\t.\tID=t2;Parent=g2\n",
        ":memory:",
        from_string=True,
    )
    db.conn.execute("BEGIN TRANSACTION")
    db.delete("t2")
    genes = db.features_of_type("gene")
    assert [c.id for c in db.children(next(genes), level=1)] == ["t1"]
    db.conn.execute("ROLLBACK")
    assert [c.id for c in db.children(next(genes), level=1)] == ["t2"]


def test_inside_the_transaction_streams_and_segments_read_committed_rows(split_db):
    """Streams, and the segments of a multipart feature, are read through
    cursors of gffbase's own, and a DuckDB cursor is a connection of its own.
    So inside a transaction opened on `db.conn` they see only committed rows,
    while lookups by id and relation calls see the transaction's writes.
    `connections.rst` says so; this pins it, and that a COMMIT brings the
    two views together."""
    split_db.conn.execute("BEGIN TRANSACTION")
    split_db.delete("cds1")
    split_db.update(
        "chr2\ts\tCDS\t10\t20\t.\t-\t0\tID=cds2\nchr2\ts\tCDS\t50\t60\t.\t-\t0\tID=cds2\n",
        from_string=True,
    )
    assert "cds1" not in split_db
    assert [c.id for c in split_db.children("t1")] == []
    assert [f.id for f in split_db.all_features()] == ["g1", "t1", "cds1"]
    # The new feature's segment rows are not committed yet.
    assert [(s.start, s.end) for s in split_db["cds2"].segments] == [(10, 60)]
    split_db.conn.execute("COMMIT")
    assert [f.id for f in split_db.all_features()] == ["g1", "t1", "cds2"]
    assert [(s.start, s.end) for s in split_db["cds2"].segments] == [(10, 20), (50, 60)]


def test_a_transaction_duckdb_has_aborted_can_still_be_rolled_back(split_db):
    """After a statement fails at run time DuckDB refuses everything but
    ROLLBACK, so the check for a finished transaction must not stand in its
    way. (A binder error aborts the transaction under DuckDB 2 but not 1.5,
    so the failure here is a cast.)"""
    before = _answers(split_db)
    split_db.execute("BEGIN TRANSACTION")
    split_db.delete("cds1")
    with pytest.raises(duckdb.Error):
        split_db.conn.execute("SELECT CAST('x' AS INTEGER)")
    with pytest.raises(duckdb.TransactionException):
        split_db.conn.execute("SELECT 1")
    split_db.execute("ROLLBACK")
    assert _answers(split_db) == before


@pytest.mark.parametrize(
    "write",
    [
        lambda db: db.delete("cds1"),
        lambda db: db.add_relation("cds1", "g1x", level=1),
        lambda db: db.update(
            "##gff-version 3\nchr1\ts\tpart\t800\t810\t.\t+\t.\tID=p1;Parent=cds1\n",
            from_string=True,
        ),
    ],
    ids=["delete", "add_relation", "update"],
)
def test_a_commit_that_fails_leaves_the_handle_as_it_was(split_db, write):
    """The write had already refreshed what the handle routes queries on, and
    only a failure before COMMIT put that back. After a delete whose commit
    failed, the restored multipart CDS read as one segment."""
    split_db.update("##gff-version 3\nchr1\ts\tregion\t1\t50\t.\t+\t.\tID=g1x\n", from_string=True)
    state, answers = _state(split_db), _answers(split_db)
    real = split_db.conn
    split_db.conn = CommitFails(real)
    with pytest.raises(duckdb.IOException, match="no space left"):
        write(split_db)
    split_db.conn = real

    assert _state(split_db) == state
    assert _answers(split_db) == answers
    split_db.delete("cds1")
    assert "cds1" not in split_db, "the handle still takes writes"
