import logging
import uuid
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.schemas import (
    SalaryRecordCreate,
    SalaryRecordRead,
    StaffProvisionRequest,
    StudentEnrollCreate,
    StudentRead,
    StudentUpdate,
    TeacherSummary,
    TimetableEntryCreate,
    TimetableEntryRead,
)
from app.admin.service import (
    TenantAggregationBlockedError,
    create_salary_record,
    create_staff_user,
    create_timetable_entry,
    enroll_student,
    get_admin_dashboard_summary,
    get_attendance_stats,
    get_revenue_summary,
    get_salary_summary,
    get_student_teacher_counts,
    get_teacher_grading_performance,
    get_timetable_coverage,
    list_salary_records,
    list_students,
    list_teachers,
    list_timetable,
    update_student_profile,
)
from app.auth.schemas import UserResponse
from app.core.tenant import TenantContext, get_tenant_db, require_tenant_role
from app.notifications.service import (
    create_user_notifications,
    dispatch_notifications_fail_soft,
    resolve_section_student_ids,
)
from app.users.dependencies import require_role
from app.users.models import User

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/dashboard")
async def admin_dashboard(
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await get_admin_dashboard_summary(
        db=db, institution_id=tenant.institution_id
    )
    display_name = current_user.name or current_user.email.split("@")[0]
    return {
        "message": f"Welcome, {display_name}",
        "name": display_name,
        "role": current_user.role,
        "total_students": summary["total_students"],
        "total_teachers": summary["total_teachers"],
        "revenue_this_month": 0, 
    }


@router.post("/timetable", response_model=TimetableEntryRead)
async def post_timetable_entry(
    payload: TimetableEntryCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    entry = await create_timetable_entry(
        db=db,
        created_by=tenant.user_id,
        class_section=payload.class_section,
        day_of_week=payload.day_of_week,
        period=payload.period,
        subject=payload.subject,
        teacher_id=payload.teacher_id,
        institution_id=tenant.institution_id,
    )
    section_students = await resolve_section_student_ids(
        db,
        institution_id=tenant.institution_id,
        class_section=payload.class_section,
    )
    recipients = [payload.teacher_id, *section_students]
    items = await create_user_notifications(
        db,
        institution_id=tenant.institution_id,
        recipient_user_ids=recipients,
        actor_user_id=current_user.id,
        category="timetable",
        title=f"Timetable Update: {payload.class_section} ({payload.subject})",
        body=f"{payload.subject} scheduled on {payload.day_of_week}, Period {payload.period} for {payload.class_section}.",
        metadata={
            "timetable_id": str(entry.id),
            "class_section": payload.class_section,
            "day_of_week": payload.day_of_week,
            "period": payload.period,
        },
        idempotency_key_prefix=f"timetable:{entry.id}",
    )
    if items:
        background_tasks.add_task(dispatch_notifications_fail_soft, items)
    return entry


@router.get("/timetable", response_model=list[TimetableEntryRead])
async def get_timetable(
    class_section: str | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    entries = await list_timetable(
        db=db,
        class_section=class_section,
        institution_id=tenant.institution_id,
    )
    return entries


@router.post("/salary", response_model=SalaryRecordRead)
async def post_salary_record(
    payload: SalaryRecordCreate,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    record = await create_salary_record(
        db=db,
        created_by=tenant.user_id,
        teacher_id=payload.teacher_id,
        month=payload.month,
        base_salary=payload.base_salary,
        bonus=payload.bonus,
        deduction=payload.deduction,
        payment_status=payload.payment_status,
        institution_id=tenant.institution_id,
    )
    return record


@router.get("/salary", response_model=list[SalaryRecordRead])
async def get_salary_records(
    teacher_id: uuid.UUID | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    records = await list_salary_records(
        db=db,
        teacher_id=teacher_id,
        institution_id=tenant.institution_id,
    )
    return records


@router.get("/teachers", response_model=list[TeacherSummary])
async def get_teachers(
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    teachers = await list_teachers(
        db=db,
        institution_id=tenant.institution_id,
    )
    return teachers


@router.post(
    "/students", response_model=StudentRead, status_code=status.HTTP_201_CREATED
)
async def post_student(
    payload: StudentEnrollCreate,
    request: Request,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    student = await enroll_student(
        db=db,
        institution_id=tenant.institution_id,
        email=payload.email,
        password=payload.password,
        name=payload.name,
        grade=payload.grade,
        section=payload.section,
        roll_number=payload.roll_number,
        parent_email=payload.parent_email,
        phone=payload.phone,
        address=payload.address,
        guardian_name=payload.guardian_name or payload.parent_name,
        guardian_phone=payload.guardian_phone or payload.parent_phone,
    )
    logger.info(
        "AUDIT: User provisioned | actor_id=%s | target_id=%s | target_email=%s | role=%s | ip=%s",
        tenant.user_id,
        student["id"],
        student["email"],
        "student",
        request.client.host if request.client else "unknown",
    )
    return student


@router.post(
    "/teachers", response_model=UserResponse, status_code=status.HTTP_201_CREATED
)
async def create_teacher(
    data: StaffProvisionRequest,
    request: Request,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Authenticated institutional administrator provisions a teacher account."""
    new_user = await create_staff_user(
        db=db,
        data=data,
        role="teacher",
        institution_id=tenant.institution_id,
    )
    logger.info(
        "AUDIT: User provisioned | actor_id=%s | target_id=%s | target_email=%s | role=%s | ip=%s",
        tenant.user_id,
        new_user.id,
        new_user.email,
        new_user.role,
        request.client.host if request.client else "unknown",
    )
    return new_user


@router.post(
    "/administrators",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_administrator(
    data: StaffProvisionRequest,
    request: Request,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Authenticated institutional administrator provisions an additional administrator account."""
    new_user = await create_staff_user(
        db=db,
        data=data,
        role="admin",
        institution_id=tenant.institution_id,
    )
    logger.info(
        "AUDIT: User provisioned | actor_id=%s | target_id=%s | target_email=%s | role=%s | ip=%s",
        tenant.user_id,
        new_user.id,
        new_user.email,
        new_user.role,
        request.client.host if request.client else "unknown",
    )
    return new_user


@router.get("/students", response_model=list[StudentRead])
async def get_students(
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    students = await list_students(
        db=db,
        institution_id=tenant.institution_id,
    )
    return students


@router.patch("/students/{student_id}", response_model=StudentRead)
async def patch_student(
    student_id: uuid.UUID,
    payload: StudentUpdate,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    student = await update_student_profile(
        db=db,
        student_id=student_id,
        institution_id=tenant.institution_id,
        grade=payload.grade,
        section=payload.section,
        roll_number=payload.roll_number,
        parent_email=payload.parent_email,
        phone=payload.phone,
        address=payload.address,
        guardian_name=payload.guardian_name,
        guardian_phone=payload.guardian_phone,
    )
    return student


@router.get("/debug/student-teacher-counts")
async def debug_student_teacher_counts(
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_student_teacher_counts(
            db=db, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None


@router.get("/debug/salary-summary")
async def debug_salary_summary(
    month: date | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_salary_summary(
            db=db, month=month, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None


@router.get("/debug/timetable-coverage")
async def debug_timetable_coverage(
    class_section: str | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_timetable_coverage(
            db=db, class_section=class_section, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None


@router.get("/debug/teacher-grading-performance")
async def debug_teacher_grading_performance(
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_teacher_grading_performance(
            db=db, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None


@router.get("/debug/revenue-summary")
async def debug_revenue_summary(
    month: date | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_revenue_summary(
            db=db, month=month, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None


@router.get("/debug/attendance-stats")
async def debug_attendance_stats(
    class_section: str | None = None,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    try:
        return await get_attendance_stats(
            db=db, class_section=class_section, tenant_id=str(tenant.institution_id)
        )
    except TenantAggregationBlockedError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from None
