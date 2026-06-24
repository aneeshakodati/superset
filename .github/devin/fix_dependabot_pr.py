#!/usr/bin/env python3
"""Dispatch a failing Dependabot PR to the Devin API to fix the breaking change.

Trigger:  GitHub `workflow_run` (CI) completed with conclusion == failure on a
          `dependabot/*` branch (see .github/workflows/devin-dependabot-fix.yml).
Flow:     Dependabot opens a bump PR -> CI fails -> Devin diagnoses the breaking
          change and pushes fix commits to the PR branch so CI goes green -> the
          auto-merge gate merges it once green.

Guards (the difference between a demo and a runaway bill / infinite loop):
  * Idempotency  - one dispatch per head SHA (marker comment keyed by SHA).
  * Attempt cap  - give up after MAX_ATTEMPTS Devin pushes on the same PR. Without
                   this, each Devin commit re-fails CI -> re-triggers -> loops forever.
  * Concurrency  - bail if too many PRs are already in progress.
  * Scope policy - the prompt forbids changing the chosen version, touching other
                   deps, changing behavior, or merging.

EXAMPLE: the create-session + poll/webhook shape is stable, but verify exact Devin
endpoint paths and payload fields against the current docs (https://docs.devin.ai).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

MARKER = "<!-- devin-depfix:"  # rendered as "<!-- devin-depfix: <sha> -->"


def env(name: str, default: str | None = None, required: bool = False) -> str:
    val = os.environ.get(name, default)
    if required and not val:
        sys.exit(f"::error::missing required env var {name}")
    return val  # type: ignore[return-value]


def gh_api(method: str, path: str, token: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"https://api.github.com{path}", data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "devin-depfix-bot")
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req) as resp:
        body = resp.read().decode()
        return json.loads(body) if body else {}


def devin_create_session(api_base: str, api_key: str, prompt: str) -> dict:
    data = json.dumps({"prompt": prompt, "idempotent": True}).encode()
    req = urllib.request.Request(f"{api_base}/sessions", data=data, method="POST")
    req.add_header("Authorization", f"Bearer {api_key}")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "devin-depfix-bot")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())


def find_pr_number(repo: str, sha: str, token: str, run: dict) -> int | None:
    for pr in run.get("pull_requests") or []:  # populated for same-repo PRs
        return pr["number"]
    prs = gh_api("GET", f"/repos/{repo}/commits/{sha}/pulls", token)
    return prs[0]["number"] if prs else None


def build_prompt(repo: str, pr: dict, branch: str, run_name: str, run_url: str) -> str:
    n = pr["number"]
    return f"""A Dependabot pull request in `{repo}` is failing CI and needs a fix.

## PR #{n}: {pr['title']}
- Branch: `{branch}`
- Failing CI workflow: {run_name}
- Run logs: {run_url}

## Your task
1. Check out the PR branch `{branch}`.
2. Read the CI failure logs and diagnose why this dependency upgrade broke the build/tests.
3. Adapt the repository's code to the upgraded dependency so the build and tests pass.
4. Push your commits to `{branch}` (the existing PR). Do NOT open a new PR.

## Scope policy (hard limits — do not exceed)
- Do NOT change the dependency version Dependabot chose, and do NOT upgrade any other deps.
- Only adapt code to make the proposed bump work — no unrelated refactors or behavior changes.
- Do NOT merge the PR; a separate auto-merge gate decides that once CI is green.
- If the upgrade cannot work without a major or behavioral change, STOP and comment on PR #{n}
  explaining what a human needs to decide.
"""


def main() -> None:
    token = env("GITHUB_TOKEN", required=True)
    api_key = env("DEVIN_API_KEY", required=True)
    api_base = env("DEVIN_API_BASE", "https://api.devin.ai/v1")
    repo = env("GITHUB_REPOSITORY", required=True)
    in_progress_label = env("IN_PROGRESS_LABEL", "devin:in-progress")
    max_concurrent = int(env("MAX_CONCURRENT", "3"))
    max_attempts = int(env("MAX_ATTEMPTS", "2"))

    event = json.load(open(env("GITHUB_EVENT_PATH", required=True)))
    run = event["workflow_run"]

    # The workflow `if:` already filters, but re-check so the script is safe standalone.
    if run.get("conclusion") != "failure":
        print("CI did not fail; nothing to do.")
        return
    branch = run.get("head_branch", "")
    if not branch.startswith("dependabot/"):
        print(f"branch '{branch}' is not a Dependabot branch; skipping.")
        return
    sha = run["head_sha"]

    pr_number = find_pr_number(repo, sha, token, run)
    if not pr_number:
        print("no PR associated with this run; skipping.")
        return
    pr = gh_api("GET", f"/repos/{repo}/pulls/{pr_number}", token)
    if pr.get("state") != "open":
        print(f"PR #{pr_number} not open; skipping.")
        return

    # Idempotency + attempt cap, both via marker comments.
    comments = gh_api("GET", f"/repos/{repo}/issues/{pr_number}/comments", token)
    markers = [c for c in comments if MARKER in (c.get("body") or "")]
    if any(f"{MARKER} {sha}" in (c.get("body") or "") for c in markers):
        print(f"already dispatched for sha {sha[:7]}; skipping.")
        return
    if len(markers) >= max_attempts:
        gh_api("POST", f"/repos/{repo}/issues/{pr_number}/comments", token,
               {"body": f"\U0001f6d1 Devin already attempted this PR {len(markers)} time(s) "
                        f"(cap {max_attempts}). Leaving for a human."})
        print(f"attempt cap reached for #{pr_number}.")
        return

    # Concurrency cap.
    q = urllib.parse.quote(f'repo:{repo} is:pr is:open label:"{in_progress_label}"')
    in_flight = gh_api("GET", f"/search/issues?q={q}", token).get("total_count", 0)
    if in_flight >= max_concurrent:
        print(f"{in_flight}/{max_concurrent} sessions in flight; deferring #{pr_number}.")
        return

    prompt = build_prompt(repo, pr, branch, run.get("name", "CI"), run.get("html_url", ""))
    try:
        session = devin_create_session(api_base, api_key, prompt)
    except urllib.error.HTTPError as e:
        detail = e.read().decode()
        gh_api("POST", f"/repos/{repo}/issues/{pr_number}/comments", token,
               {"body": f"❌ Failed to start Devin session ({e.code}).\n```\n{detail[:500]}\n```"})
        sys.exit(f"::error::Devin API {e.code}: {detail}")

    sid = session.get("session_id", "unknown")
    surl = session.get("url", "")
    gh_api("POST", f"/repos/{repo}/issues/{pr_number}/labels", token, {"labels": [in_progress_label]})
    gh_api("POST", f"/repos/{repo}/issues/{pr_number}/comments", token,
           {"body": f"{MARKER} {sha} -->\n"
                    f"\U0001f916 **Devin is fixing this Dependabot upgrade.**\n\n"
                    f"- Session: {surl or sid}\n"
                    f"- Attempt {len(markers) + 1}/{max_attempts} · scope: this bump only · no merge\n\n"
                    f"It will push fixes to `{branch}`; the auto-merge gate takes over once CI is green."})
    print(f"dispatched PR #{pr_number} (sha {sha[:7]}) -> Devin session {sid}")


if __name__ == "__main__":
    main()
