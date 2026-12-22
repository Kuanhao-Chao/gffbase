.. _architecture--architecture:

Architecture
============

This page is for people who change GFFBase: which part is responsible for what, and what to test
when you touch it. The API is Python, the parser exists in Rust and in Python, and the data is a
DuckDB file.

.. _architecture--end-to-end-data-flow:

From file to query
------------------

.. code-block:: text

   GFF3 or GTF file, or text
           │
           ▼
   parser.py     Rust parser (gffbase._native) or Python parser (_pyfallback)
           │     records, directives, dialect, warnings
           ▼
   ingest.py     batches of Arrow columns
           │
           ├── rows and attributes
           ├── repeated IDs, features that span several lines
           ├── genes and transcripts that a GTF only implies
           ├── parent links, and the closure of all ancestors
           └── indexes, with an R-tree if the spatial extension loads
           ▼
   DuckDB file, schema version 2
           │
           ▼
   interface.py  FeatureDB: queries one at a time or in batches,
                 update and delete, validation, migration, export

.. _architecture--layer-responsibilities:

What each part does
-------------------

.. _architecture--parsing:

Parsing
~~~~~~~

``parser.py`` uses the compiled ``gffbase._native``, or ``_pyfallback`` where that is not installed. A
compiled module from another version stops the import with an error. For the same input and settings, the
two must return the same records, warnings and directives, and fail in the same way.

Neither parser loads the whole file. The Rust parser reads through a window of about 1 MiB and the
Python one goes line by line, for plain and gzip input alike. gzip is recognized by content, a tar
archive holding one file is read as that file, and a truncated or corrupt stream raises the same
``ReadError`` in both.

``validation="gffutils"``, which ``create_db`` uses unless told otherwise, keeps lines that break the
GFF3 rules and records a warning. ``validation="ncbi"`` rejects them. :doc:`modes` lists the rules.

.. _architecture--ingest-and-identity:

Ingest and IDs
~~~~~~~~~~~~~~

``ingest.py`` builds the database in one go. It writes the rows, settles the IDs, joins lines that
belong to one feature, works out the parent links and commits once the indexes and metadata exist.
If any step fails, it leaves neither a half-built database nor a temporary file.

With the Rust parser, the work on each record (choosing its ID, applying the duplicate strategy,
filling the batch) happens in ``IngestProducer`` (``rust/src/producer.rs``). It hands over batches of
two DuckDB row groups, which pyarrow reads without a copy. The Python loop in ``_build_database``
does the same work when there is a ``transform`` or a callable ``id_spec``, or when the Python parser
is in use, and the tests compare the two.

A build into a file runs under a DuckDB memory limit (``_MemoryBudget``). A step that needs more is
retried with a higher limit, and the build checkpoints between steps.

``features.id`` is unique. ``features.raw_id`` keeps the ID a line had before ``create_unique``
renamed it. When a feature spans several lines, ``features`` has the whole span and ``segments`` the
lines. A GTF ``gene_id`` that appears on two sequences or strands is an error, unless the caller
chose ``merge_strategy="create_unique"``.

.. _architecture--schema-and-relationships:

Tables and links
~~~~~~~~~~~~~~~~

:doc:`schema_v2` describes the tables. ``edges`` holds the parent links and is the authority on
them. ``closure`` holds every ancestor and descendant so that queries need no recursion, and full
validation works it out again from ``edges`` to compare.

The build goes in this order:

.. code-block:: text

   rows → IDs and multi-line features → implied GTF parents
        → parent links → closure → indexes → metadata → commit

If you change the order, test migration, ``update()``, ``delete()``, writing the file back out and
validation. Later steps store the IDs that earlier ones settled, so an ID cannot change afterwards.

The primary key on ``features.id`` is added after the rows are in, which is much faster than keeping
it up to date during the load. In strict mode it also waits until multi-line features are joined; the
IDs are checked for duplicates before that. ``schema.build_closure`` adds one level at a time and
writes the result sorted by descendant, and ``edges`` is written sorted by parent. Every index covers
one column, because DuckDB does not use an index on several. ``attributes(feature_id)`` is only used
by writes, so the first write that needs it builds it.

.. _architecture--query-routing:

Queries
~~~~~~~

``FeatureDB`` owns the connection and decides how to answer a query.

``region()`` uses the R-tree if the spatial extension loaded during the build. If it did not, DuckDB
scans ``features``, skipping the blocks whose recorded ranges cannot match. Either way, a feature
that spans several lines is checked line by line before it is returned.

``children()`` and ``parents()`` make two lookups: the IDs, from ``edges`` for level 1 and from
``closure`` otherwise, and then those features by primary key. When the answer may lie deeper than
``closure`` goes, a recursive query takes over.

A loop such as ``for gene in db.features_of_type("gene"): db.children(gene)`` would make two lookups
for every gene, so ``FeatureDB`` reads ahead. When the feature you ask about came from an iterator
that is still open, the answers for the next features of that iterator are fetched together. Any
write throws the fetched answers away.

The batched methods run one query for all the IDs or regions you pass and return Arrow, or pandas or
Polars if you ask. Measure them on their own: a loop over ``children()`` takes a different path.

.. _architecture--validation-migration-and-export:

Validation, migration and export
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Fast validation runs a fixed number of scans. Full validation also rebuilds the closure and parses a
sample of attributes again. Each check has a fixed identifier (``INV-1`` and so on) and a severity.

Migration adds tables and columns in one transaction and changes no feature. The SQLite export reads
``segments_all``, so it writes one row for each input line.

.. _architecture--correctness-boundaries:

What has to agree
-----------------

- The two parsers, on records, warnings and errors. Equal row counts are not enough.

- The Rust and Python ingest loops, on every table.

- A region query with the R-tree and without it, and a query one at a time and in a batch, on which
  features they return.

- ``edges``, ``closure``, ``attributes`` and inferred parents, with each other. A query can look right
  while they disagree, so test the tables too.

- A benchmark and the release: it must run an installed release wheel. A build left in the source tree
  invalidates the result.

:doc:`testing` describes the test tiers that check these, and :doc:`methodology` the rules for
measurements.
