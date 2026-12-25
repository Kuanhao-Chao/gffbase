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
"""GFF3/GTF ingestion engine.

Streams the Rust parser's output through PyArrow record batches into DuckDB,
then runs a fixed sequence of set-based SQL passes for normalization, GTF
synthesis, transitive closure, and indexing. No per-feature Python loops in
the hot path — everything that scales with feature count goes through Arrow
or pure SQL.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass
from typing import NoReturn

import duckdb
import pyarrow as pa

from gffbase import parser as _parser
from gffbase._dbutil import (
    CATALOG_SCOPE,
    STORAGE_SETTING,
    apply_settings,
    default_threads,
    fetch_one,
    register,
    scalar,
    scalar_or,
)
from gffbase._dbutil import create as _create_database
from gffbase._options import (
    IdSpecResolver,
    IngestOptions,
    _FeatureAdapter,
    native_id_spec,
)
from gffbase._serialize import encode_value
from gffbase.dialect import normalize_dialect
from gffbase.exceptions import (
    DuplicateIDError,
    EmptyInputError,
    MultipartConstraintError,
    SynthesisConflictError,
)
from gffbase.feature import ParsedFeature
from gffbase.modes import DERIVED_SOURCE, MODE_COMPAT, VALIDATION_NCBI, ResolvedMode
from gffbase.schema import (
    COMPAT_VIEWS_SQL,
    DDL,
    EDGES_FROM_GTF,
    EDGES_FROM_PARENT,
    EDGES_GTF_GENE_WITHOUT_TRANSCRIPT,
    EDGES_GTF_TRANSCRIPT_GENE_FROM_CHILDREN,
    FEATURES_PRIMARY_KEY,
    FIND_PARENT_CYCLES,
    GTF_PROPAGATE_ATTRIBUTE,
    GTF_PROPAGATE_GENE_ID,
    GTF_RENDER_SYNTHESIZED_BLOBS,
    GTF_SYNTHESIZE_GENES,
    GTF_SYNTHESIZE_TRANSCRIPT_ATTRS,
    GTF_SYNTHESIZE_TRANSCRIPTS,
    POST_LOAD_INDEXES,
    SCHEMA_VERSION,
    SEGMENTS_ALL_VIEW,
    SPACED_SEMICOLONS,
    build_closure,
)

_log = logging.getLogger("gffbase.ingest")

#: How often, in records, `verbose` reports parsing progress.
_PROGRESS_EVERY = 1_000_000


@contextlib.contextmanager
def _verbose_logging(verbose):
    """Make ingest's progress messages visible for the duration of one call.

    gffutils' `verbose=True` reports progress on stderr and `"debug"` adds
    detail; gffbase accepted the flag and ignored it, so the CLI's `create`,
    which asks for progress unless `--quiet`, printed nothing. The logger's
    level is raised only for this call, and a stderr handler is attached only
    when nothing in the logging tree would otherwise show the messages, so an
    application's own logging configuration is respected rather than doubled.
    """
    if not verbose:
        yield
        return
    level = logging.DEBUG if verbose == "debug" else logging.INFO
    old_level = _log.level
    handler = None
    if not _log.hasHandlers():
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("gffbase: %(message)s"))
        _log.addHandler(handler)
    _log.setLevel(level)
    try:
        yield
    finally:
        _log.setLevel(old_level)
        if handler is not None:
            _log.removeHandler(handler)


#: Features per Arrow batch: two DuckDB row groups (2 x 122,880). A batch
#: smaller than a row group leaves a partial group that every later append
#: reworks, so on a file-backed database 50,000-row batches made appending
#: cost three times a single insert (MANE, 8 threads: 10.5 s vs 3.2 s); at
#: this size it is 3.7 s. Peak RSS did not move (a 200 k sweep point matched
#: 50 k to within 2 %).
DEFAULT_BATCH_SIZE = 245_760
DEFAULT_MAX_DEPTH = 8


@dataclass
class IngestStats:
    """Reported back to the caller for benchmarking and tests."""

    n_features_raw: int = 0
    n_features_synthetic_transcripts: int = 0
    n_features_synthetic_genes: int = 0
    n_attributes: int = 0
    n_edges: int = 0
    n_closure_rows: int = 0
    rtree_built: bool = False
    fmt: str = "gff3"
    dialect: dict = None  # type: ignore[assignment]
    directives: list[str] = None  # type: ignore[assignment]
    #: Specification violations the parser tolerated. Non-empty only under
    #: `mode="compat"`, where a violating record is kept and annotated rather
    #: than rejected -- so the caller gets gffutils' data plus a diagnostic
    #: gffutils never offered.
    warnings: list[dict] = None  # type: ignore[assignment]
    #: Records dropped by a `transform` callback or by `merge_strategy`.
    n_skipped: int = 0
    #: Features assembled from more than one input line. Non-zero only under
    #: `mode="strict"`, the only mode that fuses.
    n_multipart: int = 0
    #: Wall seconds per ingest stage, in the order they ran: `setup`,
    #: `parse` (reading plus the per-row work -- ids, duplicates, batching --
    #: done in Rust, or in Python when a `transform` or a callable id spec is
    #: given), `append` (Arrow batches into DuckDB), then the set-based passes. Set
    #: `GFFBASE_INGEST_TRACE=1` to have each printed to stderr as it ends,
    #: with the process's peak RSS so far.
    stages: dict = None  # type: ignore[assignment]


def _peak_rss_bytes() -> int | None:
    """The process's peak resident set size, or None where unknown."""
    try:
        import resource
    except ImportError:  # pragma: no cover - Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # kilobytes on Linux, bytes on macOS
    return peak if sys.platform == "darwin" else peak * 1024


class _StageClock:
    """Accumulates wall time per ingest stage for `IngestStats.stages`."""

    def __init__(self) -> None:
        self.stages: dict[str, float] = {}
        self._last = time.perf_counter()
        self._trace = os.environ.get("GFFBASE_INGEST_TRACE", "") not in ("", "0")

    def mark(self, stage: str, *, less: float = 0.0) -> None:
        """Charge the time since the previous mark to `stage`, less `less`
        seconds that were already charged to another stage."""
        now = time.perf_counter()
        self.add(stage, now - self._last - less)
        self._last = now

    def add(self, stage: str, seconds: float) -> None:
        self.stages[stage] = self.stages.get(stage, 0.0) + seconds
        if self._trace:
            peak = _peak_rss_bytes()
            rss = f" (peak RSS {peak / 2**30:.2f} GiB)" if peak else ""
            sys.stderr.write(f"gffbase ingest: {stage} {seconds:.3f} s{rss}\n")


# ---------------------------------------------------------------------------
# Arrow batch builder. Accumulates ParsedFeature output until a fixed row
# count, then yields one PyArrow Table per category (features, attributes).
# Edges and directives are derived later by SQL.
# ---------------------------------------------------------------------------


class _ArrowBatchBuilder:
    """Accumulates parsed features into column-oriented Python lists, then
    produces PyArrow tables on flush. We deliberately keep the schema explicit
    so DuckDB sees the right column types (no INFER passes).

    The builder also stamps each row's ``seqid_y`` value during
    ``append()`` using a shared ``seqid_to_y`` dict (lazy band assignment in
    encounter order). This eliminates two full-table ``UPDATE`` passes that
    used to dominate ingest wall time on real GFF3 corpora.
    """

    FEATURES_SCHEMA = pa.schema(
        [
            ("id", pa.string()),
            ("seqid", pa.string()),
            ("source", pa.string()),
            ("featuretype", pa.string()),
            ("start", pa.int64()),
            ("end", pa.int64()),
            ("score", pa.string()),
            ("strand", pa.string()),
            ("frame", pa.string()),
            ("attributes_blob", pa.binary()),
            ("extra_blob", pa.binary()),
            ("file_order", pa.int64()),
            ("is_synthetic", pa.bool_()),
            ("raw_id", pa.string()),
            ("occ", pa.int32()),
            ("id_origin", pa.string()),
            ("seqid_y", pa.int64()),
        ]
    )

    ATTRIBUTES_SCHEMA = pa.schema(
        [
            ("feature_id", pa.string()),
            ("key", pa.string()),
            ("value", pa.string()),
            ("idx", pa.int32()),
            ("seg_idx", pa.int32()),
        ]
    )

    def __init__(self, seqid_to_y: dict, has_spatial: bool = False):
        # Shared across all batches so seqid_y assignment is stable for the
        # whole file. Caller owns the dict; we mutate it in place.
        self._seqid_to_y = seqid_to_y
        self._has_spatial = has_spatial
        self._reset()

    def _reset(self):
        # Feature columns
        self.f_id: list = []
        self.f_seqid: list = []
        self.f_source: list = []
        self.f_type: list = []
        self.f_start: list = []
        self.f_end: list = []
        self.f_score: list = []
        self.f_strand: list = []
        self.f_frame: list = []
        self.f_blob: list = []
        self.f_extra: list = []
        self.f_order: list = []
        self.f_synth: list = []
        self.f_raw_id: list = []
        self.f_occ: list = []
        self.f_id_origin: list = []
        self.f_seqid_y: list = []
        # Attribute columns
        self.a_fid: list = []
        self.a_key: list = []
        self.a_val: list = []
        self.a_idx: list = []
        self.a_seg: list = []

    def append(
        self,
        feat_id: str,
        feat: ParsedFeature,
        file_order: int,
        raw_id: str | None = None,
        occ: int = 0,
        id_origin: str = "attribute",
        *,
        seg_idx: int = 0,
    ):
        """Stage one feature.

        `raw_id` is the id as derived from column 9 *before* duplicate
        resolution renamed it; it defaults to `feat_id`, which is correct
        whenever no rename happened. `(raw_id, occ)` is the surrogate identity
        the multipart resolve pass groups on.

        `seg_idx` is non-zero for a strict-mode duplicate -- a line loaded
        under a surrogate id. Its attribute rows are filed under `raw_id` and
        `seg_idx` (its occurrence): the key they keep when the run is fused
        whole, the usual outcome. So fusion leaves them where they are, rather
        than re-pointing every one: 38.5 M rows on GENCODE, the step that
        needed 4 GiB.
        """
        seqid = feat.seqid
        # Lazy y-band assignment: each new seqid gets the next slot.
        # `dict.get` + assignment is faster than `setdefault` here because
        # we hit the cache path on >99 % of rows in real data.
        y = self._seqid_to_y.get(seqid)
        if y is None:
            y = len(self._seqid_to_y) * SEQID_Y_BAND
            self._seqid_to_y[seqid] = y
        self.f_id.append(feat_id)
        self.f_seqid.append(seqid)
        self.f_source.append(feat.source)
        self.f_type.append(feat.featuretype)
        # `None` is carried through, not coerced. A `.` coordinate is legal GFF
        # and the distinction is only losable once.
        self.f_start.append(feat.start)
        self.f_end.append(feat.end)
        self.f_score.append(feat.score)
        self.f_strand.append(feat.strand)
        self.f_frame.append(feat.frame)
        self.f_blob.append(feat.attributes_blob)
        self.f_extra.append(("\t".join(feat.extra)).encode("utf-8") if feat.extra else b"")
        self.f_order.append(file_order)
        self.f_synth.append(False)
        self.f_raw_id.append(feat_id if raw_id is None else raw_id)
        self.f_occ.append(occ)
        self.f_id_origin.append(id_origin)
        self.f_seqid_y.append(y)
        pairs = feat.attributes_pairs
        owner = raw_id if seg_idx else feat_id
        multivalued: set | None = None
        for k, v, idx in pairs:
            if not -(2**31) <= idx <= 2**31 - 1:
                raise OverflowError(f"attribute idx {idx} exceeds signed 32-bit INTEGER range")
            if not v:
                # gffutils' rule, which the `Feature` object already applies:
                # a WHOLLY empty value (`ID=`) means the key has no values,
                # while a multi-valued attribute keeps its empty parts
                # (`Parent=x,` -> `["x", ""]`). Storing the lone empty made the
                # `attributes` table disagree with `Feature.attributes` -- a
                # SQL query found a row for `pseudo` where the object reported
                # `[]` -- and would have created an edge to the empty id for a
                # bare `Parent=`. Found by INV-12 on `ncbi_gff3.txt`.
                #
                # Built at most once per feature, and only for features that
                # actually carry an empty value, so the hot path is untouched.
                if multivalued is None:
                    multivalued = {key for key, _value, i in pairs if i > 0}
                if k not in multivalued:
                    continue
            self.a_fid.append(owner)
            self.a_key.append(k)
            self.a_val.append(v)
            self.a_idx.append(idx)
            self.a_seg.append(seg_idx)

    def __len__(self) -> int:
        return len(self.f_id)

    def features_table(self) -> pa.Table:
        return pa.table(
            {
                "id": self.f_id,
                "seqid": self.f_seqid,
                "source": self.f_source,
                "featuretype": self.f_type,
                "start": self.f_start,
                "end": self.f_end,
                "score": self.f_score,
                "strand": self.f_strand,
                "frame": self.f_frame,
                "attributes_blob": self.f_blob,
                "extra_blob": self.f_extra,
                "file_order": self.f_order,
                "is_synthetic": self.f_synth,
                "raw_id": self.f_raw_id,
                "occ": self.f_occ,
                "id_origin": self.f_id_origin,
                "seqid_y": self.f_seqid_y,
            },
            schema=self.FEATURES_SCHEMA,
        )

    def attributes_table(self) -> pa.Table:
        return pa.table(
            {
                "feature_id": self.a_fid,
                "key": self.a_key,
                "value": self.a_val,
                "idx": self.a_idx,
                "seg_idx": self.a_seg,
            },
            schema=self.ATTRIBUTES_SCHEMA,
        )

    @classmethod
    def _staging_columns(cls, schema: pa.Schema) -> str:
        """The staged column list, quoted for SQL, in Arrow field order.

        Derived from the Arrow schema rather than written out again, so adding
        a column in one place cannot silently misalign the INSERT. The
        `SELECT *` this replaced was purely positional: `raw_id`, `occ` and
        `id_origin` landing in the wrong order would have written an id into
        `seqid_y` without any error.
        """
        return ", ".join(_quote(name) for name in schema.names)

    def flush_into(self, con: duckdb.DuckDBPyConnection):
        if not self.f_id:
            return
        _insert_batch(con, self.features_table(), self.attributes_table(), self._has_spatial)
        self._reset()


def _insert_batch(con, feats: pa.Table, attrs: pa.Table, has_spatial: bool) -> None:
    """Append one Arrow batch of features and their attribute rows."""
    # Register and INSERT ... SELECT — DuckDB's fastest Arrow path. When
    # the spatial extension is loaded we ALSO compute `bbox` inline so
    # the R-tree build at the end of ingest is a single CREATE INDEX
    # (no UPDATE pass over the table).
    register(con, "__staging_features", feats)
    register(con, "__staging_attributes", attrs)
    fcols = _ArrowBatchBuilder._staging_columns(_ArrowBatchBuilder.FEATURES_SCHEMA)
    if has_spatial:
        con.execute(
            f"INSERT INTO features ({fcols}, bbox) "
            f"SELECT {fcols}, "
            # A null coordinate yields a null envelope rather than
            # failing the insert; such rows are then absent from R-tree
            # results, which matches gffutils (where `NULL <= ?` is
            # unknown) and the B-tree path.
            'CASE WHEN start IS NULL OR "end" IS NULL THEN NULL '
            'ELSE ST_MakeEnvelope(start, seqid_y, "end", seqid_y + 1) END '
            "FROM __staging_features"
        )
    else:
        con.execute(f"INSERT INTO features ({fcols}) SELECT {fcols} FROM __staging_features")
    acols = _ArrowBatchBuilder._staging_columns(_ArrowBatchBuilder.ATTRIBUTES_SCHEMA)
    con.execute(f"INSERT INTO attributes ({acols}) SELECT {acols} FROM __staging_attributes")
    con.unregister("__staging_features")
    con.unregister("__staging_attributes")


#: Whether ingest uses the Rust producer where it can. Tests turn it off to
#: compare the two paths; nothing else should.
_USE_NATIVE_PRODUCER = True


class _NativeRows:
    """The Rust ingest producer, answering what the rest of
    `_build_database` asks of a parser iterator."""

    def __init__(self, producer):
        self.producer = producer
        self._finished: tuple | None = None

    def finish(self) -> None:
        """Keep what is asked of the parser later, and let the producer go.

        Its id map holds every id in the file -- about 0.5 GB for GENCODE --
        and nothing after the load needs it; held, it sat through the key,
        closure and index builds, the steps that need memory most.
        """
        p = self.producer
        self._finished = (p.dialect(), list(p.directives()), list(p.warnings()))
        self.producer = None

    def dialect(self) -> dict:
        return self._finished[0] if self._finished else self.producer.dialect()

    def directives(self) -> list:
        return self._finished[1] if self._finished else list(self.producer.directives())

    @property
    def warnings(self) -> list[dict]:
        return self._finished[2] if self._finished else list(self.producer.warnings())


def _native_producer(it, options, batch_size: int, autoinc: dict):
    """The Rust producer over `it`'s input, or None where the Python loop
    must run: a `transform`, an id_spec it cannot resolve without calling
    Python, or the pure-Python engine. Returns (rows, dialect, fmt)."""
    if not _USE_NATIVE_PRODUCER or options.transform is not None:
        return None
    if not getattr(it, "_native", False):
        return None
    dialect = options.dialect if options.dialect is not None else _dialect_safe(it)
    fmt = dialect.get("fmt", "gff3")
    spec = native_id_spec(options.id_spec_for(fmt))
    if spec is None:
        return None
    from gffbase import _native

    producer = _native.IngestProducer(
        it._inner,
        spec,
        "fuse" if options.fuses_multipart else options.merge_strategy,
        (options.gtf_gene_key, options.gtf_transcript_key) if fmt == "gtf" else None,
        _SURROGATE_SEP,
        SEQID_Y_BAND,
        batch_size,
        list(autoinc.items()),
    )
    return _NativeRows(producer), dialect, fmt


_BYTES_TYPES = {
    "str": pa.string(),
    "bin": pa.binary(),
    "large_str": pa.large_string(),
    "large_bin": pa.large_binary(),
}


def _buffer(owned) -> pa.Buffer:
    """A pyarrow buffer over memory the producer filled, without a copy;
    `owned` stays alive as long as any array uses it."""
    return pa.foreign_buffer(owned.address, owned.size, base=owned)


def _column(spec, length: int) -> pa.Array:
    """One column from the producer's buffers."""
    kind = spec[0]
    if kind in _BYTES_TYPES:
        return pa.Array.from_buffers(
            _BYTES_TYPES[kind], length, [None, _buffer(spec[1]), _buffer(spec[2])]
        )
    if kind == "i64":
        validity = None if spec[2] is None else _buffer(spec[2])
        return pa.Array.from_buffers(
            pa.int64(), length, [validity, _buffer(spec[1])], null_count=spec[3]
        )
    return pa.Array.from_buffers(pa.int32(), length, [None, _buffer(spec[1])])


def _tables_from_producer(batch: dict, *, fuse: bool = False) -> tuple[pa.Table, pa.Table]:
    """One producer batch as the features and attributes tables to append.

    With `fuse` (strict mode), attribute rows are filed as
    `_ArrowBatchBuilder.append` files them: a duplicate line's under its
    `raw_id` and occurrence. In that mode `raw_id` equals `id` on every other
    line and `occ` is 0 there, so the two columns serve every row.
    """
    n, m = batch["n"], batch["n_attributes"]
    feats = pa.table(
        {
            name: (
                pa.repeat(pa.scalar(False), n)
                if name == "is_synthetic"
                else _column(batch[name], n)
            )
            for name in _ArrowBatchBuilder.FEATURES_SCHEMA.names
        }
    )
    # `feature_id` and `key` arrive dictionary-encoded -- row numbers into the
    # batch's own `id` column, and indices into its handful of keys -- which
    # DuckDB reads as fast as spelled-out strings, in a fraction of the memory.
    keys_spec = batch["a_keys"]
    n_keys = keys_spec[1].size // (4 if keys_spec[0] == "str" else 8) - 1
    rows = _column(batch["a_feature_row"], m)
    owners = feats["raw_id" if fuse else "id"].chunk(0)
    attrs = pa.table(
        {
            "feature_id": pa.DictionaryArray.from_arrays(rows, owners),
            "key": pa.DictionaryArray.from_arrays(
                _column(batch["a_key"], m), _column(keys_spec, n_keys)
            ),
            "value": _column(batch["a_value"], m),
            "idx": _column(batch["a_idx"], m),
            "seg_idx": (
                feats["occ"].chunk(0).take(rows) if fuse else pa.repeat(pa.scalar(0, pa.int32()), m)
            ),
        }
    )
    return feats, attrs


# ---------------------------------------------------------------------------
# ID resolution. Pulled out so the bulk loop has zero branches that hit Python
# attribute parsing twice.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Duplicate-ID resolution.
# ---------------------------------------------------------------------------

#: The eight non-attribute GFF columns `merge_strategy="merge"` compares.
#: Column 9 is excluded by definition -- merging attributes is the point.
_MERGE_COMPARE_FIELDS = (
    "seqid",
    "source",
    "featuretype",
    "start",
    "end",
    "score",
    "strand",
    "frame",
)


def _unwrap_transformed(result, original, dialect: dict | None = None):
    """Return the ParsedFeature a transform callback produced.

    gffutils transforms mutate and return the Feature they were handed. Ours
    are handed a `_FeatureAdapter` view, so unwrap it back to the underlying
    ParsedFeature, carrying any attribute edits into it: the long-form pairs
    and a re-rendered column 9. Those edits used to be dropped, so a transform
    that renamed a gene stored the old name and reported nothing.

    A gffbase `Feature` built from scratch is converted. Anything else, such
    as a `gffutils.Feature` a ported transform builds, is a TypeError here
    rather than an AttributeError on an internal field further on.
    """
    from gffbase.feature import Feature

    inner = getattr(result, "_parsed", None)
    if inner is not None:
        edited = result.edited_attributes()
        if edited is not None:
            from gffbase._serialize import _reconstruct

            inner.attributes_pairs = [
                (key, value, idx)
                for key, values in edited.items()
                for idx, value in enumerate(values)
            ]
            render = dict(dialect or {"fmt": "gff3"})
            if render.get("fmt") == "gtf":
                # A GTF value is never comma-split on reading, so a joined
                # `WormPep "a,b"` would come back as ONE value. Repeating the
                # key is the GTF way to say "two values" and reads back as two.
                render["repeated keys"] = True
            inner.attributes_blob = _reconstruct(edited, render).encode("utf-8")
        return inner
    if isinstance(result, Feature):
        items = {k: (v if isinstance(v, list) else [v]) for k, v in result.attributes.items()}
        return ParsedFeature(
            seqid=result.seqid,
            source=result.source,
            featuretype=result.featuretype,
            start=result.start,
            end=result.end,
            score=result.score,
            strand=result.strand,
            frame=result.frame,
            attributes_blob=result._format_attributes().encode("utf-8"),
            attributes_pairs=[(k, v, i) for k, vs in items.items() for i, v in enumerate(vs)],
            extra=list(result.extra),
        )
    if result is original or isinstance(result, ParsedFeature):
        return result
    kind = type(result)
    name = (
        kind.__qualname__
        if kind.__module__ == "builtins"
        else f"{kind.__module__}.{kind.__qualname__}"
    )
    raise TypeError(
        f"transform returned a {name}. Return the feature it was given (edited or "
        "not), a gffbase Feature, True to keep the record as it is, or a false "
        "value to drop it."
    )


# ---------------------------------------------------------------------------
# Multipart resolution.
#
# GFF3 lets one logical feature span several lines sharing an `ID` -- how NCBI
# represents a split CDS. Under `mode="strict"` those lines are loaded with a
# surrogate id each and then FUSED here into one logical feature carrying a
# `segments` row per line.
#
# This runs before `EDGES_FROM_PARENT` and before GTF synthesis, so edges and
# the closure are built once against final logical ids and never need
# rewriting, and synthesized rows are never duplicate candidates.
# ---------------------------------------------------------------------------

#: Separator in the surrogate id a strict-mode duplicate is loaded under. 0x1F
#: (ASCII unit separator) cannot appear in a GFF attribute value, so a
#: surrogate can never collide with a real id -- and any that survives the
#: resolve pass is a bug loud enough to assert on.
_SURROGATE_SEP = "\x1f"


def _surrogate_id(raw_id: str, occ: int) -> str:
    return f"{raw_id}{_SURROGATE_SEP}{occ}"


#: The columns GFF3 requires the segments of a discontinuous feature to share.
#: Coordinates, score and phase deliberately may differ -- per-segment phase is
#: the whole reason the `segments` table exists -- and attributes are unioned.
_MULTIPART_KEY = ("seqid", "source", "featuretype", "strand")


def _multipart_runs(con) -> list[tuple]:
    """Groups of loaded rows sharing one `raw_id`, as
    `(raw_id, n, first_line, fusable)` in file order.

    One aggregate query rather than a query per candidate: the FlyBase 50k
    fixture alone has 345 runs, and a real annotation file has thousands.

    In two steps: the ids that repeat, counted alone; then the constraint key
    compared over those rows only. Comparing it over every row, as
    `COUNT(DISTINCT col)` for each key column per `raw_id`, ran out of the
    512 MiB ingest limit on GENCODE's 6 M features before fusion began, and
    the memory budget then redid the whole stage at 1 GiB. `fusable` is the
    test `COUNT(DISTINCT col) = 1` made: one distinct non-null value per key
    column, which is what a non-null `MIN` equal to `MAX` says.
    """
    same = " AND ".join(
        f"(MIN({col}) IS NOT NULL AND MIN({col}) = MAX({col}))" for col in _MULTIPART_KEY
    )
    return con.execute(
        f"""
        SELECT raw_id, COUNT(*) AS n, MIN(file_order) AS first_line, {same} AS fusable
        FROM features
        WHERE is_synthetic = FALSE AND raw_id IN (
            SELECT raw_id FROM features
            WHERE raw_id IS NOT NULL AND is_synthetic = FALSE
            GROUP BY raw_id
            HAVING COUNT(*) > 1
        )
        GROUP BY raw_id
        ORDER BY MIN(file_order)
        """
    ).fetchall()


def _describe_conflict(con, raw_id: str) -> str:
    """Name the diverging column and both line numbers, for the exception.

    A `MultipartConstraintError` is something the user has to act on -- fix the
    file, or pass `on_multipart_conflict="split"` -- so "these lines conflict"
    is not enough; it has to say which column and where.
    """
    rows = con.execute(
        f"SELECT file_order, {', '.join(_MULTIPART_KEY)} FROM features "
        "WHERE raw_id = ? ORDER BY file_order",
        [raw_id],
    ).fetchall()
    first = rows[0]
    for other in rows[1:]:
        for i, col in enumerate(_MULTIPART_KEY, start=1):
            if first[i] != other[i]:
                return (
                    f"{col} differs ({first[i]!r} on line {first[0]} vs "
                    f"{other[i]!r} on line {other[0]})"
                )
    return "columns differ"  # pragma: no cover - only reachable if the predicate lied


def _free_autoincrement(con, base: str, autoinc: dict) -> str:
    """An autoincremented name that no loaded feature already claims.

    `_autoincrement` only guarantees uniqueness against its own counters, and
    this runs after the bulk load -- so a file that literally contains `x_1`
    would otherwise get a second row claiming it and violate the primary key.
    """
    while True:
        candidate = IdSpecResolver._autoincrement(base, autoinc)
        taken = scalar(
            con,
            "SELECT COUNT(*) FROM features WHERE id = ? OR raw_id = ?",
            [candidate, candidate],
        )
        if not taken:
            return candidate


def _split_conflicting_run(con, raw_id: str, autoinc: dict) -> list[str]:
    """Partition a conflicting run by its constraint key; return the new ids.

    The lowest `file_order` keeps the bare id; every other distinct key gets an
    autoincremented one. Rows that DO share a key stay together, so a file with
    a genuine split CDS plus one stray line still fuses the CDS.
    """
    keys = con.execute(
        f"SELECT {', '.join(_MULTIPART_KEY)}, MIN(file_order) AS first_line "
        "FROM features WHERE raw_id = ? "
        f"GROUP BY {', '.join(_MULTIPART_KEY)} ORDER BY MIN(file_order)",
        [raw_id],
    ).fetchall()
    renamed: list[str] = []
    for pos, row in enumerate(keys):
        if pos == 0:
            continue  # lowest file_order keeps the bare id
        new_raw = _free_autoincrement(con, raw_id, autoinc)
        predicate = " AND ".join(f"{col} = ?" for col in _MULTIPART_KEY)
        con.execute(
            f"UPDATE features SET raw_id = ? WHERE raw_id = ? AND {predicate}",
            [new_raw, raw_id, *row[: len(_MULTIPART_KEY)]],
        )
        renamed.append(new_raw)
    return renamed


def _staged_raw_ids(con, raw_ids: list[str]) -> str:
    """Register `raw_ids` for a join and return the name. One table, not a
    list parameter: GENCODE fuses 304 k runs. The unread result it may
    replace is an UPDATE's row count, which nothing reads."""
    register(
        con,
        "__mp_runs",
        pa.table({"raw_id": pa.array(raw_ids, type=pa.string())}),
        replace_unread=True,
    )
    return "__mp_runs"


def _file_attributes_by_line(con, raw_ids: list[str]) -> None:
    """File the attribute rows of these runs under each line's own id.

    Load filed a duplicate line's rows under `(raw_id, occ)`, the key they
    keep if the run is fused whole. A run being split is not: the split and
    `_canonicalize_surrogates` move rows by id, so the rows go back to the
    line that owns them, `(id, 0)`, as every other line's are.
    """
    staged = _staged_raw_ids(con, raw_ids)
    try:
        con.execute(
            f"""
            UPDATE attributes SET feature_id = f.id, seg_idx = 0
            FROM features f
            WHERE f.raw_id IN (SELECT raw_id FROM {staged}) AND f.occ > 0
              AND attributes.feature_id = f.raw_id AND attributes.seg_idx = f.occ
            """
        )
    finally:
        con.unregister(staged)


def _file_attributes_by_segment(con, raw_ids: list[str]) -> None:
    """File the attribute rows of these groups as fusion leaves them.

    After a split, a line's position in its group -- its `seg_idx` -- is no
    longer its occurrence in the file, so the rows filed by line are moved to
    `(logical id, seg_idx)` here; segment 0's already are. Every run then
    reaches `_fuse_multipart` filed the same way.

    The logical id is the id of the group's first line, the row fusion keeps --
    NOT its `raw_id`. Ingest makes the two equal, but a coalesced v1 database
    need not: rule 2 of `_reconstruct_raw_ids` gives a literal `x_1` that
    precedes `x` the `raw_id` `x`, so `x_1` survives, and rows filed under `x`
    would be left naming a feature fusion deletes.
    """
    staged = _staged_raw_ids(con, raw_ids)
    try:
        con.execute(
            f"""
            UPDATE attributes SET feature_id = m.logical_id, seg_idx = m.seg_idx
            FROM (
                SELECT id,
                       FIRST_VALUE(id) OVER w   AS logical_id,
                       ROW_NUMBER() OVER w - 1  AS seg_idx
                FROM features
                WHERE raw_id IN (SELECT raw_id FROM {staged})
                WINDOW w AS (PARTITION BY raw_id ORDER BY file_order, id)
            ) m
            WHERE attributes.feature_id = m.id AND m.seg_idx > 0
            """
        )
    finally:
        con.unregister(staged)


def _canonicalize_surrogates(con) -> None:
    """Give the first row of every `raw_id` group its bare id back.

    Duplicate rows are loaded under a surrogate id so they can coexist under
    the primary key until the resolve pass can see the whole run. Fusion then
    deletes all but the first row of each group -- but only the ORIGINAL first
    row already held the bare id. After a split, a group's new first row is
    still wearing a surrogate, and fusing would make that surrogate the logical
    id of a real feature.

    So this runs before fusion. Anything still surrogate afterwards is a row
    fusion is about to delete.
    """
    renames = con.execute(
        """
        SELECT id, raw_id FROM (
            SELECT id, raw_id,
                   ROW_NUMBER() OVER (PARTITION BY raw_id ORDER BY file_order, id) AS rn
            FROM features
        )
        WHERE rn = 1 AND id <> raw_id
        """
    ).fetchall()
    for surrogate, bare in renames:
        con.execute("UPDATE features SET id = ? WHERE id = ?", [bare, surrogate])
        con.execute("UPDATE attributes SET feature_id = ? WHERE feature_id = ?", [bare, surrogate])


def _fuse_multipart(con, raw_ids: list[str], has_spatial: bool) -> int:
    """Collapse each run into one logical feature plus its `segments` rows.

    Set-based over every run at once. The surviving row is the one with the
    lowest `file_order`; it keeps the bare id, and its coordinates widen to the
    envelope so the existing R-tree and every v1 query shape stay correct.

    Attribute rows stay where they are: they arrive filed under
    `(logical id, seg_idx)` already (see `_ArrowBatchBuilder.append` and
    `_file_attributes_by_segment`), and the logical id is the id segment 0
    carries -- the bare `raw_id` after ingest. Only rows repeating segment 0's
    are dropped.
    """
    staged = _staged_raw_ids(con, raw_ids)
    try:
        con.execute("DROP TABLE IF EXISTS __mp_rows")
        # Narrow: whether a segment repeats segment 0's column 9 is decided
        # here, once, so neither blob is carried for the 2.4 M rows of a
        # GENCODE-sized pass. The payload is read from `features` below.
        con.execute(
            f"""
            CREATE TEMP TABLE __mp_rows AS
            SELECT
                f.id, f.start, f."end",
                ROW_NUMBER() OVER w - 1        AS seg_idx,
                FIRST_VALUE(f.id) OVER w       AS logical_id,
                f.attributes_blob IS NOT DISTINCT FROM FIRST_VALUE(f.attributes_blob) OVER w
                                               AS same_as_seg0
            FROM features f
            WHERE f.raw_id IN (SELECT raw_id FROM {staged})
            WINDOW w AS (PARTITION BY f.raw_id ORDER BY f.file_order, f.id)
            """
        )
    finally:
        con.unregister(staged)

    # Segment 0 is stored too, even though `features` carries its blob: the
    # feature row's coordinates become the envelope, so segment 0's own
    # coordinates need somewhere to live.
    con.execute(
        """
        INSERT INTO segments (feature_id, seg_idx, start, "end", score, frame,
                              attributes_blob, extra_blob, file_order,
                              attrs_same_as_seg0, seqid_y)
        SELECT r.logical_id, r.seg_idx, f.start, f."end", f.score, f.frame,
               COALESCE(f.attributes_blob, ''::BLOB), f.extra_blob, f.file_order,
               r.same_as_seg0, f.seqid_y
        FROM __mp_rows r
        JOIN features f ON f.id = r.id
        """
    )

    # Widen the survivor to the envelope -- and its R-tree box with it, in the
    # same pass: a second UPDATE rewrote every survivor's row again.
    bbox = (
        """,
            bbox       = CASE WHEN agg.min_start IS NULL OR agg.max_end IS NULL THEN NULL
                         ELSE ST_MakeEnvelope(agg.min_start, features.seqid_y,
                                              agg.max_end, features.seqid_y + 1) END"""
        if has_spatial
        else ""
    )
    con.execute(
        f"""
        UPDATE features SET
            start      = agg.min_start,
            "end"      = agg.max_end,
            n_segments = agg.n{bbox}
        FROM (
            SELECT logical_id, MIN(start) AS min_start, MAX("end") AS max_end,
                   COUNT(*) AS n
            FROM __mp_rows GROUP BY logical_id
        ) agg
        WHERE features.id = agg.logical_id
        """
    )

    # Where a segment repeats segment 0's column 9 byte for byte -- which NCBI
    # does on every CDS line -- its rows are redundant and are dropped, so the
    # table stays the size it was in v1. Where it differs, they stay, filed
    # under the segment that owns them.
    if scalar(con, "SELECT COUNT(*) FROM __mp_rows WHERE seg_idx > 0 AND same_as_seg0"):
        _drop_redundant_attribute_rows(con)

    con.execute("DELETE FROM features WHERE id IN (SELECT id FROM __mp_rows WHERE seg_idx > 0)")
    n = scalar(con, "SELECT COUNT(DISTINCT logical_id) FROM __mp_rows")
    con.execute("DROP TABLE __mp_rows")
    return int(n)


_ATTRIBUTES_DEFINITION = re.compile(
    r'^\s*CREATE\s+TABLE\s+(?:"?main"?\.)?"?attributes"?\s*\(', re.I
)
_REDUNDANT_SEGMENT = """
    SELECT 1 FROM __mp_rows r
    WHERE r.seg_idx > 0 AND r.same_as_seg0
      AND r.logical_id = attributes.feature_id
      AND r.seg_idx = attributes.seg_idx
"""


def _drop_redundant_attribute_rows(con) -> None:
    """Drop the attribute rows of segments `__mp_rows` marks as repeating
    segment 0's column 9.

    By writing the rows that stay into a fresh table and swapping it in, not by
    DELETE. A DELETE keeps an 8-byte slot for every row of each 2,048-row
    vector it touches, memory it cannot spill: about 430 MB for RefSeq's 55 M
    rows, which ran out at the budget's 512 MB. And a DELETE that runs out
    partway is not undone by ROLLBACK -- the rows stay marked, so the budget's
    retry failed with "Conflict on tuple deletion!" (DuckDB 1.5.5, and 2.0.1
    too). The copy streams in a few MiB and rolls back cleanly.

    The fresh table is the live one's own definition, as DuckDB's catalog has
    it -- a migrated database's may differ from `schema.DDL` -- and its indexes
    are rebuilt on it: a database migrated from before 0.3.0 has
    `attributes_fid`. Rows keep their order, which readers break ties on.
    """
    # This database's table, not another's of the same name: a caller's
    # connection may have a second gffbase database attached.
    definition = scalar_or(
        con,
        f"SELECT sql FROM duckdb_tables() WHERE table_name = 'attributes' AND {CATALOG_SCOPE}",
        None,
    )
    if definition is None or not _ATTRIBUTES_DEFINITION.match(definition):
        # A form this does not recognize: the DELETE, correct whenever memory suffices.
        con.execute(f"DELETE FROM attributes WHERE EXISTS ({_REDUNDANT_SEGMENT})")
        return
    indexes = [
        row[0]
        for row in con.execute(
            "SELECT sql FROM duckdb_indexes() "
            f"WHERE table_name = 'attributes' AND sql IS NOT NULL AND {CATALOG_SCOPE}"
        ).fetchall()
    ]
    con.execute("DROP TABLE IF EXISTS __attributes_kept")
    con.execute(_ATTRIBUTES_DEFINITION.sub("CREATE TABLE __attributes_kept(", definition, count=1))
    # ORDER BY rowid: an INSERT fed through a join does not keep its rows'
    # order, on any DuckDB this supports.
    con.execute(
        """
        INSERT INTO __attributes_kept
        SELECT a.* FROM attributes a
        ANTI JOIN (
            SELECT logical_id, seg_idx FROM __mp_rows WHERE seg_idx > 0 AND same_as_seg0
        ) r ON r.logical_id = a.feature_id AND r.seg_idx = a.seg_idx
        ORDER BY a.rowid
        """
    )
    con.execute("DROP TABLE attributes")
    con.execute("ALTER TABLE __attributes_kept RENAME TO attributes")
    for sql in indexes:
        con.execute(sql)


def _insert_rows(con, table: str, columns: tuple[str, ...], rows: list[tuple]) -> None:
    """Bulk-insert row tuples through a registered Arrow table.

    `executemany` runs one prepared-statement round per row. On GENCODE v49
    GTF that was **208 seconds of a 734-second ingest** -- 28% of the whole
    run -- for a single call inserting the GTF parent map. Staging the same
    rows as an Arrow table and letting DuckDB read them with one
    `INSERT ... SELECT` measured 1213x faster on that row shape (131.4 s ->
    0.108 s for 300k rows).

    This file already used the staging idiom in three places (the bulk feature
    insert, `duplicates`, `directives`); the row-per-call sites simply never
    got it. Routing them all through one helper is what stops the next one
    from being missed.

    Columns are supplied by the caller rather than inferred, and are
    interpolated into the statement -- they are module-level literals at every
    call site, never user input. Values always travel as Arrow data, never as
    SQL text.
    """
    if not rows:
        return
    table_data = pa.table({name: [row[i] for row in rows] for i, name in enumerate(columns)})
    staging = f"__staging_{table}"
    register(con, staging, table_data)
    try:
        con.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) SELECT {', '.join(columns)} FROM {staging}"
        )
    finally:
        con.unregister(staging)


def _record_id_conflicts(con, rows: list[tuple]) -> None:
    _insert_rows(
        con, "id_conflicts", ("raw_id", "resolved_id", "kind", "file_order", "detail"), rows
    )


def resolve_multipart(
    con, options, autoinc: dict, has_spatial: bool, *, attributes_filed_by_line: bool = False
) -> int:
    """Fuse duplicate-id runs into discontinuous features. Returns the count.

    Skipped entirely when no `raw_id` collided -- the case for every GTF corpus
    -- so the cost on a file without discontinuous features is one aggregate
    query that returns no rows. (GENCODE GFF3 is not such a file: every CDS and
    UTR line of a transcript shares one ID, 304 k runs in v49.)

    `attributes_filed_by_line` says every attribute row is filed under its own
    line's id, as in a v1 database being coalesced. Ingest instead files a
    duplicate line's rows under the key fusion leaves them at; see
    `_ArrowBatchBuilder.append`.
    """
    # Compat mode must not fuse anything, ever. `merge_strategy` has already
    # had the final say there, and gffutils' own `merge` requires all eight
    # non-attribute columns to match -- so it never merges a genuine split
    # feature, and neither may we while claiming to be a drop-in.
    #
    # Without this guard, `merge_strategy="create_unique"` fused the very rows
    # it had just been asked to keep separate: `dup`, `dup_1` and `dup_2` all
    # still share `raw_id = 'dup'`, which is exactly what the resolve pass
    # groups on.
    if not options.fuses_multipart:
        return 0

    runs = _multipart_runs(con)
    if not runs:
        return 0

    fuse = [raw_id for raw_id, _n, _first_line, fusable in runs if fusable]
    conflicts = [raw_id for raw_id, _n, _first_line, fusable in runs if not fusable]

    if conflicts and options.on_multipart_conflict == "error":
        raw_id = conflicts[0]
        raise MultipartConstraintError(
            f"lines sharing ID {raw_id!r} cannot form one discontinuous feature: "
            f"{_describe_conflict(con, raw_id)}. GFF3 requires the segments of a "
            "discontinuous feature to share seqid, source, featuretype and strand. "
            'Pass on_multipart_conflict="split" to keep them as separate features.'
        )

    conflict_rows: list[tuple] = []
    if conflicts:
        if not attributes_filed_by_line:
            _file_attributes_by_line(con, conflicts)
        regrouped = list(conflicts)
        for raw_id in conflicts:
            detail = _describe_conflict(con, raw_id)
            new_ids = _split_conflicting_run(con, raw_id, autoinc)
            regrouped.extend(new_ids)
            conflict_rows.append((raw_id, raw_id, "strict_split", None, detail))
            _log.info("split %d conflicting id group(s) for %r: %s", len(new_ids), raw_id, detail)

        # Splitting reshuffles the groups: some become singletons, and the ones
        # that remain runs may now satisfy the predicate. Re-derive both.
        _canonicalize_surrogates(con)
        if not attributes_filed_by_line:
            _file_attributes_by_segment(con, regrouped)
        fuse = [raw_id for raw_id, _n, _fl, fusable in _multipart_runs(con) if fusable]

    if attributes_filed_by_line and fuse:
        _file_attributes_by_segment(con, fuse)
    n_fused = _fuse_multipart(con, fuse, has_spatial) if fuse else 0
    # A fused run resolves to the row fusion kept: its `raw_id` after ingest,
    # but not always in a coalesced v1 database (see
    # `_file_attributes_by_segment`). Recording the `raw_id` there named a
    # feature fusion had just deleted.
    kept = (
        dict(
            con.execute(
                "SELECT raw_id, id FROM features WHERE n_segments > 1 AND id <> raw_id"
            ).fetchall()
        )
        if fuse
        else {}
    )
    conflict_rows.extend(
        (raw_id, kept.get(raw_id, raw_id), "multipart", None, None) for raw_id in fuse
    )
    _record_id_conflicts(con, conflict_rows)

    # A surrogate id is an internal artifact of loading duplicates under a
    # primary key. Every one of them must have been either renamed back or
    # deleted by now; one that escaped would reach users as a feature id with a
    # control character in it.
    leaked = scalar(con, "SELECT COUNT(*) FROM features WHERE id LIKE '%' || chr(31) || '%'")
    if leaked:  # pragma: no cover - defensive; a leak is a bug in this pass
        raise AssertionError(
            f"{leaked} surrogate id(s) survived multipart resolution; this is a gffbase bug"
        )
    return n_fused


def resolve_synthesized_ids(con, options, autoinc: dict, fmt: str) -> int:
    """Apply the caller's `id_spec` to GTF-synthesized features. Returns the
    number renamed.

    The synthesis SQL names each inferred feature after the attribute it
    grouped on, which is what the default spec asks for -- so this is skipped
    entirely unless the caller asked for something else. That fast path is not
    an approximation: it produces output identical to gffutils on all six GTF
    corpora.

    Runs AFTER `EDGES_FROM_GTF`, which is what makes it coherent. The edges are
    built on the grouping keys, so renaming afterwards and carrying the edges
    along keeps the hierarchy intact. Renaming first would silently break it:
    an exon's `transcript_id` still names the grouping key, so the join that
    builds the edge would no longer find its parent. gffutils renames without
    doing this, which is why a custom `id_spec` there produces disconnected
    genes -- and one whose `gene_id` is a transcript id.
    """
    if not options.synthesized_ids_need_resolving(fmt):
        return 0

    # Give the synthesized rows the attribute the spec names, where the
    # constituent rows carry one. Otherwise a spec of `{"gene": "gene_name"}`
    # finds nothing on the synthesized gene and falls through to an
    # autoincremented id -- applying the spec in form while ignoring the name
    # the caller actually asked for, and which the file contains.
    spec = options.id_spec_for(fmt)
    if isinstance(spec, dict):
        for featuretype, group_key in options.gtf_group_keys().items():
            wanted = spec.get(featuretype)
            if isinstance(wanted, str) and wanted != group_key:
                con.execute(
                    GTF_PROPAGATE_ATTRIBUTE,
                    [featuretype, group_key, wanted, wanted, featuretype, wanted],
                )

    rows = con.execute(
        'SELECT id, seqid, source, featuretype, start, "end", score, strand, frame, '
        "attributes_blob FROM features WHERE is_synthetic = TRUE ORDER BY file_order, id"
    ).fetchall()
    if not rows:
        return 0

    # One query for every synthesized row's attributes rather than one per row.
    attrs: dict[str, list] = {}
    for fid, key, value, idx in con.execute(
        "SELECT a.feature_id, a.key, a.value, a.idx FROM attributes a "
        "JOIN features f ON f.id = a.feature_id "
        "WHERE f.is_synthetic = TRUE ORDER BY a.feature_id, a.idx"
    ).fetchall():
        attrs.setdefault(fid, []).append((key, value, int(idx)))

    resolver = options.resolver_for(fmt)
    taken = {r[0] for r in con.execute("SELECT id FROM features").fetchall()}
    renames: list[tuple[str, str]] = []

    for fid, seqid, source, featuretype, start, end, score, strand, frame, blob in rows:
        parsed = ParsedFeature(
            seqid=seqid,
            source=source,
            featuretype=featuretype,
            start=start,
            end=end,
            score=score if score is not None else ".",
            strand=strand if strand is not None else ".",
            frame=frame if frame is not None else ".",
            attributes_blob=bytes(blob) if blob is not None else b"",
            attributes_pairs=attrs.get(fid, []),
        )
        new_id, _origin = resolver.resolve(parsed, autoinc)
        if new_id == fid:
            continue
        while new_id in taken:
            new_id = IdSpecResolver._autoincrement(featuretype, autoinc)
        taken.discard(fid)
        taken.add(new_id)
        renames.append((fid, new_id))

    if not renames:
        return 0

    # Carry every reference along. `edges` especially: they were built on the
    # grouping keys a moment ago, and the closure has not been built yet.
    for table, column in (
        ("features", "id"),
        ("attributes", "feature_id"),
        ("edges", "parent"),
        ("edges", "child"),
        ("id_conflicts", "resolved_id"),
    ):
        con.executemany(
            f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
            [(new, old) for old, new in renames],
        )
    con.executemany(
        "INSERT INTO id_conflicts (raw_id, resolved_id, kind, file_order, detail) "
        "VALUES (?, ?, 'synthesized_id_spec', NULL, 'id_spec applied to a synthesized feature')",
        renames,
    )
    _log.info("applied id_spec to %d synthesized feature(s)", len(renames))
    return len(renames)


def _create_gtf_parent_map(con) -> None:
    """Create the ingest-local routing table used by GTF synthesis.

    It is deliberately temporary: the resolved hierarchy is persisted in
    ``features``, ``edges`` and ``id_conflicts``; retaining this implementation
    detail would require a schema bump without adding any query capability.
    """
    con.execute(
        """
        CREATE TEMP TABLE IF NOT EXISTS __gtf_parent_map (
            parent_type     VARCHAR NOT NULL,
            raw_id          VARCHAR NOT NULL,
            seqid           VARCHAR NOT NULL,
            strand          VARCHAR,
            resolved_id     VARCHAR NOT NULL,
            first_file_order BIGINT
        )
        """
    )


def _prepare_gtf_parent_map(
    con,
    *,
    parent_type: str,
    attribute: str,
    child_types: tuple[str, ...],
    merge_strategy: str,
    autoinc: dict[str, int],
    synthesize_missing: bool,
    group_keys: tuple[str, str] = ("gene_id", "transcript_id"),
) -> None:
    """Resolve every inferred GTF parent to one genomic location.

    The old synthesis SQL grouped only by the raw attribute value and selected
    ``ANY_VALUE(seqid/strand)``.  A reused identifier could therefore produce
    a parent on an arbitrary chromosome with an envelope spanning unrelated
    loci.  This pass makes the ambiguity explicit before any parent is
    inserted.  Only ``create_unique`` is an affirmative request to retain all
    groups; every other duplicate policy raises because merge/warning/replace
    cannot express one biological parent per location.
    """
    placeholders = ", ".join("?" for _ in child_types)
    groups = con.execute(
        f"""
        WITH candidates AS (
            SELECT a.value AS raw_id, f.seqid, f.strand, f.file_order,
                   FALSE AS is_authored, NULL::VARCHAR AS authored_id
            FROM attributes a
            JOIN features f ON f.id = a.feature_id
            WHERE a.key = ? AND f.featuretype IN ({placeholders})
            UNION ALL
            SELECT own.value AS raw_id,
                   f.seqid, f.strand, f.file_order,
                   TRUE AS is_authored, f.id AS authored_id
            FROM features f
            JOIN attributes own
              ON own.feature_id = f.id AND own.key = ?
            WHERE f.featuretype = ?
        )
        SELECT raw_id, seqid, strand, MIN(file_order) AS first_file_order,
               BOOL_OR(is_authored) AS has_authored_parent,
               COUNT(DISTINCT authored_id) FILTER (WHERE is_authored) AS authored_id_count,
               MIN(authored_id) FILTER (WHERE is_authored) AS authored_id
        FROM candidates
        GROUP BY raw_id, seqid, strand
        ORDER BY raw_id, first_file_order, seqid, COALESCE(strand, '')
        """,
        [attribute, *child_types, attribute, parent_type],
    ).fetchall()
    if not groups:
        return

    # Generated suffixes must not claim an ID supplied elsewhere as a future
    # inferred parent, even though that parent row has not been inserted yet.
    reserved = {
        row[0]
        for row in con.execute(
            "SELECT DISTINCT value FROM attributes WHERE key IN (?, ?)", list(group_keys)
        ).fetchall()
    }
    taken = {row[0] for row in con.execute("SELECT id FROM features").fetchall()}
    taken.update(
        row[0] for row in con.execute("SELECT resolved_id FROM __gtf_parent_map").fetchall()
    )

    by_raw: dict[str, list[tuple[str, str | None, int | None, bool, int, str | None]]] = {}
    for raw_id, seqid, strand, first_file_order, is_authored, authored_count, authored_id in groups:
        by_raw.setdefault(raw_id, []).append(
            (seqid, strand, first_file_order, bool(is_authored), int(authored_count), authored_id)
        )

    mapping_rows: list[tuple] = []
    conflict_rows: list[tuple] = []
    for raw_id, locations in by_raw.items():
        for (
            seqid,
            strand,
            _first_file_order,
            _is_authored,
            authored_count,
            _authored_id,
        ) in locations:
            if authored_count > 1:
                raise SynthesisConflictError(
                    f"cannot resolve {parent_type} {raw_id!r}: {authored_count} authored "
                    f"{parent_type} IDs share ({seqid!r}, {strand!r}); children naming "
                    f"{attribute} are ambiguous"
                )
        # With inference disabled, a bare gene_id/transcript_id is metadata,
        # not a request to invent a parent. We still must route and validate
        # IDs that *do* name an authored parent; otherwise a child on another
        # chromosome silently attaches to that authored row in compat mode.
        if not synthesize_missing and not any(location[3] for location in locations):
            continue
        authored_ids = {location[5] for location in locations if location[3]}
        raw_id_collision = synthesize_missing and raw_id in taken and raw_id not in authored_ids
        occupied = (
            fetch_one(
                con,
                "SELECT featuretype, is_synthetic FROM features WHERE id = ? LIMIT 1",
                [raw_id],
            )
            if raw_id_collision
            else None
        )
        # `gene_id "X"; transcript_id "X"` is the UCSC knownGene convention,
        # not an ambiguity: one locus, one identifier reused across two
        # levels. Transcripts are resolved before genes, so by the time the
        # gene pass runs, the id is held by a transcript THIS INGEST JUST
        # INVENTED from the very same line -- and refusing to continue means
        # refusing the whole file. Two upstream fixtures and every GTF corpus
        # tripped it.
        #
        # The oracle's rule, measured rather than assumed: keep the inner
        # parent, skip the outer one, under EVERY merge_strategy -- gffutils
        # merges an inferred feature into an inferred incumbent whatever the
        # strategy, so `create_unique` used to invent a suffixed gene (`X_1`)
        # the oracle never creates. Children stay attached to the transcript;
        # there is simply no gene level.
        if occupied is not None and occupied[1]:
            continue
        # An AUTHORED occupant is a genuinely different feature that the
        # source named itself, usually at another locus, so it still raises
        # (or, under create_unique, splits below). Skipping there would
        # silently detach that parent's children from the hierarchy.
        if raw_id_collision and merge_strategy != "create_unique":
            assert occupied is not None
            occupied_type = occupied[0]
            raise SynthesisConflictError(
                f"cannot synthesize {parent_type} {raw_id!r}: that ID is already used "
                f'by featuretype {occupied_type!r}. Use merge_strategy="create_unique" '
                "to suffix the inferred parent with provenance."
            )
        if len(locations) > 1 and merge_strategy != "create_unique":
            rendered = ", ".join(
                f"({seqid!r}, {strand!r}, first source order {order})"
                for seqid, strand, order, _is_authored, _authored_count, _authored_id in locations
            )
            raise SynthesisConflictError(
                f"cannot synthesize {parent_type} {raw_id!r}: {attribute} occurs "
                f"in {len(locations)} (seqid, strand) groups: {rendered}. "
                'Use merge_strategy="create_unique" to split the inferred parent '
                "deterministically."
            )
        if (
            len(locations) > 1
            and merge_strategy == "create_unique"
            and not synthesize_missing
            and any(not location[3] for location in locations)
        ):
            raise SynthesisConflictError(
                f"cannot split {parent_type} {raw_id!r} across "
                f"{len(locations)} (seqid, strand) groups because {parent_type} "
                "inference is disabled and at least one group has no authored parent. "
                f"Enable {parent_type} inference or correct the conflicting {attribute} values."
            )

        authored_locations = [index for index, location in enumerate(locations) if location[3]]
        canonical_index = authored_locations[0] if authored_locations else 0
        for rank, (
            seqid,
            strand,
            first_file_order,
            is_authored,
            _authored_count,
            authored_id,
        ) in enumerate(locations):
            if is_authored:
                resolved_id = authored_id or raw_id
            elif rank == canonical_index and not raw_id_collision:
                resolved_id = raw_id
            else:
                resolved_id = IdSpecResolver._autoincrement(raw_id, autoinc)
                while resolved_id in taken or resolved_id in reserved:
                    resolved_id = IdSpecResolver._autoincrement(raw_id, autoinc)
            taken.add(resolved_id)
            mapping_rows.append((parent_type, raw_id, seqid, strand, resolved_id, first_file_order))
            if len(locations) > 1 or raw_id_collision:
                if raw_id_collision:
                    detail = (
                        f"{attribute}={raw_id!r} collides with an existing wrong-type feature; "
                        f"inferred {parent_type} is ({seqid!r}, {strand!r})"
                    )
                else:
                    detail = (
                        f"{attribute} spans {len(locations)} genomic groups; "
                        f"group {rank + 1} is ({seqid!r}, {strand!r})"
                    )
                conflict_rows.append(
                    (raw_id, resolved_id, "gtf_synthesis_split", first_file_order, detail)
                )

    _insert_rows(
        con,
        "__gtf_parent_map",
        ("parent_type", "raw_id", "seqid", "strand", "resolved_id", "first_file_order"),
        mapping_rows,
    )
    _record_id_conflicts(con, conflict_rows)


def _resolve_deferred_duplicates(con, deferred, options, autoinc, builder, seqid_to_y, fmt):
    """Apply `merge` / `replace` to rows held back during the bulk load.

    Both strategies need to see the row already in the database, so they
    cannot be decided while streaming. They are decided here in file order,
    exactly as a row-by-row pass decides them, but against copies of the rows
    involved -- read in one query each -- and the outcome is written back in
    bulk. Row by row, every duplicate cost at least one scan (the attributes
    table has no index yet, and a rename's `id = ? OR raw_id = ?` probe cannot
    use the key), and every renamed row was its own INSERT: hours on a
    split-CDS corpus. `tests/test_resolve_deferred.py` keeps that pass as the
    oracle.

    Returns the (original_id, new_id) pairs to record in `duplicates`.
    """
    ids = list(dict.fromkeys(fid for fid, _feat, _order in deferred))

    if options.merge_strategy == "replace":
        # Last one wins: the incumbent and every earlier replacement go.
        last = {fid: (feat, file_order) for fid, feat, file_order in deferred}
        con.execute(
            "DELETE FROM attributes WHERE feature_id IN (SELECT UNNEST(?::VARCHAR[]))", [ids]
        )
        con.execute("DELETE FROM features WHERE id IN (SELECT UNNEST(?::VARCHAR[]))", [ids])
        for fid, (feat, file_order) in last.items():
            builder.append(fid, feat, file_order)
            if len(builder) >= DEFAULT_BATCH_SIZE:
                builder.flush_into(con)
        builder.flush_into(con)
        return []

    # merge
    compare = [f for f in _MERGE_COMPARE_FIELDS if f not in options.force_merge_fields]
    fields: dict[str, dict] = {
        row[0]: dict(zip(_MERGE_COMPARE_FIELDS, row[1:], strict=True))
        for row in con.execute(
            f"SELECT id, {', '.join(_quote(f) for f in _MERGE_COMPARE_FIELDS)} "
            "FROM features WHERE id IN (SELECT UNNEST(?::VARCHAR[]))",
            [ids],
        ).fetchall()
    }
    attrs: dict[str, list[tuple[str, str]]] = {}
    for fid, key, value in con.execute(
        "SELECT feature_id, key, value FROM attributes "
        "WHERE feature_id IN (SELECT UNNEST(?::VARCHAR[])) ORDER BY rowid",
        [ids],
    ).fetchall():
        attrs.setdefault(fid, []).append((key, value))
    present = {fid: set(rows) for fid, rows in attrs.items()}

    new_attribute_rows: list[tuple] = []
    field_updates: dict[str, dict[str, str]] = {}
    merged: dict[str, None] = {}  # ids folded into, in first-merge order
    renames: list[tuple] = []
    for fid, feat, file_order in deferred:
        existing = fields.get(fid, {})
        same = bool(existing) and all(
            _as_text(existing[f]) == _as_text(getattr(feat, f)) for f in compare
        )
        if not same:
            # gffutils falls back to create_unique when the other columns
            # differ, and records the rename in `duplicates`.
            renames.append((fid, feat, file_order))
            continue
        # Same everywhere else: fold this row's attributes into the incumbent.
        seen = present.setdefault(fid, set())
        for key, value, idx in feat.attributes_pairs:
            if (key, value) not in seen:
                seen.add((key, value))
                attrs.setdefault(fid, []).append((key, value))
                new_attribute_rows.append((fid, key, value, idx))
        # `force_merge_fields` collapse to a sorted comma-joined string.
        for fld in options.force_merge_fields:
            value = ",".join(sorted({_as_text(existing[fld]), _as_text(getattr(feat, fld))}))
            existing[fld] = value
            field_updates.setdefault(fid, {})[fld] = value
        merged[fid] = None

    new_duplicates = _rename_deferred(con, renames, autoinc, builder)

    if new_attribute_rows:
        _insert_rows(con, "attributes", ("feature_id", "key", "value", "idx"), new_attribute_rows)
    for fid, updates in field_updates.items():
        for fld, value in updates.items():
            con.execute(f"UPDATE features SET {_quote(fld)} = ? WHERE id = ?", [value, fid])
    # The normalized rows are now the truth for each merged feature; bring the
    # raw blob back in line with them.
    blobs = [
        (fid, blob)
        for fid in merged
        if (blob := _render_attributes_blob(attrs.get(fid, []), fmt)) is not None
    ]
    if blobs:
        register(
            con,
            "__staging_blobs",
            pa.table({"id": [b[0] for b in blobs], "blob": [b[1] for b in blobs]}),
        )
        con.execute(
            "UPDATE features SET attributes_blob = s.blob FROM __staging_blobs s "
            "WHERE features.id = s.id"
        )
        con.unregister("__staging_blobs")
    return new_duplicates


#: Candidate ids checked in the one bulk query, per renamed base, beyond the
#: number of renames it needs. Past this a rename asks the database itself.
_RENAME_HEADROOM = 16


def _rename_deferred(con, renames, autoinc, builder) -> list[tuple[str, str]]:
    """Store each `merge` duplicate that differs from its incumbent under the
    next free `<id>_<n>`, as `_free_autoincrement` would name it one by one:
    free means no feature's `id` or `raw_id` is already it."""
    if not renames:
        return []
    need: dict[str, int] = {}
    for fid, _feat, _order in renames:
        need[fid] = need.get(fid, 0) + 1
    candidates = [
        f"{base}_{autoinc.get(base, 0) + i}"
        for base, n in need.items()
        for i in range(1, n + _RENAME_HEADROOM + 1)
    ]
    checked = set(candidates)
    taken = {
        row[0]
        for row in con.execute(
            "SELECT id FROM features WHERE id IN (SELECT UNNEST(?::VARCHAR[])) "
            "UNION SELECT raw_id FROM features WHERE raw_id IN (SELECT UNNEST(?::VARCHAR[]))",
            [candidates, candidates],
        ).fetchall()
    }
    pairs = []
    for fid, feat, file_order in renames:
        while True:
            candidate = IdSpecResolver._autoincrement(fid, autoinc)
            if candidate in taken:
                continue
            if candidate not in checked and scalar(
                con,
                "SELECT COUNT(*) FROM features WHERE id = ? OR raw_id = ?",
                [candidate, candidate],
            ):
                continue
            break
        taken.add(candidate)
        builder.append(candidate, feat, file_order)
        if len(builder) >= DEFAULT_BATCH_SIZE:
            builder.flush_into(con)
        pairs.append((fid, candidate))
    builder.flush_into(con)
    return pairs


def _render_attributes_blob(rows, fmt: str) -> bytes | None:
    """Column 9 for a feature's normalized (key, value) rows, in row order;
    None when it has none.

    A merged feature is the one case where the raw column-9 bytes stop being
    the truth: `merge_strategy="merge"` folds the incoming row's attributes
    into the existing feature's `attributes` rows, but the blob still holds
    only what the first line said. Since `Feature.attributes` reads the blob
    (that is the whole point of the byte-faithful fast path), the merge was
    invisible to every caller until the blob was rebuilt from the rows.
    """
    if not rows:
        return None

    # Preserve first-seen key order and collapse repeats into one multi-valued
    # entry, which is how both engines' parsers present them.
    grouped: dict[str, list[str]] = {}
    for key, value in rows:
        grouped.setdefault(key, []).append(value)

    if fmt == "gtf":
        parts = [f'{k} "{v}"' for k, values in grouped.items() for v in values]
        blob = "; ".join(parts)
    else:
        # The `attributes` rows hold DECODED values, so they have to be
        # re-encoded on the way back into column 9. Without this a merged
        # value containing `;` or `,` is written to the database unescaped,
        # and every later read of that feature parses it as several
        # attributes -- corruption that outlives the process, unlike the
        # serialization-only case.
        blob = ";".join(
            f"{k}={','.join(encode_value(v) for v in values)}" for k, values in grouped.items()
        )
    return blob.encode("utf-8")


def _quote(field: str) -> str:
    """`end` is reserved in SQL, so it always needs quoting."""
    return '"end"' if field == "end" else field


def _as_text(value) -> str:
    return "" if value is None else str(value)


# ---------------------------------------------------------------------------
# Public entry point.
# ---------------------------------------------------------------------------


#: Suffix for the file an ingest writes before it is known to have succeeded.
#: Carries the pid so two processes building the same target do not collide on
#: the scratch file.
_TMP_SUFFIX = ".gffbase-building"


def _remove_quietly(path: str) -> None:
    """Delete `path` and any DuckDB sidecar, ignoring what is not there.

    `{path}.tmp` is where DuckDB spills when an operation outgrows memory,
    and it is a directory. It used to be `unlink`ed like the others, which
    fails on a directory -- silently, here -- so an ingest that spilled and
    then failed left its spill files behind, possibly gigabytes of them.
    """
    for candidate in (path, f"{path}.wal", f"{path}.tmp"):
        if os.path.isdir(candidate) and not os.path.islink(candidate):
            shutil.rmtree(candidate, ignore_errors=True)
            continue
        try:
            os.unlink(candidate)
        except OSError:
            pass


def from_file(
    path: str,
    dbfn: str = ":memory:",
    **kwargs,
) -> tuple[duckdb.DuckDBPyConnection, IngestStats]:
    """Ingest a GFF3 or GTF file into a DuckDB database, atomically.

    The destination either does not exist or is a complete database: the ingest
    writes to a scratch file beside it and renames on success, so a failure
    part-way leaves nothing behind and an existing database is not destroyed
    until its replacement is finished.

    Before this, a failed ingest left a file that was valid DuckDB but held no
    data and no `meta` rows. Retrying then refused with "already exists. Pass
    force=True", and opening it silently produced an empty database that
    reported itself as current -- the two ways this could mislead someone were
    to make them force-overwrite something, or to believe their data had
    loaded.

    See `_build_database` for the ingest itself and the full argument list.
    """
    options = kwargs.get("options")
    force = options.force if options is not None else kwargs.get("force", False)
    with _verbose_logging(options.verbose if options is not None else False):
        return _from_file(path, dbfn, force, kwargs)


def _from_file(path: str, dbfn: str, force: bool, kwargs: dict):
    if dbfn == ":memory:":
        return _build_database(path, dbfn, **kwargs)

    if os.path.exists(dbfn) and not force:
        raise ValueError(f"{dbfn} already exists. Pass force=True to overwrite.")

    tmp = f"{dbfn}{_TMP_SUFFIX}.{os.getpid()}"
    _remove_quietly(tmp)
    try:
        con, stats = _build_database(path, tmp, **kwargs)
    except BaseException:
        # BaseException, not Exception: a KeyboardInterrupt during a long
        # ingest is exactly when a half-written file would be left behind.
        _remove_quietly(tmp)
        raise

    # Close before renaming so DuckDB checkpoints and drops its WAL; the
    # replacement is then a single file and `os.replace` is atomic on any one
    # filesystem.
    con.close()
    try:
        os.replace(tmp, dbfn)
    except OSError:
        _remove_quietly(tmp)
        raise
    return duckdb.connect(dbfn), stats


def _build_database(
    path: str,
    dbfn: str = ":memory:",
    *,
    options: IngestOptions | None = None,
    force: bool = False,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_depth: int = DEFAULT_MAX_DEPTH,
    disable_infer_genes: bool = False,
    disable_infer_transcripts: bool = False,
    gtf_subfeature: str = "exon",
    engine: str | None = "auto",
    build_rtree: bool = True,
    autoinc_seed: dict | None = None,
    validate: bool = True,
) -> tuple[duckdb.DuckDBPyConnection, IngestStats]:
    """Ingest a GFF3 or GTF file into a DuckDB database.

    Returns the open connection plus an `IngestStats` summary. The connection
    is the canonical handle `FeatureDB` wraps.

    `options` carries the full `create_db` policy (id_spec, merge_strategy,
    transform, ...). The individual keyword arguments are the older, narrower
    interface and are folded into `options` when it is not supplied.

    `autoinc_seed` starts the autoincrement counters somewhere other than
    zero. `FeatureDB.update` stages new features through this function and
    passes the target database's counters, so an id generated here cannot
    reissue one the target already holds. It also passes `validate=False`:
    a staged fragment is not a database in its own right (its `Parent`s live
    in the target), so the strict-mode check runs on the target instead.
    """
    if options is None:
        options = IngestOptions(
            force=force,
            disable_infer_genes=disable_infer_genes,
            disable_infer_transcripts=disable_infer_transcripts,
            gtf_subfeature=gtf_subfeature,
        )
    force = options.force
    disable_infer_genes = options.disable_infer_genes
    disable_infer_transcripts = options.disable_infer_transcripts
    gtf_subfeature = options.gtf_subfeature

    # `dbfn` is already resolved by `from_file` -- either ":memory:" or the
    # scratch path it will rename from. Existence and `force` are decided
    # there, so that an ingest which fails never touches the real target.
    clock = _StageClock()
    # The one place a database file is created, so the one place its storage
    # format is chosen: portable under DuckDB 2 unless `pragmas` says otherwise.
    con = _create_database(dbfn, options.pragmas)
    _apply_pragmas(con, options.pragmas)
    budget = _MemoryBudget(con, dbfn, options.pragmas)
    con.execute(DDL)

    # Load the spatial extension UPFRONT (it used to be lazy, after bulk
    # load). This lets us widen the `features` schema to include `bbox`
    # and stamp the R-tree envelope inline during the Arrow batch INSERT,
    # eliminating two full-table UPDATE passes that used to dominate
    # ingest wall time.
    has_spatial = build_rtree and not _rtree_disabled_by_env() and _try_load_spatial(con)
    if has_spatial:
        con.execute("ALTER TABLE features ADD COLUMN IF NOT EXISTS bbox GEOMETRY")

    # Drive the parser.
    it = _parser.parse_gff(
        path,
        engine=engine,
        checklines=options.checklines,
        force_dialect_check=options.force_dialect_check,
        force_gff=options.force_gff,
        validation=options.resolved_mode.validation,
        strict=options.resolved_mode.raises,
        _keep_spaces=options.keep_spaces,
    )
    seqid_to_y: dict = {}
    builder = _ArrowBatchBuilder(seqid_to_y, has_spatial=has_spatial)
    # Autoincrement counters, keyed by base. gffutils keeps the same table:
    # `<featuretype>_<n>` for a feature whose id_spec yields nothing, and
    # `<id>_<n>` for a `create_unique` collision.
    autoinc: dict = dict(autoinc_seed or {})
    seen_ids: dict = {}
    duplicate_pairs: list = []  # (original_id, new_id) for the duplicates table
    # Rows held back for a post-load pass. Only `merge` and `replace` need
    # this -- the other three strategies decide at the point of collision --
    # so the memory cost is opt-in.
    deferred: list = []
    file_order = 0
    n_raw = 0
    n_skipped = 0
    # Resolve the dialect format ONCE — calling `it.dialect()` per record
    # is a Rust↔Python boundary cost we shouldn't pay 5 M times. The
    # parser commits to a dialect during the peek phase, so the value is
    # stable from the first yielded record onward.
    _fmt_cache: str | None = None
    _dialect_cache: dict = {"fmt": "gff3"}
    resolver = None
    strategy = options.merge_strategy
    transform = options.transform
    fuse_multipart = options.fuses_multipart
    started = time.perf_counter()
    report = _log.isEnabledFor(logging.INFO)
    if report:
        _log.info("parsing %s", "the input" if options.from_string else path)
    clock.mark("setup")
    # Flushes are timed inside the loop (there are few of them), so `parse`
    # and `append` can be told apart without a clock read per row.
    append_seconds = 0.0

    # The Rust producer does the per-row work below -- ids, duplicates,
    # batching -- without a Python object per row, wherever it can. The loop
    # below is then handed nothing and stays the path for `transform=`,
    # callable id specs and the pure-Python engine.
    native = _native_producer(it, options, batch_size, autoinc)
    records = it if native is None else ()
    if native is not None:
        it, _dialect_cache, _fmt_cache = native
        producer = it.producer
        logged = 0
        while (batch := producer.next_batch()) is not None:
            feats, attrs = _tables_from_producer(batch, fuse=fuse_multipart)
            t0 = time.perf_counter()
            _insert_batch(con, feats, attrs, has_spatial)
            append_seconds += time.perf_counter() - t0
            deferred.extend(
                (fid, ParsedFeature.from_tuple(record), order)
                for fid, order, record in batch["deferred"]
            )
            for fid in batch["dropped"]:
                _log.warning("Duplicate lines in file for id '%s'; ignoring all but the first", fid)
            # Before the next batch is built, not after: holding this one
            # through the next call kept two batches alive at the peak.
            del batch, feats, attrs
            n_raw = producer.counts()[0]
            if report and n_raw // _PROGRESS_EVERY > logged:
                logged = n_raw // _PROGRESS_EVERY
                _log.info("%d records parsed (%.0f s)", n_raw, time.perf_counter() - started)
        n_raw, n_skipped, file_order = producer.counts()
        autoinc.clear()
        autoinc.update(producer.autoincrements())
        seqid_to_y.update(producer.seqid_map())
        del producer
        it.finish()

    for feat in records:
        file_order += 1
        n_raw += 1
        if report and not n_raw % _PROGRESS_EVERY:
            _log.info("%d records parsed (%.0f s)", n_raw, time.perf_counter() - started)
        if resolver is None:
            # The dialect is only knowable once the parser has committed to
            # one, which the Python engine does on first yield -- so this is
            # resolved on the first record and then reused, rather than paying
            # a Rust/Python boundary crossing per row.
            _dialect_cache = options.dialect if options.dialect is not None else _dialect_safe(it)
            _fmt_cache = _dialect_cache.get("fmt", "gff3")
            resolver = options.resolver_for(_fmt_cache)

        if transform is not None:
            # gffutils semantics: the transform may return a replacement
            # feature, or anything falsy to drop the record entirely.
            result = transform(_FeatureAdapter(feat, _dialect_cache))
            if not result:
                n_skipped += 1
                continue
            if result is not True:
                feat = _unwrap_transformed(result, feat, _dialect_cache)

        if _fmt_cache == "gtf" and feat.featuretype in ("gene", "transcript"):
            _name_bare_gtf_parent(feat, options)
        fid, origin = resolver.resolve(feat, autoinc)
        if origin == "autoincrement":
            # A generated `<featuretype>_<n>` that a line before this one
            # already used literally is not a duplicate of it -- the caller
            # never wrote this id -- so draw the next free one instead.
            while fid in seen_ids:
                fid = IdSpecResolver._autoincrement(feat.featuretype, autoinc)
        # `(raw_id, occ)` is the schema-v2 surrogate identity: the id column 9
        # yielded, plus how many lines before this one yielded the same. It is
        # what the multipart resolve pass groups on, and it is free here --
        # `seen_ids` already had to know, it just recorded a bare `True`.
        raw_id = fid
        occ = seen_ids.get(fid, 0)
        seg_idx = 0

        if occ:
            if fuse_multipart:
                # Strict mode: a duplicate id is a CANDIDATE discontinuous
                # feature, not yet an error. Load it under a surrogate id and
                # let the resolve pass decide, once it can see the whole run.
                # The surrogate deliberately does not go through
                # `_autoincrement`: these rows are either deleted (fused) or
                # renamed (split), so polluting the `autoincrements` table with
                # counters that get undone would misinform a later `update()`.
                fid = _surrogate_id(raw_id, occ)
                seg_idx = occ
            elif strategy == "error":
                raise DuplicateIDError(f"Duplicate ID {fid}")
            elif strategy == "warning":
                _log.warning("Duplicate lines in file for id '%s'; ignoring all but the first", fid)
                n_skipped += 1
                continue
            elif strategy == "create_unique":
                # Note: NO `duplicates` row here. gffutils only records a
                # rename when `merge` falls back to create_unique, because
                # that table exists to let a later merge find the sibling
                # rows -- and under plain create_unique there is nothing to
                # merge. Recording it anyway made `duplicates` disagree with
                # the oracle on every deduplicated file.
                #
                # Skip suffixes the file already used literally: Liftoff names
                # extra copies `<id>_1`, `<id>_2`, so when `X_1` came first a
                # later duplicate of `X` was renamed to `X_1` too and the load
                # died on a DuckDB primary-key violation.
                fid = IdSpecResolver._autoincrement(fid, autoinc)
                while fid in seen_ids:
                    fid = IdSpecResolver._autoincrement(raw_id, autoinc)
            else:
                # merge / replace: resolved after the bulk load, against the
                # row that is already in the database.
                deferred.append((fid, feat, file_order))
                continue
        # Count occurrences of the *raw* id, and separately mark any renamed id
        # as taken. Both entries matter: the count drives `occ`, and without the
        # second one a later line literally named `g1_1` would not be seen as
        # colliding with the rename that produced `g1_1`, which is a primary-key
        # violation rather than a resolution.
        seen_ids[raw_id] = occ + 1
        if fid != raw_id:
            seen_ids[fid] = 1
        builder.append(fid, feat, file_order, raw_id, occ, origin, seg_idx=seg_idx)
        if len(builder) >= batch_size:
            t0 = time.perf_counter()
            builder.flush_into(con)
            append_seconds += time.perf_counter() - t0

    # gffutils raises here too. A database with no features is never what a
    # caller wanted, and building one silently hid three real mistakes: the
    # wrong file (empty, or headers and FASTA only), a gzip stream the reader
    # did not recognize, and a transform that rejected every record.
    if n_raw == 0:
        source = "the input" if options.from_string else repr(os.fspath(path))
        raise EmptyInputError(
            f"no features in {source}: it is empty, or holds only comments, "
            "directives or FASTA, or is not GFF3/GTF text at all"
        )
    if n_raw == n_skipped and transform is not None:
        raise EmptyInputError(
            f"the transform rejected all {n_raw} features, so there is nothing to store"
        )
    t0 = time.perf_counter()
    builder.flush_into(con)
    append_seconds += time.perf_counter() - t0
    clock.mark("parse", less=append_seconds)
    clock.add("append", append_seconds)

    # Multipart resolution, BEFORE edges, GTF synthesis and the
    # `autoincrements` write: edges and the closure are then built once against
    # final logical ids and never need rewriting, synthesized rows are never
    # duplicate candidates, and a `split` resolution's renames are reflected in
    # the counters that get persisted below.
    #
    # And before the primary key. Fusion deletes and rewrites `features` rows,
    # and with the key in place every change also updated its index: most of
    # fusion's time (GENCODE chr1-3: 22 s of 31 on DuckDB 1.5; DuckDB 2 paid
    # it at COMMIT). Fusion relies on unique ids, so the uniqueness the key
    # would check first is checked first, and fails with the key's error.
    n_multipart = 0
    if fuse_multipart:
        budget.checkpoint()
        budget.run(_check_ids_unique, con)
        n_multipart = budget.stage(
            lambda: resolve_multipart(con, options, autoinc, has_spatial), autoinc
        )
        clock.mark("multipart")

    # Before anything looks a feature up by id: the merge/replace pass below
    # does, row by row.
    budget.run(_add_features_primary_key, con)
    budget.checkpoint()
    clock.mark("primary_key")
    if report:
        _log.info(
            "%d records parsed, %d skipped (%.0f s)",
            n_raw,
            n_skipped,
            time.perf_counter() - started,
        )

    if deferred:
        duplicate_pairs.extend(
            _resolve_deferred_duplicates(
                con, deferred, options, autoinc, builder, seqid_to_y, _fmt_cache or "gff3"
            )
        )

    if duplicate_pairs:
        dup_tbl = pa.table(
            {
                "original_id": [b for b, _ in duplicate_pairs],
                "new_id": [n for _, n in duplicate_pairs],
            }
        )
        register(con, "__staging_dups", dup_tbl)
        con.execute(
            "INSERT INTO duplicates (original_id, new_id) "
            "SELECT original_id, new_id FROM __staging_dups"
        )
        con.unregister("__staging_dups")
    clock.mark("duplicates")

    # Before GTF synthesis: the post-synthesis patch below reads this table to
    # stamp a synthesized row's seqid_y and bbox.
    _persist_seqid_map(con, seqid_to_y)

    # An explicit `dialect=` replaces inference, as in gffutils: it decides
    # GTF vs GFF3 handling and is what gets stored and used for rendering.
    # Attribute parsing stays per-line either way.
    dialect = normalize_dialect(options.dialect) if options.dialect is not None else it.dialect()
    directives = list(it.directives())
    fmt = (dialect or {}).get("fmt", "gff3")

    # Persist directives in one shot (set-based).
    if directives:
        dir_table = pa.table({"directive": directives})
        register(con, "__staging_directives", dir_table)
        con.execute("INSERT INTO directives (directive) SELECT directive FROM __staging_directives")
        con.unregister("__staging_directives")
    clock.mark("directives")

    # Ingest-level findings, reported beside the parser's own warnings.
    extra_warnings: list[dict] = []

    # Set-based normalization passes.
    n_synth_t = 0
    n_synth_g = 0

    if fmt == "gtf":
        _log.info("inferring GTF transcripts and genes")
        n_synth_t, n_synth_g, found = budget.stage(
            lambda: _infer_gtf_parents(
                con,
                options,
                autoinc,
                gtf_subfeature,
                disable_infer_transcripts,
                disable_infer_genes,
                has_spatial,
            ),
            autoinc,
        )
        extra_warnings.extend(found)
        budget.checkpoint()
        clock.mark("gtf_inference")
    else:
        budget.run(con.execute, EDGES_FROM_PARENT)
        clock.mark("edges")

    # Persist after synthesis: create_unique parent splitting and a custom
    # synthesized-row id_spec may advance the same counters as the streaming
    # duplicate pass.  Writing earlier let a subsequent update reissue one of
    # those late IDs.
    if autoinc:
        ai_tbl = pa.table({"base": list(autoinc.keys()), "n": [int(v) for v in autoinc.values()]})
        register(con, "__staging_autoinc", ai_tbl)
        con.execute("INSERT INTO autoincrements (base, n) SELECT base, n FROM __staging_autoinc")
        con.unregister("__staging_autoinc")
    clock.mark("autoincrements")

    # Closure via recursive CTE.
    _log.info("building the transitive closure (depth <= %d)", max_depth)
    budget.run(build_closure, con, max_depth)
    budget.checkpoint()
    clock.mark("closure")

    # A cyclic `Parent` graph is malformed GFF3. The walk above no longer
    # follows the cycle, so the database is usable and bounded -- but staying
    # silent would leave the user with a hierarchy that quietly is not the one
    # their file describes.
    cycles = con.execute(FIND_PARENT_CYCLES).fetchall()
    if cycles:
        detail = ", ".join(f"{p!r} -> {c!r}" for p, c in cycles[:5])
        _log.warning(
            "%d Parent relationship(s) form a cycle and were not followed: %s%s",
            len(cycles),
            detail,
            " ..." if len(cycles) > 5 else "",
        )
        con.executemany(
            "INSERT INTO id_conflicts (raw_id, resolved_id, kind, file_order, detail) "
            "VALUES (?, ?, 'parent_cycle', NULL, 'Parent cycle; edge not followed')",
            cycles,
        )
    clock.mark("cycles")

    # Indexes — only after all data is materialized.
    _log.info("building indexes")
    # One at a time, each followed by a checkpoint: a finished index stays in
    # memory until it is written out, so built together they had to fit
    # together (GENCODE failed at 1 GB), while each alone fits in 1 GB.
    for statement in filter(None, (s.strip() for s in POST_LOAD_INDEXES.split(";"))):
        budget.run(con.execute, statement)
        budget.checkpoint()
    clock.mark("indexes")

    # Optional R-tree. When spatial is loaded, this is a
    # single CREATE INDEX over the bbox column we already populated
    # inline during the Arrow batch INSERTs (no UPDATE pass).
    rtree_built = False
    if has_spatial:
        _log.info("building the R-tree")
        rtree_built = budget.run(_finalize_rtree, con)
        budget.checkpoint()
        clock.mark("rtree")

    # SQLite-compat views (must run after closure has been populated).
    # `segments_all` first -- `features_compat` is defined on top of it.
    con.execute(SEGMENTS_ALL_VIEW)
    con.execute(COMPAT_VIEWS_SQL)

    # Write the configured traversal budget before strict validation. INV-11
    # recomputes the closure from ``edges`` and needs the promised max depth;
    # inferring it from the possibly-corrupt closure is exactly what would let
    # a missing deepest row escape detection.
    _write_meta(
        con,
        dialect,
        fmt,
        rtree_built=rtree_built,
        max_depth=max_depth,
        resolved_mode=options.resolved_mode,
    )
    clock.mark("views_meta")

    # Strict mode validates what it just built. The failure these catch is not
    # a crash but a database that answers plausibly and wrongly -- a fused
    # feature whose envelope is narrower than its segments simply stops being
    # returned by `region()`, with nothing raised anywhere. Compat mode does
    # not run this: it exists to load whatever gffutils loads, and several of
    # these invariants describe structure a tolerated file will not have.
    #
    # With DuckDB's own memory limit: the budget exists for the steps that
    # write, and validation only reads. Under 512 MiB its checks spilled --
    # GENCODE's took 33 s rather than 5, and INV-6 could not run at all.
    budget.release()
    if validate and options.resolved_mode.validation == VALIDATION_NCBI:
        from gffbase.validate import validate_db

        validate_db(con, level="fast", raise_on_error=True)
        clock.mark("validate")

    # Stats.
    n_attributes = scalar(con, "SELECT COUNT(*) FROM attributes")
    n_edges = scalar(con, "SELECT COUNT(*) FROM edges")
    n_closure = scalar(con, "SELECT COUNT(*) FROM closure")
    clock.mark("stats")
    if report:
        _log.info(
            "done: %d features, %d edges in %.1f s",
            scalar(con, "SELECT COUNT(*) FROM features"),
            n_edges,
            time.perf_counter() - started,
        )

    return con, IngestStats(
        n_features_raw=n_raw,
        n_features_synthetic_transcripts=n_synth_t,
        n_features_synthetic_genes=n_synth_g,
        n_attributes=n_attributes,
        n_edges=n_edges,
        n_closure_rows=n_closure,
        rtree_built=rtree_built,
        fmt=fmt,
        dialect=dialect,
        directives=directives,
        warnings=list(getattr(it, "warnings", []) or []) + extra_warnings,
        n_skipped=n_skipped,
        n_multipart=n_multipart,
        stages=clock.stages,
    )


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


def _add_features_primary_key(con) -> None:
    """Make `features.id` the primary key, now that the bulk load is in.

    The resolver has already made every id unique, so a failure here is a
    resolution defect. It is reported as the duplicate it is, naming one id,
    rather than as DuckDB's constraint message.
    """
    try:
        con.execute(FEATURES_PRIMARY_KEY)
    except duckdb.ConstraintException as exc:
        raise DuplicateIDError(f"Duplicate ID {_first_duplicate_id(con)}") from exc


def _check_ids_unique(con) -> None:
    """Fail as `_add_features_primary_key` would, without building the key.

    For strict mode, which fuses before the key exists: fusion finds rows by
    id, and a duplicated id would have it delete every row holding it.
    """
    if scalar(con, "SELECT COUNT(*) - COUNT(DISTINCT id) FROM features"):
        raise DuplicateIDError(f"Duplicate ID {_first_duplicate_id(con)}")


def _first_duplicate_id(con) -> str:
    """The duplicated id appearing first in the file, or '?'."""
    row = fetch_one(
        con,
        "SELECT id FROM features GROUP BY id HAVING count(*) > 1 ORDER BY min(file_order) LIMIT 1",
    )
    return row[0] if row else "?"


def _infer_gtf_parents(
    con,
    options,
    autoinc,
    gtf_subfeature,
    disable_infer_transcripts,
    disable_infer_genes,
    has_spatial,
):
    """Infer GTF transcripts and genes, link them, and name them.

    One step, so the memory budget can roll it back and run it again whole.
    Returns (transcripts inferred, genes inferred, warnings).
    """
    # The attributes that group children under a parent. gffutils'
    # `gtf_transcript_key` / `gtf_gene_key`; they were accepted and
    # ignored, every statement below naming `transcript_id` / `gene_id`
    # literally. Bound as parameters, never interpolated.
    tkey, gkey = options.gtf_transcript_key, options.gtf_gene_key
    fmt = "gtf"
    n_synth_t = n_synth_g = 0
    gtf_subfeature = _effective_gtf_subfeature(con, gtf_subfeature, options)
    _create_gtf_parent_map(con)
    _prepare_gtf_parent_map(
        con,
        parent_type="transcript",
        attribute=tkey,
        child_types=(gtf_subfeature,),
        merge_strategy=options.merge_strategy,
        autoinc=autoinc,
        synthesize_missing=not disable_infer_transcripts,
        group_keys=(gkey, tkey),
    )
    if not disable_infer_transcripts:
        n_synth_t = _synthesize_transcripts(
            con, gtf_subfeature, tkey, gkey, DERIVED_SOURCE[options.mode]
        )
    _prepare_gtf_parent_map(
        con,
        parent_type="gene",
        attribute=gkey,
        child_types=("transcript", gtf_subfeature),
        merge_strategy=options.merge_strategy,
        autoinc=autoinc,
        synthesize_missing=not disable_infer_genes,
        group_keys=(gkey, tkey),
    )
    if not disable_infer_genes:
        n_synth_g = _synthesize_genes(con, gtf_subfeature, gkey, DERIVED_SOURCE[options.mode])
    con.execute(EDGES_FROM_GTF, [tkey, gkey])
    con.execute(EDGES_GTF_GENE_WITHOUT_TRANSCRIPT, [gkey, tkey])
    con.execute(EDGES_GTF_TRANSCRIPT_GENE_FROM_CHILDREN, [tkey, gkey, gkey])
    warnings = _gtf_missing_transcript_warnings(con, gkey, tkey)
    # After the edges, deliberately -- see `resolve_synthesized_ids`.
    resolve_synthesized_ids(con, options, autoinc, fmt)
    con.execute(GTF_RENDER_SYNTHESIZED_BLOBS)
    # GTF synthesis inserts new rows without seqid_y / bbox set. Patch
    # them up in a single targeted UPDATE (touches only synthesized
    # rows; ~4-9 % of features at GENCODE scale).
    if has_spatial:
        con.execute(
            "UPDATE features "
            "SET seqid_y = m.seqid_y, "
            # NULL coordinates yield a NULL envelope, matching the bulk
            # insert above. This site had no guard at all, so a
            # synthesized parent with an unset coordinate produced a bbox
            # the validator's INV-8 would then flag.
            "    bbox = CASE WHEN features.start IS NULL "
            '              OR features."end" IS NULL THEN NULL '
            "         ELSE ST_MakeEnvelope("
            "             features.start, m.seqid_y, "
            '             features."end", m.seqid_y + 1) END '
            "FROM seqid_map m "
            "WHERE features.seqid = m.seqid AND features.seqid_y IS NULL"
        )
    else:
        con.execute(
            "UPDATE features SET seqid_y = m.seqid_y "
            "FROM seqid_map m "
            "WHERE features.seqid = m.seqid AND features.seqid_y IS NULL"
        )
    return n_synth_t, n_synth_g, warnings


def _dialect_safe(it) -> dict:
    """The parser's committed dialect, or the GFF3 default if it has none."""
    try:
        d = it.dialect()
        if d:
            return dict(d)
    except Exception:
        pass
    return {"fmt": "gff3"}


#: DuckDB's memory limit while ingesting into a file, unless `pragmas` sets
#: one. DuckDB's own default is 80 % of RAM and, under no pressure, it keeps
#: every block it writes: GENCODE GFF3 peaked at 5.4 GB of RSS by default, in
#: the same time as under a limit. The load itself runs in this much; the
#: steps after it that need more (a primary key over millions of ids) get
#: it -- see `_MemoryBudget`.
INGEST_MEMORY_LIMIT = 512 << 20

_SIZE_UNITS = {
    "B": 1,
    "KB": 10**3,
    "MB": 10**6,
    "GB": 10**9,
    "TB": 10**12,
    "KIB": 2**10,
    "MIB": 2**20,
    "GIB": 2**30,
    "TIB": 2**40,
    "PIB": 2**50,
}


def _says_out_of_memory(exc: BaseException) -> bool:
    """Whether DuckDB's message for `exc` reports running out of memory."""
    text = str(exc)
    return "could not allocate" in text or "Out of Memory" in text or "failed to offload" in text


def _gib(n: int) -> str:
    return f"{n / 2**30:.1f} GiB"


def _free_space(path: str) -> int | None:
    """Free bytes on the disk holding `path`, found through its nearest
    existing ancestor: DuckDB creates the temp directory only when it first
    spills, and removes it again."""
    probe = os.path.abspath(path)
    while True:
        if os.path.isdir(probe):
            try:
                return shutil.disk_usage(probe).free
            except OSError:
                return None
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent


def _setting_bytes(text: str) -> int | None:
    """A DuckDB size setting as it reports it (`'805.7 GiB'`), in bytes."""
    match = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", str(text))
    if not match or match.group(2).upper() not in _SIZE_UNITS:
        return None
    return int(float(match.group(1)) * _SIZE_UNITS[match.group(2).upper()])


class _MemoryBudget:
    """DuckDB's memory limit during ingest: small, raised only on demand.

    Starts at `INGEST_MEMORY_LIMIT`. A step that runs out is retried with the
    limit doubled, up to DuckDB's own default: the primary key over FlyBase's
    31.8 M ids needs about 2 GB, so a fixed limit small enough for GENCODE
    would fail there. Only steps that leave nothing behind when they fail go
    through `run`. Inactive for an in-memory database -- a limit below its
    size would only push its own tables out to temporary files, which DuckDB
    does for in-memory tables as for any other -- and when `pragmas` sets
    `memory_limit`: the caller has decided. `release` hands the
    connection back with DuckDB's own limit, for the queries that follow.
    """

    def __init__(self, con, dbfn: str, pragmas: dict | None):
        self.con = con
        chosen = any(str(key).lower() == "memory_limit" for key in (pragmas or {}))
        current = scalar(con, "SELECT current_setting('memory_limit')")
        self.ceiling = _setting_bytes(current) or 0
        self.limit = INGEST_MEMORY_LIMIT
        # Read now, while they can be: once DuckDB invalidates the database --
        # as it does when even the rollback after running out of memory runs
        # out -- every statement fails, and these are what the error has to say.
        self.temp_directory = str(scalar_or(con, "SELECT current_setting('temp_directory')", ""))
        self.temp_cap = str(scalar_or(con, "SELECT current_setting('max_temp_directory_size')", ""))
        # The shortage the current step ran into, if it did. A FatalException
        # later in the same step -- the rollback or the BEGIN before its retry
        # -- is that shortage's doing; one in a later step is not, so every
        # step starts without one.
        self._ran_out: BaseException | None = None
        self.active = dbfn != ":memory:" and not chosen and self.limit < self.ceiling
        if self.active:
            self._set(self.limit)
            # No automatic checkpoint while the budget holds. One runs when
            # the write-ahead log passes 16 MiB, at whatever commit that is,
            # and a checkpoint that runs out of memory is not an error but a
            # FatalException that invalidates the database (GENCODE GTF, in
            # the index build). The one checkpoint happens at close, after
            # `release` has handed back DuckDB's own limit.
            con.execute("SET checkpoint_threshold = '1TB'")

    def _set(self, limit: int) -> None:
        self.con.execute(f"SET memory_limit = '{int(limit)}B'")

    def _grow(self, exc) -> None:
        self._ran_out = exc
        if not self.active:
            raise exc
        if self.limit >= self.ceiling:
            raise self._exhausted(exc) from exc
        self.limit = min(self.limit * 2, self.ceiling)
        try:
            self._set(self.limit)
        except duckdb.OutOfMemoryException:
            # `_roll_back` left the ceiling in force, and DuckDB refuses to go
            # below what it holds and cannot write out. The ceiling stays.
            self.limit = self.ceiling
        except duckdb.FatalException as fatal:
            self._raise_fatal(fatal)
        _log.info("raising DuckDB's memory limit to %.1f GiB", self.limit / 2**30)

    def _roll_back(self) -> None:
        """ROLLBACK after running out, with memory to do it in.

        Undoing an UPDATE or a DELETE reads back what the step spilled. At the
        limit the step ran out at, that can run out too, and DuckDB then
        invalidates the whole database, so nothing was left to retry (F11 in
        the 0.3.0 campaign). A failed transaction takes no statement but
        ROLLBACK, so the limit, which belongs to the database and not to the
        connection, is raised from a second one. `_grow` sets the retry's.
        """
        with contextlib.suppress(duckdb.Error), contextlib.closing(self.con.cursor()) as second:
            second.execute(f"SET memory_limit = '{int(self.ceiling)}B'")
        with contextlib.suppress(duckdb.Error):
            self.con.execute("ROLLBACK")

    def _exhausted(
        self, exc: BaseException, *, invalidated: bool = False, limit: int | None = None
    ) -> duckdb.OutOfMemoryException:
        """The error for running out with nowhere left to go.

        DuckDB's own text names neither where it spills nor what to change,
        and when the database has been invalidated it says only that. What a
        user can act on is the limit, the temp directory and the room on its
        disk, and the `pragmas` that change each.
        """
        limit = self.limit if limit is None else limit
        if limit >= self.ceiling:
            at = f"at DuckDB's memory limit of {_gib(limit)} (its default)"
        else:
            at = (
                f"at a memory limit of {_gib(limit)} (gffbase raises it as ingest needs, "
                f"up to DuckDB's default of {_gib(self.ceiling)})"
            )
        if invalidated:
            at += (
                ", and DuckDB then invalidated the database -- even rolling back "
                "needs memory -- so the step could not be retried"
            )
        if self.temp_directory:
            free = _free_space(self.temp_directory)
            room = f"{_gib(free)} free" if free is not None else "unknown free space"
            cap = f" (max_temp_directory_size: {self.temp_cap})" if self.temp_cap else ""
            spill = (
                f"What does not fit in memory spills to {self.temp_directory}, on a disk "
                f"with {room}{cap}. Free space on that disk, point DuckDB at one with more "
                "room with create_db(..., pragmas={'temp_directory': '/path/with/room'}), "
                "or allow it more memory with create_db(..., pragmas={'memory_limit': '<size>'})."
            )
        else:
            spill = (
                "Spilling to disk is off (temp_directory is empty). Set one with "
                "create_db(..., pragmas={'temp_directory': '/path/with/room'}), or allow "
                "DuckDB more memory with create_db(..., pragmas={'memory_limit': '<size>'})."
            )
        return duckdb.OutOfMemoryException(f"ingest ran out of memory {at}. {spill} DuckDB: {exc}")

    def _raise_fatal(self, exc: duckdb.FatalException, *, limit: int | None = None) -> NoReturn:
        """Re-raise a FatalException -- as the out-of-memory error it is, when
        it follows one or says so. DuckDB invalidates the database when a
        failure leaves it unable to go on; in ingest, that is running out of
        memory where it cannot recover, such as during a rollback or a
        checkpoint. Its message then says only that the database is invalid."""
        if not self.active or (self._ran_out is None and not _says_out_of_memory(exc)):
            raise exc
        raise self._exhausted(exc, invalidated=True, limit=limit) from (self._ran_out or exc)

    @staticmethod
    def _out_of_memory(exc: BaseException) -> bool:
        """DuckDB reports running out as an OutOfMemoryException -- or, when
        it happens while committing, as a TransactionException saying so."""
        if isinstance(exc, duckdb.OutOfMemoryException):
            return True
        return isinstance(exc, duckdb.TransactionException) and _says_out_of_memory(exc)

    def run(self, fn, *args):
        """`fn(*args)`, retried with more memory if it runs out. Only for
        steps that leave nothing behind when they fail."""
        self._ran_out = None
        while True:
            try:
                return fn(*args)
            except (duckdb.OutOfMemoryException, duckdb.TransactionException) as exc:
                if not self._out_of_memory(exc):
                    raise
                self._grow(exc)
            except duckdb.FatalException as exc:
                self._raise_fatal(exc)

    def stage(self, fn, state: dict):
        """`fn()` -- several statements, and changes to `state` -- as one
        step retried with more memory if it runs out: in a transaction that
        is rolled back, with `state` restored, before the retry."""
        if not self.active:
            return fn()
        self._ran_out = None
        while True:
            snapshot = dict(state)
            try:
                self.con.execute("BEGIN TRANSACTION")
            except duckdb.FatalException as exc:
                # The rollback before this retry ran out even at the ceiling,
                # and DuckDB invalidated the database.
                self._raise_fatal(exc)
            try:
                result = fn()
                self.con.execute("COMMIT")
                return result
            except duckdb.FatalException as exc:
                self._raise_fatal(exc)
            except (duckdb.OutOfMemoryException, duckdb.TransactionException) as exc:
                if not self._out_of_memory(exc):
                    with contextlib.suppress(duckdb.Error):
                        self.con.execute("ROLLBACK")
                    raise
                self._roll_back()
                state.clear()
                state.update(snapshot)
                self._grow(exc)
            except BaseException:
                with contextlib.suppress(duckdb.Error):
                    self.con.execute("ROLLBACK")
                raise

    def checkpoint(self) -> None:
        """Write what has accumulated to the file now, at a step boundary,
        with all the memory DuckDB would have had -- so the steps after it
        start from a flushed database, and no checkpoint ever runs short."""
        if not self.active:
            return
        self._ran_out = None
        self._set(self.ceiling)
        try:
            self.con.execute("CHECKPOINT")
        except duckdb.Error as exc:
            # Put the step limit back if the database still takes statements;
            # if it has been invalidated, that fails too, and must not replace
            # the error that explains why.
            with contextlib.suppress(duckdb.Error):
                self._set(self.limit)
            if isinstance(exc, duckdb.FatalException):
                self._raise_fatal(exc, limit=self.ceiling)
            if self._out_of_memory(exc):
                raise self._exhausted(exc, limit=self.ceiling) from exc
            raise
        self._set(self.limit)

    def release(self) -> None:
        if self.active:
            # SET, not RESET: DuckDB 1.x's RESET memory_limit reports the
            # default but leaves the last limit in force (DuckDB 2 applies
            # it), so validation, the stats and the checkpoint at close ran
            # at the budget's limit -- GENCODE's INV-15a took 21 s, not 1.
            self._set(self.ceiling)
            self.con.execute("RESET checkpoint_threshold")


def _apply_pragmas(con: duckdb.DuckDBPyConnection, pragmas: dict | None = None):
    """Configure the ingest connection.

    `pragmas` is `create_db(pragmas=...)`. It used to reach only the handle
    returned after ingest had finished, so the documented way to bound ingest
    memory -- `pragmas={"memory_limit": "2GB"}` -- could not work: the
    ingest itself ran with DuckDB's default of 80% of RAM. Applied last, so an
    explicit `threads` wins over `GFFBASE_THREADS`. SQLite-only names are
    skipped, as `FeatureDB.set_pragmas` skips them, and so is the storage
    format, which `_dbutil.create` has already applied while creating the file.
    """
    # DuckDB's defaults are kept except for threads: `default_threads()`
    # unless `pragmas` says otherwise.
    #
    # `GFFUTILS2_THREADS` is the old name, from before the project was called
    # gffbase, and was the last `GFFUTILS2_*` variable left. It still works so
    # that an existing job script does not silently start ignoring its thread
    # limit -- which on a shared node is exactly the kind of change that makes
    # someone else's day worse -- but `GFFBASE_THREADS` wins where both are set.
    con.execute(f"PRAGMA threads = {default_threads()}")
    # Suppress the interactive progress bar — it floods stderr in batch and
    # subprocess scenarios and offers no value for benchmarking or scripting.
    try:
        con.execute("PRAGMA disable_progress_bar")
    except duckdb.Error:
        pass
    if pragmas:
        apply_settings(
            con,
            {key: value for key, value in pragmas.items() if str(key).lower() != STORAGE_SETTING},
        )


def _name_bare_gtf_parent(feat, options) -> None:
    """Read a GTF gene/transcript row whose column 9 is one bare token as its id.

    AUGUSTUS and BRAKER write `gene` and `transcript` rows as
    `chr1  AUGUSTUS  gene  1  900  0.9  +  .  g1` -- no key at all -- while
    their CDS rows carry `gene_id "g1"; transcript_id "g1.t1";`. Read
    literally, `g1` is a KEY with no value (gffutils' reading), so the rows get
    generated ids and the whole hierarchy comes apart. The token is taken as
    the row's own `gene_id` / `transcript_id`, and column 9 is rewritten to
    say so, keeping the stored bytes and the attribute rows in agreement.
    """
    pairs = feat.attributes_pairs
    if len(pairs) != 1:
        return
    token, value, _idx = pairs[0]
    if value or not token or any(c in token for c in " =\"';"):
        return
    if feat.attributes_blob.decode("utf-8", errors="replace").strip().rstrip(";") != token:
        return
    key = options.gtf_gene_key if feat.featuretype == "gene" else options.gtf_transcript_key
    feat.attributes_pairs = [(key, token, 0)]
    feat.attributes_blob = f'{key} "{token}";'.encode()


def _effective_gtf_subfeature(con, subfeature: str, options) -> str:
    """The row type transcripts are inferred from.

    `exon`, as in gffutils -- unless the file has no exon rows at all but
    does have CDS rows, as gene predictors write (AUGUSTUS without UTRs,
    GeneMark). gffutils infers nothing from such a file, so every CDS stays an
    orphan; gffbase infers the transcripts from the CDS rows instead. Only the
    default is overridden: a `gtf_subfeature` other than `"exon"` is honoured
    as given. An explicit `"exon"` cannot be told from the default, so it
    gets the CDS fallback too.
    """
    if subfeature != "exon" or options.gtf_subfeature != "exon":
        return subfeature
    count = scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = ?", [subfeature])
    if count:
        return subfeature
    if scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = 'CDS'"):
        _log.info("no exon rows: inferring GTF transcripts from CDS rows")
        return "CDS"
    return subfeature


def _gtf_missing_transcript_warnings(con, gene_key: str, transcript_key: str) -> list[dict]:
    """Report GTF rows that name a gene but no transcript.

    They are linked straight to their gene (`EDGES_GTF_GENE_WITHOUT_TRANSCRIPT`)
    rather than left out of the hierarchy, and said so: one summary warning,
    with the first few row ids, instead of silence.
    """
    rows = con.execute(
        "SELECT f.id FROM features f "
        "JOIN attributes g ON g.feature_id = f.id AND g.key = ? "
        "WHERE f.featuretype NOT IN ('gene', 'transcript') "
        "  AND NOT EXISTS (SELECT 1 FROM attributes t WHERE t.feature_id = f.id AND t.key = ?) "
        "ORDER BY f.file_order LIMIT 6",
        [gene_key, transcript_key],
    ).fetchall()
    if not rows:
        return []
    total = scalar(
        con,
        "SELECT COUNT(DISTINCT f.id) FROM features f "
        "JOIN attributes g ON g.feature_id = f.id AND g.key = ? "
        "WHERE f.featuretype NOT IN ('gene', 'transcript') "
        "  AND NOT EXISTS (SELECT 1 FROM attributes t WHERE t.feature_id = f.id AND t.key = ?)",
        [gene_key, transcript_key],
    )
    examples = ", ".join(r[0] for r in rows[:5])
    return [
        {
            "line_no": None,
            "kind": "GtfMissingTranscriptId",
            "message": (
                f"{total} GTF row(s) carry {gene_key} but no {transcript_key}; linked "
                f"directly to their gene (e.g. {examples})"
            ),
        }
    ]


def _synthesize_transcripts(
    con,
    subfeature: str,
    transcript_key: str = "transcript_id",
    gene_key: str = "gene_id",
    source: str = DERIVED_SOURCE[MODE_COMPAT],
) -> int:
    """Run the GROUP BY transcript synthesis. Returns rows inserted."""
    before = scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = 'transcript'")
    con.execute(GTF_SYNTHESIZE_TRANSCRIPTS, [source, transcript_key, subfeature])
    after = scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = 'transcript'")
    n = after - before
    # Make the synthesized transcripts visible to subsequent passes by giving
    # them a self-referential transcript_id attribute, then propagate the
    # gene_id from the children. The propagation joins attributes directly,
    # so no temporary edge inserts are needed (duplicate-edge-free).
    con.execute(GTF_SYNTHESIZE_TRANSCRIPT_ATTRS, [transcript_key])
    con.execute(GTF_PROPAGATE_GENE_ID, [transcript_key, gene_key, gene_key])
    return n


def _synthesize_genes(
    con,
    subfeature: str,
    gene_key: str = "gene_id",
    source: str = DERIVED_SOURCE[MODE_COMPAT],
) -> int:
    before = scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = 'gene'")
    con.execute(GTF_SYNTHESIZE_GENES, [source, gene_key, subfeature])
    after = scalar(con, "SELECT COUNT(*) FROM features WHERE featuretype = 'gene'")
    n = after - before
    # Mirror the synthesized gene_id into attributes so downstream queries
    # treat synthesized genes the same as authored ones.
    con.execute(
        """
        INSERT INTO attributes (feature_id, key, value, idx)
        SELECT f.id, ?, f.id, 0
        FROM features f
        WHERE f.featuretype = 'gene' AND f.is_synthetic = TRUE
        """,
        [gene_key],
    )
    return n


SEQID_Y_BAND = 1_000_000  # gap between adjacent seqids' y-bands.


def _rtree_disabled_by_env() -> bool:
    """``GFFBASE_TEST_DISABLE_RTREE=1`` forces the B-tree fallback path
    library-wide so the CI matrix can exercise it without test-code
    changes."""
    return os.environ.get("GFFBASE_TEST_DISABLE_RTREE", "").lower() in ("1", "true", "yes")


def _try_load_spatial(con: duckdb.DuckDBPyConnection) -> bool:
    """Attempt to install + load the DuckDB spatial extension. Returns
    True iff it's now usable on this connection."""
    try:
        con.execute("INSTALL spatial")
        con.execute("LOAD spatial")
        return True
    except duckdb.Error:
        return False


def _persist_seqid_map(con: duckdb.DuckDBPyConnection, seqid_to_y: dict) -> None:
    """Write the builder's seqid -> y-band map into the `seqid_map` table.

    Called BEFORE GTF synthesis, not as part of the R-tree build. It used to
    happen inside `_finalize_rtree`, which runs after synthesis -- so the
    `UPDATE ... FROM seqid_map` that patches a synthesized row's `seqid_y` and
    `bbox` joined against a table that was still empty, and every synthesized
    gene and transcript kept a NULL bbox.

    The consequence was silent and severe: those rows were invisible to every
    R-tree `region()` query while the B-tree path still returned them, so the
    two paths disagreed on any GTF database. Found by INV-8.
    """
    if not seqid_to_y:
        return
    # Stable ordering (encounter order in the file) — preserves the
    # invariant that the first seqid sees seqid_y == 0.
    con.execute("DELETE FROM seqid_map")
    _insert_rows(con, "seqid_map", ("seqid", "seqid_y"), list(seqid_to_y.items()))


def _finalize_rtree(con: duckdb.DuckDBPyConnection) -> bool:
    """Create the R-tree index over the (already-populated) `bbox` column.

    This is the entire R-tree build — no UPDATE passes. The
    `bbox` column was filled in inline by ``_ArrowBatchBuilder.flush_into``
    using the per-row seqid_y stamped by the builder.
    """
    try:
        con.execute("CREATE INDEX IF NOT EXISTS features_rtree ON features USING RTREE (bbox)")
        return True
    except (duckdb.OutOfMemoryException, duckdb.FatalException):
        # `_MemoryBudget.run` retries running out with more memory, and
        # reports an invalidated database; neither is a reason to go without.
        # Returning False on a FatalException carried on against a database
        # DuckDB had invalidated, and the next statement failed unexplained.
        raise
    except duckdb.Error:
        return False


def _write_meta(
    con: duckdb.DuckDBPyConnection,
    dialect: dict,
    fmt: str,
    *,
    rtree_built: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
    resolved_mode: ResolvedMode,
):
    import json

    # Closure max depth: used by FeatureDB's relational dispatcher to
    # pick the cache vs. dynamic CTE without a per-call query.
    closure_max_depth = int(scalar_or(con, "SELECT MAX(depth) FROM closure", 0))
    # How many features were built from more than one input line. Stored rather
    # than computed per query because it gates whether the query builders emit
    # the segment-overlap conjunct at all: at zero -- the case for every GTF
    # and every compat-mode build, and a database migrated from v1 -- they emit
    # SQL byte-identical to v1 and the segment machinery costs nothing.
    n_multipart = scalar(con, "SELECT COUNT(*) FROM features WHERE n_segments > 1")
    rows = [
        ("schema_version", SCHEMA_VERSION),
        ("dialect", json.dumps(dialect or {})),
        ("fmt", fmt),
        ("rtree_built", "true" if rtree_built else "false"),
        ("max_depth", str(int(max_depth))),
        ("closure_max_depth", str(closure_max_depth)),
        ("n_multipart", str(int(n_multipart))),
    ]
    # How this database was BUILT. Nothing recorded it before, so a file on
    # disk could not say whether it had been through the compat or the strict
    # pipeline -- which matters for reproducibility, for reading a validation
    # report, and for the derived-feature `source` string, which differs by
    # mode. `meta` is key/value, so this is additive and needs no schema
    # version bump; a database written before this lands simply has no `mode`
    # key and reads back as `compat`, which is what it was.
    rows.extend(
        [
            ("mode", resolved_mode.mode),
            ("validation", resolved_mode.validation),
            ("on_error", resolved_mode.on_error),
            SPACED_SEMICOLONS,
        ]
    )
    con.executemany("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", rows)
