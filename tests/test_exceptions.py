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
"""Every public exception describes itself and survives a trip between processes.

`concurrent.futures.ProcessPoolExecutor` and `multiprocessing` pickle an error
raised in a worker. One that can't be pickled reaches the caller as a
`PicklingError`, without the line number or id it was raised with.
"""

from __future__ import annotations

import copy
import pickle

import gffbase
import pytest

PUBLIC = {
    name: value
    for name in gffbase.__all__
    if isinstance(value := getattr(gffbase, name), type) and issubclass(value, Exception)
}


def _state(error: Exception) -> tuple:
    return type(error), str(error), error.args, vars(error)


def test_the_public_exceptions_are_found():
    assert {"GFFFormatError", "FeatureNotFoundError", "ValidationError"} <= set(PUBLIC)


@pytest.mark.parametrize("name", sorted(PUBLIC))
def test_a_public_exception_has_a_description(name):
    assert PUBLIC[name].__doc__


@pytest.mark.parametrize("name", sorted(PUBLIC))
@pytest.mark.parametrize(
    "through", [lambda e: pickle.loads(pickle.dumps(e)), copy.copy], ids=["pickle", "copy"]
)
def test_a_public_exception_can_be_pickled_and_copied(name, through):
    error = PUBLIC[name]("gene-1")
    error.add_note("from sample 7")
    assert _state(through(error)) == _state(error)


def test_a_format_error_keeps_its_line_number_between_processes(engine):
    with pytest.raises(gffbase.GFFFormatError) as excinfo:
        list(gffbase.parse_bytes(b"chr1\ts\tgene\t9\t1\t.\t+\t.\tID=a\n", engine=engine))
    error = pickle.loads(pickle.dumps(excinfo.value))
    assert isinstance(error, gffbase.GFFFormatError)
    assert (error.line_no, error.kind) == (1, "InvalidCoordinate")
    assert error.message == excinfo.value.message
    assert str(error) == str(excinfo.value)
