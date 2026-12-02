"""HLS の通信切断・音声枯渇に耐える設定のテスト

- 通常再生（HLS）で入れる再接続 / 先読み設定（nico_stream.apply_to_player）
- 音声だけキャッシュが尽きるケースの自動復帰判定（audio_dry_action）

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import sys
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_stream  # noqa: E402


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


class FakePlayer(dict):
    """python-mpv の player を辞書として真似る"""


class ReconnectOptionsTest(unittest.TestCase):
    """通信が切れても音声だけ止まらないよう、再接続と先読みを入れる"""

    def test_reconnect_string_is_complete(self):
        value = nico_stream.STREAM_LAVF_RECONNECT
        self.assertIn("reconnect=1", value)
        self.assertIn("reconnect_streamed=1", value)
        self.assertIn("reconnect_on_network_error=1", value)
        self.assertIn("reconnect_delay_max=5", value)

    def test_http_error_list_is_escaped(self):
        """stream-lavf-o はカンマ区切りなので 4xx,5xx は %N% で囲む

        囲まないと mpv が黙って "4xx" だけに切り詰めてしまい、5xx で
        再接続しない（値の長さ 7 バイト = %7%）。
        """
        value = nico_stream.STREAM_LAVF_RECONNECT
        self.assertIn("reconnect_on_http_error=%7%4xx,5xx", value)
        # 素の 4xx,5xx が残っていると、その場でオプションが切れてしまう
        self.assertNotIn("reconnect_on_http_error=4xx,5xx", value)

    def test_apply_to_player_sets_resilience_options(self):
        player = FakePlayer()
        stream = nico_stream.StreamInfo(
            video_url="https://example.com/v.m3u8",
            audio_url="https://example.com/a.m3u8",
        )
        ok = nico_stream.apply_to_player(player, stream)
        self.assertTrue(ok)
        self.assertEqual(player["stream-lavf-o"], nico_stream.STREAM_LAVF_RECONNECT)
        self.assertGreaterEqual(int(player["cache-secs"]), 30)
        self.assertGreaterEqual(float(player["demuxer-readahead-secs"]), 30)
        self.assertEqual(player["demuxer-max-bytes"],
                         nico_stream.STREAM_DEMUXER_MAX_BYTES)
        # 音声の分離指定はこれまでどおり
        self.assertEqual(player["audio-files"], [stream.audio_url])

    def test_failed_option_does_not_break_the_rest(self):
        """古い libmpv で 1 つ設定できなくても、他の設定と再生は続ける"""

        class PickyPlayer(dict):
            def _set_property(self, name, value):
                if name == "cache-secs":
                    raise RuntimeError("unknown property")
                super().__setitem__(name, value)

        logs = []
        stream = nico_stream.StreamInfo(video_url="https://example.com/v.m3u8")
        ok = nico_stream.apply_to_player(PickyPlayer(), stream, log=logs.append)
        self.assertTrue(ok)  # 音声なしの指定は成功し、失敗した項目だけログに残る
        self.assertTrue(any("cache-secs" in m for m in logs))

    def test_player_init_leaves_reconnect_to_per_play(self):
        """mpv 初期化オプションには入れない（起動失敗のリスクを避ける）"""
        src = _src()
        kwargs = _block(src, "mpv_kwargs = {", "self.player = create_mpv_player(")
        self.assertNotIn("stream_lavf_o", kwargs)
        self.assertIn("nico_stream.STREAM_DEMUXER_MAX_BYTES", kwargs)
        self.assertIn("demuxer_lavf_o", kwargs)

    def test_play_stream_applies_options_before_play(self):
        src = _src()
        block = _block(src, "def _play_stream", "def _select_embedded_sub")
        self.assertLess(block.index("nico_stream.apply_to_player"),
                        block.index("self.player.play(source.video_url)"))


class AudioDryWatchdogTest(unittest.TestCase):
    """映像は進むのに音声キャッシュだけ尽きるケースの判定"""

    NOW = 100.0
    POS = 30.0

    def _act(self, **kwargs):
        params = dict(now=self.NOW, pos=self.POS, since=self.NOW - 1.3,
                      video_dur=5.0, audio_dur=0.1, retry_count=0,
                      last_resume_at=None, last_resume_pos=None)
        params.update(kwargs)
        return sys.modules["nico_player"].audio_dry_action(**params)

    @classmethod
    def setUpClass(cls):
        # nico_player は Qt / mpv を読み込むので、動く環境でだけ検査する
        import types
        from unittest import mock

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
            import nico_player  # noqa: F401
        except Exception:
            raise unittest.SkipTest("nico_player を読み込めない環境")

    def test_audio_ok_is_cleared(self):
        self.assertEqual(self._act(audio_dur=2.0), "clear")
        # 映像キャッシュが少ないときは音声枯渇と判断しない
        self.assertEqual(self._act(video_dur=1.0), "clear")

    def test_waits_before_resuming(self):
        self.assertEqual(self._act(since=None), "watch")
        self.assertEqual(self._act(since=self.NOW - 0.5), "watch")

    def test_resumes_once_the_state_continues(self):
        self.assertEqual(self._act(), "resume")

    def test_same_position_is_cooled_down(self):
        """同じ位置で復帰を繰り返さない（無限ループ防止）"""
        self.assertEqual(
            self._act(last_resume_at=self.NOW - 2.0, last_resume_pos=self.POS + 0.3),
            "cool")
        # 十分に時間が経っていれば、また復帰してよい
        self.assertEqual(
            self._act(last_resume_at=self.NOW - 9.0, last_resume_pos=self.POS),
            "resume")
        # 位置が進んでいればクールダウンしない
        self.assertEqual(
            self._act(last_resume_at=self.NOW - 2.0, last_resume_pos=self.POS - 10.0),
            "resume")

    def test_gives_up_at_retry_limit(self):
        module = sys.modules["nico_player"]
        self.assertEqual(self._act(retry_count=module.AUDIO_DRY_MAX_RETRY), "giveup")

    def test_thresholds_are_earlier_and_more_generous(self):
        module = sys.modules["nico_player"]
        # 従来（映像5秒/2秒待ち/3回）より早く拾い、復帰回数にも余裕を持たせる
        self.assertLess(module.AUDIO_DRY_WAIT, 2.0)
        self.assertLessEqual(module.AUDIO_DRY_VIDEO_MIN, 2.0)
        self.assertGreaterEqual(module.AUDIO_DRY_MAX_RETRY, 5)
        self.assertGreater(module.AUDIO_DRY_COOLDOWN, 0)

    def test_sync_tick_uses_the_watchdog(self):
        src = _src()
        block = _block(src, "音声ストリームだけ枯渇するケース", "self.panel.highlight_comment_at(pos)")
        self.assertIn("audio_dry_action(", block)
        self.assertIn("self._audio_resume_pos = pos", block)
        self.assertIn("AUDIO_DRY_MAX_RETRY", block)
        # 終端で音声キャッシュが 0 になるのは正常なので判定しない
        self.assertIn("near_end", block)


if __name__ == "__main__":
    unittest.main()
