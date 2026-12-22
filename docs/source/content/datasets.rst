.. _datasets--datasets:

Datasets
========

The annotation corpora gffbase is tested and benchmarked against, where to get
them, and what each one is useful for. None is bundled: they are large, they
belong to their publishers, and they update on their own schedules.

Everything here is fetched by one script:

.. docs-test: skip reason="downloads 257 MB of corpora"

.. code-block:: bash

   python benchmarks/download_corpora.py            # all five, ~257 MB
   python benchmarks/download_corpora.py --only mane --only chess   # just two

Downloads land in ``benchmarks/data/``, write through a ``.part`` file, and are
accepted only after expected size, SHA-256, and gzip integrity checks. An
existing file is verified rather than silently skipped.

----

.. _datasets--at-a-glance:

At a glance
-----------

.. list-table::
   :header-rows: 1
   :widths: 20 20 20 20 20

   * - Corpus
     - Format
     - Feature lines
     - Download
     - Fetch with
   * - **GENCODE v49** basic
     - GTF
     - 6,068,892
     - 67 MB
     - ``--only gencode-gtf``
   * - **GENCODE v49** basic
     - GFF3
     - 6,066,054
     - 85 MB
     - ``--only gencode-gff3``
   * - **RefSeq GRCh38.p14**
     - GFF3
     - 4,932,571
     - 75 MB
     - ``--only refseq``
   * - **CHESS 3.1.3**
     - GFF3
     - 2,761,061
     - 20 MB
     - ``--only chess``
   * - **MANE v1.5** (Ensembl IDs)
     - GFF3
     - 524,834
     - 10 MB
     - ``--only mane``

GENCODE ships the **same biological release in both GTF and GFF3**, which is
why both are here. They are related biological releases, but their row models
and default inference behavior still differ, so they are not by themselves a
controlled measurement of format cost — the published GTF row is measured with
inference disabled on both sides, and the GFF3 row with each engine's defaults.
Numbers: :doc:`Performance <performance>`. Method:
:doc:`Methodology <methodology>`.

----

.. _datasets--what-each-one-is-for:

What each one is for
--------------------

**GENCODE v49** — the reference human annotation and flagship ingest benchmark.
This GTF contains 86,369 ``gene`` rows and 293,203 ``transcript`` rows; it is not a
leaf-only file. The benchmark measures it once with default compatibility
inference and once with inference disabled. A third, reproducibly transformed
copy removes those parent rows to measure actual synthesis in isolation.

**RefSeq GRCh38.p14** — NCBI's annotation, with ``Dbxref``, ``Note`` and ``gbkey``
attributes and ``NC_000001.11``-style sequence names. The stress test for
attribute handling.

**CHESS 3.1.3** — dense relations and custom attributes, across 316 sequences
including alt contigs and scaffolds.

**MANE v1.5** — one representative transcript per gene, with Ensembl IDs.
Small and tidy: the corpus to reach for when you want a real annotation that
ingests in twenty seconds.

.. important::

   **Three of the five need a duplicate-ID policy**

   **RefSeq, MANE and GENCODE's GFF3 edition** all use the split-CDS
   convention: one CDS spread over several lines that share an ``ID``.
   ``create_db`` raises ``DuplicateIDError`` on them, as ``gffutils`` does, until you
   say how to read them: ``merge_strategy="create_unique"`` renames the repeated
   rows, and ``mode="strict"`` joins them into one discontinuous feature. See
   :doc:`Compatibility & strict modes <modes>`.

----

.. _datasets--extended-corpora:

Extended corpora
----------------

Nine more files, for robustness rather than the headline numbers: each is a
convention the five human annotations above do not exercise. They are pinned
by URL, size and SHA-256 in ``benchmarks/corpora.py`` (``EXTENDED_CORPORA``),
fetched into ``benchmarks/data/extended/`` by
``python benchmarks/download_corpora.py --extended`` (about 1.9 GB), and
ingested and fully validated by ``tests/test_corpus_extended.py``
(``pytest -m corpus``).

.. list-table::
   :header-rows: 1
   :widths: 30 12 14 44

   * - Corpus
     - Format
     - Download
     - What it exercises
   * - **Ensembl 116** mouse
     - GFF3, GTF
     - 78, 103 MB
     - ``gene:``/``transcript:`` id prefixes; a non-human genome of the
       same shape
   * - **NCBI RefSeq** *E. coli* K-12
     - GFF3
     - 0.4 MB
     - a prokaryote: a circular replicon, genes without transcripts
   * - **FlyBase** r6.69
     - GFF3
     - 786 MB
     - shipped as a gzipped *tar*; 31.8 M rows, most of them alignments
   * - **WormBase** WS298
     - GFF3, GTF
     - 742, 8 MB
     - 53 M rows of mixed evidence; the canonical gene set as GTF
   * - **UCSC** hg38 ``knownGene``, ``ncbiRefSeq``
     - GTF
     - 37, 40 MB
     - no gene rows; one transcript id on several contigs
   * - **T2T CHM13** RefSeq Liftoff v5.2
     - GFF3
     - 54 MB
     - Liftoff's ``_1`` copies of lifted features

FlyBase, WormBase and Ensembl mouse are tested as whole-sequence slices (one
chromosome each) so the test stays in minutes; the full files load too.
UCSC and NCBI replace some of these files in place, so a digest mismatch there
means a new upstream build rather than a corrupt download.

----

.. _datasets--sources:

Sources
-------

Each is downloaded from its publisher, never re-hosted:

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Corpus
     - Source
   * - GENCODE v49
     - `ftp.ebi.ac.uk <https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_49/>`__ — GENCODE, EMBL-EBI
   * - RefSeq GRCh38.p14
     - `ftp.ncbi.nlm.nih.gov <https://ftp.ncbi.nlm.nih.gov/genomes/all/annotation_releases/9606/GCF_000001405.40-RS_2025_08/>`__ — NCBI, annotation release RS_2025_08
   * - MANE v1.5
     - `ftp.ncbi.nlm.nih.gov <https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_1.5/>`__ — NCBI / EMBL-EBI
   * - CHESS 3.1.3
     - `github.com/chess-genome/chess <https://github.com/chess-genome/chess/releases>`__ — Salzberg lab

**Licensing.** Each corpus carries its publisher's terms, which gffbase does
not alter and cannot grant. Cite the annotation you used alongside gffbase —
see :doc:`Citation <citation>`.

----

.. _datasets--test-fixtures:

Test fixtures
-------------

Separately from the corpora above, the test suite uses small vendored
fixtures, committed to the repository:

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Fixture
     - What it is
   * - ``tests/data/*.gff3``, ``*.gtf``
     - Hand-written files covering the hierarchy, GTF synthesis and coordinate edge cases
   * - ``tests/data/upstream/``
     - 32 files copied verbatim from the ``gffutils`` test corpus, with ``PROVENANCE.md`` recording the commit and licence
   * - ``tests/data/v1/``
     - A schema-v1 database, gzipped, for the migration tests

These total under a megabyte and need no download, which is why the default
``pytest`` run needs no network. The corpus tests are opt-in:

.. docs-test: skip reason="downloads the corpora, then runs the corpus tier"

.. code-block:: bash

   python benchmarks/download_corpora.py
   pytest -m corpus

They ingest each real annotation and run the full structural validator over
it — the strongest end-to-end correctness evidence in the project.
