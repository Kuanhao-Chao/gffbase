.. _faq--frequently-asked-questions:

Frequently asked questions
==========================

Short answers with a pointer to the page that covers each properly. For a
symptom you are actively hitting, go to
:doc:`Troubleshooting <troubleshooting>` instead — it is organised by
error message.

----

.. _faq--is-gffbase-really-a-drop-in-replacement-for-gffutils:

Is gffbase really a drop-in replacement for gffutils?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

For most code, yes: ``import gffbase as gffutils`` and carry on. 23 of the 24
``FeatureDB`` methods match by name **and exact signature**, and the differences
that remain are declared in a register that CI checks against a pinned
``gffutils`` build — it fails both on an undeclared gap and on a declaration
that has gone stale. One behavioural difference matters enough to read about
before a production run.
→ :doc:`Migration guide <migration>`

.. _faq--what-is-the-one-thing-that-will-surprise-me:

What is the one thing that will surprise me?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

A **loop over a list of ids you built yourself** is slower in gffbase than in
gffutils: each call is a DuckDB query with a fixed cost of a few tenths of a
millisecond, where SQLite, an OLTP engine, answers in microseconds. Loops over a
gffbase iterator are prefetched and run within 1.4-3.5x of gffutils. That is a real
trade, not a defect, and it is why the batched API exists.
→ :doc:`Migration guide <migration>`

.. _faq--why-does-my-ingest-fail-with-duplicateiderror:

Why does my ingest fail with ``DuplicateIDError``?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The file uses the split-CDS convention — several lines sharing one ``ID``,
describing one discontinuous feature. RefSeq, MANE and GENCODE's GFF3 edition
all do this. ``merge_strategy`` defaults to ``"error"``, as it does in gffutils,
so you choose the reading: ``merge_strategy="create_unique"`` renames the rows,
``mode="strict"`` fuses them into one feature.
→ :doc:`Compatibility & strict modes <modes>`

.. _faq--do-i-need-to-close-the-database:

Do I need to close the database?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Yes. DuckDB takes an **exclusive lock** on the file for the life of a writable
handle, so an unclosed handle stops any other process opening it and, on
Windows, stops the file being replaced. Use ``with``, or call ``close()``.
→ :doc:`Connections & concurrency <connections>`

.. _faq--can-several-processes-read-one-database-at-once:

Can several processes read one database at once?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Yes, with ``FeatureDB(path, read_only=True)``. A read-only connection takes no
exclusive lock, so a ``DataLoader`` or a ``multiprocessing.Pool`` can fan out over
one annotation. Open the handle *inside* each worker: a DuckDB connection is
not fork-safe.
→ :doc:`Connections & concurrency <connections>`

.. _faq--how-do-i-get-a-dataframe-out-of-it:

How do I get a dataframe out of it?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``db.to_table(featuretype, format="df")`` returns the whole database, or a
filtered slice, as pandas — or ``"polars"``, or ``"arrow"`` for a zero-copy
``pyarrow.Table``. No ``Feature`` objects are constructed at any layer.
→ :doc:`Usage gallery <usage_gallery>`

.. _faq--how-do-i-get-every-exon-for-thousands-of-transcripts:

How do I get every exon for thousands of transcripts?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``db.children_batched(ids, featuretype="exon", format="arrow")`` — one set-based
query returning Arrow buffers, with an ``anchor`` column carrying each row's
input ID so you can regroup without re-querying.
→ :doc:`Machine learning workflows <cookbook_ml_workflows>`

.. _faq--is-the-database-bigger-than-the-sqlite-one:

Is the database bigger than the SQLite one?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

No: 0.61× to 0.89× the size across the benchmark corpora, although gffbase also
materializes a transitive closure and a long-form attributes table so that
hierarchy walks and attribute searches are indexed lookups rather than scans.
Columnar compression pays for them. A database built by 0.2 is about twice
the size of one built by 0.3.0 from the same file.
→ :doc:`Performance <performance>`

.. _faq--native_available-says-false-does-that-matter:

``native_available()`` says False. Does that matter?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Results are identical — gffbase ships a pure-Python fallback parser that is
diffed against the Rust one in CI. Throughput is not identical. On a platform
with wheels it means the install went wrong.
→ :doc:`Installation <installation>`

.. _faq--do-i-need-bedtools-or-pybedtools:

Do I need ``bedtools`` or ``pybedtools``?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Only for ``to_bedtool()`` and ``tsses()``. Everything else works without them.
``pybedtools`` cannot be installed on Windows at all — its ``pysam`` dependency is
POSIX-only — so those two functions are Linux and macOS only.
→ :doc:`Installation <installation>`

.. _faq--can-i-still-use-my-old-gffutils-database:

Can I still use my old gffutils database?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Not directly — it is SQLite and gffbase is DuckDB. Rebuild from the same GFF
source. Going the other way *is* supported: ``export_sqlite(db, "legacy.db")``
writes a database real gffutils can open.
→ :doc:`Usage gallery <usage_gallery>`

.. _faq--what-about-a-database-made-by-gffbase-01x:

What about a database made by gffbase 0.1.x?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It is upgraded in place when you open it. The migration is structural and
changes no query result, which is what makes it acceptable to run unasked; the
step that *does* change results is opt-in and separate.
→ :doc:`migrate <api>`

.. _faq--how-do-i-know-my-database-is-sound:

How do I know my database is sound?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``db.validate()`` runs 17 structural invariants, each a single set-based query —
cheap enough for CI. ``gffbase stats`` summarises what is actually in it.
→ :doc:`validate <api>` · :doc:`Command line <cli>`

.. _faq--which-python-versions-are-supported:

Which Python versions are supported?
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

3.11 through 3.15, one abi3 wheel per platform. DuckDB ≥ 1.4.1 (except 2.0.0)
and PyArrow ≥ 18.1; those floors are enforced by a CI job that installs exactly
them, and CI also runs on DuckDB 1.5 and 2.x.
→ :doc:`Installation <installation>`

.. _faq--how-do-i-cite-it:

How do I cite it?
~~~~~~~~~~~~~~~~~

→ :doc:`Citation <citation>` — and please cite the annotation you used, and
``gffutils``, whose API and test corpus this builds on.
