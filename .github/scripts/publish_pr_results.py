"""Publish test-generation results to a GitHub PR.

This script posts a Markdown comment to the PR with the test generation
results, including test status, validated test command, modified files,
blockers, failures, and artifact download link.

Uses the `<!-- openhands-test-generation-results -->` marker to update
existing automation comments (not create duplicates). Secrets are redacted
via regex patterns.
"""

import argparse
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- openhands-test-generation-results -->"


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}




def find_owned_comment(comments):
    """Find the comment owned by the workflow bot (github-actions[bot])."""
    for comment in comments:
        if comment.get("user", {}).get("login") == "github-actions[bot]":
            return comment
    return None


def clean_text(value, limit=1200):
    text = str(value or "")
    text = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|password|passwd|secret|authorization)"
        r"(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[REDACTED]",
        text,
    )
    text = re.sub(
        r"\b(gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b",
        "[REDACTED]",
        text,
    )
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
    text = text.replace("@", "@\u200b")
    return "".join(c for c in text if c in "\n\t" or ord(c) >= 32)[:limit]


def inline(value):
    text = clean_text(value, 500)
    for char in ("\\", "`", "*", "_", "[", "]", "<", ">", "|"):
        text = text.replace(char, "\\" + char)
    return text.replace("\n", " ")


def determine_test_status(report, results):
    environment_ready = (
        report.get("environment_ready") is True
        or results.get("environment_ready") is True
    )
    attempted = report.get("test_execution_attempted")
    executed = report.get("test_suite_executed") is True

    if not environment_ready or attempted is False:
        return "NOT EXECUTED"
    if not executed:
        return "UNKNOWN" if attempted is True else "NOT EXECUTED"

    exit_code = report.get(
        "harness_final_exit_code",
        results.get("final_exit_code"),
    )
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        return "UNKNOWN"

    if exit_code == 0:
        return "PASSED"
    return "FAILED"


def historical_bucket(entry) -> str | None:
    """Bucket one historical entry as ``passed``/``failed``/``skipped``.

    The explicit ``status`` field wins when present (an execution ``error``
    counts as ``failed``). Older entries without a status keep the legacy
    ``passed``/``error`` fallback so pre-existing reports render unchanged.
    """
    if not isinstance(entry, dict):
        return None
    status = entry.get("status")
    if status == "passed":
        return "passed"
    if status in ("failed", "error"):
        return "failed"
    if status == "skipped":
        return "skipped"
    if entry.get("error"):
        return "skipped"
    if entry.get("passed"):
        return "passed"
    return "failed"


def build_comment(report, results, test_cases, artifact_url):
    lines = []

    # Summary header
    lines.append("# OpenHands PR Test Generation Report")
    lines.append("")

    # Files identified or modified
    changed = report.get("changed_files") or report.get("modified_files", [])
    if isinstance(changed, list) and changed:
        lines.append("### Files identified or modified")
        lines.extend(f"- `{inline(name)}`" for name in changed[:25])
    else:
        lines.append("### Files identified or modified")
        lines.append("_No changes detected_")
    lines.append("")

    # Test status
    test_status = determine_test_status(report, results)
    lines.append(f"## Test status: {test_status}")
    lines.append("")

    # Environment and execution blockers
    blockers = report.get("blockers", [])
    if isinstance(blockers, list) and blockers:
        lines.append("### Environment and execution blockers")
        for blocker in blockers[:10]:
            lines.append(f"- {inline(blocker)}")
    else:
        lines.append("### Environment and execution blockers")
        lines.append("_No blockers_")
    lines.append("")

    # Reported failures
    failures = report.get("failures", [])
    if isinstance(failures, list) and failures:
        lines.append("### Reported failures")
        for failure in failures[:8]:
            if not isinstance(failure, dict):
                continue
            lines.append(
                f"- **{inline(failure.get('category', 'unknown'))}** — "
                f"{inline(failure.get('failing_test', 'Unspecified test'))}"
            )
            for field, label in (
                ("evidence", "Evidence"),
                ("root_cause", "Diagnosis"),
                ("root_cause_evidence", "Diagnosis evidence"),
                ("repair_action", "Suggested action"),
            ):
                value = failure.get(field)
                if value:
                    lines.append(f"  - {label}: {inline(value)}")
    else:
        lines.append("### Reported failures")
        lines.append("_No failures_")
    lines.append("")

    # Regression test results
    regression_tests = report.get("regression_test_results", [])
    if isinstance(regression_tests, list) and regression_tests:
        lines.append("### Regression test results")
        # Historical tests: prefer the explicit status field (an execution
        # error counts as failed, not skipped); entries without a status
        # keep the legacy fallback.
        buckets = [
            bucket
            for bucket in (
                historical_bucket(r) for r in regression_tests
            )
            if bucket is not None
        ]
        hist_passed = buckets.count("passed")
        hist_failed = buckets.count("failed")
        hist_skipped = buckets.count("skipped")
        total_hist = len(
            [
                r
                for r in regression_tests
                if isinstance(r, dict) and r.get("test_file")
            ]
        )
        if total_hist > 0:
            lines.append(
                f"- **{hist_passed}/{total_hist}** historical tests passed, "
                f"{hist_failed} failed, {hist_skipped} skipped"
            )
        # Newly generated tests
        new_tests = report.get("new_test_results", [])
        if isinstance(new_tests, list) and new_tests:
            new_passed = sum(1 for r in new_tests if r.get("passed"))
            new_total = len(new_tests)
            lines.append(
                f"- **{new_passed}/{new_total}** newly generated tests passed"
            )
        # Download/promotion errors
        download_error = report.get("download_error")
        if download_error:
            lines.append(f"- **Download error:** {inline(download_error)}")
        promotion_error = report.get("promotion_error")
        if promotion_error:
            lines.append(f"- **Promotion error:** {inline(promotion_error)}")
        artifact_url_val = (
            report.get("artifact_url") or results.get("artifact_url")
        )
        if artifact_url_val and not any(
            char.isspace() for char in artifact_url_val
        ):
            lines.append(
                "", f"[Download full regression archive]({artifact_url_val})"
            )
    lines.append("")

    # Runner error
    if report.get("runner_error"):
        lines.append("### Runner error")
        lines.append(inline(report["runner_error"]))
    lines.append("")

    # Test cases
    if test_cases.strip():
        lines.append("### Test cases")
        safe_cases = clean_text(test_cases, 5500).replace("~~~", "~~\u200b~")
        if len(test_cases) > 5500:
            lines.append(
                f"_({len(test_cases)} test case characters; truncated to 5500)_"
            )
        lines.append(safe_cases)
    lines.append("")

    # Artifact download link
    lines.append(
        f"[Download generated tests, test_cases.txt and reports]({artifact_url})"
    )

    # Build the full comment body
    body = "\n".join(lines)

    # Wrap with the marker for duplicate prevention
    marked_body = f"{MARKER}\n{body}\n{MARKER}"

    return marked_body


def upsert_comment(repository: str, pull_number: str, token: str, body: str):
    import base64

    base = f"https://api.github.com/repos/{repository}/issues/{pull_number}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "OpenHands-PR-Publisher",
    }

    # Check for existing marker
    req = urllib.request.Request(
        f"{base}/comments", headers=headers, method="GET"
    )
    existing_comments = []
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            existing_comments = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"Error fetching existing comments: HTTP {exc.code}")

    # If there's already a comment with the marker, update it
    existing_marker_comment = None
    for comment in existing_comments:
        body_text = comment.get("body", "")
        if MARKER in body_text:
            existing_marker_comment = comment
            break

    if existing_marker_comment:
        # Update existing comment
        comment_id = existing_marker_comment["id"]
        update_req = urllib.request.Request(
            f"{base}/comments/{comment_id}",
            data=json.dumps({"body": body}).encode(),
            headers={**headers, "Content-Type": "application/json"},
            method="PATCH",
        )
        try:
            with urllib.request.urlopen(update_req, timeout=30) as resp:
                print(f"Updated existing comment {comment_id}")
        except urllib.error.HTTPError as exc:
            print(f"Error updating comment: HTTP {exc.code}")
    else:
        # Create new comment
        create_req = urllib.request.Request(
            f"{base}/comments",
            data=json.dumps({"body": body}).encode(),
            headers={**headers, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(create_req, timeout=30) as resp:
                print(f"Created new comment")
        except urllib.error.HTTPError as exc:
            print(f"Error creating comment: HTTP {exc.code}")


def main():
    parser = argparse.ArgumentParser(
        description="Publish test-generation results to a GitHub PR"
    )
    parser.add_argument(
        "--report-path",
        required=True,
        help="Path to openhands-report.json",
    )
    parser.add_argument(
        "--results-path",
        required=True,
        help="Path to test-results.json",
    )
    parser.add_argument(
        "--test-cases-path",
        required=True,
        help="Path to test-cases.txt",
    )
    parser.add_argument(
        "--artifact-url",
        required=False,
        default="",
        help="URL to download generated tests artifact",
    )
    parser.add_argument(
        "--repository",
        required=True,
        help="GitHub repository (owner/name)",
    )
    parser.add_argument(
        "--pull-number",
        required=True,
        help="Pull request number",
    )
    parser.add_argument(
        "--token",
        required=True,
        help="GitHub token",
    )
    args = parser.parse_args()

    report = read_json(Path(args.report_path))
    results = read_json(Path(args.results_path))
    test_cases = ""
    try:
        test_cases = Path(args.test_cases_path).read_text(encoding="utf-8")
    except OSError:
        test_cases = ""

    body = build_comment(
        report,
        results,
        test_cases,
        args.artifact_url,
    )

    upsert_comment(
        repository=args.repository,
        pull_number=args.pull_number,
        token=args.token,
        body=body,
    )


if __name__ == "__main__":
    main()