"""Fixture tests for Build retry decisions; no live API calls."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from retry_build_capacity import API, BUILD, NO_RUNNER, REPO, ROOT, retry

SHA = "a" * 40
RUN = f"{ROOT}/actions/runs/42"
JOBS = f"{RUN}/attempts/1/jobs?per_page=100&page="
ANNOTATIONS = f"{ROOT}/check-runs/7/annotations?per_page=100&page="


def build(**changes):
    return dict(
        dict(
            id=42,
            name="Build",
            path=BUILD,
            event="push",
            head_branch="main",
            status="completed",
            conclusion="failure",
            run_attempt=1,
            head_sha=SHA,
            repository={"full_name": REPO},
            head_repository={"full_name": REPO},
        ),
        **changes,
    )


def job(**changes):
    return dict(
        dict(
            id=7,
            status="completed",
            conclusion="cancelled",
            runner_id=0,
            steps=[],
            labels=["macos-latest"],
            head_sha=SHA,
            check_run_url=f"{API}{ROOT}/check-runs/7",
        ),
        **changes,
    )


class Api:
    def __init__(self):
        self.reads = {
            JOBS + "1": {"total_count": 1, "jobs": [job()]},
            ANNOTATIONS + "1": [{"annotation_level": "failure", "message": NO_RUNNER}],
            f"{ROOT}/git/ref/heads/main": {"object": {"sha": SHA}},
            RUN: build(),
        }
        self.posts = []
        self.problem = None

    def request(self, path, method="GET"):
        if method == "POST":
            self.posts.append(path)
            if self.problem:
                raise self.problem
            self.reads[RUN] = build(run_attempt=2, status="queued", conclusion=None)
            return 201
        return self.reads[path]


class Retry(unittest.TestCase):
    def setUp(self):
        self.api = Api()

    def run_retry(self, **changes):
        return retry(self.api, {"workflow_run": build(**changes)})

    def no_retry(self, **changes):
        self.assertIn("Skipped", self.run_retry(**changes))
        self.assertEqual(self.api.posts, [])

    def test_exact_capacity_failure_once_even_with_duplicate_event(self):
        self.assertIn("Accepted", self.run_retry())
        self.assertIn("no longer eligible", self.run_retry())
        self.assertEqual(self.api.posts, [f"{RUN}/rerun-failed-jobs"])

    def test_wrong_workflow_event_repo_branch_and_attempt(self):
        for change in [
            {"name": "Tests"},
            {"path": ".github/workflows/other.yml"},
            {"event": "workflow_dispatch"},
            {"head_branch": "v1.2.3"},
            {"head_repository": {"full_name": "other/fotonervic"}},
            {"run_attempt": 2},
            {"conclusion": "cancelled"},
        ]:
            with self.subTest(change=change):
                self.no_retry(**change)

    def test_cancelled_job_requires_explicit_failure_annotation(self):
        self.api.reads[ANNOTATIONS + "1"] = [{"annotation_level": "notice", "message": NO_RUNNER}]
        self.no_retry()
        self.api.reads[ANNOTATIONS + "1"] = [
            {"annotation_level": "failure", "message": "Cancelled"}
        ]
        self.no_retry()

    def test_real_failure_or_acquired_runner_not_retried(self):
        self.api.reads[JOBS + "1"]["jobs"] = [job(conclusion="failure")]
        self.no_retry()
        self.api.reads[JOBS + "1"]["jobs"] = [job(runner_id=8)]
        self.no_retry()
        self.api.reads[JOBS + "1"]["jobs"] = [job(steps=[{"name": "checkout"}])]
        self.no_retry()

    def test_failed_job_on_later_page_blocks_retry(self):
        self.api.reads[JOBS + "1"] = {
            "total_count": 101,
            "jobs": [job(), *(job(id=i, conclusion="success") for i in range(10, 109))],
        }
        self.api.reads[JOBS + "2"] = {
            "total_count": 101,
            "jobs": [job(id=109, conclusion="failure")],
        }
        self.no_retry()

    def test_annotation_on_later_page_is_visible(self):
        self.api.reads[ANNOTATIONS + "1"] = [
            {"annotation_level": "notice", "message": "Other"}
        ] * 100
        self.api.reads[ANNOTATIONS + "2"] = [{"annotation_level": "failure", "message": NO_RUNNER}]
        self.assertIn("Accepted", self.run_retry())

    def test_partial_jobs_are_not_evidence(self):
        self.api.reads[JOBS + "1"]["total_count"] = 2
        with self.assertRaises(ValueError):
            self.run_retry()
        self.assertEqual(self.api.posts, [])

    def test_stale_main_and_run_attempt(self):
        self.api.reads[f"{ROOT}/git/ref/heads/main"]["object"]["sha"] = "b" * 40
        self.no_retry()
        self.api.reads[f"{ROOT}/git/ref/heads/main"]["object"]["sha"] = SHA
        self.api.reads[RUN] = build(run_attempt=2)
        self.no_retry()

    def test_uncertain_post_is_not_repeated(self):
        self.api.problem = TimeoutError("private detail")
        with self.assertRaisesRegex(RuntimeError, "do not repeat blindly"):
            self.run_retry()
        self.assertEqual(self.api.posts, [f"{RUN}/rerun-failed-jobs"])


if __name__ == "__main__":
    unittest.main()
