.. _datasets--datasets:

Datasets
========

The annotations GFFBase is tested and benchmarked on. They are not part of the package. One script
downloads them, and checks the size and SHA-256 of each file:

.. docs-test: skip reason="downloads 257 MB of corpora"

.. code-block:: bash

   python benchmarks/download_corpora.py                          # all five, 257 MB
   python benchmarks/download_corpora.py --only mane              # or one of them

They go to ``benchmarks/data/``. A file that is already there is checked again. To try GFFBase without a
download, use the files that ship with it (:ref:`datasets--test-fixtures`).

.. _datasets--at-a-glance:

Human annotations
-----------------

.. list-table::
   :header-rows: 1
   :widths: 30 12 18 14 26

   * - Annotation
     - Format
     - Features
     - Download
     - Name for ``--only``
   * - GENCODE v49 basic
     - GTF
     - 6,068,892
     - 67 MB
     - ``gencode-gtf``
   * - GENCODE v49 basic
     - GFF3
     - 6,066,054
     - 85 MB
     - ``gencode-gff3``
   * - RefSeq GRCh38.p14
     - GFF3
     - 4,932,571
     - 75 MB
     - ``refseq``
   * - CHESS 3.1.3
     - GFF3
     - 2,761,061
     - 20 MB
     - ``chess``
   * - MANE v1.5, Ensembl IDs
     - GFF3
     - 524,834
     - 10 MB
     - ``mane``

:doc:`performance` has the time each takes and :doc:`methodology` how that was measured.

.. _datasets--what-each-one-is-for:

What is different about each
----------------------------

GENCODE v49 is the largest. Its GTF has a line for every gene (86,369) and transcript (293,203), so
read it with ``disable_infer_genes=True, disable_infer_transcripts=True``.
``benchmarks/prepare_gtf_control.py`` makes a copy without those lines, for timing the inference itself.

RefSeq has the most varied attributes (``Dbxref``, ``Note``, ``gbkey``) and names its sequences like
``NC_000001.11``.

CHESS covers 316 sequences, among them alternative contigs and scaffolds, and has attributes of its own.

MANE has one transcript for most genes. It takes seconds to load, so start with it when you want to
try something on a real annotation.

.. important::

   RefSeq, MANE and GENCODE's GFF3 write a CDS as several lines with the same ``ID``. ``create_db()``
   raises ``DuplicateIDError`` on them, as ``gffutils`` does, until you choose how to read them:
   ``merge_strategy="create_unique"`` makes each line a feature, and ``mode="strict"`` joins them into one.
   See :doc:`modes`.

.. _datasets--extended-corpora:

Other organisms and sources
---------------------------

Nine more files have conventions that the five above do not. ``benchmarks/corpora.py`` lists them under
``EXTENDED_CORPORA``. They take 1.9 GB:

.. docs-test: skip reason="downloads 1.9 GB of corpora"

.. code-block:: bash

   python benchmarks/download_corpora.py --extended

.. list-table::
   :header-rows: 1
   :widths: 30 12 14 44

   * - Corpus
     - Format
     - Download
     - What is different
   * - Ensembl 116 mouse
     - GFF3, GTF
     - 78, 103 MB
     - ``gene:``/``transcript:`` id prefixes; a non-human genome of the
       same shape
   * - NCBI RefSeq *E. coli* K-12
     - GFF3
     - 0.4 MB
     - a prokaryote: a circular replicon, genes without transcripts
   * - FlyBase r6.69
     - GFF3
     - 786 MB
     - shipped as a gzipped *tar*; 31.8 M rows, most of them alignments
   * - WormBase WS298
     - GFF3, GTF
     - 742, 8 MB
     - 53 M rows of mixed evidence; the canonical gene set as GTF
   * - UCSC hg38 ``knownGene``, ``ncbiRefSeq``
     - GTF
     - 37, 40 MB
     - no gene rows; one transcript id on several contigs
   * - T2T CHM13 RefSeq Liftoff v5.2
     - GFF3
     - 54 MB
     - Liftoff's ``_1`` copies of lifted features

The tests load one chromosome of FlyBase and Ensembl mouse and the mitochondrial genome of WormBase's
GFF3, which keeps them to minutes. UCSC and NCBI sometimes replace a file at the same address. If a
checksum does not match, the publisher may have a new version.

.. _datasets--sources:

Where they come from
--------------------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Annotation
     - Publisher
   * - GENCODE v49
     - `EMBL-EBI <https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_49/>`__
   * - RefSeq GRCh38.p14
     - `NCBI, release RS_2025_08 <https://ftp.ncbi.nlm.nih.gov/genomes/all/annotation_releases/9606/GCF_000001405.40-RS_2025_08/>`__
   * - MANE v1.5
     - `NCBI and EMBL-EBI <https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_1.5/>`__
   * - CHESS 3.1.3
     - `Salzberg lab <https://github.com/chess-genome/chess/releases>`__

Each has its publisher's licence. Cite the annotation you used as well as GFFBase: see :doc:`citation`.

.. _datasets--test-fixtures:

Files that ship with GFFBase
----------------------------

The package has small files that the examples in this documentation use. ``example_filename()`` finds
them:

.. code-block:: python

   import gffbase

   path = gffbase.example_filename("hierarchy.gff3")
   with gffbase.create_db(path, ":memory:") as db:
       print(db.count_features_of_type(), "features")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   8 features

.. list-table::
   :header-rows: 1
   :widths: 34 66

   * - In the repository
     - What they are
   * - ``tests/data/*.gff3``, ``*.gtf``
     - Small files written for GFFBase's tests
   * - ``tests/data/upstream/``
     - 32 files from the tests of ``gffutils``. ``PROVENANCE.md`` has the commit and licence.
   * - ``tests/data/v1/``
     - A database that GFFBase 0.1 wrote, for the upgrade tests
   * - ``tests/data/releases/``
     - Databases that the published 0.2.1 and 0.3.0 built, to check that they still open
   * - ``tests/data/duckdb2/``
     - A database written by DuckDB 2, which DuckDB 1 cannot open

The default tests need no download. The corpus tests use the files above, and skip those you do not have:

.. docs-test: skip reason="runs the corpus tier"

.. code-block:: bash

   pytest -m corpus
