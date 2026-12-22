.. _usage_gallery--usage-gallery-every-public-method-copy-pasteable:

Usage gallery
=============

An example of every public method, by task. They run in order, on a file that ships with
gffbase: the FlyBase gene ``FBgn0031208`` with its two transcripts, and two made-up genes.
Each one shows what it prints. For whole workflows see the :doc:`cookbooks <cookbooks>`,
and for every argument the :doc:`API reference <api>`.

.. _usage_gallery--1-database-initialization:

1. Building and opening a database
----------------------------------

.. _usage_gallery--11-create-a-database-from-a-file-most-common:

1.1 From a file
~~~~~~~~~~~~~~~

GFF3 or GTF, plain or gzipped. gffbase recognizes both from the file's content.

.. code-block:: python

   import gffbase
   from gffbase import FeatureDB, create_db

   source = gffbase.example_filename("FBgn0031208.gff")
   db = create_db(source, "annotation.duckdb", force=True)     # force: replace an old one
   print(db.fmt, db.count_features_of_type())
   db.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   gff3 27

.. _usage_gallery--12-in-memory-database-no-disk-artifact:

1.2 In memory
~~~~~~~~~~~~~

Nothing is written to disk, and the database is gone when you close it.

.. code-block:: python

   with create_db(source, ":memory:") as temporary:
       print(temporary.count_features_of_type("exon"))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   6

.. _usage_gallery--13-re-open-an-existing-database:

1.3 Open a database again
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   with FeatureDB("annotation.duckdb", read_only=True) as reader:
       print(list(reader.seqids()), reader.read_only, reader.closed)

   db = FeatureDB("annotation.duckdb")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['chr2L'] True False

Any number of read-only handles can share a file. See :doc:`Connections & concurrency <connections>`.

.. _usage_gallery--14-ingest-from-a-string-instead-of-a-file:

1.4 From a string
~~~~~~~~~~~~~~~~~

.. code-block:: python

   text = (
       "chr1\trs\tgene\t1\t1000\t.\t+\t.\tID=g1\n"
       "chr1\trs\texon\t100\t200\t.\t+\t.\tID=e1;Parent=g1\n"
   )
   with create_db(text, ":memory:", from_string=True) as small:
       print([child.id for child in small.children("g1")])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['e1']

.. _usage_gallery--15-tune-ingest-with-max_depth-and-parallel-threads:

1.5 Change features on the way in, and tune ingest
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``transform`` is called with each feature. Return it, changed or not, or ``False`` to leave
it out. ``pragmas`` are DuckDB settings for the ingest; :doc:`tuning` explains which ones
matter.

.. code-block:: python

   def keep_real_genes(feature):
       if feature.id and feature.id.startswith("Fk_"):
           return False
       feature.source = feature.source.lower()
       return feature

   with create_db(source, ":memory:", transform=keep_real_genes, pragmas={"threads": 2}) as real:
       print(real.count_features_of_type("gene"), real["FBgn0031208"].source)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   3 flybase

gffbase stores the links between a feature and its descendants down to 8 levels and works
out deeper ones when you ask. ``ingest.from_file`` can store more, and returns the DuckDB
connection with a summary:

.. code-block:: python

   from gffbase import ingest

   con, stats = ingest.from_file(source, dbfn=":memory:", max_depth=16)
   print(stats.n_features_raw, "features,", stats.n_closure_rows, "links")
   con.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   27 features, 41 links

.. _usage_gallery--16-compat-vs-strict:

1.6 ``compat`` and ``strict``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The default mode reads what gffutils reads, violations of the specification included.
``mode="strict"`` rejects them:

.. code-block:: python

   from gffbase import GFFFormatError

   bad = "chr1\trs\tCDS\t1\t90\t.\t+\t7\tID=c1\n"       # a phase must be 0, 1 or 2

   with create_db(bad, ":memory:", from_string=True) as lenient:
       print(lenient["c1"].frame)

   try:
       create_db(bad, ":memory:", from_string=True, mode="strict")
   except GFFFormatError as error:
       print(error.line_no, error.kind)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   7
   1 InvalidPhase

:doc:`Compatibility & strict modes <modes>` has the details, and :ref:`section 6.7
<usage_gallery--67-discontinuous-multipart-features>` shows what strict mode does with
lines that share an ID.

.. _usage_gallery--2-standard-relational-queries:

2. Features and their relations
-------------------------------

.. _usage_gallery--21-children-walk-down-the-hierarchy:

2.1 ``children()``: down the hierarchy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   print([t.id for t in db.children("FBgn0031208", level=1, featuretype="mRNA")])
   print(len(list(db.children("FBgn0031208"))), "descendants at any level")

   exons = db.children("FBtr0300689", featuretype="exon", order_by="start")
   print([(exon.start, exon.end) for exon in exons])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['FBtr0300689', 'FBtr0300690']
   16 descendants at any level
   [(7529, 8116), (8193, 9484)]

.. _usage_gallery--22-parents-walk-up-the-hierarchy:

2.2 ``parents()``: up the hierarchy
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   print([(f.id, f.featuretype) for f in db.parents("FBgn0031208:3", order_by="featuretype")])
   print(next(db.parents("FBgn0031208:3", level=1)).id)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('FBgn0031208', 'gene'), ('FBtr0300689', 'mRNA')]
   FBtr0300689

.. _usage_gallery--23-features_of_type-every-feature-of-a-kind:

2.3 ``features_of_type()`` and ``all_features()``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   print([(gene.id, gene.start) for gene in db.features_of_type("gene", order_by="start")])

   print([f.id for f in db.features_of_type(["mRNA", "protein"], limit="chr2L:1-9999")])

   last = next(db.all_features(order_by="end", reverse=True))
   print(last.id, last.end)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('FBgn0031208', 7529), ('Fk_gene_1', 10000), ('Fk_gene_2', 11500)]
   ['FBtr0300689', 'FBtr0300690', 'FBpp0289914', 'FBpp0289913']
   Fk_gene_2 12500

``limit`` keeps the features that overlap a region, and ``strand`` those on one strand.
``db.method()`` is another name for ``all_features()``, as in gffutils.

.. _usage_gallery--24-random-access-by-id:

2.4 One feature by ID, and counts
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from gffbase import FeatureNotFoundError

   gene = db["FBgn0031208"]
   print("FBgn0031208" in db, "missing" in db)
   try:
       db["missing"]
   except FeatureNotFoundError as error:
       print("not found:", error.feature_id)

   print({kind: db.count_features_of_type(kind) for kind in db.featuretypes()})

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   True False
   not found: missing
   {'CDS': 5, 'exon': 6, 'five_prime_UTR': 1, 'gene': 3, 'intron': 3, 'mRNA': 4, 'pcr_product': 1, 'protein': 2, 'three_prime_UTR': 2}

.. _usage_gallery--25-attribute_search:

2.5 ``attribute_search()``: text in any attribute
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The search ignores case. ``%`` and ``_`` are wildcards, as in SQL's ``LIKE``.

.. code-block:: python

   print([f.id for f in db.attribute_search("strongly supported", featuretype="mRNA")])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['FBtr0300689']

.. _usage_gallery--3-spatial-queries:

3. Regions
----------

.. _usage_gallery--31-region-overlap-query:

3.1 ``region()``: what overlaps an interval
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Coordinates count from 1 and include both ends, as in GFF.

.. code-block:: python

   print([f.featuretype for f in db.region("chr2L:7529-7600")])

   exons = db.region(seqid="chr2L", start=8000, end=8300, featuretype="exon", strand="+")
   print([(exon.start, exon.end) for exon in exons])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['gene', 'mRNA', 'mRNA', 'exon', 'five_prime_UTR']
   [(7529, 8116), (8193, 9484), (8193, 8589)]

.. _usage_gallery--32-completely_withintrue-strict-containment:

3.2 What lies inside an interval
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   inside = db.region("chr2L:8000-8700", completely_within=True)
   print([(f.featuretype, f.start, f.end) for f in inside])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('intron', 8117, 8192), ('intron', 8117, 8192), ('CDS', 8193, 8589), ('CDS', 8193, 8610), ('exon', 8193, 8589), ('pcr_product', 8272, 8589), ('intron', 8590, 8667)]

.. _usage_gallery--33-region-from-a-feature-object-re-use-coords:

3.3 What overlaps a feature
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   intron = next(db.features_of_type("intron", order_by="start"))
   print([f.id for f in db.region(intron, featuretype="mRNA")])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['FBtr0300689', 'FBtr0300690']

.. _usage_gallery--4-feature-object-fields-attributes-mutation-export:

4. The ``Feature`` object
-------------------------

.. _usage_gallery--41-standard-fields:

4.1 Columns
~~~~~~~~~~~

.. code-block:: python

   print(gene.seqid, gene.source, gene.featuretype, gene.start, gene.end)
   print(gene.score, gene.strand, gene.frame, len(gene))
   print(gene.chrom, gene.stop)                       # other names for seqid and end

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   chr2L FlyBase gene 7529 9484
   . + . 1956
   chr2L 9484

.. _usage_gallery--42-dynamic-attributes-col-9:

4.2 Attributes
~~~~~~~~~~~~~~

Every value is a list, because GFF3 allows several values for one key.

.. code-block:: python

   print(gene.attributes["Name"])
   print(gene.attributes["Dbxref"][:2])
   print(gene.attributes.get("Note", []))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['CG11023']
   ['FlyBase:FBan0011023', 'FlyBase_Annotation_IDs:CG11023']
   []

.. _usage_gallery--43-mutate-write-back:

4.3 Change a feature and save it
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A change stays in memory until you write it with ``update()``:

.. code-block:: python

   gene.attributes["reviewed"] = ["yes"]
   db.update([gene], merge_strategy="replace")
   print(db["FBgn0031208"].attributes["reviewed"])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['yes']

.. _usage_gallery--44-export-to-a-gffgtf-line:

4.4 Write a feature as a line
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   exon = db["FBgn0031208:3"]
   print(str(exon))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   chr2L   FlyBase exon    8193    9484    .       +       .       ID=FBgn0031208:3;Name=CG11023:3;Parent=FBtr0300689

.. _usage_gallery--45-sequence-extraction-fasta:

4.5 Get its sequence
~~~~~~~~~~~~~~~~~~~~

``sequence()`` takes the path of a FASTA file (with ``pip install "gffbase[fasta]"``) or
anything that works as ``fasta[seqid][start:end]``. It returns the reverse complement for a
feature on the minus strand; pass ``use_strand=False`` to leave it as it is.

.. code-block:: python

   genome = {"chr2L": "ACGTTGCA" * 2000}               # made up
   print(exon.sequence(genome)[:12], len(exon.sequence(genome)))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ACGTTGCAACGT 1292

.. _usage_gallery--46-dict-shape-representation-for-downstream-tools:

4.6 Turn it into JSON
~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   import json

   print(json.dumps({"id": exon.id, "start": exon.start, "attributes": dict(exon.attributes)}))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   {"id": "FBgn0031208:3", "start": 8193, "attributes": {"ID": ["FBgn0031208:3"], "Name": ["CG11023:3"], "Parent": ["FBtr0300689"]}}

.. _usage_gallery--5-vectorized-ml-api-the-ones-that-make-gffbase-fast:

5. Tables: many features in one query
-------------------------------------

These methods run one query however many IDs or regions you pass, and return a
``pyarrow.Table``. ``format="df"`` returns a pandas dataframe and ``format="polars"`` a
polars one.

.. _usage_gallery--51-children_batched-pyarrow:

5.1 ``children_batched()``
~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   transcripts = ["FBtr0300689", "FBtr0300690"]
   table = db.children_batched(transcripts, featuretype="exon")
   print(table.column_names)

   table = table.sort_by([("anchor", "ascending"), ("start", "ascending")])
   print(table.select(["anchor", "descendant_id", "start"]).to_pylist()[:2])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['anchor', 'descendant_id', 'seqid', 'source', 'featuretype', 'start', 'end', 'score', 'strand', 'frame', 'file_order', 'depth']
   [{'anchor': 'FBtr0300689', 'descendant_id': 'exon_1', 'start': 7529}, {'anchor': 'FBtr0300689', 'descendant_id': 'FBgn0031208:3', 'start': 8193}]

``anchor`` is the ID you asked about, and ``descendant_id`` the ID of the feature found. The
rows come in no particular order, so sort them if the order matters.

.. _usage_gallery--52-children_batched-pandas:

5.2 As a pandas dataframe
~~~~~~~~~~~~~~~~~~~~~~~~~

.. docs-test: pandas

.. code-block:: python

   frame = db.children_batched(transcripts, featuretype="exon", format="df")
   print(frame.groupby("anchor").size().to_dict())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   {'FBtr0300689': 2, 'FBtr0300690': 3}

.. _usage_gallery--53-children_batched-polars:

5.3 As a polars dataframe
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   frame = db.children_batched(transcripts, featuretype="exon", format="polars")
   print(sorted(frame.group_by("anchor").len().rows()))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('FBtr0300689', 2), ('FBtr0300690', 3)]

.. _usage_gallery--54-parents_batched-symmetric-upward-walk:

5.4 ``parents_batched()``
~~~~~~~~~~~~~~~~~~~~~~~~~

The columns are the same. Here ``descendant_id`` holds the ancestor.

.. code-block:: python

   table = db.parents_batched(["FBgn0031208:3", "FBgn0031208:4"], featuretype="mRNA")
   print(sorted(table.select(["anchor", "descendant_id"]).to_pylist(), key=str))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [{'anchor': 'FBgn0031208:3', 'descendant_id': 'FBtr0300689'}, {'anchor': 'FBgn0031208:4', 'descendant_id': 'FBtr0300690'}]

.. _usage_gallery--55-region_batched-bulk-spatial-overlap:

5.5 ``region_batched()``
~~~~~~~~~~~~~~~~~~~~~~~~

``query_idx`` is the position of the region in your list.

.. code-block:: python

   regions = [("chr2L", 7600, 7700), ("chr2L", 8500, 8700), ("chr2L", 1, 10)]
   table = db.region_batched(regions, featuretype="CDS")
   print(table.column("query_idx").to_pylist())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [0, 1, 1, 1]

.. _usage_gallery--56-region_batched-completely_within-flag:

5.6 Only what lies inside each region
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   table = db.region_batched(regions, featuretype="intron", completely_within=True)
   print(table.num_rows)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   1

.. _usage_gallery--57-to_table:

5.7 ``to_table()``: a whole feature type
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It takes the filters of ``all_features()``. Without a feature type you get everything.

.. code-block:: python

   table = db.to_table("mRNA", order_by="id")
   print(table.select(["id", "start", "end"]).to_pylist()[:2])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [{'id': 'FBtr0300689', 'start': 7529, 'end': 9484}, {'id': 'FBtr0300690', 'start': 7529, 'end': 9484}]

.. _usage_gallery--6-synthesis-convenience-methods:

6. Deriving features
--------------------

.. _usage_gallery--61-interfeatures-derive-intergenic-regions:

6.1 ``interfeatures()``: the gaps between features
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   genes = db.features_of_type("gene", order_by=["seqid", "start"])
   for gap in db.interfeatures(genes, new_featuretype="intergenic"):
       print(gap.seqid, gap.start, gap.end)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   chr2L 9485 9999
   chr2L 11001 11499

.. _usage_gallery--62-merge-merge_all-collapse-overlapping-features:

6.2 ``merge()`` and ``merge_all()``: join overlapping features
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   exons = db.children("FBgn0031208", featuretype="exon", order_by="start")
   for merged in db.merge(exons):
       print(merged.start, merged.end, len(merged.children))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   7529 8116 0
   8193 9484 3

``merge_criteria`` sets which features may join, from the functions in
``gffbase.merge_criteria``. ``merge_all()`` merges the whole database, writes the merged
features to it and returns them. By default the originals stay; ``exclude_components=True``
deletes them.

.. code-block:: python

   with create_db(source, ":memory:") as copy:
       merged = copy.merge_all(featuretypes_groups=("exon",), exclude_components=True)
       print(len(merged), copy.count_features_of_type("exon"))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   1 4

.. _usage_gallery--63-create_introns-create_splice_sites:

6.3 ``create_introns()`` and ``create_splice_sites()``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Introns are worked out for each transcript. Splice sites are the two bases at each end of an
intron. Neither is saved; pass the result to ``db.update()`` to keep it.

.. code-block:: python

   print([(i.start, i.end) for i in db.create_introns()])
   for site in list(db.create_splice_sites())[:2]:
       print(site.featuretype, site.start, site.end)
   print(db.derived_source)                           # the source column of derived features

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [(8117, 8192), (8117, 8192), (8590, 8667)]
   five_prime_cis_splice_site 8117 8118
   five_prime_cis_splice_site 8117 8118
   gffutils_derived

.. _usage_gallery--64-bed12-ucsc-track-export:

6.4 ``bed12()``: a line for a genome browser
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The CDS is drawn thick. ``thin_featuretype`` names the UTRs instead, for files that have no
CDS rows.

.. code-block:: python

   print(db.bed12("FBtr0300689", name_field="Name").split("\t"))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['chr2L', '7528', '9484', 'CG11023-RB', '0', '+', '7679', '8610', '0,0,0', '2', '588,1292', '0,664']

.. _usage_gallery--65-children_bp-total-length-of-nested-children:

6.5 ``children_bp()``: the summed length of children
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``merge=True`` counts bases that several children share once.

.. code-block:: python

   print(db.children_bp("FBgn0031208", child_featuretype="exon"))
   print(db.children_bp("FBgn0031208", child_featuretype="exon", merge=True))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   3094
   1880

.. _usage_gallery--66-iter_by_parent_childs-yield-each-parent-its-children:

6.6 ``iter_by_parent_childs()``: each feature with its children
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   for gene, *children in db.iter_by_parent_childs(featuretype="gene"):
       print(gene.id, len(children))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   Fk_gene_1 3
   Fk_gene_2 2
   FBgn0031208 16

.. _usage_gallery--67-discontinuous-multipart-features:

6.7 Features written on several lines
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

With ``mode="strict"``, lines that share an ``ID`` become one feature with a segment for each
line. RefSeq and MANE write a CDS that way.

.. code-block:: python

   cds = (
       "chr1\trs\tmRNA\t100\t580\t.\t+\t.\tID=t1\n"
       "chr1\trs\tCDS\t100\t200\t.\t+\t0\tID=cds1;Parent=t1\n"
       "chr1\trs\tCDS\t500\t580\t.\t+\t1\tID=cds1;Parent=t1\n"
   )
   strict = create_db(cds, ":memory:", from_string=True, mode="strict")
   feature = strict["cds1"]
   print(feature.start, feature.end, len(feature), feature.covered_length)
   print([(s.start, s.end, s.frame) for s in feature.segments])
   print(len(feature.to_lines()), "lines")

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   100 580 481 182
   [(100, 200, '0'), (500, 580, '1')]
   2 lines

``len()`` covers the whole span and ``covered_length`` leaves the gaps out. A feature from one
line has one segment, so code that loops over ``segments`` works for both. The batched
methods return a row per segment with ``explode_segments=True``:

.. code-block:: python

   print(strict.children_batched(["t1"], explode_segments=True).num_rows)
   strict.close()

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   2

.. _usage_gallery--68-validating-a-database:

6.8 ``validate()``: check a database
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   report = db.validate(level="full")
   print(report.ok, len(report.checked_ids), report.errors, report.warnings)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   True 19 [] []

An error is a broken invariant. A warning is something legal but suspect in the data.
``gffbase validate`` does the same in a shell.

.. _usage_gallery--69-upgrading-a-v1-database:

6.9 Upgrading a database from gffbase 0.1
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``FeatureDB`` upgrades it when you open it for writing, which doesn't change any result.
``coalesce_multipart`` then joins the rows that 0.1 split, which does:

.. docs-test: skip reason="needs a database gffbase 0.1 wrote"

.. code-block:: python

   from gffbase import coalesce_multipart, migrate_v1_to_v2

   migrate_v1_to_v2("old.duckdb")
   with FeatureDB("old.duckdb") as old:
       print(coalesce_multipart(old), "features joined")

.. _usage_gallery--7-advanced-escape-hatches:

7. Files, SQL and changes
-------------------------

.. _usage_gallery--71-gffwriter-emit-new-annotation-files:

7.1 ``GFFWriter``: write a file
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from gffbase import GFFWriter

   with GFFWriter("subset.gff3") as writer:
       writer.write_gene_recs(db, "FBgn0031208")      # the gene and everything below it
       writer.write_rec(db["Fk_gene_1"])
       writer.write_recs(db.features_of_type("pcr_product"))

   with create_db("subset.gff3", ":memory:") as subset:
       print(subset.count_features_of_type())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   19

``write_mRNA_children`` and ``write_exon_children`` write a transcript or an exon with its
direct children.

.. _usage_gallery--72-iterate-a-raw-file-without-building-a-database:

7.2 ``parse_gff()``: read a file without a database
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It is strict by default and raises ``GFFFormatError``. These arguments read what
``create_db`` reads, and collect the violations:

.. code-block:: python

   from gffbase import parse_gff

   records = parse_gff(source, validation="gffutils", strict=False)
   print(sum(record.featuretype == "exon" for record in records), len(records.warnings))

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   6 1

.. _usage_gallery--73-dataiterator-legacy-compatible-streaming-reader:

7.3 ``DataIterator``: the same, as ``Feature`` objects
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from gffbase import DataIterator

   print([feature.featuretype for feature in DataIterator(source)][:3])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['gene', 'mRNA', 'mRNA']

.. _usage_gallery--74-parse_bytes-drive-the-parser-from-in-memory-bytes:

7.4 ``parse_bytes()``: from memory
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from gffbase import parse_bytes

   for record in parse_bytes(b"chr1\trs\texon\t1\t100\t.\t+\t.\tID=e1\n"):
       print(record.featuretype, record.start, record.end, record.attributes_dict())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   exon 1 100 {'ID': ['e1']}

.. _usage_gallery--75-execute-raw-sql-escape-hatch:

7.5 ``execute()``: your own SQL
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The :doc:`schema page <schema_v2>` describes the tables.

.. code-block:: python

   print(db.execute("""
       SELECT featuretype, count(*), max("end" - start + 1)
       FROM features
       GROUP BY featuretype
       ORDER BY count(*) DESC, featuretype
       LIMIT 2
   """).fetchall())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   [('exon', 6, 1292), ('CDS', 5, 1001)]

For a query with ``?`` parameters use ``db.conn.execute(sql, [...])``. Read a result to the end
before you call anything else on ``db``, because the next call replaces it.

.. _usage_gallery--76-analyze-set_pragmas-duckdb-tuning:

7.6 ``set_pragmas()`` and ``analyze()``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``set_pragmas`` changes DuckDB settings for this handle. SQLite settings, which ported code
may pass, are ignored. ``analyze`` refreshes DuckDB's statistics after many changes.

.. code-block:: python

   db.set_pragmas({"threads": 4, "memory_limit": "2GB"})
   db.analyze()
   print(db.execute("SELECT current_setting('threads')").fetchone()[0])

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   4

.. _usage_gallery--77-delete-update-add_relation:

7.7 ``update()``, ``delete()`` and ``add_relation()``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``update()`` takes features, a file or another database, and treats them as ``create_db``
does: a taken ID raises ``DuplicateIDError`` unless you pass a ``merge_strategy``. Derived
introns need one here, because an intron takes its ID from the exons around it and one of
these exons has none.

.. code-block:: python

   from gffbase import Feature

   probe = Feature(
       seqid="chr2L", source="custom", featuretype="exon", start=7700, end=7800, strand="+",
       attributes={"ID": ["probe1"], "Parent": ["FBtr0300689"]},
   )
   db.update([probe])
   print([f.id for f in db.parents("probe1", level=1)])

   db.update(db.create_introns(), merge_strategy="create_unique")
   print(db.count_features_of_type("intron"))

   db.add_relation("Fk_gene_1", "Fk_gene_2")          # parent, child
   print([f.id for f in db.children("Fk_gene_1")])

   db.delete("probe1")                                # an ID, a feature, or a list of them
   print("probe1" in db)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['FBtr0300689']
   6
   ['transcript_Fk_gene_1', 'Fk_gene_1:1', 'CDS:Fk_gene_1:1', 'Fk_gene_2', 'transcript_Fk_gene_2', 'Fk_gene_2:1']
   False

``add_relations([(parent, child), ...])`` adds many links at once, which is much faster than
a call for each. Every change is one transaction, so a failure leaves the database as it was.

.. _usage_gallery--78-export_sqlite-produce-a-legacy-gffutils-readable-file:

7.8 ``export_sqlite()``: a file for gffutils
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

   from gffbase import export_sqlite

   export_sqlite(db.conn, "legacy.db")

   import gffutils

   legacy = gffutils.FeatureDB("legacy.db")
   print(legacy.count_features_of_type() == db.count_features_of_type())

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   True

.. _usage_gallery--8-putting-it-all-together-end-to-end-ml-pipeline:

8. All together
---------------

Build a database, choose transcripts with SQL, and get their exons as arrays:

.. code-block:: python

   db.close()

   with create_db(source, "annotation.duckdb", force=True) as db:
       ids = [row[0] for row in db.execute("""
           SELECT f.id
           FROM features f
           JOIN attributes a ON a.feature_id = f.id
           WHERE f.featuretype = 'mRNA'
             AND a.key = 'score_text' AND a.value = 'Strongly Supported'
       """).fetchall()]
       exons = db.children_batched(ids, featuretype="exon").sort_by("start")

   starts = exons.column("start").to_numpy()
   lengths = exons.column("end").to_numpy() - starts + 1
   print(ids, starts, lengths)

.. docs-test: skip reason="console output of the block above"

.. code-block:: text

   ['FBtr0300689'] [7529 8193] [ 588 1292]

:doc:`Machine learning workflows <cookbook_ml_workflows>` continues from here to PyTorch, and
:doc:`Performance <performance>` has timings on whole genomes.
