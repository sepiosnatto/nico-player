"""専用ベクターアイコン（nico_icons）のテスト

Windows のカラー絵文字（▶ / 🔁）を使わず、QPainter でテーマ色の
線画アイコンを描けているかを、実際にピクセルを読んで確かめる。

実行:
    QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests -t . -v
"""

import os
import re
import sys
import unittest

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_icons  # noqa: E402


def _src(filename="nico_player.py"):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _opaque_stats(pixmap):
    """(不透明ピクセル数, 平均輝度) を返す"""
    img = pixmap.toImage()
    total = 0
    lum_sum = 0.0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if c.alpha() <= 8:
                continue
            total += 1
            lum_sum += (c.red() + c.green() + c.blue()) / 3.0
    return total, (lum_sum / total if total else 0.0)


class IconRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()
        try:
            import PySide6  # noqa: F401
        except ImportError as e:
            raise unittest.SkipTest(f"PySide6 unavailable: {e}")

    def test_all_icon_names_are_defined(self):
        self.assertEqual(
            set(nico_icons.ICON_NAMES),
            {"play", "pause", "repeat", "contplay", "back10", "forward10", "url_play"})

    def test_every_icon_name_has_a_drawing(self):
        """ICON_NAMES の全アイコンに _draw_glyph の描画定義があること

        名前だけ ICON_NAMES に足して描画を忘れると「?」の代替に化けるので、
        一覧と描画定義の食い違いをここで止める（contplay で実際に起きた）。
        """
        src = _src("nico_icons.py")
        body = src[src.index("def _draw_glyph"):src.index("def _draw_count")]
        drawn = set(re.findall(r'name == "([a-z0-9_]+)"', body))
        for group in re.findall(r"name in \(([^)]*)\)", body):
            drawn.update(re.findall(r'"([a-z0-9_]+)"', group))
        self.assertEqual(set(nico_icons.ICON_NAMES) - drawn, set())

    def test_every_icon_draws_visible_pixels(self):
        for name in nico_icons.ICON_NAMES:
            for theme in ("dark", "light"):
                with self.subTest(name=name, theme=theme):
                    pm = nico_icons.render_pixmap(
                        name, nico_icons.icon_color(theme), 18, 1)
                    self.assertFalse(pm.isNull())
                    count, _ = _opaque_stats(pm)
                    # 線画なので数ピクセルでは足りない（何か描けている）
                    self.assertGreater(count, 8, f"{name}/{theme} が空")

    def test_theme_colors_are_light_and_dark(self):
        dark = nico_icons.render_pixmap("play", nico_icons.icon_color("dark"), 18, 1)
        light = nico_icons.render_pixmap("play", nico_icons.icon_color("light"), 18, 1)
        _, dark_lum = _opaque_stats(dark)
        _, light_lum = _opaque_stats(light)
        # ダークは白系（明るい）、ライトは濃グレー（暗い）
        self.assertGreater(dark_lum, 180)
        self.assertLess(light_lum, 90)

    def test_high_dpi_pixmap(self):
        pm = nico_icons.render_pixmap("pause", "#F0F0F0", 18, 2)
        self.assertEqual(pm.devicePixelRatio(), 2)
        self.assertEqual((pm.width(), pm.height()), (36, 36))

    def test_high_dpi_content_is_not_clipped(self):
        """dpr=2/3 でも絵が等倍で正しく収まる（以前は 2 倍にはみ出していた）"""
        for name in nico_icons.ICON_NAMES:
            for dpr in (2, 3):
                with self.subTest(name=name, dpr=dpr):
                    img = nico_icons.render_pixmap(
                        name, "#F0F0F0", 22, dpr).toImage()
                    xs, ys = [], []
                    for y in range(img.height()):
                        for x in range(img.width()):
                            if img.pixelColor(x, y).alpha() > 128:
                                xs.append(x)
                                ys.append(y)
                    self.assertTrue(xs, f"{name}/dpr{dpr} が空")
                    # 端まで描いて切れていない・中央に寄っている
                    self.assertGreater(min(xs), 1)
                    self.assertLess(max(xs), img.width() - 2)
                    self.assertGreater(min(ys), 1)
                    self.assertLess(max(ys), img.height() - 2)
                    self.assertLess(abs((min(xs) + max(xs)) / 2 - img.width() / 2), 4)
                    self.assertLess(abs((min(ys) + max(ys)) / 2 - img.height() / 2), 4)

    def test_make_icon_returns_icon_with_pixmaps(self):
        from PySide6.QtCore import QSize
        icon = nico_icons.make_icon("repeat", "#F0F0F0", 18)
        self.assertFalse(icon.isNull())
        pm = icon.pixmap(QSize(18, 18))
        self.assertFalse(pm.isNull())
        self.assertGreater(_opaque_stats(pm)[0], 8)

    def test_accent_color_differs_per_theme(self):
        self.assertNotEqual(nico_icons.icon_color("dark", accent=True),
                            nico_icons.icon_color("dark"))
        self.assertNotEqual(nico_icons.icon_color("light", accent=True),
                            nico_icons.icon_color("light"))

    def test_avatar_placeholder_and_round_crop(self):
        from PySide6.QtGui import QColor, QPixmap
        icon = nico_icons.make_avatar_placeholder("#8a8f98", 16)
        pm = icon.pixmap(16, 16)
        self.assertFalse(pm.isNull())

        src = QPixmap(64, 64)
        src.fill(QColor("#3366cc"))
        rounded = nico_icons.rounded_avatar(src, 16)
        self.assertEqual((rounded.width(), rounded.height()), (16, 16))
        # 丸く切り抜くので四隅は透明
        img = rounded.toImage()
        self.assertEqual(img.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(img.pixelColor(8, 8).alpha(), 0)


class SeekIconTest(unittest.TestCase):
    """10秒戻る／進むは円弧の矢印の内側に「10」が入っている"""

    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()

    @staticmethod
    def _ink(img, x0, y0, x1, y1):
        return sum(1 for y in range(y0, y1) for x in range(x0, x1)
                   if img.pixelColor(x, y).alpha() > 128)

    def test_digits_sit_inside_the_ring(self):
        for name in ("back10", "forward10"):
            for size in (16, 18, 22, 24):
                with self.subTest(name=name, size=size):
                    img = nico_icons.render_pixmap(
                        name, nico_icons.icon_color("dark"), size, 1).toImage()
                    c = size // 2
                    # 中央に数字のインクがある（＝円の内側に数字が入っている）
                    center = self._ink(img, c - 3, c - 3, c + 3, c + 3)
                    self.assertGreater(center, 8, f"{name}/{size} の中央が空")
                    # 左右の外周には円弧が通っている
                    ring = (self._ink(img, 1, c - 2, 5, c + 2)
                            + self._ink(img, size - 5, c - 2, size - 1, c + 2))
                    self.assertGreater(ring, 5, f"{name}/{size} の円弧が細すぎる")

    def test_arrow_points_opposite_ways(self):
        """戻るは反時計回り・進むは時計回りの矢じりになる"""
        size = 22
        back = nico_icons.render_pixmap("back10", "#F0F0F0", size, 1).toImage()
        fwd = nico_icons.render_pixmap("forward10", "#F0F0F0", size, 1).toImage()
        c = size // 2
        # 矢じりは上端の左右どちらかに寄る（戻る＝右、進む＝左）
        top_l = self._ink(back, 2, 1, c, 6)
        top_r = self._ink(back, c, 1, size - 2, 6)
        self.assertGreater(top_r, top_l)
        top_l = self._ink(fwd, 2, 1, c, 6)
        top_r = self._ink(fwd, c, 1, size - 2, 6)
        self.assertGreater(top_l, top_r)


class IconWiringTest(unittest.TestCase):
    """ボタンが絵文字ではなく nico_icons のアイコンを使っていること"""

    def setUp(self):
        self.src = _src()

    def test_control_buttons_use_icons(self):
        self.assertIn("import nico_icons", self.src)
        self.assertIn('nico_icons.make_icon("url_play"', self.src)
        self.assertIn('nico_icons.make_icon("back10", base, 22)', self.src)
        self.assertIn('nico_icons.make_icon("forward10", base, 22)', self.src)
        self.assertIn('"repeat", accent if self.repeat_btn.isChecked() else base, 20', self.src)
        # 再生 / 一時停止は状態で差し替える
        self.assertIn('nico_icons.make_icon("play" if paused else "pause", color, 18)',
                      self.src)

    def test_no_color_emoji_on_player_buttons(self):
        for emoji in ("▶", "⏸", "🔁", "⏪", "⏩", "←10s", "10s→"):
            self.assertNotIn(f'QPushButton("{emoji}")', self.src, emoji)

    def test_theme_switch_refreshes_icons(self):
        self.assertIn("self._apply_button_icons()", self.src)
        block = self.src[self.src.index("def apply_theme"):]
        self.assertIn("self._icon_theme = theme", block)
        self.assertIn("self._apply_button_icons()", block)
        # コマンドポップアップの色もテーマに追従
        self.assertIn("self.cmd_panel.apply_theme(theme)", block)


class UrlBarTest(unittest.TestCase):
    """URL 入力欄と再生ボタンが 1 つの角丸枠にまとまっている"""

    def setUp(self):
        self.src = _src()
        self.block = self.src[self.src.index("self.url_bar = QFrame()"):
                              self.src.index("top_bar.addWidget(self.url_bar, 1)")]

    def test_url_bar_is_one_frame(self):
        self.assertIn('setObjectName("urlBar")', self.block)
        self.assertIn("self.url_input", self.block)
        self.assertIn("self.play_btn", self.block)
        self.assertIn("url_lay.addWidget(self.url_input, 1)", self.block)
        self.assertIn("url_lay.addWidget(self.play_btn, 0)", self.block)

    def test_url_play_button_is_icon_only_and_distinct(self):
        self.assertIn('self.play_btn = QPushButton()', self.block)
        self.assertIn("self.play_btn.setIconSize(QSize(18, 18))", self.block)
        self.assertIn('setToolTip("URL から読み込んで再生")', self.block)
        # 下の再生/一時停止とは別の「枠付き再生」アイコン
        self.assertIn('"url_play"', self.src)

    def test_url_bar_has_theme_styles(self):
        self.assertIn("#urlBar {", self.src)
        self.assertIn("#urlBar QLineEdit", self.src)
        self.assertIn("#urlBar QPushButton", self.src)


if __name__ == "__main__":
    unittest.main()
