# 🛰️ SentinelOrbit — Autonomous Fleet Upstream Sync & Storage Hygiene Satellite

[![Ecosystem](https://img.shields.io/badge/Ecosystem-Sentinel--Labs-blue?style=for-the-badge&logo=shield)](https://github.com/varunagarwal-pro)
[![Security](https://img.shields.io/badge/Security-Isolated%20PAT%20Fortress-red?style=for-the-badge&logo=securityscorecard)](https://github.com/varunagarwal-pro/SentinelOrbit)
[![Runner-Cost](https://img.shields.io/badge/Runner%20Cost-0%20Min%20(Free%20Tier)-brightgreen?style=for-the-badge&logo=githubactions)](https://github.com/varunagarwal-pro/SentinelOrbit/actions)
[![Fleet-Scope](https://img.shields.io/badge/Fleet%20Scope-47%20Repositories-orange?style=for-the-badge&logo=git)](https://github.com/varunagarwal-pro)
[![Upstream-Sync](https://img.shields.io/badge/Upstream%20Sync-41%20Enrolled%20Repos-blueviolet?style=for-the-badge&logo=gitkraken)](https://github.com/varunagarwal-pro/SentinelOrbit/actions/workflows/fleet-upstream-sync.yml)
[![Status](https://img.shields.io/badge/Status-Active%20Production-success?style=for-the-badge)](https://github.com/varunagarwal-pro/SentinelOrbit/actions)

> **📌 Document Authority:** Canonical architecture, operational runbook, and security boundary for **SentinelOrbit**.  
> **📅 Version:** 2.1.0 (Parallel Sharded Matrix + Multi-Threaded Pruner Architecture)  
> **👤 Lead Maintainer:** Varun Agarwal (Sentinel Labs)

---

## 🌌 1. System Overview & Architectural Purpose

**`SentinelOrbit`** serves as the autonomous, serverless satellite orbiting the entire **Sentinel Labs** superproject ecosystem. Running inside GitHub Actions on a public repository, it leverages **100% free and unlimited public runner minutes** to execute two mission-critical automated pipelines across every repository under [`@varunagarwal-pro`](https://github.com/varunagarwal-pro):

1. **🛰️ Engine 1: Fleet Upstream Synchronization (`fleet-upstream-sync.yml`)**  
   Continuously monitors, mirrors, and stages incoming code from upstream open-source projects enrolled in `SentinelLabs/upstream/fleet.toml` using a 3-stage `plan → sharded matrix sync (max-parallel: 8) → fan-in digest` pipeline (targeted single-repo dispatches and unsharded runs notify directly via `cli.py` and skip the fan-in `digest` job).
2. **🧹 Engine 2: Account Storage & Workflow Run Pruner (`fleet-storage-prune.yml`)**  
   Enforces a strict 0 MB GitHub Actions cache ceiling and purges historical completed run backlogs across all account repositories under `@varunagarwal-pro`.

```
                                  ╔═════════════════════════════════════════════╗
                                  ║               SENTINEL-ORBIT                ║
                                  ║    (Autonomous Zero-Cost Fleet Satellite)   ║
                                  ╚═════════════════════════════════════════════╝
                                                         │
                                    [ 100% Free & Unlimited Actions Minutes ]
                                                         │
                   ┌─────────────────────────────────────┴─────────────────────────────────────┐
                   │                                                                           │
                   ▼                                                                           ▼
 ┌───────────────────────────────────────────┐               ┌───────────────────────────────────────────┐
 │ 🛰️ ENGINE 1: FLEET UPSTREAM SYNC          │               │ 🧹 ENGINE 2: STORAGE & RUN PRUNER         │
 │ • Schedule: every 30 minutes              │               │ • Trigger: Event-Chained (workflow_run)   │
 │ • Enrolled Fleet Repositories (fleet.toml)│──────────────►│ • Fallback Schedule: 04:00 UTC (09:30 IST)│
 │ • Tiers A, B, C & X Integration           │  (Auto-fires  │ • Dynamically Scans 100% Account Repos    │
 │ • upstream-mirror fast-forward only       │  on complete) │ • 0 MB Actions Cache Ceiling              │
 │ • Dispatches Alerts to @VarunOpsBot       │               │ • In-Flight Run Immunity Shield           │
 └───────────────────────────────────────────┘               └───────────────────────────────────────────┘
```

> [!IMPORTANT]
> **Zero Billable Runner Minute Impact:**  
> By deploying `SentinelOrbit` as a dedicated public satellite, GitHub Actions provides **unlimited, 100% free runner minutes**. Zero minutes are consumed from your private 2,000-minute monthly organization allowance, reserving private quotas exclusively for application builds, tests, and deployments.

---

## 🛰️ 2. Engine 1: Fleet Upstream Sync Architecture

The Upstream Sync Engine operates in accordance with the master governance policy defined in `SentinelCore/Docs/Upstream-Repo-Sync.md`. It dynamically checks out the Python fleet engine and `upstream/fleet.toml` from `SentinelLabs` using secret `FLEET_SYNC_PAT` and executes preflight AST linting and unit tests before orchestrating fleet changes.

### 🏢 Four-Tier Repository Governance Matrix

| Tier | Role | Count | Synchronization Strategy | Operational Guardrails |
| :---: | :--- | :---: | :--- | :--- |
| **Tier A** | **Pure Mirrors** | **44** | Fast-forward only directly to upstream HEAD when `ahead == 0`. | Zero local custom code and **only the fork branch**; stray branches are reported and pruned. GitHub Actions are disabled on mirrors to prevent duplicate CI runs and noise. |
| **Tier B** | **Curated Downstreams** | **2** | Reset mirror branch to upstream (`upstream-mirror`). Working branch (`dev`/`main`) is never touched. | Triage issue tracks pending commits against a cryptographic SHA ledger (`upstream/ledgers/`). Ports applied by hand. |
| **Tier C** | **Customised Forks** | **10** | **Mirror only:** fast-forward `upstream-mirror`, then open one "upstream moved" issue when `main`/`master` has not absorbed it. | The engine never opens a PR and never writes `custom`, topic branches or `main`. You rebase `custom` and the topic branches onto the mirror and merge them into `main`. |
| **Tier X** | **Frozen / Isolated** | **3** | Excluded from upstream automation (e.g. `Blokada-TV`). | Independent codebase; unconfirmed or archived upstream. |

### 🌿 The Branch Model (Tier C)

For Tier C repositories incoming code only ever lands on `upstream-mirror`:

```
upstream (remote) ────► upstream-mirror (100% pure, fast-forward only)
                              │  (base of every branch below moves with it)
        ┌─────────────────────┼─────────────────────┐
        ▼                     ▼                     ▼
  feat/* fix/* perf/*       custom            (mirror itself)
  (changes + upstream PRs)  (your customizations, no PRs, unrelated to sync)
        │ accepted: deleted    │
        │ rejected: → custom   │
        └──────────┬───────────┴────────────┘
                   ▼  (merge only, never direct edits/PRs)
              main / master  → build, test, publish
```

* **No automation opens PRs.** There is no `upstream-try-merge` branch any more.
* **Alerting & Digest:** Results are reported in real-time to `@VarunOpsBot` via Telegram with explicit status badges (`UP-TO-DATE`, `SYNCED`, `BEHIND`, `PENDING`). Full model: `Docs/Upstream-Sync-Manual.md` section 0 in `SentinelLabs`.

---

## 🧹 3. Engine 2: Account Storage & Run Hygiene

The Storage & Run Pruner runs serverless across all repositories under [`@varunagarwal-pro`](https://github.com/varunagarwal-pro) using Python 3.13 with zero third-party dependencies, persistent per-thread HTTPS keep-alive connections, `ThreadPoolExecutor(max_workers=8)`, and shared rate-limit backoff.

### 🎯 Core Capabilities:
* **0 MB Cache Ceiling:** Purges all listed GitHub Actions caches across all pages (`Link: rel="next"`), including fresh caches, maintaining a 0 MB storage quota (use `dry_run: true` to simulate first).
* **Latest Run Preservation:** Groups historical runs by workflow ID and preserves the latest `keep_runs` completed runs for every active workflow, cleanly deleting obsolete historical backlogs.
* **In-Flight Safety Shield:** Only runs with `status == "completed"` are eligible for deletion; `in_progress`, `queued`, `waiting`, `pending`, `requested`, and `action_required` runs are **strictly immune**.
* **Scoped Event-Chained Trigger:** On `workflow_run` after the 30-minute Upstream Sync, it sweeps **only `SentinelOrbit`** (~2 API calls, <2s); full-account sweeps run every 6 hours (`20 */6 * * *`).

---

## ⏱️ 4. Execution Schedules & Trigger Modes

| Pipeline | Workflow File | Trigger Types | Original Schedule (UTC) | Indian Standard Time (IST, UTC+5:30) |
| :--- | :--- | :--- | :--- | :--- |
| **Upstream Sync Engine** | `fleet-upstream-sync.yml` | Scheduled Cron + Manual Dispatch | `7,37 * * * *` (Every 30 min) | **Every 30 min (:07 & :37 IST)** |
| **Storage & Run Pruner** | `fleet-storage-prune.yml` | Event Chained (`workflow_run` → `SentinelOrbit` only) + 6h Cron + Manual Dispatch | `20 */6 * * *` (Every 6 hours) | **05:50, 11:50, 17:50, 23:50 IST** |

### Manual Dispatch Parameters:

#### 1. Upstream Sync Engine:
* `mode`: `apply` (fast-forward mirrors & open triage issues) or `check` (read-only audit dry run).
* `repo`: Optional single repository name to target (leave blank to run the entire enrolled fleet).
* `shards`: Number of parallel matrix shards for full fleet runs (`1–10`, default `6`).
* `skip_tests`: Skip `pytest` in the `plan` job (`lint` always runs).

#### 2. Storage & Run Pruner:
* `dry_run`: `true` for simulated non-destructive audit, `false` for live purge.
* `keep_runs`: Number of completed runs to retain per workflow (`0+`, default `1`).
* `repo`: Optional single repository to target (blank = full account).
* `workers`: Concurrent worker threads (`1–16`, default `8`).

---

## 🔒 5. Security Boundary & Access Isolation

`SentinelOrbit` operates under strict least-privilege security controls:

* **Engine & Policy Isolation:** Source code for the fleet engine and `fleet.toml` live securely in the private `SentinelLabs` repository. `SentinelOrbit` checks them out into ephemeral runner memory using secret `FLEET_SYNC_PAT` and never retains copies in public storage.
* **Granular Secrets:**
  * `FLEET_SYNC_PAT`: Scoped Fine-Grained Personal Access Token with repository contents and pull request permissions.
  * `PAT_ORBIT` / `PAT_JANITOR`: Dedicated token scoped exclusively for Actions cache and run pruning.
  * `VARUN_OPS_BOT_TOKEN` & `TELEGRAM_CHAT_ID`: Encrypted bot credentials for Telegram dispatch.
* **External PR Isolation:** Workflows in this repository ignore external pull requests (`pull_request`), physically barring third-party code from accessing runner secrets.

---

## 🤝 6. Governance & Master Superproject Linkage

`SentinelOrbit` is an autonomous operational satellite to the master [**SentinelLabs**](https://github.com/varunagarwal-pro/SentinelLabs) ecosystem.

* **Master Upstream Specification:** `SentinelCore/Docs/Upstream-Repo-Sync.md`
* **Fleet Configuration:** `SentinelLabs/upstream/fleet.toml`
* **Fleet Engine Source:** `SentinelLabs/tools/upstream/`
* **Local Pruner Script:** `SentinelLabs/tools/prune_account_storage.py`

## Developers & Co-Developers

- **Developer:** Varun Agarwal ([@varunagarwal-pro](https://github.com/varunagarwal-pro))
- **Co-Developers:** Gemini, Claude, GitHub Copilot
