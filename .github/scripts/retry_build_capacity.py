"""Retry only the original Fotonervic main Build that never acquired a runner."""

import json
import os
import re
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = "hothsys/fotonervic"
BUILD = ".github/workflows/build.yml"
ROOT = f"/repos/{REPO}"
API = "https://api.github.com"
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"


class RetryUnconfirmed(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, token):
        self.token = token
        self.opener = build_opener(NoRedirect())

    def request(self, path, method="GET"):
        # Only fixed GitHub API paths and validated numeric IDs reach this method.
        with self.opener.open(
            Request(
                API + path,
                method=method,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            ),
            timeout=12,
        ) as response:
            if method == "POST":
                return response.status
            return json.load(response)


def pages(get, path, key=None):
    """Read every page; a partial, inconsistent or oversized result is not proof."""
    items = []
    totals = set()
    for page in range(1, 21):
        result = get(f"{path}?per_page=100&page={page}")
        if key is not None:
            totals.add(result["total_count"])
            result = result[key]
        if not isinstance(result, list) or len(result) > 100:
            raise ValueError("invalid page")
        items.extend(result)
        if len(result) < 100:
            if key is not None and totals != {len(items)}:
                raise ValueError("incomplete job list")
            return items
    raise ValueError("page limit reached")


def original_build(run):
    return (
        type(run.get("id")) is int
        and run["id"] > 0
        and run.get("name") == "Build"
        and run.get("path") == BUILD
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("status") == "completed"
        # All observed no-runner cases ended as failure. Don't revive runs
        # that GitHub marked cancelled, even if the jobs never started.
        and run.get("conclusion") == "failure"
        and run.get("run_attempt") == 1
        and (run.get("head_repository") or {}).get("full_name") == REPO
        and (run.get("repository") or {}).get("full_name") == REPO
        and isinstance(run.get("head_sha"), str)
        and re.fullmatch(r"[0-9a-f]{40}", run["head_sha"]) is not None
    )


def capacity_only(get, run_path, sha):
    jobs = pages(get, f"{run_path}/attempts/1/jobs", "jobs")
    if not jobs or len({job["id"] for job in jobs}) != len(jobs):
        return False
    cancelled = []
    for job in jobs:
        if job.get("status") != "completed" or job.get("head_sha") != sha:
            return False
        if job.get("conclusion") in {"success", "skipped", "neutral"}:
            continue
        if (
            job.get("conclusion") != "cancelled"
            or job.get("runner_id") != 0
            or job.get("steps") != []
            or job.get("labels") != ["macos-latest"]
        ):
            return False
        match = re.fullmatch(
            re.escape(API + ROOT) + r"/check-runs/([1-9][0-9]*)",
            job.get("check_run_url") or "",
        )
        if not match:
            return False
        cancelled.append(match[1])
    return bool(cancelled) and all(
        any(
            a.get("annotation_level") == "failure" and a.get("message", "").strip() == NO_RUNNER
            for a in pages(get, f"{ROOT}/check-runs/{check_id}/annotations")
        )
        for check_id in cancelled
    )


def retry(api, event):
    run = event.get("workflow_run", {})
    if not original_build(run):
        return "Skipped: not the original main Build failure."
    sha = run["head_sha"]
    path = f"{ROOT}/actions/runs/{run['id']}"
    get = api.request
    if not capacity_only(get, path, sha):
        return "Skipped: no explicit runner allocation failure."
    # The workflow serializes this repository's automated events by run ID.
    # Recheck both values at the point of action; GitHub does not offer an
    # atomic expected-attempt guard against a separate actor's manual retry.
    if get(f"{ROOT}/git/ref/heads/main")["object"]["sha"] != sha:
        return "Skipped: not the current main commit."
    fresh = get(path)
    if not original_build(fresh) or fresh["id"] != run["id"] or fresh["head_sha"] != sha:
        return "Skipped: run no longer eligible."
    try:
        status = api.request(f"{path}/rerun-failed-jobs", method="POST")
    except (OSError, ValueError):
        raise RetryUnconfirmed(
            "Retry response not confirmed; inspect the run, do not repeat blindly."
        ) from None
    if status != 201:
        raise RetryUnconfirmed(
            "Retry response not confirmed; inspect the run, do not repeat blindly."
        )
    return "Accepted: one retry request for the original Build."


def main():
    if os.environ.get("GITHUB_RUN_ATTEMPT") != "1":
        print("Skipped: the retry workflow itself is not on its first attempt.")
        return 0
    try:
        with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as event_file:
            print(retry(GitHub(os.environ["GH_TOKEN"]), json.load(event_file)))
    except RetryUnconfirmed as exc:
        print(f"::error::{exc}")
        return 1
    except (KeyError, OSError, TypeError, ValueError):
        print("::error::Could not verify the original Build; no retry requested.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
