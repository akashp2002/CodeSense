import json
import os
from datetime import datetime
from pathlib import Path

from codesense.celery_app import celery_app
from codesense.config import is_publisher
from codesense.database import BackgroundJob, SessionLocal, User


@celery_app.task(name="codesense.worker.ping")
def worker_ping() -> str:
    return "pong"


def update_job(
    job_id: str,
    *,
    status: str | None = None,
    stage: str | None = None,
    result: dict | None = None,
    error: str | None = None,
) -> None:
    db = SessionLocal()
    try:
        job = db.query(BackgroundJob).filter(BackgroundJob.id == job_id).first()
        if job is None:
            raise RuntimeError(f"Background job {job_id} does not exist.")
        if status is not None:
            job.status = status
            if status in {"succeeded", "failed"}:
                job.active_key = None
        if stage is not None:
            job.stage = stage
        if result is not None:
            job.result = json.dumps(result)
        if error is not None:
            job.error = error
        job.updated_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()


def _index_repository(repo_path: str, user_id: int, mode: str, changed_files=None) -> dict:
    from codesense.graph_store import GraphStore
    from codesense.vector_store import VectorStore, repository_tenant

    from codesense.cli import (
        graph_index_repo,
        incremental_refresh_indexes,
        index_repo,
        refresh_indexes,
    )

    tenant_id = repository_tenant(user_id, Path(repo_path).name)
    vector_store = None
    graph_store = None
    if mode in {"full", "vectors", "incremental"}:
        vector_store = VectorStore(tenant_id=tenant_id)
    if mode in {"full", "graph", "incremental"}:
        graph_store = GraphStore(tenant_id=tenant_id)

    if mode == "incremental" and vector_store.is_empty():
        # An earlier index never finished, so there is nothing to update.
        mode = "full"

    if mode == "incremental":
        message = incremental_refresh_indexes(
            repo_path,
            vector_store=vector_store,
            graph_store=graph_store,
            changed_files=changed_files,
        )
        return {"message": message}
    if mode == "vectors":
        index_repo(repo_path, vector_store=vector_store)
    elif mode == "graph":
        graph_index_repo(repo_path, graph_store=graph_store)
    else:
        refresh_indexes(repo_path, vector_store=vector_store, graph_store=graph_store)
    return {"message": f"{mode.capitalize()} indexing completed."}


def _clone_token(user_id: int) -> str | None:
    """Only operators may reach private repositories through the server's token."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        return os.getenv("GITHUB_TOKEN") if user is not None and is_publisher(user) else None
    finally:
        db.close()


@celery_app.task(name="codesense.process_background_job")
def process_background_job(
    job_id: str,
    user_id: int,
    job_type: str,
    repo_path: str | None = None,
    github_url: str | None = None,
) -> dict:
    try:
        update_job(job_id, status="running", stage="starting")

        if job_type == "clone_and_index":
            if not github_url:
                raise ValueError("A GitHub URL is required.")
            update_job(job_id, stage="cloning")
            from codesense.ingestion.github_loader import clone_repository

            clone_result = clone_repository(
                github_url, user_id=str(user_id), token=_clone_token(user_id)
            )
            repo_path = clone_result["local_path"]
            changed_files = clone_result.get("changed_files")
            update_job(job_id, stage="indexing")
            if changed_files is None:
                indexing_result = _index_repository(repo_path, user_id, "full")
            elif changed_files:
                indexing_result = _index_repository(
                    repo_path,
                    user_id,
                    "incremental",
                    changed_files,
                )
            else:
                indexing_result = {"message": "Repository is up to date."}
            result = {
                "repo_name": clone_result["repo_name"],
                "local_path": repo_path,
                "file_count": clone_result["file_count"],
                **indexing_result,
            }
        elif job_type in {"index_vectors", "index_graph", "reindex"}:
            if not repo_path:
                raise ValueError("A repository path is required.")
            update_job(job_id, stage="indexing")
            mode = {
                "index_vectors": "vectors",
                "index_graph": "graph",
                "reindex": "full",
            }[job_type]
            result = _index_repository(repo_path, user_id, mode)
        else:
            raise ValueError(f"Unsupported job type: {job_type}")

        update_job(job_id, status="succeeded", stage="complete", result=result)
        return result
    except Exception as error:
        from codesense.ingestion.github_loader import CloneError

        update_job(
            job_id,
            status="failed",
            stage="failed",
            error=(
                str(error)
                if isinstance(error, CloneError)
                else "The job failed while processing. Check backend logs for details."
            ),
        )
        raise
