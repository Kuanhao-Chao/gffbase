.. _contact--contact:

Contact
=======

.. _contact--bugs-questions-and-feature-requests:

Bugs, questions and feature requests
------------------------------------

`Open an issue on GitHub <https://github.com/Kuanhao-Chao/gffbase/issues>`__, so that others can find the
answer too. For a bug, include:

- the code or command that fails, short enough to run
- the whole traceback
- a few lines of the annotation that cause it, or the name and release of the file
- what this prints:

.. code-block:: python

   import sys

   import duckdb
   import gffbase

   print(gffbase.__version__, gffbase.native_available(), duckdb.__version__, sys.version, sys.platform)

.. _contact--security:

Security
--------

Report a vulnerability privately, as :doc:`the security policy <security>` describes. Please do not open a
public issue for one.

.. _contact--author:

Author
------

Kuan-Hao Chao, kuanhao.chao@gmail.com, `khchao.com <https://khchao.com/>`__,
`ORCID 0000-0003-3026-4266 <https://orcid.org/0000-0003-3026-4266>`__

.. _contact--contributing:

Contributing
------------

Pull requests are welcome. :doc:`contributing` has the setup, the tests and what a pull request needs.

.. _contact--other-tools:

Other tools
-----------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Tool
     - What it does
   * - `LiftOn <https://khchao.com/LiftOn/>`__
     - Accurate annotation lift-over combining DNA and protein alignment
   * - `OpenSpliceAI <https://khchao.com/OpenSpliceAI/>`__
     - An open, retrainable reimplementation of SpliceAI
   * - `Splam <https://khchao.com/splam/>`__
     - Splice-junction recognition and alignment cleanup
   * - `Shorkie <https://khchao.com/shorkie/>`__
     - Sequence-to-expression modelling in budding yeast
