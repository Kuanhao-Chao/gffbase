.. _contributing--contributing-to-gffbase:

Contributing to GFFBase
=======================

GFFBase is a Python package with a parser written in Rust. The Python code is in ``python/gffbase/``, the
Rust code in ``rust/``, and most changes touch only one of them.

Report bugs and suggest features in the `issue tracker <https://github.com/Kuanhao-Chao/gffbase/issues>`__.
Ask questions in the `discussions <https://github.com/Kuanhao-Chao/gffbase/discussions>`__. Report security
problems :doc:`privately <security>`. Everyone taking part follows the
`Code of Conduct <https://github.com/Kuanhao-Chao/gffbase/blob/main/CODE_OF_CONDUCT.md>`__.

.. _contributing--set-up:

Set up
------

You need Python 3.11 to 3.15, `Rust <https://rustup.rs/>`__ 1.83 or newer, git and a C compiler (clang on
macOS, gcc on Linux, MSVC on Windows).

.. code-block:: bash

   git clone https://github.com/Kuanhao-Chao/gffbase.git
   cd gffbase
   python -m venv .venv
   source .venv/bin/activate              # Windows: .venv\Scripts\activate
   pip install -e ".[dev,test,all]"       # builds the Rust parser too

Check that the parser is there:

.. code-block:: bash

   python -c "import gffbase; print(gffbase.__version__)"      # 0.3.1
   python -c "import gffbase; print(gffbase.native_available())"   # True

After a change under ``rust/``, build it again:

.. code-block:: bash

   maturin develop --release

If maturin complains that both a virtual environment and a conda environment are active, run
``unset CONDA_PREFIX`` first.

Building the documentation takes Python 3.12 or newer and one more extra:

.. code-block:: bash

   pip install -e ".[docs]"

.. _contributing--test:

Test
----

.. code-block:: bash

   pytest                                              # the default tier, a few minutes
   pytest tests/test_modes.py                          # one file
   pytest -x                                           # stop at the first failure
   GFFBASE_TEST_DISABLE_RTREE=1 pytest                 # region queries without the R-tree
   pytest --cov=gffbase --cov-report=term-missing      # with coverage

A full run needs about 4 GB of temporary space, because the tests create many databases. If ``/tmp`` is
small, add ``--basetemp=/path/with/space``. To use several cores, install ``pytest-xdist`` and add
``-n 4 --dist loadfile``. The documentation tests need ``loadfile``, because the examples on a page run in
order.

:doc:`Testing and release gates <testing>` describes the other tiers.
The one to know is parity: if you change what a method returns, run ``pytest -m parity`` with ``gffutils``
installed.

On macOS with a conda Python, ``cargo test`` can stop with ``Library not loaded: @rpath/libpython3.X.dylib``.
Tell the loader where that library is:

.. code-block:: bash

   DYLD_LIBRARY_PATH="$(python -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR"))')" \
     cargo test --manifest-path rust/Cargo.toml

.. _contributing--lint:

Lint
----

CI runs these and requires them to pass:

.. code-block:: bash

   ruff check python/gffbase tests benchmarks tools
   ruff format --check python/gffbase tests benchmarks tools
   mypy

If you changed Rust code:

.. code-block:: bash

   cargo fmt --manifest-path rust/Cargo.toml --all -- --check
   cargo clippy --manifest-path rust/Cargo.toml --all-targets -- -D warnings
   cargo test --manifest-path rust/Cargo.toml

.. _contributing--documentation:

Documentation
-------------

.. code-block:: bash

   make -C docs html SPHINXOPTS="-W --keep-going"      # then open docs/build/html/index.html

The examples on every page run in the test suite, and the output shown under one must be what it
prints. ``CONTRIBUTING.md``, ``MIGRATION.md``, ``SECURITY.md`` and ``CHANGELOG.md`` each have a copy under
``docs/source/content/``, so change both.

Do not edit a table between ``BEGIN GENERATED`` and ``END GENERATED``. ``tools/gen_benchmark_tables.py``
writes those from the results of a benchmark run.

.. _contributing--benchmarks:

Benchmarks
----------

A change that is meant to make something faster needs numbers from before and after. The scripts are in
``benchmarks/``, and ``benchmarks/08_loops.py`` times common loops on two databases you already have.
:doc:`Benchmark methodology <methodology>` has the steps for the full
run behind the published tables. It takes several hours, and only the maintainer needs to do it.

Publish only what was measured. If a run hits its time limit, the result is "stopped after 90 minutes",
and nothing is estimated from it.

.. _contributing--open-a-pull-request:

Open a pull request
-------------------

For anything larger than a small fix, open an issue first, above all for a change to the public API or
to the database tables. Keep each pull request to one change.

Commit messages follow `Conventional Commits <https://www.conventionalcommits.org/>`__:

.. code-block:: text

   feat(parser): read directives that span several lines
   fix(ingest): keep the first of two RefSeq rows with one ID
   docs(cookbook): add an example for MANE Select
   perf(rtree): build the index while the rows load

Use the body to say why. A pull request needs:

- a test for new behaviour, and for a bug fix a test that fails without the fix
- the linters and tests above passing
- docstrings and documentation updated if the public API changed, and a line in the changelog
- the license header on a new ``.py`` or ``.rs`` file (copy it from another file)
- nothing unrelated, such as reformatting other files

A maintainer reviews it and may ask for changes. Pull requests are squashed into one commit when merged,
and your contribution is under the Apache 2.0 license.

These are not accepted:

- a change to the public API without the deprecation period in the
  :ref:`compatibility policy <installation--compatibility-policy>`
- a new dependency that was not discussed in an issue
- copied code without a compatible license and attribution
- a lower coverage limit

.. _contributing--find-your-way-around:

Find your way around
--------------------

- ``rust/src/parser.rs`` reads lines, and ``rust/src/validate.rs`` checks them.
- ``python/gffbase/_pyfallback/`` is the same parser in Python, for systems without the compiled one.
- ``python/gffbase/ingest.py`` builds the database, and ``rust/src/producer.rs`` does its work per record.
- ``python/gffbase/schema.py`` has the tables.
- ``python/gffbase/interface.py`` has ``FeatureDB`` and every query.
- ``tests/conftest.py`` has the shared fixtures.

:doc:`Architecture <architecture>` explains how these fit together, and
the changelog says why something changed.
