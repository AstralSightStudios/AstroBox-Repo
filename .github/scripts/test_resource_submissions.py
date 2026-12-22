#!/usr/bin/env python3
"""Unit tests for resource_submissions.py runtime-optimization changes.

Run:  python3 -m unittest discover -s .github/scripts -v
Only the standard library is used; every network call is mocked.
"""

from __future__ import annotations

import email.message
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent / "resource_submissions.py"
SPEC = importlib.util.spec_from_file_location("resource_submissions", SCRIPT_PATH)
rs = importlib.util.module_from_spec(SPEC)
sys.modules["resource_submissions"] = rs
SPEC.loader.exec_module(rs)

VALID_ROW = "demo-id,Demo,quick_app,owner,repo,abcdef1,i.png,c.png,t,v,d,"


def write_catalog(directory: Path, row_count: int = 1) -> None:
    rows = [rs.HEADER_LINE] + [VALID_ROW for _ in range(row_count)]
    (directory / rs.CATALOG_PATH).write_text("\n".join(rows), newline="")


class FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def http_error(code: int, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(
        url="https://api.github.com/x",
        code=code,
        msg="err",
        hdrs=message,
        fp=io.BytesIO(b'{"message":"err"}'),
    )


class ApiRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        rs.API_STATS.update(rest=0, graphql=0)
        env = mock.patch.dict(
            os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        )
        env.start()
        self.addCleanup(env.stop)

    def test_get_retries_on_5xx_then_succeeds(self) -> None:
        responses = [http_error(502), http_error(503), FakeResponse(b'{"ok":true}')]
        with mock.patch.object(rs.time, "sleep") as sleeper, mock.patch(
            "urllib.request.urlopen", side_effect=responses
        ) as urlopen:
            data = rs.api_request("GET", "/repos/o/r/x")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(urlopen.call_count, 3)
        self.assertEqual(sleeper.call_count, 2)

    def test_4xx_is_not_retried(self) -> None:
        with mock.patch.object(rs.time, "sleep") as sleeper, mock.patch(
            "urllib.request.urlopen", side_effect=http_error(404)
        ) as urlopen:
            with self.assertRaises(rs.SubmissionError):
                rs.api_request("GET", "/repos/o/r/x")
        self.assertEqual(urlopen.call_count, 1)
        self.assertEqual(sleeper.call_count, 0)

    def test_post_is_never_retried(self) -> None:
        with mock.patch.object(rs.time, "sleep"), mock.patch(
            "urllib.request.urlopen", side_effect=http_error(502)
        ) as urlopen:
            with self.assertRaises(rs.SubmissionError):
                rs.api_request("POST", "/repos/o/r/x", body={})
        self.assertEqual(urlopen.call_count, 1)

    def test_urlerror_is_retried(self) -> None:
        with mock.patch.object(rs.time, "sleep"), mock.patch(
            "urllib.request.urlopen",
            side_effect=[urllib.error.URLError("boom"), FakeResponse(b"{}")],
        ) as urlopen:
            self.assertEqual(rs.api_request("GET", "/x"), {})
        self.assertEqual(urlopen.call_count, 2)

    def test_retry_after_header_is_honored(self) -> None:
        with mock.patch.object(rs.time, "sleep") as sleeper, mock.patch(
            "urllib.request.urlopen",
            side_effect=[http_error(503, {"Retry-After": "7"}), FakeResponse(b"{}")],
        ):
            rs.api_request("GET", "/x")
        delay = sleeper.call_args[0][0]
        self.assertGreaterEqual(delay, 7.0)

    def test_retry_delay_caps_retry_after(self) -> None:
        self.assertGreaterEqual(rs.retry_delay(0, "999"), 15.0)
        self.assertLess(rs.retry_delay(0, None), 1.6)


class GraphqlRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        rs.API_STATS.update(rest=0, graphql=0)
        env = mock.patch.dict(
            os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        )
        env.start()
        self.addCleanup(env.stop)

    def test_errors_array_is_fatal(self) -> None:
        body = json.dumps({"errors": [{"message": "boom"}]}).encode()
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(body)):
            with self.assertRaisesRegex(rs.SubmissionError, "boom"):
                rs.graphql_request("query {}")

    def test_missing_data_is_fatal(self) -> None:
        with mock.patch(
            "urllib.request.urlopen", return_value=FakeResponse(b'{"data": null}')
        ):
            with self.assertRaises(rs.SubmissionError):
                rs.graphql_request("query {}")

    def test_success_returns_data(self) -> None:
        body = json.dumps({"data": {"repository": {"x": 1}}}).encode()
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(body)):
            self.assertEqual(rs.graphql_request("q"), {"repository": {"x": 1}})


class AutoApplyDeleteEventTests(unittest.TestCase):
    """auto-apply-delete reads PR metadata from pull_request or workflow_run."""

    def setUp(self) -> None:
        env = mock.patch.dict(
            os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        )
        env.start()
        self.addCleanup(env.stop)

    def test_pull_request_event_uses_payload_directly(self) -> None:
        pull = {"number": 12, "state": "open"}
        with mock.patch.object(rs, "pull_info") as info:
            result = rs.pull_from_apply_event({"pull_request": pull})
        self.assertEqual(result, pull)
        info.assert_not_called()

    def test_workflow_run_event_fetches_pull_by_number(self) -> None:
        pull = {"number": 34, "state": "open"}
        event = {
            "workflow_run": {"pull_requests": [{"number": 34}]},
        }
        with mock.patch.object(rs, "pull_info", return_value=pull) as info:
            result = rs.pull_from_apply_event(event)
        self.assertEqual(result, pull)
        info.assert_called_once_with(34)

    def test_workflow_run_event_falls_back_to_head_branch(self) -> None:
        pull = {"number": 56, "state": "open"}
        event = {
            "workflow_run": {
                "pull_requests": [],
                "head_branch": "astrobox-submit-123",
                "head_repository": {"full_name": "fork/o"},
            }
        }
        with mock.patch.object(
            rs,
            "api_request",
            return_value=[{"number": 56}],
        ) as request:
            with mock.patch.object(rs, "pull_info", return_value=pull):
                result = rs.pull_from_apply_event(event)
        self.assertEqual(result, pull)
        self.assertIn("head=fork:astrobox-submit-123", request.call_args.args[1])

    def test_workflow_run_event_without_pr_raises(self) -> None:
        with mock.patch.object(rs, "api_request", return_value=[]):
            with self.assertRaisesRegex(rs.SubmissionError, "PR 编号"):
                rs.pull_from_apply_event({"workflow_run": {"pull_requests": []}})


class ParseEventTests(unittest.TestCase):
    @staticmethod
    def write_event(payload: dict) -> str:
        file = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(payload, file)
        file.close()
        return file.name

    def setUp(self) -> None:
        self._files: list[str] = []

    def tearDown(self) -> None:
        for name in self._files:
            Path(name).unlink(missing_ok=True)

    def event(self, payload: dict) -> str:
        name = self.write_event(payload)
        self._files.append(name)
        return name

    def test_single_merge_in_head_commit(self) -> None:
        event = self.event(
            {"head_commit": {"message": "Merge pull request #669 from a/b"}}
        )
        self.assertEqual(rs.parse_pr_numbers_from_event(event), [669])

    def test_multiple_commits_dedup_preserving_order(self) -> None:
        event = self.event(
            {
                "head_commit": {"message": "Merge pull request #48 from a/b"},
                "commits": [
                    {"message": "Merge pull request #47 from c/d"},
                    {"message": "Merge pull request #47 from c/d"},
                ],
            }
        )
        self.assertEqual(rs.parse_pr_numbers_from_event(event), [48, 47])

    def test_squash_message_yields_nothing(self) -> None:
        event = self.event(
            {"head_commit": {"message": "[ABCC] Update resource: X (#123)"}}
        )
        self.assertEqual(rs.parse_pr_numbers_from_event(event), [])

    def test_missing_env_var_is_not_an_error(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GITHUB_EVENT_PATH", None)
            self.assertEqual(rs.parse_pr_numbers_from_event(), [])

    def test_nonexistent_path_is_not_an_error(self) -> None:
        self.assertEqual(rs.parse_pr_numbers_from_event("/nonexistent/path.json"), [])


class MappingTests(unittest.TestCase):
    def setUp(self) -> None:
        rs.API_STATS.update(rest=0, graphql=0)

    @staticmethod
    def info(number: int, updated_at: str) -> dict:
        return {
            "number": number,
            "merged_at": "2026-08-20T00:00:00Z",
            "updated_at": updated_at,
            "merge_commit_sha": f"sha-{number}",
        }

    def test_first_wins_prefers_recently_updated_pr(self) -> None:
        mapping = rs._PrMapping()
        mapping.add(10, self.info(10, "2026-08-01T00:00:00Z"), ["tmp/a/repo"])
        mapping.add(11, self.info(11, "2026-08-02T00:00:00Z"), ["tmp/a/repo"])
        self.assertEqual(mapping.path_to_pr["tmp/a/repo"], 11)
        self.assertEqual(mapping.merged_at_map()[11], "2026-08-20T00:00:00Z")

    def test_fast_path_hit_skips_graphql(self) -> None:
        with mock.patch.object(
            rs, "parse_pr_numbers_from_event", return_value=[10]
        ), mock.patch.object(
            rs, "pull_info", side_effect=lambda n: self.info(n, "2026-08-01T00:00:00Z")
        ), mock.patch.object(
            rs,
            "pull_files",
            return_value=[{"filename": "tmp/a/repo/resource.csv"}],
        ), mock.patch.object(
            rs, "graphql_request", side_effect=AssertionError("must not be called")
        ):
            path_to_pr, merged_at, infos = rs.map_submission_paths_to_prs(
                {"tmp/a/repo"}
            )
        self.assertEqual(path_to_pr, {"tmp/a/repo": 10})
        self.assertIn(10, merged_at)
        # Fast-path cache carries merge_commit_sha so apply loop reuses it.
        self.assertEqual(infos[10]["merge_commit_sha"], "sha-10")

    def test_unmerged_event_pr_dropped_and_fallback_fills(self) -> None:
        def fake_graphql(query: str, variables: dict | None = None) -> dict:
            return {
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {
                                "number": 20,
                                "mergedAt": "2026-08-19T00:00:00Z",
                                "updatedAt": "2026-08-19T00:00:00Z",
                                "files": {
                                    "nodes": [{"path": "tmp/a/repo/resource.csv"}]
                                },
                            },
                            {
                                "number": 21,
                                "mergedAt": None,
                                "updatedAt": "2026-08-20T00:00:00Z",
                                "files": {
                                    "nodes": [{"path": "tmp/other/x/resource.csv"}]
                                },
                            },
                        ]
                    }
                }
            }

        with mock.patch.object(
            rs, "parse_pr_numbers_from_event", return_value=[]
        ), mock.patch.object(rs, "graphql_request", side_effect=fake_graphql):
            path_to_pr, merged_at, infos = rs.map_submission_paths_to_prs(
                {"tmp/a/repo"}
            )
        self.assertEqual(path_to_pr, {"tmp/a/repo": 20})
        self.assertIn(20, merged_at)
        self.assertNotIn(21, infos)
        # GraphQL-only info has no merge_commit_sha; apply loop must re-fetch.
        self.assertIsNone(infos[20]["merge_commit_sha"])

    def test_fallback_does_not_clobber_fast_path_cache(self) -> None:
        def fake_graphql(query: str, variables: dict | None = None) -> dict:
            return {
                "repository": {
                    "pullRequests": {
                        "nodes": [
                            {
                                "number": 10,
                                "mergedAt": "2026-08-18T00:00:00Z",
                                "updatedAt": "2026-08-01T00:00:00Z",
                                "files": {
                                    "nodes": [{"path": "tmp/a/repo/missed.csv"}]
                                },
                            }
                        ]
                    }
                }
            }

        with mock.patch.object(
            rs, "parse_pr_numbers_from_event", return_value=[10]
        ), mock.patch.object(
            rs, "pull_info", side_effect=lambda n: self.info(n, "2026-08-01T00:00:00Z")
        ), mock.patch.object(
            rs,
            "pull_files",
            return_value=[
                {"filename": "tmp/a/repo/resource.csv"},
                {"filename": "other/file.txt"},
            ],
        ), mock.patch.object(
            rs, "graphql_request", side_effect=fake_graphql
        ):
            path_to_pr, _, infos = rs.map_submission_paths_to_prs(
                {"tmp/a/repo"}
            )
        self.assertEqual(path_to_pr["tmp/a/repo"], 10)
        # Full REST info must survive the fallback pass.
        self.assertEqual(infos[10]["merge_commit_sha"], "sha-10")

    def test_graphql_failure_is_fatal(self) -> None:
        with mock.patch.object(
            rs, "parse_pr_numbers_from_event", return_value=[]
        ), mock.patch.object(
            rs,
            "graphql_request",
            side_effect=rs.SubmissionError("GitHub GraphQL 查询错误：boom"),
        ):
            with self.assertRaisesRegex(rs.SubmissionError, "GraphQL"):
                rs.map_submission_paths_to_prs({"tmp/a/repo"})


class EarlyExitTests(unittest.TestCase):
    def setUp(self) -> None:
        rs.API_STATS.update(rest=0, graphql=0)

    @staticmethod
    def run_apply() -> tuple[int, str]:
        buffer = io.StringIO()
        with mock.patch.dict(
            os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        ), mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("no API calls expected"),
        ), mock.patch.object(sys, "stdout", buffer):
            code = rs.command_apply_pending()
        return code, buffer.getvalue()

    def test_empty_tmp_exits_zero_without_api_calls(self) -> None:
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as workdir:
            os.chdir(workdir)
            try:
                write_catalog(Path(workdir))
                code, output = self.run_apply()
            finally:
                os.chdir(original_cwd)
        self.assertEqual(code, 0)
        self.assertIn("无待处理提交", output)
        self.assertEqual(rs.API_STATS["rest"], 0)
        self.assertEqual(rs.API_STATS["graphql"], 0)

    def test_broken_index_fails_before_any_api_call(self) -> None:
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as workdir:
            os.chdir(workdir)
            try:
                (Path(workdir) / rs.CATALOG_PATH).write_text(
                    f"{rs.HEADER_LINE}\n{VALID_ROW},extra\n", newline=""
                )
                code, output = self.run_apply()
            finally:
                os.chdir(original_cwd)
        self.assertEqual(code, 1)
        self.assertIn("列数不正确", output)
        self.assertEqual(rs.API_STATS["rest"], 0)
        self.assertEqual(rs.API_STATS["graphql"], 0)


class ReopenOnRequestTests(unittest.TestCase):
    """[ABCC_REOPEN] 评论触发的「仓库代创作者重开」逻辑。"""

    def setUp(self) -> None:
        rs.API_STATS.update(rest=0, graphql=0)
        env = mock.patch.dict(
            os.environ, {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r"}
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GITHUB_EVENT_PATH", None)

        self._files: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.pull: dict = {"state": "closed", "merged_at": None}
        self.comments: list[dict] = []
        self.reviews: list[dict] = []
        patcher = mock.patch.object(rs, "api_request", self._route)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        for name in self._files:
            Path(name).unlink(missing_ok=True)
        os.environ.pop("GITHUB_EVENT_PATH", None)

    def _route(self, method: str, path: str, body: object = None) -> object:
        self.calls.append((method, path))
        if "/comments" in path:
            return self.comments
        if "/reviews" in path:
            return self.reviews
        if method == "GET":
            return self.pull
        return {"state": "open"}

    def write_event(
        self,
        body: str = "[ABCC_REOPEN] 创作者请求重开",
        commenter: str = "alice",
        author: str = "alice",
        is_pr: bool = True,
    ) -> None:
        issue: dict = {"number": 1, "user": {"login": author}}
        if is_pr:
            issue["pull_request"] = {"url": "https://api.github.com/pulls/1"}
        payload = {
            "issue": issue,
            "comment": {"body": body, "user": {"login": commenter}},
        }
        file = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(payload, file)
        file.close()
        self._files.append(file.name)
        os.environ["GITHUB_EVENT_PATH"] = file.name

    def patches(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] == "PATCH"]

    def test_author_request_reopens_closed_pr(self) -> None:
        self.write_event()
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertIn(("PATCH", "/repos/o/r/pulls/1"), self.patches())

    def test_non_author_request_is_ignored(self) -> None:
        self.write_event(commenter="bob")
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_merged_pr_is_not_reopened(self) -> None:
        self.pull = {"state": "closed", "merged_at": "2026-10-10T00:00:00Z"}
        self.write_event()
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_already_open_pr_is_skipped(self) -> None:
        self.pull = {"state": "open", "merged_at": None}
        self.write_event()
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_refused_pr_is_not_reopened(self) -> None:
        self.comments = [{"author_association": "MEMBER", "body": "[ABCC_REFUSE] 头图质量过低"}]
        self.write_event()
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_refuse_in_review_body_blocks_reopen(self) -> None:
        self.reviews = [{"author_association": "OWNER", "state": "CHANGES_REQUESTED", "body": "[ABCC_REFUSE] 拒绝"}]
        self.write_event()
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_non_pr_comment_is_ignored(self) -> None:
        self.write_event(is_pr=False)
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_unrelated_comment_is_ignored(self) -> None:
        self.write_event(body="这个资源什么时候能过？")
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_quoted_tag_is_ignored(self) -> None:
        self.write_event(body="> [ABCC_REOPEN] 别人引用过的标签")
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_missing_event_path_is_not_an_error(self) -> None:
        self.assertEqual(rs.command_reopen_on_request(), 0)
        self.assertEqual(self.patches(), [])

    def test_patch_failure_returns_error(self) -> None:
        self.write_event()

        def failing_route(method: str, path: str, body: object = None) -> object:
            if method == "PATCH":
                raise rs.SubmissionError("GitHub API 422 /pulls/1")
            return self._route(method, path, body)

        with mock.patch.object(rs, "api_request", failing_route):
            self.assertEqual(rs.command_reopen_on_request(), 1)

    def test_main_dispatches_reopen_command(self) -> None:
        with mock.patch.object(
            rs, "command_reopen_on_request", return_value=0
        ) as command, mock.patch.object(sys, "argv", ["prog", "reopen-on-request"]):
            self.assertEqual(rs.main(), 0)
        command.assert_called_once_with()


def make_delete_entry(**overrides) -> object:
    values = dict.fromkeys(rs.HEADER, "")
    values.update(
        {
            "id": "abc",
            "name": "资源",
            "restype": "quick_app",
            "repo_owner": "owner",
            "repo_name": "repo",
            "repo_commit_hash": "abcdef0",
            "icon": "icon.png",
            "cover": "cover.png",
            "tags": "tags",
            "device_vendors": "xiaomi",
            "devices": "dev",
            "paid_type": "",
        }
    )
    values.update(overrides)
    return rs.Entry(values)


class DeleteSubmissionTests(unittest.TestCase):
    def make_request(self, entry, **overrides):
        data = {
            "schema_version": 1,
            "mode": "delete",
            "original_id": entry.get("id"),
            "base_entry_digest": rs.canonical_digest(entry),
            "base_catalog_commit": "catalog-sha",
        }
        data.update(overrides)
        return rs.parse_request_json(json.dumps(data), "request.json")

    def test_parse_delete_request(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry)
        self.assertEqual(request.mode, "delete")
        self.assertEqual(request.original_id, "abc")

    def test_delete_request_requires_baseline(self) -> None:
        with self.assertRaises(rs.SubmissionError):
            rs.parse_request_json(
                '{"schema_version":1,"mode":"delete","original_id":"abc"}',
                "request.json",
            )

    def test_validate_delete_accepts_owner_and_matching_digest(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry)
        original = rs.validate_delete([entry], entry, request, "Owner")
        self.assertEqual(original.get("id"), "abc")

    def test_validate_delete_rejects_non_owner(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry)
        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete([entry], entry, request, "other-user")

    def test_validate_delete_rejects_stale_digest(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry, base_entry_digest="deadbeef")
        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete([entry], entry, request, "owner")

    def test_prepare_apply_delete_removes_existing_row(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry)
        action = rs.prepare_apply_action([entry], entry, request, "owner")
        self.assertFalse(action["skip"])
        self.assertTrue(action["delete"])
        self.assertEqual(action["original"].get("id"), "abc")

    def test_prepare_apply_delete_is_idempotent_when_row_missing(self) -> None:
        entry = make_delete_entry()
        request = self.make_request(entry)
        action = rs.prepare_apply_action([], entry, request, "owner")
        self.assertTrue(action["skip"])
        self.assertTrue(action["delete"])
        self.assertIsNone(action["original"])

    def test_delete_pr_must_contain_exactly_two_added_files(self) -> None:
        directory = "tmp/alice/del-abc"
        files = [
            {"filename": f"{directory}/resource.csv", "status": "added"},
            {"filename": f"{directory}/request.json", "status": "added"},
        ]
        rs.validate_delete_submission_files(files, directory)

        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete_submission_files(
                files
                + [{"filename": f"{directory}/extra.txt", "status": "added"}],
                directory,
            )

        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete_submission_files(
                [
                    {"filename": f"{directory}/resource.csv", "status": "removed"},
                    {"filename": f"{directory}/request.json", "status": "added"},
                ],
                directory,
            )

        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete_submission_files(
                [
                    {"filename": f"{directory}/resource.csv", "status": "renamed"},
                    {"filename": f"{directory}/request.json", "status": "added"},
                ],
                directory,
            )

    def test_delete_pr_must_not_touch_catalog_or_workflow(self) -> None:
        directory = "tmp/alice/del-abc"
        files = [
            {"filename": f"{directory}/resource.csv", "status": "added"},
            {"filename": f"{directory}/request.json", "status": "added"},
            {"filename": "index_v2.csv", "status": "modified"},
        ]
        with self.assertRaises(rs.SubmissionError):
            rs.validate_delete_submission_files(files, directory)


class SeriesDependencyGatingTests(unittest.TestCase):
    def test_parses_depends_on_resources_and_deduplicates(self) -> None:
        raw = json.dumps(
            {
                "schema_version": 1,
                "mode": "create",
                "depends_on_resources": ["child.a", "child.b", "CHILD.A"],
            }
        )
        req = rs.parse_request_json(raw, "tmp/alice/s1/request.json")
        self.assertEqual(req.depends_on_resources, ("child.a", "child.b"))

    def test_missing_dependency_ids_and_series_device_aggregation(self) -> None:
        req = rs.Request(
            mode="create",
            original_id=None,
            base_entry_digest=None,
            base_catalog_commit=None,
            depends_on_resources=("child.a", "child.b"),
        )
        child_a = make_delete_entry(
            id="child.a",
            restype="watchface",
            device_vendors="xiaomi",
            devices="o66;n66",
        )
        child_b = make_delete_entry(
            id="child.b",
            restype="quick_app",
            device_vendors="vivo",
            devices="w2410",
        )
        self.assertEqual(rs.missing_dependency_ids([child_a], req), ["child.b"])
        self.assertEqual(rs.missing_dependency_ids([child_a, child_b], req), [])

        series_entry = make_delete_entry(
            id="com.example.series",
            restype="series",
            device_vendors="stale_vendor",
            devices="stale_device",
        )
        rs.enrich_series_entry_devices([child_a, child_b], series_entry, req)
        self.assertEqual(series_entry.get("device_vendors"), "xiaomi;vivo")
        self.assertEqual(series_entry.get("devices"), "o66;n66;w2410")

    def test_series_recomputes_prices_and_devices_after_edits(self) -> None:
        parent = make_delete_entry(id="host", restype="series")
        a = make_delete_entry(id="a", paid_type="force_paid", devices="dev1")
        b = make_delete_entry(id="b", paid_type="force_paid", devices="dev2")
        create = rs.Request("create", None, None, None, ("a", "b"))
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(rs, "SERIES_PATH", Path(folder) / "members.json"):
            rs.refresh_series([parent, a, b], parent, create)
            self.assertEqual(parent.get("paid_type"), "force_paid")
            b.values.update(id="renamed", paid_type="", devices="new")
            rs.refresh_series([parent, a, b], b, rs.Request("edit", "b", None, None))
            self.assertEqual(parent.get("paid_type"), "paid")
            self.assertEqual(parent.get("devices"), "dev1;new")
            a.values["paid_type"] = ""
            rs.refresh_series([parent, a, b], a, rs.Request("edit", "a", None, None))
            self.assertEqual(parent.get("paid_type"), "")
            self.assertEqual(json.loads(rs.SERIES_PATH.read_text()), {"host": ["a", "renamed"]})

    def test_series_rejects_invalid_members(self) -> None:
        parent = make_delete_entry(id="host", restype="series")
        nested = make_delete_entry(id="nested", restype="series")
        for ids in [(), ("a",), ("a", "HOST"), ("a", "nested"), tuple(map(str, range(25)))]:
            with self.assertRaises(rs.SubmissionError):
                rs.validate_series_members([nested], parent, rs.Request("create", None, None, None, ids))

    def test_aged_deferred_series_beyond_100_pr_window_resolves_via_path_commits(self) -> None:
        old_dir = "tmp/alice/old-series"
        fake_pr = {
            "number": 42,
            "merged_at": "2026-01-05T12:00:00Z",
            "updated_at": "2026-01-05T12:00:00Z",
            "merge_commit_sha": "deadbeef42",
            "user": {"login": "alice"},
        }

        def fake_api(method: str, path: str, payload: dict | None = None):
            if "/commits?path=" in path:
                self.assertIn("tmp%2Falice%2Fold-series", path)
                return [{"sha": "commit-sha-42"}]
            if path.endswith("/commits/commit-sha-42/pulls"):
                return [
                    {"number": 41, "merged_at": None},
                    fake_pr,
                ]
            raise AssertionError(f"Unexpected API call: {method} {path}")

        with mock.patch.object(
            rs, "parse_pr_numbers_from_event", return_value=[]
        ), mock.patch.object(
            rs, "github_repo", return_value="owner/repo"
        ), mock.patch.object(
            rs,
            "graphql_request",
            return_value={"repository": {"pullRequests": {"nodes": []}}},
        ), mock.patch.object(
            rs, "api_request", side_effect=fake_api
        ):
            path_to_pr, merged_at, infos = rs.map_submission_paths_to_prs({old_dir})

        self.assertEqual(path_to_pr, {old_dir: 42})
        self.assertEqual(merged_at[42], "2026-01-05T12:00:00Z")
        self.assertEqual(infos[42]["merge_commit_sha"], "deadbeef42")


if __name__ == "__main__":
    unittest.main()
