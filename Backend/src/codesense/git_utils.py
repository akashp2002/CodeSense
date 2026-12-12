"""Run git against untrusted repositories with the host's access stripped out."""
import base64
import hashlib
import os
import subprocess
from pathlib import Path

# "https" only: no ext:: (runs commands), file:// (reads local disks), ssh or http.
ALLOWED_PROTOCOLS = "https"

_SAFE_CONFIG = (
    "credential.helper=",  # never lend the host's saved GitHub login to a user
    "core.symlinks=false",  # a symlink in a repo must not reach files outside it
    f"core.hooksPath={os.devnull}",
    "core.fsmonitor=false",
    "core.quotePath=false",
    "filter.lfs.smudge=",  # .lfsconfig may point LFS downloads at any URL
    "filter.lfs.process=",
    "filter.lfs.required=false",
    "http.lowSpeedLimit=1000",
    "http.lowSpeedTime=30",
)


class GitError(RuntimeError):
    """A git command failed. The message never contains credentials."""


def run_git(
    args: list[str],
    cwd: str | Path | None = None,
    *,
    token: str | None = None,
    timeout: int = 60,
) -> str:
    command = ["git", "--no-pager"]
    for setting in _SAFE_CONFIG:
        command += ["-c", setting]
    command += args

    env = {
        **os.environ,
        "GIT_ALLOW_PROTOCOL": ALLOWED_PROTOCOLS,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
    }
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    if token:
        # Passed by environment so it reaches neither argv nor .git/config.
        credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
            GIT_CONFIG_VALUE_0=f"Authorization: Basic {credentials}",
        )

    try:
        result = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise GitError(f"git {args[0]} timed out after {timeout} seconds.") from error
    if result.returncode:
        raise GitError(f"git {args[0]} failed: {result.stderr.strip()[-500:]}")
    return result.stdout


def staged_diff(staging_path: str | Path) -> str:
    """The exact text a user is asked to approve for a sandbox."""
    return run_git(["diff", "--no-ext-diff", "--no-textconv"], staging_path).strip()


def staged_files(staging_path: str | Path) -> list[str]:
    # NUL-separated so unusual file names survive intact.
    return [name for name in run_git(["diff", "--name-only", "-z"], staging_path).split("\0") if name]


def diff_fingerprint(diff: str) -> str:
    """Identify a reviewed diff so approval cannot apply to a different one."""
    return hashlib.sha256(diff.encode("utf-8")).hexdigest()
