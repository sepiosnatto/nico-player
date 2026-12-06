"""コメント NG（共有 NG レベル + 自分の NGワード / NGユーザーID）のテスト

- 共有 NG（コメントスコアのしきい値）の判定
- NG ワード（大文字小文字・全角半角の無視、/正規表現/）の判定
- NG ユーザーID の判定
- 壊れた設定値の吸収（既定は「中」）
- コメント一覧（表示件数・右クリックの NG 追加）とのつながり

実行:
    python -m unittest discover -s tests -t . -v
"""

import os
import sys
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import nico_ng  # noqa: E402


def _comment(body="テスト", score=0, user_id="", vpos=1000):
    return {"vposMs": vpos, "body": body, "pos": "naka", "color": "#FFFFFF",
            "size": "medium", "score": score, "userId": user_id}


class SharedNgLevelTest(unittest.TestCase):
    def test_levels_and_thresholds(self):
        self.assertEqual(nico_ng.shared_ng_threshold("off"), None)
        self.assertEqual(nico_ng.shared_ng_threshold("weak"), -10000)
        self.assertEqual(nico_ng.shared_ng_threshold("medium"), -4800)
        self.assertEqual(nico_ng.shared_ng_threshold("strong"), -1000)

    def test_default_is_medium(self):
        self.assertEqual(nico_ng.DEFAULT_SHARED_NG_LEVEL, "medium")
        self.assertEqual(nico_ng.normalize_shared_ng_level(None), "medium")
        self.assertEqual(nico_ng.normalize_shared_ng_level("なにか"), "medium")

    def test_normalize_accepts_case_and_spaces(self):
        self.assertEqual(nico_ng.normalize_shared_ng_level(" STRONG "), "strong")
        self.assertEqual(nico_ng.normalize_shared_ng_level("weak"), "weak")

    def test_threshold_inclusive(self):
        """「-4800 以下を非表示」なので、ちょうど -4800 も隠す"""
        self.assertTrue(nico_ng.should_hide_by_shared_ng(_comment(score=-4800), "medium"))
        self.assertTrue(nico_ng.should_hide_by_shared_ng(_comment(score=-9000), "medium"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score=-4799), "medium"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score=0), "medium"))

    def test_off_hides_nothing(self):
        for score in (-99999, -5000, 0):
            self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score=score), "off"))

    def test_strong_hides_more_than_weak(self):
        comment = _comment(score=-2000)
        self.assertTrue(nico_ng.should_hide_by_shared_ng(comment, "strong"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(comment, "weak"))

    def test_missing_or_broken_score_is_shown(self):
        self.assertFalse(nico_ng.should_hide_by_shared_ng({"body": "x"}, "strong"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score=None), "strong"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score="なにか"), "strong"))
        self.assertFalse(nico_ng.should_hide_by_shared_ng(_comment(score=True), "strong"))

    def test_score_as_string_is_accepted(self):
        self.assertTrue(nico_ng.should_hide_by_shared_ng(_comment(score="-6000"), "medium"))


class NgWordTest(unittest.TestCase):
    def test_substring_match(self):
        self.assertTrue(nico_ng.match_ng_word("これは荒らしです", "荒らし"))
        self.assertFalse(nico_ng.match_ng_word("とても良い動画", "荒らし"))

    def test_case_insensitive(self):
        self.assertTrue(nico_ng.match_ng_word("GG! gg", "gg"))
        self.assertTrue(nico_ng.match_ng_word("ＧＧ", "gg"))  # 全角も NFKC で吸収

    def test_empty_word_matches_nothing(self):
        self.assertFalse(nico_ng.match_ng_word("なにか", ""))
        self.assertFalse(nico_ng.match_ng_word("", "なにか"))

    def test_regex_word(self):
        self.assertTrue(nico_ng.match_ng_word("あああああ", "/あ{3,}/"))
        self.assertFalse(nico_ng.match_ng_word("ああ", "/あ{3,}/"))

    def test_broken_regex_falls_back_to_plain_text(self):
        self.assertTrue(nico_ng.match_ng_word("(未完成", "/(未完成/"))
        self.assertFalse(nico_ng.match_ng_word("関係ない", "/(未完成/"))

    def test_hide_by_word(self):
        comment = _comment("これは荒らしです")
        self.assertTrue(nico_ng.should_hide_by_ng_word(comment, ["荒らし"]))
        self.assertFalse(nico_ng.should_hide_by_ng_word(comment, ["別のワード"]))

    def test_normalize_words(self):
        self.assertEqual(nico_ng.normalize_ng_words([" a ", "", None, "a", "B"]),
                         ["a", "B"])
        self.assertEqual(nico_ng.normalize_ng_words("単体"), ["単体"])
        self.assertEqual(nico_ng.normalize_ng_words(None), [])
        self.assertEqual(nico_ng.normalize_ng_words({"a": 1}), [])


class NgUserIdTest(unittest.TestCase):
    def test_hide_by_user_id(self):
        comment = _comment(user_id="12345")
        self.assertTrue(nico_ng.should_hide_by_ng_user(comment, ["12345"]))
        self.assertFalse(nico_ng.should_hide_by_ng_user(comment, ["54321"]))

    def test_numbers_are_normalized(self):
        self.assertEqual(nico_ng.normalize_ng_user_ids([12345, "12345", " 678 "]),
                         ["12345", "678"])
        self.assertEqual(nico_ng.normalize_ng_user_ids("777"), ["777"])
        self.assertEqual(nico_ng.normalize_ng_user_ids(12345.0), ["12345"])

    def test_comment_without_user_id_is_shown(self):
        self.assertFalse(nico_ng.should_hide_by_ng_user(_comment(user_id=""), ["12345"]))


class FilterCommentsTest(unittest.TestCase):
    def test_filter_keeps_order_and_returns_new_list(self):
        comments = [_comment("a", score=0), _comment("b", score=-9999),
                    _comment("c", score=0)]
        filtered = nico_ng.filter_comments(comments, level="medium")
        self.assertEqual([c["body"] for c in filtered], ["a", "c"])
        self.assertEqual(len(comments), 3)  # 元のリストは変えない

    def test_all_rules_combine(self):
        comments = [
            _comment("ふつう", score=0, user_id="1"),
            _comment("荒らしだ", score=0, user_id="2"),
            _comment("スコアが低い", score=-5000, user_id="3"),
            _comment("NG の人", score=0, user_id="4"),
        ]
        filtered = nico_ng.filter_comments(
            comments, level="medium", ng_words=["荒らし"], ng_user_ids=["4"])
        self.assertEqual([c["body"] for c in filtered], ["ふつう"])

    def test_hidden_count(self):
        comments = [_comment("a", score=0), _comment("b", score=-9999)]
        self.assertEqual(nico_ng.hidden_count(comments, level="medium"), 1)
        self.assertEqual(nico_ng.hidden_count(comments, level="off"), 0)
        self.assertEqual(nico_ng.hidden_count([], level="medium"), 0)

    def test_empty_input(self):
        self.assertEqual(nico_ng.filter_comments(None), [])
        self.assertEqual(nico_ng.filter_comments([]), [])


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        settings = nico_ng.ng_settings_from_config({})
        self.assertEqual(settings, {"level": "medium", "words": [], "user_ids": []})

    def test_reads_saved_values(self):
        settings = nico_ng.ng_settings_from_config({
            "ng_shared_level": "strong",
            "ng_words": ["荒らし", " 荒らし ", ""],
            "ng_user_ids": [12345],
        })
        self.assertEqual(settings["level"], "strong")
        self.assertEqual(settings["words"], ["荒らし"])
        self.assertEqual(settings["user_ids"], ["12345"])

    def test_broken_config_is_safe(self):
        settings = nico_ng.ng_settings_from_config(
            {"ng_shared_level": 3, "ng_words": 5, "ng_user_ids": {"a": 1}})
        self.assertEqual(settings, {"level": "medium", "words": [], "user_ids": []})
        self.assertEqual(nico_ng.ng_settings_from_config(None)["level"], "medium")


class CommentListUiTest(unittest.TestCase):
    """コメント一覧（右パネル）とのつながり

    Qt が読み込めない環境ではスキップする。
    """

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except Exception as exc:  # pragma: no cover - 環境依存
            raise unittest.SkipTest(f"Qt を読み込めない環境: {exc}")
        cls.app = QApplication.instance() or QApplication([])
        try:
            import nico_panel
        except Exception as exc:  # pragma: no cover - 環境依存
            raise unittest.SkipTest(f"nico_panel を読み込めない環境: {exc}")
        cls.panel_module = nico_panel

    def make_panel(self):
        panel = self.panel_module.SidePanelWidget()
        panel.resize(360, 700)
        panel.show()
        self.app.processEvents()
        self.addCleanup(self._dispose, panel)
        return panel

    def _dispose(self, widget):
        # 後片付けを明示的に行う（インタプリタ終了時の Qt 破棄順のちらつき対策）
        widget.hide()
        widget.setParent(None)
        widget.deleteLater()
        self.app.processEvents()

    def test_set_comments_stores_body_and_user_id(self):
        panel = self.make_panel()
        comments = [_comment("あああ", user_id="999", vpos=5000),
                    _comment("いいい", user_id="", vpos=8000)]
        panel.set_comments(comments)
        lst = panel.comment_list
        self.assertEqual(lst.count(), 2)
        item = lst.item(0)
        self.assertEqual(item.data(self.panel_module.CommentListWidget.ROLE_BODY), "あああ")
        self.assertEqual(item.data(self.panel_module.CommentListWidget.ROLE_USER_ID), "999")
        self.assertEqual(lst.item(1).data(self.panel_module.CommentListWidget.ROLE_BODY), "いいい")

    def test_hidden_count_is_shown(self):
        panel = self.make_panel()
        panel.set_comments([_comment("a"), _comment("b")], hidden_count=3)
        label = panel.comment_count_lbl.text()
        self.assertIn("2件", label)
        self.assertIn("NG 3件非表示", label)
        self.assertIn("NG で 3件非表示", panel.comment_count_lbl.toolTip())

    def test_no_hidden_note_without_hidden(self):
        panel = self.make_panel()
        panel.set_comments([_comment("a")])
        self.assertNotIn("非表示", panel.comment_count_lbl.text())

    def test_ask_ng_word_emits_request(self):
        panel = self.make_panel()
        got = []
        panel.comment_list.ng_word_requested.connect(got.append)
        with mock.patch.object(self.panel_module.QInputDialog, "getText",
                               return_value=(" 荒らし ", True)):
            panel.comment_list._ask_ng_word("これは荒らしです")
        self.assertEqual(got, ["荒らし"])

    def test_ask_ng_word_cancelled_adds_nothing(self):
        panel = self.make_panel()
        got = []
        panel.comment_list.ng_word_requested.connect(got.append)
        with mock.patch.object(self.panel_module.QInputDialog, "getText",
                               return_value=("荒らし", False)):
            panel.comment_list._ask_ng_word("これは荒らしです")
        self.assertEqual(got, [])


class PlayerVisibleCommentsTest(unittest.TestCase):
    """本体（NicoPlayerWindow.visible_comments）が設定どおりに絞り込むか

    ウィンドウは作らず、config と current_comments だけ持つ差し替えで確かめる。
    """

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
            cls.app = QApplication.instance() or QApplication([])
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f"Qt を読み込めない環境: {exc}")
        sys.modules.setdefault("mpv", mock.MagicMock())
        try:
            import nico_player
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f"nico_player を読み込めない環境: {exc}")
        cls.module = nico_player

    def make_host(self, config, comments):
        class _Host:
            def __init__(self, cfg, cmts):
                self.config = cfg
                self.current_comments = cmts

            def ng_settings(self):
                return nico_ng.ng_settings_from_config(self.config)

        return _Host(config, comments)

    def visible(self, config, comments, arg=None):
        fn = self.module.NicoPlayerWindow.visible_comments
        host = self.make_host(config, comments)
        return fn(host, arg)

    def test_filters_using_saved_settings(self):
        comments = [_comment("ふつう", score=0), _comment("荒らし", score=0),
                    _comment("低スコア", score=-6000)]
        visible = self.visible(
            {"ng_shared_level": "medium", "ng_words": ["荒らし"], "ng_user_ids": []},
            comments)
        self.assertEqual([c["body"] for c in visible], ["ふつう"])

    def test_default_level_when_config_missing(self):
        comments = [_comment("a", score=-5000)]
        self.assertEqual(self.visible({}, comments), [])
        self.assertEqual(len(self.visible({"ng_shared_level": "off"}, comments)), 1)

    def test_explicit_list_argument(self):
        comments = [_comment("a", score=0), _comment("b", score=-9999)]
        visible = self.visible({"ng_shared_level": "medium"}, [_comment("x")], comments)
        self.assertEqual([c["body"] for c in visible], ["a"])


class SettingsNgUiTest(unittest.TestCase):
    """⚙ 設定の「コメント NG」欄（リスト表示と追加・削除）"""

    @classmethod
    def setUpClass(cls):
        try:
            from PySide6.QtWidgets import QApplication
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f"Qt を読み込めない環境: {exc}")
        cls.app = QApplication.instance() or QApplication([])
        try:
            import nico_settings
        except Exception as exc:  # pragma: no cover
            raise unittest.SkipTest(f"nico_settings を読み込めない環境: {exc}")
        cls.module = nico_settings

    def make_dialog(self, config=None):
        from PySide6.QtWidgets import QWidget
        module = self.module

        class _Host(QWidget):
            def __init__(self, cfg):
                super().__init__()
                self.config = dict(cfg or {})
                self.comment_font_size = 13
                self.danmaku_scale = 1.0
                self._login_status = ""
                self._on_top = False
                self.calls = []

            def ng_settings(self):
                return nico_ng.ng_settings_from_config(self.config)

            def set_shared_ng_level(self, level):
                self.calls.append(("level", level))
                self.config[nico_ng.CONFIG_LEVEL_KEY] = level

            def add_ng_word(self, word):
                self.calls.append(("word", word))
                self.config[nico_ng.CONFIG_WORDS_KEY] = [word]
                return True

            def remove_ng_word(self, word):
                self.calls.append(("rm_word", word))
                return True

            def add_ng_user(self, user_id):
                self.calls.append(("user", user_id))
                self.config[nico_ng.CONFIG_USER_IDS_KEY] = [user_id]
                return True

            def remove_ng_user(self, user_id):
                self.calls.append(("rm_user", user_id))
                return True

            # SettingsDialog が接続しにくる本体側のメソッド
            def open_login_dialog(self):
                pass

            def set_always_on_top(self, *_a):
                pass

            def set_theme(self, *_a):
                pass

            def set_comment_font_size(self, *_a):
                pass

            def set_danmaku_scale(self, *_a):
                pass

            def set_check_updates_on_startup(self, *_a):
                pass

            def check_for_updates(self, *_a, **_k):
                pass

        host = _Host(config)
        dialog = module.SettingsDialog(host)
        self.addCleanup(self._dispose, dialog, host)
        return host, dialog

    def _dispose(self, dialog, host):
        dialog.hide()
        dialog.setParent(None)
        dialog.deleteLater()
        host.hide()
        host.setParent(None)
        host.deleteLater()
        self.app.processEvents()

    def test_lists_show_saved_values(self):
        host, dialog = self.make_dialog({
            "ng_shared_level": "strong",
            "ng_words": ["荒らし", "ネタバレ"],
            "ng_user_ids": ["12345"],
        })
        self.assertEqual(dialog.ng_word_list.count(), 2)
        self.assertEqual(dialog.ng_word_list.item(0).text(), "荒らし")
        self.assertEqual(dialog.ng_user_list.count(), 1)
        self.assertEqual(dialog.ng_user_list.item(0).text(), "12345")
        self.assertEqual(dialog.ng_level_combo.currentData(), "strong")

    def test_default_level_is_medium(self):
        host, dialog = self.make_dialog({})
        self.assertEqual(dialog.ng_level_combo.currentData(), "medium")

    def test_add_word_calls_host(self):
        host, dialog = self.make_dialog({})
        dialog.ng_word_input.setText("荒らし")
        dialog._on_ng_word_added()
        self.assertIn(("word", "荒らし"), host.calls)
        self.assertEqual(dialog.ng_word_input.text(), "")

    def test_add_blank_word_does_nothing(self):
        host, dialog = self.make_dialog({})
        dialog.ng_word_input.setText("   ")
        dialog._on_ng_word_added()
        self.assertEqual(host.calls, [])

    def test_delete_word_calls_host(self):
        host, dialog = self.make_dialog({"ng_words": ["荒らし"]})
        dialog.ng_word_list.setCurrentRow(0)
        dialog._on_ng_word_removed()
        self.assertIn(("rm_word", "荒らし"), host.calls)

    def test_add_user_calls_host(self):
        host, dialog = self.make_dialog({})
        dialog.ng_user_input.setText("12345")
        dialog._on_ng_user_added()
        self.assertIn(("user", "12345"), host.calls)

    def test_level_change_calls_host(self):
        host, dialog = self.make_dialog({})
        index = dialog.ng_level_combo.findData("weak")
        dialog.ng_level_combo.setCurrentIndex(index)
        self.assertIn(("level", "weak"), host.calls)


if __name__ == "__main__":
    unittest.main()
