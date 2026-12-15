# DuckDB 2 storage fixture

`hierarchy.duckdb.gz` is a **real** gffbase database built under DuckDB 2.0.1,
in DuckDB 2's own storage format, which DuckDB 1.x cannot read. gffbase does
not write that format by default -- under DuckDB 2 it builds files in DuckDB
1.4's format, which every supported DuckDB opens -- but such files exist: built
with `pragmas={"storage_compatibility_version": "latest"}`, or by gffbase 0.3.1
under DuckDB 2. This file exists so both sides of that are tested against
bytes DuckDB 2 actually wrote:

- under DuckDB 1.x, opening it must raise gffbase's `SchemaVersionError`,
  which says what happened and what to do, not DuckDB's bare
  "version number 999" `IOException`;
- under DuckDB 2.x, it must open and answer like any other database.

| | |
|---|---|
| Built by | branch `fix/duckdb-2-compat`, the commit that adds this file |
| gffbase version | 0.3.0 |
| DuckDB version | 2.0.1 (pyarrow 26.0.1, Python 3.13) |
| Source file | `../hierarchy.gff3` |
| Built with | `create_db(src, dst)`, when DuckDB 2's own format was the default |

Stored gzipped (`gzip -9 -n`): DuckDB 2 allocates 256 KiB blocks, so the raw
file is ~4.5 MB and compresses to ~12 KB.

## Regenerating

In an environment with `duckdb==2.0.1`. Without the `pragmas`, gffbase now
builds a file DuckDB 1.x can open, and the tests that need this one fail:

    python -c "import gffbase; gffbase.create_db(
        'tests/data/hierarchy.gff3', '/tmp/hierarchy.duckdb',
        pragmas={'storage_compatibility_version': 'latest'}).conn.close()"
    gzip -9 -n -c /tmp/hierarchy.duckdb > tests/data/duckdb2/hierarchy.duckdb.gz
