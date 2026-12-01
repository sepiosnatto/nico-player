"""タグ一覧の描画確認用スクリプト（オフスクリーン Qt で PNG 保存）

    LD_LIBRARY_PATH=... QT_QPA_PLATFORM=offscreen python tools/render_tags.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt

from nico_panel import SidePanelWidget

TAGS = [
    "ゲーム", "実況", "VOICEROID", "ゆっくり実況", "TASさん",
    "RTA", "ホラー", "短編集", "Part1", "マイリスト", "2026年12月",
]
LONG = "このタグは非常に長いのでパネルの横幅をはみ出してはいけないタグです"
TAGS_MANY_STR = TAGS + [f"タグ{i:02d}" for i in range(1, 20)] + [LONG]
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "tmp", "tag_screens")

DARK = """
QWidget { background-color: #1e1f22; color: #e6e6e6; }
QPushButton {
    background-color: #313338; color: #f2f3f5; border: 1px solid #4e5058;
    border-radius: 4px; padding: 4px 8px;
}
QPushButton:hover { background-color: #404249; }
QPushButton:pressed { background-color: #2a2c31; }
QScrollArea { background-color: #2b2d31; color: #f2f3f5; border: 1px solid #3f4147; border-radius: 4px; }
QTextBrowser { background-color: #2b2d31; color: #f2f3f5; border: 1px solid #3f4147; border-radius: 4px; }
QLabel { background: transparent; }
"""
LIGHT = """
QPushButton {
    border: 1px solid #c8ccd2; border-radius: 4px;
    background-color: #f7f8fa; padding: 4px 8px;
}
QPushButton:hover { background-color: #eceff3; }
"""


def shot(app, tags, width, theme, name, bottom=False, area_only=False):
    app.setStyleSheet(DARK if theme == "dark" else LIGHT)
    p = SidePanelWidget()
    p.resize(width, 640)
    p.show()
    p.tabs.setCurrentIndex(1)
    p._set_sub_view(1)
    p.set_video_detail({
        "title": "【VOICEROID実況】タグがたくさんある動画のテスト",
        "registeredAt": "2026-12-01T21:00:00+09:00",
        "viewCount": 12345, "commentCount": 678, "mylistCount": 90,
        "owner": {"id": "1", "name": "テスト投稿者"},
        "description": "説明文のテストです。タグ一覧の折り返しを確認するための動画。",
        "tags": tags,
        "series": None,
    })
    for _ in range(3):
        app.processEvents()
    if bottom:
        sb = p.tag_scroll.verticalScrollBar()
        sb.setValue(sb.maximum())
        for _ in range(2):
            app.processEvents()
    path = os.path.join(OUT, name)
    (p.tag_scroll if area_only else p).grab().save(path)
    print(f"{name}: panel={p.width()}x{p.height()} "
          f"scroll={p.tag_scroll.width()}x{p.tag_scroll.height()} "
          f"container={p.tag_container.width()}x{p.tag_container.height()} "
          f"needH={p.tag_flow.heightForWidth(p.tag_container.width())} "
          f"vscroll_max={p.tag_scroll.verticalScrollBar().maximum()}")
    for b in p.tag_buttons:
        g = b.geometry()
        print(f"    {b.text()!r:28} x={g.x():3} y={g.y():3} w={g.width():3} h={g.height():2} "
              f"elided={b.is_elided()}")
    p.close()
    return path


def main():
    os.makedirs(OUT, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    shot(app, TAGS, 360, "light", "360_light_11.png")
    shot(app, TAGS, 240, "light", "240_light_11.png")
    shot(app, TAGS, 600, "light", "600_light_11.png")
    shot(app, TAGS + [LONG], 360, "dark", "360_dark_12_long.png")
    shot(app, TAGS + [LONG], 240, "dark", "240_dark_12_long.png")
    shot(app, [], 360, "light", "360_light_empty.png")
    shot(app, TAGS_MANY_STR, 300, "light", "300_light_many.png", area_only=True)
    shot(app, TAGS + [LONG], 240, "dark", "240_dark_long_bottom.png", bottom=True, area_only=True)


if __name__ == "__main__":
    main()
