"""マイページ（マイリスト／フォロー）・マイリスト追加・連続再生のテスト

実行:
    python -m unittest discover -s tests -t . -v

mpv / GUI を実際に起動しない（Qt が使えない環境でも検査できる）ように、
ソースの静的検査と、偽セッションを差し込んだ API 単体の検査、
純粋関数（自然終了の判定）の検査で確かめる。
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_api  # noqa: E402


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- API 側
class _FakeCookie:
    def __init__(self, name):
        self.name = name


class _FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload if payload is not None else {}
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, get_res=None, post_res=None, logged_in=True):
        self.cookies = [_FakeCookie("user_session_dummy")] if logged_in else []
        self._get_res = get_res
        self._post_res = post_res
        self.post_calls = []

    def get(self, url, headers=None, timeout=None):
        return self._get_res

    def post(self, url, headers=None, json=None, timeout=None):
        self.post_calls.append((url, json))
        return self._post_res


class FetchMyMylistsTest(unittest.TestCase):
    def test_parses_mylists(self):
        payload = {"data": {"mylists": [
            {"id": 123, "name": "あとで見る", "itemCount": 42},
            {"id": "999", "name": "お気に入り", "itemsCount": 3},
        ]}}
        sess = _FakeSession(get_res=_FakeResponse(payload))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            mylists = nico_api.fetch_my_mylists()
        self.assertEqual([m["id"] for m in mylists], ["123", "999"])
        self.assertEqual(mylists[0]["name"], "あとで見る")
        self.assertEqual(mylists[0]["item_count"], 42)
        self.assertEqual(mylists[1]["item_count"], 3)

    def test_requires_login_cookie(self):
        sess = _FakeSession(get_res=_FakeResponse({}), logged_in=False)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            with self.assertRaises(nico_api.MylistError):
                nico_api.fetch_my_mylists()

    def test_401_is_login_error(self):
        sess = _FakeSession(get_res=_FakeResponse({}, status_code=401))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            with self.assertRaises(nico_api.MylistError) as ctx:
                nico_api.fetch_my_mylists()
        self.assertIn("ログイン", ctx.exception.message)


class AddToMylistTest(unittest.TestCase):
    def test_posts_item_id(self):
        # 本式は JSON ボディではなくクエリパラメータで itemId を渡す
        sess = _FakeSession(post_res=_FakeResponse({}, status_code=201))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            msg = nico_api.add_video_to_mylist("55", "sm9")
        self.assertIn("追加しました", msg)
        url, body = sess.post_calls[0]
        self.assertTrue(url.endswith("/v1/users/me/mylists/55/items?itemId=sm9"))
        self.assertIsNone(body)

    def test_duplicate_is_reported(self):
        payload = {"meta": {"status": 400, "errorCode": "MYLIST_ALREADY_EXISTS"}}
        sess = _FakeSession(post_res=_FakeResponse(payload, status_code=400))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            with self.assertRaises(nico_api.MylistError) as ctx:
                nico_api.add_video_to_mylist("55", "sm9")
        self.assertIn("すでに", ctx.exception.message)

    def test_401_is_login_error(self):
        sess = _FakeSession(post_res=_FakeResponse({}, status_code=401))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            with self.assertRaises(nico_api.MylistError) as ctx:
                nico_api.add_video_to_mylist("55", "sm9")
        self.assertIn("ログイン", ctx.exception.message)


class _UrlRecordingSession(_FakeSession):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.get_urls = []

    def get(self, url, headers=None, timeout=None, **kwargs):
        self.get_urls.append(url)
        return self._get_res


class FetchMyMylistContentsTest(unittest.TestCase):
    def test_parses_playlist_items(self):
        payload = {"data": {
            "playlist": {"title": "テスト用"},
            "items": [
                {"video": {
                    "id": "sm9", "title": "動画A",
                    "count": {"view": 10, "comment": 2},
                    "thumbnail": {"middleUrl": "https://example.com/a.jpg"},
                    "owner": {"id": 123, "name": "投稿者", "ownerType": "user"},
                    "registeredAt": "2026-01-02T00:00:00+09:00",
                }},
                {"content": {"id": "sm10", "title": "動画B"}},
                {"id": "sm11", "title": "動画C"},
            ],
        }}
        sess = _UrlRecordingSession(get_res=_FakeResponse(payload))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            name, items = nico_api.fetch_my_mylist_contents("777")
        self.assertEqual(name, "テスト用")
        self.assertEqual([v["id"] for v in items], ["sm9", "sm10", "sm11"])
        self.assertEqual(items[0]["owner"], "投稿者")
        self.assertEqual(items[0]["owner_id"], "123")
        self.assertEqual(items[0]["view"], 10)
        self.assertEqual(items[0]["date"], "2026-01-02")
        self.assertIn("/v1/playlist/mylist/777", sess.get_urls[0])

    def test_deflist_uses_watch_later(self):
        sess = _UrlRecordingSession(
            get_res=_FakeResponse({"data": {"items": []}}))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            nico_api.fetch_my_mylist_contents("deflist")
        self.assertIn("/v1/playlist/watch-later", sess.get_urls[0])

    def test_403_falls_back_to_public_endpoint(self):
        sess = _UrlRecordingSession(get_res=_FakeResponse({}, status_code=403))
        fallback = mock.Mock(return_value=("予備", [{"id": "sm1"}]))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess), \
                mock.patch.object(nico_api, "_fetch_mylist_contents_fallback", fallback):
            name, items = nico_api.fetch_my_mylist_contents("777")
        self.assertEqual(name, "予備")
        self.assertEqual(len(items), 1)
        fallback.assert_called_once()


class FetchMyFollowingsTest(unittest.TestCase):
    def test_parses_relationship_users(self):
        payload = {"data": {
            "summary": {"followees": 42, "followers": 3, "hasNext": True,
                        "cursor": "x"},
            "items": [
                {"type": "relationship", "id": 12345, "nickname": "投稿者A",
                 "icons": {"small": "https://example.com/s.jpg",
                           "large": "https://example.com/l.jpg"},
                 "shortDescription": "よろしく", "isPremium": True},
                {"type": "relationship", "id": 678, "nickname": "投稿者B",
                 "icons": {}, "strippedDescription": "説明B"},
            ],
        }}
        sess = _UrlRecordingSession(get_res=_FakeResponse(payload))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            items, has_next, total = nico_api.fetch_my_followings(2)
        self.assertEqual(total, 42)
        self.assertTrue(has_next)
        self.assertEqual([u["name"] for u in items], ["投稿者A", "投稿者B"])
        self.assertEqual(items[0]["id"], "12345")
        self.assertEqual(items[0]["icon_url"], "https://example.com/s.jpg")
        self.assertEqual(items[0]["description"], "よろしく")
        self.assertEqual(items[1]["description"], "説明B")
        self.assertIn("/v1/users/me/following/users", sess.get_urls[0])

    def test_requires_login(self):
        sess = _UrlRecordingSession(get_res=_FakeResponse({}), logged_in=False)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            with self.assertRaises(nico_api.MylistError):
                nico_api.fetch_my_followings(1)


class FetchUserSeriesTest(unittest.TestCase):
    def test_parses_series_list(self):
        payload = {"data": {"totalCount": 2, "items": [
            {"id": 123, "title": "実況シリーズ", "description": "説明",
             "thumbnailUrl": "https://example.com/s.jpg", "itemsCount": 12,
             "isListed": True},
            {"id": 456, "title": "歌ってみた", "itemsCount": 3},
        ]}}
        sess = _UrlRecordingSession(get_res=_FakeResponse(payload))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            total, items = nico_api.fetch_user_series("999")
        self.assertEqual(total, 2)
        self.assertEqual(items[0]["id"], "123")
        self.assertEqual(items[0]["title"], "実況シリーズ")
        self.assertEqual(items[0]["item_count"], 12)
        self.assertEqual(items[0]["thumb"], "https://example.com/s.jpg")
        self.assertIn("/v1/users/999/series", sess.get_urls[0])


class FetchSeriesVideosTest(unittest.TestCase):
    def test_parses_episodes_in_order(self):
        payload = {"data": {
            "detail": {"id": 123, "title": "実況シリーズ"},
            "totalCount": 2,
            "items": [
                {"meta": {}, "video": {
                    "id": "sm1", "title": "第1話",
                    "count": {"view": 5, "comment": 1},
                    "thumbnail": {"middleUrl": "https://example.com/1.jpg"},
                    "owner": {"id": 999, "name": "投稿者", "ownerType": "user"},
                    "registeredAt": "2026-01-01T00:00:00+09:00"}},
                {"meta": {}, "video": {"id": "sm2", "title": "第2話"}},
            ]}}
        sess = _UrlRecordingSession(get_res=_FakeResponse(payload))
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            title, total, items = nico_api.fetch_series_videos("123")
        self.assertEqual(title, "実況シリーズ")
        self.assertEqual(total, 2)
        self.assertEqual([v["id"] for v in items], ["sm1", "sm2"])
        self.assertEqual(items[0]["owner"], "投稿者")
        self.assertIn("/v2/series/123", sess.get_urls[0])


class OwnerViewStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _src("nico_panel.py")

    def test_owner_links_open_drilldown(self):
        self.assertIn("self.pane_stack = QStackedWidget()", self.src)
        self.assertIn("self.open_owner_view(owner_id, owner_name)", self.src)
        self.assertIn("def close_owner_view(self):", self.src)

    def test_series_flow_uses_queue_play(self):
        self.assertIn("nico_api.fetch_user_series(uid, 1)", self.src)
        self.assertIn("nico_api.fetch_series_videos(sid, pg)", self.src)
        self.assertIn("def _play_series_at(self, index", self.src)


class FollowingsTabStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _src("nico_panel.py")

    def test_follow_page_is_real_list(self):
        self.assertIn("self.followings_list = QListWidget()", self.src)
        self.assertNotIn("フォロー中リストは次のステップで実装します", self.src)

    def test_follow_loads_lazily_and_paginates(self):
        self.assertIn('if view == "follow" and not self.followings_loaded_once:',
                      self.src)
        self.assertIn("nico_api.fetch_my_followings(pg)", self.src)
        self.assertIn("row.clicked.connect(self.open_owner_videos)", self.src)


# ---------------------------------------------------------------- パネル側
class MypageTabStaticTest(unittest.TestCase):
    def setUp(self):
        self.src = _src("nico_panel.py")

    def test_mypage_tab_is_built_last(self):
        # 既存タブの番号（検索=3）を変えないよう、マイページは最後に追加する
        self.assertIn("self._build_mypage_tab()", self.src)
        self.assertIn('addTab(w, "👤 マイページ")', self.src)
        self.assertLess(self.src.index("self._build_search_tab()"),
                        self.src.index("self._build_mypage_tab()"))

    def test_mypage_has_mylist_follow_switch(self):
        self.assertIn('QPushButton("マイリスト")', self.src)
        self.assertIn('QPushButton("フォロー")', self.src)
        self.assertIn("def _set_mypage_view", self.src)

    def test_mypage_loads_on_first_open(self):
        self.assertIn("if idx == 4 and not self.mypage_loaded_once:", self.src)
        self.assertIn("nico_api.fetch_my_mylists()", self.src)
        self.assertIn("nico_api.fetch_my_mylist_contents(", self.src)

    def test_mylist_videos_play_with_queue(self):
        self.assertIn("play_queue_requested = Signal(str, list, int)", self.src)
        self.assertIn("self.play_queue_requested.emit(ids[index], list(ids), index)",
                      self.src)

    def test_row_context_menu_adds_to_mylist(self):
        self.assertIn("mylist_menu_requested = Signal(str, object)", self.src)
        self.assertIn('sub = menu.addMenu("マイリストに追加")', self.src)
        self.assertIn("nico_api.add_video_to_mylist(mylist_id, video_id)", self.src)


# ---------------------------------------------------------------- 本体側
def _import_player_module():
    """mpv / yt_dlp をダミーに差し替えて nico_player を読み込む（GUI は作らない）"""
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
        import nico_player
    except Exception:
        return None
    return nico_player


class ContplayStaticTest(unittest.TestCase):
    def setUp(self):
        self.src = _src("nico_player.py")

    def test_contplay_button_next_to_repeat(self):
        self.assertIn("self.contplay_btn = QPushButton()", self.src)
        self.assertIn("self.contplay_btn.setCheckable(True)", self.src)
        bar = self.src.index("ctrl_bar.addWidget(self.repeat_btn)")
        self.assertIn("ctrl_bar.addWidget(self.contplay_btn)",
                      self.src[bar:bar + 200])

    def test_panel_queue_signal_is_connected(self):
        self.assertIn("self.panel.play_queue_requested.connect(self.play_from_queue)",
                      self.src)

    def test_end_file_emits_queue_next(self):
        self.assertIn("queue_next_requested = Signal()", self.src)
        self.assertIn("self.signals.queue_next_requested.emit()", self.src)
        self.assertIn("_is_natural_end(event, self.current_pos, self.duration_sec)",
                      self.src)

    def test_plain_load_clears_queue(self):
        block = self.src[self.src.index("def load_video"):]
        block = block[:block.index("def worker")]
        self.assertIn("if not self._queue_hop:", block)
        self.assertIn("self._play_queue = []", block)

    def test_next_respects_toggles(self):
        block = self.src[self.src.index("def _on_queue_next_requested"):]
        block = block[:block.index("self.load_video(self._play_queue[nxt])")]
        self.assertIn("self.contplay_btn.isChecked()", block)
        self.assertIn("self.repeat_btn.isChecked()", block)

    def test_eof_reached_also_requests_next(self):
        # keep-open=yes では自然終了で end-file（EOF）が来ないため、
        # eof-reached 側からも次送りを頼む。二重発火ガードも要る
        self.assertGreaterEqual(self.src.count("queue_next_requested.emit()"), 2)
        self.assertIn("再生中の動画がキュー位置と違うため", self.src)


class NaturalEndTest(unittest.TestCase):
    """_is_natural_end: 理由が取れればそれを、取れなければ位置で判定する"""

    @classmethod
    def setUpClass(cls):
        cls.mod = _import_player_module()

    def setUp(self):
        if self.mod is None:
            self.skipTest("nico_player を読み込めない環境")

    def test_reason_eof_is_natural(self):
        ev = types.SimpleNamespace(data={"reason": 0})
        self.assertTrue(self.mod._is_natural_end(ev, 12.0, 600.0))

    def test_reason_stop_is_not_natural(self):
        ev = types.SimpleNamespace(data={"reason": 2})
        self.assertFalse(self.mod._is_natural_end(ev, 599.0, 600.0))

    def test_reason_attribute_style(self):
        ev = types.SimpleNamespace(data=types.SimpleNamespace(reason=0))
        self.assertTrue(self.mod._is_natural_end(ev, 0.0, 600.0))

    def test_no_reason_uses_position(self):
        ev = types.SimpleNamespace(data=None)
        self.assertTrue(self.mod._is_natural_end(ev, 599.0, 600.0))
        self.assertFalse(self.mod._is_natural_end(ev, 300.0, 600.0))

    def test_no_reason_short_video_is_not_natural(self):
        ev = types.SimpleNamespace(data=None)
        self.assertFalse(self.mod._is_natural_end(ev, 9.5, 10.0))


class ContplayIconTest(unittest.TestCase):
    def test_icon_registered(self):
        src = _src("nico_icons.py")
        self.assertIn('"contplay"', src)
        self.assertIn('elif name == "contplay":', src)


if __name__ == "__main__":
    unittest.main()
