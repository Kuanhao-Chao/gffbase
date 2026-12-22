.. _schema_v2--database-schema:

Database schema
===============

A gffbase database is an ordinary DuckDB file, so you can read it with SQL from any program
that opens DuckDB. This page describes the tables of schema version 2, which every release
since 0.2.0 writes. ``meta`` records the version:

.. code-block:: python

   import gffbase

   source = """##gff-version 3
   chr1\tdemo\tmRNA\t100\t900\t.\t+\t.\tID=rna-1
   chr1\tdemo\tCDS\t100\t200\t.\t+\t0\tID=cds-1;Parent=rna-1
   chr1\tdemo\tCDS\t400\t500\t.\t+\t1\tID=cds-1;Parent=rna-1
   chr1\tdemo\tCDS\t800\t900\t.\t+\t2\tID=cds-1;Parent=rna-1;Note=last
   """
   db = gffbase.create_db(source, "split.duckdb", from_string=True, mode="strict")
   print(db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ('2',)

The file has one CDS on three lines, which ``mode="strict"`` reads as one feature in three
pieces. The rest of the page queries it.

.. _schema_v2--tables:

The tables
----------

.. list-table::
   :header-rows: 1
   :widths: 24 76

   * - Table or view
     - One row for each
   * - ``features``
     - feature
   * - ``segments``
     - input line of a feature that spans several lines
   * - ``segments_all`` (view)
     - input line
   * - ``attributes``
     - attribute value
   * - ``edges``
     - ``Parent`` link, or gene and transcript link in a GTF
   * - ``closure``
     - ancestor and descendant, with the number of steps between them
   * - ``directives``
     - ``##`` line
   * - ``meta``
     - setting the database was built with
   * - ``seqid_map``
     - sequence, with its band in the R-tree
   * - ``autoincrements``
     - ID prefix, with the last number given out
   * - ``duplicates``, ``id_conflicts``
     - ID that gffbase had to change or combine
   * - ``features_compat``, ``relations_compat`` (views)
     - input line, and relation, with the column names gffutils uses

.. _schema_v2--features:

``features``
~~~~~~~~~~~~

.. code-block:: sql

   CREATE TABLE features (
       id              VARCHAR NOT NULL,   -- made the primary key after the load
       seqid           VARCHAR NOT NULL,
       source          VARCHAR,
       featuretype     VARCHAR NOT NULL,
       start           BIGINT,             -- smallest start of its lines; NULL for "."
       "end"           BIGINT,             -- largest end of its lines; NULL for "."
       score           VARCHAR,            -- first line's
       strand          VARCHAR,
       frame           VARCHAR,            -- first line's
       attributes_blob BLOB,               -- first line's column 9, as it was in the file
       extra_blob      BLOB,               -- first line's columns after the ninth
       file_order      BIGINT,             -- first line's position in the file
       is_synthetic    BOOLEAN DEFAULT FALSE,   -- a gene or transcript inferred from a GTF
       raw_id          VARCHAR,            -- the ID before create_unique renamed it
       occ             INTEGER NOT NULL DEFAULT 0,   -- which occurrence of raw_id, from 0
       n_segments      INTEGER NOT NULL DEFAULT 1,   -- how many lines
       id_origin       VARCHAR NOT NULL DEFAULT 'attribute',   -- or 'autoincrement'
       seqid_y         BIGINT              -- the sequence's band in the R-tree
       -- , bbox GEOMETRY   added when the spatial extension loads
   );

A feature with ``.`` for a coordinate has ``NULL`` there, so no ``region()`` query returns it.
gffutils does the same.

.. _schema_v2--segments:

``segments``
~~~~~~~~~~~~

.. code-block:: sql

   CREATE TABLE segments (
       feature_id      VARCHAR NOT NULL,
       seg_idx         INTEGER NOT NULL,   -- from 0, in the order the lines appear
       start           BIGINT,
       "end"           BIGINT,
       score           VARCHAR,
       frame           VARCHAR,            -- each line of a split CDS has its own phase
       attributes_blob BLOB NOT NULL,
       extra_blob      BLOB,
       file_order      BIGINT NOT NULL,
       attrs_same_as_seg0 BOOLEAN NOT NULL DEFAULT TRUE,
       seqid_y         BIGINT
   );

Only features with ``n_segments > 1`` have rows here, and they have one for every line, the
first included. For the split CDS, ``features`` holds the whole span and ``segments`` the three
pieces:

.. code-block:: python

   print(db.execute(
       'SELECT id, start, "end", n_segments FROM features ORDER BY file_order'
   ).fetchall())
   for row in db.execute(
       'SELECT seg_idx, start, "end", frame, attrs_same_as_seg0 FROM segments ORDER BY seg_idx'
   ).fetchall():
       print(row)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('rna-1', 100, 900, 1), ('cds-1', 100, 900, 3)]
   (0, 100, 200, '0', True)
   (1, 400, 500, '1', True)
   (2, 800, 900, '2', False)

.. _schema_v2--segments_all:

``segments_all``
~~~~~~~~~~~~~~~~

This view has one row for each input line, whether or not its feature spans several. Use it to
count or export lines:

.. code-block:: sql

   CREATE OR REPLACE VIEW segments_all AS
       SELECT id AS feature_id, 0 AS seg_idx, seqid, source, featuretype, strand,
              start, "end", score, frame, attributes_blob, extra_blob,
              file_order, is_synthetic, seqid_y
       FROM features WHERE n_segments = 1
   UNION ALL
       SELECT s.feature_id, s.seg_idx, f.seqid, f.source, f.featuretype, f.strand,
              s.start, s."end", s.score, s.frame, s.attributes_blob, s.extra_blob,
              s.file_order, f.is_synthetic, s.seqid_y
       FROM segments s JOIN features f ON f.id = s.feature_id;

.. _schema_v2--attributes:

``attributes``
~~~~~~~~~~~~~~

.. code-block:: sql

   CREATE TABLE attributes (
       feature_id VARCHAR NOT NULL,
       key        VARCHAR NOT NULL,
       value      VARCHAR NOT NULL,
       idx        INTEGER NOT NULL DEFAULT 0,   -- position among the key's values
       seg_idx    INTEGER NOT NULL DEFAULT 0,   -- which line of the feature
       ord        INTEGER NOT NULL DEFAULT 0    -- position of the key on that line
   );

``Parent=a,b`` makes two rows, with ``idx`` 0 and 1. A key without a value, such as ``pseudo``, has
no row; it is in ``attributes_blob``. A later line of a feature has rows of its
own only when its column 9 differs from the first line's (``attrs_same_as_seg0`` is false). In
the example that is the third line, which adds a ``Note``:

.. code-block:: python

   for row in db.execute(
       "SELECT seg_idx, key, value FROM attributes WHERE feature_id = 'cds-1' "
       "ORDER BY seg_idx, ord"
   ).fetchall():
       print(row)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   (0, 'ID', 'cds-1')
   (0, 'Parent', 'rna-1')
   (2, 'ID', 'cds-1')
   (2, 'Parent', 'rna-1')
   (2, 'Note', 'last')

.. _schema_v2--edges-and-closure:

``edges`` and ``closure``
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sql

   CREATE TABLE edges (
       parent          VARCHAR NOT NULL,
       child           VARCHAR NOT NULL
   );

   CREATE TABLE closure (
       ancestor        VARCHAR NOT NULL,
       descendant      VARCHAR NOT NULL,
       depth           SMALLINT NOT NULL
   );

``edges`` holds the direct links and ``closure`` every link that follows from them, to the depth
in ``meta.max_depth`` (8 unless you built with another). Past that depth ``children()`` and
``parents()`` walk ``edges``. A feature that spans several lines has one link to a parent that
all of them name, and if the lines name different parents it is linked to each.

.. _schema_v2--duplicates-and-id_conflicts:

``duplicates`` and ``id_conflicts``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sql

   CREATE TABLE duplicates (
       original_id     VARCHAR NOT NULL,
       new_id          VARCHAR PRIMARY KEY
   );

   CREATE TABLE id_conflicts (
       raw_id          VARCHAR NOT NULL,
       resolved_id     VARCHAR NOT NULL,
       kind            VARCHAR NOT NULL,
       file_order      BIGINT,
       detail          VARCHAR
   );

``duplicates`` holds what gffutils puts in its table of that name: the features that
``merge_strategy="merge"`` could not merge and renamed. A rename by
``merge_strategy="create_unique"`` is in neither table; compare ``features.id`` with
``features.raw_id`` to find those.

``id_conflicts`` holds the decisions gffutils has no table for. Its ``kind`` is one of:

``multipart``
    Lines that share an ID became one feature.
``strict_split``
    Lines that share an ID differ in sequence, source, type or strand, and
    ``on_multipart_conflict="split"`` kept them apart. ``detail`` says how they differ.
``gtf_synthesis_split``
    A GTF ``gene_id`` or ``transcript_id`` is on more than one sequence or strand, or is taken by
    a feature of another type, so each group got a parent of its own. ``detail`` names the group.
``synthesized_id_spec``
    ``id_spec`` renamed an inferred gene or transcript.
``parent_cycle``
    A ``Parent`` link closes a loop, so ``closure`` leaves it out. ``raw_id`` is the parent and
    ``resolved_id`` the child.

.. _schema_v2--meta:

``meta``
~~~~~~~~

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Key
     - Value
   * - ``schema_version``
     - ``2``
   * - ``fmt``, ``dialect``
     - ``gff3`` or ``gtf``, and how column 9 was written, as JSON
   * - ``mode``, ``validation``, ``on_error``
     - the settings described in :doc:`modes`
   * - ``max_depth``, ``closure_max_depth``
     - the depth ``closure`` may reach, and the depth it does reach
   * - ``n_multipart``
     - how many features span more than one line
   * - ``rtree_built``
     - whether ``bbox`` and its index exist
   * - ``spaced_semicolons``
     - ``separator`` if the space before each semicolon in ``ID=g1 ; Name=x`` was read as part of the
       separator. Missing from databases built before 0.4.0, which kept it in the value
   * - ``raw_id_valid``, ``attributes_ord_valid``
     - ``false`` in a database upgraded from version 1, which did not store ``raw_id`` or
       ``attributes.ord``

.. _schema_v2--indexes:

Indexes
-------

``features.id`` is the primary key. ``features(featuretype)``, both columns of ``edges``,
``closure(ancestor)``, ``closure(descendant)`` and ``segments(feature_id)`` have an index each, and
``features(bbox)`` has the R-tree when the spatial extension loaded. ``attributes(feature_id)`` is
indexed on the first ``update()`` or ``delete()`` that needs it. Every index covers one column
because DuckDB does not use an index on several.

.. _schema_v2--multipart-features:

Features that span several lines
--------------------------------

In ``mode="strict"``, lines with the same ID become one feature if they agree on sequence, source,
type and strand. Coordinates, score, phase and attributes may differ. If the lines disagree,
``on_multipart_conflict="error"``, the default, raises ``MultipartConstraintError`` with the ID, the
column and the line numbers, and ``"split"`` makes one feature for each combination. The first
keeps the ID and the others get ``_1``, ``_2`` and so on.

In ``mode="compat"`` every line is a feature, as in gffutils, and ``merge_strategy`` decides what a
repeated ID means.

``region()`` finds candidates by the whole span, then drops a feature none of whose pieces overlaps
the query. ``region_batched()``, ``children_batched()`` and ``parents_batched()`` return a row for
each piece with ``explode_segments=True``:

.. code-block:: python

   print(db.region_batched([("chr1", 250, 350)], featuretype="CDS").num_rows)

   pieces = db.region_batched([("chr1", 150, 450)], featuretype="CDS", explode_segments=True)
   print(pieces.select(["id", "seg_idx", "start", "end"]).to_pylist())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   0
   [{'id': 'cds-1', 'seg_idx': 0, 'start': 100, 'end': 200}, {'id': 'cds-1', 'seg_idx': 1, 'start': 400, 'end': 500}]

.. _schema_v2--version-1:

Databases from gffbase 0.1
--------------------------

gffbase 0.1 wrote version 1, which has no ``segments`` or ``id_conflicts`` and fewer columns in
``features`` and ``attributes``. Opening such a file upgrades it in place, in one transaction,
without changing any feature or any query result. To open it as it is, pass
``read_only=True`` or ``upgrade="never"``: every query works except those with
``explode_segments=True``, and writing to a file opened with ``upgrade="never"`` raises
``SchemaVersionError``. ``upgrade="error"`` refuses to open it.

The upgrade leaves apart the lines that version 1 stored as ``cds-1``, ``cds-1_1`` and ``cds-1_2``.
``gffbase.migrate.coalesce_multipart(db)`` turns them into one feature, by the rule above. It
changes query results, so it is a separate step.

A file from a newer schema than this gffbase knows raises ``SchemaVersionError``.

.. _schema_v2--sqlite-export:

Exporting to SQLite
-------------------

``gffbase.export_sqlite`` writes a file that gffutils opens. gffutils stores one row for each line,
so a feature in pieces becomes several, with the IDs that ``merge_strategy="create_unique"`` would
have given them. ``duplicates`` records which feature each came from:

.. code-block:: python

   import sqlite3

   gffbase.export_sqlite(db.conn, "split.db")
   legacy = sqlite3.connect("split.db")
   print(legacy.execute("SELECT id, start, end, frame FROM features").fetchall())
   print(legacy.execute("SELECT * FROM duplicates").fetchall())
   legacy.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('rna-1', 100, 900, '.'), ('cds-1', 100, 200, '0'), ('cds-1_1', 400, 500, '1'), ('cds-1_2', 800, 900, '2')]
   [('cds-1', 'cds-1_1'), ('cds-1', 'cds-1_2')]

.. _schema_v2--validation-checks:

Validation checks
-----------------

``gffbase.validate_db(db)`` checks that the tables agree with each other, and a ``mode="strict"``
build ends with it. ``level="full"`` adds the last two checks below, which take longer.

.. code-block:: python

   report = gffbase.validate_db(db, level="full")
   print(report.ok, report.violations)
   db.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   True []

An error means that queries can give wrong answers. A warning describes something that real files
contain.

.. list-table::
   :header-rows: 1
   :widths: 18 14 68

   * - Check
     - Severity
     - What it finds
   * - ``INV-1``
     - error
     - two features with the same ``id``
   * - ``INV-2``
     - error
     - a row in ``segments`` whose feature is gone
   * - ``INV-3``
     - error
     - ``n_segments`` that differs from the number of rows in ``segments``
   * - ``INV-4``
     - error
     - ``seg_idx`` that does not run from 0 without gaps
   * - ``INV-5``
     - error
     - a feature whose ``start`` or ``end`` is not the smallest or largest of its lines. ``region()`` would miss it
   * - ``INV-6``
     - warning
     - a link to a feature that is not in the database, such as a ``Parent`` the file never defines
   * - ``INV-7``
     - warning
     - pieces of one feature that overlap
   * - ``INV-8``
     - error
     - ``bbox`` that differs from the coordinates (checked if there is an R-tree)
   * - ``INV-9``
     - error
     - a sequence with no row in ``seqid_map``, or with another band there
   * - ``INV-10``
     - error
     - attribute rows that contradict ``attrs_same_as_seg0``
   * - ``INV-11``
     - error
     - ``closure`` rows with an impossible depth, or a first level that differs from ``edges``
   * - ``INV-11b``
     - warning
     - a feature that is its own ancestor
   * - ``INV-13``
     - error
     - ``duplicates`` or ``id_conflicts`` naming a feature that does not exist, or an unknown ``id_origin``
   * - ``INV-14``
     - error
     - ``file_order`` that is not the first line's
   * - ``INV-15``
     - error
     - attributes whose feature is gone
   * - ``INV-15a``
     - error
     - attributes whose line is gone
   * - ``INV-16``
     - error
     - a GTF parent and child on different sequences or strands, or an inferred parent that does not span its children
   * - ``INV-11 exact``
     - error
     - ``closure`` that differs from a fresh walk of ``edges`` (``level="full"``)
   * - ``INV-12``
     - error
     - attribute rows that differ from the stored column 9, checked on the first 200 features unless you pass ``sample`` (``level="full"``)
