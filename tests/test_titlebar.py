"""Windows のタイトルバーをテーマに合わせる処理のテスト

Windows 以外では何もしないこと、Windows では DWMWA 20 → 19 の順に
試してダーク / ライトを切り替えることを、偽の ctypes で確かめる。
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_titlebar  # noqa: E402


class _FakeCInt:
    def __init__(self, value):
        self.value = value


class _FakeCTypes(types.ModuleType):
    """ctypes.windll.dwmapi.DwmSetWindowAttribute だけを持つ偽モジュール"""

    def __init__(self, results):
        super().__init__("ctypes")
        self.results = list(results)
        self.calls = []
        outer = self

        class _DwmApi:
            def DwmSetWindowAttribute(self, hwnd, attr, value, size):
                outer.calls.append((hwnd, attr, value, size))
                if not outer.results:
                    return -1
                return outer.results.pop(0)

        self.windll = types.SimpleNamespace(dwmapi=_DwmApi())

    def c_int(self, value):
        return _FakeCInt(value)

    def c_uint(self, value):
        return value

    def c_void_p(self, value):
        return value

    def byref(self, value):
        return value

    def sizeof(self, value):
        return 4


class _Window:
    def __init__(self, hwnd=1234):
        self._hwnd = hwnd

    def winId(self):
        return self._hwnd


class NonWindowsTest(unittest.TestCase):
    def test_skips_on_other_platforms(self):
        window = _Window()
        if sys.platform == "win32":
            self.skipTest("Windows 上ではスキップ")
        self.assertFalse(nico_titlebar.apply_dark_title_bar(window, True))
        self.assertEqual(
            nico_titlebar.apply_to_windows([window, None, _Window()], True), 0)


class WindowsTest(unittest.TestCase):
    def setUp(self):
        self.platform_patch = mock.patch.object(nico_titlebar.sys, "platform", "win32")
        self.platform_patch.start()
        self.addCleanup(self.platform_patch.stop)

    def _run(self, results, dark=True, hwnd=1234):
        fake = _FakeCTypes(results)
        with mock.patch.dict(sys.modules, {"ctypes": fake}):
            ok = nico_titlebar.apply_dark_title_bar(_Window(hwnd), dark)
        return ok, fake

    def test_dark_uses_attribute_20(self):
        ok, fake = self._run([0], dark=True)
        self.assertTrue(ok)
        self.assertEqual(len(fake.calls), 1)
        _, attr, value, size = fake.calls[0]
        self.assertEqual(attr, nico_titlebar.DWMWA_USE_IMMERSIVE_DARK_MODE)
        self.assertEqual(value.value, 1)

    def test_light_sets_zero(self):
        ok, fake = self._run([0], dark=False)
        self.assertTrue(ok)
        self.assertEqual(fake.calls[0][2].value, 0)

    def test_falls_back_to_attribute_19(self):
        ok, fake = self._run([-1, 0], dark=True)
        self.assertTrue(ok)
        self.assertEqual([c[1] for c in fake.calls],
                         [nico_titlebar.DWMWA_USE_IMMERSIVE_DARK_MODE,
                          nico_titlebar.DWMWA_USE_IMMERSIVE_DARK_MODE_OLD])

    def test_both_fail_returns_false(self):
        ok, fake = self._run([-1, -1])
        self.assertFalse(ok)
        self.assertEqual(len(fake.calls), 2)

    def test_no_hwnd_is_safe(self):
        ok, fake = self._run([0], hwnd=0)
        self.assertFalse(ok)
        self.assertEqual(fake.calls, [])

    def test_exception_is_swallowed(self):
        broken = types.ModuleType("ctypes")

        class _Boom:
            def __getattr__(self, name):
                raise RuntimeError("no dwmapi")

        broken.windll = _Boom()
        broken.c_int = lambda v: _FakeCInt(v)
        broken.c_uint = lambda v: v
        broken.c_void_p = lambda v: v
        broken.byref = lambda v: v
        broken.sizeof = lambda v: 4
        with mock.patch.dict(sys.modules, {"ctypes": broken}):
            self.assertFalse(nico_titlebar.apply_dark_title_bar(_Window(), True))

    def test_apply_to_windows_counts_successes(self):
        fake = _FakeCTypes([0, -1, -1])
        with mock.patch.dict(sys.modules, {"ctypes": fake}):
            applied = nico_titlebar.apply_to_windows(
                [_Window(1), _Window(2), None], True)
        self.assertEqual(applied, 1)


class TitleBarWiringTest(unittest.TestCase):
    """テーマ切替・分離・設定・ログインの各タイミングで適用していること"""

    def setUp(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            self.src = f.read()

    def test_imported_and_helper_applied_in_theme(self):
        self.assertIn("import nico_titlebar", self.src)
        block = self.src[self.src.index("def apply_theme"):]
        self.assertIn("self._apply_title_bar_theme()", block)

    def test_all_top_level_windows_included(self):
        helper = self.src[self.src.index("def _apply_title_bar_theme"):
                          self.src.index("def _set_play_button_state")]
        for name in ("self", "self.detached_win", "self.settings_dlg", "self._login_dlg"):
            self.assertIn(name, helper)

    def test_applied_when_windows_are_shown(self):
        # 分離・設定・ログインの表示直後にも適用する
        self.assertIn("self.detached_win.show()\n            # 分離直後のタイトルバー", self.src)
        self.assertIn("apply_dark_title_bar(\n            self.settings_dlg", self.src)
        self.assertIn("apply_dark_title_bar(\n            self._login_dlg", self.src)


if __name__ == "__main__":
    unittest.main()
