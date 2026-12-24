.. _license--license:

License
=======

gffbase is released under the Apache License, Version 2.0.

.. code-block:: text

   Copyright 2026 Kuan-Hao Chao

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

The full text is in
`LICENSE <https://github.com/Kuanhao-Chao/gffbase/blob/main/LICENSE>`__, which is also in the wheel and the
source distribution.

.. _license--what-each-component-is-under:

What each component is under
----------------------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Component
     - Terms
   * - gffbase code and documentation
     - Apache-2.0, © 2026 Kuan-Hao Chao
   * - The Rust core (``rust/``)
     - Apache-2.0
   * - Vendored test fixtures under ``tests/data/upstream/``
     - Copied from ``gffutils``, MIT. ``PROVENANCE.md`` has the source commit and the license text
   * - DuckDB, PyArrow (runtime dependencies)
     - MIT and Apache-2.0. pip installs them; they are not redistributed here
   * - Annotation corpora
     - Not redistributed. Each comes from its publisher, under that publisher's terms: see :doc:`datasets`

.. _license--in-short:

In short
--------

You may use, change and distribute gffbase, commercially too. Keep the copyright and license notices, and
say what you changed in a file you modified. The license includes a patent grant and no warranty, and it
does not cover the annotation data you process.
