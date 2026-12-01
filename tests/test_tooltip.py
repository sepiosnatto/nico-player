"""コメント欄ツールチップのテスト

長いコメントのツールチップは、横幅の指定や HTML の <br> による強制折り返しを
せず、元の改行だけを残したプレーンテキストで全文を出す。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class CommentTooltipTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.app = _qt_app()
        except Exception as e:  # Qt の共有ライブラリが無い環境
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def make_item(self, text):
        from PySide6.QtWidgets import QListWidgetItem
        item = QListWidgetItem(text)
        return item

    def test_long_comment_is_plain_text(self):
        from nico_panel import CommentListWidget

        widget = CommentListWidget()
        self.addCleanup(widget.deleteLater)
        long_text = "[00:12] " + "とても長いコメントです。" * 30
        tip = widget.tooltip_text(self.make_item(long_text))
        self.assertEqual(tip, long_text)
        self.assertNotIn("<div", tip)
        self.assertNotIn("<br>", tip)
        self.assertNotIn("width:", tip)

    def test_line_breaks_are_kept_as_is(self):
        from nico_panel import CommentListWidget

        widget = CommentListWidget()
        self.addCleanup(widget.deleteLater)
        text = "[00:01] 1行目\n[00:02] 2行目"
        self.assertEqual(widget.tooltip_text(self.make_item(text)), text)

    def test_no_html_escaping_is_applied(self):
        "タグらしき文字もそのまま見せる（HTML として解釈させない）"
        from nico_panel import CommentListWidget

        widget = CommentListWidget()
        self.addCleanup(widget.deleteLater)
        text = "[00:03] a<b && c>d"
        self.assertEqual(widget.tooltip_text(self.make_item(text)), text)


if __name__ == "__main__":
    unittest.main()
