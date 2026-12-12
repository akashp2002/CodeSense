import asyncio
import logging
import os
import secrets
import shutil
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

# Imported first: loads Backend/.env before any module below reads its settings.
from codesense.config import cors_origins, is_publisher
from codesense import ratelimit
from codesense.agents.supervisor import SupervisorAgent
from codesense.auth import (
    create_access_token,
    get_current_user,
    get_password_hash,
    normalize_email,
    user_from_token,
    validate_registration,
    verify_password,
)
from codesense.database import BackgroundJob, ChatSession, SessionLocal, User, get_db_session
from codesense.git_utils import diff_fingerprint, staged_diff, staged_files
from codesense.graph_store import GraphStore
from codesense.guardrails import (
    MAX_DIFF_CHARS,
    GuardrailViolation,
    contains_sensitive_data,
    log_guardrail_denial,
    sanitize_data,
    sanitize_output,
    validate_repository_path,
    validate_user_input,
)
from codesense.ingestion.github_loader import (
    STAGING_SUFFIX,
    create_pull_request,
    delete_repository,
    remove_tree,
)
from codesense.jobs import (
    enqueue_background_job,
    get_owned_job,
    serialize_job,
    validate_user_repository_path,
)
from codesense.vector_store import VectorStore, repository_tenant

logger = logging.getLogger(__name__)

MAX_HISTORY_CHARS = 1_000_000
MAX_CACHED_SUPERVISORS = 32
WEBSOCKET_REQUEST_TIMEOUT_SECONDS = 15
QUERY_LIMIT = (20, 60)  # requests, seconds

app = FastAPI(title="CodeSense API", description="AI Agent for Codebase QA & Impact Analysis")

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=False,  # auth is a bearer header, never a cookie
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)


# ── Auth Endpoints ──

def _token_response(user: User) -> dict:
    return {"access_token": create_access_token(user), "token_type": "bearer"}


def _find_user(db: Session, email: str) -> User | None:
    return db.query(User).filter(func.lower(User.email) == email).first()


@app.post("/register", dependencies=[ratelimit.limit_by_ip("register", 5, 3_600)])
def register(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db_session)):
    email = normalize_email(form_data.username)
    validate_registration(email, form_data.password)
    duplicate = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="User with this email already exists",
    )
    if _find_user(db, email):
        raise duplicate

    new_user = User(email=email, hashed_password=get_password_hash(form_data.password))
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        raise duplicate from error
    db.refresh(new_user)
    return _token_response(new_user)


@app.post("/login", dependencies=[ratelimit.limit_by_ip("login", 10, 60)])
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db_session)):
    email = normalize_email(form_data.username)
    # Also per account, so that guessing from many addresses is slowed too.
    if not ratelimit.allow("login-account", email, 20, 900):
        raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again later.")
    user = _find_user(db, email)
    # Verify even for unknown accounts so timing does not reveal which emails exist.
    if not verify_password(form_data.password, user.hashed_password if user else None):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _token_response(user)


@app.post("/guest", dependencies=[ratelimit.limit_by_ip("guest", 20, 3_600)])
def login_guest(db: Session = Depends(get_db_session)):
    guest_user = User(is_guest=True)
    db.add(guest_user)
    db.commit()
    db.refresh(guest_user)
    return _token_response(guest_user)


# ── History Endpoints ──

class HistoryRequest(BaseModel):
    history: str = Field(max_length=MAX_HISTORY_CHARS)


def _latest_session(db: Session, user: User) -> ChatSession | None:
    return (
        db.query(ChatSession)
        .filter(ChatSession.user_id == user.id)
        .order_by(ChatSession.id.desc())
        .first()
    )


@app.get("/history")
def get_history(user: User = Depends(get_current_user), db: Session = Depends(get_db_session)):
    session = _latest_session(db, user)
    return {"history": (session.history if session else None) or "[]"}


@app.post("/history", dependencies=[ratelimit.limit_by_user("history", 120, 60)])
def save_history(
    request: HistoryRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    session = _latest_session(db, user)
    if not session:
        db.add(ChatSession(user_id=user.id, repo_path="default", history=request.history))
    else:
        session.history = request.history
    db.commit()
    return {"status": "ok"}


# ── Agents, isolated per user and repository ──

_supervisors: OrderedDict[str, SupervisorAgent] = OrderedDict()
_supervisors_lock = threading.Lock()


def get_supervisor(user_id: int, repo_name: str) -> SupervisorAgent:
    tenant_id = repository_tenant(user_id, repo_name)
    with _supervisors_lock:
        agent = _supervisors.get(tenant_id)
        if agent is None:
            agent = SupervisorAgent(user_id=str(user_id), tenant_id=tenant_id)
            _supervisors[tenant_id] = agent
        _supervisors.move_to_end(tenant_id)
        while len(_supervisors) > MAX_CACHED_SUPERVISORS:
            _supervisors.popitem(last=False)
        return agent


def _discard_repository_data(user_id: int, repo_name: str) -> None:
    """Remove everything derived from a deleted repository's source."""
    tenant_id = repository_tenant(user_id, repo_name)
    with _supervisors_lock:
        _supervisors.pop(tenant_id, None)
    for name, discard in (
        ("vector", lambda: VectorStore.drop(tenant_id)),
        ("graph", lambda: GraphStore(tenant_id=tenant_id).clear_graph()),
    ):
        try:
            discard()
        except Exception:
            logger.exception("Could not remove the %s index for %s.", name, tenant_id)


def resolve_repository(
    user: User,
    repo_name: object,
    *,
    action: str = "repository_selection",
    session_id: str | None = None,
) -> Path:
    """Map a repository name from a request to a clone owned by this user."""
    try:
        if not isinstance(repo_name, str) or "/" in repo_name or "\\" in repo_name:
            raise HTTPException(status_code=422, detail="Select a valid repository.")
        return Path(
            validate_user_repository_path(str(Path("repos") / str(user.id) / repo_name), user)
        )
    except HTTPException as error:
        log_guardrail_denial(
            action, repo_name, str(error.detail), user_id=user.id, session_id=session_id
        )
        if error.status_code == status.HTTP_400_BAD_REQUEST:
            raise HTTPException(
                status_code=404,
                detail="The selected repository is not available. Clone it before querying.",
            ) from error
        raise HTTPException(status_code=422, detail="Select a valid repository.") from error


def checked_input(value: str, action: str, user: User, session_id: str) -> str:
    try:
        return validate_user_input(value)
    except GuardrailViolation as error:
        log_guardrail_denial(action, value, str(error), user_id=user.id, session_id=session_id)
        raise HTTPException(status_code=422, detail=str(error)) from error


# ── Request / Response Models ──

class CloneRequest(BaseModel):
    github_url: str = Field(min_length=1, max_length=300)


class RepositoryRequest(BaseModel):
    repo_path: str = Field(min_length=1, max_length=1_000)


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=4_000)
    repo_name: str = Field(min_length=1, max_length=100)


class QueryResponse(BaseModel):
    answer: str
    requires_approval: bool = False
    diff_data: Optional[str] = None
    approval_id: Optional[str] = None


class CreatePRRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4_000)
    repo_name: str = Field(min_length=1, max_length=100)
    approval_id: str = Field(pattern=r"^[0-9a-f]{64}$")


# ── Endpoints ──

@app.get("/health", dependencies=[ratelimit.limit_by_ip("health", 120, 60)])
def health_check():
    """Report readiness of the API's external dependencies without loading the LLM.

    Unauthenticated, so it reports which check failed but logs the reason.
    """
    def check_llm():
        key = os.getenv("GROQ_API_KEY", "")
        if not key or key.startswith("your_"):
            raise RuntimeError("GROQ_API_KEY is not configured.")

    def check_qdrant():
        from codesense.vector_store import _get_shared_client

        _get_shared_client().get_collections()

    def check_neo4j():
        GraphStore().driver.verify_connectivity()

    def check_celery():
        from codesense.celery_app import celery_app

        with celery_app.connection_for_write() as connection:
            connection.ensure_connection(max_retries=1)
        if not celery_app.control.inspect(timeout=1).ping():
            raise RuntimeError("Redis is reachable, but no Celery worker responded.")

    checks = {}
    for name, check in (
        ("llm", check_llm),
        ("qdrant", check_qdrant),
        ("neo4j", check_neo4j),
        ("celery", check_celery),
    ):
        try:
            check()
            checks[name] = {"status": "ok"}
        except Exception as error:
            logger.warning("Health check %s failed: %s", name, error)
            checks[name] = {"status": "error"}

    failed = [name for name, check in checks.items() if check["status"] != "ok"]
    response = {
        "status": "ok" if not failed else "degraded",
        "checks": checks,
        "failed_checks": failed,
    }
    if failed:
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=response)
    return response


@app.post(
    "/clone",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        ratelimit.limit_by_user("clone", 10, 600),
        ratelimit.limit_by_ip("clone", 30, 3_600),
    ],
)
def api_clone(
    request: CloneRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Queue repository cloning and indexing; poll the returned job URL for completion."""
    return enqueue_background_job(db, user, "clone_and_index", github_url=request.github_url)


@app.get("/jobs/{job_id}")
def api_get_job(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Return a job's status to its owning user."""
    return serialize_job(get_owned_job(db, job_id, user))


def _owned_repository_path(
    repo_path: str, user: User, action: str, *, require_exists: bool = True
) -> str:
    try:
        return validate_user_repository_path(repo_path, user, require_exists=require_exists)
    except HTTPException as error:
        if error.status_code == status.HTTP_403_FORBIDDEN:
            log_guardrail_denial(
                action,
                repo_path,
                error.detail,
                user_id=user.id,
                session_id=secrets.token_hex(16),
            )
        raise


@app.post("/delete-repository")
def api_delete_repository(
    request: RepositoryRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Delete a cloned repository along with its search and dependency indexes."""
    repo_path = _owned_repository_path(
        request.repo_path, user, "delete_repository", require_exists=False
    )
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
            detail="Cannot delete a repository while a background operation is active.",
        )
    if not Path(repo_path).is_dir() and not Path(f"{repo_path}{STAGING_SUFFIX}").exists():
        raise HTTPException(status_code=404, detail="Repository path does not exist.")

    try:
        delete_repository(repo_path)
    except Exception as error:
        logger.exception("Could not delete %s.", repo_path)
        raise HTTPException(status_code=500, detail="Could not delete the repository.") from error
    _discard_repository_data(user.id, Path(repo_path).name)
    return {"status": "deleted"}


def _queue_index(action: str, request: RepositoryRequest, user: User, db: Session) -> dict:
    repo_path = _owned_repository_path(request.repo_path, user, action)
    return enqueue_background_job(db, user, action, repo_path=repo_path)


_index_limit = ratelimit.limit_by_user("index", 10, 600)


@app.post("/index-vectors", status_code=status.HTTP_202_ACCEPTED, dependencies=[_index_limit])
def api_index_vectors(
    request: RepositoryRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Queue a full semantic vector re-index for an owned repository."""
    return _queue_index("index_vectors", request, user, db)


@app.post("/index-graph", status_code=status.HTTP_202_ACCEPTED, dependencies=[_index_limit])
def api_index_graph(
    request: RepositoryRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Queue a full dependency-graph re-index for an owned repository."""
    return _queue_index("index_graph", request, user, db)


@app.post("/reindex", status_code=status.HTTP_202_ACCEPTED, dependencies=[_index_limit])
def api_reindex(
    request: RepositoryRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db_session),
):
    """Queue a full vector and graph rebuild for an owned repository."""
    return _queue_index("reindex", request, user, db)


_NODE_MESSAGES = {
    "supervisor": "Classifying your intent...",
    "semantic_search": "Searching codebase for relevant context...",
    "dependency_graph": "Traversing dependency graph to find impact...",
    "explainer": "Drafting final response...",
    "refactor_node": "Refactoring code using AST resolution...",
}


def _authenticate_websocket(token: object) -> User | None:
    with SessionLocal() as db:
        return user_from_token(token, db)


@app.websocket("/ws/query")
async def websocket_query(websocket: WebSocket):
    """Answer one question. The first message is {token, question, repo_name}.

    The token travels in the message, not the URL, because URLs end up in access logs.
    """
    audit_session_id = secrets.token_hex(16)
    await websocket.accept()
    try:
        try:
            data = await asyncio.wait_for(
                websocket.receive_json(), timeout=WEBSOCKET_REQUEST_TIMEOUT_SECONDS
            )
        except (asyncio.TimeoutError, ValueError, KeyError):
            await websocket.close(code=1008, reason="Expected a JSON request")
            return
        user = None
        if isinstance(data, dict):
            user = await run_in_threadpool(_authenticate_websocket, data.get("token"))
        if user is None:
            await websocket.close(code=1008, reason="Invalid auth token")
            return

        async def send_error(message: str) -> None:
            await websocket.send_json({"type": "error", "message": sanitize_output(message)})

        if not ratelimit.allow("query", str(user.id), *QUERY_LIMIT):
            await send_error("Too many requests. Please wait and try again.")
            return
        try:
            question = checked_input(data.get("question"), "websocket_query", user, audit_session_id)
            selected_repo = resolve_repository(
                user, data.get("repo_name"), session_id=audit_session_id
            )
        except HTTPException as error:
            await send_error(error.detail)
            return

        await websocket.send_json({"type": "status", "message": "Starting agent workflow..."})
        # Building an agent loads models; keep that off the event loop.
        agent = await run_in_threadpool(get_supervisor, user.id, selected_repo.name)

        state = SupervisorAgent.initial_state(
            question,
            user_id=str(user.id),
            audit_session_id=audit_session_id,
            repository_path=str(selected_repo),
        )
        async for chunk in agent.graph.astream(state):
            for node_name, node_state in chunk.items():
                state = node_state
                if node_name in _NODE_MESSAGES:
                    await websocket.send_json(
                        {"type": "status", "message": _NODE_MESSAGES[node_name]}
                    )

        if state.get("error"):
            await send_error(state["error"])
        else:
            await websocket.send_json({
                "type": "result",
                "answer": sanitize_output(state.get("final_answer") or "No answer generated."),
                "plan": state.get("plan"),
                "requires_approval": state.get("requires_approval", False),
                "diff_data": state.get("diff_data"),
                "approval_id": state.get("approval_id"),
                "can_publish": is_publisher(user),
            })
    except WebSocketDisconnect:
        pass
    except Exception as error:
        logger.exception("WebSocket query failed.")
        try:
            await websocket.send_json({
                "type": "error",
                "message": f"The request could not be completed ({type(error).__name__}).",
            })
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except RuntimeError:
            pass  # already closed


_query_limit = ratelimit.limit_by_user("query", *QUERY_LIMIT)


@app.get("/search", dependencies=[_query_limit])
def api_search(
    q: str,
    repo_name: str,
    limit: int = Query(default=5, ge=1, le=20),
    user: User = Depends(get_current_user),
):
    """Semantic search across one repository."""
    q = checked_input(q, "search_query", user, secrets.token_hex(16))
    repo_path = resolve_repository(user, repo_name)
    results = get_supervisor(user.id, repo_path.name).search_agent.search_codebase(q, limit=limit)
    return sanitize_data({"results": _without_server_paths(results, repo_path)})


def _without_server_paths(value, repo_path: Path):
    """Report file locations relative to the repository."""
    if isinstance(value, str):
        return value.replace(f"{repo_path}{os.sep}", "")
    if isinstance(value, list):
        return [_without_server_paths(item, repo_path) for item in value]
    if isinstance(value, dict):
        return {key: _without_server_paths(item, repo_path) for key, item in value.items()}
    return value


@app.get("/impact/{symbol}", dependencies=[_query_limit])
def api_impact(
    symbol: str,
    repo_name: str,
    hops: int = Query(default=3, ge=1, le=5),
    user: User = Depends(get_current_user),
):
    """Dependency impact analysis for a symbol."""
    symbol = checked_input(symbol, "impact_query", user, secrets.token_hex(16))
    repo_path = resolve_repository(user, repo_name)
    results = get_supervisor(user.id, repo_path.name).graph_agent.get_impact(symbol, max_hops=hops)
    return sanitize_data(_without_server_paths(results, repo_path))


@app.get("/graph/{symbol}", dependencies=[_query_limit])
def api_graph_neighborhood(
    symbol: str,
    repo_name: str,
    hops: int = Query(default=2, ge=1, le=5),
    user: User = Depends(get_current_user),
):
    """Get raw graph nodes and edges for visualization."""
    symbol = checked_input(symbol, "graph_query", user, secrets.token_hex(16))
    repo_path = resolve_repository(user, repo_name)
    store = get_supervisor(user.id, repo_path.name).graph_agent.graph_store
    return sanitize_data(
        _without_server_paths(store.get_neighborhood(symbol, max_hops=hops), repo_path)
    )


@app.post("/query", response_model=QueryResponse, dependencies=[_query_limit])
def api_query(request: QueryRequest, user: User = Depends(get_current_user)):
    """Natural language Q&A using the LangGraph Supervisor."""
    audit_session_id = secrets.token_hex(16)
    question = checked_input(request.question, "query", user, audit_session_id)
    repo_path = resolve_repository(user, request.repo_name, session_id=audit_session_id)
    try:
        state = get_supervisor(user.id, repo_path.name).run(
            question, audit_session_id=audit_session_id, repository_path=str(repo_path)
        )
    except Exception as error:
        logger.exception("Query failed.")
        raise HTTPException(
            status_code=500,
            detail=f"The request could not be completed ({type(error).__name__}).",
        ) from error
    if state.get("error"):
        raise HTTPException(status_code=500, detail=sanitize_output(state["error"]))
    return {
        "answer": sanitize_output(state.get("final_answer") or "No answer generated."),
        "requires_approval": state.get("requires_approval", False),
        "diff_data": state.get("diff_data"),
        "approval_id": state.get("approval_id"),
    }


@app.post("/create-pr", dependencies=[ratelimit.limit_by_user("create-pr", 10, 3_600)])
def api_create_pr(request: CreatePRRequest, user: User = Depends(get_current_user)):
    """Publish exactly the diff the user approved as a pull request."""
    audit_session_id = secrets.token_hex(16)

    def deny(status_code: int, reason: str, blocked_input: str, action="create_pull_request"):
        log_guardrail_denial(
            action, blocked_input, reason, user_id=user.id, session_id=audit_session_id
        )
        return HTTPException(status_code=status_code, detail=reason)

    if not is_publisher(user):
        raise deny(
            403,
            "Your account cannot publish pull requests. The server operator can allow it "
            "with PR_ALLOWED_EMAILS.",
            request.repo_name,
        )
    if not request.prompt.strip():
        raise deny(422, "PR description must contain 1 to 4,000 characters.", request.prompt)
    if contains_sensitive_data(request.prompt):
        raise deny(422, "PR description cannot contain credential-like values.", request.prompt)

    repo_path = resolve_repository(
        user, request.repo_name, action="create_pull_request", session_id=audit_session_id
    )
    staging_path = Path(f"{repo_path}{STAGING_SUFFIX}")
    if not staging_path.is_dir():
        raise HTTPException(status_code=400, detail="Staging sandbox not found. Cannot approve.")

    try:
        proposed_diff = staged_diff(staging_path)
        if not proposed_diff:
            raise deny(
                400,
                "There are no staged changes to approve.",
                request.repo_name,
                "approve_pull_request",
            )
        if diff_fingerprint(proposed_diff) != request.approval_id:
            raise deny(
                409,
                "The proposed changes are different from the ones you reviewed. "
                "Run the refactor again and review the new diff.",
                request.repo_name,
                "approve_pull_request",
            )
        if len(proposed_diff) > MAX_DIFF_CHARS or contains_sensitive_data(proposed_diff):
            raise deny(
                422,
                "The proposed changes exceed the safe output limit or contain "
                "credential-like values.",
                proposed_diff,
                "approve_pull_request",
            )

        changed_files = staged_files(staging_path)
        for rel_path in changed_files:
            source = validate_repository_path(staging_path, rel_path)
            destination = validate_repository_path(repo_path, rel_path)
            if not source.is_file():
                raise HTTPException(status_code=400, detail="Only regular files can be approved.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

        pull_request_url = create_pull_request(str(repo_path), request.prompt)
    except HTTPException:
        raise
    except GuardrailViolation as error:
        raise deny(422, str(error), request.repo_name, "approve_pull_request") from error
    except Exception as error:
        logger.exception("Could not create a pull request for %s.", repo_path)
        raise HTTPException(
            status_code=502,
            detail=sanitize_output(f"Could not create the pull request: {error}", 500),
        ) from error

    # The pull request exists from here on, so nothing below may report a failure.
    try:
        from codesense.cli import incremental_refresh_indexes

        agent = get_supervisor(user.id, repo_path.name)
        index_status = incremental_refresh_indexes(
            str(repo_path),
            vector_store=agent.search_agent.vector_store,
            graph_store=agent.graph_agent.graph_store,
            changed_files=changed_files,
        )
        remove_tree(staging_path)
    except Exception:
        logger.exception("Post-approval index refresh failed for %s.", repo_path)
        index_status = "Index refresh failed; clone the repository again to rebuild it."

    return {
        "status": "success",
        "message": f"Pull Request created: {pull_request_url}",
        "index_status": index_status,
    }


def start():
    """Entry point for the CLI to start the server."""
    uvicorn.run("codesense.api:app", host="127.0.0.1", port=8001)


if __name__ == "__main__":
    start()
