.. _citation--citation:

Citation
========

If you use gffbase in your research, please cite it:

   Chao, K.-H. (2026). *GFFBase: Rust-accelerated GFF3/GTF parser with a
   DuckDB-backed storage engine and zero-copy PyArrow interface* (Version 0.4.0)
   [Computer software]. https://github.com/Kuanhao-Chao/gffbase

.. _citation--bibtex:

BibTeX
------

.. code-block:: bibtex

   @software{chao_gffbase_2026,
     author  = {Chao, Kuan-Hao},
     title   = {{GFFBase}: Rust-accelerated GFF3/GTF parser with a
                DuckDB-backed storage engine and zero-copy PyArrow interface},
     year    = 2026,
     version = {0.4.0},
     url     = {https://github.com/Kuanhao-Chao/gffbase},
   }

Give the version you used, which ``gffbase.__version__`` prints. The "Cite this repository" button on
`GitHub <https://github.com/Kuanhao-Chao/gffbase>`__ has the same entry in other formats.

.. _citation--what-gffbase-is-built-on:

What gffbase is built on
------------------------

gffbase follows the API of ``gffutils`` and uses its test files. If you moved from it, cite it too:

   Dale, R. ``gffutils``: a Python package for working with GFF and GTF files.
   https://github.com/daler/gffutils

The database is DuckDB, and the tables that ``to_table()`` and the batched methods return are Apache Arrow:

   Raasveldt, M. & Mühleisen, H. (2019). *DuckDB: an Embeddable Analytical Database.* SIGMOD.

   Apache Arrow. https://arrow.apache.org/

.. _citation--the-annotation-you-used:

The annotation you used
-----------------------

Cite the annotation and its release as well. :doc:`Datasets <datasets>` links to GENCODE, RefSeq, MANE and
CHESS.
