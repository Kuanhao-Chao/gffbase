.. _performance--performance:

Performance
===========

GFFBase and `gffutils <https://github.com/daler/gffutils>`__ on five human annotations: how long the
database takes to build, how large it is, and how fast queries run.

.. important::

   GFFBase builds the database 1.92× to 3.62× faster, and the file is 0.61× to 0.89× the size of
   gffutils'. A loop that looks up one feature at a time is slower than in gffutils; see
   :ref:`performance--loops-against-gffutils`. These numbers are for GFFBase 0.3.0.

.. BEGIN GENERATED: benchmark-provenance

| **Measured on** AMD EPYC 7702 64-Core Processor · 128 cores · 1007.22 GB RAM · Linux-5.14.0-503.15.1.el9_5.x86_64-x86_64-with-glibc2.34
| **Versions:** Python 3.11.16 · gffbase 0.3.0 · duckdb 1.5.5 · pyarrow 25.0.1 · gffutils 0.14
| **Commit:** ``b5aacca33cb0`` · **Run:** 2026-09-27T15:07:53Z
| *Generated from benchmarks/results/06_mega.linux-x86_64.json by tools/gen_benchmark_tables.py. Do not edit by hand.*

.. END GENERATED: benchmark-provenance

:doc:`methodology` explains each number and how to repeat the run.

.. _performance--the-five-corpus-run:

Five annotations
----------------

.. BEGIN GENERATED: corpus-table

.. list-table::
   :header-rows: 1
   :widths: 12 11 11 11 11 11 11 11 11

   * - Corpus
     - Format
     - Lines
     - gffbase ingest
     - legacy ingest
     - speedup
     - peak RSS (ingest + full validation)
     - spatial qps
     - batched (5 k anchors)
   * - **GENCODE v49** (basic)
     - GTF
     - 6,068,892
     - **3 min 36 s**
     - 6 min 54 s
     - **1.92×**
     - 53.47 GB
     - **728** ±1% (n=5)
     - 614 ms / 1.93 M desc
   * - **GENCODE v49** (basic)
     - GFF3
     - 6,066,054
     - **3 min 13 s**
     - 9 min 45 s
     - **3.03×**
     - 61.93 GB
     - **770** ±1% (n=5)
     - 666 ms / 1.93 M desc
   * - **RefSeq GRCh38.p14**
     - GFF3
     - 4,932,571
     - **2 min 5 s**
     - 6 min 31 s
     - **3.13×**
     - 26.69 GB
     - **588** ±1% (n=5)
     - 443 ms / 999 k desc
   * - **CHESS 3.1.3**
     - GFF3
     - 2,761,061
     - **37.0 s**
     - 2 min 14 s
     - **3.62×**
     - 2.93 GB
     - **678** ±3% (n=5)
     - 155 ms / 161 k desc
   * - **MANE v1.5** (Ensembl)
     - GFF3
     - 524,834
     - **15.6 s**
     - 45.1 s
     - **2.89×**
     - 4.00 GB
     - **890** ±0% (n=5)
     - 136 ms / 156 k desc

.. END GENERATED: corpus-table

Every row has a speedup because both databases hold the same annotation, which the run
:ref:`checks <methodology--equal-work-or-no-ratio>`. "Spatial qps" is region queries per second, and "M
desc" the millions of descendants that one batched call returned. Neither column has a ``gffutils``
figure: it has no batched calls, and the run does not time its ``region()``.

Each ingest was timed once. Repeating it with the same wheel gave times within 0.3% to 2.3% of each
other, and the published ones are 0.7% to 4.9% above the medians of those, so the speedups are, if
anything, a little low.

Ingest does not need the tens of GB in the "peak RSS" column. The benchmark also validates every
attribute of the finished database in the same process, and that is what takes the memory. Ingest alone
peaks at 1.0 GiB (MANE) to 2.8 GiB (GENCODE GFF3), and ``validate_db()`` checks the attributes of 200
features unless you ask for more.

.. _performance--040-against-03:

0.4.0 against 0.3
-----------------

The table above has not been measured again for 0.4.0. This smaller comparison ran the three versions in turn
on MANE v1.5, on an Apple M1 Pro with one DuckDB thread. Each figure is the median of three runs. All
versions stored the same rows and gave the same answers.

.. list-table::
   :header-rows: 1
   :widths: 34 13 13 13 13 14

   * - Workload
     - 0.3.0, DuckDB 1.5.5
     - 0.3.1, DuckDB 1.5.5
     - 0.4.0, DuckDB 1.5.5
     - 0.3.1, DuckDB 2.0.1
     - 0.4.0, DuckDB 2.0.1
   * - Ingest
     - 12.8 s
     - 12.8 s
     - 12.9 s
     - 8.9 s
     - 9.1 s
   * - Peak memory during ingest
     - 833 MiB
     - 915 MiB
     - 981 MiB
     - 922 MiB
     - 949 MiB
   * - 5,000 ``region()`` queries
     - 1.97 s
     - 1.99 s
     - 1.97 s
     - 2.56 s
     - 2.64 s
   * - ``children_batched()`` on 5,000 genes
     - 111 ms
     - 111 ms
     - 75 ms
     - 109 ms
     - 71 ms

Peak memory varies between runs, from 818 to 983 MiB for 0.3.0 and from 872 to 1,104 MiB for 0.4.0, so
those medians are rough.

Two changes in 0.4.0 show only on larger work. Strict-mode ingest of GENCODE's GFF3 takes 142 s instead of
368 s under DuckDB 1.5.5, and batches of 20,000 IDs on GENCODE take 20 to 77% less time. The
:doc:`changelog <changelog>` has the figures.

.. _performance--controlled-gtf-inference-and-synthesis:

GTF without inference
---------------------

GENCODE's GTF has a line for every gene and transcript. By default ``gffutils`` works them out from the
exons anyway, which takes it far longer. The GTF row was measured with that turned off in both
libraries (``disable_infer_genes=True, disable_infer_transcripts=True``), which is how you should read a
GTF that has these lines. It is the setting that suits ``gffutils`` best, and it gives the smallest
speedup, 1.92×: with nothing to infer, ``gffutils`` stores 232,400 attribute values a second, its
fastest on any of the five. GFFBase stores 446,700.

.. _performance--bulk-extraction-for-ml:

Many features at once
---------------------

``children_batched()`` returns the exons of thousands of transcripts from one query, as an Arrow table.
It creates no Python object per feature, which is where the time goes in a loop. The "batched" column
above is one call for 5,000 genes. :doc:`cookbook_ml_workflows` goes from such a table to tensors.

Long lists of IDs are joined as a table: from 500 IDs under DuckDB 2 and 5,000 under DuckDB 1.x.
Shorter lists go into the query itself, which is as fast or faster at that size. On GENCODE, a
``parents_batched()`` call for 20,000 IDs takes 56 ms under DuckDB 2.0.1 and 67 ms under 1.5.5. With the
IDs in the query it took 239 ms and 156 ms.

.. _performance--the-trade-offs:

What it costs
-------------

.. BEGIN GENERATED: tradeoffs-table

.. list-table::
   :header-rows: 1
   :widths: 25 25 25 25

   * - 
     - gffbase
     - legacy ``gffutils``
     - ratio
   * - **Peak RSS** (gffbase: ingest + full validation)
     - 2.93 GB – 61.93 GB
     - 106.76 MB – 190.00 MB
     - not comparable
   * - **On-disk database**
     - 329.51 MB – 3.69 GB
     - 472.90 MB – 6.05 GB
     - 0.61–0.89×

| *Measured across 5 corpora; the disk ratio is gffbase ÷ legacy. The two RSS figures are not a ratio: gffbase's is the peak of a process that ingests and then validates exhaustively, the comparator's of one that only ingests. Ingest alone peaks far lower, and validate_db defaults to sample=200.*

.. END GENERATED: tradeoffs-table

.. list-table::
   :header-rows: 1
   :widths: 34 33 33

   * -
     - gffbase
     - ``gffutils``
   * - Ingest
     - Faster. Memory is limited by a DuckDB budget.
     - Slower, in a few hundred MB of memory
   * - Loop over a gffbase iterator (``children``, ``parents``, ``db[id]``)
     - 0.08 to 0.45 ms a call, fetched ahead
     - 0.05 to 0.27 ms
   * - One call for an ID of your own
     - Slower: 0.5 to 1.8 ms, one DuckDB statement
     - 0.03 to 0.14 ms
   * - Many IDs in one call
     - One query
     - Not available
   * - Region query
     - R-tree, or a scan that skips most of the table
     - Indexes on genomic bins and on position

GFFBase stores every ancestor and descendant, so a query over several levels is one lookup, and one row
for each attribute value, so a search by attribute parses no text.

.. _performance--loops-against-gffutils:

Loops against ``gffutils``
~~~~~~~~~~~~~~~~~~~~~~~~~~

Milliseconds per call for loops that people write, over the first 5,000 genes (25,000 exons) of each
file. ``benchmarks/08_loops.py`` measures them, and compares the answers of the two libraries as well.
These are from the installed 0.3.0 wheel with 8 threads. GFFBase fetches further ahead the longer a loop
runs, so a longer loop costs less per call.

.. list-table::
   :header-rows: 1
   :widths: 40 15 15 15 15

   * - Workload
     - MANE, gffbase
     - MANE, ``gffutils``
     - GENCODE GTF, gffbase
     - GENCODE GTF, ``gffutils``
   * - ``for g in features_of_type("gene"): children(g, level=1)``
     - 0.15
     - 0.06
     - 0.45
     - 0.13
   * - ``... for t in children(g, level=1): children(t, featuretype="exon")``
     - 0.39
     - 0.27
     - 0.38
     - 0.26
   * - ``for e in features_of_type("exon"): parents(e, featuretype="gene")``
     - 0.08
     - 0.05
     - 0.12
     - 0.05
   * - ``children(id, level=1)``, random IDs
     - 1.3
     - 0.05
     - 1.8
     - 0.14
   * - ``db[id]``, random IDs
     - 0.5
     - 0.03
     - 0.5
     - 0.04

In the first three, the features come from a gffbase iterator, and it answers most calls from what it
fetched ahead. In the last two every call is a DuckDB statement, which costs more to start than an SQLite
lookup. If you have a list of IDs, pass the whole list to a batched method. The
:doc:`migration guide <migration>` shows how to change such a loop.

.. _performance--duckdb-2-per-statement-cost:

One statement under DuckDB 2
----------------------------

DuckDB 2 takes longer to prepare a statement than DuckDB 1.5. On MANE with one thread, finding a feature by
ID takes 361 µs where it took 256, and ``db[id]`` 304 µs where it took 210. DuckDB's profiler puts the
difference in planning (92 µs against 48) and in the optimizer (106 against 53), and reading the result
into Python adds 23 µs. DuckDB alone shows the same: ``SELECT 1`` takes 55 µs against 35.

So a loop with one statement per call is slower under DuckDB 2. Work done in few statements is faster:
ingest of GENCODE in strict mode takes 81 s under DuckDB 2.0.1 and 142 s under 1.5.5.
