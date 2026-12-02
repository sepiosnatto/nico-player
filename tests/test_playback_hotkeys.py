"""スペースキーで再生 / 一時停止（文字入力中は奪わない）のテスト

- URL 欄・検索欄・コメント入力欄などの文字入力中は、スペースで空白を打てる
  （再生 / 一時停止に奪われない）
- 動画エリアやボタンにフォーカスがあるときは、スペースで再生 / 一時停止が
  切り替わる（ボタンを誤って押さない）
- ダイアログ・メニューが開いている間は切り替えない

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QLineEdit, QMainWindow, QPlainTextEdit,
    QPushButton, QTextEdit, QWidget,
)


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


def _app():
    return QApplication.instance() or QApplication([])


def _import_module():
    """mpv / yt_dlp をダミーに差し替えて nico_player を読み込む（GUI は作らない）"""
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


class _TestKeyEvent(QKeyEvent):
    """押しっぱなし（自動リピート）を再現するための QKeyEvent

    Qt の QKeyEvent には自動リピートを後から設定する口が無いので、
    判定に使う isAutoRepeat だけ差し替える。
    """

    def __init__(self, key=Qt.Key_Space, modifiers=Qt.NoModifier,
                 text=" ", auto_repeat=False,
                 event_type=QEvent.Type.KeyPress):
        super().__init__(event_type, key, modifiers, text)
        self._auto_repeat = auto_repeat
        # こちらで accept() したか（Qt のイベントは既定で accepted なので、
        # isAccepted() だけでは「消費したか」を区別できない）
        self.accept_called = False

    def isAutoRepeat(self):  # noqa: N802 (Qt の名前)
        return self._auto_repeat

    def accept(self):
        self.accept_called = True
        super().accept()


def _space_event(auto_repeat=False, modifiers=Qt.NoModifier):
    return _TestKeyEvent(key=Qt.Key_Space, modifiers=modifiers,
                         auto_repeat=auto_repeat)


class SpaceKeyDecisionTest(unittest.TestCase):
    """どの状況でスペースキーを再生 / 一時停止に使うか"""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        cls.module = _import_module()
        if cls.module is None:
            raise unittest.SkipTest("nico_player を読み込めない環境")

    def decide(self, **kwargs):
        return self.module.space_should_toggle_playback(**kwargs)

    def test_text_inputs_are_not_hijacked(self):
        """文字入力中は空白を打てるよう、再生 / 一時停止に使わない"""
        for widget in (QLineEdit(), QTextEdit(), QPlainTextEdit(), QComboBox()):
            self.assertFalse(self.decide(focus_widget=widget), type(widget).__name__)

    def test_editable_combo_box_is_not_hijacked(self):
        combo = QComboBox()
        combo.setEditable(True)
        self.assertFalse(self.decide(focus_widget=combo))

    def test_combo_box_inner_line_edit_is_not_hijacked(self):
        combo = QComboBox()
        combo.setEditable(True)
        self.assertFalse(self.decide(focus_widget=combo.lineEdit()))

    def test_video_area_and_buttons_allow_toggle(self):
        """動画エリア（通常フォーカス）やボタンなら切り替える

        ボタンはスペースで押されてしまうため、こちらで受け止めて
        再生 / 一時停止に割り当てる（誤操作防止）。
        """
        self.assertTrue(self.decide(focus_widget=QWidget()))
        self.assertTrue(self.decide(focus_widget=QPushButton("再生")))
        # 入力欄ではないウィジェットが対象ならフォーカスなしでも切り替える
        self.assertTrue(self.decide(target_widget=QWidget()))

    def test_dialog_and_popup_block(self):
        self.assertFalse(self.decide(focus_widget=QWidget(), active_modal=QWidget()))
        self.assertFalse(self.decide(focus_widget=QWidget(), active_popup=QWidget()))

    def test_other_window_is_ignored(self):
        """設定ウィンドウなど、メイン・分離パネル以外では切り替えない"""
        main = QMainWindow()
        other = QWidget()
        self.assertFalse(self.decide(focus_widget=other, allowed_windows=[main]))
        inside_main = QWidget(main)
        self.assertTrue(self.decide(focus_widget=inside_main, allowed_windows=[main]))


class SpaceKeyHandlerTest(unittest.TestCase):
    """eventFilter から呼ばれる処理（実際にトグルするか）"""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        cls.module = _import_module()
        if cls.module is None:
            raise unittest.SkipTest("nico_player を読み込めない環境")
        cls.Window = cls.module.NicoPlayerWindow

    def _host(self):
        calls = []
        host = types.SimpleNamespace(
            detached_win=None, fs_overlay=None, title_overlay=None,
            _toggle_pause_debounced=lambda: calls.append("toggle"),
        )
        host._space_should_toggle = (
            lambda obj=None: self.Window._space_should_toggle(host, obj))
        return host, calls

    def handle(self, widget, event):
        host, calls = self._host()
        consumed = self.Window._handle_space_key(host, event, widget)
        return consumed, calls, event

    def test_space_on_video_area_toggles(self):
        consumed, calls, event = self.handle(QWidget(), _space_event())
        self.assertTrue(consumed)
        self.assertEqual(calls, ["toggle"])
        self.assertTrue(event.accept_called)

    def test_space_on_button_toggles_instead_of_pressing_it(self):
        btn = QPushButton("設定")
        pressed = []
        btn.clicked.connect(lambda: pressed.append(1))
        consumed, calls, _event = self.handle(btn, _space_event())
        self.assertTrue(consumed)
        self.assertEqual(calls, ["toggle"])
        # ボタン自身のクリックは起きない（イベントはここで消費する）
        self.assertEqual(pressed, [])

    def test_space_in_text_field_is_left_alone(self):
        for widget in (QLineEdit(), QTextEdit(), QPlainTextEdit()):
            consumed, calls, event = self.handle(widget, _space_event())
            self.assertFalse(consumed, type(widget).__name__)
            self.assertEqual(calls, [], type(widget).__name__)
            self.assertFalse(event.accept_called, type(widget).__name__)

    def test_space_in_editable_combo_box_is_left_alone(self):
        combo = QComboBox()
        combo.setEditable(True)
        consumed, calls, _ = self.handle(combo, _space_event())
        self.assertFalse(consumed)
        self.assertEqual(calls, [])

    def test_held_space_toggles_only_once(self):
        consumed, calls, _ = self.handle(QWidget(), _space_event(auto_repeat=True))
        self.assertTrue(consumed)
        self.assertEqual(calls, [])

    def test_modified_space_is_left_alone(self):
        for modifiers in (Qt.ShiftModifier, Qt.ControlModifier,
                          Qt.AltModifier, Qt.MetaModifier):
            consumed, calls, _ = self.handle(
                QWidget(), _space_event(modifiers=modifiers))
            self.assertFalse(consumed)
            self.assertEqual(calls, [])

    def test_other_keys_are_left_alone(self):
        host, calls = self._host()
        event = _TestKeyEvent(key=Qt.Key_Return, text="\r")
        self.assertFalse(self.Window._handle_space_key(host, event, QWidget()))
        self.assertEqual(calls, [])


class SpaceKeyWiringTest(unittest.TestCase):
    """アプリ全体のイベントフィルタから呼ばれていること（ソースの確認）"""

    def setUp(self):
        self.src = _src()

    def test_app_level_event_filter_is_installed(self):
        # ウィンドウ内の子ウィジェット（URL 欄・ボタン等）にも効くように
        self.assertIn("installEventFilter(self)", self.src)
        self.assertIn("QApplication.instance()", self.src)

    def test_event_filter_handles_space(self):
        block = _block(self.src, "def eventFilter", "def _handle_space_key")
        self.assertIn("self._handle_space_key(event, obj)", block)

    def test_space_uses_pause_toggle(self):
        block = _block(self.src, "def _handle_space_key", "def _space_should_toggle")
        self.assertIn("Qt.Key_Space", block)
        self.assertIn("self._toggle_pause_debounced()", block)
        self.assertIn("isAutoRepeat", block)

    def test_detached_and_fullscreen_windows_are_allowed(self):
        block = _block(self.src, "def _space_should_toggle", "def toggle_pause")
        self.assertIn("detached_win", block)
        self.assertIn("fs_overlay", block)


if __name__ == "__main__":
    unittest.main()
