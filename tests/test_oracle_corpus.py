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
"""The equivalence oracles run over real fixtures on every machine.

Three 0.3.0 modules -- the Rust producer against the Python loop, bulk
duplicate resolution against row-by-row, two-step relations against the
closure join -- defaulted their data directory to one cluster's path. Every
other checkout, CI included, parametrized them over an empty list, and pytest
reports an empty parametrization as a skip: the oracles for three performance
rewrites never ran where anyone would have seen them fail.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import test_ingest_producer_equivalence, test_relations_two_step, test_resolve_deferred
from tests.parity.differential import (
    ALLOW_MISSING_ENV,
    EXTERNAL_DATA_ENV,
    UPSTREAM_DATA,
    oracle_corpus,
)


def test_without_an_external_directory_the_vendored_corpus_is_used(monkeypatch):
    monkeypatch.delenv(EXTERNAL_DATA_ENV, raising=False)
    root, names = oracle_corpus()
    assert Path(root) == UPSTREAM_DATA
    # Annotations only: the vendored directory also holds its provenance note
    # and a Python module of attribute cases, and gains __pycache__/ after a
    # parity run.
    assert "PROVENANCE.md" not in names
    assert "attr_test_cases.py" not in names
    assert "__pycache__" not in names
    assert {"FBgn0031208.gff", "gencode-v19.gtf", "ncbi_gff3.txt"} <= set(names)


@pytest.mark.parametrize(
    "module", [test_ingest_producer_equivalence, test_resolve_deferred, test_relations_two_step]
)
def test_every_oracle_module_has_fixtures(module):
    assert len(module.FIXTURES) >= 10, module.__name__
    assert all(Path(module.DATA, f).is_file() for f in module.FIXTURES)


def test_an_empty_fixture_directory_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv(EXTERNAL_DATA_ENV, str(tmp_path))
    monkeypatch.delenv(ALLOW_MISSING_ENV, raising=False)
    with pytest.raises(FileNotFoundError, match="no oracle fixtures"):
        oracle_corpus()


def test_a_missing_fixture_directory_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv(EXTERNAL_DATA_ENV, str(tmp_path / "nowhere"))
    monkeypatch.delenv(ALLOW_MISSING_ENV, raising=False)
    with pytest.raises(FileNotFoundError, match="nowhere"):
        oracle_corpus()


def test_a_filter_that_selects_nothing_is_an_error(monkeypatch):
    monkeypatch.delenv(EXTERNAL_DATA_ENV, raising=False)
    monkeypatch.delenv(ALLOW_MISSING_ENV, raising=False)
    with pytest.raises(FileNotFoundError):
        oracle_corpus(lambda name: name.endswith(".no-such-suffix"))


def test_the_opt_out_skips_instead(tmp_path, monkeypatch):
    monkeypatch.setenv(EXTERNAL_DATA_ENV, str(tmp_path))
    monkeypatch.setenv(ALLOW_MISSING_ENV, "1")
    with pytest.raises(pytest.skip.Exception, match="no oracle fixtures"):
        oracle_corpus()
