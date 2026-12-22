.. _cookbook_mane--mane-matched-annotation-from-ncbi-and-ebi-cookbook:

MANE cookbook
=============

MANE (Matched Annotation from NCBI and EMBL-EBI) picks one transcript for each
protein-coding human gene and tags it ``MANE_Select``. A few genes have a second one,
tagged ``MANE_Plus_Clinical``, for variants that the first doesn't cover.

The recipes use MANE v1.5, a 10 MB download that takes about 10 seconds to ingest:

.. docs-test: skip reason="downloads 10 MB"

.. code-block:: bash

   curl -LO https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_1.5/MANE.GRCh38.v1.5.ensembl_genomic.gff.gz

Its SHA-256 is ``69089bbc84d1d3c3ce31c2ed3f85b6c3169fb8836d092a082623c59a43fd22ef``.
GENCODE uses the same tags, so the queries work on a GENCODE database too, where they
pick the MANE transcripts out of all the others.

.. _cookbook_mane--1-ingest-gencodeensembl-then-filter:

1. Ingest and filter by tag
---------------------------

MANE writes a CDS as several lines that share an ``ID``, so ``create_db`` needs to know
how to read them. ``create_unique`` keeps each line and renames the repeats, as gffutils
does.

.. docs-test: corpus key="mane"

.. code-block:: python

   from gffbase import create_db

   db = create_db(
       "MANE.GRCh38.v1.5.ensembl_genomic.gff.gz",
       "mane.duckdb",
       merge_strategy="create_unique",
       force=True,
   )

   labels = db.execute("""
       SELECT a.value, count(*)
       FROM features f
       JOIN attributes a ON a.feature_id = f.id
       WHERE f.featuretype = 'transcript'
         AND a.key = 'tag'
         AND a.value IN ('MANE_Select', 'MANE_Plus_Clinical')
       GROUP BY a.value
       ORDER BY a.value
   """).fetchall()
   for label, n in labels:
       print(f"{label}: {n:,}")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   MANE_Plus_Clinical: 74
   MANE_Select: 19,363

The ``attributes`` table has one row for each value of each attribute, so a transcript
with several tags has a row for each.

.. _cookbook_mane--2-combine-mane_select-and-mane_plus_clinical:

2. Find the genes with a second transcript
------------------------------------------

.. docs-test: corpus key="mane"

.. code-block:: python

   genes = db.execute("""
       SELECT name.value
       FROM features f
       JOIN attributes tag ON tag.feature_id = f.id
       JOIN attributes name ON name.feature_id = f.id
       WHERE f.featuretype = 'transcript'
         AND tag.key = 'tag' AND tag.value = 'MANE_Plus_Clinical'
         AND name.key = 'gene_name'
       ORDER BY name.value
   """).fetchall()
   print(len(genes), "transcripts, starting with", [name for (name,) in genes[:4]])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   74 transcripts, starting with ['ABCC8', 'BMP1', 'BRAF', 'CACNA1A']

.. _cookbook_mane--3-pull-the-mane-transcript-for-a-specific-gene:

3. Get one gene's transcript
----------------------------

Gene IDs carry a version, as in ``ENSG00000139618.19``. If you have a gene's name, look
the ID up first. ``db.conn`` is the DuckDB connection, which takes the values for ``?``:

.. docs-test: corpus key="mane"

.. code-block:: python

   (gene_id,) = db.conn.execute("""
       SELECT f.id
       FROM features f
       JOIN attributes a ON a.feature_id = f.id
       WHERE f.featuretype = 'gene' AND a.key = 'gene_name' AND a.value = ?
   """, ["BRCA2"]).fetchone()

   for transcript in db.children(gene_id, featuretype="transcript"):
       exons = list(db.children(transcript, featuretype="exon"))
       print(gene_id, transcript.id, transcript.attributes["Dbxref"], len(exons), "exons")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ENSG00000139618.19 ENST00000380152.8 ['RefSeq:NM_000059.4'] 27 exons

.. _cookbook_mane--4-get-every-exon-of-every-mane_select-transcript-vectorized:

4. Get every exon of every transcript
-------------------------------------

Pass all the transcript IDs to ``children_batched``. It runs one query, which takes
under a second here, and returns an Arrow table whose ``anchor`` column says which
transcript each exon answers:

.. docs-test: corpus key="mane"

.. code-block:: python

   import pyarrow.compute as pc

   ids = [row[0] for row in db.execute("""
       SELECT f.id
       FROM features f
       JOIN attributes a ON a.feature_id = f.id
       WHERE f.featuretype = 'transcript' AND a.key = 'tag' AND a.value = 'MANE_Select'
   """).fetchall()]

   exons = db.children_batched(ids, featuretype="exon", format="arrow")
   print(f"{exons.num_rows:,} exons in {len(ids):,} transcripts")

   counts = pc.value_counts(exons.column("anchor")).to_pylist()
   longest = max(counts, key=lambda row: row["counts"])
   name = db[longest["values"]].attributes["gene_name"][0]
   print(f"{name} has the most, {longest['counts']}")
   print(f"{sum(row['counts'] == 1 for row in counts):,} transcripts have one exon")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   203,083 exons in 19,363 transcripts
   TTN has the most, 363
   1,122 transcripts have one exon

.. _cookbook_mane--5-build-a-mane-only-sub-database-for-downstream-tooling:

5. Save the MANE transcripts of a larger annotation
---------------------------------------------------

To take the MANE Select transcripts out of GENCODE, write them and everything below
them to a GFF3 file, and build a database from that. The same code works on any set of
genes:

.. docs-test: corpus key="mane"

.. code-block:: python

   from gffbase import GFFWriter

   keep = ["ENST00000380152.8", "ENST00000357654.9"]        # BRCA2 and BRCA1

   writer = GFFWriter("subset.gff3")
   for transcript_id in keep:
       writer.write_rec(next(db.parents(transcript_id, featuretype="gene")))
       writer.write_rec(db[transcript_id])
       writer.write_recs(db.children(transcript_id))
   writer.close()

   subset = create_db("subset.gff3", "subset.duckdb", merge_strategy="create_unique", force=True)
   print(subset.count_features_of_type("gene"), "genes,", subset.count_features_of_type("exon"), "exons")
   subset.close()
   db.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   2 genes, 50 exons
