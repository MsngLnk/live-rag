---

# Live RAG: Incremental Chunk-Level Re-Embedding and Real-Time Semantic State Propagation

<img width="2688" height="1512" alt="Live-RAG-diagram" src="https://github.com/user-attachments/assets/d157a258-4385-4ef1-88b2-13ccd768c291" />

---

**Watch the live demo video: [Demo Video](https://www.linkedin.com/posts/benji-ca%C3%B1ones_aiengineering-rag-ugcPost-7542529789711237120-YGiX/?utm_source=share&utm_medium=member_desktop&rcm=ACoAAEn7svEBJ2WWGXyCGJyga7Q1CW-gfTlSC9w)**

---

## Abstract

Conventional Retrieval-Augmented Generation (RAG) pipelines treat document indexing as an offline, document-level batch operation. This model is well suited for static, immutable records—such as executed legal contracts, regulatory filings, and published archives—where content is finalized once and preserved permanently. However, in interactive workspaces where documents evolve continuously alongside retrieval, document-level batch re-indexing imposes an `O(N)` re-embedding penalty on every minor edit. Rather than seeking to obsolete static ingestion, this research note investigates a complementary, incremental paradigm (**Live RAG**) designed specifically for living documents. By restricting re-ingestion strictly to the mutated semantic unit—reducing update work from `O(N)` to `O(Δ)`—and propagating every state transition to observers in real time over Server-Sent Events (SSE), single-chunk updates complete in milliseconds using UUID-keyed structural blocks, content-hash and monotonic version gating, and colocated embedded vector storage (`sqlite-vec`). Focusing on **live state propagation and millisecond incremental latency** rather than complex retrieval scoring, this prototype establishes a controlled baseline for studying how live pipelines behave under heavier multimodal ingestion (OCR, Vision-Language Models) and external cloud database drivers.

---

## Table of Contents

1. [The Batch Re-Indexing Bottleneck](#1-the-batch-re-indexing-bottleneck)
2. [Applicability: Where Live RAG Fits (and Where Static Ingestion Remains Essential)](#2-applicability-where-live-rag-fits-and-where-static-ingestion-remains-essential)
   * [Where Static Ingestion Remains the Right Tool](#where-static-ingestion-remains-the-right-tool)
   * [Where Live RAG Applies in Practice](#where-live-rag-applies-in-practice)
3. [How Single-Chunk Re-Ingestion Works](#3-how-single-chunk-re-ingestion-works)
4. [Live Semantic State Propagation via SSE & Vector Drift](#4-live-semantic-state-propagation-via-sse--vector-drift)
   * [Push-Based Lifecycle Streaming](#push-based-lifecycle-streaming)
   * [Incremental Semantic k-NN Graph & Vector Drift](#incremental-semantic-k-nn-graph--vector-drift)
   * [Streaming Static Files into Live Units](#streaming-static-files-into-live-units)
5. [Latency Profile, Prototype Boundaries, and Multimodal Trade-Offs](#5-latency-profile-prototype-boundaries-and-multimodal-trade-offs)
   * [Millisecond-Scale Colocated Latency](#millisecond-scale-colocated-latency)
   * [Prototype Scope & Impact of Richer Ingestion Pipelines](#prototype-scope--impact-of-richer-ingestion-pipelines)
6. [Open Questions: External Database Drivers & Cloud Deployment](#6-open-questions-external-database-drivers--cloud-deployment)
7. [Contributing & Connect](#contributing--connect)

---

## 1. The Batch Re-Indexing Bottleneck

Standard ingestion pipelines slice documents using fixed-token sliding windows (e.g., 512 tokens with 64-token overlap). While simple for static corpora, sliding windows introduce a structural cascade under live edits: inserting or deleting a few words near the start of a document shifts every downstream character offset, invalidating the boundaries and embeddings of all subsequent chunks.

```text
Sliding-Window Chunking
  Edit at byte 42 -> Chunk 1 shifts -> Overlap shifts Chunk 2 -> ... -> Chunk N re-embedded  [O(N)]

Block-Addressed Chunking
  Edit in blk_a91f -> Only blk_a91f re-embedded; all other N-1 chunks untouched              [O(1)]
```

Attempting to recover chunk-level deltas after the fact—by re-uploading binary files and fuzzy-diffing extracted text—reintroduces layout ambiguity and unnecessary compute. Achieving true single-chunk re-ingestion requires shifting the unit of identity from *byte offsets in a static file* to *stable semantic blocks*.

---

## 2. Applicability: Where Live RAG Fits (and Where Static Ingestion Remains Essential)

Live RAG is not a replacement for static file ingestion; the two paradigms serve distinct document lifecycles. Choosing between them depends on **document mutability**, **edit frequency**, and **immutability requirements**.

| Dimension | Static Batch Ingestion | Live Incremental Ingestion (Live RAG) |
| :--- | :--- | :--- |
| **Document State** | Finalized, permanent, or version-frozen | Actively edited, collaborative, high-churn |
| **Primary Guarantee** | Exact archival fidelity and auditability | Millisecond freshness and `O(Δ)` update cost |
| **Typical Inputs** | Signed PDFs, scanned filings, published books | In-app block editors, wikis, runbooks, case logs |

### Where Static Ingestion Remains the Right Tool

In domains where documents are legally or historically permanent, mutability is undesirable and batch ingestion remains optimal:

* **Legal & Contractual Records:** Executed contracts, court filings, deeds, and compliance policies must remain immutable once signed. Amendments produce new formal versions rather than in-place paragraph edits, making deterministic snapshot ingestion both safer and easier to audit.
* **Audited & Archival Material:** Published financial statements, academic papers, medical imaging reports, and historical archives rarely change after ingestion; paying a one-time `O(N)` indexing cost (including heavy OCR or layout analysis) is fully amortized over their read lifetime.

### Where Live RAG Applies in Practice

Live RAG targets **living operational documents** where small, frequent edits must become retrievable immediately without re-processing unchanged context:

* **Incident Response & On-Call Runbooks:** During a live production outage, responders continuously append root-cause hypotheses, affected services, and mitigation commands to an active incident doc. Single-chunk re-ingestion ensures a newly discovered workaround is retrievable within milliseconds by another engineer querying the incident timeline.
* **Collaborative Engineering Specs & Living Wikis:** Product requirements, architecture RFCs, and internal playbooks evolve section by section across weeks of review. Updating a single milestone date or API constraint re-embeds only that block instead of re-ingesting an entire 50-page specification.
* **Customer Support, CRM & Case Management:** Support tickets, investigation logs, and client briefs accumulate incremental notes from multiple agents over time. Block-addressed updates keep retrieval synchronized with the latest customer interaction without reprocessing months of prior case history.
* **Active Research & Drafting Notebooks:** Analysts, writers, and researchers iteratively refine notes, tables, and hypotheses in place; live SSE propagation and incremental semantic graph updates let the knowledge base reorganize in real time as ideas change.

---

## 3. How Single-Chunk Re-Ingestion Works

The primary property of this system is that editing a document never re-ingests the whole document; it re-embeds only the exact chunk (or bounded structural subset) affected by the change. This is enforced through six coupled mechanisms:

1. **UUID-Keyed Structural Blocks (Zero Cross-Chunk Overlap):** Every document is represented as an ordered sequence of logical units (`heading`, `paragraph`, `table`), each bound to a persistent identifier (`chunk_id`). Removing sliding-window overlap ensures that editing text inside block `c_i` cannot alter the token boundaries of `c_{i-1}` or `c_{i+1}`.
2. **Explicit Delta Operations:** Mutations arrive as typed structural operations rather than full-document payloads:
   * `UPSERT(chunk_id, content, position, version)` — modifies only the targeted block.
   * `DELETE(chunk_id)` — removes the block and its vector atomically.
   * `REORDER(order)` — updates positional metadata in SQL without invoking the embedding model, unless a block moves beneath a different section heading.
3. **Embed-Time Context Injection with Targeted Fan-Out:** Because cross-chunk overlap is removed, isolated body paragraphs risk losing topical context (e.g., *"Latency dropped by 40%"*). To preserve semantic context without reintroducing overlap cascades, the pipeline prepends the block's lightweight structural path (`Document Title > Section Heading`) at embed time without duplicating it into raw block text. Editing a body paragraph re-embeds **1 chunk**; renaming a heading triggers a targeted fan-out strictly to its direct child blocks whose `heading_path` changed.
4. **Coalescing Debounce Queue:** Rapid bursts of edits to the same `chunk_id` overwrite older pending entries in an in-process map keyed by `chunk_id`. Only the latest settled state reaches the embedding model, collapsing `k` intermediate keystrokes into a single inference call.
5. **Content-Hash & Monotonic Version Gating:** Before inference runs, the worker computes `h = SHA-256(embed_payload)`. If `h == stored_hash`, inference is skipped entirely (eliminating no-op whitespace or reverted edits). To prevent out-of-order asynchronous completions from overwriting newer text with stale vectors, every write carries a monotonically increasing integer `text_version` and commits only under the guard:

   ```text
   text_version_db <= incoming_version  AND  embedded_version_db < incoming_version
   ```

6. **Colocated Single-Transaction Commits (`sqlite-vec`):** Canonical block metadata (`content_hash`, `text_version`, `embedded_version`), full-text indices, and vector embeddings live inside a single embedded SQLite database via `sqlite-vec`. Updating or deleting a chunk commits across all structures in one atomic transaction with zero network round-trips and zero cross-database drift.

```text
  Block Edit (UPSERT v_t)
         │
         ▼
  [Atomic Raw Text Commit]  ──(instant write; text_version = v_t)
         │
         ▼
  [Coalescing Debounce Map] ──(keyed by chunk_id; newer edit cancels older timer)
         │
         ▼
  SHA-256(prefix + content) == stored_hash?
     ├── Yes ──► Mark synced, skip inference ──► Emit: chunk_skipped
     └── No  ──► Emit: chunk_embedding
                       │
                       ▼
                 In-Process Embedding (single chunk)
                       │
                       ▼
                 Atomic Commit in sqlite-vec (guarded by monotonic version)
                       │
                       ├── Stale version ──► Discard vector ──► Emit: chunk_skipped
                       └── Valid version ──► Commit vector + O(k) k-NN edge diff
                                                 └──► Emit: chunk_synced
```

**Consistency Under Immediate Queries:** If a retrieval query arrives during the short debounce window before background embedding completes, the system checks for dirty blocks (`embedded_version < text_version`) and flushes up to a bounded threshold (e.g., `≤ 5` dirty chunks within a tight timeout) synchronously before running retrieval. This guarantees read-your-writes freshness for live edits without blocking during large bulk imports. Retrieval itself uses a lightweight hybrid baseline (Reciprocal Rank Fusion over vector similarity and BM25) purely to validate end-to-end freshness; retrieval quality optimization is intentionally outside the primary scope of this study.

---

## 4. Live Semantic State Propagation via SSE & Vector Drift

The defining characteristic of this system is **live observability**: indexing is no longer a silent background black box, but a real-time event stream driven by **Server-Sent Events (SSE)**.

### Push-Based Lifecycle Streaming

Every state transition inside the ingestion worker is published asynchronously with a monotonically increasing sequence number (`event_seq`) to bounded, non-blocking per-subscriber queues:

* `chunk_dirty` — raw text committed; debounce active.
* `chunk_embedding` — single-chunk inference started.
* `chunk_synced` — vector committed, including latency telemetry, vector drift, and exact graph edge diffs.
* `chunk_skipped` — inference bypassed via content-hash match or stale version guard.
* `chunk_deleted` / `chunks_reordered` — structural topology mutations.
* `ingest_started` / `ingest_completed` — progress boundaries for streaming file imports.
* `rag_query` — live broadcast of retrieved chunk IDs and read-your-writes flush statistics.

Clients hydrate once from a consistent snapshot tagged with `event_seq` and apply incremental SSE deltas thereafter. Bounded queues ensure that a slow or disconnected subscriber drops its own stale frames rather than applying backpressure to the embedding pipeline.

### Incremental Semantic k-NN Graph & Vector Drift

To make single-chunk embedding shifts directly observable, the system materializes directed top-`k` cosine-similarity edges per document (`chunk_edges`) above a similarity floor. Rather than recomputing all `N × k` edges on every edit, committing chunk `c_i` refreshes outgoing edges only across its **bounded neighborhood**:

```text
RefreshSet(c_i) = { c_i } ∪ PreviousIncoming(c_i) ∪ NewTopK(c_i)
```

This keeps graph maintenance `O(k)` per edit and emits exact `(edges_added, edges_removed)` diffs over SSE. Simultaneously, before replacing the stored vector `v_{t-1}` with `v_t`, the system computes **cosine vector drift**:

```text
vector_drift(v_old, v_new) = 1 - (v_old · v_new) / (||v_old|| × ||v_new||)
```

Minor typographical edits yield `vector_drift ≈ 0` with unchanged edges, whereas rewriting a paragraph's topic produces a large drift value and visibly detaches and rewires only that node's semantic neighbors.

### Streaming Static Files into Live Units

Static documents (`.pdf`, `.docx`, `.md`, `.txt`) enter the exact same representation through a one-way structural import: text is normalized (rejoining broken line wraps, stripping repeated headers/footers, splitting oversized paragraphs along sentence boundaries, and serializing tables), committed as native editable cells in a single transaction, and embedded one chunk at a time in a zero-debounce background stream. Because each imported chunk passes through the same worker and SSE bus, static documents materialize live chunk-by-chunk and immediately become editable at single-chunk granularity.

---

## 5. Latency Profile, Prototype Boundaries, and Multimodal Trade-Offs

### Millisecond-Scale Colocated Latency

Because single-chunk inference runs in-process on a compact quantized embedding model and commits directly into colocated `sqlite-vec` tables without network serialization, end-to-end single-chunk updates—including vector write, full-text update, drift computation, and `O(k)` edge diffing—operate on the order of **tens of milliseconds**.

*(Optional empirical log — populate with local measurements from emitted delta telemetry:)*

| Operation | Scope | Typical Latency (`ms`) |
| :--- | :--- | :--- |
| Raw text commit (`UPSERT`) | 1 block | _TBD (local ms)_ |
| Single-chunk re-embed + `sqlite-vec` commit | `1 / N` blocks | _TBD (local ms)_ |
| Hash-gated no-op edit | 0 embeddings | _TBD (local ms)_ |
| Read-your-writes dirty flush + query | 1 dirty block | _TBD (local ms)_ |

### Prototype Scope & Impact of Richer Ingestion Pipelines

This system is a **prototype** restricted to text-native document formats (`.pdf` with selectable text, `.docx`, `.md`, and `.txt`) and a lightweight retrieval layer. Its millisecond update latency reflects this lean text-only path. Introducing richer multimodal understanding into the pipeline will materially alter latency and resource behavior:

* **OCR Models for Scanned Pages, Images, and Complex Tables:** Replacing native text extraction with neural OCR or layout-detection models introduces substantial per-page inference latency (hundreds of milliseconds to seconds per page on CPU, or GPU scheduling overhead), shifting initial document ingestion from near-instantaneous cell commits to a staged, multi-pass pipeline.
* **Vision-Language Models (VLMs) for Image Transcription:** Summarizing embedded figures, charts, and diagrams via VLMs introduces orders-of-magnitude higher latency and cost per visual block. In a Live RAG architecture, this strengthens the case for **block-type-aware incremental pipelines**: text cells retain millisecond re-embedding loops, while image/table cells are decoupled into asynchronous, heavily hash-gated enrichment jobs so visual re-processing never triggers on surrounding prose edits.
* **Retrieval Quality Ceiling:** Compact local embeddings and un-reranked hybrid fusion prioritize latency over maximum recall; adding cross-encoder rerankers or larger embedding models directly trades retrieval precision against query and flush budgets.

---

## 6. Open Questions: External Database Drivers & Cloud Deployment

Colocating relational state, vector storage (`sqlite-vec`), embedding inference, and SSE state inside a single process eliminates nearly all systems overhead. A central open research question is how this architecture's latency and consistency invariants behave when migrated to **external database drivers and cloud infrastructure**:

1. **Network RTT vs. Single-Chunk Granularity:** With `sqlite-vec`, committing a single chunk costs sub-millisecond disk I/O. Against a cloud-hosted relational database or remote vector store, every `UPSERT`, vector write, and `O(k)` k-NN edge lookup incurs TCP/TLS round-trip time (typically 10–50ms+ per hop across regions or VPC boundaries). At what RTT threshold does strict 1-chunk-at-a-time streaming lose its advantage over adaptive micro-batching?
2. **Loss of Single-Transaction Atomicity (Dual-Write Drift):** Splitting canonical document state (e.g., managed PostgreSQL) from a dedicated external vector database (e.g., Qdrant, Milvus, Pinecone) breaks atomic commits. Partial failures between the two stores introduce orphaned vectors, stale deletes, and eventual-consistency windows where a read-your-writes query flushes a vector that is not yet visible in the remote ANN index (e.g., pending HNSW segment flush). Maintaining consistency then requires outbox patterns or transactional CDC, adding both latency and operational complexity.
3. **External Embedding APIs & Tail Latency:** Replacing local in-process inference with remote embedding endpoints introduces network jitter, cold starts, and 429 rate-limit backpressure. Under high-tail-latency APIs, synchronous query-time flushing (even capped at `≤ 5` dirty chunks) may frequently exceed tight interactive budgets, forcing heavier reliance on raw-text fallback strategies.
4. **Distributed Coalescing & Multi-Node SSE Fan-Out:** In a multi-replica cloud deployment, an in-process debounce map and local SSE subscriber registry no longer share state across instances. Preserving coalesced single-chunk updates and ordered `event_seq` delivery requires external coordination (such as distributed key-level debouncing and a pub/sub broker like Redis Streams or NATS)—introducing additional hops along the exact live path that currently operates in milliseconds.

Evaluating these four trade-offs—comparing embedded `sqlite-vec` against remote `pgvector` and split Postgres + external vector-DB topologies under identical edit traces—remains the primary direction for future work.

---

## Contributing & Connect

This project is **open source** and **open for contributions**—feel free to open an issue or submit a pull request.

- **Email:** [benjicanones6@gmail.com](mailto:benjicanones6@gmail.com)
- **LinkedIn:** [linkedin.com/in/benji-cañones](https://www.linkedin.com/in/benji-cañones)
