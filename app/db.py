from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
from dataclasses import dataclass

import sqlite_vec

from app.exceptions import ChunkNotFoundError, DocumentNotFoundError
from app.schemas import RetrievedChunk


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
        return f"{prefix}\n\n{self.content}"

    @property
    def payload_hash(self) -> str:
        return hashlib.sha256(self.embed_payload.encode("utf-8")).hexdigest()


class SQLiteRAGStore:
    def __init__(self, db_path: str, embed_dim: int = 384) -> None:
        self.db_path = db_path
        self.embed_dim = embed_dim
        self._write_lock = threading.Lock()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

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

    # --- Documents ---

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
        """Updates doc title and bumps text_version of all chunks so their prefix re-embeds."""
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

    # --- Explicit Delta Ops ---

    def _recompute_heading_paths(self, conn: sqlite3.Connection, doc_id: str, now: float) -> list[str]:
        """Recomputes heading_path for blocks in doc order; bumps text_version ONLY for changed children."""
        rows = conn.execute(
            """
            SELECT chunk_id, block_type, heading_path, content
            FROM chunks
            WHERE doc_id = ?
            ORDER BY position ASC
            """,
            (doc_id,),
        ).fetchall()

        current_heading = ""
        changed_child_ids: list[str] = []

        for r in rows:
            if r["block_type"] == "heading":
                current_heading = r["content"].strip()
                new_path = current_heading
            else:
                new_path = current_heading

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
        """
        Commits raw block text immediately (fast path for typing).
        Returns (accepted, affected_chunk_ids_to_embed, total_doc_chunks).
        """
        now = time.time()
        with self._write_lock, self.connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                raise DocumentNotFoundError(doc_id)

            existing = conn.execute(
                "SELECT text_version, block_type, content FROM chunks WHERE chunk_id = ?",
                (chunk_id,),
            ).fetchone()

            # Monotonic version guard on incoming editor ops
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

            affected = {chunk_id}
            # Heading edits or new blocks can shift child heading paths -> targeted fan-out only
            fanout_ids = self._recompute_heading_paths(conn, doc_id, now)
            affected.update(fanout_ids)

            total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
            return True, list(affected), int(total)

    def delete_chunk(self, doc_id: str, chunk_id: str) -> tuple[list[str], int]:
        """Atomically removes chunk from relational table, sqlite-vec, and FTS5."""
        now = time.time()
        with self._write_lock, self.connect() as conn:
            row = conn.execute(
                "SELECT block_type FROM chunks WHERE chunk_id = ? AND doc_id = ?",
                (chunk_id, doc_id),
            ).fetchone()
            if not row:
                raise ChunkNotFoundError(chunk_id)

            conn.execute("DELETE FROM chunks WHERE chunk_id = ?", (chunk_id,))
            conn.execute("DELETE FROM chunk_vectors WHERE chunk_id = ?", (chunk_id,))
            conn.execute("DELETE FROM chunks_fts WHERE chunk_id = ?", (chunk_id,))

            fanout_ids: list[str] = []
            if row["block_type"] == "heading":
                fanout_ids = self._recompute_heading_paths(conn, doc_id, now)

            total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
            return fanout_ids, int(total)

    def reorder_chunks(self, doc_id: str, order: list[tuple[str, int]]) -> tuple[list[str], int]:
        """
        Cheap SQL position update. Re-embeds ONLY if a block moved under a different heading.
        """
        now = time.time()
        with self._write_lock, self.connect() as conn:
            doc = conn.execute("SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not doc:
                raise DocumentNotFoundError(doc_id)

            conn.executemany(
                "UPDATE chunks SET position = ?, updated_at = ? WHERE chunk_id = ? AND doc_id = ?",
                [(pos, now, cid, doc_id) for cid, pos in order],
            )
            fanout_ids = self._recompute_heading_paths(conn, doc_id, now)
            total = conn.execute("SELECT COUNT(*) FROM chunks WHERE doc_id = ?", (doc_id,)).fetchone()[0]
            return fanout_ids, int(total)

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
        """Marks chunk synced without re-embedding when payload hash matches."""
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
    ) -> tuple[bool, float]:
        """
        Atomic transaction guarded by monotonic version check:
        rejects stale embeddings if a newer text_version arrived mid-embed.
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
                return False, (time.perf_counter() - t0) * 1000.0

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

        return True, (time.perf_counter() - t0) * 1000.0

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
            # 1. Vector KNN (Note: sqlite-vec uses k = ? without LIMIT)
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

            # 2. FTS5 BM25 (sanitized tokens so special chars never break MATCH)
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

        # 3. Reciprocal Rank Fusion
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
    