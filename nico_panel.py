import re
import html
import bisect
import time
import webbrowser
import threading
from concurrent.futures import ThreadPoolExecutor
from PySide6.QtCore import Qt, Signal, QObject, QSize, QEvent, QRect, QPoint, QTimer
from PySide6.QtGui import QPixmap, QIcon, QFontMetrics, QCursor
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget, QPushButton,
    QListWidget, QListWidgetItem, QLineEdit, QComboBox, QLabel,
    QSlider,
    QTextBrowser, QMainWindow, QScrollArea, QLayout, QSizePolicy,
    QAbstractItemView, QStackedWidget, QToolTip, QMenu, QInputDialog
)
from nico_update_check import UpdateNotice
import nico_api
import nico_icons


# ウィンドウタイトル（メイン窓 / 分離時の左右パネル）
# タイトルバーは「いま何を見ているか」ではなく「どのパネルか」だけを示す。
# 動画のタイトルは動画左上のオーバーレイとコメントタブ上部に出す（nico_player.py）。
APP_TITLE = "簡易ニコ動"
APP_TITLE_LEFT = "簡易ニコ動左パネル"
APP_TITLE_RIGHT = "簡易ニコ動右パネル"


def window_title_for(detached: bool) -> str:
    """メイン窓のタイトル。分離中は左側（動画側）のパネル名にする"""
    return APP_TITLE_LEFT if detached else APP_TITLE


def sanitize_desc_html(desc: str) -> str:
    """概要欄 HTML を表示用に整える（リンク化＋危険な href の無効化）

    既存の ``<a>`` はそのまま通すが、href が http/https（と内部遷移用の
    nico://）以外のもの（file:// 等）はリンクとして残さない。
    """
    parts = re.split(r'(<a\b[^>]*>.*?</a>|<[^>]+>)', desc or "",
                     flags=re.IGNORECASE | re.DOTALL)
    href_re = re.compile(
        r"""<a\b[^>]*\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""",
        re.IGNORECASE)
    strip_re = re.compile(
        r"""\s*href\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
    out_parts = []
    for part in parts:
        if part.startswith("<"):
            m = href_re.match(part)
            if m:
                href = next(g for g in m.groups() if g is not None).strip()
                if not (nico_api.is_http_url(href)
                        or href.startswith(("nico://video/", "nico://mylist/"))):
                    # リンク先だけ落として本文は残す
                    part = strip_re.sub("", part, count=1)
            out_parts.append(part)
        else:
            part = re.sub(r"""(https?://[^\s<>"']+)""",
                          r'<a href="\1">\1</a>', part)
            part = re.sub(r'(?<![/\w])((?:sm|nm|so)\d+)',
                          r'<a href="nico://video/\1">\1</a>', part)
            part = re.sub(r'mylist/(\d+)',
                          r'<a href="nico://mylist/\1">mylist/\1</a>', part)
            out_parts.append(part)
    return "".join(out_parts)


def desc_link_action(url: str):
    """概要欄リンクの遷移先を決める（純粋関数）

    戻り値は ("video", id) / ("mylist", id) / ("external", url) / None。
    外部で開くのは http/https だけ。nicovideo.jp / nico.ms の判定は
    ホスト名の境界付き一致で行う（偽ドメインを通さない）。
    """
    s = str(url or "").strip()
    if s.startswith("nico://video/"):
        return ("video", s[len("nico://video/"):])
    if s.startswith("nico://mylist/"):
        return ("mylist", s[len("nico://mylist/"):])
    if not nico_api.is_http_url(s):
        return None
    host = nico_api.url_host(s)
    if nico_api.host_matches_domain(host, "nicovideo.jp") or \
            nico_api.host_matches_domain(host, "nico.ms"):
        m = re.search(r'/watch/((?:sm|nm|so)\d+)', s) or \
            re.search(r'/((?:sm|nm|so)\d+)(?:[/?#]|$)', s)
        if m:
            return ("video", m.group(1))
        m = re.search(r'/(?:my/)?mylist/(\d+)', s)
        if m:
            return ("mylist", m.group(1))
    return ("external", s)


class OwnerIconLabel(QLabel):
    """検索結果・履歴の行に出す投稿者ミニアイコン（16px）

    クリックは「投稿者検索」だけに使い、親の行（動画再生）へマウスイベントを
    伝えない。QLabel のリンクと同じく、ここを押しても動画は始まらない。
    """

    clicked = Signal()

    def __init__(self, size: int = 16, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignCenter)
        self.setCursor(Qt.PointingHandCursor)
        self._has_icon = False

    def mousePressEvent(self, event):
        # accept して親（VideoRowWidget）の mousePressEvent に渡さない
        if event.button() == Qt.LeftButton:
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            event.accept()
            self.clicked.emit()
            return
        super().mouseReleaseEvent(event)


class VideoRowWidget(QWidget):
    """検索結果1行（サムネイル＋タイトル＋投稿者リンク＋数値）

    `QListWidget.setItemWidget` で行に載せる1件分のウィジェット。
    サムネイルは `_queue_thumb` の遅延読み込みから `set_thumb` で届く。

    - タイトル・サムネイル・余白のクリック → 再生（play_requested）
    - 投稿者名のリンク / 丸い投稿者アイコン → その投稿者の動画一覧（owner_requested）
    - 横の 🌐 → ニコニコの投稿者ページをブラウザで開く（profile_requested）

    リンク以外のクリックは QLabel が受け取らず親へ伝わるので、
    再生の入口はこのウィジェットの mousePressEvent に置いている。
    投稿者名・アイコンを押したときは「投稿者検索だけで動画は再生しない」を
    守るため、リンク系の子ウィジェットに触れた直後は再生を抑止する。
    行の選択色は QListWidget が描くので、背景は透明にしておく。
    """

    play_requested = Signal(str)
    owner_requested = Signal(str, str, str)  # owner_id, owner_name, owner_type
    profile_requested = Signal(str)          # ブラウザで開くURL
    # 右クリックメニュー（マイリストに追加）の組み立てはパネル側が行う
    mylist_menu_requested = Signal(str, object)  # video_id, 画面上の位置(QPoint)

    ROW_HEIGHT = 82
    THUMB_W, THUMB_H = 112, 63

    def __init__(self, video: dict, theme: str = "light", parent=None):
        super().__init__(parent)
        self.video_id = video.get("id", "")
        self.owner_id = str(video.get("owner_id") or "")
        self.owner_name = video.get("owner") or ""
        self.owner_type = video.get("owner_type") or "user"
        self.owner_icon_url = str(video.get("owner_icon_url") or "")
        self._theme = theme
        # リンク系を押した直後は再生しない（イベントの伝播に頼らない保険）
        self._suppress_play_until = 0.0

        self.setCursor(Qt.PointingHandCursor)
        # テーマの QSS は QWidget 全体に背景色を付けている。ここで透明に
        # しておかないと、行ごとに黒い箱が乗ったように見えてしまう。
        self.setStyleSheet("background: transparent;")
        self.setFixedHeight(self.ROW_HEIGHT)
        # 右クリックメニューはパネル側（マイリスト一覧の持ち主）が組み立てる
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(
            lambda pos: self.mylist_menu_requested.emit(
                self.video_id, self.mapToGlobal(pos)))

        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 2, 6, 2)
        lay.setSpacing(8)

        self.thumb_lbl = QLabel()
        self.thumb_lbl.setFixedSize(self.THUMB_W, self.THUMB_H)
        self.thumb_lbl.setAlignment(Qt.AlignCenter)
        self.thumb_lbl.setStyleSheet(
            "background-color:#000000; border-radius:3px; color:#888888; font-size:10px;"
        )
        self.thumb_lbl.setToolTip("サムネイル（クリックで再生）")
        lay.addWidget(self.thumb_lbl, 0, Qt.AlignTop)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(2)

        title = video.get("title") or ""
        self.title_lbl = QLabel(title)
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setToolTip(title)
        self.title_lbl.setStyleSheet("font-size:12px; font-weight:600;")
        self.title_lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        # 長いタイトルは2行分の高さを確保して折り返す（全文はツールチップ）
        self.title_lbl.setFixedHeight(32)
        right.addWidget(self.title_lbl)

        owner_row = QHBoxLayout()
        owner_row.setContentsMargins(0, 0, 0, 0)
        owner_row.setSpacing(4)
        # 丸いミニアイコン（URL が無いときはグレーの人型プレースホルダ）
        self.owner_icon = OwnerIconLabel(16)
        self.owner_icon.clicked.connect(self._on_owner_icon_clicked)
        self.owner_icon.installEventFilter(self)
        owner_row.addWidget(self.owner_icon)

        self.owner_lbl = QLabel()
        self.owner_lbl.setTextFormat(Qt.RichText)
        self.owner_lbl.setTextInteractionFlags(Qt.LinksAccessibleByMouse)
        self.owner_lbl.setStyleSheet("font-size:11px;")
        self.owner_lbl.linkActivated.connect(self._on_link)
        self.owner_lbl.installEventFilter(self)
        owner_row.addWidget(self.owner_lbl)

        self.profile_lbl = QLabel()
        self.profile_lbl.setTextFormat(Qt.RichText)
        self.profile_lbl.setTextInteractionFlags(Qt.LinksAccessibleByMouse)
        self.profile_lbl.setStyleSheet("font-size:11px;")
        self.profile_lbl.setToolTip("ニコニコの投稿者ページをブラウザで開く")
        self.profile_lbl.setCursor(Qt.PointingHandCursor)
        self.profile_lbl.linkActivated.connect(self._on_link)
        self.profile_lbl.installEventFilter(self)
        owner_row.addWidget(self.profile_lbl)
        owner_row.addStretch(1)
        # 投稿日は投稿者名と同じ行の右端へ（数値行を短くして切れにくくする）
        self.date_lbl = QLabel(str(video.get("date", "")))
        self.date_lbl.setStyleSheet("color:#888888; font-size:10px;")
        owner_row.addWidget(self.date_lbl)
        right.addLayout(owner_row)

        self.meta_lbl = QLabel(
            f"▶{int(video.get('view') or 0):,}  💬{int(video.get('comment') or 0):,}"
        )
        # パネルが狭いときは右端で「…」に縮める（数字を切らないよう幅に合わせる）
        self._meta_full = self.meta_lbl.text()
        self.meta_lbl.setToolTip(f"{video.get('date', '')}  {self._meta_full}")
        self.meta_lbl.setStyleSheet("color:#888888; font-size:10px;")
        # 文字幅より狭いときは縮められるようにする（これが無いと行からはみ出す）
        self.meta_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        # 幅が決まったタイミングで省略幅を計算し直す
        self.meta_lbl.installEventFilter(self)
        right.addWidget(self.meta_lbl)
        right.addStretch(1)
        lay.addLayout(right, 1)

        self.apply_theme(theme)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_meta()

    def eventFilter(self, obj, event):
        if obj is self.meta_lbl and event.type() == QEvent.Resize:
            self._fit_meta()
        # 投稿者名・アイコン・🌐 を触ったら、その直後のクリックでは再生しない
        if obj in (self.owner_lbl, self.profile_lbl, self.owner_icon) and event.type() in (
                QEvent.MouseButtonPress, QEvent.MouseButtonRelease,
                QEvent.MouseButtonDblClick):
            self._suppress_play_until = time.monotonic() + 0.5
        return super().eventFilter(obj, event)

    def _fit_meta(self):
        """数値行が幅に収まらないときだけ末尾を省略する

        💬 などの絵文字は QFontMetrics の幅より実際に広く描かれることがあるので、
        右端に少し余白を残して判定する。
        """
        avail = self.meta_lbl.width()
        if avail <= 0 or not self._meta_full:
            return
        avail = max(0, avail - 10)
        fm = self.meta_lbl.fontMetrics()
        text = self._meta_full
        if fm.horizontalAdvance(text) > avail:
            text = fm.elidedText(self._meta_full, Qt.ElideRight, avail)
        if self.meta_lbl.text() != text:
            self.meta_lbl.setText(text)

    # --------------------------------------------------------- 見た目
    def _link_color(self) -> str:
        return "#66b2ff" if self._theme == "dark" else "#0066cc"

    def apply_theme(self, theme: str):
        self._theme = theme
        color = self._link_color()
        # 行の文字色はテーマで明示する（パレット任せだと、ライトで白文字に
        # なって背景に溶けてしまう環境がある）
        if theme == "dark":
            self.title_lbl.setStyleSheet("font-size:12px; font-weight:600; color:#e6e6e6;")
            self.meta_lbl.setStyleSheet("color:#9aa0a6; font-size:10px;")
            self.date_lbl.setStyleSheet("color:#9aa0a6; font-size:10px;")
        else:
            self.title_lbl.setStyleSheet("font-size:12px; font-weight:600; color:#1a1a1a;")
            self.meta_lbl.setStyleSheet("color:#777777; font-size:10px;")
            self.date_lbl.setStyleSheet("color:#777777; font-size:10px;")
        self._fit_meta()
        # アイコン未取得（URL なし / 読み込み前）はテーマに合う丸い代替を出す
        self._apply_owner_placeholder()
        if not self.owner_name or self.owner_type == "hidden":
            text = "投稿者非公開" if self.owner_type == "hidden" else "投稿者不明"
            self.owner_lbl.setText(f'<span style="color:#888888;">{text}</span>')
            self.profile_lbl.setText("")
            self.owner_icon.setVisible(self.owner_type != "hidden")
            self.owner_icon.setToolTip("投稿者情報がありません")
            return
        self.owner_icon.setVisible(True)
        name = html.escape(self.owner_name)
        href = f"owner:{self.owner_type}:{self.owner_id}"
        self.owner_lbl.setText(
            f'<a href="{href}" style="color:{color}; text-decoration:none;">{name}</a>'
        )
        self.owner_lbl.setToolTip(
            f"{self.owner_name} の投稿動画をこのアプリで開く"
            if self.owner_type != "channel"
            else f"{self.owner_name} のチャンネルページをブラウザで開く"
        )
        if self.owner_id:
            self.profile_lbl.setText(
                f'<a href="profile:{self.owner_type}:{self.owner_id}" '
                f'style="color:{color}; text-decoration:none;">🌐</a>'
            )
        else:
            self.profile_lbl.setText("")
        self.owner_icon.setToolTip(
            f"{self.owner_name} の投稿動画をこのアプリで開く"
            if self.owner_type != "channel"
            else f"{self.owner_name} のチャンネルページをブラウザで開く"
        )

    def _apply_owner_placeholder(self):
        """アイコン未取得の間もレイアウトが崩れないよう固定サイズの丸を出す"""
        if getattr(self, "_has_owner_icon", False):
            return
        color = "#6b7280" if self._theme == "dark" else "#9aa0a6"
        self.owner_icon.setPixmap(
            nico_icons.make_avatar_placeholder(color, 16).pixmap(16, 16))

    def set_owner_icon(self, pix: QPixmap):
        """非同期で届いた投稿者アイコンを丸く切り抜いて貼る"""
        rounded = nico_icons.rounded_avatar(pix, 16)
        if rounded.isNull():
            return
        self.owner_icon.setPixmap(rounded)
        self._has_owner_icon = True

    def _on_owner_icon_clicked(self):
        """アイコンのクリックも投稿者名と同じ（動画再生はしない）"""
        if not self.owner_id or self.owner_type == "hidden":
            return
        self.owner_requested.emit(self.owner_id, self.owner_name, self.owner_type)

    def set_thumb(self, pix: QPixmap):
        """遅延読み込みで届いたサムネイルを貼る（切り抜き表示）"""
        scaled = pix.scaled(
            self.THUMB_W, self.THUMB_H,
            Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation,
        )
        self.thumb_lbl.setPixmap(scaled)

    # --------------------------------------------------------- 操作
    def _on_link(self, href: str):
        kind, _, rest = href.partition(":")
        owner_type, _, owner_id = rest.partition(":")
        if kind == "owner" and owner_id:
            self.owner_requested.emit(owner_id, self.owner_name, owner_type)
        elif kind == "profile" and owner_id:
            base = "channel" if owner_type == "channel" else "user"
            self.profile_requested.emit(f"https://www.nicovideo.jp/{base}/{owner_id}")

    def mousePressEvent(self, event):
        if (event.button() == Qt.LeftButton and self.video_id
                and time.monotonic() >= self._suppress_play_until):
            self.play_requested.emit(self.video_id)
        super().mousePressEvent(event)


class FollowingRowWidget(QWidget):
    """フォロー中ユーザー1行（アイコン＋名前＋自己紹介）

    クリックでその投稿者の動画一覧へ進む（clicked にユーザーIDを渡す）。
    アイコンは `_queue_owner_icon` の遅延読み込みから `set_owner_icon` で届く。
    """

    clicked = Signal(str)

    ROW_HEIGHT = 56
    ICON_SIZE = 40

    def __init__(self, user: dict, theme: str = "light", parent=None):
        super().__init__(parent)
        self.user_id = str(user.get("id") or "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(8)
        self.icon_lbl = QLabel()
        self.icon_lbl.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        self.icon_lbl.setStyleSheet(
            "background: #999; border-radius: 20px; color: #fff;")
        self.icon_lbl.setAlignment(Qt.AlignCenter)
        self.icon_lbl.setText("👤")
        lay.addWidget(self.icon_lbl)
        texts = QVBoxLayout()
        texts.setSpacing(1)
        name = QLabel(user.get("name") or "")
        name.setStyleSheet("font-weight: bold; font-size: 12px;")
        texts.addWidget(name)
        desc = user.get("description") or ""
        if desc:
            d = QLabel(desc)
            d.setStyleSheet("color: #888; font-size: 11px;")
            d.setWordWrap(True)
            texts.addWidget(d)
        texts.addStretch(1)
        lay.addLayout(texts, 1)

    def set_owner_icon(self, pix: QPixmap):
        scaled = pix.scaled(self.ICON_SIZE, self.ICON_SIZE,
                            Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        self.icon_lbl.setPixmap(scaled)
        self.icon_lbl.setText("")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.user_id:
            self.clicked.emit(self.user_id)
        super().mousePressEvent(event)


class SeriesRowWidget(QWidget):
    """シリーズ1行（サムネイル＋タイトル＋件数）

    クリックでシリーズの中身へ進む（clicked にシリーズIDを渡す）。
    サムネイルは `_queue_thumb` の遅延読み込みから `set_thumb` で届く。
    """

    clicked = Signal(str)

    ROW_HEIGHT = 71
    THUMB_W, THUMB_H = 112, 63

    def __init__(self, series: dict, theme: str = "light", parent=None):
        super().__init__(parent)
        self.series_id = str(series.get("id") or "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(8)
        self.thumb_lbl = QLabel()
        self.thumb_lbl.setFixedSize(self.THUMB_W, self.THUMB_H)
        self.thumb_lbl.setStyleSheet("background: #666;")
        self.thumb_lbl.setAlignment(Qt.AlignCenter)
        self.thumb_lbl.setText("🎞")
        lay.addWidget(self.thumb_lbl)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        title = QLabel(series.get("title") or "")
        title.setStyleSheet("font-weight: bold; font-size: 12px;")
        title.setWordWrap(True)
        texts.addWidget(title)
        meta = QLabel(f"全{series.get('item_count', 0)}件")
        meta.setStyleSheet("color: #888; font-size: 11px;")
        texts.addWidget(meta)
        texts.addStretch(1)
        lay.addLayout(texts, 1)

    def set_thumb(self, pix: QPixmap):
        scaled = pix.scaled(self.THUMB_W, self.THUMB_H,
                            Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        self.thumb_lbl.setPixmap(scaled)
        self.thumb_lbl.setText("")

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.series_id:
            self.clicked.emit(self.series_id)
        super().mousePressEvent(event)


class PanelSignals(QObject):
    # 各 *_loaded の末尾は読込世代。古い結果が新しい画面を上書きしないため
    home_loaded = Signal(list, int)
    # (履歴の項目, 取得元, 世代)
    # 取得元は "account"（ニコ動のアカウント履歴）か "local"（このアプリで観た履歴）
    history_loaded = Signal(list, str, int)
    search_loaded = Signal(int, list, str, bool, int)
    # マイページ: 自分のマイリスト一覧 / マイリストの中身（名前, 全件の動画）
    my_mylists_loaded = Signal(list, int)
    my_mylist_contents_loaded = Signal(str, list, int)
    # マイページ: フォロー中ユーザー（1ページ分, 次ページ有無, 総件数, 世代）
    my_followings_loaded = Signal(list, bool, int, int)
    # 投稿者ビュー: 投稿者の動画（総件数, 動画, 世代）/ シリーズ一覧 / シリーズの中身
    owner_videos_loaded = Signal(int, list, int)
    owner_series_loaded = Signal(int, list, int)
    series_videos_loaded = Signal(str, int, list, int)
    # 読込失敗（ローダー名, 世代, メッセージ）。旧読込の失敗は捨てる
    load_error = Signal(str, int, str)
    # マイリスト追加などの結果（画面に出す短い文言）
    mylist_notice = Signal(str)
    thumb_ready = Signal(object, str, bytes)
    owner_icon_ready = Signal(object, str, bytes)
    error = Signal(str)


class DetachedPanelWindow(QMainWindow):
    """コメント・情報パネルを別ウィンドウに分離したときの受け皿"""
    closed_to_dock = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE_RIGHT)
        self.resize(400, 680)

    def closeEvent(self, event):
        event.ignore()
        self.closed_to_dock.emit()


class CommentListWidget(QListWidget):
    """コメント一覧用の QListWidget。

    ウィンドウ幅に収まりきっていないコメントだけ、マウスオーバー時に
    全文をツールチップで表示する。収まっている短いコメントでは何も出さない。

    判定は固定文字数ではなく QFontMetrics でその都度行うので、
    ウィンドウの横幅を変えたとき・設定でコメント文字サイズを変えたときも
    常に今の見た目どおりに「収まっているか」が判定される。
    """

    # アイテムの描画で左右に空く余白の見積もり（境界の誤差はツールチップを
    # 出す側に倒したいので、小さめに見積もる）
    ITEM_PADDING = 8

    # 行に持たせるデータ（UserRole はクリックでの移動位置に使っている）
    ROLE_SEC = Qt.UserRole
    ROLE_BODY = Qt.UserRole + 1
    ROLE_USER_ID = Qt.UserRole + 2

    # 右クリックメニューからの NG 追加（パネル本体が本体へ取り次ぐ）
    ng_word_requested = Signal(str)
    ng_user_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        # 再生中はコメント一覧が自動スクロールする。別の行にツールチップが
        # 残らないよう、スクロールしたら閉じる（次のホバーで再判定）。
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.hide_tooltip())
        # 行を右クリック →「このワードを NG に追加」「この投稿者を NG に追加」
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._on_context_menu)

    # ----------------------------------------------------------- 判定
    def _item_font(self, item: QListWidgetItem):
        """その行を実際に描いているフォント（未設定ならウィジェットのフォント）"""
        font = item.font()
        if font.pointSizeF() <= 0 and font.pixelSize() <= 0:
            font = self.font()
        return font

    def _content_width(self, item: QListWidgetItem) -> int:
        """その行の文字が実際に描ける幅（スクロールバーや余白を除いた実幅）"""
        vp = self.viewport()
        if vp is None:
            return 0
        # viewport 幅はスクロールバーを含まない。行の矩形はレイアウト済みなら
        # 実際の描画幅を返すので、小さいほうを採用する。
        width = vp.width()
        rect = self.visualItemRect(item)
        if rect.isValid() and rect.width() > 0:
            width = min(width, rect.width())
        width -= self.ITEM_PADDING
        return max(width, 0)

    def text_fits(self, item: QListWidgetItem) -> bool:
        """コメント全文が今の幅・行の高さに収まっているか"""
        text = item.text()
        if not text:
            return True
        avail = self._content_width(item)
        if avail <= 0:
            # まだレイアウトが決まっていない（非表示・生成直後）ときは出さない
            return True
        fm = QFontMetrics(self._item_font(item))
        lines = text.split("\n")
        if any(fm.horizontalAdvance(line) > avail for line in lines):
            return False
        if len(lines) > 1:
            rect = self.visualItemRect(item)
            row_h = rect.height() if rect.isValid() and rect.height() > 0 else 0
            if row_h and row_h < fm.lineSpacing() * len(lines):
                return False
        return True

    def tooltip_text(self, item: QListWidgetItem) -> str:
        """ツールチップに出す本文（プレーンテキスト）

        横幅は指定せず、元の改行（\n）以外では折り返さずに全文を出す。
        長いコメントはツールチップ側のウィンドウが文字幅に合わせて広がる。
        """
        return item.text()

    # ------------------------------------------------------- イベント処理
    def viewportEvent(self, event) -> bool:
        if event.type() == QEvent.ToolTip:
            self._on_tooltip(event)
            return True
        if event.type() in (QEvent.Leave, QEvent.Hide):
            self.hide_tooltip()
        return super().viewportEvent(event)

    def _on_tooltip(self, event):
        item = self.itemAt(event.pos())
        if item is None or self.text_fits(item):
            # 収まっている短いコメントには何も出さない
            self.hide_tooltip()
            return
        QToolTip.showText(event.globalPos(), self.tooltip_text(item), self,
                          self.visualItemRect(item))

    def hide_tooltip(self):
        QToolTip.hideText()

    def refresh_tooltips(self):
        """文字サイズ変更などで今のツールチップが古くなったときに閉じる"""
        self.hide_tooltip()
        self.viewport().update()

    def resizeEvent(self, event):
        # 幅が変わったら「収まっているか」の判定も変わる。開いている
        # ツールチップは古い判定のままなので閉じる（次のホバーで再判定）。
        self.hide_tooltip()
        super().resizeEvent(event)

    # --------------------------------------------------- NG（右クリック）
    def comment_at(self, pos):
        """その位置の行の (本文, 投稿者ID)。行が無ければ ("", "")"""
        item = self.itemAt(pos)
        if item is None:
            return "", ""
        body = item.data(self.ROLE_BODY) or ""
        user_id = item.data(self.ROLE_USER_ID) or ""
        return str(body), str(user_id)

    def _on_context_menu(self, pos):
        body, user_id = self.comment_at(pos)
        if not body and not user_id:
            return
        self.hide_tooltip()
        menu = QMenu(self)
        word_action = menu.addAction("このワードを NG に追加…")
        if user_id:
            user_action = menu.addAction(f"この投稿者（{user_id}）を NG に追加")
        else:
            user_action = menu.addAction("この投稿者を NG に追加")
        user_action.setEnabled(bool(user_id))
        chosen = menu.exec(self.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is word_action:
            self._ask_ng_word(body)
        elif chosen is user_action and user_id:
            self.ng_user_requested.emit(user_id)

    def _ask_ng_word(self, body: str):
        """本文を初期値にした入力欄を出し、決まったワードを NG に追加する"""
        text, ok = QInputDialog.getText(
            self, "NGワードに追加",
            "NG にするワード（本文の一部でかまいません）:",
            QLineEdit.Normal, body)
        if not ok:
            return
        word = (text or "").strip()
        if word:
            self.ng_word_requested.emit(word)


class FlowLayout(QLayout):
    """横幅に合わせて自動で折り返すレイアウト（Qt 標準の FlowLayout パターン）

    タグ一覧のように数も文字幅もまちまちなボタンを、2列固定ではなく
    パネルの幅に合わせて自然に並べるためのもの。行に収まらなくなった
    アイテムは次の行へ送られ、1つだけの行が親幅を超える場合は親幅に
    収まるよう切り詰める（横スクロール・横はみ出しを出さない）。
    """

    def __init__(self, parent=None, margin: int = 0,
                 h_spacing: int = 6, v_spacing: int = 4):
        super().__init__(parent)
        self._items = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        self.setContentsMargins(margin, margin, margin, margin)

    # ------------------------------------------------ QLayout の必須実装
    def addItem(self, item):
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientations(Qt.Orientation(0))

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, max(0, int(width)), 0), test_only=True)

    def setGeometry(self, rect: QRect):
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        # 幅はごく小さくてよい（狭くなったら折り返すのがこのレイアウトの役目）。
        # 幅をアイテム幅まで広げると、パネルを細くしたときに容器が縮まなくなる。
        h = 0
        for item in self._items:
            h = max(h, item.sizeHint().height())
        m = self.contentsMargins()
        return QSize(24 + m.left() + m.right(), h + m.top() + m.bottom())

    # ------------------------------------------------------------- 本体
    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        """rect 幅に並べたときの高さを返す（test_only=False なら実際に配置する）"""
        m = self.contentsMargins()
        left = rect.x() + m.left()
        right = rect.right() - m.right()
        avail = max(0, right - left + 1)
        x = left
        y = rect.y() + m.top()
        line_h = 0

        for item in self._items:
            hint = item.sizeHint()
            # 1つで親幅を超えるアイテムは親幅に収める（横はみ出し防止）
            w = min(hint.width(), avail) if avail > 0 else hint.width()
            h = hint.height()
            next_x = x + w + self._h_spacing
            if next_x - self._h_spacing > right + 1 and line_h > 0:
                # この行にはもう入らない → 次の行へ
                x = left
                y = y + line_h + self._v_spacing
                next_x = x + w + self._h_spacing
                line_h = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), QSize(w, h)))
            x = next_x
            line_h = max(line_h, h)

        return y + line_h - rect.y() + m.bottom()


class FlowContainer(QWidget):
    """FlowLayout を入れる容器

    QScrollArea(widgetResizable=True) は子の heightForWidth を見てくれず、
    そのままだと折り返した2行目以降が切れてスクロールもできない。
    自分の幅に対して必要な高さを minimumHeight に反映して、縦スクロールを
    正しく効かせる。
    """

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.update_flow_height()

    def update_flow_height(self):
        lay = self.layout()
        if lay is None or not lay.hasHeightForWidth():
            return
        h = lay.heightForWidth(self.width())
        if self.minimumHeight() != h:
            self.setMinimumHeight(h)


class TagButton(QPushButton):
    """タグ1つ分のチップ風ボタン

    文字幅に合わせた自然なサイズで、横には不自然に伸びない（行の残りを
    埋めない）。親幅に収まらない長いタグは末尾を「…」で省略し、全文は
    ツールチップで読めるようにする。
    """

    #: 省略判定の保険（スタイルの文字描画マージンぶん、末尾の「…」が
    #: ボタン端で切れないように少し多めに空ける）
    ELIDE_MARGIN = 8

    def __init__(self, tag: str, parent=None):
        super().__init__(tag, parent)
        self.full_text = tag
        self.setToolTip(tag)
        self.setCursor(Qt.PointingHandCursor)
        self.setStyleSheet(
            # 縦は絶対に潰さない: 文字の上下に十分な余白をとり、最小高さも明示する
            "padding: 4px 10px; font-size: 11px; min-height: 16px;"
        )
        # 横は文字幅なり（行の残りを埋めない）/ 縦は固定で圧縮させない
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)

    def minimumSizeHint(self) -> QSize:
        # 長いタグ1つでパネルの最小幅を押し上げない（縮めたら … で省略する）
        return QSize(24, super().minimumSizeHint().height())

    def _overhead(self) -> int:
        """文字以外に必要な幅（padding・border など）を実測する"""
        fm = self.fontMetrics()
        full_w = fm.horizontalAdvance(self.full_text)
        if self.text() != self.full_text:
            self.setText(self.full_text)
        return max(0, self.sizeHint().width() - full_w)

    def fit_to_width(self, avail: int) -> bool:
        """幅 avail に収まるようテキストを省略する（変化があれば True）"""
        fm = self.fontMetrics()
        overhead = self._overhead()
        total = fm.horizontalAdvance(self.full_text) + overhead
        if total <= avail:
            new_text = self.full_text
        else:
            room = max(0, avail - overhead - self.ELIDE_MARGIN)
            new_text = fm.elidedText(self.full_text, Qt.ElideRight, room)
        if new_text != self.text():
            self.setText(new_text)
            return True
        return False

    def is_elided(self) -> bool:
        return self.text() != self.full_text


class SidePanelWidget(QWidget):
    play_requested = Signal(str)
    # リスト内再生（連続再生用）: (動画ID, キュー全体の動画ID列, キュー内の位置)
    play_queue_requested = Signal(str, list, int)
    seek_requested = Signal(float)
    detach_toggled = Signal(bool)
    magnet_toggled = Signal(bool)
    maximize_toggled = Signal()
    # 音量（0〜100）。メイン窓側で mpv の音量に反映する
    volume_changed = Signal(int)
    # コメント一覧の右クリックから「NG に追加」されたとき（本体側で設定に保存する）
    ng_word_requested = Signal(str)
    ng_user_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        # メイン窓の右ペイン（分離対象の箱）。左の動画ペインとの境界を
        # テーマに合わせた枠線で示すため、objectName を付けておく。
        self.setObjectName("sidePanel")
        self.setProperty("detached", False)
        self.signals = PanelSignals()
        self.signals.home_loaded.connect(self._on_home_loaded)
        self.signals.history_loaded.connect(self._on_history_loaded)
        self.signals.search_loaded.connect(self._on_search_loaded)
        self.signals.my_mylists_loaded.connect(self._on_my_mylists_loaded)
        self.signals.my_mylist_contents_loaded.connect(self._on_my_mylist_contents_loaded)
        self.signals.my_followings_loaded.connect(self._on_my_followings_loaded)
        self.signals.owner_videos_loaded.connect(self._on_owner_videos_loaded)
        self.signals.owner_series_loaded.connect(self._on_owner_series_loaded)
        self.signals.series_videos_loaded.connect(self._on_series_videos_loaded)
        self.signals.mylist_notice.connect(self._on_mylist_notice)
        self.signals.thumb_ready.connect(self._on_thumb_ready)
        self.signals.owner_icon_ready.connect(self._on_owner_icon_ready)
        self.signals.error.connect(self._on_error)
        self.signals.load_error.connect(self._on_load_error)

        self.is_detached = False
        # ローダーごとの読込世代。新しい読込を始めるたびに増やし、
        # 古いワーカーの結果・失敗を画面へ反映しない
        self._load_generations = {}
        self.home_kind = "recommend"
        self.history_loaded_once = False
        self.search_mode = "keyword"
        self.search_query = ""
        self.search_page = 1
        self.search_total = 0
        self.search_owner_name = ""
        self.current_owner_id = ""
        # マイページタブの状態
        self.mypage_loaded_once = False
        self.mypage_view = "mylist"
        self.my_mylists = []
        self.current_mylist_id = ""
        self.current_mylist_name = ""
        self.mylist_page = 1
        self.mylist_has_next = False
        self._mylist_page_ids = []
        # 開いているマイリストの中身（全件。ページ送りはこの場で切り出す）
        self._mylist_all_items = []
        # フォロー中リスト（API のページ単位で読み込む）
        self.followings_page = 1
        self.followings_has_next = False
        self.followings_loaded_once = False
        # 投稿者ビュー（ドリルダウン）の状態
        # ※ current_owner_id は「再生中の動画の投稿者」（コメントタブ用）なので別名にする
        self.view_owner_id = ""
        self.view_owner_name = ""
        self.owner_videos_page = 1
        self.owner_videos_total = 0
        self._owner_page_ids = []
        self.owner_series_loaded_once = False
        self.current_series_id = ""
        self.current_series_title = ""
        self.series_page = 1
        self.series_total = 0
        self._series_page_ids = []
        self._last_desc_html = ""
        self._current_theme = "light"

        self.comment_times = []
        self.last_highlighted_row = -1
        # NG で隠している件数（コメント欄の見出しに出す）
        self._hidden_count = 0
        # サムネイルの小さなキャッシュ（URL → QPixmap、上限超過分は古い順に捨てる）
        self.thumb_cache = nico_api.BoundedCache(400)
        # 投稿者アイコンの小さなキャッシュ（URL → QPixmap）
        self.owner_icon_cache = nico_api.BoundedCache(400)
        # 取得中のもの（キー → 反映先のリスト）。同じものを重複して取りに行かない
        self._thumb_inflight = {}
        self._owner_icon_inflight = {}
        self.thumb_pool = ThreadPoolExecutor(max_workers=4)
        # コメント一覧の文字サイズ（⚙ 設定から変更できる。テーマ切替では変わらない）
        self.comment_font_size = 13

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(4)

        # 最上段コントロールバー
        # テーマ切替・ログイン・最前面はメイン窓の ⚙ 設定ウィンドウへ移したので、
        # ここは「分離 / 追従」と音量スライダーだけのスッキリした並びにする
        bar = QHBoxLayout()
        bar.setSpacing(4)

        self.detach_btn = QPushButton("分離")
        self.detach_btn.setToolTip("パネルを別ウィンドウに分離 / 合体")
        self.detach_btn.clicked.connect(self._toggle_detach)

        self.magnet_chk = QPushButton("追従")
        self.magnet_chk.setCheckable(True)
        self.magnet_chk.setChecked(True)
        self.magnet_chk.setToolTip("分離中、動画のウィンドウの横に合わせて追従します")
        self.magnet_chk.toggled.connect(self.magnet_toggled.emit)
        self.magnet_chk.setVisible(False)

        for b in (self.detach_btn, self.magnet_chk):
            b.setFixedHeight(26)
            b.setCursor(Qt.PointingHandCursor)

        # 音量: 左ペインの上バーから右パネル最上段の右端へ移動した。
        # 分離中もこのパネルごと別窓に付いてくるので、どこでも同じ位置で操作できる。
        self.vol_icon = QLabel("🔊")
        self.vol_icon.setToolTip("音量")
        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(80)
        self.vol_slider.setFixedWidth(90)
        self.vol_slider.setToolTip("音量（0〜100）")
        self.vol_slider.valueChanged.connect(self.volume_changed.emit)

        bar.addWidget(self.detach_btn)
        bar.addWidget(self.magnet_chk)
        bar.addStretch(1)
        bar.addWidget(self.vol_icon)
        bar.addWidget(self.vol_slider)
        root.addLayout(bar)

        # 常設検索バー（どのタブからでもすぐ検索できる）
        s_bar = QHBoxLayout()
        s_bar.setSpacing(4)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("キーワード・タグで検索...")
        self.search_input.returnPressed.connect(lambda: self.run_keyword_search(False))

        self.mode_combo = QComboBox()
        self.mode_combo.addItems(["キーワード", "タグ"])

        self.search_btn = QPushButton("検索")
        self.search_btn.setFixedWidth(48)
        self.search_btn.clicked.connect(lambda: self.run_keyword_search(False))

        s_bar.addWidget(self.search_input, 1)
        s_bar.addWidget(self.mode_combo)
        s_bar.addWidget(self.search_btn)
        root.addLayout(s_bar)

        # タブと投稿者ビュー（ドリルダウン詳細ページ）を切り替えるスタック
        self.pane_stack = QStackedWidget()
        root.addWidget(self.pane_stack, 1)
        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.pane_stack.addWidget(self.tabs)

        self._build_home_tab()
        self._build_comment_info_tab()
        self._build_history_tab()
        self._build_search_tab()
        self._build_mypage_tab()
        self._build_owner_view()

        # パネルの一番下: アップデートのお知らせ。
        # 新しいバージョンが見つかったときだけ小さく出し、通常時は行ごと
        # 隠して高さを取らない（分離中もパネルの下にそのまま付いてくる）。
        self.update_notice_row = QWidget()
        self.update_notice_row.setObjectName("updateNoticeRow")
        n_row = QHBoxLayout(self.update_notice_row)
        n_row.setContentsMargins(2, 0, 2, 0)
        n_row.addStretch(1)
        self.update_notice_btn = UpdateNotice()
        n_row.addWidget(self.update_notice_btn)
        self.update_notice_row.setVisible(False)
        root.addWidget(self.update_notice_row)

    # --- 更新のお知らせ（メイン窓から表示を制御する） ---
    def show_update_notice(self, version: str):
        self.update_notice_btn.show_version(version)
        self.update_notice_btn.apply_theme(self._current_theme)
        self.update_notice_row.setVisible(True)

    def hide_update_notice(self):
        self.update_notice_btn.clear_version()
        self.update_notice_row.setVisible(False)

    def set_theme_icon(self, theme: str):
        """テーマに合わせて概要欄のリンク色を整える

        テーマ切替ボタン自体はメイン窓の ⚙ 設定ウィンドウへ移管したので、
        ここではパネル内でテーマ依存の見た目だけを更新する。
        """
        self._current_theme = theme
        css = "a { color: #66b2ff; }" if theme == "dark" else "a { color: #0066cc; }"
        self.desc_browser.document().setDefaultStyleSheet(css)
        if self._last_desc_html:
            self.desc_browser.setHtml(self._last_desc_html)
        self.update_notice_btn.apply_theme(theme)
        # 検索結果の投稿者リンクも今のテーマの色へ（行を作り直さない）
        for i in range(self.search_list.count()):
            row = self.search_list.itemWidget(self.search_list.item(i))
            if isinstance(row, VideoRowWidget):
                row.apply_theme(theme)
        # 履歴の行も同じ（保持していないので、あれば適用）
        for i in range(self.history_list.count()):
            row = self.history_list.itemWidget(self.history_list.item(i))
            if isinstance(row, VideoRowWidget):
                row.apply_theme(theme)

    def set_detached_state(self, detached: bool):
        self.is_detached = detached
        self.detach_btn.setText("合体" if detached else "分離")
        self.magnet_chk.setVisible(detached)
        # 分離中は別窓の中央になるので、本体との境界線（枠）は消す
        self.setProperty("detached", bool(detached))
        style = self.style()
        style.unpolish(self)
        style.polish(self)
        self.update()

    def _toggle_detach(self):
        self.detach_toggled.emit(not self.is_detached)

    def _on_tab_changed(self, idx: int):
        if idx == 2 and not self.history_loaded_once:
            self.load_history()
        if idx == 4 and not self.mypage_loaded_once:
            self.load_my_mylists()

    def switch_to_comment_tab(self):
        self.tabs.setCurrentIndex(1)
        self._set_sub_view(0)

    def _apply_thumb(self, target, pix: QPixmap):
        """サムネイルを反映する（QListWidgetItem でも行ウィジェットでも使える）"""
        if pix is None or pix.isNull():
            return
        if hasattr(target, "set_thumb"):
            try:
                target.set_thumb(pix)
            except RuntimeError:
                pass
            return
        icon = QIcon(pix.scaled(112, 63, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation))
        try:
            target.setIcon(icon)
        except RuntimeError:
            pass

    def _queue_thumb(self, target, url: str, video_id: str = ""):
        if not url and not video_id:
            return
        cache_key = url or f"vid:{video_id}"
        if cache_key in self.thumb_cache:
            self._apply_thumb(target, self.thumb_cache[cache_key])
            return
        waiting = self._thumb_inflight.get(cache_key)
        if waiting is not None:
            # 取得中なので、届いたときに一緒に反映するだけにする
            waiting.append(target)
            return
        self._thumb_inflight[cache_key] = [target]

        def fetch():
            data = b""
            try:
                target_url = url or nico_api.fetch_thumb_url_fallback(video_id)
                if target_url:
                    data = nico_api.fetch_image_bytes(target_url)
            except Exception:
                data = b""
            # 失敗でも必ず知らせて、取得中の印を外せるようにする
            self.signals.thumb_ready.emit(target, cache_key, data)

        self.thumb_pool.submit(fetch)

    def _on_thumb_ready(self, target, url: str, data: bytes):
        targets = self._thumb_inflight.pop(url, None) or [target]
        if not data:
            return
        pix = QPixmap()
        if not pix.loadFromData(data):
            return
        self.thumb_cache[url] = pix
        for waiting_target in targets:
            self._apply_thumb(waiting_target, pix)

    # --- 投稿者アイコン（検索結果・履歴の行） ---
    def _queue_owner_icon(self, target, url: str):
        """投稿者アイコンをバックグラウンドで取りに行く（無ければ何もしない）

        取得前／URL が無い場合は行側が固定サイズの丸い代替を出しているので、
        ここが遅れてもレイアウトは崩れない。
        """
        if not url:
            return
        if url in self.owner_icon_cache:
            self._apply_owner_icon(target, self.owner_icon_cache[url])
            return
        waiting = self._owner_icon_inflight.get(url)
        if waiting is not None:
            waiting.append(target)
            return
        self._owner_icon_inflight[url] = [target]

        def fetch():
            try:
                data = nico_api.fetch_image_bytes(url)
            except Exception:
                data = b""
            self.signals.owner_icon_ready.emit(target, url, data)

        self.thumb_pool.submit(fetch)

    def _apply_owner_icon(self, target, pix: QPixmap):
        setter = getattr(target, "set_owner_icon", None)
        if setter is None:
            return
        try:
            setter(pix)
        except RuntimeError:
            pass

    def _on_owner_icon_ready(self, target, url: str, data: bytes):
        targets = self._owner_icon_inflight.pop(url, None) or [target]
        if not data:
            return
        pix = QPixmap()
        if not pix.loadFromData(data):
            return
        self.owner_icon_cache[url] = pix
        for waiting_target in targets:
            self._apply_owner_icon(waiting_target, pix)

    def _make_video_row(self, video: dict, play_handler=None) -> "VideoRowWidget":
        """動画1件分の行（再生・投稿者リンク・サムネ・アイコン）を作って繋ぐ

        play_handler を渡すと、行の再生シグナルはそちらへ繋ぐ
        （マイリストの中身など、連続再生のキュー付きで再生したい一覧用）。
        """
        row = VideoRowWidget(video, self._current_theme)
        if play_handler is None:
            row.play_requested.connect(self.play_requested.emit)
        else:
            row.play_requested.connect(play_handler)
        row.owner_requested.connect(self.open_owner_videos)
        row.profile_requested.connect(webbrowser.open)
        row.mylist_menu_requested.connect(self._show_mylist_menu)
        self._queue_thumb(row, video.get("thumb", ""), video.get("id", ""))
        self._queue_owner_icon(row, video.get("owner_icon_url", ""))
        return row

    # --- 1. ホームタブ ---
    def _build_home_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)

        top = QHBoxLayout()
        self.btn_rec = QPushButton("おすすめ")
        self.btn_fol = QPushButton("フォロー新着")
        self.btn_ref = QPushButton("🔄")
        self.btn_ref.setFixedWidth(36)

        self.btn_rec.clicked.connect(lambda: self.load_home("recommend"))
        self.btn_fol.clicked.connect(lambda: self.load_home("follow"))
        self.btn_ref.clicked.connect(lambda: self.load_home(self.home_kind))

        top.addWidget(self.btn_rec)
        top.addWidget(self.btn_fol)
        top.addWidget(self.btn_ref)
        lay.addLayout(top)

        self.home_status = QLabel("「おすすめ」または「フォロー新着」を押すと読み込みます")
        self.home_status.setStyleSheet("color: #888; font-size: 11px;")
        lay.addWidget(self.home_status)

        self.home_list = QListWidget()
        self.home_list.setIconSize(QSize(112, 63))
        self.home_list.setWordWrap(True)
        self.home_list.setSpacing(3)
        # 行は VideoRowWidget がクリックを受ける（itemClicked は使わない）。
        # 投稿者名・アイコンのクリックで親の再生シグナルが発火しないようにする。
        lay.addWidget(self.home_list, 1)
        self.tabs.addTab(w, "🏠 ホーム")

    def _next_generation(self, key: str) -> int:
        gen = self._load_generations.get(key, 0) + 1
        self._load_generations[key] = gen
        return gen

    def _generation_ok(self, key: str, generation) -> bool:
        # generation=None は直接呼び出し（テスト等）として通す
        return generation is None or generation == self._load_generations.get(key, 0)

    def _invalidate_generations(self, *keys: str):
        for key in keys:
            self._next_generation(key)

    def _on_load_error(self, key: str, generation: int, msg: str):
        if not self._generation_ok(key, generation):
            return
        self._on_error(msg)

    def load_home(self, kind: str):
        gen = self._next_generation("home")
        self.home_kind = kind
        self.home_status.setText("読み込み中...")
        self.home_list.clear()

        def worker():
            try:
                items = nico_api.fetch_home_videos(kind)
                self.signals.home_loaded.emit(items, gen)
            except Exception as e:
                self.signals.load_error.emit("home", gen, f"ホーム取得エラー（フォロー新着はログインが必要です）: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_home_loaded(self, items: list, generation=None):
        if not self._generation_ok("home", generation):
            return
        self.home_list.clear()
        self.home_status.setText(f"{len(items)}件表示中（クリックで再生）")
        for v in items:
            if not isinstance(v, dict) or not v.get("id"):
                continue
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v.get("id", ""))
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.home_list.addItem(item)
            # 検索・履歴と同じ行ウィジェットを使う: タイトルやサムネイルで
            # 再生、投稿者名・アイコンでその投稿者の動画一覧へ飛べる。
            # サムネイルと投稿者アイコンは _make_video_row 側で遅延読み込みする。
            row = self._make_video_row(v)
            self.home_list.setItemWidget(item, row)

    # --- 2. コメント＆概要・タグ統合タブ ---
    def _build_comment_info_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        # 再生中の動画タイトル。コメント / 概要・タグのどちらのサブタブでも
        # 見えるよう、サブタブの上に1本だけ置く（概要側の重複表示は廃止した）。
        # 1行に省略して全文はツールチップで見せる。
        self.now_playing_title = ""
        self.now_playing_lbl = QLabel("")
        self.now_playing_lbl.setObjectName("nowPlayingTitle")
        self.now_playing_lbl.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.now_playing_lbl.setWordWrap(False)
        self.now_playing_lbl.setVisible(False)
        lay.addWidget(self.now_playing_lbl)

        sub_bar = QHBoxLayout()
        sub_bar.setSpacing(4)
        self.sub_cmt_btn = QPushButton("コメント")
        self.sub_info_btn = QPushButton("概要・タグ")
        self.sub_cmt_btn.setCheckable(True)
        self.sub_info_btn.setCheckable(True)
        self.sub_cmt_btn.setChecked(True)
        self.sub_cmt_btn.clicked.connect(lambda: self._set_sub_view(0))
        self.sub_info_btn.clicked.connect(lambda: self._set_sub_view(1))
        sub_bar.addWidget(self.sub_cmt_btn)
        sub_bar.addWidget(self.sub_info_btn)
        lay.addLayout(sub_bar)

        self.sub_stack = QStackedWidget()
        lay.addWidget(self.sub_stack, 1)

        # ページ0: コメント一覧
        cmt_page = QWidget()
        c_lay = QVBoxLayout(cmt_page)
        c_lay.setContentsMargins(0, 0, 0, 0)
        self.comment_count_lbl = QLabel("コメント: 0件（クリックでその時間へ移動）")
        self.comment_count_lbl.setStyleSheet("color: #888; font-size: 11px;")
        c_lay.addWidget(self.comment_count_lbl)

        self.comment_list = CommentListWidget()
        self.comment_list.itemClicked.connect(self._on_comment_clicked)
        # 右クリックの「NG に追加」はパネルの外（本体）へそのまま取り次ぐ
        self.comment_list.ng_word_requested.connect(self.ng_word_requested)
        self.comment_list.ng_user_requested.connect(self.ng_user_requested)
        c_lay.addWidget(self.comment_list, 1)
        self.sub_stack.addWidget(cmt_page)

        # ページ1: 概要・タグ
        info_page = QWidget()
        i_lay = QVBoxLayout(info_page)
        i_lay.setContentsMargins(2, 2, 2, 2)
        i_lay.setSpacing(6)

        self.info_stats = QLabel("")
        self.info_stats.setStyleSheet("color: #888; font-size: 11px;")
        i_lay.addWidget(self.info_stats)

        owner_row = QHBoxLayout()
        self.owner_lbl = QLabel("投稿者: -")
        self.owner_videos_btn = QPushButton("投稿動画")
        self.owner_videos_btn.setEnabled(False)
        self.owner_videos_btn.clicked.connect(self._open_owner_videos)
        self.owner_profile_btn = QPushButton("プロフ")
        self.owner_profile_btn.setEnabled(False)
        self.owner_profile_btn.clicked.connect(self._open_owner_profile)

        owner_row.addWidget(self.owner_lbl, 1)
        owner_row.addWidget(self.owner_videos_btn)
        owner_row.addWidget(self.owner_profile_btn)
        i_lay.addLayout(owner_row)

        self.desc_browser = QTextBrowser()
        self.desc_browser.setOpenLinks(False)
        self.desc_browser.anchorClicked.connect(self._on_desc_link_clicked)
        i_lay.addWidget(self.desc_browser, 1)

        # シリーズ（前後の動画）。概要本文の下・タグの上に置き、
        # シリーズに属する動画のときだけ表示する
        self.series_prev_id = ""
        self.series_next_id = ""
        self.series_box = QWidget()
        s_lay = QVBoxLayout(self.series_box)
        s_lay.setContentsMargins(0, 0, 0, 0)
        s_lay.setSpacing(4)

        self.series_title_lbl = QLabel("")
        self.series_title_lbl.setWordWrap(True)
        self.series_title_lbl.setStyleSheet("font-size: 12px; font-weight: bold;")
        s_lay.addWidget(self.series_title_lbl)

        s_row = QHBoxLayout()
        s_row.setSpacing(4)
        self.series_prev_btn = QPushButton("前の動画")
        self.series_next_btn = QPushButton("次の動画")
        for b in (self.series_prev_btn, self.series_next_btn):
            b.setFixedHeight(24)
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet("font-size: 11px; padding: 2px 6px;")
            s_row.addWidget(b)
        self.series_prev_btn.clicked.connect(lambda: self._play_series_video("prev"))
        self.series_next_btn.clicked.connect(lambda: self._play_series_video("next"))
        s_lay.addLayout(s_row)

        self.series_box.setVisible(False)
        i_lay.addWidget(self.series_box)

        i_lay.addWidget(QLabel("🏷 タグ（クリックで検索）"))
        # タグは2列固定ではなく、パネルの幅に合わせて折り返す FlowLayout で並べる
        self.tag_scroll = QScrollArea()
        self.tag_scroll.setWidgetResizable(True)
        self.tag_scroll.setMaximumHeight(self.TAG_AREA_MAX_HEIGHT + 8)
        self.tag_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tag_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.tag_container = FlowContainer()
        self.tag_flow = FlowLayout(self.tag_container, margin=2,
                                   h_spacing=6, v_spacing=4)
        self.tag_scroll.setWidget(self.tag_container)
        i_lay.addWidget(self.tag_scroll)
        self.tag_buttons = []
        # 幅が変わったら省略幅とタグ欄の高さを合わせ直す
        self.tag_container.installEventFilter(self)
        self._sync_tag_area()
        self.sub_stack.addWidget(info_page)

        self.tabs.addTab(w, "💬 コメント")

    def _set_sub_view(self, idx: int):
        self.sub_stack.setCurrentIndex(idx)
        self.sub_cmt_btn.setChecked(idx == 0)
        self.sub_info_btn.setChecked(idx == 1)

    # --- 再生中の動画タイトル（コメントタブ最上部） ---
    def set_now_playing_title(self, title: str):
        """再生中の動画タイトルをセットする（空なら行ごと隠す）"""
        lbl = getattr(self, "now_playing_lbl", None)
        if lbl is None:
            return
        self.now_playing_title = str(title or "").strip()
        lbl.setVisible(bool(self.now_playing_title))
        # 省略した分はツールチップで全文を読めるようにしておく
        lbl.setToolTip(self.now_playing_title)
        self._elide_now_playing_title()
        # 表示直後はラベルの幅がまだ確定していない（既定幅のまま）ので、
        # レイアウトが済んだ次のループでもう一度省略し直す
        QTimer.singleShot(0, self._elide_now_playing_title)

    def _elide_now_playing_title(self):
        """パネル幅に合わせてタイトルを1行で省略する（幅が変わったら呼ぶ）"""
        lbl = getattr(self, "now_playing_lbl", None)
        if lbl is None:
            return
        title = getattr(self, "now_playing_title", "")
        if not title:
            lbl.setText("")
            return
        # 左端の ▶ と左右の余白の分も含めて、パネル幅に収まるまで省略する
        avail = max(60, lbl.width() - 12)
        fm = QFontMetrics(lbl.font())
        text = fm.elidedText("▶ " + title, Qt.ElideRight, avail)
        if lbl.text() != text:
            lbl.setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide_now_playing_title()

    def set_comment_font_size(self, pt: int):
        """コメント一覧の文字サイズを即座に変える（テーマ切替でもリセットされない）"""
        try:
            pt = int(pt)
        except (TypeError, ValueError):
            return
        pt = max(8, min(32, pt))
        self.comment_font_size = pt
        font = self.comment_list.font()
        font.setPointSize(pt)
        self.comment_list.setFont(font)
        for i in range(self.comment_list.count()):
            item = self.comment_list.item(i)
            if item is not None:
                item.setFont(font)
        # 文字サイズが変わると「収まっているか」の判定も変わる
        self.comment_list.refresh_tooltips()

    def _comment_item_font(self):
        """新しく追加するコメント行に使うフォント（設定中の文字サイズ）"""
        font = self.comment_list.font()
        font.setPointSize(self.comment_font_size)
        return font

    def set_comments(self, comments: list, hidden_count: int = 0):
        """コメント一覧を入れ替える

        comments は NG フィルタを通した後の一覧。hidden_count は NG で隠した
        件数で、0 より大きいときだけ「NG で n 件非表示」を添える。
        """
        self.comment_list.clear()
        self.comment_times = [c["vposMs"] / 1000.0 for c in comments]
        self.last_highlighted_row = -1
        self.comment_count_lbl.setText(
            self._comment_count_text(len(comments), hidden_count))
        try:
            self._hidden_count = max(0, int(hidden_count or 0))
        except (TypeError, ValueError):
            self._hidden_count = 0
        self.comment_count_lbl.setToolTip(
            "コメント: {:,}件（NG で {:,}件非表示）\nクリックした行の時間へ移動します"
            .format(len(comments), self._hidden_count))
        font = self._comment_item_font()
        for c in comments:
            sec = c["vposMs"] // 1000
            mm, ss = divmod(sec, 60)
            body = c.get("body", "")
            item = QListWidgetItem(f"[{mm:02d}:{ss:02d}] {body}")
            item.setData(CommentListWidget.ROLE_SEC, c["vposMs"] / 1000.0)
            item.setData(CommentListWidget.ROLE_BODY, body)
            item.setData(CommentListWidget.ROLE_USER_ID,
                         str(c.get("userId") or ""))
            item.setFont(font)
            self.comment_list.addItem(item)

    @staticmethod
    def _comment_count_text(visible: int, hidden: int = 0) -> str:
        """コメント欄の見出し。NG で隠した件数があるときだけ添える

        パネルの幅が狭いので、NG があるときは「クリックで移動」の案内を
        省いて件数を優先する（読み切れないと意味が伝わらないため）。
        """
        try:
            hidden = int(hidden or 0)
        except (TypeError, ValueError):
            hidden = 0
        if hidden > 0:
            return f"コメント: {visible:,}件・NG {hidden:,}件非表示"
        return f"コメント: {visible:,}件（クリックで移動）"

    def highlight_comment_at(self, sec: float):
        """今流れたコメントが一番下になるようにスクロール追従させる"""
        if not self.comment_times:
            return
        idx = bisect.bisect_right(self.comment_times, sec) - 1
        if idx < 0:
            idx = 0
        if idx != self.last_highlighted_row and idx < self.comment_list.count():
            self.last_highlighted_row = idx
            item = self.comment_list.item(idx)
            self.comment_list.setCurrentRow(idx)
            self.comment_list.scrollToItem(item, QAbstractItemView.PositionAtBottom)

    def _on_comment_clicked(self, item: QListWidgetItem):
        t = item.data(Qt.UserRole)
        if t is not None:
            self.seek_requested.emit(float(t))

    def set_video_detail(self, detail: dict):
        self.set_now_playing_title(detail.get("title", ""))
        self.info_stats.setText(
            f"📅 {detail.get('registeredAt', '')}   ▶ {detail.get('viewCount', 0):,}   "
            f"💬 {detail.get('commentCount', 0):,}   📁 {detail.get('mylistCount', 0):,}"
        )

        owner = detail.get("owner") or {}
        self.current_owner_id = owner.get("id", "")
        self.owner_lbl.setText(f"👤 {owner.get('name', '不明')}")
        has_owner = bool(self.current_owner_id)
        self.owner_videos_btn.setEnabled(has_owner)
        self.owner_profile_btn.setEnabled(has_owner)

        desc = detail.get("description") or ""
        self._last_desc_html = sanitize_desc_html(desc)
        self.desc_browser.setHtml(self._last_desc_html)

        self.set_series_info(detail.get("series"))

        while self.tag_flow.count():
            item = self.tag_flow.takeAt(0)
            child = item.widget() if item is not None else None
            if child is not None:
                child.setParent(None)
                child.deleteLater()

        tags = detail.get("tags") or []
        self.tag_buttons = []
        if tags:
            for tag in tags:
                btn = TagButton(tag)
                btn.clicked.connect(lambda checked=False, t=tag: self.run_tag_search(t))
                self.tag_flow.addWidget(btn)
                self.tag_buttons.append(btn)
        else:
            # タグが0件でもラベルと余白が崩れないように、控えめな代わりを出す
            empty = QLabel("タグなし")
            empty.setStyleSheet("color: #888; font-size: 11px;")
            self.tag_flow.addWidget(empty)
        self._sync_tag_area()

    # --------------------------------------------------------- タグ一覧
    #: タグ欄（QScrollArea）の高さの上限。これを超えたら縦スクロール。
    TAG_AREA_MAX_HEIGHT = 120

    def _sync_tag_area(self):
        """タグ欄の幅・高さを今のレイアウトに合わせ直す

        細長いタグの省略（fit_to_width）と、折り返し後の必要な高さ
        （縦スクロールの有無）を同時に更新する。
        """
        lay = getattr(self, "tag_flow", None)
        if lay is None:
            return
        m = lay.contentsMargins()
        avail = self.tag_container.width() - m.left() - m.right()
        if avail <= 0:
            avail = self.tag_scroll.viewport().width() - m.left() - m.right()
        if avail > 0:
            changed = False
            for btn in self.tag_buttons:
                if btn.fit_to_width(avail):
                    changed = True
            if changed:
                lay.invalidate()
                self.tag_container.updateGeometry()

        width = self.tag_container.width()
        if width <= 0:
            width = self.tag_scroll.viewport().width()
        content_h = lay.heightForWidth(max(1, width))
        self.tag_container.update_flow_height()
        frame = 2 * self.tag_scroll.frameWidth()
        # 上限は「中身の高さ」で数える（枠の分を足しておかないと、上限ちょうどのとき
        # 2px だけ入り切らずに不要なスクロールバーが出る）
        target = min(content_h, self.TAG_AREA_MAX_HEIGHT) + frame
        if self.tag_scroll.height() != target or self.tag_scroll.minimumHeight() != target:
            # 中身が少ないときは余白を残さず、多いときは上限で縦スクロール
            self.tag_scroll.setFixedHeight(target)

    def eventFilter(self, obj, event):
        if obj is self.tag_container and event.type() == QEvent.Resize:
            self._sync_tag_area()
        return super().eventFilter(obj, event)

    def set_series_info(self, series):
        """概要タブのシリーズ表示を更新する。

        series が None（シリーズ未所属）のときはまるごと非表示。
        前の動画／次の動画がない側はボタンを無効化し、理由をツールチップで出す。
        """
        prev = (series or {}).get("prev")
        nxt = (series or {}).get("next")
        if not series:
            self.series_prev_id = ""
            self.series_next_id = ""
            self.series_box.setVisible(False)
            return

        title = series.get("title") or "シリーズ"
        self.series_title_lbl.setText(f"📚 {title}")
        self.series_title_lbl.setToolTip(
            f"シリーズ: {title}" + (f"（ID: {series['id']}）" if series.get("id") else "")
        )

        self.series_prev_id = (prev or {}).get("id", "") or ""
        self.series_next_id = (nxt or {}).get("id", "") or ""

        if prev:
            self.series_prev_btn.setEnabled(True)
            self.series_prev_btn.setToolTip(f"前の動画: {prev.get('title', '')}\n{prev.get('id', '')}")
        else:
            self.series_prev_btn.setEnabled(False)
            self.series_prev_btn.setToolTip("このシリーズの最初の動画です")

        if nxt:
            self.series_next_btn.setEnabled(True)
            self.series_next_btn.setToolTip(f"次の動画: {nxt.get('title', '')}\n{nxt.get('id', '')}")
        else:
            self.series_next_btn.setEnabled(False)
            self.series_next_btn.setToolTip("このシリーズの最後の動画です")

        self.series_box.setVisible(True)

    def _play_series_video(self, which: str):
        """シリーズの前／次の動画を、一覧クリックと同じ経路で再生する"""
        vid = self.series_prev_id if which == "prev" else self.series_next_id
        if vid:
            self.play_requested.emit(vid)

    def _on_desc_link_clicked(self, qurl):
        action = desc_link_action(qurl.toString())
        if action is None:
            return
        kind, value = action
        if kind == "video":
            self.play_requested.emit(value)
        elif kind == "mylist":
            self.load_mylist(value)
        elif kind == "external":
            webbrowser.open(value)

    def _open_owner_videos(self):
        """概要タブの「投稿動画」ボタン: 今の動画の投稿者の動画一覧へ"""
        name = self.owner_lbl.text().replace("👤", "").strip()
        self.open_owner_videos(self.current_owner_id, name, "user")

    def open_owner_videos(self, owner_id: str, owner_name: str = "", owner_type: str = "user"):
        """投稿者ビューを開く（投稿者名リンクの遷移先）

        チャンネル動画の投稿者はニコニコのチャンネルなので、アプリ内の
        ユーザー動画APIでは引けない。その場合はブラウザでチャンネルページを開く。
        """
        if not owner_id:
            return
        if owner_type == "channel":
            webbrowser.open(f"https://www.nicovideo.jp/channel/{owner_id}")
            return
        self.open_owner_view(owner_id, owner_name)

    # --- 投稿者ビュー（ドリルダウン詳細ページ） -------------------------

    def _build_owner_view(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)

        head = QHBoxLayout()
        back_btn = QPushButton("← 戻る")
        back_btn.clicked.connect(self.close_owner_view)
        self.owner_name_lbl = QLabel("")
        self.owner_name_lbl.setStyleSheet("font-weight: bold; font-size: 13px;")
        head.addWidget(back_btn)
        head.addWidget(self.owner_name_lbl, 1)
        lay.addLayout(head)

        switch = QHBoxLayout()
        # 概要タブの「投稿動画」ボタン（self.owner_videos_btn）と同名にすると
        # こちらが上書きして概要タブ側が無効のままになるので、別名にする
        self.owner_view_videos_btn = QPushButton("動画")
        self.owner_view_series_btn = QPushButton("シリーズ")
        for b in (self.owner_view_videos_btn, self.owner_view_series_btn):
            b.setCheckable(True)
        self.owner_view_videos_btn.setChecked(True)
        self.owner_view_videos_btn.clicked.connect(
            lambda: self._set_owner_subview("videos"))
        self.owner_view_series_btn.clicked.connect(
            lambda: self._set_owner_subview("series"))
        switch.addWidget(self.owner_view_videos_btn)
        switch.addWidget(self.owner_view_series_btn)
        switch.addStretch(1)
        lay.addLayout(switch)

        self.owner_stack = QStackedWidget()
        lay.addWidget(self.owner_stack, 1)

        # 動画サブページ
        videos_page = QWidget()
        vp = QVBoxLayout(videos_page)
        vp.setContentsMargins(0, 0, 0, 0)
        self.owner_videos_status = QLabel("")
        self.owner_videos_status.setStyleSheet("color: #888; font-size: 11px;")
        vp.addWidget(self.owner_videos_status)
        self.owner_videos_list = QListWidget()
        self.owner_videos_list.setSpacing(3)
        vp.addWidget(self.owner_videos_list, 1)
        vpager = QHBoxLayout()
        self.owner_videos_prev_btn = QPushButton("前へ")
        self.owner_videos_page_lbl = QLabel("1ページ")
        self.owner_videos_page_lbl.setAlignment(Qt.AlignCenter)
        self.owner_videos_next_btn = QPushButton("次へ")
        self.owner_videos_prev_btn.clicked.connect(
            lambda: self._change_owner_videos_page(-1))
        self.owner_videos_next_btn.clicked.connect(
            lambda: self._change_owner_videos_page(1))
        vpager.addWidget(self.owner_videos_prev_btn)
        vpager.addWidget(self.owner_videos_page_lbl, 1)
        vpager.addWidget(self.owner_videos_next_btn)
        vp.addLayout(vpager)
        self.owner_stack.addWidget(videos_page)

        # シリーズ一覧サブページ
        series_page = QWidget()
        sp = QVBoxLayout(series_page)
        sp.setContentsMargins(0, 0, 0, 0)
        self.owner_series_status = QLabel("")
        self.owner_series_status.setStyleSheet("color: #888; font-size: 11px;")
        sp.addWidget(self.owner_series_status)
        self.owner_series_list = QListWidget()
        self.owner_series_list.setSpacing(3)
        sp.addWidget(self.owner_series_list, 1)
        self.owner_stack.addWidget(series_page)

        # シリーズ詳細サブページ（話数順の一覧＋連続再生）
        detail_page = QWidget()
        dp = QVBoxLayout(detail_page)
        dp.setContentsMargins(0, 0, 0, 0)
        dhead = QHBoxLayout()
        sback_btn = QPushButton("← 一覧へ")
        sback_btn.clicked.connect(lambda: self._set_owner_subview("series"))
        # 概要タブのシリーズ見出し（self.series_title_lbl）と同名にすると
        # こちらが上書きして概要タブ側にタイトルが出なくなるので、別名にする
        self.series_detail_title_lbl = QLabel("")
        self.series_detail_title_lbl.setStyleSheet("font-weight: bold; font-size: 12px;")
        self.series_top_btn = QPushButton("先頭から")
        self.series_top_btn.clicked.connect(lambda: self._play_series_at(0))
        dhead.addWidget(sback_btn)
        dhead.addWidget(self.series_detail_title_lbl, 1)
        dhead.addWidget(self.series_top_btn)
        dp.addLayout(dhead)
        self.series_videos_status = QLabel("")
        self.series_videos_status.setStyleSheet("color: #888; font-size: 11px;")
        dp.addWidget(self.series_videos_status)
        self.series_videos_list = QListWidget()
        self.series_videos_list.setSpacing(3)
        dp.addWidget(self.series_videos_list, 1)
        spager = QHBoxLayout()
        # 概要タブの「前の動画／次の動画」ボタン（self.series_prev_btn /
        # self.series_next_btn）と同名にすると、こちらが上書きして概要タブ側が
        # ページ送りに化けるので、ページャ側は別名にする
        self.series_page_prev_btn = QPushButton("前へ")
        self.series_page_lbl = QLabel("1ページ")
        self.series_page_lbl.setAlignment(Qt.AlignCenter)
        self.series_page_next_btn = QPushButton("次へ")
        self.series_page_prev_btn.clicked.connect(lambda: self._change_series_page(-1))
        self.series_page_next_btn.clicked.connect(lambda: self._change_series_page(1))
        spager.addWidget(self.series_page_prev_btn)
        spager.addWidget(self.series_page_lbl, 1)
        spager.addWidget(self.series_page_next_btn)
        dp.addLayout(spager)
        self.owner_stack.addWidget(detail_page)

        self.pane_stack.addWidget(page)

    def open_owner_view(self, owner_id: str, owner_name: str = ""):
        # 前任者のシリーズ／シリーズ中身の遅れた結果を捨てる
        self._invalidate_generations("owner_series", "series_videos")
        self.view_owner_id = str(owner_id)
        self.view_owner_name = owner_name or ""
        self.owner_name_lbl.setText(owner_name or f"ユーザー {owner_id}")
        self.owner_series_loaded_once = False
        self.owner_stack.setCurrentIndex(0)
        self.owner_view_videos_btn.setChecked(True)
        self.owner_view_series_btn.setChecked(False)
        self.pane_stack.setCurrentIndex(1)
        self.load_owner_videos(1)

    def close_owner_view(self):
        self.pane_stack.setCurrentIndex(0)

    def _set_owner_subview(self, view: str):
        self.owner_view_videos_btn.setChecked(view == "videos")
        self.owner_view_series_btn.setChecked(view == "series")
        if view == "series":
            self.owner_stack.setCurrentIndex(1)
            if not self.owner_series_loaded_once:
                self.load_owner_series()
        else:
            self.owner_stack.setCurrentIndex(0)

    def load_owner_videos(self, page: int):
        if not self.view_owner_id:
            return
        try:
            self.owner_videos_page = max(1, int(page))
        except (TypeError, ValueError):
            self.owner_videos_page = 1
        gen = self._next_generation("owner_videos")
        self.owner_videos_status.setText("読み込み中...")
        self.owner_videos_list.clear()
        uid, pg = self.view_owner_id, self.owner_videos_page

        def worker():
            try:
                total, items = nico_api.fetch_user_videos(uid, pg)
                self.signals.owner_videos_loaded.emit(total, items, gen)
            except Exception as e:
                self.signals.load_error.emit("owner_videos", gen, f"投稿動画の取得エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_owner_videos_loaded(self, total: int, items: list, generation=None):
        if not self._generation_ok("owner_videos", generation):
            return
        self.owner_videos_total = int(total or 0)
        has_next = self.owner_videos_page * 50 < self.owner_videos_total
        self.owner_videos_page_lbl.setText(f"{self.owner_videos_page}ページ")
        self.owner_videos_prev_btn.setEnabled(self.owner_videos_page > 1)
        self.owner_videos_next_btn.setEnabled(has_next)
        valid = [v for v in items if isinstance(v, dict) and v.get("id")]
        self._owner_page_ids = [v["id"] for v in valid]
        self.owner_videos_status.setText(
            f"全{self.owner_videos_total}件（クリックで再生。連続再生オンなら順番に進みます）")
        self.owner_videos_list.clear()
        for i, v in enumerate(valid):
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v["id"])
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.owner_videos_list.addItem(item)
            row = self._make_video_row(
                v, play_handler=lambda _vid, i=i: self._play_owner_at(i))
            self.owner_videos_list.setItemWidget(item, row)

    def _play_owner_at(self, index: int):
        ids = self._owner_page_ids
        if 0 <= index < len(ids):
            self.play_queue_requested.emit(ids[index], list(ids), index)

    def _change_owner_videos_page(self, delta: int):
        page = self.owner_videos_page + delta
        if page < 1 or (delta > 0
                        and self.owner_videos_page * 50 >= self.owner_videos_total):
            return
        self.load_owner_videos(page)

    def load_owner_series(self):
        if not self.view_owner_id:
            return
        gen = self._next_generation("owner_series")
        self.owner_series_loaded_once = True
        self.owner_series_status.setText("読み込み中...")
        self.owner_series_list.clear()
        uid = self.view_owner_id

        def worker():
            try:
                total, items = nico_api.fetch_user_series(uid, 1)
                self.signals.owner_series_loaded.emit(total, items, gen)
            except Exception as e:
                self.signals.load_error.emit("owner_series", gen, f"シリーズの取得エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_owner_series_loaded(self, total: int, items: list, generation=None):
        if not self._generation_ok("owner_series", generation):
            return
        valid = [s for s in items if isinstance(s, dict) and s.get("id")]
        note = f"全{total}件"
        if total > len(valid):
            note += f"（先頭{len(valid)}件を表示）"
        if not valid:
            note = "シリーズはありません"
        self.owner_series_status.setText(note)
        self.owner_series_list.clear()
        for s in valid:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, s["id"])
            item.setSizeHint(QSize(0, SeriesRowWidget.ROW_HEIGHT))
            self.owner_series_list.addItem(item)
            row = SeriesRowWidget(s, self._current_theme)
            row.clicked.connect(self.open_series)
            self._queue_thumb(row, s.get("thumb", ""))
            self.owner_series_list.setItemWidget(item, row)

    def open_series(self, series_id: str):
        self.current_series_id = str(series_id)
        self.owner_stack.setCurrentIndex(2)
        self.load_series_videos(1)

    def load_series_videos(self, page: int):
        if not self.current_series_id:
            return
        try:
            self.series_page = max(1, int(page))
        except (TypeError, ValueError):
            self.series_page = 1
        gen = self._next_generation("series_videos")
        self.series_videos_status.setText("読み込み中...")
        self.series_videos_list.clear()
        sid, pg = self.current_series_id, self.series_page

        def worker():
            try:
                title, total, items = nico_api.fetch_series_videos(sid, pg)
                self.signals.series_videos_loaded.emit(title, total, items, gen)
            except Exception as e:
                self.signals.load_error.emit("series_videos", gen, f"シリーズ取得エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_series_videos_loaded(self, title: str, total: int, items: list, generation=None):
        if not self._generation_ok("series_videos", generation):
            return
        if title:
            self.current_series_title = title
            self.series_detail_title_lbl.setText(title)
        self.series_total = int(total or 0)
        has_next = self.series_page * 100 < self.series_total
        self.series_page_lbl.setText(f"{self.series_page}ページ")
        self.series_page_prev_btn.setEnabled(self.series_page > 1)
        self.series_page_next_btn.setEnabled(has_next)
        valid = [v for v in items if isinstance(v, dict) and v.get("id")]
        self._series_page_ids = [v["id"] for v in valid]
        self.series_videos_status.setText(
            f"全{self.series_total}件・話数順（クリックで再生。連続再生オンなら順番に進みます）")
        self.series_videos_list.clear()
        for i, v in enumerate(valid):
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v["id"])
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.series_videos_list.addItem(item)
            row = self._make_video_row(
                v, play_handler=lambda _vid, i=i: self._play_series_at(i))
            self.series_videos_list.setItemWidget(item, row)

    def _play_series_at(self, index: int):
        ids = self._series_page_ids
        if 0 <= index < len(ids):
            self.play_queue_requested.emit(ids[index], list(ids), index)

    def _change_series_page(self, delta: int):
        page = self.series_page + delta
        if page < 1 or (delta > 0 and self.series_page * 100 >= self.series_total):
            return
        self.load_series_videos(page)

    def _open_owner_profile(self):
        if self.current_owner_id:
            webbrowser.open(f"https://www.nicovideo.jp/user/{self.current_owner_id}")

    # --- 3. 視聴履歴タブ ---
    def _build_history_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)

        top = QHBoxLayout()
        self.history_status = QLabel("アカウントの視聴履歴（ログインが必要です）")
        self.history_status.setStyleSheet("color: #888; font-size: 11px;")
        self.hist_ref_btn = QPushButton("更新")
        self.hist_ref_btn.setFixedWidth(70)
        self.hist_ref_btn.clicked.connect(self.load_history)
        top.addWidget(self.history_status, 1)
        top.addWidget(self.hist_ref_btn)
        lay.addLayout(top)

        self.history_list = QListWidget()
        self.history_list.setIconSize(QSize(112, 63))
        self.history_list.setWordWrap(True)
        self.history_list.setSpacing(3)
        # 1行ずつ VideoRowWidget を載せる（投稿者名・アイコンを押しても
        # 動画再生が始まらないよう、リストの itemClicked には繋がない）
        lay.addWidget(self.history_list, 1)
        self.tabs.addTab(w, "🕒 履歴")

    def load_history(self):
        gen = self._next_generation("history")
        self.history_loaded_once = True
        self.history_status.setText("視聴履歴を読み込み中...")
        self.history_list.clear()

        def worker():
            try:
                items = nico_api.fetch_watch_history(page=1, page_size=50)
                self.signals.history_loaded.emit(items, "account", gen)
            except Exception as e:
                # ログインしていない / API が落ちているときは、このアプリで
                # 観たローカル履歴（投稿者アイコン付き）を出して空にしない
                items = nico_api.load_history_entries(limit=50)
                print(f"[history] アカウント履歴を取得できないためローカル履歴を使用: {e}")
                self.signals.history_loaded.emit(items, "local", gen)

        threading.Thread(target=worker, daemon=True).start()

    def _on_history_loaded(self, items: list, source: str = "account", generation=None):
        if not self._generation_ok("history", generation):
            return
        self.history_list.clear()
        if source == "local":
            if items:
                self.history_status.setText(
                    f"このアプリで観た直近 {len(items)}件（クリックで再生）")
            else:
                self.history_status.setText(
                    "視聴履歴はまだありません（ログインするとアカウントの履歴も見られます）")
        else:
            self.history_status.setText(f"直近 {len(items)}件の視聴履歴（クリックで再生）")
        for v in items:
            if not isinstance(v, dict) or not v.get("id"):
                continue
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v.get("id", ""))
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.history_list.addItem(item)
            # 昔の履歴データ（投稿者情報なし）でも「投稿者不明」で表示する
            row = self._make_video_row(v)
            self.history_list.setItemWidget(item, row)

    # --- 4. 検索結果タブ ---
    def _build_search_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("並び替え:"))
        self.sort_combo = QComboBox()
        self.sort_combo.addItem("再生数が多い順", "-viewCounter")
        self.sort_combo.addItem("投稿日時が新しい順", "-startTime")
        self.sort_combo.addItem("コメントが多い順", "-commentCounter")
        self.sort_combo.addItem("マイリストが多い順", "-mylistCounter")
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)
        row2.addWidget(self.sort_combo, 1)
        lay.addLayout(row2)

        self.search_status = QLabel("上の検索バーから検索してください")
        self.search_status.setStyleSheet("color: #888; font-size: 11px;")
        lay.addWidget(self.search_status)

        self.search_list = QListWidget()
        self.search_list.setIconSize(QSize(112, 63))
        self.search_list.setWordWrap(True)
        self.search_list.setSpacing(3)
        # 行は VideoRowWidget がクリックを受ける（itemClicked は使わない）。
        # 投稿者名・アイコンのクリックで親の再生シグナルが発火しないようにする。
        lay.addWidget(self.search_list, 1)

        pager = QHBoxLayout()
        self.prev_btn = QPushButton("前へ")
        self.page_lbl = QLabel("1ページ")
        self.page_lbl.setAlignment(Qt.AlignCenter)
        self.next_btn = QPushButton("次へ")

        self.prev_btn.clicked.connect(lambda: self._change_page(-1))
        self.next_btn.clicked.connect(lambda: self._change_page(1))

        pager.addWidget(self.prev_btn)
        pager.addWidget(self.page_lbl, 1)
        pager.addWidget(self.next_btn)
        lay.addLayout(pager)

        self.tabs.addTab(w, "🔍 検索")

    def run_keyword_search(self, is_tag: bool = False):
        q = self.search_input.text().strip()
        if not q:
            return
        self.search_mode = "tag" if (is_tag or self.mode_combo.currentIndex() == 1) else "keyword"
        self.search_query = q
        self.search_page = 1
        self.tabs.setCurrentIndex(3)
        self._execute_search()

    def run_tag_search(self, tag: str):
        self.search_input.setText(tag)
        self.mode_combo.setCurrentIndex(1)
        self.search_mode = "tag"
        self.search_query = tag
        self.search_page = 1
        self.tabs.setCurrentIndex(3)
        self._execute_search()

    def load_mylist(self, mylist_id: str):
        self.search_mode = "mylist"
        self.search_query = mylist_id
        self.search_page = 1
        self.tabs.setCurrentIndex(3)
        self._execute_search()

    def _on_sort_changed(self):
        if self.search_mode in ("keyword", "tag") and self.search_query:
            self.search_page = 1
            self._execute_search()

    def _change_page(self, delta: int):
        new_page = self.search_page + delta
        if new_page < 1:
            return
        self.search_page = new_page
        self._execute_search()

    def _execute_search(self):
        gen = self._next_generation("search")
        self.search_status.setText("検索中...")
        self.search_list.clear()
        mode = self.search_mode
        query = self.search_query
        page = self.search_page
        sort_key = self.sort_combo.currentData()

        def worker():
            try:
                if mode == "user":
                    total, items = nico_api.fetch_user_videos(query, page)
                    has_next = (page * 50 < total) if total else (len(items) >= 50)
                    who = f"「{self.search_owner_name}」の" if self.search_owner_name else "投稿者の"
                    label = f"{who}動画 全{total:,}件（{page}ページ目）"
                elif mode == "mylist":
                    name, total, has_next, items = nico_api.fetch_mylist_videos(query, page)
                    label = f"マイリスト「{name}」 全{total:,}件（{page}ページ目）"
                else:
                    total, items = nico_api.search_videos(query, is_tag=(mode == "tag"), sort_key=sort_key, page=page)
                    has_next = (page * 100 < total) if total else (len(items) >= 100)
                    label = f"「{query}」 全{total:,}件（{page}ページ目）"
                self.signals.search_loaded.emit(total, items, label, bool(has_next), gen)
            except Exception as e:
                self.signals.load_error.emit("search", gen, f"検索エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_search_loaded(self, total: int, items: list, label: str, has_next: bool = True, generation=None):
        if not self._generation_ok("search", generation):
            return
        self.search_total = total
        self.search_status.setText(label)
        self.page_lbl.setText(f"{self.search_page}ページ")
        self.prev_btn.setEnabled(self.search_page > 1)
        self.next_btn.setEnabled(bool(has_next))

        self.search_list.clear()
        for v in items:
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v["id"])
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.search_list.addItem(item)

            # 行はカスタムウィジェット: タイトルを押せば再生、投稿者名/アイコンを
            # 押せばその投稿者の動画一覧へ。サムネイルはこれまでどおり遅延読み込み。
            row = self._make_video_row(v)
            self.search_list.setItemWidget(item, row)

    # --- 5. マイページタブ（マイリスト／フォロー） ---
    def _build_mypage_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 4, 4, 4)
        lay.setSpacing(4)

        top = QHBoxLayout()
        self.btn_mypage_mylist = QPushButton("マイリスト")
        self.btn_mypage_follow = QPushButton("フォロー")
        self.btn_mypage_ref = QPushButton("🔄")
        self.btn_mypage_ref.setFixedWidth(36)
        self.btn_mypage_mylist.clicked.connect(lambda: self._set_mypage_view("mylist"))
        self.btn_mypage_follow.clicked.connect(lambda: self._set_mypage_view("follow"))
        self.btn_mypage_ref.clicked.connect(self._refresh_mypage)
        top.addWidget(self.btn_mypage_mylist)
        top.addWidget(self.btn_mypage_follow)
        top.addWidget(self.btn_mypage_ref)
        lay.addLayout(top)

        self.mypage_stack = QStackedWidget()
        lay.addWidget(self.mypage_stack, 1)

        # マイリスト側: 「一覧」ページと「中身」ページの2段構え
        self.mylist_stack = QStackedWidget()
        self.mypage_stack.addWidget(self.mylist_stack)

        list_page = QWidget()
        lp = QVBoxLayout(list_page)
        lp.setContentsMargins(0, 0, 0, 0)
        self.mypage_status = QLabel("自分のマイリスト（ログインが必要です）")
        self.mypage_status.setStyleSheet("color: #888; font-size: 11px;")
        lp.addWidget(self.mypage_status)
        self.mylist_list = QListWidget()
        self.mylist_list.setWordWrap(True)
        self.mylist_list.setSpacing(3)
        self.mylist_list.itemClicked.connect(self._on_mylist_list_clicked)
        lp.addWidget(self.mylist_list, 1)
        self.mylist_stack.addWidget(list_page)

        videos_page = QWidget()
        vp = QVBoxLayout(videos_page)
        vp.setContentsMargins(0, 0, 0, 0)
        vp.setSpacing(4)
        head = QHBoxLayout()
        self.mylist_back_btn = QPushButton("← 一覧へ")
        self.mylist_back_btn.clicked.connect(
            lambda: self.mylist_stack.setCurrentIndex(0))
        self.mylist_title_lbl = QLabel("")
        self.mylist_title_lbl.setStyleSheet("font-size: 12px; font-weight: bold;")
        self.mylist_play_top_btn = QPushButton("先頭から")
        self.mylist_play_top_btn.setToolTip(
            "先頭の動画から再生します（連続再生がオンなら、そのまま順番に進みます）")
        self.mylist_play_top_btn.clicked.connect(self._play_mylist_from_top)
        head.addWidget(self.mylist_back_btn)
        head.addWidget(self.mylist_title_lbl, 1)
        head.addWidget(self.mylist_play_top_btn)
        vp.addLayout(head)
        self.mylist_videos_status = QLabel("")
        self.mylist_videos_status.setStyleSheet("color: #888; font-size: 11px;")
        vp.addWidget(self.mylist_videos_status)
        self.mylist_videos = QListWidget()
        self.mylist_videos.setIconSize(QSize(112, 63))
        self.mylist_videos.setWordWrap(True)
        self.mylist_videos.setSpacing(3)
        vp.addWidget(self.mylist_videos, 1)
        pager = QHBoxLayout()
        self.mylist_prev_btn = QPushButton("前へ")
        self.mylist_page_lbl = QLabel("1ページ")
        self.mylist_page_lbl.setAlignment(Qt.AlignCenter)
        self.mylist_next_btn = QPushButton("次へ")
        self.mylist_prev_btn.clicked.connect(lambda: self._change_mylist_page(-1))
        self.mylist_next_btn.clicked.connect(lambda: self._change_mylist_page(1))
        pager.addWidget(self.mylist_prev_btn)
        pager.addWidget(self.mylist_page_lbl, 1)
        pager.addWidget(self.mylist_next_btn)
        vp.addLayout(pager)
        self.mylist_stack.addWidget(videos_page)

        # フォロー側: フォロー中ユーザーの一覧（クリックで投稿者の動画へ）
        follow_page = QWidget()
        fp = QVBoxLayout(follow_page)
        fp.setContentsMargins(0, 0, 0, 0)
        self.followings_status = QLabel("")
        self.followings_status.setStyleSheet("color: #888; font-size: 11px;")
        fp.addWidget(self.followings_status)
        self.followings_list = QListWidget()
        self.followings_list.setSpacing(3)
        fp.addWidget(self.followings_list, 1)
        fpager = QHBoxLayout()
        self.followings_prev_btn = QPushButton("前へ")
        self.followings_page_lbl = QLabel("1ページ")
        self.followings_page_lbl.setAlignment(Qt.AlignCenter)
        self.followings_next_btn = QPushButton("次へ")
        self.followings_prev_btn.clicked.connect(
            lambda: self._change_followings_page(-1))
        self.followings_next_btn.clicked.connect(
            lambda: self._change_followings_page(1))
        fpager.addWidget(self.followings_prev_btn)
        fpager.addWidget(self.followings_page_lbl, 1)
        fpager.addWidget(self.followings_next_btn)
        fp.addLayout(fpager)
        self.mypage_stack.addWidget(follow_page)

        self.tabs.addTab(w, "👤 マイページ")

    def _set_mypage_view(self, view: str):
        self.mypage_view = view
        self.mypage_stack.setCurrentIndex(0 if view == "mylist" else 1)
        if view == "follow" and not self.followings_loaded_once:
            self.load_followings(1)

    def _refresh_mypage(self):
        if self.mypage_view == "follow":
            self.load_followings(self.followings_page)
            return
        if self.mylist_stack.currentIndex() == 1 and self.current_mylist_id:
            self.load_mylist_contents()
        else:
            self.load_my_mylists()

    def load_followings(self, page: int):
        try:
            self.followings_page = max(1, int(page))
        except (TypeError, ValueError):
            self.followings_page = 1
        gen = self._next_generation("followings")
        self.followings_loaded_once = True
        self.followings_status.setText("読み込み中...")
        self.followings_list.clear()
        pg = self.followings_page

        def worker():
            try:
                items, has_next, total = nico_api.fetch_my_followings(pg)
                self.signals.my_followings_loaded.emit(items, has_next, total, gen)
            except Exception as e:
                msg = getattr(e, "message", "") or f"フォロー中リスト取得エラー: {e}"
                self.signals.load_error.emit("followings", gen, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_my_followings_loaded(self, items: list, has_next: bool, total: int, generation=None):
        if not self._generation_ok("followings", generation):
            return
        self.followings_has_next = bool(has_next)
        self.followings_page_lbl.setText(f"{self.followings_page}ページ")
        self.followings_prev_btn.setEnabled(self.followings_page > 1)
        self.followings_next_btn.setEnabled(bool(has_next))
        self.followings_status.setText(
            f"フォロー中 {total}件（クリックでその投稿者の動画一覧へ）")
        self.followings_list.clear()
        for u in items:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            item = QListWidgetItem()
            item.setData(Qt.UserRole, u["id"])
            item.setSizeHint(QSize(0, FollowingRowWidget.ROW_HEIGHT))
            self.followings_list.addItem(item)
            row = FollowingRowWidget(u, self._current_theme)
            row.clicked.connect(self.open_owner_videos)
            self._queue_owner_icon(row, u.get("icon_url", ""))
            self.followings_list.setItemWidget(item, row)

    def _change_followings_page(self, delta: int):
        page = self.followings_page + delta
        if page < 1 or (delta > 0 and not self.followings_has_next):
            return
        self.load_followings(page)

    def load_my_mylists(self):
        gen = self._next_generation("my_mylists")
        self.mypage_loaded_once = True
        self.mypage_status.setText("マイリストを読み込み中...")

        def worker():
            try:
                mylists = nico_api.fetch_my_mylists()
                self.signals.my_mylists_loaded.emit(mylists, gen)
            except Exception as e:
                msg = getattr(e, "message", "") or f"マイリスト取得エラー: {e}"
                self.signals.load_error.emit("my_mylists", gen, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_my_mylists_loaded(self, mylists: list, generation=None):
        if not self._generation_ok("my_mylists", generation):
            return
        self.my_mylists = [
            m for m in mylists if isinstance(m, dict) and m.get("id")]
        self.mylist_list.clear()
        if not self.my_mylists:
            self.mypage_status.setText("マイリストがありません")
            return
        self.mypage_status.setText(
            f"マイリスト {len(self.my_mylists)}件（クリックで中身を表示）")
        for m in self.my_mylists:
            item = QListWidgetItem(
                f"{m.get('name', '')}（{m.get('item_count', 0)}件）")
            item.setData(Qt.UserRole, m["id"])
            self.mylist_list.addItem(item)

    def _on_mylist_list_clicked(self, item):
        mid = item.data(Qt.UserRole)
        if not mid:
            return
        name = next(
            (m.get("name", "") for m in self.my_mylists
             if m.get("id") == str(mid)), "")
        self.open_mylist(str(mid), name)

    def open_mylist(self, mylist_id: str, name: str = ""):
        self.current_mylist_id = mylist_id
        self.current_mylist_name = name
        self.mylist_title_lbl.setText(name or "マイリスト")
        self.mylist_stack.setCurrentIndex(1)
        self.mylist_page = 1
        self.load_mylist_contents()

    def load_mylist_contents(self):
        if not self.current_mylist_id:
            return
        gen = self._next_generation("mylist_contents")
        self.mylist_videos_status.setText("読み込み中...")
        self.mylist_videos.clear()
        mid = self.current_mylist_id
        entry = next(
            (m for m in self.my_mylists if m.get("id") == mid), {})

        def worker():
            try:
                name, items = nico_api.fetch_my_mylist_contents(
                    mid, entry.get("sort_key", ""), entry.get("sort_order", ""))
                self.signals.my_mylist_contents_loaded.emit(name, items, gen)
            except Exception as e:
                msg = getattr(e, "message", "") or f"マイリスト取得エラー: {e}"
                self.signals.load_error.emit("mylist_contents", gen, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_my_mylist_contents_loaded(self, name: str, items: list, generation=None):
        if not self._generation_ok("mylist_contents", generation):
            return
        if name:
            self.current_mylist_name = name
            self.mylist_title_lbl.setText(name)
        self._mylist_all_items = [
            v for v in items if isinstance(v, dict) and v.get("id")]
        # 更新などで件数が減っていたら、ページ位置を範囲内に収める
        last_page = max(1, -(-len(self._mylist_all_items) // 100))
        if self.mylist_page > last_page:
            self.mylist_page = last_page
        self._render_mylist_page()

    def _render_mylist_page(self):
        total = len(self._mylist_all_items)
        start = (self.mylist_page - 1) * 100
        page_items = self._mylist_all_items[start:start + 100]
        self.mylist_has_next = start + 100 < total
        self.mylist_page_lbl.setText(f"{self.mylist_page}ページ")
        self.mylist_prev_btn.setEnabled(self.mylist_page > 1)
        self.mylist_next_btn.setEnabled(self.mylist_has_next)
        self._mylist_page_ids = [v["id"] for v in page_items]
        self.mylist_videos_status.setText(
            f"全{total}件（クリックで再生。連続再生オンなら順番に進みます）")
        self.mylist_videos.clear()
        for i, v in enumerate(page_items):
            item = QListWidgetItem()
            item.setData(Qt.UserRole, v["id"])
            item.setSizeHint(QSize(0, VideoRowWidget.ROW_HEIGHT))
            self.mylist_videos.addItem(item)
            # 再生はキュー付き（このページの一覧と位置を本体へ渡す）
            row = self._make_video_row(
                v, play_handler=lambda _vid, i=i: self._play_mylist_at(i))
            self.mylist_videos.setItemWidget(item, row)

    def _play_mylist_at(self, index: int):
        ids = self._mylist_page_ids
        if 0 <= index < len(ids):
            self.play_queue_requested.emit(ids[index], list(ids), index)

    def _play_mylist_from_top(self):
        self._play_mylist_at(0)

    def _change_mylist_page(self, delta: int):
        page = self.mylist_page + delta
        if page < 1 or (delta > 0 and not self.mylist_has_next):
            return
        self.mylist_page = page
        self._render_mylist_page()

    # --- マイリストへの追加（動画行の右クリック） ---
    def _show_mylist_menu(self, video_id: str, global_pos):
        if not video_id:
            return
        menu = QMenu(self)
        sub = menu.addMenu("マイリストに追加")
        if self.my_mylists:
            for m in self.my_mylists:
                act = sub.addAction(m.get("name", ""))
                act.triggered.connect(
                    lambda _checked=False, mid=m["id"], name=m.get("name", ""):
                        self._add_to_mylist(mid, name, video_id))
        elif not self.mypage_loaded_once:
            act = sub.addAction("（マイリストを読み込み中…）")
            act.setEnabled(False)
            # 次に開いたときには一覧が出るよう、先に読み込んでおく
            self.load_my_mylists()
        else:
            act = sub.addAction("（マイリストがありません）")
            act.setEnabled(False)
        menu.exec(global_pos)

    def _add_to_mylist(self, mylist_id: str, mylist_name: str, video_id: str):
        def worker():
            try:
                nico_api.add_video_to_mylist(mylist_id, video_id)
                self.signals.mylist_notice.emit(f"「{mylist_name}」に追加しました")
            except Exception as e:
                msg = getattr(e, "message", "") or f"追加できませんでした: {e}"
                self.signals.mylist_notice.emit(msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_mylist_notice(self, text: str):
        if not text:
            return
        QToolTip.showText(QCursor.pos(), text, self)
        if hasattr(self, "mypage_status"):
            self.mypage_status.setText(text)

    def _on_video_item_activated(self, item: QListWidgetItem):
        """（予備）リスト項目から直接再生する。今は itemClicked に繋いでいない"""
        vid = item.data(Qt.UserRole)
        if vid:
            self.play_requested.emit(vid)

    def add_comment(self, comment: dict):
        """投稿したコメントをコメント一覧の正しい位置へ差し込む"""
        try:
            vpos = int(comment.get("vposMs") or 0)
        except (TypeError, ValueError):
            vpos = 0
        sec = vpos / 1000.0
        idx = bisect.bisect_right(self.comment_times, sec)
        self.comment_times.insert(idx, sec)
        mm, ss = divmod(vpos // 1000, 60)
        body = comment.get("body", "")
        item = QListWidgetItem(f"[{mm:02d}:{ss:02d}] {body}")
        item.setData(CommentListWidget.ROLE_SEC, sec)
        item.setData(CommentListWidget.ROLE_BODY, body)
        item.setData(CommentListWidget.ROLE_USER_ID,
                     str(comment.get("userId") or ""))
        item.setFont(self._comment_item_font())
        self.comment_list.insertItem(idx, item)
        hidden = getattr(self, "_hidden_count", 0)
        self.comment_count_lbl.setText(
            self._comment_count_text(len(self.comment_times), hidden))
        self.comment_count_lbl.setToolTip(
            "コメント: {:,}件（NG で {:,}件非表示）\nクリックした行の時間へ移動します"
            .format(len(self.comment_times), hidden))
        self.last_highlighted_row = -1

    def _on_error(self, msg: str):
        self.home_status.setText(msg)
        self.history_status.setText(msg)
        self.search_status.setText(msg)
        if hasattr(self, "mypage_status"):
            self.mypage_status.setText(msg)
        if hasattr(self, "mylist_videos_status"):
            self.mylist_videos_status.setText(msg)
        if hasattr(self, "followings_status"):
            self.followings_status.setText(msg)
        for attr in ("owner_videos_status", "owner_series_status",
                     "series_videos_status"):
            if hasattr(self, attr):
                getattr(self, attr).setText(msg)
        print(msg)
