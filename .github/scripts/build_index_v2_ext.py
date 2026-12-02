"""Build the optional official catalog extension from approved CSV revisions."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from google.protobuf.message import DecodeError
from index_v2_ext_pb2 import IndexExtension, Localization
from resource_submissions import parse_csv_rows, validate_index_entries

SCHEMA_VERSION = 1
MAX_INDEX = 8 * 1024 * 1024
MAX_MANIFEST = 512 * 1024
MAX_TREE = 12 * 1024 * 1024
MAX_ROWS = 20_000
MAX_LOCALES = 32
MAX_PREVIEWS = 16
LOCALE = re.compile(r"[a-z]{2,8}(?:-[a-z0-9]{1,8})*", re.I | re.ASCII)
REPOSITORY_PART = re.compile(r"[a-z0-9._-]{1,100}", re.I | re.ASCII)
REVISION = re.compile(r"[0-9a-f]{7,40}", re.I | re.ASCII)
IMG_EXTENSIONS = frozenset({".avif", ".bmp", ".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"})
REPO_FIELDS = ("repo_owner", "repo_name", "repo_commit_hash")
LIST_FIELDS = frozenset({"tags", "devices", "device_vendors"})
ROW_FIELDS = ("id", "name", "restype", *REPO_FIELDS, "icon", "cover", "tags", "device_vendors", "devices", "paid_type")
Coordinates = tuple[str, str, str]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Neither raw manifest reads nor GitHub API reads need redirects. Never
        # forward the Actions token to an upstream-provided location.
        return None


def remote_json(url: str, max_bytes: int, *, missing_ok: bool = False):
    api = urlsplit(url).hostname == "api.github.com"
    headers = {"User-Agent": "resource-index-builder"}
    token = os.environ.get("GH_TOKEN") if api else None
    if token:
        headers.update({"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    opener = build_opener(NoRedirect())
    for attempt in range(2):
        try:
            with opener.open(Request(url, headers=headers), timeout=8) as response:
                data = response.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise ValueError("remote JSON exceeds size limit")
                return json.loads(data.decode("utf-8-sig"))
        except HTTPError as error:
            error.close()
            if missing_ok and error.code == 404:
                return None
            if error.code not in {429, 500, 502, 503, 504} or attempt:
                raise
        except (URLError, TimeoutError):
            if attempt:
                raise
        time.sleep(0.6)


def checked_path(value) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip() or len(value.encode()) > 512:
        return None
    parts = value.split("/")
    if any(p in {"", ".", ".."} for p in parts) or ":" in value:
        return None
    if any(c in "\\%?#" or ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        return None
    return value if Path(value).suffix.lower() in IMG_EXTENSIONS else None


def normalize_localizations(manifest) -> list[Localization]:
    if manifest is None:
        return []  # Legacy resource without manifest_v2.json.
    if not isinstance(manifest, dict):
        raise ValueError("manifest root is not an object")
    ext = manifest.get("ext")
    entries = ext.get("i18n") if isinstance(ext, dict) else None
    if entries is None:
        return []
    if not isinstance(entries, dict) or len(entries) > MAX_LOCALES:
        raise ValueError("ext.i18n must be an object with at most 32 locales")
    localized = []
    seen = set()
    for tag, fields in sorted(entries.items(), key=lambda pair: pair[0].lower()):
        if not LOCALE.fullmatch(tag) or len(tag) > 63 or tag.lower() in seen:
            raise ValueError("ext.i18n has an invalid or duplicate locale")
        if not isinstance(fields, dict):
            raise ValueError("localized metadata must be an object")
        seen.add(tag.lower())
        row = Localization(locale=tag)
        for name, limit in (("name", 512), ("description", 16_384)):
            if name not in fields:
                continue
            value = fields[name]
            if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit:
                raise ValueError(f"invalid localized {name}")
            setattr(row, name, value)
        for role in ("icon", "cover"):
            if role not in fields:
                continue
            path = checked_path(fields[role])
            if path is None:
                raise ValueError(f"invalid localized {role} path")
            setattr(row, role, path)
        if "preview" in fields:
            paths = fields["preview"]
            if not isinstance(paths, list) or len(paths) > MAX_PREVIEWS or not all(map(checked_path, paths)):
                raise ValueError("invalid localized preview list")
            row.preview.SetInParent()
            row.preview.paths.extend(paths)
        if len(row.ListFields()) > 1:
            localized.append(row)
    return localized


def load_repo(coordinates: Coordinates) -> list[Localization]:
    owner, repo, revision = coordinates
    if (not all(REPOSITORY_PART.fullmatch(part) and part not in {".", ".."} for part in (owner, repo))
            or not REVISION.fullmatch(revision)):
        raise ValueError("localizations require a pinned repository revision")
    owner, repo, revision = (quote(part, safe="") for part in coordinates)
    raw = f"https://raw.githubusercontent.com/{owner}/{repo}/{revision}/manifest_v2.json"
    localized = normalize_localizations(remote_json(raw, MAX_MANIFEST, missing_ok=True))
    images = {path for row in localized for path in (row.icon, row.cover, *row.preview.paths) if path}
    if not images:
        return localized
    api = f"https://api.github.com/repos/{owner}/{repo}"
    # Resolve the pinned commit once, then validate every referenced image in
    # its tree without transferring image bytes or cloning a resource repo.
    commit = remote_json(f"{api}/commits/{revision}", MAX_MANIFEST)
    tree_hash = commit["commit"]["tree"]["sha"]
    if not isinstance(tree_hash, str) or not re.fullmatch(r"[a-f0-9]{40}", tree_hash):
        raise ValueError("invalid pinned tree hash")
    tree = remote_json(f"{api}/git/trees/{tree_hash}?recursive=1", MAX_TREE)
    if tree.get("truncated"):
        raise ValueError("pinned tree is too large to verify localized images")
    valid = {entry.get("path") for entry in tree["tree"] if entry.get("type") == "blob" and entry.get("mode") in {"100644", "100755"}}
    if not images.issubset(valid):
        raise ValueError("localized image missing from pinned commit")
    return localized


def read_previous(path: Path | None) -> dict[Coordinates, list[Localization]]:
    if path is None or not path.is_file():
        return {}
    if path.stat().st_size > MAX_INDEX:
        return {}
    try:
        index = IndexExtension.FromString(path.read_bytes())
    except DecodeError:
        return {}
    if index.schema_version != SCHEMA_VERSION or len(index.source_csv_sha256) != 32:
        return {}
    return {tuple(getattr(row, field).lower() for field in REPO_FIELDS): list(row.localizations)
            for row in index.resources if row.localization_checked}


def build(source: bytes, previous: dict[Coordinates, list[Localization]], workers: int,
          loader=load_repo) -> tuple[bytes, tuple[int, int, int]]:
    entries, _ = parse_csv_rows(source.decode("utf-8-sig"), "index_v2.csv")
    validate_index_entries(entries)
    if not 0 < len(entries) <= MAX_ROWS:
        raise ValueError("invalid catalog row count")
    index = IndexExtension(schema_version=SCHEMA_VERSION, source_csv_sha256=hashlib.sha256(source).digest())
    cached = dict(previous)
    pending = {}
    def key(entry):
        coordinates = tuple(entry.get(field).strip() for field in REPO_FIELDS)
        return coordinates, tuple(part.lower() for part in coordinates)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for entry in entries:
            coords, lookup = key(entry)
            if lookup not in cached and lookup not in pending:
                pending[lookup] = pool.submit(loader, coords)
        for lookup, job in pending.items():
            try:
                cached[lookup] = job.result()
            except (ValueError, KeyError, TypeError, OSError) as error:
                # One missing revision must never prevent updated rows / deletion
                # from shipping. Use default for this row and retry on next run.
                print(f"Skipped {'/'.join(lookup)}: {str(error)!r}")

    for entry in entries:
        out = index.resources.add()
        for field in ROW_FIELDS:
            value = entry.get(field).strip()
            if field in LIST_FIELDS:
                getattr(out, field).extend(part.strip() for part in value.split(";") if part.strip())
            else:
                setattr(out, field, value)
        _, lookup = key(entry)
        if lookup in cached:
            out.localization_checked = True
            out.localizations.extend(cached[lookup])
    payload = index.SerializeToString(deterministic=True)
    if len(payload) > MAX_INDEX:
        raise ValueError("catalog index extension exceeds client byte limit")
    return payload, (len(entries), len(pending), sum(lookup not in cached for lookup in pending))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, choices=range(1, 17), default=8)
    args = parser.parse_args()
    started = time.monotonic()
    payload, (rows, requests, failures) = build(args.csv.read_bytes(), read_previous(args.previous), args.workers)
    args.output.write_bytes(payload)
    print(f"rows={rows} requested_revisions={requests} retryable_revisions={failures} bytes={len(payload)} seconds={time.monotonic()-started:.2f}")


if __name__ == "__main__":
    main()
