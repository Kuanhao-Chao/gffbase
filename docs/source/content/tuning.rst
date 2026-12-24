.. _tuning:

Memory and performance tuning
=============================

The defaults come from measurements, and most users need not change them.
This page gives each default, the reason for it, and how to override it. The
examples run in order in one Python session, on a GENCODE excerpt that ships
with GFFBase:

.. code-block:: python

   import gffbase

   path = gffbase.example_filename("gencode-v19.gtf")

Threads
-------

DuckDB's own default is one thread per core. GFFBase uses at most 8, for
ingest and for any handle it opens on a file, because more threads bought no
time and cost memory. Measured with 0.3.0, MANE ingest took 15.8 to 16.1 s at
8, 32 and 128 threads alike, while peak RSS rose from 1.0 GiB to 1.2 and
1.6 GiB, and each single-call query (``children``, ``parents``, ``db[id]``,
``region``) ran 10 to 24% faster at 8 threads than at 128.

To change it for every connection GFFBase opens, set ``GFFBASE_THREADS``:

.. docs-test: skip reason="my_script.py stands for the reader's script"

.. code-block:: bash

   GFFBASE_THREADS=4 python my_script.py

``create_db(..., pragmas={"threads": n})`` sets it for one ingest, and
``db.set_pragmas({"threads": n})`` for an open handle. A connection you open
yourself and pass in keeps its own setting.

Memory during ingest
--------------------

Ingest into a file runs under a DuckDB memory limit of 512 MB. A step that
needs more, such as building the primary key over tens of millions of IDs, is
retried with the limit doubled, up to DuckDB's own default limit. Between
steps, GFFBase writes what has accumulated to the file, with DuckDB's own
limit, so that no step starts short of memory. The steps that only read
(strict mode's validation and the closing statistics), the final write when
the file is closed, and the handle you get back all run with DuckDB's own
limit.

Ingest time and peak resident memory with 0.3.0, at the defaults (8 threads,
compat mode with ``merge_strategy="create_unique"``, ingest only, median of
repeated runs on the machine described in :doc:`methodology`):

.. list-table::
   :header-rows: 1

   * - Corpus
     - Features
     - Ingest
     - Peak RSS
   * - MANE v1.5
     - 0.5 M
     - 14.9 s
     - 1.0 GiB
   * - CHESS 3.1.3
     - 2.8 M
     - 36.2 s
     - 1.6 GiB
   * - RefSeq GRCh38.p14
     - 4.9 M
     - 119 s
     - 2.0 GiB
   * - GENCODE v49 GTF
     - 6.1 M
     - 209 s
     - 2.6 GiB
   * - GENCODE v49 GFF3
     - 6.1 M
     - 192 s
     - 2.8 GiB

To hold DuckDB to a fixed limit instead, set ``memory_limit`` yourself;
GFFBase then leaves the limit alone:

.. code-block:: python

   limited = gffbase.create_db(path, "limited.duckdb", force=True,
                               pragmas={"memory_limit": "4GB"})
   limited.close()

Too low a fixed limit can fail an index build: the primary key over FlyBase's
31.8 M IDs needs about 2 GB. An in-memory database (``":memory:"``) runs
without the 512 MB limit, because a limit below its size would only push its
own tables out to temporary files.

Where ingest time goes
----------------------

``gffbase.ingest.from_file`` returns the connection and an ``IngestStats``,
whose ``stages`` maps each stage to its wall seconds, in the order the stages
ran: ``setup``, ``parse``, ``append``, then the passes over the loaded rows
(``primary_key``, ``gtf_inference`` or ``edges``, ``closure``, ``indexes``,
``rtree`` and the rest; strict mode adds ``multipart`` and ``validate``):

.. code-block:: python

   from gffbase import ingest

   con, stats = ingest.from_file(path, "traced.duckdb", force=True)
   print(list(stats.stages)[:4])   # ['setup', 'parse', 'append', 'primary_key']
   print(stats.stages["parse"] > 0)   # True
   con.close()

``GFFBASE_INGEST_TRACE=1`` prints each stage to stderr as it ends, with the
process's peak RSS so far, from Python or from the command line. On GENCODE
v49's GFF3 (see :doc:`datasets`), with 0.3.0, the trace began:

.. code-block:: text

   $ GFFBASE_INGEST_TRACE=1 gffbase create gencode.v49.chr_patch_hapl_scaff.basic.annotation.gff3.gz --output gencode.duckdb --merge create_unique
   gffbase ingest: setup 0.128 s (peak RSS 0.13 GiB)
   gffbase ingest: parse 57.8 s (peak RSS 1.78 GiB)
   gffbase ingest: append 94.2 s (peak RSS 1.78 GiB)
   ...

``benchmarks/07_profile.py``, in a checkout of the repository, sweeps threads
and batch sizes and captures the query plans.

Loops, and when to batch
------------------------

A ``children()``, ``parents()`` or ``db[id]`` call on a feature that an open
iterator handed you is prefetched: it is answered, with its neighbours', by
one query, and the loop takes 1.4 to 3.5x as long as in ``gffutils`` (measured with 0.3.0).

.. code-block:: python

   db = gffbase.create_db(path, "loops.duckdb", force=True)

   # Prefetched: the genes come from a GFFBase iterator.
   for gene in db.features_of_type("gene"):
       for transcript in db.children(gene, level=1):
           exons = list(db.children(transcript, featuretype="exon"))

A call on an ID from your own list is a DuckDB query of its own: about 1.3 ms
for ``children()`` and 0.5 ms for ``db[id]``, where SQLite takes a few
hundredths of a millisecond. For thousands of IDs, ask once:

.. code-block:: python

   my_transcript_ids = [t.id for t in db.features_of_type("transcript")]
   exons = db.children_batched(my_transcript_ids, featuretype="exon", format="arrow")
   print(exons.num_rows)   # 16

Prefetch applies to the default ordering, with a level and an optional
featuretype; ``order_by``, ``reverse`` and ``limit`` take the per-call path.
Either way the answers are the same. A write through the handle (``update``,
``delete``, ``add_relation``) shows in the loop's next answer. SQL you run
directly on ``db.conn`` inside a loop does not show in that loop's prefetched
answers, only in calls made after the loop ends. ``benchmarks/08_loops.py``
times the loops against ``gffutils``.

Disk
----

A GFFBase database is about half the size it was in 0.2 (GENCODE v49 GFF3:
3.7 GB) and smaller than ``gffutils``' SQLite file for the same input. The
index on ``attributes(feature_id)`` is built by the first write that needs
it, so a database that is never changed never stores it.
