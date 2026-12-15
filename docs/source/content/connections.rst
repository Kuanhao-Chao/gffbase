.. _connections--connections-concurrency:

Connections & concurrency
=========================

DuckDB takes an **exclusive lock** on a database file for the life of a
writable connection. That single fact drives everything on this page: how long
a handle should live, why ``read_only=True`` exists, and why a worker pool needs
it.

----

.. _connections--close-what-you-open:

Close what you open
-------------------

.. docs-test: skip reason="illustrative: names a corpus file the reader supplies"

.. code-block:: python

   from gffbase import FeatureDB, create_db

   with create_db("gencode.gtf.gz", "gencode.duckdb") as db:
       ...                     # lock held here

   with FeatureDB("gencode.duckdb") as db:
       ...                     # and here

   # or explicitly
   db = FeatureDB("gencode.duckdb")
   try:
       ...
   finally:
       db.close()

``close()`` is idempotent — calling it twice is a no-op, not an error. Using a
handle afterwards raises ``ClosedDatabaseError`` naming the call, rather than a
bare DuckDB ``ConnectionException``:

.. docs-test: isolated

.. code-block:: python

   from gffbase import ClosedDatabaseError

   db.close()
   try:
       db["gene1"]
   except ClosedDatabaseError as exc:
       print(exc)
   # query() on a closed FeatureDB: the connection was released by close().
   # Open a new FeatureDB, or use `with FeatureDB(path) as db:` to scope it.

.. _connections--what-happens-if-you-dont:

What happens if you don't
~~~~~~~~~~~~~~~~~~~~~~~~~

Nothing, until it matters — and then:

- **another process cannot open the file for writing**, which is what makes a
  worker pool fail;

- **on Windows the file cannot be deleted or replaced**, so a pipeline that
  rebuilds an annotation fails at the rebuild step;

- the connection is released whenever the object is garbage collected, which is
  not a time you control.

.. _connections--whose-connection-is-it:

Whose connection is it?
~~~~~~~~~~~~~~~~~~~~~~~

``close()`` closes the connection **only when GFFBase opened it**:

.. docs-test: skip reason="illustrative: names gencode.duckdb, which the reader supplies"

.. code-block:: python

   import duckdb

   con = duckdb.connect("gencode.duckdb")
   db = FeatureDB(con)
   db.close()
   con.execute("SELECT 1")     # still fine — you own `con`

``create_db()`` opens its own connection, so the handle it returns does own it and
``with create_db(...)`` releases it properly.

----

.. _connections--reading-from-many-processes:

Reading from many processes
---------------------------

This is the reason ``read_only`` exists.

.. docs-test: skip reason="illustrative: names gencode.duckdb, which the reader supplies"

.. code-block:: python

   db = FeatureDB("gencode.duckdb", read_only=True)

A read-only connection does not take the exclusive lock, so **any number of
processes can hold one on the same file at once**. That is the shape of a
PyTorch ``DataLoader`` with ``num_workers > 1``, and of any ``multiprocessing.Pool``
fan-out over a shared annotation.

.. docs-test: skip reason="illustrative: names gencode.duckdb, which the reader supplies"

.. code-block:: python

   import multiprocessing as mp

   DB = "gencode.duckdb"

   def exons_for(transcript_ids):
       # One handle per worker. Opening in the worker, not the parent, keeps the
       # connection out of the fork and avoids sharing a cursor across processes.
       with FeatureDB(DB, read_only=True) as db:
           table = db.children_batched(transcript_ids, featuretype="exon", format="arrow")
           return table.num_rows

   if __name__ == "__main__":
       with FeatureDB(DB, read_only=True) as db:
           ids = [f.id for f in db.features_of_type("mRNA")]
       chunks = [ids[i::8] for i in range(8)]

       with mp.Pool(8) as pool:
           print(sum(pool.map(exons_for, chunks)))

.. important::

   **Open the handle inside the worker**

   Do not create a ``FeatureDB`` in the parent and rely on ``fork`` to share it. A
   DuckDB connection is not fork-safe; each worker should open its own.

.. _connections--what-read-only-refuses:

What read-only refuses
~~~~~~~~~~~~~~~~~~~~~~

Every mutator raises ``ReadOnlyError``:

``update()`` · ``delete()`` · ``add_relation()`` · ``add_relations()`` · ``analyze()``

Two deliberate exceptions:

- ``set_pragmas()`` **is allowed.** ``SET`` is session state, not a write to the
  file. Blocking it would be a false promise of safety and would break the
  ``pragmas=`` constructor argument that ported ``gffutils`` code passes routinely.

- ``execute()`` **is not guarded for writability.** It is the raw-SQL escape
  hatch; DuckDB's own refusal names the statement it rejected, which is more
  use than a generic message from us.

.. _connections--schema-upgrades-are-disabled:

Schema upgrades are disabled
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Opening a schema-v1 database normally migrates it in place. Migration is DDL,
so under ``read_only=True`` the ``upgrade="auto"`` default is coerced to
``"never"`` and the database opens in v1 compatibility mode instead. Migrate it
once, up front, with a writable handle:

.. code-block:: bash

   gffbase migrate old.duckdb

----

.. _connections--one-handle-one-thread:

One handle, one thread
----------------------

A ``FeatureDB`` is **not** safe to share across threads. A DuckDB connection
holds one result set at a time, so a query issued on one thread while another
is still streaming will truncate the first — silently, with no error.

Give each thread its own handle, or serialize access yourself.

The same constraint applies within a single thread when you interleave a
mutation into an open iteration:

.. docs-test: skip reason="deliberately demonstrates the wrong pattern"

.. code-block:: python

   for feature in db.all_features():     # streaming
       db.delete([feature.id])           # DON'T — invalidates the stream

Materialize first:

.. docs-test: isolated

.. code-block:: python

   for feature in list(db.all_features()):
       db.delete([feature.id])

GFFBase already keeps a second internal cursor for segment prefetching, which
is why iterating discontinuous features works; that cursor is closed by
``close()`` regardless of who owns the connection.

.. _connections--read-a-result-to-its-end:

Read a result to its end
~~~~~~~~~~~~~~~~~~~~~~~~

``db.execute()`` hands back DuckDB's own result, on the connection every other
method uses. Under DuckDB 2, a ``SELECT`` result that has not been read to its
end -- ``fetchone()`` on a one-row result does not get there -- keeps the
connection busy, and DuckDB refuses to register a table on it until it is
read. ``region_batched()`` registers its regions before it queries, so it
raises DuckDB's ``ResourceInUseException``, with a message saying which result
is in the way. DuckDB 1.x has no such rule.

Read what you start, or run a query you only partly read on a cursor of its
own:

.. docs-test: isolated

.. code-block:: python

   result = db.execute("SELECT id FROM features ORDER BY id")
   first = result.fetchone()
   rest = result.fetchall()        # read to the end: the connection is free
   table = db.region_batched([("chr1", 1, 1000)])

   cursor = db.conn.cursor()       # a result of its own, on the same database
   two = cursor.execute("SELECT id FROM features ORDER BY id").fetchmany(2)
   table = db.region_batched([("chr1", 1, 1000)])   # the cursor is not in the way
   cursor.close()

Under DuckDB 2, ``db.conn.complete()`` discards an unfinished result without
reading it. GFFBase reads every result it starts to its end, and a new
``execute()`` replaces an unread result, so a method whose first step is a
query is never refused.

----

.. _connections--duckdb-versions-and-the-database-file:

DuckDB versions and the database file
-------------------------------------

A GFFBase database is a DuckDB file. DuckDB 2 has its own storage format, which
DuckDB 1.x cannot read, so ``create_db`` does not use it by default: under
DuckDB 2 it writes the file in DuckDB 1.4's format, ``v1.4.0``, which every
DuckDB GFFBase supports can open -- 1.4.1 and later, 2.x included. Under DuckDB
1.x it keeps DuckDB's own default, which they all open too. On MANE, a file in
DuckDB 1.4's format answered identically under DuckDB 1.4.1, 1.5.5 and 2.0.1,
and as fast under DuckDB 2 as one in DuckDB 2's format; it was 6% larger.

Writes keep a file's format: ``update()``, ``gffbase migrate`` and coalescing
leave it in the format it was built in, under either DuckDB line.

``storage_compatibility_version`` in ``pragmas=`` chooses another format:
``"latest"`` for DuckDB 2's own, smaller format, which only DuckDB 2 can open,
or an older one such as ``"v1.2.0"``. DuckDB reads this setting only while it
creates a file, so GFFBase applies it then; set on a database that already
exists, it changes nothing.

.. code-block:: python

   db = create_db(
       HIERARCHY_PATH,
       "annotation.duckdb",
       pragmas={"storage_compatibility_version": "latest"},
   )
   db.close()

**DuckDB 1.x cannot open a file in DuckDB 2's format** -- one built with
``"latest"``, or by GFFBase 0.3.1 under DuckDB 2. Opening one raises
``SchemaVersionError``, which names the ways out: upgrade DuckDB (``pip install
--upgrade 'duckdb>=2.0.1'``), or rebuild the database from its annotation file.
Without the annotation file, DuckDB 2 can copy the database into DuckDB 1.4's
format, indexes included:

.. code-block:: python

   import duckdb

   con = duckdb.connect()
   con.execute("INSTALL spatial")  # the R-tree index needs the spatial extension
   con.execute("LOAD spatial")
   con.execute("ATTACH 'annotation.duckdb' AS old (READ_ONLY)")
   con.execute("ATTACH 'portable.duckdb' AS new (STORAGE_VERSION 'v1.4.0')")
   con.execute("COPY FROM DATABASE old TO new")
   con.close()

DuckDB 2.0.0 is excluded from GFFBase's requirements: it could miss rows
holding NULL values when filtering tables in files DuckDB 1.x wrote, which
every GFFBase database built under DuckDB 1.x is. ``import gffbase`` warns if it
is installed anyway.

----

.. _connections--in-memory-databases:

In-memory databases
-------------------

.. docs-test: skip reason="illustrative: names a file the reader supplies"

.. code-block:: python

   db = create_db("demo.gff3", ":memory:")

No file, no lock, nothing to clean up — and nothing persists. Useful for tests
and for one-shot transformations. Note that ``:memory:`` cannot be shared between
processes at all.
