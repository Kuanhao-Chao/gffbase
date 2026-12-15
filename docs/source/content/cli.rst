.. _cli--command-line:

Command line
============

Installing gffbase puts a ``gffbase`` command on your ``PATH``. It also works as
``python -m gffbase``, which is useful when several environments are in play and
you want to be certain which interpreter is answering.

.. code-block:: bash

   gffbase --version
   gffbase --help

.. _cli--compatibility-with-gffutils-cli:

Compatibility with ``gffutils-cli``
-----------------------------------

Argument names and output shapes follow ``gffutils-cli``, so a script written
against it keeps working. What differs is how much of it runs.

Of the twelve commands ``gffutils-cli`` defines, **five work**:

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
     - works, and ``--level`` is honoured
   * - ``parents``
     - works
     - works, and ``--level`` is honoured
   * - ``rmdups``
     - works, but prints its banner into the GFF
     - works; progress on stderr
   * - ``sanitize``
     - works
     - works
   * - ``fetch``
     - ``TypeError`` — its helper returns a path string that the command indexes as a database
     - works
   * - ``search``
     - ``AttributeError`` — calls ``db.attribute_search()``, which does not exist in gffutils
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
     - defined but never registered — unreachable
     - not provided
   * - ``convert``
     - defined but never registered
     - not provided
   * - —
     - —
     - ``stats`` (gffbase only)
   * - —
     - —
     - ``validate`` (gffbase only)
   * - —
     - —
     - ``migrate`` (gffbase only)

Three conventions hold throughout:

**Feature output goes to stdout; progress goes to stderr.** So
``gffbase rmdups in.gff > out.gff`` produces a valid file. (``gffutils-cli rmdups``
prints ``Removing duplicates from: …`` to stdout, into the middle of the GFF it
is writing.)

**A command that could not do what was asked says so in its exit status**, not
only in a message — ``fetch`` returns 1 when an id is missing, and
``validate --strict`` returns 1 on any violation.

**A command that only reads opens the database read-only.** ``fetch``,
``children``, ``parents``, ``region``, ``search``, ``stats`` and ``validate``
never change the file and do not lock other readers out, so any number of them
can run on one database at once. A schema v1 database opens in compatibility
mode, with a note on stderr, instead of being upgraded; ``gffbase migrate``
upgrades it.

----

.. _cli--building-a-database:

Building a database
-------------------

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

``--mode`` is the one flag worth understanding before a large run. ``compat``
accepts the specification violations real annotation files contain, because
that is what gffutils does and what most pipelines expect. ``strict`` rejects
them, and is also the only mode that fuses several lines sharing an ``ID`` into
one discontinuous feature.

.. _cli--querying:

Querying
--------

.. code-block:: bash

   # By ID. Exit status is 1 if any id was not found.
   gffbase fetch annotations.duckdb gene1,gene2

   # Descendants. Without --level, the whole subtree.
   gffbase children annotations.duckdb gene1
   gffbase children annotations.duckdb gene1 --level 1
   gffbase children annotations.duckdb gene1 --exclude exon,CDS
   gffbase children annotations.duckdb gene1 --exclude-self

   # Ancestors, same options.
   gffbase parents annotations.duckdb exon1

   # By position.
   gffbase region annotations.duckdb chr1:1000-2000
   gffbase region annotations.duckdb chr1:1000-2000 --featuretype exon
   gffbase region annotations.duckdb chr1:1000-2000 --completely-within

   # By attribute value, case-insensitively. SQL LIKE syntax, so % and _ are
   # wildcards; a bare string matches as a substring.
   gffbase search annotations.duckdb BRCA1
   gffbase search annotations.duckdb BRCA% --featuretype gene

Every one of these accepts a GFF or GTF file in place of a database, building
one in memory first. That is convenient for a one-off question and wasteful in
a loop — build the database once with ``gffbase create`` if you are going to ask
more than one.

.. _cli--rewriting-files:

Rewriting files
---------------

.. code-block:: bash

   # Collapse duplicate IDs.
   gffbase rmdups messy.gff3 > clean.gff3
   gffbase rmdups messy.gff3 --in-place

   # Order coordinates so start <= end, and stamp each record with its gene's id
   # under `gid` so a whole gene can be found with one grep.
   gffbase sanitize messy.gff3 > clean.gff3
   gffbase sanitize messy.gff3 --in-place

.. _cli--gffbase-only-commands:

gffbase-only commands
---------------------

.. _cli--stats:

``stats``
~~~~~~~~~

A summary of what is actually in a database: how many features, broken down by
type, across how many sequences, plus how the database was built.

.. code-block:: bash

   gffbase stats annotations.duckdb

.. docs-test: skip reason="console output, not Python"

.. code-block:: text

   database    chess.duckdb
   format      gff3
   mode        compat (validation=gffutils, on_error=raise)
   schema      v2
   index       R-tree

   features    2,761,061

   by featuretype
     exon         1,423,321   51.5%
     CDS          1,105,534   40.0%
     transcript     168,451    6.1%
     gene            63,755    2.3%

   sequences   316
     chr1, chr10, chr10_GL383545v1_alt, chr10_KI270824v1_alt, chr11, ...

A corpus holding discontinuous features reports those too — several input
lines sharing one ``ID``, fused under ``mode="strict"``. See
:doc:`Compatibility & strict modes <modes>`.

.. _cli--validate:

``validate``
~~~~~~~~~~~~

Runs the post-ingest invariants against an existing database. Each is a single
set-based query, so it is fast enough to run in CI.

.. code-block:: bash

   gffbase validate annotations.duckdb
   gffbase validate annotations.duckdb --level fast
   gffbase validate annotations.duckdb --strict
   gffbase validate annotations.duckdb --format json > report.json

Errors and warnings are reported separately because they mean different
things: an error is a broken invariant, a warning is something the data does
that is legal but suspect. **Only errors fail by default**; ``--strict`` fails on
warnings too, which is the form to use in CI.

Each invariant that held is an ``ok`` line on stdout. Each that did not is
printed once, on stderr, with how many rows break it and up to five of them,
and a summary line closes the run:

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
       ``severity``, ``count`` -- every offending row -- ``detail``, and up to
       five ``examples``, each a list of column values

``id`` is the stable identifier, such as ``INV-11-exact``; ``invariant`` is the
label the text report prints, such as ``INV-11 exact``. An example value JSON
has no type for is written as a string, bytes in hexadecimal.

.. _cli--migrate:

``migrate``
~~~~~~~~~~~

Upgrades a schema v1 database in place, in one transaction, idempotently.

.. code-block:: bash

   gffbase migrate old.duckdb
   gffbase migrate old.duckdb --coalesce

The migration proper is **structural**: it changes no query result, which is
what makes it safe to run unasked (and ``FeatureDB`` does run it automatically
when it opens a v1 database writable; the read commands, which open it
read-only, leave it at v1).

``--coalesce`` is a separate, opt-in second step that re-fuses the rows v1's
``create_unique`` split apart — turning what were N features into one. That
*does* change query results, so it only happens when you ask.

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
     - The command ran but could not do what was asked — a missing id in ``fetch``, a violation in ``validate``
   * - 2
     - Usage error: no command, an unknown flag, a bad argument
