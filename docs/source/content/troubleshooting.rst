.. _troubleshooting--troubleshooting:

Troubleshooting
===============

Problems by error message or symptom. The :doc:`FAQ <faq>` answers questions
about how gffbase works.

.. _troubleshooting--ingest:

Ingest
------

.. _troubleshooting--duplicateiderror-duplicate-id-cds-np_:

``DuplicateIDError: Duplicate ID cds-NP_...``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Several lines of the file share one ``ID``. RefSeq and MANE write a CDS that way,
one line per exon. gffutils raises the same error, because the lines can be read
as separate features or as one, and the answers differ. Say which you want:

.. code-block:: python

   from pathlib import Path
   from gffbase import create_db

   Path("cds.gff3").write_text(
       "chr1\tx\tCDS\t100\t200\t.\t+\t0\tID=cds1\n"
       "chr1\tx\tCDS\t500\t580\t.\t+\t1\tID=cds1\n"
   )

   # Two features. The second is renamed, as gffutils does.
   db = create_db("cds.gff3", ":memory:", merge_strategy="create_unique")
   assert [f.id for f in db.all_features()] == ["cds1", "cds1_1"]

   # One discontinuous feature with two segments.
   db = create_db("cds.gff3", ":memory:", mode="strict")
   assert [f.id for f in db.all_features()] == ["cds1"]

:doc:`Compatibility & strict modes <modes>` compares the two readings.

.. _troubleshooting--emptyinputerror-no-features-in:

``EmptyInputError: no features in ...``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The file has no feature lines. It is empty, holds only headers, comments or a
FASTA section, or isn't GFF3 or GTF text. gffutils raises the same error. Check
the path first. Compressed files are recognized by their content, so a gzip file
needs no ``.gz`` in its name.

``the transform rejected all N features`` means that your ``transform`` function
returned a false value for every feature. It has to return the feature.

.. _troubleshooting--gffformaterror-on-a-file-other-tools-read:

``GFFFormatError`` on a file other tools read
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The strict rules are on, through ``create_db(mode="strict")`` or
``gffbase.parser.parse_gff``, which is strict by default. Many published
annotations break the specification somewhere. The exception says where and how:

.. code-block:: python

   import gffbase

   Path("phase.gff3").write_text(
       "chr1\tx\tgene\t1\t100\t.\t+\t.\tID=g1\n"
       "chr1\tx\tCDS\t1\t90\t.\t+\t7\tID=c1;Parent=g1\n"
   )

   try:
       create_db("phase.gff3", ":memory:", mode="strict")
   except gffbase.GFFFormatError as exc:
       print(exc.line_no, exc.kind, exc.message)

.. docs-test: skip reason="console output, not Python"

.. code-block:: text

   2 InvalidPhase phase must be 0, 1, 2, or '.'; got "7"

To list every violation instead of stopping at the first, apply the same rules
with ``on_error="warn"``. Lines that break a rule are left out of the database:

.. code-block:: python

   db = create_db("phase.gff3", ":memory:", validation="ncbi", on_error="warn")
   for w in db.warnings:
       print(w["line_no"], w["kind"], w["message"])

The default, ``mode="compat"``, keeps such lines, as gffutils does. For the
parser, pass ``parse_gff(path, validation="gffutils", strict=False)``.

.. _troubleshooting--ingest-used-a-lot-of-memory:

Ingest used a lot of memory
~~~~~~~~~~~~~~~~~~~~~~~~~~~

Ingest into a file reads the input as a stream, keeps DuckDB to 512 MB except in
steps that need more, and uses at most 8 threads. It peaks at 1.0 GiB (MANE) to
2.8 GiB (GENCODE GFF3) on the benchmark annotations; :doc:`tuning` has the table.
If yours is much higher:

- The database may be in memory (``":memory:"``). It then holds every table
  there, and the 512 MB limit doesn't apply.
- You may have set ``pragmas={"memory_limit": ...}``, which replaces the limit, or
  ``GFFBASE_THREADS``. Each thread adds buffers.
- You may be validating exhaustively. ``validate(level="full", sample=None)`` reads
  every stored attribute again and took 2.9 to 61.9 GB on the same annotations,
  the figures in the performance tables. ``validate()`` and ``gffbase validate``
  check a sample unless you ask for more.

gffutils writes to SQLite as it reads, and needs 107 to 190 MB.

To set the number of DuckDB threads for a whole script:

.. docs-test: skip reason="your_script.py stands for the reader's script"

.. code-block:: bash

   GFFBASE_THREADS=4 python your_script.py

.. _troubleshooting--the-ingest-died-and-left-a-file-behind:

The ingest died and left a file behind
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

gffbase builds the database in ``<dbfn>.gffbase-building.<pid>`` and renames it at
the end. If ingest fails, the old database is untouched and the unfinished file is
deleted. A ``.gffbase-building.*`` file or folder that is still there comes from a
process that was killed or lost power, and you can delete it.

.. _troubleshooting--querying:

Querying
--------

.. _troubleshooting--region-returns-nothing-but-the-feature-is-there:

``region()`` returns nothing, but the feature is there
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Check how the file spells its sequence names. GENCODE writes ``chr1``, Ensembl
``1`` and RefSeq ``NC_000001.11``, and gffbase doesn't translate between them:

.. code-block:: python

   db = create_db(gffbase.example_filename("hierarchy.gff3"), ":memory:")
   print(sorted(db.seqids())[:5])

.. _troubleshooting--children-returns-nothing-for-a-feature-that-has-children:

``children()`` returns nothing for a feature that has children
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With ``level=1`` you get direct children only. The exons of a gene are at level 2,
below its transcripts:

.. code-block:: python

   assert list(db.children("g1", featuretype="exon", level=1)) == []
   print([exon.id for exon in db.children("g1", featuretype="exon")])   # any depth

If there are none at any level, the file doesn't connect the features. GFF3 does
it with ``Parent``. GTF does it with ``gene_id`` and ``transcript_id``, and gffbase
adds missing gene and transcript rows from them unless you pass
``disable_infer_genes=True`` or ``disable_infer_transcripts=True``.

.. _troubleshooting--iterating-is-slower-than-gffutils:

Iterating is slower than ``gffutils``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A loop over your own list of IDs runs one DuckDB query per ID, and each has a fixed
cost that SQLite doesn't have. Ask for all of them at once:

.. code-block:: python

   transcript_ids = ["t1", "t2"]

   for tid in transcript_ids:                                     # a query each
       exons = list(db.children(tid, featuretype="exon"))

   exons = db.children_batched(transcript_ids, featuretype="exon")   # one query

:doc:`Tuning <tuning>` has more on this.

.. _troubleshooting--my-iteration-stopped-early:

A result from ``execute()`` stopped early
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A DuckDB connection holds one ``execute()`` result at a time. If you read part of
it and then call anything else on the same database, the rest is gone and no error
is raised. Read the result to the end first, or run it on a cursor of its own:

.. code-block:: python

   result = db.conn.cursor().execute("SELECT id FROM features ORDER BY id")
   first = result.fetchmany(2)
   gene = db["g1"]                       # does not disturb the cursor
   rest = result.fetchall()
   assert len(first) + len(rest) == db.count_features_of_type()

Loops over ``all_features()``, ``children()`` and the other methods that return
features have their own cursors, and you can nest them freely.

.. _troubleshooting--databases-and-files:

Databases and files
-------------------

.. _troubleshooting--ioexception-could-not-set-lock-on-file:

``IOException: Could not set lock on file``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Another process has the database open. The message names it. A handle that can
write shuts out every other process, readers included, until it is closed. Handles
opened with ``FeatureDB(path, read_only=True)`` share the file, so if every process
only reads, open it that way in all of them.

``Can't open a connection to same database file with a different configuration`` is
the same problem inside one process: an earlier handle is still open, one of the
two read-only and the other not. Close databases with ``with`` or ``close()``.

.. _troubleshooting--closeddatabaseerror:

``ClosedDatabaseError``
~~~~~~~~~~~~~~~~~~~~~~~

The database was closed, often because the ``with`` block that opened it ended.
Open it again with ``FeatureDB(path)``.

.. _troubleshooting--schemaversionerror:

``SchemaVersionError``
~~~~~~~~~~~~~~~~~~~~~~

The message says which of these it is:

- A newer gffbase wrote the database. Upgrade gffbase.
- gffbase 0.1 wrote it, and you passed ``upgrade="error"``. Leave that out, and
  ``FeatureDB(path)`` upgrades the file; or run ``gffbase migrate`` on it once.
- It is a SQLite file, such as gffutils writes. Build a gffbase database from the
  annotation file with ``create_db``.
- It is a DuckDB file that gffbase didn't write.

.. _troubleshooting--has-gffbase-tables-but-no-metadata-at-all:

``... has gffbase tables but no metadata at all``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The file is an incomplete database, from an ingest that stopped part of the way or
a copy that was cut short. gffbase refuses it because it would look like an empty
database. Build it again with ``create_db(..., force=True)``.

.. _troubleshooting--the-database-is-larger-than-expected:

The database is larger than expected
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A database built by 0.3.0 is 0.61× to 0.89× the size of the one gffutils builds from
the same benchmark annotation. If yours is much larger:

- gffbase 0.2 may have built it, with indexes that DuckDB never used. The same file
  takes about half the space since 0.3.0. Build it again with
  ``create_db(..., force=True)``.
- It may have had many updates. DuckDB reuses the space of deleted rows but never
  shrinks the file. Building it again does.

.. _troubleshooting--environment:

Environment
-----------

.. _troubleshooting--cargo-does-not-understand-this-lock-file:

``this version of Cargo does not understand this lock file``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

You are building gffbase from source with a Rust older than 1.78. gffbase needs
Rust 1.83 or newer, but Cargo stops at the lock file before it reads that:

.. code-block:: text

   error: failed to parse lock file at: .../rust/Cargo.lock
   Caused by: lock file version `4` was found, but this version of Cargo
   does not understand this lock file
   💥 maturin failed

``pip`` builds in a temporary folder, so a toolchain that ``rustup`` pins to your
own folder doesn't apply there. Name it in the environment:

.. docs-test: skip reason="changes the Rust toolchain and builds"

.. code-block:: bash

   rustup toolchain install 1.83
   RUSTUP_TOOLCHAIN=1.83 pip install gffbase

Installing a wheel needs no Rust.

.. _troubleshooting--native_available-returns-false:

``native_available()`` returns ``False``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The Rust parser didn't load, and a slower Python parser with the same results is
running in its place. On a platform that has wheels, install again with ``pip
install --force-reinstall gffbase``. In a source checkout, run ``maturin develop
--release --manifest-path rust/Cargo.toml``.

.. _troubleshooting--spatial-queries-are-slower-than-the-published-numbers:

Spatial queries are slower than the published numbers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``gffbase stats annotations.duckdb`` says which index the database has. ``index
R-tree`` is the fast one. ``index none`` means that DuckDB couldn't download its
``spatial`` extension when the database was built, usually because the machine had
no network, and that ``region()`` scans the features. The answers are the same.

Install the extension while you have a network, then build the database again:

.. docs-test: skip reason="downloads DuckDB's spatial extension"

.. code-block:: bash

   python -c "import duckdb; duckdb.connect().execute('INSTALL spatial')"

.. _troubleshooting--importerror-mentioning-polars-pandas-pyfaidx-pybedtools:

``ImportError`` mentioning polars / pandas / pyfaidx / pybedtools
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The package is optional and isn't installed. The message gives the command for it,
such as:

.. docs-test: skip reason="installs from PyPI"

.. code-block:: bash

   pip install "gffbase[polars]"

.. _troubleshooting--compatibility:

Compatibility
-------------

.. _troubleshooting--is-it-really-a-drop-in-replacement-for-gffutils:

A script gives different results than with ``gffutils``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:ref:`Section 6 of the migration guide <migration--6-things-that-changed-small-list>`
lists the known differences. If yours isn't there, please `open an issue
<https://github.com/Kuanhao-Chao/gffbase/issues>`__.

.. _troubleshooting--can-i-hand-the-database-to-a-tool-that-expects-gffutils:

A tool needs a ``gffutils`` database
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Export one. ``gffutils.FeatureDB`` opens the result:

.. code-block:: python

   from gffbase import export_sqlite

   export_sqlite(db.conn, "legacy.db")
