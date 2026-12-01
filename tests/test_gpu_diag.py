"""GPU（hwdec）診断ログと ⚙ 設定の「再生（GPU）」表示のテスト

実行:
    python -m unittest discover -s tests -t . -v

実際の mpv は起動せず、プロパティを返す偽の player を差し込んで確かめる。
"""

import contextlib
import io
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


class _FakePlayer(dict):
    """python-mpv の振る舞いを模した偽プレイヤー

    python-mpv の `player[name]` は options/<name>（オプション）を読み、
    再生中の実効値は `_get_property(name)` で読む（無ければ None）。
    実機で起きた「オプションの初期値を実効値と取り違える」不具合を
    テストで再現できるように、同じ二面を持たせてある。
    """

    def _get_property(self, name, *args, **kwargs):
        return dict.get(self, name)

    def _set_property(self, name, value):
        dict.__setitem__(self, name, value)


def _import_window():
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
    return nico_player.NicoPlayerWindow


def _host(player, token=1, settings_dlg=None):
    """NicoPlayerWindow のメソッドだけを借りた軽い入れ物"""
    cls = _import_window()
    if cls is None:
        return None
    host = types.SimpleNamespace(
        player=player,
        _diag_token=token,
        _diag_printed_token=0,
        playback_diag={},
        playback_diag_text="",
        settings_dlg=settings_dlg,
    )
    for name in ("_mpv_prop", "_mpv_option", "collect_playback_diag",
                 "format_playback_diag", "describe_playback_diag",
                 "_diag_detail_line", "_run_playback_diag"):
        setattr(host, name, types.MethodType(getattr(cls, name), host))
    return host


def _gpu_player():
    return _FakePlayer({
        # オプション（設定値）: 実効値と取り違えないこと
        "hwdec": "auto",
        "gpu-api": "d3d11",
        "vo": "gpu",
        # 実効値
        "video-params": {"w": 1920, "h": 1080, "codec": "h264"},
        "video-codec": "h264",
        "hwdec-current": "d3d11va",
        "current-vo": "gpu",
        "container-fps": 59.94,
        "demuxer-via-network": "yes",
    })


class CollectDiagTest(unittest.TestCase):
    def test_collects_actual_decoder_properties(self):
        host = _host(_gpu_player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["vo"], "gpu")
        self.assertEqual(diag["hwdec"], "d3d11va")
        self.assertEqual(diag["codec"], "h264")
        self.assertEqual((diag["width"], diag["height"]), (1920, 1080))
        self.assertAlmostEqual(diag["fps"], 59.94)

    def test_software_decode_reports_no(self):
        player = _FakePlayer({
            "video-params": {"w": 640, "h": 360, "codec": "vp9"},
            "hwdec-current": "no",
            "current-vo": "gpu",
            "container-fps": 30,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["hwdec"], "no")
        self.assertIn("ソフトウェアデコード", host.describe_playback_diag(diag))

    def test_missing_properties_do_not_crash(self):
        """古い libmpv で current-vo などが無くても落ちない"""
        host = _host(_FakePlayer({}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["hwdec"], "")
        self.assertEqual(diag["vo"], "")
        # 読めていないものを "no"（ソフトウェアデコード）と断定しない
        self.assertIn("hwdec=?", host.format_playback_diag(diag))
        self.assertIn("vo=?", host.format_playback_diag(diag))

    def test_format_line(self):
        host = _host(_gpu_player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        line = host.format_playback_diag(host.collect_playback_diag())
        self.assertEqual(line, "vo=gpu hwdec=d3d11va codec=h264 1920x1080@59.94fps")

    def test_vo_dict_list_is_shortened(self):
        """vo が辞書リストで返っても vo=gpu と簡潔に出す"""
        player = _FakePlayer({
            "video-params": {"w": 1920, "h": 1080, "codec": "h264"},
            "hwdec-current": "d3d11va",
            "current-vo": [{"name": "gpu", "enabled": True, "params": {}},
                            {"name": "null", "enabled": False, "params": {}}],
            "container-fps": 60,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["vo"], "gpu")
        line = host.format_playback_diag(diag)
        self.assertEqual(line, "vo=gpu hwdec=d3d11va codec=h264 1920x1080@60.00fps")
        self.assertIn("vo=gpu", host.describe_playback_diag(diag))

    def test_falls_back_to_video_params_paths(self):
        """video-codec / width が読めないときは video-params 側から拾う"""
        player = _FakePlayer({
            "hwdec-current": "d3d11va",
            "current-vo": "gpu",
            "video-params/codec": "h264",
            "video-params/w": 1280,
            "video-params/h": 720,
            "estimated-vf-fps": 29.97,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["codec"], "h264")
        self.assertEqual((diag["width"], diag["height"]), (1280, 720))
        self.assertAlmostEqual(diag["fps"], 29.97)
        self.assertEqual(host.format_playback_diag(diag),
                         "vo=gpu hwdec=d3d11va codec=h264 1280x720@29.97fps")

    def test_float_size_is_shown_as_int(self):
        host = _host(_FakePlayer({"width": 1920.0, "height": 1080.0}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        line = host.format_playback_diag({"width": 1920.0, "height": 1080.0})
        self.assertIn("1920x1080", line)

    def test_reads_actual_property_not_option(self):
        """vo / hwdec はオプションの初期値ではなく実効値を出す

        実機の `vo=gpu hwdec=no` は、current-vo / hwdec-current が読めずに
        `player["vo"]`（= options/vo）の初期値 "gpu" を拾っていただけだった。
        """
        player = _FakePlayer({
            "hwdec": "auto", "vo": "gpu",             # オプション
            "hwdec-current": "d3d11va", "current-vo": "gpu-next",  # 実効値
            "video-params": {"w": 1920, "h": 1080, "codec": "h264"},
            "container-fps": 60,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["vo"], "gpu-next")
        self.assertEqual(diag["hwdec"], "d3d11va")

    def test_option_only_player_does_not_invent_values(self):
        """実効値が読めないときは vo=? にする（設定値でごまかさない）"""
        host = _host(_FakePlayer({"hwdec": "auto", "vo": "gpu"}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        diag = host.collect_playback_diag()
        self.assertEqual(diag["vo"], "")
        self.assertEqual(diag["hwdec"], "")
        self.assertIn("vo=?", host.format_playback_diag(diag))

    def test_option_read_falls_back_to_get_property(self):
        """player[name] が使えない実装でも options/<name> から読める"""

        class NoGetItem(dict):
            def __getitem__(self, key):
                raise RuntimeError("__getitem__ は使えない")

            def _get_property(self, name, *args, **kwargs):
                return {"options/hwdec": "auto-copy"}.get(name)

        host = _host(NoGetItem())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        self.assertEqual(host._mpv_option("hwdec"), "auto-copy")

    def test_property_errors_are_recorded(self):
        """読めなかったプロパティは例外名ごと残る（診断の詳細行に出す）"""

        class Broken(_FakePlayer):
            def _get_property(self, name, *args, **kwargs):
                raise AttributeError(f"property unavailable: {name}")

        host = _host(Broken())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.collect_playback_diag()
        errors = host._mpv_prop_errors
        self.assertIn("AttributeError", errors["video-params"])
        self.assertIn("AttributeError", errors["video-codec"])

    def test_describe_says_gpu(self):
        host = _host(_gpu_player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        text = host.describe_playback_diag(host.collect_playback_diag())
        self.assertIn("GPU デコード中", text)
        self.assertIn("hwdec=d3d11va", text)

    def test_empty_diag_says_not_played(self):
        host = _host(_FakePlayer({}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        self.assertEqual(host.describe_playback_diag({}), "再生状態: 未再生")


class DiagLoggingTest(unittest.TestCase):
    @staticmethod
    def _main_lines(out):
        """[mpv:diag] の本体行（詳細行を除く）"""
        return [ln for ln in out.splitlines()
                if ln.startswith("[mpv:diag]") and " 詳細: " not in ln]

    @staticmethod
    def _detail_lines(out):
        return [ln for ln in out.splitlines() if "[mpv:diag] 詳細: " in ln]

    def test_prints_one_line_and_updates_settings(self):
        dlg = mock.Mock()
        host = _host(_gpu_player(), settings_dlg=dlg)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True)
        out = buf.getvalue()
        self.assertEqual(len(self._main_lines(out)), 1, out)
        self.assertIn("hwdec=d3d11va", out)
        dlg.update_playback_diag.assert_called_once()
        summary, detail = dlg.update_playback_diag.call_args[0]
        self.assertIn("GPU デコード中", summary)
        self.assertIn("vo=gpu", detail)

    def test_prints_only_once_per_file(self):
        """2秒の初回と5秒の再確認で、同じ動画のログが2行にならない"""
        host = _host(_gpu_player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, False)
            host._run_playback_diag(1, True)
        self.assertEqual(len(self._main_lines(buf.getvalue())), 1, buf.getvalue())

    def test_warns_when_software(self):
        player = _FakePlayer({
            "video-params": {"w": 640, "h": 360, "codec": "vp9"},
            "hwdec-current": "no",
            "current-vo": "gpu",
            "container-fps": 30,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True)
        self.assertIn("GPU デコードは使われていない", buf.getvalue())
        self.assertIn("確認してください", buf.getvalue())
        self.assertNotIn("確認してね", buf.getvalue())

    def test_waits_until_codec_is_ready_then_prints_once(self):
        """5秒で codec / 解像度が揃わなければ 9秒の last まで待ち、出力は1回だけ"""
        player = _FakePlayer({"hwdec-current": "d3d11va", "current-vo": "gpu"})
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True)          # 5秒: まだ codec が無い
            self.assertEqual(buf.getvalue(), "")
            player.update({"video-params": {"w": 1920, "h": 1080, "codec": "h264"}})
            host._run_playback_diag(1, True, True)    # 9秒: 揃ったので出す
            host._run_playback_diag(1, True, True)    # それ以降は出さない
        out = buf.getvalue()
        self.assertEqual(len(self._main_lines(out)), 1, out)
        self.assertIn("codec=h264 1920x1080", out)

    def test_last_prints_even_if_still_incomplete(self):
        """9秒になっても解像度が取れないときは、?のまま1回出す"""
        host = _host(_FakePlayer({"hwdec-current": "d3d11va", "current-vo": "gpu"}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True, True)
        out = buf.getvalue()
        # 本体行は1行だけ、その下に「なぜ ? なのか」の詳細行が1行付く
        self.assertEqual(len(self._main_lines(out)), 1, out)
        self.assertIn("codec=? ?x?", out)
        detail = self._detail_lines(out)
        self.assertEqual(len(detail), 1, out)
        self.assertIn("設定: hwdec=", detail[0])
        self.assertIn("demuxer-via-network=", detail[0])

    def test_detail_line_reports_property_errors(self):
        """実機でプロパティが読めないとき、どのプロパティがどんな例外か分かる"""

        class BrokenPlayer(_FakePlayer):
            """オプションは読めるが、映像の実効値は読めない実機の再現"""
            BROKEN = ("video-params", "video-codec", "video-params/codec",
                      "width", "height", "container-fps", "hwdec-current",
                      "current-vo", "estimated-vf-fps")

            def _get_property(self, name, *args, **kwargs):
                if name in self.BROKEN:
                    raise AttributeError(f"property unavailable: {name}")
                return dict.get(self, name)

        host = _host(BrokenPlayer({
            "hwdec": "auto",
            "gpu-api": "d3d11",
            "vo": "gpu",
            "demuxer-via-network": "yes",
        }))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True, True)
        out = buf.getvalue()
        self.assertIn("hwdec=?", out)
        # 読めていないだけのときに「ソフトウェアデコード」と断定しない
        self.assertNotIn("GPU デコードは使われていない", out)
        self.assertIn("デコーダ（hwdec-current）がまだ読めていません", out)
        detail = self._detail_lines(out)
        self.assertEqual(len(detail), 1, out)
        line = detail[0]
        # 設定値は読めている
        self.assertIn("設定: hwdec=auto gpu-api=d3d11 vo=gpu", line)
        self.assertIn("demuxer-via-network=yes", line)
        # 読めなかったプロパティと例外名が残る
        self.assertIn("video-params=AttributeError", line)
        self.assertIn("video-codec=AttributeError", line)
        self.assertIn("width=AttributeError", line)

    def test_detail_line_is_not_printed_when_all_is_well(self):
        host = _host(_gpu_player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True)
        self.assertEqual(self._detail_lines(buf.getvalue()), [])

    def test_diag_extra_uses_hwdec_option_not_only_current(self):
        """hwdec-current が読めなくても、設定値 hwdec を詳細行に出せる"""
        host = _host(_FakePlayer({"hwdec": "d3d11va", "vo": "gpu"}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        line = host._diag_detail_line()
        self.assertIn("設定: hwdec=d3d11va", line)
        # 実効値は読めていないので「?」のまま（設定値でごまかさない）
        self.assertIn("実際: hwdec-current=? current-vo=?", line)

    def test_waits_when_hwdec_not_decided_yet(self):
        """2秒時点で hwdec-current が空なら、まだ何も出さず5秒後に任せる"""
        host = _host(_FakePlayer({"current-vo": "gpu"}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, False)
        self.assertEqual(buf.getvalue(), "")

    def test_early_stage_waits_when_video_info_missing(self):
        """2秒で hwdec は決まっていても codec/解像度が無ければ「?」の行を出さない"""
        host = _host(_FakePlayer({"hwdec-current": "no", "current-vo": "gpu"}))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, False)
        self.assertEqual(buf.getvalue(), "")

    def test_stale_token_is_ignored(self):
        """次の動画の再生が始まっていたら、古いタイマーは何もしない"""
        dlg = mock.Mock()
        host = _host(_gpu_player(), token=2, settings_dlg=dlg)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_playback_diag(1, True)
        self.assertEqual(buf.getvalue(), "")
        self.assertFalse(dlg.update_playback_diag.called)


class PlayerSourceTest(unittest.TestCase):
    """再生開始時に file-loaded から診断が1回だけ走る配線になっている"""

    def setUp(self):
        self.src = _src("nico_player.py")

    def test_file_loaded_callback_emits_signal(self):
        self.assertIn('event_callback("file-loaded")', self.src)
        block = self.src[self.src.index('event_callback("file-loaded")'):]
        block = block[:block.index("@self.player.event_callback", 10)] \
            if "@self.player.event_callback" in block[10:] else block[:600]
        self.assertIn("playback_started.emit()", block)
        self.assertIn("playback_started = Signal()", self.src)

    def test_diag_reads_expected_properties(self):
        for prop in ("current-vo", "hwdec-current", "video-codec",
                     "video-params", "container-fps"):
            self.assertIn(f'"{prop}"', self.src)

    def test_diag_prints_tag(self):
        self.assertIn('print(f"[mpv:diag] {line}"', self.src)

    def test_scheduled_twice_per_file(self):
        block = self.src[self.src.index("def on_playback_started"):]
        block = block[:block.index("def _run_playback_diag")]
        self.assertIn("QTimer.singleShot(2000", block)
        self.assertIn("QTimer.singleShot(5000", block)
        self.assertIn("QTimer.singleShot(9000", block)


class SettingsDialogSourceTest(unittest.TestCase):
    def test_settings_shows_playback_diag(self):
        src = _src("nico_settings.py")
        self.assertIn('QGroupBox("再生（GPU）")', src)
        self.assertIn('"再生状態: 未再生"', src)
        self.assertIn("def update_playback_diag", src)
        self.assertIn("self.diag_lbl", src)

    def test_settings_has_hwdec_combo(self):
        """設定の「再生（GPU）」からデコード方式を切り替えられる"""
        src = _src("nico_settings.py")
        self.assertIn("QComboBox", src)
        self.assertIn("self.hwdec_combo", src)
        self.assertIn("def _on_hwdec_changed", src)
        for mode in ("auto", "auto-copy", "d3d11va-copy", "d3d11va",
                     "auto-safe", "no"):
            self.assertIn(f'"{mode}"', src)

    def test_hwdec_combo_calls_host(self):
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
        host.hwdec_mode = "auto"
        for name in ("open_login_dialog", "set_always_on_top", "set_comment_font_size",
                     "set_danmaku_scale", "set_theme", "set_check_updates_on_startup",
                     "check_for_updates", "set_hwdec"):
            setattr(host, name, mock.Mock())
        dlg = SettingsDialog(host)
        self.addCleanup(dlg.deleteLater)
        self.addCleanup(host.deleteLater)
        # 最初は保存済みの auto が選ばれている
        self.assertEqual(dlg.hwdec_combo.currentData(), "auto")
        # D3D11 を名指しで選べる（auto で GPU に乗らない実機の切り分け用）
        self.assertGreaterEqual(dlg.hwdec_combo.findData("d3d11va"), 0)
        self.assertGreaterEqual(dlg.hwdec_combo.findData("d3d11va-copy"), 0)
        dlg.hwdec_combo.setCurrentIndex(dlg.hwdec_combo.findData("auto-copy"))
        host.set_hwdec.assert_called_once_with("auto-copy")

    def test_opening_settings_syncs_last_diag(self):
        src = _src("nico_settings.py")
        self.assertIn("playback_diag_text", src)

    def test_settings_dialog_runtime(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication, QWidget
            from nico_settings import SettingsDialog
        except ImportError as e:
            self.skipTest(f"PySide6 unavailable: {e}")
        app = QApplication.instance() or QApplication([])
        host = QWidget()  # QDialog の親なので QWidget である必要がある
        host.config = {"theme": "light", "check_updates_on_startup": False}
        host._login_status = "normal"
        host.danmaku_scale = 1.0
        host.comment_font_size = 13
        host._on_top = False
        host.updater = None
        # 設定窓が接続する本体側のメソッド（ここでは呼ばれない）
        for name in ("open_login_dialog", "set_always_on_top", "set_comment_font_size",
                     "set_danmaku_scale", "set_theme", "set_check_updates_on_startup",
                     "check_for_updates"):
            setattr(host, name, mock.Mock())
        host.playback_diag = {
            "vo": "gpu", "hwdec": "d3d11va", "codec": "h264",
            "width": 1920, "height": 1080, "fps": 60.0,
        }
        host.playback_diag_text = "再生状態: GPU デコード中（hwdec=d3d11va / vo=gpu）"
        host.format_playback_diag = lambda d: "vo=gpu hwdec=d3d11va codec=h264 1920x1080@60.00fps"
        dlg = SettingsDialog(host)
        self.addCleanup(dlg.deleteLater)
        self.addCleanup(host.deleteLater)
        self.assertIn("GPU デコード中", dlg.diag_lbl.text())
        dlg.update_playback_diag("再生状態: 未再生")
        self.assertEqual(dlg.diag_lbl.text(), "再生状態: 未再生")


if __name__ == "__main__":
    unittest.main()
