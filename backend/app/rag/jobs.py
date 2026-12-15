"""
backend/app/rag/jobs.py

Asynchronous Study Material OCR/PDF Extraction & RAG Vector Ingestion Job Handler
(Phase 6 Step 6.3).
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any

import aiofiles
from sqlalchemy import func, select

from app.core.config import settings
from app.core.resilience import ProviderPermanentError
from app.jobs.db import daemon_tenant_session_scope
from app.jobs.registry import JobExecutionContext, NonRetryableJobError, job_registry
from app.observability.quota import (
    MeteredRequestContext,
    get_current_metered_context,
    metered_execution_context,
)
from app.ocr import service as ocr_service
from app.rag.client import get_study_materials_collection
from app.rag.service import ingest_study_material
from app.realtime.pubsub import publish_user_event
from app.realtime.schemas import build_rag_progress_envelope
from app.teacher.models import StudyMaterial

logger = logging.getLogger("app.rag.jobs")

_IMAGE_CONTENT_TYPES = {"image/jpeg", "image/png", "image/jpg", "image/webp"}
_PDF_CONTENT_TYPE = "application/pdf"


@asynccontextmanager
async def _scoped_session(ctx: JobExecutionContext):
    if ctx.session_factory is not None:
        async with daemon_tenant_session_scope(ctx.session_factory, ctx.institution_id) as session:
            yield session
    else:
        yield ctx.db


def _cleanup_material_vectors(material_id: str, institution_id: str) -> None:
    """Best-effort cleanup if a material was deleted while embedding was in flight."""
    try:
        collection = get_study_materials_collection()
        collection.delete(where={"$and": [{"material_id": str(material_id)}, {"institution_id": str(institution_id)}]})
    except Exception as exc:
        logger.warning("Failed to clean up orphaned vectors for material_id=%s: %s", material_id, exc)


async def _emit_rag_progress(
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID | None,
    material_id: str,
    job_id: uuid.UUID,
    status: str,
    stage: str,
    chunk_count: int | None = None,
    subject: str | None = None,
    title: str | None = None,
    error: str | None = None,
) -> None:
    """Best-effort fail-soft live `rag.progress` push strictly after PG commit."""
    if not user_id:
        return
    try:
        envelope = build_rag_progress_envelope(
            material_id=material_id,
            job_id=str(job_id),
            status=status,
            stage=stage,
            chunk_count=chunk_count,
            subject=subject,
            title=title,
            error=error,
        )
        await publish_user_event(
            user_id=str(user_id),
            institution_id=str(institution_id),
            envelope=envelope,
            origin_worker_id="arq-rag-worker",
        )
    except Exception as exc:
        logger.debug(
            "Fail-soft skipped rag.progress push material_id=%s status=%s: %s",
            material_id,
            status,
            exc,
        )


async def _extract_text_from_file(file_path: str, content_type: str | None) -> tuple[str | None, str | None]:
    if not file_path or not os.path.exists(file_path):
        raise NonRetryableJobError(f"Study material file missing on disk: {file_path}")

    async with aiofiles.open(file_path, "rb") as infile:
        contents = await infile.read()

    if content_type in _IMAGE_CONTENT_TYPES:
        result = await asyncio.to_thread(ocr_service.extract_text, contents)
        return result.get("extracted_text"), "ocr"
    if content_type == _PDF_CONTENT_TYPE or file_path.lower().endswith(".pdf"):
        result = await asyncio.to_thread(ocr_service.extract_text_from_pdf, contents)
        return result.get("extracted_text"), "pdf_text"
    return None, None


async def handle_rag_ingest_study_material(ctx: JobExecutionContext) -> dict[str, Any]:
    """
    Extracts text (if needed) and embeds study material chunks into ChromaDB
    under tenant isolation and Stage 7.3 FinOps metering.
    """
    raw_material_id = ctx.payload.get("material_id")
    content_type = ctx.payload.get("content_type")
    if not raw_material_id:
        raise NonRetryableJobError("Missing material_id in rag.ingest_study_material payload")

    try:
        material_uuid = uuid.UUID(str(raw_material_id))
    except ValueError as exc:
        raise NonRetryableJobError(f"Invalid material_id UUID: {raw_material_id}") from exc

    # Phase 1: Load material and mark PROCESSING inside short transaction
    async with _scoped_session(ctx) as session:
        material = (
            await session.execute(
                select(StudyMaterial).where(
                    StudyMaterial.id == material_uuid,
                    StudyMaterial.institution_id == ctx.institution_id,
                )
            )
        ).scalar_one_or_none()
        if material is None:
            return {"skipped": True, "reason": "material_deleted"}

        material_id_str = str(material.id)
        teacher_id = material.teacher_id
        subject = material.subject
        title = material.title
        file_path = material.file_path
        extracted_text = material.extracted_text
        extraction_method = material.extraction_method

        material.ingestion_status = "PROCESSING"
        material.ingestion_error = None
        await session.flush()

    await _emit_rag_progress(
        institution_id=ctx.institution_id,
        user_id=teacher_id,
        material_id=material_id_str,
        job_id=ctx.job_id,
        status="PROCESSING",
        stage="extracting",
        subject=subject,
        title=title,
    )

    try:
        # Phase 2: Decoupled extraction & ChromaDB embedding (0 DB connections held on ctx)
        if not extracted_text:
            extracted_text, extraction_method = await _extract_text_from_file(file_path, content_type)

        if not extracted_text or not extracted_text.strip():
            async with _scoped_session(ctx) as session:
                mat = (
                    await session.execute(
                        select(StudyMaterial).where(
                            StudyMaterial.id == material_uuid,
                            StudyMaterial.institution_id == ctx.institution_id,
                        )
                    )
                ).scalar_one_or_none()
                if mat is not None:
                    mat.ingestion_status = "SKIPPED"
                    mat.extraction_method = extraction_method
                    await session.flush()
            await _emit_rag_progress(
                institution_id=ctx.institution_id,
                user_id=teacher_id,
                material_id=material_id_str,
                job_id=ctx.job_id,
                status="SKIPPED",
                stage="no_text",
                subject=subject,
                title=title,
            )
            return {"ingested": False, "status": "SKIPPED", "reason": "no extracted text available"}

        metered_ctx = None
        if settings.ENABLE_TENANT_AI_QUOTAS or get_current_metered_context() is not None:
            metered_ctx = MeteredRequestContext(
                institution_id=ctx.institution_id,
                user_id=teacher_id,
                endpoint="teacher/study-material/upload",
                usage_category="ingestion_embeddings",
                idempotency_key=f"ingest:{material_id_str}",
            )

        def _run_ingest() -> dict[str, Any]:
            if metered_ctx is not None:
                with metered_execution_context(metered_ctx):
                    return ingest_study_material(
                        material_id=material_id_str,
                        subject=subject,
                        title=title,
                        extracted_text=extracted_text,
                        institution_id=str(ctx.institution_id),
                    )
            return ingest_study_material(
                material_id=material_id_str,
                subject=subject,
                title=title,
                extracted_text=extracted_text,
                institution_id=str(ctx.institution_id),
            )

        ingest_result = await asyncio.to_thread(_run_ingest)

        # Phase 3: Snapshot verification — confirm material was not deleted mid-flight
        async with _scoped_session(ctx) as session:
            mat = (
                await session.execute(
                    select(StudyMaterial).where(
                        StudyMaterial.id == material_uuid,
                        StudyMaterial.institution_id == ctx.institution_id,
                    )
                )
            ).scalar_one_or_none()
            if mat is None:
                await asyncio.to_thread(_cleanup_material_vectors, material_id_str, str(ctx.institution_id))
                return {"skipped": True, "reason": "material_deleted_mid_flight"}

            mat.extracted_text = extracted_text
            mat.extraction_method = extraction_method
            if ingest_result.get("ingested"):
                mat.ingestion_status = "COMPLETED"
                mat.ingested_at = func.clock_timestamp()
                mat.ingestion_error = None
            else:
                mat.ingestion_status = "SKIPPED"
            await session.flush()
            final_status = mat.ingestion_status

        await _emit_rag_progress(
            institution_id=ctx.institution_id,
            user_id=teacher_id,
            material_id=material_id_str,
            job_id=ctx.job_id,
            status=final_status,
            stage="indexed" if final_status == "COMPLETED" else "empty_chunks",
            chunk_count=ingest_result.get("chunk_count"),
            subject=subject,
            title=title,
        )
        return ingest_result

    except Exception as exc:
        is_permanent = isinstance(exc, (NonRetryableJobError, ProviderPermanentError, ValueError))
        definition = job_registry.get(ctx.job_type)
        max_attempts = definition.max_attempts if definition else 3
        is_final_attempt = is_permanent or (ctx.attempt_number >= max_attempts)

        async with _scoped_session(ctx) as session:
            mat = (
                await session.execute(
                    select(StudyMaterial).where(
                        StudyMaterial.id == material_uuid,
                        StudyMaterial.institution_id == ctx.institution_id,
                    )
                )
            ).scalar_one_or_none()
            if mat is not None:
                if is_final_attempt:
                    mat.ingestion_status = "FAILED"
                    mat.ingestion_error = f"{type(exc).__name__}: {exc}"[:500]
                else:
                    mat.ingestion_status = "QUEUED"
                    mat.ingestion_error = (
                        f"Retry scheduled (attempt {ctx.attempt_number}/{max_attempts}): "
                        f"{type(exc).__name__}: {exc}"
                    )[:500]
                await session.flush()

        await _emit_rag_progress(
            institution_id=ctx.institution_id,
            user_id=teacher_id,
            material_id=material_id_str,
            job_id=ctx.job_id,
            status="FAILED" if is_final_attempt else "QUEUED",
            stage="failed" if is_final_attempt else "retry_scheduled",
            subject=subject,
            title=title,
            error=f"{type(exc).__name__}: {exc}",
        )

        if is_permanent and not isinstance(exc, NonRetryableJobError):
            raise NonRetryableJobError(f"{type(exc).__name__}: {exc}") from exc
        raise


job_registry.register(
    "rag.ingest_study_material",
    handle_rag_ingest_study_material,
    max_attempts=3,
    timeout_seconds=300,
    backoff_base_seconds=15,
)
