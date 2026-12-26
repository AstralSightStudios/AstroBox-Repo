"""Trusted default-branch code only. Never execute PR files or interpolate comments in shell."""
import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import resource_submissions as rs

REPO = "AstralSightStudios/AstroBox-Repo"
CALLBACK = "https://astrobox-api.astralsight.space/reviewer/execution"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def decode(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_signature(message, signature):
    with tempfile.TemporaryDirectory() as tmp:
        key, data, sig = (Path(tmp) / name for name in ("key", "data", "sig"))
        key.write_text(os.environ["AB_REVIEW_PUBLIC_KEY"])
        data.write_bytes(message.encode("ascii"))
        sig.write_bytes(decode(signature))
        subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(key),
                        "-rawin", "-in", str(data), "-sigfile", str(sig)], check=True)


def verify(event, now):
    comment = event["comment"]
    user = comment["user"]
    check(event["action"] == "created" and event["issue"].get("pull_request")
          and event["repository"]["full_name"] == REPO and rs.github_repo() == REPO
          and user["type"] == "Bot" and str(user["id"]) == os.environ["AB_REVIEW_BOT_ID"], "Wrong origin")
    match = re.search(r"<!-- AB_REVIEW_V1 ([\w-]{1,2048})\.([\w-]{86}) -->\s*\Z", comment["body"], re.ASCII)
    check(match, "Invalid envelope")
    message, signature = match.groups()
    verify_signature(message, signature)
    d = json.loads(decode(message))
    check(d["repo"] == REPO and d["pr"] == event["issue"]["number"]
          and re.fullmatch(r"[a-f0-9]{40}", d["sha"])
          and re.fullmatch(r"[a-f0-9-]{36}", d["id"])
          and d["iat"] - 30 <= now < d["exp"] <= d["iat"] + 900, "Stale or mismatched decision")
    check(d["action"] in ("approve", "reject", "changes") and d["kind"] in ("edit", "sensitive", "create")
          and (d["level"] in ("regular", "leader") or
               (d["level"] == "junior" and d["kind"] == "edit" and d["action"] != "reject")), "Invalid authority")
    return d


def validate(d):
    pr = rs.pull_info(d["pr"])
    check(pr["base"]["repo"]["full_name"] == REPO and pr["base"]["ref"] == "main"
          and pr["head"]["sha"] == d["sha"] and pr["state"] == "open" and not pr["draft"]
          and pr["changed_files"] == 2, "Unexpected PR")
    files = rs.pull_files(d["pr"])
    check(len(files) == 2 and all(f["status"] == "added" for f in files), "Unexpected diff")
    directory = rs.submission_dir_from_file(files[0]["filename"])
    check(directory and re.fullmatch(r"tmp/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", directory),
          "Unexpected path")
    rs.validate_delete_submission_files(files, directory)
    # A symlink also looks like a blob in the pull-files API. Resolve modes at the approved commit.
    tree = rs.api_request("GET", f"/repos/{REPO}/git/trees/{d['sha']}?recursive=1")
    check(not tree.get("truncated"), "Incomplete tree")
    by_path = {f["path"]: f for f in tree["tree"]}
    for f in files:
        item = by_path[f["filename"]]
        check(item["mode"] == "100644" and item["sha"] == f["sha"] and item["size"] <= 65536,
              "Only small ordinary files allowed")
    csv = rs.read_repo_text(REPO, directory + "/resource.csv", d["sha"])
    request = rs.parse_request_json(rs.read_repo_text(REPO, directory + "/request.json", d["sha"]), directory)
    row = rs.parse_submission_csv(csv, directory)
    check(rs.canonical_digest(row) == d["digest"] and
          request.mode == ("create" if d["kind"] == "create" else "edit"), "Submission mismatch")
    owner = pr["user"]["login"].lower()
    if d["action"] == "approve" or d["level"] == "junior":
        rows, _ = rs.parse_csv_rows(rs.read_remote_text(rs.CATALOG_PATH, "main"), rs.CATALOG_PATH)
        old = rs.validate_edit_or_create(rows, row, request)
        if old and d["level"] == "junior":
            check(old.get("repo_owner").lower() == owner and row.get("repo_owner").lower() == owner, "Original owner mismatch")
            check(all(old.get(k) == row.get(k) for k in
                      ("id", "repo_owner", "repo_name", "paid_type", "restype")), "Sensitive edit")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


RUNNER_RETRY_CODES = (409, 502, 503, 504)
RUNNER_RETRY_DELAYS = (3, 6, 10, 15)


def runner_request(path, data):
    url = CALLBACK.rsplit("/", 1)[0] + "/" + path
    payload = json.dumps(data).encode()
    headers = {
        "Content-Type": "application/json", "X-Review-Execution": os.environ["AB_REVIEW_CALLBACK"],
        "User-Agent": "AstroBox-Review/1.0",
    }
    opener = urllib.request.build_opener(NoRedirect)
    for attempt in range(len(RUNNER_RETRY_DELAYS) + 1):
        request = urllib.request.Request(url, data=payload, headers=headers)
        try:
            with opener.open(request, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code not in RUNNER_RETRY_CODES or attempt >= len(RUNNER_RETRY_DELAYS):
                raise
            exc.close()
            delay = RUNNER_RETRY_DELAYS[attempt]
            print(f"Runner callback HTTP {exc.code} on {path}, retrying in {delay}s...", flush=True)
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt >= len(RUNNER_RETRY_DELAYS):
                raise
            delay = RUNNER_RETRY_DELAYS[attempt]
            print(f"Runner callback network error ({exc}) on {path}, retrying in {delay}s...", flush=True)
            time.sleep(delay)


def probe():
    nonce = secrets.token_hex(32)
    signed = runner_request("probe", {"nonce": nonce})["signed"]
    message, signature = signed.split(".")
    verify_signature(message, signature)
    check(json.loads(decode(message)) == {"purpose": "reviewer-probe-v1", "repo": REPO, "nonce": nonce},
          "Unexpected probe response")
    print("Production API authenticated this runner and signed the challenge")


def callback(d, result):
    data = {k: d[k] for k in ("pr", "id", "sha")}
    data["result"] = result
    answer = runner_request("execution", data)
    check(answer["ok"] is True and answer["action"] == d["action"], "Claim rejected")
    return answer


def reviewer_name(claim):
    login = claim.get("reviewerGithub")
    return f"{claim['reviewer']} (@{login})" if login else claim["reviewer"]


def other_participants(claim):
    names = []
    for p in claim.get("participants") or []:
        if p.get("name") == claim.get("reviewer"):
            continue
        names.append(f"{p['name']} (@{p['login']})" if p.get("login") else p["name"])
    return names


def coauthor_lines(claim):
    # GitHub matches the noreply address to an account, which is what renders the avatar.
    lines, seen = [], set()
    for p in claim.get("participants") or []:
        login, uid = str(p.get("login") or ""), str(p.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9-]+", login) or not re.fullmatch(r"[0-9]+", uid) or login in seen:
            continue
        seen.add(login)
        lines.append(f"Co-authored-by: {login} <{uid}+{login}@users.noreply.github.com>")
    return lines


MERGE_RETRY_DELAYS = (3, 6, 10, 15)


def is_transient_merge_error(exc):
    text = str(exc)
    return (
        ("GitHub API 405 " in text and ("Base branch was modified" in text or "not mergeable" in text.lower()))
        or "GitHub API 409 " in text
    )


def merge_pull(d, base, number, message):
    for attempt in range(len(MERGE_RETRY_DELAYS) + 1):
        try:
            merged = rs.api_request("PUT", f"{base}/pulls/{number}/merge",
                                    {"merge_method": "merge", "sha": d["sha"], "commit_message": message})
            check(merged["merged"], "Merge declined")
            return
        except rs.SubmissionError as exc:
            if not is_transient_merge_error(exc) or attempt >= len(MERGE_RETRY_DELAYS):
                raise
            delay = MERGE_RETRY_DELAYS[attempt]
            print(f"Transient merge error ({exc}), retrying in {delay}s...", flush=True)
            time.sleep(delay)
            pr = rs.pull_info(number)
            check(pr["head"]["sha"] == d["sha"] and pr["base"]["ref"] == "main"
                  and pr["state"] == "open" and not pr["draft"] and time.time() < d["exp"], "PR changed")


def execute(d):
    validate(d)
    claim = callback(d, "claim")
    result = "failure"
    try:
        number = d["pr"]
        base = f"/repos/{REPO}"
        pr = rs.pull_info(number)
        check(pr["head"]["sha"] == d["sha"] and pr["base"]["ref"] == "main"
              and pr["state"] == "open" and not pr["draft"] and time.time() < d["exp"], "PR changed")
        if d["action"] == "approve":
            message = f"审核员：{reviewer_name(claim)}"
            authors = coauthor_lines(claim)
            if authors:
                message += "\n\n" + "\n".join(authors)
            merge_pull(d, base, number, message)
            result = "partial"
            rs.api_request("POST", f"{base}/actions/workflows/resource-submissions.yml/dispatches", {"ref": "main"})
            tag = "审核已通过"
        elif d["action"] == "reject":
            rs.api_request("PATCH", f"{base}/pulls/{number}", {"state": "closed"})
            result = "partial"
            tag = "[ABCC_REFUSE]"
        else:
            tag = f"[ABCC_NEEDFIX_{d['id']}]"
        reason = claim["reason"].replace("@", "＠")
        text = f"{tag} {reason}\n\n审核员 {reviewer_name(claim)} · {d['level']} · `{d['sha'][:10]}` · `{d['id']}`"
        others = other_participants(claim)
        if others:
            text += "\n参与审核：" + "、".join(others)
        rs.api_request("POST", f"{base}/issues/{number}/comments", {"body": text})
        result = "success"
    finally:
        callback(d, result)


if __name__ == "__main__":
    execute(verify(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()), time.time()))
