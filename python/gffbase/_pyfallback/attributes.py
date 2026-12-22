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
"""Pure-Python column-9 attribute parser. Shape mirrors the Rust implementation
exactly: returns `(pairs, dialect_observation)` where `pairs` is a list of
`(key, value, multivalue_index)`.
"""

from __future__ import annotations

import unicodedata
import urllib.parse

from gffbase.dialect import default_dialect


def parse_attributes(
    blob: str, *, compat_whole_value_quotes: bool = False, keep_spaces: bool = False
) -> tuple[list[tuple[str, str, int]], dict]:
    """Parse column 9, optionally emulating gffutils's quoted GFF3 quirk.

    Normal GFF3 parsing preserves every byte after ``=``.  The compatibility
    surface is intentionally narrower: gffutils treats an entire
    ``key=\"value\"`` value as GFF2-style quoting, then applies its normal
    comma splitting.  Keeping that opt-in prevents a permissive legacy rule
    from changing strict GFF3's literal data model.
    """
    obs = default_dialect()
    # `.` is GFF's "no value" for every column, column 9 included. It used to
    # parse as an attribute KEY named `.`.
    if not blob or blob.strip() == ".":
        return [], obs

    obs["leading semicolon"] = blob.lstrip().startswith(";")
    obs["trailing semicolon"] = blob.rstrip().endswith(";")
    # ` ; ` before `; `, as gffutils tests them: every ` ; ` column also
    # contains `; `, so the other order never recorded the wider one.
    if " ; " in blob:
        obs["field separator"] = " ; "
    elif "; " in blob:
        obs["field separator"] = "; "
    else:
        obs["field separator"] = ";"

    segments = _split_top_level_semicolons(blob, obs)
    # `ID=g1 ; Name=x` spaces its semicolons, and gffutils splits on ` ; `:
    # the space before each `;` is separator spelling, not the value's last
    # byte. Kept, it named `g1 `. Compat only; strict keeps every byte, and
    # `keep_spaces` reads as gffbase 0.3 did, for a database that 0.3 built.
    spaced_semicolons = compat_whole_value_quotes and not keep_spaces and " ; " in blob
    last = len(segments) - 1

    pairs: list[tuple[str, str, int]] = []
    keys_seen: dict[str, int] = {}
    order: list[str] = []
    detected_fmt = None

    for index, raw_seg in enumerate(segments):
        # Whitespace between attributes belongs to the separator, but GFF3
        # value bytes after ``=`` are data.  Trimming the whole segment made
        # ``Note= `` indistinguishable from ``Note=``.
        seg = raw_seg.lstrip()
        if not seg.strip():
            continue
        key, raw_val, kv_sep = _split_keyval(seg)
        if not key:
            continue
        local_fmt = "gff3" if kv_sep == "=" else "gtf"
        if detected_fmt is None:
            detected_fmt = local_fmt

        if local_fmt == "gff3":
            if compat_whole_value_quotes:
                # Bytes after `=` are data in GFF3 -- `Note= ` is one space --
                # unless the key side is spaced too. `ID = g1 ;` spaces the
                # separator, not the value, and read literally it named
                # ` g1 `. Strict keeps every byte.
                eq = seg.find("=")
                spaced_separator = eq > 0 and seg[eq - 1].isspace()
                value = raw_val.strip(" ") if spaced_separator else raw_val
                if spaced_semicolons and index < last and value.endswith(" "):
                    value = value[:-1]
                clean_val, was_quoted = _strip_whole_quotes(value)
            else:
                clean_val, was_quoted = raw_val, False
        else:
            clean_val, was_quoted = _strip_quotes(raw_val)
        if was_quoted:
            obs["quoted GFF2 values"] = True

        if local_fmt == "gff3":
            multi_values = _split_unquoted_commas(clean_val)
        else:
            multi_values = [clean_val]

        if key not in order:
            order.append(key)
        counter = keys_seen.get(key, 0)
        if counter > 0:
            obs["repeated keys"] = True

        # `constants.ignore_url_escape_characters` is read per call, not
        # captured: it is a documented global that callers flip at runtime.
        from gffbase import constants

        decode = local_fmt == "gff3" and not constants.ignore_url_escape_characters
        for v in multi_values:
            if counter > 2**31 - 1:  # pragma: no cover - needs 2**31 values for one key
                raise OverflowError("attribute idx exceeds signed 32-bit INTEGER range")
            decoded = urllib.parse.unquote(v) if decode else v
            pairs.append((key, decoded, counter))
            counter += 1
        keys_seen[key] = counter

    obs["fmt"] = detected_fmt or "gff3"
    obs["keyval separator"] = " " if obs["fmt"] == "gtf" else "="
    obs["order"] = order
    return pairs, obs


def _split_top_level_semicolons(blob: str, obs: dict) -> list[str]:
    out: list[str] = []
    start = 0
    in_quotes = False
    escaped = False
    for i, ch in enumerate(blob):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ";":
            if in_quotes:
                obs["semicolon in quotes"] = True
            else:
                out.append(blob[start:i])
                start = i + 1
    out.append(blob[start:])
    return out


def _split_keyval(seg: str) -> tuple[str, str, str]:
    eq = _find_unescaped_top_level(seg, "=")
    if eq != -1:
        return seg[:eq].strip(), seg[eq + 1 :], "="
    # GTF-style: split on first whitespace.
    whitespace = _find_unescaped_top_level(seg, None)
    if whitespace != -1:
        return seg[:whitespace].strip(), seg[whitespace:].lstrip().strip(), " "
    return seg.strip(), "", "="


def _find_unescaped_top_level(text: str, delimiter: str | None) -> int:
    """Return a structural delimiter, or top-level whitespace for ``None``."""
    in_quotes = False
    escaped = False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
            continue
        if char == '"':
            in_quotes = not in_quotes
            continue
        is_separator_space = char.isspace() and unicodedata.category(char) != "Cc"
        if not in_quotes and (char == delimiter if delimiter is not None else is_separator_space):
            return index
    return -1


def _strip_quotes(s: str) -> tuple[str, bool]:
    s = s.strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s[1:-1], True
    return s, False


def _strip_whole_quotes(s: str) -> tuple[str, bool]:
    """Strip only quotes that enclose the literal, untrimmed GFF3 value."""
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s[1:-1], True
    return s, False


def _split_unquoted_commas(s: str) -> list[str]:
    out: list[str] = []
    start = 0
    in_quotes = False
    escaped = False
    for i, ch in enumerate(s):
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            out.append(s[start:i])
            start = i + 1
    out.append(s[start:])
    return out
