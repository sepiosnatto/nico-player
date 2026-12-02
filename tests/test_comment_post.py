"""コメント投稿（nvcomment API）とコマンドパレットのテスト

- コマンド配列の組み立て / 要約（184・位置・サイズ・色・自由入力）
- postKey 取得 → コメント投稿のリクエスト内容（URL・payload）
- 未ログイン（401）・NG（400）・連投（429）・空/長すぎ のエラーメッセージ
- 投稿成功時の画面反映（コメント一覧・弾幕の作り直し）

実行:
    QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -t . -v
"""

import json
import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_api  # noqa: E402

DETAIL = {
    "id": "sm9",
    "title": "テスト動画",
    "duration": 60,
    "comment": {
        "server": "https://public.nvcomment.nicovideo.jp",
        "thread_id": "1316253628",
        "thread_key": "thread-key",
    },
}


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _PostKeySession:
    """postKey 取得 (GET) とコメント投稿 (POST) を記録する偽セッション"""

    def __init__(self, post_key_payload=None, post_key_status=200,
                 comment_payload=None, comment_status=201):
        self.post_key_payload = post_key_payload or {
            "meta": {"status": 200}, "data": {"postKey": "pk-123"}}
        self.post_key_status = post_key_status
        self.comment_payload = comment_payload or {
            "meta": {"status": 201}, "data": {"no": 42, "id": "c-1"}}
        self.comment_status = comment_status
        self.get_calls = []
        self.post_calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls.append({"url": url, "params": params or {}, "headers": headers or {}})
        return _FakeResponse(self.post_key_payload, self.post_key_status)

    def post(self, url, json=None, headers=None, timeout=None):
        self.post_calls.append({"url": url, "json": json, "headers": headers or {}})
        return _FakeResponse(self.comment_payload, self.comment_status)


class CommandBuildTest(unittest.TestCase):
    def test_default_is_empty(self):
        self.assertEqual(nico_api.build_comment_commands(), [])

    def test_anonymous_only(self):
        self.assertEqual(nico_api.build_comment_commands(anonymous=True), ["184"])

    def test_full_combination(self):
        cmds = nico_api.build_comment_commands(
            anonymous=True, position="ue", size="big", color="red")
        self.assertEqual(cmds, ["184", "ue", "big", "red"])

    def test_naka_and_medium_and_white_are_omitted(self):
        cmds = nico_api.build_comment_commands(
            anonymous=False, position="naka", size="medium", color="white")
        self.assertEqual(cmds, [])

    def test_unknown_color_is_ignored(self):
        cmds = nico_api.build_comment_commands(color="rainbow")
        self.assertEqual(cmds, [])

    def test_extra_commands_are_split_and_deduped(self):
        cmds = nico_api.build_comment_commands(
            position="ue", extra="big  red\t184  big")
        self.assertEqual(cmds, ["ue", "big", "red", "184"])

    def test_describe_is_short_japanese(self):
        cmds = nico_api.build_comment_commands(
            anonymous=True, position="ue", size="big", color="red")
        self.assertEqual(nico_api.describe_comment_commands(cmds), "184・上・大・赤")
        self.assertEqual(nico_api.describe_comment_commands([]), "通常・標準・白")

    def test_style_from_commands_matches_danmaku_shape(self):
        cmds = nico_api.build_comment_commands(
            position="shita", size="small", color="blue")
        self.assertEqual(
            nico_api.comment_style_from_commands(cmds),
            {"pos": "shita", "size": "small", "color": "#0000FF"})


class PostCommentTest(unittest.TestCase):
    def test_success_posts_to_thread_comments(self):
        sess = _PostKeySession()
        result = nico_api.post_comment(
            DETAIL, "わーい", ["184", "small"], vpos_ms=4000, session=sess)

        self.assertEqual(result["no"], 42)
        self.assertEqual(result["id"], "c-1")
        self.assertEqual(result["body"], "わーい")
        self.assertEqual(result["commands"], ["184", "small"])
        self.assertEqual(result["vposMs"], 4000)
        self.assertEqual(result["video_id"], "sm9")

        get = sess.get_calls[0]
        self.assertEqual(get["url"], "https://nvapi.nicovideo.jp/v1/comment/keys/post")
        self.assertEqual(get["params"]["threadId"], "1316253628")
        self.assertEqual(get["headers"]["X-Frontend-Id"], "6")

        post = sess.post_calls[0]
        self.assertEqual(
            post["url"],
            "https://public.nvcomment.nicovideo.jp/v1/threads/1316253628/comments")
        self.assertEqual(post["json"]["videoId"], "sm9")
        self.assertEqual(post["json"]["body"], "わーい")
        self.assertEqual(post["json"]["commands"], ["184", "small"])
        self.assertEqual(post["json"]["vposMs"], 4000)
        self.assertEqual(post["json"]["postKey"], "pk-123")
        self.assertEqual(post["headers"]["Content-Type"], "application/json")

    def test_not_logged_in_message(self):
        sess = _PostKeySession(
            post_key_payload={"meta": {"status": 401, "errorCode": "UNAUTHORIZED"}},
            post_key_status=401)
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(DETAIL, "テスト", [], 0, session=sess)
        self.assertIn("ログインが必要", ctx.exception.message)
        # 未ログインならコメント投稿 API は叩かない
        self.assertEqual(sess.post_calls, [])

    def test_empty_body(self):
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(DETAIL, "   ", [], 0, session=_PostKeySession())
        self.assertIn("空", ctx.exception.message)

    def test_too_long_body(self):
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(
                DETAIL, "あ" * (nico_api.COMMENT_MAX_LENGTH + 1), [], 0,
                session=_PostKeySession())
        self.assertIn(f"{nico_api.COMMENT_MAX_LENGTH}文字以内", ctx.exception.message)

    def test_missing_thread_target(self):
        detail = {"id": "sm9"}
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(detail, "テスト", [], 0, session=_PostKeySession())
        self.assertIn("読み込み直して", ctx.exception.message)

    def test_ng_and_rate_limit_messages(self):
        ng = _PostKeySession(
            comment_payload={"meta": {"status": 400}}, comment_status=400)
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(DETAIL, "NG", [], 0, session=ng)
        self.assertIn("NG", ctx.exception.message)

        busy = _PostKeySession(
            comment_payload={"meta": {"status": 429}}, comment_status=429)
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(DETAIL, "連投", [], 0, session=busy)
        self.assertIn("送信しすぎ", ctx.exception.message)

    def test_network_error_is_wrapped(self):
        class Broken(_PostKeySession):
            def post(self, *a, **kw):
                raise OSError("offline")
        with self.assertRaises(nico_api.CommentPostError) as ctx:
            nico_api.post_comment(DETAIL, "テスト", [], 0, session=Broken())
        self.assertIn("通信エラー", ctx.exception.message)

    def test_vpos_is_clamped(self):
        sess = _PostKeySession()
        nico_api.post_comment(DETAIL, "x", [], -50, session=sess)
        self.assertEqual(sess.post_calls[0]["json"]["vposMs"], 0)


def _import_player():
    """mpv / yt_dlp をダミーに差し替えて nico_player を読み込む"""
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
    import nico_player
    return nico_player


class _App:
    app = None

    @classmethod
    def get(cls):
        if cls.app is None:
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            from PySide6.QtWidgets import QApplication
            cls.app = QApplication.instance() or QApplication([])
        return cls.app


class CommandPanelUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _App.get()
        try:
            cls.mod = _import_player()
        except Exception as e:
            raise unittest.SkipTest(f"nico_player unavailable: {e}")

    def _panel(self):
        panel = self.mod.CommentCommandPanel()
        self.addCleanup(panel.deleteLater)
        return panel

    def test_selection_builds_commands_and_summary(self):
        panel = self._panel()
        panel.anon_chk.setChecked(True)
        panel.pos_combo.setCurrentIndex(1)   # 上
        panel.size_combo.setCurrentIndex(1)  # 大
        panel._select_color("red")
        self.assertEqual(panel.commands(), ["184", "ue", "big", "red"])
        self.assertEqual(panel.summary(), "184・上・大・赤")
        self.assertIn("184・上・大・赤", panel.preview_lbl.text())

    def test_free_input_is_appended(self):
        panel = self._panel()
        panel.extra_input.setText("shita small")
        self.assertEqual(panel.commands(), ["shita", "small"])

    def test_changed_signal_fires(self):
        panel = self._panel()
        got = []
        panel.changed.connect(lambda: got.append(True))
        panel.anon_chk.setChecked(True)
        panel._select_color("blue")
        self.assertGreaterEqual(len(got), 2)

    def test_theme_switch_keeps_selection(self):
        panel = self._panel()
        panel._select_color("green")
        panel.apply_theme("dark")
        self.assertEqual(panel.color_name, "green")
        self.assertTrue(panel.color_buttons["green"].isChecked())


class CommentUiReflectTest(unittest.TestCase):
    """投稿成功時にコメント一覧と弾幕へ反映する処理"""

    @classmethod
    def setUpClass(cls):
        _App.get()
        try:
            cls.window_cls = _import_player().NicoPlayerWindow
        except Exception as e:
            raise unittest.SkipTest(f"nico_player unavailable: {e}")

    def _host(self):
        host = mock.Mock()
        host.current_comments = []
        host._regenerate_danmaku = mock.Mock()
        host.panel = mock.Mock()
        host.comment_input = mock.Mock()
        host.comment_send_btn = mock.Mock()
        host._set_comment_status = mock.Mock()
        host.current_detail = {"id": "sm9"}
        return host

    def test_posted_comment_is_added_and_danmaku_regenerated(self):
        host = self._host()
        result = {"no": 12, "id": "c", "body": "こんにちは",
                  "commands": ["ue", "big", "red"], "vposMs": 3500,
                  "video_id": "sm9"}
        self.window_cls.on_comment_posted(host, result)

        self.assertEqual(len(host.current_comments), 1)
        comment = host.current_comments[0]
        self.assertEqual(comment["body"], "こんにちは")
        self.assertEqual(comment["pos"], "ue")
        self.assertEqual(comment["size"], "big")
        self.assertEqual(comment["color"], "#FF0000")
        self.assertEqual(comment["vposMs"], 3500)
        host._regenerate_danmaku.assert_called_once()
        host.panel.add_comment.assert_called_once_with(comment)
        host.comment_input.clear.assert_called_once()
        host._set_comment_status.assert_called_once()
        self.assertIn("12", host._set_comment_status.call_args[0][0])
        self.assertFalse(host._comment_sending)

    def test_comment_for_another_video_is_not_added(self):
        host = self._host()
        host.current_detail = {"id": "sm999"}
        self.window_cls.on_comment_posted(host, {
            "no": 1, "body": "別動画", "commands": [], "vposMs": 0,
            "video_id": "sm9"})
        self.assertEqual(host.current_comments, [])
        host.panel.add_comment.assert_not_called()

    def test_failure_shows_message(self):
        host = self._host()
        self.window_cls.on_comment_post_failed(host, "ログインが必要です")
        host._set_comment_status.assert_called_once()
        self.assertIn("ログイン", host._set_comment_status.call_args[0][0])
        self.assertTrue(host._set_comment_status.call_args[1].get("error"))
        self.assertFalse(host._comment_sending)


class DanmakuIntegrationTest(unittest.TestCase):
    """投稿後も 74594fa の弾幕（build_ass_file）をそのまま使うこと"""

    def test_regenerate_uses_build_ass_file(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("def _regenerate_danmaku"):
                    src.index("def _reload_sub_titles")]
        self.assertIn("nico_api.build_ass_file(comments, tmp, font_scale=self.danmaku_scale)",
                      block)
        self.assertIn("os.replace(tmp, path)", block)

    def test_posted_comment_path_regenerates_danmaku(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("def on_comment_posted"):
                    src.index("def on_comment_post_failed")]
        self.assertIn("self.current_comments.append(comment)", block)
        self.assertIn("self.current_comments.sort(", block)
        self.assertIn("self._regenerate_danmaku()", block)


class CommentBarSourceTest(unittest.TestCase):
    def test_bar_is_below_control_bar(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("video_lay.addWidget(self.comment_bar_widget)", src)
        order = [src.index("video_lay.addWidget(self.top_bar_widget)"),
                 src.index("video_lay.addWidget(self.video_container, 1)"),
                 src.index("video_lay.addWidget(self.ctrl_bar_widget)"),
                 src.index("video_lay.addWidget(self.comment_bar_widget)")]
        self.assertEqual(order, sorted(order))

    def test_bar_has_command_input_and_send(self):
        with open(os.path.join(REPO_DIR, "nico_player.py"), encoding="utf-8") as f:
            src = f.read()
        block = src[src.index("self.comment_bar_widget = QWidget()"):
                    src.index("video_lay.addWidget(self.top_bar_widget)")]
        self.assertIn('QPushButton("コマンド")', block)
        self.assertIn('setPlaceholderText("コメントを入力...（Enter で送信）")', block)
        self.assertIn("self.comment_input.returnPressed.connect(self.send_comment)", block)
        self.assertIn('QPushButton("送信")', block)
        self.assertIn("self.comment_send_btn.clicked.connect(self.send_comment)", block)


class HistoryJsonTest(unittest.TestCase):
    DETAIL_FULL = {
        "id": "sm123",
        "title": "履歴テスト",
        "registeredAt": "2026-12-01",
        "viewCount": 10,
        "commentCount": 2,
        "thumb": "https://example.test/t.jpg",
        "owner": {"id": "449061", "name": "黒うさ", "type": "user",
                  "icon_url": "https://example.test/i.jpg"},
    }

    def test_entry_keeps_owner_and_icon(self):
        entry = nico_api.history_entry_from_detail(self.DETAIL_FULL)
        self.assertEqual(entry["owner"], "黒うさ")
        self.assertEqual(entry["owner_id"], "449061")
        self.assertEqual(entry["owner_type"], "user")
        self.assertEqual(entry["owner_icon_url"], "https://example.test/i.jpg")
        self.assertEqual(entry["view"], 10)

    def test_record_and_load_roundtrip(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "history.json")
        nico_api.record_watch_history(self.DETAIL_FULL, path=path)
        other = dict(self.DETAIL_FULL, id="sm124", title="2本目")
        nico_api.record_watch_history(other, path=path)
        # 同じ動画をもう一度観たら先頭へ移る（重複しない）
        nico_api.record_watch_history(self.DETAIL_FULL, path=path)

        items = nico_api.load_history_entries(path=path)
        self.assertEqual([i["id"] for i in items], ["sm123", "sm124"])
        self.assertEqual(items[0]["owner_id"], "449061")

    def test_missing_or_broken_file_returns_empty(self):
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), "none.json")
        self.assertEqual(nico_api.load_history_entries(path=path), [])
        with open(path, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertEqual(nico_api.load_history_entries(path=path), [])

    def test_detail_records_owner_icon_from_metadata(self):
        """視聴ページの owner が null でも metadata.jsonLd からアイコンを拾う"""
        w4 = {
            "video": {
                "id": "sm9", "title": "t", "duration": 10,
                "registeredAt": "2026-01-01T00:00:00+09:00",
                "count": {"view": 1, "comment": 2, "mylist": 3},
                "thumbnail": {"middle": "https://example.test/t.jpg"},
                "isChannelVideo": False,
            },
            "owner": None,
            "tags": {"items": []},
            "client": {},
            "lazy": {},
            "metadata": {"jsonLd": {"owner": {
                "id": "449061", "type": "user", "name": "黒うさ",
                "iconUrl": "https://example.test/icon.jpg"}}},
            "comment": {
                "nvComment": {
                    "server": "https://public.nvcomment.nicovideo.jp",
                    "threadKey": "tk",
                    "params": {"targets": [{"id": "131", "fork": "main"}]},
                },
                "threads": [{"id": 131, "forkLabel": "main", "isPostTarget": True}],
            },
        }
        import html as html_mod
        page = ('<html><head><meta name="server-response" content="%s"></head></html>'
                % html_mod.escape(json.dumps(
                    {"data": {"response": {"$watchV4": {"data": w4}}}}), quote=True))

        class Sess:
            def get(self, url, timeout=None):
                return _FakeResponse(None)

            def post(self, url, json=None, headers=None, timeout=None):
                return _FakeResponse({"data": {"threads": []}})

        sess = Sess()
        sess.get = lambda url, timeout=None: mock.Mock(text=page)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            detail, comments = nico_api.fetch_video_detail_and_comments(
                "https://www.nicovideo.jp/watch/sm9")
        self.assertEqual(detail["owner"]["name"], "黒うさ")
        self.assertEqual(detail["owner"]["icon_url"], "https://example.test/icon.jpg")
        self.assertEqual(detail["comment"]["thread_id"], "131")
        self.assertEqual(detail["comment"]["server"],
                         "https://public.nvcomment.nicovideo.jp")
        entry = nico_api.history_entry_from_detail(detail)
        self.assertEqual(entry["owner_icon_url"], "https://example.test/icon.jpg")


if __name__ == "__main__":
    unittest.main()
