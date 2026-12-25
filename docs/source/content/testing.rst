.. _testing--testing-and-release-gates:

Testing and release gates
=========================

.. _testing--test-tiers:

Test tiers
----------

``pytest`` on its own runs the first tier, in a few minutes and without a network. Run another when your
change needs it.

.. list-table::
   :header-rows: 1
   :widths: 14 46 40

   * - Tier
     - Command
     - What it covers
   * - Default
     - ``pytest``
     - Units, integration, past bugs, a short run of the generated tests
   * - No R-tree
     - ``GFFBASE_TEST_DISABLE_RTREE=1 pytest``
     - The same tests, with region queries answered by a scan
   * - Parity
     - ``pytest -m parity``
     - The same calls in gffbase and gffutils, compared
   * - Property
     - ``GFFBASE_HYPOTHESIS_PROFILE=extended pytest -m property``
     - 500 generated cases per property instead of 40
   * - Slow
     - ``pytest -m slow``
     - Longer cases
   * - Corpus
     - ``pytest -m corpus``
     - Real annotations: ingest, full validation, and the documentation examples that use them
   * - Rust
     - ``cargo test --manifest-path rust/Cargo.toml --locked --release``
     - The Rust parser
   * - Docs
     - ``make -C docs html SPHINXOPTS="-W --keep-going"``
     - The site builds with no warning

To combine tiers, name them: ``pytest -m "slow or parity"``. The parity tier needs ``gffutils`` 0.14, from
the commit that ``.github/workflows/ci.yml`` pins. The corpus tier needs the files from
``benchmarks/download_corpora.py`` (see :doc:`datasets`) and tens of GB of disk, and skips the files you
have not downloaded.

.. _testing--parser-and-property-testing:

Comparing the two parsers
-------------------------

The Rust parser and the Python one are written separately, so each checks the other. The tests feed both
the same files, compressed files and byte strings, generated ones included, and compare the records,
warnings and errors. Other generated tests write a feature out and read it back, with Unicode, quotes,
reserved characters and percent escapes in it. An input that fails becomes a test of its own.

.. _testing--database-oracles:

Checking the database
---------------------

Tests build small random hierarchies and work out the right answer without the database. They compare:

- the stored closure with a walk over the direct links;
- each query with its batched version, and region queries with and without the R-tree;
- the database before and after ``update()``, ``delete()`` and ``add_relation()``.

Other tests damage a database on purpose (a missing or invented closure row, attributes without a
feature) and expect the validator to say so.

.. _testing--gffutils-parity:

Comparing with gffutils
-----------------------

The parity tier calls ``gffutils`` and gffbase with the same input and compares the results, so nothing
rests on recorded output. ``tests/parity/deviations.toml`` lists every difference that is meant. A
difference that is not on the list fails, and so does an entry on the list that no longer differs.

.. _testing--documentation-examples:

Documentation examples
----------------------

Every Python and shell example in ``docs/``, ``README.md`` and ``MIGRATION.md`` runs, in page order, and the
output shown under it has to match. An example that cannot run says why in a ``docs-test`` comment, and
the number of those may only go down. Other tests compare the lists on the reference pages, such as the
parser's rules and the validator's checks, with the code.

.. _testing--installation-modes:

Before a release
----------------

``release-artifacts.yml`` builds the wheels and the source archive once, installs each into an empty
environment outside the repository, and tests the installed copy: that it has the compiled parser, that
the versions agree, and that it builds and queries a database. The files that pass are the files that get
published.

If Python reports a version mismatch between gffbase and its compiled module, rebuild the module
(``maturin develop --release``). Putting ``python/`` on ``PYTHONPATH`` does not help.

``qualification.yml`` runs before a release, and by hand. It runs the default tier with and without the R-tree
on every supported Python version on Linux and Windows, and on the oldest and the newest one on macOS. Every
other tier runs on Linux.

.. _testing--ci-and-release-acceptance:

What CI requires
----------------

Every pull request runs the default tier on Linux, macOS and Windows, with and without the R-tree, on
DuckDB 1.5 and 2; the oldest supported DuckDB and PyArrow; the parity, Rust and docs tiers; a build from
the source archive; and ``ruff``, ``mypy``, ``rustfmt`` and ``clippy``. Test coverage has a minimum for each
system. Coverage shows that a line ran, not that it was right, so a new branch needs a test that would
fail if the branch were wrong.

Once a week, ``property.yml`` runs the extended property tier, and the default tier on DuckDB's newest
preview build. If either fails, it opens an issue.

The default tier also checks the release itself: that every file naming a version agrees, that the
workflows load, that links in the documentation resolve, and that the published benchmark tables match
the results they come from.
