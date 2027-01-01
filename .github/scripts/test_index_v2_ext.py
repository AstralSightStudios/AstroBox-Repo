import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build_index_v2_ext import build, checked_path, load_repo, normalize_localizations, read_previous
from index_v2_ext_pb2 import IndexExtension
from resource_submissions import HEADER_LINE


def csv_for(*resources):
    rows = [f"{name},Default {name},watchface,owner,{name},{revision},icon.png,cover.png,tag,xiaomi,xmb10," for name, revision in resources]
    return ("\n".join((HEADER_LINE, *rows)) + "\n").encode()


class IndexExtensionTest(unittest.TestCase):
    def test_incremental_checks_only_changed_or_failed_revisions_and_removes_delisted_rows(self):
        first = csv_for(("delisted", "0123456"), ("keep", "0123456"), ("change", "0123456"), ("retry", "0123456"))
        checked = []

        def loader(coords):
            _, name, revision = coords
            checked.append(coords)
            if name == "retry" and len(checked) <= 4:
                raise OSError("transient")
            if name == "keep":
                return []  # Remembers successful absence.
            return normalize_localizations({"ext": {"i18n": {"en": {"name": f"Localized {revision}", "preview": []}}}})

        payload, stats = build(first, {}, 1, loader)
        self.assertEqual(stats, (4, 4, 1))
        with tempfile.TemporaryDirectory() as tmp:
            previous = Path(tmp) / "index_v2_ext.pb"
            previous.write_bytes(payload)
            second = csv_for(("keep", "0123456"), ("change", "abcdef0"), ("retry", "0123456"))
            payload, stats = build(second, read_previous(previous), 1, loader)
        self.assertEqual(stats, (3, 2, 0))
        self.assertEqual([coords[1] for coords in checked[4:]], ["change", "retry"])
        wire = IndexExtension.FromString(payload)
        self.assertEqual(wire.source_csv_sha256, hashlib.sha256(second).digest())
        self.assertEqual([row.id for row in wire.resources], ["keep", "change", "retry"])
        self.assertEqual(wire.resources[1].name, "Default change")
        self.assertEqual(wire.resources[1].localizations[0].name, "Localized abcdef0")
        self.assertTrue(wire.resources[1].localizations[0].HasField("preview"))

    def test_uses_manifest_and_regular_image_blobs_at_the_pinned_revision(self):
        manifest = {"ext": {"i18n": {"en": {"cover": "en/cover.webp", "preview": ["en/screenshot.png"]}}}}
        tree_hash = "a" * 40
        tree = {"tree": [
            {"type": "blob", "mode": "100644", "path": "en/cover.webp"},
            {"type": "blob", "mode": "100644", "path": "en/screenshot.png"},
        ]}
        with patch("build_index_v2_ext.remote_json", side_effect=[manifest, {"commit": {"tree": {"sha": tree_hash}}}, tree]) as request:
            localized = load_repo(("owner", "repo", "abcdef0"))
        self.assertEqual(localized[0].cover, "en/cover.webp")
        self.assertTrue(request.call_args_list[0].args[0].endswith("/abcdef0/manifest_v2.json"))
        self.assertTrue(request.call_args_list[1].args[0].endswith("/commits/abcdef0"))
        tree["tree"][0]["mode"] = "120000"
        with patch("build_index_v2_ext.remote_json", side_effect=[manifest, {"commit": {"tree": {"sha": tree_hash}}}, tree]):
            with self.assertRaisesRegex(ValueError, "image missing"):
                load_repo(("owner", "repo", "abcdef0"))

    def test_rejects_external_escaped_and_traversal_paths(self):
        for path in ("//outside/img.jpg", "../file.png", "a/%2e%2e/file.png", "a/b.png?x=y", "data:foo.png"):
            with self.subTest(path=path):
                self.assertIsNone(checked_path(path))
        self.assertEqual(checked_path("i18n/日本語/cover.webp"), "i18n/日本語/cover.webp")

    def test_rejects_case_insensitive_locale_duplicates(self):
        with self.assertRaisesRegex(ValueError, "duplicate locale"):
            normalize_localizations({"ext": {"i18n": {"en-US": {"name": "one"}, "EN-us": {"name": "two"}}}})
