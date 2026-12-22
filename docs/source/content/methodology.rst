.. _methodology--benchmark-methodology:

Benchmark methodology
=====================

The tables on the :doc:`Performance <performance>` page come from one run of
``benchmarks/06_mega.py`` with the 0.3.0 wheel. This page says how the run was made, what each number
means, and how to repeat it.

.. _methodology--reproducing-a-run:

Reproducing a run
-----------------

.. docs-test: skip reason="a benchmark run of several hours"

.. code-block:: bash

   git clone https://github.com/Kuanhao-Chao/gffbase && cd gffbase
   git checkout v0.3.0
   python -m venv bench-venv && . bench-venv/bin/activate

   pip download --no-deps --dest wheels gffbase==0.3.0
   pip install wheels/gffbase-0.3.0-*.whl duckdb==1.5.5 gffutils==0.14 psutil
   python benchmarks/download_corpora.py        # five files, about 257 MB

   export GFFBASE_BENCH_WHEEL=$(ls wheels/gffbase-0.3.0-*.whl)
   export GFFBASE_BENCH_WHEEL_SHA256=$(sha256sum "$GFFBASE_BENCH_WHEEL" | cut -d' ' -f1)
   taskset -c 0-7 \
       python benchmarks/06_mega.py --threads 8 --repeats 5 --legacy-timeout 5400 --publish
   python tools/gen_benchmark_tables.py --write

The published run took about three hours on Linux, with its databases on a local NVMe disk. It measured
an installed wheel, and the two ``GFFBASE_BENCH_WHEEL`` variables tie the results to that file. Do not
install the checkout with ``pip install -e .`` or put it on ``PYTHONPATH``, or the source tree is what you
measure.

To try it on one annotation, which takes about 5 minutes for MANE, replace ``--publish`` with ``--only mane``.

Without ``--publish`` the results go to ``benchmarks/out/``, which git ignores. With it they are also
copied to ``benchmarks/results/06_mega.<platform>.json``, the file the tables are made from. It is
refused if an annotation is missing, if the rows come from different runs, if the working tree has uncommitted changes, or if a row
lacks the evidence described below. ``benchmarks/results/06_mega.json`` is an older run on a Mac, kept
as it was.

``python tools/gen_benchmark_tables.py --check`` compares every published table with that file, and so
does the test suite.

A full run needs room for the largest pair of databases, about 16 GiB, because each pair is deleted once
it is measured. ``--keep-db KEY`` keeps one of them and ``--no-purge`` keeps all, which takes 38 GiB. Set
``GFFBASE_BENCH_OUT`` to use another disk.

.. _methodology--what-is-measured:

What is measured
----------------

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Column
     - How
   * - Ingest
     - Time around ``create_db()`` in a process of its own. Measured once.
   * - Peak RSS
     - Memory of that process and its children, read every 50 ms. For gffbase it includes a full validation with every attribute checked, so it is far above what ingest needs. :doc:`tuning` has the memory of ingest alone.
   * - Database size
     - The finished file
   * - Spatial queries per second
     - ``region(..., featuretype="exon")`` over 5,000 regions of 1 to 5 kb. Median of five passes after one that is thrown away.
   * - Batched extraction
     - ``children_batched(ids, format="arrow")`` for 5,000 genes, all levels. Median of five passes after one that is thrown away.

The regions are drawn with a fixed seed from the spans the features cover. In 0.3.0 the seed picked
from a list that DuckDB could return in any order, so compare queries per second within one run
only. From 0.4.0 the list is sorted, and the same annotation always gives the same regions.

.. _methodology--corpora:

Corpora
-------

GENCODE v49 basic as GTF and as GFF3, RefSeq GRCh38.p14, CHESS 3.1.3 and MANE v1.5 with Ensembl IDs.
:doc:`datasets` lists the files, and ``benchmarks/corpora.py`` pins each by URL, size and SHA-256.

.. _methodology--fairness:

Same work for both
------------------

- Both libraries get ``merge_strategy="create_unique"``. With the default, ``"error"``, both refuse
  RefSeq, MANE and GENCODE's GFF3, which repeat IDs.

- For the GENCODE GTF, both are told not to infer genes and transcripts, since the file has them.
  Left on, inference makes gffutils far slower, so the published setting is the one that favours
  gffutils.

- Each library runs in a process of its own and writes to the same disk.

- gffutils uses one thread. gffbase had 8, but more threads help it little (see
  :ref:`below <methodology--threads>`).

- Queries run right after the ingest, with the file already in the page cache.

Only gffbase is timed on queries. gffutils has no batched ones, and the run does not time its
``region()``. ``benchmarks/02_spatial.py`` compares region queries in both, on databases you keep with
``--keep-db``.

.. _methodology--equal-work-or-no-ratio:

When a speedup is printed
-------------------------

Only when both databases hold the same annotation. A signature covers every line, its attributes, the
parent links, all ancestors and the number of features of each type, and the two must match. Equal
feature counts are not enough.

The two libraries store some things in different ways, and the signature allows for three of them:

- The order of attribute keys on a line has no meaning in GFF or GTF, so keys are sorted. The order of
  one key's values is kept.

- gffutils stores parents and grandparents, and no ancestors beyond that. The signature works out the
  full set for both from the direct links, which must agree.

- gffutils does not split a value at a comma followed by a space, and gffbase does, as GFF3 says. Ten
  CHESS genes have such a value (``gene_name=ADAM6, RPS8P1``). The signature uses gffutils' reading for
  both. The difference itself is listed in ``tests/parity/deviations.toml``.

.. _methodology--capped-runs-and-why-there-are-no-extrapolated-numbers:

Runs that hit the time limit
----------------------------

``--legacy-timeout`` stops gffutils after 90 minutes. A run that is stopped has no time and gets no
speedup: the table says ``censored at 90 min``. Nothing is extrapolated. In the published run no ingest
came near the limit.

.. _methodology--what-the-ingest-numbers-do-and-do-not-say:

How far to trust an ingest time
-------------------------------

Each ingest was timed once. To see how much one timing varies, the same wheel ingested the same files
again, on the same eight cores:

.. list-table::
   :header-rows: 1

   * - Corpus
     - Runs
     - Fastest and slowest
     - Spread
     - Published
   * - MANE v1.5
     - 5
     - 14.9 s, 15.2 s
     - 2.3%
     - 15.6 s
   * - CHESS 3.1.3
     - 5
     - 36.0 s, 36.5 s
     - 1.4%
     - 37.0 s
   * - RefSeq GRCh38.p14
     - 3
     - 118.8 s, 119.3 s
     - 0.5%
     - 124.9 s
   * - GENCODE v49 (GTF)
     - 3
     - 208.2 s, 208.7 s
     - 0.3%
     - 215.6 s
   * - GENCODE v49 (GFF3)
     - 3
     - 191.1 s, 192.5 s
     - 0.7%
     - 193.1 s

The published times are 0.7% to 4.9% above the medians of these runs. During the published run, test
suites were using the machine's other processor for the first four corpora. gffutils was not timed
again, so treat a ratio close to 1 as a tie.

.. _methodology--attributes:

Time follows attributes
~~~~~~~~~~~~~~~~~~~~~~~

Ingest time depends more on how many attribute values a file has than on how many features:

.. list-table::
   :header-rows: 1

   * - Corpus
     - Attribute values
     - Per feature
     - gffbase, values per second
     - gffutils, values per second
   * - MANE v1.5
     - 6,711,851
     - 12.8
     - 429,800
     - 148,700
   * - GENCODE v49 (GFF3)
     - 108,289,882
     - 17.9
     - 560,900
     - 185,200
   * - GENCODE v49 (GTF)
     - 96,291,901
     - 15.9
     - 446,700
     - 232,400
   * - RefSeq GRCh38.p14
     - 55,104,379
     - 11.2
     - 441,200
     - 140,900
   * - CHESS 3.1.3
     - 7,063,651
     - 2.6
     - 190,800
     - 52,700

CHESS has few attributes, so the work done once per feature takes a larger share of its time. That work
costs gffutils more, which is why CHESS has the largest speedup. GENCODE's GTF has the smallest because
gffutils is at its fastest there: with inference off, it only inserts rows. The values were counted in
the files themselves: the fields of column 9, with a GFF3 value split at its commas.

.. _methodology--threads:

More threads help little
~~~~~~~~~~~~~~~~~~~~~~~~

MANE took 15.8 to 16.1 s with 8, 32 and 128 DuckDB threads, while peak memory rose from 1.0 GiB to 1.2
and 1.6 GiB. That is why gffbase uses at most 8 unless told otherwise. Parsing runs on one core.

A sweep with the 0.2.0 release candidate, before ingest was rewritten, showed the same:

.. list-table::
   :header-rows: 1

   * - Corpus (0.2.0rc1)
     - 1 thread
     - 10 threads
     - Speedup
   * - MANE v1.5
     - 41.6 s
     - 36.0 s
     - 1.16×
   * - CHESS 3.1.3
     - 99.1 s
     - 94.6 s
     - 1.05×
   * - RefSeq GRCh38.p14
     - 425.4 s
     - 340.9 s
     - 1.25×
   * - GENCODE v49 (GTF)
     - 614.4 s
     - 498.3 s
     - 1.23×
   * - GENCODE v49 (GFF3)
     - 657.2 s
     - 534.8 s
     - 1.23×

.. _methodology--provenance:

What a results file records
---------------------------

The CPU, core count, memory and operating system; the versions of Python, DuckDB, PyArrow, gffutils and
gffbase; the SHA-256 of the wheel and of its compiled module; the git commit and whether the tree was
clean; and for each corpus the checksum of the input and every setting of the run:

.. docs-test: skip reason="reads a file from the repository"

.. code-block:: python

   import json

   with open("benchmarks/results/06_mega.linux-x86_64.json") as handle:
       run = json.load(handle)
   print(run["environment"]["artifact"]["wheel_sha256"])
   print(run["corpora"]["mane"]["params"])
