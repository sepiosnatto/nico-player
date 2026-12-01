"""アプリ内アップデート機能の単体テスト

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nico_api  # noqa: E402
import nico_updater  # noqa: E402


RELEASE_JSON = {
    "tag_name": "v1.0.2",
    "name": "nico-player v1.0.2",
    "body": "## 変更点\n- 起動が速くなった",
    "html_url": "https://github.com/sepiosnatto/nico-player/releases/tag/v1.0.2",
    "published_at": "2026-12-01T00:00:00Z",
    "assets": [
        {
            "name": "nicosource.zip",
            "browser_download_url": "https://example.com/source.zip",
            "size": 10,
        },
        {
            "name": "nico_player-windows-x64.zip",
            "browser_download_url": "https://example.com/nico_player-windows-x64.zip",
            "size": 123456,
        },
    ],
}


class FakeResponse:
    def __init__(self, status_code=200, data=None):
        self.status_code = status_code
        self._data = data
        self.headers = {}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class VersionTest(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(nico_api._parse_version("1.0.0"), (1, 0, 0))
        self.assertEqual(nico_api._parse_version("v1.0.1"), (1, 0, 1))
        self.assertEqual(nico_api._parse_version("V2.10.3"), (2, 10, 3))
        self.assertEqual(nico_api._parse_version("v1.0.0-beta.2"), (1, 0, 0))
        self.assertEqual(nico_api._parse_version("1.0.0+build5"), (1, 0, 0))
        self.assertEqual(nico_api._parse_version(""), ())
        self.assertEqual(nico_api._parse_version(None), ())

    def test_is_newer_version(self):
        self.assertTrue(nico_api.is_newer_version("v1.0.1", "1.0.0"))
        self.assertFalse(nico_api.is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(nico_api.is_newer_version("1.0.0", "v1.0.0"))
        self.assertFalse(nico_api.is_newer_version("v0.9.9", "1.0.0"))
        self.assertTrue(nico_api.is_newer_version("1.0.10", "1.0.9"))
        self.assertFalse(nico_api.is_newer_version("1.2", "1.10"))
        self.assertTrue(nico_api.is_newer_version("2", "1.9.9"))
        self.assertFalse(nico_api.is_newer_version("", "1.0.0"))

    def test_app_version_is_semver(self):
        parts = nico_api.APP_VERSION.split(".")
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(p.isdigit() for p in parts))

    def test_load_installed_version(self):
        tmp = tempfile.mkdtemp(prefix="nico_ver_")
        try:
            path = os.path.join(tmp, "installed_version.txt")
            with mock.patch("nico_api.INSTALLED_VERSION_PATH", path):
                # ファイルが無ければソースの APP_VERSION
                self.assertEqual(nico_api.load_installed_version("1.0.0"), "1.0.0")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("1.0.3\n")
                self.assertEqual(nico_api.load_installed_version("1.0.0"), "1.0.3")
                # 古い・おかしな値は無視する
                with open(path, "w", encoding="utf-8") as f:
                    f.write("1.0.0")
                self.assertEqual(nico_api.load_installed_version("1.0.2"), "1.0.2")
                with open(path, "w", encoding="utf-8") as f:
                    f.write("not-a-version")
                self.assertEqual(nico_api.load_installed_version("1.0.2"), "1.0.2")
        finally:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)


class FetchLatestReleaseTest(unittest.TestCase):
    def test_picks_windows_zip_asset(self):
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(200, RELEASE_JSON)) as get:
            rel = nico_api.fetch_latest_release()
        self.assertEqual(rel["version"], "1.0.2")
        self.assertEqual(rel["tag_name"], "v1.0.2")
        self.assertEqual(rel["zip_name"], "nico_player-windows-x64.zip")
        self.assertEqual(rel["zip_url"], "https://example.com/nico_player-windows-x64.zip")
        self.assertEqual(rel["zip_size"], 123456)
        self.assertEqual(rel["body"], RELEASE_JSON["body"])
        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["User-Agent"], "nico-player")
        self.assertEqual(headers["Accept"], "application/vnd.github+json")

    def test_404_is_reported_as_no_release(self):
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(404)):
            with self.assertRaises(nico_api.UpdateCheckError) as ctx:
                nico_api.fetch_latest_release()
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertIn("まだ公開中のリリースがありません", ctx.exception.message)

    def test_network_error(self):
        import requests

        with mock.patch("nico_api.requests.get", side_effect=requests.ConnectionError("boom")):
            with self.assertRaises(nico_api.UpdateCheckError) as ctx:
                nico_api.fetch_latest_release()
        self.assertIn("GitHub に接続できませんでした", ctx.exception.message)

    def test_rate_limit(self):
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(403)):
            with self.assertRaises(nico_api.UpdateCheckError) as ctx:
                nico_api.fetch_latest_release()
        self.assertEqual(ctx.exception.status_code, 403)

    def test_broken_json(self):
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(200, None)):
            with self.assertRaises(nico_api.UpdateCheckError):
                nico_api.fetch_latest_release()


def make_package_zip(path, layout="folder", with_dll=True):
    """テスト用の exe パッケージ zip を作る

    layout="folder": トップが nico_player/ 1 フォルダ
    layout="flat":   zip 直下に exe
    layout="deep":   nico_player/nested の下に exe
    """
    prefixes = {
        "folder": "nico_player/",
        "flat": "",
        "deep": "dist/nico_player/",
    }
    prefix = prefixes[layout]
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(prefix + "nico_player.exe", b"MZ")
        if with_dll:
            zf.writestr(prefix + "libmpv-2.dll", b"MZ")
        zf.writestr(prefix + "_internal/base_library.zip", b"PK")
        zf.writestr(prefix + "readme.txt", b"hello")
    return path


class ZipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_find_package_root_folder(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "a.zip"), "folder")
        nico_updater.extract_zip(zip_path, os.path.join(self.tmp, "out"))
        root = nico_updater.find_package_root(os.path.join(self.tmp, "out"))
        self.assertEqual(os.path.basename(root), "nico_player")
        self.assertEqual(nico_updater.validate_package(root), [])

    def test_find_package_root_flat(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "b.zip"), "flat")
        nico_updater.extract_zip(zip_path, os.path.join(self.tmp, "flat"))
        root = nico_updater.find_package_root(os.path.join(self.tmp, "flat"))
        self.assertEqual(os.path.abspath(root), os.path.abspath(os.path.join(self.tmp, "flat")))

    def test_find_package_root_deep(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "c.zip"), "deep")
        nico_updater.extract_zip(zip_path, os.path.join(self.tmp, "deep"))
        root = nico_updater.find_package_root(os.path.join(self.tmp, "deep"))
        self.assertEqual(os.path.basename(root), "nico_player")

    def test_find_package_root_missing(self):
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        self.assertIsNone(nico_updater.find_package_root(empty))

    def test_validate_package_missing_dll(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "d.zip"), "folder", with_dll=False)
        nico_updater.extract_zip(zip_path, os.path.join(self.tmp, "dll"))
        root = nico_updater.find_package_root(os.path.join(self.tmp, "dll"))
        self.assertEqual(nico_updater.validate_package(root), ["libmpv-2.dll"])

    def test_extract_keeps_japanese_names_and_blocks_traversal(self):
        zip_path = os.path.join(self.tmp, "jp.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            info = zipfile.ZipInfo("nico_player/使い方ガイド.md")
            zf.writestr(info, "テスト")
            zf.writestr("../escape.txt", "bad")
        out = os.path.join(self.tmp, "jp")
        nico_updater.extract_zip(zip_path, out)
        self.assertTrue(os.path.isfile(os.path.join(out, "nico_player", "使い方ガイド.md")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "escape.txt")))


class PrepareUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_prepare_update_downloads_extracts_and_validates(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "pkg.zip"), "folder")

        def fake_download(url, dest, progress=None, cancel=None, **kw):
            import shutil

            shutil.copyfile(zip_path, dest)
            if progress:
                progress(os.path.getsize(dest), os.path.getsize(dest))
            return dest

        work = os.path.join(self.tmp, "work")
        os.makedirs(work)
        release = {"zip_url": "https://example.com/x.zip", "zip_name": "x.zip"}
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            info = nico_updater.prepare_update(release, work_dir=work)
        self.assertEqual(os.path.basename(info["package_root"]), "nico_player")
        self.assertTrue(os.path.isfile(os.path.join(info["package_root"], "nico_player.exe")))
        self.assertEqual(info["pid"], os.getpid())

    def test_prepare_update_cleans_up_on_failure(self):
        def fake_download(url, dest, progress=None, cancel=None, **kw):
            with open(dest, "wb") as f:
                f.write(b"not a zip")
            return dest

        release = {"zip_url": "https://example.com/x.zip", "zip_name": "x.zip"}
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            with self.assertRaises(Exception):
                nico_updater.prepare_update(release)
        leftovers = [d for d in os.listdir(tempfile.gettempdir()) if d.startswith("nico_update_")]
        # このテストで作った作業フォルダが残っていないこと（他の同時実行分は除く）
        self.assertFalse(any("x.zip" in os.listdir(os.path.join(tempfile.gettempdir(), d))
                             for d in leftovers))

    def test_no_zip_asset(self):
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.prepare_update({"zip_url": ""})


class ScriptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import shutil
        import glob

        for p in glob.glob(os.path.join(tempfile.gettempdir(), "nico_player_update_*.ps1")):
            try:
                os.remove(p)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_script_content_and_quoting(self):
        target = os.path.join(self.tmp, "マスター's app")
        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(src)
        log = os.path.join(self.tmp, "update.log")
        script = nico_updater.build_update_script(target, src, 4321, work_dir=os.path.join(self.tmp, "w"), log_path=log)
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        # 日本語パス・シングルクォートのエスケープ
        self.assertIn("マスター''s app", code)
        self.assertIn("$AppPid        = 4321", code)
        # 守るべきユーザーデータがコピー対象から外れている
        self.assertIn("'nico_cookies.txt'", code)
        self.assertIn("'nico_config.json'", code)
        self.assertIn("web_profile'", code)
        self.assertIn("downloads'", code)
        # 主な手順が入っている
        self.assertIn("Get-Process -Id $AppPid", code)
        self.assertIn("robocopy", code)
        self.assertIn("Start-Process", code)
        self.assertIn("nico_player.exe.old-update", code)
        self.assertIn("Restore-Backup", code)
        self.assertIn("Remove-Item -LiteralPath $WorkDir", code)
        self.assertIn("$NewVersion    = $null", code)

    def test_script_records_new_version(self):
        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(src)
        script = nico_updater.build_update_script(
            os.path.join(self.tmp, "target"), src, 77,
            work_dir=os.path.join(self.tmp, "w"), log_path=os.path.join(self.tmp, "log.txt"),
            version="1.2.3",
        )
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        self.assertIn("$NewVersion    = '1.2.3'", code)
        self.assertIn("installed_version.txt", code)
        self.assertIn("Set-Content -LiteralPath", code)
        # UTF-8 BOM 付き（PS 5.1 で日本語が化けない）
        with open(script, "rb") as f:
            self.assertTrue(f.read(3) == b"\xef\xbb\xbf")

    def test_script_is_valid_powershell(self):
        try:
            import tree_sitter_powershell as tsp
            from tree_sitter import Language, Parser
        except Exception:
            self.skipTest("tree_sitter_powershell が無いので構文チェックをスキップ")

        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(src)
        script = nico_updater.build_update_script(
            os.path.join(self.tmp, "target"), src, 1234,
            work_dir=os.path.join(self.tmp, "w"), log_path=os.path.join(self.tmp, "log.txt"),
        )
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        parser = Parser(Language(tsp.language()))
        tree = parser.parse(code.encode("utf-8"))

        def errors(node):
            found = []
            if node.type == "ERROR" or node.is_missing:
                found.append((node.type, node.start_point, node.end_point))
            for child in node.children:
                found.extend(errors(child))
            return found

        self.assertEqual(errors(tree.root_node), [])


if __name__ == "__main__":
    unittest.main()
