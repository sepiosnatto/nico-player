"""検索結果の投稿者名リンクと、投稿者ID・名前の取得のテスト

実行:
    python -m unittest discover -s tests -t . -v

Qt が必要な部分はオフスクリーン（QT_QPA_PLATFORM=offscreen）で動かす。
Qt が無い環境ではその部分だけ skip する。
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_api  # noqa: E402


def _src(filename="nico_panel.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


# ---------------------------------------------------------------- API 側
class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeSession:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params or {}))
        return _FakeResponse(self.payload, self.status_code)


NVAPI_JSON = {
    "meta": {"status": 200},
    "data": {
        "totalCount": 516262,
        "hasNext": True,
        "items": [
            {
                "id": "sm15630734",
                "title": "『初音ミク』千本桜『オリジナル曲PV』",
                "registeredAt": "2011-09-17T19:00:28+09:00",
                "count": {"view": 18826817, "comment": 1585600},
                "thumbnail": {"middleUrl": "https://example.test/thumb.M"},
                "owner": {"ownerType": "user", "type": "user", "id": "449061", "name": "黒うさ"},
            },
            {
                "id": "so12345",
                "title": "チャンネル動画",
                "registeredAt": "2026-12-01T00:00:00+09:00",
                "count": {"view": 10, "comment": 2},
                "thumbnail": {"url": "https://example.test/ch.jpg"},
                "owner": {"ownerType": "channel", "id": "2632720", "name": "公式チャンネル"},
            },
            {
                "id": "sm999",
                "title": "投稿者非公開",
                "registeredAt": "2020-01-01T00:00:00+09:00",
                "count": {},
                "thumbnail": {},
                "owner": {"ownerType": "hidden", "visibility": "hidden"},
            },
        ],
    },
}


class SearchApiTest(unittest.TestCase):
    """1回の検索で投稿者ID・名前まで取れること"""

    def test_search_returns_owner_id_and_name(self):
        sess = _FakeSession(NVAPI_JSON)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            total, items = nico_api.search_videos("初音ミク")

        self.assertEqual(total, 516262)
        self.assertEqual(len(items), 3)
        first = items[0]
        self.assertEqual(first["owner"], "黒うさ")
        self.assertEqual(first["owner_id"], "449061")
        self.assertEqual(first["owner_type"], "user")
        self.assertEqual(first["date"], "2011-09-17")
        self.assertEqual(first["view"], 18826817)
        self.assertTrue(first["thumb"].startswith("https://"))

        # チャンネル動画は種別が channel / 投稿者非公開は hidden のまま返す
        self.assertEqual(items[1]["owner_type"], "channel")
        self.assertEqual(items[1]["owner_id"], "2632720")
        self.assertEqual(items[2]["owner_type"], "hidden")
        self.assertEqual(items[2]["owner_id"], "")

        url, params = sess.calls[0]
        self.assertIn("nvapi.nicovideo.jp/v2/search/video", url)
        self.assertEqual(params["keyword"], "初音ミク")
        self.assertEqual(params["pageSize"], 100)
        self.assertEqual(params["sortKey"], "viewCount")
        self.assertEqual(params["sortOrder"], "desc")

    def test_tag_search_uses_tag_parameter(self):
        sess = _FakeSession(NVAPI_JSON)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            nico_api.search_videos("ボカロ", is_tag=True)
        _, params = sess.calls[0]
        self.assertEqual(params["tag"], "ボカロ")
        self.assertNotIn("keyword", params)

    def test_sort_keys_map_to_valid_nvapi_names(self):
        # nvapi が受ける名前（publishedAt ではない）
        self.assertEqual(nico_api.SEARCH_SORT_KEYS["-startTime"], ("registeredAt", "desc"))
        self.assertEqual(nico_api.SEARCH_SORT_KEYS["-commentCounter"], ("commentCount", "desc"))
        self.assertEqual(nico_api.SEARCH_SORT_KEYS["-mylistCounter"], ("mylistCount", "desc"))
        sess = _FakeSession(NVAPI_JSON)
        with mock.patch.object(nico_api, "make_requests_session", return_value=sess):
            nico_api.search_videos("x", sort_key="-startTime")
        _, params = sess.calls[0]
        self.assertEqual((params["sortKey"], params["sortOrder"]), ("registeredAt", "desc"))

    def test_falls_back_to_snapshot_with_user_id(self):
        """nvapi が落ちても Snapshot API で一覧は出る（投稿者IDは取れる）"""
        snapshot_json = {
            "meta": {"totalCount": 1},
            "data": [{
                "contentId": "sm1", "title": "t", "viewCounter": 5, "commentCounter": 1,
                "startTime": "2021-01-02T00:00:00+09:00", "thumbnailUrl": "u", "userId": 777,
            }],
        }
        sess = _FakeSession(snapshot_json)
        with mock.patch.object(nico_api, "make_requests_session",
                               return_value=_FakeSession({}, status_code=400)), \
             mock.patch.object(nico_api.requests, "get", return_value=_FakeResponse(snapshot_json)):
            total, items = nico_api.search_videos("x")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["owner_id"], "777")
        self.assertEqual(items[0]["owner_type"], "user")
        self.assertEqual(items[0]["owner"], "")

    def test_other_lists_also_carry_owner_id(self):
        """ホーム/履歴/投稿者/マイリストの項目にも owner_id が入っていること"""
        src = _src("nico_api.py")
        self.assertGreaterEqual(src.count('"owner_id":'), 6)


# ---------------------------------------------------------------- UI 側
def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class RowWidgetTest(unittest.TestCase):
    """検索結果1行のウィジェット（サムネイル・タイトル・投稿者リンク）"""

    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()
        try:
            import PySide6  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def _row(self, **over):
        from nico_panel import VideoRowWidget
        video = {
            "id": "sm15630734", "title": "『初音ミク』千本桜『オリジナル曲PV』",
            "owner": "黒うさ", "owner_id": "449061", "owner_type": "user",
            "date": "2011-09-17", "view": 18826817, "comment": 1585600,
            "thumb": "",
        }
        video.update(over)
        row = VideoRowWidget(video)
        row.show()
        self.app.processEvents()
        self.addCleanup(row.deleteLater)
        return row

    def test_owner_link_is_clickable(self):
        row = self._row()
        self.assertIn('href="owner:user:449061"', row.owner_lbl.text())
        self.assertIn("黒うさ", row.owner_lbl.text())
        self.assertIn('href="profile:user:449061"', row.profile_lbl.text())
        self.assertEqual(row.title_lbl.text(), "『初音ミク』千本桜『オリジナル曲PV』")
        self.assertIn("▶18,826,817", row.meta_lbl.text())
        self.assertIn("💬1,585,600", row.meta_lbl.text())

    def test_owner_link_emits_owner_and_profile(self):
        row = self._row()
        got = {}
        row.owner_requested.connect(lambda i, n, t: got.update(owner=(i, n, t)))
        row.profile_requested.connect(lambda u: got.update(profile=u))
        row._on_link("owner:user:449061")
        row._on_link("profile:user:449061")
        self.assertEqual(got["owner"], ("449061", "黒うさ", "user"))
        self.assertEqual(got["profile"], "https://www.nicovideo.jp/user/449061")

    def test_channel_profile_link(self):
        row = self._row(owner="公式", owner_id="2632720", owner_type="channel")
        got = []
        row.profile_requested.connect(got.append)
        row._on_link("profile:channel:2632720")
        self.assertEqual(got, ["https://www.nicovideo.jp/channel/2632720"])

    def test_hidden_owner_shows_plain_text(self):
        row = self._row(owner="", owner_id="", owner_type="hidden")
        self.assertIn("投稿者非公開", row.owner_lbl.text())
        self.assertNotIn("<a ", row.owner_lbl.text())
        self.assertEqual(row.profile_lbl.text(), "")

    def test_theme_changes_link_color(self):
        row = self._row()
        row.apply_theme("dark")
        self.assertIn("#66b2ff", row.owner_lbl.text())
        row.apply_theme("light")
        self.assertIn("#0066cc", row.owner_lbl.text())

    def test_title_click_plays_video(self):
        from PySide6.QtTest import QTest
        from PySide6.QtCore import Qt, QPoint
        row = self._row()
        played = []
        row.play_requested.connect(played.append)
        QTest.mouseClick(row.title_lbl, Qt.LeftButton, pos=QPoint(10, 8))
        QTest.mouseClick(row.thumb_lbl, Qt.LeftButton, pos=QPoint(10, 10))
        self.assertEqual(played, ["sm15630734", "sm15630734"])

    def test_thumbnail_is_cropped_to_112x63(self):
        from PySide6.QtGui import QPixmap, QColor
        row = self._row()
        pix = QPixmap(320, 180)
        pix.fill(QColor("#123456"))
        row.set_thumb(pix)
        shown = row.thumb_lbl.pixmap()
        self.assertIsNotNone(shown)
        self.assertEqual((shown.width(), shown.height()), (112, 63))


class SearchListTest(unittest.TestCase):
    """検索結果リストに投稿者リンク付きの行が載り、遷移がつながっていること"""

    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()
        try:
            from nico_panel import SidePanelWidget  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def _panel(self):
        from nico_panel import SidePanelWidget
        panel = SidePanelWidget()
        panel.show()
        self.app.processEvents()
        self.addCleanup(panel.deleteLater)
        return panel

    def test_search_rows_use_row_widgets(self):
        from nico_panel import VideoRowWidget
        panel = self._panel()
        items = [
            {"id": "sm1", "title": "動画1", "owner": "黒うさ", "owner_id": "449061",
             "owner_type": "user", "date": "2011-09-17", "view": 10, "comment": 2,
             "thumb": ""},
            {"id": "sm2", "title": "動画2", "owner": "ika", "owner_id": "70391",
             "owner_type": "user", "date": "2007-09-20", "view": 20, "comment": 3,
             "thumb": ""},
        ]
        panel._on_search_loaded(2, items, "テスト 全2件（1ページ目）", False)
        self.app.processEvents()
        self.assertEqual(panel.search_list.count(), 2)
        row = panel.search_list.itemWidget(panel.search_list.item(0))
        self.assertIsInstance(row, VideoRowWidget)
        self.assertIn('href="owner:user:449061"', row.owner_lbl.text())
        # タイトルは行のデータと一致し、クリック先の動画IDも持っている
        self.assertEqual(row.video_id, "sm1")
        self.assertIn("2", panel.search_status.text())

    def test_owner_videos_navigation_uses_user_id(self):
        panel = self._panel()
        panel._execute_search = mock.Mock()
        panel.open_owner_videos("449061", "黒うさ", "user")
        self.assertEqual(panel.search_mode, "user")
        self.assertEqual(panel.search_query, "449061")
        self.assertEqual(panel.search_owner_name, "黒うさ")
        self.assertTrue(panel._execute_search.called)

    def test_channel_owner_opens_browser(self):
        panel = self._panel()
        with mock.patch("nico_panel.webbrowser.open") as opened:
            panel.open_owner_videos("2632720", "公式", "channel")
        opened.assert_called_once_with("https://www.nicovideo.jp/channel/2632720")

    def test_search_list_source_uses_item_widget(self):
        src = _src()
        self.assertIn("self.search_list.setItemWidget(item, row)", src)
        self.assertIn("row.owner_requested.connect(self.open_owner_videos)", src)


if __name__ == "__main__":
    unittest.main()
