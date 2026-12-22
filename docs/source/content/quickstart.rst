.. _quickstart--quickstart:

Quickstart
==========

This page builds a database from one small GFF3 file, then does what most code
does with one: fetch a feature by ID, walk the hierarchy, query by position,
and fetch many features in one call. If you are coming from ``gffutils``, read
the :doc:`Migration guide <migration>` instead; most of your code already
works.

The examples run in order, in one Python session, starting from a file the
first block writes, so there is nothing to download.

.. code-block:: python

   from pathlib import Path

   Path("demo.gff3").write_text(
       "##gff-version 3\n"
       "chr1\tdemo\tgene\t1000\t9000\t.\t+\t.\tID=gene1;Name=BRCA-like\n"
       "chr1\tdemo\tmRNA\t1000\t9000\t.\t+\t.\tID=tx1;Parent=gene1\n"
       "chr1\tdemo\texon\t1000\t1200\t.\t+\t.\tID=ex1;Parent=tx1\n"
       "chr1\tdemo\texon\t3000\t3902\t.\t+\t.\tID=ex2;Parent=tx1\n"
       "chr1\tdemo\tCDS\t1050\t1200\t.\t+\t0\tID=cds1;Parent=tx1\n"
       "chr1\tdemo\tCDS\t3000\t3500\t.\t+\t2\tID=cds2;Parent=tx1\n"
   )

----

.. _quickstart--1-build-a-database:

1. Build a database
-------------------

.. code-block:: python

   from gffbase import create_db

   with create_db("demo.gff3", "demo.duckdb", force=True) as db:
       print(db.count_features_of_type())          # 6
       print(sorted(db.featuretypes()))            # ['CDS', 'exon', 'gene', 'mRNA']

``create_db`` tells GFF3 from GTF by itself and reads gzipped input directly,
so a ``.gtf.gz`` never needs decompressing first.

.. important::

   Use ``with``, as above, or call ``close()`` when you are done. A writable
   handle holds an exclusive lock on the database file for as long as it is
   open: no other process can open the file, even read-only, and on Windows
   the file cannot be deleted or replaced. See
   :doc:`Connections & concurrency <connections>`.

Ingest is a one-time cost. Everything below reopens the finished database:

.. code-block:: python

   from gffbase import FeatureDB

   db = FeatureDB("demo.duckdb")

----

.. _quickstart--2-fetch-a-feature-by-id:

2. Fetch a feature by ID
------------------------

.. code-block:: python

   gene = db["gene1"]

   print(gene.featuretype, gene.seqid, gene.start, gene.end, gene.strand)
   # gene chr1 1000 9000 +

   print(gene.attributes["Name"])   # ['BRCA-like'], a list even for one value
   print(str(gene))                 # the original line, byte for byte

Attribute values are always lists, as in ``gffutils``, because column 9 allows
several (``Parent=a,b``).

----

.. _quickstart--3-walk-the-hierarchy:

3. Walk the hierarchy
---------------------

.. code-block:: python

   for tx in db.children("gene1", featuretype="mRNA"):
       exons = list(db.children(tx.id, featuretype="exon"))
       print(tx.id, len(exons), "exons")             # tx1 2 exons

   # Everything below the gene, at any depth:
   print([f.id for f in db.children("gene1", level=None)])
   # ['tx1', 'ex1', 'ex2', 'cds1', 'cds2']

   # And back up:
   print([f.id for f in db.parents("ex1", level=None)])
   # ['gene1', 'tx1']

``level=1`` means direct children only, and ``level=None``, the default, means
the whole subtree. GFFBase stores every ancestor and descendant pair in a
closure table at ingest, so ``level=None`` is one lookup in that table rather
than a walk down the tree.

----

.. _quickstart--4-query-by-position:

4. Query by position
--------------------

.. code-block:: python

   for f in db.region("chr1:1000-1500"):
       print(f.featuretype, f.start, f.end)

   # The same, from values rather than a string:
   for f in db.region(seqid="chr1", start=1000, end=1500, featuretype="exon"):
       print(f.id)                                   # ex1

``region()`` uses the R-tree when one was built, and otherwise scans the
features table. Both return the same features.

----

.. _quickstart--5-the-one-that-matters-at-scale:

5. Many features in one call
----------------------------

Everything above returns ``Feature`` objects, one per row, which suits
exploring and does not suit feeding a model. To get every exon of fifty
thousand transcripts, ask for all of them in one call:

.. code-block:: python

   transcript_ids = [f.id for f in db.features_of_type("mRNA")]

   exons = db.children_batched(transcript_ids, featuretype="exon", format="arrow")

   print(exons.schema.names)
   # ['anchor', 'descendant_id', 'seqid', ..., 'start', 'end', ...]

That is one SQL query returning one Arrow table, and no ``Feature`` object is
built along the way. The ``anchor`` column holds the input ID of each row, so
you can regroup the rows without another query:

.. code-block:: python

   import torch

   starts = torch.from_numpy(exons.column("start").to_numpy())
   ends = torch.from_numpy(exons.column("end").to_numpy())

``format="df"`` and ``format="polars"`` return pandas and polars instead.
``parents_batched()`` and ``region_batched()`` work the same way.

.. warning::

   Batch a loop over IDs you already hold. ``for i in ids: db.children(i)``
   is slower in GFFBase than in ``gffutils``, because each call is a DuckDB
   statement of its own, and DuckDB spends longer preparing a statement than
   SQLite does. A loop over one of GFFBase's own iterators, such as
   ``for g in db.features_of_type("gene"): db.children(g)``, is answered
   from a prefetch instead. The
   :ref:`loop timings <performance--loops-against-gffutils>` compare both
   with ``gffutils``.

----

.. _quickstart--where-to-go-next:

Where to go next
----------------

- :doc:`Compatibility & strict modes <modes>`: what GFFBase does with real
  files that break the spec, and how to choose a mode.
- :doc:`Usage gallery <usage_gallery>`: a snippet for every public method.
- :doc:`Cookbooks <cookbooks>`: GENCODE, RefSeq, MANE, and end-to-end ML
  pipelines.
- :doc:`Command line <cli>`: the same operations without writing Python.
