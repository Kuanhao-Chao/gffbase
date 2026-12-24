.. _roadmap--roadmap:

Roadmap
=======

Work that may come after this release, most wanted first. Nothing here has a date. The :doc:`changelog`
lists what each release did.

Tell us in the `issue tracker <https://github.com/Kuanhao-Chao/gffbase/issues>`__ which of these you need, or what is
missing.

.. _roadmap--priority-1-memory-and-trust:

Speed and memory
----------------

- Parse on several cores. Parsing takes about a third of the time to build a database and uses one core.
- Faster single lookups. ``db[id]`` and ``children()`` on an ID you name yourself take 0.5 to 1.5 ms, and more
  under DuckDB 2 (:ref:`performance--duckdb-2-per-statement-cost`). In gffutils they take a few hundredths of
  a millisecond.
- Build any human annotation in under 2 GB of memory. GENCODE needs 2.6 to 2.8 GiB.
- Recover from running out of memory in every case. ``create_db()`` rolls a step back and tries it again with
  more memory. If the rollback itself runs out, it stops with an error.

.. _roadmap--priority-2-set-based-workflows:

Working with many features
--------------------------

- Match two sets of regions in one call.
- Read a large result in batches, without holding all of it in memory.
- Add several files to one database, with a rule for IDs that occur in more than one.
- Export to Parquet, with the segments, attributes and relations.

.. _roadmap--priority-3-input-and-observability:

Input and checks
----------------

- Record the checksum, size and parsing mode of the source file in the database.
- Read from a URL, from standard input and from indexed BGZF files.
- Check feature types against the Sequence Ontology, and coordinates against a FASTA file.
- Show how DuckDB will run a query.
