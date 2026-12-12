import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from codesense import jobs, tasks
from codesense.database import BackgroundJob, Base, User


@pytest.fixture
def job_database(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'jobs.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = session_factory()
    try:
        yield db, session_factory
    finally:
        db.close()
        engine.dispose()


def test_enqueue_persists_owned_job_and_returns_status_url(
    job_database, monkeypatch, tmp_path
):
    db, _ = job_database
    user = User(id=17)
    monkeypatch.setattr(jobs, "REPOS_DIR", tmp_path / "repos")
    queued = {}

    def fake_apply_async(**kwargs):
        queued.update(kwargs)

    monkeypatch.setattr(tasks.process_background_job, "apply_async", fake_apply_async)

    response = jobs.enqueue_background_job(
        db,
        user,
        "clone_and_index",
        github_url="https://github.com/example/sample.git",
    )

    saved = db.query(BackgroundJob).filter_by(id=response["job_id"]).one()
    assert response == {
        "job_id": saved.id,
        "status": "queued",
        "status_url": f"/jobs/{saved.id}",
    }
    assert saved.user_id == user.id
    assert saved.repo_path == str((tmp_path / "repos" / "17" / "sample").resolve())
    assert queued["args"] == [
        saved.id,
        user.id,
        "clone_and_index",
        saved.repo_path,
        "https://github.com/example/sample",
    ]


def test_enqueue_rejects_another_active_job_for_same_repository(
    job_database, monkeypatch, tmp_path
):
    db, _ = job_database
    user = User(id=17)
    repo_path = tmp_path / "repos" / "17" / "sample"
    repo_path.mkdir(parents=True)
    monkeypatch.setattr(tasks.process_background_job, "apply_async", lambda **_: None)

    jobs.enqueue_background_job(
        db,
        user,
        "index_vectors",
        repo_path=str(repo_path),
    )

    with pytest.raises(HTTPException) as error:
        jobs.enqueue_background_job(
            db,
            user,
            "reindex",
            repo_path=str(repo_path),
        )

    assert error.value.status_code == 409


def test_enqueue_failure_marks_job_failed_and_releases_repository(job_database, monkeypatch):
    db, _ = job_database
    user = User(id=17)

    def fail_publish(**_kwargs):
        raise ConnectionError("Redis unavailable")

    monkeypatch.setattr(tasks.process_background_job, "apply_async", fail_publish)

    with pytest.raises(HTTPException) as error:
        jobs.enqueue_background_job(
            db,
            user,
            "clone_and_index",
            github_url="https://github.com/example/sample.git",
        )

    saved = db.query(BackgroundJob).one()
    assert error.value.status_code == 503
    assert saved.status == "failed"
    assert saved.stage == "enqueue_failed"
    assert saved.active_key is None


def test_repository_path_validation_rejects_traversal(job_database, monkeypatch, tmp_path):
    user = User(id=17)
    repos_root = tmp_path / "repos"
    outside = tmp_path / "repos-elsewhere" / "18" / "sample"
    outside.mkdir(parents=True)
    monkeypatch.setattr(jobs, "REPOS_DIR", repos_root)

    with pytest.raises(HTTPException) as error:
        jobs.validate_user_repository_path(str(outside), user)

    assert error.value.status_code == 403


def test_job_status_is_hidden_from_non_owner(job_database):
    db, _ = job_database
    db.add(
        BackgroundJob(
            id="job-1",
            user_id=17,
            job_type="reindex",
            status="queued",
            stage="queued",
        )
    )
    db.commit()

    with pytest.raises(HTTPException) as error:
        jobs.get_owned_job(db, "job-1", User(id=18))

    assert error.value.status_code == 404


def test_worker_persists_success_and_failure_status(job_database, monkeypatch):
    db, session_factory = job_database
    db.add(
        BackgroundJob(
            id="job-success",
            user_id=17,
            job_type="reindex",
            status="queued",
            stage="queued",
        )
    )
    db.add(
        BackgroundJob(
            id="job-failure",
            user_id=17,
            job_type="reindex",
            status="queued",
            stage="queued",
        )
    )
    db.commit()
    monkeypatch.setattr(tasks, "SessionLocal", session_factory)
    monkeypatch.setattr(tasks, "_index_repository", lambda *_args: {"message": "done"})

    result = tasks.process_background_job.run(
        "job-success", 17, "reindex", "repos/17/sample"
    )

    succeeded = db.query(BackgroundJob).filter_by(id="job-success").one()
    assert result == {"message": "done"}
    assert succeeded.status == "succeeded"
    assert succeeded.stage == "complete"
    assert succeeded.active_key is None

    def fail_index(*_args):
        raise RuntimeError("index error")

    monkeypatch.setattr(tasks, "_index_repository", fail_index)
    with pytest.raises(RuntimeError, match="index error"):
        tasks.process_background_job.run(
            "job-failure", 17, "reindex", "repos/17/sample"
        )

    failed = db.query(BackgroundJob).filter_by(id="job-failure").one()
    assert failed.status == "failed"
    assert failed.stage == "failed"
    assert failed.active_key is None
    assert failed.error == "The job failed while processing. Check backend logs for details."


def test_clone_worker_updates_repository_and_indexes_it(job_database, monkeypatch):
    db, session_factory = job_database
    db.add(
        BackgroundJob(
            id="clone-job",
            user_id=17,
            job_type="clone_and_index",
            status="queued",
            stage="queued",
        )
    )
    db.commit()
    monkeypatch.setattr(tasks, "SessionLocal", session_factory)
    monkeypatch.setattr(
        "codesense.ingestion.github_loader.clone_repository",
        lambda *_args, **_kwargs: {
            "repo_name": "sample",
            "local_path": "repos/17/sample",
            "file_count": 4,
            "changed_files": None,
        },
    )
    indexed = {}

    def fake_index(repo_path, user_id, mode, changed_files=None):
        indexed.update(
            repo_path=repo_path,
            user_id=user_id,
            mode=mode,
            changed_files=changed_files,
        )
        return {"message": "Full indexing completed."}

    monkeypatch.setattr(tasks, "_index_repository", fake_index)

    result = tasks.process_background_job.run(
        "clone-job",
        17,
        "clone_and_index",
        "repos/17/sample",
        "https://github.com/example/sample.git",
    )

    saved = db.query(BackgroundJob).filter_by(id="clone-job").one()
    assert indexed == {
        "repo_path": "repos/17/sample",
        "user_id": 17,
        "mode": "full",
        "changed_files": None,
    }
    assert result["file_count"] == 4
    assert saved.status == "succeeded"
