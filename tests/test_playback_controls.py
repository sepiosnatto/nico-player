"""下部操作バー（←10s / 10s→ / 🔁）と GPU 再生設定のテスト

実行:
    python -m unittest discover -s tests -t . -v

mpv / GUI を実際に起動しない（Qt が使えない環境でも検査できる）ように、
ソースの静的検査と、偽の player を差し込んだメソッド単体の検査で確かめる。
"""

import os
import re
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start_marker, end_marker):
    start = src.index(start_marker)
    return src[start:src.index(end_marker, start)]


class SeekButtonLabelTest(unittest.TestCase):
    """シークボタンが ←10s / 10s→ の短い表記になっている"""

    def test_short_labels(self):
        src = _src()
        self.assertIn('QPushButton("←10s")', src)
        self.assertIn('QPushButton("10s→")', src)
        self.assertNotIn('QPushButton("10秒戻る")', src)
        self.assertNotIn('QPushButton("10秒進む")', src)

    def test_tooltips_keep_japanese(self):
        src = _src()
        back = _block(src, "self.back10_btn = QPushButton", "self.fwd10_btn")
        fwd = _block(src, "self.fwd10_btn = QPushButton", "self.repeat_btn")
        self.assertIn('setToolTip("10秒戻る")', back)
        self.assertIn('setToolTip("10秒進む")', fwd)

    def test_seek_actions_are_10_seconds(self):
        src = _src()
        self.assertIn("self.back10_btn.clicked.connect(lambda: self.seek_relative(-10))", src)
        self.assertIn("self.fwd10_btn.clicked.connect(lambda: self.seek_relative(10))", src)


class RepeatButtonTest(unittest.TestCase):
    """🔁 リピート再生トグル"""

    def setUp(self):
        self.src = _src()
        self.ctrl = _block(
            self.src,
            "self.pause_btn = QPushButton",
            "# 左ペインを組み立てる",
        )

    def test_button_is_icon_only_and_toggle(self):
        block = _block(self.ctrl, "self.repeat_btn = QPushButton", "self.seek_slider = QSlider")
        self.assertIn('QPushButton("🔁")', block)
        self.assertIn("setCheckable(True)", block)
        self.assertIn("setChecked(False)", block)
        self.assertIn('setToolTip("リピート再生（オン / オフ）")', block)
        self.assertIn("self.repeat_btn.toggled.connect(self.toggle_repeat)", block)
        # 固定幅 34〜36px（アイコンだけなので幅を取らない）
        width = re.search(r"self\.repeat_btn\.setFixedWidth\((\d+)\)", block)
        self.assertIsNotNone(width)
        self.assertIn(int(width.group(1)), (34, 35, 36))

    def test_height_is_28(self):
        # 他の下部バーのボタンと同じ 28px に揃えている
        loop = _block(self.ctrl, "for b in (self.pause_btn", "):")
        self.assertIn("self.repeat_btn", loop)
        self.assertIn("b.setFixedHeight(28)", self.ctrl)

    def test_placed_next_to_forward_seek(self):
        for line in ("ctrl_bar.addWidget(self.fwd10_btn)",
                     "ctrl_bar.addWidget(self.repeat_btn)",
                     "ctrl_bar.addWidget(self.seek_slider, 1)"):
            self.assertIn(line, self.ctrl)
        # 10s→ の直後、シークバーの直前に入っている
        order = [self.ctrl.index(f"ctrl_bar.addWidget({name}")
                 for name in ("self.pause_btn", "self.back10_btn", "self.fwd10_btn",
                              "self.repeat_btn", "self.seek_slider",
                              "self.time_label", "self.panel_toggle_btn",
                              "self.win_max_btn", "self.full_btn")]
        self.assertEqual(order, sorted(order))

    def test_toggle_sets_loop_file(self):
        toggle = _block(self.src, "def toggle_repeat", "def seek_to")
        self.assertIn('self.player["loop-file"] = "inf" if checked else "no"', toggle)
        self.assertIn("try:", toggle)

    def test_toggle_repeat_runtime(self):
        """偽の player で loop-file が inf / no に切り替わる"""
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")
        fake_self = mock.Mock()
        fake_self.player = {}
        window_cls.toggle_repeat(fake_self, True)
        self.assertEqual(fake_self.player["loop-file"], "inf")
        window_cls.toggle_repeat(fake_self, False)
        self.assertEqual(fake_self.player["loop-file"], "no")

    def test_toggle_repeat_is_guarded(self):
        """mpv が落ちていても例外を投げない（try/except ガード）"""
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")

        class BrokenPlayer(dict):
            def __setitem__(self, key, value):
                raise RuntimeError("mpv is gone")

        fake_self = mock.Mock()
        fake_self.player = BrokenPlayer()
        window_cls.toggle_repeat(fake_self, True)  # 例外が出なければ OK


class GpuDecodeTest(unittest.TestCase):
    """高解像度動画の軽量化（GPU デコード / GPU 描画）"""

    def setUp(self):
        self.src = _src()
        self.kwargs = _block(self.src, "mpv_kwargs = {", "self.player = mpv.MPV")

    def test_hwdec_auto_safe(self):
        self.assertIn('"hwdec": "auto-safe"', self.kwargs)

    def test_vo_gpu(self):
        self.assertIn('"vo": "gpu"', self.kwargs)

    def test_vo_fallback_keeps_starting(self):
        # vo=gpu で初期化できない古い環境では、vo だけ外して再試行する
        after = self.src[self.src.index("try:\n            self.player = mpv.MPV(**mpv_kwargs)"):]
        block = after[:after.index("self.player.volume")]
        self.assertIn('mpv_kwargs.pop("vo", None)', block)
        self.assertIn("self.player = mpv.MPV(**mpv_kwargs)", block)
        # hwdec は auto-safe なので、フォールバック時も残す
        self.assertNotIn('mpv_kwargs.pop("hwdec"', block)


class RepeatAndEofTest(unittest.TestCase):
    def test_eof_observer_notes_loop_file(self):
        src = _src()
        block = _block(src, 'property_observer("eof-reached")', "event_callback(\"end-file\")")
        self.assertIn("loop-file", block)


def _import_window():
    """mpv / yt_dlp をダミーに差し替えて nico_player を読み込む（GUI は作らない）

    toggle_repeat は player に辞書のように値を入れるだけなので、
    本物の libmpv が無い環境でも動きを確かめられる。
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
            stub.utils = mock.Mock()
            sys.modules[name] = stub
    try:
        import nico_player  # noqa: E402
    except Exception:
        return None
    return nico_player.NicoPlayerWindow


if __name__ == "__main__":
    unittest.main()
