"""再生速度コンボとキーボードショートカットの判定テスト

- ← / → で 10 秒戻し・送り、↑ / ↓ で音量 ±5、F で全画面
- 文字入力中・ダイアログ表示中・スライダーにフォーカスがあるときは奪わない
- Ctrl / Shift / Alt が付いたキーは横取りしない
- 再生速度の値はコンボにある 0.5x〜2.0x に寄せる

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

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication, QComboBox, QLineEdit, QMainWindow, QPushButton, QSlider,
    QWidget,
)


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


class PlaybackKeyDecisionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        cls.module = _import_module()
        if cls.module is None:
            raise unittest.SkipTest("nico_player を読み込めない環境")
        cls.window = QMainWindow()
        cls.addClassCleanup(cls.window.deleteLater)

    def decide(self, key, **kwargs):
        kwargs.setdefault("allowed_windows", (self.window,))
        kwargs.setdefault("focus_widget", self.window)
        return self.module.playback_key_action(key=key, **kwargs)

    def test_arrow_keys_seek(self):
        self.assertEqual(self.decide(Qt.Key_Left), "seek_back")
        self.assertEqual(self.decide(Qt.Key_Right), "seek_forward")

    def test_volume_keys(self):
        self.assertEqual(self.decide(Qt.Key_Up), "volume_up")
        self.assertEqual(self.decide(Qt.Key_Down), "volume_down")

    def test_f_is_fullscreen(self):
        self.assertEqual(self.decide(Qt.Key_F), "fullscreen")

    def test_other_keys_are_not_touched(self):
        for key in (Qt.Key_A, Qt.Key_Space, Qt.Key_Escape, Qt.Key_F11,
                    Qt.Key_PageDown):
            self.assertIsNone(self.decide(key), key)

    def test_text_inputs_are_not_hijacked(self):
        for widget in (QLineEdit(), QComboBox()):
            widget.setParent(self.window)
            self.assertIsNone(
                self.decide(Qt.Key_Left, focus_widget=widget), type(widget).__name__)
            self.assertIsNone(
                self.decide(Qt.Key_F, focus_widget=widget), type(widget).__name__)
            widget.setParent(None)

    def test_slider_keeps_arrow_keys(self):
        slider = QSlider(Qt.Horizontal)
        slider.setParent(self.window)
        self.assertIsNone(self.decide(Qt.Key_Left, focus_widget=slider))
        self.assertIsNone(self.decide(Qt.Key_Up, focus_widget=slider))
        # F はスライダーにフォーカスがあっても全画面にしてよい
        self.assertEqual(self.decide(Qt.Key_F, focus_widget=slider), "fullscreen")
        slider.setParent(None)

    def test_list_keeps_arrow_keys(self):
        """コメント・動画の一覧では矢印キーの行移動を残す"""
        from PySide6.QtWidgets import QListWidget
        lst = QListWidget()
        lst.setParent(self.window)
        self.assertIsNone(self.decide(Qt.Key_Down, focus_widget=lst))
        self.assertIsNone(self.decide(Qt.Key_Left, focus_widget=lst))
        self.assertEqual(self.decide(Qt.Key_F, focus_widget=lst), "fullscreen")
        lst.setParent(None)

    def test_buttons_do_not_block(self):
        btn = QPushButton("x")
        btn.setParent(self.window)
        self.assertEqual(self.decide(Qt.Key_Right, focus_widget=btn), "seek_forward")
        btn.setParent(None)

    def test_modal_blocks(self):
        modal = QWidget()
        self.assertIsNone(self.decide(Qt.Key_Left, active_modal=modal))
        self.assertIsNone(self.decide(Qt.Key_F, active_modal=modal))

    def test_popup_blocks(self):
        popup = QWidget()
        self.assertIsNone(self.decide(Qt.Key_Left, active_popup=popup))

    def test_modifiers_are_left_alone(self):
        self.assertIsNone(self.decide(Qt.Key_Left, modifiers=Qt.ControlModifier))
        self.assertIsNone(self.decide(Qt.Key_Right, modifiers=Qt.ShiftModifier))
        self.assertIsNone(self.decide(Qt.Key_F, modifiers=Qt.AltModifier))

    def test_other_window_is_ignored(self):
        other = QWidget()
        self.assertIsNone(self.decide(Qt.Key_Left, focus_widget=other))


class SpeedValueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        cls.module = _import_module()
        if cls.module is None:
            raise unittest.SkipTest("nico_player を読み込めない環境")

    def test_choices_are_the_documented_ones(self):
        values = [v for v, _label in self.module.PLAYBACK_SPEEDS]
        self.assertEqual(values, [0.5, 0.75, 1.0, 1.25, 1.5, 2.0])
        labels = [label for _v, label in self.module.PLAYBACK_SPEEDS]
        self.assertEqual(labels, ["0.5x", "0.75x", "1.0x", "1.25x", "1.5x", "2.0x"])

    def test_normalize_keeps_known_values(self):
        for value in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            self.assertEqual(self.module.normalize_playback_speed(value), value)
            self.assertEqual(self.module.normalize_playback_speed(str(value)), value)

    def test_normalize_falls_back_to_1x(self):
        for value in (None, "", "はやい", 0, 3.0, -1, 0.9):
            self.assertEqual(self.module.normalize_playback_speed(value), 1.0)

    def test_steps(self):
        self.assertEqual(self.module.PLAYBACK_SEEK_STEP, 10.0)
        self.assertEqual(self.module.PLAYBACK_VOLUME_STEP, 5)


class NudgeVolumeTest(unittest.TestCase):
    """↑ / ↓ の音量変更がスライダー（＝表示）と同期するか"""

    @classmethod
    def setUpClass(cls):
        cls.app = _app()
        cls.module = _import_module()
        if cls.module is None:
            raise unittest.SkipTest("nico_player を読み込めない環境")

    def make_host(self, value):
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, 100)
        slider.setValue(value)
        self.addCleanup(slider.deleteLater)

        host = mock.Mock()
        host.panel = mock.Mock()
        host.panel.vol_slider = slider
        host.change_volume = mock.Mock()
        slider.valueChanged.connect(host.change_volume)
        return host, slider

    def nudge(self, host, delta):
        return self.module.NicoPlayerWindow.nudge_volume(host, delta)

    def test_up_adds_5(self):
        host, slider = self.make_host(50)
        self.nudge(host, 5)
        self.assertEqual(slider.value(), 55)
        host.change_volume.assert_called_with(55)

    def test_down_subtracts_5(self):
        host, slider = self.make_host(50)
        self.nudge(host, -5)
        self.assertEqual(slider.value(), 45)

    def test_clamped_at_limits(self):
        host, slider = self.make_host(98)
        self.nudge(host, 5)
        self.assertEqual(slider.value(), 100)
        host, slider = self.make_host(2)
        self.nudge(host, -5)
        self.assertEqual(slider.value(), 0)

    def test_limit_still_syncs_player(self):
        host, slider = self.make_host(100)
        self.nudge(host, 5)
        self.assertEqual(slider.value(), 100)
        host.change_volume.assert_called_with(100)


if __name__ == "__main__":
    unittest.main()
