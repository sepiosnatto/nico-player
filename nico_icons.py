"""テーマに追従する専用ベクターアイコン

Windows の絵文字（▶ / 🔁 など）はカラー絵文字フォントで描かれるため、
ダークテーマでも青く浮いたり、ライトテーマで白く飛んだりする。
ここでは QPainter で白黒の線画アイコンをその場で描き、
テーマの文字色（ダーク＝白 / ライト＝濃グレー）に合わせて作り直す。

- `make_icon(name, color, size)`  … ボタン用の QIcon（高 DPI 対応で 1x/2x/3x）
- `make_avatar_placeholder(color, size)` … 投稿者アイコンが無いときの丸い代替

アイコンの形は 24x24 の座標系で描き、実際のサイズへ拡大縮小する。
"""

import math

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen, QPixmap,
    QPolygonF,
)

# テーマごとの線の色（アプリの QSS の文字色と揃える）
ICON_COLORS = {"dark": "#F0F0F0", "light": "#222222"}
# ON 状態（リピートなど）を示す落ち着いたアクセント色
ACCENT_COLORS = {"dark": "#7FA8E8", "light": "#1A66CC"}

ICON_NAMES = ("play", "pause", "repeat", "contplay", "back10", "forward10", "url_play")


def icon_color(theme: str, accent: bool = False) -> str:
    """テーマ（dark / light）に合わせたアイコンの線色"""
    theme = "dark" if theme == "dark" else "light"
    return (ACCENT_COLORS if accent else ICON_COLORS)[theme]


def _draw_arrow_head(p: QPainter, tip: QPointF, direction: str, color,
                     length: float = 3.6, width: float = 3.8):
    """線の端に付ける三角の矢じり

    direction: right / left / up / down / up_left / up_right / down_left / down_right
    （tip が向いている先）
    """
    half = width / 2.0
    if direction == "right":
        pts = [QPointF(tip.x() - length, tip.y() - half),
               QPointF(tip.x() - length, tip.y() + half), tip]
    elif direction == "left":
        pts = [QPointF(tip.x() + length, tip.y() - half),
               QPointF(tip.x() + length, tip.y() + half), tip]
    elif direction == "up":
        pts = [QPointF(tip.x() - half, tip.y() + length),
               QPointF(tip.x() + half, tip.y() + length), tip]
    elif direction == "down":
        pts = [QPointF(tip.x() - half, tip.y() - length),
               QPointF(tip.x() + half, tip.y() - length), tip]
    else:
        # 斜め（円弧の接線方向）. 単位ベクトルを tip から後ろへ延ばして底辺を作る
        vec = {
            "up_left": (-0.87, -0.5), "up_right": (0.87, -0.5),
            "down_left": (-0.87, 0.5), "down_right": (0.87, 0.5),
        }.get(direction, (1.0, 0.0))
        base = QPointF(tip.x() - vec[0] * length, tip.y() - vec[1] * length)
        perp = (-vec[1], vec[0])
        pts = [QPointF(base.x() + perp[0] * half, base.y() + perp[1] * half),
               QPointF(base.x() - perp[0] * half, base.y() - perp[1] * half), tip]
    old_pen = p.pen()
    old_brush = p.brush()
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawPolygon(QPolygonF(pts))
    p.setPen(old_pen)
    p.setBrush(old_brush)


def _curved_arrow_head(p: QPainter, cx: float, cy: float, r: float,
                       base_deg: float, direction: int, color,
                       width: float = 4.4, length: float = 3.3):
    """円弧の終端に接続する三角の矢じり（弧の接線方向へ伸ばす）

    base_deg:  円弧が終わる角度（矢じりの底辺はここを中心に半径方向）
    direction: +1 で反時計回り、-1 で時計回りの向きを向く
    """
    th = math.radians(base_deg)
    base = QPointF(cx + r * math.cos(th), cy - r * math.sin(th))
    tx, ty = -math.sin(th) * direction, -math.cos(th) * direction
    tip = QPointF(base.x() + tx * length, base.y() + ty * length)
    half = width / 2.0
    # 底辺は接線に直交（＝半径方向）に取る
    nx, ny = -ty, tx
    pts = [QPointF(base.x() + nx * half, base.y() + ny * half),
           QPointF(base.x() - nx * half, base.y() - ny * half), tip]
    old_pen = p.pen()
    old_brush = p.brush()
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(color))
    p.drawPolygon(QPolygonF(pts))
    p.setPen(old_pen)
    p.setBrush(old_brush)


def _draw_glyph(p: QPainter, name: str, color: str):
    """24x24 座標系にアイコン本体を描く

    back10 / forward10 の「10」だけは、小さいサイズでも潰れないよう
    render_pixmap 側でデバイスピクセルのまま描く（_draw_count）。
    """
    qc = QColor(color)
    pen = QPen(qc)
    pen.setWidthF(2.0)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.NoBrush)

    if name == "play":
        p.setPen(Qt.NoPen)
        p.setBrush(qc)
        p.drawPolygon(QPolygonF([
            QPointF(8.0, 5.2), QPointF(18.8, 12.0), QPointF(8.0, 18.8),
        ]))

    elif name == "pause":
        p.setPen(Qt.NoPen)
        p.setBrush(qc)
        p.drawRoundedRect(QRectF(7.4, 5.4, 3.4, 13.2), 1.3, 1.3)
        p.drawRoundedRect(QRectF(13.2, 5.4, 3.4, 13.2), 1.3, 1.3)

    elif name == "repeat":
        # 角丸のループ（上→右→下／下→左→上）に大きな矢じりを付ける。
        # 18px でも「回る矢印」だと分かるよう、線を太め・矢じりを大きめにする。
        pen = QPen(qc)
        pen.setWidthF(2.2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)

        path = QPainterPath()
        path.moveTo(8.0, 7.4)
        path.lineTo(16.6, 7.4)
        path.quadTo(19.4, 7.4, 19.4, 10.2)
        path.lineTo(19.4, 10.6)
        p.drawPath(path)
        _draw_arrow_head(p, QPointF(19.4, 14.2), "down", qc, length=3.2, width=4.6)

        path2 = QPainterPath()
        path2.moveTo(16.0, 16.6)
        path2.lineTo(7.4, 16.6)
        path2.quadTo(4.6, 16.6, 4.6, 13.8)
        path2.lineTo(4.6, 13.4)
        p.drawPath(path2)
        _draw_arrow_head(p, QPointF(4.6, 9.8), "up", qc, length=3.2, width=4.6)

    elif name == "contplay":
        # 「次へ進む」: 再生三角＋縦棒（連続再生用）。リピートの回る矢印と
        # 並んでも見分けがつくよう、こちらは直線的な形にする
        p.setPen(Qt.NoPen)
        p.setBrush(qc)
        p.drawPolygon(QPolygonF([
            QPointF(5.4, 5.2), QPointF(15.4, 12.0), QPointF(5.4, 18.8),
        ]))
        p.drawRoundedRect(QRectF(16.9, 5.2, 2.8, 13.6), 1.2, 1.2)

    elif name in ("back10", "forward10"):
        # 円弧の矢印を外周ぎりぎりまで大きく描き、その内側の空いた円に
        # 「10」を最大限大きく（中央寄せ）入れる。
        # 18〜22px の実ボタンでも円と数字の両方が読めるバランスにする。
        cx, cy, r = 12.0, 12.0, 8.4
        rect = QRectF(cx - r, cy - r, r * 2, r * 2)

        pen = QPen(qc)
        pen.setWidthF(2.3)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)

        if name == "forward10":
            # 時計回り: 上（46°）から右→下→左と回り、上（92°）で矢じり
            p.drawArc(rect, 46 * 16, -314 * 16)
            _curved_arrow_head(p, cx, cy, r, 92.0, -1, qc, width=4.0, length=3.5)
        else:
            # 反時計回り: 上（134°）から左→下→右と回り、上（88°）で矢じり
            p.drawArc(rect, 134 * 16, 314 * 16)
            _curved_arrow_head(p, cx, cy, r, 88.0, +1, qc, width=4.0, length=3.5)

    elif name == "url_play":
        # 動画下の再生/一時停止（裸の三角）と区別できるよう、枠付きの再生
        p.drawRoundedRect(QRectF(3.0, 5.4, 18.0, 13.2), 3.0, 3.0)
        p.setPen(Qt.NoPen)
        p.setBrush(qc)
        p.drawPolygon(QPolygonF([
            QPointF(9.2, 8.6), QPointF(17.0, 12.0), QPointF(9.2, 15.4),
        ]))

    else:
        # 未知の名前は「?」にして、黙って空ボタンにならないようにする
        font = QFont()
        font.setBold(True)
        font.setPixelSize(14)
        p.setFont(font)
        p.setPen(qc)
        p.drawText(QRectF(0, 0, 24, 24), Qt.AlignCenter, "?")


def _draw_count(p: QPainter, px: int, color: str):
    """デバイスピクセルのまま「10」を中央に描く

    24x24 座標系を拡大して描くと、どうしても線が半端な位置に落ちて
    灰色に滲む。文字だけは拡大率を戻したピクセル座標で描き、
    フォントのヒンティングを効かせてクッキリさせる。
    """
    font = QFont()
    font.setFamilies(["Segoe UI", "Helvetica Neue", "Liberation Sans",
                      "Arial", "DejaVu Sans"])
    font.setBold(True)
    size = max(6, int(round(px * 0.40)))
    max_w = px * 0.56
    font.setPixelSize(size)
    fm = QFontMetricsF(font)
    ink = fm.tightBoundingRect("10")
    while ink.width() > max_w and size > 5:
        size -= 1
        font.setPixelSize(size)
        fm = QFontMetricsF(font)
        ink = fm.tightBoundingRect("10")
    if ink.width() <= 0 or ink.height() <= 0:
        return
    p.setFont(font)
    p.setPen(QColor(color))
    p.setBrush(Qt.NoBrush)
    x = round((px - ink.width()) / 2.0 - ink.x())
    baseline = round(px / 2.0 - (ink.y() + ink.height() / 2.0))
    p.drawText(QPoint(int(x), int(baseline)), "10")


def render_pixmap(name: str, color: str, size: int = 18, dpr: int = 1) -> QPixmap:
    """1つの解像度ぶんのアイコンを描いた QPixmap を返す"""
    size = max(8, int(size))
    dpr = max(1, int(dpr))
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        # QPixmap に devicePixelRatio を付けると QPainter は論理座標（size x size）
        # で描くので、dpr は掛けない（掛けると高 DPI で絵がはみ出す）。
        p.scale(size / 24.0, size / 24.0)
        _draw_glyph(p, name, color)
        if name in ("back10", "forward10"):
            # 数字は拡大率を戻してヒンティング付きで描く
            p.resetTransform()
            _draw_count(p, size, color)
    finally:
        p.end()
    return pm


def make_icon(name: str, color: str, size: int = 18) -> QIcon:
    """ボタンに貼る QIcon（1x / 2x / 3x を持たせて高 DPI でも輪郭を保つ）"""
    icon = QIcon()
    for dpr in (1, 2, 3):
        icon.addPixmap(render_pixmap(name, color, size, dpr))
    return icon


def make_avatar_placeholder(color: str = "#8a8f98", size: int = 16) -> QIcon:
    """投稿者アイコンが無い／読み込み前の丸い代替アイコン"""
    icon = QIcon()
    for dpr in (1, 2):
        px = max(8, int(size)) * dpr
        pm = QPixmap(px, px)
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            qc = QColor(color)
            p.setPen(Qt.NoPen)
            p.setBrush(qc)
            p.drawEllipse(QRectF(0, 0, px, px))
            # 人型のシルエット（背景色で抜く）
            p.setBrush(QColor(255, 255, 255, 210))
            p.drawEllipse(QRectF(px * 0.33, px * 0.20, px * 0.34, px * 0.34))
            path = QPainterPath()
            path.moveTo(px * 0.18, px * 0.86)
            path.quadTo(px * 0.5, px * 0.52, px * 0.82, px * 0.86)
            path.lineTo(px * 0.82, px * 0.90)
            path.lineTo(px * 0.18, px * 0.90)
            path.closeSubpath()
            p.drawPath(path)
        finally:
            p.end()
        icon.addPixmap(pm)
    return icon


def rounded_avatar(pix: QPixmap, size: int = 16, radius: float = 8.0) -> QPixmap:
    """読み込んだ投稿者アイコンを丸く切り抜く（16px なら円になる）"""
    if pix is None or pix.isNull():
        return QPixmap()
    size = max(8, int(size))
    scaled = pix.scaled(size, size, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    try:
        p.setRenderHint(QPainter.Antialiasing, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, size, size), radius, radius)
        p.setClipPath(path)
        x = (size - scaled.width()) / 2.0
        y = (size - scaled.height()) / 2.0
        p.drawPixmap(int(x), int(y), scaled)
    finally:
        p.end()
    return out
