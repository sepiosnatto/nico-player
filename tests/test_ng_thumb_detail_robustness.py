"""NG判定の性能・サムネイル取得・詳細取得の壊れにくさのテスト

- NGワードの正規化・正規表現コンパイルは一度だけ（全件で使い回す）
- 画像取得はサイズ上限付きストリーミング、キャッシュは LRU で少しずつ捨てる
- 動画詳細取得は構造が変わっても取れた部分だけ返す

実行:
    python -m unittest discover -s tests -t . -v
"""

import html as html_mod
import json
import os
import sys
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import nico_api  # noqa: E402
import nico_ng  # noqa: E402


def _comment(body="テスト", score=0, user_id="", vpos=1000):
    return {"vposMs": vpos, "body": body, "pos": "naka", "color": "#FFFFFF",
            "size": "medium", "score": score, "userId": user_id}


class NgCompileOnceTest(unittest.TestCase):
    def test_words_normalized_once_for_all_comments(self):
        comments = [_comment(f"コメント{i}") for i in range(50)]
        with mock.patch.object(nico_ng, "normalize_ng_words",
                               wraps=nico_ng.normalize_ng_words) as spy:
            nico_ng.filter_comments(
                comments, level="off", ng_words=["荒らし", "/あ{3,}/"])
        self.assertEqual(spy.call_count, 1)

    def test_regex_compiled_once_for_all_comments(self):
        comments = [_comment(f"コメント{i}") for i in range(50)]
        with mock.patch.object(nico_ng.re, "compile",
                               wraps=nico_ng.re.compile) as spy:
            nico_ng.filter_comments(
                comments, level="off", ng_words=["/あ{3,}/", "/い{2,}/"])
        self.assertEqual(spy.call_count, 2)

    def test_body_normalized_once_per_comment(self):
        comments = [_comment(f"コメント{i}") for i in range(20)]
        with mock.patch.object(nico_ng, "_search_text",
                               wraps=nico_ng._search_text) as spy:
            nico_ng.filter_comments(
                comments, level="off",
                ng_words=["荒らし", "spam", "/あ{3,}/"])
        # ワード側2件 + 本文20件（コメント×ワード数にはならない）
        self.assertEqual(spy.call_count, 22)

    def test_filter_behavior_unchanged(self):
        comments = [
            _comment("ふつう", user_id="1"),
            _comment("ＧＧです", user_id="2"),
            _comment("ああああ", user_id="3"),
            _comment("(未完成の式", user_id="4"),
            _comment("NGの人", user_id="5"),
            _comment("スコア低", score=-9999, user_id="6"),
        ]
        filtered = nico_ng.filter_comments(
            comments, level="medium",
            ng_words=["gg", "/あ{3,}/", "/(未完成/"], ng_user_ids=["5"])
        self.assertEqual([c["body"] for c in filtered], ["ふつう"])

    def test_match_ng_word_still_works(self):
        self.assertTrue(nico_ng.match_ng_word("これは荒らしです", "荒らし"))
        self.assertTrue(nico_ng.match_ng_word("あああ", "/あ{3,}/"))
        self.assertTrue(nico_ng.match_ng_word("(未完成", "/(未完成/"))
        self.assertFalse(nico_ng.match_ng_word("関係ない", "荒らし"))
        self.assertFalse(nico_ng.match_ng_word("", "荒らし"))
        self.assertFalse(nico_ng.match_ng_word("なにか", ""))

    def test_regex_search_length_is_capped(self):
        long_body = "あ" * (nico_ng.MAX_REGEX_SEARCH_LENGTH + 100) + "秘密"
        # 上限より後ろにあるものは正規表現では見つけない（暴走対策）
        self.assertFalse(nico_ng.match_ng_word(long_body, "/秘密/"))
        # ふつうのワード（部分一致）には上限を適用しない
        self.assertTrue(nico_ng.match_ng_word(long_body, "秘密"))


class _FakeImageResponse:
    def __init__(self, chunks, status_code=200, headers=None):
        self._chunks = chunks
        self.status_code = status_code
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size=8192):
        yield from self._chunks


class FetchImageBytesTest(unittest.TestCase):
    def _fetch(self, response, **kwargs):
        with mock.patch.object(nico_api.requests, "get",
                               return_value=response) as get:
            data = nico_api.fetch_image_bytes(
                "https://example.test/t.jpg", **kwargs)
        # ストリーミングで読んでいること
        self.assertTrue(get.call_args.kwargs.get("stream"))
        return data

    def test_returns_body(self):
        res = _FakeImageResponse([b"abc", b"def"])
        self.assertEqual(self._fetch(res), b"abcdef")

    def test_over_limit_is_dropped(self):
        res = _FakeImageResponse([b"x" * 60, b"y" * 60])
        self.assertEqual(self._fetch(res, max_bytes=100), b"")

    def test_declared_length_over_limit_is_dropped_early(self):
        res = _FakeImageResponse([b"x"], headers={"Content-Length": "9999"})
        self.assertEqual(self._fetch(res, max_bytes=100), b"")

    def test_non_200_and_errors_return_empty(self):
        res = _FakeImageResponse([b"x"], status_code=404)
        self.assertEqual(self._fetch(res), b"")
        with mock.patch.object(nico_api.requests, "get",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(
                nico_api.fetch_image_bytes("https://example.test/t.jpg"), b"")
        self.assertEqual(nico_api.fetch_image_bytes(""), b"")


class BoundedCacheTest(unittest.TestCase):
    def test_evicts_oldest_gradually(self):
        cache = nico_api.BoundedCache(3)
        for i in range(5):
            cache[f"k{i}"] = i
        self.assertEqual(len(cache), 3)
        self.assertNotIn("k0", cache)
        self.assertNotIn("k1", cache)
        self.assertEqual(cache["k4"], 4)

    def test_recently_used_survives(self):
        cache = nico_api.BoundedCache(3)
        cache["a"] = 1
        cache["b"] = 2
        cache["c"] = 3
        self.assertEqual(cache["a"], 1)  # 参照で新しくなる
        cache["d"] = 4
        self.assertIn("a", cache)
        self.assertNotIn("b", cache)

    def test_update_existing_and_clear(self):
        cache = nico_api.BoundedCache(2)
        cache["a"] = 1
        cache["a"] = 10
        self.assertEqual(len(cache), 1)
        self.assertEqual(cache.get("a"), 10)
        self.assertIsNone(cache.get("missing"))
        cache.clear()
        self.assertEqual(len(cache), 0)


class _FakeResponse:
    def __init__(self, payload=None, text="", status_code=200):
        self._payload = payload
        self.text = text
        self.status_code = status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _page(w4):
    return ('<html><head><meta name="server-response" content="%s">'
            '</head></html>'
            % html_mod.escape(json.dumps(
                {"data": {"response": {"$watchV4": {"data": w4}}}}),
                quote=True))


def _full_w4():
    return {
        "video": {
            "id": "sm9", "title": "タイトル", "duration": 123,
            "description": "概要",
            "registeredAt": "2026-01-01T00:00:00+09:00",
            "count": {"view": 10, "comment": 2, "mylist": 3},
            "thumbnail": {"middle": "https://example.test/t.jpg"},
            "isChannelVideo": False,
        },
        "owner": {"id": "449061", "nickname": "黒うさ", "ownerType": "user",
                  "iconUrl": "https://example.test/icon.jpg"},
        "tags": {"items": [{"name": "タグ1"}, {"name": "タグ2"}]},
        "client": {}, "lazy": {},
        "comment": {
            "nvComment": {
                "server": "https://public.nvcomment.nicovideo.jp",
                "threadKey": "tk",
                "params": {"targets": [{"id": "131", "fork": "main"}]},
            },
            "threads": [{"id": 131, "isPostTarget": True}],
        },
    }


class _FakeSession:
    def __init__(self, page_text, post_payload=None, post_error=False):
        self._page_text = page_text
        self._post_payload = post_payload
        self._post_error = post_error

    def get(self, url, timeout=None):
        return _FakeResponse(text=self._page_text)

    def post(self, url, json=None, headers=None, timeout=None):
        if self._post_error:
            raise RuntimeError("comment api down")
        return _FakeResponse(self._post_payload)


class DetailRobustnessTest(unittest.TestCase):
    def _fetch(self, sess):
        with mock.patch.object(nico_api, "make_requests_session",
                               return_value=sess):
            return nico_api.fetch_video_detail_and_comments(
                "https://www.nicovideo.jp/watch/sm9")

    def test_full_detail_and_comments(self):
        payload = {"data": {"threads": [{"comments": [
            {"vposMs": 2000, "body": "2番目", "commands": ["ue", "red"],
             "no": 2, "userId": "u2", "score": 0},
            {"vposMs": 1000, "body": "1番目", "commands": [],
             "no": 1, "userId": "u1", "score": -10},
        ]}]}}
        detail, comments = self._fetch(_FakeSession(_page(_full_w4()), payload))
        self.assertEqual(detail["title"], "タイトル")
        self.assertEqual(detail["tags"], ["タグ1", "タグ2"])
        self.assertEqual(detail["owner"]["name"], "黒うさ")
        self.assertEqual(detail["comment"]["thread_id"], "131")
        self.assertEqual([c["body"] for c in comments], ["1番目", "2番目"])
        self.assertEqual(comments[1]["pos"], "ue")

    def test_missing_comment_section_keeps_detail(self):
        w4 = _full_w4()
        del w4["comment"]
        detail, comments = self._fetch(_FakeSession(_page(w4)))
        self.assertEqual(detail["title"], "タイトル")
        self.assertEqual(detail["comment"],
                         {"server": "", "thread_id": "", "thread_key": ""})
        self.assertEqual(comments, [])

    def test_comment_api_failure_keeps_detail(self):
        detail, comments = self._fetch(
            _FakeSession(_page(_full_w4()), post_error=True))
        self.assertEqual(detail["title"], "タイトル")
        self.assertEqual(detail["comment"]["thread_id"], "131")
        self.assertEqual(comments, [])

    def test_broken_structure_returns_defaults(self):
        for page_text in (
            "<html><body>メタ情報なし</body></html>",
            _page(None),
            _page({"video": "壊れている", "comment": [1, 2, 3]}),
            _page({"video": {"id": "sm1", "duration": "abc",
                             "count": "x", "thumbnail": None,
                             "registeredAt": 20260101},
                   "tags": {"items": ["文字列", {"name": "ok"}]}}),
        ):
            detail, comments = self._fetch(_FakeSession(page_text))
            self.assertIn("title", detail)
            self.assertIn("owner", detail)
            self.assertIn("comment", detail)
            self.assertEqual(comments, [])

    def test_partial_detail_is_kept(self):
        w4 = {"video": {"id": "sm1", "title": "だけある"}}
        detail, comments = self._fetch(_FakeSession(_page(w4)))
        self.assertEqual(detail["id"], "sm1")
        self.assertEqual(detail["title"], "だけある")
        self.assertEqual(detail["owner"]["name"], "投稿者不明")
        self.assertEqual(comments, [])

    def test_broken_comment_items_are_skipped(self):
        payload = {"data": {"threads": [
            "壊れたスレッド",
            {"comments": ["壊れたコメント",
                          {"vposMs": "x", "body": "生きてる",
                           "commands": [123, None]}]},
        ]}}
        detail, comments = self._fetch(_FakeSession(_page(_full_w4()), payload))
        self.assertEqual(detail["title"], "タイトル")
        self.assertEqual([c["body"] for c in comments], ["生きてる"])


if __name__ == "__main__":
    unittest.main()
