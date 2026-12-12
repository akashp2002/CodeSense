"""Point every test at throwaway settings before any codesense module loads."""
import os
import tempfile
from pathlib import Path

import pytest

os.environ["JWT_SECRET_KEY"] = "test-only-secret-that-is-long-enough-0123456789"
os.environ["CODESENSE_DATABASE_URL"] = (
    f"sqlite:///{Path(tempfile.mkdtemp(prefix='codesense-tests-')) / 'test.db'}"
)
os.environ["FRONTEND_URL"] = "http://localhost:5173"
os.environ["PR_ALLOWED_EMAILS"] = "owner@example.com"
os.environ["GITHUB_TOKEN"] = "test-token"


@pytest.fixture(autouse=True)
def _fresh_limits():
    from codesense import ratelimit
    from codesense.guardrails import reset_tool_call_budget

    ratelimit.reset()
    reset_tool_call_budget()
    yield
