.. _cli--command-line:

Command line
============

Installing gffbase puts a ``gffbase`` command on your ``PATH``. ``python -m
gffbase`` runs the same command with the interpreter you name, for when you have
several environments.

.. code-block:: bash

   gffbase --version
   gffbase --help

.. _cli--compatibility-with-gffutils-cli:

Compatibility with ``gffutils-cli``
-----------------------------------

Argument names and output follow ``gffutils-cli``, so a script written for it
keeps working. Of the twelve commands ``gffutils-cli`` 0.14 defines, five work.
gffbase has those five, three more that fail in ``gffutils-cli``, and three of
its own:

.. list-table::
   :header-rows: 1
   :widths: 34 33 33

   * - Command
     - Upstream
     - gffbase
   * - ``create``
     - works
     - works
   * - ``children``
     - works
     - works
   * - ``parents``
     - works
     - works
   * - ``rmdups``
     - works, but prints its banner into the GFF
     - works; progress on stderr
   * - ``sanitize``
     - works
     - works
   * - ``fetch``
     - ``TypeError``: its helper returns a path, which the command indexes as a database
     - works
   * - ``search``
     - ``AttributeError``: calls ``db.attribute_search()``, which gffutils does not have
     - works
   * - ``region``
     - ``NotImplementedError``
     - works
   * - ``clean``
     - ``NotImplementedError``
     - not provided
   * - ``common``
     - ``NotImplementedError``
     - not provided
   * - ``annotate``
     - defined but never registered
     - not provided
   * - ``convert``
     - defined but never registered
     - not provided
   * - ``stats``
     - not provided
     - works
   * - ``validate``
     - not provided
     - works
   * - ``migrate``
     - not provided
     - works

Three rules hold for every command:

- Features go to stdout and everything else to stderr, so ``gffbase rmdups
  in.gff > out.gff`` writes a valid file. (``gffutils-cli rmdups`` prints
  ``Removing duplicates from: ...`` to stdout, into the GFF it is writing.)
- A command that could not do what you asked exits with a non-zero status.
  ``fetch`` returns 1 when an id is missing, and ``validate`` returns 1 when an
  invariant is broken.
- A command that only reads opens the database read-only. ``fetch``,
  ``children``, ``parents``, ``region``, ``search``, ``stats`` and ``validate``
  never change the file, and any number of them can run on one database at once.
  A schema v1 database opens in compatibility mode, with a note on stderr, and
  stays v1; ``gffbase migrate`` upgrades it.

.. _cli--building-a-database:

Building a database
-------------------

The examples on this page use a small file that ships with gffbase, one gene
with two transcripts. Copy it to a file of your own:

.. code-block:: bash

   python -c "import gffbase, shutil; shutil.copy(gffbase.example_filename('hierarchy.gff3'), 'annotations.gff3')"

Then build a database from it:

.. code-block:: bash

   gffbase create annotations.gff3 --output annotations.duckdb

.. list-table::
   :header-rows: 1
   :widths: 34 33 33

   * - Option
     - Default
     - Meaning
   * - ``--output``
     - ``<input>.duckdb``
     - Where to write
   * - ``--force``
     - off
     - Overwrite an existing database
   * - ``--quiet``
     - off
     - Suppress progress
   * - ``--merge``
     - ``merge``
     - Duplicate-ID strategy: ``error``, ``warning``, ``merge``, ``create_unique``, ``replace``
   * - ``--disable-infer-genes``
     - off
     - GTF: do not synthesize gene rows
   * - ``--disable-infer-transcripts``
     - off
     - GTF: do not synthesize transcript rows
   * - ``--mode``
     - ``compat``
     - ``compat`` reads what gffutils reads; ``strict`` applies the full GFF3 specification and fuses discontinuous features

Choose ``--mode`` before a large run. ``compat`` accepts the specification
violations real annotation files contain, as gffutils does. ``strict`` rejects
them, and is the only mode that fuses several lines sharing an ``ID`` into one
discontinuous feature. :doc:`Compatibility & strict modes <modes>` compares them.

.. _cli--querying:

Querying
--------

Fetch features by ID, separated by commas. The exit status is 1 if any ID was
not found.

.. code-block:: bash

   gffbase fetch annotations.duckdb g1,t2

.. docs-test: skip reason="console output, not Python"

.. code-block:: text

   chr1    src     gene    100     1000    .       +       .       ID=g1;Name=geneA
   chr1    src     mRNA    100     1000    .       +       .       ID=t2;Parent=g1

``children`` prints a feature and everything below it; ``parents``, everything
above it. Both take the same options:

.. code-block:: bash

   gffbase children annotations.duckdb g1
   gffbase children annotations.duckdb g1 --level 1
   gffbase children annotations.duckdb g1 --exclude exon,CDS
   gffbase children annotations.duckdb g1 --exclude-self
   gffbase parents annotations.duckdb e1

``region`` prints what overlaps an interval, or with ``--completely-within`` only
what lies inside it:

.. code-block:: bash

   gffbase region annotations.duckdb chr1:150-550
   gffbase region annotations.duckdb chr1:150-550 --featuretype exon
   gffbase region annotations.duckdb chr1:100-600 --completely-within

``search`` looks through attribute values, ignoring case. ``%`` and ``_`` are
wildcards, as in SQL ``LIKE``; text without them matches anywhere in a value.

.. code-block:: bash

   gffbase search annotations.duckdb genea
   gffbase search annotations.duckdb "gene%" --featuretype gene

Every one of these also accepts a GFF or GTF file in place of the database, and
builds a temporary one in memory first. For more than one question, build the
database once with ``gffbase create``.

.. _cli--rewriting-files:

Rewriting files
---------------

``rmdups`` merges records repeated under one ID: rows that agree on everything
but their attributes become one row holding the attributes of both. Rows that
share an ID at different coordinates, such as the parts of a discontinuous
feature, stay separate rows.

``sanitize`` puts each record's coordinates in order, start before end, and adds
its gene's ID as ``gid``, so that ``grep`` finds a whole gene. It stops at a file
with duplicate IDs; run ``rmdups`` first.

.. code-block:: bash

   gffbase rmdups annotations.gff3 > unique.gff3
   gffbase sanitize unique.gff3 > clean.gff3
   grep "gid=g1" clean.gff3 | head -2

.. docs-test: skip reason="console output, not Python"

.. code-block:: text

   Removing duplicates from: annotations.gff3
   Sanitizing GFF unique.gff3
   chr1    src     gene    100     1000    .       +       .       ID=g1;Name=geneA;gid=g1
   chr1    src     mRNA    100     1000    .       +       .       ID=t1;Parent=g1;gid=g1

With ``--in-place``, either command overwrites its input file instead.

.. _cli--gffbase-only-commands:

gffbase-only commands
---------------------

.. _cli--stats:

``stats``
~~~~~~~~~

How a database was built, how many features it holds of each type, and on which
sequences:

.. docs-test: rtree

.. code-block:: bash

   gffbase stats annotations.duckdb

.. docs-test: skip reason="console output, not Python"

.. code-block:: text

   database    annotations.duckdb
   format      gff3
   mode        compat (validation=gffutils, on_error=raise)
   schema      v2
   index       R-tree

   features    8

   by featuretype
     exon           3   37.5%
     CDS            2   25.0%
     mRNA           2   25.0%
     gene           1   12.5%

   sequences   1
     chr1

``index`` says ``none`` for a database without the R-tree, where a region query
scans the features. A database with discontinuous features, several input lines
fused into one by ``--mode strict``, reports how many on a line of its own.

.. _cli--validate:

``validate``
~~~~~~~~~~~~

Checks an existing database against the invariants every ingest should leave
behind. ``--level fast`` runs 17 of them, a query each; the default, ``full``,
adds two that compare the closure and the attributes with what they were built
from.

.. code-block:: bash

   gffbase validate annotations.duckdb
   gffbase validate annotations.duckdb --level fast
   gffbase validate annotations.duckdb --strict
   gffbase validate annotations.duckdb --format json > report.json

An error is a broken invariant. A warning is something legal but suspect in the
data. Only errors change the exit status; with ``--strict``, warnings do too.

Each invariant that held is an ``ok`` line on stdout. Each that did not is
printed once, on stderr, with how many rows break it and up to five of them.
This database has lost a feature that other rows still name:

::

   $ gffbase validate annotations.duckdb --level fast
   ok      INV-1 (unique_ids)
   ok      INV-2 (no_orphan_segments)
   ...
   ok      INV-16 (gtf_hierarchy_coherent)
   ERROR   INV-15 (no_orphan_attributes): attribute rows whose feature no longer exists [2 row(s)]
             e.g. ('e1', 'ID', 'e1')
                  ('e1', 'Parent', 't1')
   WARN    INV-6 (edges_resolve): edge endpoint does not resolve to a feature [1 row(s)]
             e.g. ('t1', 'e1', 'child')
   17 invariants checked, 1 error(s), 1 warning(s)

.. _cli--validate-json:

Machine-readable output
^^^^^^^^^^^^^^^^^^^^^^^

``--format json`` prints the report as one JSON document on stdout, and nothing
else there: notes and the summary line stay on stderr, and the exit status is
the same as in text form. From Python, ``ValidationReport.to_dict()`` and
``to_json()`` return the same document. Its ``schema`` is
``gffbase.validation/1``; a field may be added under that name, but none changes
meaning or goes away without a new one.

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Field
     - Meaning
   * - ``schema``
     - ``"gffbase.validation/1"``
   * - ``gffbase``
     - The GFFBase version that ran the checks
   * - ``duckdb``
     - The DuckDB version they ran under
   * - ``database``
     - The database file's path, or ``null`` for an in-memory database, which is
       what validating an annotation file checks
   * - ``level``
     - ``"fast"`` or ``"full"``
   * - ``strict``
     - Whether warnings fail the run, as ``--strict`` makes them
   * - ``ok``
     - ``true`` when no invariant failed at ``error`` severity
   * - ``passed``
     - What the exit status says: ``ok``, and under ``strict`` no warnings either
   * - ``summary``
     - How many invariants were ``checked``, how many ``errors`` and
       ``warnings`` were found, and how many checks were ``skipped``
   * - ``checked``
     - Each invariant that ran: ``id``, ``invariant``, ``name``, and ``status``,
       which is ``"ok"``, ``"error"`` or ``"warning"``
   * - ``skipped``
     - Each invariant that did not run: ``id``, ``invariant``, ``name`` and the
       ``reason``
   * - ``attributes``
     - Under ``--level full``, how many features have a stored attribute blob
       (``eligible``) and how many of those were re-parsed (``checked``);
       ``null`` otherwise
   * - ``violations``
     - Each invariant that did not hold: ``id``, ``invariant``, ``name``,
       ``severity``, ``count`` (how many rows break it), ``detail``, and up to
       five ``examples``, each a list of column values

``id`` is the stable identifier, such as ``INV-11-exact``; ``invariant`` is the
label the text report prints, such as ``INV-11 exact``. An example value JSON
has no type for is written as a string, bytes in hexadecimal.

.. _cli--migrate:

``migrate``
~~~~~~~~~~~

Upgrades a database that gffbase 0.1 wrote (schema v1) in place, in one
transaction. Running it on an upgraded database does nothing.

.. docs-test: skip reason="needs a database gffbase 0.1 wrote"

.. code-block:: bash

   gffbase migrate old.duckdb
   gffbase migrate old.duckdb --coalesce

The migration adds tables and columns and changes no query result. ``FeatureDB``
runs it by itself when it opens a v1 database for writing. The read commands
open the database read-only and leave it at v1.

``--coalesce`` then fuses the rows that v1's ``create_unique`` split apart, so
that N features become one. That does change query results, which is why you have
to ask for it.

.. _cli--exit-statuses:

Exit statuses
-------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Status
     - Meaning
   * - 0
     - Success
   * - 1
     - The command could not do what you asked: an ID ``fetch`` did not find, a broken invariant in ``validate``, a file that cannot be read
   * - 2
     - Usage error: no command, an unknown flag, a bad argument
   * - 130
     - Interrupted with Ctrl-C

An error in your input prints one line on stderr. Set ``GFFBASE_TRACEBACK=1`` to
see the full Python traceback.
