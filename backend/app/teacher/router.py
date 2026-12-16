import os
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import Attendance, Timetable
from app.core.tenant import TenantContext, get_tenant_db, require_tenant_role
from app.notifications.service import (
    create_user_notifications,
    dispatch_notifications_fail_soft,
    resolve_section_student_ids,
)
from app.student.models import HomeworkSubmission
from app.student.schemas import HomeworkSubmissionRead
from app.teacher.schemas import (
    AssignmentCreate,
    AssignmentRead,
    AttendanceMarkCreate,
    AttendanceMarkRead,
    GradeSubmission,
    StudentListItem,
    StudyMaterialRead,
    TeacherHomeworkSubmissionRead,
)
from app.teacher.service import (
    create_assignment,
    get_study_material,
    get_teacher_dashboard_summary,
    grade_homework_submission,
    list_all_submissions,
    list_assignments,
    list_students_for_teacher,
    list_study_materials,
    save_study_material,
)
from app.users.dependencies import require_role
from app.users.models import StudentProfile, User

router = APIRouter(prefix="/teacher", tags=["teacher"])


@router.get("/dashboard")
async def teacher_dashboard(
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await get_teacher_dashboard_summary(db=db, institution_id=tenant.institution_id)
    return {
        "message": f"Welcome, {current_user.email}",
        "role": current_user.role,
        "students_assigned": summary["students_assigned"],
        "pending_grading": summary["pending_grading"],
        "flagged_students": 0,  # genuinely blocked on ml module — not built yet
    }


@router.patch("/homework/{submission_id}/grade", response_model=HomeworkSubmissionRead)
async def grade_homework(
    submission_id: uuid.UUID,
    payload: GradeSubmission,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    submission = await grade_homework_submission(
        db=db,
        institution_id=tenant.institution_id,
        submission_id=submission_id,
        grader_id=current_user.id,
        score=payload.score,
        max_score=payload.max_score,
        feedback=payload.feedback,
    )
    items = await create_user_notifications(
        db,
        institution_id=tenant.institution_id,
        recipient_user_ids=[submission.student_id],
        actor_user_id=current_user.id,
        category="grading",
        title=f"Homework Graded: {submission.title}",
        body=f"Score awarded: {payload.score}/{payload.max_score} in {submission.subject}.",
        target_url="/student/homework",
        metadata={"submission_id": str(submission.id), "subject": submission.subject},
        idempotency_key_prefix=f"hw_graded:{submission.id}:{payload.score}",
    )
    if items:
        background_tasks.add_task(dispatch_notifications_fail_soft, items)
    return submission


@router.get("/homework", response_model=list[TeacherHomeworkSubmissionRead])
async def get_all_submissions(
    status: str | None = None,
    limit: int = 100,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    submissions = await list_all_submissions(
        db=db,
        institution_id=tenant.institution_id,
        status_filter=status,
        limit=limit,
    )
    return submissions


@router.post("/assignments", response_model=AssignmentRead)
async def post_assignment(
    payload: AssignmentCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    assignment = await create_assignment(
        db=db,
        institution_id=tenant.institution_id,
        created_by=current_user.id,
        title=payload.title,
        subject=payload.subject,
        class_section=payload.class_section,
        due_date=payload.due_date,
        max_score=payload.max_score,
        instructions=payload.instructions,
    )
    student_ids = await resolve_section_student_ids(
        db,
        institution_id=tenant.institution_id,
        class_section=payload.class_section,
    )
    items = await create_user_notifications(
        db,
        institution_id=tenant.institution_id,
        recipient_user_ids=student_ids,
        actor_user_id=current_user.id,
        category="assignment",
        title=f"New Assignment ({payload.subject}): {payload.title}",
        body=f"Posted for class section {payload.class_section} (Max score: {payload.max_score}).",
        target_url="/student/homework",
        metadata={"assignment_id": str(assignment.id), "class_section": payload.class_section},
        idempotency_key_prefix=f"assignment:{assignment.id}",
    )
    if items:
        background_tasks.add_task(dispatch_notifications_fail_soft, items)
    return assignment


@router.post("/attendance", response_model=AttendanceMarkRead, status_code=status.HTTP_201_CREATED)
async def mark_student_attendance(
    payload: AttendanceMarkCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    clean_section = payload.class_section.strip()
    assigned = (
        await db.execute(
            select(Timetable.id)
            .where(
                Timetable.institution_id == tenant.institution_id,
                Timetable.teacher_id == current_user.id,
                func.lower(Timetable.class_section) == clean_section.lower(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if assigned is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Teacher is not assigned to classroom '{clean_section}'.",
        )

    profile = (
        await db.execute(
            select(StudentProfile).where(
                StudentProfile.institution_id == tenant.institution_id,
                StudentProfile.user_id == payload.student_id,
            )
        )
    ).scalar_one_or_none()
    student_section = (
        f"{profile.grade}-{profile.section}".strip() if profile and profile.grade and profile.section else None
    )
    if not student_section or student_section.lower() != clean_section.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Student is not enrolled in the specified class section.",
        )

    record = Attendance(
        id=uuid.uuid4(),
        institution_id=tenant.institution_id,
        student_id=payload.student_id,
        class_section=clean_section,
        date=payload.date,
        status=payload.status,
        marked_by=current_user.id,
    )
    db.add(record)
    await db.flush()

    alert_sent = False
    if payload.status in ("absent", "late"):
        severity = "urgent" if payload.status == "absent" else "warning"
        items = await create_user_notifications(
            db,
            institution_id=tenant.institution_id,
            recipient_user_ids=[payload.student_id],
            actor_user_id=current_user.id,
            category="attendance",
            severity=severity,
            title=f"Attendance Alert: Marked {payload.status.upper()}",
            body=f"You were marked {payload.status} for {clean_section} on {payload.date.isoformat()}.",
            target_url="/student/dashboard",
            metadata={"class_section": clean_section, "date": payload.date.isoformat(), "status": payload.status},
            idempotency_key_prefix=f"attendance:{record.id}",
        )
        if items:
            alert_sent = True
            background_tasks.add_task(dispatch_notifications_fail_soft, items)

    return AttendanceMarkRead(
        id=record.id,
        student_id=record.student_id,
        class_section=record.class_section,
        date=record.date,
        status=record.status,
        alert_sent=alert_sent,
    )


@router.get("/assignments", response_model=list[AssignmentRead])
async def get_assignments(
    class_section: str | None = None,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    assignments = await list_assignments(
        db=db,
        institution_id=tenant.institution_id,
        class_section=class_section,
    )
    return assignments


@router.post("/study-materials/upload", response_model=StudyMaterialRead)
async def upload_study_material(
    subject: str = Form(...),
    title: str = Form(...),
    description: str | None = Form(None),
    file: UploadFile = File(...),
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await save_study_material(
        db=db,
        institution_id=tenant.institution_id,
        teacher_id=current_user.id,
        subject=subject,
        title=title,
        description=description,
        file=file,
    )


@router.get("/study-materials", response_model=list[StudyMaterialRead])
async def get_study_materials(
    subject: str | None = None,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await list_study_materials(
        db=db,
        institution_id=tenant.institution_id,
        subject=subject,
    )


@router.get("/study-materials/{material_id}", response_model=StudyMaterialRead)
async def get_study_material_detail(
    material_id: uuid.UUID,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await get_study_material(
        db=db,
        institution_id=tenant.institution_id,
        material_id=material_id,
    )


@router.get("/homework/{submission_id}/file")
async def download_homework_file(
    submission_id: uuid.UUID,
    current_user: User = Depends(require_role("teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Downloads a student's homework submission file with IDOR and tenant protection:
    - Verifies the submission exists within the caller's institution.
    - Resolves the student's profile and class section within the caller's institution.
    - Restricts teachers to either:
        a) Being assigned to the student's class section on the institutional Timetable.
        b) Being the designated grader of the submission.
    - Universal authorization for administrators within the institution.
    - Validates file presence on disk.
    """
    result = await db.execute(
        select(HomeworkSubmission, StudentProfile)
        .join(StudentProfile, StudentProfile.user_id == HomeworkSubmission.student_id)
        .where(
            HomeworkSubmission.id == submission_id,
            HomeworkSubmission.institution_id == tenant.institution_id,
            StudentProfile.institution_id == tenant.institution_id,
        )
    )
    row = result.first()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Submission not found",
        )

    submission, profile = row
    student_section = f"{profile.grade}-{profile.section}" if profile.grade and profile.section else None

    if current_user.role == "teacher":
        is_assigned_teacher = False
        if student_section:
            tt_res = await db.execute(
                select(Timetable.id)
                .where(
                    Timetable.institution_id == tenant.institution_id,
                    Timetable.teacher_id == current_user.id,
                    Timetable.class_section == student_section,
                )
                .limit(1)
            )
            is_assigned_teacher = tt_res.scalar_one_or_none() is not None

        is_grader = submission.graded_by == current_user.id

        if not is_assigned_teacher and not is_grader:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "Authorization denied: You are not assigned to teach this student's "
                    "class section or grade this submission."
                ),
            )

    if not os.path.exists(submission.file_path):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Submission file not found on disk",
        )

    return FileResponse(
        path=submission.file_path,
        filename=submission.original_filename,
    )


@router.get("/students", response_model=list[StudentListItem])
async def get_teacher_students(
    class_section: str | None = None,
    current_user: User = Depends(require_role("teacher")),
    tenant: TenantContext = Depends(require_tenant_role("teacher")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await list_students_for_teacher(
        db=db,
        institution_id=tenant.institution_id,
        class_section=class_section,
    )
