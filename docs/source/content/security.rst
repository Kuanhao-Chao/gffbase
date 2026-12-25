.. _security--security-policy:

Security Policy
===============

.. _security--supported-versions:

Supported versions
------------------

.. list-table::
   :header-rows: 1
   :widths: 50 50

   * - Version
     - Supported
   * - 0.4.0, the newest release
     - ✅
   * - 0.3.1 and earlier
     - ❌ Upgrade to 0.4.0

Only the newest release gets fixes, security fixes included. It opens the databases that earlier releases built
(:ref:`compatibility policy <installation--compatibility-policy>`), so upgrading needs no migration. 0.3.1 is the
last release for Python 3.10.

Known problems in older releases:

- 0.3.0 fails in parts under DuckDB 2, which pip installs by default.
- 0.2.0 loses data without saying so, in the cases that 0.2.1 fixed.
- 0.1.0 has two SQL injection vulnerabilities, fixed in 0.2.0
  (`GHSA-5f5g-g3v5-prrg <https://github.com/Kuanhao-Chao/gffbase/security/advisories/GHSA-5f5g-g3v5-prrg>`__). If you
  cannot upgrade yet, apply the mitigations in the :doc:`SQL injection advisory <advisory_sql_injection>`.

.. _security--reporting-a-vulnerability:

Reporting a vulnerability
-------------------------

Please do not open a public issue for a security problem.

Report it through GitHub's
`private vulnerability reporting <https://github.com/Kuanhao-Chao/gffbase/security/advisories/new>`__,
or by email to kuanhao.chao@gmail.com with ``[gffbase security]`` in the subject.

Include, if you can:

- the versions of gffbase, Python and the operating system
- what ``gffbase.native_available()`` returns
- a small file or script that shows the problem
- what happened and what you expected

You should hear back within 3 working days, and get an assessment within 10. If the problem needs a fix, we
agree on a disclosure date with you, publish the fixed release together with a GitHub Security Advisory, and
credit you in it unless you prefer otherwise.

.. _security--scope:

Scope
-----

gffbase reads annotation files that may come from anyone, and runs SQL on a DuckDB database. In scope:

- memory errors in the Rust parser that a malformed GFF3 or GTF file can cause, such as crashes,
  out-of-bounds reads and unbounded allocation
- SQL injection through any parameter of the public API
- reading or writing files outside the database path, export path or ``GFFWriter`` target that was given
- running code by opening a database or parsing a file
- a small file that takes unbounded memory or CPU time

Out of scope:

- vulnerabilities in DuckDB, PyArrow or another dependency. Report those to that project. We raise the
  minimum version once a fix is out.
- attacks by someone who can already write to the database file or control the Python process
- memory and time in proportion to a file that is large

.. _security--a-note-on-featuredbexecute:

A note on ``FeatureDB.execute()``
---------------------------------

``FeatureDB.execute()`` runs any SQL you give it, and DuckDB's SQL can read and write local files (``read_csv``,
``COPY ... TO``). Passing it text from someone you do not trust gives them your process, and that is not a
vulnerability in gffbase. Every other method has to parameterize or check what reaches SQL, and one that
does not is in scope.
