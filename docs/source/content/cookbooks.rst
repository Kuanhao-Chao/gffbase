.. _cookbooks--cookbooks:

Cookbooks
=========

Recipes for the annotations people use most. Each page starts from a file that ships with
gffbase or a download it names, so you can copy the examples in order and run them. CI
runs them too.

.. list-table::
   :header-rows: 1
   :widths: 40 60

   * - Cookbook
     - What it covers
   * - :doc:`GENCODE and Ensembl <cookbook_gencode_ensembl>`
     - Walking genes, filtering by biotype, BED12 tracks
   * - :doc:`NCBI RefSeq <cookbook_refseq>`
     - Accessions for chromosome names, CDSs on several lines, ``Dbxref``
   * - :doc:`MANE <cookbook_mane>`
     - ``MANE_Select`` and ``MANE_Plus_Clinical``, on the MANE v1.5 release
   * - :doc:`Machine learning workflows <cookbook_ml_workflows>`
     - Batched tables for PyTorch, Hugging Face ``datasets`` and polars

.. _cookbooks--conventions:

Before you start
----------------

Install gffbase with ``pip install gffbase``. Close each database when you are done with
it, or open it in a ``with`` block: while a handle that can write is open, no other
process can open the file. :doc:`Connections & concurrency <connections>` has the details.

.. toctree::
   :maxdepth: 1

   cookbook_gencode_ensembl
   cookbook_refseq
   cookbook_mane
   cookbook_ml_workflows
