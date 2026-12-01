import asyncio
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limiter import ai_query_limiter
from app.core.tenant import (
    TenantContext,
    get_tenant_context,
    get_trusted_tenant_id,
    normalize_institution_id,
    require_tenant_role,
)
from app.observability.quota import (
    MeteredRequestContext,
    get_current_metered_context,
    metered_execution_context,
)
from app.observability.service import log_llm_usage, log_socratic_redirect
from app.rag.client import get_portal_help_collection, get_study_materials_collection
from app.rag.schemas import (
    CollectionStatus,
    DebugQueryResult,
    RagQueryRequest,
    RagQueryResponse,
)
from app.rag.service import debug_query_study_materials, retrieve_and_generate
from app.users.dependencies import get_current_user, require_role
from app.users.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rag", tags=["rag"])


@router.get("/collections", response_model=list[CollectionStatus])
async def list_collection_status(
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
):
    portal_help = get_portal_help_collection()
    study_materials = get_study_materials_collection()

    return [
        CollectionStatus(name="portal_help_docs", document_count=portal_help.count()),
        CollectionStatus(name="study_materials", document_count=study_materials.count()),
    ]


@router.post("/query", response_model=RagQueryResponse)
async def query_rag(
    request: Request,
    payload: RagQueryRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    trusted_tenant_id = get_trusted_tenant_id(current_user)
    if not trusted_tenant_id:
        try:
            tenant_ctx = await get_tenant_context(request=request, current_user=current_user, db=db)
            if tenant_ctx and tenant_ctx.institution_id:
                trusted_tenant_id = str(tenant_ctx.institution_id)
        except HTTPException:
            pass

    if payload.collection == "study_materials" and not trusted_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context required for study materials access",
        )

    await ai_query_limiter.enforce(
        request,
        institution_id=trusted_tenant_id,
        actor_id=current_user.id,
    )

    inst_uuid = normalize_institution_id(trusted_tenant_id) if trusted_tenant_id is not None else None
    metered_ctx = None
    if inst_uuid is not None and (settings.ENABLE_TENANT_AI_QUOTAS or get_current_metered_context() is not None):
        metered_ctx = MeteredRequestContext(
            institution_id=inst_uuid,
            user_id=current_user.id,
            endpoint="rag/query",
            usage_category="interactive_ai",
            idempotency_key=f"rag:{inst_uuid}:{uuid.uuid4()}",
        )
    elif settings.is_production:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Tenant AI quotas are disabled or unconfigured in production.",
        )

    def _run_rag_sync():
        if metered_ctx is not None:
            with metered_execution_context(metered_ctx):
                return retrieve_and_generate(
                    query=payload.query,
                    collection_name=payload.collection,
                    n_results=payload.n_results,
                    institution_id=trusted_tenant_id,
                )
        return retrieve_and_generate(
            query=payload.query,
            collection_name=payload.collection,
            n_results=payload.n_results,
            institution_id=trusted_tenant_id,
        )

    try:
        result = await asyncio.to_thread(_run_rag_sync)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error during RAG retrieve_and_generate")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="RAG retrieval service temporarily unavailable. Please try again later.",
        ) from None

    # Telemetry logging with tenant scoping
    inst_uuid = normalize_institution_id(trusted_tenant_id) if trusted_tenant_id is not None else None

    # Guardrail: log the anti-cheating outcome to the audit trail.
    await log_socratic_redirect(
        db=db,
        user_id=current_user.id,
        endpoint="rag/query",
        query_text=payload.query,
        was_socratic_redirected=result.get("socratic_mode", False),
        socratic_trigger_pattern=result.get("cheating_pattern"),
        institution_id=inst_uuid,
    )
    await log_llm_usage(
        db=db,
        endpoint="rag/query",
        usage=result.get("llm_usage"),
        institution_id=inst_uuid,
    )

    return result


@router.get("/debug-query", response_model=list[DebugQueryResult])
async def debug_query(
    request: Request,
    q: str,
    collection: str = "study_materials",
    n_results: int = 3,
    current_user: User = Depends(require_role("admin")),
    db: AsyncSession = Depends(get_db),
):
    trusted_tenant_id = get_trusted_tenant_id(current_user)
    if not trusted_tenant_id:
        try:
            tenant_ctx = await get_tenant_context(request=request, current_user=current_user, db=db)
            if tenant_ctx and tenant_ctx.institution_id:
                trusted_tenant_id = str(tenant_ctx.institution_id)
        except HTTPException:
            pass

    if collection == "study_materials" and not trusted_tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context required for study materials access",
        )

    try:
        return debug_query_study_materials(
            query=q,
            collection_name=collection,
            n_results=n_results,
            institution_id=trusted_tenant_id,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Error during debug_query_study_materials")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="RAG retrieval service temporarily unavailable. Please try again later.",
        ) from None
