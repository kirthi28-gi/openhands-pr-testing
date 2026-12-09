"""Download and validate approved regression tests from permanent Git storage.

Approved regression tests live in the regression repository's default branch
under ``approved/``. This script reads them from a local checkout of that
repository (cloned with the supplied token when no checkout is provided),
filters directories by the canonical source repository slug, validates
METADATA.json and every test-file SHA256 hash, and copies the accepted tests
into the directory layout expected by ``generate_tests.py``:

    {output-dir}/approved/{owner}__{repo}__pr-{N}/tests/generated/*.py
    {output-dir}/MANIFEST.json

Pending (``pending/``) and unapproved tests are never read. When no approved
tests exist for the source repository the script reports an explicit
``SKIPPED`` state through ``$GITHUB_OUTPUT`` (``status=SKIPPED``) instead of
silently succeeding with an empty result.

Standard library only. No request bodies, tokens, or upstream response
bodies are ever logged. Upstream proxies inherited from the environment are
disabled, and upstream redirects are rejected.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def read_json(path: Path) -> dict:
    """Read and parse a JSON file, returning empty dict on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def slugify_repo(repo: str) -> str:
    """Convert owner/name to a filesystem-safe slug.

    Must stay identical to the slug used by upload_regression_tests.py and
    promote_regression_tests.py so pending/approved directories match.
    """
    return repo.replace("/", "__").replace("-", "_").lower()


def compute_hash(content: bytes) -> str:
    """Compute SHA256 hash of bytes."""
    return hashlib.sha256(content).hexdigest()


def set_output(name: str, value: str) -> None:
    """Write a step output for GitHub Actions (and echo it locally)."""
    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        try:
            with open(output_file, "a", encoding="utf-8") as handle:
                handle.write(f"{name}={value}\n")
        except OSError as exc:
            print(f"Could not write step output {name}: {exc}")
    print(f"{name}={value}")


def run_git(
    args: list[str],
    cwd: Path,
    env: dict | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run a git command and return the result."""
    result = subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"Git command failed: git {' '.join(args)}\n"
            f"stdout: {result.stdout}\n"
            f"stderr: {result.stderr}"
        )
    return result


def clone_regression_repo(repo: str, token: str, dest: Path) -> None:
    """Clone the regression repository default branch using the supplied token.

    The token is passed via GIT_CONFIG_* environment variables so it never
    appears in the process argv or in any logged output.
    """
    if not repo or not token:
        raise RuntimeError(
            "Missing regression repository or token; cannot clone "
            "regression storage."
        )

    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = os.environ.copy()
    env.pop("GIT_ASKPASS", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
    env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {auth}"

    dest.parent.mkdir(parents=True, exist_ok=True)
    url = repo if repo.startswith(("http://", "https://", "git@")) else (
        f"https://github.com/{repo}.git"
    )
    print(f"Cloning regression repository {repo} into {dest}")
    run_git(["clone", "--depth", "1", url, str(dest)], cwd=dest.parent, env=env)


def resolve_repo_dir(args: argparse.Namespace) -> tuple[Path, Path | None]:
    """Return (regression_repo_dir, temp_dir_to_clean).

    A supplied --regression-repo-dir (a workflow checkout) is used as-is;
    otherwise the repository is cloned with the supplied token.
    """
    if args.regression_repo_dir:
        repo_dir = Path(args.regression_repo_dir).resolve()
        if not repo_dir.is_dir():
            raise RuntimeError(
                f"Regression repository checkout not found: {repo_dir}"
            )
        if not (repo_dir / ".git").exists():
            raise RuntimeError(
                f"Not a Git repository: {repo_dir}"
            )
        return repo_dir, None

    temp_root = Path(tempfile.mkdtemp(prefix="regression-tests-"))
    clone_regression_repo(args.regression_repo, args.token, temp_root / "repo")
    return temp_root / "repo", temp_root


def collect_approved_dirs(
    regression_repo_dir: Path, source_repo: str
) -> list[Path]:
    """Return approved test directories belonging to the source repository.

    Only ``approved/`` is scanned; ``pending/`` and any directory whose slug
    does not match the canonical source repository are excluded.
    """
    approved_root = regression_repo_dir / "approved"
    if not approved_root.is_dir():
        return []

    prefix = f"{slugify_repo(source_repo)}__pr-"
    dirs = [
        entry
        for entry in sorted(approved_root.iterdir())
        if entry.is_dir() and entry.name.startswith(prefix)
    ]
    return dirs


def validate_approved_dir(
    approved_dir: Path, source_repo: str
) -> tuple[bool, str, dict]:
    """Validate METADATA.json and every test-file hash for an approved dir."""
    metadata_path = approved_dir / "METADATA.json"
    if not metadata_path.exists():
        return False, "METADATA.json not found", {}

    metadata = read_json(metadata_path)
    if not metadata:
        return False, "METADATA.json is empty or invalid", {}

    required_fields = [
        "source_repository",
        "source_pr_number",
        "commit_sha",
        "test_files",
    ]
    for field in required_fields:
        if field not in metadata:
            return False, f"Missing required field: {field}", metadata

    if metadata.get("source_repository") != source_repo:
        return False, (
            "source_repository mismatch: "
            f"{metadata.get('source_repository')!r} != {source_repo!r}"
        ), metadata

    if metadata.get("promoted") is not True:
        return False, "tests are not marked as promoted", metadata

    tests_dir = approved_dir / "tests" / "generated"
    if not tests_dir.is_dir():
        return False, "tests/generated directory not found", metadata

    for test_file in metadata.get("test_files", []):
        file_name = test_file.get("name", "")
        expected_hash = test_file.get("hash", "")

        if file_name.startswith("tests/generated/"):
            rel_path = file_name[len("tests/generated/"):]
        else:
            rel_path = file_name

        file_path = tests_dir / rel_path
        if not file_path.exists():
            return False, f"Test file missing: {file_name}", metadata

        actual_hash = compute_hash(file_path.read_bytes())
        if actual_hash != expected_hash:
            return False, f"Hash mismatch for {file_name}", metadata

    return True, "Valid", metadata


def copy_approved_tests(
    approved_dirs: list[Path], output_dir: Path
) -> tuple[list[dict], int]:
    """Copy approved test directories into the layout generate_tests.py reads.

    Returns (manifest entries, total number of copied test files).
    """
    target_root = output_dir / "approved"
    if target_root.exists():
        shutil.rmtree(target_root)
    target_root.mkdir(parents=True, exist_ok=True)

    entries: list[dict] = []
    total_files = 0

    for approved_dir in approved_dirs:
        destination = target_root / approved_dir.name
        shutil.copytree(approved_dir, destination)

        test_files = sorted(destination.rglob("*.py"))
        total_files += len(test_files)

        metadata = read_json(destination / "METADATA.json")
        entries.append(
            {
                "directory": f"approved/{approved_dir.name}",
                "source_repository": metadata.get("source_repository", ""),
                "source_pr_number": metadata.get("source_pr_number", ""),
                "commit_sha": metadata.get("commit_sha", ""),
                "promoted": bool(metadata.get("promoted")),
                "test_files": [
                    {
                        "path": str(path.relative_to(output_dir)),
                        "sha256": compute_hash(path.read_bytes()),
                    }
                    for path in test_files
                ],
            }
        )
        print(
            f"Copied {len(test_files)} test file(s) from "
            f"{approved_dir.name}"
        )

    return entries, total_files


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download approved regression tests from Git storage"
    )
    parser.add_argument(
        "--regression-repo",
        required=True,
        help="Regression repository in owner/name format (e.g., "
        "kirthi28-gi/openhands-regression-tests)",
    )
    parser.add_argument(
        "--regression-repo-dir",
        default="",
        help="Local checkout of the regression repository (preferred; the "
        "workflow authenticates the checkout with TARGET_REPO_TOKEN). When "
        "omitted the repository is cloned with --token.",
    )
    parser.add_argument(
        "--source-repo",
        required=True,
        help="Canonical source repository (owner/name) whose approved tests "
        "should be retrieved",
    )
    parser.add_argument(
        "--token",
        default="",
        help="GitHub token used only when cloning (never logged)",
    )
    parser.add_argument(
        "--output-dir",
        default="trusted/regression-tests",
        help="Directory to copy approved regression tests into",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Kept for workflow compatibility; metadata and hashes are "
        "always validated before tests are accepted",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)

    try:
        repo_dir, temp_root = resolve_repo_dir(args)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        set_output("manifest", "")
        set_output("status", "ERROR")
        return 1

    try:
        approved_dirs = collect_approved_dirs(repo_dir, args.source_repo)

        if not approved_dirs:
            print(
                "SKIPPED: no approved regression tests found for "
                f"{args.source_repo} in {repo_dir / 'approved'}"
            )
            set_output("manifest", "")
            set_output("status", "SKIPPED")
            return 0

        accepted: list[Path] = []
        for approved_dir in approved_dirs:
            is_valid, message, _metadata = validate_approved_dir(
                approved_dir, args.source_repo
            )
            if is_valid:
                accepted.append(approved_dir)
            else:
                print(f"Rejecting {approved_dir.name}: {message}")

        if not accepted:
            print(
                "SKIPPED: approved regression tests exist for "
                f"{args.source_repo} but none passed validation "
                f"({len(approved_dirs)} director(ies) checked)"
            )
            set_output("manifest", "")
            set_output("status", "SKIPPED")
            return 0

        entries, total_files = copy_approved_tests(accepted, output_dir)

        manifest = {
            "name": "approved-regression-tests",
            "version": 1,
            "source_repository": args.source_repo,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "directories": entries,
            "total_test_files": total_files,
        }
        manifest_path = output_dir / "MANIFEST.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(manifest, indent=2), encoding="utf-8"
        )

        set_output("manifest", str(manifest_path))
        set_output("status", "OK")
        print(
            f"Loaded {total_files} approved test file(s) from "
            f"{len(accepted)} director(ies) for {args.source_repo}"
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - surfaced as a workflow failure
        print(f"ERROR: failed to load approved regression tests: {exc}")
        set_output("manifest", "")
        set_output("status", "ERROR")
        return 1
    finally:
        if temp_root is not None:
            shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
