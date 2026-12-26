"""設定ウィンドウのタブ分割（基本／コメント／再生・ログ／アプリ情報）。"""

import os
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


class SettingsTabsSourceTest(unittest.TestCase):
    def test_tabs_exist(self):
        src = (ROOT / "nico_settings.py").read_text(encoding="utf-8")
        self.assertIn("QTabWidget", src)
        for title in ("基本", "コメント", "再生・ログ", "アプリ情報"):
            self.assertIn(f'make_tab("{title}")', src)


class SettingsTabsRuntimeTest(unittest.TestCase):
    def test_tab_titles_and_widgets(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication, QWidget

            from nico_settings import SettingsDialog
        except ImportError as e:
            self.skipTest(f"PySide6 unavailable: {e}")
        app = QApplication.instance() or QApplication([])
        host = QWidget()
        host.config = {"theme": "light", "check_updates_on_startup": False}
        host._login_status = "normal"
        host.danmaku_scale = 1.0
        host.comment_font_size = 13
        host._on_top = False
        host.updater = None
        for name in (
            "open_login_dialog", "set_always_on_top", "set_comment_font_size",
            "set_danmaku_scale", "set_theme", "set_check_updates_on_startup",
            "check_for_updates",
        ):
            setattr(host, name, mock.Mock())
        dlg = SettingsDialog(host)
        self.addCleanup(dlg.deleteLater)
        self.addCleanup(host.deleteLater)
        titles = [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())]
        self.assertEqual(titles, ["基本", "コメント", "再生・ログ", "アプリ情報"])
        # 既存の部品はそのまま使える
        self.assertIsNotNone(dlg.ng_word_list)
        self.assertIsNotNone(dlg.hwdec_combo)
        self.assertIsNotNone(dlg.close_btn)


if __name__ == "__main__":
    unittest.main()
