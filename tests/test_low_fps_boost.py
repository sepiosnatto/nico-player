"""低 fps 動画（1fps の静止画系など）の弾幕対策（vf=fps=N）のテスト

実行:
    python -m unittest discover -s tests -t .

mpv は起動せず、プロパティを返す偽の player を差し込んで確かめる。
1fps 動画では vf=fps=60 が付き、30fps/60fps の動画では vf に触らないこと、
次の動画を読み込むと外れて状態が戻ることを確認する。
"""

import contextlib
import io
import os
import sys
import textwrap
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


class _FakePlayer(dict):
    """python-mpv の振る舞いを模した偽プレイヤー（vf の書き換えを記録する）"""

    def __init__(self, values=None):
        super().__init__(values or {})
        self.set_calls = []

    def _get_property(self, name, *args, **kwargs):
        return dict.get(self, name)

    def _set_property(self, name, value):
        self.set_calls.append((name, value))
        dict.__setitem__(self, name, value)

    def command(self, *args):
        self.set_calls.append(("command", args))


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


def _host(player, token=1, boosted=False):
    """NicoPlayerWindow のメソッドだけを借りた軽い入れ物"""
    cls = _import_window()
    if cls is None:
        return None
    host = types.SimpleNamespace(
        player=player,
        _low_fps_token=token,
        _low_fps_boosted=boosted,
        LOW_FPS_THRESHOLD=cls.LOW_FPS_THRESHOLD,
        LOW_FPS_BOOST=cls.LOW_FPS_BOOST,
    )
    for name in ("_mpv_prop", "_set_player_vf", "_source_fps",
                 "_apply_low_fps_boost", "_run_low_fps_check",
                 "_reset_low_fps_boost", "collect_playback_diag"):
        setattr(host, name, types.MethodType(getattr(cls, name), host))
    return host


def _video(fps, width=1278, height=720):
    """実際の sm47055041 と同じ 1278x720 の動画を模したプロパティ"""
    return {
        "video-params": {"w": width, "h": height, "codec": "h264"},
        "video-codec": "h264",
        "hwdec-current": "d3d11va",
        "current-vo": "gpu-next",
        "container-fps": fps,
        "estimated-vf-fps": fps,
    }


def _vf_sets(player):
    return [value for name, value in player.set_calls if name == "vf"]


class LowFpsBoostTest(unittest.TestCase):
    def test_1fps_video_gets_fps_60_filter(self):
        player = _FakePlayer(_video(1.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            applied = host._run_low_fps_check(1)
        self.assertTrue(applied)
        self.assertEqual(player["vf"], "fps=60")
        self.assertTrue(host._low_fps_boosted)
        self.assertIn(
            "[mpv:fps] 低fps動画 (1.00fps) のため弾幕向けに vf=fps=60 を適用",
            buf.getvalue(),
        )

    def test_filter_value_follows_constant(self):
        player = _FakePlayer(_video(1.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            host._apply_low_fps_boost(1.0)
        self.assertEqual(player["vf"], f"fps={host.LOW_FPS_BOOST}")

    def test_30fps_video_is_untouched(self):
        player = _FakePlayer(_video(30.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            applied = host._run_low_fps_check(1)
        self.assertFalse(applied)
        self.assertNotIn("vf", player)
        self.assertFalse(host._low_fps_boosted)
        self.assertEqual(buf.getvalue(), "")

    def test_60fps_video_is_untouched(self):
        player = _FakePlayer(_video(59.94))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(host._run_low_fps_check(1))
        self.assertEqual(player.set_calls, [])

    def test_unknown_fps_is_untouched(self):
        """fps がまだ読めない（空）ときは触らない（次のチェックに任せる）"""
        player = _FakePlayer({"hwdec-current": "d3d11va", "current-vo": "gpu"})
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(host._run_low_fps_check(1))
        self.assertEqual(player.set_calls, [])

    def test_threshold_boundary(self):
        """20fps 未満だけが対象（ちょうど 20fps は対象外）"""
        host = _host(_FakePlayer(_video(20.0)))
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(host._apply_low_fps_boost(20.0))
        host = _host(_FakePlayer(_video(19.9)))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(host._apply_low_fps_boost(19.9))
        self.assertEqual(host.player["vf"], "fps=60")

    def test_applied_only_once_per_video(self):
        player = _FakePlayer(_video(1.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._run_low_fps_check(1)   # 0.5秒
            host._run_low_fps_check(1)   # 2秒
            host._run_low_fps_check(1)   # 5秒
        self.assertEqual(_vf_sets(player), ["fps=60"])
        self.assertEqual(buf.getvalue().count("[mpv:fps]"), 1)

    def test_container_fps_preferred_over_estimated(self):
        """vf 適用後は estimated-vf-fps が 60 になるので、判定は container-fps を見る"""
        player = _FakePlayer(_video(1.0))
        player["estimated-vf-fps"] = 60.0     # フィルタ適用後の推定値
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(host._run_low_fps_check(1))
        self.assertEqual(player["vf"], "fps=60")

    def test_estimated_fps_fallback(self):
        """container-fps が無いストリームでは estimated-vf-fps で判定する"""
        player = _FakePlayer({
            "hwdec-current": "d3d11va", "current-vo": "gpu",
            "video-params": {"w": 640, "h": 360, "codec": "h264"},
            "estimated-vf-fps": 5.0,
        })
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(host._run_low_fps_check(1))
        self.assertEqual(player["vf"], "fps=60")

    def test_stale_token_is_ignored(self):
        """前の動画向けの遅延チェックは、次の動画では何もしない"""
        player = _FakePlayer(_video(1.0))
        host = _host(player, token=2)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(host._run_low_fps_check(1))
        self.assertEqual(player.set_calls, [])

    def test_setter_failure_does_not_mark_boosted(self):
        """vf を設定できなくても落ちず、適用済みにもしない（次のチェックで再挑戦）"""

        class Broken(_FakePlayer):
            def _set_property(self, name, value):
                raise RuntimeError("vf を変更できません")

            def command(self, *args):
                raise RuntimeError("vf コマンドも使えない")

        player = Broken(_video(1.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertFalse(host._run_low_fps_check(1))
        self.assertFalse(host._low_fps_boosted)
        self.assertIn("[mpv:fps] vf='fps=60' を設定できませんでした", buf.getvalue())


class LowFpsResetTest(unittest.TestCase):
    def _boosted_host(self):
        player = _FakePlayer(_video(1.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        with contextlib.redirect_stdout(io.StringIO()):
            host._run_low_fps_check(1)
        self.assertEqual(player["vf"], "fps=60")
        return host, player

    def test_reset_clears_vf(self):
        host, player = self._boosted_host()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            host._reset_low_fps_boost()
        self.assertEqual(player["vf"], "")
        self.assertFalse(host._low_fps_boosted)
        self.assertIn("[mpv:fps] 次の動画のため vf", buf.getvalue())

    def test_reset_does_not_touch_vf_when_not_boosted(self):
        """通常の動画では vf に触らない（ゼロコピーの GPU デコードを活かす）"""
        player = _FakePlayer(_video(30.0))
        host = _host(player)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host._reset_low_fps_boost()
        self.assertEqual(player.set_calls, [])
        self.assertNotIn("vf", player)

    def test_next_normal_video_stays_clean(self):
        """低fps動画 → 次の 30fps 動画で、vf が残らず再適用もされない"""
        host, player = self._boosted_host()
        with contextlib.redirect_stdout(io.StringIO()):
            host._reset_low_fps_boost()
            player.update(_video(30.0))
            host._run_low_fps_check(host._low_fps_token)
        self.assertEqual(player["vf"], "")
        self.assertFalse(host._low_fps_boosted)

    def test_next_low_fps_video_gets_boost_again(self):
        """低fps動画 → 別の低fps動画では、新しい動画にも vf を付け直す"""
        host, player = self._boosted_host()
        with contextlib.redirect_stdout(io.StringIO()):
            host._reset_low_fps_boost()
            host._run_low_fps_check(host._low_fps_token)
        self.assertEqual(player["vf"], "fps=60")
        self.assertTrue(host._low_fps_boosted)
        self.assertEqual(_vf_sets(player), ["fps=60", "", "fps=60"])

    def test_reset_bumps_token(self):
        """新しい動画の読み込みで、前の動画向けの遅延チェックが無効になる"""
        host = _host(_FakePlayer(_video(1.0)), token=1)
        if host is None:
            self.skipTest("nico_player を読み込めない環境")
        host._reset_low_fps_boost()
        self.assertEqual(host._low_fps_token, 2)


class LowFpsWiringTest(unittest.TestCase):
    """再生まわりのどこでチェック・リセットが呼ばれるか（配線の確認）"""

    def setUp(self):
        self.src = _src("nico_player.py")

    def _method(self, name, stop):
        block = self.src[self.src.index(f"def {name}"):]
        return block[:block.index(f"def {stop}")] if f"def {stop}" in block else block

    def test_created_in_init(self):
        self.assertIn("self._low_fps_boosted = False", self.src)
        self.assertIn("self._low_fps_token = 0", self.src)

    def test_on_playback_started_schedules_check(self):
        block = self._method("on_playback_started", "_run_playback_diag")
        self.assertIn("_run_low_fps_check", block)
        self.assertIn("QTimer.singleShot", block)
        self.assertIn("self._low_fps_token += 1", block)

    def test_load_video_resets_filter(self):
        block = self._method("load_video", "_on_mpv_log")
        self.assertIn("self._reset_low_fps_boost()", block)
        # 新しい URL を入れた直後（ワーカー起動より前）に外す
        self.assertLess(block.index("self._reset_low_fps_boost()"),
                        block.index("threading.Thread"))

    def test_cache_ready_resets_before_play(self):
        block = self._method("on_cache_ready", "def sync_tick")
        self.assertIn("self._reset_low_fps_boost()", block)
        self.assertLess(block.index("self._reset_low_fps_boost()"),
                        block.index("self.player.play(local_path)"))

    def test_boost_only_uses_vf_with_guard(self):
        block = self._method("_set_player_vf", "_source_fps")
        self.assertIn("try:", block)
        self.assertIn("except Exception", block)
        self.assertIn('"vf"', block)

    def test_normal_fps_keeps_zero_copy_path(self):
        """閾値は 20fps 未満。通常の 24〜60fps 動画では vf を触らない"""
        self.assertIn("LOW_FPS_THRESHOLD = 20.0", self.src)
        block = self._method("_apply_low_fps_boost", "_run_low_fps_check")
        self.assertIn("0.0 < fps_val < self.LOW_FPS_THRESHOLD", block)


if __name__ == "__main__":
    unittest.main()
