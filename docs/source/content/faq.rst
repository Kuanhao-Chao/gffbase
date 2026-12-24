.. _faq--frequently-asked-questions:

Frequently asked questions
==========================

For an error message or something that isn't working, see
:doc:`Troubleshooting <troubleshooting>`.

.. _faq--is-gffbase-really-a-drop-in-replacement-for-gffutils:

Is gffbase really a drop-in replacement for gffutils?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For most scripts, yes: write ``import gffbase as gffutils`` and build your databases
again. gffbase has all 24 ``FeatureDB`` methods of gffutils 0.14, and they accept
the same arguments. CI runs both on the same files and fails on any difference that
isn't recorded with a reason. The :doc:`migration guide <migration>` lists the ones
that can change your results.

.. _faq--what-is-the-one-thing-that-will-surprise-me:

What is slower than in gffutils?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A loop over your own list of IDs. Each call is a DuckDB query that takes about a
millisecond, where SQLite needs a few hundredths of one. Pass the whole list to
``children_batched()`` instead. Loops over features that gffbase returned are
fetched ahead, and take 1.4 to 3.5 times as long as in gffutils (measured with 0.3.0). The
:doc:`migration guide <migration>` shows both.

.. _faq--why-does-my-ingest-fail-with-duplicateiderror:

Why does my ingest fail with ``DuplicateIDError``?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Several lines of the file share an ``ID``. RefSeq, MANE and GENCODE's GFF3 files
write one CDS that way. ``merge_strategy="create_unique"`` renames the repeats, as
gffutils does, and ``mode="strict"`` joins them into one feature. See
:doc:`Compatibility & strict modes <modes>`.

.. _faq--do-i-need-to-close-the-database:

Do I need to close the database?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Yes, with ``with`` or ``close()``. While a handle that can write is open, no other
process can open the file, and Windows won't let you replace it. See
:doc:`Connections & concurrency <connections>`.

.. _faq--can-several-processes-read-one-database-at-once:

Can several processes read one database at once?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Yes, if all of them open it with ``FeatureDB(path, read_only=True)``. In a
``DataLoader`` or a ``multiprocessing.Pool``, open it inside each worker, because a
DuckDB connection doesn't survive a fork. See
:doc:`Connections & concurrency <connections>`.

.. _faq--how-do-i-get-a-dataframe-out-of-it:

How do I get a dataframe out of it?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``db.to_table("exon", format="df")`` returns every exon as a pandas dataframe, and
without a feature type you get the whole database. ``format`` can also be
``"polars"`` or ``"arrow"``. See the :doc:`usage gallery <usage_gallery>`.

.. _faq--how-do-i-get-every-exon-for-thousands-of-transcripts:

How do I get every exon for thousands of transcripts?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``db.children_batched(ids, featuretype="exon")`` runs one query and returns a table.
Its ``anchor`` column says which of your IDs each row belongs to. See
:doc:`Machine learning workflows <cookbook_ml_workflows>`.

.. _faq--is-the-database-bigger-than-the-sqlite-one:

Is the database bigger than the SQLite one?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

No. It is 0.61× to 0.89× the size on the benchmark annotations with 0.3.0, although it also
stores the whole hierarchy, because DuckDB compresses each column. A database that
gffbase 0.2 built takes about twice the space of one built since 0.3.0. See
:doc:`Performance <performance>`.

.. _faq--native_available-says-false-does-that-matter:

``native_available()`` says False. Does that matter?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Your results are the same, and ingest is slower. The Rust parser didn't load, so a
Python one is running, and CI compares the two. On a platform that has wheels it
means that something went wrong at install. See :doc:`Installation <installation>`.

.. _faq--do-i-need-bedtools-or-pybedtools:

Do I need ``bedtools`` or ``pybedtools``?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Only for ``to_bedtool()`` and ``tsses()``. They work on Linux and macOS;
``pybedtools`` can't be installed on Windows, because it needs ``pysam``. See
:doc:`Installation <installation>`.

.. _faq--can-i-still-use-my-old-gffutils-database:

Can I still use my old gffutils database?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Not with gffbase. Build a new one from the GFF or GTF file it came from. For a tool
that needs a gffutils database, ``export_sqlite(db.conn, "legacy.db")`` writes one.

.. _faq--what-about-a-database-made-by-gffbase-01x:

What about a database made by an older gffbase?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It opens. A database from 0.1 is upgraded the first time you open it for writing,
which doesn't change any query result, and one from 0.2 or later needs no upgrade.
The :ref:`compatibility policy <installation--compatibility-policy>` covers later
releases.

.. _faq--how-do-i-know-my-database-is-sound:

How do I know my database is sound?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Run ``db.validate()``, or ``gffbase validate annotations.duckdb`` in a shell. The
Python method checks 17 invariants with a query each, and ``level="full"``, the
command's default, checks 19. See the :doc:`command line page <cli>`.

.. _faq--which-python-versions-are-supported:

Which Python versions are supported?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Python 3.11 to 3.15, with one wheel per platform for all of them. gffbase needs
DuckDB 1.4.1 or newer, except 2.0.0, and PyArrow 18.1 or newer. CI tests those
minimum versions, DuckDB 1.5 and DuckDB 2. See :doc:`Installation <installation>`.

.. _faq--how-do-i-cite-it:

How do I cite it?
~~~~~~~~~~~~~~~~~

See :doc:`Citation <citation>`. Please also cite the annotation you used, and
gffutils, which gffbase's API and part of its test files come from.
