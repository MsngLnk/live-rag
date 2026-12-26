from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import struct
import threading
import time
from dataclasses import dataclass
import uuid

import sqlite_vec

from app.exceptions import ChunkNotFoundError, DocumentNotFoundError
from app.schemas import (
    GraphNodeSummary,
    NeighborDetail,
    NodeDetailResponse,
    RetrievedChunk,
    SemanticEdge,
    StructuralEdge,
)
from collections.abc import Iterator
from contextlib import contextmanager


def _unpack_float32(blob: bytes) -> list[float]:
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", blob))


def _cosine_distance(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 1.0
    cos_sim = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    return round(1.0 - cos_sim, 6)


_HEADING_PREFIX_RE = re.compile(r"^(#{1,6})\s+")
_MD_BOLD_ITALIC_RE = re.compile(r"\*\*\*(.+?)\*\*\*")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")


def _parse_heading(content: str) -> tuple[int, str]:
    """Returns (level 1..3, plain heading title). Legacy unprefixed headings default to H2."""
    stripped = content.strip()
    match = _HEADING_PREFIX_RE.match(stripped)
    if match:
        return min(3, len(match.group(1))), stripped[match.end() :].strip()
    return 2, stripped


def _strip_markdown(text: str) -> str:
    """Strips heading '#' prefixes and inline bold/italic markers for clean hashing & embedding."""
    cleaned = _HEADING_PREFIX_RE.sub("", text.strip())
    cleaned = _MD_BOLD_ITALIC_RE.sub(r"\1", cleaned)
    cleaned = _MD_BOLD_RE.sub(r"\1", cleaned)
    cleaned = _MD_ITALIC_RE.sub(r"\1", cleaned)
    return cleaned


def _preview(text: str, limit: int = 120) -> str:
    compact = " ".join(_strip_markdown(text).split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _preview(text: str, limit: int = 120) -> str:
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _slugify(text: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
        return slug[:80] or f"doc-{uuid.uuid4().hex[:6]}"
    

@dataclass
class ChunkEmbedTarget:
    chunk_id: str
    doc_id: str
    doc_title: str
    heading_path: str
    content: str
    text_version: int
    embedded_version: int
    content_hash: str | None

    @property
    def embed_payload(self) -> str:
        prefix = f"{self.doc_title} > {self.heading_path}" if self.heading_path else self.doc_title
        return f"{prefix}\n\n{_strip_markdown(self.content)}"

    @property
    def payload_hash(self) -> str:
        return hashlib.sha256(self.embed_payload.encode("utf-8")).hexdigest()


@dataclass
class CommitResult:
    committed: bool
    db_ms: float
    vector_drift: float | None
    edges_added: list[SemanticEdge]
    edges_removed: list[SemanticEdge]
    node: GraphNodeSummary | None


class SQLiteRAGStore:
    def __init__(
        self,
        db_path: str,
        embed_dim: int = 384,
        graph_knn_k: int = 3,
        graph_min_similarity: float = 0.35,
    ) -> None:
        self.db_path = db_path
        self.embed_dim = embed_dim
        self.graph_knn_k = graph_knn_k
        self.graph_min_similarity = graph_min_similarity
        self._write_lock = threading.Lock()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                yield conn
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self._write_lock, self.connect() as conn:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    block_type TEXT NOT NULL DEFAULT 'paragraph',
                    heading_path TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    content_hash TEXT,
                    text_version INTEGER NOT NULL DEFAULT 1,
                    embedded_version INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_chunks_doc_pos
                    ON chunks(doc_id, position);

                CREATE INDEX IF NOT EXISTS idx_chunks_dirty
                    ON chunks(doc_id)
                    WHERE embedded_version < text_version;

                CREATE TABLE IF NOT EXISTS chunk_edges (
                    source_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                    target_id TEXT NOT NULL REFERENCES chunks(chunk_id) ON DELETE CASCADE,
                    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
                    score REAL NOT NULL,
                    PRIMARY KEY (source_id, target_id)
                );

                CREATE INDEX IF NOT EXISTS idx_chunk_edges_doc
                    ON chunk_edges(doc_id);

                CREATE INDEX IF NOT EXISTS idx_chunk_edges_target
                    ON chunk_edges(target_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                    chunk_id UNINDEXED,
                    doc_id UNINDEXED,
                    heading_path,
                    content
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS chunk_vectors USING vec0(
                    chunk_id TEXT PRIMARY KEY,
                    embedding float[{self.embed_dim}] distance_metric=cosine
                );
                """
            )

    def backfill_edges_if_empty(self) -> int:
        """One-time startup backfill so pre-existing chunks in live_rag.db immediately have graph edges."""
        with self._write_lock, self.connect() as conn:
            existing_edges = conn.execute("SELECT COUNT(*) FROM chunk_edges").fetchone()[0]
            if existing_edges > 0:
                return 0

            rows = conn.execute(
                "SELECT chunk_id, doc_id FROM chunks WHERE embedded_version > 0"
            ).fetchall()
            if not rows:
                return 0

            inserted = 0
            for r in rows:
                vec_row = conn.execute(
                    "SELECT embedding FROM chunk_vectors WHERE chunk_id = ?",
                    (r["chunk_id"],),
                ).fetchone()
                if not vec_row:
                    continue
                neighbors = self._compute_doc_knn(conn, r["doc_id"], r["chunk_id"], vec_row["embedding"])
                for target_id, score in neighbors:
                    conn.execute(
                        "INSERT OR REPLACE INTO chunk_edges (source_id, target_id, doc_id, score) VALUES (?, ?, ?, ?)",
                        (r["chunk_id"], target_id, r["doc_id"], score),
                    )
                    inserted += 1
            return inserted

    # --- Documents ---
    def _resolve_unique_doc_id(self, conn: sqlite3.Connection, base_id: str) -> str:
        slug = _slugify(base_id)
        candidate = slug
        suffix = 2
        while conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (candidate,)).fetchone():
            candidate = f"{slug}-{suffix}"
            suffix += 1
        return candidate

    def bulk_create_document_with_chunks(
        self,
        title: str,
        blocks: list[tuple[str, str]],
        requested_doc_id: str | None = None,
    ) -> tuple[str, list[str], float]:
        """
        Atomically creates a document and all parsed cells (text_version=1, embedded_version=0)
        with initial heading_paths computed inline. Returns (doc_id, chunk_ids, db_write_ms).
        """
        t0 = time.perf_counter()
        now = time.time()

        with self._write_lock, self.connect() as conn:
            doc_id = self._resolve_unique_doc_id(conn, requested_doc_id or title)
            conn.execute(
                "INSERT INTO documents (doc_id, title, updated_at) VALUES (?, ?, ?)",
                (doc_id, title, now),
            )

            chunk_ids: list[str] = []
            rows_to_insert: list[tuple] = []
            heading_stack: list[tuple[int, str]] = []

            for position, (block_type, content) in enumerate(blocks):
                chunk_id = f"blk_{uuid.uuid4().hex[:8]}"
                if block_type == "heading":
                    level, title_text = _parse_heading(content)
                    while heading_stack and heading_stack[-1][0] >= level:
                        heading_stack.pop()
                    if title_text:
                        heading_stack.append((level, title_text))
                heading_path = " > ".join(t for _, t in heading_stack)

                chunk_ids.append(chunk_id)
                rows_to_insert.append(
                    (chunk_id, doc_id, block_type, heading_path, content, position, 1, 0, now)
                )

            conn.executemany(
                """
                INSERT INTO chunks (
                    chunk_id, doc_id, block_type, heading_path, content,
                    position, text_version, embedded_version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )

        db_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return doc_id, chunk_ids, db_ms

    def list_documents(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    d.doc_id,
                    d.title,
                    d.updated_at,
                    COUNT(c.chunk_id) AS total_chunks,
                    COALESCE(SUM(CASE WHEN c.embedded_version >= c.text_version AND c.embedded_version > 0 THEN 1 ELSE 0 END), 0) AS synced_chunks
                FROM documents d
                LEFT JOIN chunks c ON c.doc_id = d.doc_id
                GROUP BY d.doc_id
                ORDER BY d.updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def create_document(self, doc_id: str, title: str) -> dict:
        now = time.time()
        with self._write_lock, self.connect() as conn:
            conn.execute(
                """
                INSERT INTO documents (doc_id, title, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET title=excluded.title, updated_at=excluded.updated_at
                """,
                (doc_id, title, now),
            )
        return {"doc_id": doc_id, "title": title, "updated_at": now}

    def update_document_title(self, doc_id: str, title: str) -> list[str]:
        now = time.time()
        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                "UPDATE documents SET title = ?, updated_at = ? WHERE doc_id = ?",
                (title, now, doc_id),
            )
            if cur.rowcount == 0:
                raise DocumentNotFoundError(doc_id)
            conn.execute(
                "UPDATE chunks SET text_version = text_version + 1, updated_at = ? WHERE doc_id = ?",
                (now, doc_id),
            )
            rows = conn.execute("SELECT chunk_id FROM chunks WHERE doc_id = ?", (doc_id,)).fetchall()
            return [r["chunk_id"] for r in rows]

    def list_chunks(self, doc_id: str) -> list[dict]:
        with self.connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                raise DocumentNotFoundError(doc_id)
            rows = conn.execute(
                """
                SELECT chunk_id, doc_id, block_type, heading_path, content,
                       position, text_version, embedded_version
                FROM chunks
                WHERE doc_id = ?
                ORDER BY position ASC
                """,
                (doc_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_chunks(self, doc_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()
            return int(row["n"])

    # --- Structural & Graph Helpers ---

    def _compute_doc_structure(
        self, conn: sqlite3.Connection, doc_id: str
    ) -> tuple[list[GraphNodeSummary], list[StructuralEdge]]:
        rows = conn.execute(
            """
            SELECT chunk_id, doc_id, block_type, heading_path, content,
                   position, text_version, embedded_version
            FROM chunks
            WHERE doc_id = ?
            ORDER BY position ASC, chunk_id ASC
            """,
            (doc_id,),
        ).fetchall()

        nodes: list[GraphNodeSummary] = []
        structural_edges: list[StructuralEdge] = []
        heading_stack: list[tuple[int, str]] = []  # (level, chunk_id)

        for i, r in enumerate(rows):
            cid = r["chunk_id"]
            prev_id = rows[i - 1]["chunk_id"] if i > 0 else None
            next_id = rows[i + 1]["chunk_id"] if i + 1 < len(rows) else None

            if r["block_type"] == "heading":
                level, _ = _parse_heading(r["content"])
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                parent_id = heading_stack[-1][1] if heading_stack else None
                heading_stack.append((level, cid))
            else:
                parent_id = heading_stack[-1][1] if heading_stack else None

            is_synced = r["embedded_version"] >= r["text_version"] and r["embedded_version"] > 0
            nodes.append(
                GraphNodeSummary(
                    chunk_id=cid,
                    doc_id=r["doc_id"],
                    block_type=r["block_type"],
                    heading_path=r["heading_path"],
                    parent_id=parent_id,
                    prev_id=prev_id,
                    next_id=next_id,
                    content_preview=_preview(r["content"]),
                    position=r["position"],
                    text_version=r["text_version"],
                    embedded_version=r["embedded_version"],
                    state="synced" if is_synced else "dirty",
                )
            )

        return nodes, structural_edges

    def get_node_summary(self, chunk_id: str) -> GraphNodeSummary | None:
        with self.connect() as conn:
            row = conn.execute("SELECT doc_id FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
            if not row:
                return None
            nodes, _ = self._compute_doc_structure(conn, row["doc_id"])
            for n in nodes:
                if n.chunk_id == chunk_id:
                    return n
            return None

    def _compute_doc_knn(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        source_chunk_id: str,
        embedding_blob: bytes,
    ) -> list[tuple[str, float]]:
        """Returns top-k semantic neighbors within the same doc above graph_min_similarity."""
        candidate_k = max(self.graph_knn_k * 10, 64)
        rows = conn.execute(
            """
            WITH knn AS (
                SELECT chunk_id, distance
                FROM chunk_vectors
                WHERE embedding MATCH ? AND k = ?
            )
            SELECT c.chunk_id, knn.distance
            FROM knn
            JOIN chunks c ON c.chunk_id = knn.chunk_id
            WHERE c.doc_id = ? AND c.chunk_id != ?
            ORDER BY knn.distance ASC
            """,
            (embedding_blob, candidate_k, doc_id, source_chunk_id),
        ).fetchall()

        results: list[tuple[str, float]] = []
        for r in rows:
            similarity = round(max(-1.0, min(1.0, 1.0 - float(r["distance"]))), 4)
            if similarity >= self.graph_min_similarity:
                results.append((r["chunk_id"], similarity))
                if len(results) >= self.graph_knn_k:
                    break
        return results

    def _refresh_edges_for_sources(
        self,
        conn: sqlite3.Connection,
        doc_id: str,
        source_ids: set[str],
    ) -> tuple[list[SemanticEdge], list[SemanticEdge]]:
        """Recomputes outgoing k-NN edges only for source_ids and returns exact (added, removed) diffs."""
        if not source_ids:
            return [], []

        placeholders = ",".join("?" for _ in source_ids)
        source_list = list(source_ids)

        old_rows = conn.execute(
            f"SELECT source_id, target_id, score FROM chunk_edges WHERE source_id IN ({placeholders})",
            source_list,
        ).fetchall()
        old_map: dict[tuple[str, str], float] = {
            (r["source_id"], r["target_id"]): float(r["score"]) for r in old_rows
        }

        new_map: dict[tuple[str, str], float] = {}
        conn.execute(
            f"DELETE FROM chunk_edges WHERE source_id IN ({placeholders})",
            source_list,
        )

        for src_id in source_list:
            vec_row = conn.execute(
                "SELECT embedding FROM chunk_vectors WHERE chunk_id = ?",
                (src_id,),
            ).fetchone()
            if not vec_row:
                continue
            neighbors = self._compute_doc_knn(conn, doc_id, src_id, vec_row["embedding"])
            for target_id, score in neighbors:
                conn.execute(
                    "INSERT INTO chunk_edges (source_id, target_id, doc_id, score) VALUES (?, ?, ?, ?)",
                    (src_id, target_id, doc_id, score),
                )
                new_map[(src_id, target_id)] = score

        added = [
            SemanticEdge(source_id=s, target_id=t, score=score)
            for (s, t), score in new_map.items()
            if (s, t) not in old_map or abs(old_map[(s, t)] - score) >= 0.005
        ]
        removed = [
            SemanticEdge(source_id=s, target_id=t, score=score)
            for (s, t), score in old_map.items()
            if (s, t) not in new_map
        ]
        return added, removed

    # --- Explicit Delta Ops ---

    def _recompute_heading_paths(self, conn: sqlite3.Connection, doc_id: str, now: float) -> list[str]:
        rows = conn.execute(
            """
            SELECT chunk_id, block_type, heading_path, content
            FROM chunks
            WHERE doc_id = ?
            ORDER BY position ASC
            """,
            (doc_id,),
        ).fetchall()

        heading_stack: list[tuple[int, str]] = []
        changed_child_ids: list[str] = []

        for r in rows:
            if r["block_type"] == "heading":
                level, title_text = _parse_heading(r["content"])
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                if title_text:
                    heading_stack.append((level, title_text))

            new_path = " > ".join(t for _, t in heading_stack)

            if new_path != r["heading_path"]:
                conn.execute(
                    """
                    UPDATE chunks
                    SET heading_path = ?, text_version = text_version + 1, updated_at = ?
                    WHERE chunk_id = ?
                    """,
                    (new_path, now, r["chunk_id"]),
                )
                changed_child_ids.append(r["chunk_id"])

        return changed_child_ids

    def upsert_chunk(
        self,
        doc_id: str,
        chunk_id: str,
        block_type: str,
        content: str,
        position: int,
        version: int,
    ) -> tuple[bool, list[str], int]:
        now = time.time()
        with self._write_lock, self.connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                raise DocumentNotFoundError(doc_id)

            existing = conn.execute(
                "SELECT text_version FROM chunks WHERE chunk_id = ?",
                (chunk_id,),
            ).fetchone()

            if existing and existing["text_version"] > version:
                total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
                return False, [], int(total)

            if existing:
                conn.execute(
                    """
                    UPDATE chunks
                    SET block_type = ?, content = ?, position = ?, text_version = ?, updated_at = ?
                    WHERE chunk_id = ? AND text_version <= ?
                    """,
                    (block_type, content, position, version, now, chunk_id, version),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO chunks (
                        chunk_id, doc_id, block_type, heading_path, content,
                        position, text_version, embedded_version, updated_at
                    ) VALUES (?, ?, ?, '', ?, ?, ?, 0, ?)
                    """,
                    (chunk_id, doc_id, block_type, content, position, version, now),
                )

            conn.execute("UPDATE documents SET updated_at = ? WHERE doc_id = ?", (now, doc_id))

            affected = {chunk_id}
            fanout_ids = self._recompute_heading_paths(conn, doc_id, now)
            affected.update(fanout_ids)

            total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
            return True, list(affected), int(total)

    def delete_chunk(
        self, doc_id: str, chunk_id: str
    ) -> tuple[list[str], list[SemanticEdge], list[SemanticEdge], int]:
        """Atomically deletes chunk, cascades vectors/FTS/edges, and reconnects affected incoming neighbors."""
        now = time.time()
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT block_type FROM chunks WHERE chunk_id = ? AND doc_id = ?",
                (chunk_id, doc_id),
            ).fetchone()
            if not row:
                raise ChunkNotFoundError(chunk_id)

            # Capture touched edges before deletion
            touched = conn.execute(
                "SELECT source_id, target_id, score FROM chunk_edges WHERE source_id = ? OR target_id = ?",
                (chunk_id, chunk_id),
            ).fetchall()
            removed_direct = [
                SemanticEdge(source_id=r["source_id"], target_id=r["target_id"], score=float(r["score"]))
                for r in touched
            ]
            incoming_sources = {r["source_id"] for r in touched if r["source_id"] != chunk_id}

            conn.execute("DELETE FROM chunks WHERE chunk_id = ?", (chunk_id,))
            conn.execute("DELETE FROM chunk_vectors WHERE chunk_id = ?", (chunk_id,))
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (chunk_id,))
            conn.execute("UPDATE documents SET updated_at = ? WHERE doc_id = ?", (now, doc_id))

            # Recompute outgoing edges for nodes that previously pointed to the deleted chunk
            reconnected_added, reconnected_removed = self._refresh_edges_for_sources(
                conn, doc_id, incoming_sources
            )

            fanout_ids: list[str] = []
            if row["block_type"] == "heading":
                fanout_ids = self._recompute_heading_paths(conn, doc_id, now)

            total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
            all_removed = removed_direct + reconnected_removed
            return fanout_ids, reconnected_added, all_removed, int(total)

    def reorder_chunks(
        self, doc_id: str, order: list[tuple[str, int]]
    ) -> tuple[list[str], list[GraphNodeSummary], list[StructuralEdge], int]:
        now = time.time()
        with self._write_lock, self.connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                raise DocumentNotFoundError(doc_id)

            conn.executemany(
                "UPDATE chunks SET position = ?, updated_at = ? WHERE chunk_id = ? AND doc_id = ?",
                [(pos, now, cid, doc_id) for cid, pos in order],
            )
            conn.execute("UPDATE documents SET updated_at = ? WHERE doc_id = ?", (now, doc_id))
            fanout_ids = self._recompute_heading_paths(conn, doc_id, now)
            nodes, structural_edges = self._compute_doc_structure(conn, doc_id)
            total = len(nodes)
            return fanout_ids, nodes, structural_edges, total

    # --- Embedding Worker Helpers ---

    def get_embed_target(self, chunk_id: str) -> ChunkEmbedTarget | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT c.chunk_id, c.doc_id, d.title AS doc_title, c.heading_path,
                       c.content, c.text_version, c.embedded_version, c.content_hash
                FROM chunks c
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE c.chunk_id = ?
                """,
                (chunk_id,),
            ).fetchone()
            if not row:
                return None
            return ChunkEmbedTarget(**dict(row))

    def mark_hash_unchanged(self, chunk_id: str, target_version: int) -> bool:
        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE chunks
                SET embedded_version = ?
                WHERE chunk_id = ? AND text_version = ? AND embedded_version < ?
                """,
                (target_version, chunk_id, target_version, target_version),
            )
            return cur.rowcount > 0

    def commit_embedding(
        self,
        target: ChunkEmbedTarget,
        payload_hash: str,
        vector: list[float],
    ) -> CommitResult:
        """
        Atomic transaction:
        1. Guarded monotonic version update on chunks
        2. Compute vector_drift against previous embedding
        3. Upsert sqlite-vec + FTS5
        4. Incrementally refresh chunk_edges for bounded neighborhood and return edge diff
        """
        t0 = time.perf_counter()
        serialized = sqlite_vec.serialize_float32(vector)

        with self._write_lock, self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE chunks
                SET content_hash = ?, embedded_version = ?
                WHERE chunk_id = ?
                  AND text_version <= ?
                  AND embedded_version < ?
                """,
                (payload_hash, target.text_version, target.chunk_id, target.text_version, target.text_version),
            )
            if cur.rowcount == 0:
                return CommitResult(
                    committed=False,
                    db_ms=(time.perf_counter() - t0) * 1000.0,
                    vector_drift=None,
                    edges_added=[],
                    edges_removed=[],
                    node=None,
                )

            # Read old vector for drift metric before replacing
            old_vec_row = conn.execute(
                "SELECT embedding FROM chunk_vectors WHERE chunk_id = ?",
                (target.chunk_id,),
            ).fetchone()
            vector_drift = (
                _cosine_distance(_unpack_float32(old_vec_row["embedding"]), vector)
                if old_vec_row
                else None
            )

            # Collect previous incoming neighbors before edge refresh
            prev_incoming = {
                r["source_id"]
                for r in conn.execute(
                    "SELECT source_id FROM chunk_edges WHERE target_id = ?",
                    (target.chunk_id,),
                ).fetchall()
            }

            conn.execute("DELETE FROM chunk_vectors WHERE chunk_id = ?", (target.chunk_id,))
            conn.execute(
                "INSERT INTO chunk_vectors (chunk_id, embedding) VALUES (?, ?)",
                (target.chunk_id, serialized),
            )

            conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (target.chunk_id,))
            conn.execute(
                "INSERT INTO chunks_fts (chunk_id, doc_id, heading_path, content) VALUES (?, ?, ?, ?)",
                (target.chunk_id, target.doc_id, target.heading_path, target.content),
            )

            # Bounded neighborhood: edited chunk + old incoming + new top-k targets
            new_outgoing = self._compute_doc_knn(conn, target.doc_id, target.chunk_id, serialized)
            neighborhood = {target.chunk_id} | prev_incoming | {tid for tid, _ in new_outgoing}
            edges_added, edges_removed = self._refresh_edges_for_sources(
                conn, target.doc_id, neighborhood
            )

            nodes, _ = self._compute_doc_structure(conn, target.doc_id)
            node_summary = next((n for n in nodes if n.chunk_id == target.chunk_id), None)

        return CommitResult(
            committed=True,
            db_ms=(time.perf_counter() - t0) * 1000.0,
            vector_drift=vector_drift,
            edges_added=edges_added,
            edges_removed=edges_removed,
            node=node_summary,
        )

    def get_dirty_chunk_ids(self, doc_id: str | None = None) -> list[str]:
        with self.connect() as conn:
            if doc_id:
                rows = conn.execute(
                    "SELECT chunk_id FROM chunks WHERE doc_id = ? AND embedded_version < text_version",
                    (doc_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT chunk_id FROM chunks WHERE embedded_version < text_version"
                ).fetchall()
            return [r["chunk_id"] for r in rows]

    def get_dirty_chunks_raw(self, doc_id: str | None = None) -> list[RetrievedChunk]:
        with self.connect() as conn:
            if doc_id:
                rows = conn.execute(
                    """
                    SELECT chunk_id, doc_id, heading_path, content
                    FROM chunks
                    WHERE doc_id = ? AND embedded_version < text_version
                    """,
                    (doc_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT chunk_id, doc_id, heading_path, content
                    FROM chunks
                    WHERE embedded_version < text_version
                    """
                ).fetchall()
            return [
                RetrievedChunk(
                    chunk_id=r["chunk_id"],
                    doc_id=r["doc_id"],
                    heading_path=r["heading_path"],
                    content=r["content"],
                    rrf_score=1.0,
                    source="dirty_fallback",
                )
                for r in rows
            ]

    # --- Graph Snapshot & Qdrant-Style Node Inspector ---

    def get_graph_snapshot(
        self, doc_id: str | None = None
    ) -> tuple[list[GraphNodeSummary], list[SemanticEdge], list[StructuralEdge]]:
        with self.connect() as conn:
            if doc_id is not None:
                exists = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
                if not exists:
                    raise DocumentNotFoundError(doc_id)
                doc_ids = [doc_id]
            else:
                doc_ids = [r["doc_id"] for r in conn.execute("SELECT doc_id FROM documents").fetchall()]

            all_nodes: list[GraphNodeSummary] = []
            all_structural: list[StructuralEdge] = []
            for did in doc_ids:
                nodes, struct_edges = self._compute_doc_structure(conn, did)
                all_nodes.extend(nodes)
                all_structural.extend(struct_edges)

            if doc_id is not None:
                edge_rows = conn.execute(
                    "SELECT source_id, target_id, score FROM chunk_edges WHERE doc_id = ?",
                    (doc_id,),
                ).fetchall()
            else:
                edge_rows = conn.execute(
                    "SELECT source_id, target_id, score FROM chunk_edges"
                ).fetchall()

            semantic_edges = [
                SemanticEdge(
                    source_id=r["source_id"],
                    target_id=r["target_id"],
                    score=float(r["score"]),
                )
                for r in edge_rows
            ]
            return all_nodes, semantic_edges, all_structural

    def get_node_detail(self, chunk_id: str, vector_preview_len: int = 8) -> NodeDetailResponse:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT c.chunk_id, c.doc_id, d.title AS doc_title, c.block_type,
                       c.heading_path, c.content, c.position, c.content_hash,
                       c.text_version, c.embedded_version, c.updated_at
                FROM chunks c
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE c.chunk_id = ?
                """,
                (chunk_id,),
            ).fetchone()
            if not row:
                raise ChunkNotFoundError(chunk_id)

            nodes, _ = self._compute_doc_structure(conn, row["doc_id"])
            summary = next(n for n in nodes if n.chunk_id == chunk_id)

            out_rows = conn.execute(
                """
                SELECT e.target_id AS cid, e.score, c.block_type, c.heading_path, c.content
                FROM chunk_edges e
                JOIN chunks c ON c.chunk_id = e.target_id
                WHERE e.source_id = ?
                ORDER BY e.score DESC
                """,
                (chunk_id,),
            ).fetchall()

            in_rows = conn.execute(
                """
                SELECT e.source_id AS cid, e.score, c.block_type, c.heading_path, c.content
                FROM chunk_edges e
                JOIN chunks c ON c.chunk_id = e.source_id
                WHERE e.target_id = ?
                ORDER BY e.score DESC
                """,
                (chunk_id,),
            ).fetchall()

            neighbors = [
                NeighborDetail(
                    chunk_id=r["cid"],
                    direction="outgoing",
                    block_type=r["block_type"],
                    heading_path=r["heading_path"],
                    content_preview=_preview(r["content"]),
                    score=float(r["score"]),
                )
                for r in out_rows
            ] + [
                NeighborDetail(
                    chunk_id=r["cid"],
                    direction="incoming",
                    block_type=r["block_type"],
                    heading_path=r["heading_path"],
                    content_preview=_preview(r["content"]),
                    score=float(r["score"]),
                )
                for r in in_rows
            ]

            vec_preview: list[float] = []
            if vector_preview_len > 0:
                vec_row = conn.execute(
                    "SELECT embedding FROM chunk_vectors WHERE chunk_id = ?",
                    (chunk_id,),
                ).fetchone()
                if vec_row:
                    vec_preview = [round(v, 5) for v in _unpack_float32(vec_row["embedding"])[:vector_preview_len]]

            prefix = f"{row['doc_title']} > {row['heading_path']}" if row["heading_path"] else row["doc_title"]
            embed_text = f"{prefix}\n\n{row['content']}"

            return NodeDetailResponse(
                chunk_id=row["chunk_id"],
                doc_id=row["doc_id"],
                doc_title=row["doc_title"],
                block_type=row["block_type"],
                heading_path=row["heading_path"],
                parent_id=summary.parent_id,
                prev_id=summary.prev_id,
                next_id=summary.next_id,
                position=row["position"],
                content=row["content"],
                embed_text=embed_text,
                content_hash=row["content_hash"],
                text_version=row["text_version"],
                embedded_version=row["embedded_version"],
                state=summary.state,
                updated_at=row["updated_at"],
                neighbors=neighbors,
                vector_preview=vec_preview,
            )

    # --- Hybrid Search (sqlite-vec + FTS5 + RRF) ---

    def hybrid_search(
        self,
        query_text: str,
        query_vector: list[float],
        top_k: int = 5,
        doc_id: str | None = None,
        rrf_k: int = 60,
    ) -> list[RetrievedChunk]:
        candidate_k = max(top_k * 4, 20)
        qvec = sqlite_vec.serialize_float32(query_vector)

        with self.connect() as conn:
            vec_rows = conn.execute(
                """
                WITH knn AS (
                    SELECT chunk_id, distance
                    FROM chunk_vectors
                    WHERE embedding MATCH ? AND k = ?
                )
                SELECT c.chunk_id, c.doc_id, c.heading_path, c.content, knn.distance
                FROM knn
                JOIN chunks c ON c.chunk_id = knn.chunk_id
                WHERE (? IS NULL OR c.doc_id = ?)
                ORDER BY knn.distance ASC
                """,
                (qvec, candidate_k, doc_id, doc_id),
            ).fetchall()

            tokens = re.findall(r"[A-Za-z0-9_]+", query_text)
            fts_rows = []
            if tokens:
                fts_expr = " OR ".join(f'"{t}"' for t in tokens)
                fts_rows = conn.execute(
                    """
                    SELECT c.chunk_id, c.doc_id, c.heading_path, c.content, bm25(chunks_fts) AS rank
                    FROM chunks_fts
                    JOIN chunks c ON c.chunk_id = chunks_fts.chunk_id
                    WHERE chunks_fts MATCH ?
                      AND (? IS NULL OR c.doc_id = ?)
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_expr, doc_id, doc_id, candidate_k),
                ).fetchall()

        scores: dict[str, float] = {}
        sources: dict[str, set[str]] = {}
        meta: dict[str, sqlite3.Row] = {}

        for rank, row in enumerate(vec_rows, start=1):
            cid = row["chunk_id"]
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)
            sources.setdefault(cid, set()).add("vector")
            meta[cid] = row

        for rank, row in enumerate(fts_rows, start=1):
            cid = row["chunk_id"]
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)
            sources.setdefault(cid, set()).add("fts")
            meta[cid] = row

        ranked_ids = sorted(scores, key=lambda cid: scores[cid], reverse=True)[:top_k]

        results: list[RetrievedChunk] = []
        for cid in ranked_ids:
            row = meta[cid]
            src_set = sources[cid]
            source = "hybrid" if len(src_set) == 2 else next(iter(src_set))
            results.append(
                RetrievedChunk(
                    chunk_id=cid,
                    doc_id=row["doc_id"],
                    heading_path=row["heading_path"],
                    content=row["content"],
                    rrf_score=round(scores[cid], 6),
                    source=source,
                )
            )
        return results
