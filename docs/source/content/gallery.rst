.. _gallery--analysis-gallery:

Analysis gallery
================

Short analyses with their output. CI runs every example on this page. The
:doc:`usage gallery <usage_gallery>` covers each method, and the
:doc:`cookbooks <cookbooks>` work on whole-genome annotations.

They all use a small file that ships with gffbase, one gene with two transcripts:

.. code-block:: python

   import gffbase

   source = gffbase.example_filename("hierarchy.gff3")
   db = gffbase.create_db(source, "annotations.duckdb", force=True)

.. _gallery--extract-splice-sites:

Extract splice sites
--------------------

Splice-site models such as `Splam <https://khchao.com/splam/>`__ and
`OpenSpliceAI <https://khchao.com/OpenSpliceAI/>`__ train on the donor and acceptor of every intron. An intron
is the gap between two neighbouring exons of a transcript. The donor is at the end where transcription
enters it, so on the minus strand that is the end with the higher coordinate:

.. code-block:: python

   for tx in db.features_of_type("mRNA"):
       exons = sorted(db.children(tx.id, featuretype="exon"), key=lambda e: e.start)
       for left, right in zip(exons, exons[1:]):
           first, last = left.end + 1, right.start - 1  # the intron, 1-based
           donor, acceptor = (last, first) if tx.strand == "-" else (first, last)
           print(f"{tx.id}  donor {donor}  acceptor {acceptor}  intron {last - first + 1} bp")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   t1  donor 201  acceptor 499  intron 299 bp

``create_introns()`` and ``create_splice_sites()`` return the same places as features. On a whole genome, get
every exon in one query with ``db.children_batched(transcript_ids, featuretype="exon", format="arrow")``. Its
``anchor`` column has the transcript of each row. See :doc:`Machine learning workflows <cookbook_ml_workflows>`.

.. _gallery--pick-the-longest-isoform-per-gene:

Pick the longest isoform per gene
---------------------------------

``children_bp`` adds up the lengths of a feature's children, so with exons it gives the length of the
transcript without its introns:

.. code-block:: python

   for gene in db.features_of_type("gene"):
       isoforms = list(db.children(gene.id, featuretype="mRNA"))
       longest = max(isoforms, key=lambda t: db.children_bp(t, child_featuretype="exon"))
       span = db.children_bp(longest, child_featuretype="exon")
       print(f"{gene.id}: {longest.id} ({span} exonic bp of {len(isoforms)} isoforms)")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   g1: t1 (202 exonic bp of 2 isoforms)

The longest isoform is not always the one that matters. MANE Select is a transcript per gene that NCBI
and Ensembl chose: see :doc:`MANE <cookbook_mane>`.

.. _gallery--count-the-exons-per-transcript:

Count the exons per transcript
------------------------------

Transcripts with a single exon have no splice sites and are often handled separately. To see how many
there are:

.. code-block:: python

   from collections import Counter

   counts = Counter(
       len(list(db.children(t.id, featuretype="exon")))
       for t in db.features_of_type("mRNA")
   )
   for n_exons, n_tx in sorted(counts.items()):
       print(f"{n_exons} exon(s): {n_tx} transcript(s)")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   1 exon(s): 1 transcript(s)
   2 exon(s): 1 transcript(s)

.. _gallery--coding-fraction-per-transcript:

Coding fraction per transcript
------------------------------

The share of each transcript that is translated. A transcript without a CDS shows as 0%:

.. code-block:: python

   for tx in db.features_of_type("mRNA"):
       coding = db.children_bp(tx, child_featuretype="CDS")
       exonic = db.children_bp(tx, child_featuretype="exon")
       pct = 100 * coding / exonic if exonic else 0
       print(f"{tx.id}: {coding}/{exonic} bp coding ({pct:.0f}%)")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   t1: 162/202 bp coding (80%)
   t2: 0/201 bp coding (0%)

.. _gallery--hand-the-whole-annotation-to-pandas:

Hand the whole annotation to pandas
-----------------------------------

:doc:`to_table() <api>` takes the same filters as ``all_features()`` and returns an Arrow table or a pandas or
polars dataframe:

.. code-block:: python

   exons = db.to_table("exon", format="arrow")
   print(exons.num_rows, "exons;", exons.schema.names[:6])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   3 exons; ['id', 'seqid', 'source', 'featuretype', 'start', 'end']

``limit=`` keeps one region, and ``format="df"`` returns a pandas dataframe:

.. docs-test: pandas

.. code-block:: python

   region = db.to_table("exon", limit=("chr1", 100, 300), format="df")
   print(len(region), "exons in chr1:100-300")

.. _gallery--what-is-in-an-unfamiliar-annotation:

What is in an unfamiliar annotation?
------------------------------------

``gffbase stats`` counts the features of each type, names the sequences and says
how the database was built. Close the database first, so that another process can
open it:

.. code-block:: python

   db.close()

.. code-block:: bash

   gffbase stats annotations.duckdb

The :doc:`command line page <cli>` shows the output.

.. _gallery--where-to-go-next:

Where to go next
----------------

- :doc:`Cookbooks <cookbooks>` for GENCODE, RefSeq and MANE as a whole.
- :doc:`Machine learning workflows <cookbook_ml_workflows>` for PyTorch and Hugging Face.
- :doc:`Usage gallery <usage_gallery>` for an example of each method.
