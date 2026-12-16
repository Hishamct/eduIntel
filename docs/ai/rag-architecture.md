# EduIntel AI — RAG Architecture & Vector Retrieval

This document provides the technical architecture for EduIntel's **Retrieval-Augmented Generation (RAG)** pipeline, vector collection management in ChromaDB, and Socratic query synthesis on branch `develop/production-readiness`.

---

## 1. End-to-End RAG Architecture

EduIntel implements two synchronized RAG flows: an **Ingestion Pipeline** (converting uploaded documents into vector embeddings) and a **Retrieval & Synthesis Pipeline** (retrieving relevant context to guide student learning).

```mermaid
flowchart TD
    subgraph IngestionPipeline ["1. Ingestion & Indexing Pipeline"]
        Upload["Teacher Uploads PDF / Notes<br><i>/api/teacher/materials</i>"]
        Extract["Text Extraction<br><i>PyPDF / PyTesseract OCR</i>"]
        Chunk["Recursive Chunking<br><i>Chunk size: 1000 chars, Overlap: 200</i>"]
        Embed["Gemini Embedding Model<br><i>gemini-embedding-001 (768-dim)</i>"]
        ChromaStore[("ChromaDB Persistent Collections<br><i>study_materials / portal_help_docs</i>")]

        Upload --> Extract --> Chunk --> Embed --> ChromaStore
    end

    subgraph RetrievalPipeline ["2. Socratic Retrieval & Synthesis Pipeline"]
        StudentQuery["Student Submits Doubt<br><i>/api/student/doubts/{id}/messages</i>"]
        RedactPII["PII Redaction Guardrail"]
        QueryEmbed["Compute Query Vector<br><i>gemini-embedding-001</i>"]
        SimilaritySearch["HNSW Cosine Similarity Search<br><i>ChromaDB (top_k = 4)</i>"]
        PromptAssembler["Context & Socratic Prompt Assembly"]
        LLMInference["Gemini 3.6 Flash / Groq Fallback"]
        SocraticOutput["Socratic Hint & Explanation"]

        StudentQuery --> RedactPII --> QueryEmbed --> SimilaritySearch
        ChromaStore -.->|Retrieve Chunks| SimilaritySearch
        SimilaritySearch --> PromptAssembler
        PromptAssembler --> LLMInference --> SocraticOutput
    end
```

---

## 2. Vector Collections in ChromaDB

Vector persistence is managed by ChromaDB ([`backend/app/rag/service.py`](file:///home/dell/projects/eduIntel/backend/app/rag/service.py)) stored on disk at `backend/chroma_data/`.

### 2.1. Collection Definitions

| Collection Name | Content Type | Target Persona | Metadata Schema |
|---|---|---|---|
| **`portal_help_docs`** | Platform user manuals, feature guides, role permissions, FAQ items | All users (via Portal Assistant) | `{doc_type: "manual", section: string, role: string}` |
| **`study_materials`** | Academic notes, textbook excerpts, lecture slides, formula summaries | Students & Teachers | `{material_id: uuid, subject: string, teacher_id: uuid, chunk_index: int}` |

### 2.2. Embedding Specification
- **Model**: Google Gemini `models/embedding-001`.
- **Dimensionality**: 768-dimensional floating-point vectors.
- **Distance Metric**: Cosine similarity (`hnsw:space: cosine`).
- **Resiliency & Retries**: Wrapped with timeout enforcement, jittered retries, and the `gemini_embeddings` 3-state circuit breaker (`backend/app/core/resilience.py`, surfaced on `/health/redis`).

---

## 3. Asynchronous Document Ingestion Pipeline (Phase 6 Step 6.3 & 6.5)

Study material PDF parsing, OCR extraction, semantic chunking, and vector indexing run asynchronously via the `rag.ingest_study_material` background job ([`backend/app/rag/jobs.py`](file:///home/dell/projects/eduIntel/backend/app/rag/jobs.py)):
1. **Atomic Upload & Outbox Enqueue (`eduintel_app`)**:
   - The teacher uploads a PDF or note; the file is saved under `backend/uploads/` and a `study_materials` row (`ingestion_status = 'PENDING'`, linked via `ingestion_job_id`) plus a `JobOutbox` row are committed in the same transaction so HTTP uploads return immediately without blocking on OCR or embeddings.
2. **Worker Text Extraction & Chunking (`eduintel_worker`)**:
   - Picks up the zero-trust ARQ pointer cleanly via `fn_resolve_and_claim_job`, transitions `ingestion_status` to `PROCESSING`, runs PyPDF/OCR extraction, and splits text using `RecursiveCharacterTextSplitter` (1,200 chars, 150 overlap, preserving `$$...$$` LaTeX and table headers).
3. **Embedding Generation & Resilience**:
   - Requests batch vectors via `embed_contents_with_resilience` and upserts into `study_materials` in ChromaDB.
   - Transient failures preserve `QUEUED`/`RETRYING` backoff progression across intermediate attempts; terminal failures (`NonRetryableJobError` or exhausted `max_attempts`) record `FAILED` with sanitized `ingestion_error`.
   - If the material is deleted mid-flight (`DELETION_PENDING` or removed), the worker aborts and purges orphan vector chunks safely.
   - **Real-Time Ingestion Status Push (Phase 9 Step 9.5):** Strictly *after* each `_scoped_session` transaction commits (`PROCESSING`, `SKIPPED`, `COMPLETED`, `QUEUED` retry, `FAILED`), [`rag/jobs.py`](file:///home/dell/projects/eduIntel/backend/app/rag/jobs.py) pushes a fail-soft `rag.progress` frame to the uploading teacher via `publish_user_event()`, driving live badge updates in [`StudyMaterials.jsx`](file:///home/dell/projects/eduIntel/frontend/src/pages/teacher/StudyMaterials.jsx) with automatic 3-second polling fallback when WebSocket is disconnected.

---

## 4. Request-Level Authorized Context Snapshot Policy (Document Deletion)

To safely handle document deletion without mid-stream conversational corruption or stale retrieval:
1. **Immediate New Retrieval Exclusion:** The instant a document is marked `DELETION_PENDING`, ChromaDB queries exclude its chunk IDs fail-closed.
2. **Pre-Dispatch Freshness Gate:** Queries that retrieved chunks but have not yet dispatched to the LLM verify document status; chunks belonging to pending deletions are stripped or gracefully refused.
3. **Authorized In-Flight Snapshot:** Requests that were already dispatched to the LLM are allowed to complete using their authorized context snapshot, avoiding abrupt UI crashes for already-rendered tokens.

---

## 5. Retrieval & Socratic Query Synthesis

When a student queries the doubt forum (`/api/student/doubts/{id}/messages`):
1. **Sanitization**: The student's message undergoes PII redaction and prompt injection scanning.
2. **Semantic Search**:
   - The sanitized query is embedded via `gemini-embedding-001`.
   - ChromaDB queries the `study_materials` collection with metadata filtering:
     ```python
     results = collection.query(
         query_embeddings=[query_vector],
         n_results=4,
         where={"subject": thread.subject}
     )
     ```
3. **Context Construction & Socratic Steering**:
   - Retrieved chunks are concatenated into a prompt context block.
   - The LLM is instructed:
     > *"You are the EduIntel AI Socratic Tutor. Use the provided study context to help the student understand the concepts. Never give raw answers to homework questions. Ask leading questions and guide their reasoning step by step."*
4. **Synthesis & Fallback**:
   - Primary inference runs on Google Gemini (`gemini-3.6-flash`).
   - If a 429 rate limit is encountered, the client automatically fails over to Groq (`openai/gpt-oss-120b`).

---

## 6. RAG Evaluation: Ragas & Offline CI Hermetic Benchmark

EduIntel operates two tiers of evaluation:

### 6.1 Offline Hermetic CI Benchmark (Phase 5 Step 3.5 & Step 3.6 Stage 5R)
Executed automatically under CI network guards (`eval_rag_retrieval_offline.py`):
- Runs with **0 external cloud dependencies**.
- Asserts retrieval quality thresholds:
  - **Hit Rate@3**: $\ge 0.80$
  - **Mean Reciprocal Rank (MRR)**: $\ge 0.80$
  - **Maximum Vector Distance**: $\le 0.45$

### 6.2 Periodic Ragas Evaluation
To continuously monitor generation quality in production:

| Ragas Metric | Measurement Objective | Target Threshold |
|---|---|:---:|
| **Faithfulness** | Measures factual consistency of the answer against retrieved context (zero hallucinations). | $\ge 0.85$ |
| **Context Precision** | Measures whether retrieved context chunks are strictly relevant to the question. | $\ge 0.80$ |
| **Context Recall** | Measures whether all ground-truth facts required to answer the question were retrieved. | $\ge 0.80$ |
| **Answer Relevance** | Measures whether the answer directly addresses the student's doubt. | $\ge 0.85$ |

---

## 7. Quota Scoping & Bounded Generation

All RAG retrieval queries dispatched to `/rag/query` or via agent workflows invoke `QuotaIntegrationService` under category `RAG_QUERY`. Tokens are pre-reserved against `tenant_ai_quotas` and settled upon completion with replacements of estimated reservations by actual provider telemetry.

---

## 8. Phase 7 Langfuse RAG & AI Retrieval Telemetry (Step 7.4)

`backend/app/rag/service.py::retrieve_and_generate()` emits privacy-safe retrieval spans (`app/observability/langfuse.py`) capturing `collection_name`, `retrieved_count`, cosine distance bounds (`min_distance`, `mean_distance`), `socratic_mode`, `guardrail_blocked`, and `indirect_injection_omitted`, linked cleanly via OTel `trace_id` and `X-Correlation-ID`. Raw query text is omitted by default (`LANGFUSE_LOG_CONTENT=False`) and double-redacted whenever explicitly enabled. `publish_benchmark_scores_to_langfuse()` exports offline benchmark metrics (`rag.hit_rate_at_3`, `rag.mean_reciprocal_rank`, `rag.clean_isolation_pass_rate`) when active.

