import base64
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import review_decision as rd
import resource_submissions as rs


class ReviewDecisionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.key = Path(temp.name) / "key"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(self.key)], check=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", str(self.key), "-pubout"]).decode()
        env = patch.dict(os.environ, AB_REVIEW_BOT_ID="123", AB_REVIEW_PUBLIC_KEY=public, GITHUB_REPOSITORY=rd.REPO)
        env.start()
        self.addCleanup(env.stop)
        self.d = dict(pr=123, repo=rd.REPO, sha="a"*40, id="a"*36, action="approve",
                      level="junior", kind="edit", iat=100, exp=1000)
        self.pr = dict(head={"sha": self.d["sha"]}, state="open", draft=False, changed_files=2,
                       base={"ref": "main", "repo": {"full_name": rd.REPO}}, user={"login": "creator"})

    def event(self):
        message = base64.urlsafe_b64encode(json.dumps(self.d).encode()).rstrip(b"=")
        path = self.key.parent / "msg"
        path.write_bytes(message)
        signature = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-inkey", str(self.key),
                                             "-rawin", "-in", str(path)])
        body = message.decode() + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")
        return {"action": "created", "repository": {"full_name": rd.REPO},
                "issue": {"number": 123, "pull_request": {"url": "PR"}},
                "comment": {"user": {"type": "Bot", "id": 123}, "body": "<!-- AB_REVIEW_V1 " + body + " -->"}}

    def test_signed_envelope(self):
        event = self.event()
        self.assertEqual(rd.verify(event, 110), self.d)
        with self.assertRaises(ValueError):
            rd.verify(event, 1001)
        event["comment"]["user"]["id"] = 999
        with self.assertRaises(ValueError):
            rd.verify(event, 110)
        event = self.event()
        event["issue"]["number"] = 1
        with self.assertRaises(ValueError):
            rd.verify(event, 110)
        event = self.event()
        event["comment"]["body"] = event["comment"]["body"].replace("V1 ", "V1 A")
        with self.assertRaises(subprocess.CalledProcessError):
            rd.verify(event, 110)

    def test_unauthorized(self):
        for key, value in (("level", "trial"), ("kind", "create"), ("kind", "sensitive"), ("action", "reject")):
            with patch.dict(self.d, {key: value}), self.assertRaises(ValueError):
                rd.verify(self.event(), 120)

    def test_restrict_diff(self):
        with patch.object(rs, "pull_info", return_value=self.pr), patch.object(rs, "pull_files") as files:
            files.return_value = [dict(filename="tmp/creator/repo/request.json", status="added"),
                                  dict(filename=".github/a", status="added")]
            with self.assertRaises(rs.SubmissionError):
                rd.validate(self.d)
            self.pr["changed_files"] = 3
            with self.assertRaises(ValueError):
                rd.validate(self.d)

    def test_single_claim_and_merge_sha(self):
        self.d["exp"] = time.time()+900
        with patch.object(rd, "validate"), patch.object(rd, "callback") as cb, \
                patch.object(rs, "pull_info", return_value=self.pr), patch.object(rs, "api_request") as api:
            cb.return_value = {
                "reason": "OK", "reviewer": "test", "reviewerGithub": "tester",
                "participants": [
                    {"name": "test", "id": "1", "login": "tester"},
                    {"name": "helper", "id": "2", "login": "helper-gh"},
                    {"name": "nogh", "id": "", "login": None},
                ],
            }
            api.return_value = {"merged": True}
            rd.execute(self.d)
            self.assertEqual([c.args[1] for c in cb.call_args_list], ["claim", "success"])
            self.assertEqual(api.call_args_list[0].args[2]["sha"], self.d["sha"])
            message = api.call_args_list[0].args[2]["commit_message"]
            self.assertIn("审核员：test (@tester)", message)
            self.assertIn("Co-authored-by: tester <1+tester@users.noreply.github.com>", message)
            self.assertIn("Co-authored-by: helper-gh <2+helper-gh@users.noreply.github.com>", message)
            self.assertNotIn("nogh <", message)
            body = api.call_args_list[2].args[2]["body"]
            self.assertIn("审核员 test (@tester)", body)
            self.assertIn("参与审核：helper (@helper-gh)、nogh", body)
            self.assertIn("/dispatches", api.call_args_list[1].args[1])
            self.pr["head"]["sha"] = "b"*40
            api.reset_mock()
            with self.assertRaises(ValueError):
                rd.execute(self.d)
            api.assert_not_called()
            self.assertEqual(cb.call_args.args[1], "failure")

    def test_merge_without_github_login(self):
        self.d["exp"] = time.time()+900
        with patch.object(rd, "validate"), patch.object(rd, "callback") as cb, \
                patch.object(rs, "pull_info", return_value=self.pr), patch.object(rs, "api_request") as api:
            cb.return_value = {"reason": "OK", "reviewer": "test"}
            api.return_value = {"merged": True}
            rd.execute(self.d)
            self.assertEqual(api.call_args_list[0].args[2]["commit_message"], "审核员：test")

    def test_ignore_untrusted_refusal(self):
        with patch.object(rs, "list_issue_comments", return_value=[{"body": "[ABCC_REFUSE] NO"}]), \
                patch.object(rs, "list_pull_reviews", return_value=[]):
            self.assertFalse(rs.submission_is_refused(10))

    def test_runner_request_retries_transient_errors(self):
        ok_resp = MagicMock()
        ok_resp.__enter__.return_value = io.BytesIO(b'{"ok": true, "action": "changes"}')
        err_502 = urllib.error.HTTPError("https://example/execution", 502, "Bad Gateway", {}, None)
        err_409 = urllib.error.HTTPError("https://example/execution", 409, "Conflict", {}, None)
        err_net = urllib.error.URLError("connection reset")
        opener = MagicMock()
        opener.open.side_effect = [err_502, err_409, err_net, ok_resp]
        with patch.dict(os.environ, AB_REVIEW_CALLBACK="secret"), \
                patch("urllib.request.build_opener", return_value=opener), \
                patch.object(rd.time, "sleep") as sleep:
            res = rd.runner_request("execution", {"pr": 1})
        self.assertEqual(res, {"ok": True, "action": "changes"})
        self.assertEqual(opener.open.call_count, 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 6, 10])

    def test_runner_request_does_not_retry_client_errors(self):
        err_400 = urllib.error.HTTPError("https://example/execution", 400, "Bad Request", {}, None)
        opener = MagicMock()
        opener.open.side_effect = err_400
        with patch.dict(os.environ, AB_REVIEW_CALLBACK="secret"), \
                patch("urllib.request.build_opener", return_value=opener), \
                patch.object(rd.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError):
                rd.runner_request("execution", {"pr": 1})
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_merge_retries_on_base_branch_modified(self):
        self.d["exp"] = time.time() + 900
        err_405 = rs.SubmissionError(
            'GitHub API 405 /repos/AstralSightStudios/AstroBox-Repo/pulls/123/merge: '
            '{"message":"Base branch was modified. Review and try the merge again.","status":"405"}'
        )
        with patch.object(rs, "api_request", side_effect=[err_405, err_405, {"merged": True}]) as api, \
                patch.object(rs, "pull_info", return_value=self.pr), \
                patch.object(rd.time, "sleep") as sleep:
            rd.merge_pull(self.d, f"/repos/{rd.REPO}", 123, "审核员：test")
        self.assertEqual(api.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [3, 6])

    def test_reject_skips_catalog_conflict_validation(self):
        d = {**self.d, "action": "reject", "level": "leader", "kind": "create", "digest": "d"}
        files = [
            {"filename": "tmp/creator/demo/request.json", "status": "added", "sha": "s1"},
            {"filename": "tmp/creator/demo/resource.csv", "status": "added", "sha": "s2"},
        ]
        tree = {
            "truncated": False,
            "tree": [
                {"path": "tmp/creator/demo/request.json", "mode": "100644", "sha": "s1", "size": 100},
                {"path": "tmp/creator/demo/resource.csv", "mode": "100644", "sha": "s2", "size": 100},
            ],
        }
        req = MagicMock(mode="create")
        with patch.object(rs, "pull_info", return_value=self.pr), \
                patch.object(rs, "pull_files", return_value=files), \
                patch.object(rs, "validate_delete_submission_files"), \
                patch.object(rs, "api_request", return_value=tree), \
                patch.object(rs, "read_repo_text", return_value=""), \
                patch.object(rs, "parse_request_json", return_value=req), \
                patch.object(rs, "parse_submission_csv", return_value={"id": "dup"}), \
                patch.object(rs, "canonical_digest", return_value="d"), \
                patch.object(rs, "validate_edit_or_create") as catalog_check:
            rd.validate(d)
        catalog_check.assert_not_called()
