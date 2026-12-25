"""アプリ内アップデート機能の単体テスト

実行:
    python -m unittest discover -s tests -t . -v
"""

import hashlib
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
    """テスト用の exe パッケージ zip を作る（フル版相当）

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


def make_github_release(marker="1", with_update=True, with_full=True) -> dict:
    """テスト用の GitHub API のリリース JSON（生の形）"""
    assets = []
    if with_full:
        assets.append({
            "name": nico_updater.FULL_PACKAGE_NAME,
            "browser_download_url": "https://example.com/" + nico_updater.FULL_PACKAGE_NAME,
            "size": 333000000,
            "digest": "sha256:" + "a" * 64,
        })
    if with_update:
        assets.append({
            "name": nico_updater.UPDATE_PACKAGE_NAME,
            "browser_download_url": "https://example.com/" + nico_updater.UPDATE_PACKAGE_NAME,
            "size": 3500000,
            "digest": "sha256:" + "b" * 64,
        })
    body = ""
    if marker is not None:
        body = f"## 変更点\n- 軽くなった\n\n<!-- runtime-compat: {marker} -->\n"
    return {
        "tag_name": "v1.0.3",
        "name": "nico-player v1.0.3",
        "body": body,
        "html_url": "https://github.com/sepiosnatto/nico-player/releases/tag/v1.0.3",
        "published_at": "2026-12-01T00:00:00Z",
        "assets": assets,
    }


def make_release(marker="1", with_update=True, with_full=True) -> dict:
    """テスト用のリリース情報（fetch_latest_release が返す正規化済みの形）"""
    rel = {
        "tag_name": "v1.0.3",
        "version": "1.0.3",
        "name": "nico-player v1.0.3",
        "body": "" if marker is None else f"<!-- runtime-compat: {marker} -->",
        "html_url": "https://github.com/sepiosnatto/nico-player/releases/tag/v1.0.3",
        "published_at": "2026-12-01T00:00:00Z",
        "zip_name": "",
        "zip_url": "",
        "zip_size": 0,
        "update_zip_name": "",
        "update_zip_url": "",
        "update_zip_size": 0,
        "runtime_compat": "" if marker is None else marker,
    }
    if with_full:
        rel.update({
            "zip_name": nico_updater.FULL_PACKAGE_NAME,
            "zip_url": "https://example.com/" + nico_updater.FULL_PACKAGE_NAME,
            "zip_size": 333000000,
        })
    if with_update:
        rel.update({
            "update_zip_name": nico_updater.UPDATE_PACKAGE_NAME,
            "update_zip_url": "https://example.com/" + nico_updater.UPDATE_PACKAGE_NAME,
            "update_zip_size": 3500000,
        })
    return rel


def make_update_zip(path):
    """テスト用の軽量更新 zip（exe と文書だけ。_internal や dll は入らない）"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("nico_player/nico_player.exe", b"MZ-update")
        zf.writestr("nico_player/使い方ガイド.md", "# ガイド（新）")
        zf.writestr("nico_player/README.md", "readme（新）")
        zf.writestr("nico_player/LICENSE", "MIT")
        zf.writestr("nico_player/THIRD_PARTY_NOTICES.md", "notices")
        zf.writestr("nico_player/images/main_window.png", b"\x89PNG-new")
        zf.writestr("nico_player/runtime_compat.txt", "1\n")
    return path


class ReleaseAssetParseTest(unittest.TestCase):
    """fetch_latest_release が軽量 zip と最近のマーカーを拾う"""

    def test_picks_both_assets_and_marker(self):
        data = make_github_release()
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(200, data)):
            rel = nico_api.fetch_latest_release()
        self.assertEqual(rel["zip_name"], nico_updater.FULL_PACKAGE_NAME)
        self.assertEqual(rel["zip_size"], 333000000)
        self.assertEqual(rel["update_zip_name"], nico_updater.UPDATE_PACKAGE_NAME)
        self.assertEqual(
            rel["update_zip_url"], "https://example.com/" + nico_updater.UPDATE_PACKAGE_NAME
        )
        self.assertEqual(rel["update_zip_size"], 3500000)
        self.assertEqual(rel["zip_digest"], "sha256:" + "a" * 64)
        self.assertEqual(rel["update_zip_digest"], "sha256:" + "b" * 64)
        self.assertEqual(rel["runtime_compat"], "1")
        # 軽量 zip をフル版と取り違えていない
        self.assertNotEqual(rel["zip_url"], rel["update_zip_url"])

    def test_missing_marker_is_empty(self):
        data = make_github_release(marker=None)
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(200, data)):
            rel = nico_api.fetch_latest_release()
        self.assertEqual(rel["runtime_compat"], "")

    def test_parse_runtime_compat_spacing(self):
        self.assertEqual(nico_api.parse_runtime_compat("a\n<!--runtime-compat: 7-->\nb"), "7")
        self.assertEqual(nico_api.parse_runtime_compat("<!-- RUNTIME-COMPAT: 7 -->"), "")
        self.assertEqual(nico_api.parse_runtime_compat(""), "")

    def test_asset_names_are_shared_with_updater(self):
        # 片方だけ変えると選ぶ zip と探す zip がずれるので固定
        self.assertEqual(nico_api.FULL_PACKAGE_NAME, nico_updater.FULL_PACKAGE_NAME)
        self.assertEqual(nico_api.UPDATE_PACKAGE_NAME, nico_updater.UPDATE_PACKAGE_NAME)

    def test_falls_back_to_windows_zip_when_names_change(self):
        data = make_github_release(with_full=False, marker=None)
        data["assets"] = [
            {"name": "something-else.zip", "browser_download_url": "https://example.com/s.zip", "size": 5},
            {"name": "nico_player-windows-arm64.zip", "browser_download_url": "https://example.com/a.zip", "size": 9,
             "digest": "sha256:" + "c" * 64},
        ]
        with mock.patch("nico_api.requests.get", return_value=FakeResponse(200, data)):
            rel = nico_api.fetch_latest_release()
        self.assertEqual(rel["zip_name"], "nico_player-windows-arm64.zip")
        self.assertEqual(rel["zip_size"], 9)
        self.assertEqual(rel["zip_digest"], "sha256:" + "c" * 64)


class RuntimeCompatFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_compat_")
        self.path = os.path.join(self.tmp, "runtime_compat.txt")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_missing_file_uses_build_constant(self):
        with mock.patch("nico_api.RUNTIME_COMPAT_PATH", self.path):
            self.assertEqual(
                nico_api.load_installed_runtime_compat(), nico_api.RUNTIME_COMPAT_VERSION
            )
            self.assertEqual(nico_api.load_installed_runtime_compat("5"), "5")

    def test_reads_written_value(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("2\n")
        with mock.patch("nico_api.RUNTIME_COMPAT_PATH", self.path):
            self.assertEqual(nico_api.load_installed_runtime_compat(), "2")

    def test_ignores_broken_value(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("1\n-- 変な値")
        with mock.patch("nico_api.RUNTIME_COMPAT_PATH", self.path):
            self.assertEqual(
                nico_api.load_installed_runtime_compat(), nico_api.RUNTIME_COMPAT_VERSION
            )


class SelectUpdateAssetTest(unittest.TestCase):
    def test_lightweight_when_marker_matches(self):
        asset = nico_updater.select_update_asset(make_release("1"), "1")
        self.assertEqual(asset["kind"], "update")
        self.assertEqual(asset["name"], nico_updater.UPDATE_PACKAGE_NAME)
        self.assertEqual(asset["url"], "https://example.com/" + nico_updater.UPDATE_PACKAGE_NAME)
        self.assertEqual(asset["size"], 3500000)

    def test_full_when_runtime_compat_differs(self):
        # 土台が変わったリリース: 軽量 zip を当てると動かなくなるのでフル版
        asset = nico_updater.select_update_asset(make_release("2"), "1")
        self.assertEqual(asset["kind"], "full")
        self.assertEqual(asset["name"], nico_updater.FULL_PACKAGE_NAME)
        self.assertEqual(asset["url"], "https://example.com/" + nico_updater.FULL_PACKAGE_NAME)
        self.assertEqual(asset["size"], 333000000)

    def test_full_when_marker_missing(self):
        asset = nico_updater.select_update_asset(make_release(None), "1")
        self.assertEqual(asset["kind"], "full")

    def test_full_when_no_lightweight_asset(self):
        asset = nico_updater.select_update_asset(make_release("1", with_update=False), "1")
        self.assertEqual(asset["kind"], "full")

    def test_full_when_local_compat_unknown(self):
        for local in ("", None):
            self.assertEqual(
                nico_updater.select_update_asset(make_release("1"), local)["kind"], "full"
            )

    def test_full_when_release_is_not_a_dict(self):
        self.assertEqual(nico_updater.select_update_asset(None, "1")["kind"], "full")


class PrepareUpdateLightweightTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prepare(self, release, zip_path, local):
        # サイズ照合があるので、テスト用 zip の実サイズをリリース情報へ入れる
        release = dict(release)
        release["zip_size"] = os.path.getsize(zip_path)
        release["update_zip_size"] = os.path.getsize(zip_path)

        def fake_download(url, dest, progress=None, cancel=None, **kw):
            import shutil

            shutil.copyfile(zip_path, dest)
            return dest

        work = os.path.join(self.tmp, "work")
        os.makedirs(work, exist_ok=True)
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            return nico_updater.prepare_update(
                release, work_dir=work, local_runtime_compat=local
            )

    def test_lightweight_zip_needs_only_the_exe(self):
        zip_path = make_update_zip(os.path.join(self.tmp, "u.zip"))
        info = self._prepare(make_release("1"), zip_path, "1")
        self.assertEqual(info["asset"]["kind"], "update")
        self.assertEqual(os.path.basename(info["zip_path"]), nico_updater.UPDATE_PACKAGE_NAME)
        # dll が無くても足りない扱いにしない
        self.assertEqual(nico_updater.validate_package(info["package_root"], "update"), [])
        self.assertEqual(
            nico_updater.validate_package(info["package_root"]), ["libmpv-2.dll"]
        )
        self.assertEqual(info["runtime_compat"], "1")

    def test_lightweight_falls_back_to_marker_without_compat_file(self):
        zip_path = os.path.join(self.tmp, "u2.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("nico_player/nico_player.exe", b"MZ")
        info = self._prepare(make_release("1"), zip_path, "1")
        self.assertEqual(info["runtime_compat"], "1")

    def test_full_zip_when_runtime_compat_differs(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "f.zip"), "folder")
        info = self._prepare(make_release("2"), zip_path, "1")
        self.assertEqual(info["asset"]["kind"], "full")
        self.assertEqual(os.path.basename(info["zip_path"]), nico_updater.FULL_PACKAGE_NAME)

    def test_full_zip_without_compat_file_records_nothing(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "f2.zip"), "folder")
        info = self._prepare(make_release("2"), zip_path, "1")
        # パッケージに runtime_compat.txt が無い → 手元のファイルは触らない
        self.assertEqual(info["runtime_compat"], "")


class LightweightOverwriteTest(unittest.TestCase):
    """軽量 zip を当てても、_internal・libmpv-2.dll・ユーザーデータが消えない

    実際のコピーは Windows の PowerShell + robocopy が行うので、ここでは
    スクリプトと同じ規則（zip に入っているファイルだけ上書き、除外リストは触らない）
    を Python で再現して確かめる。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")
        self.target = os.path.join(self.tmp, "ニコ動")
        self._write(os.path.join(self.target, "nico_player.exe"), b"MZ-old")
        self._write(os.path.join(self.target, "libmpv-2.dll"), b"DLL-old")
        self._write(os.path.join(self.target, "_internal", "base_library.zip"), b"PK-old")
        self._write(os.path.join(self.target, "_internal", "PySide6", "Qt6Core.dll"), b"QT-old")
        self._write(os.path.join(self.target, "nico_cookies.txt"), b"secret")
        self._write(os.path.join(self.target, "nico_config.json"), b'{"theme": "dark"}')
        self._write(os.path.join(self.target, "installed_version.txt"), b"1.0.2")
        self._write(os.path.join(self.target, "web_profile", "state.json"), b"profile")
        self._write(os.path.join(self.target, "downloads", "old.mp4"), b"video")
        self._write(os.path.join(self.target, "使い方ガイド.md"), "# ガイド（旧）")
        self._write(os.path.join(self.target, "images", "main_window.png"), b"\x89PNG-old")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _write(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(data, bytes) else "w"
        with open(path, mode) as f:
            f.write(data)

    @staticmethod
    def _read(path):
        with open(path, "rb") as f:
            return f.read()

    def _copy_like_robocopy(self, src: str, dst: str):
        """robocopy /E（上書き・除外指定）と同じ動きの再現"""
        import shutil

        preserve = set(nico_updater.PRESERVE_FILES) | set(nico_updater.PRESERVE_DIRS)
        src_abs = os.path.abspath(src)

        def ignore(dir_path, names):
            if os.path.abspath(dir_path) != src_abs:
                return []
            return [n for n in names if n in preserve]

        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ignore)

    def test_lightweight_update_keeps_internal_and_user_data(self):
        zip_path = make_update_zip(os.path.join(self.tmp, "u.zip"))
        work = os.path.join(self.tmp, "work")
        os.makedirs(work)

        def fake_download(url, dest, progress=None, cancel=None, **kw):
            import shutil

            shutil.copyfile(zip_path, dest)
            return dest

        release = make_release("1")
        release["update_zip_size"] = os.path.getsize(zip_path)
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            info = nico_updater.prepare_update(
                release, work_dir=work, local_runtime_compat="1"
            )
        self.assertEqual(info["asset"]["kind"], "update")

        # スクリプトが _internal を退避しないこと（軽量更新の判定）
        script = nico_updater.build_update_script(
            self.target, info["package_root"], 1,
            work_dir=work, log_path=os.path.join(self.tmp, "log.txt"),
            version="1.0.3", runtime_compat=info["runtime_compat"],
        )
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        self.assertIn("$ReplaceInternal  = $false", code)

        self._copy_like_robocopy(info["package_root"], self.target)

        # 本体と文書は新しいものに入れ替わる
        self.assertEqual(self._read(os.path.join(self.target, "nico_player.exe")), b"MZ-update")
        with open(os.path.join(self.target, "使い方ガイド.md"), encoding="utf-8") as f:
            self.assertIn("新", f.read())
        self.assertEqual(self._read(os.path.join(self.target, "images", "main_window.png")), b"\x89PNG-new")
        self.assertEqual(self._read(os.path.join(self.target, "runtime_compat.txt")).strip(), b"1")

        # 土台とユーザーデータはそのまま
        self.assertEqual(self._read(os.path.join(self.target, "libmpv-2.dll")), b"DLL-old")
        self.assertEqual(self._read(os.path.join(self.target, "_internal", "base_library.zip")), b"PK-old")
        self.assertEqual(
            self._read(os.path.join(self.target, "_internal", "PySide6", "Qt6Core.dll")), b"QT-old"
        )
        self.assertEqual(self._read(os.path.join(self.target, "nico_cookies.txt")), b"secret")
        self.assertEqual(
            self._read(os.path.join(self.target, "nico_config.json")), b'{"theme": "dark"}'
        )
        self.assertEqual(self._read(os.path.join(self.target, "web_profile", "state.json")), b"profile")
        self.assertEqual(self._read(os.path.join(self.target, "downloads", "old.mp4")), b"video")

    def test_full_update_script_restores_internal(self):
        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(os.path.join(src, "_internal"))
        self._write(os.path.join(src, "nico_player.exe"), b"MZ")
        script = nico_updater.build_update_script(
            self.target, src, 1,
            work_dir=os.path.join(self.tmp, "w"), log_path=os.path.join(self.tmp, "log.txt"),
            runtime_compat="2",
        )
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        self.assertIn("$ReplaceInternal  = $true", code)
        self.assertIn("$NewRuntimeCompat = '2'", code)
        self.assertIn("_internal.old-update", code)
        self.assertIn("if ($ReplaceInternal -and (Test-Path -LiteralPath $internalDir))", code)
        self.assertIn("if ($ReplaceInternal -and (Test-Path -LiteralPath $BackupDir))", code)


class ApplyUpdateTest(unittest.TestCase):
    """apply_update が選んだ zip と土台世代をヘルパーに渡しているか"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import glob
        import shutil

        for p in glob.glob(os.path.join(tempfile.gettempdir(), "nico_player_update_*.ps1")):
            try:
                os.remove(p)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_apply_update_wires_compat_into_script(self):
        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(src)
        with open(os.path.join(src, "nico_player.exe"), "wb") as f:
            f.write(b"MZ")
        target = os.path.join(self.tmp, "target")
        os.makedirs(target)
        info = {
            "work_dir": os.path.join(self.tmp, "w"),
            "zip_path": os.path.join(self.tmp, "w", nico_updater.UPDATE_PACKAGE_NAME),
            "package_root": src,
            "target_dir": target,
            "pid": 99,
            "asset": {"kind": "update"},
            "runtime_compat": "1",
        }
        captured = {}

        def fake_launch(path):
            captured["script"] = path
            return object()

        with mock.patch("nico_updater.prepare_update", return_value=info), \
                mock.patch("nico_updater.launch_update_helper", side_effect=fake_launch):
            out = nico_updater.apply_update(
                {"version": "1.0.4"}, asset={"kind": "update", "url": "https://example.com/u.zip"}
            )

        with open(captured["script"], "r", encoding="utf-8-sig") as f:
            code = f.read()
        self.assertIn("$NewVersion    = '1.0.4'", code)
        self.assertIn("$NewRuntimeCompat = '1'", code)
        self.assertIn("$ReplaceInternal  = $false", code)  # _internal 入りでないので軽量
        self.assertEqual(out["script_path"], captured["script"])


class UpdaterSafetyTest(unittest.TestCase):
    """zip 展開のパス検証とダウンロード検証（安全性修正）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_test_")

    def tearDown(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_extract_blocks_absolute_and_drive_paths(self):
        zip_path = os.path.join(self.tmp, "evil.zip")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("nico_player/nico_player.exe", b"MZ")
            zf.writestr("C:/evil.dll", b"bad")
            zf.writestr("C:evil2.dll", b"bad")
            zf.writestr("//server/share/evil3.dll", b"bad")
            zf.writestr("/abs/evil4.dll", b"bad")
            zf.writestr("nico_player/../../escape.txt", b"bad")
            zf.writestr("nico_player\\..\\..\\escape2.txt", b"bad")
        out = os.path.join(self.tmp, "out")
        nico_updater.extract_zip(zip_path, out)
        # 正規のファイルだけが展開される
        self.assertTrue(os.path.isfile(os.path.join(out, "nico_player", "nico_player.exe")))
        for name in ("evil.dll", "evil2.dll", "evil3.dll", "evil4.dll",
                     "escape.txt", "escape2.txt"):
            self.assertFalse(os.path.exists(os.path.join(self.tmp, name)), name)
            self.assertFalse(os.path.exists(os.path.join(out, name)), name)
        self.assertFalse(os.path.exists(os.path.join(out, "C:")))

    def test_extract_rejects_zip_bomb_ratio(self):
        zip_path = os.path.join(self.tmp, "bomb.zip")
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # 圧縮率が上限を超える中身（ゼロ埋め 20MB）
            zf.writestr("nico_player/big.bin", b"\0" * (20 * 1024 * 1024))
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.extract_zip(zip_path, os.path.join(self.tmp, "bomb"))

    def test_verify_downloaded_zip_size_mismatch(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "a.zip"), "folder")
        size = os.path.getsize(zip_path)
        nico_updater.verify_downloaded_zip(zip_path, size)  # 一致すれば通る
        nico_updater.verify_downloaded_zip(zip_path, 0)  # サイズ不明なら照合しない
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.verify_downloaded_zip(zip_path, size + 1)

    def test_verify_downloaded_zip_digest(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "a.zip"), "folder")
        size = os.path.getsize(zip_path)
        with open(zip_path, "rb") as f:
            digest = "sha256:" + hashlib.sha256(f.read()).hexdigest()
        # 一致すれば通る（大文字 hex でもよい）
        nico_updater.verify_downloaded_zip(zip_path, size, digest)
        nico_updater.verify_downloaded_zip(zip_path, size, digest.upper().replace("SHA256:", "sha256:"))
        # 不一致なら必ず止める
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.verify_downloaded_zip(zip_path, size, "sha256:" + "0" * 64)
        # digest が無い・形式が想定外なら、サイズ照合＋zip 検証に
        # フォールバックして通る（古いリリースからの更新を壊さない）
        for bad in ("", None, "sha256:xyz", "md5:" + "0" * 32, "0" * 64):
            nico_updater.verify_downloaded_zip(zip_path, size, bad)
        # フォールバック時もサイズ不一致は止める
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.verify_downloaded_zip(zip_path, size + 1, "")

    def test_verify_downloaded_zip_not_a_zip(self):
        path = os.path.join(self.tmp, "broken.zip")
        with open(path, "wb") as f:
            f.write(b"not a zip at all")
        with self.assertRaises(nico_updater.UpdateError):
            nico_updater.verify_downloaded_zip(path, os.path.getsize(path))

    def test_prepare_update_rejects_size_mismatch(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "pkg.zip"), "folder")

        def fake_download(url, dest, progress=None, cancel=None, **kw):
            import shutil

            shutil.copyfile(zip_path, dest)
            return dest

        release = {
            "zip_url": "https://example.com/x.zip",
            "zip_name": "x.zip",
            "zip_size": os.path.getsize(zip_path) + 100,
        }
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            with self.assertRaises(nico_updater.UpdateError):
                nico_updater.prepare_update(release)

    def test_prepare_update_rejects_digest_mismatch(self):
        zip_path = make_package_zip(os.path.join(self.tmp, "pkg.zip"), "folder")

        def fake_download(url, dest, progress=None, cancel=None, **kw):
            import shutil

            shutil.copyfile(zip_path, dest)
            return dest

        release = {
            "zip_url": "https://example.com/x.zip",
            "zip_name": "x.zip",
            "zip_size": os.path.getsize(zip_path),
            "zip_digest": "sha256:" + "0" * 64,
        }
        with mock.patch("nico_updater.download_file", side_effect=fake_download):
            with self.assertRaises(nico_updater.UpdateError):
                nico_updater.prepare_update(release)

    def test_validate_package_rejects_empty_exe(self):
        root = os.path.join(self.tmp, "pkg")
        os.makedirs(root)
        open(os.path.join(root, "nico_player.exe"), "wb").close()
        with open(os.path.join(root, "libmpv-2.dll"), "wb") as f:
            f.write(b"MZ")
        self.assertEqual(nico_updater.validate_package(root), ["nico_player.exe"])
        self.assertEqual(nico_updater.validate_package(root, "update"), ["nico_player.exe"])

    def test_script_keeps_backup_until_new_version_runs(self):
        src = os.path.join(self.tmp, "pkg", "nico_player")
        os.makedirs(os.path.join(src, "_internal"))
        with open(os.path.join(src, "nico_player.exe"), "wb") as f:
            f.write(b"MZ")
        script = nico_updater.build_update_script(
            os.path.join(self.tmp, "target"), src, 1,
            work_dir=os.path.join(self.tmp, "w"),
            log_path=os.path.join(self.tmp, "log.txt"),
        )
        with open(script, "r", encoding="utf-8-sig") as f:
            code = f.read()
        # 起動確認（HasExited）より前にバックアップを消していない
        self.assertIn("HasExited", code)
        self.assertLess(code.index("HasExited"), code.index("removing backups"))
        # libmpv-2.dll も退避・復旧の対象
        self.assertIn("libmpv-2.dll.old-update", code)
        self.assertIn("restored libmpv-2.dll from backup", code)
        # 0 バイト exe の確認
        self.assertIn("is empty after copy", code)


if __name__ == "__main__":
    unittest.main()
