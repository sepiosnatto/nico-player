"""シリーズ（前後の動画）機能の単体テスト

実行:
    python -m unittest discover -s tests -t . -v

watch/lazy API の応答は 2026-12 に実際の動画（sm39872831 / sm39908404 /
sm47108957）で確認した形をそのまま使っている。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nico_api  # noqa: E402


def _video(vid, title):
    """watch/lazy が返す動画オブジェクトの抜粋（実際はもっと多くのキーを持つ）"""
    return {
        "type": "essential",
        "id": vid,
        "contentType": "long",
        "title": title,
        "duration": 1280,
        "count": {"view": 100, "comment": 10, "mylist": 1, "like": 5},
    }


class ParseSeriesFromLazyTest(unittest.TestCase):
    def test_middle_video_has_prev_and_next(self):
        resp = {
            "meta": {"status": 200},
            "data": {
                "owner": {"type": "user", "id": 43820659},
                "series": {
                    "id": 289833,
                    "title": "SCP解説動画",
                    "description": "",
                    "thumbnailUrl": "https://example.com/t.jpg",
                    "video": {
                        "prev": _video("sm39872831", "【SCP解説】SCP-4338【ヴァルカン、破滅なるもの】"),
                        "next": _video("sm39943159", "【SCP解説】SCP-1487【美しき骨】"),
                        "first": _video("sm39872831", "【SCP解説】SCP-4338"),
                    },
                },
            },
        }
        s = nico_api.parse_series_from_lazy(resp)
        self.assertEqual(s["id"], 289833)
        self.assertEqual(s["title"], "SCP解説動画")
        self.assertEqual(s["prev"]["id"], "sm39872831")
        self.assertEqual(s["prev"]["title"], "【SCP解説】SCP-4338【ヴァルカン、破滅なるもの】")
        self.assertEqual(s["next"]["id"], "sm39943159")
        self.assertEqual(s["next"]["title"], "【SCP解説】SCP-1487【美しき骨】")

    def test_first_video_has_no_prev(self):
        resp = {"data": {"series": {
            "id": 289833, "title": "SCP解説動画",
            "video": {"prev": None, "next": _video("sm39908404", "次"), "first": _video("sm39872831", "今")},
        }}}
        s = nico_api.parse_series_from_lazy(resp)
        self.assertIsNone(s["prev"])
        self.assertEqual(s["next"]["id"], "sm39908404")

    def test_last_video_has_no_next(self):
        resp = {"data": {"series": {
            "id": 552873, "title": "レトロゲーム紹介&レビュー",
            "video": {"prev": _video("sm47106767", "前"), "next": None, "first": _video("sm47106767", "前")},
        }}}
        s = nico_api.parse_series_from_lazy(resp)
        self.assertEqual(s["prev"]["id"], "sm47106767")
        self.assertIsNone(s["next"])

    def test_no_series_returns_none(self):
        self.assertIsNone(nico_api.parse_series_from_lazy({"data": {"owner": {}, "series": None}}))
        self.assertIsNone(nico_api.parse_series_from_lazy({"data": {}}))
        self.assertIsNone(nico_api.parse_series_from_lazy({}))
        self.assertIsNone(nico_api.parse_series_from_lazy(None))
        self.assertIsNone(nico_api.parse_series_from_lazy("unexpected"))

    def test_accepts_data_body_directly(self):
        s = nico_api.parse_series_from_lazy(
            {"series": {"id": 1, "title": "テスト", "video": {"prev": None, "next": None}}}
        )
        self.assertEqual(s["id"], 1)
        self.assertEqual(s["title"], "テスト")

    def test_video_without_id_is_treated_as_missing(self):
        resp = {"data": {"series": {
            "id": 1, "title": "テスト",
            "video": {"prev": {"title": "IDなし"}, "next": None},
        }}}
        self.assertIsNone(nico_api.parse_series_from_lazy(resp)["prev"])


class FetchSeriesInfoTest(unittest.TestCase):
    class _FakeResponse:
        def __init__(self, status_code=200, payload=None):
            self.status_code = status_code
            self._payload = payload or {}

        def json(self):
            return self._payload

    class _FakeSession:
        def __init__(self, response):
            self.response = response
            self.calls = []

        def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

    def test_posts_to_watch_lazy_with_key_and_track_id(self):
        payload = {"data": {"series": {
            "id": 289833, "title": "SCP解説動画",
            "video": {"prev": None, "next": _video("sm39908404", "次")},
        }}}
        sess = self._FakeSession(self._FakeResponse(200, payload))
        s = nico_api.fetch_series_info(sess, "sm39872831", "TRACK123", "KEY456")

        self.assertEqual(len(sess.calls), 1)
        url, kw = sess.calls[0]
        self.assertEqual(url, "https://nvapi.nicovideo.jp/v4/watch/lazy/sm39872831")
        body = kw["json"]
        self.assertEqual(body["actionTrackId"], "TRACK123")
        self.assertEqual(body["keyToken"], "KEY456")
        self.assertIs(body["noSideEffect"], True)
        self.assertEqual(kw["headers"]["X-Frontend-Id"], "6")
        self.assertEqual(s["next"]["id"], "sm39908404")

    def test_missing_tokens_skip_request(self):
        sess = self._FakeSession(self._FakeResponse())
        self.assertIsNone(nico_api.fetch_series_info(sess, "sm1", "", "KEY"))
        self.assertIsNone(nico_api.fetch_series_info(sess, "sm1", "TRACK", ""))
        self.assertEqual(sess.calls, [])

    def test_http_error_returns_none(self):
        sess = self._FakeSession(self._FakeResponse(403, {}))
        self.assertIsNone(nico_api.fetch_series_info(sess, "sm1", "TRACK", "KEY"))

    def test_network_exception_returns_none(self):
        sess = self._FakeSession(RuntimeError("boom"))
        self.assertIsNone(nico_api.fetch_series_info(sess, "sm1", "TRACK", "KEY"))


class SeriesPanelTest(unittest.TestCase):
    """概要タブのシリーズ表示（Qt はオフスクリーンで動かす）"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
        except ImportError as e:  # Qt の共有ライブラリが無い環境ではスキップ
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")
        cls.app = QApplication.instance() or QApplication([])

    def _make_panel(self):
        from nico_panel import SidePanelWidget
        return SidePanelWidget()

    def test_hidden_when_no_series(self):
        p = self._make_panel()
        p.set_video_detail({"title": "t", "series": None})
        self.assertTrue(p.series_box.isHidden())

    def test_series_with_both_neighbors(self):
        p = self._make_panel()
        p.set_video_detail({
            "title": "t",
            "series": {
                "id": 289833, "title": "SCP解説動画",
                "prev": {"id": "sm39872831", "title": "前の回"},
                "next": {"id": "sm39943159", "title": "次の回"},
            },
        })
        self.assertFalse(p.series_box.isHidden())
        self.assertIn("SCP解説動画", p.series_title_lbl.text())
        self.assertTrue(p.series_prev_btn.isEnabled())
        self.assertTrue(p.series_next_btn.isEnabled())
        self.assertIn("前の回", p.series_prev_btn.toolTip())
        self.assertIn("次の回", p.series_next_btn.toolTip())

        played = []
        p.play_requested.connect(played.append)
        p.series_prev_btn.click()
        p.series_next_btn.click()
        self.assertEqual(played, ["sm39872831", "sm39943159"])

    def test_first_video_disables_prev(self):
        p = self._make_panel()
        p.set_video_detail({
            "title": "t",
            "series": {"id": 1, "title": "シリーズ名", "prev": None,
                       "next": {"id": "sm2", "title": "次"}},
        })
        self.assertFalse(p.series_prev_btn.isEnabled())
        self.assertTrue(p.series_next_btn.isEnabled())
        self.assertIn("最初", p.series_prev_btn.toolTip())

    def test_last_video_disables_next(self):
        p = self._make_panel()
        p.set_video_detail({
            "title": "t",
            "series": {"id": 1, "title": "シリーズ名",
                       "prev": {"id": "sm1", "title": "前"}, "next": None},
        })
        self.assertTrue(p.series_prev_btn.isEnabled())
        self.assertFalse(p.series_next_btn.isEnabled())
        self.assertIn("最後", p.series_next_btn.toolTip())

    def test_loading_video_without_series_hides_again(self):
        p = self._make_panel()
        p.set_video_detail({
            "title": "t",
            "series": {"id": 1, "title": "シリーズ名",
                       "prev": {"id": "sm1", "title": "前"},
                       "next": {"id": "sm2", "title": "次"}},
        })
        p.set_video_detail({"title": "t2", "series": None})
        self.assertTrue(p.series_box.isHidden())
        self.assertEqual(p.series_prev_id, "")
        self.assertEqual(p.series_next_id, "")


if __name__ == "__main__":
    unittest.main()
