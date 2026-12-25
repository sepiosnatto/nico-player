"""通常再生のストリーム解決（yt_dlp → mpv）のテスト

実行:
    python -m unittest discover -s tests -t . -v

nico_stream.py は Qt / mpv に依存しないので、単一ストリーム・分離ストリーム
（ニコ動の domand 形式）・HTTP ヘッダ / Cookie の引き継ぎ・外部 yt-dlp への
フォールバックは、どこでもそのまま動かして確かめられる。本体（nico_player）
とのつなぎ込みは、読み込める環境では実際のメソッドを、読み込めない環境では
ソースを読んで確かめる。
"""

import json
import os
import sys
import time
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_stream  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) TestPlayer/1.0"

# 実際のニコ動（domand）が返す形: トップレベルの url は None で、
# requested_formats に映像と音声が分かれて入り、ヘッダは各 format 側にある。
NICO_SEPARATE = {
    "id": "sm9",
    "title": "テスト動画",
    "url": None,
    "requested_formats": [
        {
            "format_id": "video-h264-360p-1",
            "url": "https://delivery.domand.nicovideo.jp/playlists/media/video-h264-360p",
            "manifest_url": "https://delivery.domand.nicovideo.jp/playlists/variants/abc",
            "vcodec": "avc1.4d401e",
            "acodec": "none",
            "http_headers": {"User-Agent": UA, "Accept": "*/*"},
        },
        {
            "format_id": "audio-aac-128kbps",
            "url": "https://delivery.domand.nicovideo.jp/playlists/media/audio-aac-128kbps",
            "manifest_url": "https://delivery.domand.nicovideo.jp/playlists/variants/abc",
            "vcodec": "none",
            "acodec": "aac",
            "http_headers": {
                "User-Agent": UA,
                "Referer": "https://www.nicovideo.jp/watch/sm9",
            },
        },
    ],
}


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


class FakePlayer(dict):
    """python-mpv の player を辞書として真似る"""


class SetPropertyPlayer:
    """``_set_property`` を持つ実装（python-mpv と同じ経路）"""

    def __init__(self):
        self.props = {}
        self.via = []

    def _set_property(self, name, value):
        self.props[name] = value
        self.via.append(name)


class StreamInfoFromInfoTest(unittest.TestCase):
    def test_single_stream(self):
        info = {
            "url": "https://example.com/video.m3u8",
            "title": "単一",
            "http_headers": {"User-Agent": UA, "Referer": "https://www.nicovideo.jp/"},
        }
        stream = nico_stream.stream_info_from_info(info)
        self.assertEqual(stream.video_url, "https://example.com/video.m3u8")
        self.assertIsNone(stream.audio_url)
        self.assertFalse(stream.has_audio)
        self.assertEqual(stream.title, "単一")
        self.assertEqual(stream.http_headers["User-Agent"], UA)

    def test_separate_streams_like_nicovideo(self):
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        self.assertIn("video-h264-360p", stream.video_url)
        self.assertIn("audio-aac-128kbps", stream.audio_url)
        self.assertTrue(stream.has_audio)
        self.assertEqual(stream.title, "テスト動画")

    def test_video_and_audio_are_not_swapped(self):
        # 音声が先に並んでいても、映像を video_url に取る
        info = {
            "requested_formats": [
                {"url": "https://example.com/a.m3u8", "vcodec": "none", "acodec": "aac"},
                {"url": "https://example.com/v.m3u8", "vcodec": "avc1", "acodec": "none"},
            ]
        }
        stream = nico_stream.stream_info_from_info(info)
        self.assertEqual(stream.video_url, "https://example.com/v.m3u8")
        self.assertEqual(stream.audio_url, "https://example.com/a.m3u8")

    def test_muxed_requested_format_has_no_audio_track(self):
        info = {
            "requested_formats": [
                {"url": "https://example.com/both.mp4", "vcodec": "avc1", "acodec": "aac"},
            ]
        }
        stream = nico_stream.stream_info_from_info(info)
        self.assertEqual(stream.video_url, "https://example.com/both.mp4")
        self.assertIsNone(stream.audio_url)

    def test_manifest_url_is_used_when_url_missing(self):
        info = {"requested_formats": [
            {"manifest_url": "https://example.com/master.m3u8", "vcodec": "avc1", "acodec": "none"},
        ]}
        stream = nico_stream.stream_info_from_info(info)
        self.assertEqual(stream.video_url, "https://example.com/master.m3u8")

    def test_no_url_raises(self):
        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.stream_info_from_info({"title": "url 無し", "format": "none"})
        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.stream_info_from_info(None)

    def test_headers_are_merged_without_duplicates(self):
        info = dict(NICO_SEPARATE)
        info["http_headers"] = {"Accept-Language": "ja", "User-Agent": "top-level"}
        stream = nico_stream.stream_info_from_info(info)
        # 映像側の User-Agent が先勝ち、無い項目は音声 / トップから補う
        self.assertEqual(stream.http_headers["User-Agent"], UA)
        self.assertEqual(stream.http_headers["Referer"],
                         "https://www.nicovideo.jp/watch/sm9")
        self.assertEqual(stream.http_headers["Accept-Language"], "ja")
        lowered = [k.lower() for k in stream.http_headers]
        self.assertEqual(lowered.count("user-agent"), 1)


class CookieHeaderTest(unittest.TestCase):
    """yt-dlp の cookies は Set-Cookie 風なので Cookie ヘッダ用に直す"""

    def test_attributes_are_dropped(self):
        raw = ("nicosid=1796152801.1711358728; Domain=.nicovideo.jp; Path=/; "
               "Expires=2111512826; domand_bid=abc123; Domain=.nicovideo.jp; "
               "Path=/; Secure; SameSite=None")
        value = nico_stream.cookie_header_value(raw)
        self.assertEqual(value, "nicosid=1796152801.1711358728; domand_bid=abc123")

    def test_quoted_value_is_unquoted(self):
        self.assertEqual(nico_stream.cookie_header_value('a="b c"'), "a=b c")

    def test_empty(self):
        self.assertEqual(nico_stream.cookie_header_value(None), "")
        self.assertEqual(nico_stream.cookie_header_value(""), "")


class ApplyToPlayerTest(unittest.TestCase):
    def test_separate_audio_is_set_on_audio_files(self):
        player = FakePlayer()
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        ok = nico_stream.apply_to_player(player, stream)
        self.assertTrue(ok)
        self.assertEqual(player["audio-files"], [stream.audio_url])

    def test_single_stream_clears_audio_files(self):
        player = FakePlayer()
        player["audio-files"] = ["https://example.com/old-audio.m3u8"]
        stream = nico_stream.stream_info_from_info({"url": "https://example.com/v.m3u8"})
        nico_stream.apply_to_player(player, stream)
        self.assertEqual(player["audio-files"], [])

    def test_headers_go_to_mpv_properties(self):
        player = FakePlayer()
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        nico_stream.apply_to_player(player, stream)
        self.assertEqual(player["user-agent"], UA)
        self.assertEqual(player["referrer"], "https://www.nicovideo.jp/watch/sm9")
        fields = player["http-header-fields"]
        self.assertIn("Accept: */*", fields)
        self.assertFalse(any(f.lower().startswith("user-agent:") for f in fields))
        self.assertFalse(any(f.lower().startswith("referer:") for f in fields))

    def test_cookies_string_becomes_clean_cookie_header(self):
        player = FakePlayer()
        info = dict(NICO_SEPARATE)
        info["cookies"] = "nicosid=123; Domain=.nicovideo.jp; Path=/; domand_bid=abc"
        stream = nico_stream.stream_info_from_info(info)
        nico_stream.apply_to_player(player, stream)
        cookies = [f for f in player["http-header-fields"] if f.startswith("Cookie:")]
        self.assertEqual(cookies, ["Cookie: nicosid=123; domand_bid=abc"])

    def test_empty_headers_are_cleared(self):
        player = FakePlayer()
        player["user-agent"] = "old"
        player["http-header-fields"] = ["Cookie: old"]
        stream = nico_stream.stream_info_from_info({"url": "https://example.com/v.m3u8"})
        nico_stream.apply_to_player(player, stream)
        self.assertEqual(player["user-agent"], "")
        self.assertEqual(player["http-header-fields"], [])

    def test_uses_set_property_when_available(self):
        player = SetPropertyPlayer()
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        nico_stream.apply_to_player(player, stream)
        self.assertIn("audio-files", player.via)
        self.assertIn("http-header-fields", player.via)

    def test_broken_player_does_not_raise(self):
        class Broken:
            def __setitem__(self, key, value):
                raise RuntimeError("mpv is gone")

        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        # command() も無い → すべて失敗するが例外は出さない
        self.assertFalse(nico_stream.apply_to_player(Broken(), stream))


class ResolveStreamTest(unittest.TestCase):
    def test_options_and_result(self):
        calls = {}

        class FakeYDL:
            def __init__(self, opts):
                calls["opts"] = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                calls["url"] = url
                calls["download"] = download
                return NICO_SEPARATE

        stream = nico_stream.resolve_stream(
            "https://www.nicovideo.jp/watch/sm9", ydl_factory=FakeYDL
        )
        self.assertEqual(calls["url"], "https://www.nicovideo.jp/watch/sm9")
        self.assertFalse(calls["download"])
        self.assertEqual(calls["opts"]["format"], "bestvideo+bestaudio/best")
        self.assertTrue(calls["opts"]["quiet"])
        self.assertTrue(calls["opts"]["no_warnings"])
        self.assertTrue(calls["opts"]["noplaylist"])
        self.assertNotIn("cookiefile", calls["opts"])
        self.assertTrue(stream.has_audio)

    def test_existing_cookiefile_is_passed(self):
        calls = {}

        class FakeYDL:
            def __init__(self, opts):
                calls["opts"] = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {"url": "https://example.com/v.m3u8"}

        cookiefile = os.path.join(REPO_DIR, "tests", "_cookies_for_test.txt")
        with mock.patch.object(nico_stream.os.path, "exists", return_value=True):
            nico_stream.resolve_stream(
                "https://www.nicovideo.jp/watch/sm9",
                cookiefile=cookiefile, ydl_factory=FakeYDL,
            )
        self.assertEqual(calls["opts"]["cookiefile"], cookiefile)

    def test_failure_is_wrapped(self):
        class FailingYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                raise RuntimeError("ERROR: この動画は削除されました")

        with self.assertRaises(nico_stream.StreamResolveError) as ctx:
            nico_stream.resolve_stream("https://www.nicovideo.jp/watch/sm0",
                                       ydl_factory=FailingYDL)
        self.assertIn("削除されました", str(ctx.exception))

    def test_empty_url(self):
        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.resolve_stream("", ydl_factory=mock.Mock)


class FormatStreamErrorMessageTest(unittest.TestCase):
    """ストリーム解決エラーの生文字列を、分かりやすい日本語に整形する"""

    def test_no_video_formats_found_shows_drm_guidance(self):
        raw = (
            "ERROR: [niconico] so47059463: No video formats found!; "
            "please report this issue on https://github.com/yt-dlp/yt-dlp/issues?"
        )
        msg = nico_stream.format_stream_error_message(raw)
        self.assertIn("この動画は再生できませんでした。", msg)
        self.assertIn("DRM", msg)
        self.assertIn("著作権保護", msg)
        self.assertIn("視聴権限", msg)
        self.assertIn("公式チャンネル動画", msg)
        self.assertIn("ブラウザでニコニコ動画を開いて再生してください。", msg)
        # 英語の生エラーや issue 投稿リンクはそのまま見せない
        self.assertNotIn("No video formats found", msg)
        self.assertNotIn("github.com/yt-dlp", msg)

    def test_no_video_formats_found_is_case_insensitive(self):
        msg = nico_stream.format_stream_error_message("ERROR: no VIDEO formats FOUND!")
        self.assertIn("DRM", msg)
        self.assertIn("再生できませんでした", msg)

    def test_no_video_formats_found_inside_combined_error(self):
        # yt_dlp → 外部 yt-dlp.exe の再試行で連結されたエラーでも判定できる
        raw = (
            "ERROR: [niconico] so47059463: No video formats found! / "
            "yt-dlp での取得に失敗しました: ERROR: [niconico] so47059463: No video formats found!"
        )
        msg = nico_stream.format_stream_error_message(raw)
        self.assertIn("DRM", msg)
        self.assertNotIn("yt-dlp での取得に失敗しました", msg)

    def test_channel_members_only(self):
        msg = nico_stream.format_stream_error_message(
            "ERROR: [niconico] so123: Channel members only")
        self.assertIn("チャンネル会員限定", msg)
        self.assertIn("チャンネルに加入しているアカウント", msg)
        self.assertNotIn("Channel members only", msg)

    def test_ppv_video(self):
        msg = nico_stream.format_stream_error_message(
            "ERROR: [niconico] so123: PPV video, payment information required")
        self.assertIn("有料（PPV）動画", msg)
        self.assertNotIn("payment information", msg)

    def test_premium_members_only(self):
        msg = nico_stream.format_stream_error_message(
            "ERROR: [niconico] so123: Premium members only")
        self.assertIn("プレミアム会員限定", msg)
        self.assertNotIn("Premium members only", msg)

    def test_geo_restriction(self):
        msg = nico_stream.format_stream_error_message(
            "ERROR: [niconico] so123: This video is not available from your location due to geo restriction")
        self.assertIn("地域制限", msg)
        self.assertNotIn("geo restriction", msg)

    def test_unknown_error_keeps_generic_guidance_and_detail(self):
        msg = nico_stream.format_stream_error_message("ERROR: 削除されました")
        self.assertIn("動画の読み込みに失敗しました。", msg)
        self.assertIn("ログイン状態やネットワークを確認して", msg)
        self.assertIn("詳細: ERROR: 削除されました", msg)

    def test_empty_message_is_handled(self):
        for raw in ("", None):
            msg = nico_stream.format_stream_error_message(raw)
            self.assertIn("動画の読み込みに失敗しました。", msg)
            self.assertIn("詳細:", msg)


class ExternalYtdlpTest(unittest.TestCase):
    def test_find_uses_which_first(self):
        path = nico_stream.find_external_ytdlp(
            which=lambda name: "/usr/local/bin/yt-dlp", isfile=lambda p: True
        )
        self.assertEqual(path, "/usr/local/bin/yt-dlp")

    def test_find_returns_none_when_missing(self):
        self.assertIsNone(nico_stream.find_external_ytdlp(
            which=lambda name: None, isfile=lambda p: False
        ))

    def test_resolve_with_exe_parses_json(self):
        captured = {}

        def runner(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(NICO_SEPARATE),
                                         stderr="")

        stream = nico_stream.resolve_stream_with_exe(
            "/usr/local/bin/yt-dlp", "https://www.nicovideo.jp/watch/sm9", runner=runner
        )
        self.assertIn("-J", captured["cmd"])
        self.assertIn("--no-playlist", captured["cmd"])
        self.assertEqual(captured["cmd"][-2:],
                         ["--", "https://www.nicovideo.jp/watch/sm9"])
        self.assertTrue(stream.has_audio)

    def test_resolve_with_exe_failure(self):
        def runner(cmd, **kwargs):
            return types.SimpleNamespace(returncode=1, stdout="",
                                         stderr="ERROR: ログインが必要です")

        with self.assertRaises(nico_stream.StreamResolveError) as ctx:
            nico_stream.resolve_stream_with_exe(
                "/usr/local/bin/yt-dlp", "https://www.nicovideo.jp/watch/sm9", runner=runner
            )
        self.assertIn("ログインが必要です", str(ctx.exception))

    def test_resolve_with_exe_bad_json(self):
        def runner(cmd, **kwargs):
            return types.SimpleNamespace(returncode=0, stdout="not json", stderr="")

        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.resolve_stream_with_exe(
                "/usr/local/bin/yt-dlp", "https://www.nicovideo.jp/watch/sm9", runner=runner
            )

    def test_resolve_with_exe_requires_path(self):
        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.resolve_stream_with_exe("", "https://www.nicovideo.jp/watch/sm9")


class TokenTest(unittest.TestCase):
    def test_is_latest(self):
        self.assertTrue(nico_stream.is_latest(3, 3))
        self.assertFalse(nico_stream.is_latest(2, 3))
        self.assertFalse(nico_stream.is_latest(4, 3))

    def test_player_guards_with_token(self):
        src = _src()
        ready = _block(src, "def on_stream_ready", "def on_stream_failed")
        failed = _block(src, "def on_stream_failed", "def _play_stream")
        self.assertIn("if not self._stream_token_ok(token):", ready)
        self.assertIn("if not self._stream_token_ok(token):", failed)
        self.assertLess(ready.index("_stream_token_ok"),
                        ready.index("_resolved_stream = stream"))
        self.assertIn("def _stream_token_ok", src)
        self.assertIn("nico_stream.is_latest(token, self._stream_resolve_token)", src)

    def test_load_video_invalidates_previous_resolution(self):
        block = _block(_src(), "def load_video", "def _on_mpv_log")
        self.assertIn("self._stream_resolve_token += 1", block)
        self.assertIn("self._resolved_stream = None", block)


class PlayerWiringTest(unittest.TestCase):
    """本体が yt_dlp（Python）経由で再生するようになっている"""

    def setUp(self):
        self.src = _src()

    def test_mpv_ytdl_hook_is_disabled(self):
        kwargs = _block(self.src, "mpv_kwargs = {", "self.player = create_mpv_player(")
        self.assertIn('"ytdl": False', kwargs)
        # 外部 yt-dlp.exe を mpv に教える従来の指定は残っていない
        self.assertNotIn("ytdl_hook-ytdl_path", self.src)

    def test_load_video_requests_stream(self):
        block = _block(self.src, "def on_video_loaded", "def on_error")
        self.assertIn("self._request_stream(url, start=0.0)", block)
        self.assertNotIn("self.player.play(url)", block)

    def test_play_uses_resolved_stream_url(self):
        block = _block(self.src, "def _play_stream", "def _select_embedded_sub")
        # HLS はローカル中継を経由するが、中継できないときは解決済み URL をそのまま使う
        self.assertIn("proxy_hook = getattr(self, \"_proxied_stream\", None)", block)
        self.assertIn("nico_stream.apply_to_player(self.player, source, log=_log)", block)
        self.assertIn("self.player.play(source.video_url)", block)

    def test_resume_reuses_or_re_resolves(self):
        block = _block(self.src, "def _resume_at", "    # --- 通常再生のストリーム解決")
        self.assertIn("nico_stream.STREAM_URL_TTL_SECONDS", block)
        self.assertIn("self._play_stream(stream, start=sec)", block)
        self.assertIn("self._request_stream(self.current_url, start=sec, show_status=False)", block)
        # 監視 URL（watch URL）をそのまま mpv に渡さない
        self.assertNotIn("player.play(self.current_url", self.src)

    def test_ytdl_options_use_absolute_cookie_path(self):
        block = _block(self.src, "def _apply_mpv_ytdl_options", "def refresh_login_status")
        self.assertIn("cookies={nico_api.COOKIES_TXT_PATH}", block)
        self.assertNotIn("nico_cookies.txt", block)

    def test_status_is_shown_while_resolving(self):
        block = _block(self.src, "def _request_stream", "def on_stream_ready")
        self.assertIn("self._set_stream_status(\"動画を読み込み中...\")", block)
        self.assertIn("threading.Thread(target=worker, daemon=True).start()", block)
        self.assertIn("self.signals.stream_ready.emit(token, stream)", block)
        self.assertIn("self.signals.stream_failed.emit(token", block)


def _import_window():
    """mpv / yt_dlp / PySide6 が無い環境では None を返す"""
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


class PlayStreamRuntimeTest(unittest.TestCase):
    """解決した StreamInfo を mpv に渡す部分を、偽の player で確かめる"""

    def setUp(self):
        self.window_cls = _import_window()
        if self.window_cls is None:
            self.skipTest("nico_player を読み込めない環境（Qt / mpv 無し）")

    class _Player(FakePlayer):
        def __init__(self):
            super().__init__()
            self.played = None
            self.pause = True

        def play(self, url):
            self.played = url

    def test_play_stream_applies_audio_and_headers(self):
        host = types.SimpleNamespace(player=self._Player(),
                                     _select_embedded_sub=mock.Mock())
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        self.window_cls._play_stream(host, stream)
        self.assertEqual(host.player.played, stream.video_url)
        self.assertEqual(host.player["audio-files"], [stream.audio_url])
        self.assertEqual(host.player["user-agent"], UA)
        self.assertEqual(host.player["start"], "none")
        self.assertFalse(host.player.pause)
        host._select_embedded_sub.assert_called_once()

    def test_resume_play_sets_start_and_skips_sub_selection(self):
        host = types.SimpleNamespace(player=self._Player(),
                                     _select_embedded_sub=mock.Mock())
        stream = nico_stream.stream_info_from_info(NICO_SEPARATE)
        self.window_cls._play_stream(host, stream, start=42.5)
        self.assertEqual(host.player["start"], "42.50")
        host._select_embedded_sub.assert_not_called()


class StreamHandlerRuntimeTest(unittest.TestCase):
    """結果の破棄と再生開始を、偽の self で実際に動かして確かめる"""

    def setUp(self):
        self.window_cls = _import_window()
        if self.window_cls is None:
            self.skipTest("nico_player を読み込めない環境（Qt / mpv 無し）")
        self.stream = nico_stream.StreamInfo(video_url="https://example.com/v.m3u8")

    def _host(self, token):
        host = types.SimpleNamespace(
            _stream_resolve_token=token,
            _resolved_stream=None,
            _resolved_stream_at=0.0,
            _pending_stream_start=0.0,
            signals=mock.Mock(),
        )
        host._stream_token_ok = lambda t: nico_stream.is_latest(
            t, host._stream_resolve_token)
        return host

    def test_stale_result_is_discarded(self):
        host = self._host(token=5)
        host._play_stream = mock.Mock()
        host._set_stream_status = mock.Mock()
        self.window_cls.on_stream_ready(host, 4, self.stream)
        host._play_stream.assert_not_called()
        self.assertIsNone(host._resolved_stream)

    def test_latest_result_plays(self):
        host = self._host(token=5)
        host._pending_stream_start = 12.0
        host._play_stream = mock.Mock()
        host._start_resume_seek_worker = mock.Mock()
        host._set_stream_status = mock.Mock()
        self.window_cls.on_stream_ready(host, 5, self.stream)
        host._play_stream.assert_called_once_with(self.stream, start=12.0)
        host._start_resume_seek_worker.assert_called_once_with(12.0)
        self.assertIs(host._resolved_stream, self.stream)

    def test_failure_while_resuming_is_quiet(self):
        host = self._host(token=2)
        host._pending_stream_start = 30.0
        host._set_stream_status = mock.Mock()
        self.window_cls.on_stream_failed(host, 2, "ERROR")
        host.signals.error.emit.assert_not_called()

    def test_failure_shows_error_at_first_play(self):
        host = self._host(token=2)
        host._pending_stream_start = 0.0
        host._set_stream_status = mock.Mock()
        self.window_cls.on_stream_failed(host, 2, "ERROR: 削除されました")
        host.signals.error.emit.assert_called_once()
        self.assertIn("削除されました", host.signals.error.emit.call_args[0][0])

    def test_failure_shows_japanese_message_for_no_formats(self):
        host = self._host(token=2)
        host._pending_stream_start = 0.0
        host._set_stream_status = mock.Mock()
        raw = (
            "ERROR: [niconico] so47059463: No video formats found!; "
            "please report this issue on https://github.com/yt-dlp/yt-dlp/issues?"
        )
        self.window_cls.on_stream_failed(host, 2, raw)
        host.signals.error.emit.assert_called_once()
        emitted = host.signals.error.emit.call_args[0][0]
        self.assertIn("この動画は再生できませんでした。", emitted)
        self.assertIn("DRM", emitted)
        self.assertNotIn("No video formats found", emitted)
        self.assertNotIn("github.com/yt-dlp", emitted)

    def test_request_stream_emits_ready_with_token(self):
        host = self._host(token=0)
        host._set_stream_status = mock.Mock()
        fake = nico_stream.StreamInfo(video_url="https://example.com/v.m3u8")
        with mock.patch.object(nico_stream, "resolve_stream", return_value=fake):
            self.window_cls._request_stream(host, "https://www.nicovideo.jp/watch/sm9")
            for _ in range(200):
                if host.signals.stream_ready.emit.called:
                    break
                time.sleep(0.01)
        host.signals.stream_ready.emit.assert_called_once_with(1, fake)


if __name__ == "__main__":
    unittest.main()


class DomandDirectResolveTest(unittest.TestCase):
    """会員限定・購入者限定動画向け domand 直接解決のテスト"""

    MASTER = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-aac-128kbps",NAME="Main Audio",'
        'URI="https://delivery.example/audio-aac-128kbps.m3u8?sig=a"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio-aac-64kbps",NAME="Main Audio",'
        'URI="https://delivery.example/audio-aac-64kbps.m3u8?sig=b"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,AUDIO="audio-aac-128kbps"\n'
        "https://delivery.example/playlists/media/video-h264-720p.m3u8?sig=c\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=400000,AUDIO="audio-aac-128kbps"\n'
        "https://delivery.example/playlists/media/video-h264-360p.m3u8?sig=d\n"
    )
    VIDEOS = [
        {"id": "video-h264-360p", "isAvailable": True, "qualityLevel": 1},
        {"id": "video-h264-720p", "isAvailable": True, "qualityLevel": 3},
        {"id": "video-h264-1080p", "isAvailable": False, "qualityLevel": 5},
    ]
    AUDIOS = [
        {"id": "audio-aac-64kbps", "isAvailable": True, "qualityLevel": 0},
        {"id": "audio-aac-128kbps", "isAvailable": True, "qualityLevel": 1},
    ]

    def test_parse_master_picks_best_available(self):
        v, a = nico_stream.parse_domand_master_playlist(
            self.MASTER, self.VIDEOS, self.AUDIOS)
        self.assertIn("video-h264-720p", v)
        self.assertIn("audio-aac-128kbps", a)

    def test_resolve_domand_with_fake_session(self):
        import tempfile

        class FakeCookies(list):
            def set(self, name, value, domain=None, path="/"):
                self.append(types.SimpleNamespace(name=name, value=value,
                                                  domain=domain or ""))

        class FakeRes:
            def __init__(self, payload=None, text="", status_code=200):
                self._payload = payload or {}
                self.text = text
                self.status_code = status_code

            def json(self):
                return self._payload

            def raise_for_status(self):
                pass

        class FakeSession:
            def __init__(self):
                self.cookies = FakeCookies()
                self.calls = []

            def get(self, url, headers=None, params=None, timeout=None):
                self.calls.append(("GET", url))
                if "api/watch" in url:
                    return FakeRes({"meta": {"status": 200}, "data": {
                        "media": {"domand": {
                            "videos": DomandDirectResolveTest.VIDEOS,
                            "audios": DomandDirectResolveTest.AUDIOS,
                            "accessRightKey": "KEY",
                        }},
                        "client": {"watchTrackId": "TRACK"},
                        "video": {"title": "会員限定"},
                    }})
                return FakeRes(text=DomandDirectResolveTest.MASTER)

            def post(self, url, headers=None, params=None, data=None, timeout=None):
                self.calls.append(("POST", url))
                self.cookies.set("domand_bid", "BID", domain=".nicovideo.jp")
                return FakeRes({"data": {"contentUrl": "https://delivery.example/master.m3u8"}},
                               status_code=201)

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(".nicovideo.jp\tTRUE\t/\tTRUE\t1830714174\tuser_session\tSECRET\n")
            cookiefile = f.name
        try:
            stream = nico_stream.resolve_stream_domand(
                "https://www.nicovideo.jp/watch/so47059463",
                cookiefile=cookiefile, session_factory=FakeSession)
        finally:
            os.unlink(cookiefile)
        self.assertIn("video-h264-720p", stream.video_url)
        self.assertIn("audio-aac-128kbps", stream.audio_url)
        self.assertIn("domand_bid=BID", stream.cookies)
        self.assertEqual(stream.title, "会員限定")

    def test_resolve_domand_no_media_raises(self):
        class FakeCookies(list):
            def set(self, name, value, domain=None, path="/"):
                pass

        class FakeSession:
            cookies = FakeCookies()

            def get(self, url, headers=None, params=None, timeout=None):
                return types.SimpleNamespace(
                    json=lambda: {"meta": {"status": 200, "errorCode": "FORBIDDEN"},
                                  "data": {"reasonCode": "PPV_VIDEO", "media": None}},
                    text="", status_code=200)

        with self.assertRaises(nico_stream.StreamResolveError):
            nico_stream.resolve_stream_domand(
                "https://www.nicovideo.jp/watch/so1",
                session_factory=FakeSession)


class DanimeLinkedVideoTest(unittest.TestCase):
    def test_find_linked_video_when_member(self):
        class FakeRes:
            def json(self):
                return {"meta": {"status": 200}, "data": {"items": [{
                    "channel": {"id": 2632720, "screenName": "danime"},
                    "isChannelMember": True,
                    "linkedVideoId": "so47055601",
                }]}}

        class FakeSession:
            def get(self, url, headers=None, params=None, timeout=None):
                assert "channelVideoDAnimeLinks" in url
                assert params == {"videoId": "so47059463"}
                return FakeRes()

        self.assertEqual(
            nico_stream._find_danime_linked_video(
                FakeSession(), "so47059463", {}),
            "so47055601")

    def test_find_linked_video_when_not_member(self):
        class FakeRes:
            def json(self):
                return {"data": {"items": [{
                    "isChannelMember": False,
                    "linkedVideoId": "so47055601",
                }]}}

        class FakeSession:
            def get(self, url, headers=None, params=None, timeout=None):
                return FakeRes()

        self.assertEqual(
            nico_stream._find_danime_linked_video(
                FakeSession(), "so47059463", {}), "")
