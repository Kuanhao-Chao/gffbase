<p align="center">
  <img src="https://raw.githubusercontent.com/Kuanhao-Chao/gffbase/main/docs/source/_static/logo.svg#gh-light-mode-only" alt="gffbase" width="62%">
  <img src="https://raw.githubusercontent.com/Kuanhao-Chao/gffbase/main/docs/source/_static/logo-white.svg#gh-dark-mode-only" alt="gffbase" width="62%">
</p>


[![PyPI version](https://img.shields.io/pypi/v/gffbase.svg)](https://pypi.org/project/gffbase/)
[![PyPI downloads](https://img.shields.io/pypi/dm/gffbase.svg)](https://pypi.org/project/gffbase/)
[![Python versions](https://img.shields.io/pypi/pyversions/gffbase.svg)](https://pypi.org/project/gffbase/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/Kuanhao-Chao/gffbase/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-khchao.com%2Fgffbase-blue.svg)](https://khchao.com/gffbase/)
[![CI](https://github.com/Kuanhao-Chao/gffbase/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Kuanhao-Chao/gffbase/actions/workflows/ci.yml)

## What is GFFBase?

GFFBase is a genome annotation database built for whole-genome GFF3 and GTF
files and for bulk extraction of features into machine-learning pipelines. It
pairs a Rust parser with DuckDB columnar storage and returns PyArrow tables,
and it keeps the API of [`gffutils`](https://github.com/daler/gffutils):
`FeatureDB`, `Feature`, `create_db`, `DataIterator`, `GFFWriter` and
`merge_criteria` work as they do there, so most scripts migrate by changing
one import line.

## Install

<!-- docs-test: skip reason="installs from PyPI" -->
```bash
pip install gffbase
```

Universal `abi3` wheels: one binary per platform covers CPython 3.11 through
3.15, and no Rust toolchain is needed. Source and development builds are in the
[installation guide](https://khchao.com/gffbase/content/installation.html). It also has the
[compatibility policy](https://khchao.com/gffbase/content/installation.html#installation-compatibility-policy):
what later releases may change.

> **0.4.0 is the current release.** A write that fails or is rolled back now
> leaves the database as it was, and a database built under DuckDB 2 also opens
> under DuckDB 1.x. It needs Python 3.11 or later. Coming from 0.3.0, upgrade:
> pip installs DuckDB 2, and parts of 0.3.0 fail under it. Coming from
> 0.2.0, upgrade: 0.2.1 fixed defects that silently lost data. Coming from
> 0.1.0, 0.2 and later fix two SQL injection vulnerabilities
> ([advisory](https://github.com/Kuanhao-Chao/gffbase/security/advisories/GHSA-5f5g-g3v5-prrg))
> and have breaking changes. All are in the
> [changelog](https://github.com/Kuanhao-Chao/gffbase/blob/main/CHANGELOG.md).

## Quick start

gffbase ships a few small annotation files for examples; this one is a gene
from GENCODE v19. `create_db` reads GTF or GFF3, gzipped or not, and tells
them apart by itself.

```python
import gffbase
from gffbase import create_db

path = gffbase.example_filename("gencode-v19.gtf")

with create_db(path, "gencode.duckdb", force=True) as db:
    # Walk one gene's hierarchy. GENCODE ids carry their version.
    for tx in db.children("ENSG00000223972.4", level=1, featuretype="transcript"):
        print(tx.id, tx.start, tx.end)          # ENST00000456328.2 11869 14409 ...

    # Features overlapping an interval, found through the R-tree.
    for exon in db.region("chr1:12000-12700", featuretype="exon"):
        print(exon.id, exon.start, exon.end)    # exon_1 11869 12227 ...
```

The same code runs on a whole genome; the
[datasets page](https://khchao.com/gffbase/content/datasets.html) gives the
GENCODE release the benchmarks use and how to download it.

Coming from `gffutils`? `import gffbase as gffutils` is usually the only change
you need. Read the [migration guide](https://khchao.com/gffbase/content/migration.html)
first, for the one loop pattern not to port unchanged.

## Bulk extraction without Python objects

Pulling every exon of tens of thousands of transcripts into a tensor is what
GFFBase was built for. A per-feature Python loop spends most of its time
allocating millions of objects it then throws away. One batched call is one
query instead: DuckDB builds the Arrow table and hands it to Python without
copying it, and no `Feature` object is made along the way.

```python
from gffbase import FeatureDB

db = FeatureDB("gencode.duckdb")
transcript_ids = [tx.id for tx in db.features_of_type("transcript")]

exons = db.children_batched(
    transcript_ids,              # any iterable of ids; 50,000 is fine
    featuretype="exon",
    format="arrow",              # or "df" for pandas, "polars" for polars
)
# The "anchor" column holds the input id of each row, so the rows can be
# grouped by transcript without another query.
```

```python
import torch

starts = torch.from_numpy(exons.column("start").to_numpy())
```

`region_batched()` and `parents_batched()` work the same way. One trade to
know: a loop over a gffbase iterator, such as
`for g in db.features_of_type("gene"): db.children(g)`, is answered from a
prefetch and takes 1.4 to 3.5 times as long as in `gffutils` (measured with
0.3.0), but a loop over ids you already hold, `for i in ids: db.children(i)`,
is much slower than `gffutils`, because each call is a DuckDB statement of its
own. That loop is what the batched API is for.

End-to-end PyTorch and Hugging Face pipelines are in the
[ML workflows cookbook](https://khchao.com/gffbase/content/cookbook_ml_workflows.html),
and every method has a snippet in the
[usage gallery](https://khchao.com/gffbase/content/usage_gallery.html).

## Measured against `gffutils`

Measured with gffbase 0.3.0 across five canonical human-genome annotations, in
one run on one machine from one commit: gffbase ingests each 1.92× to 3.62×
faster than `gffutils`, into a database 0.61× to 0.89× the size of its SQLite
file. The narrowest margin is GENCODE's GTF, where `gffutils` runs with parent
inference off and its GTF path is a plain bulk insert. 0.4.0 ingests as fast on
[the annotation measured with both](https://khchao.com/gffbase/content/performance.html#performance-040-against-03).

<!-- BEGIN GENERATED: corpus-table -->
| Corpus | Format | Lines | gffbase ingest | legacy ingest | speedup | peak RSS (ingest + full validation) | spatial qps | batched (5 k anchors) |
| --- | :--: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **GENCODE v49** (basic) | GTF | 6,068,892 | **3 min 36 s** | 6 min 54 s | **1.92×** | 53.47 GB | **728** ±1% (n=5) | 614 ms / 1.93 M desc |
| **GENCODE v49** (basic) | GFF3 | 6,066,054 | **3 min 13 s** | 9 min 45 s | **3.03×** | 61.93 GB | **770** ±1% (n=5) | 666 ms / 1.93 M desc |
| **RefSeq GRCh38.p14** | GFF3 | 4,932,571 | **2 min 5 s** | 6 min 31 s | **3.13×** | 26.69 GB | **588** ±1% (n=5) | 443 ms / 999 k desc |
| **CHESS 3.1.3** | GFF3 | 2,761,061 | **37.0 s** | 2 min 14 s | **3.62×** | 2.93 GB | **678** ±3% (n=5) | 155 ms / 161 k desc |
| **MANE v1.5** (Ensembl) | GFF3 | 524,834 | **15.6 s** | 45.1 s | **2.89×** | 4.00 GB | **890** ±0% (n=5) | 136 ms / 156 k desc |
<!-- END GENERATED: corpus-table -->

<!-- BEGIN GENERATED: benchmark-provenance -->
**Measured on** AMD EPYC 7702 64-Core Processor · 128 cores · 1007.22 GB RAM · Linux-5.14.0-503.15.1.el9_5.x86_64-x86_64-with-glibc2.34  
**Versions:** Python 3.11.16 · gffbase 0.3.0 · duckdb 1.5.5 · pyarrow 25.0.1 · gffutils 0.14  
**Commit:** `b5aacca33cb0` · **Run:** 2026-09-27T15:07:53Z  
*Generated from `benchmarks/results/06_mega.linux-x86_64.json` by `tools/gen_benchmark_tables.py`. Do not edit by hand.*
<!-- END GENERATED: benchmark-provenance -->

`peak RSS` measures ingest followed by validation at the full level with every
feature's attributes re-parsed. `validate_db` and `gffbase validate` run the
fast level by default, and re-parse a sample of 200 at the full level. A
speedup is
published only when both libraries' answers match, and every number comes
from a committed measurement file, which a test compares the tables against.
The [performance](https://khchao.com/gffbase/content/performance.html) and
[methodology](https://khchao.com/gffbase/content/methodology.html) pages have
the analysis per corpus, the fairness rules and the run-to-run spread.

## What's inside

- A streaming Rust parser (PyO3). It splits lines and fields with SIMD,
  decodes percent-escapes on the way in and encodes them on the way out, keeps
  a `;` inside a quoted GTF value, reads gzip and single-file tar archives
  directly, and raises `GFFFormatError` with the line number.
- A Rust ingest stage that resolves ids and duplicates and batches rows into
  DuckDB as Arrow, with no Python object per record and memory held to a
  budget.
- DuckDB storage: an 11-table schema and 3 compatibility views, GTF genes and
  transcripts inferred in SQL, a closure table of every ancestor and
  descendant, and an R-tree, banded by sequence, built during ingest.
- Query routing: `region()` uses the R-tree, or scans when there is none;
  `children()` and `parents()` read the closure table, and inside a loop over
  a gffbase iterator they are answered from a prefetch.
- Noisy input: byte-order marks, CR line endings, CDS-only and AUGUSTUS GTF,
  Liftoff ids and truncated gzip are read as their authors meant, and
  reported ([noisy files](https://khchao.com/gffbase/content/noisy_files.html)).
- Batched calls: `children_batched`, `parents_batched` and `region_batched`
  return a `pyarrow.Table`, a pandas `DataFrame` or a polars `DataFrame`.
- The `gffutils` API, plus `bed12`, `interfeatures`, an `execute()` for SQL
  and `export_sqlite()`. Every remaining difference from `gffutils` 0.14 is
  listed and tested.
- Discontinuous features: lines sharing one `ID` are one feature, with a phase
  per segment, `covered_length` and `explode_segments=`.
- A command line, `gffbase create|fetch|children|parents|region|search|rmdups|sanitize|stats|validate|migrate`,
  validation at two depths, and in-place migration of a schema v1 database.

## Documentation

Full site: **[khchao.com/gffbase](https://khchao.com/gffbase/)**

| Page | What's there |
| --- | --- |
| [Quickstart](https://khchao.com/gffbase/content/quickstart.html) | A walkthrough on a small demo annotation |
| [Migration guide](https://khchao.com/gffbase/content/migration.html) | Drop-in checklist, and the one loop pattern to batch |
| [Noisy files](https://khchao.com/gffbase/content/noisy_files.html) | What gffbase does with each non-standard input |
| [Tuning](https://khchao.com/gffbase/content/tuning.html) | Threads, the memory budget, ingest stages, when to batch |
| [Usage gallery](https://khchao.com/gffbase/content/usage_gallery.html) | Every public method, copy-pasteable |
| [Cookbooks](https://khchao.com/gffbase/content/cookbooks.html) | GENCODE/Ensembl, RefSeq, MANE, ML workflows |
| [Performance](https://khchao.com/gffbase/content/performance.html) | The numbers, and what they do not claim |
| [Command line](https://khchao.com/gffbase/content/cli.html) | Every `gffbase` subcommand |
| [API reference](https://khchao.com/gffbase/content/api.html) | Full signatures and docstrings |
| [FAQ](https://khchao.com/gffbase/content/faq.html) and [troubleshooting](https://khchao.com/gffbase/content/troubleshooting.html) | Short answers; errors organized by message |

## Contributing

Pull requests, bug reports and feature suggestions are welcome.
[`CONTRIBUTING.md`](https://github.com/Kuanhao-Chao/gffbase/blob/main/CONTRIBUTING.md) covers the Rust and Python
development setup, the test suite and its coverage gates, branch naming and the
PR checklist. The repository ships
[issue](https://github.com/Kuanhao-Chao/gffbase/tree/main/.github/ISSUE_TEMPLATE) and
[pull-request](https://github.com/Kuanhao-Chao/gffbase/blob/main/.github/PULL_REQUEST_TEMPLATE.md) templates.

## License

Apache License 2.0; see [`LICENSE`](https://github.com/Kuanhao-Chao/gffbase/blob/main/LICENSE).

## Citation

If GFFBase contributes to your research, please cite it:

```bibtex
@software{chao_gffbase_2026,
  author  = {Chao, Kuan-Hao},
  title   = {{GFFBase}: Rust-accelerated GFF3/GTF parser with a
             DuckDB-backed storage engine and zero-copy PyArrow interface},
  year    = 2026,
  version = {0.4.0},
  url     = {https://github.com/Kuanhao-Chao/gffbase},
}
```

The repository also ships a [`CITATION.cff`](https://github.com/Kuanhao-Chao/gffbase/blob/main/CITATION.cff), so
GitHub's "Cite this repository" button produces an up-to-date reference.
Per-version DOIs, when available, are tracked on the [releases page](https://github.com/Kuanhao-Chao/gffbase/releases).
