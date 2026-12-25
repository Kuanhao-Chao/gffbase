# Databases built by published releases

gffbase promises that a database from any earlier 0.x release keeps opening
(the compatibility policy, `docs/source/content/installation.rst`). These files
were built by the wheels on PyPI, so the test checks that against the bytes
users have. `../v1/` has one from before schema v2.

| File | Built by | Built with |
|---|---|---|
| `0.2.1-compat.duckdb.gz` | gffbase 0.2.1 | `merge_strategy="create_unique"`, no R-tree |
| `0.2.1-strict.duckdb.gz` | gffbase 0.2.1 | `mode="strict"`, with an R-tree |
| `0.3.0-compat.duckdb.gz` | gffbase 0.3.0 | `merge_strategy="create_unique"`, no R-tree |
| `0.3.0-strict.duckdb.gz` | gffbase 0.3.0 | `mode="strict"`, with an R-tree |
| `0.3.1-compat.duckdb.gz` | gffbase 0.3.1 | `merge_strategy="create_unique"`, no R-tree |
| `0.3.1-strict.duckdb.gz` | gffbase 0.3.1 | `mode="strict"`, with an R-tree |
| `0.4.0-compat.duckdb.gz` | gffbase 0.4.0 | `merge_strategy="create_unique"`, no R-tree |
| `0.4.0-strict.duckdb.gz` | gffbase 0.4.0 | `mode="strict"`, with an R-tree |

All eight come from `source.gff3` in this directory, with DuckDB 1.5.5, PyArrow
27.0.0 and Python 3.12 on macOS arm64. They are stored gzipped, because DuckDB
allocates about 6 MB for each.

`spaced/0.3.0-compat.duckdb.gz` was built by gffbase 0.3.0 in the same way, without an R-tree, from
`spaced/source.gff3`, whose column 9 has spaces on both sides of its semicolons. 0.3.0 kept the space in the IDs
(`g1 `) and 0.4.0 doesn't, so the database has to be read the way it was built. It needs no copy from later releases.

## Adding a release

Once a version is on PyPI, build its two files with that wheel:

    python -m venv /tmp/old && /tmp/old/bin/pip install gffbase==X.Y.Z duckdb==1.5.5
    GFFBASE_TEST_DISABLE_RTREE=1 /tmp/old/bin/python -I -c "import gffbase; gffbase.create_db(
        'tests/data/releases/source.gff3', '/tmp/compat.duckdb',
        merge_strategy='create_unique').conn.close()"
    /tmp/old/bin/python -I -c "import gffbase; gffbase.create_db(
        'tests/data/releases/source.gff3', '/tmp/strict.duckdb', mode='strict').conn.close()"
    gzip -9 -n -c /tmp/compat.duckdb > tests/data/releases/X.Y.Z-compat.duckdb.gz
    gzip -9 -n -c /tmp/strict.duckdb > tests/data/releases/X.Y.Z-strict.duckdb.gz

Then add the version to the table above and to `tests/test_released_databases.py`, which names every release it expects.
