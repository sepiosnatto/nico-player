"""ウィンドウタイトル・動画左上タイトルオーバーレイ・コメントタブ上部タイトルのテスト

実行:
    LD_LIBRARY_PATH=/workspace/tmp-libs/root/usr/lib/x86_64-linux-gnu \
    QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -t .

mpv は起動しない。タイトル決めの関数と、オフスクリーンの Qt ウィジェット、
ソースの配線（呼び出しがあること）で確かめる。
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _import_player():
    """mpv / yt_dlp が入っていない環境でも nico_player を読めるようにする

    （他のテストと同じく、実物が無ければ差し替えのモジュールを使う）
    """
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


class WindowTitleTest(unittest.TestCase):
    """タイトルバーの文言（合体＝簡易ニコ動 / 分離＝左右パネル）"""

    def test_title_constants(self):
        from nico_panel import (APP_TITLE, APP_TITLE_LEFT, APP_TITLE_RIGHT,
                                window_title_for)
        self.assertEqual(APP_TITLE, "簡易ニコ動")
        self.assertEqual(APP_TITLE_LEFT, "簡易ニコ動左パネル")
        self.assertEqual(APP_TITLE_RIGHT, "簡易ニコ動右パネル")
        # 合体時はアプリ名、分離時は左（動画側）パネル
        self.assertEqual(window_title_for(False), "簡易ニコ動")
        self.assertEqual(window_title_for(True), "簡易ニコ動左パネル")

    def test_apply_window_title(self):
        player = _import_player()
        if player is None:
            self.skipTest("nico_player を読み込めない環境")
        apply_window_title = player.apply_window_title

        class _Win:
            def __init__(self):
                self.title = ""

            def setWindowTitle(self, t):
                self.title = t

        w = _Win()
        apply_window_title(w, False)
        self.assertEqual(w.title, "簡易ニコ動")
        apply_window_title(w, True)
        self.assertEqual(w.title, "簡易ニコ動左パネル")

    def test_video_title_is_not_put_in_titlebar(self):
        src = _src("nico_player.py")
        # 動画名をタイトルバーに入れる古い書き方が残っていない
        self.assertNotIn(" - ニコ動プレイヤー", src)
        self.assertNotIn("ニコ動 ASS弾幕プレイヤー（統合版）", src)
        self.assertIn("self.setWindowTitle(APP_TITLE)", src)

    def test_playback_title_keeps_panel_name(self):
        """再生開始・動画切替でもタイトルバーはパネル名のまま"""
        player = _import_player()
        if player is None:
            self.skipTest("nico_player を読み込めない環境")
        cls = player.NicoPlayerWindow

        class _Panel:
            def __init__(self):
                self.is_detached = False

        class _Win:
            def __init__(self):
                self.panel = _Panel()
                self._overlay_title = ""
                self.title = ""

            def setWindowTitle(self, t):
                self.title = t

        w = _Win()
        # メソッドだけ借りて、窓は作らない（mpv を起動しないため）
        for name in ("_set_playback_title", "_apply_window_title"):
            setattr(w, name, types.MethodType(getattr(cls, name), w))

        w._set_playback_title("動画のタイトル")
        self.assertEqual(w._overlay_title, "動画のタイトル")
        self.assertEqual(w.title, "簡易ニコ動")

        # 分離中に動画が切り替わっても、左パネルのまま
        w.panel.is_detached = True
        w._set_playback_title("別の動画")
        self.assertEqual(w.title, "簡易ニコ動左パネル")

    def test_detach_and_dock_switch_title(self):
        src = _src("nico_player.py")
        start = src.index("def set_panel_detached")
        block = src[start:src.index("def _on_magnet_toggled", start)]
        # 分離・合体のどちらの経路でもタイトルを付け直す
        self.assertIn("self._apply_window_title()", block)
        self.assertIn("self.detached_win.setWindowTitle(APP_TITLE_RIGHT)", block)


class DetachedWindowTitleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.app = _qt_app()
        except Exception as e:  # Qt の共有ライブラリが無い環境
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def test_detached_panel_window_title(self):
        from nico_panel import DetachedPanelWindow, APP_TITLE_RIGHT

        win = DetachedPanelWindow()
        self.addCleanup(win.deleteLater)
        self.assertEqual(win.windowTitle(), APP_TITLE_RIGHT)


class CommentTabTitleTest(unittest.TestCase):
    """右パネルの 💬 コメントタブ上部に再生中の動画タイトルを出す"""

    @classmethod
    def setUpClass(cls):
        try:
            cls.app = _qt_app()
        except Exception as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def make_panel(self):
        from nico_panel import SidePanelWidget

        panel = SidePanelWidget()
        self.addCleanup(panel.deleteLater)
        return panel

    def test_hidden_before_playback(self):
        panel = self.make_panel()
        self.assertTrue(panel.now_playing_lbl.isHidden())
        self.assertEqual(panel.now_playing_title, "")

    def test_video_detail_sets_title(self):
        panel = self.make_panel()
        panel.set_video_detail({
            "title": "【テスト】動画タイトル",
            "registeredAt": "2026-12-01 12:00",
            "viewCount": 1234,
            "commentCount": 56,
            "mylistCount": 7,
            "owner": {"id": "1", "name": "投稿者"},
            "description": "",
            "tags": [],
            "series": None,
        })
        self.assertEqual(panel.now_playing_title, "【テスト】動画タイトル")
        self.assertFalse(panel.now_playing_lbl.isHidden())
        self.assertEqual(panel.now_playing_lbl.toolTip(), "【テスト】動画タイトル")
        self.assertIn("【テスト】動画タイトル", panel.now_playing_lbl.text())

    def test_long_title_is_elided_one_line(self):
        panel = self.make_panel()
        panel.resize(320, 600)
        long_title = "とても長い動画タイトルです。" * 20
        panel.set_now_playing_title(long_title)
        panel._elide_now_playing_title()
        text = panel.now_playing_lbl.text()
        self.assertTrue(text.endswith("…"))
        self.assertLess(len(text), len(long_title))
        # 省略しても全文はツールチップで読める
        self.assertEqual(panel.now_playing_lbl.toolTip(), long_title)

    def test_empty_title_hides_row(self):
        panel = self.make_panel()
        panel.set_now_playing_title("なにか")
        panel.set_now_playing_title("")
        self.assertTrue(panel.now_playing_lbl.isHidden())
        self.assertEqual(panel.now_playing_lbl.text(), "")


class VideoTitleOverlayTest(unittest.TestCase):
    """動画エリア左上のマウスオーバー時タイトル（黒半透明・白文字・省略）"""

    @classmethod
    def setUpClass(cls):
        try:
            cls.app = _qt_app()
        except Exception as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def make_overlay(self):
        player = _import_player()
        if player is None:
            self.skipTest("nico_player を読み込めない環境")
        ov = player.VideoTitleOverlay()
        self.addCleanup(ov.deleteLater)
        return ov

    def test_should_show_logic(self):
        from PySide6.QtCore import QPoint, QRect
        player = _import_player()
        if player is None:
            self.skipTest("nico_player を読み込めない環境")
        title_overlay_should_show = player.title_overlay_should_show

        rect = QRect(100, 100, 800, 600)
        # 動画エリア内にカーソルがあり、窓が見えていて操作中で、タイトルがある
        self.assertTrue(title_overlay_should_show(
            rect, QPoint(200, 200), True, True, True))
        # カーソルが動画エリアの外
        self.assertFalse(title_overlay_should_show(
            rect, QPoint(50, 200), True, True, True))
        self.assertFalse(title_overlay_should_show(
            rect, QPoint(200, 800), True, True, True))
        # 窓が隠れている / 別アプリが前面 / タイトルが無い
        self.assertFalse(title_overlay_should_show(
            rect, QPoint(200, 200), False, True, True))
        self.assertFalse(title_overlay_should_show(
            rect, QPoint(200, 200), True, False, True))
        self.assertFalse(title_overlay_should_show(
            rect, QPoint(200, 200), True, True, False))

    def test_overlay_is_click_through(self):
        from PySide6.QtCore import Qt

        ov = self.make_overlay()
        flags = ov.windowFlags()
        self.assertTrue(flags & Qt.WindowTransparentForInput)
        self.assertTrue(flags & Qt.Tool)
        self.assertTrue(ov.testAttribute(Qt.WA_TransparentForMouseEvents))

    def test_long_title_is_elided_with_full_tooltip(self):
        from PySide6.QtCore import QRect

        ov = self.make_overlay()
        long_title = "ものすごく長い動画タイトル" * 20
        ov.show_title(long_title, QRect(0, 0, 800, 600))
        self.addCleanup(ov.hide)
        self.assertEqual(ov.full_title, long_title)
        self.assertEqual(ov.label.toolTip(), long_title)
        self.assertTrue(ov.label.text().endswith("…"))
        self.assertLess(len(ov.label.text()), len(long_title))

    def test_short_title_is_shown_as_is(self):
        ov = self.make_overlay()
        ov.set_title("短いタイトル", 700)
        self.assertEqual(ov.label.text(), "短いタイトル")

    def test_overlay_follows_video_area_top_left(self):
        from PySide6.QtCore import QRect

        ov = self.make_overlay()
        ov.show_title("タイトル", QRect(300, 150, 900, 500))
        self.addCleanup(ov.hide)
        self.assertEqual(ov.x(), 300 + ov.MARGIN)
        self.assertEqual(ov.y(), 150 + ov.MARGIN)

    def test_player_updates_overlay_every_tick(self):
        src = _src("nico_player.py")
        tick = src[src.index("def sync_tick"):src.index("def _update_title_overlay")]
        self.assertIn("self._update_title_overlay()", tick)
        update = src[src.index("def _update_title_overlay"):
                     src.index("def _toggle_pause_debounced")]
        self.assertIn("QCursor.pos()", update)
        self.assertIn("title_overlay_should_show", update)


if __name__ == "__main__":
    unittest.main()
