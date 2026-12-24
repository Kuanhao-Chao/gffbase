# ---------------------------------------------------------------------------
# Author: Kuan-Hao Chao <kuanhao.chao@gmail.com>
# Copyright 2026 Kuan-Hao Chao
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ---------------------------------------------------------------------------
"""The `gffbase` command-line interface.

Argument names and output shapes follow `gffutils-cli` so a script written
against it keeps working. What does *not* follow it is the set of commands
that actually run: of the thirteen `gffutils-cli` defines, only five work.

    annotate      defined but never registered -- unreachable from the shell
    convert       defined but never registered
    clean         raises NotImplementedError
    common        raises NotImplementedError
    region        raises NotImplementedError
    fetch         raises TypeError -- `helpers.get_gff_db` returns a path
                  string on its common branch and the command indexes it as
                  though it were a database
    search        raises AttributeError -- it calls
                  `db.attribute_search(...)`, which exists nowhere in gffutils

So `create`, `children`, `parents`, `rmdups` and `sanitize` are the working
set upstream. Every command here works, including `region` and `search`, plus
`validate` and `migrate`, which are gffbase-only and are the natural CLI
surface for the schema-v2 work.

`argparse` deliberately: `gffutils-cli` needs `argh` and `argcomplete` as hard
runtime dependencies of the *library*, so importing gffutils at all pulls in a
CLI framework. gffbase adds no dependency for this.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable

__all__ = ["build_parser", "main"]

_DB_HELP = (
    "Database to use. A GFF or GTF file is also accepted and a database will "
    "be built in memory for you, which can take some time on a large file -- "
    "prefer `gffbase create` up front."
)


def _open(path: str):
    """Open a database read-only, or build one in memory from an annotation file.

    Unlike the upstream helper, this always returns a `FeatureDB`; there is no
    branch that hands back a path string.

    Every command that calls this only reads. Opened writable, `gffbase stats`
    took DuckDB's exclusive lock -- no other process could open the file while
    it ran -- and upgraded a v1 file in place as a side effect. A v1 file now
    opens in its compatibility mode, with a note saying how to upgrade it.
    """
    from gffbase.create_db import create_db
    from gffbase.helpers import is_gff_db
    from gffbase.interface import FeatureDB

    if is_gff_db(path):
        db = FeatureDB(path, read_only=True)
        if db._v1_shim:
            print(
                f"note: {path} uses database schema v1, so it was opened read-only in "
                f"compatibility mode. `gffbase migrate {path}` upgrades it in place.",
                file=sys.stderr,
            )
        return db
    return create_db(path, ":memory:", merge_strategy="merge", verbose=False)


def _emit(features, out=None) -> None:
    """Write features as GFF lines. Broken pipes are not errors here: `| head`
    closes the stream, and a traceback for that is noise."""
    stream = out or sys.stdout
    try:
        for feature in features:
            stream.write(str(feature) + "\n")
    except BrokenPipeError:  # pragma: no cover - depends on the consumer
        try:
            stream.close()
        except OSError:
            pass


def _split_ids(value: str | None) -> list[str] | None:
    if not value:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_create(args) -> int:
    from gffbase.create_db import create_db

    output = args.output or (args.filename + ".duckdb")
    db = create_db(
        args.filename,
        output,
        force=args.force,
        verbose=not args.quiet,
        merge_strategy=args.merge,
        disable_infer_genes=args.disable_infer_genes,
        disable_infer_transcripts=args.disable_infer_transcripts,
        mode=args.mode,
    )
    if not args.quiet:
        print(f"{output}: {db.count_features_of_type()} features", file=sys.stderr)
    return 0


def cmd_fetch(args) -> int:
    from gffbase.exceptions import FeatureNotFoundError

    db = _open(args.db)
    missing = False
    found = []
    for fid in _split_ids(args.ids) or []:
        try:
            found.append(db[fid])
        except FeatureNotFoundError:
            print(f"{fid} not found", file=sys.stderr)
            missing = True
    _emit(found)
    # A missing id is reported on stderr AND in the exit status, so a script
    # can tell. Upstream prints and exits 0.
    return 1 if missing else 0


def _walk(db, args, direction: str) -> int:
    exclude = set(_split_ids(args.exclude) or [])
    ids = _split_ids(args.ids)
    if not ids:
        ids = [f.id for f in db.features_of_type("gene")]

    step = db.children if direction == "children" else db.parents
    out = []
    for fid in ids:
        anchor = db[fid]
        if anchor.featuretype not in exclude and not args.exclude_self:
            out.append(anchor)
        # `level` is honoured. Upstream accepts `--limit` and raises
        # NotImplementedError for any value, while hardcoding a two-level walk.
        for feature in step(fid, level=args.level):
            if feature.featuretype not in exclude:
                out.append(feature)
    _emit(out)
    return 0


def cmd_children(args) -> int:
    return _walk(_open(args.db), args, "children")


def cmd_parents(args) -> int:
    return _walk(_open(args.db), args, "parents")


def cmd_region(args) -> int:
    """Upstream registers this and raises `NotImplementedError`."""
    db = _open(args.db)
    _emit(
        db.region(
            args.region,
            featuretype=_split_ids(args.featuretype),
            completely_within=args.completely_within,
        )
    )
    return 0


def cmd_search(args) -> int:
    """Upstream calls a `FeatureDB.attribute_search` that does not exist."""
    db = _open(args.db)
    _emit(db.attribute_search(args.text, featuretype=args.featuretype))
    return 0


def cmd_rmdups(args) -> int:
    from gffbase.create_db import create_db
    from gffbase.gffwriter import GFFWriter

    # Progress goes to stderr. Upstream prints its banner to stdout, where it
    # lands in the middle of the GFF it is writing.
    print(f"Removing duplicates from: {args.filename}", file=sys.stderr)
    db = create_db(args.filename, ":memory:", verbose=False, merge_strategy="merge")
    writer = (
        GFFWriter(args.filename, in_place=True) if args.in_place else GFFWriter(sys.stdout)  # type: ignore[arg-type]
    )
    for feature in db.all_features():
        writer.write_rec(feature)
    writer.close()
    return 0


def cmd_sanitize(args) -> int:
    from gffbase.helpers import sanitize_gff_file

    print(f"Sanitizing GFF {args.filename}", file=sys.stderr)
    sanitize_gff_file(args.filename, in_memory=not args.no_in_memory, in_place=args.in_place)
    return 0


def cmd_stats(args) -> int:
    """gffbase-only: a summary of what is actually in a database.

    The first question anyone asks of an unfamiliar annotation -- how many
    genes, which sequences, how deep does the hierarchy go -- and answering it
    otherwise means writing the same throwaway script every time.
    """
    db = _open(args.db)

    print(f"database    {args.db}")
    print(f"format      {db.fmt}")
    print(f"mode        {db.mode} (validation={db.validation}, on_error={db.on_error})")
    print(f"schema      v{db._schema_version}")
    print(f"index       {'R-tree' if db._rtree_built else 'none'}")
    print()

    total = db.count_features_of_type()
    print(f"features    {total:,}")

    counts = [(ft, db.count_features_of_type(ft)) for ft in db.featuretypes()]
    if counts:
        width = max(len(ft) for ft, _ in counts)
        print()
        print("by featuretype")
        for ft, n in sorted(counts, key=lambda kv: -kv[1]):
            share = 100 * n / total if total else 0
            print(f"  {ft:<{width}}  {n:>10,}  {share:5.1f}%")

    seqids = list(db.seqids())
    print()
    print(f"sequences   {len(seqids):,}")
    if seqids:
        shown = ", ".join(seqids[:8])
        print(f"  {shown}{' ...' if len(seqids) > 8 else ''}")

    n_multipart = db._read_n_multipart(db._read_meta())
    if n_multipart:
        print()
        print(f"discontinuous features  {n_multipart:,} (several input lines sharing one ID)")

    return 0


def cmd_validate(args) -> int:
    """gffbase-only: run the post-ingest invariants over an existing database."""
    from gffbase.validate import validate_db

    db = _open(args.db)
    # Every violation is printed in full below. The validator also logs each
    # one, and with no logging configured that copy reached stderr a second
    # time through logging's last-resort handler.
    validate_log = logging.getLogger("gffbase.validate")
    was_disabled = validate_log.disabled
    validate_log.disabled = True
    try:
        report = validate_db(db, level=args.level)
    finally:
        validate_log.disabled = was_disabled

    if args.format == "json":
        # stdout carries the document and nothing else, so it can be piped
        # straight into a parser; notes and the summary stay on stderr.
        print(report.to_json(strict=args.strict))
    else:
        _print_validation(report)

    summary = (
        f"{len(report.checked)} invariants checked, "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)"
    )
    print(summary, file=sys.stderr)
    if report.errors:
        return 1
    if report.warnings and args.strict:
        return 1
    return 0


def _print_validation(report) -> None:
    # A check that found violations was still *checked*, so it is in
    # `report.checked` too; printing it as `ok` contradicted its own ERROR or
    # WARN line. `ok` means the invariant held.
    violated = {f"{v.invariant} ({v.name})" for v in report.violations}
    for name in report.checked:
        if name not in violated:
            print(f"ok      {name}")
    for name in report.skipped:
        print(f"skipped {name}")

    # Errors and warnings are reported separately because they mean different
    # things: an error is a broken invariant, a warning is something the data
    # does that is legal but suspect. Only errors fail by default. Each line
    # carries the row count and example rows; continuation lines are indented
    # under the message.
    for label, violations in (("ERROR   ", report.errors), ("WARN    ", report.warnings)):
        for violation in violations:
            print(label + str(violation).replace("\n", "\n" + " " * len(label)), file=sys.stderr)


def cmd_migrate(args) -> int:
    """gffbase-only: upgrade a schema v1 database in place."""
    from gffbase.migrate import coalesce_multipart, migrate_v1_to_v2

    result = migrate_v1_to_v2(args.db)
    print(f"schema: {result.from_version} -> {result.to_version}", file=sys.stderr)
    if result.applied:
        print("applied: " + ", ".join(result.applied), file=sys.stderr)
    if args.coalesce:
        # Separate and opt-in: this one CHANGES query results, where the
        # migration proper is structural and does not.
        #
        # `coalesce_multipart` wants an open connection (or a FeatureDB),
        # unlike `migrate_v1_to_v2`, which also accepts a path. Passing the
        # path made every `--coalesce` invocation die with
        # `AttributeError: 'str' object has no attribute 'execute'`.
        # Opened through `FeatureDB` rather than `duckdb.connect`, because a
        # raw connection cannot modify a table carrying an R-tree index until
        # the spatial extension is loaded -- `Cannot bind index 'features',
        # unknown index type 'RTREE'`. `FeatureDB.__init__` does that load.
        from gffbase.interface import FeatureDB

        with FeatureDB(args.db) as db:
            fused = coalesce_multipart(db)
        print(f"coalesced {fused} multipart feature(s)", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gffbase",
        description="Query and build GFF/GTF databases.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    from gffbase import __version__

    parser.add_argument("--version", action="version", version=f"gffbase {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    def add(name: str, func: Callable, help_text: str):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    p = add("create", cmd_create, "Build a database from a GFF or GTF file.")
    p.add_argument("filename", help="GFF or GTF file to use")
    p.add_argument("--output", help='Database to create. Default: input + ".duckdb"')
    p.add_argument("--force", action="store_true", help="Overwrite an existing database")
    p.add_argument("--quiet", action="store_true", help="Suppress progress reporting")
    p.add_argument(
        "--merge",
        default="merge",
        choices=["error", "warning", "merge", "create_unique", "replace"],
        help="Strategy for duplicate IDs",
    )
    p.add_argument("--disable-infer-genes", action="store_true", help="GTF: do not infer genes")
    p.add_argument(
        "--disable-infer-transcripts", action="store_true", help="GTF: do not infer transcripts"
    )
    p.add_argument(
        "--mode", default="compat", choices=["compat", "strict"], help="Validation profile"
    )

    p = add("fetch", cmd_fetch, "Print features by ID.")
    p.add_argument("db", help=_DB_HELP)
    p.add_argument("ids", help="Comma-separated list of IDs to fetch")

    for name, func, what in (
        ("children", cmd_children, "children"),
        ("parents", cmd_parents, "parents"),
    ):
        p = add(name, func, f"Print the {what} of the given features.")
        p.add_argument("db", help=_DB_HELP)
        p.add_argument(
            "ids", nargs="?", help="Comma-separated IDs. Default: every gene in the database"
        )
        p.add_argument(
            "--level",
            type=int,
            default=None,
            help=f"Only {what} at this level. Default: all levels",
        )
        p.add_argument("--exclude", help="Comma-separated featuretypes to filter out")
        p.add_argument(
            "--exclude-self", action="store_true", help="Do not report the given features"
        )

    p = add("region", cmd_region, "Print features overlapping a genomic region.")
    p.add_argument("db", help=_DB_HELP)
    p.add_argument("region", help='Coordinates as "chrom:start-stop"')
    p.add_argument("--featuretype", help="Comma-separated featuretypes to restrict to")
    p.add_argument(
        "--completely-within",
        action="store_true",
        help="Only features contained entirely within the region",
    )

    p = add("search", cmd_search, "Search attribute values.")
    p.add_argument("db", help=_DB_HELP)
    p.add_argument("text", help="Text to search for. Case-insensitive; SQL LIKE syntax")
    p.add_argument("--featuretype", help="Restrict to one featuretype")

    p = add("rmdups", cmd_rmdups, "Remove duplicate features from a GFF file.")
    p.add_argument("filename", help="GFF or GTF file to use")
    p.add_argument("--in-place", action="store_true", help="Overwrite the input file")

    p = add("sanitize", cmd_sanitize, "Order coordinates and add a grep-able gene id.")
    p.add_argument("filename", help="GFF or GTF file (or database) to use")
    p.add_argument(
        "--no-in-memory",
        action="store_true",
        help="Build the database on disk rather than in memory",
    )
    p.add_argument("--in-place", action="store_true", help="Overwrite the input file")

    p = add("stats", cmd_stats, "Summarize what is in a database (gffbase only).")
    p.add_argument("db", help=_DB_HELP)

    p = add("validate", cmd_validate, "Check a database's invariants (gffbase only).")
    p.add_argument("db", help=_DB_HELP)
    p.add_argument("--level", default="full", choices=["fast", "full"], help="How much to check")
    p.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero on warnings too, not only on errors",
    )
    p.add_argument(
        "--format",
        default="text",
        choices=["text", "json"],
        help="text, or one JSON document on stdout (schema gffbase.validation/1)",
    )

    p = add("migrate", cmd_migrate, "Upgrade a schema v1 database in place (gffbase only).")
    p.add_argument("db", help="Database to upgrade")
    p.add_argument(
        "--coalesce",
        action="store_true",
        help="Also re-fuse v1's split multipart features. Changes query results, so opt-in.",
    )

    return parser


#: Set to show the full traceback for an error the CLI would otherwise report
#: in one line.
TRACEBACK_ENV = "GFFBASE_TRACEBACK"


def _user_errors() -> tuple[type[BaseException], ...]:
    """Errors that describe the input or the environment, not a gffbase bug.

    Every gffbase error subclasses `ValueError` (or is `FeatureNotFoundError`),
    as does the native `GFFFormatError`; `OSError` covers a missing or
    unreadable file; `duckdb.IOException` a database another process holds.
    """
    import duckdb

    from gffbase.exceptions import FeatureNotFoundError

    return (ValueError, FeatureNotFoundError, OSError, duckdb.IOException)


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. A user error prints one line and exits 1.

    It used to print a Python traceback -- for a malformed line, an existing
    output file, a locked database -- which buries the one line that says what
    to fix. `GFFBASE_TRACEBACK=1` restores the traceback; an unexpected
    exception (a gffbase bug) always shows it.
    """
    import os

    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("gffbase: interrupted", file=sys.stderr)
        return 130
    except _user_errors() as exc:
        if os.environ.get(TRACEBACK_ENV, "").lower() in ("1", "true", "yes"):
            raise
        name = type(exc).__name__
        print(f"gffbase {args.command}: {name}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - run as a script
    raise SystemExit(main())
