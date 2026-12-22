---
name: Bug report
about: GFFBase fails, or does something its documentation or gffutils says it should not.
title: "[bug] <short summary>"
labels: ["bug", "triage"]
assignees: []
---

<!-- Security problem? Report it privately instead: https://khchao.com/gffbase/content/security.html -->

## What happened

<!-- What you did, what you expected, and what you got instead. -->

## Code that shows it

<!-- The shortest code or command that fails. If it needs an input file, paste the lines that cause it.
If it only happens with a large annotation, say which one: its URL and release. Please do not attach it. -->

```python
import gffbase

```

```text
##gff-version 3
```

## Output

<!-- The whole traceback, or the wrong result. -->

```text

```

## Versions

<!-- Paste what this prints:
python -c "import sys, duckdb, gffbase, pyarrow; print(gffbase.__version__, gffbase.native_available(), duckdb.__version__, pyarrow.__version__, sys.version, sys.platform)"
-->

```text

```

<!-- If you know: did an earlier version of gffbase or DuckDB work? -->
