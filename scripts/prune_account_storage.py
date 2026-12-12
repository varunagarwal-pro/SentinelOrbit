#!/usr/bin/env python3
"""
🛰️ SentinelOrbit: Autonomous Fleet Storage & Workflow Run Purge Engine (v2.1)
Target Account: varunagarwal-pro

Features:
- Zero third-party dependencies (pure Python 3.11+ stdlib).
- Persistent per-thread HTTPS keep-alive connections (no subprocess spawning, no PAT in argv).
- True 64-bit multi-threaded execution via concurrent.futures.ThreadPoolExecutor.
- Shared rate-limit coordinator honoring X-RateLimit-Remaining, X-RateLimit-Reset,
  Retry-After, and exponential backoff with jitter on HTTP 403/429/5xx.
- Full pagination across repositories, Actions caches, and workflow runs.
- Strict In-Flight Immunity Shield: only deletes runs with status == "completed"
  (protecting in_progress, queued, waiting, pending, requested, and action_required).
- Optional --repo scoping for fast <2s post-sync sweeps on SentinelOrbit.
- Fail-fast auth/discovery error handling and rich GITHUB_STEP_SUMMARY reporting.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import random
import re
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

# Verify 64-bit runtime
if struct.calcsize("P") * 8 != 64:
    sys.stderr.write("[FATAL] 64-bit Python runtime required.\n")
    sys.exit(1)

# Safe UTF-8 output on Windows and Linux
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

DEFAULT_OWNER = "varunagarwal-pro"
GITHUB_API_HOST = "api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "SentinelOrbit-Pruner/2.1"

_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_PRINT_LOCK = threading.Lock()


def safe_print(msg: str) -> None:
    """Thread-safe stdout printing so concurrent repo logs never interleave."""
    with _PRINT_LOCK:
        print(msg, flush=True)


@dataclass
class RepoPruneResult:
    repo: str
    caches_deleted: int = 0
    freed_mb: float = 0.0
    runs_kept: int = 0
    runs_deleted: int = 0
    errors: list[str] = field(default_factory=list)


class GitHubAPIClient:
    """Thread-safe GitHub REST client with persistent keep-alive connections and backoff."""

    def __init__(
        self,
        token: str,
        host: str = GITHUB_API_HOST,
        timeout: float = 30.0,
        max_retries: int = 5,
    ) -> None:
        self.token = token
        self.host = host
        self.timeout = timeout
        self.max_retries = max_retries
        self._ssl_ctx = ssl.create_default_context()
        self._local = threading.local()
        self._cooldown_lock = threading.Lock()
        self._cooldown_until: float = 0.0

    def _get_conn(self) -> http.client.HTTPSConnection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = http.client.HTTPSConnection(
                self.host,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
            self._local.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._local.conn = None

    def _wait_for_cooldown(self) -> None:
        while True:
            with self._cooldown_lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 5.0))

    def _set_cooldown(self, delay_seconds: float) -> None:
        target = time.monotonic() + max(0.0, delay_seconds)
        with self._cooldown_lock:
            if target > self._cooldown_until:
                self._cooldown_until = target

    def _compute_retry_delay(
        self,
        attempt: int,
        status: int,
        headers: dict[str, str],
    ) -> float:
        retry_after = headers.get("retry-after")
        if retry_after:
            try:
                return min(120.0, max(1.0, float(retry_after)))
            except ValueError:
                pass

        if status in (403, 429) and headers.get("x-ratelimit-remaining") == "0":
            reset_ts = headers.get("x-ratelimit-reset")
            if reset_ts:
                try:
                    wait = float(reset_ts) - time.time() + 1.0
                    if wait > 0:
                        return min(120.0, wait)
                except ValueError:
                    pass

        base = min(60.0, float(2 ** attempt))
        return base + random.uniform(0.1, 0.75)

    def request(self, method: str, path_or_url: str) -> tuple[int, Any, dict[str, str], str]:
        """
        Executes a GitHub API request with retries and rate-limit coordination.
        Returns (status_code, parsed_json_or_none, lowercased_headers, error_message).
        """
        if path_or_url.startswith("https://") or path_or_url.startswith("http://"):
            parsed = urllib.parse.urlparse(path_or_url)
            path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        else:
            path = "/" + path_or_url.lstrip("/")

        req_headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
            "Connection": "keep-alive",
        }

        last_err = ""
        for attempt in range(self.max_retries + 1):
            self._wait_for_cooldown()
            try:
                conn = self._get_conn()
                conn.request(method, path, headers=req_headers)
                resp = conn.getresponse()
                raw_body = resp.read()
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            except (OSError, http.client.HTTPException) as exc:
                self._reset_conn()
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    delay = min(30.0, float(2 ** attempt)) + random.uniform(0.1, 0.5)
                    time.sleep(delay)
                    continue
                return 0, None, {}, last_err

            text_body = raw_body.decode("utf-8", errors="replace").strip() if raw_body else ""
            data = None
            if text_body:
                try:
                    data = json.loads(text_body)
                except json.JSONDecodeError:
                    data = None

            # Proactive gentle throttle when approaching primary rate limit
            rem_header = resp_headers.get("x-ratelimit-remaining")
            if rem_header is not None:
                try:
                    if int(rem_header) <= 25:
                        self._set_cooldown(1.0)
                except ValueError:
                    pass

            is_rate_limited = status == 429 or (
                status == 403
                and (
                    resp_headers.get("x-ratelimit-remaining") == "0"
                    or "retry-after" in resp_headers
                    or "rate limit" in text_body.lower()
                )
            )
            is_transient = status in (500, 502, 503, 504)

            if is_rate_limited:
                delay = self._compute_retry_delay(attempt, status, resp_headers)
                self._set_cooldown(delay)
                if attempt < self.max_retries:
                    time.sleep(delay)
                    continue
            elif is_transient and attempt < self.max_retries:
                delay = self._compute_retry_delay(attempt, status, resp_headers)
                time.sleep(delay)
                continue

            if 200 <= status < 300:
                return status, data, resp_headers, ""

            msg = ""
            if isinstance(data, dict) and data.get("message"):
                msg = str(data["message"])
            else:
                msg = text_body[:200]
            return status, data, resp_headers, f"HTTP {status}: {msg}"

        return 0, None, {}, last_err or "Exhausted retries"

    def paginate(self, path: str, item_key: str | None = None) -> tuple[list[dict[str, Any]], str]:
        """Follows GitHub Link rel='next' headers until all pages are retrieved."""
        items: list[dict[str, Any]] = []
        next_target: str | None = path

        while next_target:
            status, data, headers, err = self.request("GET", next_target)
            if status < 200 or status >= 300:
                return items, err or f"HTTP {status}"

            if item_key is None:
                if not isinstance(data, list):
                    return items, "Unexpected non-list JSON response"
                batch = data
            else:
                if not isinstance(data, dict):
                    return items, "Unexpected non-object JSON response"
                batch = data.get(item_key, [])
                if not isinstance(batch, list):
                    return items, f"Unexpected non-list field '{item_key}'"

            items.extend(batch)

            link_header = headers.get("link", "")
            match = _LINK_NEXT_RE.search(link_header)
            next_target = match.group(1) if match else None

        return items, ""


def get_auth_token() -> str | None:
    """Retrieves auth token from environment variables or local gh CLI."""
    for env_name in ("PAT_ORBIT", "PAT_JANITOR", "GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    try:
        res = subprocess.run(
            ["gh", "auth", "token"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return None


def discover_all_repositories(client: GitHubAPIClient, owner: str = DEFAULT_OWNER) -> list[str]:
    """Dynamically discovers all repositories owned by the requested owner."""
    status, user_data, _, err = client.request("GET", "user")
    token_login = (
        user_data.get("login", "").strip().lower()
        if status == 200 and isinstance(user_data, dict)
        else ""
    )
    if token_login and token_login == owner.lower():
        endpoint = "user/repos?per_page=100&affiliation=owner"
    else:
        endpoint = f"users/{urllib.parse.quote(owner)}/repos?per_page=100&type=owner"

    repos, list_err = client.paginate(endpoint)
    if list_err:
        raise RuntimeError(f"Repository discovery failed: {list_err}")
    return sorted({r["name"] for r in repos if isinstance(r, dict) and r.get("name")})


def purge_caches_for_repo(
    client: GitHubAPIClient,
    owner: str,
    repo_name: str,
    live: bool,
) -> tuple[int, float, list[str]]:
    """Purges all Actions caches for a repository across all pages."""
    caches, err = client.paginate(
        f"repos/{owner}/{repo_name}/actions/caches?per_page=100",
        item_key="actions_caches",
    )
    if err:
        return 0, 0.0, [f"list caches failed: {err}"]

    deleted = 0
    freed_mb = 0.0
    errors: list[str] = []
    log_lines: list[str] = []

    for c in caches:
        cid = c.get("id")
        if cid is None:
            continue
        key = c.get("key", "")
        size_mb = round(c.get("size_in_bytes", 0) / 1048576, 2)
        if live:
            status, _, _, del_err = client.request(
                "DELETE",
                f"repos/{owner}/{repo_name}/actions/caches/{cid}",
            )
            if 200 <= status < 300:
                deleted += 1
                freed_mb += size_mb
                log_lines.append(f"  [DELETED CACHE] {repo_name} -> ID {cid} ({size_mb} MB, {key})")
            elif status != 404:
                errors.append(f"delete cache {cid} failed: {del_err}")
        else:
            deleted += 1
            freed_mb += size_mb
            log_lines.append(f"  [DRY-RUN CACHE] {repo_name} -> ID {cid} ({size_mb} MB, {key})")

    if log_lines:
        safe_print("\n".join(log_lines))
    return deleted, freed_mb, errors


def purge_runs_for_repo(
    client: GitHubAPIClient,
    owner: str,
    repo_name: str,
    live: bool,
    keep_count: int,
) -> tuple[int, int, list[str]]:
    """
    Purges older completed workflow runs, strictly preserving:
      1. ALL non-completed runs (in_progress, queued, waiting, pending, requested, action_required).
      2. The latest `keep_count` completed runs per workflow_id.
    """
    all_runs, err = client.paginate(
        f"repos/{owner}/{repo_name}/actions/runs?per_page=100",
        item_key="workflow_runs",
    )
    if err:
        return 0, 0, [f"list runs failed: {err}"]
    if not all_runs:
        return 0, 0, []

    # Deduplicate by run ID in case offset pagination shifted while new runs arrived
    deduped_runs: dict[Any, dict[str, Any]] = {}
    for r in all_runs:
        rid = r.get("id")
        if rid is not None and rid not in deduped_runs:
            deduped_runs[rid] = r

    runs_by_workflow: dict[Any, list[dict[str, Any]]] = {}
    for r in deduped_runs.values():
        wid = r.get("workflow_id")
        runs_by_workflow.setdefault(wid, []).append(r)

    runs_to_keep: list[dict[str, Any]] = []
    runs_to_delete: list[dict[str, Any]] = []

    for w_runs in runs_by_workflow.values():
        w_runs.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        # Strict immunity: only status == "completed" may ever be deleted
        non_completed = [r for r in w_runs if r.get("status") != "completed"]
        completed = [r for r in w_runs if r.get("status") == "completed"]

        runs_to_keep.extend(non_completed)
        if keep_count > 0:
            runs_to_keep.extend(completed[:keep_count])
            runs_to_delete.extend(completed[keep_count:])
        else:
            runs_to_delete.extend(completed)

    log_lines: list[str] = []
    for k in runs_to_keep:
        log_lines.append(
            f"  [PRESERVED] {repo_name} -> Run #{k.get('run_number')} "
            f"('{k.get('name')}', Status: {k.get('status')})"
        )

    deleted_count = 0
    errors: list[str] = []
    for d in runs_to_delete:
        rid = d.get("id")
        rnum = d.get("run_number")
        wname = d.get("name")
        if live:
            status, _, _, del_err = client.request(
                "DELETE",
                f"repos/{owner}/{repo_name}/actions/runs/{rid}",
            )
            if 200 <= status < 300:
                deleted_count += 1
                log_lines.append(f"  [DELETED RUN] {repo_name} -> Run #{rnum} ('{wname}')")
            elif status != 404:
                errors.append(f"delete run #{rnum} ({rid}) failed: {del_err}")
        else:
            deleted_count += 1
            log_lines.append(f"  [DRY-RUN RUN] {repo_name} -> Run #{rnum} ('{wname}')")

    if log_lines:
        safe_print("\n".join(log_lines))
    return len(runs_to_keep), deleted_count, errors


def process_repository(
    client: GitHubAPIClient,
    owner: str,
    repo_name: str,
    live: bool,
    keep_count: int,
    skip_caches: bool = False,
) -> RepoPruneResult:
    """Processes caches and workflow runs for a single repository."""
    result = RepoPruneResult(repo=repo_name)
    if not skip_caches:
        c_del, freed_mb, c_errs = purge_caches_for_repo(client, owner, repo_name, live=live)
        result.caches_deleted = c_del
        result.freed_mb = freed_mb
        result.errors.extend(c_errs)

    kept, r_del, r_errs = purge_runs_for_repo(
        client, owner, repo_name, live=live, keep_count=keep_count
    )
    result.runs_kept = kept
    result.runs_deleted = r_del
    result.errors.extend(r_errs)
    return result


def write_github_step_summary(
    owner: str,
    results: list[RepoPruneResult],
    live: bool,
    elapsed_sec: float,
    workers: int,
) -> None:
    """Outputs rich Markdown summary to GitHub Actions Step Summary."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    total_caches = sum(r.caches_deleted for r in results)
    total_freed = sum(r.freed_mb for r in results)
    total_kept = sum(r.runs_kept for r in results)
    total_deleted = sum(r.runs_deleted for r in results)
    total_errors = sum(len(r.errors) for r in results)

    mode_label = "Live Execution" if live else "Dry-Run Simulation"
    lines = [
        "## 🛰️ SentinelOrbit: Fleet Storage & Run Purge Report",
        f"**Mode:** {mode_label} | **Account:** `{owner}` | **Workers:** `{workers}` | **Duration:** `{elapsed_sec:.1f}s`",
        "",
        "### 📈 Overall Totals",
        f"- **Repositories Scanned:** `{len(results)}`",
        f"- **Cache Storage Freed:** `{round(total_freed, 2)} MB` (~`{round(total_freed / 1024, 2)} GB`)",
        f"- **Caches Purged:** `{total_caches}`",
        f"- **Latest / In-Flight Runs Preserved:** `{total_kept}`",
        f"- **Historical Runs Purged:** `{total_deleted}`",
        f"- **API Errors:** `{total_errors}`",
        "",
        "### 📦 Repository Breakdown",
        "| Repository | Caches Purged | Freed Storage | Runs Kept | Runs Purged | Errors |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ]

    active = [
        r for r in results
        if r.caches_deleted > 0 or r.runs_deleted > 0 or r.errors
    ]
    if not active:
        lines.append("| *All scanned repositories clean* | 0 | 0 MB | - | 0 | 0 |")
    else:
        for r in sorted(active, key=lambda x: x.repo.lower()):
            lines.append(
                f"| **{r.repo}** | {r.caches_deleted} | {round(r.freed_mb, 2)} MB | "
                f"{r.runs_kept} | {r.runs_deleted} | {len(r.errors)} |"
            )

    if total_errors:
        lines.append("")
        lines.append("### ⚠️ Errors")
        for r in results:
            for e in r.errors:
                lines.append(f"- `{r.repo}`: {e}")

    with open(summary_path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Multi-threaded GitHub Actions cache and historical workflow run pruner"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute mutating deletions on GitHub API (default: dry-run)",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=1,
        help="Number of latest completed runs to keep per workflow (default: 1)",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help="Target specific repository name(s); repeatable or comma-separated (default: all account repos)",
    )
    parser.add_argument(
        "--exclude-cache-repo",
        action="append",
        default=[],
        help="Skip cache pruning for specific repository name(s) while still pruning old runs",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Concurrent worker threads (1-16, default: 8)",
    )
    parser.add_argument(
        "--owner",
        default=DEFAULT_OWNER,
        help=f"GitHub account owner (default: {DEFAULT_OWNER})",
    )
    args = parser.parse_args(argv)
    if args.keep < 0:
        parser.error("--keep must be >= 0")
    args.workers = max(1, min(16, args.workers))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    started = time.monotonic()

    token = get_auth_token()
    if not token:
        sys.stderr.write(
            "[FATAL] No GitHub auth token found (set PAT_ORBIT, PAT_JANITOR, GH_TOKEN, or authenticate gh CLI).\n"
        )
        return 1

    client = GitHubAPIClient(token=token)
    mode = "LIVE EXECUTION" if args.live else "DRY-RUN (Safe Simulation)"
    safe_print("=" * 68)
    safe_print(f" 🛰️ SentinelOrbit: Fleet Storage & Run Pruner v2.1 ({mode})")
    safe_print("=" * 68)

    explicit_repos: list[str] = []
    for entry in args.repo:
        for item in entry.split(","):
            item = item.strip()
            if item:
                explicit_repos.append(item)

    if args.repo and not explicit_repos:
        sys.stderr.write("[FATAL] --repo was provided without any valid repository names.\n")
        return 1

    if explicit_repos:
        repos = sorted(set(explicit_repos))
        safe_print(f"Targeted mode: processing {len(repos)} repository(ies): {', '.join(repos)}\n")
    else:
        safe_print(f"Discovering all repositories owned by {args.owner} via GitHub API...")
        try:
            repos = discover_all_repositories(client, owner=args.owner)
        except RuntimeError as exc:
            sys.stderr.write(f"[FATAL] {exc}\n")
            return 1
        safe_print(f"Discovered {len(repos)} repositories under {args.owner}.\n")

    skip_cache_set = {
        name.strip().lower()
        for entry in args.exclude_cache_repo
        for name in entry.split(",")
        if name.strip()
    }

    worker_count = min(args.workers, max(1, len(repos)))
    results: list[RepoPruneResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {
            pool.submit(
                process_repository,
                client,
                args.owner,
                repo_name,
                args.live,
                args.keep,
                repo_name.lower() in skip_cache_set,
            ): repo_name
            for repo_name in repos
        }
        for future in concurrent.futures.as_completed(future_map):
            repo_name = future_map[future]
            try:
                results.append(future.result())
            except Exception as exc:
                results.append(RepoPruneResult(repo=repo_name, errors=[f"unhandled exception: {exc}"]))

    results.sort(key=lambda r: r.repo.lower())
    elapsed = time.monotonic() - started

    total_caches = sum(r.caches_deleted for r in results)
    total_freed = sum(r.freed_mb for r in results)
    total_kept = sum(r.runs_kept for r in results)
    total_deleted = sum(r.runs_deleted for r in results)
    total_errors = sum(len(r.errors) for r in results)

    safe_print("\n" + "=" * 68)
    safe_print(f" SUMMARY - {mode} ({elapsed:.1f}s, {worker_count} workers)")
    safe_print("=" * 68)
    safe_print(f" Total Repositories Processed:   {len(results)}")
    safe_print(f" Total Caches Purged:            {total_caches}")
    safe_print(f" Total Cache Storage Freed:      {round(total_freed, 2)} MB (~{round(total_freed / 1024, 2)} GB)")
    safe_print(f" Total Runs Preserved:           {total_kept}")
    safe_print(f" Total Historical Runs Purged:   {total_deleted}")
    safe_print(f" Total API Errors:               {total_errors}")
    safe_print("=" * 68)

    write_github_step_summary(args.owner, results, args.live, elapsed, worker_count)
    return 1 if total_errors > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
