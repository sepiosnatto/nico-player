"""アップデート確認の状態遷移・設定画面・メイン画面の通知・ボタン表記のテスト

実行:
    python -m unittest discover -s tests -t . -v

mpv / WebEngine は使わない（Qt はオフスクリーン）。「確認中…」のまま
終わらない不具合の再発防止のため、404・通信エラー・正常応答・タイムアウトの
どれでも確認中が解除され、結果が画面に届くことを確かめる。
"""

import os
import re
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nico_api  # noqa: E402

# Qt（libxkbcommon 等）が使えない環境でも、ボタン表記・シグナル接続の
# 静的な検査は実行できるようにしておく。
try:
    from PySide6.QtWidgets import QWidget as FakeHostBase  # noqa: E402
    HAVE_QT = True
except Exception as _qt_error:  # pragma: no cover - 環境依存
    FakeHostBase = object
    HAVE_QT = False
    QT_IMPORT_ERROR = _qt_error

try:
    import nico_update_check  # noqa: E402
    from nico_update_check import UpdateChecker, UpdateNotice  # noqa: E402
    HAVE_QT = HAVE_QT and True
except Exception as _update_error:  # pragma: no cover - 環境依存
    nico_update_check = None
    UpdateChecker = UpdateNotice = None
    HAVE_QT = False
    QT_IMPORT_ERROR = _update_error

needs_qt = unittest.skipUnless(HAVE_QT, "Qt (PySide6) が使えない環境のためスキップ")

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

NEWER_RELEASE = {
    "tag_name": "v99.0.0",
    "version": "99.0.0",
    "body": "テスト用",
    "html_url": "https://example.com",
    "zip_url": "",
    "zip_name": "",
}


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@needs_qt
class QtTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()

    def wait_until(self, condition, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(condition())

    def drain(self, seconds=0.15):
        """配送待ちのシグナルを消化する"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.005)


class UpdateCheckerTest(QtTestCase):
    def make_checker(self, fetch):
        return UpdateChecker(fetch=fetch)

    def run_check(self, checker, manual=True, timeout=5.0):
        events = {"failed": [], "new": [], "up_to_date": [], "checking": []}
        checker.failed.connect(lambda msg, m: events["failed"].append((msg, m)))
        checker.new_version_available.connect(lambda r, m: events["new"].append((r, m)))
        checker.up_to_date.connect(lambda m: events["up_to_date"].append(m))
        checker.checking_changed.connect(lambda c: events["checking"].append(c))
        self.assertTrue(checker.check(manual=manual))
        self.wait_until(
            lambda: (events["failed"] or events["new"] or events["up_to_date"])
            and not checker.checking,
            timeout,
        )
        self.drain()
        return events

    def test_404_clears_checking_and_reports(self):
        def fetch():
            raise nico_api.UpdateCheckError("まだ公開中のリリースがありません（準備中または非公開）。", 404)

        checker = self.make_checker(fetch)
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["checking"], [True, False])
        self.assertEqual(len(events["failed"]), 1)
        self.assertIn("リリースがありません", events["failed"][0][0])
        self.assertTrue(events["failed"][0][1])
        self.assertIn("リリースがありません", checker.status_text)
        self.assertIsNone(checker.latest_release)

    def test_network_error_clears_checking(self):
        def fetch():
            raise nico_api.UpdateCheckError("GitHub に接続できませんでした。")

        checker = self.make_checker(fetch)
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["checking"], [True, False])
        self.assertIn("接続できませんでした", events["failed"][0][0])

    def test_unexpected_exception_clears_checking(self):
        def fetch():
            raise RuntimeError("boom")

        checker = self.make_checker(fetch)
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["checking"], [True, False])
        self.assertIn("boom", events["failed"][0][0])

    def test_newer_release_is_reported(self):
        checker = self.make_checker(lambda: dict(NEWER_RELEASE))
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["checking"], [True, False])
        self.assertEqual(len(events["new"]), 1)
        self.assertEqual(events["new"][0][0]["version"], "99.0.0")
        self.assertEqual(checker.latest_release["version"], "99.0.0")
        self.assertIn("v99.0.0", checker.status_text)
        self.assertNotIn("確認中", checker.status_text)

    def test_up_to_date(self):
        checker = self.make_checker(lambda: {"version": nico_api.CURRENT_VERSION})
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["up_to_date"], [True])
        self.assertIn("最新版です", checker.status_text)
        self.assertIsNone(checker.latest_release)

    def test_second_check_while_running_is_refused(self):
        gate = threading.Event()

        def fetch():
            gate.wait(5)
            return {"version": nico_api.CURRENT_VERSION}
        checker = self.make_checker(fetch)
        self.assertTrue(checker.check(manual=True))
        self.assertTrue(checker.checking)
        self.assertFalse(checker.check(manual=True))
        gate.set()
        self.wait_until(lambda: not checker.checking)
        self.assertFalse(checker.checking)

    def test_timeout_clears_checking(self):
        gate = threading.Event()
        checker = self.make_checker(lambda: gate.wait(10))

        cell = []
        checker.failed.connect(lambda msg, m: cell.append(msg))
        with mock.patch.object(nico_update_check, "CHECK_TIMEOUT_MS", 80):
            self.assertTrue(checker.check(manual=True))
            self.wait_until(lambda: bool(cell), 5.0)
        self.assertFalse(checker.checking)
        self.assertTrue(cell)
        self.assertIn("時間内に完了しません", cell[0])
        self.assertNotIn("確認中", checker.status_text)
        gate.set()

    def test_status_starts_with_checking(self):
        gate = threading.Event()
        checker = self.make_checker(lambda: gate.wait(5) and {"version": nico_api.CURRENT_VERSION})
        checker.check(manual=True)
        self.assertTrue(checker.checking)
        self.assertEqual(checker.status_text, "確認中です。")
        gate.set()
        self.wait_until(lambda: not checker.checking)

    def test_non_dict_response_does_not_break_checking_state(self):
        """想定外の戻り値でも「確認中」が残らない"""
        checker = self.make_checker(lambda: True)
        events = self.run_check(checker)
        self.assertFalse(checker.checking)
        self.assertEqual(events["checking"], [True, False])
        self.assertEqual(len(events["failed"]), 1)
        self.assertIn("読み取れませんでした", events["failed"][0][0])


class FakeHost(FakeHostBase):
    """SettingsDialog が読む本体側の状態だけを持つ差し替え用ウィジェット"""

    def __init__(self, updater):
        super().__init__()
        self.config = {"theme": "light", "check_updates_on_startup": True}
        self.comment_font_size = 13
        self.danmaku_scale = 1.0
        self._login_status = "normal"
        self._on_top = False
        self.updater = updater

    def open_login_dialog(self):
        pass

    def set_always_on_top(self, *_a):
        pass

    def set_theme(self, theme):
        self.config["theme"] = theme

    def set_comment_font_size(self, *_a):
        pass

    def set_danmaku_scale(self, *_a):
        pass

    def set_check_updates_on_startup(self, enabled):
        self.config["check_updates_on_startup"] = bool(enabled)

    def check_for_updates(self, manual=True):
        self.updater.check(manual=manual)


class SettingsDialogTest(QtTestCase):
    def make_dialog(self, fetch):
        from nico_settings import SettingsDialog
        updater = UpdateChecker(fetch=fetch)
        host = FakeHost(updater)
        dlg = SettingsDialog(host)
        self.addCleanup(self._dispose, dlg, host)
        return updater, dlg

    def _dispose(self, dlg, host):
        dlg.hide()
        dlg.setParent(None)
        host.hide()
        host.setParent(None)
        self.app.processEvents()

    def test_404_releases_checking_state_and_shows_message(self):
        def fetch():
            raise nico_api.UpdateCheckError("まだ公開中のリリースがありません（準備中または非公開）。", 404)

        updater, dlg = self.make_dialog(fetch)
        updater.check(manual=True)
        self.assertFalse(dlg.update_btn.isEnabled())
        self.wait_until(lambda: not updater.checking and dlg.update_btn.isEnabled())
        self.drain()
        self.assertTrue(dlg.update_btn.isEnabled())
        self.assertNotIn("確認中", dlg.update_status_lbl.text())
        self.assertIn("リリースがありません", dlg.update_status_lbl.text())

    def test_new_version_message(self):
        updater, dlg = self.make_dialog(lambda: dict(NEWER_RELEASE))
        updater.check(manual=True)
        self.wait_until(lambda: not updater.checking)
        self.drain()
        self.assertIn("v99.0.0", dlg.update_status_lbl.text())

    def test_dialog_opened_later_shows_current_status(self):
        updater, _dlg = self.make_dialog(lambda: dict(NEWER_RELEASE))
        updater.check(manual=True)
        self.wait_until(lambda: not updater.checking)
        self.drain()
        # 確認が終わってから開いた設定画面でも、状態が引き継がれる
        from nico_settings import SettingsDialog
        host2 = FakeHost(updater)
        dlg2 = SettingsDialog(host2)
        self.addCleanup(self._dispose, dlg2, host2)
        self.assertIn("v99.0.0", dlg2.update_status_lbl.text())
        self.assertTrue(dlg2.update_btn.isEnabled())

    def test_button_texts_have_no_emoji(self):
        "設定画面のボタンも文字だけになっている"
        updater, dlg = self.make_dialog(lambda: dict(NEWER_RELEASE))
        from PySide6.QtWidgets import QPushButton
        for btn in dlg.findChildren(QPushButton):
            self.assertFalse(_has_icon_and_text(btn.text()), btn.text())


# --------------------------------------------------------------- 表記の検査
def _has_icon_and_text(text):
    """「絵文字・記号＋文字」になっているボタン表記かどうか"""
    if not text:
        return False
    icon_chars = set(
        "▶◀⏸⏩⏪⏮⏭⬇⚙↗↙↕↔"
        "📦📺💬🔄🌐✨🔔📹📝☀🌙✅👑🟢🔑📌🧲🏷📅📁👤📚🕒🏠🔍⛶"
    )
    has_icon = any(ch in icon_chars for ch in text)
    has_text = any(ch.isalnum() or "\u3040" <= ch <= "\u9fff" for ch in text)
    return has_icon and has_text


class ButtonLabelTest(unittest.TestCase):
    def _button_texts(self, filename):
        path = os.path.join(REPO_DIR, filename)
        with open(path, encoding="utf-8") as f:
            src = f.read()
        return re.findall(r'QPushButton\(\s*"([^"]*)"', src)

    def test_no_icon_plus_text_buttons(self):
        for filename in ("nico_player.py", "nico_panel.py"):
            for text in self._button_texts(filename):
                if _has_icon_and_text(text):
                    self.fail(f"{filename}: アイコン＋文字のボタンが残っています: {text!r}")

    def test_icon_only_buttons_are_kept(self):
        texts = self._button_texts("nico_player.py") + self._button_texts("nico_panel.py")
        # アイコンだけのボタンは変更しない（消えていないこと）
        for icon in ("⚙", "⬇", "💬", "⏸", "🔄"):
            self.assertIn(icon, texts)


class MainSignalConnectionTest(unittest.TestCase):
    """宣言したシグナルの connect 忘れ（今回の不具合の原因）を防ぐ"""

    def test_every_main_signal_is_connected(self):
        path = os.path.join(REPO_DIR, "nico_player.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        start = src.index("class MainSignals(QObject):")
        end = src.index("class LoginDialog(QDialog):")
        block = src[start:end]
        names = re.findall(r"^\s{4}(\w+) = Signal\(", block, re.M)
        self.assertIn("update_progress", names)
        self.assertIn("update_ready", names)
        self.assertIn("update_failed", names)
        for name in names:
            self.assertIn(
                f"signals.{name}.connect(", src,
                f"MainSignals.{name} が connect されていません",
            )

    def test_window_wires_the_updater(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("self.updater = UpdateChecker(self)", src)
        for signal in ("new_version_available", "up_to_date", "failed"):
            self.assertIn(f"self.updater.{signal}.connect(", src)


class UpdateNoticeTest(QtTestCase):
    def test_hidden_by_default_and_takes_no_space(self):
        from PySide6.QtWidgets import QWidget, QVBoxLayout, QPushButton

        host = QWidget()
        host.resize(600, 120)
        lay = QVBoxLayout(host)
        full_btn = QPushButton("動画全画面")
        lay.addWidget(full_btn)
        row = QWidget()
        from PySide6.QtWidgets import QHBoxLayout
        row_lay = QHBoxLayout(row)
        row_lay.addStretch(1)
        notice = UpdateNotice()
        row_lay.addWidget(notice)
        row.setVisible(False)
        lay.addWidget(row)
        host.show()
        self.app.processEvents()

        self.assertFalse(notice.isVisible())
        hidden_h = host.sizeHint().height()
        self.assertLess(hidden_h, full_btn.sizeHint().height() + 40)

        notice.show_version("99.0.0")
        row.setVisible(True)
        self.app.processEvents()
        self.assertTrue(notice.isVisible())
        self.assertIn("アップデートがあります", notice.text())
        self.assertIn("v99.0.0", notice.text())
        self.assertGreater(host.sizeHint().height(), hidden_h)
        # 通知は「動画全画面」ボタンの下・右端に寄る（座標は親をたどって合わせる）
        notice_top = notice.mapTo(host, notice.rect().topLeft()).y()
        notice_right = notice.mapTo(host, notice.rect().topRight()).x()
        self.assertGreaterEqual(notice_top, full_btn.geometry().bottom())
        self.assertGreater(notice_right, host.width() // 2)

        notice.clear_version()
        row.setVisible(False)
        self.app.processEvents()
        self.assertFalse(notice.isVisible())
        self.assertEqual(notice.text(), "")
        self.addCleanup(host.deleteLater)


if __name__ == "__main__":
    unittest.main()
