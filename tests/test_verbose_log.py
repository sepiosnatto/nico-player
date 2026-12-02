"""再生の詳細ログ（デバッグ）のテスト

- `--verbose` / `NICO_MPV_VERBOSE=1` / ⚙ のチェックの判定
- 詳細ログで出す行の取捨（映像・音声・通信は残し、osd などの連続ノイズは落とす）
- 1秒に1回の [diag:tick]（位置・キャッシュ・avsync・eof）
- 詳細ログ ON/OFF の mpv ログレベル切り替え（set_loglevel / request_log_messages）
- ⚙ 設定のチェックと本体（set_mpv_verbose）のつながり

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import sys
import time
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)


def _import_player():
    """mpv / yt_dlp が無い環境でも nico_player を読み込めるようにする"""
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


class _FakePlayer(dict):
    """python-mpv の player を最小限で真似る（実効値は _get_property）"""

    def __init__(self, props=None):
        super().__init__()
        self.props = dict(props or {})
        self.loglevels = []

    def _get_property(self, name):
        return self.props.get(name)


def _host(player=None, verbose=False):
    module = _import_player()
    if module is None:
        return None
    host = types.SimpleNamespace(
        player=player if player is not None else _FakePlayer(),
        mpv_verbose=verbose,
        _verbose_repeat={},
        _verbose_tick_at=0.0,
        _verbose_file_path="",
        config={},
        VERBOSE_TICK_INTERVAL=1.0,
        lines=[],
    )
    for name in ("_on_mpv_log", "_verbose_repeated", "_verbose_tick", "_mpv_raw",
                 "_apply_mpv_loglevel", "_mpv_loglevel_name", "set_mpv_verbose",
                 "_verbose_log_path", "_trim_verbose_log", "_initial_mpv_verbose"):
        setattr(host, name, types.MethodType(
            getattr(module.NicoPlayerWindow, name), host))
    host._verbose_write = lambda line: host.lines.append(str(line))
    host.module = module
    return host


class VerboseRequestedTest(unittest.TestCase):
    def setUp(self):
        module = _import_player()
        if module is None:
            self.skipTest("nico_player を読み込めない環境")
        self.requested = module.verbose_requested

    def test_cli_flag(self):
        self.assertTrue(self.requested(argv=["--verbose"], env={}))
        self.assertTrue(self.requested(argv=["--debug-log"], env={}))
        self.assertFalse(self.requested(argv=[], env={}))
        self.assertFalse(self.requested(argv=["--other"], env={}))

    def test_env_var(self):
        for value in ("1", "true", "YES", " on "):
            self.assertTrue(self.requested(argv=[], env={"NICO_MPV_VERBOSE": value}), value)
        for value in ("", "0", "no", "false"):
            self.assertFalse(self.requested(argv=[], env={"NICO_MPV_VERBOSE": value}), value)

    def test_main_removes_flag_before_qt(self):
        """--verbose は Qt に渡さない（渡すと知らない引数として扱われる）"""
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('sys.argv = [a for a in sys.argv if a not in ("--verbose", "--debug-log")]', src)


class VerboseLogAllowedTest(unittest.TestCase):
    def setUp(self):
        module = _import_player()
        if module is None:
            self.skipTest("nico_player を読み込めない環境")
        self.allowed = module.verbose_log_allowed

    def test_warn_and_above_always_pass(self):
        for level in ("fatal", "error", "warn"):
            self.assertTrue(self.allowed(level, "anything", "something happened"), level)

    def test_important_components_pass_at_v(self):
        for comp in ("ffmpeg", "ffmpeg/video", "demux", "demux_lavf", "hls",
                     "stream", "stream_lavf", "vd", "vd/lavc", "vo", "vo/gpu",
                     "cplayer"):
            self.assertTrue(self.allowed("v", comp, "no video packets"), comp)

    def test_osd_spam_is_dropped(self):
        self.assertFalse(self.allowed("v", "osd", "redraw"))
        self.assertFalse(self.allowed("info", "osd/libass", "reconfig"))

    def test_run_command_spam_is_dropped(self):
        self.assertFalse(self.allowed("v", "cplayer", "Run command: set pause"))
        # cplayer でもそれ以外の行は残す
        self.assertTrue(self.allowed("v", "cplayer", "vo/gpu: reconfig"))

    def test_unrelated_verbose_lines_are_dropped(self):
        self.assertFalse(self.allowed("v", "console", "hello"))
        self.assertFalse(self.allowed("info", "console", "hello"))
        # 手がかりになる言葉が入っていれば残す
        self.assertTrue(self.allowed("v", "console", "video frame drop detected"))

    def test_levels_below_v_are_dropped(self):
        self.assertFalse(self.allowed("debug", "demux", "no video packets"))
        self.assertFalse(self.allowed("trace", "demux", "no video packets"))
        self.assertFalse(self.allowed("v", "demux", "   "))


class OnMpvLogTest(unittest.TestCase):
    def _run(self, host, level, component, message):
        before = len(host.lines)
        with mock.patch("builtins.print") as fake_print:
            host._on_mpv_log(level, component, message)
        printed = [str(c.args[0]) for c in fake_print.call_args_list if c.args]
        return printed + host.lines[before:]

    def test_normal_mode_keeps_warn_only(self):
        host = _host(verbose=False)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        self.assertTrue(self._run(host, "warn", "demux", "something"))
        self.assertEqual(self._run(host, "v", "demux", "no video packets"), [])

    def test_verbose_mode_filters_noise_but_keeps_video_logs(self):
        host = _host(verbose=True)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        lines = self._run(host, "v", "vd/lavc", "Using hardware decoding")
        self.assertTrue(any("[mpv:v] vd/lavc: Using hardware decoding" in l for l in lines))
        self.assertEqual(self._run(host, "v", "osd", "redraw"), [])
        self.assertEqual(self._run(host, "v", "cplayer", "Run command: set pause"), [])

    def test_repeated_lines_are_throttled(self):
        host = _host(verbose=True)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host._on_mpv_log("v", "demux", "duplicate line")
        host._on_mpv_log("v", "demux", "duplicate line")
        host._on_mpv_log("v", "demux", "duplicate line")
        self.assertEqual(len(host.lines), 1)
        # 間隔が空いたら「省略した回数」を添えてまた出す
        host._verbose_repeat[("v", "demux", "duplicate line")] = (time.monotonic() - 5.0, 2)
        host._on_mpv_log("v", "demux", "duplicate line")
        self.assertTrue(any("2 回省略" in l for l in host.lines))


class VerboseTickTest(unittest.TestCase):
    def _player(self, pos=12.5):
        return _FakePlayer({
            "eof-reached": False,
            "pause": False,
            "core-idle": False,
            "cache-buffering-state": 100.0,
            "vo-drop-frame-count": 3,
            "decoder-frame-drop-count": 1,
            "mistimed-frame-count": 0,
            "estimated-vf-fps": 60.0,
            "demuxer-cache-duration": 30.0,
        })

    def test_tick_has_position_cache_avsync_and_eof(self):
        host = _host(player=self._player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.mpv_verbose = True
        host._verbose_tick(12.5, 8.0, 7.5, 0.1)
        self.assertEqual(len(host.lines), 1)
        line = host.lines[0]
        self.assertIn("[diag:tick] pos=12.50", line)
        self.assertIn("v_cache=8.00", line)
        self.assertIn("a_cache=7.50", line)
        self.assertIn("avsync=0.10", line)
        self.assertIn("eof=False", line)
        self.assertIn("drop=3", line)
        self.assertIn("vf_fps=60.00", line)

    def test_tick_is_once_per_second(self):
        host = _host(player=self._player())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.mpv_verbose = True
        host._verbose_tick(12.5, 8.0, 7.5, 0.1)
        host._verbose_tick(12.7, 7.8, 7.3, 0.1)
        self.assertEqual(len(host.lines), 1)
        host._verbose_tick_at -= 2.0
        host._verbose_tick(13.5, 7.8, 7.3, 0.2)
        self.assertEqual(len(host.lines), 2)
        self.assertIn("pos=13.50", host.lines[1])

    def test_missing_properties_are_dashes(self):
        host = _host(player=_FakePlayer())
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.mpv_verbose = True
        host._verbose_tick(0.0)
        self.assertIn("pos=0.00 v_cache=-- a_cache=-- avsync=-- eof=--", host.lines[0])

    def test_no_tick_when_verbose_is_off(self):
        host = _host(verbose=False)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host._verbose_tick(12.5, 8.0, 7.5, 0.1)
        self.assertEqual(host.lines, [])


class _LogLevelPlayer(_FakePlayer):
    def __init__(self, props=None, mode="set_loglevel"):
        super().__init__(props)
        self.mode = mode

    def set_loglevel(self, level):
        if self.mode == "set_loglevel":
            self.loglevels.append(level)
            return
        raise RuntimeError("unknown")

    def request_log_messages(self, level):
        if self.mode == "request_log_messages":
            self.loglevels.append(level)
            return
        raise RuntimeError("unknown")


class RedactSecretsTest(unittest.TestCase):
    """詳細ログを人に見せても、Cookie やトークンが漏れない"""

    def setUp(self):
        module = _import_player()
        if module is None:
            self.skipTest("nico_player を読み込めない環境")
        self.redact = module.redact_log_secrets

    def test_cookie_header_value_is_hidden(self):
        line = '[mpv:v] cplayer: Set property: http-header-fields=["Cookie: user_session=abc123; path=/"]'
        out = self.redact(line)
        self.assertNotIn("abc123", out)
        self.assertIn("Cookie: ***", out)

    def test_session_and_tokens_are_hidden(self):
        for text in ("user_session=xyz789", "hdnts=exp=1~acl=*~hmac=deadbeef",
                     "Authorization: Bearer secret-token"):
            out = self.redact(text)
            for secret in ("xyz789", "deadbeef", "secret-token"):
                self.assertNotIn(secret, out)

    def test_normal_line_is_unchanged(self):
        line = "[diag:tick] pos=15.00 v_cache=8.00 a_cache=7.90 avsync=0.10 eof=False"
        self.assertEqual(self.redact(line), line)


class LoglevelSwitchTest(unittest.TestCase):
    def test_enable_requests_v_and_disable_requests_warn(self):
        player = _LogLevelPlayer()
        host = _host(player=player, verbose=False)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.set_mpv_verbose(True, persist=False)
        self.assertTrue(host.mpv_verbose)
        self.assertEqual(player.loglevels, ["v"])
        self.assertTrue(any("有効" in l for l in host.lines))
        host.set_mpv_verbose(False, persist=False)
        self.assertFalse(host.mpv_verbose)
        self.assertEqual(player.loglevels, ["v", "warn"])

    def test_falls_back_to_request_log_messages(self):
        player = _LogLevelPlayer(mode="request_log_messages")
        host = _host(player=player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.set_mpv_verbose(True, persist=False)
        self.assertEqual(player.loglevels, ["v"])

    def test_falls_back_to_loglevel_property(self):
        player = _FakePlayer()
        host = _host(player=player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.mpv_verbose = True
        self.assertTrue(host._apply_mpv_loglevel())
        self.assertEqual(player["loglevel"], "v")
        host.mpv_verbose = False
        self.assertTrue(host._apply_mpv_loglevel())
        self.assertEqual(player["loglevel"], "warn")

    def test_permission_is_saved_in_config(self):
        host = _host()
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with mock.patch.object(host.module.nico_api, "save_config") as save:
            host.set_mpv_verbose(True)
        self.assertTrue(host.config["mpv_verbose_log"])
        save.assert_called_once_with(host.config)

    def test_initial_value_uses_saved_config(self):
        host = _host()
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host.config = {"mpv_verbose_log": True}
        with mock.patch.object(host.module, "CLI_VERBOSE_REQUESTED", False), \
                mock.patch.dict(os.environ, {}, clear=False):
            for key in ("NICO_MPV_VERBOSE",):
                os.environ.pop(key, None)
            self.assertTrue(host._initial_mpv_verbose())
        host.config = {"mpv_verbose_log": False}
        with mock.patch.object(host.module, "CLI_VERBOSE_REQUESTED", False):
            for key in ("NICO_MPV_VERBOSE",):
                os.environ.pop(key, None)
            self.assertFalse(host._initial_mpv_verbose())


class VerboseFileTest(unittest.TestCase):
    def test_write_appends_timestamped_line_to_file(self):
        host = _host()
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nico_verbose.log")
            host._verbose_file_path = path
            module = host.module
            with mock.patch("builtins.print"):
                module.NicoPlayerWindow._verbose_write(host, "[diag:tick] pos=1.00")
            with open(path, encoding="utf-8") as f:
                text = f.read()
        self.assertIn("[diag:tick] pos=1.00", text)
        self.assertRegex(text, r"^\d{2}:\d{2}:\d{2}\.\d{3} ")
    def test_file_never_contains_cookie_values(self):
        host = _host()
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nico_verbose.log")
            host._verbose_file_path = path
            module = host.module
            with mock.patch("builtins.print"):
                module.NicoPlayerWindow._verbose_write(
                    host, "[mpv:v] cplayer: Set property: Cookie: user_session=secret123")
            with open(path, encoding="utf-8") as f:
                text = f.read()
        self.assertIn("[mpv:v]", text)
        self.assertNotIn("secret123", text)


class SettingsCheckboxTest(unittest.TestCase):
    def _make_dialog(self, host):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from nico_settings import SettingsDialog
        except ImportError as e:
            self.skipTest(f"PySide6 unavailable: {e}")
        QApplication.instance() or QApplication([])
        dlg = SettingsDialog(host)
        self.addCleanup(dlg.deleteLater)
        self.addCleanup(host.deleteLater)
        return dlg

    def _host_widget(self, verbose=False):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QWidget
        QApplication.instance() or QApplication([])
        host = QWidget()
        host.config = {"theme": "light", "check_updates_on_startup": False}
        host._login_status = "normal"
        host.danmaku_scale = 1.0
        host.comment_font_size = 13
        host._on_top = False
        host.updater = None
        host.hwdec_mode = "auto"
        host.vo_mode = "auto"
        host.mpv_verbose = verbose
        for name in ("open_login_dialog", "set_always_on_top", "set_comment_font_size",
                     "set_danmaku_scale", "set_theme", "set_check_updates_on_startup",
                     "check_for_updates", "set_hwdec", "set_mpv_verbose",
                     "_verbose_log_path"):
            setattr(host, name, mock.Mock())
        host._verbose_log_path.return_value = "C:/nicoplayer/nico_verbose.log"
        return host

    def test_checkbox_reflects_host_state(self):
        host = self._host_widget(verbose=True)
        dlg = self._make_dialog(host)
        self.assertTrue(dlg.verbose_chk.isChecked())
        self.assertIn("nico_verbose.log", dlg.verbose_path_lbl.text())

    def test_toggle_calls_host(self):
        host = self._host_widget(verbose=False)
        dlg = self._make_dialog(host)
        self.assertFalse(dlg.verbose_chk.isChecked())
        dlg.verbose_chk.setChecked(True)
        host.set_mpv_verbose.assert_called_once_with(True)
        self.assertIn("保存先", dlg.verbose_path_lbl.text())


if __name__ == "__main__":
    unittest.main()
