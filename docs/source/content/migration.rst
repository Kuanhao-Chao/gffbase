.. _migration--migrating-from-gffutils-to-gffbase:

Migrating from ``gffutils`` to ``gffbase``
==========================================

gffbase keeps the API of `gffutils <https://github.com/daler/gffutils>`__ and stores annotations in DuckDB instead of
SQLite. Most scripts need a changed import and a rebuilt database:

.. code-block:: diff

   -import gffutils
   +import gffbase as gffutils

.. code-block:: python

   import gffbase

   path = gffbase.example_filename("hierarchy.gff3")   # one gene with two transcripts
   db = gffbase.create_db(path, "annotation.duckdb", force=True)
   print([exon.id for exon in db.children("g1", featuretype="exon")])

Read two sections before a production run: the next one, because loops over your own list of IDs get slower, and
:ref:`section 6 <migration--6-things-that-changed-small-list>`, which lists where results differ.

.. _migration--loops-over-your-own-list-of-ids:

Loops over your own list of IDs
-------------------------------

Loops over a gffbase iterator are fast. When you call ``children()``, ``parents()`` or ``db[id]`` on a feature that an open
iterator returned, gffbase fetches the answers for its neighbours in the same query. Such loops take 1.4 to 3.5 times
as long as in gffutils.

.. code-block:: python

   for gene in db.features_of_type("gene"):
       for transcript in db.children(gene, level=1):
           exons = list(db.children(transcript, featuretype="exon"))

A call on an ID from your own list has no iterator to work ahead from. Each one is a DuckDB query of its own: about
1.3 ms, where SQLite answers in 0.05 ms. Over 50,000 transcripts that is about a minute.

.. code-block:: python

   transcript_ids = ["t1", "t2"]                       # imagine 50,000

   for transcript_id in transcript_ids:                # one query per transcript
       for exon in db.children(transcript_id, featuretype="exon"):
           print(transcript_id, exon.start, exon.end)

Ask for all of them in one query instead. The answer is a ``pyarrow.Table``, and no ``Feature`` objects are built:

.. code-block:: python

   import pyarrow.compute as pc

   exons = db.children_batched(transcript_ids, featuretype="exon", format="arrow")   # or "df", "polars"
   starts = exons.column("start").to_numpy()
   ends = exons.column("end").to_numpy()

   # The "anchor" column holds the transcript ID that each row answers.
   exons_per_transcript = pc.value_counts(exons.column("anchor"))

.. _migration--1-drop-in-compatibility-the-easy-part:

1. What stays the same
----------------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - ``gffutils``
     - ``gffbase``
   * - ``gffutils.create_db(path, dbfn, ...)``
     - ``gffbase.create_db(path, dbfn, ...)``
   * - ``gffutils.FeatureDB(dbfn)``
     - ``gffbase.FeatureDB(dbfn)``
   * - ``gffutils.Feature(...)``
     - ``gffbase.Feature(...)``
   * - ``gffutils.DataIterator(...)``
     - ``gffbase.DataIterator(...)``
   * - ``gffutils.GFFWriter(...)``
     - ``gffbase.GFFWriter(...)``
   * - ``gffutils.merge_criteria.*``
     - ``gffbase.merge_criteria.*``
   * - ``gffutils.example_filename(name)``
     - ``gffbase.example_filename(name)``
   * - ``FeatureNotFoundError`` and the other exceptions
     - same names

gffbase provides **86 of 89 symbols (97%)** of gffutils 0.14's public API. The other three are a leftover loop variable, a
second copy of the version string and a self-test function. Every ``FeatureDB`` method accepts the arguments its gffutils
counterpart does, and the ones that return features return iterators of ``Feature`` objects.

CI runs gffbase against gffutils 0.14 on the same files. Each known difference is recorded in
`tests/parity/deviations.toml <https://github.com/Kuanhao-Chao/gffbase/blob/main/tests/parity/deviations.toml>`__, and a
difference missing from that file fails the build.

.. _migration--the-one-addition-worth-making-straight-away-close-the-handle:

Close the database
~~~~~~~~~~~~~~~~~~

DuckDB locks the database file for as long as a writable handle is open, which SQLite doesn't. A script that never
closes its database works until something else needs the file: another process can't open it, and Windows won't let you
delete or replace it. Use ``with``, or call ``close()``:

.. code-block:: python

   from gffbase import FeatureDB, create_db

   db.close()

   with create_db(path, "annotation.duckdb", force=True) as db:
       print(db.count_features_of_type("gene"))

Read-only handles share the file, so any number of processes can read it at once. In a PyTorch ``DataLoader`` or a
``multiprocessing.Pool``, open one in each worker:

.. code-block:: python

   with FeatureDB("annotation.duckdb", read_only=True) as db:
       print(db["g1"].featuretype)

:doc:`Connections & concurrency <connections>` covers threads and processes.

.. _migration--2-what-you-gain-immediately-no-code-changes:

2. What you gain without changing code
--------------------------------------

Ingest is faster than in gffutils across the five canonical human-genome annotation releases, by 1.92× to 3.62×, and the
database is 0.61× to 0.89× the size of the SQLite one. Both engines' answers are compared before a ratio is published.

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

.. BEGIN GENERATED: benchmark-provenance

| **Measured on** AMD EPYC 7702 64-Core Processor · 128 cores · 1007.22 GB RAM · Linux-5.14.0-503.15.1.el9_5.x86_64-x86_64-with-glibc2.34
| **Versions:** Python 3.11.16 · gffbase 0.3.0 · duckdb 1.5.5 · pyarrow 25.0.1 · gffutils 0.14
| **Commit:** ``b5aacca33cb0`` · **Run:** 2026-09-27T15:07:53Z
| *Generated from benchmarks/results/06_mega.linux-x86_64.json by tools/gen_benchmark_tables.py. Do not edit by hand.*

.. END GENERATED: benchmark-provenance

The GTF row was measured without transcript inference, the setting that favours gffbase least. Peak RSS covers ingest and
an exhaustive validation that no default runs. "Censored at" marks a gffutils run stopped at its time limit; it has no
time and no speedup. :doc:`Methodology <methodology>` describes the setup.

Per call, on MANE v1.5:

.. list-table::
   :header-rows: 1
   :widths: 46 18 18 18

   * - Workload
     - gffbase 0.3.0
     - gffbase 0.2.1
     - ``gffutils`` 0.14
   * - ``db.region(seqid, start, end)``, 10 kb window
     - ~1.5 ms
     - ~2 ms
     - ~3.5 ms
   * - ``for g in db.features_of_type("gene"): db.children(g, level=1)``
     - ~0.15 ms
     - ~5 ms
     - ~0.06 ms
   * - ``... for t in db.children(g, level=1): db.children(t, featuretype="exon")``
     - ~0.39 ms
     - ~10 ms
     - ~0.27 ms
   * - ``for e in db.features_of_type("exon"): db.parents(e, featuretype="gene")``
     - ~0.08 ms
     - ~5 ms
     - ~0.05 ms
   * - ``db.children(id, level=1)`` on an ID from your own list
     - ~1.3 ms
     - ~5 ms
     - ~0.05 ms
   * - ``db[id]`` on an ID from your own list
     - ~0.5 ms
     - ~0.6 ms
     - ~0.03 ms
   * - ``db.children_batched(ids, format="arrow")``
     - one query for all IDs
     - same
     - not available

The loops come from ``benchmarks/08_loops.py``, which checks the answers against gffutils, and the single calls from
``benchmarks/07_profile.py``. :doc:`Tuning <tuning>` explains what affects them.

.. _migration--3-deep-dive-the-olap-vs-oltp-tradeoff:

3. Why single lookups are slower and batches faster
---------------------------------------------------

DuckDB is built for queries over many rows: joins, aggregations and scans. It spends about 0.2 ms preparing any query,
however small. SQLite is built for looking up one row, which takes it microseconds. A loop of small lookups pays DuckDB's
fixed cost each time, and a batched call pays it once.

.. _migration--vectorized-methods-at-a-glance:

Batched methods
~~~~~~~~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Method
     - Replaces this loop
   * - ``db.children_batched(ids, level=..., featuretype=..., format="arrow")``
     - ``for x in ids: db.children(x, ...)``
   * - ``db.parents_batched(ids, ..., format="arrow")``
     - ``for x in ids: db.parents(x, ...)``
   * - ``db.region_batched(regions, ..., format="arrow")``
     - ``for r in regions: db.region(r, ...)``

``format`` is ``"arrow"`` (the default, a ``pyarrow.Table``), ``"df"`` (a ``pandas.DataFrame``) or ``"polars"`` (a
``polars.DataFrame``).

.. _migration--when-you-dont-need-to-migrate-the-pattern:

When a loop is fine
~~~~~~~~~~~~~~~~~~~

Keep the loop if it asks about fewer than 100 or so IDs, or if the time doesn't matter to you. Switch to a batched call
for work such as extracting ML features, or finding every CDS that overlaps the 50,000 rows of a BED file.

.. _migration--4-sql-compat-views-for-raw-execute-users:

4. Raw SQL
----------

SQL that you pass to ``db.execute()`` runs on DuckDB and on gffbase's own tables: ``features``, ``attributes``, ``edges`` and
``closure``. Two views have the columns that gffutils' tables have:

.. code-block:: python

   db = FeatureDB("annotation.duckdb")

   rows = db.execute("SELECT * FROM features_compat WHERE seqid = 'chr1' LIMIT 5").fetchall()
   pairs = db.execute("SELECT parent, child, level FROM relations_compat WHERE level = 1").fetchall()

The ``attributes`` column of ``features_compat`` holds column 9 as the file wrote it, where gffutils stores JSON. Code that
parses that JSON should query the ``attributes`` table, which has a row per value:

.. code-block:: python

   names = db.conn.execute(
       "SELECT value FROM attributes WHERE feature_id = ? AND key = ?", ["g1", "Name"]
   ).fetchall()

``db.conn`` is the DuckDB connection. Use it for a query with ``?`` parameters, since ``db.execute()`` takes only the SQL, as in
gffutils.

.. _migration--5-sqlite-export-the-safety-valve:

5. Exporting to SQLite
----------------------

For a tool that reads only gffutils' SQLite files, export one:

.. code-block:: python

   from gffbase import export_sqlite

   export_sqlite(db.conn, "legacy.db")

The file has gffutils' schema, with the UCSC ``bin`` column filled in and the hierarchy in ``relations(parent, child,
level)``. ``gffutils.FeatureDB("legacy.db")`` opens it.

.. _migration--6-things-that-changed-small-list:

6. What is different
--------------------

.. _migration--storage-and-memory:

Storage and memory
~~~~~~~~~~~~~~~~~~

- Databases are DuckDB files, ``.duckdb`` by convention. gffbase can't open a gffutils ``.db`` file, and says so without
  changing it. Build the database again from the annotation file.
- A database is 0.61× to 0.89× the size of the SQLite one, although it also stores the whole hierarchy and a spatial index.
- Ingest needs more memory. It peaks at 1.0 GiB (MANE) to 2.8 GiB (GENCODE GFF3), where gffutils needs 107 to 190 MB. The
  published tables show 2.9 to 61.9 GB because those runs also validate every stored attribute.
  ``pragmas={"memory_limit": ...}`` sets a fixed limit for DuckDB; see
  :doc:`Tuning <tuning>`.

.. _migration--behaviour-changes-that-can-change-your-results:

Results that differ from gffutils
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

- ``children()`` and ``parents()`` without a ``level`` reach every depth. gffutils stores two levels, so in a deeper hierarchy
  it returns fewer features.
- ``"some_id" in db`` is ``False`` for a missing ID. gffutils raises ``FeatureNotFoundError``.
- An unescaped comma always separates two attribute values, as GFF3 says. gffutils keeps a comma followed by a space inside
  the value, so ``description=kinase, subunit 1`` is one value there and two here.
- ``order_by="score"`` sorts scores as numbers, with missing ones last. gffutils sorts them as text.
- ``iter_by_parent_childs()`` honours ``level``, which gffutils accepts and ignores.
- ``create_splice_sites()`` works on files where gffutils raises ``KeyError``.
- ``update()`` extends an inferred gene or transcript to cover new children, removes the old parent link when
  ``merge_strategy="replace"`` replaces a feature, writes no ``.bak`` file, and raises ``TypeError`` for an unknown keyword.
- ``helpers.canonical_transcripts()`` picks the longest transcript for a gene without a CDS. gffutils picks the shortest.
- ``pragmas`` takes DuckDB settings, and SQLite ones have no effect. A subclass of ``_DBCreator`` that overrides a method per
  row has no effect either; use ``create_db(transform=...)``.

`tests/parity/deviations.toml <https://github.com/Kuanhao-Chao/gffbase/blob/main/tests/parity/deviations.toml>`__ has the
full list, with the test for each entry.

Duplicate IDs are handled the same way: ``create_db`` raises ``DuplicateIDError`` unless you pass a ``merge_strategy``. RefSeq
and MANE write one CDS as several lines that share an ID, so they need one. ``merge_strategy="create_unique"`` renames the
repeats as gffutils does.

.. _migration--strict-mode:

Strict mode
~~~~~~~~~~~

``mode="strict"``, which gffutils doesn't have, reads lines that share an ID as one discontinuous feature:

- The feature is a ``MultipartFeature``, a subclass of ``Feature``. ``isinstance(f, Feature)`` holds; ``type(f) is Feature`` does
  not.
- In raw SQL, its row in ``features`` spans all of its lines. The view ``segments_all`` has a row per line.
- Introns, splice sites and other derived features have the source ``gffbase_derived``. In the default mode it is
  ``gffutils_derived``, as in gffutils, and ``db.derived_source`` gives the right one.

.. _migration--if-you-used-gffbase-0-1:

If you used gffbase 0.1
~~~~~~~~~~~~~~~~~~~~~~~

Version 0.2.0 fixed several places where gffbase 0.1 differed from gffutils, so these results changed:

- ``merge_all()`` writes the merged features to the database and returns only those, and it honours ``exclude_components``.
- The thresholds in ``merge_criteria.overlap_*_threshold`` test whether a feature falls in a range. They used to compare
  distances, so a different set of features merges.
- ``create_introns()`` works per transcript. It used to pool the exons of every transcript of a gene.
- Splice sites are 2 bp long, know their strand, and are typed ``five_prime_cis_splice_site`` or
  ``three_prime_cis_splice_site``.
- ``bed12()`` writes no trailing comma, uses ``thin_featuretype``, and marks a feature without a CDS as thick from end to end.
- Reserved characters in attribute values are percent-encoded on output.
- A coordinate that the file gives as ``.`` is ``None``, where it used to be 0. ``region()`` skips such features.

.. _migration--command-line:

Command line
~~~~~~~~~~~~

``gffutils-cli`` becomes ``gffbase``, with the same argument names. Five of its commands work there; eleven work here. The
:doc:`command line page <cli>` compares them.

.. _migration--7-migration-checklist:

7. Migration checklist
----------------------

- ``pip install gffbase``
- Replace ``import gffutils`` with ``import gffbase as gffutils``, or use the new name.
- Build your databases again with ``create_db``.
- Close every database you open, or use ``with``.
- Replace loops over long lists of IDs with ``children_batched``, ``parents_batched`` or ``region_batched``.
- Point raw SQL at ``features_compat``, ``relations_compat`` and the ``attributes`` table.
- Compare your script's output with section 6 at hand.

If something breaks, please `open an issue <https://github.com/Kuanhao-Chao/gffbase/issues>`__ with a small example.
