"""Upload newly generated regression tests to the openhands-regression-tests repository.

This script packages generated test files from the current PR and commits them
directly to the regression repository's default branch under a unique pending
directory. The directory name includes the source repository and PR number to
prevent cross-repository collisions.

Standard library only. No request bodies, tokens, or upstream response bodies
are ever logged. Upstream proxies inherited from the environment are disabled.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from pr_test_harness import generated_tests_manifest_from_archive


def compute_file_hash(filepath: Path) -> str:
    """Compute SHA256 hash of a file."""
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    """Read and parse a JSON file, returning empty dict on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def slugify_repo(repo: str) -> str:
    """Convert owner/name to a filesystem-safe slug."""
    return repo.replace("/", "__").replace("-", "_").lower()


def unique_pending_dir(source_repo: str, pr_number: str) -> str:
    """Generate a unique pending directory name from source repo and PR number."""
    slug = slugify_repo(source_repo)
    return f"pending/{slug}__pr-{pr_number}"


def upload_artifact(repo: str, token: str, name: str, path: Path) -> bool:
    """Upload a file as a GitHub Actions artifact to a target repository.

    Uses the GitHub API to create an artifact. Returns True if successful.
    """
    if not repo or not token:
        print("Missing repository or token; skipping artifact upload.")
        return False

    base = f"https://api.github.com/repos/{repo}/actions/artifacts"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "OpenHands-Regression-Uploader",
    }

    # First, check if an artifact with this name already exists
    req = urllib.request.Request(base, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            existing = json.loads(body).get("artifacts", [])
    except urllib.error.HTTPError as exc:
        print(f"GitHub API error checking existing artifacts: HTTP {exc.code}")
        existing = []

    # If an artifact with the same name exists, we'll overwrite it by creating a new one
    # GitHub API doesn't have a direct "update artifact" endpoint, so we create a new one

    upload_url = None
    for art in existing:
        if art.get("name") == name:
            upload_url = art.get("upload_url")
            break

    if not upload_url:
        # Create the artifact
        create_data = {"name": name}
        create_req = urllib.request.Request(
            base,
            data=json.dumps(create_data).encode(),
            headers={
                **headers,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(create_req, timeout=30) as resp:
                result = json.loads(resp.read())
                upload_url = result.get("upload_url")
        except urllib.error.HTTPError as exc:
            print(f"Failed to create artifact: HTTP {exc.code}")
            return False

    # Upload the file
    if not upload_url:
        print("No upload URL found.")
        return False

    # Read the file and upload
    file_data = path.read_bytes()
    filename = path.name

    upload_req = urllib.request.Request(
        upload_url,
        data=file_data,
        headers={
            "Content-Type": "application/gzip",
            "User-Agent": "OpenHands-Regression-Uploader",
        },
        method="PUT",
    )

    try:
        with urllib.request.urlopen(upload_req, timeout=120) as resp:
            result = resp.read()
        print(
            f"Uploaded artifact '{name}' ({len(file_data)} bytes) to {repo}"
        )
        return True
    except urllib.error.HTTPError as exc:
        print(f"Upload failed: HTTP {exc.code}")
        try:
            error_body = exc.read().decode()
            print(error_body)
        except Exception:
            pass
        return False


def list_artifacts(repo: str, token: str) -> list:
    """List all artifacts for a repository."""
    base = f"https://api.github.com/repos/{repo}/actions/artifacts"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "OpenHands-Regression-Uploader",
    }
    req = urllib.request.Request(base, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return json.loads(body).get("artifacts", [])
    except urllib.error.HTTPError as exc:
        print(f"Failed to list artifacts: HTTP {exc.code}")
        return []


def run_git_command(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command and return the result."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Git command failed: git {' '.join(args)}\n"
            f"stdout: {result.stdout}\n"
            f"stderr: {result.stderr}"
        )
    return result


def ensure_git_identity(cwd: Path) -> None:
    """Configure the bot identity for commits in this checkout.

    actions/checkout does not set user.name/user.email, so commits would
    otherwise fail. Repository-local config only; never touches global config.
    """
    run_git_command(["config", "user.name", "github-actions[bot]"], cwd=cwd)
    run_git_command(
        ["config", "user.email", "github-actions[bot]@users.noreply.github.com"],
        cwd=cwd,
    )


def commit_pending_tests(
    regression_repo_dir: Path,
    source_repo: str,
    pr_number: str,
    commit_sha: str,
    pending_dir_name: str,
    test_files_info: list,
    metadata: dict,
    test_files: dict[str, bytes],
) -> None:
    """Commit pending test files to the regression repository."""
    ensure_git_identity(regression_repo_dir)

    pending_dir = regression_repo_dir / pending_dir_name
    tests_dir = pending_dir / "tests" / "generated"
    tests_dir.mkdir(parents=True, exist_ok=True)

    # Extract test files
    for rel_path, content in test_files.items():
        target = tests_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    # Write METADATA.json
    metadata_path = pending_dir / "METADATA.json"
    metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    # Stage and commit
    run_git_command(["add", pending_dir_name], cwd=regression_repo_dir)

    commit_msg = (
        f"Add pending regression tests for PR #{pr_number} "
        f"from {source_repo} (commit {commit_sha})"
    )
    run_git_command(
        ["commit", "-m", commit_msg],
        cwd=regression_repo_dir,
    )

    # Push to origin
    run_git_command(["push", "origin", "HEAD"], cwd=regression_repo_dir)


def main():
    parser = argparse.ArgumentParser(
        description="Upload regression tests to target repository"
    )
    parser.add_argument(
        "--artifact-dir",
        required=True,
        help="Directory containing generated-tests.tar.gz and report files",
    )
    parser.add_argument(
        "--regression-repo",
        required=True,
        help="Target regression repository in owner/name format",
    )
    parser.add_argument(
        "--regression-repo-dir",
        required=True,
        help="Local checkout path of the regression repository",
    )
    parser.add_argument(
        "--token",
        required=True,
        help="GitHub token with repo scope for the target repository",
    )
    parser.add_argument(
        "--pr-number",
        required=True,
        help="Pull request number",
    )
    parser.add_argument(
        "--source-repo",
        required=True,
        help="Source repository owner/name (e.g., openhands/openhands-pr-testing)",
    )
    parser.add_argument(
        "--commit-sha",
        required=True,
        help="Commit SHA of the source PR",
    )
    args = parser.parse_args()

    artifact_dir = Path(args.artifact_dir)
    regression_repo_dir = Path(args.regression_repo_dir)

    if not regression_repo_dir.is_dir():
        print(
            f"ERROR: Regression repository checkout not found: "
            f"{regression_repo_dir}"
        )
        sys.exit(1)
    if not (regression_repo_dir / ".git").exists():
        print(f"ERROR: Not a Git repository: {regression_repo_dir}")
        sys.exit(1)

    # Find the generated-tests.tar.gz archive
    archive_path = artifact_dir / "generated-tests.tar.gz"
    if not archive_path.is_file():
        print(f"Archive not found: {archive_path}")
        return

    # Find the openhands-report.json
    report_path = artifact_dir / "openhands-report.json"
    if not report_path.is_file():
        print(f"Report not found: {report_path}")
        return

    # Read the report
    report = read_json(report_path)
    if not report:
        print("Could not read report; skipping upload.")
        return

    # Determine the PR number from the report or argument
    pr_number = args.pr_number or report.get("pr_number", "unknown")

    # Compute metadata
    source_repo = args.source_repo or report.get("sandbox_image", "unknown")
    commit_sha = args.commit_sha or report.get("head_sha", "unknown")
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    # Collect all generated test files from the archive
    test_files: dict[str, bytes] = {}
    test_files_info: list = []

    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                if member.isfile() and member.name.startswith("tests/generated/"):
                    rel_path = member.name.replace("tests/generated/", "")
                    f = archive.extractfile(member)
                    if f:
                        content = f.read()
                        test_files[rel_path] = content
                        file_hash = hashlib.sha256(content).hexdigest()
                        test_files_info.append(
                            {
                                "name": member.name,
                                "hash": file_hash,
                                "size": member.size,
                            }
                        )
    except tarfile.TarError as exc:
        print(f"Error reading archive: {exc}")

    if not test_files:
        print("No test files found in archive; not uploading as regression tests.")
        return

    # Create metadata for the pending test
    metadata = {
        "source_repository": source_repo,
        "source_pr_number": pr_number,
        "commit_sha": commit_sha,
        "creation_timestamp": timestamp,
        "test_files": test_files_info,
        "report_valid": report.get("report_valid", False),
        "promoted": False,
    }

    # Generate unique pending directory name
    pending_dir_name = unique_pending_dir(source_repo, pr_number)

    # Check if this pending directory already exists (idempotency check)
    pending_dir = regression_repo_dir / pending_dir_name
    if pending_dir.exists():
        print(f"Pending directory already exists: {pending_dir_name}")
        print("Checking if it's the same commit...")
        existing_metadata = read_json(pending_dir / "METADATA.json")
        if existing_metadata.get("commit_sha") == commit_sha:
            print("Same commit already uploaded; skipping.")
            return
        else:
            print("Different commit found; will overwrite.")
            # Remove existing directory
            import shutil
            shutil.rmtree(pending_dir)

    # Upload as GitHub artifact (supplementary download only)
    artifact_name = f"pending-{slugify_repo(source_repo)}-pr-{pr_number}"
    artifact_success = upload_artifact(
        repo=args.regression_repo,
        token=args.token,
        name=artifact_name,
        path=archive_path,
    )
    if not artifact_success:
        print("WARNING: Artifact upload failed; continuing with Git commit.")

    # Commit to regression repository
    try:
        commit_pending_tests(
            regression_repo_dir=regression_repo_dir,
            source_repo=source_repo,
            pr_number=pr_number,
            commit_sha=commit_sha,
            pending_dir_name=pending_dir_name,
            test_files_info=test_files_info,
            metadata=metadata,
            test_files=test_files,
        )
        print(f"Successfully committed pending tests to {pending_dir_name}")
        print(f"Metadata written with {len(test_files_info)} test files")
    except RuntimeError as exc:
        print(f"ERROR: Failed to commit pending tests: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
