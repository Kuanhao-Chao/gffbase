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
"""DDL for the gffbase DuckDB schema, plus post-load index/synthesis SQL.

Centralized so the ingestion engine and tests share one source of truth.
"""

from __future__ import annotations

from gffbase._dbutil import scalar

# Schema version, recorded in `meta` and checked by `FeatureDB.__init__`.
#
# v2 adds the storage a *discontinuous* (multipart) GFF3 feature needs: several
# input lines sharing one `ID`, which is how NCBI represents a split CDS. In v1
# the second such line collided against the `features` primary key and every
# merge strategy lost information.
#
# The shape that keeps the change small: `features` stays ONE ROW PER LOGICAL
# FEATURE, with `start`/`end`/`bbox` widened to the *envelope* over its
# segments; `segments` is a SPARSE side table carrying physical lines only for
# features with `n_segments > 1`. So logical dedup stays structural (no
# DISTINCT anywhere), the R-tree stays the primary access path, storage grows
# only with duplicate lines rather than with corpus size, and a v1 -> v2
# migration touches zero feature rows.
SCHEMA_VERSION = "2"

#: The `meta` row of a database whose compat-mode ids and values were read from
#: `ID=g1 ; Name=x` without the space before the semicolon. Up to 0.3 they kept
#: it (`g1 `). Column 9 is parsed again whenever someone reads a feature's
#: attributes, and new lines join old ones in `update()`, so a database without
#: this row goes on being read, checked and extended with the space.
SPACED_SEMICOLONS = ("spaced_semicolons", "separator")


def keeps_spaces(meta: dict) -> bool:
    """Whether the database with this `meta` was built before `SPACED_SEMICOLONS`."""
    key, value = SPACED_SEMICOLONS
    return meta.get(key) != value


DDL = """
CREATE TABLE IF NOT EXISTS features (
    id              VARCHAR NOT NULL,      -- LOGICAL key; FEATURES_PRIMARY_KEY
    seqid           VARCHAR NOT NULL,      -- logical: invariant across segments
    source          VARCHAR,               -- logical
    featuretype     VARCHAR NOT NULL,      -- logical
    -- NULLABLE on purpose. A GFF row may legally carry `.` in columns 4 and 5,
    -- and gffutils preserves that as None. Declaring these NOT NULL forced the
    -- Arrow builder to coerce a missing coordinate to 0, so the feature
    -- reopened as 0..0 and serialized zeros where the source said `.`.
    --
    -- For a multipart feature these are the ENVELOPE: MIN(start), MAX(end)
    -- over its segments. For the singleton case -- every feature until a file
    -- actually carries a split one -- the envelope IS the line, which is why
    -- `features_rtree` stays valid across the v1 -> v2 migration.
    start           BIGINT,
    "end"           BIGINT,
    -- Representative values, taken from segment 0. Per-segment score and
    -- phase live in `segments`; carrying segment 0's here keeps every v1
    -- query shape working unchanged.
    score           VARCHAR,
    strand          VARCHAR,               -- logical: one feature, one orientation
    frame           VARCHAR,
    attributes_blob BLOB,
    extra_blob      BLOB,
    file_order      BIGINT,
    is_synthetic    BOOLEAN DEFAULT FALSE,
    -- v2. `id` as derived from column 9 BEFORE duplicate resolution renamed
    -- it. Together with `occ` it forms the load-time surrogate identity
    -- `(raw_id, occ)` that the multipart resolve pass groups on.
    raw_id          VARCHAR,
    -- v2. 0-based occurrence of `raw_id` at load time. Non-zero only where a
    -- duplicate id was resolved by renaming.
    occ             INTEGER NOT NULL DEFAULT 0,
    -- v2. Number of physical input lines this feature was built from. 1 for
    -- everything except a genuine discontinuous feature; the query builders
    -- test `meta.n_multipart` so they can skip the segment machinery whenever
    -- no feature in the database has more than one.
    n_segments      INTEGER NOT NULL DEFAULT 1,
    -- v2. Where `id` came from: 'attribute' when the data supplied it,
    -- 'autoincrement' when it was generated. `IdSpecResolver.resolve` already
    -- computed this; v1 discarded it.
    id_origin       VARCHAR NOT NULL DEFAULT 'attribute',
    -- y-band populated post-load: each distinct seqid gets a unique band so
    -- the R-tree split heuristics segregate chromosomes.
    seqid_y         BIGINT
);

-- v2. Physical input lines for multipart features ONLY.
--
-- Invariant: a `feature_id` appears here iff its `features.n_segments > 1`,
-- and when it appears, ALL of its segments 0 .. n-1 are present. Segment 0 is
-- stored even though `features` carries its blob, because `features.start/end`
-- is the envelope and segment 0's own coordinates need somewhere to live.
--
-- `frame` is the main reason this table exists: a split CDS carries a
-- different phase on each line, and there is nowhere in `features` to put
-- more than one of them.
CREATE TABLE IF NOT EXISTS segments (
    feature_id      VARCHAR NOT NULL,
    -- 0-based, ordered by FILE APPEARANCE rather than coordinate: GFF3 does
    -- not require segments to be sorted and `to_lines()` has to reproduce the
    -- input order. Coordinate order is recovered with `ORDER BY start`.
    seg_idx         INTEGER NOT NULL,
    start           BIGINT,
    "end"           BIGINT,
    score           VARCHAR,
    frame           VARCHAR,
    attributes_blob BLOB NOT NULL,
    extra_blob      BLOB,
    file_order      BIGINT NOT NULL,
    -- False when this segment's raw column 9 differs byte-for-byte from
    -- segment 0's. NCBI repeats identical attributes on every CDS line, so
    -- this is true almost always, and `attributes` rows are stored per-segment
    -- only where it is false.
    attrs_same_as_seg0 BOOLEAN NOT NULL DEFAULT TRUE,
    seqid_y         BIGINT
);

-- One row per distinct seqid mapping to its R-tree y-band. Populated during
-- the R-tree build step; consulted at query time to translate `region()`
-- bounds into the same band space used by the index.
CREATE TABLE IF NOT EXISTS seqid_map (
    seqid  VARCHAR PRIMARY KEY,
    seqid_y BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS attributes (
    feature_id      VARCHAR NOT NULL,   -- LOGICAL id
    key             VARCHAR NOT NULL,
    value           VARCHAR NOT NULL,
    idx             INTEGER NOT NULL DEFAULT 0,   -- multivalue index (v1 meaning)
    -- v2. Owning physical line. Rows with seg_idx > 0 exist only where that
    -- segment's blob differs from segment 0's.
    seg_idx         INTEGER NOT NULL DEFAULT 0,
    -- v2. Pair position within its line. v1 relied on physical insertion order
    -- to reproduce key order, which no SQL engine guarantees.
    ord             INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS edges (
    parent          VARCHAR NOT NULL,
    child           VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS closure (
    ancestor        VARCHAR NOT NULL,
    descendant      VARCHAR NOT NULL,
    depth           SMALLINT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key             VARCHAR PRIMARY KEY,
    value           VARCHAR
);

CREATE SEQUENCE IF NOT EXISTS directive_seq START 1;

CREATE TABLE IF NOT EXISTS directives (
    seq             BIGINT PRIMARY KEY DEFAULT nextval('directive_seq'),
    directive       VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS autoincrements (
    base            VARCHAR PRIMARY KEY,
    n               BIGINT
);

-- Must be byte-for-byte what gffutils writes: `export_sqlite` copies it
-- verbatim and the oracle's `_candidate_merges` reads it. gffutils populates
-- it ONLY from the merge -> create_unique fallback, so plain `create_unique`
-- deliberately records nothing here.
CREATE TABLE IF NOT EXISTS duplicates (
    original_id     VARCHAR NOT NULL,
    new_id          VARCHAR PRIMARY KEY
);

-- v2, gffbase-native: the id resolutions `duplicates` cannot record without
-- breaking oracle compatibility, each with its reason. `kind` is one of
-- multipart / strict_split / gtf_synthesis_split / synthesized_id_spec /
-- parent_cycle. `merge_strategy` records nothing here: as in gffutils, only
-- its merge -> create_unique fallback leaves a row, in `duplicates`.
CREATE TABLE IF NOT EXISTS id_conflicts (
    raw_id          VARCHAR NOT NULL,
    resolved_id     VARCHAR NOT NULL,
    kind            VARCHAR NOT NULL,
    file_order      BIGINT,
    detail          VARCHAR
);
"""


# ---------------------------------------------------------------------------
# `segments_all` -- the uniform physical view: exactly one row per physical
# input line, whether or not the owning feature is multipart.
#
# The `n_segments = 1` filter on the first branch is what makes the two
# branches disjoint; without it, segment 0 of a multipart feature would be
# counted twice. Every physical-level consumer reads this one name --
# `explode_segments`, `export_sqlite`, `to_lines()`, the validator -- rather
# than re-deriving the UNION.
#
# Created after the bulk load alongside the other views, so it is defined once
# the conditional `bbox` column exists.
# ---------------------------------------------------------------------------
SEGMENTS_ALL_VIEW = """
CREATE OR REPLACE VIEW segments_all AS
    SELECT id AS feature_id, 0 AS seg_idx, seqid, source, featuretype, strand,
           start, "end", score, frame, attributes_blob, extra_blob,
           file_order, is_synthetic, seqid_y
    FROM features WHERE n_segments = 1
UNION ALL
    SELECT s.feature_id, s.seg_idx, f.seqid, f.source, f.featuretype, f.strand,
           s.start, s."end", s.score, s.frame, s.attributes_blob, s.extra_blob,
           s.file_order, f.is_synthetic, s.seqid_y
    FROM segments s JOIN features f ON f.id = s.feature_id;
"""


# Without the R-tree, which `ingest.py::_build_rtree` adds when the spatial
# extension loads, `region()` filters a scan of `features`; no index below
# serves it (see POST_LOAD_INDEXES).
# `features.id` becomes the primary key once the bulk load is in, not while it
# runs. Maintaining the key's index row by row made appending Arrow batches
# the largest ingest stage and grow faster than the file (GENCODE: 283 of
# 572 s); building it once over the loaded column is a fraction of that.
# Duplicate ids are still refused -- the resolver prevents them upstream, and
# this statement fails if one got through.
FEATURES_PRIMARY_KEY = "ALTER TABLE features ADD PRIMARY KEY (id)"


# Single-column indexes only. DuckDB (1.4 and 1.5, checked with EXPLAIN
# ANALYZE) never scans a multi-column ART index -- not even for a filter on
# its leading column -- and uses a single-column one only when `col = ?` or
# `col IN (...)` is that table scan's whole filter. The compound indexes this
# list used to build (`features(seqid, start, "end")`, `attributes(key,
# value)`, `closure(ancestor, depth)`, `closure(descendant, depth)`,
# `segments(feature_id, seg_idx)`) served no query and cost ingest time,
# memory and disk. The closure and segments names are kept, now on one
# column; a database built before 0.3.0 keeps its old definitions, which
# are merely unused.
POST_LOAD_INDEXES = """
CREATE INDEX IF NOT EXISTS features_type     ON features(featuretype);
CREATE INDEX IF NOT EXISTS edges_parent      ON edges(parent);
CREATE INDEX IF NOT EXISTS edges_child       ON edges(child);
CREATE INDEX IF NOT EXISTS closure_ancestor  ON closure(ancestor);
CREATE INDEX IF NOT EXISTS closure_descend   ON closure(descendant);
CREATE INDEX IF NOT EXISTS segments_fid      ON segments(feature_id);
"""

# Built by `FeatureDB` on the first write that deletes or rewrites attribute
# rows by feature id, not at ingest: no read path uses it, and it was the
# costliest index to build (GENCODE GFF3, 108 M attribute rows: 33 s). A
# database that is never modified never pays for it. `IF NOT EXISTS` makes
# asking again a catalog check, and a database built before 0.3.0 has it.
WRITE_INDEXES = """
CREATE INDEX IF NOT EXISTS attributes_fid    ON attributes(feature_id);
"""


# ---------------------------------------------------------------------------
# Set-based normalization SQL.
# ---------------------------------------------------------------------------

# 1. Edges from GFF3 `Parent=` attributes.
EDGES_FROM_PARENT = """
INSERT INTO edges (parent, child)
SELECT DISTINCT a.value AS parent, a.feature_id AS child
FROM attributes a
WHERE a.key = 'Parent'
  AND a.value <> ''    -- `Parent=a,`: the empty part names no parent
ORDER BY parent, child;
"""
# ORDER BY: DuckDB builds an ART index several times faster over sorted keys,
# and sorted parents keep children nearly sorted too. On GENCODE both edge
# indexes took 19 s over file-ordered rows and 4.4 s over these.
# DISTINCT because a fused discontinuous feature takes the UNION of its
# segments' `Parent` values, and NCBI repeats `Parent=` on every segment line.
# It also fixes a latent v1 defect: `Parent=a,a` on a single line produced two
# identical edges and therefore duplicate closure rows.

# 2. Edges from GTF gene_id / transcript_id (after gene/transcript rows have
#    been synthesized). ``__gtf_parent_map`` is an ingest-local table that
#    resolves a raw parent attribute in the context of the child's seqid and
#    strand.  It is normally the identity map; under an explicitly requested
#    ``create_unique`` split it is what routes each child to the right inferred
#    parent without rewriting the child's raw attributes.
EDGES_FROM_GTF = """
INSERT INTO edges (parent, child)
SELECT DISTINCT COALESCE(m.resolved_id, a.value) AS parent, a.feature_id AS child
FROM attributes a
JOIN features f ON f.id = a.feature_id
LEFT JOIN __gtf_parent_map m
       ON m.parent_type = 'transcript'
      AND m.raw_id = a.value
      AND m.seqid = f.seqid
      AND m.strand IS NOT DISTINCT FROM f.strand
WHERE a.key = ?                                  -- gtf_transcript_key
  AND f.featuretype NOT IN ('gene', 'transcript')
  AND COALESCE(m.resolved_id, a.value) <> f.id
  AND EXISTS (SELECT 1 FROM features p
              WHERE p.id = COALESCE(m.resolved_id, a.value)
                AND p.featuretype = 'transcript')
UNION ALL
SELECT DISTINCT COALESCE(m.resolved_id, a.value) AS parent, a.feature_id AS child
FROM attributes a
JOIN features f ON f.id = a.feature_id
LEFT JOIN __gtf_parent_map m
       ON m.parent_type = 'gene'
      AND m.raw_id = a.value
      AND m.seqid = f.seqid
      AND m.strand IS NOT DISTINCT FROM f.strand
WHERE a.key = ?                                  -- gtf_gene_key
  AND f.featuretype = 'transcript'
  AND COALESCE(m.resolved_id, a.value) <> f.id
  AND EXISTS (SELECT 1 FROM features p
              WHERE p.id = COALESCE(m.resolved_id, a.value)
                AND p.featuretype = 'gene')
ORDER BY parent, child;   -- sorted keys: see EDGES_FROM_PARENT
"""


# 2b. A GTF row that names a gene but no transcript (some tools write exons
#     that way) hangs from its gene directly. It used to be left out of the
#     hierarchy altogether; gffutils records it as a level-2 relation, which
#     gffbase -- storing direct relations only -- expresses as a direct edge.
EDGES_GTF_GENE_WITHOUT_TRANSCRIPT = """
INSERT INTO edges (parent, child)
SELECT DISTINCT a.value, a.feature_id
FROM attributes a
JOIN features f ON f.id = a.feature_id
WHERE a.key = ?                                  -- gtf_gene_key
  AND f.featuretype NOT IN ('gene', 'transcript')
  AND a.value <> f.id
  AND NOT EXISTS (SELECT 1 FROM attributes t
                  WHERE t.feature_id = f.id AND t.key = ?)   -- gtf_transcript_key
  AND EXISTS (SELECT 1 FROM features p WHERE p.id = a.value AND p.featuretype = 'gene')
  AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.parent = a.value AND e.child = a.feature_id);
"""

# 2c. An authored transcript row with no gene key -- AUGUSTUS writes its
#     transcript rows as a bare id -- takes the gene its children name (the
#     most common one, then lexical, as 3c does for synthesized transcripts).
EDGES_GTF_TRANSCRIPT_GENE_FROM_CHILDREN = """
INSERT INTO edges (parent, child)
WITH votes AS (
    SELECT t.id AS transcript, g.value AS gene, COUNT(*) AS n
    FROM features t
    JOIN attributes own ON own.feature_id = t.id AND own.key = ?       -- gtf_transcript_key
    JOIN attributes ct ON ct.key = own.key AND ct.value = own.value
    JOIN features c ON c.id = ct.feature_id AND c.featuretype NOT IN ('gene', 'transcript')
    JOIN attributes g ON g.feature_id = c.id AND g.key = ?             -- gtf_gene_key
    WHERE t.featuretype = 'transcript'
      AND NOT EXISTS (SELECT 1 FROM attributes x WHERE x.feature_id = t.id AND x.key = ?)
    GROUP BY t.id, g.value
),
ranked AS (
    SELECT transcript, gene,
           ROW_NUMBER() OVER (PARTITION BY transcript ORDER BY n DESC, gene) AS rn
    FROM votes
)
SELECT r.gene, r.transcript FROM ranked r
WHERE r.rn = 1
  AND EXISTS (SELECT 1 FROM features p WHERE p.id = r.gene AND p.featuretype = 'gene')
  AND NOT EXISTS (SELECT 1 FROM edges e WHERE e.parent = r.gene AND e.child = r.transcript);
"""


# 5. Column 9 for inferred parents, rendered from their attribute rows in the
#    form gffutils writes (`transcript_id "T1"; gene_id "G1";`). Synthesis
#    left it NULL, so an inferred gene or transcript read back with no
#    attributes and was written out with an empty column 9 -- a GTF that lost
#    `gene_id` on every inferred gene.
GTF_RENDER_SYNTHESIZED_BLOBS = """
UPDATE features
SET attributes_blob = CAST(r.blob AS BLOB)
FROM (
    SELECT a.feature_id,
           string_agg(a.key || ' "' || replace(a.value, '"', '\\"') || '"', '; '
                      ORDER BY a.rowid) || ';' AS blob
    FROM attributes a
    JOIN features f ON f.id = a.feature_id
    WHERE f.is_synthetic AND f.attributes_blob IS NULL
    GROUP BY a.feature_id
) r
WHERE features.id = r.feature_id AND features.attributes_blob IS NULL;
"""


# 3. GTF transcript synthesis. The temporary parent map makes the grouping
#    key location-aware without changing schema v2 or the raw child rows.
#
#    The child rows are summed up by parent attribute and location before the
#    map is joined, here and in 3c, 3d and 4. Joined in one go, DuckDB picks
#    the order, and 1.x could start with children and map on sequence and
#    strand alone: every exon of a chromosome paired with every gene on it.
GTF_SYNTHESIZE_TRANSCRIPTS = """
INSERT INTO features (id, seqid, source, featuretype, start, "end",
                      score, strand, frame,
                      attributes_blob, extra_blob, file_order, is_synthetic,
                      raw_id)
WITH children AS (
    SELECT a.value AS raw_id, f.seqid, f.strand,
           MIN(f.start) AS start, MAX(f."end") AS "end"
    FROM features f
    JOIN attributes a ON a.feature_id = f.id AND a.key = ?   -- gtf_transcript_key
    WHERE f.featuretype = ?                          -- subfeature, e.g. 'exon'
    GROUP BY a.value, f.seqid, f.strand
)
SELECT
    m.resolved_id              AS id,
    m.seqid                    AS seqid,
    ?                          AS source,        -- DERIVED_SOURCE[mode]
    'transcript'               AS featuretype,
    c.start                    AS start,
    c."end"                    AS "end",
    '.'                        AS score,
    m.strand                   AS strand,
    '.'                        AS frame,
    NULL                       AS attributes_blob,
    NULL                       AS extra_blob,
    m.first_file_order         AS file_order,
    TRUE                       AS is_synthetic,
    -- A synthesized row's id came from a `transcript_id`/`gene_id`
    -- attribute, so raw_id is that same value; leaving it NULL would
    -- make the multipart resolve pass group every synthetic feature
    -- together.
    m.raw_id                   AS raw_id
FROM __gtf_parent_map m
JOIN children c
  ON c.raw_id = m.raw_id
 AND c.seqid = m.seqid
 AND c.strand IS NOT DISTINCT FROM m.strand
WHERE m.parent_type = 'transcript'
  AND m.resolved_id NOT IN (SELECT id FROM features);
"""

# 3b. Mirror the synthesized transcript_id back into the attributes table so
#     subsequent gene synthesis sees them.
GTF_SYNTHESIZE_TRANSCRIPT_ATTRS = """
INSERT INTO attributes (feature_id, key, value, idx)
SELECT f.id, ?, m.resolved_id, 0                -- gtf_transcript_key
FROM features f
JOIN __gtf_parent_map m
  ON m.parent_type = 'transcript' AND m.resolved_id = f.id
WHERE f.featuretype = 'transcript' AND f.is_synthetic = TRUE;
"""

# 3c. Carry gene_id forward onto each synthesized transcript by joining
#     attributes directly: each subfeature row carries (transcript_id, gene_id)
#     pairs in the attributes table; we group by transcript and pick the most
#     common gene_id (handles inconsistent GTFs gracefully). Crucially this
#     does NOT depend on the edges table, so we can defer edge population to
#     a single pass after all synthesis completes — eliminating duplicate rows.
GTF_PROPAGATE_GENE_ID = """
INSERT INTO attributes (feature_id, key, value, idx)
WITH children AS (
    SELECT tid.value AS raw_id, child.seqid, child.strand,
           gid.value AS gene_id, COUNT(*) AS cnt
    FROM attributes tid
    JOIN attributes gid ON gid.feature_id = tid.feature_id
    JOIN features child ON child.id = tid.feature_id
    WHERE tid.key = ?                            -- gtf_transcript_key
      AND gid.key = ?                            -- gtf_gene_key
    GROUP BY tid.value, child.seqid, child.strand, gid.value
),
pairs AS (
    SELECT m.resolved_id AS transcript_id, c.gene_id, SUM(c.cnt) AS cnt
    FROM __gtf_parent_map m
    JOIN children c
      ON c.raw_id = m.raw_id
     AND c.seqid = m.seqid
     AND c.strand IS NOT DISTINCT FROM m.strand
    WHERE m.parent_type = 'transcript'
    GROUP BY m.resolved_id, c.gene_id
),
ranked AS (
    SELECT
        transcript_id, gene_id, cnt,
        ROW_NUMBER() OVER (PARTITION BY transcript_id ORDER BY cnt DESC, gene_id) AS rn
    FROM pairs
)
SELECT t.id, ?, r.gene_id, 0                    -- gtf_gene_key
FROM features t
JOIN ranked r ON r.transcript_id = t.id AND r.rn = 1
WHERE t.featuretype = 'transcript' AND t.is_synthetic = TRUE;
"""

# 3d. Carry an arbitrary attribute onto synthesized rows, the same way 3c
#     carries `gene_id`. Needed when the caller's `id_spec` names an attribute
#     the synthesis SQL did not group on -- `gene_name` for genes, say. Without
#     it the synthesized row has no such attribute, the spec finds nothing, and
#     the id falls through to an autoincremented `gene_1`: technically the spec
#     applied, but not the name the caller asked for and the data contains.
#
#     `{group_key}` is the attribute the row was grouped on (`gene_id` /
#     `transcript_id`); `{attribute}` is the one to carry across. Ties are
#     broken the same way as 3c -- most common wins, then lexical -- so an
#     inconsistent GTF still resolves deterministically.
GTF_PROPAGATE_ATTRIBUTE = """
INSERT INTO attributes (feature_id, key, value, idx)
WITH children AS (
    SELECT g.value AS raw_id, child.seqid, child.strand, a.value AS carried,
           COUNT(*) AS cnt
    FROM attributes g
    JOIN attributes a ON a.feature_id = g.feature_id
    JOIN features child ON child.id = g.feature_id
    WHERE g.key = ? AND a.key = ?
    GROUP BY g.value, child.seqid, child.strand, a.value
),
pairs AS (
    SELECT m.resolved_id AS group_value, c.carried, SUM(c.cnt) AS cnt
    FROM __gtf_parent_map m
    JOIN children c
      ON c.raw_id = m.raw_id
     AND c.seqid = m.seqid
     AND c.strand IS NOT DISTINCT FROM m.strand
    WHERE m.parent_type = ?
    GROUP BY m.resolved_id, c.carried
),
ranked AS (
    SELECT group_value, carried,
           ROW_NUMBER() OVER (PARTITION BY group_value ORDER BY cnt DESC, carried) AS rn
    FROM pairs
)
SELECT f.id, ?, r.carried, 0
FROM features f
JOIN ranked r ON r.group_value = f.id AND r.rn = 1
WHERE f.featuretype = ? AND f.is_synthetic = TRUE
  AND NOT EXISTS (SELECT 1 FROM attributes x
                  WHERE x.feature_id = f.id AND x.key = ?);
"""


# 4. GTF gene synthesis. Same location-aware shape as transcript synthesis.
GTF_SYNTHESIZE_GENES = """
INSERT INTO features (id, seqid, source, featuretype, start, "end",
                      score, strand, frame,
                      attributes_blob, extra_blob, file_order, is_synthetic,
                      raw_id)
WITH children AS (
    SELECT a.value AS raw_id, f.seqid, f.strand,
           MIN(f.start) AS start, MAX(f."end") AS "end"
    FROM features f
    JOIN attributes a ON a.feature_id = f.id AND a.key = ?   -- gtf_gene_key
    WHERE f.featuretype IN ('transcript', ?)        -- transcript + subfeature
    GROUP BY a.value, f.seqid, f.strand
)
SELECT
    m.resolved_id              AS id,
    m.seqid                    AS seqid,
    ?                          AS source,        -- DERIVED_SOURCE[mode]
    'gene'                     AS featuretype,
    c.start                    AS start,
    c."end"                    AS "end",
    '.'                        AS score,
    m.strand                   AS strand,
    '.'                        AS frame,
    NULL                       AS attributes_blob,
    NULL                       AS extra_blob,
    m.first_file_order         AS file_order,
    TRUE                       AS is_synthetic,
    -- A synthesized row's id came from a `transcript_id`/`gene_id`
    -- attribute, so raw_id is that same value; leaving it NULL would
    -- make the multipart resolve pass group every synthetic feature
    -- together.
    m.raw_id                   AS raw_id
FROM __gtf_parent_map m
JOIN children c
  ON c.raw_id = m.raw_id
 AND c.seqid = m.seqid
 AND c.strand IS NOT DISTINCT FROM m.strand
WHERE m.parent_type = 'gene'
  AND m.resolved_id NOT IN (SELECT id FROM features);
"""


# ---------------------------------------------------------------------------
# SQLite-compat views. Make `FeatureDB.execute()` accept queries
# written against the legacy gffutils schema names. The `attributes` column
# is the raw col-9 bytes (NOT JSON) — documented break.
# ---------------------------------------------------------------------------
COMPAT_VIEWS_SQL = """
CREATE OR REPLACE VIEW features_compat AS
    -- Built on `segments_all`, not on `features`: gffutils' `features` table
    -- holds one row per physical input line, because gffutils cannot represent
    -- a discontinuous feature at all. While no feature is multipart the two
    -- definitions are identical row-for-row (a test asserts it), and once one
    -- is, the physical shape is the one a query written against gffutils
    -- expects.
    SELECT feature_id AS id, seqid, source, featuretype, start, "end",
           score, strand, frame,
           CAST(attributes_blob AS VARCHAR) AS attributes,
           CAST(extra_blob      AS VARCHAR) AS extra,
           0 AS bin
    FROM segments_all;

CREATE OR REPLACE VIEW relations_compat AS
    SELECT ancestor AS parent, descendant AS child, depth AS level
    FROM closure;
"""


# ---------------------------------------------------------------------------
# Recursive CTE closure — replaces the N+1 grandchild loop.
# Single SQL statement; vectorized executor.
# ---------------------------------------------------------------------------
def build_closure(con, max_depth: int) -> None:
    """Fill `closure` from `edges`: every (ancestor, descendant) pair within
    `max_depth` levels, at its shortest depth.

    One level at a time. This used to be one recursive CTE whose `UNION` held
    the whole walk in a single hash table, which DuckDB cannot spill: under
    `memory_limit='2GB'` GENCODE's ingest died here with an
    OutOfMemoryException. Each level is now a plain join and anti-join, which
    it can. The result is the same: a shortest path to a descendant extends a
    shortest path to its parent, so expanding only the pairs first reached at
    the previous level finds every pair at its minimum depth. A walk never
    returns to its own ancestor, and a cycle ends because a pair is never
    added twice.

    The walk is staged in a temporary table and copied `ORDER BY descendant`:
    DuckDB builds an ART index several times faster over sorted keys (GENCODE:
    both closure indexes 48 s in walk order, 13 s sorted). Descendant rather
    than ancestor because that index is the slow one unsorted; a gene's
    descendants still sit together, their ids sharing the transcript prefix.
    """
    con.execute(
        "CREATE TEMP TABLE __closure_walk "
        "(ancestor VARCHAR NOT NULL, descendant VARCHAR NOT NULL, depth SMALLINT NOT NULL)"
    )
    try:
        con.execute("INSERT INTO __closure_walk SELECT DISTINCT parent, child, 1 FROM edges")
        for depth in range(2, max_depth + 1):
            added = scalar(
                con,
                """
                INSERT INTO __closure_walk
                SELECT DISTINCT w.ancestor, e.child, ?
                FROM __closure_walk w
                JOIN edges e ON e.parent = w.descendant
                WHERE w.depth = ? AND e.child <> w.ancestor
                  AND NOT EXISTS (SELECT 1 FROM __closure_walk x
                                  WHERE x.ancestor = w.ancestor AND x.descendant = e.child)
                """,
                [depth, depth - 1],
            )
            if not added:
                break
        con.execute(
            "INSERT INTO closure (ancestor, descendant, depth) "
            "SELECT ancestor, descendant, depth FROM __closure_walk ORDER BY descendant"
        )
    finally:
        con.execute("DROP TABLE IF EXISTS __closure_walk")


# ---------------------------------------------------------------------------
# Cycle detection.
#
# Run after the closure so it can be answered by a join rather than another
# traversal: an edge closes a cycle exactly when its child already reaches its
# parent. Self-edges are checked directly, since the closure walk now refuses
# to emit them.
# ---------------------------------------------------------------------------
FIND_PARENT_CYCLES = """
SELECT DISTINCT e.parent, e.child FROM edges e
WHERE e.parent = e.child
   OR EXISTS (SELECT 1 FROM closure c
              WHERE c.ancestor = e.child AND c.descendant = e.parent)
"""
