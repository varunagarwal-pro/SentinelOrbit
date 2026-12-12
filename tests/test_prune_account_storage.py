#!/usr/bin/env python3
"""Unit tests for scripts/prune_account_storage.py."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Ensure scripts/ is importable
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import prune_account_storage as pruner  # noqa: E402


class FakeClient:
    """Deterministic in-memory stand-in for GitHubAPIClient."""

    def __init__(self, responses: dict[tuple[str, str], tuple[int, object, dict[str, str], str]]):
        self.responses = responses
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, path_or_url: str):
        self.calls.append((method, path_or_url))
        key = (method, path_or_url)
        if key in self.responses:
            return self.responses[key]
        return 404, None, {}, "HTTP 404: Not Found"

    def paginate(self, path: str, item_key: str | None = None):
        return pruner.GitHubAPIClient.paginate(self, path, item_key=item_key)


class TestPruneAccountStorage(unittest.TestCase):
    def test_cache_pagination_follows_link_next(self):
        client = FakeClient({
            ("GET", "repos/owner/repoA/actions/caches?per_page=100"): (
                200,
                {"actions_caches": [{"id": 1, "key": "k1", "size_in_bytes": 1048576}]},
                {"link": '<https://api.github.com/repos/owner/repoA/actions/caches?per_page=100&page=2>; rel="next"'},
                "",
            ),
            ("GET", "https://api.github.com/repos/owner/repoA/actions/caches?per_page=100&page=2"): (
                200,
                {"actions_caches": [{"id": 2, "key": "k2", "size_in_bytes": 2097152}]},
                {},
                "",
            ),
            ("DELETE", "repos/owner/repoA/actions/caches/1"): (204, None, {}, ""),
            ("DELETE", "repos/owner/repoA/actions/caches/2"): (204, None, {}, ""),
        })

        deleted, freed_mb, errors = pruner.purge_caches_for_repo(client, "owner", "repoA", live=True)
        self.assertEqual(deleted, 2)
        self.assertAlmostEqual(freed_mb, 3.0, places=2)
        self.assertEqual(errors, [])

    def test_in_flight_shield_protects_all_non_completed_statuses(self):
        runs = [
            {"id": 10, "workflow_id": 1, "run_number": 10, "name": "CI", "status": "in_progress", "created_at": "2026-12-12T10:00:00Z"},
            {"id": 11, "workflow_id": 1, "run_number": 11, "name": "CI", "status": "queued", "created_at": "2026-12-12T09:59:00Z"},
            {"id": 12, "workflow_id": 1, "run_number": 12, "name": "CI", "status": "waiting", "created_at": "2026-12-12T09:58:00Z"},
            {"id": 13, "workflow_id": 1, "run_number": 13, "name": "CI", "status": "pending", "created_at": "2026-12-12T09:57:00Z"},
            {"id": 14, "workflow_id": 1, "run_number": 14, "name": "CI", "status": "requested", "created_at": "2026-12-12T09:56:00Z"},
            {"id": 15, "workflow_id": 1, "run_number": 15, "name": "CI", "status": "action_required", "created_at": "2026-12-12T09:55:00Z"},
            {"id": 16, "workflow_id": 1, "run_number": 16, "name": "CI", "status": "completed", "created_at": "2026-12-12T09:50:00Z"},
            {"id": 17, "workflow_id": 1, "run_number": 17, "name": "CI", "status": "completed", "created_at": "2026-12-12T09:40:00Z"},
        ]
        client = FakeClient({
            ("GET", "repos/owner/repoB/actions/runs?per_page=100"): (200, {"workflow_runs": runs}, {}, ""),
            ("DELETE", "repos/owner/repoB/actions/runs/17"): (204, None, {}, ""),
        })

        kept, deleted, errors = pruner.purge_runs_for_repo(client, "owner", "repoB", live=True, keep_count=1)
        self.assertEqual(kept, 7)  # 6 non-completed + 1 latest completed
        self.assertEqual(deleted, 1)  # Only run #17 deleted
        self.assertEqual(errors, [])
        delete_calls = [c for c in client.calls if c[0] == "DELETE"]
        self.assertEqual(delete_calls, [("DELETE", "repos/owner/repoB/actions/runs/17")])

    def test_keep_zero_deletes_all_completed_but_preserves_in_flight(self):
        runs = [
            {"id": 20, "workflow_id": 1, "run_number": 20, "name": "CI", "status": "waiting", "created_at": "2026-12-12T10:00:00Z"},
            {"id": 21, "workflow_id": 1, "run_number": 21, "name": "CI", "status": "completed", "created_at": "2026-12-12T09:50:00Z"},
        ]
        client = FakeClient({
            ("GET", "repos/owner/repoC/actions/runs?per_page=100"): (200, {"workflow_runs": runs}, {}, ""),
            ("DELETE", "repos/owner/repoC/actions/runs/21"): (204, None, {}, ""),
        })

        kept, deleted, errors = pruner.purge_runs_for_repo(client, "owner", "repoC", live=True, keep_count=0)
        self.assertEqual(kept, 1)
        self.assertEqual(deleted, 1)
        self.assertEqual(errors, [])

    def test_fail_fast_when_no_token_available(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(pruner, "get_auth_token", return_value=None):
                rc = pruner.main(["--repo", "SentinelOrbit"])
        self.assertEqual(rc, 1)

    def test_rate_limit_retry_delay_honors_retry_after_header(self):
        client = pruner.GitHubAPIClient(token="fake")
        delay = client._compute_retry_delay(attempt=0, status=429, headers={"retry-after": "12"})
        self.assertEqual(delay, 12.0)

    def test_step_summary_renders_table_and_errors(self):
        results = [
            pruner.RepoPruneResult(repo="SentinelOrbit", caches_deleted=2, freed_mb=12.5, runs_kept=2, runs_deleted=5),
            pruner.RepoPruneResult(repo="BrokenRepo", errors=["HTTP 403: Forbidden"]),
        ]
        with tempfile.NamedTemporaryFile("w+", delete=False) as tf:
            tmp_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": tmp_path}):
                pruner.write_github_step_summary("varunagarwal-pro", results, live=True, elapsed_sec=3.4, workers=8)
            content = Path(tmp_path).read_text(encoding="utf-8")
            self.assertIn("SentinelOrbit", content)
            self.assertIn("12.5 MB", content)
            self.assertIn("BrokenRepo", content)
            self.assertIn("HTTP 403: Forbidden", content)
        finally:
            os.unlink(tmp_path)

    def test_duplicate_run_ids_across_pages_never_delete_kept_run(self):
        runs = [
            {"id": 100, "workflow_id": 1, "run_number": 10, "name": "CI", "status": "completed", "created_at": "2026-12-12T10:00:00Z"},
            {"id": 100, "workflow_id": 1, "run_number": 10, "name": "CI", "status": "completed", "created_at": "2026-12-12T10:00:00Z"},
            {"id": 99, "workflow_id": 1, "run_number": 9, "name": "CI", "status": "completed", "created_at": "2026-12-12T09:50:00Z"},
        ]
        client = FakeClient({
            ("GET", "repos/owner/repoDup/actions/runs?per_page=100"): (200, {"workflow_runs": runs}, {}, ""),
            ("DELETE", "repos/owner/repoDup/actions/runs/99"): (204, None, {}, ""),
        })

        kept, deleted, errors = pruner.purge_runs_for_repo(client, "owner", "repoDup", live=True, keep_count=1)
        self.assertEqual(kept, 1)
        self.assertEqual(deleted, 1)
        self.assertEqual(errors, [])
        self.assertEqual([c for c in client.calls if c[0] == "DELETE"], [("DELETE", "repos/owner/repoDup/actions/runs/99")])

    def test_list_404_propagates_as_error(self):
        client = FakeClient({})
        deleted, freed_mb, errors = pruner.purge_caches_for_repo(client, "owner", "missing-repo", live=False)
        self.assertEqual(deleted, 0)
        self.assertEqual(freed_mb, 0.0)
        self.assertTrue(errors and "404" in errors[0])

    def test_whitespace_only_repo_filter_fails_fast(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "fake-token"}, clear=True):
            rc = pruner.main(["--repo", "   "])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
