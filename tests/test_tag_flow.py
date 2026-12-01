"""概要タブのタグ一覧（FlowLayout）の単体テスト

実行:
    python -m unittest discover -s tests -t . -v

Qt はオフスクリーン（QT_QPA_PLATFORM=offscreen）で動かし、実際に配置した
ジオメトリを見て「重なり・潰れ・横はみ出し・高さ切れ」がないか確認する。
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


TAGS_11 = [
    "ゲーム", "実況", "VOICEROID", "ゆっくり実況", "TASさん",
    "RTA", "ホラー", "短編集", "Part1", "マイリスト", "2026年12月",
]
# 縦スクロールになるくらい多いタグ
TAGS_MANY = TAGS_11 + [f"タグ{i:02d}" for i in range(1, 20)]
LONG_TAG = "このタグは非常に長いのでパネルの横幅をはみ出してはいけないタグです"


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class FlowLayoutUnitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()
        try:
            import PySide6  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def tearDown(self):
        for host in getattr(self, "_hosts", []):
            host.hide()
            host.setParent(None)
            host.deleteLater()
        self.app.processEvents()

    def _layout_with_buttons(self, texts, width):
        from PySide6.QtWidgets import QWidget
        from nico_panel import FlowLayout, TagButton
        host = QWidget()
        host.resize(width, 400)
        lay = FlowLayout(host, margin=2, h_spacing=6, v_spacing=4)
        buttons = []
        for t in texts:
            b = TagButton(t)
            lay.addWidget(b)
            b.show()
            buttons.append(b)
        host.show()
        self.app.processEvents()
        self._hosts = getattr(self, "_hosts", [])
        self._hosts.append(host)
        return host, lay, buttons

    def _geometry(self, host, lay, width):
        from PySide6.QtCore import QRect
        lay.setGeometry(QRect(0, 0, width, 400))
        self.app.processEvents()

    def test_height_for_width_shrinks_as_width_narrows(self):
        host, lay, _ = self._layout_with_buttons(TAGS_11, 400)
        wide = lay.heightForWidth(400)
        narrow = lay.heightForWidth(160)
        self.assertGreater(narrow, wide)

    def test_count_and_take(self):
        host, lay, _ = self._layout_with_buttons(["a", "b", "c"], 300)
        self.assertEqual(lay.count(), 3)
        item = lay.takeAt(0)
        self.assertIsNotNone(item)
        self.assertEqual(lay.count(), 2)
        self.assertIsNone(lay.itemAt(5))

    def test_items_never_exceed_width_and_never_overlap(self):
        for width in (120, 200, 300, 360, 600, 1000):
            host, lay, buttons = self._layout_with_buttons(TAGS_11 + [LONG_TAG], width)
            self._geometry(host, lay, width)
            rects = [b.geometry() for b in buttons]
            for b, r in zip(buttons, rects):
                self.assertLessEqual(r.right() + 1, width,
                                     f"width={width}: {b.full_text} が横にはみ出した")
                self.assertGreaterEqual(r.height(), b.fontMetrics().height() + 8,
                                        f"width={width}: {b.full_text} が縦に潰れた")
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    self.assertFalse(rects[i].intersects(rects[j]),
                                     f"width={width}: {buttons[i].full_text} と "
                                     f"{buttons[j].full_text} が重なった")
            # 2行目以降に送られたものは1行目の下端より下にある
            tops = sorted({r.top() for r in rects})
            for t in tops[1:]:
                self.assertGreater(t, tops[0])

    def test_long_tag_is_clamped_and_elided(self):
        host, lay, buttons = self._layout_with_buttons([LONG_TAG], 200)
        self._geometry(host, lay, 200)
        btn = buttons[0]
        from PySide6.QtCore import Qt
        self.assertTrue(btn.fit_to_width(200 - 4))
        self.app.processEvents()
        self.assertLessEqual(btn.sizeHint().width(), 200)
        self.assertTrue(btn.is_elided())
        self.assertTrue(btn.text().endswith("…"), btn.text())
        self.assertEqual(btn.toolTip(), LONG_TAG)
        self.assertEqual(btn.full_text, LONG_TAG)

    def test_wide_enough_shows_full_text_again(self):
        host, lay, buttons = self._layout_with_buttons(["VOICEROID", LONG_TAG], 200)
        btn = buttons[1]
        self.assertTrue(btn.fit_to_width(120))
        self.assertTrue(btn.is_elided())
        self.assertFalse(btn.fit_to_width(1200))
        self.assertEqual(btn.text(), LONG_TAG)
        self.assertFalse(btn.is_elided())


class TagPanelTest(unittest.TestCase):
    """概要タブ全体（QScrollArea の中）での検証"""

    @classmethod
    def setUpClass(cls):
        try:
            import PySide6  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")
        cls.app = _qt_app()

    def _make_panel(self, tags, width=360, height=700):
        from nico_panel import SidePanelWidget
        p = SidePanelWidget()
        p.resize(width, height)
        p.show()
        p.tabs.setCurrentIndex(1)
        p._set_sub_view(1)  # 概要タブ
        p.set_video_detail({"title": "テスト動画", "tags": tags, "series": None})
        self.app.processEvents()
        # レイアウト確定のためもう一度流す
        p.tag_scroll.verticalScrollBar().setValue(0)
        self.app.processEvents()
        return p

    def _destroy(self, p):
        # 後片付けを明示的に行う（インタプリタ終了時の Qt 破棄順のちらつき対策）
        p.hide()
        p.setParent(None)
        p.deleteLater()
        self.app.processEvents()

    def _assert_clean(self, p, width):
        container = p.tag_container
        avail = container.width()
        rects = []
        for b in p.tag_buttons:
            r = b.geometry()
            self.assertLessEqual(r.right() + 1, avail,
                                 f"width={width}: {b.full_text} が容器からはみ出した")
            self.assertGreaterEqual(r.bottom() + 1, 0)
            # 文字の上下が切れない高さ（フォント高＋上下の余白）があること
            self.assertGreaterEqual(r.height(), b.fontMetrics().height() + 8,
                                    f"width={width}: {b.full_text} が縦に潰れた")
            rects.append((b, r))
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                self.assertFalse(rects[i][1].intersects(rects[j][1]),
                                 f"width={width}: {rects[i][0].full_text} と "
                                 f"{rects[j][0].full_text} が重なった")
        # 折り返した全行が見える高さ（スクロール分含む）になっている
        need = p.tag_flow.heightForWidth(container.width())
        self.assertGreaterEqual(container.minimumHeight(), need - 1,
                                f"width={width}: 容器が必要な高さを持っていない")
        # 120px の枠に押し込めて潰していない（実際の高さを保ってスクロール）
        self.assertGreaterEqual(container.height(), need - 1,
                                f"width={width}: 容器が縦に潰されている")

    def test_eleven_tags_various_widths(self):
        for width in (240, 360, 600):
            p = self._make_panel(TAGS_11, width=width)
            self.assertEqual(len(p.tag_buttons), 11)
            self._assert_clean(p, width)
            self._destroy(p)

    def test_many_tags_scrolls_vertically_and_stays_inside(self):
        p = self._make_panel(TAGS_MANY + [LONG_TAG], width=360)
        self._assert_clean(p, 360)
        need = p.tag_flow.heightForWidth(p.tag_container.width())
        self.assertGreater(need, p.TAG_AREA_MAX_HEIGHT, "30個なら縦スクロールになるはず")
        self.assertLessEqual(p.tag_scroll.height(),
                             p.TAG_AREA_MAX_HEIGHT + 2 * p.tag_scroll.frameWidth())
        self.assertGreater(p.tag_scroll.verticalScrollBar().maximum(), 0,
                           "折り返し分をスクロールできない")
        # 一番下のタグまでスクロールで届く
        p.tag_scroll.verticalScrollBar().setValue(
            p.tag_scroll.verticalScrollBar().maximum())
        self.app.processEvents()
        last = p.tag_buttons[-1]
        self.assertLessEqual(last.geometry().bottom() + 1,
                             p.tag_container.height())

    def test_narrow_panel_elides_long_tag(self):
        p = self._make_panel(TAGS_11 + [LONG_TAG], width=240)
        self._assert_clean(p, 240)
        long_btn = p.tag_buttons[-1]
        self.assertTrue(long_btn.is_elided())
        self.assertEqual(long_btn.toolTip(), LONG_TAG)
        self._destroy(p)

    def test_few_tags_fit_without_scrollbar(self):
        p = self._make_panel(["ゲーム", "実況"], width=360)
        self.assertEqual(len(p.tag_buttons), 2)
        self._assert_clean(p, 360)
        need = p.tag_flow.heightForWidth(p.tag_container.width())
        self.assertLessEqual(need, p.TAG_AREA_MAX_HEIGHT)
        self.assertEqual(p.tag_scroll.verticalScrollBar().maximum(), 0)
        self.assertLess(p.tag_scroll.height(), p.TAG_AREA_MAX_HEIGHT,
                        "2個だけならタグ欄は縮むはず")
        self._destroy(p)

    def test_no_tags_does_not_break(self):
        p = self._make_panel([], width=360)
        self.assertEqual(p.tag_buttons, [])
        self.assertEqual(p.tag_flow.count(), 1)  # 「タグなし」ラベル
        self.assertLessEqual(p.tag_scroll.height(), p.TAG_AREA_MAX_HEIGHT)
        self._destroy(p)

    def test_tag_click_searches_by_tag(self):
        p = self._make_panel(["ゲーム"], width=360)
        p._execute_search = lambda: None  # ネットワークへ行かせない
        p.tag_buttons[0].click()
        self.assertEqual(p.search_mode, "tag")
        self.assertEqual(p.search_query, "ゲーム")
        self._destroy(p)

    def test_retag_does_not_leave_old_buttons(self):
        p = self._make_panel(TAGS_11, width=360)
        p.set_video_detail({"title": "次の動画", "tags": ["あ", "い"], "series": None})
        self.app.processEvents()
        self.assertEqual(len(p.tag_buttons), 2)
        self.assertEqual(p.tag_flow.count(), 2)
        self._destroy(p)

    def test_resize_rewraps_and_refits(self):
        p = self._make_panel(TAGS_11 + [LONG_TAG], width=600)
        self._assert_clean(p, 600)
        wide_rows = p.tag_flow.heightForWidth(p.tag_container.width())
        # 広いときに省略されていなかった長タグが、狭めると省略される
        p.resize(300, 640)
        for _ in range(3):
            self.app.processEvents()
        self._assert_clean(p, 300)
        narrow_rows = p.tag_flow.heightForWidth(p.tag_container.width())
        self.assertGreater(narrow_rows, wide_rows)
        self.assertTrue(p.tag_buttons[-1].is_elided())
        # また広げると省略が解ける
        p.resize(600, 640)
        for _ in range(3):
            self.app.processEvents()
        self._assert_clean(p, 600)
        self.assertFalse(p.tag_buttons[-1].is_elided())
        self.assertEqual(p.tag_buttons[-1].text(), LONG_TAG)
        self._destroy(p)


if __name__ == "__main__":
    unittest.main()
