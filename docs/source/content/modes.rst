.. _modes--compatibility-strict-modes:

Compatibility & strict modes
============================

Annotation files from every major source break the GFF3 specification
somewhere, so a tool that reads them has to decide what to do about it.
GFFBase lets you decide, with ``mode=``:

.. code-block:: python

   import gffbase
   from gffbase import create_db

   path = gffbase.example_filename("hierarchy.gff3")

   create_db(path, "hierarchy_compat.duckdb", force=True, mode="compat").close()   # the default
   create_db(path, "hierarchy_strict.duckdb", force=True, mode="strict").close()

----

.. _modes--the-two-axes-underneath:

The two axes underneath
-----------------------

``mode=`` is a shorthand for two independent settings:

.. list-table::
   :header-rows: 1
   :widths: 34 33 33

   * - Setting
     - Values
     - Question it answers
   * - ``validation``
     - ``"gffutils"``, ``"ncbi"``
     - Which rules decide what a valid line is?
   * - ``on_error``
     - ``"raise"``, ``"warn"``
     - What happens to a line that breaks them?

The two modes are presets of the pair:

.. list-table::
   :header-rows: 1
   :widths: 25 25 25 25

   * - Mode
     - ``validation``
     - ``on_error``
     - Behaviour
   * - ``compat`` *(default)*
     - ``gffutils``
     - ``raise`` (moot)
     - The GFF3 rules are still checked, but a line that breaks one is kept and a warning recorded for it in ``warnings``. The ``gffutils`` rules reject nothing, so ``on_error`` has nothing to act on; a line that cannot be parsed at all is skipped and recorded in ``warnings``.
   * - ``strict``
     - ``ncbi``
     - ``raise``
     - The rules under :ref:`modes--what-the-parser-enforces`. A line that breaks one stops the ingest with a ``GFFFormatError`` naming the line.

You can set the two directly when neither preset fits. Here is a file that
breaks the specification: its CDS has no phase, which GFF3 requires.

.. code-block:: python

   from pathlib import Path

   Path("messy.gff3").write_text("""\
   ##gff-version 3
   chr1\tsrc\tgene\t1\t100\t.\t+\t.\tID=g1
   chr1\tsrc\tCDS\t1\t50\t.\t+\t.\tID=c1;Parent=g1
   """)

.. code-block:: python

   # Apply the strict NCBI rules, but record violations instead of stopping.
   audited = create_db("messy.gff3", "audit.duckdb", force=True,
                       validation="ncbi", on_error="warn")

   for w in audited.warnings:
       print(w["line_no"], w["kind"], w["message"])
   # 3 InvalidPhase CDS row missing required phase (must be 0, 1, or 2)

   print([f.id for f in audited.all_features()])   # ['g1']: the CDS was left out

   audited.close()

Use ``on_error="warn"`` to audit a file rather than trust it: the ingest
finishes without the lines that broke the rules, and ``warnings`` lists each
one.

----

.. _modes--why-compat-is-the-default:

Why ``compat`` is the default
-----------------------------

``gffutils`` reads these files, and GFFBase is meant to replace it without
changing results. A default that rejected input ``gffutils`` accepted would
break ported scripts on the first run, and the failure would look like a
GFFBase bug rather than a property of the data.

GFFBase packages the 28 annotation files ``gffutils`` tests itself with, and
``gffbase.example_filename()`` finds them by name. Under ``compat`` all 28
load, five of them once ``merge_strategy`` says what to do with their repeated
IDs. Under ``strict`` nine do not, among them FlyBase's ``FBgn0031208.gff``,
whose column 9 does not survive a strict reading.

----

.. _modes--discontinuous-features-the-case-that-actually-matters:

Discontinuous features
----------------------

A CDS split across several lines repeats one ``ID=`` on each. NCBI RefSeq,
MANE and GENCODE's GFF3 all do this, and it is where the two modes most often
give different databases. This file has a CDS in three parts:

.. code-block:: python

   Path("split_cds.gff3").write_text(
       "##gff-version 3\n"
       "chr1\tsrc\tmRNA\t100\t900\t.\t+\t.\tID=rna-1\n"
       "chr1\tsrc\tCDS\t100\t200\t.\t+\t0\tID=cds-NP_001;Parent=rna-1\n"
       "chr1\tsrc\tCDS\t400\t500\t.\t+\t1\tID=cds-NP_001;Parent=rna-1\n"
       "chr1\tsrc\tCDS\t800\t900\t.\t+\t2\tID=cds-NP_001;Parent=rna-1\n"
   )

``mode="compat"``
^^^^^^^^^^^^^^^^^

A repeated ``ID`` is a duplicate, resolved by ``merge_strategy`` as in
``gffutils``. The default, ``"error"``, raises ``DuplicateIDError``. With
``merge_strategy="create_unique"`` each line becomes a feature of its own,
renamed the way ``gffutils`` renames them, which is what a ported script
expects:

.. code-block:: python

   with create_db("split_cds.gff3", "renamed.duckdb", force=True,
                  merge_strategy="create_unique") as db:
       print([f.id for f in db.features_of_type("CDS")])
       # ['cds-NP_001', 'cds-NP_001_1', 'cds-NP_001_2']

``mode="strict"``
^^^^^^^^^^^^^^^^^

The three lines become one discontinuous feature with three segments, stored
in the ``segments`` table, which is what the GFF3 specification describes:
``covered_length`` sums the segments, ``region()`` decides overlap segment by
segment rather than by the span from first to last, and ``to_lines()`` writes
the three input lines back out.

.. code-block:: python

   with create_db("split_cds.gff3", "fused.duckdb", force=True, mode="strict") as db:
       cds = db["cds-NP_001"]
       print(len(cds.segments))       # 3
       print(cds.covered_length)      # 303: the three segments, not 900 - 100 + 1
       print(list(db.region("chr1:250-350", featuretype="CDS")))   # []: the gap between segments

See :doc:`schema_v2` for how segments are stored.

.. warning::

   ``merge_strategy`` defaults to ``"error"``, as in ``gffutils``, which
   raises on these same files. To read RefSeq or MANE, choose a reading:
   ``merge_strategy="create_unique"`` for one feature per line, or
   ``mode="strict"`` for one feature per ID. The default raises because both
   readings are defensible, and a silent choice would give you a whole-genome
   answer nobody picked.

.. _modes--conflicting-gtf-parent-identifiers:

Conflicting GTF parent identifiers
----------------------------------

A GTF can reuse one ``gene_id`` or ``transcript_id`` on different sequences or
strands. One inferred parent cannot represent those children: putting it on
one of the sequences, with a span covering all of them, would invent a
hierarchy the file does not have. So GFFBase raises
``SynthesisConflictError`` by default, in both modes.

``merge_strategy="create_unique"`` asks for a split instead. The first group
of children, by file order, keeps the parent ID, and each later
``(seqid, strand)`` group gets a numbered suffix that collides with nothing.
The children's attributes are not rewritten; the edges, and a record in
``id_conflicts``, say which inferred parent each group belongs to.

.. code-block:: python

   gtf = (
       'chr1\tsrc\texon\t1\t10\t.\t+\t.\tgene_id "G"; transcript_id "T1";\n'
       'chr2\tsrc\texon\t1\t10\t.\t+\t.\tgene_id "G"; transcript_id "T2";\n'
   )
   with create_db(gtf, ":memory:", from_string=True, merge_strategy="create_unique") as db:
       print([(g.id, g.seqid) for g in db.features_of_type("gene")])
       # [('G', 'chr1'), ('G_1', 'chr2')]

----

.. _modes--what-the-parser-enforces:

What the parser enforces
------------------------

The Rust parser and the pure-Python fallback check the same rules. ``kind`` is
the name a broken rule has in ``warnings`` and in ``GFFFormatError``:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - ``kind``
     - The rule
   * - ``TooFewFields``, ``TooManyFields``
     - A line has nine columns, separated by tabs.
   * - ``EmptySeqid``, ``EmptyFeaturetype``
     - Columns 1 and 3 have a value.
   * - ``InvalidFeaturetype``
     - Column 3 has no whitespace.
   * - ``InvalidCoordinate``
     - ``start`` and ``end`` are whole numbers from 1, and ``start`` is not past ``end``. A ``.`` breaks this rule.
   * - ``InvalidScore``
     - ``score`` is a finite number, ``.`` or empty.
   * - ``InvalidStrand``
     - ``strand`` is ``+``, ``-``, ``?`` or ``.``.
   * - ``InvalidPhase``
     - ``phase`` is ``0``, ``1``, ``2`` or ``.``, and a CDS has a number.
   * - ``InvalidAttribute``
     - GFF3: column 9 is ``key=value`` pairs with ``;`` between them, no empty pair, and valid ``%`` escapes. GTF: each key has a value, in quotes if it holds a space.
   * - ``ReadError``
     - The file could be read to its end. This one is raised whatever the settings.

Some errors pass both settings, among them an unescaped space in ``seqid`` and
an unescaped ``=`` inside an attribute value.

Under ``validation="ncbi"`` a line that breaks a rule is rejected; under
``"gffutils"`` it is kept and a warning recorded. Either way you get the line
number, the ``kind`` and a message:

.. code-block:: python

   try:
       create_db("messy.gff3", "strict.duckdb", force=True, mode="strict")
   except gffbase.GFFFormatError as exc:
       print(exc.line_no, exc.kind, exc.message)
   # 3 InvalidPhase CDS row missing required phase (must be 0, 1, or 2)

----

.. _modes--how-the-mode-is-recorded:

How the mode is recorded
------------------------

The settings a database was built with are written into its ``meta`` table
and read back when you open it, so a script that reopens a database does not
have to be told how it was made:

.. code-block:: python

   from gffbase import FeatureDB

   with FeatureDB("audit.duckdb") as reopened:
       print(reopened.mode)         # 'compat'
       print(reopened.validation)   # 'ncbi', as it was built
       print(reopened.on_error)     # 'warn'

The mode also sets the ``source`` field of derived features (introns, splice
sites, and a GTF's inferred genes and transcripts): ``gffutils_derived`` under
``compat`` and ``gffbase_derived`` under ``strict``. A ported script that
filters on ``source == "gffutils_derived"`` therefore finds what it found under
``gffutils``. (Before 0.2.1, inferred GTF parents were ``gffbase_derived`` in
both modes.)
