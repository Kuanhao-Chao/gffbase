.. _release_checklist--020rc1-release-checklist:

Release checklist (current: 0.4.0)
==================================

Everything up to step 4 can be done without asking. Moving ``main``, pushing a tag and publishing an
advisory each need the maintainer's explicit approval.

.. _release_checklist--1-freeze-the-candidate:

1. Freeze the candidate
-----------------------

- Work from a clean hardening branch and record the full commit SHA.
- Build an sdist and release wheel from that commit into an empty artifact
  directory.

- Record each artifact's SHA-256 and inspect its file list.
- Install the wheel into a clean environment and verify the Python package and
  native extension report exactly ``0.4.0`` and resolve inside that environment.

- Run the installed-wheel parser sentinels, CLI entry point, and small database
  round trip without repository ``PYTHONPATH`` injection.

.. _release_checklist--2-pass-correctness-gates:

2. Pass correctness gates
-------------------------

- Python default and B-tree suites, bounded property suite, parity suite, slow
  suite, Rust tests, lint, formatting, typing, and strict documentation build.

- Minimum supported DuckDB/PyArrow and current dependency environments.
- All five real corpora with the selected duplicate policy, full validation,
  and deterministic feature/relationship signatures.

- No unexpected skips, xfails, parser panics, partial database files, or native
  version mismatch.

.. _release_checklist--3-finish-benchmark-evidence:

3. Finish benchmark evidence
----------------------------

What a published number must rest on is one isolated canonical run of the five
corpora, measured on the installed artifact and admitted by the schema-v3
evidence contract. That contract is not advisory: it refuses a row whose
validation was sampled rather than exhaustive, refuses a run whose tree was
dirty or whose rows disagree about the commit, and refuses a speedup unless both
engines' correctness signatures match.

- Run all five corpora in one invocation, on the candidate wheel, with no
  repository ``PYTHONPATH``, exhaustive validation, and the canonical
  ``no-infer`` GTF arm. Write the databases to a local filesystem: the default
  output directory is inside the repository, and on network storage the ingest
  numbers measure the network.

- Pass ``--candidate-version`` with the version under test. The published tables stay tied to the version
  named in ``benchmarks/common.py``. Change that, and regenerate the tables, when the new results arrive.

- Verify input hashes, environment provenance, result schema, correctness
  signatures, and full-validation reports. A censored comparator is a result:
  it records its cap, reports no wall time, and publishes no ratio.

- Keep Linux and Mac measurements distinct. The macOS artifact is retained
  byte-for-byte under its own name and is never the target of a write;
  regenerate the documentation from the platform artifact.

- Re-run an affected canonical row after any source, dependency, input, or
  harness change.

The 36-job cluster campaign adds thread scaling, GTF-inference controls and a comparison with 0.1.0. It is
about seven times the work and a release does not need it. Say which of the two produced the published
numbers.

.. warning::

   **The campaign will not start under a campaign root on setgid storage.**
   ``preflight`` creates each run directory with ``os.mkdir(mode=0o700)`` and
   then requires the result to be exactly mode ``0700``. On a parent directory
   carrying the setgid bit -- the normal arrangement for group-shared cluster
   storage -- the kernel returns ``02700``, and the run aborts with *new run
   directory is not a private mode-0700 directory*. ``02700`` is exactly as
   private as ``0700``: setgid on a directory governs group inheritance and
   grants no access, which is why ``safe_io``'s ancestor allowlist already
   accepts it. The two checks disagree, and ``preflight`` is the stricter one.

   Until they are reconciled, point ``--campaign-root`` at a directory whose
   parent is not setgid (``chmod g-s`` on the parent, or a path under ``/tmp``).
   This does not affect the five-corpus canonical run, which does not go through
   ``preflight``.

.. _release_checklist--4-prepare-the-release-metadata:

4. Prepare the release metadata
-------------------------------

- Give the changelog heading (``## [0.4.0]``) the actual approved release date
  -- the tag date -- and the same ``date-released`` in ``CITATION.cff``.
  ``tools/release_policy.py`` refuses a stable version whose two dates differ.

- Change security and installation text from candidate language only after the
  public artifact is available.

- Confirm package, Cargo, Python, changelog, citation, and documentation version
  literals agree.

- Once CI passes on the release commit, start ``release.yml`` by hand with
  ``publish`` left at false. It runs every qualification job and builds and
  installs every artifact, as the tag will, and publishes nothing.

- Produce the proposed tag, artifact hashes, release notes, benchmark run ID,
  test summary and known limitations for review.

.. _release_checklist--5-release:

5. Release
----------

After the maintainer approves:

- Merge the release pull request into ``main`` with a merge commit, or fast-forward ``main``. Don't squash
  or rebase it: the rehearsal and the benchmark results name the release commit.
- Push the tag ``v0.4.0`` on ``main``. It starts ``release.yml``, which repeats the checks, builds and
  installs the files, and then waits.
- Approve the ``pypi`` deployment on the page of that run. Nothing reaches PyPI before the maintainer does
  this. The run then publishes and leaves a draft GitHub release.
- Install the release from PyPI into empty environments, on the oldest and the newest Python, and run a
  batched query. Check that the documentation site shows the new version.
- Publish the GitHub release notes.
- Build the two databases for ``tests/data/releases/`` with the published wheel (its ``PROVENANCE.md`` has
  the commands), so that later versions are tested against them.

A job that lost its machine or a download can be rerun on the same tag. GitHub refuses to move or delete a
``v*`` tag, so any other failure needs a fix and the next version number. The same goes for a failed upload:
never rebuild its files from another commit.
