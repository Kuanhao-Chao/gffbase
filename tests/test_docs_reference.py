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
"""The reference pages list what the code has.

A page that describes a list the code defines (rules, checks, tables, exports)
goes out of date the day that list changes. Each test here compares one such
list with its source.
"""

from __future__ import annotations

import doctest
import importlib
import re
from pathlib import Path

import gffbase
import pytest
from gffbase import schema, validate

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTENT = REPO_ROOT / "docs/source/content"

pytestmark = pytest.mark.skipif(not CONTENT.is_dir(), reason="needs a source checkout")


def _page(name: str) -> str:
    return (CONTENT / f"{name}.rst").read_text(encoding="utf-8")


def _section(page: str, label: str) -> str:
    """The text from `.. _label:` to the next label."""
    match = re.search(rf"^\.\. _{re.escape(label)}:\n(.*?)(?=^\.\. _|\Z)", page, re.S | re.M)
    assert match, f"no section labelled {label}"
    return match.group(1)


def _first_cells(section: str) -> set[str]:
    """Every ``literal`` in the first column of the section's tables."""
    cells = re.findall(r"^   \* - (.*)$", section, re.M)
    return {name for cell in cells for name in re.findall(r"``([^`]+)``", cell)}


def test_the_modes_page_lists_every_rule_the_parser_checks():
    """It listed nine rules. One was not checked, another was described wrongly,
    and no `kind` was named."""
    source = (REPO_ROOT / "rust/src/validate.rs").read_text(encoding="utf-8")
    kinds = set(re.findall(r'ErrorKind::\w+ => "(\w+)"', source))
    assert len(kinds) > 5
    listed = _first_cells(_section(_page("modes"), "modes--what-the-parser-enforces"))
    assert listed == kinds | {"kind"}


def test_the_schema_page_lists_every_validation_check():
    page = _section(_page("schema_v2"), "schema_v2--validation-checks")
    shown = re.findall(r"^   \* - ``(INV-[^`]+)``\n     - (\w+)$", page, re.M)
    checks = [(number, severity) for number, _, severity, _, _ in validate._CHECKS]
    # `level="full"` adds these two in the body of `validate_db`.
    full = [("INV-11 exact", validate.ERROR), ("INV-12", validate.ERROR)]
    assert shown == checks + full


def test_the_schema_page_lists_every_table_and_view():
    page = _section(_page("schema_v2"), "schema_v2--tables")
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", schema.DDL))
    views = set(
        re.findall(
            r"CREATE OR REPLACE VIEW (\w+)", schema.SEGMENTS_ALL_VIEW + schema.COMPAT_VIEWS_SQL
        )
    )
    assert _first_cells(page) == tables | views


def test_the_schema_page_lists_every_metadata_key():
    listed = _first_cells(_section(_page("schema_v2"), "schema_v2--meta"))
    with gffbase.create_db(gffbase.example_filename("hierarchy.gff3"), ":memory:") as db:
        written = {row[0] for row in db.execute("SELECT key FROM meta").fetchall()}
    assert listed == written | {"raw_id_valid", "attributes_ord_valid"}


def test_the_api_page_covers_every_export():
    page = _page("api")
    modules = set(re.findall(r"automodule:: ([\w.]+)", page))
    objects = set(re.findall(r"auto(?:class|function):: ([\w.]+)", page))
    # Submodules exported so that `gffbase.create.create_db` works as it does
    # in gffutils, and the version string: nothing on them needs a reference.
    plain = {"create", "ingest", "version", "__version__"}
    missing = []
    for name in gffbase.__all__:
        value = getattr(gffbase, name)
        module = getattr(value, "__module__", None)
        qualified = f"{module}.{name}" if module else f"gffbase.{name}"
        # The compiled parser's exception class; `gffbase.exceptions` documents it.
        qualified = qualified.replace("gffbase._native.", "gffbase.exceptions.")
        covered = {qualified, qualified.rpartition(".")[0]} & (modules | objects)
        if name not in plain and not covered:
            missing.append(qualified)
    assert not missing


@pytest.mark.parametrize("module", ["gffbase.attributes"])
def test_the_examples_in_docstrings_run(module, monkeypatch):
    """Every module with a `>>>` example is listed here, and they all run."""
    package = Path(gffbase.__file__).parent
    with_examples = {
        "gffbase." + ".".join(path.relative_to(package).with_suffix("").parts)
        for path in package.rglob("*.py")
        if re.search(r"^\s*>>> ", path.read_text(encoding="utf-8"), re.M)
    }
    assert with_examples == {"gffbase.attributes"}
    from gffbase import constants

    monkeypatch.setattr(constants, "always_return_list", True)
    result = doctest.testmod(importlib.import_module(module))
    assert result.attempted and not result.failed
