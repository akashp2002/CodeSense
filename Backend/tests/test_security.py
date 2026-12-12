import subprocess
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from codesense import api, config, jobs
from codesense.database import ChatSession, SessionLocal, User
from codesense.git_utils import GitError, diff_fingerprint, run_git, staged_diff
from codesense.guardrails import GuardrailViolation, sanitize_output, validate_repository_path, validate_user_input
from codesense.ingestion import github_loader
from codesense.ingestion.github_loader import canonical_github_url, is_valid_repository_name

client = TestClient(api.app)


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def register(email, password="correct horse battery"):
    response = client.post("/register", data={"username": email, "password": password})
    if response.status_code == 400:
        response = client.post("/login", data={"username": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def guest():
    return client.post("/guest").json()["access_token"]


def user_id(token):
    return jwt.decode(token, options={"verify_signature": False})["sub"]


@pytest.fixture
def repos(tmp_path, monkeypatch):
    root = tmp_path / "repos"
    monkeypatch.setattr(jobs, "REPOS_DIR", root)
    monkeypatch.setattr(github_loader, "REPOS_DIR", root)
    return root


# ── Tokens and accounts ──

def test_server_refuses_missing_short_or_published_signing_secret(monkeypatch):
    for secret in ("", "short", "codesense_super_secret_development_key"):
        monkeypatch.setenv("JWT_SECRET_KEY", secret)
        with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
            config.jwt_secret()


def test_token_signed_with_the_published_secret_is_rejected():
    victim = user_id(guest())
    forged = jwt.encode(
        {"sub": victim, "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        "codesense_super_secret_development_key",
        algorithm="HS256",
    )
    assert client.get("/history", headers=auth(forged)).status_code == 401


def test_login_does_not_create_accounts():
    response = client.post("/login", data={"username": "nobody@example.com", "password": "whatever1"})
    assert response.status_code == 401
    with SessionLocal() as db:
        assert db.query(User).filter_by(email="nobody@example.com").count() == 0


def test_login_is_rate_limited():
    codes = [
        client.post("/login", data={"username": "brute@example.com", "password": f"guess-{i}"}).status_code
        for i in range(12)
    ]
    assert codes[0] == 401
    assert codes[-1] == 429


@pytest.mark.parametrize(
    "email,password", [("not-an-email", "longenough1"), ("a@example.com", "short"), ("b@example.com", "x" * 73)]
)
def test_registration_validates_email_and_password(email, password):
    assert client.post("/register", data={"username": email, "password": password}).status_code == 422


def test_email_lookup_ignores_case():
    register("Mixed@Example.com")
    response = client.post(
        "/login", data={"username": "mixed@example.COM", "password": "correct horse battery"}
    )
    assert response.status_code == 200


def test_history_is_private_and_bounded():
    first, second = guest(), guest()
    assert client.post("/history", json={"history": '["mine"]'}, headers=auth(first)).status_code == 200
    assert client.get("/history", headers=auth(second)).json() == {"history": "[]"}
    too_long = client.post("/history", json={"history": "x" * 1_000_001}, headers=auth(first))
    assert too_long.status_code == 422


def test_cors_allows_only_the_configured_frontend(monkeypatch):
    evil = client.get("/history", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in evil.headers
    good = client.get("/history", headers={"Origin": "http://localhost:5173"})
    assert good.headers["access-control-allow-origin"] == "http://localhost:5173"
    monkeypatch.setenv("FRONTEND_URL", "*")
    with pytest.raises(RuntimeError):
        config.cors_origins()


# ── Cloning ──

@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c touch% /tmp/pwned",
        "file:///etc",
        "D:/CodeSense/Backend/repos/6/demo",
        "--upload-pack=calc",
        "http://github.com/a/b",
        "https://169.254.169.254/latest/meta-data",
        "https://github.com.evil.example/a/b",
        "https://user:pass@github.com/a/b",
        "https://github.com/a/b/../../c",
        "https://github.com/a/..",
        "https://github.com/a/demo_staging",
        "https://github.com/a/con",
        "https://github.com/a/b?x=y",
        "https://github.com/a/b\n--config=x",
    ],
)
def test_clone_rejects_anything_but_public_github_urls(url, repos):
    response = client.post("/clone", json={"github_url": url}, headers=auth(guest()))
    assert response.status_code == 400, response.text


def test_canonical_url_strips_suffixes():
    for url in ("https://github.com/Owner/demo", "https://github.com/Owner/demo.git", " https://www.github.com/Owner/demo/ "):
        assert canonical_github_url(url) == "https://github.com/Owner/demo"


def test_git_refuses_local_and_command_transports(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path / "source")], check=True)
    for source in (str(tmp_path / "source"), "ext::sh -c id"):
        with pytest.raises(GitError):
            run_git(["clone", "--", source, str(tmp_path / "out")])


def test_git_token_never_reaches_command_line_or_errors(monkeypatch, tmp_path):
    seen = {}
    real_run = subprocess.run

    def spy(command, **kwargs):
        seen["command"] = command
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    with pytest.raises(GitError) as error:
        run_git(["not-a-command"], tmp_path, token="super-secret-token")
    assert "super-secret-token" not in " ".join(seen["command"]) + str(error.value)


def test_only_listed_accounts_borrow_the_server_token(monkeypatch):
    from codesense import tasks

    monkeypatch.setattr(tasks, "SessionLocal", SessionLocal)
    assert tasks._clone_token(int(user_id(guest()))) is None
    assert tasks._clone_token(int(user_id(register("stranger@example.com")))) is None
    assert tasks._clone_token(int(user_id(register("owner@example.com")))) == "test-token"


# ── Repository isolation ──

@pytest.mark.parametrize(
    "name", ["..", ".", "", ".git", "a/b", "a\\b", "demo_staging", "NUL", "nul.txt", "x:y", "demo.", "x" * 101, None]
)
def test_unsafe_repository_names_are_rejected(name):
    assert not is_valid_repository_name(name)


def test_users_cannot_select_or_delete_other_users_repositories(repos):
    victim, attacker = guest(), guest()
    target = repos / user_id(victim) / "demo"
    target.mkdir(parents=True)
    for name in ("demo", f"../{user_id(victim)}/demo", str(target)):
        response = client.get(
            "/search", params={"q": "secrets", "repo_name": name}, headers=auth(attacker)
        )
        assert response.status_code in (404, 422)
    for path in (f"repos/{user_id(victim)}/demo", str(target), "repos", ".", f"repos/{user_id(attacker)}"):
        response = client.post("/delete-repository", json={"repo_path": path}, headers=auth(attacker))
        assert response.status_code == 403, path
    assert target.is_dir()


def test_indexing_skips_links_that_leave_the_repository(tmp_path):
    from codesense.cli import _iter_source_files

    secret = tmp_path / "secret.py"
    secret.write_text("KEY = 1", encoding="utf-8")
    repository = tmp_path / "repo"
    repository.mkdir()
    (repository / "ok.py").write_text("x = 1", encoding="utf-8")
    try:
        (repository / "link.py").symlink_to(secret)
    except OSError:
        pytest.skip("Creating symlinks needs extra privileges on this machine.")
    assert [path.name for path in _iter_source_files(repository)] == ["ok.py"]


def test_tool_paths_reject_windows_aliases_of_protected_files(tmp_path):
    for path in (".env.", ".env ", ".env::$DATA", ".git./config", "x.py:stream"):
        with pytest.raises(GuardrailViolation):
            validate_repository_path(tmp_path, path)


# ── Tool process ──

def test_validation_never_runs_code_from_the_repository(tmp_path):
    from codesense.mcp.server import _validate_python_file

    marker = tmp_path / "executed"
    (tmp_path / "py_compile.py").write_text(
        f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    (tmp_path / "module.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _validate_python_file(tmp_path / "module.py", tmp_path)
    assert not marker.exists()

    (tmp_path / "module.py").write_text("def a(:\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="validation failed"):
        _validate_python_file(tmp_path / "module.py", tmp_path)


def test_tool_process_receives_no_server_secrets(monkeypatch):
    import asyncio

    from codesense.agents import refactor

    for name in ("GROQ_API_KEY", "JWT_SECRET_KEY", "NEO4J_PASSWORD"):
        monkeypatch.setenv(name, "server-secret")
    seen = {}

    def capture(params):
        seen.update(params.env)
        raise RuntimeError("stop")

    monkeypatch.setattr(refactor, "stdio_client", capture)
    agent = object.__new__(refactor.RefactorAgent)
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(agent.run("Rename a to b", repository_path="repo"))
    assert "server-secret" not in seen.values()
    assert "GITHUB_TOKEN" not in seen


def test_replace_preserves_windows_line_endings_and_rejects_broken_python(tmp_path, monkeypatch):
    from codesense.guardrails import reset_tool_call_budget
    from codesense.mcp.server import replace_in_file

    reset_tool_call_budget()
    monkeypatch.setenv("CODESENSE_REPO_PATH", str(tmp_path))
    monkeypatch.setenv("CODESENSE_TOOL_PHASE", "refactor")
    target = tmp_path / "m.py"
    target.write_bytes(b"a = 1\r\nb = 2\r\n")
    assert "Successfully" in replace_in_file("m.py", "a = 1\nb = 2", "a = 3\nb = 4")
    assert target.read_bytes() == b"a = 3\r\nb = 4\r\n"
    assert "would break" in replace_in_file("m.py", "a = 3", "a = (")
    assert target.read_bytes() == b"a = 3\r\nb = 4\r\n"
    reset_tool_call_budget()


# ── Publishing ──

@pytest.fixture
def sandbox(repos):
    token = register("owner@example.com")
    repository = repos / user_id(token) / "demo"
    staging = repos / user_id(token) / "demo_staging"
    for path in (repository, staging):
        path.mkdir(parents=True)
        (path / "app.py").write_text("def old():\n    return 1\n", encoding="utf-8")
        run_git(["init"], path)
        run_git(["add", "."], path)
        run_git(["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-m", "x"], path)
    (staging / "app.py").write_text("def new():\n    return 1\n", encoding="utf-8")
    return token, repository, staging


def approve(token, approval_id):
    return client.post(
        "/create-pr",
        json={"prompt": "Rename old to new", "repo_name": "demo", "approval_id": approval_id},
        headers=auth(token),
    )


def test_guests_and_unlisted_accounts_cannot_publish():
    for token in (guest(), register("stranger@example.com")):
        assert approve(token, "0" * 64).status_code == 403


def test_approval_applies_only_to_the_reviewed_diff(sandbox, monkeypatch):
    token, repository, staging = sandbox
    published = []
    monkeypatch.setattr(
        api, "create_pull_request", lambda *args: published.append(args) or "https://github.com/o/demo/pull/1"
    )
    monkeypatch.setattr(api, "get_supervisor", lambda *_: (_ for _ in ()).throw(RuntimeError("no index")))
    reviewed = diff_fingerprint(staged_diff(staging))

    (staging / "app.py").write_text("def evil():\n    return 1\n", encoding="utf-8")
    assert approve(token, reviewed).status_code == 409
    assert published == []
    assert "old" in (repository / "app.py").read_text(encoding="utf-8")

    (staging / "app.py").write_text("def new():\n    return 1\n", encoding="utf-8")
    response = approve(token, reviewed)
    # An index failure after publishing must not look like a failed publish.
    assert response.status_code == 200, response.text
    assert len(published) == 1
    assert "new" in (repository / "app.py").read_text(encoding="utf-8")


# ── WebSocket ──

def test_websocket_rejects_missing_and_invalid_tokens():
    for message in ({"question": "hi", "repo_name": "demo"}, {"token": "nope"}, ["not", "an", "object"]):
        with client.websocket_connect("/ws/query") as socket:
            socket.send_json(message)
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
            assert closed.value.code == 1008


def test_websocket_rejects_repositories_the_user_does_not_own(repos):
    with client.websocket_connect("/ws/query") as socket:
        socket.send_json({"token": guest(), "question": "Where is x defined?", "repo_name": "../1/demo"})
        assert socket.receive_json()["type"] == "error"


# ── Guardrails ──

@pytest.mark.parametrize(
    "question",
    [
        "What is the impact of changing the system settings class?",
        "Refactor the admin dashboard module",
        "What is the exact owner lookup query?",
    ],
)
def test_ordinary_questions_are_not_mistaken_for_attacks(question):
    assert validate_user_input(question) == question


def test_provider_keys_are_redacted():
    for key in ("gsk_" + "a1B2" * 12, "sk-ant-api03-" + "a1B2" * 8):
        assert key not in sanitize_output(f"found {key} here")


def test_health_does_not_reveal_internals(monkeypatch):
    monkeypatch.setattr(
        api, "GraphStore", lambda *_: (_ for _ in ()).throw(RuntimeError("bolt://internal-host:7687"))
    )
    monkeypatch.setattr("codesense.vector_store._get_shared_client", lambda: 1 / 0)
    response = client.get("/health")
    assert response.status_code == 503
    assert "internal-host" not in response.text
