import json
import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from codesense.database import BackgroundJob, User
from codesense.ingestion.github_loader import (
    REPOS_DIR,
    STAGING_SUFFIX,
    canonical_github_url,
    is_valid_repository_name,
    parse_github_url,
)


logger = logging.getLogger(__name__)

MAX_REPOSITORIES_PER_USER = 10
# A worker that dies mid-job never reports back; do not block the repository forever.
STALE_JOB_AGE = timedelta(hours=1)


def validate_user_repository_path(
    repo_path: str,
    user: User,
    *,
    require_exists: bool = True,
) -> str:
    root = (REPOS_DIR / str(user.id)).resolve()
    # Relative paths look like "repos/<user>/<repository>", whatever the working directory.
    target = (REPOS_DIR.parent / repo_path).resolve()
    if target.parent != root or not is_valid_repository_name(target.name):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to access this repository.",
        )
    if require_exists and not target.is_dir():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Repository path does not exist.",
        )
    return str(target)


def _release_stale_jobs(db: Session) -> None:
    db.query(BackgroundJob).filter(
        BackgroundJob.status.in_(("queued", "running")),
        BackgroundJob.updated_at < datetime.utcnow() - STALE_JOB_AGE,
    ).update(
        {
            "status": "failed",
            "stage": "failed",
            "error": "The job stopped responding. Please retry.",
            "active_key": None,
        },
        synchronize_session=False,
    )
    db.commit()


def _check_repository_quota(user: User, repo_path: Path) -> None:
    if repo_path.is_dir() or not repo_path.parent.is_dir():
        return
    existing = [
        path
        for path in repo_path.parent.iterdir()
        if path.is_dir() and not path.name.endswith(STAGING_SUFFIX)
    ]
    if len(existing) >= MAX_REPOSITORIES_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You can keep {MAX_REPOSITORIES_PER_USER} repositories. Remove one first.",
        )


def enqueue_background_job(
    db: Session,
    user: User,
    job_type: str,
    *,
    repo_path: str | None = None,
    github_url: str | None = None,
) -> dict[str, str]:
    if job_type == "clone_and_index":
        try:
            repo_name = parse_github_url(github_url or "")
            github_url = canonical_github_url(github_url or "")
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(error),
            ) from error
        target = (REPOS_DIR / str(user.id) / repo_name).resolve()
        _check_repository_quota(user, target)
        repo_path = str(target)

    _release_stale_jobs(db)
    if repo_path:
        active_job = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.user_id == user.id,
                BackgroundJob.repo_path == repo_path,
                BackgroundJob.status.in_(("queued", "running")),
            )
            .first()
        )
        if active_job is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A background operation is already active for this repository.",
            )

    job_id = uuid.uuid4().hex
    job = BackgroundJob(
        id=job_id,
        user_id=user.id,
        job_type=job_type,
        status="queued",
        stage="queued",
        repo_path=repo_path,
        active_key=f"{user.id}:{repo_path}" if repo_path else None,
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A background operation is already active for this repository.",
        ) from error

    try:
        from codesense.tasks import process_background_job

        process_background_job.apply_async(
            args=[job_id, user.id, job_type, repo_path, github_url],
            task_id=job_id,
        )
    except Exception as error:
        logger.exception("Could not enqueue background job %s (%s).", job_id, job_type)
        job.status = "failed"
        job.stage = "enqueue_failed"
        job.error = "The job could not be submitted to the worker."
        job.active_key = None
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background job service is unavailable. Please retry.",
        ) from error

    return {"job_id": job_id, "status": "queued", "status_url": f"/jobs/{job_id}"}


def serialize_job(job: BackgroundJob) -> dict:
    return {
        "job_id": job.id,
        "type": job.job_type,
        "status": job.status,
        "stage": job.stage,
        "result": json.loads(job.result) if job.result else None,
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def get_owned_job(db: Session, job_id: str, user: User) -> BackgroundJob:
    job = (
        db.query(BackgroundJob)
        .filter(BackgroundJob.id == job_id, BackgroundJob.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Job not found.",
        )
    return job
