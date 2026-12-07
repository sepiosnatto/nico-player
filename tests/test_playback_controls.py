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
    """シークボタンが専用ベクターアイコン（10秒戻る / 進む）になっている"""

    def test_uses_dedicated_icons(self):
        src = _src()
        # 絵文字や文字ラベルではなく、テーマ追従のアイコンを使う
        self.assertIn('nico_icons.make_icon("back10"', src)
        self.assertIn('nico_icons.make_icon("forward10"', src)
        self.assertNotIn('QPushButton("←10s")', src)
        self.assertNotIn('QPushButton("10s→")', src)
        self.assertIn("self.back10_btn.setIconSize(QSize(22, 22))", src)
        self.assertIn("self.fwd10_btn.setIconSize(QSize(22, 22))", src)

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
    """リピート再生トグル（絵文字 🔁 を使わない専用アイコン）"""

    def setUp(self):
        self.src = _src()
        self.ctrl = _block(
            self.src,
            "self.pause_btn = QPushButton",
            "# 左ペインを組み立てる",
        )

    def test_button_is_icon_only_and_toggle(self):
        block = _block(self.ctrl, "self.repeat_btn = QPushButton", "self.seek_slider = ClickSeekSlider")
        self.assertIn("QPushButton()", block)
        self.assertIn("setCheckable(True)", block)
        self.assertIn("setChecked(False)", block)
        self.assertIn('setToolTip("リピート再生（オン / オフ）")', block)
        self.assertIn("self.repeat_btn.toggled.connect(self.toggle_repeat)", block)
        self.assertIn("self.repeat_btn.setIconSize(QSize(20, 20))", block)
        # 固定幅 34〜36px（アイコンだけなので幅を取らない）
        width = re.search(r"self\.repeat_btn\.setFixedWidth\((\d+)\)", block)
        self.assertIsNotNone(width)
        self.assertIn(int(width.group(1)), (34, 35, 36))
        # 青いカラー絵文字は使わない
        self.assertNotIn("🔁", self.src)

    def test_repeat_icon_is_made_by_nico_icons(self):
        self.assertIn('nico_icons.make_icon(\n            "repeat", accent if self.repeat_btn.isChecked() else base, 20)',
                      self.src)
        toggle = _block(self.src, "def toggle_repeat", "def seek_to")
        self.assertIn('nico_icons.icon_color(self._icon_theme, accent=bool(checked))', toggle)
        self.assertIn('nico_icons.make_icon("repeat", color, 20)', toggle)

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
        self.kwargs = _block(self.src, "mpv_kwargs = {", "self.player = create_mpv_player(")

    def test_hwdec_defaults_to_auto(self):
        # 既定は auto（auto-safe が no に落ちた実機対策）。設定画面の選択値を使う
        self.assertIn('HWDEC_DEFAULT = "auto"', self.src)
        self.assertIn('"hwdec": hwdec_mode', self.kwargs)
        self.assertIn('.get("hwdec", self.HWDEC_DEFAULT)', self.src)

    def test_profile_fast(self):
        # mpv 推奨の軽量プロファイルを指定する
        self.assertIn('"profile": "fast"', self.kwargs)

    def test_vo_from_config(self):
        # vo / gpu-api は直書きせず、⚙ 設定の vo_mode から入れる
        # （実機で vo=gpu + gpu-api=d3d11 が 1.00fps になったため）
        self.assertIn("VO_DEFAULT = nico_vo.VO_DEFAULT", self.src)
        self.assertIn('mpv_kwargs.update(vo_kwargs(self.vo_mode))', self.src)
        self.assertNotIn('"vo": "gpu"', self.kwargs)
        self.assertNotIn('mpv_kwargs["gpu-api"] = "d3d11"', self.src)

    def test_profile_fallback_then_vo_fallback(self):
        # 古い libmpv では profile=fast → gpu-api → vo の順に外して起動を続ける
        self.assertIn('("profile",)', self.src)
        self.assertIn('("profile", "gpu-api")', self.src)
        self.assertIn('("profile", "gpu-api", "vo")', self.src)
        start = self.src.index("MPV_FALLBACKS = (")
        block = self.src[start:self.src.index("\n)", start)]
        self.assertLess(block.index('("profile",)'), block.index('"gpu-api"'))
        self.assertLess(block.index('("profile", "gpu-api")'),
                        block.index('("profile", "gpu-api", "vo")'))
        # hwdec はフォールバック時も外さない
        self.assertNotIn('"hwdec"', block)

    def test_fallback_runtime_drops_options_in_order(self):
        """古い libmpv を模した偽モジュールで、外していく順番を確かめる"""
        window_mod = _import_window()
        if window_mod is None:
            self.skipTest("nico_player を読み込めない環境")
        module = sys.modules["nico_player"]

        attempts = []

        class FakeMPV:
            def __init__(self, **kwargs):
                attempts.append(kwargs)
                # 1回目・2回目は gpu-api を知らない古いビルドとして失敗させる
                if len(attempts) <= 2:
                    raise ValueError("unknown option gpu-api")

        fake = types.SimpleNamespace(MPV=FakeMPV)
        logs = []
        kwargs = {"profile": "fast", "vo": "gpu", "gpu-api": "d3d11",
                  "hwdec": "auto"}
        player = module.create_mpv_player(fake, kwargs, log=logs.append)
        self.assertIsInstance(player, FakeMPV)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(attempts[0], kwargs)
        self.assertNotIn("profile", attempts[1])
        self.assertIn("gpu-api", attempts[1])
        # 3回目で gpu-api を外し、vo と hwdec は残る
        self.assertNotIn("gpu-api", attempts[2])
        self.assertEqual(attempts[2]["vo"], "gpu")
        self.assertEqual(attempts[2]["hwdec"], "auto")
        self.assertTrue(any("gpu-api" in m for m in logs))

    def test_fallback_raises_when_nothing_works(self):
        window_mod = _import_window()
        if window_mod is None:
            self.skipTest("nico_player を読み込めない環境")
        module = sys.modules["nico_player"]

        class AlwaysBroken:
            def __init__(self, **kwargs):
                raise RuntimeError("libmpv-2.dll が無い")

        with self.assertRaises(RuntimeError):
            module.create_mpv_player(types.SimpleNamespace(MPV=AlwaysBroken),
                                     {"hwdec": "auto"}, log=lambda _m: None)

    def test_hwdec_modes_are_known_values(self):
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")
        # d3d11va / d3d11va-copy は Windows の D3D11 を名指しで試すための値
        for mode in ("auto", "auto-copy", "d3d11va-copy", "d3d11va",
                     "auto-safe", "no"):
            self.assertIn(mode, window_cls.HWDEC_MODES)

    @staticmethod
    def _host(window_cls, config, player=None):
        """クラス定数が見える軽い入れ物（GUI を起こさずにメソッドだけ借りる）"""
        class _Host(types.SimpleNamespace):
            HWDEC_MODES = window_cls.HWDEC_MODES
            HWDEC_DEFAULT = window_cls.HWDEC_DEFAULT
        return _Host(config=config, player={} if player is None else player,
                     hwdec_mode="auto")

    def test_load_hwdec_mode_falls_back_for_unknown(self):
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")
        host = self._host(window_cls, {"hwdec": "bogus"})
        self.assertEqual(window_cls._load_hwdec_mode(host), "auto")
        host.config = {"hwdec": "auto-copy"}
        self.assertEqual(window_cls._load_hwdec_mode(host), "auto-copy")
        host.config = {}
        self.assertEqual(window_cls._load_hwdec_mode(host), "auto")

    def test_set_hwdec_applies_and_saves(self):
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")
        host = self._host(window_cls, {"theme": "light", "hwdec": "auto"})
        with mock.patch("nico_player.nico_api.save_config") as save:
            window_cls.set_hwdec(host, "auto-copy")
        self.assertEqual(host.hwdec_mode, "auto-copy")
        self.assertEqual(host.config["hwdec"], "auto-copy")
        save.assert_called_once_with(host.config)
        # 実行中の player にも即時適用する
        self.assertEqual(host.player["hwdec"], "auto-copy")

    def test_set_hwdec_ignores_unknown(self):
        window_cls = _import_window()
        if window_cls is None:
            self.skipTest("nico_player を読み込めない環境")
        host = self._host(window_cls, {"hwdec": "auto"})
        window_cls.set_hwdec(host, "magic")
        self.assertNotIn("hwdec", host.player)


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


class ClickSeekSliderTest(unittest.TestCase):
    """シークバーはクリックした位置へ直接ジャンプする（ClickSeekSlider）"""

    def setUp(self):
        self.src = _src()

    def test_seek_slider_is_click_seek(self):
        self.assertIn("class ClickSeekSlider(QSlider)", self.src)
        self.assertIn("self.seek_slider = ClickSeekSlider(Qt.Horizontal)", self.src)

    def test_click_seek_rides_existing_seek_path(self):
        """確定は従来の sliderPressed/sliderReleased → on_seek_end に委ねる"""
        self.assertIn("self.seek_slider.sliderPressed.connect(self.on_seek_start)", self.src)
        self.assertIn("self.seek_slider.sliderReleased.connect(self.on_seek_end)", self.src)
        block = _block(self.src, "def on_seek_end", "def closeEvent")
        self.assertIn("self.seek_slider.value()", block)
        self.assertIn("self.seek_to(target)", block)


if __name__ == "__main__":
    unittest.main()
