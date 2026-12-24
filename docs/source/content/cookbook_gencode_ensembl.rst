.. _cookbook_gencode_ensembl--gencode-ensembl-gtf-cookbook:

GENCODE and Ensembl GTF cookbook
================================

GENCODE and Ensembl publish their annotations as GTF: genes, their transcripts, and the
exons, CDSs, UTRs and codons of each. The recipes run on an excerpt that ships with
gffbase, one gene of GENCODE v19 with four transcripts. They work the same way on a
whole release.

.. _cookbook_gencode_ensembl--1-ingest:

1. Ingest
---------

.. code-block:: python

   import gffbase

   source = gffbase.example_filename("gencode-v19.gtf")
   db = gffbase.create_db(source, "gencode.duckdb", force=True)
   print(db.fmt, {kind: db.count_features_of_type(kind) for kind in db.featuretypes()})

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   gtf {'exon': 16, 'gene': 1, 'transcript': 4}

For a whole release, pass the ``.gtf.gz`` file as it is. :doc:`Datasets <datasets>` has
the URL and checksum of GENCODE v49, which holds 6,068,892 features:

.. docs-test: corpus key="gencode-gtf"

.. code-block:: python

   import gffbase

   whole = gffbase.create_db(
       "gencode.v49.chr_patch_hapl_scaff.basic.annotation.gtf.gz", "v49.duckdb", force=True
   )
   print(f"{whole.count_features_of_type():,} features")
   whole.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   6,068,892 features

GENCODE writes a row for every gene and transcript. Files that hold only exons, such as
those of older Ensembl releases, don't. For those gffbase adds the missing genes and
transcripts from ``gene_id`` and ``transcript_id``, or from the attributes you name with
``gtf_gene_key`` and ``gtf_transcript_key``. To keep a file exactly as it is, pass
``disable_infer_genes=True`` and ``disable_infer_transcripts=True``.

.. _cookbook_gencode_ensembl--2-walk-a-single-genes-hierarchy:

2. Walk one gene
----------------

A gene's ID is its ``gene_id``, version included:

.. code-block:: python

   gene = db["ENSG00000223972.4"]
   print(gene.attributes["gene_name"][0], gene.seqid, gene.start, gene.end)

   for transcript in db.children(gene, featuretype="transcript"):
       exons = list(db.children(transcript, featuretype="exon"))
       print(f"  {transcript.id}  {transcript.start}-{transcript.end}  {len(exons)} exons")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   DDX11L1 chr1 11869 14412
     ENST00000456328.2  11869-14409  3 exons
     ENST00000515242.2  11872-14412  3 exons
     ENST00000518655.2  11874-14409  4 exons
     ENST00000450305.2  12010-13670  6 exons

If you have the accession without its version, look the ID up:

.. code-block:: python

   (gene_id,) = db.conn.execute(
       "SELECT id FROM features WHERE featuretype = 'gene' AND split_part(id, '.', 1) = ?",
       ["ENSG00000223972"],
   ).fetchone()
   assert gene_id == "ENSG00000223972.4"

.. _cookbook_gencode_ensembl--3-filter-by-attribute-eg-all-protein-coding-genes:

3. Filter by an attribute
-------------------------

The ``attributes`` table has a row for each value of each attribute. GENCODE calls a
gene's biotype ``gene_type``, and Ensembl calls it ``gene_biotype``:

.. code-block:: python

   rows = db.execute("""
       SELECT f.id, f.seqid, f.start, f."end"
       FROM features f
       JOIN attributes a ON a.feature_id = f.id
       WHERE f.featuretype = 'gene' AND a.key = 'gene_type' AND a.value = 'pseudogene'
   """).fetchall()
   print(rows)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('ENSG00000223972.4', 'chr1', 11869, 14412)]

.. _cookbook_gencode_ensembl--4-bed12-export-for-genome-browser-tracks:

4. Write a BED12 track
----------------------

.. code-block:: python

   with open("transcripts.bed", "w") as bed:
       for transcript in db.features_of_type("transcript", limit="chr1", order_by="start"):
           bed.write(db.bed12(transcript, name_field="transcript_id") + "\n")

.. code-block:: bash

   cat transcripts.bed

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   chr1    11868   14409   ENST00000456328.2       0       +       11869   14409   0,0,0   3       359,109,1189    0,744,1352
   chr1    11871   14412   ENST00000515242.2       0       +       11872   14412   0,0,0   3       356,109,1188    0,741,1353
   chr1    11873   14409   ENST00000518655.2       0       +       11874   14409   0,0,0   4       354,127,253,749 0,721,1529,1787
   chr1    12009   13670   ENST00000450305.2       0       +       12010   13670   0,0,0   6       48,49,85,78,154,218     0,169,603,965,1211,1443

None of these transcripts has a CDS, so the whole of each is drawn thick. As in gffutils,
``thickStart`` is then one more than ``chromStart``.

.. _cookbook_gencode_ensembl--5-bulk-extraction-into-pyarrow-the-ml-path:

5. Get the exons of many genes at once
--------------------------------------

.. code-block:: python

   gene_ids = [row[0] for row in db.execute(
       "SELECT id FROM features WHERE featuretype = 'gene'"
   ).fetchall()]
   exons = db.children_batched(gene_ids, featuretype="exon", format="arrow")
   print(exons.num_rows, "exons")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   16 exons

This is one query for any number of genes. :doc:`Machine learning workflows
<cookbook_ml_workflows>` takes it further, and :doc:`Performance <performance>` has the
timings on whole releases.
