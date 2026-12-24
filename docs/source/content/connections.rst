.. _connections--connections-concurrency:

Connections & concurrency
=========================

A writable connection holds an exclusive lock on the database file until it
is closed: while it is open, no other process can open the file, even
read-only. That decides how long a handle should live, why ``read_only=True``
exists, and how a pool of worker processes should open a database.

The examples on this page run in order, in one Python session, starting from
a GENCODE excerpt that ships with GFFBase:

.. code-block:: python

   import gffbase
   from gffbase import FeatureDB, create_db

   path = gffbase.example_filename("gencode-v19.gtf")

----

.. _connections--close-what-you-open:

Close what you open
-------------------

.. code-block:: python

   with create_db(path, "gencode.duckdb", force=True) as db:
       print(db.count_features_of_type())       # 21; the lock is held in here

   with FeatureDB("gencode.duckdb") as db:
       print(db["ENSG00000223972.4"].end)       # 14412; and in here

   db = FeatureDB("gencode.duckdb")             # or close the handle yourself
   try:
       print(db["ENSG00000223972.4"].start)     # 11869
   finally:
       db.close()

``close()`` can be called more than once. Using a handle after it raises
``ClosedDatabaseError``, which names the call, rather than DuckDB's bare
``ConnectionException``:

.. code-block:: python

   from gffbase import ClosedDatabaseError

   db.close()                                   # a second close() does nothing
   try:
       db["ENSG00000223972.4"]
   except ClosedDatabaseError as exc:
       print(exc)
   # query() on a closed FeatureDB: the connection was released by close(). Open a
   # new FeatureDB, or use `with FeatureDB(path) as db:` to scope it.

.. _connections--what-happens-if-you-dont:

What happens if you don't
~~~~~~~~~~~~~~~~~~~~~~~~~

Nothing goes wrong until something else needs the file. Then:

- another process cannot open it at all, even read-only, which is how a
  pool of workers fails;
- on Windows it cannot be deleted or replaced, so a pipeline that rebuilds the
  database fails at that step;
- the lock goes only when Python garbage-collects the handle, at a time you do
  not control.

.. _connections--whose-connection-is-it:

Whose connection is it?
~~~~~~~~~~~~~~~~~~~~~~~

``close()`` closes the connection only when GFFBase opened it:

.. code-block:: python

   import duckdb

   con = duckdb.connect("gencode.duckdb")
   db = FeatureDB(con)
   db.close()
   print(con.execute("SELECT count(*) FROM features").fetchone())   # (21,): con is yours
   con.close()

``create_db()`` opens its own connection, so the handle it returns owns it, and
``with create_db(...)`` releases it.

----

.. _connections--reading-from-many-processes:

Reading from many processes
---------------------------

Any number of processes can read one file at once when each opens it with
``read_only=True``, as long as none has it open for writing:

.. code-block:: python

   db = FeatureDB("gencode.duckdb", read_only=True)
   print(db.count_features_of_type())           # 21
   db.close()

That is how a PyTorch ``DataLoader`` with ``num_workers > 1``, or a
``multiprocessing.Pool`` over one annotation, should open it. Saved as a script
and run, this prints the number of exons across the four workers:

.. code-block:: python

   import multiprocessing as mp

   from gffbase import FeatureDB

   DB = "gencode.duckdb"

   def exons_for(transcript_ids):
       # Each worker opens its own handle.
       with FeatureDB(DB, read_only=True) as db:
           table = db.children_batched(transcript_ids, featuretype="exon", format="arrow")
           return table.num_rows

   if __name__ == "__main__":
       with FeatureDB(DB, read_only=True) as db:
           ids = [f.id for f in db.features_of_type("transcript")]
       chunks = [ids[i::4] for i in range(4)]

       with mp.Pool(4) as pool:
           print(sum(pool.map(exons_for, chunks)))   # 16

.. important::

   Open the handle inside the worker. A DuckDB connection is not safe to carry
   across ``fork``, so a ``FeatureDB`` made in the parent must not be handed to
   the workers.

.. _connections--what-read-only-refuses:

What read-only refuses
~~~~~~~~~~~~~~~~~~~~~~

Every write raises ``ReadOnlyError``: ``update()``, ``delete()``,
``add_relation()``, ``add_relations()``, ``analyze()``, and
``gffbase.migrate.coalesce_multipart()``. Two calls are allowed on purpose:

- ``set_pragmas()``: ``SET`` changes the session, not the file, and refusing
  it would break the ``pragmas=`` argument ported ``gffutils`` code often
  passes.
- ``execute()``: it runs your own SQL, and DuckDB's refusal of a write names
  the statement it rejected.

.. _connections--schema-upgrades-are-disabled:

Schema upgrades are disabled
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Opening a database that gffbase 0.1 wrote (schema v1) normally upgrades it in
place, which writes to the file. Under ``read_only=True`` the default
``upgrade="auto"`` becomes ``"never"``, and the database opens in v1 compatibility
mode. To upgrade it, run this once:

.. docs-test: skip reason="needs a database gffbase 0.1 wrote"

.. code-block:: bash

   gffbase migrate old.duckdb

----

.. _connections--one-handle-one-thread:

One handle, one thread
----------------------

Two threads must not use one DuckDB connection at the same time, so they must
not share a ``FeatureDB``. Give each thread its own handle:

.. code-block:: python

   import threading

   answers = []

   def count_children():
       with FeatureDB("gencode.duckdb") as mine:
           answers.append(len(list(mine.children("ENSG00000223972.4"))))

   threads = [threading.Thread(target=count_children) for _ in range(4)]
   for t in threads:
       t.start()
   for t in threads:
       t.join()
   print(answers)                               # [20, 20, 20, 20]

Within one thread you can write in the middle of a loop. Each iterator reads
its rows on a cursor of its own, so a write on the handle does not cut the
loop short. This loop deletes each exon it passes and still visits all 21
features:

.. code-block:: python

   with create_db(path, "scratch.duckdb", force=True) as scratch:
       visited = 0
       for feature in scratch.all_features():
           visited += 1
           if feature.featuretype == "exon":
               scratch.delete([feature.id])
       print(visited, scratch.count_features_of_type())   # 21 5

Delete only what the loop has already handed you, or collect the IDs and
delete them after the loop. A feature deleted before the loop reaches it can
still be handed to you, and a discontinuous one then comes back as a plain
feature with a single segment.

.. _connections--read-a-result-to-its-end:

Read a result to its end
~~~~~~~~~~~~~~~~~~~~~~~~

``db.execute()`` returns DuckDB's own result, on the connection the handle's
other methods use, and a connection keeps one result at a time. The next
query on it, including the one any GFFBase method runs, replaces a result you
have not read to its end, and its remaining rows are lost without an error:

.. code-block:: python

   db = FeatureDB("gencode.duckdb")
   result = db.execute("SELECT id FROM features ORDER BY id")
   first_two = result.fetchmany(2)
   gene = db["ENSG00000223972.4"]               # a query on the same connection
   print(len(first_two), len(result.fetchall()))   # 2 0: the other 19 rows are gone

Under DuckDB 2 a partly read result also stops a table from being registered on
the connection, so ``region_batched()``, which registers its regions before it
queries, raises DuckDB's ``ResourceInUseException`` naming the result in the
way. Read what you start, or run a query you will read in part on a cursor of
its own:

.. code-block:: python

   rows = db.execute("SELECT id FROM features ORDER BY id").fetchall()   # all of it
   table = db.region_batched([("chr1", 11000, 13000)])

   cursor = db.conn.cursor()                    # a connection of its own, same database
   two = cursor.execute("SELECT id FROM features ORDER BY id").fetchmany(2)
   gene = db["ENSG00000223972.4"]               # leaves the cursor's result alone
   print(len(two) + len(cursor.fetchall()))     # 21
   cursor.close()

Under DuckDB 2, ``db.conn.complete()`` discards an unfinished result without
reading it.

----

.. _connections--transactions-you-open:

Transactions you open
---------------------

Each GFFBase write (``update()``, ``delete()``, ``add_relation()``,
``add_relations()``, ``coalesce_multipart()``) runs as one transaction, so it
is applied whole or not at all. In a transaction you opened on ``db.conn``,
the write joins yours, and your ``COMMIT`` or ``ROLLBACK`` decides. When the
transaction ends, the handle reloads what it caches about the database to
route queries, such as how deep the hierarchy goes, so a write you rolled back
leaves no trace in later answers.

Inside the transaction, lookups by ID, counts, ``children()`` and
``parents()`` see its writes. The iterators (``all_features()``, ``features_of_type()``,
``region()`` and the rest) and the loading of a multipart feature's segments
read on cursors of their own, and see only what is committed:

.. code-block:: python

   db.conn.execute("BEGIN TRANSACTION")
   db.delete("ENST00000450305.2")
   print("ENST00000450305.2" in db)                              # False
   print(len(list(db.children("ENSG00000223972.4", level=1))))   # 3
   print(len(list(db.features_of_type("transcript"))))           # 4: committed rows only
   db.conn.execute("ROLLBACK")
   print("ENST00000450305.2" in db)                              # True
   db.close()

So commit before you iterate over what a transaction wrote.

----

.. _connections--duckdb-versions-and-the-database-file:

DuckDB versions and the database file
-------------------------------------

A GFFBase database is a DuckDB file. DuckDB 2 has its own storage format, which
DuckDB 1.x cannot read, so ``create_db`` does not use it by default: under
DuckDB 2 it writes the file in DuckDB 1.4's format, ``v1.4.0``, which every
DuckDB GFFBase supports can open, 1.4.1 and later, 2.x included. Under DuckDB
1.x it keeps DuckDB's own default, which they all open too. On MANE, a file in
DuckDB 1.4's format answered identically under DuckDB 1.4.1, 1.5.5 and 2.0.1,
and as fast under DuckDB 2 as one in DuckDB 2's format; it was 6% larger.

Writes keep a file's format: ``update()``, ``gffbase migrate`` and coalescing
leave it in the format it was built in, under either DuckDB line.

``storage_compatibility_version`` in ``pragmas=`` picks another format:
``"latest"`` for DuckDB 2's own, smaller format, which only DuckDB 2 can open,
or an older one such as ``"v1.2.0"``. DuckDB reads this setting only while it
creates a file, so GFFBase applies it then; set on a database that already
exists, it changes nothing.

.. code-block:: python

   db = create_db(
       path,
       "annotation.duckdb",
       force=True,
       pragmas={"storage_compatibility_version": "latest"},
   )
   db.close()

DuckDB 1.x cannot open a file in DuckDB 2's format, whether it was built with
``"latest"`` or by GFFBase 0.3.1 under DuckDB 2. Opening one raises
``SchemaVersionError``, which names the ways out: upgrade DuckDB (``pip install
--upgrade 'duckdb>=2.0.1'``), or rebuild the database from its annotation file.
Without the annotation file, DuckDB 2 can copy the database into DuckDB 1.4's
format, indexes included:

.. code-block:: python

   from pathlib import Path

   import duckdb

   Path("portable.duckdb").unlink(missing_ok=True)   # the copy needs an empty file
   con = duckdb.connect()
   con.execute("INSTALL spatial")  # the R-tree index needs the spatial extension
   con.execute("LOAD spatial")
   con.execute("ATTACH 'annotation.duckdb' AS old (READ_ONLY)")
   con.execute("ATTACH 'portable.duckdb' AS new (STORAGE_VERSION 'v1.4.0')")
   con.execute("COPY FROM DATABASE old TO new")
   con.close()

DuckDB 2.0.0 is excluded from GFFBase's requirements: when filtering a table in
a file DuckDB 1.x wrote, it could miss rows holding NULL values, and every
GFFBase database built under DuckDB 1.x is such a file. ``import gffbase``
warns if it is installed anyway.

----

.. _connections--in-memory-databases:

In-memory databases
-------------------

.. code-block:: python

   with create_db(path, ":memory:") as db:
       print(db.count_features_of_type())       # 21

An in-memory database has no file and no lock, and is gone when its handle
closes, which suits tests and one-off transformations. No other process can
see it.
