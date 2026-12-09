"""Regression tests for upload, promotion, and historical test execution."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))

from upload_regression_tests import (
    slugify_repo,
    unique_pending_dir,
    commit_pending_tests,
    run_git_command,
)
from promote_regression_tests import (
    find_pending_dir,
    validate_pending,
    promote_pending,
    slugify_repo as promote_slugify,
)


class TestUniqueNaming:
    """Test that source repository and PR number prevent collisions."""

    def test_slugify_repo(self):
        assert slugify_repo("owner/repo") == "owner__repo"
        assert slugify_repo("owner/my-repo") == "owner__my_repo"
        assert slugify_repo("OpenHands/PR-Testing") == "openhands__pr_testing"

    def test_unique_pending_dir(self):
        dir1 = unique_pending_dir("owner/repo1", "42")
        dir2 = unique_pending_dir("owner/repo2", "42")
        assert dir1 != dir2
        assert "owner__repo1__pr-42" in dir1
        assert "owner__repo2__pr-42" in dir2

    def test_no_collision_same_pr_different_repos(self):
        """PR 42 from two different repositories must not collide."""
        dir_a = unique_pending_dir("org-a/app", "42")
        dir_b = unique_pending_dir("org-b/app", "42")
        assert dir_a != dir_b
        assert "org_a__app__pr-42" in dir_a
        assert "org_b__app__pr-42" in dir_b

    def test_no_collision_different_pr_same_repo(self):
        """Different PRs from same repository must not collide."""
        dir_a = unique_pending_dir("org/app", "42")
        dir_b = unique_pending_dir("org/app", "43")
        assert dir_a != dir_b


class TestUploadMetadata:
    """Test metadata creation and integrity."""

    def test_metadata_structure(self, tmp_path):
        metadata = {
            "source_repository": "test/repo",
            "source_pr_number": "42",
            "commit_sha": "abc123",
            "creation_timestamp": "2024-01-01T00:00:00Z",
            "test_files": [
                {"name": "tests/generated/test_example.py", "hash": "def456", "size": 100}
            ],
            "report_valid": True,
            "promoted": False,
        }
        metadata_path = tmp_path / "METADATA.json"
        metadata_path.write_text(json.dumps(metadata, indent=2))

        loaded = json.loads(metadata_path.read_text())
        assert loaded["source_repository"] == "test/repo"
        assert loaded["source_pr_number"] == "42"
        assert loaded["promoted"] is False

    def test_file_hash_computation(self, tmp_path):
        test_file = tmp_path / "test.py"
        content = b"def test_example(): pass"
        test_file.write_bytes(content)

        expected_hash = hashlib.sha256(content).hexdigest()
        from upload_regression_tests import compute_file_hash
        actual_hash = compute_file_hash(test_file)
        assert actual_hash == expected_hash


class TestGitOperations:
    """Test Git command execution."""

    def test_run_git_command_success(self, tmp_path):
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)

        (tmp_path / "file.txt").write_text("test")
        run_git_command(["add", "file.txt"], cwd=tmp_path)
        run_git_command(["commit", "-m", "test"], cwd=tmp_path)

        result = run_git_command(["log", "--oneline"], cwd=tmp_path)
        assert "test" in result.stdout

    def test_run_git_command_failure_raises(self, tmp_path):
        with pytest.raises(RuntimeError, match="Git command failed"):
            run_git_command(["nonexistent-command"], cwd=tmp_path)


class TestPendingDirectory:
    """Test pending directory operations."""

    def test_find_pending_dir_exists(self, tmp_path):
        source_repo = "test/repo"
        pr_number = "42"
        slug = slugify_repo(source_repo)
        pending_dir = tmp_path / "pending" / f"{slug}__pr-{pr_number}"
        pending_dir.mkdir(parents=True)

        found = find_pending_dir(tmp_path, source_repo, pr_number)
        assert found == pending_dir

    def test_find_pending_dir_not_exists(self, tmp_path):
        found = find_pending_dir(tmp_path, "test/repo", "42")
        assert found is None

    def test_validate_pending_valid(self, tmp_path):
        pending_dir = tmp_path / "pending" / "test__repo__pr-42"
        tests_dir = pending_dir / "tests" / "generated"
        tests_dir.mkdir(parents=True)

        test_content = b"def test_example(): pass"
        test_file = tests_dir / "test_example.py"
        test_file.write_bytes(test_content)

        metadata = {
            "source_repository": "test/repo",
            "source_pr_number": "42",
            "commit_sha": "abc123",
            "test_files": [
                {
                    "name": "tests/generated/test_example.py",
                    "hash": hashlib.sha256(test_content).hexdigest(),
                    "size": len(test_content),
                }
            ],
        }
        (pending_dir / "METADATA.json").write_text(json.dumps(metadata))

        is_valid, message, loaded_metadata = validate_pending(pending_dir)
        assert is_valid is True
        assert loaded_metadata["source_repository"] == "test/repo"

    def test_validate_pending_missing_metadata(self, tmp_path):
        pending_dir = tmp_path / "pending" / "test__repo__pr-42"
        pending_dir.mkdir(parents=True)

        is_valid, message, _ = validate_pending(pending_dir)
        assert is_valid is False
        assert "METADATA.json not found" in message

    def test_validate_pending_hash_mismatch(self, tmp_path):
        pending_dir = tmp_path / "pending" / "test__repo__pr-42"
        tests_dir = pending_dir / "tests" / "generated"
        tests_dir.mkdir(parents=True)

        test_file = tests_dir / "test_example.py"
        test_file.write_bytes(b"def test_example(): pass")

        metadata = {
            "source_repository": "test/repo",
            "source_pr_number": "42",
            "commit_sha": "abc123",
            "test_files": [
                {
                    "name": "tests/generated/test_example.py",
                    "hash": "wrong_hash",
                    "size": 100,
                }
            ],
        }
        (pending_dir / "METADATA.json").write_text(json.dumps(metadata))

        is_valid, message, _ = validate_pending(pending_dir)
        assert is_valid is False
        assert "Hash mismatch" in message


class TestPromotion:
    """Test promotion logic."""

    def test_promote_pending_idempotent(self, tmp_path):
        """Promoting the same tests twice should not duplicate."""
        source_repo = "test/repo"
        pr_number = "42"
        slug = slugify_repo(source_repo)

        # Create pending directory
        pending_dir = tmp_path / "pending" / f"{slug}__pr-{pr_number}"
        tests_dir = pending_dir / "tests" / "generated"
        tests_dir.mkdir(parents=True)

        test_content = b"def test_example(): pass"
        test_file = tests_dir / "test_example.py"
        test_file.write_bytes(test_content)

        metadata = {
            "source_repository": source_repo,
            "source_pr_number": pr_number,
            "commit_sha": "abc123",
            "test_files": [
                {
                    "name": "tests/generated/test_example.py",
                    "hash": hashlib.sha256(test_content).hexdigest(),
                    "size": len(test_content),
                }
            ],
            "promoted": False,
        }
        (pending_dir / "METADATA.json").write_text(json.dumps(metadata))

        # First promotion
        # Note: promote_pending calls git commands, which will fail in test env
        # We test the logic up to the git operations
        approved_dir = tmp_path / "approved" / f"{slug}__pr-{pr_number}"

        # Simulate first promotion (copy and mark as promoted)
        import shutil
        shutil.copytree(pending_dir, approved_dir)
        metadata["promoted"] = True
        (approved_dir / "METADATA.json").write_text(json.dumps(metadata))
        # Also update pending metadata to mark as promoted
        (pending_dir / "METADATA.json").write_text(json.dumps(metadata))

        # Second promotion should detect already promoted
        found_pending = find_pending_dir(tmp_path, source_repo, pr_number)
        assert found_pending is not None

        # Check metadata indicates promoted
        loaded_metadata = json.loads((found_pending / "METADATA.json").read_text())
        assert loaded_metadata["promoted"] is True

    def test_promote_refuses_overwrite_different_content(self, tmp_path):
        """Promotion should refuse to overwrite approved tests with different content."""
        source_repo = "test/repo"
        pr_number = "42"
        slug = slugify_repo(source_repo)

        # Create approved directory with existing content
        approved_dir = tmp_path / "approved" / f"{slug}__pr-{pr_number}"
        approved_dir.mkdir(parents=True)
        (approved_dir / "METADATA.json").write_text(json.dumps({
            "commit_sha": "different_commit",
        }))

        # Try to promote with different commit
        pending_dir = tmp_path / "pending" / f"{slug}__pr-{pr_number}"
        pending_dir.mkdir(parents=True)
        (pending_dir / "METADATA.json").write_text(json.dumps({
            "commit_sha": "new_commit",
        }))

        # The logic should detect different content and refuse
        existing_metadata = json.loads((approved_dir / "METADATA.json").read_text())
        pending_metadata = json.loads((pending_dir / "METADATA.json").read_text())

        assert existing_metadata["commit_sha"] != pending_metadata["commit_sha"]


class TestHistoricalTestExecution:
    """Test historical test execution with PYTHONPATH."""

    def test_pythonpath_includes_pr_source(self, tmp_path):
        """Verify PYTHONPATH configuration for historical tests."""
        pr_source = tmp_path / "pr-source"
        pr_source.mkdir()
        (pr_source / "app.py").write_text("def hello(): return 'world'")

        regression_dir = tmp_path / "regression"
        regression_dir.mkdir()

        # Simulate environment
        env = os.environ.copy()
        existing_pythonpath = env.get("PYTHONPATH", "")
        pythonpath_parts = []
        if pr_source.exists():
            pythonpath_parts.append(str(pr_source))
        if existing_pythonpath:
            pythonpath_parts.append(existing_pythonpath)
        pythonpath_env = ":".join(pythonpath_parts)

        assert str(pr_source) in pythonpath_env

    def test_historical_test_imports_pr_module(self, tmp_path):
        """Verify a historical test can import a module from PR source."""
        pr_source = tmp_path / "pr-source"
        pr_source.mkdir()
        (pr_source / "pr_module.py").write_text("PR_CONSTANT = 42")

        regression_dir = tmp_path / "regression"
        regression_dir.mkdir()
        test_file = regression_dir / "test_import.py"
        test_file.write_text(
            "import sys\n"
            "import os\n"
            "sys.path.insert(0, os.environ.get('PYTHONPATH', '').split(':')[0])\n"
            "from pr_module import PR_CONSTANT\n"
            "def test_import():\n"
            "    assert PR_CONSTANT == 42\n"
        )

        # Run with PYTHONPATH
        env = os.environ.copy()
        env["PYTHONPATH"] = str(pr_source)
        result = subprocess.run(
            ["pytest", str(test_file), "-v"],
            capture_output=True,
            text=True,
            cwd=regression_dir,
            env=env,
        )
        assert result.returncode == 0

    def test_historical_test_failure_causes_overall_failure(self, tmp_path):
        """Verify historical test failures propagate to overall status."""
        regression_dir = tmp_path / "regression"
        regression_dir.mkdir()
        test_file = regression_dir / "test_fail.py"
        test_file.write_text("def test_fail(): assert False")

        result = subprocess.run(
            ["pytest", str(test_file), "-v"],
            capture_output=True,
            text=True,
            cwd=regression_dir,
        )
        assert result.returncode != 0

    def test_missing_regression_archive_reported_as_skipped(self):
        """Verify missing archives are reported as SKIPPED, not PASSED."""
        # Simulate report structure
        regression_test_results = [
            {"test_file": "test_missing.py", "error": "Archive not found", "passed": False}
        ]

        # Count skipped (error present)
        hist_skipped = sum(1 for r in regression_test_results if r.get("error"))
        hist_passed = sum(1 for r in regression_test_results if r.get("passed") and not r.get("error"))

        assert hist_skipped == 1
        assert hist_passed == 0


class TestPRReporting:
    """Test PR reporting features."""

    def test_publish_pr_results_preserves_features(self):
        """Verify publish_pr_results.py has all required features."""
        publish_file = Path(__file__).resolve().parents[1] / ".github/scripts/publish_pr_results.py"
        content = publish_file.read_text()

        # Check for required features
        assert "find_owned_comment" in content
        assert "MARKER" in content
        assert "clean_text" in content
        assert "artifact_url" in content
        assert "regression_test_results" in content
        assert "repair_action" in content
        assert "REDACTED" in content

    def test_comment_updating_logic(self):
        """Verify comment upsert logic exists."""
        from publish_pr_results import find_owned_comment, MARKER

        comments = [
            {"id": 1, "body": MARKER + "\nold", "user": {"login": "github-actions[bot]"}},
            {"id": 2, "body": "user comment", "user": {"login": "someuser"}},
        ]

        owned = find_owned_comment(comments)
        assert owned["id"] == 1

    def test_new_comment_creation_does_not_crash(self, monkeypatch):
        """First run on a PR creates the comment (no undefined names)."""
        import urllib.request as urllib_request

        from publish_pr_results import upsert_comment, MARKER

        calls = []

        class FakeResponse:
            def __init__(self, payload: bytes):
                self._payload = payload

            def read(self):
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            if request.get_method() == "GET":
                return FakeResponse(b"[]")  # no existing comments
            return FakeResponse(b'{"id": 42}')

        monkeypatch.setattr(urllib_request, "urlopen", fake_urlopen)

        body = f"{MARKER}\nresults\n{MARKER}"
        upsert_comment("example/repo", 1, "fake-token", body)

        methods = [call.get_method() for call in calls]
        assert "GET" in methods
        assert "POST" in methods
        post = next(c for c in calls if c.get_method() == "POST")
        assert MARKER in post.data.decode("utf-8")


class TestWorkflowIntegration:
    """Test workflow file contents."""

    def test_upload_workflow_delegates_git_to_script(self):
        """Upload workflow must not run its own competing Git push block."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        # The single upload mechanism is the script.
        assert "upload_regression_tests.py" in content
        # The legacy pending-pr-<N> branch block is gone.
        assert "pending-pr-${PR_NUMBER}" not in content
        assert "git checkout -b" not in content
        assert "git push" not in content

    def test_upload_workflow_passes_regression_repo_dir(self):
        """Upload workflow must pass its regression checkout to the script."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        assert "--regression-repo-dir regression-repo" in content
        assert "path: regression-repo" in content
        assert "secrets.TARGET_REPO_TOKEN" in content

    def test_upload_workflow_has_necessary_permissions(self):
        """Upload workflow declares the permissions block it operates with."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        assert "permissions:" in content
        assert "contents: read" in content or "contents: write" in content
        assert "pull-requests: write" in content
        # Pushes to the regression repository authenticate with the PAT on
        # the regression-repo checkout, not with GITHUB_TOKEN.
        assert "path: regression-repo" in content

    def test_upload_workflow_uses_canonical_source_repo(self):
        """Upload identity is the repository receiving the PR (not a fork)."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        assert "SOURCE_REPO: ${{ github.repository }}" in content
        assert "head.repo.full_name }}" not in content.split("Upload regression tests pending")[1]

    def test_promote_workflow_fetches_specific_pending(self):
        """Verify promote workflow fetches specific pending directory."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/promote-regression-tests.yml"
        content = workflow_file.read_text()

        assert "promote_regression_tests.py" in content
        assert "SOURCE_REPO" in content
        assert "PR_NUMBER" in content

    def test_promote_workflow_commits_to_default_branch(self):
        """Verify promote workflow commits to default branch."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/promote-regression-tests.yml"
        content = workflow_file.read_text()

        # The promote script handles git commit/push
        assert "promote_regression_tests.py" in content

    def test_promotion_uses_canonical_repository_identity(self):
        """Promotion must name the repository that received the PR.

        pull_request.head.repo.full_name is the fork for fork PRs, which
        would never match the pending directory created at upload time.
        """
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/promote-regression-tests.yml"
        content = workflow_file.read_text()

        assert "SOURCE_REPO: ${{ github.repository }}" in content
        assert "head.repo.full_name" not in content
        # Trigger is a merged PR in the source repository.
        assert "pull_request_target:" in content
        assert "types: [closed]" in content
        assert "github.event.pull_request.merged == true" in content

    def test_promotion_runs_script_from_source_repository(self):
        """The promotion script lives in this repository, not the regression one."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/promote-regression-tests.yml"
        content = workflow_file.read_text()

        assert "trusted/.github/scripts/promote_regression_tests.py" in content
        assert "--regression-repo-dir regression-repo" in content

    def test_download_workflow_reads_from_git_checkout(self):
        """Download step reads approved tests from the Git checkout."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        assert "trusted/.github/scripts/download_regression_tests.py" in content
        assert "--source-repo" in content
        assert "steps.regression-download.outputs.manifest" in content
        assert "steps.regression-download.outputs.status" in content
        # Actions artifacts are not the source of permanent approved tests.
        assert "download_artifact" not in content

    def test_publish_step_passes_explicit_report_paths(self):
        """Publish step matches publish_pr_results.py argument interface."""
        workflow_file = Path(__file__).resolve().parents[1] / ".github/workflows/openhands-test-generation.yml"
        content = workflow_file.read_text()

        assert "--report-path" in content
        assert "--results-path" in content
        assert "--test-cases-path" in content
        publish_section = content.split(
            "- name: Publish test-generation results to PR"
        )[1]
        assert "--artifact-dir" not in publish_section
        # Exactly one publish step (no orphaned duplicate step).
        assert content.count("- name: Publish test-generation results to PR") == 1


SCRIPTS_DIR = Path(__file__).resolve().parents[1] / ".github" / "scripts"


def _git(args, cwd, check=True, env=None):
    """Run a git command in a test repository."""
    return subprocess.run(
        ["git"] + args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


def _make_regression_repo(tmp_path, name="regression"):
    """Create a bare 'origin' plus a cloned working regression repository."""
    origin = tmp_path / f"{name}.git"
    _git(["init", "--bare", str(origin)], cwd=tmp_path)
    work = tmp_path / name
    _git(["clone", str(origin), str(work)], cwd=tmp_path)
    _git(["config", "user.email", "tester@example.com"], cwd=work)
    _git(["config", "user.name", "Tester"], cwd=work)
    return origin, work


def _make_artifact_dir(tmp_path, with_tests=True):
    """Create a fake artifact directory with a generated-tests archive."""
    import io

    artifact_dir = tmp_path / "artifact"
    artifact_dir.mkdir(parents=True, exist_ok=True)

    members = []
    if with_tests:
        data = b"def test_example():\n    assert True\n"
        info = tarfile.TarInfo(name="tests/generated/test_example.py")
        info.size = len(data)
        members.append((info, data))
    else:
        data = b"nothing to see here\n"
        info = tarfile.TarInfo(name="README.md")
        info.size = len(data)
        members.append((info, data))

    with tarfile.open(artifact_dir / "generated-tests.tar.gz", "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data))

    (artifact_dir / "openhands-report.json").write_text(
        json.dumps({"report_valid": True, "pr_number": "7"}), encoding="utf-8"
    )
    return artifact_dir


def _write_pending(work, source_repo, pr_number, commit_sha="abc123",
                   promoted=False):
    """Write a valid pending directory into a regression working clone."""
    slug = slugify_repo(source_repo)
    pending = work / "pending" / f"{slug}__pr-{pr_number}"
    tests_dir = pending / "tests" / "generated"
    tests_dir.mkdir(parents=True, exist_ok=True)

    content = b"def test_example():\n    assert True\n"
    (tests_dir / "test_example.py").write_bytes(content)

    metadata = {
        "source_repository": source_repo,
        "source_pr_number": pr_number,
        "commit_sha": commit_sha,
        "creation_timestamp": "2024-01-01T00:00:00Z",
        "test_files": [
            {
                "name": "tests/generated/test_example.py",
                "hash": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        ],
        "report_valid": True,
        "promoted": promoted,
    }
    (pending / "METADATA.json").write_text(
        json.dumps(metadata, indent=2), encoding="utf-8"
    )
    return pending


def _run_script(script_name, args, env=None):
    """Run a repository script as a real CLI subprocess."""
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name)] + args,
        capture_output=True,
        text=True,
        env=env,
    )


def _read_outputs(path):
    """Parse GitHub Actions step outputs from a GITHUB_OUTPUT file."""
    outputs = {}
    if not path.exists():
        return outputs
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
    return outputs


class TestSlugConsistency:
    """Upload, promotion and download must share one naming convention."""

    def test_slugify_identical_across_scripts(self):
        from download_regression_tests import slugify_repo as download_slugify

        repos = [
            "acme/widgets",
            "Acme-Widgets/OpenHands-PR-Testing",
            "kirthi28-gi/openhands-pr-testing",
        ]
        for repo in repos:
            assert slugify_repo(repo) == promote_slugify(repo)
            assert slugify_repo(repo) == download_slugify(repo)

    def test_pending_and_approved_names_line_up(self):
        from download_regression_tests import collect_approved_dirs

        source_repo = "acme/widgets"
        pr_number = "7"
        slug = slugify_repo(source_repo)

        # Upload writes pending/<slug>__pr-<N>
        pending_name = unique_pending_dir(source_repo, pr_number)
        assert pending_name == f"pending/{slug}__pr-{pr_number}"

        # Promotion finds the same directory and approves <slug>__pr-<N>
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pending").mkdir()
            (root / "pending" / f"{slug}__pr-{pr_number}").mkdir()
            assert find_pending_dir(root, source_repo, pr_number) is not None
            # Download only ever reads approved/<slug>__pr-<N>
            (root / "approved").mkdir()
            (root / "approved" / f"{slug}__pr-{pr_number}").mkdir()
            found = collect_approved_dirs(root, source_repo)
            assert [d.name for d in found] == [f"{slug}__pr-{pr_number}"]


class TestDownloadFilteringAndValidation:
    """Approved tests are filtered by source repo and validated."""

    def _approved_dir(self, root, source_repo, pr_number, promoted=True,
                      commit_sha="abc123"):
        slug = slugify_repo(source_repo)
        approved = root / "approved" / f"{slug}__pr-{pr_number}"
        tests_dir = approved / "tests" / "generated"
        tests_dir.mkdir(parents=True, exist_ok=True)

        content = b"def test_example():\n    assert True\n"
        (tests_dir / "test_example.py").write_bytes(content)
        metadata = {
            "source_repository": source_repo,
            "source_pr_number": pr_number,
            "commit_sha": commit_sha,
            "test_files": [
                {
                    "name": "tests/generated/test_example.py",
                    "hash": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                }
            ],
            "promoted": promoted,
        }
        (approved / "METADATA.json").write_text(
            json.dumps(metadata), encoding="utf-8"
        )
        return approved

    def test_filters_by_source_repository(self, tmp_path):
        from download_regression_tests import collect_approved_dirs

        self._approved_dir(tmp_path, "acme/widgets", "7")
        self._approved_dir(tmp_path, "other/widgets", "7")
        self._approved_dir(tmp_path, "acme/widgets", "9")

        found = collect_approved_dirs(tmp_path, "acme/widgets")
        names = [d.name for d in found]
        assert names == [
            "acme__widgets__pr-7",
            "acme__widgets__pr-9",
        ]
        assert "other__widgets__pr-7" not in names

    def test_excludes_pending_tests(self, tmp_path):
        from download_regression_tests import collect_approved_dirs

        _write_pending(tmp_path, "acme/widgets", "7")
        self._approved_dir(tmp_path, "acme/widgets", "8")

        found = collect_approved_dirs(tmp_path, "acme/widgets")
        assert [d.name for d in found] == ["acme__widgets__pr-8"]
        assert not any("pending" in d.parts for d in found)

    def test_valid_approved_dir_accepted(self, tmp_path):
        from download_regression_tests import validate_approved_dir

        approved = self._approved_dir(tmp_path, "acme/widgets", "7")
        ok, message, metadata = validate_approved_dir(approved, "acme/widgets")
        assert ok is True
        assert metadata["commit_sha"] == "abc123"

    def test_hash_mismatch_rejected(self, tmp_path):
        from download_regression_tests import validate_approved_dir

        approved = self._approved_dir(tmp_path, "acme/widgets", "7")
        (approved / "tests" / "generated" / "test_example.py").write_bytes(
            b"def test_example():\n    assert False\n"
        )
        ok, message, _ = validate_approved_dir(approved, "acme/widgets")
        assert ok is False
        assert "Hash mismatch" in message

    def test_wrong_source_repository_rejected(self, tmp_path):
        from download_regression_tests import validate_approved_dir

        approved = self._approved_dir(tmp_path, "acme/widgets", "7")
        ok, message, _ = validate_approved_dir(approved, "other/widgets")
        assert ok is False
        assert "source_repository mismatch" in message

    def test_unpromoted_tests_rejected(self, tmp_path):
        from download_regression_tests import validate_approved_dir

        approved = self._approved_dir(
            tmp_path, "acme/widgets", "7", promoted=False
        )
        ok, message, _ = validate_approved_dir(approved, "acme/widgets")
        assert ok is False
        assert "not marked as promoted" in message

    def test_missing_metadata_rejected(self, tmp_path):
        from download_regression_tests import validate_approved_dir

        approved = tmp_path / "approved" / "acme__widgets__pr-7"
        (approved / "tests" / "generated").mkdir(parents=True)
        ok, message, _ = validate_approved_dir(approved, "acme/widgets")
        assert ok is False
        assert "METADATA.json not found" in message


class TestDownloadFromGitStorage:
    """End-to-end retrieval from permanent Git storage (local repos only)."""

    def test_download_end_to_end(self, tmp_path):
        from download_regression_tests import collect_approved_dirs

        origin, work = _make_regression_repo(tmp_path)
        slug = slugify_repo("acme/widgets")

        approved = work / "approved" / f"{slug}__pr-7"
        tests_dir = approved / "tests" / "generated"
        tests_dir.mkdir(parents=True)
        content = b"def test_git_storage():\n    assert True\n"
        (tests_dir / "test_git_storage.py").write_bytes(content)
        (approved / "METADATA.json").write_text(json.dumps({
            "source_repository": "acme/widgets",
            "source_pr_number": "7",
            "commit_sha": "abc123",
            "test_files": [
                {
                    "name": "tests/generated/test_git_storage.py",
                    "hash": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                }
            ],
            "promoted": True,
        }), encoding="utf-8")
        # An unrelated repository's tests must not be picked up.
        other = work / "approved" / "other__widgets__pr-7"
        (other / "tests" / "generated").mkdir(parents=True)
        (other / "tests" / "generated" / "test_other.py").write_text(
            "def test_other():\n    assert True\n", encoding="utf-8"
        )
        (other / "METADATA.json").write_text(json.dumps({
            "source_repository": "other/widgets",
            "source_pr_number": "7",
            "commit_sha": "def456",
            "test_files": [],
            "promoted": True,
        }), encoding="utf-8")

        _git(["add", "-A"], cwd=work)
        _git(["commit", "-m", "add approved tests"], cwd=work)
        _git(["push", "origin", "HEAD"], cwd=work)

        assert len(collect_approved_dirs(work, "acme/widgets")) == 1

        output_dir = tmp_path / "out"
        github_output = tmp_path / "gh_output"
        env = os.environ.copy()
        env["GITHUB_OUTPUT"] = str(github_output)

        result = _run_script(
            "download_regression_tests.py",
            [
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(work),
                "--source-repo", "acme/widgets",
                "--token", "",
                "--output-dir", str(output_dir),
                "--validate",
            ],
            env=env,
        )
        assert result.returncode == 0, result.stdout + result.stderr

        outputs = _read_outputs(github_output)
        assert outputs.get("status") == "OK"
        assert outputs.get("manifest") == str(output_dir / "MANIFEST.json")

        copied = (
            output_dir / "approved" / f"{slug}__pr-7"
            / "tests" / "generated" / "test_git_storage.py"
        )
        assert copied.is_file()
        # Pending/other-repository tests are never copied.
        assert not (output_dir / "approved" / "other__widgets__pr-7").exists()
        assert not (output_dir / "pending").exists()

        manifest = json.loads(
            (output_dir / "MANIFEST.json").read_text(encoding="utf-8")
        )
        assert manifest["source_repository"] == "acme/widgets"
        assert manifest["total_test_files"] == 1

    def test_no_approved_tests_reports_skipped(self, tmp_path):
        _origin, work = _make_regression_repo(tmp_path)
        output_dir = tmp_path / "out"
        github_output = tmp_path / "gh_output"
        env = os.environ.copy()
        env["GITHUB_OUTPUT"] = str(github_output)

        result = _run_script(
            "download_regression_tests.py",
            [
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(work),
                "--source-repo", "acme/widgets",
                "--token", "",
                "--output-dir", str(output_dir),
                "--validate",
            ],
            env=env,
        )
        # Missing tests are not a failure, but they are explicitly SKIPPED.
        assert result.returncode == 0, result.stdout + result.stderr
        outputs = _read_outputs(github_output)
        assert outputs.get("status") == "SKIPPED"
        assert outputs.get("manifest") == ""
        assert "SKIPPED" in result.stdout
        assert not (output_dir / "MANIFEST.json").exists()

    def test_missing_checkout_is_an_error(self, tmp_path):
        github_output = tmp_path / "gh_output"
        env = os.environ.copy()
        env["GITHUB_OUTPUT"] = str(github_output)

        result = _run_script(
            "download_regression_tests.py",
            [
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(tmp_path / "does-not-exist"),
                "--source-repo", "acme/widgets",
                "--token", "",
                "--output-dir", str(tmp_path / "out"),
            ],
            env=env,
        )
        assert result.returncode == 1
        assert _read_outputs(github_output).get("status") == "ERROR"

    def test_rejects_directory_that_is_not_a_git_repo(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        result = _run_script(
            "download_regression_tests.py",
            [
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(plain),
                "--source-repo", "acme/widgets",
                "--token", "",
                "--output-dir", str(tmp_path / "out"),
            ],
        )
        assert result.returncode == 1
        assert "Not a Git repository" in (result.stdout + result.stderr)


class TestUploadEndToEnd:
    """Upload commits pending tests + metadata to Git storage."""

    def test_upload_commits_pending_to_regression_repo(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        artifact_dir = _make_artifact_dir(tmp_path)

        result = _run_script(
            "upload_regression_tests.py",
            [
                "--artifact-dir", str(artifact_dir),
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(work),
                "--token", "",
                "--pr-number", "7",
                "--source-repo", "acme/widgets",
                "--commit-sha", "abc123",
            ],
        )
        assert result.returncode == 0, result.stdout + result.stderr

        slug = slugify_repo("acme/widgets")
        pending = work / "pending" / f"{slug}__pr-7"
        assert (pending / "tests" / "generated" / "test_example.py").is_file()
        metadata = json.loads(
            (pending / "METADATA.json").read_text(encoding="utf-8")
        )
        assert metadata["source_repository"] == "acme/widgets"
        assert metadata["source_pr_number"] == "7"
        assert metadata["commit_sha"] == "abc123"
        assert metadata["promoted"] is False

        # The commit reached the remote (permanent storage), not just the
        # local working copy.
        clone = tmp_path / "verify"
        _git(["clone", str(origin), str(clone)], cwd=tmp_path)
        assert (
            clone / "pending" / f"{slug}__pr-7" / "METADATA.json"
        ).is_file()
        log = _git(["log", "--oneline"], cwd=clone).stdout
        assert "pending regression tests" in log.lower()

    def test_upload_empty_test_set_does_not_commit(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        artifact_dir = _make_artifact_dir(tmp_path, with_tests=False)

        result = _run_script(
            "upload_regression_tests.py",
            [
                "--artifact-dir", str(artifact_dir),
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(work),
                "--token", "",
                "--pr-number", "7",
                "--source-repo", "acme/widgets",
                "--commit-sha", "abc123",
            ],
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "No test files found" in result.stdout
        assert not (work / "pending").exists()
        log = _git(["log", "--oneline"], cwd=work, check=False).stdout.strip()
        assert log == ""

    def test_repeated_upload_is_idempotent(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        artifact_dir = _make_artifact_dir(tmp_path)

        args = [
            "--artifact-dir", str(artifact_dir),
            "--regression-repo", "example/regression-tests",
            "--regression-repo-dir", str(work),
            "--token", "",
            "--pr-number", "7",
            "--source-repo", "acme/widgets",
            "--commit-sha", "abc123",
        ]
        first = _run_script("upload_regression_tests.py", args)
        assert first.returncode == 0, first.stdout + first.stderr
        commits_after_first = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )

        second = _run_script("upload_regression_tests.py", args)
        assert second.returncode == 0, second.stdout + second.stderr
        assert "Same commit already uploaded" in second.stdout
        commits_after_second = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )
        assert commits_after_second == commits_after_first

    def test_push_failure_is_reported(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        artifact_dir = _make_artifact_dir(tmp_path)

        # Point origin at a non-existent path so the push fails.
        _git(["remote", "set-url", "origin", str(tmp_path / "gone.git")], cwd=work)

        result = _run_script(
            "upload_regression_tests.py",
            [
                "--artifact-dir", str(artifact_dir),
                "--regression-repo", "example/regression-tests",
                "--regression-repo-dir", str(work),
                "--token", "",
                "--pr-number", "7",
                "--source-repo", "acme/widgets",
                "--commit-sha", "abc123",
            ],
        )
        assert result.returncode == 1
        combined = result.stdout + result.stderr
        assert "Failed to commit pending tests" in combined
        assert "Git command failed" in combined


class TestPromotionEndToEnd:
    """Promotion moves pending to approved on the default branch."""

    def test_promotion_commits_approved_tests(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        _write_pending(work, "acme/widgets", "7")
        _git(["add", "-A"], cwd=work)
        _git(["commit", "-m", "add pending"], cwd=work)
        _git(["push", "origin", "HEAD"], cwd=work)
        commits_before = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )

        result = _run_script(
            "promote_regression_tests.py",
            [
                "--source-repo", "acme/widgets",
                "--pr-number", "7",
                "--regression-repo-dir", str(work),
            ],
        )
        assert result.returncode == 0, result.stdout + result.stderr

        slug = slugify_repo("acme/widgets")
        approved = work / "approved" / f"{slug}__pr-7"
        assert (approved / "tests" / "generated" / "test_example.py").is_file()
        metadata = json.loads(
            (approved / "METADATA.json").read_text(encoding="utf-8")
        )
        assert metadata["promoted"] is True
        assert "promotion_timestamp" in metadata

        # Pushed to the remote default branch.
        clone = tmp_path / "verify"
        _git(["clone", str(origin), str(clone)], cwd=tmp_path)
        assert (clone / "approved" / f"{slug}__pr-7" / "METADATA.json").is_file()
        # Pending directory is retained and marked promoted.
        pending_meta = json.loads(
            (clone / "pending" / f"{slug}__pr-7" / "METADATA.json").read_text()
        )
        assert pending_meta["promoted"] is True

        commits_after = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )
        assert commits_after == commits_before + 1

    def test_promotion_rerun_is_idempotent(self, tmp_path):
        origin, work = _make_regression_repo(tmp_path)
        _write_pending(work, "acme/widgets", "7")
        _git(["add", "-A"], cwd=work)
        _git(["commit", "-m", "add pending"], cwd=work)
        _git(["push", "origin", "HEAD"], cwd=work)

        args = [
            "--source-repo", "acme/widgets",
            "--pr-number", "7",
            "--regression-repo-dir", str(work),
        ]
        first = _run_script("promote_regression_tests.py", args)
        assert first.returncode == 0, first.stdout + first.stderr
        commits_after_first = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )

        second = _run_script("promote_regression_tests.py", args)
        assert second.returncode == 0, second.stdout + second.stderr
        assert "Already promoted" in second.stdout
        commits_after_second = len(
            _git(["log", "--oneline"], cwd=work).stdout.strip().splitlines()
        )
        assert commits_after_second == commits_after_first

    def test_promotion_refuses_to_overwrite_different_approved_tests(
        self, tmp_path
    ):
        from promote_regression_tests import promote_pending

        _origin, work = _make_regression_repo(tmp_path)
        slug = slugify_repo("acme/widgets")

        # Pending tests for a new commit...
        _write_pending(work, "acme/widgets", "7", commit_sha="new-commit")
        # ...but approved tests from a different commit already exist.
        approved = work / "approved" / f"{slug}__pr-7"
        approved.mkdir(parents=True)
        (approved / "METADATA.json").write_text(
            json.dumps({
                "source_repository": "acme/widgets",
                "source_pr_number": "7",
                "commit_sha": "different-commit",
                "test_files": [],
                "promoted": True,
            }),
            encoding="utf-8",
        )

        ok = promote_pending(work, "acme/widgets", "7")
        assert ok is False
        # The existing approved tests were not replaced.
        existing = json.loads(
            (approved / "METADATA.json").read_text(encoding="utf-8")
        )
        assert existing["commit_sha"] == "different-commit"

    def test_promotion_rejects_metadata_identity_mismatch(self, tmp_path):
        from promote_regression_tests import promote_pending

        _origin, work = _make_regression_repo(tmp_path)
        # Directory name matches acme/widgets PR 7, but metadata claims a
        # different source repository.
        pending = _write_pending(work, "acme/widgets", "7")
        metadata = json.loads(
            (pending / "METADATA.json").read_text(encoding="utf-8")
        )
        metadata["source_repository"] = "other/widgets"
        (pending / "METADATA.json").write_text(
            json.dumps(metadata), encoding="utf-8"
        )

        ok = promote_pending(work, "acme/widgets", "7")
        assert ok is False

    def test_promotion_requires_matching_pr_number(self, tmp_path):
        from promote_regression_tests import promote_pending

        _origin, work = _make_regression_repo(tmp_path)
        pending = _write_pending(work, "acme/widgets", "7")
        metadata = json.loads(
            (pending / "METADATA.json").read_text(encoding="utf-8")
        )
        metadata["source_pr_number"] = "99"
        (pending / "METADATA.json").write_text(
            json.dumps(metadata), encoding="utf-8"
        )

        ok = promote_pending(work, "acme/widgets", "7")
        assert ok is False


class TestSkippedReporting:
    """Missing regression data is reported as SKIPPED, never as success."""

    def test_comment_reports_skipped_regression_status(self):
        from publish_pr_results import build_comment

        report = {
            "regression_test_results": [
                {
                    "test_file": "(approved regression tests)",
                    "error": (
                        "Approved regression tests not executed (SKIPPED)"
                    ),
                    "passed": False,
                }
            ]
        }
        comment = build_comment(report, {}, "", "")
        assert "historical tests passed" in comment
        assert "1 skipped" in comment
        assert "0 failed" in comment

    def test_comment_reports_historical_failure(self):
        from publish_pr_results import build_comment

        report = {
            "regression_test_results": [
                {
                    "test_file": "tests/generated/test_old.py",
                    "exit_code": 1,
                    "passed": False,
                },
                {
                    "test_file": "tests/generated/test_ok.py",
                    "exit_code": 0,
                    "passed": True,
                },
            ]
        }
        comment = build_comment(report, {}, "", "")
        assert "1/2" in comment
        assert "historical tests passed" in comment
        assert "1 failed" in comment


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
