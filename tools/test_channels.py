import argparse
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import channels

REPO = "owner/repo"
PAGES = "https://owner.github.io/repo"


class ChannelsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.listed = []

    def add(self, version, build, prerelease=False, draft=False, data=None):
        tag = channels.TAG_PREFIX + version
        folder = self.root / "assets" / tag
        folder.mkdir(parents=True, exist_ok=True)
        images = []
        for role in ("hub", "sensor"):
            body = data or f"{role} {version}".encode()
            (folder / f"{role}.bin").write_bytes(body)
            images.append({"role": role, "file": f"{role}.bin", "size": len(body),
                           "sha256": channels.sha256(body)})
        (folder / "release.json").write_text(json.dumps(
            {"schema": 1, "version": version, "build": build, "images": images}))
        self.listed = [r for r in self.listed if r["tag_name"] != tag]
        self.listed.append({"tag_name": tag, "draft": draft, "prerelease": prerelease})
        return folder

    def build(self):
        (self.root / "releases.json").write_text(json.dumps(self.listed))
        site = self.root / "site"
        channels.build(argparse.Namespace(
            releases=self.root / "releases.json", assets=self.root / "assets",
            previous=self.root / "previous.json", site=site, repo=REPO, pages_url=PAGES + "/"))
        text = (site / "fw" / "manifest.json").read_text()
        (self.root / "previous.json").write_text(text)
        return json.loads(text)["channels"]

    def test_beta_is_newest_and_stable_skips_prereleases(self):
        self.add("1.1.0", 5)
        self.add("1.2.0-rc.1", 9, prerelease=True)
        self.listed.append({"tag_name": "android-v0.4.0", "draft": False, "prerelease": False})
        result = self.build()
        self.assertEqual("1.1.0", result["stable"]["version"])
        self.assertEqual("1.2.0-rc.1", result["beta"]["version"])

    def test_promotion_keeps_the_same_bytes(self):
        self.add("1.2.0-rc.1", 9, prerelease=True)
        beta = self.build()["beta"]
        self.listed[0]["prerelease"] = False
        self.assertEqual(beta, self.build()["stable"])

    def test_draft_is_invisible_and_empty_channels_are_null(self):
        self.add("1.1.0", 5, draft=True)
        self.assertEqual({"stable": None, "beta": None}, self.build())
        self.assertFalse((self.root / "site" / "fw" / "1.1.0").exists())

    def test_withdrawn_release_leaves_channel_and_copy(self):
        self.add("1.1.0", 5)
        self.add("1.2.0", 6)
        self.build()
        self.listed.pop()
        self.assertEqual("1.1.0", self.build()["stable"]["version"])
        self.assertFalse((self.root / "site" / "fw" / "1.2.0").exists())

    def test_release_goes_first_and_pages_copy_is_identical(self):
        folder = self.add("1.1.0", 5)
        image = self.build()["stable"]["images"][0]
        self.assertEqual([f"https://github.com/{REPO}/releases/download/fw-v1.1.0/hub.bin",
                          f"{PAGES}/fw/1.1.0/hub.bin"], image["urls"])
        copy = self.root / "site" / "fw" / "1.1.0" / "hub.bin"
        self.assertEqual((folder / "hub.bin").read_bytes(), copy.read_bytes())

    def test_damaged_file_stops_publication(self):
        self.add("1.1.0", 5)
        folder = self.add("1.2.0", 6)
        (folder / "hub.bin").write_bytes(b"other")
        with self.assertRaisesRegex(channels.ChannelError, "hub.bin не совпал"):
            self.build()

    def test_released_version_cannot_change(self):
        self.add("1.1.0", 5)
        self.build()
        self.add("1.1.0", 5, data=b"rebuilt")
        with self.assertRaisesRegex(channels.ChannelError, "изменились"):
            self.build()

    def test_foreign_version_missing_file_and_equal_builds_are_rejected(self):
        folder = self.add("1.1.0", 5)
        self.listed[0]["tag_name"] = "fw-v9.9.9"
        folder.rename(folder.with_name("fw-v9.9.9"))
        with self.assertRaisesRegex(channels.ChannelError, "внутри версия"):
            self.build()
        self.listed = []
        (self.add("1.2.0", 6) / "sensor.bin").unlink()
        with self.assertRaisesRegex(channels.ChannelError, "нет файла sensor.bin"):
            self.build()
        self.listed = []
        self.add("1.3.0", 7)
        self.add("1.4.0", 7)
        with self.assertRaisesRegex(channels.ChannelError, "один номер сборки"):
            self.build()

    def test_verify_checks_both_addresses(self):
        self.add("1.1.0", 5)
        self.build()
        args = argparse.Namespace(manifest=self.root / "previous.json")
        with mock.patch.object(channels.time, "sleep"):
            with mock.patch.object(channels, "download",
                                   side_effect=lambda url: f"{url.split('/')[-1][:-4]} 1.1.0".encode()
                                   ) as fetched:
                channels.verify(args)
            self.assertEqual(4, fetched.call_count)
            stale = lambda url: b"old" if "github.io" in url else f"{url.split('/')[-1][:-4]} 1.1.0".encode()
            with mock.patch.object(channels, "download", side_effect=stale):
                with self.assertRaisesRegex(channels.ChannelError, "github.io.*другие байты"):
                    channels.verify(args)


if __name__ == "__main__":
    unittest.main()
