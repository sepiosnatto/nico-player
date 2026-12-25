"""世代管理の統一とプロキシ切断検知のテスト。

* 動画詳細取得・パネルローダーは世代トークンで古い結果を捨てる
* ASS は世代ごとのファイルへ書く
* 読込中はウォッチドッグ／EOF次送りを抑止する
* プロキシは切断で配信を打ち切り、close() はハンドラを待つ
"""

import os
import socket
import sys
import threading
import time
import types
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_hls_proxy  # noqa: E402


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


class PlayerGenerationSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _src("nico_player.py")

    def test_video_loaded_signal_has_token(self):
        self.assertIn("video_loaded = Signal(int, dict, str, str, list)", self.src)
        self.assertIn("video_load_failed = Signal(int, str)", self.src)

    def test_load_video_advances_generation_and_resets_state(self):
        block = _block(self.src, "def load_video", "def _load_token_ok")
        self.assertIn("self._load_token += 1", block)
        self.assertIn("self._loading_video = True", block)
        self.assertIn("self.current_pos = None", block)
        self.assertIn("self.duration_sec = 0.0", block)
        self.assertIn("self._concat_urls = None", block)
        # ASS は世代ごとのファイル
        self.assertIn('f"_danmaku_temp_{token}.ass"', block)
        self.assertIn("video_loaded.emit(token,", block)
        self.assertIn("video_load_failed.emit(token,", block)
        self.assertNotIn("self.signals.error.emit(str(e))", block)

    def test_on_video_loaded_discards_stale_generation(self):
        block = _block(self.src, "def on_video_loaded", "def on_error")
        self.assertIn("def on_video_loaded(self, token: int,", block)
        self.assertIn("if not self._load_token_ok(token):", block)
        self.assertIn("self._loading_video = False", block)

    def test_load_failure_restores_previous_state(self):
        block = _block(self.src, "def on_video_load_failed", "def _on_mpv_log")
        self.assertIn("if not self._load_token_ok(token):", block)
        self.assertIn("self._load_prev_state", block)
        self.assertIn("self.current_url = prev.get(", block)

    def test_watchdog_and_eof_suppressed_while_loading(self):
        tick = _block(self.src, "def sync_tick", "def _update_title_overlay")
        self.assertGreaterEqual(tick.count("_loading_video"), 4)
        self.assertIn('not getattr(self, "_loading_video", False)', self.src)
        queue = _block(self.src, "def _on_queue_next_requested",
                       "def toggle_command_panel")
        self.assertIn("_loading_video", queue)

    def test_resume_worker_checks_generation(self):
        block = _block(self.src, "def _start_resume_seek_worker",
                       "def _set_playback_title")
        self.assertIn("_playback_generation()", block)
        self.assertIn("_wait_until_playing_current(generation)", block)
        self.assertIn("generation != self._playback_generation()", block)
        concat = _block(self.src, "def _concat_seek_cleanup",
                        "def on_seek_start")
        self.assertIn("_wait_until_playing_current(generation)", concat)


class PanelGenerationSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _src("nico_panel.py")

    def test_all_loaders_have_generations(self):
        for key in ("home", "history", "search", "my_mylists",
                    "mylist_contents", "followings", "owner_videos",
                    "owner_series", "series_videos"):
            self.assertIn(f'_next_generation("{key}")', self.src, key)
            self.assertIn(f'_generation_ok("{key}"', self.src, key)

    def test_load_error_has_generation(self):
        self.assertIn("load_error = Signal(str, int, str)", self.src)
        self.assertIn("def _on_load_error", self.src)
        # ローダーの失敗は世代付きで出す（汎用 error へ直接出さない）
        self.assertNotIn("self.signals.error.emit", self.src)

    def test_generation_helper_behavior(self):
        try:
            from nico_panel import SidePanelWidget
        except Exception as e:  # Qt が無い環境
            self.skipTest(f"nico_panel を読み込めません: {e}")
        fake = types.SimpleNamespace(_load_generations={})
        gen1 = SidePanelWidget._next_generation(fake, "search")
        gen2 = SidePanelWidget._next_generation(fake, "search")
        self.assertTrue(SidePanelWidget._generation_ok(fake, "search", gen2))
        self.assertFalse(SidePanelWidget._generation_ok(fake, "search", gen1))
        # 直接呼び出し（generation=None）は通す
        self.assertTrue(SidePanelWidget._generation_ok(fake, "search", None))


class _BrokenWfile:
    def write(self, data):
        raise BrokenPipeError("gone")

    def flush(self):
        pass


class ProxyDisconnectTest(unittest.TestCase):
    def _handler(self, wfile):
        handler = object.__new__(nico_hls_proxy._ProxyHandler)
        handler.wfile = wfile
        handler.server = types.SimpleNamespace(
            closing=threading.Event())
        handler.close_connection = False
        return handler

    def test_write_body_reports_disconnect(self):
        handler = self._handler(_BrokenWfile())
        self.assertFalse(handler.write_body(b"data"))
        self.assertTrue(handler.close_connection)

    def test_write_body_reports_closing(self):
        handler = self._handler(types.SimpleNamespace(
            write=lambda data: len(data), flush=lambda: None))
        handler.server.closing.set()
        self.assertFalse(handler.write_body(b"data"))

    def test_write_body_ok(self):
        written = []
        handler = self._handler(types.SimpleNamespace(
            write=written.append, flush=lambda: None))
        self.assertTrue(handler.write_body(b"data"))
        self.assertEqual(written, [b"data"])

    def test_serve_concat_stops_after_disconnect(self):
        pulled = []

        def chunks(start, end):
            for i in range(100):
                pulled.append(i)
                yield b"x" * 10

        reader = types.SimpleNamespace(read=chunks)
        proxy = types.SimpleNamespace(
            _ensure_catalog=lambda stream, track: True,
            _concat_reader=lambda stream, track, start_sec: reader,
            _log=lambda line: None,
        )
        handler = types.SimpleNamespace(
            headers={},
            send_response=lambda status: None,
            send_header=lambda k, v: None,
            end_headers=lambda: None,
            write_body=lambda data: False,  # 最初から切断
            close_connection=False,
        )
        stream = types.SimpleNamespace(audio_url="http://example.invalid/a")
        nico_hls_proxy.HlsProxy.serve_concat(
            proxy, stream, "video", handler)
        # 切断後は次のセグメントを取りに行かない
        self.assertEqual(pulled, [0])

    def test_close_waits_for_handler_threads(self):
        proxy = nico_hls_proxy.HlsProxy()
        try:
            server = proxy._server
            done = []

            def handler_thread():
                # closing が立ったら終わるハンドラの代役
                server.closing.wait(timeout=5)
                done.append(True)

            thread = threading.Thread(target=handler_thread, daemon=True)
            with server._handler_threads_lock:
                server._handler_threads.add(thread)
            thread.start()
            # アクティブハンドラの接続も閉じられること
            left, right = socket.socketpair()
            fake_handler = types.SimpleNamespace(
                connection=left, close_connection=False)
            server.register_handler(fake_handler)
            proxy.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(done, [True])
            self.assertTrue(fake_handler.close_connection)
            right.close()
        finally:
            proxy.close()


if __name__ == "__main__":
    unittest.main()
