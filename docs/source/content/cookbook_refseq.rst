.. _cookbook_refseq--ncbi-refseq-gff3-cookbook:

NCBI RefSeq GFF3 cookbook
=========================

RefSeq's GFF3 files have a few habits that matter when you query them:

- Sequences have accessions for names, ``NC_000011.10`` and not ``chr11``.
- A CDS is several lines that share one ``ID``, and so are alignments (``match``,
  ``cDNA_match``).
- ``Dbxref`` holds several cross-references, separated by commas.
- Each sequence has a ``region`` row that describes it. Genes have no ``Parent``.
- MANE transcripts are tagged ``MANE Select``, with a space, where GENCODE writes
  ``MANE_Select``.

The recipes run on the insulin gene as RefSeq's GRCh38.p14 annotation has it, with one of
its transcripts and some attributes left out to keep the lines short:

.. code-block:: python

   from pathlib import Path

   Path("refseq.gff3").write_text("""##gff-version 3
   NC_000011.10\tRefSeq\tregion\t1\t135086622\t.\t+\t.\tID=NC_000011.10:1..135086622;Name=11;chromosome=11;genome=chromosome
   NC_000011.10\tBestRefSeq\tgene\t2159779\t2161209\t.\t-\t.\tID=gene-INS;Dbxref=GeneID:3630,HGNC:HGNC:6081,MIM:176730;Name=INS;gbkey=Gene
   NC_000011.10\tBestRefSeq\tmRNA\t2159779\t2161209\t.\t-\t.\tID=rna-NM_000207.3;Parent=gene-INS;product=insulin%2C transcript variant 1;tag=MANE Select
   NC_000011.10\tBestRefSeq\texon\t2161168\t2161209\t.\t-\t.\tID=exon-NM_000207.3-1;Parent=rna-NM_000207.3
   NC_000011.10\tBestRefSeq\texon\t2160785\t2160988\t.\t-\t.\tID=exon-NM_000207.3-2;Parent=rna-NM_000207.3
   NC_000011.10\tBestRefSeq\texon\t2159779\t2159997\t.\t-\t.\tID=exon-NM_000207.3-3;Parent=rna-NM_000207.3
   NC_000011.10\tBestRefSeq\tCDS\t2160785\t2160971\t.\t-\t0\tID=cds-NP_000198.1;Parent=rna-NM_000207.3
   NC_000011.10\tBestRefSeq\tCDS\t2159852\t2159997\t.\t-\t2\tID=cds-NP_000198.1;Parent=rna-NM_000207.3
   """)

They work the same way on the whole file, ``GCF_000001405.40_GRCh38.p14_genomic.gff.gz``.
:doc:`Datasets <datasets>` has its URL and checksum.

.. _cookbook_refseq--1-ingest-a-refseq-genome-annotation:

1. Ingest
---------

With the default settings ``create_db`` raises ``DuplicateIDError`` on the CDS, as
gffutils does. ``merge_strategy="create_unique"`` keeps a feature for each line and
renames the repeats:

.. code-block:: python

   from gffbase import create_db

   db = create_db("refseq.gff3", "refseq.duckdb", merge_strategy="create_unique", force=True)
   print([cds.id for cds in db.features_of_type("CDS")])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['cds-NP_000198.1', 'cds-NP_000198.1_1']

``mode="strict"`` reads them as one feature with two segments, each with its own phase:

.. code-block:: python

   with create_db("refseq.gff3", ":memory:", mode="strict") as strict:
       cds = strict["cds-NP_000198.1"]
       print(cds.start, cds.end, [(s.start, s.end, s.frame) for s in cds.segments])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   2159852 2160971 [(2160785, 2160971, '0'), (2159852, 2159997, '2')]

:doc:`Compatibility & strict modes <modes>` compares the two.

.. _cookbook_refseq--2-convert-ncbi-seqids-to-ucsc-style-chromosomes:

2. Use chromosome names
-----------------------

The ``region`` rows map accessions to chromosome names:

.. code-block:: python

   accession = {
       region.attributes["chromosome"][0]: region.seqid
       for region in db.features_of_type("region")
       if region.attributes.get("genome") == ["chromosome"]
   }
   print(accession)

   for gene in db.region(seqid=accession["11"], start=2_160_000, end=2_170_000, featuretype="gene"):
       print(gene.id, gene.start, gene.end)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   {'11': 'NC_000011.10'}
   gene-INS 2159779 2161209

.. _cookbook_refseq--3-filter-on-gbkey-and-dbxref:

3. Filter by cross-reference
----------------------------

The ``attributes`` table has a row for each value, so each cross-reference is a row of its
own:

.. code-block:: python

   rows = db.execute("""
       SELECT f.id, a.value
       FROM features f
       JOIN attributes a ON a.feature_id = f.id
       WHERE f.featuretype = 'gene' AND a.key = 'Dbxref' AND a.value LIKE 'HGNC:%'
   """).fetchall()
   print(rows)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('gene-INS', 'HGNC:HGNC:6081')]

.. _cookbook_refseq--4-read-long-note-values-without-semicolon-corruption:

4. Read values with escaped characters
--------------------------------------

GFF3 writes a comma, semicolon or equals sign inside a value as ``%2C``, ``%3B`` or
``%3D``. gffbase decodes them when you read the attribute and encodes them again when you
write the feature:

.. code-block:: python

   transcript = db["rna-NM_000207.3"]
   print(transcript.attributes["product"])
   print(str(transcript).split("\t")[8])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['insulin, transcript variant 1']
   ID=rna-NM_000207.3;Parent=gene-INS;product=insulin%2C transcript variant 1;tag=MANE Select

.. _cookbook_refseq--5-one-row-per-sequence-the-region-records:

5. Count features per sequence
------------------------------

.. code-block:: python

   for seqid, n in db.execute(
       "SELECT seqid, count(*) FROM features GROUP BY seqid ORDER BY count(*) DESC LIMIT 5"
   ).fetchall():
       print(seqid, n)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   NC_000011.10 8

.. _cookbook_refseq--6-bulk-export-to-bed-for-downstream-tools:

6. Write the coding exons as BED
--------------------------------

BED starts count from 0, so subtract one:

.. code-block:: python

   with open("cds.bed", "w") as bed:
       for cds in db.features_of_type("CDS", order_by="start"):
           print(cds.seqid, cds.start - 1, cds.end, cds.id, 0, cds.strand, sep="\t", file=bed)

.. code-block:: bash

   cat cds.bed

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   NC_000011.10    2159851 2159997 cds-NP_000198.1_1       0       -
   NC_000011.10    2160784 2160971 cds-NP_000198.1 0       -

:doc:`Performance <performance>` has the time and memory that the whole annotation takes,
and :doc:`Tuning <tuning>` the settings that change them.
