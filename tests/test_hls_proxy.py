"""ローカル HLS 中継（nico_hls_proxy）のテスト

実際に 127.0.0.1 で「偽の上流サーバー」と中継を動かし、通信させて確かめる。

* ``.m3u8`` の書き換え（``#EXT-X-KEY`` / ``#EXT-X-MAP`` / セグメント）
* マスタープレイリスト → 子 ``.m3u8`` の透過中継
* 1回目 503 → 2回目 200 の自動リトライ
* ``Range`` の転送（206）
* 登録時のヘッダ（User-Agent / Referer / Cookie）の付与
* エラーログの伏字（``[hls-proxy:err]`` / 署名トークン）
* ストリーム登録の上限と ``close()``

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import re
import struct
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_hls_proxy  # noqa: E402


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


def _last_block(src, start, end):
    """最後の出現から（closeEvent はダイアログ側にもあるため）"""
    i = src.rindex(start)
    return src[i:src.index(end, i)]


def _load_player_module():
    """nico_player（Qt / mpv 依存）を読み込む（無い環境では SkipTest）"""
    if "nico_player" in sys.modules:
        return sys.modules["nico_player"]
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
    except Exception as exc:  # pragma: no cover - 環境依存
        raise unittest.SkipTest(f"nico_player を読み込めない環境: {exc}")
    return sys.modules["nico_player"]


# ---------------------------------------------------------------------------
# 偽の上流サーバー
# ---------------------------------------------------------------------------

class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        self._respond(body=True)

    def do_HEAD(self):
        self._respond(body=False)

    def _respond(self, body: bool):
        upstream = self.server.upstream
        path = urllib.parse.urlsplit(self.path).path
        upstream.requests.append({"path": self.path, "headers": dict(self.headers)})
        entry = upstream.routes.get(path)
        if entry is None:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if entry.get("fail", 0) > 0:
            entry["fail"] -= 1
            self.send_response(entry.get("fail_status", 503))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        data = entry["body"]
        status = 200
        extra = {}
        range_header = self.headers.get("Range")
        if range_header and entry.get("support_range"):
            start_text, _, end_text = range_header.partition("=")[2].partition("-")
            start = int(start_text or 0)
            end = int(end_text) if end_text else len(data) - 1
            chunk = data[start:end + 1]
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            data = chunk

        self.send_response(status)
        self.send_header("Content-Type", entry.get("content_type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(data)


class FakeUpstream:
    def __init__(self):
        self.routes = {}
        self.requests = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        self.server.upstream = self
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def route(self, path, body="", content_type="application/octet-stream",
              fail=0, fail_status=503, support_range=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.routes[path] = {
            "body": body,
            "content_type": content_type,
            "fail": fail,
            "fail_status": fail_status,
            "support_range": support_range,
        }

    def paths(self):
        return [urllib.parse.urlsplit(r["path"]).path for r in self.requests]

    def close(self):
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 中継のテスト
# ---------------------------------------------------------------------------

_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:6
#EXT-X-KEY:METHOD=AES-128,URI="keys/key1.bin?token=SECRETKEY"
#EXT-X-MAP:URI="init.mp4?token=SECRETINIT"
#EXTINF:6.0,
seg/seg1.ts?token=SECRETSEG
#EXTINF:6.0,
https://cdn.example.invalid/seg2.ts?token=SECRETSEG2
#EXT-X-ENDLIST
"""


class RewriteTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)

    def _register(self, video_path="/video.m3u8", **kwargs):
        self.upstream.route("/video.m3u8", _PLAYLIST,
                            content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/keys/key1.bin", b"0123456789" * 4)
        self.upstream.route("/init.mp4", b"\x00\x00\x00\x18ftypinit")
        self.upstream.route("/seg/seg1.ts", b"SEG-ONE" * 100)
        self.upstream.route("/seg2.ts", b"SEG-TWO" * 100)
        return self.proxy.register_stream(
            self.upstream.base + video_path + "?token=VIDEOTOKEN",
            http_headers={"User-Agent": "NicoTest/1.0", "Referer": "https://www.nicovideo.jp/"},
            cookies="user_session=COOKIESECRET; Domain=.nicovideo.jp; Path=/",
        )

    def _get(self, url, headers=None):
        request = urllib.request.Request(url, headers=headers or {})
        return urllib.request.urlopen(request, timeout=10)

    def _refs(self, text, token):
        return re.findall(r"/s/" + re.escape(token) + r"/r/([0-9a-f-]+)", text)

    def test_playlist_is_rewritten_to_local_refs(self):
        local = self._register()
        self.assertTrue(local.video_url.startswith("http://127.0.0.1:"))
        self.assertTrue(local.video_url.endswith("/s/" + local.token + "/video.m3u8"))
        self.assertIsNone(local.audio_url)

        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
            self.assertIn("mpegurl", response.headers.get("Content-Type", ""))

        # 上流の URL・署名トークンは mpv に渡る本文に残らない
        self.assertNotIn("SECRET", body)
        self.assertNotIn("cdn.example.invalid", body)
        self.assertNotIn("keys/key1.bin", body)
        self.assertIn("#EXT-X-KEY:METHOD=AES-128,URI=\"/s/", body)
        self.assertIn("#EXT-X-MAP:URI=\"/s/", body)
        self.assertEqual(len(self._refs(body, local.token)), 4)

    def test_refs_serve_upstream_content_with_headers(self):
        local = self._register()
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        refs = self._refs(body, local.token)
        base = f"http://127.0.0.1:{self.proxy.port}"

        # セグメント（相対 URI は上流のベース URL で解決される）
        with self._get(base + "/s/" + local.token + "/r/" + refs[2]) as response:
            self.assertEqual(response.read(), b"SEG-ONE" * 100)
        # キー
        with self._get(base + "/s/" + local.token + "/r/" + refs[0]) as response:
            self.assertEqual(len(response.read()), 40)
        # init
        with self._get(base + "/s/" + local.token + "/r/" + refs[1]) as response:
            self.assertTrue(response.read().startswith(b"\x00\x00\x00\x18ftyp"))

        # 上流には登録時のヘッダが付いている。ただし Cookie は
        # nicovideo.jp / nimg.jp 以外のホスト（ここでは 127.0.0.1 の
        # フェイク上流）へは送らない
        segment_request = [r for r in self.upstream.requests if r["path"].startswith("/seg/seg1.ts")][0]
        self.assertEqual(segment_request["headers"].get("User-Agent"), "NicoTest/1.0")
        self.assertEqual(segment_request["headers"].get("Referer"), "https://www.nicovideo.jp/")
        self.assertNotIn("Cookie", segment_request["headers"])

    def test_range_is_forwarded(self):
        local = self._register()
        self.upstream.route("/seg/seg1.ts", b"0123456789", support_range=True)
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        refs = self._refs(body, local.token)
        base = f"http://127.0.0.1:{self.proxy.port}"
        # seg1.ts の参照（2番目のセグメント）
        seg1_ref = refs[2]
        with self._get(base + "/s/" + local.token + "/r/" + seg1_ref,
                       headers={"Range": "bytes=2-5"}) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b"2345")
            self.assertEqual(response.headers.get("Content-Range"), "bytes 2-5/10")
        sent = [r for r in self.upstream.requests if r["path"].startswith("/seg/seg1.ts")]
        self.assertEqual(sent[-1]["headers"].get("Range"), "bytes=2-5")

    def test_master_playlist_children_are_proxied(self):
        self.upstream.route("/master.m3u8", """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360
low/index.m3u8?token=CHILD
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/low/index.m3u8", """#EXTM3U
#EXTINF:6.0,
chunk-1.ts?token=CHILDSEG
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/low/chunk-1.ts", b"CHILD-SEG")

        local = self.proxy.register_stream(self.upstream.base + "/master.m3u8")
        with self._get(local.video_url) as response:
            master = response.read().decode("utf-8")
        self.assertNotIn("low/index.m3u8", master)
        child_ref = self._refs(master, local.token)[0]

        base = f"http://127.0.0.1:{self.proxy.port}"
        with self._get(base + "/s/" + local.token + "/r/" + child_ref) as response:
            child = response.read().decode("utf-8")
            self.assertIn("mpegurl", response.headers.get("Content-Type", ""))
        self.assertNotIn("chunk-1.ts", child)
        segment_ref = self._refs(child, local.token)[0]
        with self._get(base + "/s/" + local.token + "/r/" + segment_ref) as response:
            self.assertEqual(response.read(), b"CHILD-SEG")


class RetryAndLogTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01, retries=3)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)

    def _get(self, url):
        return urllib.request.urlopen(url, timeout=10)

    def test_retries_once_after_503(self):
        self.upstream.route("/video.m3u8", "#EXTM3U\n#EXT-X-ENDLIST\n",
                            content_type="application/vnd.apple.mpegurl", fail=1)
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with self._get(local.video_url) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("#EXTM3U", response.read().decode("utf-8"))
        self.assertEqual(self.upstream.paths().count("/video.m3u8"), 2)
        self.assertTrue(any("[hls-proxy:retry]" in line for line in self.logs))

    def test_segment_retries_after_network_style_errors(self):
        self.upstream.route("/video.m3u8", "#EXTM3U\n#EXTINF:1,\nseg.ts\n",
                            content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/seg.ts", b"DATA", fail=2, fail_status=500)
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        ref = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)[0]
        with self._get(f"http://127.0.0.1:{self.proxy.port}/s/{local.token}/r/{ref}") as response:
            self.assertEqual(response.read(), b"DATA")
        self.assertEqual(self.upstream.paths().count("/seg.ts"), 3)

    def test_error_log_hides_tokens_and_cookies(self):
        self.upstream.route("/gone.m3u8", "", fail=9)
        local = self.proxy.register_stream(
            self.upstream.base + "/gone.m3u8?token=SUPERSECRET&session=SESSIONSECRET",
            http_headers={"Cookie": "user_session=COOKIESECRET"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get(local.video_url)
        self.assertEqual(caught.exception.code, 502)
        joined = "\n".join(self.logs)
        self.assertIn("[hls-proxy:err]", joined)
        for secret in ("SUPERSECRET", "SESSIONSECRET", "COOKIESECRET"):
            self.assertNotIn(secret, joined)
        self.assertIn("?***", joined)

    def test_redaction_helpers(self):
        self.assertEqual(
            nico_hls_proxy.redact_url("https://a.example.invalid/x.m3u8?token=abc&session=def"),
            "https://a.example.invalid/x.m3u8?***")
        self.assertNotIn("abc", nico_hls_proxy.redact_text("Cookie: user_session=abc; x=1"))
        self.assertEqual(nico_hls_proxy.redact_text("plain line"), "plain line")

    def test_is_hls_url(self):
        self.assertTrue(nico_hls_proxy.is_hls_url("https://domand.nicovideo.jp/a/b.m3u8?x=1"))
        self.assertTrue(nico_hls_proxy.is_hls_url("https://domand.nicovideo.jp/a/b?type=m3u8"))
        self.assertFalse(nico_hls_proxy.is_hls_url("https://example.invalid/video.mp4"))
        self.assertFalse(nico_hls_proxy.is_hls_url("/local/file.m3u8"))
        self.assertFalse(nico_hls_proxy.is_hls_url(""))
        self.assertFalse(nico_hls_proxy.is_hls_url(None))

    def test_stream_registration_is_capped(self):
        tokens = []
        for i in range(7):
            tokens.append(self.proxy.register_stream(f"{self.upstream.base}/v{i}.m3u8"))
        self.assertEqual(self.proxy.stream_count, nico_hls_proxy.MAX_STREAMS)
        # 古い登録は 404（メモリを抱え続けない）
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get(tokens[0].video_url)
        self.assertEqual(caught.exception.code, 404)
        # 新しい登録は生きている
        self.upstream.route("/v6.m3u8", "#EXTM3U\n#EXT-X-ENDLIST\n",
                            content_type="application/vnd.apple.mpegurl")
        with self._get(tokens[-1].video_url) as response:
            self.assertIn("#EXTM3U", response.read().decode("utf-8"))

    def test_close_stops_the_server(self):
        local = self.proxy.register_stream(self.upstream.base + "/v.m3u8")
        self.proxy.close()
        self.proxy.close()  # 二度呼んでも落ちない
        with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
            urllib.request.urlopen(local.video_url, timeout=3)


# ---------------------------------------------------------------------------
# 診断ログ（プレイリスト要約・セグメント位置）
# ---------------------------------------------------------------------------

_VIDEO_12S = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXTINF:6.0,
vseg1.ts
#EXTINF:6.0,
vseg2.ts
#EXT-X-ENDLIST
"""

_AUDIO_18S = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXTINF:6.0,
aseg1.ts
#EXTINF:6.0,
aseg2.ts
#EXTINF:6.0,
aseg3.ts
#EXT-X-ENDLIST
"""


class PlaylistDiagTest(unittest.TestCase):
    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.upstream.route("/video.m3u8", _VIDEO_12S,
                            content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/audio.m3u8", _AUDIO_18S,
                            content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/vseg1.ts", b"V1")
        self.upstream.route("/vseg2.ts", b"V2")

    def _get(self, url):
        return urllib.request.urlopen(url, timeout=10)

    def _register(self):
        return self.proxy.register_stream(
            self.upstream.base + "/video.m3u8",
            self.upstream.base + "/audio.m3u8",
        )

    def _playlist_lines(self, track):
        return [line for line in self.logs
                if "[hls-proxy:playlist]" in line and f"track={track}" in line]

    def test_playlist_summary_is_logged_per_track(self):
        local = self._register()
        with self._get(local.video_url) as response:
            response.read()
        lines = self._playlist_lines("video")
        self.assertEqual(len(lines), 1)
        self.assertIn("segments=2", lines[0])
        self.assertIn("total=12.0s", lines[0])
        self.assertIn("endlist=yes", lines[0])
        self.assertIn("last=vseg2.ts", lines[0])
        # 署名トークンや上流クエリは診断ログにも残らない
        self.assertNotIn("SECRET", lines[0])

    def test_same_playlist_is_not_logged_twice(self):
        local = self._register()
        for _ in range(2):
            with self._get(local.video_url) as response:
                response.read()
        self.assertEqual(len(self._playlist_lines("video")), 1)

    def test_duration_mismatch_between_video_and_audio_warns(self):
        local = self._register()
        with self._get(local.video_url) as response:
            response.read()
        with self._get(local.audio_url) as response:
            response.read()
        joined = "\n".join(self.logs)
        self.assertIn("[hls-proxy:warn]", joined)
        self.assertIn("video=12.0s", joined)
        self.assertIn("audio=18.0s", joined)

    def test_segment_failure_log_includes_segment_position(self):
        self.upstream.route("/vseg2.ts", b"", fail=99, fail_status=500)
        local = self._register()
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        refs = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)
        self.assertEqual(len(refs), 2)
        base = f"http://127.0.0.1:{self.proxy.port}"
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._get(base + "/s/" + local.token + "/r/" + refs[1])
        self.assertEqual(caught.exception.code, 502)
        err_lines = [line for line in self.logs if "[hls-proxy:err]" in line]
        self.assertTrue(err_lines)
        self.assertIn("seg#1", err_lines[-1])
        self.assertIn("end=12.0s", err_lines[-1])
        self.assertIn("name=vseg2.ts", err_lines[-1])

    def test_playlist_refetch_after_progress_logs_last_requested_segment(self):
        local = self._register()
        base = f"http://127.0.0.1:{self.proxy.port}"
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        refs = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)
        with self._get(base + "/s/" + local.token + "/r/" + refs[0]) as response:
            self.assertEqual(response.read(), b"V1")
        # セグメント要求が進んだ後の再取得では、最後の要求位置つきで再記録される
        with self._get(local.video_url) as response:
            response.read()
        lines = self._playlist_lines("video")
        self.assertEqual(len(lines), 2)
        self.assertIn("last_requested=seg#0", lines[1])
        self.assertIn("end=6.0s", lines[1])


class SegmentDiagTest(unittest.TestCase):
    """セグメント単位の診断（到達フロンティア・構造タグの位置・トラック分離）"""

    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.upstream.route("/video.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
001.cmfv
#EXT-X-DISCONTINUITY
#EXTINF:6.0,
002.cmfv
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/audio.m3u8", _AUDIO_18S,
                            content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/init.mp4", b"INIT")
        self.upstream.route("/001.cmfv", b"V1")
        self.upstream.route("/002.cmfv", b"V2")

    def _get(self, url):
        return urllib.request.urlopen(url, timeout=10)

    def _video_refs(self, local):
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        return re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)

    def test_segment_frontier_is_logged_once_per_new_max(self):
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        refs = self._video_refs(local)  # [init, 001.cmfv, 002.cmfv]
        base = f"http://127.0.0.1:{self.proxy.port}"
        seg_url = base + "/s/" + local.token + "/r/" + refs[1]
        with self._get(seg_url) as response:
            self.assertEqual(response.read(), b"V1")
        with self._get(seg_url) as response:  # 同じセグメントの再取得では増えない
            response.read()
        seg_lines = [l for l in self.logs if "[hls-proxy:seg]" in l]
        self.assertEqual(len(seg_lines), 1)
        self.assertIn("track=video", seg_lines[0])
        self.assertIn("seg#1", seg_lines[0])  # MEDIA-SEQUENCE=1 起点
        self.assertIn("end=6.0s", seg_lines[0])
        self.assertIn("001.cmfv", seg_lines[0])

        with self._get(base + "/s/" + local.token + "/r/" + refs[2]) as response:
            self.assertEqual(response.read(), b"V2")
        seg_lines = [l for l in self.logs if "[hls-proxy:seg]" in l]
        self.assertEqual(len(seg_lines), 2)
        self.assertIn("seg#2", seg_lines[1])

    def test_playlist_events_show_tag_positions(self):
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with self._get(local.video_url) as response:
            response.read()
        lines = [l for l in self.logs if "[hls-proxy:playlist]" in l]
        self.assertEqual(len(lines), 1)
        self.assertIn("events=", lines[0])
        self.assertIn("map@1", lines[0])
        # DISCONTINUITY は2番目のセグメントの手前にある
        self.assertIn("discontinuity@2", lines[0])

    def test_last_requested_is_tracked_per_track(self):
        local = self.proxy.register_stream(
            self.upstream.base + "/video.m3u8",
            self.upstream.base + "/audio.m3u8",
        )
        refs = self._video_refs(local)
        base = f"http://127.0.0.1:{self.proxy.port}"
        with self._get(base + "/s/" + local.token + "/r/" + refs[1]) as response:
            response.read()
        # 映像セグメントだけ要求した状態で音声プレイリストを取っても、
        # 音声の行に映像の last_requested は混ざらない
        with self._get(local.audio_url) as response:
            response.read()
        audio_lines = [l for l in self.logs
                       if "[hls-proxy:playlist]" in l and "track=audio" in l]
        self.assertEqual(len(audio_lines), 1)
        self.assertNotIn("last_requested", audio_lines[0])
        self.assertNotIn("cmfv", audio_lines[0])


# ---------------------------------------------------------------------------
# nico_player への組み込み
# ---------------------------------------------------------------------------

class PlayerIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        text = _src()
        cls.src = text

    def test_player_imports_proxy(self):
        self.assertIn("import nico_hls_proxy", self.src)

    def test_play_stream_goes_through_proxy(self):
        block = _block(self.src, "def _play_stream(", "def _select_embedded_sub(")
        self.assertIn("proxy_hook(", block)
        self.assertIn("self.player.play(", block)

    def test_proxy_is_created_and_closed(self):
        self.assertIn("def _ensure_hls_proxy(", self.src)
        self.assertIn("def _close_hls_proxy(", self.src)
        close_block = _last_block(self.src, "def closeEvent(", "event.accept()")
        self.assertIn("_cleanup_for_exit()", close_block)
        cleanup_block = _block(self.src, "def _cleanup_for_exit(", "def closeEvent(")
        self.assertIn("_close_hls_proxy()", cleanup_block)

    def test_direct_url_fallback_when_proxy_fails(self):
        block = _block(self.src, "def _proxied_stream(", "def _play_stream(")
        self.assertIn("return None", block)
        self.assertIn("is_hls_url", block)

    def test_watchdog_covers_video_eof_before_end(self):
        module = _load_player_module()
        for name in ("VIDEO_EOF_WAIT", "VIDEO_EOF_MAX_RETRY", "VIDEO_EOF_COOLDOWN",
                     "VIDEO_EOF_RESET_AFTER"):
            self.assertTrue(hasattr(module, name), name)
        self.assertGreaterEqual(module.VIDEO_EOF_MAX_RETRY, 5)
        tick = _block(self.src, "def sync_tick(", "def _update_title_overlay(")
        self.assertIn("video_dry_action(", tick)
        self.assertIn("_video_eof_resume_at", tick)

    def test_readme_lists_proxy_module(self):
        with open(os.path.join(REPO_DIR, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("nico_hls_proxy.py", readme)


# ---------------------------------------------------------------------------
# 映像 eof ウォッチドッグの判定（純粋関数）
# ---------------------------------------------------------------------------

class VideoEofWatchdogTest(unittest.TestCase):
    NOW = 100.0
    POS = 924.0
    DUR = 1200.0

    def _act(self, **kwargs):
        params = dict(now=self.NOW, pos=self.POS, dur=self.DUR,
                      since=self.NOW - 2.5, video_dur=0.0, eof_reached=False,
                      idle_active=False, progressing=False, retry_count=0,
                      last_resume_at=None, last_resume_pos=None)
        params.update(kwargs)
        return sys.modules["nico_player"].video_dry_action(**params)

    @classmethod
    def setUpClass(cls):
        _load_player_module()

    def test_near_end_is_cleared(self):
        self.assertEqual(self._act(pos=self.DUR - 1.0), "clear")
        self.assertEqual(self._act(pos=self.DUR), "clear")
        self.assertEqual(self._act(dur=0.0), "clear")
        module = sys.modules["nico_player"]
        self.assertGreaterEqual(module.VIDEO_EOF_END_MARGIN, 5.0)

    def test_video_cache_empty_before_end_resumes(self):
        self.assertEqual(self._act(), "resume")
        # 音声キャッシュが読めない（None）ケースでも効く
        self.assertEqual(self._act(video_dur=0.1), "resume")

    def test_eof_before_end_resumes_even_while_position_advances(self):
        self.assertEqual(self._act(video_dur=3.0, eof_reached=True, progressing=True),
                         "resume")

    def test_waits_before_resuming(self):
        self.assertEqual(self._act(since=None), "watch")
        self.assertEqual(self._act(since=self.NOW - 0.5), "watch")

    def test_healthy_playback_is_not_interrupted(self):
        # 映像キャッシュは薄いが、位置は進んでいる＝止まっていない
        self.assertEqual(self._act(video_dur=0.0, progressing=True), "clear")
        self.assertEqual(self._act(video_dur=4.0), "clear")
        self.assertEqual(self._act(video_dur=None), "clear")

    def test_same_position_cools_down(self):
        self.assertEqual(
            self._act(last_resume_at=self.NOW - 2.0, last_resume_pos=self.POS + 0.2),
            "cool")
        self.assertEqual(
            self._act(last_resume_at=self.NOW - 9.0, last_resume_pos=self.POS),
            "resume")

    def test_gives_up_at_limit(self):
        module = sys.modules["nico_player"]
        self.assertEqual(self._act(retry_count=module.VIDEO_EOF_MAX_RETRY), "giveup")


def _box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _fake_segment(tfdt_value: int) -> bytes:
    """tfdt を持つ最小の fMP4 セグメント（box 要約のテスト用）"""
    tfhd = _box(b"tfhd", b"\x00\x00\x00\x00" + struct.pack(">I", 1))
    tfdt = _box(b"tfdt", b"\x01\x00\x00\x00" + struct.pack(">Q", tfdt_value))
    moof = _box(b"moof", _box(b"traf", tfhd + tfdt))
    return _box(b"styp", b"isom") + moof + _box(b"mdat", b"\x00" * 16)


def _fake_init(timescale: int = 90000) -> bytes:
    """mvhd / tkhd / mehd の尺が 0 の最小 init セグメント"""
    mvhd = _box(b"mvhd", b"\x00" * 12 + struct.pack(">II", timescale, 0)
                + b"\x00" * 80)
    tkhd = _box(b"tkhd", b"\x00" * 20 + struct.pack(">I", 0) + b"\x00" * 60)
    mehd = _box(b"mehd", b"\x00" * 4 + struct.pack(">I", 0))
    moov = _box(b"moov", mvhd + _box(b"trak", tkhd) + _box(b"mvex", mehd))
    return _box(b"ftyp", b"isom" + struct.pack(">I", 1) + b"isomiso6") + moov


class SegmentDumpTest(unittest.TestCase):
    """セグメント実物の保存（NICO_HLS_DUMP_SEGS 相当）と box 要約"""

    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.dump_dir = tempfile.mkdtemp(prefix="hls-dump-")
        self.proxy = nico_hls_proxy.HlsProxy(
            log=self.logs.append, backoff=0.01,
            dump_segments={2}, dump_dir=self.dump_dir)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.upstream.route("/video.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
001.cmfv
#EXTINF:6.0,
002.cmfv
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/init.mp4", b"INITSEG")
        self.upstream.route("/001.cmfv", _fake_segment(1000))
        self.upstream.route("/002.cmfv", _fake_segment(2000))

    def _get(self, url):
        return urllib.request.urlopen(url, timeout=10)

    def test_box_summary_includes_tfdt(self):
        summary = nico_hls_proxy.summarize_mp4_boxes(_fake_segment(82800000))
        self.assertIn("styp(", summary)
        self.assertIn("moof[", summary)
        self.assertIn("track=1", summary)
        self.assertIn("tfdt=82800000", summary)
        self.assertIn("mdat(", summary)
        self.assertEqual(nico_hls_proxy.summarize_mp4_boxes(b""), "?")

    def test_dump_saves_target_segment_and_init_only(self):
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        refs = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)
        base = f"http://127.0.0.1:{self.proxy.port}/s/{local.token}/r/"
        for ref in refs:  # init, 001.cmfv, 002.cmfv の順
            with self._get(base + ref) as response:
                response.read()
        # 保存とログは応答スレッド側で完了するので、少しだけ待つ
        dump_lines = []
        for _ in range(50):
            dump_lines = [l for l in self.logs if "[hls-proxy:dump]" in l]
            if len(dump_lines) >= 2:
                break
            threading.Event().wait(0.05)
        saved = sorted(os.listdir(self.dump_dir))
        self.assertTrue(any(name.startswith("video_init_") for name in saved))
        self.assertTrue(any(name.startswith("video_002_") for name in saved))
        self.assertFalse(any(name.startswith("video_001_") for name in saved))
        self.assertEqual(len(dump_lines), 2)
        seg_line = [l for l in dump_lines if "seg#2" in l][0]
        self.assertIn("tfdt=2000", seg_line)
        # 再取得しても二重に保存しない
        with self._get(base + refs[2]) as response:
            response.read()
        dump_lines = [l for l in self.logs if "[hls-proxy:dump]" in l]
        self.assertEqual(len(dump_lines), 2)

    def _refs(self, local):
        with self._get(local.video_url) as response:
            body = response.read().decode("utf-8")
        return re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)

    def _wait_dump_lines(self, count):
        lines = []
        for _ in range(50):
            lines = [l for l in self.logs if "[hls-proxy:dump]" in l]
            if len(lines) >= count:
                break
            threading.Event().wait(0.05)
        return lines

    def test_dump_with_range_from_zero(self):
        # ffmpeg はセグメント取得に Range: bytes=0- を付けることがある。
        # 先頭からの Range でも保存されること。
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        refs = self._refs(local)
        base = f"http://127.0.0.1:{self.proxy.port}/s/{local.token}/r/"
        request = urllib.request.Request(
            base + refs[2], headers={"Range": "bytes=0-"})
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
        lines = self._wait_dump_lines(1)
        self.assertEqual(len(lines), 1)
        self.assertIn("seg#2", lines[0])
        self.assertNotIn("partial=", lines[0])

    def test_dump_partial_range_is_marked_partial(self):
        # 先頭からの部分 Range では、届いた分だけを _partial として残す。
        # moof / tfdt は先頭側にあるので、それでも要約が取れる。
        self.upstream.route("/002.cmfv", _fake_segment(2000),
                            support_range=True)
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        refs = self._refs(local)
        base = f"http://127.0.0.1:{self.proxy.port}/s/{local.token}/r/"
        request = urllib.request.Request(
            base + refs[2], headers={"Range": "bytes=0-63"})
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(len(response.read()), 64)
        lines = self._wait_dump_lines(1)
        self.assertEqual(len(lines), 1)
        self.assertIn("partial=64/88", lines[0])
        self.assertIn("tfdt=2000", lines[0])
        saved = sorted(os.listdir(self.dump_dir))
        self.assertTrue(any(name.endswith("_partial") for name in saved))


class Aes128Test(unittest.TestCase):
    """AES-128-CBC の実装検証（NIST SP 800-38A のテストベクタ）"""

    KEY = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    PLAIN = bytes.fromhex(
        "6bc1bee22e409f96e93d7e117393172a"
        "ae2d8a571e03ac9c9eb76fac45af8e51"
        "30c81c46a35ce411e5fbc1191a0a52ef"
        "f69f2445df4f9b17ad2b417be66c3710")
    CIPHER = bytes.fromhex(
        "7649abac8119b246cee98e9b12e9197d"
        "5086cb9b507219ee95db113a917678b2"
        "73bed6b8e3c1743b7116e69e22229516"
        "3ff1caa1681fac09120eca307586e1a7")

    def test_encrypt_matches_nist_vector(self):
        self.assertEqual(
            nico_hls_proxy.aes128_cbc_encrypt(self.KEY, self.IV, self.PLAIN),
            self.CIPHER)

    def test_decrypt_matches_nist_vector(self):
        self.assertEqual(
            nico_hls_proxy.aes128_cbc_decrypt(self.KEY, self.IV, self.CIPHER),
            self.PLAIN)


class EncryptedDumpTest(unittest.TestCase):
    """AES-128 暗号化セグメントの保存時に、復号して box を読む"""

    KEY = bytes(range(16))
    IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")

    def _encrypt(self, plain: bytes) -> bytes:
        pad = 16 - (len(plain) % 16)
        padded = plain + bytes([pad]) * pad
        return nico_hls_proxy.aes128_cbc_encrypt(self.KEY, self.IV, padded)

    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.dump_dir = tempfile.mkdtemp(prefix="hls-dump-enc-")
        self.proxy = nico_hls_proxy.HlsProxy(
            log=self.logs.append, backoff=0.01,
            dump_segments={2}, dump_dir=self.dump_dir)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.upstream.route("/video.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x000102030405060708090a0b0c0d0e0f
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
001.cmfv
#EXTINF:6.0,
002.cmfv
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/key.bin", self.KEY)
        self.upstream.route("/init.mp4", b"INITSEG")
        self.upstream.route("/001.cmfv", self._encrypt(_fake_segment(1000)))
        self.upstream.route("/002.cmfv", self._encrypt(_fake_segment(2000)))

    def test_dump_decrypts_segment_and_reads_tfdt(self):
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with urllib.request.urlopen(local.video_url, timeout=10) as response:
            body = response.read().decode("utf-8")
        refs = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)
        seg2_url = (f"http://127.0.0.1:{self.proxy.port}"
                    f"/s/{local.token}/r/{refs[-1]}")
        with urllib.request.urlopen(seg2_url, timeout=10) as response:
            response.read()
        lines = []
        for _ in range(50):
            lines = [l for l in self.logs
                     if "[hls-proxy:dump]" in l and "seg#2" in l]
            if lines:
                break
            threading.Event().wait(0.05)
        self.assertEqual(len(lines), 1)
        self.assertIn("decrypted=yes", lines[0])
        self.assertIn("decfull=yes", lines[0])
        self.assertIn("tfdt=2000", lines[0])
        saved = sorted(os.listdir(self.dump_dir))
        self.assertTrue(any(name.endswith(".dec-head") for name in saved))
        dec_files = [name for name in saved if name.endswith(".dec")]
        self.assertEqual(len(dec_files), 1)
        with open(os.path.join(self.dump_dir, dec_files[0]), "rb") as fh:
            # パディングを取り除いた平文セグメントそのものが保存される
            self.assertEqual(fh.read(), _fake_segment(2000))


class AesFastTest(unittest.TestCase):
    """高速復号（T-table 純 Python／ネイティブ backend）の検証"""

    def test_fast_matches_nist_vector(self):
        self.assertEqual(
            nico_hls_proxy._aes128_cbc_decrypt_fast(
                Aes128Test.KEY, Aes128Test.IV, Aes128Test.CIPHER),
            Aes128Test.PLAIN)

    def test_fast_matches_slow_on_random_data(self):
        import random
        rng = random.Random(1234)
        for _ in range(20):
            key = bytes(rng.randrange(256) for _ in range(16))
            iv = bytes(rng.randrange(256) for _ in range(16))
            data = bytes(rng.randrange(256)
                         for _ in range(16 * rng.randrange(1, 30)))
            self.assertEqual(
                nico_hls_proxy._aes128_cbc_decrypt_fast(key, iv, data),
                nico_hls_proxy._aes128_cbc_decrypt_slow(key, iv, data))

    def test_dispatcher_matches_slow(self):
        key = bytes(range(16))
        iv = bytes(range(16, 32))
        data = os.urandom(16 * 50)
        self.assertEqual(
            nico_hls_proxy.aes128_cbc_decrypt(key, iv, data),
            nico_hls_proxy._aes128_cbc_decrypt_slow(key, iv, data))


class ConcatStreamTest(unittest.TestCase):
    """連結配信: init + 全セグメント（復号済み）を1本の MP4 として返す"""

    KEY = bytes(range(16))

    def _encrypt(self, index: int, plain: bytes) -> bytes:
        pad = 16 - (len(plain) % 16)
        padded = plain + bytes([pad]) * pad
        iv = index.to_bytes(16, "big")
        return nico_hls_proxy.aes128_cbc_encrypt(self.KEY, iv, padded)

    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.init = _fake_init()
        self.plains = [
            _fake_segment(1000) + b"A" * 100,
            _fake_segment(2000) + b"B" * 250,
            _fake_segment(3000) + b"C" * 40,
        ]
        self.upstream.route("/video.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:10
#EXT-X-KEY:METHOD=AES-128,URI="key.bin"
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
010.cmfv
#EXTINF:6.0,
011.cmfv
#EXTINF:6.0,
012.cmfv
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/key.bin", self.KEY)
        self.upstream.route("/init.mp4", self.init)
        for i, plain in enumerate(self.plains):
            self.upstream.route(f"/01{i}.cmfv", self._encrypt(10 + i, plain),
                                support_range=True)
        self.local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        self.expected = nico_hls_proxy._patch_init_durations(
            self.init, 18.0) + b"".join(self.plains)

    def _get(self, url, range_header=None):
        request = urllib.request.Request(url)
        if range_header:
            request.add_header("Range", range_header)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_stream_urls_are_exposed(self):
        self.assertTrue(self.local.video_stream_url.endswith("/stream/video.mp4"))
        self.assertIsNone(self.local.audio_stream_url)

    def test_full_body_is_init_plus_decrypted_segments(self):
        status, _, body = self._get(self.local.video_stream_url)
        self.assertEqual(status, 200)
        self.assertEqual(body, self.expected)
        # mvhd の尺がプレイリスト合計（18秒）で埋まっている
        mvhd_at = body.find(b"mvhd")
        (duration,) = struct.unpack_from(">I", body, mvhd_at + 4 + 16)
        self.assertEqual(duration, 18 * 90000)

    def test_range_requests(self):
        total = len(self.expected)
        init_len = len(self.expected) - sum(len(p) for p in self.plains)
        boundary = init_len + len(self.plains[0])
        cases = [
            ("bytes=0-99", self.expected[:100]),
            (f"bytes={init_len + 10}-{init_len + 60}",
             self.expected[init_len + 10:init_len + 61]),
            # セグメント境界をまたぐ範囲
            (f"bytes={boundary - 5}-{boundary + 14}",
             self.expected[boundary - 5:boundary + 15]),
            (f"bytes={total - 10}-", self.expected[total - 10:]),
            ("bytes=-25", self.expected[total - 25:]),
        ]
        for header, want in cases:
            with self.subTest(header=header):
                status, _, body = self._get(self.local.video_stream_url, header)
                self.assertEqual(status, 206)
                self.assertEqual(body, want)
        status, headers, _ = self._get(self.local.video_stream_url, "bytes=0-99")
        self.assertEqual(status, 206)
        self.assertEqual(headers.get("Content-Range"), f"bytes 0-99/{total}")
        self.assertEqual(headers.get("Content-Length"), "100")

    def test_range_out_of_bounds_is_416(self):
        total = len(self.expected)
        status, _, _ = self._get(
            self.local.video_stream_url, f"bytes={total + 100}-")
        self.assertEqual(status, 416)

    def test_head_request(self):
        request = urllib.request.Request(
            self.local.video_stream_url, method="HEAD")
        with urllib.request.urlopen(request, timeout=10) as response:
            self.assertEqual(response.status, 200)
            # 非 seekable として扱わせるため Accept-Ranges は付けない
            self.assertIsNone(response.headers.get("Accept-Ranges"))

    def test_start_parameter_slices_from_segment(self):
        # ?start=<秒> は、その位置を含むセグメントから連結し直す
        # （init の尺パッチは全体の尺のまま。位置合わせは tfdt と
        # プレイヤー側の開始位置指定が担う）
        patched = nico_hls_proxy._patch_init_durations(self.init, 18.0)
        cases = [
            ("?start=0", self.expected),
            ("?start=6", patched + b"".join(self.plains[1:])),
            ("?start=7.5", patched + b"".join(self.plains[1:])),
            ("?start=12", patched + self.plains[2]),
            ("?start=999", patched + self.plains[2]),
            ("?start=abc", self.expected),
        ]
        for query, want in cases:
            with self.subTest(query=query):
                status, _, body = self._get(self.local.video_stream_url + query)
                self.assertEqual(status, 200)
                self.assertEqual(body, want)

    def test_open_ended_range_from_zero_streams_as_200(self):
        # プレイヤーの初回オープン（Range: bytes=0-）に 206 で応えると
        # seekable と判断されて全フラグメントの走査が始まってしまう。
        # 200 のストリーミングとして全体を流すこと
        status, headers, body = self._get(
            self.local.video_stream_url, "bytes=0-")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.expected)
        self.assertIsNone(headers.get("Accept-Ranges"))
        self.assertIsNone(headers.get("Content-Range"))


class ConcatStreamPlainTest(unittest.TestCase):
    """連結配信（暗号化されていないプレイリストはそのまま連結する）"""

    def setUp(self):
        self.upstream = FakeUpstream()
        self.logs = []
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.addCleanup(self.upstream.close)
        self.init = _fake_init(timescale=48000)
        self.bodies = [_fake_segment(100) + b"x" * 30,
                       _fake_segment(200) + b"y" * 70]
        self.upstream.route("/audio.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
001.cmfa
#EXTINF:6.0,
002.cmfa
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/init.mp4", self.init)
        self.upstream.route("/001.cmfa", self.bodies[0], support_range=True)
        self.upstream.route("/002.cmfa", self.bodies[1], support_range=True)
        self.local = self.proxy.register_stream(
            self.upstream.base + "/audio.m3u8")

    def test_plain_concat(self):
        expected = nico_hls_proxy._patch_init_durations(
            self.init, 12.0) + b"".join(self.bodies)
        with urllib.request.urlopen(
                self.local.video_stream_url, timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), expected)


class FileDumpToggleTest(unittest.TestCase):
    """hls_dump_segs.txt による保存診断の有効化（環境変数の代わり）"""

    def setUp(self):
        self.upstream = FakeUpstream()
        self.addCleanup(self.upstream.close)
        self.logs = []
        self.workdir = tempfile.mkdtemp(prefix="hls-dump-cfg-")
        with open(os.path.join(self.workdir, "hls_dump_segs.txt"),
                  "w", encoding="utf-8") as fh:
            fh.write("# 保存したい番号\n2\n")
        self._old_cwd = os.getcwd()
        os.chdir(self.workdir)
        self.addCleanup(os.chdir, self._old_cwd)
        env = dict(os.environ)
        env.pop("NICO_HLS_DUMP_SEGS", None)
        env.pop("NICO_HLS_DUMP_DIR", None)
        patcher = unittest.mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.proxy = nico_hls_proxy.HlsProxy(log=self.logs.append, backoff=0.01)
        self.addCleanup(self.proxy.close)
        self.upstream.route("/video.m3u8", """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
001.cmfv
#EXTINF:6.0,
002.cmfv
#EXT-X-ENDLIST
""", content_type="application/vnd.apple.mpegurl")
        self.upstream.route("/init.mp4", b"INITSEG")
        self.upstream.route("/001.cmfv", _fake_segment(1000))
        self.upstream.route("/002.cmfv", _fake_segment(2000))

    def test_file_enables_dump_without_env(self):
        self.assertEqual(self.proxy.dump_segments, {2})
        startup = [l for l in self.logs if "セグメント保存" in l]
        self.assertEqual(len(startup), 1)
        self.assertIn("source=file", startup[0])
        local = self.proxy.register_stream(self.upstream.base + "/video.m3u8")
        with urllib.request.urlopen(local.video_url, timeout=10) as response:
            body = response.read().decode("utf-8")
        refs = re.findall(r"/s/" + local.token + r"/r/([0-9a-f-]+)", body)
        base = f"http://127.0.0.1:{self.proxy.port}/s/{local.token}/r/"
        for ref in refs:
            with urllib.request.urlopen(base + ref, timeout=10) as response:
                response.read()
        for _ in range(50):
            if any("[hls-proxy:dump]" in l and "seg#2" in l for l in self.logs):
                break
            threading.Event().wait(0.05)
        dump_dir = os.path.join(self.workdir, "hls_seg_dump")
        saved = sorted(os.listdir(dump_dir))
        self.assertTrue(any(name.startswith("video_002_") for name in saved))
        self.assertFalse(any(name.startswith("video_001_") for name in saved))


if __name__ == "__main__":
    unittest.main()
