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
"""Execute the Python snippets in the documentation.

Documentation code rots silently. `docs/cookbooks/index.md` claimed every
snippet had been validated while its own opening example opened two `FeatureDB`
handles and closed neither -- which, once the connection took an exclusive
DuckDB lock, taught readers a leak. Nothing caught it because nothing ran it.

So: every fenced ``python`` block in the docs is executed here, against the
small vendored fixtures in `tests/data/`.

Notebook semantics
------------------
A documentation page reads top to bottom, and its examples build on each
other: `usage_gallery.md` defines ``gene`` in one block and uses it in the
next five. So blocks in a file share ONE accumulating namespace, exactly as a
reader stepping through the page would experience them. A failure in an early
block therefore fails the later blocks that depend on it -- which is correct,
because a reader following the page would be stuck at the same point.

Opting OUT is explicit
----------------------
A block runs unless it is marked, which is the important half of the design. If
skipping were the default, a newly-added broken snippet would be silently
ignored; this way it fails until someone either fixes it or says in writing why
it cannot run.

Mark a block with an HTML comment on the line(s) before its fence::

    <!-- docs-test: skip reason="needs the multi-GB GENCODE corpus" -->
    ```python
    db = create_db("gencode.v49.annotation.gtf.gz", "gencode.duckdb")
    ```

Directives:

``skip reason="..."``
    Do not execute, and do not contribute names to the page's namespace. A
    reason is mandatory -- `test_every_skip_states_a_reason` fails without
    one, so the exemption list cannot quietly grow.

``isolated``
    Execute in a fresh namespace instead of the page's, for a block that
    deliberately redefines something.

``pandas``
    Exclude the block from the minimum-dependency documentation run and execute
    it in the dedicated ``pandas_docs`` gate, where ``gffbase[pandas]`` is an
    explicit dependency. A missing pandas install is a failure in that gate.
    The examples above it on the page run first, in a namespace and a directory
    of its own.

``rtree``
    What the block prints depends on there being an R-tree. It is skipped where
    none can be built: without the spatial extension, or with
    ``GFFBASE_TEST_DISABLE_RTREE`` set.

``corpus key="..."``
    The block reads a real annotation: one of the pinned corpora in
    `benchmarks/corpora.py`, named by its key. It runs under ``-m corpus``, in a
    page namespace and working directory of its own, where the corpus file is
    linked under its own filename -- so the block names the file exactly as a
    reader who downloaded it would. Not downloaded, it is skipped.

Shell examples
--------------
``bash`` blocks run too, through ``bash``, one working directory per page shared
with the page's Python blocks, so a file one writes the other can read. ``gffbase``
and ``python`` there are the interpreter running the tests. The directives are
the same; a block that installs, downloads or builds says so in a ``skip``. One
that is not skipped may run only the commands in ``_SHELL_COMMANDS``, which is
checked before anything runs: a page's ``pip install`` must never reach the
machine that is testing the page.

A block nested in another directive -- a ``warning``, a ``tip``, a list item --
counts like any other: it runs, or says why not.

Each page starts with nothing imported and in an empty directory, as its reader
does, and its blocks run in order. ``corpus`` blocks run in a tier of their own,
so they cannot use what the page's other blocks define.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(__file__).parent / "data"
pytestmark = pytest.mark.filterwarnings("error::UserWarning")

# This module executes the documentation, so it needs the documentation. The
# sdist ships `tests/`, `tools/`, `benchmarks/` and `.github/` but not
# `docs/` -- a Sphinx tree is not part of an installed package. Without it the
# extractor finds only README.md and MIGRATION.md, and the three guards that
# exist to catch "the extractor stopped matching anything" fire on the
# absence of the corpus rather than on a real regression. A module-level skip
# says that once, instead of three misleading failures.
if not (REPO_ROOT / "docs" / "source").is_dir():
    pytest.skip(
        "docs/ is not shipped in the sdist; executable-documentation checks are checkout-only",
        allow_module_level=True,
    )

# A missing import is exempt only when the snippet directly imports one of
# these deliberately external packages. Internal typos and missing transitive
# dependencies must fail: both previously disappeared behind the blanket
# ``except ModuleNotFoundError: skip`` below.
OPTIONAL_TOP_LEVEL_IMPORTS = frozenset({"datasets", "gffutils", "pyfaidx", "torch"})

#: Optional packages an example can need without importing them, for
#: `format="polars"` or for `to_numpy()` on an Arrow column. The error says
#: which one, and it is an excuse only where that package is not installed.
OPTIONAL_RESULT_PACKAGES = frozenset({"numpy", "pandas", "polars"})

#: Files whose Python blocks are executed. Everything a user is likely to
#: copy from, which includes the two root documents rendered on GitHub and PyPI.
DOC_ROOTS = ["docs/source", "README.md", "MIGRATION.md"]

#: Markdown fences. Still needed: the two root documents stay Markdown because
#: GitHub and PyPI render them, even though the site itself is now RST.
#: The code languages extracted. `text` is console output or a listing, paired
#: with the block above it; the others run.
SHELL_LANGS = frozenset({"bash", "console", "shell", "sh"})
_LANGS = "python|text|bash|console|shell|sh"

_FENCE = re.compile(
    r"(?P<directives>(?:^[ \t]*<!--[ \t]*docs-test:[^\n]*-->[ \t]*\n)*)"
    rf"^```(?P<lang>{_LANGS})\n(?P<body>.*?)^```",
    re.M | re.S,
)
_DIRECTIVE = re.compile(r"<!--\s*docs-test:\s*(?P<verb>\w+)(?P<rest>[^>]*?)-->")

#: The RST equivalent. A `code-block` body is an indented block, so it runs
#: until the first non-blank line indented no deeper than the directive; the
#: body is dedented before execution. A directive may itself be indented --
#: nested in a `warning`, a `tip` or a list item -- and its blocks count like
#: any other: this pattern once matched only directives at the margin, so
#: nested examples were neither run nor counted as skipped, and one of them
#: was a SyntaxError. Directives are RST comments carrying the same text the
#: HTML comments did, so the vocabulary did not change with the markup.
_RST_BLOCK = re.compile(
    r"(?P<directives>(?:^[ \t]*\.\.[ \t]+docs-test:[^\n]*\n[ \t]*\n?)*)"
    rf"^(?P<indent>[ \t]*)\.\.[ \t]+code-block::[ \t]*(?P<lang>{_LANGS})[ \t]*\n"
    r"[ \t]*\n"
    r"(?P<body>(?:[ \t]*\n|(?P=indent)[ \t]+[^\n]*\n)+)",
    re.M,
)
_RST_DIRECTIVE = re.compile(r"\.\.\s+docs-test:\s*(?P<verb>\w+)(?P<rest>[^\n]*)")
_REASON = re.compile(r'reason\s*=\s*"(?P<reason>[^"]*)"')
_KEY = re.compile(r'key\s*=\s*"(?P<key>[^"]*)"')


class Snippet:
    """One fenced ``python`` block, with its file, line and directives."""

    __slots__ = ("path", "line", "code", "verb", "reason", "lang", "key", "expected_output")

    def __init__(
        self,
        path: Path,
        line: int,
        code: str,
        verb: str,
        reason: str,
        lang: str = "python",
        key: str = "",
    ):
        self.path = path
        self.line = line
        self.code = code
        self.verb = verb
        self.reason = reason
        self.lang = lang
        #: The corpus a `corpus` block reads, by its key in `benchmarks/corpora.py`.
        self.key = key
        #: A ```text block immediately following this one, when it is labelled
        #: as this snippet's console output. Verified, not decorative.
        self.expected_output: str | None = None

    @property
    def id(self) -> str:
        return f"{self.path.relative_to(REPO_ROOT)}:{self.line}"

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<Snippet {self.id} verb={self.verb!r}>"


#: Pages under `docs/source/content/` that are generated mirrors of a root
#: Markdown file. Both copies carry the same snippets, so parsing both would
#: execute every one of them twice -- and report a skip count that had silently
#: doubled. The root document is the canonical source: GitHub and PyPI render
#: it, and it is what a contributor edits.
_MIRRORED = {"migration", "changelog", "contributing", "security"}


def _doc_files() -> list[Path]:
    files: list[Path] = []
    for root in DOC_ROOTS:
        path = REPO_ROOT / root
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*.rst") if p.stem not in _MIRRORED))
            files.extend(sorted(path.rglob("*.md")))
        elif path.is_file():
            files.append(path)
    return files


def _parse(path: Path) -> list[Snippet]:
    text = path.read_text(encoding="utf-8")
    rst = path.suffix == ".rst"
    pattern = _RST_BLOCK if rst else _FENCE
    directive_pattern = _RST_DIRECTIVE if rst else _DIRECTIVE
    out: list[Snippet] = []
    for match in pattern.finditer(text):
        verb, reason, key = "run", "", ""
        for directive in directive_pattern.finditer(match.group("directives") or ""):
            verb = directive.group("verb")
            found = _REASON.search(directive.group("rest") or "")
            reason = found.group("reason") if found else ""
            named = _KEY.search(directive.group("rest") or "")
            key = named.group("key") if named else ""
        line = text.count("\n", 0, match.start("body")) + 1
        body = match.group("body")
        if rst:
            # The block is indented under its directive; run what the reader
            # would copy, not the indentation the markup needed.
            body = textwrap.dedent(body).strip("\n") + "\n"
        out.append(Snippet(path, line, body, verb, reason, match.group("lang"), key))

    # Pair `console output` text blocks with the python or shell block above them.
    # Writing the output by hand is exactly as rot-prone as the benchmark
    # tables were -- the first draft of `docs/gallery.md` already had one
    # transcribed wrong -- so a block that claims to be output gets checked
    # against the output.
    paired: list[Snippet] = []
    for snippet in out:
        if (
            snippet.lang == "text"
            and snippet.verb == "skip"
            and "console output" in snippet.reason
            and paired
            and (paired[-1].lang == "python" or paired[-1].lang in SHELL_LANGS)
        ):
            paired[-1].expected_output = snippet.code
            continue
        paired.append(snippet)
    return paired


def _all_snippets() -> list[Snippet]:
    return [s for path in _doc_files() for s in _parse(path)]


ALL_SNIPPETS = _all_snippets()
RUNNABLE = [
    s for s in ALL_SNIPPETS if s.lang == "python" and s.verb in {"run", "isolated", "rtree"}
]
PANDAS_SNIPPETS = [s for s in ALL_SNIPPETS if s.lang == "python" and s.verb == "pandas"]
SHELL_RUNNABLE = [
    s for s in ALL_SNIPPETS if s.lang in SHELL_LANGS and s.verb in {"run", "isolated", "rtree"}
]
CORPUS_SNIPPETS = [s for s in ALL_SNIPPETS if s.verb == "corpus"]


# ---------------------------------------------------------------------------
# Fixtures the snippets are executed against
# ---------------------------------------------------------------------------


def _namespace() -> dict:
    """What a documentation snippet starts with: nothing, like the reader.

    A database, the public names and some paths used to be bound here, so a
    page could open with `create_db(HIERARCHY_PATH, ...)` and pass.
    """
    return {"__name__": "__docs__"}


def _as_shown(output: str) -> str:
    """Output as a page shows it: tabs expanded as a terminal does, because a
    page cannot hold one (see the tab test), and no trailing spaces."""
    return "\n".join(line.expandtabs().rstrip() for line in output.strip().splitlines())


def _close_quietly(namespace: dict) -> None:
    for value in list(namespace.values()):
        close = getattr(value, "close", None)
        if close is not None and value.__class__.__name__ in {"FeatureDB", "GFFWriter"}:
            try:
                close()
            except Exception:  # pragma: no cover - teardown must not mask a failure
                pass


def _is_allowed_missing_import(snippet: Snippet, missing: str | None) -> bool:
    """Whether *missing* is a direct, explicitly allowlisted snippet import."""
    if missing not in OPTIONAL_TOP_LEVEL_IMPORTS:
        return False
    direct = re.compile(
        rf"^\s*(?:import\s+{re.escape(missing)}(?:\s|$)|"
        rf"from\s+{re.escape(missing)}(?:\.|\s))",
        re.MULTILINE,
    )
    return direct.search(snippet.code) is not None


def _missing_result_package(exc: ImportError) -> str | None:
    """The package in `OPTIONAL_RESULT_PACKAGES` that *exc* names, if it is not installed."""
    import importlib.util

    for name in sorted(OPTIONAL_RESULT_PACKAGES):
        named = re.search(rf"\b{name}\b", str(exc), re.IGNORECASE)
        if named and importlib.util.find_spec(name) is None:
            return name
    return None


# One accumulating namespace AND one working directory per document, built
# lazily. The directory matters as much as the namespace: `quickstart.md`
# writes `demo.gff3` in its first block and opens it in the second, which only
# works if both run in the same place -- exactly as they would for a reader.
_PAGE_STATE: dict[Path, dict] = {}
_PAGE_CWD: dict[Path, Path] = {}
#: The same for `corpus` blocks, which run in their own tier: kept apart, so a
#: page's default blocks never depend on what only the corpus tier ran.
_CORPUS_PAGE_STATE: dict[Path, dict] = {}
_CORPUS_PAGE_CWD: dict[Path, Path] = {}


def _page_cwd(snippet: Snippet, tmp_path_factory, cwds: dict[Path, Path]) -> Path:
    """The working directory a page's blocks share, made on first use."""
    cwd = cwds.get(snippet.path)
    if cwd is None or not cwd.is_dir():
        # `tmp_path_factory`, NOT `tmp_path`: this project sets
        # `tmp_path_retention_policy = "failed"`, so a passing test's
        # `tmp_path` is deleted the moment it finishes -- and the next
        # block on the page would then chdir into a directory that no
        # longer holds the file the previous block wrote.
        cwd = tmp_path_factory.mktemp("docs-" + snippet.path.stem)
        cwds[snippet.path] = cwd
    return cwd


def _corpus_file(key: str) -> Path:
    """The downloaded corpus `key` names, or a skip saying how to get it."""
    from benchmarks.corpora import CORPORA, EXTENDED_CORPORA, corpus_path

    record = next((c for c in (*CORPORA, *EXTENDED_CORPORA) if c["key"] == key), None)
    assert record is not None, f"no pinned corpus has the key {key!r}"
    path = corpus_path(record)
    if not path.is_file():
        how = "--extended" if record in EXTENDED_CORPORA else f"--only {key}"
        pytest.skip(
            f"{record['filename']} not downloaded: python benchmarks/download_corpora.py {how}"
        )
    return path


def _require_rtree(snippet: Snippet) -> None:
    from gffbase.ingest import _rtree_disabled_by_env, _try_load_spatial

    if _rtree_disabled_by_env() or not _try_load_spatial(duckdb.connect()):
        pytest.skip(f"{snippet.id} shows the output for a database with an R-tree")


def _link_corpus(snippet: Snippet, cwd: Path) -> None:
    """Make the corpus a `corpus` block reads appear in its working directory
    under its own filename, as it would for a reader who downloaded it."""
    source = _corpus_file(snippet.key)
    link = cwd / source.name
    if not link.exists():
        if sys.platform == "win32":
            pytest.skip("corpus examples link the corpus file, which needs POSIX")
        link.symlink_to(source)


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


def _run_snippet(snippet: Snippet, tmp_path, tmp_path_factory, monkeypatch):
    """A documented example must actually work.

    Failure here means the documentation tells a user to do something that
    raises. Fix the documentation, or mark the block with a reason if it
    genuinely cannot run against a 400-byte fixture.
    """
    if snippet.verb == "rtree":
        _require_rtree(snippet)
    if snippet.verb == "isolated":
        monkeypatch.chdir(tmp_path)
        namespace = _namespace()
    else:
        corpus = snippet.verb == "corpus"
        states = _CORPUS_PAGE_STATE if corpus else _PAGE_STATE
        cwd = _page_cwd(snippet, tmp_path_factory, _CORPUS_PAGE_CWD if corpus else _PAGE_CWD)
        if corpus:
            _link_corpus(snippet, cwd)
        monkeypatch.chdir(cwd)
        namespace = states.get(snippet.path)
        if namespace is None:
            namespace = _namespace()
            states[snippet.path] = namespace
    try:
        _execute(snippet, namespace)
    finally:
        if snippet.verb == "isolated":
            _close_quietly(namespace)


def _execute(snippet: Snippet, namespace: dict) -> None:
    """Run a Python example in `namespace` and compare what it prints with the
    console output the page shows under it, if any."""
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            exec(compile(snippet.code, snippet.id, "exec"), namespace)  # noqa: S102
    except ImportError as exc:
        # Skipped rather than passed, so a developer with the optional package
        # still runs it and ``-rs`` reports the exact unchecked example.
        missing = (
            exc.name
            if isinstance(exc, ModuleNotFoundError)
            and _is_allowed_missing_import(snippet, exc.name)
            else _missing_result_package(exc)
        )
        if missing is None:
            raise
        pytest.skip(f"{snippet.id} needs the optional package {missing!r}")
    except Exception as exc:
        raise AssertionError(
            f"documentation snippet at {snippet.id} raised "
            f"{type(exc).__name__}: {exc}\n\n{snippet.code}"
        ) from exc

    if snippet.expected_output is not None:
        actual, expected = _as_shown(captured.getvalue()), _as_shown(snippet.expected_output)
        assert actual == expected, (
            f"the console output shown under {snippet.id} is not what the "
            f"snippet prints.\n\nshown in the docs:\n{expected}\n\n"
            f"actually printed:\n{actual}"
        )


#: The commands a shell example may run. `python` is limited further, below.
_SHELL_COMMANDS = frozenset(
    {"gffbase", "python", "cat", "echo", "grep", "head", "ls", "sort", "wc"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


def _shell_commands(code: str) -> list[list[str]]:
    """The words of each command in `code`, without assignments and redirections.

    Reads the plain shell the pages use. Anything it cannot see through, such as
    a command substitution or a heredoc, is a ValueError.
    """
    if re.search(r"`|\$\(|<<|<\(", code):
        raise ValueError("command substitution and heredocs are not checked")
    code = re.sub(r"\\\n", " ", code)
    code = re.sub(r"(?m)(^|\s)#(\s.*)?$", r"\1", code)
    lexer = shlex.shlex(code, posix=True, punctuation_chars=";|&()<>\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    commands: list[list[str]] = [[]]
    redirected = False
    for token in lexer:
        if set(token) <= set(";|&()<>\n"):
            redirected = bool(set(token) & set("<>"))
            if not redirected:
                commands.append([])
        elif redirected:
            redirected = False
        elif commands[-1] or not _ASSIGNMENT.match(token):
            commands[-1].append(token)
    return [words for words in commands if words]


def _shell_objection(code: str) -> str | None:
    """Why this suite must not run a shell example, or None."""
    try:
        commands = _shell_commands(code)
    except ValueError as exc:
        return str(exc)
    for name, *args in commands:
        if name not in _SHELL_COMMANDS:
            return f"runs {name!r}, which is not in _SHELL_COMMANDS"
        if name == "python":
            own_script = bool(args) and args[0].endswith(".py") and "/" not in args[0]
            if not (args[:1] == ["-c"] or args[:2] == ["-m", "gffbase"] or own_script):
                return f"runs python {' '.join(args[:2])}"
    return None


def _run_shell(snippet: Snippet, cwd: Path) -> None:
    """Run a shell example the way a reader would, in `cwd`, and compare what it
    prints with the console output the page shows under it, if any."""
    objection = _shell_objection(snippet.code)
    assert objection is None, f"{snippet.id} {objection}; not run"
    if sys.platform == "win32":
        pytest.skip("the documentation's shell examples are POSIX shell")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash on PATH")
    # `gffbase` and `python` are the interpreter running these tests -- the one
    # whose gffbase is under test -- whatever else is on PATH.
    script = (
        "set -eo pipefail\n"
        f'python() {{ "{sys.executable}" "$@"; }}\n'
        f'gffbase() {{ "{sys.executable}" -m gffbase "$@"; }}\n' + snippet.code
    )
    # Unbuffered, so stdout and stderr interleave as they would on a terminal.
    # The system's own PATH: no `pip` or `conda` the tester has set up is on it.
    # A relative PYTHONPATH names nothing from the page's directory.
    pythonpath = os.environ.get("PYTHONPATH", "")
    env = {
        **os.environ,
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": os.pathsep.join(
            map(os.path.abspath, filter(None, pythonpath.split(os.pathsep)))
        ),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [bash, "-c", script],
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=900,
    )
    assert proc.returncode == 0, (
        f"documentation shell example at {snippet.id} exited {proc.returncode}:\n"
        f"{snippet.code}\n--- output ---\n{proc.stdout}"
    )
    if snippet.expected_output is not None:
        actual, expected = _as_shown(proc.stdout), _as_shown(snippet.expected_output)
        assert actual == expected, (
            f"the console output shown under {snippet.id} is not what the "
            f"example prints.\n\nshown in the docs:\n{expected}\n\nactually printed:\n{actual}"
        )


@pytest.mark.parametrize("snippet", RUNNABLE, ids=lambda s: s.id)
def test_documentation_snippet_runs(snippet: Snippet, tmp_path, tmp_path_factory, monkeypatch):
    """The minimum-dependency documentation examples execute without pandas."""
    _run_snippet(snippet, tmp_path, tmp_path_factory, monkeypatch)


def test_every_shell_example_that_runs_is_one_this_suite_may_run():
    """An example that installs, clones or builds would do so on the machine
    running the tests, in whichever environment its `pip` belongs to."""
    unsafe = [
        f"{s.id} {objection}"
        for s in ALL_SNIPPETS
        if s.lang in SHELL_LANGS and s.verb != "skip" and (objection := _shell_objection(s.code))
    ]
    assert not unsafe, 'mark these `skip reason="..."`:\n  ' + "\n  ".join(unsafe)


@pytest.mark.parametrize(
    "code",
    [
        "pip install gffbase",
        "python -m pip install gffbase",
        "python benchmarks/download_corpora.py",
        "PIP_USER=1 pip install gffbase",
        "gffbase --version; pip install gffbase",
        "gffbase --version && pip install gffbase",
        "gffbase stats a.duckdb  # what is in it\npip install gffbase",
        "# it's the first step\npip install gffbase",
        "gffbase stats \\\n  a.duckdb\npip install gffbase",
        "cat < a.txt | pip install -r /dev/stdin",
        "(pip install gffbase)",
        'echo "$(pip install gffbase)"',
        "echo `pip install gffbase`",
        "gffbase stats 'unfinished",
        "git clone https://example.invalid/x",
        "/opt/tool/bin/pip install gffbase",
    ],
)
def test_a_shell_example_that_would_change_the_machine_is_refused(code):
    assert _shell_objection(code)


@pytest.mark.parametrize(
    "code",
    [
        "gffbase --version",
        "GFFBASE_THREADS=4 python my_script.py",
        'python -c "import gffbase; print(gffbase.native_available())"   # True',
        "gffbase rmdups in.gff3 > out.gff3 2> log.txt\ncat out.gff3 | head -3",
        "# Validate it\ngffbase validate a.duckdb \\\n  --level full",
    ],
)
def test_a_shell_example_that_only_uses_gffbase_is_allowed(code):
    assert _shell_objection(code) is None


@pytest.mark.parametrize("snippet", SHELL_RUNNABLE, ids=lambda s: s.id)
def test_documentation_shell_example_runs(snippet: Snippet, tmp_path, tmp_path_factory):
    """A shell example runs, in its page's working directory, and prints what
    the page says it prints."""
    if snippet.verb == "rtree":
        _require_rtree(snippet)
    cwd = (
        tmp_path if snippet.verb == "isolated" else _page_cwd(snippet, tmp_path_factory, _PAGE_CWD)
    )
    _run_shell(snippet, cwd)


@pytest.mark.corpus
@pytest.mark.parametrize("snippet", CORPUS_SNIPPETS, ids=lambda s: s.id)
def test_corpus_documentation_example_runs(snippet, tmp_path, tmp_path_factory, monkeypatch):
    """An example that reads a real annotation runs against the pinned file."""
    if snippet.lang in SHELL_LANGS:
        cwd = _page_cwd(snippet, tmp_path_factory, _CORPUS_PAGE_CWD)
        _link_corpus(snippet, cwd)
        _run_shell(snippet, cwd)
    else:
        _run_snippet(snippet, tmp_path, tmp_path_factory, monkeypatch)


def _python_examples_above(snippet: Snippet) -> list[Snippet]:
    """What a reader has run by the time they reach `snippet`."""
    return [
        s
        for s in ALL_SNIPPETS
        if s.path == snippet.path
        and s.line < snippet.line
        and s.lang == "python"
        and s.verb in {"run", "rtree", "pandas"}
    ]


@pytest.mark.pandas_docs
@pytest.mark.parametrize("snippet", PANDAS_SNIPPETS, ids=lambda s: s.id)
def test_pandas_documentation_snippet_runs(snippet, tmp_path, monkeypatch):
    """Pandas-specific examples run only in the environment that promises pandas.

    The examples above one on its page run first, since this tier leaves them out.
    """
    monkeypatch.chdir(tmp_path)
    namespace = _namespace()
    try:
        for earlier in _python_examples_above(snippet):
            with contextlib.suppress(pytest.skip.Exception):
                if earlier.verb == "rtree":
                    _require_rtree(earlier)
                _execute(earlier, namespace)
        _execute(snippet, namespace)
    finally:
        _close_quietly(namespace)


def test_every_skip_states_a_reason():
    """An exemption has to say why, so the list cannot quietly grow.

    A bare `skip` is indistinguishable from "this was broken and someone made
    the failure go away", which is the failure mode this whole module exists
    to prevent.
    """
    bare = [s.id for s in ALL_SNIPPETS if s.verb == "skip" and not s.reason.strip()]
    assert not bare, (
        "documentation snippets skipped without a reason: "
        + ", ".join(bare)
        + '\nUse: <!-- docs-test: skip reason="..." -->'
    )


def test_every_directive_is_recognised():
    """Catch a typo'd directive, which would otherwise silently mean `run`."""
    known = {"run", "skip", "isolated", "pandas", "corpus", "rtree"}
    unknown = [(s.id, s.verb) for s in ALL_SNIPPETS if s.verb not in known]
    assert not unknown, f"unrecognised docs-test directives: {unknown}"


def test_every_corpus_example_names_a_pinned_corpus():
    """A `corpus` block names its file by a key in `benchmarks/corpora.py`,
    which pins the URL and digest the reader is told to fetch."""
    from benchmarks.corpora import CORPORA, EXTENDED_CORPORA

    keys = {str(c["key"]) for c in (*CORPORA, *EXTENDED_CORPORA)}
    bad = [(s.id, s.key) for s in CORPUS_SNIPPETS if s.key not in keys]
    assert not bad, f"corpus examples naming no pinned corpus: {bad}"
    code: dict[tuple[Path, str | None], str] = {}
    for snippet in CORPUS_SNIPPETS:
        page = (snippet.path, snippet.key)
        code[page] = code.get(page, "") + snippet.code
    for (path, key), text in code.items():
        filename = next(
            str(c["filename"]) for c in (*CORPORA, *EXTENDED_CORPORA) if c["key"] == key
        )
        assert filename in text, (
            f"{path.name} has examples marked as reading {key!r}, and none names "
            f"{filename}, the file a reader downloads"
        )


def test_the_usage_gallery_covers_every_public_method():
    """The page says it has an example of every public method. It left out
    eight, `all_features()` and `to_table()` among them, and called one that
    does not exist."""
    from gffbase import FeatureDB

    page = (REPO_ROOT / "docs/source/content/usage_gallery.rst").read_text(encoding="utf-8")
    public = [name for name in dir(FeatureDB) if not name.startswith("_") and name != "conn"]
    missing = [name for name in public if not re.search(rf"\b{name}\b", page)]
    assert not missing, f"FeatureDB members the usage gallery never shows: {missing}"


def test_no_documentation_page_has_a_literal_tab():
    """Sphinx expands tabs to spaces when it renders a page, so a GFF line
    typed with literal tabs reaches a reader as spaces: the quickstart's first
    example wrote a file gffbase could not read, once copied from the site.
    Write ``\\t`` in a string instead."""
    offenders = []
    for path in _doc_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "\t" in line:
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{number}")
    assert not offenders, "literal tabs in documentation: " + ", ".join(offenders)


def test_the_docs_actually_contain_executable_snippets():
    """Guard against the extractor silently matching nothing.

    If a future docs restructure moved every example into a tabbed block or a
    snippet include, this module would pass by testing zero snippets -- which
    looks identical to passing by testing everything.
    """
    assert len(RUNNABLE) >= 40, (
        f"only {len(RUNNABLE)} runnable snippets found across {len(_doc_files())} "
        "documents; the extractor is probably not matching the fences any more"
    )


def test_generic_snippets_do_not_require_pandas():
    offenders = [snippet.id for snippet in RUNNABLE if 'format="df"' in snippet.code]
    assert not offenders, f"generic docs snippets request pandas: {offenders}"


def test_pandas_examples_are_explicit_and_exercised():
    assert PANDAS_SNIPPETS, "no explicit pandas documentation snippets were found"
    assert all('format="df"' in snippet.code for snippet in PANDAS_SNIPPETS)


def _synthetic_snippet(code: str) -> Snippet:
    return Snippet(REPO_ROOT / "docs" / "synthetic-import-test.md", 1, code, "isolated", "")


def test_allowlisted_direct_optional_import_is_the_only_missing_import_skip(
    tmp_path, tmp_path_factory, monkeypatch
):
    snippet = _synthetic_snippet("import torch\n")
    real_import = __import__

    def missing_torch(name, *args, **kwargs):
        if name == "torch":
            raise ModuleNotFoundError("No module named 'torch'", name="torch")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", missing_torch)
    with pytest.raises(pytest.skip.Exception, match="optional package 'torch'"):
        _run_snippet(snippet, tmp_path, tmp_path_factory, monkeypatch)


@pytest.mark.parametrize(
    "code",
    [
        "import gffbase.nonexistent\n",
        "import not_an_allowlisted_package\n",
        "import torch\nraise ModuleNotFoundError('broken torch dependency', name='torch._broken')\n",
    ],
)
def test_internal_unlisted_and_transitive_import_failures_are_not_skipped(
    code, tmp_path, tmp_path_factory, monkeypatch
):
    snippet = _synthetic_snippet(code)
    with pytest.raises(ModuleNotFoundError):
        _run_snippet(snippet, tmp_path, tmp_path_factory, monkeypatch)


@pytest.mark.parametrize(
    "message",
    [
        "format='polars' requires the optional polars package (pip install 'gffbase[polars]')",
        "Cannot return a numpy.ndarray if NumPy is not present",
    ],
)
@pytest.mark.parametrize("installed", [False, True])
def test_a_result_format_whose_package_is_missing_is_skipped(
    message, installed, tmp_path, tmp_path_factory, monkeypatch
):
    """The floors job installs neither; with the package installed the same error is a failure."""
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if installed else None)
    snippet = _synthetic_snippet(f"raise ImportError({message!r})\n")
    with pytest.raises(ImportError if installed else pytest.skip.Exception):
        _run_snippet(snippet, tmp_path, tmp_path_factory, monkeypatch)


def test_a_shell_example_finds_what_a_relative_pythonpath_names(tmp_path, monkeypatch):
    """The pure-Python release job runs with `PYTHONPATH=python`. An example runs
    in a directory of its own, where that names nothing."""
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "only_here.py").write_text("print('found')\n", encoding="utf-8")
    (tmp_path / "page").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "lib")
    snippet = _synthetic_snippet("python -c 'import only_here'\n")
    snippet.expected_output = "found\n"
    _run_shell(snippet, tmp_path / "page")


def test_a_pandas_example_can_use_what_the_page_defined_above_it():
    """The pandas tier runs these alone, and two of them failed because `db` was
    made in an example the tier leaves out."""
    for snippet in PANDAS_SNIPPETS:
        above = _python_examples_above(snippet)
        assert all(s.path == snippet.path and s.line < snippet.line for s in above)
        assert any("db = " in s.code or "as db" in s.code for s in above), snippet.id


#: How many snippets are currently exempt. A RATCHET, not a target: lower it
#: when you make a snippet runnable, never raise it to make a failure go away.
#:
#: An example that needs a file can write it, or take one that ships in the
#: package (`gffbase.example_filename`), so a placeholder name is no reason.
#:
#: Six of the exemptions will stay: the SQL injection advisory demonstrates the
#: attacks, so its blocks are payloads and elided before/after fragments. A
#: runnable one would be a working exploit sitting in the documentation.
MAX_SKIPPED = 8


#: The same ratchet for shell examples. The exempt ones install packages,
#: clone the repository, download corpora or build from source.
MAX_SHELL_SKIPPED = 18


def test_the_shell_skip_list_does_not_grow():
    skipped = [s for s in ALL_SNIPPETS if s.lang in SHELL_LANGS and s.verb == "skip"]
    assert len(skipped) <= MAX_SHELL_SKIPPED, (
        f"{len(skipped)} shell examples are skipped, up from {MAX_SHELL_SKIPPED}: "
        + ", ".join(s.id for s in skipped)
    )
    if len(skipped) < MAX_SHELL_SKIPPED:
        pytest.fail(f"lower MAX_SHELL_SKIPPED to {len(skipped)}")


def test_the_skip_list_does_not_grow():
    """Exemptions may be removed, never added.

    Without a ratchet the easiest way to fix a failing snippet is to skip it,
    and the executable-documentation guarantee erodes one commit at a time.
    """
    # Python blocks only. A ```text block is never runnable Python -- it is
    # console output or a file listing -- so counting one would inflate the
    # scoreboard without anything having been exempted.
    skipped = [s for s in ALL_SNIPPETS if s.lang == "python" and s.verb == "skip"]
    assert len(skipped) <= MAX_SKIPPED, (
        f"{len(skipped)} snippets are skipped, up from {MAX_SKIPPED}. "
        "Make the new one runnable, or justify raising MAX_SKIPPED in the "
        "commit message."
    )
    if len(skipped) < MAX_SKIPPED:
        pytest.fail(
            f"good news: only {len(skipped)} snippets are skipped now, "
            f"down from {MAX_SKIPPED}. Lower MAX_SKIPPED to {len(skipped)} "
            "to lock the improvement in."
        )
