.. _installation--installation:

Installation
============

.. note::

   **This documentation describes gffbase 0.3.1**

   Verify ``gffbase.__version__`` after installing. Upgrading from 0.1.0 fixes two
   SQL injection vulnerabilities and includes breaking changes; read the
   :doc:`migration guide <migration>` first.

.. docs-test: skip reason="installs from PyPI"

.. code-block:: bash

   pip install gffbase

GFFBase publishes abi3 wheels: one binary per platform covers CPython 3.11
through 3.15, and installing one needs no Rust toolchain.

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Platform
     - Wheels
   * - Linux
     - ``x86_64``, ``aarch64`` (manylinux)
   * - macOS
     - ``x86_64``, ``arm64`` (Apple silicon)
   * - Windows
     - ``x86_64``

It installs two runtime dependencies: DuckDB, the storage engine, and
PyArrow, which carries parsed rows into DuckDB and is what the batched calls
return.

----

.. _installation--optional-extras:

Optional extras
---------------

Each extra enables one code path. Without the extra, that path raises an
error naming the package to install.

.. list-table::
   :header-rows: 1
   :widths: 34 33 33

   * - Extra
     - Install
     - Unlocks
   * - ``pandas``
     - ``pip install gffbase[pandas]``
     - ``format="df"`` on the batched APIs
   * - ``polars``
     - ``pip install gffbase[polars]``
     - ``format="polars"`` on the batched APIs
   * - ``fasta``
     - ``pip install gffbase[fasta]``
     - ``Feature.sequence()`` via ``pyfaidx``
   * - ``pybedtools``
     - ``pip install gffbase[pybedtools]``
     - ``to_bedtool()``, ``tsses()``
   * - ``biopython``
     - ``pip install gffbase[biopython]``
     - ``to_seqfeature()``, ``from_seqfeature()``
   * - ``plot``
     - ``pip install gffbase[plot]``
     - ``gffbase.contrib.plotting``
   * - ``all``
     - ``pip install gffbase[all]``
     - every integration above

----

.. _installation--verifying-the-install:

Verifying the install
---------------------

.. code-block:: python

   import gffbase

   print(gffbase.__version__)
   print(gffbase.native_available())   # True when the Rust extension is loaded

``native_available()`` is the one to check. Without the Rust extension,
GFFBase parses with a pure-Python fallback that builds the same database, only
more slowly. ``False`` on a platform that has wheels means the install went
wrong, not your data.

.. note::

   The R-tree index needs DuckDB's ``spatial`` extension, which DuckDB
   downloads the first time it is used. On a machine with no network access
   the download fails and GFFBase builds no R-tree. ``region()`` then scans
   the features table, which returns the same features more slowly, so nothing
   is raised. ``gffbase stats`` prints ``index R-tree`` for a database that
   has one.

----

.. _installation--installing-from-source:

Installing from source
----------------------

You need this only to work on GFFBase itself, or to build for a platform with
no wheel.

You need Rust 1.83 or later and `maturin <https://www.maturin.rs/>`__ 1.5 or
later.

.. docs-test: skip reason="clones and builds the repository"

.. code-block:: bash

   git clone https://github.com/Kuanhao-Chao/gffbase
   cd gffbase

   pip install -e ".[dev,test,all]"
   maturin develop --release --manifest-path rust/Cargo.toml

``maturin develop`` compiles the Rust extension and installs it into the
active environment alongside the Python sources. Use ``--release``: the parser
built without it is much slower than the wheels, so timings taken on it say
nothing about GFFBase.

Confirm it worked:

.. docs-test: skip reason="runs this test suite"

.. code-block:: bash

   python -c "import gffbase; print(gffbase.native_available())"   # True
   pytest -q

.. tip::

   To run ``cargo test`` on macOS from a conda environment, put libpython on
   the library search path first; the Rust unit tests link against it:

   .. docs-test: skip reason="runs cargo in a checkout"

   .. code-block:: bash

      DYLD_FALLBACK_LIBRARY_PATH="$(python -c 'import sysconfig;print(sysconfig.get_config_var("LIBDIR"))')" \
          cargo test --release --manifest-path rust/Cargo.toml

----

.. _installation--supported-versions:

Supported versions
------------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - 
     - Supported
   * - Python
     - 3.11, 3.12, 3.13, 3.14, 3.15
   * - DuckDB
     - ≥ 1.4.1, except 2.0.0
   * - PyArrow
     - ≥ 18.1
   * - Rust (source builds only)
     - ≥ 1.83

A CI job installs exactly the DuckDB and PyArrow floors and runs the whole
suite on them. CI also runs it on the newest DuckDB 1.5 and 2.x releases.

.. _installation--compatibility-policy:

Compatibility policy
~~~~~~~~~~~~~~~~~~~~

- Databases built by any earlier 0.x release keep opening, with the IDs and relations they were built with.
  One case needs a rebuild: a file with spaces around its equals signs (``ID = g1``) loaded before 0.3.0.
  Its IDs begin with a space that ``feature.attributes`` no longer shows, and ``gffbase validate``
  reports ``INV-12``.
- The documented API changes incompatibly only in a minor release (0.4 to 0.5, say),
  and only after a deprecation warning that has been in at least one minor release.
- Support for a Python or DuckDB line ends only in a minor release.
- Names that start with ``_`` are private and can change in any release.

.. _installation--duckdb-2:

DuckDB 2
~~~~~~~~

pip installs DuckDB 2 on every supported Python; an environment that pins
DuckDB 1.4.1 to 1.5.x keeps working. Two things to know:

- DuckDB 2.0.0 is excluded. When filtering a table in a file DuckDB 1.x
  wrote, it could miss rows holding NULL values, and every GFFBase database
  built under DuckDB 1.x is such a file. 2.0.1 fixed it. ``import gffbase``
  warns if 2.0.0 is installed anyway.
- A database file works under both. Under DuckDB 2, ``create_db`` writes the
  file in a format DuckDB 1.4.1 and later can open, rather than DuckDB 2's
  own, which DuckDB 1.x cannot open. See
  :ref:`connections--duckdb-versions-and-the-database-file`.
