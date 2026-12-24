.. _cookbook_ml_workflows--machine-learning-workflows-cookbook:

Machine learning workflows
==========================

Training data usually means the exons, introns or peaks of many thousands of features.
The batched methods fetch them in one query and return a table that NumPy, PyTorch,
Hugging Face ``datasets`` and polars can read. ``Feature`` objects are never built.

The recipes use a small file that ships with gffbase, one gene with two transcripts. On a
whole annotation only the list of IDs gets longer.

.. code-block:: python

   import gffbase

   source = gffbase.example_filename("hierarchy.gff3")
   db = gffbase.create_db(source, "annotation.duckdb", force=True)

   transcript_ids = [row[0] for row in db.execute(
       "SELECT id FROM features WHERE featuretype = 'mRNA' ORDER BY id"
   ).fetchall()]

.. _cookbook_ml_workflows--1-the-anti-pattern-dont-do-this-for-ml:

1. The slow way: a query per ID
-------------------------------

.. code-block:: python

   starts, ends = [], []
   for transcript_id in transcript_ids:
       for exon in db.children(transcript_id, featuretype="exon"):
           starts.append(exon.start)
           ends.append(exon.end)

This runs one query per transcript, about a millisecond each, and builds an object for
every exon.

.. _cookbook_ml_workflows--2-the-vectorized-pattern:

2. The fast way: one query for all of them
------------------------------------------

.. code-block:: python

   exons = db.children_batched(transcript_ids, featuretype="exon", format="arrow")
   exons = exons.sort_by([("anchor", "ascending"), ("start", "ascending")])
   print(exons.schema.names)
   for row in exons.select(["anchor", "descendant_id", "start", "end", "strand"]).to_pylist():
       print(row)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['anchor', 'descendant_id', 'seqid', 'source', 'featuretype', 'start', 'end', 'score', 'strand', 'frame', 'file_order', 'depth']
   {'anchor': 't1', 'descendant_id': 'e1', 'start': 100, 'end': 200, 'strand': '+'}
   {'anchor': 't1', 'descendant_id': 'e2', 'start': 500, 'end': 600, 'strand': '+'}
   {'anchor': 't2', 'descendant_id': 'e3', 'start': 100, 'end': 300, 'strand': '+'}

``anchor`` is the ID you passed in and ``descendant_id`` the exon's. The rows come in no
particular order, which is why the example sorts them. A column becomes a
NumPy array with ``exons.column("start").to_numpy()``. The :doc:`performance` page compares
the two ways on whole annotations.

.. _cookbook_ml_workflows--5-spatial-bulk-feature-extraction-for-ml:

3. Everything that overlaps a list of regions
---------------------------------------------

``region_batched`` does the same for coordinates, such as the peaks of a BED file. BED
starts count from 0 and gffbase's from 1, so add one:

.. code-block:: python

   import pyarrow.compute as pc

   bed = [("chr1", 99, 150), ("chr1", 549, 700), ("chr1", 5000, 5100)]
   peaks = [(chrom, start + 1, end) for chrom, start, end in bed]

   cds = db.region_batched(peaks, featuretype="CDS", format="arrow")
   print(cds.select(["query_idx", "id"]).to_pylist())
   print(pc.value_counts(cds.column("query_idx")).to_pylist())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [{'query_idx': 0, 'id': 'c1'}, {'query_idx': 1, 'id': 'c2'}]
   [{'values': 0, 'counts': 1}, {'values': 1, 'counts': 1}]

``query_idx`` is the position of the peak in your list. A peak with no match has no row.

.. _cookbook_ml_workflows--add-the-sequences:

4. Add the sequences
--------------------

With ``pip install "gffbase[fasta]"`` you can read each exon from an indexed FASTA file. The
genome here is made up:

.. code-block:: python

   from pathlib import Path
   import pyarrow as pa
   import pyfaidx

   Path("genome.fa").write_text(">chr1\n" + "ACGTTGCA" * 200 + "\n")
   genome = pyfaidx.Fasta("genome.fa")

   def sequence(seqid, start, end, strand):
       piece = genome[seqid][start - 1 : end]
       return str(piece.reverse.complement if strand == "-" else piece)

   columns = [exons.column(name).to_pylist() for name in ("seqid", "start", "end", "strand")]
   exons = exons.append_column("sequence", pa.array([sequence(*row) for row in zip(*columns)]))
   print(len(exons.column("sequence")[0].as_py()))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   101

.. _cookbook_ml_workflows--3-hand-off-to-hugging-face-datasets:

5. Hugging Face ``datasets``
----------------------------

.. code-block:: python

   from datasets import Dataset

   dataset = Dataset(exons)
   print(dataset.num_rows, dataset[0]["anchor"], dataset[0]["start"])
   dataset.save_to_disk("exons")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   3 t1 100

.. _cookbook_ml_workflows--4-hand-off-to-pytorch-dataloader:

6. PyTorch
----------

.. _cookbook_ml_workflows--4a-direct-from-arrow-numpy-tensor:

From a table
~~~~~~~~~~~~

If the features fit in memory, turn the columns into tensors:

.. code-block:: python

   import torch
   from torch.utils.data import DataLoader, TensorDataset

   intervals = TensorDataset(
       torch.tensor(exons.column("start").to_numpy()),
       torch.tensor(exons.column("end").to_numpy()),
   )
   for start, end in DataLoader(intervals, batch_size=2):
       print((end - start + 1).tolist())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [101, 101]
   [201]

.. _cookbook_ml_workflows--7-tips-for-production-ml-pipelines:

From the database, in several workers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A DuckDB connection doesn't survive a fork, so open the database inside each worker, and
open it read-only so that they can share the file. Close the handle that built it first:

.. code-block:: python

   db.close()

   import gffbase
   import torch
   from torch.utils.data import DataLoader, IterableDataset, get_worker_info

   class Exons(IterableDataset):
       def __init__(self, path, transcript_ids):
           self.path, self.transcript_ids = path, transcript_ids

       def __iter__(self):
           worker = get_worker_info()
           step, offset = (worker.num_workers, worker.id) if worker else (1, 0)
           with gffbase.FeatureDB(self.path, read_only=True) as db:
               ids = self.transcript_ids[offset::step]
               table = db.children_batched(ids, featuretype="exon")
               yield from zip(table.column("start").to_pylist(), table.column("end").to_pylist())

   loader = DataLoader(Exons("annotation.duckdb", transcript_ids), batch_size=2)
   print(sum(len(start) for start, end in loader), "exons")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   3 exons

Pass ``num_workers=4`` to ``DataLoader`` to use four processes; each then reads its share
of the transcripts. In a script, keep the ``DataLoader`` under ``if __name__ ==
"__main__":``, as PyTorch requires on macOS and Windows.

.. _cookbook_ml_workflows--4b-polars-dataframe-for-ad-hoc-feature-engineering:

7. Polars and pandas
--------------------

Every batched method takes ``format="polars"`` and ``format="df"`` (pandas):

.. code-block:: python

   with gffbase.FeatureDB("annotation.duckdb", read_only=True) as db:
       frame = db.children_batched(transcript_ids, featuretype="exon", format="polars")
   frame = frame.sort("anchor", "start")
   lengths = frame["end"] - frame["start"] + 1
   print(lengths.to_list())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [101, 101, 201]
