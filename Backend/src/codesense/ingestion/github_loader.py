import os
import re
import shutil
import stat
import uuid
from pathlib import Path

from github import Auth, Github

from codesense.git_utils import GitError, run_git

# Backend/repos/ (go up from ingestion/ -> codesense/ -> src/ -> Backend/)
REPOS_DIR = Path(__file__).resolve().parent.parent.parent.parent / "repos"
STAGING_SUFFIX = "_staging"
CLONE_TIMEOUT_SECONDS = 300
MAX_REPOSITORY_BYTES = 500 * 1024 * 1024
SOURCE_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java"}


class CloneError(ValueError):
    """A clone failed for a reason that is safe and useful to show the user."""


_GITHUB_URL = re.compile(
    r"https://(?:www\.)?github\.com/"
    r"([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})",
    re.IGNORECASE,
)


def is_valid_repository_name(name: object) -> bool:
    """Accept only names that map to one plain directory on every platform."""
    return (
        isinstance(name, str)
        and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", name) is not None
        and not name.startswith(".")
        and not name.endswith(".")
        and not name.lower().endswith(STAGING_SUFFIX)
        and not re.fullmatch(r"(?i)(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", name)
    )


def _split_github_url(url: str) -> tuple[str, str]:
    cleaned = url.strip().rstrip("/")
    if cleaned.lower().endswith(".git"):
        cleaned = cleaned[:-4]
    match = _GITHUB_URL.fullmatch(cleaned)
    if match is None or not is_valid_repository_name(match.group(2)):
        raise ValueError("Enter a repository URL such as https://github.com/owner/repository.")
    return match.group(1), match.group(2)


def parse_github_url(url: str) -> str:
    """Extract the repository name from a public GitHub HTTPS URL."""
    return _split_github_url(url)[1]


def canonical_github_url(url: str) -> str:
    owner, name = _split_github_url(url)
    return f"https://github.com/{owner}/{name}"


def _remove_readonly(func, path, _):
    """Error handler for shutil.rmtree on Windows (git marks files read-only)."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: str | Path) -> None:
    if Path(path).exists():
        shutil.rmtree(path, onerror=_remove_readonly)


def _directory_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        total += sum(os.lstat(os.path.join(root, name)).st_size for name in files)
    return total


def _with_optional_token(run, token: str | None):
    """Try anonymously; use the server's token only when one was authorized."""
    try:
        return run(None)
    except GitError:
        if not token:
            raise
        return run(token)


def _fresh_clone(url: str, local_path: Path, token: str | None) -> None:
    def clone(with_token):
        remove_tree(local_path)
        run_git(
            ["clone", "--depth", "1", "--no-tags", "-c", "core.symlinks=false", "--", url, str(local_path)],
            token=with_token,
            timeout=CLONE_TIMEOUT_SECONDS,
        )

    local_path.parent.mkdir(parents=True, exist_ok=True)
    _with_optional_token(clone, token)


def _update_clone(local_path: Path, token: str | None) -> list[str] | None:
    """Fast-forward an existing clone. Returns the changed files, or None for a full index."""
    old_head = run_git(["rev-parse", "HEAD"], local_path).strip()
    _with_optional_token(
        lambda with_token: run_git(
            ["fetch", "--depth", "1", "--no-tags", "origin"],
            local_path,
            token=with_token,
            timeout=CLONE_TIMEOUT_SECONDS,
        ),
        token,
    )
    # Discard local modifications, including an earlier unpublished refactor.
    run_git(["reset", "--hard", "origin/HEAD"], local_path)
    run_git(["clean", "-fd"], local_path)
    new_head = run_git(["rev-parse", "HEAD"], local_path).strip()
    if old_head == new_head:
        return None
    changed = run_git(["diff", "--name-only", "-z", old_head, new_head], local_path)
    return [name for name in changed.split("\0") if name]


def clone_repository(github_url: str, user_id: str = "default", token: str | None = None) -> dict:
    """
    Clone a GitHub repository into the local repos/ directory.
    Returns a dict with repo_name, local_path, and optionally changed_files.
    """
    url = canonical_github_url(github_url)
    repo_name = parse_github_url(url)
    local_path = REPOS_DIR / str(user_id) / repo_name
    changed_files = None

    updated = False
    if (local_path / ".git").is_dir():
        try:
            origin = canonical_github_url(run_git(["remote", "get-url", "origin"], local_path))
            # Two owners can have a repository with the same name.
            if origin.lower() == url.lower():
                changed_files = _update_clone(local_path, token)
                updated = True
        except (GitError, ValueError) as error:
            print(f"Could not update {repo_name}; cloning it again. {error}")
    if not updated:
        try:
            _fresh_clone(url, local_path, token)
        except GitError as error:
            remove_tree(local_path)
            if re.search(r"could not read Username|not found|Authentication failed", str(error), re.I):
                raise CloneError(
                    "This repository does not exist or is private. Private repositories are "
                    "available only to accounts the server operator has allowed."
                ) from error
            raise

    if _directory_bytes(local_path) > MAX_REPOSITORY_BYTES:
        remove_tree(local_path)
        raise CloneError("The repository is larger than CodeSense's 500 MB limit.")

    result = {
        "repo_name": repo_name,
        "local_path": str(local_path),
        "file_count": sum(
            1 for path in local_path.rglob("*") if path.suffix.lower() in SOURCE_EXTENSIONS
        ),
    }
    if changed_files is not None:
        result["changed_files"] = changed_files
    return result


def delete_repository(local_path: str) -> None:
    """Delete a cloned repository and its staging area managed by CodeSense."""
    repos_root = REPOS_DIR.resolve()
    target = Path(local_path).resolve()

    if target == repos_root or repos_root not in target.parents:
        raise ValueError("Only repositories inside the managed repos directory can be deleted.")

    remove_tree(target)
    remove_tree(f"{target}{STAGING_SUFFIX}")


def _identity_arguments(local_path: str) -> list[str]:
    try:
        run_git(["config", "user.email"], local_path)
        return []
    except GitError:
        return ["-c", "user.name=CodeSense", "-c", "user.email=bot@codesense.invalid"]


def create_pull_request(local_path: str, prompt: str) -> str:
    """Commit the approved change, push a branch, and create its GitHub PR."""
    token = os.getenv("GITHUB_TOKEN")
    if not token:
        raise RuntimeError("GITHUB_TOKEN environment variable is not set.")

    if not run_git(["status", "--porcelain"], local_path).strip():
        raise RuntimeError("There are no approved changes to commit.")

    owner, name = _split_github_url(run_git(["remote", "get-url", "origin"], local_path))
    github_repo = Github(auth=Auth.Token(token)).get_repo(f"{owner}/{name}")
    title = f"Refactor: {' '.join(prompt.split())[:80]}"

    start_head = run_git(["rev-parse", "HEAD"], local_path).strip()
    branch_name = f"codesense/refactor-{uuid.uuid4().hex[:12]}"
    run_git(["checkout", "-b", branch_name], local_path)
    try:
        run_git(["add", "--all"], local_path)
        run_git([*_identity_arguments(local_path), "commit", "-m", title], local_path)
        run_git(
            ["push", "--set-upstream", "origin", branch_name],
            local_path,
            token=token,
            timeout=CLONE_TIMEOUT_SECONDS,
        )
        pull_request = github_repo.create_pull(
            title=title,
            body=f"Automated refactor requested through CodeSense:\n\n{prompt}",
            head=branch_name,
            base=github_repo.default_branch,
        )
    except Exception:
        # Put the clone back so the same approval can be retried.
        run_git(["reset", "--hard", start_head], local_path)
        raise
    return pull_request.html_url
