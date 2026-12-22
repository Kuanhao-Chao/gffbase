API reference
=============

Import from ``gffbase`` itself: every name in ``gffbase.__all__`` is public, and so are the modules
on this page. :ref:`installation--compatibility-policy` says how these may change. Names that start
with an underscore can change in any release.

:doc:`usage_gallery` has an example of every ``FeatureDB`` method, and :doc:`migration` compares the
API with gffutils.

The database
------------

:func:`gffbase.create_db` returns a ``FeatureDB``. ``gffbase.FeatureDB(path)`` opens one that exists.

.. autoclass:: gffbase.interface.FeatureDB
   :members:
   :undoc-members:
   :show-inheritance:

Building a database
-------------------

.. autofunction:: gffbase.create_db.create_db

.. autofunction:: gffbase.ingest.from_file

.. autoclass:: gffbase.ingest.IngestStats
   :members:

Features
--------

.. autoclass:: gffbase.feature.Feature
   :members:
   :show-inheritance:

.. autoclass:: gffbase.feature.MultipartFeature
   :members:
   :show-inheritance:

.. autoclass:: gffbase.feature.FeatureSegment
   :members:

.. autoclass:: gffbase.feature.ParsedFeature
   :no-index:

   What the parser yields: the nine columns of one line, before it is in a database. The fields have
   the same names as those of ``Feature``.

Parsing
-------

.. autofunction:: gffbase.parser.parse_gff

.. autofunction:: gffbase.parser.parse_bytes

.. autofunction:: gffbase.parser.detect_dialect

.. autofunction:: gffbase.parser.native_available

Reading and writing
-------------------

.. autoclass:: gffbase.iterators.DataIterator
   :members:

.. autoclass:: gffbase.gffwriter.GFFWriter
   :members:

.. autofunction:: gffbase.sqlite_export.export_sqlite

Merge criteria
--------------

Rules for ``FeatureDB.merge`` and ``merge_all``.

.. automodule:: gffbase.merge_criteria
   :members:

Validation and migration
------------------------

.. automodule:: gffbase.validate
   :members:

.. automodule:: gffbase.migrate
   :members:

Exceptions
----------

.. automodule:: gffbase.exceptions
   :members:
   :show-inheritance:

Other packages
--------------

Each needs its extra: ``pip install 'gffbase[biopython]'``, ``'gffbase[pybedtools]'`` or
``'gffbase[plot]'``.

.. autofunction:: gffbase.biopython_integration.to_seqfeature

.. autofunction:: gffbase.biopython_integration.from_seqfeature

.. autofunction:: gffbase.pybedtools_integration.to_bedtool

.. autofunction:: gffbase.pybedtools_integration.tsses

.. autoclass:: gffbase.contrib.plotting.Gene
   :members:

Modules named as in gffutils
----------------------------

A script that imports these from gffutils finds the same names here.

.. automodule:: gffbase.attributes

.. automodule:: gffbase.constants

.. automodule:: gffbase.helpers
   :members:

.. automodule:: gffbase.inspect
   :members:

.. automodule:: gffbase.convert
   :members:

.. automodule:: gffbase.bins
   :members:
