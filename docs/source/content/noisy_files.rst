.. _noisy-files:

Noisy and non-standard files
============================

Annotation files often break the GFF3 specification. Gene predictors write GTF
without exon rows, browsers write one transcript ID on several contigs,
editors add a byte-order mark, and FlyBase ships its GFF as a tar archive.
GFFBase reads each of these the way it was meant, with the Rust parser and the
pure-Python fallback alike, and records what it did.

Everything on this page applies to ``mode="compat"``, the default. Where the
result differs from ``gffutils``, the difference is declared in
``tests/parity/deviations.toml`` and pinned by a test in
``tests/test_noisy_input.py``.

Where problems are reported
---------------------------

A line that breaks a rule but can still be used is kept and reported: after
``create_db``, ``db.warnings`` lists each problem with its kind, its message,
and its line number when the problem is on one line. A line that cannot be
used at all, because it is not valid UTF-8 or is binary, is skipped and
reported the same way. Under ``mode="strict"`` the same problems raise
``GFFFormatError`` instead, naming the line.

.. code-block:: python

   from pathlib import Path

   from gffbase import create_db

   Path("noisy.gff3").write_bytes(
       b"\xef\xbb\xbf##gff-version 3\n"                                  # a byte-order mark
       b"chr1\tsrc\tgene\t1\t900\t.\t+\t.\tID = g1 ; Name = x\n"            # spaces around =
       b'chr1\tsrc\tmRNA\t1\t900\t.\t+\t.\tID="t1";Parent=g1,\n'           # quotes, trailing comma
       b"chr1\tsrc\texon\t1\t50\t.\t+\t.\tID=e1;Parent=t1;Note=caf\xe9\n"   # Latin-1, not UTF-8
       b"chr1\tsrc\texon\t800\t900\t.\t+\t.\tID=e2;Parent=t1\n"
   )

   with create_db("noisy.gff3", ":memory:") as db:
       for w in db.warnings:
           print(w["line_no"], w["kind"], w["message"])
       # 2 InvalidAttribute attribute key is empty or contains a reserved character: "ID "
       # 3 InvalidAttribute GFF3 attribute value contains an unescaped quote: "ID=\"t1\""
       # 4 InvalidAttribute line is not valid UTF-8
       print([f.id for f in db.all_features()])   # ['g1', 't1', 'e2']: line 4 was skipped
       print(db["t1"].attributes["Parent"])       # ['g1', '']

Lines and bytes
---------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - In the file
     - What GFFBase does
   * - A UTF-8 byte-order mark
     - Ignored; it is not part of the first seqid (``gffutils`` reads
       ``﻿chr1``).
   * - Lines ending in a lone ``\r`` (classic Mac), or ``\r\n``
     - Every ``\n``, ``\r\n`` and ``\r`` ends a line.
   * - A line of only spaces or tabs
     - A blank line (``gffutils`` makes it a feature named after its spaces).
   * - A line holding a NUL byte
     - Binary data: reported and skipped. A file that is all binary raises
       ``EmptyInputError``.
   * - A line that is not valid UTF-8
     - Reported and skipped.
   * - A gzip file, whatever its name (``.gz``, ``.bgz``, none)
     - Recognized by its content; every member of a bgzip stream is read.
   * - A truncated or corrupt gzip file
     - ``GFFFormatError(kind="ReadError")``, naming the line where the input
       stops, in either mode: nothing after the damage can be read, and
       nothing is loaded.
   * - A tar archive holding one file (FlyBase's ``dmel-all-*.gff.gz``)
     - Read as the file it holds. An archive of several files is refused.

Column 9
--------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - In the file
     - What GFFBase does
   * - ``.`` as the whole column
     - No attributes (``gffutils`` reads a key named ``.``).
   * - ``ID = g1 ; Name = x``, with spaces around ``=``
     - The spaces separate, so ``ID`` is ``g1``. A value that is only a
       space (``Note=`` then one space) is still data.
   * - ``Parent=a,``, with a trailing comma
     - The value list is ``["a", ""]``, as ``gffutils`` reads it, but no edge
       is made to an empty parent.
   * - Quoted GFF3 values, ``ID="g1"``
     - Read as ``g1``, as ``gffutils`` reads them.

GTF from gene predictors and browsers
-------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - In the file
     - What GFFBase does
   * - CDS rows and no exon rows (AUGUSTUS without UTRs, GeneMark)
     - Transcripts and genes are inferred from the CDS rows. (``gffutils``
       infers from exons only, so every CDS stays an orphan.) A
       ``gtf_subfeature`` other than ``"exon"`` is used as given.
   * - A row with ``gene_id`` and no ``transcript_id``
     - Linked directly to its gene, and reported in ``db.warnings``.
   * - AUGUSTUS ``gene`` and ``transcript`` rows whose column 9 is a bare ID
       (``g1``, ``g1.t1``)
     - Read as that row's ``gene_id`` or ``transcript_id``, so the hierarchy
       holds together.
   * - An authored transcript with no ``gene_id``
     - Takes the gene its children name.
   * - One ``transcript_id`` on several contigs (UCSC ``knownGene``,
       ``ncbiRefSeq``)
     - Refused by default with ``SynthesisConflictError``;
       ``merge_strategy="create_unique"`` builds one parent per contig.
   * - ``gene_id "X"; transcript_id "X"`` (UCSC)
     - One inferred transcript ``X``, holding the children, and no gene
       level, under every ``merge_strategy``, as in ``gffutils``. No
       suffixed gene ``X_1`` is invented.

Identifiers
-----------

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - In the file
     - What GFFBase does
   * - The same ``ID`` on several lines (split CDS: RefSeq, MANE, GENCODE
       GFF3)
     - ``DuplicateIDError`` by default, naming both lines; choose a reading
       with ``merge_strategy`` (``create_unique`` renames, ``merge`` folds) or
       ``mode="strict"`` (one discontinuous feature).
   * - IDs that already end in ``_1``, ``_2`` (Liftoff's extra copies)
     - Renames and generated IDs skip names the file uses itself, where
       ``gffutils`` fails on a uniqueness constraint.

Tested on real files
--------------------

Besides the five human annotations the benchmarks use, nine files from other
sources are ingested and fully validated by ``tests/test_corpus_extended.py``:
Ensembl mouse (GFF3 and GTF), NCBI *E. coli*, FlyBase, WormBase (GFF3 and the
canonical GTF), UCSC ``knownGene`` and ``ncbiRefSeq``, and a T2T Liftoff
annotation. :doc:`datasets` says where each comes from.
