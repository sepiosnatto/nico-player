"""Cookie 送信範囲の是正と終了処理・細かい穴のテスト

実行:
    python -m unittest discover -s tests -t . -v
"""

import ast
import os
import re
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_api  # noqa: E402
import nico_hls_proxy  # noqa: E402
import nico_stream  # noqa: E402


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _panel_helpers():
    """nico_panel から純粋関数だけを取り出して実行する（Qt 不要）"""
    tree = ast.parse(_src("nico_panel.py"))
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef)
             and n.name in ("sanitize_desc_html", "desc_link_action")]
    ns = {"re": re, "nico_api": nico_api}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "nico_panel.py", "exec"), ns)
    return ns


class HostMatchesDomainTest(unittest.TestCase):
    def test_boundary_match(self):
        for mod in (nico_api, nico_stream, nico_hls_proxy):
            self.assertTrue(mod.host_matches_domain("nicovideo.jp", "nicovideo.jp"))
            self.assertTrue(mod.host_matches_domain("www.nicovideo.jp", "nicovideo.jp"))
            self.assertTrue(mod.host_matches_domain(".nicovideo.jp", "nicovideo.jp"))
            self.assertTrue(mod.host_matches_domain("delivery.domand.nicovideo.jp",
                                                    "nicovideo.jp"))
            # 偽ドメインは通さない
            self.assertFalse(mod.host_matches_domain("nicovideo.jp.evil.example",
                                                     "nicovideo.jp"))
            self.assertFalse(mod.host_matches_domain("evilnicovideo.jp", "nicovideo.jp"))
            self.assertFalse(mod.host_matches_domain("nicovideo.jp@evil.example",
                                                     "nicovideo.jp"))
            self.assertFalse(mod.host_matches_domain("", "nicovideo.jp"))

    def test_url_allows_cookies(self):
        self.assertTrue(nico_stream.url_allows_cookies(
            "https://delivery.domand.nicovideo.jp/v.m3u8"))
        self.assertTrue(nico_hls_proxy.url_allows_cookies(
            "https://nicovideo.cdn.nimg.jp/x.mp4"))
        self.assertFalse(nico_stream.url_allows_cookies(
            "https://nicovideo.jp.evil.example/v.m3u8"))
        self.assertFalse(nico_hls_proxy.url_allows_cookies("https://example.com/x"))


class ProxyCookieGateTest(unittest.TestCase):
    def test_headers_for_url_strips_cookie_for_external_host(self):
        headers = {"Cookie": "user_session=secret", "User-Agent": "ua",
                   "Referer": "https://www.nicovideo.jp/watch/sm9"}
        out = nico_hls_proxy.headers_for_url("https://cdn.example.invalid/seg.mp4",
                                             headers)
        self.assertNotIn("Cookie", out)
        self.assertEqual(out["User-Agent"], "ua")
        # 元の辞書は壊さない
        self.assertIn("Cookie", headers)

    def test_headers_for_url_keeps_cookie_for_nico_host(self):
        headers = {"cookie": "domand_bid=x"}
        out = nico_hls_proxy.headers_for_url(
            "https://delivery.domand.nicovideo.jp/seg.mp4", headers)
        self.assertEqual(out["cookie"], "domand_bid=x")

    def test_redirect_to_external_host_drops_cookie(self):
        handler = nico_hls_proxy._CookieSafeRedirectHandler()
        req = urllib.request.Request(
            "https://delivery.domand.nicovideo.jp/v.m3u8",
            headers={"Cookie": "user_session=secret", "User-Agent": "ua"})
        new_req = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://nicovideo.jp.evil.example/v.m3u8")
        self.assertIsNotNone(new_req)
        self.assertNotIn("Cookie", new_req.headers)
        self.assertEqual(new_req.headers.get("User-agent"), "ua")

    def test_redirect_within_nico_keeps_cookie(self):
        handler = nico_hls_proxy._CookieSafeRedirectHandler()
        req = urllib.request.Request(
            "https://www.nicovideo.jp/v.m3u8",
            headers={"Cookie": "user_session=secret"})
        new_req = handler.redirect_request(
            req, None, 302, "Found", {},
            "https://delivery.domand.nicovideo.jp/v.m3u8")
        self.assertEqual(new_req.headers.get("Cookie"), "user_session=secret")


class StreamCookieScopeTest(unittest.TestCase):
    def test_stream_info_drops_cookies_for_foreign_domain(self):
        info = {"url": "https://example.com/v.m3u8",
                "cookies": "user_session=secret; Domain=.evil.example; Path=/"}
        stream = nico_stream.stream_info_from_info(info)
        self.assertIsNone(stream.cookies)

    def test_stream_info_keeps_nico_cookies(self):
        info = {"url": "https://delivery.domand.nicovideo.jp/v.m3u8",
                "cookies": "domand_bid=x; Domain=.nicovideo.jp; Path=/"}
        stream = nico_stream.stream_info_from_info(info)
        self.assertIn("domand_bid=x", stream.cookies)

    def test_apply_to_player_only_sends_cookie_to_nico_hosts(self):
        class FakePlayer(dict):
            def command(self, *a):
                pass

        stream = nico_stream.StreamInfo(
            video_url="https://cdn.example.invalid/v.m3u8",
            cookies="user_session=secret")
        player = FakePlayer()
        nico_stream.apply_to_player(player, stream)
        fields = player.get("http-header-fields") or []
        self.assertFalse(any(f.lower().startswith("cookie:") for f in fields))

        stream2 = nico_stream.StreamInfo(
            video_url="https://delivery.domand.nicovideo.jp/v.m3u8",
            audio_url="https://cdn.example.invalid/a.m3u8",
            cookies="user_session=secret")
        player2 = FakePlayer()
        nico_stream.apply_to_player(player2, stream2)
        fields2 = player2.get("http-header-fields") or []
        self.assertFalse(any(f.lower().startswith("cookie:") for f in fields2))

        stream3 = nico_stream.StreamInfo(
            video_url="https://delivery.domand.nicovideo.jp/v.m3u8",
            cookies="domand_bid=x")
        player3 = FakePlayer()
        nico_stream.apply_to_player(player3, stream3)
        fields3 = player3.get("http-header-fields") or []
        self.assertTrue(any(f.startswith("Cookie: domand_bid=x") for f in fields3))

    def test_cookiefile_load_skips_foreign_domains(self):
        class FakeCookies:
            def __init__(self):
                self.items = []

            def set(self, name, value, domain=None, path=None):
                self.items.append((name, domain))

        class FakeSession:
            def __init__(self):
                self.cookies = FakeCookies()

        with tempfile.NamedTemporaryFile(
                "w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write(".nicovideo.jp\tTRUE\t/\tTRUE\t0\tuser_session\tabc\n")
            f.write(".nicovideo.jp.evil.example\tTRUE\t/\tTRUE\t0\tuser_session\txyz\n")
            path = f.name
        try:
            sess = FakeSession()
            has = nico_stream._load_cookiefile_into_session(sess, path)
        finally:
            os.unlink(path)
        self.assertTrue(has)
        self.assertEqual(sess.cookies.items, [("user_session", ".nicovideo.jp")])

    def test_save_netscape_cookies_skips_foreign_domains(self):
        cookies = [
            {"domain": ".nicovideo.jp", "path": "/", "name": "user_session",
             "value": "abc", "expires": 9999999999},
            {"domain": ".nicovideo.jp.evil.example", "path": "/",
             "name": "user_session", "value": "xyz", "expires": 9999999999},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "cookies.txt")
            nico_api.save_netscape_cookies(cookies, path=path)
            with open(path, encoding="utf-8") as f:
                text = f.read()
        self.assertIn("abc", text)
        self.assertNotIn("xyz", text)
        self.assertNotIn("evil", text)


class ResolveTimeoutTest(unittest.TestCase):
    def test_resolve_stream_times_out(self):
        class SlowYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                time.sleep(2)
                return {"url": "https://example.com/v.m3u8"}

        started = time.monotonic()
        with self.assertRaises(nico_stream.StreamResolveError) as ctx:
            nico_stream.resolve_stream(
                "https://www.nicovideo.jp/watch/sm9",
                ydl_factory=SlowYDL, timeout=0.2)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn("タイムアウト", str(ctx.exception))

    def test_resolve_stream_sets_socket_timeout(self):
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

        nico_stream.resolve_stream("https://www.nicovideo.jp/watch/sm9",
                                   ydl_factory=FakeYDL)
        self.assertEqual(calls["opts"]["socket_timeout"],
                         nico_stream.RESOLVE_SOCKET_TIMEOUT_SECONDS)

    def test_danime_link_depth_is_capped(self):
        class FakeResponse:
            status_code = 200
            text = ""

            def json(self):
                return {"meta": {"status": 200}, "data": {}}

        class FakeSession:
            cookies = []

            def get(self, *a, **k):
                return FakeResponse()

            def post(self, *a, **k):
                return FakeResponse()

        with mock.patch.object(
                nico_stream, "_find_danime_linked_video",
                side_effect=AssertionError("上限到達後はたどらない")):
            with self.assertRaises(nico_stream.StreamResolveError):
                nico_stream.resolve_stream_domand(
                    "https://www.nicovideo.jp/watch/so12345678",
                    session_factory=FakeSession,
                    _danime_depth=nico_stream.DANIME_LINK_MAX_DEPTH)


class ExternalYtdlpScopeTest(unittest.TestCase):
    def test_cwd_ytdlp_is_not_used(self):
        cwd = os.path.join(tempfile.gettempdir(), "some-opened-folder")
        planted = os.path.join(cwd, "yt-dlp.exe" if os.name == "nt" else "yt-dlp")
        with mock.patch.object(nico_stream.os, "getcwd", return_value=cwd), \
                mock.patch.object(nico_stream.sys, "argv",
                                  [os.path.join(REPO_DIR, "nico_player.py")]), \
                mock.patch.object(nico_stream.sys, "executable",
                                  os.path.join(REPO_DIR, "python.exe")):
            found = nico_stream.find_external_ytdlp(
                which=lambda name: planted,
                isfile=lambda p: os.path.abspath(p) == os.path.abspath(planted))
        self.assertIsNone(found)


class DescLinkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helpers = _panel_helpers()

    def test_sanitize_strips_file_href(self):
        out = self.helpers["sanitize_desc_html"](
            '前 <a href="file:///C:/secret.txt">ファイル</a> 後')
        self.assertNotIn("file://", out)
        self.assertIn("ファイル", out)

    def test_sanitize_keeps_http_href_and_linkifies(self):
        out = self.helpers["sanitize_desc_html"](
            '<a href="https://example.com/x">例</a> sm12345678')
        self.assertIn('href="https://example.com/x"', out)
        self.assertIn('href="nico://video/sm12345678"', out)

    def test_desc_link_action(self):
        action = self.helpers["desc_link_action"]
        self.assertEqual(action("https://www.nicovideo.jp/watch/sm9"),
                         ("video", "sm9"))
        self.assertEqual(action("https://nico.ms/sm9"), ("video", "sm9"))
        self.assertEqual(action("https://www.nicovideo.jp/mylist/123"),
                         ("mylist", "123"))
        self.assertEqual(action("https://example.com/x"),
                         ("external", "https://example.com/x"))
        # 偽ドメインは動画として扱わず、外部リンクとして開く
        self.assertEqual(
            action("https://nicovideo.jp.evil.example/watch/sm9"),
            ("external", "https://nicovideo.jp.evil.example/watch/sm9"))
        # http/https 以外は開かない
        self.assertIsNone(action("file:///C:/secret.txt"))
        self.assertIsNone(action("javascript:alert(1)"))
        self.assertIsNone(action(""))


class ShutdownTest(unittest.TestCase):
    """終了処理の共通化（Qt が無い環境でも読めるソース確認）"""

    @classmethod
    def setUpClass(cls):
        cls.src = _src("nico_player.py")

    def _block(self, start, end):
        i = self.src.index(start)
        j = self.src.index(end, i)
        return self.src[i:j]

    def test_close_event_uses_common_cleanup(self):
        block = self._block("    def closeEvent(self, event):",
                            '\nif __name__ == "__main__":')
        self.assertIn("self._cleanup_for_exit()", block)
        self.assertIn("event.accept()", block)

    def test_cleanup_hides_settings_and_stops_proxy(self):
        block = self._block("    def _cleanup_for_exit(self):",
                            "    def closeEvent(self, event):")
        self.assertIn('getattr(self, "settings_dlg", None)', block)
        self.assertIn("win.hide()", block)
        self.assertIn("self._close_hls_proxy()", block)
        self.assertIn("_temp_video_path", block)
        # 二重実行防止
        self.assertIn("_exit_cleanup_done", block)

    def test_update_shutdown_runs_cleanup_before_quit(self):
        block = self._block("    def on_update_ready(self, info: dict):",
                            "    def on_update_failed")
        self.assertIn("self._shutdown_for_update", block)
        self.assertNotIn("singleShot(1500, QApplication.quit)", block)
        shutdown = self._block("    def _shutdown_for_update(self):",
                               "    def on_update_failed")
        self.assertLess(shutdown.index("_cleanup_for_exit()"),
                        shutdown.index("QApplication.quit()"))


if __name__ == "__main__":
    unittest.main()
