"""アプリアイコン（.ico / .png）と、その読み込み・Windows のタスクバー設定のテスト

実行:
    LD_LIBRARY_PATH=/workspace/tmp-libs/root/usr/lib/x86_64-linux-gnu \\
    QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -t .

mpv は起動しない。ICO / PNG はバイト列から直接確認する（Pillow 不要）。
"""

import os
import shutil
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

EXPECTED_ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                      (128, 128), (256, 256)]


def _read_ico_entries(data: bytes):
    """ICO のディレクトリ部を読む: [(width, height, bpp, payload), ...]"""
    reserved, kind, count = struct.unpack("<HHH", data[:6])
    assert reserved == 0 and kind == 1, (reserved, kind)
    entries = []
    for i in range(count):
        w, h, _colors, _res, _planes, bpp, size, offset = struct.unpack(
            "<BBBBHHII", data[6 + 16 * i:6 + 16 * (i + 1)])
        entries.append((w or 256, h or 256, bpp, data[offset:offset + size]))
    return entries


def _import_player():
    """mpv / yt_dlp が入っていない環境でも nico_player を読めるようにする"""
    for name in ("mpv", "yt_dlp"):
        if name in sys.modules:
            continue
        try:
            __import__(name)
        except Exception:
            stub = types.ModuleType(name)

            class _MPV(dict):
                def __init__(self, **kwargs):
                    super().__init__(kwargs)

                def __getattr__(self, attr):
                    return mock.Mock()

            stub.MPV = _MPV
            stub.YoutubeDL = mock.Mock
            stub.utils = mock.Mock
            sys.modules[name] = stub
    try:
        import nico_player  # noqa: E402
    except Exception:
        return None
    return nico_player


class AppIconAssetTest(unittest.TestCase):
    """assets/app_icon.ico と assets/app_icon.png の中身"""

    def test_ico_has_all_sizes(self):
        path = os.path.join(REPO_DIR, "assets", "app_icon.ico")
        self.assertTrue(os.path.isfile(path), "assets/app_icon.ico がありません")
        with open(path, "rb") as f:
            data = f.read()
        entries = _read_ico_entries(data)
        sizes = sorted((w, h) for w, h, _bpp, _payload in entries)
        self.assertEqual(sizes, EXPECTED_ICO_SIZES)
        for w, h, bpp, payload in entries:
            self.assertEqual(w, h)
            self.assertEqual(bpp, 32)
            if w == 256:
                # 256px は PNG 圧縮フレーム
                self.assertTrue(payload.startswith(b"\x89PNG\r\n\x1a\n"))
                pw, ph = struct.unpack(">II", payload[16:24])
                self.assertEqual((pw, ph), (256, 256))
                # 8bit RGBA（カラータイプ 6）
                self.assertEqual(payload[24:26], b"\x08\x06")
            else:
                # 小さいサイズは DIB（BMP）フレーム。biHeight は AND マスク分を含め 2 倍
                header_size, bw, bh = struct.unpack("<Iii", payload[:12])
                self.assertEqual(header_size, 40)
                self.assertEqual((bw, abs(bh)), (w, h * 2))

    def test_png_is_256_rgba(self):
        path = os.path.join(REPO_DIR, "assets", "app_icon.png")
        self.assertTrue(os.path.isfile(path), "assets/app_icon.png がありません")
        with open(path, "rb") as f:
            data = f.read(33)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        w, h, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
        self.assertEqual((w, h), (256, 256))
        self.assertEqual((bit_depth, color_type), (8, 6))  # 8bit RGBA


class ResolveIconPathTest(unittest.TestCase):
    """resolve_app_icon_path の探索順"""

    def setUp(self):
        self.player = _import_player()
        if self.player is None:
            self.skipTest("nico_player を読み込めない環境")
        self.tmp = tempfile.mkdtemp(prefix="nico_icon_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _touch(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"x")
        return os.path.realpath(path)

    def _resolve_frozen(self, exe_dir, meipass):
        patches = [
            mock.patch.object(self.player.sys, "frozen", True, create=True),
            mock.patch.object(self.player.sys, "_MEIPASS", meipass, create=True),
            mock.patch.object(self.player.sys, "executable",
                              os.path.join(exe_dir, "nico_player.exe")),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        found = self.player.resolve_app_icon_path()
        return os.path.realpath(found) if found else None

    def test_source_run_finds_repo_asset(self):
        if getattr(sys, "frozen", False):
            self.skipTest("frozen 環境ではソース実行の確認はしない")
        expected = os.path.realpath(
            os.path.join(REPO_DIR, "assets", "app_icon.ico"))
        self.assertEqual(os.path.realpath(self.player.resolve_app_icon_path()),
                         expected)

    def test_frozen_prefers_meipass(self):
        exe_dir = os.path.join(self.tmp, "dist", "nico_player")
        meipass = os.path.join(exe_dir, "_internal")
        a = self._touch("dist", "nico_player", "_internal", "assets", "app_icon.ico")
        b = self._touch("dist", "nico_player", "assets", "app_icon.ico")
        self.assertEqual(self._resolve_frozen(exe_dir, meipass), a)
        self.assertNotEqual(a, b)

    def test_frozen_falls_back_to_next_to_exe(self):
        exe_dir = os.path.join(self.tmp, "dist", "nico_player")
        # _MEIPASS 側には .ico が無い（別の空フォルダ）
        meipass = os.path.join(self.tmp, "empty_meipass")
        os.makedirs(meipass, exist_ok=True)
        b = self._touch("dist", "nico_player", "assets", "app_icon.ico")
        self.assertEqual(self._resolve_frozen(exe_dir, meipass), b)

    def test_frozen_falls_back_to_internal(self):
        exe_dir = os.path.join(self.tmp, "dist", "nico_player")
        meipass = os.path.join(self.tmp, "empty_meipass")
        os.makedirs(meipass, exist_ok=True)
        c = self._touch("dist", "nico_player", "_internal", "assets", "app_icon.ico")
        self.assertEqual(self._resolve_frozen(exe_dir, meipass), c)

    def test_frozen_returns_none_when_missing(self):
        exe_dir = os.path.join(self.tmp, "dist", "nico_player")
        os.makedirs(exe_dir, exist_ok=True)
        self.assertIsNone(self._resolve_frozen(exe_dir, os.path.join(exe_dir, "_internal")))


class AppUserModelIdTest(unittest.TestCase):
    """Windows のタスクバー用 AppUserModelID 設定"""

    def setUp(self):
        self.player = _import_player()
        if self.player is None:
            self.skipTest("nico_player を読み込めない環境")

    def test_skips_on_other_platforms(self):
        if sys.platform == "win32":
            self.skipTest("Windows 上ではスキップ")
        self.assertFalse(self.player.apply_windows_app_user_model_id())

    def _fake_ctypes(self, calls):
        mod = types.ModuleType("ctypes")

        class _Shell32:
            def SetCurrentProcessExplicitAppUserModelID(self, app_id):
                calls.append(app_id)
                return 0

        mod.windll = types.SimpleNamespace(shell32=_Shell32())
        return mod

    def test_sets_app_id_on_windows(self):
        calls = []
        fake = self._fake_ctypes(calls)
        with mock.patch.object(self.player.sys, "platform", "win32"), \
                mock.patch.dict(sys.modules, {"ctypes": fake}):
            ok = self.player.apply_windows_app_user_model_id()
        self.assertTrue(ok)
        self.assertEqual(calls, [self.player.APP_USER_MODEL_ID])
        self.assertEqual(self.player.APP_USER_MODEL_ID, "sepiosnatto.nico_player")

    def test_exception_is_swallowed(self):
        broken = types.ModuleType("ctypes")
        broken.windll = types.SimpleNamespace(shell32=None)
        with mock.patch.object(self.player.sys, "platform", "win32"), \
                mock.patch.dict(sys.modules, {"ctypes": broken}):
            self.assertFalse(self.player.apply_windows_app_user_model_id())


class ApplyAppIconTest(unittest.TestCase):
    """QApplication へのアイコン設定と __main__ の配線"""

    def setUp(self):
        self.player = _import_player()
        if self.player is None:
            self.skipTest("nico_player を読み込めない環境")

    def test_sets_window_icon_on_qt_app(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        self.assertTrue(self.player.apply_app_icon(app))
        self.assertFalse(app.windowIcon().isNull())

    def test_no_icon_path_is_safe(self):
        class _App:
            def setWindowIcon(self, icon):
                raise AssertionError("呼ばれないはず")

        with mock.patch.object(self.player, "resolve_app_icon_path", return_value=None):
            self.assertFalse(self.player.apply_app_icon(_App()))
        self.assertFalse(self.player.apply_app_icon(None))

    def test_main_wires_model_id_before_app_and_icon_after(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        main_src = src[src.index('if __name__ == "__main__":'):]
        i_model = main_src.index("apply_windows_app_user_model_id()")
        i_app = main_src.index("app = QApplication(sys.argv)")
        i_icon = main_src.index("apply_app_icon(app)")
        self.assertLess(i_model, i_app)
        self.assertLess(i_app, i_icon)


if __name__ == "__main__":
    unittest.main()
