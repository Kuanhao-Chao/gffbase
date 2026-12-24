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
"""Download the canonical human-genome annotation corpora used by
``benchmarks/06_mega.py``.

Files land in ``benchmarks/data/``:

  * ``gencode.v49.chr_patch_hapl_scaff.basic.annotation.gtf.gz``  —
    GENCODE GRCh38 v49 basic, GTF format. Modern GENCODE includes explicit
    gene and transcript rows; controlled synthesis benchmarks derive a
    parent-stripped input separately.
  * ``gencode.v49.chr_patch_hapl_scaff.basic.annotation.gff3.gz`` —
    GENCODE GRCh38 v49 basic, GFF3 format (explicit Parent= columns).
    The GTF / GFF3 pair is the head-to-head fixture for the GTF
    Synthesis Advantage analysis.
  * ``GCF_000001405.40_GRCh38.p14_genomic.gff.gz`` — RefSeq GRCh38 p14.
  * ``MANE.GRCh38.v1.5.ensembl_genomic.gff.gz`` — MANE v1.5 (Ensembl IDs).
  * ``chess3.1.3.GRCh38.gff.gz`` — CHESS 3.1.3 (latest GitHub release).

``--extended`` also fetches the robustness corpora (``EXTENDED_CORPORA``:
Ensembl mouse, NCBI *E. coli*, FlyBase, WormBase, UCSC GTFs, a Liftoff
annotation) into ``benchmarks/data/extended/`` -- about 1.9 GB.

Idempotent: an existing file is skipped only after byte-size, SHA-256, and
gzip CRC verification against the canonical registry.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from benchmarks.common import verify_corpus
from benchmarks.corpora import BY_FILENAME, CORPORA, EXTENDED_CORPORA, corpus_path

DATA = ROOT / "benchmarks" / "data"
#: A public server that drops one connection should not cost the whole run.
_ATTEMPTS = 4
_RETRY_SECONDS = 15


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _may_pass(exc: Exception) -> bool:
    """Whether the same request may succeed later: not when the server says 404."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    return True


def _download(url: str, target: Path) -> int:
    """Write what `url` returns to `target`; the number of bytes that arrived.

    A connection that closes early ends the loop as the end of the file does,
    so the caller compares the count with the size it expects.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "gffbase-bench/0.1"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(target, "wb") as fout:
        total = int(resp.headers.get("Content-Length") or 0)
        seen = 0
        while chunk := resp.read(1 << 16):
            fout.write(chunk)
            seen += len(chunk)
            if total:
                pct = 100 * seen / total
                sys.stdout.write(f"\r        {_human(seen)} / {_human(total)} ({pct:.1f}%)")
                sys.stdout.flush()
        sys.stdout.write("\n")
    return seen


def fetch(name: str, url: str, *, force: bool = False) -> Path:
    expected = BY_FILENAME[name]
    dst = corpus_path(expected)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() and not force:
        verified = verify_corpus(
            dst,
            expected_size=int(expected["bytes"]),
            expected_sha256=str(expected["sha256"]),
        )
        print(
            f"[skip] {name} verified ({_human(verified['bytes'])}, "
            f"sha256 {verified['sha256'][:12]}…)",
            flush=True,
        )
        return dst
    tmp = dst.with_suffix(dst.suffix + ".part")
    size = int(expected["bytes"])
    for attempt in range(1, _ATTEMPTS + 1):
        print(f"[fetch] {name} ← {url}", flush=True)
        try:
            received = _download(url, tmp)
            problem = f"{_human(received)} of {_human(size)}" if received < size else None
        except (OSError, HTTPException) as exc:
            if attempt == _ATTEMPTS or not _may_pass(exc):
                raise
            problem = str(exc) or type(exc).__name__
        if problem is None or attempt == _ATTEMPTS:
            break
        print(f"[retry] {name}: the download broke off ({problem})", flush=True)
        time.sleep(_RETRY_SECONDS * attempt)
    verified = verify_corpus(tmp, expected_size=size, expected_sha256=str(expected["sha256"]))
    os.replace(tmp, dst)
    print(
        f"[ok]    {name} → {_human(dst.stat().st_size)} (sha256 {verified['sha256'][:12]}…)",
        flush=True,
    )
    return dst


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="re-download even if present")
    ap.add_argument(
        "--only",
        choices=["gencode-gtf", "gencode-gff3", "gencode", "refseq", "mane", "chess"],
        action="append",
        help="restrict to one or more corpora (repeatable). "
        "`gencode` is shorthand for both `gencode-gtf` and `gencode-gff3`.",
    )
    ap.add_argument(
        "--extended",
        action="store_true",
        help="also fetch the extended robustness corpora (~1.9 GB) into benchmarks/data/extended/",
    )
    args = ap.parse_args()

    selected = set(args.only or ["gencode", "refseq", "mane", "chess"])
    if "gencode" in selected:
        selected.update({"gencode-gtf", "gencode-gff3"})
        selected.discard("gencode")
    for corpus in CORPORA:
        if corpus["key"] in selected:
            fetch(str(corpus["filename"]), str(corpus["url"]), force=args.force)
    if args.extended:
        for corpus in EXTENDED_CORPORA:
            fetch(str(corpus["filename"]), str(corpus["url"]), force=args.force)
    print("\nAll requested corpora present in:", DATA, flush=True)


if __name__ == "__main__":
    main()
