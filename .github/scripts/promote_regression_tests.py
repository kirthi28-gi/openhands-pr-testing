"""Promote specific pending regression tests to approved status.

This script fetches a specific pending directory from the regression repository
based on source repository and PR number, validates metadata and test-file
hashes, then commits approved files to the repository's default branch.

Standard library only. No request bodies, tokens, or upstream response bodies
are ever logged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path


def read_json(path: Path) -> dict:
    """Read and parse a JSON file, returning empty dict on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def slugify_repo(repo: str) -> str:
    """Convert owner/name to a filesystem-safe slug."""
    return repo.replace("/", "__").replace("-", "_").lower()


def compute_file_hash(content: bytes) -> str:
    """Compute SHA256 hash of bytes."""
    return hashlib.sha256(content).hexdigest()


def find_pending_dir(regression_repo_dir: Path, source_repo: str, pr_number: str) -> Path | None:
    """Find the pending directory for a specific source repo and PR number."""
    slug = slugify_repo(source_repo)
    pending_dir = regression_repo_dir / "pending" / f"{slug}__pr-{pr_number}"
    if pending_dir.exists() and pending_dir.is_dir():
        return pending_dir
    return None


def validate_pending(pending_dir: Path) -> tuple[bool, str, dict]:
    """Validate pending directory metadata and test-file hashes."""
    metadata_path = pending_dir / "METADATA.json"
    if not metadata_path.exists():
        return False, "METADATA.json not found", {}

    metadata = read_json(metadata_path)
    if not metadata:
        return False, "METADATA.json is empty or invalid", {}

    # Check required fields
    required_fields = ["source_repository", "source_pr_number", "commit_sha", "test_files"]
    for field in required_fields:
        if field not in metadata:
            return False, f"Missing required field: {field}", metadata

    # Verify test file hashes
    tests_dir = pending_dir / "tests" / "generated"
    if not tests_dir.exists():
        return False, "tests/generated directory not found", metadata

    for test_file in metadata.get("test_files", []):
        file_name = test_file.get("name", "")
        expected_hash = test_file.get("hash", "")

        # Extract relative path from tests/generated/
        if file_name.startswith("tests/generated/"):
            rel_path = file_name[len("tests/generated/"):]
        else:
            rel_path = file_name

        file_path = tests_dir / rel_path
        if not file_path.exists():
            return False, f"Test file missing: {file_name}", metadata

        actual_hash = compute_file_hash(file_path.read_bytes())
        if actual_hash != expected_hash:
            return False, f"Hash mismatch for {file_name}", metadata

    return True, "Valid", metadata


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


def promote_pending(
    regression_repo_dir: Path,
    source_repo: str,
    pr_number: str,
) -> bool:
    """Promote a specific pending test directory to approved."""
    # Find the pending directory
    pending_dir = find_pending_dir(regression_repo_dir, source_repo, pr_number)
    if not pending_dir:
        print(f"No pending directory found for {source_repo} PR #{pr_number}")
        return False

    print(f"Found pending directory: {pending_dir}")

    # Validate metadata and hashes
    is_valid, message, metadata = validate_pending(pending_dir)
    if not is_valid:
        print(f"Validation failed: {message}")
        return False

    # The directory name matched, but the metadata must also identify the
    # same source repository and PR number before anything is promoted.
    if metadata.get("source_repository") != source_repo:
        print(
            "Validation failed: source_repository mismatch "
            f"({metadata.get('source_repository')!r} != {source_repo!r})"
        )
        return False
    if str(metadata.get("source_pr_number")) != str(pr_number):
        print(
            "Validation failed: source_pr_number mismatch "
            f"({metadata.get('source_pr_number')!r} != {pr_number!r})"
        )
        return False

    print(f"Validation passed: {message}")

    ensure_git_identity(regression_repo_dir)

    # Check if already promoted
    if metadata.get("promoted", False):
        print("Already promoted; skipping (idempotent).")
        return True

    # Generate approved directory name (same as pending but under approved/)
    slug = slugify_repo(source_repo)
    approved_dir_name = f"{slug}__pr-{pr_number}"
    approved_dir = regression_repo_dir / "approved" / approved_dir_name

    # Idempotency: check if approved directory already exists with same content
    if approved_dir.exists():
        print(f"Approved directory already exists: {approved_dir}")
        # Check if it's the same content
        existing_metadata = read_json(approved_dir / "METADATA.json")
        if existing_metadata.get("commit_sha") == metadata.get("commit_sha"):
            print("Same content already approved; skipping.")
            # Mark pending as promoted
            metadata["promoted"] = True
            (pending_dir / "METADATA.json").write_text(
                json.dumps(metadata, indent=2), encoding="utf-8"
            )
            run_git_command(["add", str(pending_dir.relative_to(regression_repo_dir))], cwd=regression_repo_dir)
            run_git_command(
                ["commit", "-m", f"Mark pending tests as promoted for {source_repo} PR #{pr_number}"],
                cwd=regression_repo_dir,
            )
            run_git_command(["push", "origin", "HEAD"], cwd=regression_repo_dir)
            return True
        else:
            print("Different content found in approved directory; refusing to overwrite.")
            return False

    # Copy pending to approved
    approved_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(pending_dir, approved_dir)

    # Mark as promoted in metadata
    metadata["promoted"] = True
    metadata["promotion_timestamp"] = subprocess.run(
        ["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"],
        capture_output=True, text=True
    ).stdout.strip()
    (approved_dir / "METADATA.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )

    # Also update pending metadata to mark as promoted
    (pending_dir / "METADATA.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )

    # Stage and commit approved files
    approved_rel = str(approved_dir.relative_to(regression_repo_dir))
    pending_rel = str(pending_dir.relative_to(regression_repo_dir))

    run_git_command(["add", approved_rel, pending_rel], cwd=regression_repo_dir)

    commit_msg = (
        f"Promote regression tests for {source_repo} PR #{pr_number} "
        f"(commit {metadata.get('commit_sha', 'unknown')})"
    )
    run_git_command(["commit", "-m", commit_msg], cwd=regression_repo_dir)

    # Push to origin
    run_git_command(["push", "origin", "HEAD"], cwd=regression_repo_dir)

    print(f"Successfully promoted {source_repo} PR #{pr_number} to {approved_dir_name}")
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Promote specific pending regression tests to approved"
    )
    parser.add_argument(
        "--source-repo",
        required=True,
        help="Source repository owner/name (e.g., openhands/openhands-pr-testing)",
    )
    parser.add_argument(
        "--pr-number",
        required=True,
        help="Pull request number",
    )
    parser.add_argument(
        "--regression-repo-dir",
        required=True,
        help="Local checkout path of the regression repository",
    )
    args = parser.parse_args()

    regression_repo_dir = Path(args.regression_repo_dir).resolve()

    if not regression_repo_dir.exists():
        print(f"ERROR: Regression repository directory not found: {regression_repo_dir}")
        sys.exit(1)

    if not (regression_repo_dir / ".git").exists():
        print(f"ERROR: Not a Git repository: {regression_repo_dir}")
        sys.exit(1)

    try:
        success = promote_pending(
            regression_repo_dir=regression_repo_dir,
            source_repo=args.source_repo,
            pr_number=args.pr_number,
        )
        if not success:
            print("Promotion failed.")
            sys.exit(1)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
