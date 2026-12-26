import os
import re
import sys
import glob
import shutil
import tempfile
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
os.chdir(BASE_DIR)
os.environ["PATH"] = BASE_DIR + os.pathsep + os.environ.get("PATH", "")
if hasattr(os, "add_dll_directory"):
    os.add_dll_directory(BASE_DIR)

import mpv
# yt_dlp は読み込みが重いので、使う関数の中で遅延 import する（起動を速くするため）
from PySide6.QtCore import Qt, QTimer, Signal, QObject, QUrl, QEvent, QRect, QPoint, QSize
from PySide6.QtGui import QKeySequence, QShortcut, QDesktopServices, QCursor, QFontMetrics, QIcon
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLineEdit, QPushButton, QSlider, QLabel, QSplitter, QMessageBox,
    QDialog, QProgressDialog, QTextBrowser, QFrame, QCheckBox, QComboBox,
    QTextEdit, QPlainTextEdit, QAbstractSpinBox, QAbstractSlider,
    QAbstractItemView, QStyle, QStyleOptionSlider,
)
# QtWebEngine（Chromium）の読み込みは起動を大きく遅くするので、
# ログイン画面を初めて開くときまで遅延させる（_load_webengine）。
# クラス定義時の型注釈で名前だけは参照されるため、初期値は None で置く。
QWebEngineProfile = None
QWebEnginePage = None
QWebEngineView = None


def _load_webengine():
    """QtWebEngine を遅延 import してモジュール変数へ差し替える"""
    global QWebEngineProfile, QWebEnginePage, QWebEngineView
    if QWebEngineProfile is not None:
        return
    from PySide6.QtWebEngineCore import QWebEngineProfile as _profile
    from PySide6.QtWebEngineCore import QWebEnginePage as _page
    from PySide6.QtWebEngineWidgets import QWebEngineView as _view
    QWebEngineProfile = _profile
    QWebEnginePage = _page
    QWebEngineView = _view

import nico_api
import nico_hls_proxy
import nico_stream
import nico_updater
import nico_vo
import nico_icons
import nico_titlebar
import nico_ng
from nico_panel import (SidePanelWidget, DetachedPanelWindow,
                        APP_TITLE, APP_TITLE_LEFT, APP_TITLE_RIGHT,
                        window_title_for)
from nico_settings import SettingsDialog
from nico_update_check import UpdateChecker
# ⚙ 設定の「再生（GPU）」で選べる映像出力方式（nico_config.json の vo_mode）。
# 定義は nico_vo.py（Qt / mpv 非依存）に置いてある。
from nico_vo import normalize_vo_mode, vo_kwargs


# ffmpeg が無いと yt-dlp は映像+音声の結合ができず、
# 「You have requested merging of multiple formats but ffmpeg is not installed.」で失敗する
FFMPEG_MISSING_MSG = (
    "ffmpeg が見つかりませんでした。\n"
    "ターミナルで「pip install imageio-ffmpeg」を実行するか、\n"
    "ffmpeg.exe をアプリと同じフォルダに置いてから、もう一度お試しください。"
)


# ---------------------------------------------------------------------------
# 音声ストリーム枯渇（音だけ途中で聞こえなくなる）検知のしきい値
# ---------------------------------------------------------------------------
# ニコ動は映像と音声を別の HLS ストリームで配るため、通信が詰まると
# 映像は進むのに音声キャッシュだけ尽きる（音だけ止まる）ことがある。
AUDIO_DRY_VIDEO_MIN = 2.0    # 映像はこれ以上先まで読めているのに…
AUDIO_DRY_AUDIO_MAX = 0.3    # 音声キャッシュはほぼ空
AUDIO_DRY_WAIT = 1.2         # この状態が続いたら復帰（従来は 2.0 秒）
AUDIO_DRY_MAX_RETRY = 6      # 1 回の再生での復帰上限（従来は 3 回）
AUDIO_DRY_COOLDOWN = 8.0     # 同じ位置での復帰を繰り返さないための待ち時間
AUDIO_DRY_SAME_POS = 1.5     # この秒数以内の位置なら「同じ位置」とみなす
AUDIO_DRY_RESET_AFTER = 120.0  # これだけ音声が途切れずに進んだら復帰回数を戻す


# ---------------------------------------------------------------------------
# 映像の終端打ち切り（特定位置での eof）検知のしきい値
# ---------------------------------------------------------------------------
# 実機ログ（nico_verbose.log）では、mpv に domand の .m3u8 を直接渡すと
# 924.0s などで映像側だけ eof=1 になって打ち切られ、そのとき a_cache が
# 読めない（--）ため上の音声枯渇判定（audio_dur is not None が条件）が動かず
# そのまま止まっていた。音声キャッシュが読めなくても復帰できる安全網。
VIDEO_EOF_END_MARGIN = 5.0   # 終端からこの秒数以内は「正常な終わり」
VIDEO_DRY_VIDEO_MAX = 0.3    # 映像キャッシュはほぼ空
VIDEO_EOF_WAIT = 2.0         # この状態が続いたら復帰
VIDEO_EOF_MAX_RETRY = 5      # 1 回の再生での復帰上限
VIDEO_EOF_COOLDOWN = 8.0     # 同じ位置での復帰を繰り返さないための待ち時間
VIDEO_EOF_SAME_POS = 1.5     # この秒数以内の位置なら「同じ位置」とみなす
VIDEO_EOF_RESET_AFTER = 120.0  # これだけ正常に進んだら復帰回数を戻す


def video_dry_action(*, now, pos, dur, since, video_dur=None, eof_reached=False,
                     idle_active=False, progressing=False, retry_count=0,
                     last_resume_at=None, last_resume_pos=None) -> str:
    """映像の終端打ち切り（eof）ウォッチドッグの判定（純粋関数）

    ``sync_tick`` から毎回呼ばれる。戻り値は ``audio_dry_action`` と同じ
    ``"clear"`` / ``"watch"`` / ``"cool"`` / ``"giveup"`` / ``"resume"``。

    ``progressing`` は「直近1秒で再生位置が進んだか」。映像キャッシュが
    薄いだけで普通に流れている再生を中断しないための歯止めで、
    eof / idle が立っているときは位置が進んでいても止まったとみなす。
    """
    if not dur or dur <= 0:
        return "clear"
    if pos >= dur - VIDEO_EOF_END_MARGIN:
        # 終端付近は正常な終わり（通常の eof 処理に任せる）
        return "clear"

    starved = False
    if video_dur is not None and video_dur <= VIDEO_DRY_VIDEO_MAX:
        starved = True
    if eof_reached:
        starved = True
    if idle_active and (video_dur is None or video_dur <= VIDEO_DRY_VIDEO_MAX):
        starved = True
    if not starved:
        return "clear"
    if progressing and not eof_reached and not idle_active:
        # 映像キャッシュが薄いだけで再生は進んでいる = 止まっていない
        return "clear"

    if since is None:
        return "watch"
    if now - since < VIDEO_EOF_WAIT:
        return "watch"
    if (last_resume_pos is not None and last_resume_at is not None
            and abs(pos - last_resume_pos) <= VIDEO_EOF_SAME_POS
            and now - last_resume_at < VIDEO_EOF_COOLDOWN):
        return "cool"
    if retry_count >= VIDEO_EOF_MAX_RETRY:
        return "giveup"
    return "resume"


def audio_dry_action(*, now, pos, since, video_dur, audio_dur, retry_count,
                     last_resume_at=None, last_resume_pos=None) -> str:
    """音声枯渇ウォッチドッグの判定（純粋関数。再生操作やログはしない）

    ``sync_tick`` から毎回呼ばれる。戻り値は次のいずれか:

    * ``"clear"``  … 音声キャッシュは足りている（計測をリセットする）
    * ``"watch"``  … 枯渇しているが、まだ続きを見る
    * ``"cool"``   … 同じ位置で最近復帰したので、しばらく様子を見る
    * ``"giveup"`` … 復帰回数の上限に達した
    * ``"resume"`` … 復帰させる

    クールダウンを入れているのは、音声が根本的に取れないときに
    「復帰→また同じ位置で枯渇」を無限に繰り返さないため。
    """
    if video_dur is None or audio_dur is None:
        return "clear"
    if video_dur < AUDIO_DRY_VIDEO_MIN or audio_dur > AUDIO_DRY_AUDIO_MAX:
        return "clear"
    if since is None:
        return "watch"
    if now - since < AUDIO_DRY_WAIT:
        return "watch"
    if (last_resume_pos is not None and last_resume_at is not None
            and abs(pos - last_resume_pos) <= AUDIO_DRY_SAME_POS
            and now - last_resume_at < AUDIO_DRY_COOLDOWN):
        return "cool"
    if retry_count >= AUDIO_DRY_MAX_RETRY:
        return "giveup"
    return "resume"


# ---------------------------------------------------------------------------
# スペースキーで再生 / 一時停止
# ---------------------------------------------------------------------------

def is_text_input_widget(widget) -> bool:
    """スペースキーを「空白の入力」に使うウィジェットか

    URL 欄・検索欄・コメント入力欄のような文字入力中は、スペースキーで
    再生 / 一時停止に奪わない（そのまま空白を打てるようにする）。
    コンボボックスの編集用入力欄など、内部の子ウィジェットも親をたどって拾う。
    """
    if widget is None:
        return False
    text_types = (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)
    if isinstance(widget, text_types):
        return True
    # QComboBox は編集可能なら内部の QLineEdit が、編集不可なら自分自身が
    # フォーカスを持つ。どちらもスペース（ドロップダウンを開く）を奪わない。
    if isinstance(widget, QComboBox):
        return True
    parent = widget.parentWidget() if isinstance(widget, QWidget) else None
    while parent is not None:
        if isinstance(parent, (QTextEdit, QPlainTextEdit, QComboBox,
                               QAbstractSpinBox)):
            return True
        parent = parent.parentWidget()
    return False


def space_should_toggle_playback(*, focus_widget=None, target_widget=None,
                                 active_modal=None, active_popup=None,
                                 allowed_windows=()) -> bool:
    """このスペースキーで再生 / 一時停止を切り替えてよいか

    * 文字入力中（URL 欄など）は切り替えない
    * ダイアログやポップアップ（メニュー・コンボボックスの一覧）が開いている
      あいだは切り替えない（スペースの意味が変わるため）
    * ``allowed_windows`` を渡したときは、そのウィンドウ（メイン・分離パネル
      など）に属するウィジェットからのキーだけを対象にする
    """
    if active_modal is not None or active_popup is not None:
        return False
    if is_text_input_widget(focus_widget) or is_text_input_widget(target_widget):
        return False
    if allowed_windows:
        for widget in (focus_widget, target_widget):
            if not isinstance(widget, QWidget):
                continue
            window = widget.window()
            if window is not None and window not in allowed_windows:
                return False
    return True


# ---------------------------------------------------------------------------
# 再生速度とキーボード操作（スペース以外のショートカット）
# ---------------------------------------------------------------------------

# 下操作バーの再生速度コンボに出す値（mpv の speed プロパティにそのまま入れる）
PLAYBACK_SPEEDS = ((0.5, "0.5x"), (0.75, "0.75x"), (1.0, "1.0x"),
                   (1.25, "1.25x"), (1.5, "1.5x"), (2.0, "2.0x"))
DEFAULT_PLAYBACK_SPEED = 1.0
# ← / → で動かす秒数、↑ / ↓ で変える音量の段（スライダーと同じ 0〜100）
PLAYBACK_SEEK_STEP = 10.0
PLAYBACK_VOLUME_STEP = 5

# 再生操作として扱うキー（key → 動作の名前）
PLAYBACK_KEYS = {
    Qt.Key_Left: "seek_back",
    Qt.Key_Right: "seek_forward",
    Qt.Key_Up: "volume_up",
    Qt.Key_Down: "volume_down",
    Qt.Key_F: "fullscreen",
}


def normalize_playback_speed(value) -> float:
    """保存値・設定の値を、コンボにある速度（1.0 など）のどれかに寄せる"""
    try:
        speed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_PLAYBACK_SPEED
    for candidate, _label in PLAYBACK_SPEEDS:
        if abs(speed - candidate) < 0.001:
            return candidate
    return DEFAULT_PLAYBACK_SPEED


def _is_native_arrow_widget(widget) -> bool:
    """↑ / ↓ / ← / → を自分で使うウィジェットか（スライダー・一覧など）

    音量・シークのスライダーや、コメント・動画の一覧（リスト）に
    フォーカスがあるときは、矢印キーでの移動をそのまま任せる
    （再生の 10 秒送りや音量変更と取り合いにならないように）。
    """
    if not isinstance(widget, QWidget):
        return False
    if isinstance(widget, (QAbstractSlider, QAbstractItemView)):
        return True
    return is_text_input_widget(widget)


def playback_key_action(*, key, modifiers=Qt.NoModifier, focus_widget=None,
                        target_widget=None, active_modal=None,
                        active_popup=None, allowed_windows=()):
    """キーを再生操作として扱うならその動作名を、扱わないなら None を返す

    戻り値は ``"seek_back"`` / ``"seek_forward"`` / ``"volume_up"`` /
    ``"volume_down"`` / ``"fullscreen"`` のどれか。

    * 文字入力中・ダイアログ表示中・別ウィンドウのキーは対象外
      （スペースキーと同じ判定を使う）
    * スライダーにフォーカスがある矢印キーは、スライダー自身の微調整に任せる
    * Ctrl / Shift / Alt / Meta が付いているキーは横取りしない
    """
    action = PLAYBACK_KEYS.get(key)
    if action is None:
        return None
    try:
        if modifiers & (Qt.ShiftModifier | Qt.ControlModifier
                        | Qt.AltModifier | Qt.MetaModifier):
            return None
    except Exception:
        return None
    if not space_should_toggle_playback(
            focus_widget=focus_widget, target_widget=target_widget,
            active_modal=active_modal, active_popup=active_popup,
            allowed_windows=allowed_windows):
        return None
    if action in ("seek_back", "seek_forward", "volume_up", "volume_down"):
        if _is_native_arrow_widget(focus_widget) or _is_native_arrow_widget(target_widget):
            return None
    return action


def _ffmpeg_bin_cache_dir():
    """imageio-ffmpeg のバイナリを ffmpeg(.exe) 名で置くフォルダ"""
    return os.path.join(tempfile.gettempdir(), "nico_player_cache", "bin")


def _find_ffmpeg():
    """yt-dlp が結合に使う ffmpeg を探す（見つからなければ None）

    1. PATH 上の ffmpeg
    2. アプリと同じフォルダの ffmpeg.exe / ffmpeg
    3. imageio-ffmpeg 同梱のバイナリ（pip install imageio-ffmpeg で入る）

    3 のファイル名は「ffmpeg-win-x86_64-v7.1.exe」のように ffmpeg.exe ではない。
    そのままだと yt-dlp が ffmpeg を見つけられず、暗号化ストリーム（AES-128）の
    復号がネイティブ実装になって極端に遅くなるので、ffmpeg.exe の名前で
    一時フォルダにコピーしてから渡す。
    """
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    for name in ("ffmpeg.exe", "ffmpeg"):
        cand = os.path.join(nico_api.BASE_DIR, name)
        if os.path.isfile(cand):
            return cand
    try:
        import imageio_ffmpeg
        src = imageio_ffmpeg.get_ffmpeg_exe()
        if src and os.path.isfile(src):
            target_name = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
            if os.path.basename(src).lower() == target_name:
                return src
            try:
                dst_dir = _ffmpeg_bin_cache_dir()
                os.makedirs(dst_dir, exist_ok=True)
                dst = os.path.join(dst_dir, target_name)
                need_copy = True
                if os.path.isfile(dst):
                    try:
                        need_copy = os.path.getsize(dst) != os.path.getsize(src)
                    except OSError:
                        need_copy = True
                if need_copy:
                    shutil.copy2(src, dst)
                if os.path.isfile(dst):
                    return dst
            except Exception:
                # コピーできなくても元のパスを渡しておく（結合はできる）
                pass
            return src
    except Exception as e:
        # imageio-ffmpeg 未導入・取得失敗時は「見つからない」扱いにするが、
        # 後段のエラーだけでは原因が分からないので理由を残す
        _log(f"[ffmpeg] imageio-ffmpeg から取得できませんでした: {e}")
    return None


def _log(line: str):
    """コンソールを持たない起動（pythonw / コンソール無し exe）でも落ちないように出す"""
    try:
        print(line, flush=True)
    except Exception:
        pass


def _notify_comment_status(host, text: str, error: bool = True):
    """投稿バーの状態表示で利用者に知らせる（既存の表示手段を使う）

    表示部品がまだ無い・表示更新自体が失敗する場合は何もしない
    （通知の失敗で本処理を止めない。理由は呼び出し側で _log 済み）。
    """
    notify = getattr(host, "_set_comment_status", None)
    if not callable(notify) or getattr(host, "comment_status_lbl", None) is None:
        return
    try:
        notify(text, error=error, auto_clear=True)
    except Exception:
        pass


def _notify_config_save_failed(host, detail: str = ""):
    """設定保存の失敗をログと状態表示で知らせる

    save_config は例外を投げず False を返すので、呼び出し側は戻り値を見て
    ここへ回す（保存できたつもりで次回起動時に戻る事故を防ぐ）。
    """
    _log(detail or "[config] 設定を保存できませんでした"
                   "（次回起動時に元の値へ戻ります）")
    _notify_comment_status(host, "設定を保存できませんでした")


class YtdlLogger:
    """yt-dlp のログをターミナルへ控えめに流す

    quiet のままだと「リトライ中」「結合中」「固まっている」の区別が
    ターミナルから一切見えないので、情報行だけを通す。
    進捗パーセント行（[download] ...）は大量に出るため捨てる。
    """

    # 大量に出る進捗・デバッグ行は捨てる
    _SKIP_PREFIXES = ("[download]", "[debug]")

    def debug(self, msg):
        try:
            line = str(msg).strip()
        except Exception:
            return
        if not line or line.startswith(self._SKIP_PREFIXES):
            return
        _log(f"[yt-dlp] {line}")

    def info(self, msg):
        self.debug(msg)

    def warning(self, msg):
        _log(f"[yt-dlp:warn] {msg}")

    def error(self, msg):
        _log(f"[yt-dlp:err] {msg}")


class ClickSeekSlider(QSlider):
    """クリックした位置へ直接ジャンプするシークバー

    標準の QSlider は溝をクリックしてもページステップ分しか動かない。
    ここでは押した位置から値を計算してその場でセットし、確定は既存の
    sliderPressed / sliderReleased（on_seek_start / on_seek_end）に委ねる。
    そのため on_seek_end 経由のシークは従来通り seek_to → _concat_seek に
    乗り、連結配信の遠距離シーク（?start= で連結し直し）も効く。
    ドラッグ中はマウス移動に追随して値を更新する（シーク自体は離した時点）。
    """

    def _set_value_from_pos(self, x: float):
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        style = self.style()
        groove = style.subControlRect(
            QStyle.CC_Slider, opt, QStyle.SC_SliderGroove, self)
        handle = style.subControlRect(
            QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
        track = groove.width() - handle.width()
        if track <= 0:
            return
        pos = x - groove.x() - handle.width() / 2.0
        ratio = min(1.0, max(0.0, pos / track))
        if self.invertedAppearance():
            ratio = 1.0 - ratio
        span = self.maximum() - self.minimum()
        self.setValue(self.minimum() + round(ratio * span))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._set_value_from_pos(event.position().x())
            self.setSliderDown(True)
            self.sliderPressed.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.isSliderDown() and (event.buttons() & Qt.LeftButton):
            self._set_value_from_pos(event.position().x())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            self.sliderReleased.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ExitFsOverlay(QWidget):
    """動画全画面時に右上へ薄く浮かぶ戻すボタン"""
    exit_requested = Signal()

    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        btn = QPushButton("戻す")
        btn.setStyleSheet("""
            QPushButton {
                background-color: rgba(20, 20, 20, 110);
                color: rgba(255, 255, 255, 190);
                border: 1px solid rgba(255, 255, 255, 70);
                border-radius: 6px;
                padding: 5px 10px;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: rgba(20, 20, 20, 220);
                color: #ffffff;
                border-color: rgba(255, 255, 255, 180);
            }
        """)
        btn.clicked.connect(self.exit_requested.emit)
        lay.addWidget(btn)
        self.adjustSize()


def title_overlay_should_show(video_rect, cursor_pos, window_visible: bool,
                              window_active: bool, has_title: bool) -> bool:
    """動画左上のタイトルオーバーレイを出してよいか

    「動画エリアにマウスが乗っていて、メインウィンドウが見えていて、
    そのウィンドウが操作中で、表示するタイトルがある」ときだけ True。
    mpv は動画の上に子ウィジェットを重ねられないため、この判定を見て
    独立したツールウィンドウを出し入れする（sync_tick から 200ms ごと）。
    """
    if not has_title or not window_visible or not window_active:
        return False
    try:
        return bool(video_rect.contains(cursor_pos))
    except Exception:
        return False


class VideoTitleOverlay(QWidget):
    """動画エリア左上へマウスオーバー中だけ浮かぶ動画タイトル

    Windows で mpv を wid 埋め込みしていると、動画の上に普通の子ウィジェットは
    重ねられない（mpv が描画を上書きする）。ExitFsOverlay と同じく独立した
    ツールウィンドウにして、動画エリア左上へ追従させる。
    クリックは透過させ、動画クリックの一時停止トグルを邪魔しない。
    """

    MARGIN = 12          # 動画エリアの左上からの余白
    MAX_WIDTH_RATIO = 0.8  # 動画幅のこの割合までを使ってよい

    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint
                         | Qt.WindowTransparentForInput | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # クリックを動画側へ通す（押しても一時停止しない）
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.label = QLabel("")
        self.label.setTextFormat(Qt.PlainText)
        self.label.setStyleSheet("""
            QLabel {
                background-color: rgba(0, 0, 0, 160);
                color: #ffffff;
                border-radius: 6px;
                padding: 5px 10px;
                font-size: 13px;
            }
        """)
        lay.addWidget(self.label)
        self.full_title = ""
        self._last_max_width = -1

    def elided_text(self, title: str, max_width: int) -> str:
        """横幅に収まるよう右端を … で省略する（収まればそのまま）"""
        if max_width <= 0:
            return title
        # ラベルの左右 padding（10px×2）を差し引いた幅で測る
        fm = QFontMetrics(self.label.font())
        return fm.elidedText(title, Qt.ElideRight, max(40, max_width - 20))

    def set_title(self, title: str, max_width: int = 0):
        title = str(title or "").strip()
        self.full_title = title
        # 省略しても全文はツールチップで読めるようにしておく
        self.label.setToolTip(title)
        text = self.elided_text(title, max_width)
        if self.label.text() != text:
            self.label.setText(text)
            self.adjustSize()
        self._last_max_width = max_width

    def show_title(self, title: str, video_rect):
        """動画エリアのグローバル矩形の左上にタイトルを出す"""
        max_width = int(video_rect.width() * self.MAX_WIDTH_RATIO) - self.MARGIN * 2
        if (str(title or "").strip() != self.full_title
                or max_width != self._last_max_width):
            self.set_title(title, max_width)
        pos = QPoint(video_rect.x() + self.MARGIN, video_rect.y() + self.MARGIN)
        if self.pos() != pos:
            self.move(pos)
        if not self.isVisible():
            self.show()
            self.raise_()


def _end_file_reason(event):
    """mpv の end-file イベントから終了理由を取り出す（取れなければ None）

    python-mpv の表現の差（辞書形式／属性形式）を吸収する。
    理由の数値は libmpv の定義: 0=EOF（自然終了）, 2=STOP, 3=QUIT,
    4=ERROR, 5=REDIRECT。
    """
    data = getattr(event, "data", None)
    if data is None:
        return None
    if isinstance(data, dict):
        reason = data.get("reason")
    else:
        reason = getattr(data, "reason", None)
    if reason is None:
        return None
    try:
        return int(reason)
    except (TypeError, ValueError):
        return None


def _is_natural_end(event, pos, duration) -> bool:
    """end-file が「最後まで再生し切った」終了かどうか

    理由が取れた場合は EOF(=0) のときだけ真。理由が取れない環境では、
    再生位置が終端近くまで進んでいることで代用する（途中で別の動画へ
    切り替えた場合は位置が進んでいないので誤判定しない）。
    """
    reason = _end_file_reason(event)
    if reason is not None:
        return reason == 0
    try:
        return bool(duration and duration > 15 and pos is not None
                    and pos >= duration - 2.0)
    except TypeError:
        return False


class MainSignals(QObject):
    # (読込世代トークン, 詳細, URL, ASSパス, コメント)
    video_loaded = Signal(int, dict, str, str, list)
    # (読込世代トークン, エラー内容) 旧読込の失敗でダイアログを出さないため
    video_load_failed = Signal(int, str)
    login_checked = Signal(str)
    error = Signal(str)
    download_done = Signal(str)
    # 一括読込再生（一時キャッシュ再生）: 進捗 / 準備完了 / 失敗
    cache_progress = Signal(str)
    cache_ready = Signal(int, object, str, str, str, object, float, bool)
    cache_failed = Signal(int, str)
    # mpv の property_observer は libmpv の別スレッドから呼ばれるため、
    # そこから Qt のタイマーを直接張らず、メインスレッドへシグナルで渡す
    resume_requested = Signal(float)
    # 動画が最後まで再生された（end-file の自然終了）。連続再生の次送り用
    queue_next_requested = Signal()
    # 動画ファイルの読み込み完了（file-loaded）。GPU 診断ログのきっかけ
    playback_started = Signal()
    # アプリ内アップデートのダウンロード: 進捗 / 準備完了 / 失敗
    # ワーカースレッドから GUI を触らないよう、必ずシグナル経由で戻す
    update_progress = Signal(int, str)
    update_ready = Signal(object)
    update_failed = Signal(str)
    # 通常再生のストリーム解決（yt_dlp をバックグラウンドで実行）
    #   stream_ready  : (トークン, nico_stream.StreamInfo)
    #   stream_failed : (トークン, エラー内容)
    stream_ready = Signal(int, object)
    stream_failed = Signal(int, str)
    # コメント投稿（nvcomment API をバックグラウンドで叩く）
    #   comment_posted : 投稿結果（no / id / body / commands / vposMs）
    #   comment_post_failed : 画面にそのまま出せるエラーメッセージ
    comment_posted = Signal(dict)
    comment_post_failed = Signal(str)


DIM_ICON_COLOR = "#8a8f98"


class CommentCommandPanel(QFrame):
    """コメントのコマンドを選ぶポップアップ（184 / 位置 / サイズ / 色）

    普段は閉じていて、投稿バーの「コマンド」を押したときだけ開く。
    選択内容は `commands()` でニコ動のコマンド配列になり、
    投稿バー横の短い要約（例: 184・上・大・赤）に反映される。
    """

    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Popup)
        self.setObjectName("commentCmdPanel")
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumWidth(300)
        self._theme = "light"
        self.color_name = "white"

        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)

        title = QLabel("コメントのコマンド")
        title.setStyleSheet("font-weight: bold; font-size: 12px;")
        lay.addWidget(title)

        self.anon_chk = QCheckBox("184（匿名で投稿）")
        self.anon_chk.setToolTip("ログイン中でも名前を出さずにコメントします（184）")
        lay.addWidget(self.anon_chk)

        pos_row = QHBoxLayout()
        pos_row.setSpacing(6)
        pos_row.addWidget(QLabel("位置"))
        self.pos_combo = QComboBox()
        for value, label in nico_api.COMMENT_POSITIONS:
            self.pos_combo.addItem(label, value)
        pos_row.addWidget(self.pos_combo, 1)
        lay.addLayout(pos_row)

        size_row = QHBoxLayout()
        size_row.setSpacing(6)
        size_row.addWidget(QLabel("サイズ"))
        self.size_combo = QComboBox()
        for value, label in nico_api.COMMENT_SIZES:
            self.size_combo.addItem(label, value)
        size_row.addWidget(self.size_combo, 1)
        lay.addLayout(size_row)

        color_lbl = QLabel("色")
        lay.addWidget(color_lbl)
        self.color_buttons = {}
        color_grid = QHBoxLayout()
        color_grid.setSpacing(4)
        color_names = {
            "white": "白", "red": "赤", "pink": "ピンク", "orange": "オレンジ",
            "yellow": "黄", "green": "緑", "cyan": "水色", "blue": "青",
            "purple": "紫", "black": "黒",
        }
        for name in nico_api.COMMENT_COLOR_NAMES:
            btn = QPushButton()
            btn.setCheckable(True)
            btn.setFixedSize(22, 22)
            btn.setToolTip(color_names.get(name, name))
            btn.setProperty("colorName", name)
            btn.clicked.connect(lambda _=False, n=name: self._select_color(n))
            self.color_buttons[name] = btn
            color_grid.addWidget(btn)
        lay.addLayout(color_grid)

        self.extra_input = QLineEdit()
        self.extra_input.setPlaceholderText("自由入力（例: ue big red）")
        lay.addWidget(self.extra_input)

        self.preview_lbl = QLabel("")
        self.preview_lbl.setStyleSheet("font-size: 11px;")
        self.preview_lbl.setWordWrap(True)
        lay.addWidget(self.preview_lbl)

        self.anon_chk.toggled.connect(self._on_changed)
        self.pos_combo.currentIndexChanged.connect(self._on_changed)
        self.size_combo.currentIndexChanged.connect(self._on_changed)
        self.extra_input.textChanged.connect(self._on_changed)

        self.apply_theme("light")
        self._select_color("white", emit=False)

    def commands(self) -> list:
        return nico_api.build_comment_commands(
            anonymous=self.anon_chk.isChecked(),
            position=self.pos_combo.currentData() or "naka",
            size=self.size_combo.currentData() or "medium",
            color=self.color_name,
            extra=self.extra_input.text(),
        )

    def summary(self) -> str:
        return nico_api.describe_comment_commands(self.commands())

    def _select_color(self, name: str, emit: bool = True):
        self.color_name = name
        for key, btn in self.color_buttons.items():
            btn.setChecked(key == name)
        self._update_color_styles()
        self._on_changed(emit=emit)

    def _update_color_styles(self):
        border = "#5b84c4" if self._theme == "dark" else "#4a90e2"
        plain = "#4e5058" if self._theme == "dark" else "#c8ccd2"
        for name, btn in self.color_buttons.items():
            bg = nico_api.NICO_COLORS.get(name, "#FFFFFF")
            edge = border if btn.isChecked() else plain
            width = 3 if btn.isChecked() else 1
            btn.setStyleSheet(
                "QPushButton { background-color: %s; border: %dpx solid %s;"
                " border-radius: 11px; padding: 0; }" % (bg, width, edge))

    def apply_theme(self, theme: str):
        self._theme = "dark" if theme == "dark" else "light"
        if self._theme == "dark":
            self.setStyleSheet(
                "#commentCmdPanel { background-color:#26272b; border:1px solid #4e5058;"
                " border-radius:6px; }")
            self.preview_lbl.setStyleSheet("font-size:11px; color:#b5bac1;")
        else:
            self.setStyleSheet(
                "#commentCmdPanel { background-color:#ffffff; border:1px solid #c8ccd2;"
                " border-radius:6px; }")
            self.preview_lbl.setStyleSheet("font-size:11px; color:#666666;")
        self._update_color_styles()

    def _on_changed(self, *_args, emit: bool = True):
        self.preview_lbl.setText("投稿コマンド: " + (self.summary() or "なし"))
        if emit:
            self.changed.emit()


class LoginDialog(QDialog):
    """アプリ内完結のログイン専用ブラウザウィンドウ"""
    cookies_updated = Signal()

    def __init__(self, profile: QWebEngineProfile, captured_cookies: dict, parent=None):
        super().__init__(parent)
        _load_webengine()
        self.setWindowTitle("ニコニコ動画 ログイン（完了したら閉じてください）")
        self.resize(900, 700)
        self.captured_cookies = captured_cookies
        self._closing_done = False

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        info = QLabel("ログイン後にウィンドウを閉じると、プレミアム機能・高画質が反映されます。")
        done_btn = QPushButton("ログイン完了（閉じる）")
        done_btn.clicked.connect(self.finish_login)
        top.addWidget(info, 1)
        top.addWidget(done_btn)
        lay.addLayout(top)

        self.web = QWebEngineView(self)
        page = QWebEnginePage(profile, self.web)
        self.web.setPage(page)
        self._saw_login_page = False
        self.web.urlChanged.connect(self._on_url_changed)
        self.web.setUrl(QUrl("https://account.nicovideo.jp/login"))
        lay.addWidget(self.web, 1)

    def _on_url_changed(self, qurl: QUrl):
        u = qurl.toString()
        if nico_api.url_host_matches(u, "account.nicovideo.jp"):
            self._saw_login_page = True
            return
        if self._saw_login_page and nico_api.url_host_matches(u, "nicovideo.jp"):
            has_session = any("user_session" in k[2] for k in self.captured_cookies)
            if has_session and not self._closing_done:
                QTimer.singleShot(500, self.finish_login)

    def finish_login(self):
        """クッキーを保存してウィンドウを隠す（破棄しない：WebEngine の破棄でアプリごと落ちるのを避ける）"""
        if self._closing_done:
            return
        self._closing_done = True
        try:
            self.web.stop()
        except Exception:
            pass
        nico_api.save_netscape_cookies(list(self.captured_cookies.values()))
        self.cookies_updated.emit()
        self.hide()

    def closeEvent(self, event):
        event.ignore()
        self.finish_login()


def _format_vo(value) -> str:
    """vo プロパティを「gpu」のような短い文字列にする

    current-vo は文字列で返るが、libmpv によっては vo を読むと
    [{'name': 'gpu', 'enabled': True, 'params': {}}] のような辞書リストで
    返ることがあるので、enabled な要素の name だけを取り出す。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, (list, tuple)):
        names = []
        for item in value:
            if isinstance(item, dict):
                # enabled=False の候補は使われていないので飛ばす
                if item.get("enabled") is False:
                    continue
                name = item.get("name") or ""
            else:
                name = str(item or "")
            name = str(name).strip()
            if name and name not in names:
                names.append(name)
        return ",".join(names)
    return str(value).strip()


def _diag_complete(diag: dict) -> bool:
    """デコーダ・コーデック・解像度が揃っているか（fps は無いこともある）"""
    diag = diag or {}
    return bool(diag.get("hwdec") and diag.get("codec")
                and diag.get("width") and diag.get("height"))


# mpv のプロパティが「値無し」で返ったときの記録（診断ログでは省略する）
_PROP_EMPTY = "値が空（None）"


# mpv の初期化で、新しいオプションから順に外して試す候補
# （古い libmpv ビルドでも起動できるようにする。hwdec は絶対に外さない）
MPV_FALLBACKS = (
    ("既定の設定", ()),
    ("profile=fast を外して再試行", ("profile",)),
    ("gpu-api を外して再試行", ("profile", "gpu-api")),
    ("vo も外して再試行", ("profile", "gpu-api", "vo")),
)


# 映像出力方式（vo_mode）の定義は nico_vo.py（Qt / mpv 非依存）にある。
# 実機で vo=gpu + gpu-api=d3d11 が 1280x720@1.00fps まで落ちたため、
# vo / gpu-api を mpv に任せる auto が既定。
VO_MODES = nico_vo.VO_MODES
VO_DEFAULT = nico_vo.VO_DEFAULT


def create_mpv_player(mpv_module, mpv_kwargs, log=None):
    """古い libmpv でも起動できるように、新しいオプションから順に外して再試行する

    profile=fast / gpu-api / vo を知らない libmpv ビルドでは、そのまま
    渡すと初期化に失敗して何も再生できなくなる。失敗したら次の段階に進み、
    どの段階で初期化できたかをログに残す（hwdec は最後まで外さない）。
    どの段階でもだめなら、最初の例外を投げて呼び出し側に知らせる。
    """
    log = log or (lambda msg: print(msg, flush=True))
    last_error = None
    for label, drop_keys in MPV_FALLBACKS:
        if drop_keys and not any(key in mpv_kwargs for key in drop_keys):
            # その段階で外す設定がそもそも無い（例: Windows 以外の gpu-api）
            continue
        kwargs = dict(mpv_kwargs)
        for key in drop_keys:
            kwargs.pop(key, None)
        try:
            player = mpv_module.MPV(**kwargs)
        except Exception as e:
            last_error = e
            log(f"[mpv:init] {label}で初期化できませんでした: {e}")
            continue
        if drop_keys:
            log(f"[mpv:init] {label}（外した設定: {', '.join(drop_keys)}）")
        return player
    # libmpv 自体が無い等、どの段階でも初期化できない場合だけ呼び出し側で落とす
    raise last_error


def _describe_exc(e) -> str:
    """プロパティ読み取りの例外を、診断ログに出せる短い1行にする"""
    name = type(e).__name__
    text = str(e).strip()
    return f"{name}: {text}" if text else name


def _fmt_size(value) -> str:
    """1920.0 のような float を「1920」と表示する"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return ""
    if num <= 0:
        return ""
    return str(int(num)) if num.is_integer() else str(value)


# ---------------------------------------------------------------------------
# 再生の詳細ログ（デバッグ）
#   --verbose で起動 / 環境変数 NICO_MPV_VERBOSE=1 / ⚙ 設定のチェック
# ---------------------------------------------------------------------------
# 「通常再生で特定の秒数だけ映像が止まる」原因を1回の再生で特定するための
# 仕組み。有効にすると
#   * mpv のログを v（詳細）まで受け取り、映像・音声・通信に関わる行だけ出す
#   * 1秒に1回 [diag:tick] で位置・キャッシュ残量・avsync・eof を出す
#   * 同じ内容を nico_verbose.log にも書く（EXE をダブルクリックで起動すると
#     コンソールが無く、ターミナルの表示は見えないため）
# 普段は mpv のログ要求が warn のままなので、通常の再生には影響しない。
VERBOSE_ENV_VAR = "NICO_MPV_VERBOSE"
VERBOSE_LOG_FILENAME = "nico_verbose.log"
VERBOSE_LOG_MAX_BYTES = 5 * 1024 * 1024
VERBOSE_TICK_INTERVAL = 1.0

# 詳細ログで必ず出す mpv のログ元（component の先頭部分で照合する）。
#   demux_lavf → demux / stream_lavf → stream / vo/gpu → vo のように、
#   "/" と "_" より前で見る。
VERBOSE_LOG_COMPONENTS = (
    "ffmpeg", "demux", "hls", "stream", "vd", "vo", "cplayer",
    "ao", "ad", "af", "vf", "cache", "ipc", "ytdl", "lavf", "dec",
)
# 毎フレームのように出て役に立たないログ元（osd の再描画など）
VERBOSE_LOG_SILENT = ("osd",)
# ログ元が上に無くても、この言葉が入っていれば出す（止まった瞬間の手がかり）
VERBOSE_LOG_KEYWORDS = (
    "error", "failed", "fail", "drop", "underrun", "starv", "eof",
    "reconnect", "timeout", "sync", "cache", "seek", "discontinuity",
    "gap", "skip",
)


def verbose_requested(argv=None, env=None) -> bool:
    """--verbose（または NICO_MPV_VERBOSE=1）で詳細ログが要求されているか"""
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    try:
        value = str(env.get(VERBOSE_ENV_VAR, "")).strip().lower()
    except Exception:
        value = ""
    if value in ("1", "true", "yes", "on"):
        return True
    return any(str(a).strip() in ("--verbose", "--debug-log") for a in argv)


def _log_component_head(component) -> str:
    """mpv のログ元を先頭の区分にそろえる（demux_lavf → demux）"""
    comp = str(component or "").strip().lower()
    for sep in ("/", "_"):
        comp = comp.split(sep)[0]
    return comp


def verbose_log_allowed(level, component, text) -> bool:
    """詳細ログとして出す1行かどうか（量より、止まった瞬間に効く行を優先する）"""
    level = str(level or "").strip().lower()
    text = str(text or "").strip()
    if not text or level not in ("fatal", "error", "warn", "info", "v"):
        return False
    head = _log_component_head(component)
    if head in VERBOSE_LOG_SILENT:
        return False
    # 警告以上は基本的に全部出す（止まった原因はここに出る）
    if level in ("fatal", "error", "warn"):
        return True
    low = text.lower()
    if head in VERBOSE_LOG_COMPONENTS:
        # "Run command:" は操作のたびに大量に出るだけで手がかりにならない
        return "run command" not in low
    return any(word in low for word in VERBOSE_LOG_KEYWORDS)


def _fmt_tick_value(value, digits: int = 2) -> str:
    """[diag:tick] 用に数値を短く整える（読めない値は --）"""
    if value is None:
        return "--"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return str(value)


def _fmt_flag(value) -> str:
    """yes/no のフラグを True/False/-- にする"""
    if value is None:
        return "--"
    return "True" if bool(value) else "False"


# 詳細ログは人に見せることがあるので、Cookie や署名付き URL のトークンを伏せる。
# mpv は v レベルで「Set property: http-header-fields=["Cookie: user_session=..."]」
# のように設定値をそのまま出すことがある。
_REDACT_PATTERNS = (
    (re.compile(r"(?i)(cookie\s*[:=]\s*)([^\s,;\]]+)"), r"\1***"),
    (re.compile(r"(?i)((?:user_)?session[_a-z]*\s*=\s*)([^\s,;\]]+)"), r"\1***"),
    (re.compile(r"(?i)((?:authorization|api[_-]?key|access_token|token|hdnts|hls_token|dmc_token)\s*[:=]\s*(?:bearer|basic)?\s*)([^\s,;\]]+)"), r"\1***"),
)


def redact_log_secrets(text) -> str:
    """詳細ログの1行から Cookie・トークンらしき値を伏せる"""
    out = str(text or "")
    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


# import 時点のコマンドライン（__main__ で Qt に渡す前に取り除いても残る）
CLI_VERBOSE_REQUESTED = verbose_requested()


def apply_window_title(window, detached: bool):
    """メインウィンドウのタイトルを「合体=簡易ニコ動 / 分離=簡易ニコ動左パネル」にする

    タイトルバーには動画名を入れない（動画名は左上オーバーレイと
    コメントタブ上部で見せる）。
    """
    window.setWindowTitle(window_title_for(detached))


# Windows のタスクバーで exe の既定アイコンではなく独自アイコンを出すための ID
APP_USER_MODEL_ID = "sepiosnatto.nico_player"
# アプリアイコン（.ico）のリポジトリ／配布物内での相対パス
APP_ICON_RELATIVE = os.path.join("assets", "app_icon.ico")


def apply_windows_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Windows のタスクバーに独自アイコンを出すため AppUserModelID を設定する

    タスクバーのグループ化とアイコンの判定に使われるので、QApplication を
    作る前に呼ぶ必要がある。Windows 以外では何もせず False を返す。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
        return True
    except Exception:
        # shell32 が無い等でもアプリは止めない
        return False


def resolve_app_icon_path():
    """アプリの .ico を探してそのパスを返す（見つからなければ None）

    1. PyInstaller で固めたとき（frozen）:
       sys._MEIPASS/assets → exe と同じフォルダの assets → _internal/assets
       （PyInstaller 6 の onedir では _MEIPASS が _internal を指す）
    2. ソースから実行したとき: nico_player.py と同じフォルダの assets
    """
    candidates = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", "") or ""
        if meipass:
            candidates.append(os.path.join(meipass, APP_ICON_RELATIVE))
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, APP_ICON_RELATIVE))
        candidates.append(os.path.join(exe_dir, "_internal", APP_ICON_RELATIVE))
    else:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(base_dir, APP_ICON_RELATIVE))
    for path in candidates:
        try:
            if os.path.isfile(path):
                return path
        except Exception:
            continue
    return None


def apply_app_icon(app) -> bool:
    """QApplication の既定アイコン（全ウィンドウに効く）を設定する

    app.setWindowIcon は個別にアイコンを付けていないトップレベルウィンドウ
    （メイン・分離パネル・ダイアログ）へ引き継がれる。
    .ico が見つからない・設定に失敗したときは何もせず False。
    """
    if app is None:
        return False
    path = resolve_app_icon_path()
    if not path:
        return False
    try:
        app.setWindowIcon(QIcon(path))
        return True
    except Exception:
        return False


class NicoPlayerWindow(QMainWindow):
    # ⚙ 設定の「再生（GPU）」で選べるデコード方式（nico_config.json の hwdec に保存）
    # d3d11va / d3d11va-copy は Windows の D3D11 デコーダを名指しで指定する
    # （auto で GPU に乗らない環境の切り分け用）
    HWDEC_MODES = ("auto", "auto-copy", "d3d11va-copy", "d3d11va",
                   "auto-safe", "no")
    HWDEC_DEFAULT = "auto"
    # ⚙ 設定の「再生（GPU）」で選べる映像出力方式（nico_config.json の vo_mode）
    VO_MODES = nico_vo.VO_MODES
    VO_DEFAULT = nico_vo.VO_DEFAULT
    # 低 fps 動画（1fps の静止画系など）の弾幕対策。
    # mpv は映像フレームが更新されたときだけ字幕（ASS 弾幕）を描き直すため、
    # 1fps の動画では弾幕まで 1秒1コマになってカクカクに見える。
    # 低 fps の動画だけ vf=fps=N で映像フレームを複製し、描き直しの回数を増やす。
    LOW_FPS_THRESHOLD = 20.0   # これ未満を「低 fps 動画」とみなす
    LOW_FPS_BOOST = 60         # 弾幕用の出力 fps（1fps の 60倍滑らか）
    # 詳細ログの [diag:tick] を出す間隔（秒）
    VERBOSE_TICK_INTERVAL = VERBOSE_TICK_INTERVAL

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1220, 700)

        self.signals = MainSignals()
        self.signals.video_loaded.connect(self.on_video_loaded)
        self.signals.video_load_failed.connect(self.on_video_load_failed)
        self.signals.login_checked.connect(self.on_login_checked)
        self.signals.error.connect(self.on_error)
        self.signals.download_done.connect(self.on_download_done)
        self.signals.resume_requested.connect(self._on_resume_requested)
        self.signals.queue_next_requested.connect(self._on_queue_next_requested)
        self.signals.cache_progress.connect(self.on_cache_progress)
        self.signals.cache_ready.connect(self.on_cache_ready)
        self.signals.cache_failed.connect(self.on_cache_failed)
        # 通常再生のストリーム解決（yt_dlp → mpv）
        self.signals.stream_ready.connect(self.on_stream_ready)
        self.signals.stream_failed.connect(self.on_stream_failed)
        # file-loaded（mpv スレッド）→ メインスレッドで GPU 診断
        self.signals.playback_started.connect(self.on_playback_started)
        # アップデートのダウンロード（シグナルを繋ぎ忘れると進捗・完了が
        # 画面に届かないので、ここで必ず接続する）
        self.signals.update_progress.connect(self.on_update_progress)
        self.signals.update_ready.connect(self.on_update_ready)
        self.signals.update_failed.connect(self.on_update_failed)
        # コメント投稿の結果（ワーカースレッド → メインスレッド）
        self.signals.comment_posted.connect(self.on_comment_posted)
        self.signals.comment_post_failed.connect(self.on_comment_post_failed)

        self.duration_sec = 0.0
        # API 由来の全体長（連結配信中は mpv の duration より優先する）
        self._full_duration_sec = 0.0
        self.current_pos = None
        self.is_seeking = False
        self.is_fullscreen_mode = False
        self._was_maximized_before_fs = False
        self.current_url = ""
        # 通常再生のストリーム解決（yt_dlp）の状態
        #   _stream_resolve_token : 読み込み要求ごとに増やす。古い結果の破棄用
        #   _resolved_stream      : 直前の StreamInfo（再接続で使い回す）
        #   _resolved_stream_at   : 解決した時刻（HLS URL の有効期限判定）
        #   _pending_stream_start : 解決後に開始する秒数（自動復帰用）
        self._stream_resolve_token = 0
        # 動画詳細取得の世代管理。load_video ごとに増やし、古い結果・失敗を捨てる
        self._load_token = 0
        self._loading_video = False
        # 読込失敗時に戻すための、読込開始前の再生状態スナップショット
        self._load_prev_state = None
        # 自動復帰シークワーカーの世代（動画が変わったら待機を打ち切る）
        self._resume_seek_token = 0
        self._resolved_stream = None
        self._resolved_stream_at = 0.0
        self._pending_stream_start = 0.0
        self._retry_count = 0
        self._last_click_toggle = 0.0
        # 再生フリーズ（時間停止）検知ウォッチドッグ用の状態
        self._last_tick_pos = None
        self._last_progress_time = 0.0
        self._is_resuming = False
        # 映像フリーズ（A/V デシンク）検知用の状態
        # ニコ動（domand）は映像と音声が別ストリームなので、音声だけ先読みが
        # 完了して進み続けると time_pos は止まらず上のウォッチドッグが効かない。
        self._desync_since = None
        self._avsync_retry_count = 0
        # 映像ストリーム枯渇（映像だけキャッシュ切れ）検知用の状態
        self._video_dry_since = None
        self._video_retry_count = 0
        # 音声ストリーム枯渇（音声だけキャッシュ切れ）検知用の状態
        self._audio_dry_since = None
        self._audio_retry_count = 0
        # 音声枯渇からの復帰を同じ位置で繰り返さないための記録
        self._audio_resume_at = 0.0
        self._audio_resume_pos = None
        # 映像の終端打ち切り（eof）からの復帰用の状態
        self._video_eof_since = None
        self._video_eof_retry_count = 0
        self._video_eof_resume_at = 0.0
        self._video_eof_resume_pos = None
        # 連続再生のキュー（マイリスト等の一覧から再生したときにパネルが渡す）。
        # キュー経由でない通常の load_video ではクリアされる
        self._play_queue = []
        self._play_queue_index = -1
        self._queue_hop = False
        # HLS のローカル中継（nico_hls_proxy）。初回の通常再生で起動する
        self._hls_proxy = None
        # GPU（hwdec）診断の結果。再生開始ごとに1回だけ更新する
        self.playback_diag = {}
        self.playback_diag_text = "再生状態: 未再生"
        # プロパティが読めなかった理由（名前 → 例外の内容）。診断ログに出す
        self._mpv_prop_errors = {}
        self._diag_token = 0
        self._diag_printed_token = 0
        # 低 fps 動画の弾幕対策: この動画用に vf=fps=N を付けたか／遅延チェック用トークン
        self._low_fps_boosted = False
        self._low_fps_token = 0
        self.config = nico_api.load_config()
        # 再生の詳細ログ（--verbose / NICO_MPV_VERBOSE=1 / ⚙ のチェック）
        self.mpv_verbose = self._initial_mpv_verbose()
        self._verbose_tick_at = 0.0
        self._verbose_repeat = {}
        self._verbose_file_path = ""
        # 実際に要求するデコーダ（設定画面で変更できる。既定は auto）
        self.hwdec_mode = self._load_hwdec_mode()
        # 映像出力方式（設定画面で変更できる。既定は mpv お任せの auto）
        self.vo_mode = self._load_vo_mode()
        # コメント欄の文字サイズ（⚙ 設定で変更。未保存なら 13pt）
        try:
            self.comment_font_size = int(self.config.get("comment_font_size", 13))
        except (TypeError, ValueError):
            self.comment_font_size = 13
        self.comment_font_size = max(10, min(24, self.comment_font_size))
        # コメント NG（共有 NG レベル + 自分の NGワード / NGユーザーID）。
        # 既定値（中・空のリスト）は設定ファイルにも明示しておく
        self._ensure_ng_config()
        # 再生速度（設定に保存した値を次に起動したときも使う）
        self.playback_speed = normalize_playback_speed(
            self.config.get("playback_speed", DEFAULT_PLAYBACK_SPEED))
        # アイコンの線色は今のテーマに合わせる（apply_theme で更新される）
        self._icon_theme = "dark" if self.config.get("theme") == "dark" else "light"
        self.ass_path = os.path.join(BASE_DIR, "_danmaku_temp.ass")
        # 実際に mpv へ渡している ASS（一時キャッシュ再生中はキャッシュ側を指す）
        self._play_ass_path = self.ass_path
        # 一括読込再生（一時キャッシュ再生）用の状態
        self.cache_dir = os.path.join(tempfile.gettempdir(), "nico_player_cache")
        self._temp_video_path = None
        self._temp_ass_path = None
        self._playing_local = False
        self._cache_busy = False
        self._cache_token = 0
        # 設定（ログイン・最前面・文字サイズ・テーマ）の表示用状態
        self._login_status = ""
        self._downloading = False
        self._on_top = False
        self.settings_dlg = None
        # アプリ内アップデート用の状態（確認の進行と結果は UpdateChecker が持つ）
        self._update_cancel = None
        self._update_progress_dlg = None
        # UpdateChecker の第1引数は「親」なので、ウィンドウを親として渡す
        # （以前は第1引数が fetch 関数で、ここで callable エラーになっていた）
        self.updater = UpdateChecker(parent=self)
        self.updater.new_version_available.connect(self.on_new_version_available)
        self.updater.up_to_date.connect(self.on_up_to_date)
        self.updater.failed.connect(self.on_update_check_failed)
        # いま再生中の動画のコメント（弾幕サイズ変更で作り直すために保持）
        self.current_comments = []

        # WebEngine 永続プロファイル & Cookie キャプチャ
        # プロファイルの生成は初回ログイン時まで遅らせる（WebEngine の
        # 読み込みが重く、起動を遅くするため。_ensure_web_profile 参照）
        self.web_profile = None
        self.captured_cookies = {}
        self._login_dlg = None

        # --- UI 構築 ---
        # 左右2ペイン構成:
        #   左ペイン = 動画再生のすべて（上バー / 動画 / 下操作バー）
        #   右ペイン = 分離対象の SidePanelWidget（分離ボタン〜4タブ〜更新通知）
        # 上下バーが右パネルを貫通しないので、「ここから右が分離される箱」が
        # 分離前から一目で分かる。
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(0)

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.setObjectName("mainSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(6)

        # 左ペイン（動画再生のすべて）
        self.video_pane = QWidget()
        self.video_pane.setObjectName("videoPane")
        video_lay = QVBoxLayout(self.video_pane)
        video_lay.setContentsMargins(0, 0, 0, 0)
        video_lay.setSpacing(6)

        # 上段: URL・再生などのバー
        # プレイヤー左上のタイトルオーバーレイが動画に重ならないよう、
        # 上段は1行だけの高さ（30px）に抑える
        self.top_bar_widget = QWidget()
        top_bar = QHBoxLayout(self.top_bar_widget)
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(6)

        # URL 入力欄と「URL から再生」ボタンは 1 つの角丸枠に収める。
        # 下の再生 / 一時停止と同じ三角アイコンだと押し間違えるので、
        # URL 側は枠付きの専用アイコンにして「アドレスバー」として見せる。
        self.url_bar = QFrame()
        self.url_bar.setObjectName("urlBar")
        self.url_bar.setFixedHeight(30)
        url_lay = QHBoxLayout(self.url_bar)
        url_lay.setContentsMargins(2, 2, 2, 2)
        url_lay.setSpacing(2)

        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("ニコニコ動画のURL または sm番号（例: sm41250626）")
        # 左ペインが狭いときはボタンを潰さず、URL 欄が先に縮むようにする
        self.url_input.setMinimumWidth(120)
        self.url_input.returnPressed.connect(lambda: self.load_video(self.url_input.text()))

        self.play_btn = QPushButton()
        self.play_btn.setToolTip("URL から読み込んで再生")
        self.play_btn.setFixedSize(26, 26)
        self.play_btn.setIconSize(QSize(18, 18))
        self.play_btn.setCursor(Qt.PointingHandCursor)
        self.play_btn.clicked.connect(lambda: self.load_video(self.url_input.text()))

        url_lay.addWidget(self.url_input, 1)
        url_lay.addWidget(self.play_btn, 0)

        self.cache_play_btn = QPushButton("一括読込再生")
        self.cache_play_btn.setToolTip(
            "ストリーミングが途中で止まる動画向けです。\n"
            "一時フォルダに一括でダウンロードしてから、ローカルで再生します。\n"
            "（別の動画に切り替えるか、アプリを終了すると自動で削除されます）"
        )
        self.cache_play_btn.clicked.connect(self.play_cached_video)

        # ⬇ 動画を保存: 上部バーにアイコンだけで置く（保存中は無効化＋…表示）
        self.save_btn = QPushButton("⬇")
        self.save_btn.setToolTip("動画を保存 (MP4)")
        self.save_btn.setFixedWidth(36)
        self.save_btn.setCursor(Qt.PointingHandCursor)
        self.save_btn.clicked.connect(self.download_video)

        self.danmaku_btn = QPushButton("💬")
        self.danmaku_btn.setFixedWidth(36)
        self.danmaku_btn.setCheckable(True)
        self.danmaku_btn.setChecked(True)
        self.danmaku_btn.setToolTip("弾幕コメント: ON（押すと OFF）")
        self.danmaku_btn.toggled.connect(self.toggle_danmaku)

        # ⚙ 設定: アカウント・最前面・文字サイズ・テーマを、
        # ドロップダウンメニューではなく専用の別ウィンドウにまとめる
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setToolTip("設定を開く（アカウント・最前面・文字サイズ・テーマ）")
        self.settings_btn.setFixedWidth(34)
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.clicked.connect(self.open_settings)

        for b in (self.cache_play_btn, self.save_btn,
                  self.danmaku_btn, self.settings_btn):
            b.setFixedHeight(28)
            b.setCursor(Qt.PointingHandCursor)

        top_bar.addWidget(self.url_bar, 1)
        top_bar.addWidget(self.cache_play_btn)
        top_bar.addWidget(self.save_btn)
        top_bar.addWidget(self.danmaku_btn)
        top_bar.addWidget(self.settings_btn)
        # URL 枠は余った幅をもらう。狭いときはここが縮み、ボタンは読める幅を保つ
        top_bar.setStretchFactor(self.url_bar, 1)

        # 中段: 動画
        self.video_container = QWidget()
        self.video_container.setStyleSheet("background-color: #000000;")
        self.video_container.setMinimumSize(480, 320)
        # mpv の映像を貼るため、ネイティブウィンドウを確実に作らせる
        self.video_container.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.video_container.setAttribute(Qt.WA_NativeWindow)
        self.video_container.installEventFilter(self)

        # 下段: 操作バー
        self.ctrl_bar_widget = QWidget()
        ctrl_bar = QHBoxLayout(self.ctrl_bar_widget)
        ctrl_bar.setContentsMargins(0, 0, 0, 0)
        ctrl_bar.setSpacing(6)
        self.pause_btn = QPushButton()
        self.pause_btn.setToolTip("再生 / 一時停止")
        self.pause_btn.setFixedWidth(40)
        self.pause_btn.setIconSize(QSize(18, 18))
        self.pause_btn.clicked.connect(self.toggle_pause)

        self.back10_btn = QPushButton()
        self.back10_btn.setToolTip("10秒戻る")
        self.back10_btn.setFixedWidth(38)
        self.back10_btn.setIconSize(QSize(22, 22))
        self.back10_btn.clicked.connect(lambda: self.seek_relative(-10))
        self.fwd10_btn = QPushButton()
        self.fwd10_btn.setToolTip("10秒進む")
        self.fwd10_btn.setFixedWidth(38)
        self.fwd10_btn.setIconSize(QSize(22, 22))
        self.fwd10_btn.clicked.connect(lambda: self.seek_relative(10))

        # リピート再生: 同じ動画を繰り返し観たいときに使うトグル
        # （mpv の loop-file を inf / no で切り替える。アイコンだけのボタン。
        #  ON のときはアイコンの色をアクセント色に変え、押された背景色と合わせて示す）
        self.repeat_btn = QPushButton()
        self.repeat_btn.setCheckable(True)
        self.repeat_btn.setChecked(False)
        self.repeat_btn.setFixedWidth(35)
        self.repeat_btn.setIconSize(QSize(20, 20))
        self.repeat_btn.setToolTip("リピート再生（オン / オフ）")
        self.repeat_btn.toggled.connect(self.toggle_repeat)

        # 連続再生: 一覧（マイリスト等）から再生したとき、動画が終わったら
        # 次の動画へ自動で進むトグル。リピートと同じく操作バーに置き、
        # 設定には保存しない（その場のトグル）。リピート ON の間はこちらは効かない
        self.contplay_btn = QPushButton()
        self.contplay_btn.setCheckable(True)
        self.contplay_btn.setChecked(False)
        self.contplay_btn.setFixedWidth(35)
        self.contplay_btn.setIconSize(QSize(20, 20))
        self.contplay_btn.setToolTip(
            "連続再生（オン / オフ）: 一覧から再生した動画が終わったら次の動画へ進みます")
        self.contplay_btn.toggled.connect(self.toggle_contplay)

        # 再生速度: 狭いので文字のコンボにまとめる（0.5x〜2.0x）。
        # mpv の speed プロパティへそのまま入れる
        self.speed_combo = QComboBox()
        for _value, _label in PLAYBACK_SPEEDS:
            self.speed_combo.addItem(_label, _value)
        self.speed_combo.setFixedWidth(68)
        self.speed_combo.setFixedHeight(28)
        self.speed_combo.setToolTip(
            "再生速度（0.5x〜2.0x）。選んだ速度は次に起動したときも使います")
        _speed_idx = self.speed_combo.findData(self.playback_speed)
        self.speed_combo.setCurrentIndex(_speed_idx if _speed_idx >= 0 else 2)
        self.speed_combo.currentIndexChanged.connect(self._on_speed_combo_changed)

        self.seek_slider = ClickSeekSlider(Qt.Horizontal)
        self.seek_slider.setRange(0, 1000)
        # ウィンドウを狭くしてもシークバーが潰れないように下限を設ける
        # （これ以上はウィンドウ自体が縮まない）
        self.seek_slider.setMinimumWidth(80)
        self.seek_slider.sliderPressed.connect(self.on_seek_start)
        self.seek_slider.sliderReleased.connect(self.on_seek_end)

        self.time_label = QLabel("00:00 / 00:00")

        self.panel_toggle_btn = QPushButton("右パネル開閉")
        self.panel_toggle_btn.setCheckable(True)
        self.panel_toggle_btn.setChecked(True)
        self.panel_toggle_btn.setToolTip("右パネルの表示・非表示を切り替えます（最大化中でも動画のみ表示にできます）")
        self.panel_toggle_btn.toggled.connect(self.toggle_panel_visible)

        self.win_max_btn = QPushButton("最大化")
        self.win_max_btn.setToolTip("ウィンドウ全体を最大化 / 元に戻す")
        self.win_max_btn.clicked.connect(self.toggle_maximize)

        self.full_btn = QPushButton("動画全画面")
        self.full_btn.setToolTip("動画だけ全画面にする（Esc または F11 で戻る）")
        self.full_btn.clicked.connect(self.toggle_video_fullscreen)

        for b in (self.pause_btn, self.back10_btn, self.fwd10_btn,
                  self.repeat_btn, self.panel_toggle_btn, self.win_max_btn,
                  self.full_btn):
            b.setFixedHeight(28)
            b.setCursor(Qt.PointingHandCursor)

        ctrl_bar.addWidget(self.pause_btn)
        ctrl_bar.addWidget(self.back10_btn)
        ctrl_bar.addWidget(self.fwd10_btn)
        ctrl_bar.addWidget(self.repeat_btn)
        ctrl_bar.addWidget(self.contplay_btn)
        ctrl_bar.addWidget(self.speed_combo)
        ctrl_bar.addWidget(self.seek_slider, 1)
        ctrl_bar.addWidget(self.time_label)
        ctrl_bar.addWidget(self.panel_toggle_btn)
        ctrl_bar.addWidget(self.win_max_btn)
        ctrl_bar.addWidget(self.full_btn)

        # 左ペインを組み立てる（上バー / 動画 / 下操作バー / コメント投稿バー）
        # コメント投稿バー: 左パネル（動画側）の最下部。操作バーの下に
        # [コマンド] ＋ 入力欄（Enter で送信）＋ [送信] のスリムな1行を置く。
        self.comment_bar_widget = QWidget()
        self.comment_bar_widget.setObjectName("commentBar")
        cbar = QHBoxLayout(self.comment_bar_widget)
        cbar.setContentsMargins(0, 3, 0, 0)
        cbar.setSpacing(6)

        self.cmd_btn = QPushButton("コマンド")
        self.cmd_btn.setFixedHeight(28)
        self.cmd_btn.setCursor(Qt.PointingHandCursor)
        self.cmd_btn.setToolTip("コメントのコマンド（184 / 位置 / サイズ / 色）を選ぶ")
        self.cmd_btn.clicked.connect(self.toggle_command_panel)

        self.cmd_summary_lbl = QLabel("")
        self.cmd_summary_lbl.setObjectName("cmdSummary")
        self.cmd_summary_lbl.setMaximumWidth(170)
        self.cmd_summary_lbl.setStyleSheet("font-size: 11px;")
        self.cmd_summary_lbl.setToolTip("選択中のコマンド")

        self.comment_input = QLineEdit()
        self.comment_input.setPlaceholderText("コメントを入力...（Enter で送信）")
        self.comment_input.setFixedHeight(28)
        self.comment_input.returnPressed.connect(self.send_comment)

        self.comment_status_lbl = QLabel("")
        self.comment_status_lbl.setStyleSheet("font-size: 11px;")
        self.comment_status_lbl.setMaximumWidth(220)
        self.comment_status_lbl.setVisible(False)

        self.comment_send_btn = QPushButton("送信")
        self.comment_send_btn.setFixedSize(64, 28)
        self.comment_send_btn.setCursor(Qt.PointingHandCursor)
        self.comment_send_btn.clicked.connect(self.send_comment)

        cbar.addWidget(self.cmd_btn)
        cbar.addWidget(self.cmd_summary_lbl)
        cbar.addWidget(self.comment_input, 1)
        cbar.addWidget(self.comment_status_lbl)
        cbar.addWidget(self.comment_send_btn)

        # コマンドのポップアップ（普段は閉じている）
        self.cmd_panel = CommentCommandPanel(self)
        self.cmd_panel.changed.connect(self._update_cmd_summary)
        self._comment_sending = False
        self._comment_status_token = 0
        self.current_detail = None
        self._update_cmd_summary()

        video_lay.addWidget(self.top_bar_widget)
        video_lay.addWidget(self.video_container, 1)
        video_lay.addWidget(self.ctrl_bar_widget)
        video_lay.addWidget(self.comment_bar_widget)

        # 右ペイン（分離対象のパネル）
        self.panel = SidePanelWidget()
        self.panel.setMinimumWidth(300)
        self.panel.play_requested.connect(self.load_video)
        # 一覧からの再生は連続再生用のキュー付きで受ける
        self.panel.play_queue_requested.connect(self.play_from_queue)
        self.panel.seek_requested.connect(self.seek_to)
        self.panel.detach_toggled.connect(self.set_panel_detached)
        self.panel.magnet_toggled.connect(self._on_magnet_toggled)
        self.panel.maximize_toggled.connect(self.toggle_maximize)
        # 音量スライダーは右パネル最上段（分離中もそのまま使える）
        self.panel.volume_changed.connect(self.change_volume)
        # コメント一覧の右クリック「NG に追加」（本体が設定に保存して再描画する）
        self.panel.ng_word_requested.connect(self.add_ng_word)
        self.panel.ng_user_requested.connect(self.add_ng_user)
        # パネル一番下の更新のお知らせ（新しい版のときだけ出る）
        self.panel.update_notice_btn.clicked.connect(self.on_update_notice_clicked)

        self.detached_win = DetachedPanelWindow()
        self.detached_win.closed_to_dock.connect(lambda: self.set_panel_detached(False))

        self.fs_overlay = ExitFsOverlay()
        self.fs_overlay.exit_requested.connect(self.exit_video_fullscreen)
        # 動画エリア左上のタイトルオーバーレイ（マウスオーバー中だけ）
        self.title_overlay = VideoTitleOverlay()
        self._overlay_title = ""

        self.splitter.addWidget(self.video_pane)
        self.splitter.addWidget(self.panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([840, 360])
        root.addWidget(self.splitter, 1)
        self._notice_hidden_by_fullscreen = False

        QShortcut(QKeySequence("Escape"), self, activated=self.exit_video_fullscreen)
        QShortcut(QKeySequence("F11"), self, activated=self.toggle_video_fullscreen)
        # スペースキーで再生 / 一時停止。QShortcut ではなくアプリ全体の
        # イベントフィルタで扱う（文字入力中のスペースを奪わず、ボタンに
        # フォーカスが残っていてもボタンを押してしまわないようにする）。
        _app = QApplication.instance()
        if _app is not None:
            _app.installEventFilter(self)

        # mpv 初期化
        # ytdl_hook（外部の yt-dlp(.exe) を起動する仕組み）は使わない。
        # 通常再生は nico_stream（Python 同梱の yt_dlp）で URL を解決してから
        # mpv に直接渡す。こうしないと yt-dlp.exe が無い EXE 配布先で
        # 再生が始まらない（一括読込再生だけが動く）状態になる。
        # hwdec は設定画面の値（未設定なら auto）を使う
        hwdec_mode = self.hwdec_mode
        mpv_kwargs = {
            "wid": str(int(self.video_container.winId())),
            "keep_open": "yes",
            "ytdl": False,
            "sub_auto": "no",
            "input_default_bindings": True,
            "input_vo_keyboard": True,
            "cache": "yes",
            "cache_on_disk": "no",
            "demuxer_max_bytes": nico_stream.STREAM_DEMUXER_MAX_BYTES,
            "demuxer_readahead_secs": nico_stream.STREAM_READAHEAD_SECS,
            "network_timeout": 30,
            "demuxer_lavf_o": "max_reload=1000",
            # HLS の自動再接続（stream-lavf-o）とキャッシュ秒数は、初期化
            # オプションではなく再生のたびに nico_stream.apply_to_player で
            # プロパティとして入れる。古い libmpv が知らない値でも起動全体を
            # 落とさずに済む（設定は nico_stream.STREAM_LAVF_RECONNECT）。
            "log_handler": self._on_mpv_log,
            # 上の log_handler には warn 以上だけを流す（info/debug は出さない）
            "loglevel": "warn",
            # 高解像度動画＋コメント再生の軽量化:
            #   hwdec=auto      … GPU デコード（Windows なら D3D11VA 等）を試す。
            #                     auto-safe より対応デコーダの幅が広く、実機で
            #                     auto-safe が no に落ちた環境でも GPU に乗りやすい。
            #   profile=fast    … mpv 推奨の軽量設定（描画の簡略化）。mpv 自身が
            #                     「profile=fast / hwdec=auto を試して」と出す警告に合わせる。
            #   vo / gpu-api    … 下の vo_kwargs（⚙ 設定の映像出力）で決める。
            #                     auto なら指定せず mpv に任せる。
            "hwdec": hwdec_mode,
            "profile": "fast",
        }
        # 映像出力方式（⚙ 設定の vo_mode）。実機で vo=gpu + gpu-api=d3d11 が
        # 1280x720@1.00fps に落ちたため、既定の auto では vo / gpu-api を
        # 指定せず mpv に任せる。gpu-d3d11 / gpu-opengl / direct3d を選ぶと
        # その組み合わせを渡す（切り分け用）。
        # vo は起動時オプションなので、変更はアプリ再起動後に反映される。
        mpv_kwargs.update(vo_kwargs(self.vo_mode))

        # 古い libmpv ビルドは profile=fast / gpu-api / vo を知らないことが
        # ある。初期化に失敗したら「新しいオプションから順に外して」再試行し、
        # どの段階で初期化できたかをログに残す（実機で起動できない事故を防ぐ）。
        self.player = create_mpv_player(mpv, mpv_kwargs)
        # HTTP/3 (QUIC) 起因で映像ストリームだけ切れるのを避けるため HTTP/2 を試す。
        # 対応していない libmpv ビルドでも落ちないように best-effort で設定する。
        try:
            self.player["curl-http-version"] = "2"
        except Exception:
            pass
        # 音量の初期値はパネルのスライダーを正とする（既定80）
        self.player.volume = self.panel.vol_slider.value()
        # 保存してあった再生速度をもう一度入れておく（前回の速度で始まる）
        try:
            self.player.speed = self.playback_speed
        except Exception as e:
            _log(f"[speed] 保存済み再生速度の初期適用に失敗: {e}")
        self._apply_mpv_ytdl_options()
        # 詳細ログが要求されていれば、mpv のログ要求を v まで上げる
        # （--verbose で起動しただけ／設定に保存してあった場合の両方）
        if self.mpv_verbose:
            self._trim_verbose_log()
            self._apply_mpv_loglevel()
            self._verbose_write(
                f"[verbose] 再生の詳細ログを有効にしました"
                f"（mpv loglevel=v / 保存先: {self._verbose_log_path()}）")

        @self.player.on_key_press("MBTN_LEFT")
        def _on_left_click():
            self._toggle_pause_debounced()

        @self.player.on_key_press("MBTN_LEFT_DBL")
        def _on_double_click():
            pass

        @self.player.property_observer("time-pos")
        def _obs_time_pos(_name, val):
            if val is not None:
                self.current_pos = float(val)

        @self.player.property_observer("duration")
        def _obs_duration(_name, val):
            if val is not None and val > 0:
                if getattr(self, "_concat_urls", None) \
                        and getattr(self, "_full_duration_sec", 0.0) > 0:
                    # 連結配信中、mpv の duration は「読み終わった
                    # フラグメントまでの長さ」として短く出る（mvhd の
                    # 尺は fragmented では無視される）。API 由来の
                    # 全体長より小さい値では上書きしない
                    self.duration_sec = max(self._full_duration_sec,
                                            float(val))
                else:
                    self.duration_sec = float(val)

        @self.player.property_observer("eof-reached")
        def _obs_eof(_name, val):
            # リピート再生中（loop-file=inf）は mpv が eof-reached を立てずに
            # 先頭へ戻るため、下の自動再接続には入らない。
            # このコールバックは libmpv のスレッドから来る。
            # QTimer.singleShot をここで張ってもイベントループが無く発火しないので、
            # メインスレッド側のスロットへシグナルで渡す。
            if val and self.current_url and not self._playing_local \
                    and not getattr(self, "_loading_video", False):
                pos = self.current_pos or 0.0
                if (self.duration_sec > 15
                        and 3.0 < pos < self.duration_sec - 5.0
                        and self._retry_count < 3):
                    self._retry_count += 1
                    print(f"[auto-resume] {pos:.1f}s で途中停止したため再接続するよ ({self._retry_count}/3)")
                    self.signals.resume_requested.emit(pos)
                elif (self._play_queue and self.duration_sec > 0 and pos > 0
                        and pos >= self.duration_sec - 5.0):
                    # 最後まで再生し切った。keep-open=yes のため自然終了では
                    # end-file（EOF）が来ないので、連続再生の次送りはこちらから
                    # 頼む（end-file 側と二重になってもスロット側で弾く）
                    self.signals.queue_next_requested.emit()

        @self.player.event_callback("end-file")
        def _obs_end_file(event):
            # 終了理由をログに残して、フリーズか停止かを切り分けられるようにする。
            # nico_verbose.log にも残るよう _contplay_log（_verbose_write 経由）で出す
            reason = _end_file_reason(event)
            natural = _is_natural_end(event, self.current_pos, self.duration_sec)
            self._contplay_log(
                f"[mpv:end-file] reason={reason} natural={natural} "
                f"pos={self.current_pos} duration={self.duration_sec}")
            # 自然な再生終了（最後まで再生し切った）のときだけ、連続再生の
            # 次送りをメインスレッドへ頼む。ここは libmpv のスレッドなので、
            # 進めるかどうかの判断と再生はメインスレッド側のスロットで行う
            if natural and not getattr(self, "_loading_video", False):
                self.signals.queue_next_requested.emit()

        @self.player.event_callback("file-loaded")
        def _obs_file_loaded(event):
            # このコールバックは libmpv のスレッドから来る。Qt のタイマーを
            # ここで張っても発火しないので、メインスレッドへシグナルで渡す。
            self.signals.playback_started.emit()

        # UI同期タイマー
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.sync_tick)
        self.timer.start(200)

        # 起動時ログイン状態チェック & テーマ適用 & 保存済みの文字サイズを適用
        self.apply_theme(self.config.get("theme", "light"))
        self.panel.set_comment_font_size(self.comment_font_size)
        QTimer.singleShot(800, self.refresh_login_status)
        # 起動後に 1 回だけ、新しいバージョンが出ていないかを静かに確認する
        # （設定でオフにできる。exe 版で「起動時に自動でアップデートする」が
        #  オンのときは、見つかった時点で確認なしに更新して再起動する）
        if bool(self.config.get("check_updates_on_startup", True)):
            QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))
        # 前回の一時キャッシュが残っていたら掃除する（24時間より古いものだけ）
        threading.Thread(target=self._cleanup_old_cache, daemon=True).start()

    def _on_cookie_added(self, cookie):
        domain = cookie.domain()
        if not nico_api.host_matches_domain(domain, "nicovideo.jp"):
            return
        name = bytes(cookie.name()).decode("utf-8", "ignore")
        value = bytes(cookie.value()).decode("utf-8", "ignore")
        exp = cookie.expirationDate().toSecsSinceEpoch() if cookie.expirationDate().isValid() else 0
        key = (domain, cookie.path(), name)
        self.captured_cookies[key] = {
            "domain": domain,
            "path": cookie.path(),
            "secure": cookie.isSecure(),
            "expires": exp,
            "name": name,
            "value": value,
        }

    def _apply_mpv_ytdl_options(self):
        """mpv の ytdl_hook 向けオプション（今は使っていないが保険として残す）

        Cookie は相対パスだとカレントディレクトリ次第で読めないため、
        nico_api.COOKIES_TXT_PATH（絶対パス）をそのまま渡す。
        """
        opts = "sub-langs=-all"
        if os.path.exists(nico_api.COOKIES_TXT_PATH):
            opts += f",cookies={nico_api.COOKIES_TXT_PATH}"
        try:
            self.player["ytdl-raw-options"] = opts
        except Exception as e:
            # Cookie パス等を含むので値は出さず、失敗だけ残す
            _log(f"[mpv] ytdl-raw-options を設定できませんでした: {e}")

    def refresh_login_status(self):
        if self.captured_cookies:
            nico_api.save_netscape_cookies(list(self.captured_cookies.values()))
        self._apply_mpv_ytdl_options()

        def worker():
            st = nico_api.check_login_status()
            self.signals.login_checked.emit(st)

        threading.Thread(target=worker, daemon=True).start()

    def on_login_checked(self, status: str):
        # ログイン状態は ⚙ 設定ウィンドウに出す
        self._login_status = status
        if self.settings_dlg is not None:
            self.settings_dlg.update_account(status)

    def open_settings(self):
        """⚙ ボタン: 専用の設定ウィンドウを開く（既にあれば前面に出す）"""
        if self.settings_dlg is None:
            self.settings_dlg = SettingsDialog(self)
        self.settings_dlg.sync_from_host()
        self.settings_dlg.show()
        nico_titlebar.apply_dark_title_bar(
            self.settings_dlg, self._icon_theme == "dark")
        self.settings_dlg.raise_()
        self.settings_dlg.activateWindow()

    # --- アプリ内アップデート ---------------------------------------
    def set_check_updates_on_startup(self, enabled: bool):
        """設定の「起動時にアップデートを確認する」を保存する"""
        self.config["check_updates_on_startup"] = bool(enabled)
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)

    def set_auto_update_on_startup(self, enabled: bool):
        """設定の「起動時に自動でアップデートする」を保存する

        check_updates_on_startup がオフなら起動時の確認自体が走らないので、
        この設定がオンでも自動更新は起きない（設定画面でチェックを外せない）。
        """
        self.config["auto_update_on_startup"] = bool(enabled)
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)

    def check_for_updates(self, manual: bool = True):
        """GitHub Releases に新しいバージョンがあるか調べる（バックグラウンド）

        確認の進行と結果はすべて self.updater（UpdateChecker）が持ち、
        完了時は必ず checking_changed(False) が届く。
        """
        if not self.updater.check(manual=manual) and manual:
            QMessageBox.information(
                self, "アップデート確認",
                "現在、アップデートを確認しています。完了までお待ちください。",
            )

    def on_new_version_available(self, release, manual: bool):
        latest = release.get("version") or release.get("tag_name") or ""
        _log(f"[update] 新しいバージョン: v{latest} (現在 v{nico_api.CURRENT_VERSION})")
        # 右パネルの一番下に通知を出す（クリックで更新確認を開く）
        self._show_update_notice(latest)
        # 手動で「アップデートを確認」したときは詳細ダイアログを出す。
        # 起動時の自動確認では、exe 版で自動更新がオンのときだけ確認なしで
        # ダウンロード〜再起動まで進め、それ以外は通知だけにする。
        asset = self._pick_update_asset(release)
        action = nico_updater.startup_update_action(
            manual=bool(manual),
            frozen=nico_updater.is_frozen(),
            auto_enabled=bool(self.config.get("auto_update_on_startup", True)),
            asset=asset,
        )
        if action == nico_updater.STARTUP_ACTION_DIALOG:
            self.show_update_dialog(release)
            return
        if action == nico_updater.STARTUP_ACTION_AUTO:
            _log(f"[update] 起動時の自動アップデートを開始: v{latest}")
            self._start_self_update(release, asset=asset, auto=True)
            return
        # ソース版・自動更新オフ・配布 zip なし: 通知だけ出して何もしない
        _log("[update] 通知のみ（ソース版または自動更新オフ／配布 zip なし）")

    def on_up_to_date(self, manual: bool):
        self._hide_update_notice()
        if manual:
            QMessageBox.information(
                self, "アップデート確認",
                f"最新版です（v{nico_api.CURRENT_VERSION}）。",
            )

    def on_update_check_failed(self, message: str, manual: bool):
        # 非公開リポジトリ・リリース未作成・通信エラーのときは、
        # 起動時の自動確認なら静かにスキップする（ダイアログを出さない）
        _log(f"[update] 更新確認をスキップ: {message}")
        if manual:
            QMessageBox.information(self, "アップデート確認", message)

    def _show_update_notice(self, version: str):
        # 右パネルの一番下（Cursor のステータスバーのような控えめな表示）
        self.panel.show_update_notice(version)

    def _hide_update_notice(self):
        self.panel.hide_update_notice()

    def on_update_notice_clicked(self):
        """「アップデートがあります」を押したときの処理"""
        release = self.updater.latest_release
        if release:
            self.show_update_dialog(release)
        else:
            # 通知を出したあとに状態が変わっていたら、もう一度確認する
            self.check_for_updates(manual=True)

    def show_update_dialog(self, release: dict):
        """新バージョンの案内（バージョン・リリースノート・選択肢）を出す"""
        latest = release.get("version") or release.get("tag_name") or ""
        frozen = nico_updater.is_frozen()

        dlg = QDialog(self)
        dlg.setWindowTitle("アップデートのお知らせ")
        dlg.setMinimumWidth(560)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(8)

        head = QLabel(f"新しいバージョン v{latest} が利用可能です。")
        head.setStyleSheet("font-size: 15px; font-weight: bold;")
        lay.addWidget(head)
        lay.addWidget(QLabel(f"現在: v{nico_api.CURRENT_VERSION}   最新: v{latest}"))

        asset = self._pick_update_asset(release)
        if frozen and asset.get("url"):
            if asset.get("kind") == "update":
                how = "この更新は軽量版です（アプリ本体とガイドだけを差し替えます）。"
            else:
                how = "この更新はフル版です（同梱ライブラリごと入れ替えます）。"
            size = asset.get("size") or 0
            if size > 0:
                how += f"ダウンロードは約 {size / 1048576:.1f} MB です。"
            how_label = QLabel(how)
            how_label.setWordWrap(True)
            lay.addWidget(how_label)

        notes = QTextBrowser(dlg)
        notes.setPlainText(release.get("body") or "（リリースノートはありません）")
        notes.setFixedHeight(220)
        lay.addWidget(notes)

        if not frozen:
            note = QLabel(
                "現在は Python ソース版で起動しています。\n"
                "このままでは exe 用の更新を当てられないので、「git pull」で更新するか、"
                "GitHub Releases から exe 版を取得してください。"
            )
            note.setWordWrap(True)
            lay.addWidget(note)

        row = QHBoxLayout()
        row.addStretch(1)
        page_btn = QPushButton("リリースページを開く")
        page_btn.setCursor(Qt.PointingHandCursor)
        page_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(release.get("html_url") or nico_api.RELEASES_PAGE_URL))
        )
        row.addWidget(page_btn)

        if frozen:
            later_btn = QPushButton("あとで")
            later_btn.setCursor(Qt.PointingHandCursor)
            later_btn.clicked.connect(dlg.reject)
            now_btn = QPushButton("今すぐ更新して再起動")
            now_btn.setCursor(Qt.PointingHandCursor)
            now_btn.setDefault(True)

            def start_now():
                dlg.accept()
                self._start_self_update(release)

            now_btn.clicked.connect(start_now)
            row.addWidget(later_btn)
            row.addWidget(now_btn)
        else:
            close_btn = QPushButton("閉じる")
            close_btn.setCursor(Qt.PointingHandCursor)
            close_btn.clicked.connect(dlg.reject)
            row.addWidget(close_btn)

        lay.addLayout(row)
        nico_titlebar.apply_dark_title_bar(dlg, self._icon_theme == "dark")
        dlg.exec()

    def _pick_update_asset(self, release: dict) -> dict:
        """このリリースで使う zip（軽量更新 / フル版）を選ぶ"""
        try:
            local = nico_api.load_installed_runtime_compat()
        except Exception as e:
            # 安全側（フル版zip）に倒れるが、毎回フル版になる理由を残す
            _log(f"[update] 土台世代を読み取れませんでした"
                 f"（フル版zipで更新します）: {e}")
            local = ""
        return nico_updater.select_update_asset(release, local)

    def _start_self_update(self, release: dict, asset=None, auto: bool = False):
        """ダウンロード〜差し替えを始める

        asset を渡すと、その zip（軽量更新 / フル版）をそのまま使う。
        auto=True は起動時の自動アップデート（確認ダイアログなしでここへ来る）。
        終わると進捗ダイアログのままヘルパーを起動してアプリを終了し、
        新しい版が自動で立ち上がる（途中で確認のダイアログは挟まない）。
        """
        if not nico_updater.is_frozen():
            QMessageBox.information(
                self, "アップデート",
                "ソース版では自動更新を適用できません。「git pull」で更新するか、"
                "GitHub Releases から exe 版を取得してください。",
            )
            return
        if asset is None:
            asset = self._pick_update_asset(release)
        if not asset.get("url"):
            QMessageBox.warning(
                self, "アップデート",
                "リリースに配布用の zip が見つかりませんでした。\n"
                "GitHub のリリースページから手動でダウンロードしてください。",
            )
            return

        self._update_cancel = threading.Event()
        if auto:
            label = "起動時の自動アップデートをダウンロードしています…"
        elif asset.get("kind") == "update":
            label = "軽量アップデートをダウンロードしています…"
        else:
            label = "アップデートをダウンロードしています…"
        dlg = QProgressDialog(label, "キャンセル", 0, 100, self)
        dlg.setWindowTitle("アップデート")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setValue(0)
        dlg.canceled.connect(self._cancel_self_update)
        self._update_progress_dlg = dlg
        dlg.show()

        def worker():
            try:
                info = nico_updater.apply_update(
                    release, progress=self._report_update_progress, cancel=self._update_cancel,
                    asset=asset,
                )
            except nico_updater.UpdateCancelled:
                self.signals.update_failed.emit("__cancelled__")
            except Exception as e:
                self.signals.update_failed.emit(str(e))
            else:
                self.signals.update_ready.emit(info)

        threading.Thread(target=worker, daemon=True).start()

    def _cancel_self_update(self):
        if self._update_cancel is not None:
            self._update_cancel.set()
        dlg = self._update_progress_dlg
        if dlg is not None:
            dlg.setLabelText("中止しています…")
            btn = dlg.findChild(QPushButton)
            if btn is not None:
                btn.setEnabled(False)

    def _report_update_progress(self, done: int, total: int):
        """ワーカースレッドから進捗を GUI スレッドへ渡す"""
        if total and total > 0:
            pct = max(0, min(100, int(done * 100 / total)))
            msg = f"ダウンロード中… {done / 1048576:.1f} / {total / 1048576:.1f} MB"
        else:
            pct = -1
            msg = f"ダウンロード中… {done / 1048576:.1f} MB"
        self.signals.update_progress.emit(pct, msg)

    def on_update_progress(self, pct: int, msg: str):
        dlg = self._update_progress_dlg
        if dlg is None:
            return
        if pct < 0:
            if dlg.minimum() != 0 or dlg.maximum() != 0:
                dlg.setRange(0, 0)
        else:
            if dlg.maximum() != 100:
                dlg.setRange(0, 100)
            dlg.setValue(pct)
        dlg.setLabelText(msg)

    def on_update_ready(self, info: dict):
        """差し替えヘルパーを起動できた: このアプリを終了して更新を任せる"""
        self._update_cancel = None
        _log(f"[update] helper started: {info.get('script_path')}")
        dlg = self._update_progress_dlg
        if dlg is not None:
            dlg.setLabelText("更新を開始します…アプリを再起動します")
            dlg.setRange(0, 100)
            dlg.setValue(100)
            dlg.setCancelButton(None)
        # 一拍おいてから終了する（ヘルパーはこのプロセスの終了を待っている）。
        # QApplication.quit() だけだと closeEvent を通らず、一時キャッシュ
        # 削除や中継停止が行われないので、共通の終了処理を先に通す。
        QTimer.singleShot(1500, self._shutdown_for_update)

    def _shutdown_for_update(self):
        self._cleanup_for_exit()
        QApplication.quit()

    def on_update_failed(self, message: str):
        self._update_cancel = None
        dlg = self._update_progress_dlg
        self._update_progress_dlg = None
        if dlg is not None:
            dlg.close()
        if message == "__cancelled__":
            _log("[update] ユーザーがアップデートを中止した")
            self.updater.set_status("アップデートを中止しました。")
            return
        _log(f"[update] 失敗: {message}")
        self.updater.set_status("アップデートに失敗しました。")
        QMessageBox.warning(
            self, "アップデート",
            f"アップデートを適用できませんでした。\n{message}\n\n"
            "GitHub のリリースページから手動で更新することもできます。",
        )


    # --- コメント文字サイズ ---
    @property
    def danmaku_scale(self) -> float:
        """nico_config.json の danmaku_scale（弾幕の文字サイズ倍率）を安全に読む"""
        raw = self.config.get("danmaku_scale", 1.0)
        try:
            val = float(raw)
        except (TypeError, ValueError):
            val = 1.0
        # 昔の形式で「100」のようなパーセントが入っていた場合も受け付ける
        if val > 3.0:
            val = val / 100.0
        return max(0.5, min(2.0, val))

    def set_comment_font_size(self, pt: int):
        """パネルのコメント欄の文字サイズを即反映して設定に保存する"""
        try:
            pt = int(pt)
        except (TypeError, ValueError):
            return
        pt = max(10, min(24, pt))
        self.comment_font_size = pt
        self.panel.set_comment_font_size(pt)
        self.config["comment_font_size"] = pt
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)

    def set_danmaku_scale(self, percent: int):
        """動画上の弾幕サイズ（%）を保存し、再生中の動画へも即反映する"""
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            return
        percent = max(50, min(200, percent))
        self.config["danmaku_scale"] = round(percent / 100.0, 2)
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._regenerate_danmaku()

    def _regenerate_danmaku(self):
        """今のコメントで ASS を作り直し、再生中の動画へもすぐ反映する

        NG（共有 NG・NGワード・NGユーザーID）で隠すコメントはここで外すので、
        NG を追加・変更したときも弾幕だけが先に消え残ることがない。
        """
        comments = self._visible_comments_or_notify()
        path = self._play_ass_path
        if not path or not self.current_comments:
            # まだ何も読み込んでいない（弾幕を作る元がない）
            return
        # NG で全部隠れたときは「空の ASS」を書いて更新する
        # （ここで return すると、さっきまでの弾幕が画面に残ってしまう）
        tmp = path + ".tmp"
        try:
            nico_api.build_ass_file(comments, tmp, font_scale=self.danmaku_scale)
            os.replace(tmp, path)
        except Exception as e:
            _log(f"[danmaku] 弾幕の作り直しに失敗: {e}")
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
            return
        self._reload_sub_titles()

    def _reload_sub_titles(self):
        """mpv に ASS を読み直させる（sub-reload が使えなければ sub-files 再設定）

        最終手段まで失敗すると NG・サイズ変更が弾幕に反映されないままに
        なるので、ログと状態表示で知らせ、次回の作り直しで再試行する印
        （_danmaku_reload_pending）を残す。
        """
        for call in (
            lambda: self.player.command("sub-reload"),
            lambda: self.player.sub_reload(),
        ):
            try:
                call()
                self._danmaku_reload_pending = False
                return
            except Exception:
                continue
        try:
            self.player["sub-files"] = [self._play_ass_path]
            self.player.sub_visibility = self.danmaku_btn.isChecked()
            self.player.sid = 1
            self._danmaku_reload_pending = False
        except Exception as e:
            self._danmaku_reload_pending = True
            _log(f"[danmaku] 弾幕の読み直しに失敗（次回の作り直しで再試行）: {e}")
            _notify_comment_status(self, "弾幕の更新に失敗しました")

    # --- コメント NG（共有 NG レベル + 自分の NGワード / NGユーザーID）---
    def _ensure_ng_config(self):
        """NG の既定値（中・空のリスト）を nico_config.json に明示しておく"""
        settings = nico_ng.ng_settings_from_config(self.config)
        changed = False
        for key, value in ((nico_ng.CONFIG_LEVEL_KEY, settings["level"]),
                           (nico_ng.CONFIG_WORDS_KEY, settings["words"]),
                           (nico_ng.CONFIG_USER_IDS_KEY, settings["user_ids"])):
            if self.config.get(key) != value:
                self.config[key] = value
                changed = True
        if changed:
            if nico_api.save_config(self.config) is False:
                _notify_config_save_failed(self)

    def ng_settings(self) -> dict:
        """いまの NG 設定（レベル・NGワード・NGユーザーID）"""
        return nico_ng.ng_settings_from_config(self.config)

    def visible_comments(self, comments=None) -> list:
        """NG を通したあとのコメント一覧（comments を渡さなければ再生中）"""
        source = self.current_comments if comments is None else comments
        settings = self.ng_settings()
        return nico_ng.filter_comments(
            source or [], level=settings["level"],
            ng_words=settings["words"], ng_user_ids=settings["user_ids"])

    def _visible_comments_or_notify(self, comments=None) -> list:
        """NG 絞り込みを通したコメントを返す。失敗したら全件＋ログ＋状態表示

        絞り込みに失敗したまま無言で全件出すと、隠したはずのコメントが
        弾幕・一覧に出ていることに気づけない。失敗は必ず知らせ、
        次に成功したら表示を消す。
        """
        source = self.current_comments if comments is None else comments
        try:
            visible = self.visible_comments(source)
        except Exception as e:
            _log(f"[ng] NG絞り込みに失敗したため全件表示します: {e}")
            self._ng_filter_failed = True
            _notify_comment_status(
                self, "NG絞り込みに失敗したため全件表示中です")
            return list(source or [])
        if getattr(self, "_ng_filter_failed", False):
            self._ng_filter_failed = False
            _notify_comment_status(self, "", error=False)
        return visible

    def _apply_comment_filter(self):
        """NG 設定が変わったとき、コメント欄と弾幕の両方を今の設定で描き直す"""
        all_comments = self.current_comments or []
        visible = self._visible_comments_or_notify(all_comments)
        try:
            self.panel.set_comments(
                visible, hidden_count=len(all_comments) - len(visible))
        except Exception as e:
            _log(f"[ng] コメント一覧の反映に失敗: {e}")
        self._regenerate_danmaku()

    def _refresh_settings_ng(self):
        """設定窓が開いていたら、NG の一覧とレベルを最新にする"""
        dlg = getattr(self, "settings_dlg", None)
        refresh = getattr(dlg, "refresh_ng_lists", None)
        if callable(refresh):
            try:
                refresh()
            except Exception as e:
                _log(f"[ng] 設定画面のNG一覧リフレッシュに失敗: {e}")

    def set_shared_ng_level(self, level):
        """共有 NG（コメントスコアのしきい値）レベルを変えて即反映する"""
        level = nico_ng.normalize_shared_ng_level(level)
        self.config[nico_ng.CONFIG_LEVEL_KEY] = level
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._apply_comment_filter()

    def add_ng_word(self, word) -> bool:
        """NG ワードを 1 つ追加する（右クリックメニュー・設定画面の両方から）"""
        word = nico_ng.normalize_ng_word(word)
        if not word:
            return False
        words = nico_ng.normalize_ng_words(self.config.get(nico_ng.CONFIG_WORDS_KEY))
        if word.casefold() not in [w.casefold() for w in words]:
            words.append(word)
        self.config[nico_ng.CONFIG_WORDS_KEY] = words
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._apply_comment_filter()
        self._refresh_settings_ng()
        return True

    def remove_ng_word(self, word) -> bool:
        """NG ワードを 1 つ外す（設定画面の「削除」）"""
        target = nico_ng.normalize_ng_word(word).casefold()
        if not target:
            return False
        words = nico_ng.normalize_ng_words(self.config.get(nico_ng.CONFIG_WORDS_KEY))
        kept = [w for w in words if w.casefold() != target]
        if kept == words:
            return False
        self.config[nico_ng.CONFIG_WORDS_KEY] = kept
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._apply_comment_filter()
        self._refresh_settings_ng()
        return True

    def add_ng_user(self, user_id) -> bool:
        """NG ユーザーIDを 1 つ追加する（右クリック・設定画面の両方から）"""
        user_id = nico_ng.normalize_ng_user_ids([user_id])
        if not user_id:
            return False
        user_id = user_id[0]
        users = nico_ng.normalize_ng_user_ids(self.config.get(nico_ng.CONFIG_USER_IDS_KEY))
        if user_id not in users:
            users.append(user_id)
        self.config[nico_ng.CONFIG_USER_IDS_KEY] = users
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._apply_comment_filter()
        self._refresh_settings_ng()
        return True

    def remove_ng_user(self, user_id) -> bool:
        """NG ユーザーIDを 1 つ外す（設定画面の「削除」）"""
        users = nico_ng.normalize_ng_user_ids(self.config.get(nico_ng.CONFIG_USER_IDS_KEY))
        target = nico_ng._as_text(user_id)
        if not target:
            return False
        kept = [u for u in users if u != target]
        if kept == users:
            return False
        self.config[nico_ng.CONFIG_USER_IDS_KEY] = kept
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self._apply_comment_filter()
        self._refresh_settings_ng()
        return True

    def set_theme(self, theme: str):
        """テーマを指定して切替（設定にも保存し、設定ウィンドウにも反映）"""
        theme = "dark" if theme == "dark" else "light"
        self.config["theme"] = theme
        if nico_api.save_config(self.config) is False:
            _notify_config_save_failed(self)
        self.apply_theme(theme)

    def _ensure_web_profile(self):
        """WebEngine の永続プロファイルを遅延生成する（初回ログイン時）

        WebEngine（Chromium）の読み込みとプロファイル生成は重いので、
        ログイン画面を初めて開くときまで行わない。Cookie キャプチャの
        開始（cookieAdded の接続と既存 Cookie の読み込み）もここで行う。
        """
        if self.web_profile is not None:
            return self.web_profile
        _load_webengine()
        profile = QWebEngineProfile("nico_profile", self)
        profile.setPersistentStoragePath(nico_api.PROFILE_DIR)
        profile.setPersistentCookiesPolicy(
            QWebEngineProfile.ForcePersistentCookies)
        store = profile.cookieStore()
        store.cookieAdded.connect(self._on_cookie_added)
        store.loadAllCookies()
        self.web_profile = profile
        return profile

    def open_login_dialog(self):
        # exec() のネストイベントループと WebEngine の破棄が競合してアプリが落ちるため、
        # ダイアログは1つだけ作って使い回し、閉じるときは破棄せず隠すだけにする
        if self._login_dlg is None:
            self._login_dlg = LoginDialog(
                self._ensure_web_profile(), self.captured_cookies, self)
            self._login_dlg.cookies_updated.connect(self.refresh_login_status)
        self._login_dlg._closing_done = False
        self._login_dlg._saw_login_page = False
        if not nico_api.url_host_matches(
                self._login_dlg.web.url().toString(), "account.nicovideo.jp"):
            self._login_dlg.web.setUrl(QUrl("https://account.nicovideo.jp/login"))
        self._login_dlg.show()
        nico_titlebar.apply_dark_title_bar(
            self._login_dlg, self._icon_theme == "dark")
        self._login_dlg.raise_()
        self._login_dlg.activateWindow()

    # --- 窓分離・マグネット・最前面・最大化 ---
    def set_panel_detached(self, detach: bool):
        if detach == self.panel.is_detached:
            return
        if detach:
            self.panel.setParent(None)
            self.detached_win.setCentralWidget(self.panel)
            self.panel.set_detached_state(True)
            self._sync_detached_geometry()
            self.detached_win.setWindowTitle(APP_TITLE_RIGHT)
            self.detached_win.show()
            # 分離直後のタイトルバーも今のテーマに合わせる
            nico_titlebar.apply_dark_title_bar(
                self.detached_win, self._icon_theme == "dark")
            self.resize(max(640, self.width() - 360), self.height())
        else:
            self.detached_win.hide()
            self.panel.setParent(None)
            self.splitter.addWidget(self.panel)
            self.panel.set_detached_state(False)
            self.resize(self.width() + 360, self.height())
            self.splitter.setSizes([max(500, self.width() - 360), 360])
        # 分離中は左パネル（動画側）、合体に戻したらアプリ名へ
        self._apply_window_title()

    def _apply_window_title(self):
        """いまの合体／分離状態に合わせてタイトルバーを付け直す"""
        apply_window_title(self, bool(self.panel.is_detached))

    def _on_magnet_toggled(self, checked: bool):
        if checked and self.panel.is_detached:
            self._sync_detached_geometry()

    def _sync_detached_geometry(self):
        if not self.panel.is_detached or not self.panel.magnet_chk.isChecked():
            return
        g = self.geometry()
        self.detached_win.move(g.x() + g.width() + 8, g.y())
        self.detached_win.resize(self.detached_win.width(), g.height())

    def moveEvent(self, event):
        super().moveEvent(event)
        self._sync_detached_geometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_detached_geometry()

    def set_always_on_top(self, on_top: bool):
        self._on_top = bool(on_top)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self._on_top)
        self.show()
        self.detached_win.setWindowFlag(Qt.WindowStaysOnTopHint, self._on_top)
        if self.panel.is_detached:
            self.detached_win.show()
        # フラグ変更で設定ウィンドウが隠れることがあるので前面へ戻す
        if self.settings_dlg is not None and self.settings_dlg.isVisible():
            self.settings_dlg.show()
            self.settings_dlg.raise_()
            self.settings_dlg.activateWindow()
        # ウィンドウフラグの付け直しでタイトルバーが戻ることがあるので再度適用
        self._apply_title_bar_theme()

    def toggle_theme(self):
        cur = self.config.get("theme", "light")
        self.set_theme("dark" if cur == "light" else "light")

    def _apply_button_icons(self):
        """再生・シーク・リピート・URL 再生のアイコンをテーマ色で描き直す"""
        base = nico_icons.icon_color(self._icon_theme)
        accent = nico_icons.icon_color(self._icon_theme, accent=True)
        dim = DIM_ICON_COLOR
        try:
            self.play_btn.setIcon(nico_icons.make_icon(
                "url_play", base if self.play_btn.isEnabled() else dim, 18))
        except Exception:
            pass
        self.back10_btn.setIcon(nico_icons.make_icon("back10", base, 22))
        self.fwd10_btn.setIcon(nico_icons.make_icon("forward10", base, 22))
        self.repeat_btn.setIcon(nico_icons.make_icon(
            "repeat", accent if self.repeat_btn.isChecked() else base, 20))
        self.contplay_btn.setIcon(nico_icons.make_icon(
            "contplay", accent if self.contplay_btn.isChecked() else base, 20))
        self._sync_pause_button()

    def _apply_title_bar_theme(self):
        """Windows のタイトルバーもテーマに合わせる（他 OS では何もしない）"""
        dark = self._icon_theme == "dark"
        nico_titlebar.apply_to_windows(
            (self, self.detached_win, self.settings_dlg, self._login_dlg), dark)

    def _set_play_button_state(self, loading: bool, message: str = ""):
        """URL 隣の再生ボタンの読み込み中表示（アイコンは消さずに暗くする）"""
        self.play_btn.setEnabled(not loading)
        self.play_btn.setToolTip(message or "URL から読み込んで再生")
        color = DIM_ICON_COLOR if loading else nico_icons.icon_color(self._icon_theme)
        self.play_btn.setIcon(nico_icons.make_icon("url_play", color, 18))

    def apply_theme(self, theme: str):
        app = QApplication.instance()
        self.panel.set_theme_icon(theme)
        if theme == "dark":
            app.setStyleSheet("""
                QWidget { background-color: #1e1f22; color: #e6e6e6; }
                QLineEdit, QTextBrowser, QListWidget, QComboBox, QSpinBox, QScrollArea {
                    background-color: #2b2d31; color: #f2f3f5; border: 1px solid #3f4147; border-radius: 4px;
                }
                QGroupBox {
                    border: 1px solid #3f4147; border-radius: 6px; margin-top: 8px; padding-top: 6px;
                }
                QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #b5bac1; }
                QCheckBox { color: #e6e6e6; }
                QDialog { background-color: #1e1f22; }
                QListWidget::item:selected { background-color: #3a5a8c; color: #ffffff; }
                QPushButton {
                    background-color: #313338; color: #f2f3f5; border: 1px solid #4e5058;
                    border-radius: 4px; padding: 4px 8px;
                }
                QPushButton:hover { background-color: #404249; }
                QPushButton:pressed { background-color: #2a2c31; }
                QPushButton:checked { background-color: #3a5a8c; border-color: #5b84c4; }
                QPushButton:disabled { color: #7a7d85; border-color: #3a3c42; }
                QSlider::groove:horizontal { height: 4px; background: #3f4147; border-radius: 2px; }
                QSlider::sub-page:horizontal { background: #5b84c4; border-radius: 2px; }
                QSlider::handle:horizontal {
                    background: #e6e6e6; width: 12px; margin: -5px 0; border-radius: 6px;
                }
                QSplitter::handle { background-color: #3f4147; }
                QSplitter::handle:hover { background-color: #4e5058; }
                /* 右ペイン（分離される箱）は左の動画ペインと境界線で分ける */
                #sidePanel {
                    border-left: 1px solid #4e5058; border-radius: 0;
                    background-color: #202124;
                }
                #sidePanel[detached="true"] { border-left: none; }
                /* URL アドレスバー: 入力欄と URL 再生ボタンを 1 つの枠にまとめる
                   （下の再生/一時停止との押し間違いを防ぐ） */
                #urlBar {
                    background-color: #2b2d31; border: 1px solid #4e5058;
                    border-radius: 6px;
                }
                #urlBar QLineEdit {
                    background: transparent; border: none; padding: 0 4px;
                }
                #urlBar QPushButton {
                    border: none; background: transparent; padding: 0;
                }
                #urlBar QPushButton:hover { background-color: #404249; border-radius: 5px; }
                #urlBar QPushButton:disabled { background: transparent; }
                /* コメント投稿バーは操作バーと区切る1本線だけ引く */
                #commentBar { border-top: 1px solid #3f4147; padding-top: 2px; }
                #commentBar QLabel { color: #b5bac1; }
                QTabWidget::pane { border: 1px solid #3f4147; }
                QTabBar::tab { background-color: #2b2d31; color: #b5bac1; padding: 5px 8px; border: 1px solid #3f4147; }
                QTabBar::tab:selected { background-color: #383a40; color: #ffffff; border-bottom: 2px solid #5b84c4; }
            """)
        else:
            app.setStyleSheet("""
                QPushButton {
                    border: 1px solid #c8ccd2; border-radius: 4px;
                    background-color: #f7f8fa; padding: 4px 8px;
                }
                QPushButton:hover { background-color: #eceff3; }
                QPushButton:pressed { background-color: #e1e4e9; }
                QPushButton:checked { background-color: #d0e4ff; border: 1px solid #4a90e2; }
                QPushButton:disabled { color: #9aa0a6; }
                QSlider::groove:horizontal { height: 4px; background: #dcdfe4; border-radius: 2px; }
                QSlider::sub-page:horizontal { background: #4a90e2; border-radius: 2px; }
                QSlider::handle:horizontal {
                    background: #ffffff; border: 1px solid #9aa0a6; width: 12px; margin: -5px 0; border-radius: 6px;
                }
                QGroupBox {
                    border: 1px solid #d4d8de; border-radius: 6px; margin-top: 8px; padding-top: 6px;
                }
                QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #4a4f57; }
                QSplitter::handle { background-color: #dcdfe4; }
                QSplitter::handle:hover { background-color: #c2c8d0; }
                /* 右ペイン（分離される箱）は左の動画ペインと境界線で分ける */
                #sidePanel {
                    border-left: 1px solid #d4d8de; border-radius: 0;
                    background-color: #fbfcfd;
                }
                #sidePanel[detached="true"] { border-left: none; }
                /* URL アドレスバー: 入力欄と URL 再生ボタンを 1 つの枠にまとめる */
                #urlBar {
                    background-color: #ffffff; border: 1px solid #c8ccd2;
                    border-radius: 6px;
                }
                #urlBar QLineEdit {
                    background: transparent; border: none; padding: 0 4px;
                }
                #urlBar QPushButton {
                    border: none; background: transparent; padding: 0;
                }
                #urlBar QPushButton:hover { background-color: #eceff3; border-radius: 5px; }
                #urlBar QPushButton:disabled { background: transparent; }
                /* コメント投稿バーは操作バーと区切る1本線だけ引く */
                #commentBar { border-top: 1px solid #e1e4e9; padding-top: 2px; }
                #commentBar QLabel { color: #6b7280; }
            """)
        # QSS を貼り直すとウィジェットのフォントが初期化されることがあるので、
        # 設定中のコメント文字サイズを掛け直す（テーマ切替でサイズが戻らないように）
        self.panel.set_comment_font_size(self.comment_font_size)
        # アイコンの線色もテーマに追従させる（絵文字を使わないのでここで描き直す）
        self._icon_theme = theme
        self._apply_button_icons()
        self.cmd_panel.apply_theme(theme)
        self._apply_title_bar_theme()
        if self.settings_dlg is not None:
            self.settings_dlg.update_theme(theme)

    def toggle_maximize(self):
        if self.is_fullscreen_mode:
            self.exit_video_fullscreen()
            return
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def toggle_panel_visible(self, visible: bool):
        if not self.panel.is_detached:
            self.panel.setVisible(visible)

    def toggle_video_fullscreen(self):
        if self.is_fullscreen_mode:
            self.exit_video_fullscreen()
        else:
            self.is_fullscreen_mode = True
            self._was_maximized_before_fs = self.isMaximized()
            self.top_bar_widget.hide()
            self.ctrl_bar_widget.hide()
            self.comment_bar_widget.hide()
            # 動画全画面の邪魔にならないよう、更新の通知も隠す
            if self.panel.update_notice_row.isVisible():
                self.panel.update_notice_row.setVisible(False)
                self._notice_hidden_by_fullscreen = True
            if not self.panel.is_detached:
                self.panel.hide()
            self.centralWidget().layout().setContentsMargins(0, 0, 0, 0)
            self.showFullScreen()
            QTimer.singleShot(80, self._position_fs_overlay)

    def _position_fs_overlay(self):
        if not self.is_fullscreen_mode:
            return
        scr = self.screen().geometry()
        self.fs_overlay.move(scr.right() - self.fs_overlay.width() - 18, scr.top() + 18)
        self.fs_overlay.show()
        self.fs_overlay.raise_()

    def exit_video_fullscreen(self):
        if not self.is_fullscreen_mode:
            return
        self.is_fullscreen_mode = False
        self.fs_overlay.hide()
        self.centralWidget().layout().setContentsMargins(6, 6, 6, 6)
        self.top_bar_widget.show()
        self.ctrl_bar_widget.show()
        self.comment_bar_widget.show()
        if getattr(self, "_notice_hidden_by_fullscreen", False):
            self._notice_hidden_by_fullscreen = False
            self.panel.update_notice_row.setVisible(bool(self.panel.update_notice_btn.text()))
        if not self.panel.is_detached:
            self.panel.setVisible(self.panel_toggle_btn.isChecked())
        if self._was_maximized_before_fs:
            self.showMaximized()
        else:
            self.showNormal()

    # --- 動画読込・再生・保存 ---
    def load_video(self, target: str):
        url = nico_api.normalize_url(target)
        if not url:
            return
        # キュー経由（連続再生の次送り／一覧からの再生）でない読み込みでは
        # 前のキューを破棄する（関係ない動画が終わっても次送りしないため）
        if not self._queue_hop:
            self._play_queue = []
            self._play_queue_index = -1
        self._queue_hop = False
        # 世代を進める。詳細取得・ASS生成・失敗通知はこのトークンで
        # 古い読込の結果かどうかを判定する（A→B→A でも古い A を拾わない）
        self._load_token += 1
        token = self._load_token
        self._resume_seek_token += 1
        if not self._loading_video:
            # 読込失敗時に「URLだけ新動画・再生は旧動画」という不整合を
            # 残さないよう、読込開始前の状態を控えておく。連続で切り替えた
            # 場合は、最初に再生していた動画の状態を保持し続ける
            self._load_prev_state = {
                "current_url": self.current_url,
                "url_input": self.url_input.text(),
                "current_pos": self.current_pos,
                "duration_sec": self.duration_sec,
                "_full_duration_sec": self._full_duration_sec,
                "_concat_urls": getattr(self, "_concat_urls", None),
                "current_detail": getattr(self, "current_detail", None),
                "current_comments": self.current_comments,
                "_play_ass_path": self._play_ass_path,
                "_resolved_stream": self._resolved_stream,
                "_resolved_stream_at": self._resolved_stream_at,
                "_playing_local": self._playing_local,
            }
        self._loading_video = True
        self.url_input.setText(url)
        self.current_url = url
        # 旧動画の位置・尺・連結URL・詳細を新動画のものとして使わない。
        # 読込中はウォッチドッグ／EOF次送りも _loading_video で抑止する
        self.current_pos = None
        self.duration_sec = 0.0
        self._full_duration_sec = 0.0
        self._concat_urls = None
        self.current_detail = None
        self.current_comments = []
        # 前の動画で低 fps 用に付けた vf=fps=N を外す
        self._reset_low_fps_boost()
        # 準備中の「一括読込再生」があれば、その結果はもう古いので捨てる
        self._cache_token += 1
        # 準備中のストリーム解決（yt_dlp）も、この動画の結果はもう古いので捨てる
        self._stream_resolve_token += 1
        self._resolved_stream = None
        self._resolved_stream_at = 0.0
        self._pending_stream_start = 0.0
        # 新規読込時はフリーズ監視の基準をリセット
        self._last_tick_pos = None
        self._last_progress_time = time.monotonic()
        self._is_resuming = False
        self._desync_since = None
        self._avsync_retry_count = 0
        self._video_dry_since = None
        self._video_retry_count = 0
        self._audio_dry_since = None
        self._audio_retry_count = 0
        # 音声枯渇からの復帰を同じ位置で繰り返さないための記録
        self._audio_resume_at = 0.0
        self._audio_resume_pos = None
        self._video_eof_since = None
        self._video_eof_retry_count = 0
        self._video_eof_resume_at = 0.0
        self._video_eof_resume_pos = None
        self.play_btn.setEnabled(False)
        # 読み込み中はアイコンを暗くする（文字にするとアドレスバーからはみ出す）
        self._set_play_button_state(True, "動画を読み込み中...")
        self._apply_mpv_ytdl_options()
        # 復帰時に設定した start（開始位置）が残っていると通常再生が途中から
        # 始まってしまうので、新規読み込み時は必ずデフォルトに戻す
        self._set_player_start("none", "新規読み込み時のリセット")

        # ASS は世代ごとのファイルへ書く。遅れた旧ワーカーが新動画用の
        # ASS を上書きすることがない
        ass_path = os.path.join(BASE_DIR, f"_danmaku_temp_{token}.ass")

        def worker():
            try:
                detail, comments = nico_api.fetch_video_detail_and_comments(url)
                if token != self._load_token:
                    return
                # 弾幕（ASS）は NG を通したコメントだけで作る。
                # コメント一覧・NG の再適用で使えるよう、全件も一緒に返す
                settings = nico_ng.ng_settings_from_config(self.config)
                visible = nico_ng.filter_comments(
                    comments, level=settings["level"],
                    ng_words=settings["words"],
                    ng_user_ids=settings["user_ids"])
                nico_api.build_ass_file(visible, ass_path, font_scale=self.danmaku_scale)
                self.signals.video_loaded.emit(token, detail, url, ass_path, comments)
            except Exception as e:
                self.signals.video_load_failed.emit(token, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _load_token_ok(self, token) -> bool:
        return token == getattr(self, "_load_token", 0)

    def _cleanup_old_danmaku_ass(self, keep_path: str = ""):
        """世代別 ASS のうち、今使っていないものを掃除する"""
        keep = os.path.abspath(keep_path) if keep_path else ""
        current = getattr(self, "_load_token", 0)
        for path in glob.glob(os.path.join(BASE_DIR, "_danmaku_temp_*.ass")):
            if keep and os.path.abspath(path) == keep:
                continue
            # 現行世代（読込中）の ASS は、まだ反映前でも消さない
            stem = os.path.splitext(os.path.basename(path))[0]
            suffix = stem.rsplit("_", 1)[-1]
            if suffix.isdigit() and int(suffix) >= current:
                continue
            try:
                os.remove(path)
            except OSError:
                pass

    def on_video_load_failed(self, token: int, msg: str):
        if not self._load_token_ok(token):
            _log(f"[stream] 古い読込失敗を破棄 (token={token})")
            return
        self._loading_video = False
        # 読込開始前の再生状態へ戻す（旧動画が再生中ならそのまま続く）
        prev = self._load_prev_state or {}
        self._load_prev_state = None
        if prev:
            self.current_url = prev.get("current_url", "")
            self.url_input.setText(prev.get("url_input", self.current_url))
            self.current_pos = prev.get("current_pos")
            self.duration_sec = prev.get("duration_sec", 0.0)
            self._full_duration_sec = prev.get("_full_duration_sec", 0.0)
            self._concat_urls = prev.get("_concat_urls")
            self.current_detail = prev.get("current_detail")
            self.current_comments = prev.get("current_comments") or []
            self._play_ass_path = prev.get("_play_ass_path", self.ass_path)
            self._resolved_stream = prev.get("_resolved_stream")
            self._resolved_stream_at = prev.get("_resolved_stream_at", 0.0)
            self._playing_local = bool(prev.get("_playing_local", False))
            self._last_tick_pos = None
            self._last_progress_time = time.monotonic()
        self.on_error(msg)

    def _on_mpv_log(self, level, component, message):
        text = (message or "").strip()
        if not text:
            return
        if not getattr(self, "mpv_verbose", False):
            # 通常時は fatal/error/warn のみ。info 以下はノイズになるので捨てる
            if level not in ("fatal", "error", "warn"):
                return
            print(f"[mpv:{level}] {component}: {text}", flush=True)
            return
        # 詳細ログ時は v まで出すが、止まった原因の切り分けに要る行だけに絞る
        if not verbose_log_allowed(level, component, text):
            return
        if self._verbose_repeated(level, component, text):
            return
        self._verbose_write(f"[mpv:{level}] {component}: {text}")

    # --- 再生の詳細ログ（デバッグ） ---------------------------------
    def _initial_mpv_verbose(self) -> bool:
        """起動時に詳細ログを出すか（--verbose / 環境変数 / 保存済み設定）"""
        try:
            if CLI_VERBOSE_REQUESTED or verbose_requested(env=os.environ):
                return True
        except Exception:
            pass
        try:
            return bool(self.config.get("mpv_verbose_log", False))
        except Exception:
            return False

    def _mpv_loglevel_name(self) -> str:
        return "v" if getattr(self, "mpv_verbose", False) else "warn"

    def _apply_mpv_loglevel(self) -> bool:
        """mpv のログ要求レベルを切り替える（v ↔ warn）

        python-mpv は log_handler を付けたクライアントの
        request_log_messages で受け取るレベルを決める。1.0 系では公開名が
        set_loglevel()（中で同じ mpv_request_log_messages を呼ぶ）なので、
        新しい名前から順に試し、最後は loglevel プロパティでも入れる。
        どれか1つ通れば切り替えは即座に効く。
        """
        player = getattr(self, "player", None)
        if player is None:
            return False
        level = self._mpv_loglevel_name()
        for name in ("set_loglevel", "request_log_messages"):
            fn = getattr(player, name, None)
            if not callable(fn):
                continue
            try:
                fn(level)
                return True
            except Exception:
                continue
        try:
            player["loglevel"] = level
            return True
        except Exception as e:
            self._verbose_write(f"[verbose] mpv のログレベルを {level} にできませんでした: {e}")
            return False

    def set_mpv_verbose(self, enabled, persist: bool = True):
        """詳細ログの ON/OFF（⚙ のチェックから呼ばれる。その場で反映する）"""
        enabled = bool(enabled)
        self.mpv_verbose = enabled
        if persist:
            try:
                self.config["mpv_verbose_log"] = enabled
                if nico_api.save_config(self.config) is False:
                    _notify_config_save_failed(self)
            except Exception as e:
                _notify_config_save_failed(
                    self, f"[verbose] 設定を保存できませんでした: {e}")
        if enabled:
            self._trim_verbose_log()
        ok = self._apply_mpv_loglevel()
        # 次の tick で（間引かずに）すぐ1行出す
        self._verbose_tick_at = 0.0
        self._verbose_repeat.clear()
        state = "有効" if enabled else "無効"
        where = self._verbose_log_path() if enabled else ""
        line = f"[verbose] 再生の詳細ログを{state}にしました（mpv loglevel={self._mpv_loglevel_name()}"
        line += f" / 保存先: {where}）" if where else "）"
        if not ok:
            line += " ※mpv への反映に失敗しました（再起動すると反映されます）"
        self._verbose_write(line)
        return ok

    def _verbose_log_path(self) -> str:
        """詳細ログの保存先（アプリと同じフォルダ。書けなければ一時フォルダ）"""
        if getattr(self, "_verbose_file_path", ""):
            return self._verbose_file_path
        path = os.path.join(BASE_DIR, VERBOSE_LOG_FILENAME)
        try:
            with open(path, "a", encoding="utf-8"):
                pass
            self._verbose_file_path = path
            return path
        except Exception:
            path = os.path.join(tempfile.gettempdir(), VERBOSE_LOG_FILENAME)
            self._verbose_file_path = path
            return path

    def _trim_verbose_log(self):
        """前回のログが大きすぎたら .1 に退避する（際限なく太らせない）"""
        try:
            path = self._verbose_log_path()
            if path and os.path.exists(path) and os.path.getsize(path) > VERBOSE_LOG_MAX_BYTES:
                backup = path + ".1"
                try:
                    if os.path.exists(backup):
                        os.remove(backup)
                    os.replace(path, backup)
                except Exception:
                    # 退避できなくても追記は続ける（記録を失うよりよい）
                    pass
        except Exception:
            pass

    def _verbose_write(self, line: str):
        """詳細ログの1行を、ターミナルとファイルの両方に出す

        EXE をダブルクリックで起動すると標準出力が無いので、必ずファイルにも
        残す（設定画面のチェックから有効にしたときも同じ）。
        """
        text = str(line or "").rstrip()
        if not text:
            return
        stamp = time.strftime("%H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
        out = redact_log_secrets(f"{stamp} {text}")
        try:
            print(out, flush=True)
        except Exception:
            pass
        try:
            path = self._verbose_log_path()
            if path:
                with open(path, "a", encoding="utf-8") as f:
                    f.write(out + "\n")
        except Exception:
            pass

    def _verbose_repeated(self, level, component, text) -> bool:
        """同じ1行が続くときは2秒に1回へ間引く（大量のログで埋もれないように）"""
        now = time.monotonic()
        key = (level, component, text)
        store = getattr(self, "_verbose_repeat", None)
        if not isinstance(store, dict):
            store = {}
            self._verbose_repeat = store
        last, dropped = store.get(key, (0.0, 0))
        if now - last < 2.0:
            store[key] = (now, dropped + 1)
            return True
        if dropped:
            self._verbose_write(
                f"[mpv:{level}] {component}: （同じ内容のログを {dropped} 回省略）")
        store[key] = (now, 0)
        if len(store) > 500:
            store.clear()
        return False

    def _verbose_tick(self, pos, video_dur=None, audio_dur=None, avsync=None):
        """詳細ログ有効時、1秒に1回の状態1行（[diag:tick]）を出す

        映像だけ止まった瞬間に「位置は進んでいるか・キャッシュは残っているか・
        avsync が飛んでいるか・ドロップが増えているか」を前の行と比べられる。
        """
        if not getattr(self, "mpv_verbose", False):
            return
        now = time.monotonic()
        try:
            interval = float(getattr(self, "VERBOSE_TICK_INTERVAL", VERBOSE_TICK_INTERVAL))
        except (TypeError, ValueError):
            interval = VERBOSE_TICK_INTERVAL
        if now - getattr(self, "_verbose_tick_at", 0.0) < interval:
            return
        self._verbose_tick_at = now
        eof = self._mpv_raw("eof-reached")
        paused = self._mpv_raw("pause")
        idle = self._mpv_raw("core-idle")
        buffering = self._mpv_raw("cache-buffering-state")
        dropped = self._mpv_raw("vo-drop-frame-count")
        dec_dropped = self._mpv_raw("decoder-frame-drop-count")
        mistimed = self._mpv_raw("mistimed-frame-count")
        vf_fps = self._mpv_raw("estimated-vf-fps")
        cache_dur = self._mpv_raw("demuxer-cache-duration")
        line = (
            f"[diag:tick] pos={_fmt_tick_value(pos)} "
            f"v_cache={_fmt_tick_value(video_dur)} a_cache={_fmt_tick_value(audio_dur)} "
            f"avsync={_fmt_tick_value(avsync)} eof={_fmt_flag(eof)} "
            f"paused={_fmt_flag(paused)} idle={_fmt_flag(idle)} "
            f"buf={_fmt_tick_value(buffering, 1)} cache_dur={_fmt_tick_value(cache_dur)} "
            f"drop={dropped if dropped is not None else '--'} "
            f"dec_drop={dec_dropped if dec_dropped is not None else '--'} "
            f"mistimed={mistimed if mistimed is not None else '--'} "
            f"vf_fps={_fmt_tick_value(vf_fps)}"
        )
        self._verbose_write(line)

    # --- 低 fps 動画の弾幕対策（vf=fps=N） -----------------------------
    def _set_player_vf(self, value) -> bool:
        """mpv の vf を安全に書き換える（"" でフィルタ解除）

        再生中の vf 変更はフィルタをつなぎ直す。失敗しても再生は止めず、
        理由をログに残して False を返す。
        """
        try:
            setter = getattr(self.player, "_set_property", None)
            if callable(setter):
                setter("vf", value)
            else:
                self.player["vf"] = value
            return True
        except Exception as e:
            # python-mpv 以外の実装向け: コマンドでも試す（空ならフィルタ解除）
            try:
                if value:
                    self.player.command("vf", "set", value)
                else:
                    self.player.command("vf", "clr")
                return True
            except Exception as e2:
                _log(f"[mpv:fps] vf={value!r} を設定できませんでした: "
                     f"{e2}（最初の方式: {e}）")
                return False

    def _source_fps(self, diag: dict = None):
        """動画そのものの fps を返す（読めなければ None）

        estimated-vf-fps は vf 適用後の推定値なので、判定はコンテナが
        宣言する元の fps（container-fps）を優先する。
        """
        for name in ("container-fps", "estimated-vf-fps"):
            try:
                fps = float(self._mpv_prop(name))
            except (TypeError, ValueError):
                continue
            if fps > 0:
                return fps
        try:
            fps = float((diag or {}).get("fps"))
        except (TypeError, ValueError):
            return None
        return fps if fps > 0 else None

    def _apply_low_fps_boost(self, fps) -> bool:
        """低 fps 動画なら vf=fps=N を付ける（付けたら True）

        通常の 24〜60fps 動画では vf に一切触らない（ゼロコピーの GPU
        デコードをそのまま活かす）。同じ動画に二重適用もしない。
        """
        try:
            fps_val = float(fps)
        except (TypeError, ValueError):
            return False
        if not (0.0 < fps_val < self.LOW_FPS_THRESHOLD):
            return False
        if getattr(self, "_low_fps_boosted", False):
            return False
        vf = f"fps={self.LOW_FPS_BOOST}"
        if not self._set_player_vf(vf):
            return False
        self._low_fps_boosted = True
        print(f"[mpv:fps] 低fps動画 ({fps_val:.2f}fps) のため弾幕向けに vf={vf} を適用",
              flush=True)
        return True

    def _run_low_fps_check(self, token=None) -> bool:
        """再生開始後に fps を確かめ、低 fps 動画なら vf を適用する

        何度呼んでも安全（適用済み・通常 fps・古い動画向けの呼び出しは False）。
        """
        if token is not None and token != self._low_fps_token:
            return False
        if getattr(self, "_low_fps_boosted", False):
            return False
        try:
            diag = self.collect_playback_diag()
        except Exception as e:
            _log(f"[mpv:fps] 診断取得に失敗したため低fps対策をスキップ: {e}")
            diag = {}
        return self._apply_low_fps_boost(self._source_fps(diag))

    def _reset_low_fps_boost(self):
        """新しい動画を読み込むときに、前の動画で付けた fps フィルタを外す

        付けた覚えが無いときは vf に触らない（通常の動画では何もしない）。
        遅延チェックのトークンも進めて、前の動画向けのタイマーを無効にする。
        """
        self._low_fps_token += 1
        if not getattr(self, "_low_fps_boosted", False):
            return
        self._low_fps_boosted = False
        if self._set_player_vf(""):
            print("[mpv:fps] 次の動画のため vf（低fps動画用の fps）を解除", flush=True)

    # --- GPU（hwdec）の選択 -------------------------------------------
    def _load_hwdec_mode(self) -> str:
        """nico_config.json の hwdec を読み、知らない値なら既定の auto に戻す"""
        raw = (self.config or {}).get("hwdec", self.HWDEC_DEFAULT)
        mode = str(raw or "").strip().lower()
        return mode if mode in self.HWDEC_MODES else self.HWDEC_DEFAULT

    def set_hwdec(self, mode: str):
        """⚙ 設定のコンボから呼ばれる。設定を保存し、再生中の player にも反映する"""
        mode = str(mode or "").strip().lower()
        if mode not in self.HWDEC_MODES:
            print(f"[mpv:hwdec] 未対応のデコード方式: {mode}", flush=True)
            return
        self.hwdec_mode = mode
        try:
            self.config["hwdec"] = mode
            if nico_api.save_config(self.config) is False:
                _notify_config_save_failed(self)
        except Exception as e:
            _notify_config_save_failed(
                self, f"[mpv:hwdec] 設定を保存できませんでした: {e}")
        try:
            # hwdec は実行中に変えられる。デコーダは次に映像を開き直したとき
            # （再生開始・シーク）から切り替わる。player["hwdec"] は
            # options/hwdec を書くので、実効値のプロパティを直接書く。
            setter = getattr(self.player, "_set_property", None)
            if callable(setter):
                setter("hwdec", mode)
            else:
                self.player["hwdec"] = mode
            print(f"[mpv:hwdec] デコーダを hwdec={mode} に変更（次の再生・シークから反映）", flush=True)
        except Exception as e:
            _log(f"[mpv:hwdec] 再生中の変更に失敗（次回起動から適用）: {e}")
            _notify_comment_status(
                self, "デコーダの変更は次回起動から反映されます")

    def _load_vo_mode(self) -> str:
        """nico_config.json の vo_mode を読み、知らない値なら既定の auto に戻す"""
        raw = (self.config or {}).get("vo_mode", self.VO_DEFAULT)
        return normalize_vo_mode(raw)

    def set_vo_mode(self, mode: str):
        """⚙ 設定のコンボから呼ばれる。設定を保存する（反映は次回起動）

        vo は mpv の起動時オプションなので、再生中の player には反映できない。
        設定だけ保存し、再起動後に適用する。
        """
        mode = str(mode or "").strip().lower()
        if mode not in self.VO_MODES:
            print(f"[mpv:vo] 未対応の映像出力: {mode}", flush=True)
            return
        self.vo_mode = mode
        try:
            self.config["vo_mode"] = mode
            if nico_api.save_config(self.config) is False:
                _notify_config_save_failed(self)
        except Exception as e:
            _notify_config_save_failed(
                self, f"[mpv:vo] 設定を保存できませんでした: {e}")
        vo_detail = " ".join(f"{k}={v}" for k, v in vo_kwargs(mode).items()) or "vo 指定なし"
        print(f"[mpv:vo] 映像出力を {mode} に変更（{vo_detail} / 次回起動から反映）",
              flush=True)

    # --- GPU（hwdec）診断 ---------------------------------------------
    # 「本当に GPU で動いているのか」を、憶測ではなく mpv が実際に使っている
    # デコーダ（hwdec-current）と描画先（current-vo）で確かめる。
    # 1動画の再生開始につき1回だけ [mpv:diag] を1行出す。
    # さらに hwdec=no / codec=? になったときは、設定値・実際の値・読めなかった
    # プロパティとその例外を詳細行としてもう1行出す（実機の切り分け用）。
    def _mpv_prop(self, name, default=None):
        """mpv の「実際のプロパティ」（再生中の実効値）を安全に読む

        python-mpv の `player[name]` は **options/<name>（オプション）を読む**
        ので、再生中の実効値（current-vo / hwdec-current / video-params /
        video-codec）は取れない。オプションと同名の property は黙って
        オプション値を返すため（例: vo=gpu）、何も出ていないのに設定値が
        出ているように見える。実効値は `player._get_property(name)`（NODE
        形式）で読む。これは値が無いとき None を返すので、例外も起きにくい。

        読めなかったときは理由を self._mpv_prop_errors に残し、
        [mpv:diag] の詳細行に出す（実機の切り分け用）。
        """
        val = None
        err = ""
        getter = getattr(self.player, "_get_property", None)
        if callable(getter):
            try:
                val = getter(name)
            except Exception as e:
                err = _describe_exc(e)
        elif "/" not in name:
            # _get_property を持たない実装向け: 属性アクセス（python-mpv の
            # player.video_params 等）は実効値を読む
            try:
                val = getattr(self.player, name.replace("-", "_"))
            except Exception as e:
                err = _describe_exc(e)
        if val is None and not err:
            err = _PROP_EMPTY
        errors = getattr(self, "_mpv_prop_errors", None)
        if not isinstance(errors, dict):
            errors = {}
            self._mpv_prop_errors = errors
        errors[name] = err
        return default if val is None else val

    def _mpv_option(self, name, default=None):
        """mpv のオプション値（hwdec / gpu-api / vo の設定値）を読む

        python-mpv の `player[name]`（= options/<name>）を第一候補にし、
        `__getitem__` が無い／失敗する実装では `_get_property("options/<name>")`
        も試す。
        """
        try:
            val = self.player[name]
        except Exception:
            getter = getattr(self.player, "_get_property", None)
            if callable(getter):
                try:
                    val = getter(f"options/{name}")
                except Exception:
                    return default
            else:
                return default
        return default if val is None else val

    def _mpv_raw(self, name, default=None):
        """[diag:tick] 用に mpv の実効値を読む（読めなくても記録を汚さない）

        _mpv_prop は読めなかった名前を _mpv_prop_errors に残して [mpv:diag] の
        詳細行に出す。毎秒読む tick 用のプロパティ（eof-reached など）まで
        そこに混ぜると、切り分けの1行が読みにくくなるので分けてある。
        """
        getter = getattr(self.player, "_get_property", None)
        if callable(getter):
            try:
                val = getter(name)
                return default if val is None else val
            except Exception:
                return default
        if "/" not in name:
            try:
                val = getattr(self.player, name.replace("-", "_"))
                return default if val is None else val
            except Exception:
                return default
        return default

    def collect_playback_diag(self) -> dict:
        """今再生中の動画で実際に使われているデコーダ・描画の情報を集める"""
        params = self._mpv_prop("video-params") or {}
        if not isinstance(params, dict):
            params = {}
        # file-loaded 直後は一部のプロパティが空なので、複数の名前を順に試す
        codec = (self._mpv_prop("video-codec")
                 or self._mpv_prop("video-params/codec")
                 or params.get("codec") or "")
        width = self._mpv_prop("width") or self._mpv_prop("video-params/w") or params.get("w")
        height = self._mpv_prop("height") or self._mpv_prop("video-params/h") or params.get("h")
        fps = (self._mpv_prop("estimated-vf-fps")
               or self._mpv_prop("container-fps"))
        # vo は実際に使われている描画先（current-vo）だけを見る。
        # 以前のように `player["vo"]` を混ぜると、実効値が読めないときに
        # オプションの初期値 "gpu" を拾って「GPU で描画中」に見えてしまう。
        vo = _format_vo(self._mpv_prop("current-vo"))
        return {
            "vo": vo,
            # まだデコードが始まっていないときは空のまま返す（"no" と区別する）
            "hwdec": str(self._mpv_prop("hwdec-current") or ""),
            "codec": str(codec or ""),
            "width": width,
            "height": height,
            "fps": fps,
        }

    def format_playback_diag(self, diag: dict) -> str:
        """ターミナルに出す1行（vo / hwdec / codec / 解像度@fps）"""
        diag = diag or {}
        fps = diag.get("fps")
        try:
            fps_text = f"{float(fps):.2f}"
        except (TypeError, ValueError):
            fps_text = "?"
        w = _fmt_size(diag.get("width"))
        h = _fmt_size(diag.get("height"))
        size = f"{w}x{h}" if w and h else "?x?"
        return (
            f"vo={_format_vo(diag.get('vo')) or '?'} "
            f"hwdec={diag.get('hwdec') or '?'} "
            f"codec={diag.get('codec') or '?'} {size}@{fps_text}fps"
        )

    def describe_playback_diag(self, diag: dict) -> str:
        """⚙ 設定ウィンドウに出す短い日本語（GPU / ソフトウェア）"""
        if not diag:
            return "再生状態: 未再生"
        hw = diag.get("hwdec") or ""
        vo = _format_vo(diag.get("vo")) or "?"
        if hw and hw != "no":
            return f"再生状態: GPU デコード中（hwdec={hw} / vo={vo}）"
        if hw == "no":
            return f"再生状態: ソフトウェアデコード（hwdec=no / vo={vo}）"
        # 空（まだ決まっていない・読めない）を "no" と書かない
        return f"再生状態: デコーダを判別できません（vo={vo}）"

    def _diag_detail_line(self) -> str:
        """hwdec=no / codec=? のときに出す切り分け用の1行

        設定値（hwdec / gpu-api / vo）、実際に効いている値（hwdec-current /
        current-vo）、demuxer-via-network、そして読めなかったプロパティと例外を
        並べる。実機で「なぜソフトウェアデコードになったのか」をこれ1行で追える。
        """

        def opt(name):
            # 設定値（オプション）を読む。読めなければ「?」
            val = self._mpv_option(name)
            return str(val) if val not in (None, "") else "?"

        def actual(name):
            # 再生中の実効値を読む。読めなければ「?」
            val = self._mpv_prop(name)
            return str(val) if val not in (None, "") else "?"

        setting = (f"設定: hwdec={opt('hwdec')} gpu-api={opt('gpu-api')} "
                   f"vo={opt('vo')}")
        real = ("実際: hwdec-current="
                f"{actual('hwdec-current')} current-vo={actual('current-vo')}")
        net = f"demuxer-via-network={actual('demuxer-via-network')}"
        parts = [setting, real, net]
        errors = getattr(self, "_mpv_prop_errors", {}) or {}
        # 診断に効くプロパティだけを並べる（fps 系の空は省略）
        for name in ("video-params", "video-codec", "video-params/codec",
                     "width", "height", "container-fps"):
            err = errors.get(name)
            if err and err != _PROP_EMPTY:
                parts.append(f"読めない {name}={err}")
        m = sys.modules.get("mpv")
        if m is not None:
            dist = getattr(m, "__version__", "") or ""
            if dist:
                parts.append(f"python-mpv={dist}")
        return " / ".join(parts)

    def on_playback_started(self):
        """file-loaded のあと、デコーダが決まるまで少し待って1回だけ診断する

        file-loaded 直後は hwdec-current や video-params がまだ空のことが
        あるので、2秒後に読み、揃っていなければ5秒後に読み直す。回線が遅くて
        5秒でも codec / 解像度が読めないときは9秒後にもう一度だけ読む
        （出力はどの場合も1回だけ）。
        """
        self._diag_token += 1
        token = self._diag_token
        QTimer.singleShot(2000, lambda: self._run_playback_diag(token, False))
        QTimer.singleShot(5000, lambda: self._run_playback_diag(token, True))
        QTimer.singleShot(9000, lambda: self._run_playback_diag(token, True, True))
        # 低 fps 動画（1fps の静止画系など）の弾幕対策。fps は file-loaded
        # 直後だとまだ空のことがあるので、数回に分けて確かめる（適用は1回だけ）
        self._low_fps_token += 1
        low_fps_token = self._low_fps_token
        for delay in (500, 2000, 5000):
            QTimer.singleShot(
                delay, lambda t=low_fps_token: self._run_low_fps_check(t)
            )

    def _run_playback_diag(self, token: int, final: bool, last: bool = False):
        if token != self._diag_token or token == self._diag_printed_token:
            return
        try:
            diag = self.collect_playback_diag()
        except Exception as e:
            _log(f"[mpv:diag] 診断取得に失敗: {e}")
            return
        hw = diag.get("hwdec")
        # デコーダ・コーデック・解像度が揃うまでは出さない（"?" のままの行を
        # 出さないため）。9秒後の last だけは、揃わなくてもそのまま1回出す。
        if not last and not _diag_complete(diag):
            return
        self._diag_printed_token = token
        line = self.format_playback_diag(diag)
        print(f"[mpv:diag] {line}", flush=True)
        # hwdec=no や codec=? のときは、なぜそうなったかを1行添える
        if (hw in (None, "", "no") or not diag.get("codec")
                or not (diag.get("width") and diag.get("height"))):
            print(f"[mpv:diag] 詳細: {self._diag_detail_line()}", flush=True)
        if hw == "no":
            print(
                "[mpv:diag] GPU デコードは使われていない（hwdec=no）。"
                "GPU ドライバか libmpv の hwdec 対応、または ⚙ 設定の"
                "「再生（GPU）」のデコード方式（d3d11va / d3d11va-copy）を"
                "確認してください。",
                flush=True,
            )
        elif hw in (None, ""):
            # 読めていないだけのときは「ソフトウェアデコード」と断定しない
            print(
                "[mpv:diag] デコーダ（hwdec-current）がまだ読めていません。"
                "詳細行の「実際:」と「読めない」を確認してください。",
                flush=True,
            )
        self.playback_diag = diag
        self.playback_diag_text = self.describe_playback_diag(diag)
        if self.settings_dlg is not None:
            self.settings_dlg.update_playback_diag(
                self.playback_diag_text, self.format_playback_diag(diag)
            )

    def _on_resume_requested(self, sec: float):
        """メインスレッド上で自動復帰をスケジュールする（_obs_eof からシグナル経由で呼ばれる）"""
        QTimer.singleShot(200, lambda s=sec: self._resume_at(s))

    def _resume_at(self, sec: float):
        if not self.current_url or getattr(self, "_loading_video", False):
            return
        if self._playing_local:
            # ローカル一時キャッシュ再生中はストリーミングへ戻さない
            return
        try:
            sec = max(0.0, float(sec))
        except (TypeError, ValueError):
            return
        # 復帰処理中はウォッチドッグを止める（シーク中の時間停止を誤検知しない）
        self._is_resuming = True
        self._desync_since = None
        self._video_dry_since = None
        self._audio_dry_since = None
        self._video_eof_since = None
        # 解決済みの URL がまだ新しいうちはそれを使い回す（ニコ動の HLS URL には
        # 有効期限があるので、古い場合は取り直してから再生する）
        stream = self._resolved_stream
        age = None
        if stream is not None:
            age = time.monotonic() - self._resolved_stream_at
        if (stream is not None and age is not None
                and age <= nico_stream.STREAM_URL_TTL_SECONDS):
            # play() してから seek する方式だと、映像トラックだけ 0 秒から開かれて
            # シークバーだけ先に進む（A/V が別々に開かれる）ことがあるため、
            # mpv の start オプションで「最初からこの秒数で開く」ように指定する
            self._play_stream(stream, start=sec)
            self._start_resume_seek_worker(sec)
        else:
            if stream is not None:
                _log("[stream] 再生 URL の有効期限が切れたため取り直す")
            self._request_stream(self.current_url, start=sec, show_status=False)

    # --- 通常再生のストリーム解決（yt_dlp） ---------------------------
    # mpv の ytdl_hook（外部 yt-dlp.exe の起動）に頼らず、Python 同梱の
    # yt_dlp で再生 URL を取り出して mpv に渡す。extract_info は数秒かかる
    # ことがあるので、必ずバックグラウンドスレッドで実行する。
    def _set_stream_status(self, message: str):
        """読み込み状態を再生ボタンの表示で伝える（空文字で通常へ戻す）"""
        # 状態ログは表示更新の成否に巻き込まれないよう先に出す
        if message:
            _log(f"[stream] {message}")
        try:
            self._set_play_button_state(bool(message), message)
        except Exception as e:
            _log(f"[stream] 読み込み状態の表示更新に失敗: {e}")

    def _stream_token_ok(self, token) -> bool:
        """読み込み結果が最新の要求のものか（古い結果は捨てる）"""
        return nico_stream.is_latest(token, self._stream_resolve_token)

    def _request_stream(self, url: str, start: float = 0.0, show_status: bool = True):
        """yt_dlp で再生 URL を解決して再生する（バックグラウンド）"""
        self._stream_resolve_token += 1
        token = self._stream_resolve_token
        try:
            self._pending_stream_start = max(0.0, float(start or 0.0))
        except (TypeError, ValueError):
            self._pending_stream_start = 0.0
        if show_status:
            self._set_stream_status("動画を読み込み中...")

        cookiefile = nico_api.COOKIES_TXT_PATH

        def worker():
            try:
                stream = nico_stream.resolve_stream(
                    url, cookiefile=cookiefile, logger=YtdlLogger()
                )
            except Exception as e:
                err = e
                # yt_dlp で取れない会員限定・購入者限定動画は domand 直接解決を試す
                try:
                    stream = nico_stream.resolve_stream_domand(
                        url, cookiefile=cookiefile
                    )
                    _log(f"[stream] domand 直接解決で再生します（yt_dlp: {err}）")
                except Exception as e_domand:
                    _log(f"[stream] domand 直接解決でも駄目でした: {e_domand}")
                    # 最後に外部 yt-dlp(.exe) を試す
                    exe = nico_stream.find_external_ytdlp()
                    if not exe:
                        self.signals.stream_failed.emit(token, f"{err} / {e_domand}")
                        return
                    _log(f"[stream] yt-dlp で再試行: {err}")
                    try:
                        stream = nico_stream.resolve_stream_with_exe(
                            exe, url, cookiefile=cookiefile
                        )
                    except Exception as e2:
                        _log(f"[stream] yt-dlp でも解決できませんでした: {e2}")
                        self.signals.stream_failed.emit(token, f"{err} / {e_domand} / {e2}")
                        return
            _log(f"[stream] 解決OK {stream.summary()}")
            self.signals.stream_ready.emit(token, stream)

        threading.Thread(target=worker, daemon=True).start()

    def on_stream_ready(self, token: int, stream):
        """ストリーム解決完了（メインスレッド）→ mpv で再生開始"""
        if not self._stream_token_ok(token):
            _log(f"[stream] 古い読み込み結果を破棄 (token={token})")
            return
        self._resolved_stream = stream
        self._resolved_stream_at = time.monotonic()
        start = self._pending_stream_start
        self._play_stream(stream, start=start)
        if start > 0:
            self._start_resume_seek_worker(start)
        self._set_stream_status("")

    def on_stream_failed(self, token: int, message: str):
        """ストリーム解決失敗（メインスレッド）"""
        if not self._stream_token_ok(token):
            _log(f"[stream] 古い読み込み失敗を破棄 (token={token})")
            return
        resume = self._pending_stream_start > 0
        self._is_resuming = False
        self._set_stream_status("")
        if resume:
            # 自動復帰の再解決に失敗しただけなら、次のウォッチドッグに任せる
            _log(f"[stream] 再接続用の解決に失敗: {message}")
            self._last_progress_time = time.monotonic()
            return
        self.signals.error.emit(
            nico_stream.format_stream_error_message(message)
        )

    def _contplay_log(self, line: str):
        """連続再生の診断を詳細ログ（有効時）とコンソールに出す

        _log は print のみで nico_verbose.log には残らないため、
        _concat_log と同じく _verbose_write 経由で流す。
        """
        try:
            if getattr(self, "mpv_verbose", False):
                self._verbose_write(line)
                return
        except Exception:
            pass
        _log(line)

    def _concat_log(self, line: str):
        """連結シークの診断を詳細ログ（有効時）とコンソールに出す

        素の print だけだと nico_verbose.log には残らない（ファイルへ書くのは
        _verbose_write 経由の行だけ）ため、_proxy_log と同じ流し方をする。
        """
        try:
            if getattr(self, "mpv_verbose", False):
                self._verbose_write(line)
                return
        except Exception:
            pass
        _log(line)

    def _proxy_log(self, line: str):
        """HLS 中継のログを 詳細ログ（有効時）/ コンソールへ流す

        Cookie・署名トークンは中継側と ``redact_log_secrets`` の両方で伏せる。
        """
        text = redact_log_secrets(str(line or "").rstrip())
        if not text:
            return
        try:
            if getattr(self, "mpv_verbose", False):
                self._verbose_write(text)
                return
        except Exception:
            pass
        _log(text)

    def _ensure_hls_proxy(self):
        """ローカル HLS 中継を（まだ無ければ）起動して返す"""
        proxy = getattr(self, "_hls_proxy", None)
        if proxy is not None:
            return proxy
        try:
            proxy = nico_hls_proxy.HlsProxy(log=self._proxy_log)
        except Exception as e:
            self._proxy_log(f"[hls-proxy] 起動できませんでした（直接再生にフォールバック）: {e}")
            return None
        self._hls_proxy = proxy
        return proxy

    def _close_hls_proxy(self):
        """ローカル HLS 中継を止める（終了時）"""
        proxy = getattr(self, "_hls_proxy", None)
        self._hls_proxy = None
        if proxy is None:
            return
        try:
            proxy.close()
        except Exception:
            pass

    def _proxied_stream(self, stream):
        """HLS ストリームをローカル中継経由の StreamInfo に差し替える

        mpv に domand の .m3u8 を直接渡すと、``stream-lavf-o`` の再接続設定が
        無視され、特定の位置で映像だけ ``eof`` になって打ち切られる。中継を
        挟んで上流 URL・ヘッダを預けることで、セグメント取得のリトライと
        Cookie / 署名トークンの隔離を行う。

        HLS でない・中継を起動できない・登録に失敗したときは ``None``
        （呼び出し側は従来どおり上流 URL を直接再生する）。
        """
        try:
            video_url = getattr(stream, "video_url", "") or ""
        except Exception:
            video_url = ""
        if not nico_hls_proxy.is_hls_url(video_url):
            return None
        proxy = self._ensure_hls_proxy()
        if proxy is None:
            return None
        try:
            local = proxy.register_stream(
                video_url,
                getattr(stream, "audio_url", None),
                http_headers=getattr(stream, "http_headers", None),
                cookies=getattr(stream, "cookies", None),
                title=getattr(stream, "title", ""),
            )
        except Exception as e:
            self._proxy_log(f"[hls-proxy] 中継の登録に失敗したため直接再生します: {e}")
            return None
        # mpv にはローカル URL だけを渡す（上流のヘッダ・Cookie は中継が付ける）。
        # 渡すのはプレイリストではなく、中継が init + 全セグメントを復号して
        # 連結した1本の MP4 ストリーム（HLS デマルチプレクサ経由だと特定の
        # セグメント境界から先が読めなくなる問題があるため）。連結 URL が
        # 無い場合は従来のプレイリスト URL にフォールバックする。
        return nico_stream.StreamInfo(
            video_url=getattr(local, "video_stream_url", None) or local.video_url,
            audio_url=getattr(local, "audio_stream_url", None) or local.audio_url,
            http_headers={},
            cookies=None,
            title=getattr(stream, "title", "") or "",
        )

    def _set_player_start(self, value, context: str, log_fn=None) -> bool:
        """mpv の start（開始位置）を設定する。失敗しても再生は止めず記録する

        start の設定・リセットが無言で失敗すると「途中から始まる／頭から
        始まる」理由が追えなくなるため、失敗は必ずログに残す。
        """
        try:
            self.player["start"] = value
            return True
        except Exception as e:
            (log_fn or _log)(
                f"[mpv] start={value!r} を設定できませんでした（{context}）: {e}")
            return False

    def _select_danmaku_sid(self, context: str) -> bool:
        """弾幕の字幕トラック（sid=1）を選ぶ。失敗しても再生は止めず記録する"""
        try:
            self.player.sid = 1
            return True
        except Exception as e:
            _log(f"[danmaku] 字幕トラックの選択に失敗（{context}）: {e}")
            return False

    def _play_stream(self, stream, start: float = 0.0):
        """StreamInfo を mpv に渡して再生する

        HLS（.m3u8）はローカル中継（nico_hls_proxy）を経由させる。中継が
        使えないときは上流 URL をそのまま再生する（従来の挙動）。
        """
        source = stream
        proxy_hook = getattr(self, "_proxied_stream", None)
        if callable(proxy_hook):
            try:
                proxied = proxy_hook(stream)
            except Exception as e:
                _log(f"[hls-proxy] 中継の準備に失敗したため直接再生します: {e}")
                proxied = None
            if proxied is not None:
                source = proxied
        # 連結配信で再生する場合は URL を覚えておく（キャッシュ範囲外への
        # シークを「その位置から連結し直す再生」で実現するため）
        source_video = getattr(source, "video_url", "") or ""
        if "/stream/" in source_video:
            self._concat_urls = (
                source_video, getattr(source, "audio_url", None) or None)
            self._concat_log("[concat-seek] 連結シークを有効化した")
        else:
            self._concat_urls = None
        nico_stream.apply_to_player(self.player, source, log=_log)
        self._set_player_start(
            f"{start:.2f}" if start > 0 else "none", "再生開始位置")
        self.player.play(source.video_url)
        self.player.pause = False

        if start <= 0:
            self._select_embedded_sub()

    def _playback_generation(self):
        """再生世代の組（読込世代, ストリーム解決世代, 復帰世代, URL）"""
        return (getattr(self, "_load_token", 0),
                getattr(self, "_stream_resolve_token", 0),
                getattr(self, "_resume_seek_token", 0),
                getattr(self, "current_url", ""))

    def _wait_until_playing_current(self, generation, timeout: float = 20.0) -> bool:
        """再生開始を待つ。待機中に動画／世代が変わったら False で打ち切る"""
        deadline = time.monotonic() + timeout
        while True:
            if generation != self._playback_generation():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                self.player.wait_until_playing(timeout=min(0.5, remaining))
                return generation == self._playback_generation()
            except Exception:
                # wait_until_playing はタイムアウトでも例外になる実装がある。
                # 世代が変わっていなければ、期限まで短く刻んで待ち直す
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)

    def _select_embedded_sub(self):
        """読み込んだ ASS 弾幕の字幕トラックを選ぶ（待機は別スレッド）"""
        generation = self._playback_generation()

        def select_sub():
            try:
                if self._wait_until_playing_current(generation):
                    self._select_danmaku_sid("再生開始後")
            except Exception as e:
                _log(f"[danmaku] 再生開始後の字幕選択に失敗: {e}")

        threading.Thread(target=select_sub, daemon=True).start()

    def _start_resume_seek_worker(self, sec: float):
        """自動復帰時: 再生開始（または目的の秒数へのシーク）後に監視を再開する"""
        self._resume_seek_token += 1
        generation = self._playback_generation()

        def seek_worker():
            stage = "再生開始待ち"
            try:
                if not self._wait_until_playing_current(generation):
                    return
                stage = "字幕（弾幕）選択"
                self._select_danmaku_sid("復帰時")
                # start 指定が効いていれば time_pos はほぼ sec になっている。
                # 効いていない / 大きくずれている場合だけ保険でシークする
                cur = None
                try:
                    cur = self.player.time_pos
                except Exception:
                    cur = None
                try:
                    cur_f = float(cur) if cur is not None else None
                except (TypeError, ValueError):
                    cur_f = None
                if generation != self._playback_generation():
                    return
                if cur_f is None or abs(cur_f - sec) > 5.0:
                    stage = "復帰シーク"
                    print(f"[resume-seek-fallback] pos={cur_f} target={sec:.1f}s", flush=True)
                    self.player.seek(sec, reference="absolute")
            except Exception as e:
                _log(f"[resume-seek] {stage}に失敗: {e}")
            finally:
                # 世代が変わっていたら、新動画側の状態には触らない
                if generation == self._playback_generation():
                    # start を戻さないと次の通常再生もその秒数から始まってしまう
                    self._set_player_start("none", "復帰後のリセット")
                    # シーク完了（または失敗）で監視を再開する
                    self._is_resuming = False
                    self._last_progress_time = time.monotonic()

        threading.Thread(target=seek_worker, daemon=True).start()

    def _set_playback_title(self, title: str):
        """再生中の動画タイトルを覚えて、タイトルバーを状態に合わせて付け直す

        動画名はタイトルバーには入れず、動画左上のオーバーレイと
        コメントタブ上部（SidePanelWidget.set_now_playing_title）で見せる。
        分離中でもタイトルバーはパネル名のまま（左パネル）になる。
        """
        self._overlay_title = str(title or "").strip()
        self._apply_window_title()

    def on_video_loaded(self, token: int, detail: dict, url: str, ass_path: str, comments: list):
        if not self._load_token_ok(token):
            # 読み込み中に別の動画へ切り替わっていたら、この結果は捨てる
            # （同じ動画への再読込でも、古い世代の結果は受け付けない）
            _log(f"[stream] 古い読込結果を破棄 (token={token}): {url}")
            self._cleanup_old_danmaku_ass(self._play_ass_path)
            return
        self._loading_video = False
        self._load_prev_state = None
        self.ass_path = ass_path
        self._cleanup_old_danmaku_ass(ass_path)
        self.play_btn.setEnabled(True)
        self._set_play_button_state(False)
        self._set_playback_title(detail.get("title", ""))
        # ストリーミング再生へ戻ったので、前の一時キャッシュは手放す
        self._playing_local = False
        self._play_ass_path = ass_path
        self.current_comments = comments or []
        self.current_detail = detail
        # ローカル視聴履歴にも投稿者（名前・ID・アイコン）付きで残す。
        # ログインしていなくても履歴タブに出せるようにするため。
        try:
            nico_api.record_watch_history(detail)
        except Exception as e:
            _log(f"[history] ローカル履歴の記録に失敗: {e}")
        self._release_temp_cache(2.0)

        self.panel.set_video_detail(detail)
        # コメント一覧は NG を通した分だけ出す（弾幕側とは別におさらい）
        # 絞り込み失敗時は全件表示になるが、ログと状態表示で知らせる
        visible = self._visible_comments_or_notify(comments)
        self.panel.set_comments(
            visible, hidden_count=len(comments or []) - len(visible))
        self.panel.switch_to_comment_tab()

        self.current_pos = None
        self._retry_count = 0
        self._avsync_retry_count = 0
        self._video_dry_since = None
        self._video_retry_count = 0
        self._audio_dry_since = None
        self._audio_retry_count = 0
        # 音声枯渇からの復帰を同じ位置で繰り返さないための記録
        self._audio_resume_at = 0.0
        self._audio_resume_pos = None
        self._video_eof_since = None
        self._video_eof_retry_count = 0
        self._video_eof_resume_at = 0.0
        self._video_eof_resume_pos = None
        self._last_tick_pos = None
        self._last_progress_time = time.monotonic()
        self._is_resuming = False
        self._desync_since = None
        self.duration_sec = float(detail.get("duration") or 0.0)
        self._full_duration_sec = self.duration_sec
        if self.duration_sec > 0:
            dm, ds = divmod(int(self.duration_sec), 60)
            self.time_label.setText(f"00:00 / {dm:02d}:{ds:02d}")

        # 前回の復帰処理で設定した start が残っていないようにリセットする
        self._set_player_start("none", "読み込み完了時のリセット")
        self.player["sub-files"] = [ass_path]
        self.player.sub_visibility = self.danmaku_btn.isChecked()
        # 再生 URL は yt_dlp（Python ライブラリ）で解決する（バックグラウンド）
        self._request_stream(url, start=0.0)

    def on_error(self, msg: str):
        self.play_btn.setEnabled(True)
        self._set_play_button_state(False)
        if self._downloading:
            self._set_downloading(False)
        if not self._cache_busy:
            self.cache_play_btn.setEnabled(True)
            self.cache_play_btn.setText("一括読込再生")
        QMessageBox.warning(self, "エラー", msg)

    def _set_downloading(self, downloading: bool):
        """上部バーの「⬇ 動画を保存」を保存中 / 通常に切り替える"""
        self._downloading = downloading
        if downloading:
            self.save_btn.setEnabled(False)
            self.save_btn.setText("…")
            self.save_btn.setToolTip("保存中です（完了すると通知します）")
        else:
            self.save_btn.setEnabled(True)
            self.save_btn.setText("⬇")
            self.save_btn.setToolTip("動画を保存 (MP4)")

    def download_video(self):
        if self._downloading:
            return
        url = nico_api.normalize_url(self.url_input.text()) or self.current_url
        if not url:
            return
        ffmpeg_path = _find_ffmpeg()
        if not ffmpeg_path:
            self.signals.error.emit(FFMPEG_MISSING_MSG)
            return
        os.makedirs(nico_api.DOWNLOAD_DIR, exist_ok=True)
        self._set_downloading(True)

        def worker():
            try:
                opts = {
                    "outtmpl": os.path.join(nico_api.DOWNLOAD_DIR, "%(title)s [%(id)s].%(ext)s"),
                    "format": "bestvideo+bestaudio/best",
                    "merge_output_format": "mp4",
                    "quiet": True,
                }
                opts["ffmpeg_location"] = ffmpeg_path
                if os.path.exists(nico_api.COOKIES_TXT_PATH):
                    opts["cookiefile"] = nico_api.COOKIES_TXT_PATH
                import yt_dlp
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
                self.signals.download_done.emit(nico_api.DOWNLOAD_DIR)
            except Exception as e:
                self.signals.error.emit(f"保存エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def on_download_done(self, save_dir: str):
        self._set_downloading(False)
        QMessageBox.information(self, "保存完了", f"動画を保存しました。\n{save_dir}")

    # --- 一括読込再生（ローカル一時キャッシュ再生） ---
    def _cleanup_old_cache(self):
        """24時間以上前の一時キャッシュを起動時に掃除する"""
        try:
            if not os.path.isdir(self.cache_dir):
                return
            now = time.time()
            for path in glob.glob(os.path.join(self.cache_dir, "*")):
                try:
                    # bin ディレクトリ（ffmpeg.exe 置き場）は消さない
                    if not os.path.isfile(path):
                        continue
                    if now - os.path.getmtime(path) > 86400:
                        os.remove(path)
                except Exception:
                    pass
        except Exception:
            pass

    def _schedule_delete(self, path: str, delay: float = 2.0):
        """mpv がファイルを掴んでいる間は消せないので、切り替え後に少し待ってから消す"""
        if not path:
            return

        def worker():
            try:
                if delay > 0:
                    time.sleep(delay)
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                # Windows でまだ掴まれている場合など。起動時の掃除に任せる
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _release_temp_cache(self, delay: float = 2.0):
        """今の一時キャッシュ（動画・ASS）を手放して削除予約する"""
        vid_path, ass_path = self._temp_video_path, self._temp_ass_path
        self._temp_video_path = None
        self._temp_ass_path = None
        if vid_path:
            self._schedule_delete(vid_path, delay)
        if ass_path:
            self._schedule_delete(ass_path, delay)

    def _make_cache_progress_hook(self):
        """yt-dlp の進捗を 0〜99% にしてボタン文言へ流す"""
        state = {"last": -1}

        def hook(d):
            try:
                if d.get("status") != "downloading":
                    return
                info = d.get("info_dict") or {}
                vcodec, acodec = info.get("vcodec"), info.get("acodec")
                # bestvideo+bestaudio は映像 → 音声の2段階で走るので、
                # 音声だけの段階は 85〜99% に割り当てて自然に見せる
                audio_only = vcodec in (None, "none") and acodec not in (None, "none")
                base, span = (85.0, 14.0) if audio_only else (0.0, 85.0)
                frac = None
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                done = d.get("downloaded_bytes") or 0
                if total:
                    frac = float(done) / float(total)
                else:
                    fi, fc = d.get("fragment_index"), d.get("fragment_count")
                    if fi and fc:
                        frac = float(fi) / float(fc)
                if frac is None:
                    return
                pct = int(base + span * max(0.0, min(1.0, frac)))
                # 段階が戻っても表示が逆行しないように単調増加にする
                pct = max(0, min(99, max(pct, state["last"])))
                if pct != state["last"]:
                    state["last"] = pct
                    self.signals.cache_progress.emit(str(pct))
            except Exception:
                pass

        return hook

    @staticmethod
    def _cached_file_from_info(info, cache_dir: str, vid: str) -> str:
        """yt-dlp の結果から、実際に出来上がった一時ファイルのパスを拾う"""
        cands = []
        if isinstance(info, dict):
            for req in (info.get("requested_downloads") or []):
                if isinstance(req, dict):
                    for key in ("filepath", "_filename"):
                        if req.get(key):
                            cands.append(req[key])
            for key in ("filepath", "_filename"):
                if info.get(key):
                    cands.append(info[key])
        cands += glob.glob(os.path.join(cache_dir, f"{vid}_*"))
        cands = [p for p in cands
                 if p and os.path.exists(p) and not p.endswith((".part", ".ytdl", ".ass"))]
        if not cands:
            return ""
        mp4s = [p for p in cands if p.lower().endswith(".mp4")]
        pool = mp4s or cands
        pool.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        return pool[0]

    def play_cached_video(self):
        """一括読込再生: yt-dlp で一時フォルダへ一括ダウンロードしてからローカル再生する"""
        if self._cache_busy:
            return
        url = nico_api.normalize_url(self.url_input.text()) or self.current_url
        if not url:
            return
        ffmpeg_path = _find_ffmpeg()
        if not ffmpeg_path:
            self.signals.error.emit(FFMPEG_MISSING_MSG)
            return

        # 同じ動画を途中まで観ているなら、その位置から再開する
        same_video = bool(
            url == self.current_url
            and self._play_ass_path
            and os.path.exists(self._play_ass_path)
            and self.duration_sec > 0
        )
        resume_pos = 0.0
        if same_video and self.current_pos is not None:
            try:
                pos = float(self.current_pos)
            except (TypeError, ValueError):
                pos = 0.0
            if 2.0 < pos < (self.duration_sec - 5.0):
                resume_pos = pos

        self._cache_token += 1
        token = self._cache_token
        self._cache_busy = True
        self.cache_play_btn.setEnabled(False)
        self.cache_play_btn.setText("準備中...")

        cache_dir = self.cache_dir
        vid = nico_api.extract_video_id(url) or "video"
        prog_hook = self._make_cache_progress_hook()
        cur_ass = self._play_ass_path if same_video else ""

        def pp_hook(d):
            """映像+音声の結合（ffmpeg）に入ったらボタンへ知らせる"""
            try:
                if d.get("status") != "started":
                    return
                name = d.get("postprocessor") or "postprocessor"
                _log(f"[yt-dlp] {name} 開始")
                self.signals.cache_progress.emit("結合中...")
            except Exception:
                pass

        def worker():
            try:
                os.makedirs(cache_dir, exist_ok=True)
                if not same_video:
                    self.signals.cache_progress.emit("")
                opts = {
                    "outtmpl": os.path.join(
                        cache_dir, f"{vid}_{int(time.time() * 1000)}.%(ext)s"
                    ),
                    "format": "bestvideo+bestaudio/best",
                    "merge_output_format": "mp4",
                    "concurrent_fragment_downloads": 4,
                    "quiet": True,
                    "noprogress": True,
                    "logger": YtdlLogger(),
                    "progress_hooks": [prog_hook],
                    "postprocessor_hooks": [pp_hook],
                }
                opts["ffmpeg_location"] = ffmpeg_path
                if os.path.exists(nico_api.COOKIES_TXT_PATH):
                    opts["cookiefile"] = nico_api.COOKIES_TXT_PATH
                import yt_dlp
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                local_path = self._cached_file_from_info(info, cache_dir, vid)
                if not local_path or not os.path.exists(local_path):
                    raise RuntimeError(
                        "一時ファイルの作成に失敗しました（ffmpeg が入っているか確認してください）"
                    )

                if same_video:
                    detail, comments, ass_path = None, None, cur_ass
                else:
                    self.signals.cache_progress.emit("情報取得中...")
                    detail, comments = nico_api.fetch_video_detail_and_comments(url)
                    ass_path = os.path.join(cache_dir, f"{vid}_{int(time.time() * 1000)}.ass")
                    # 弾幕は NG を通したコメントだけで作る
                    settings = nico_ng.ng_settings_from_config(self.config)
                    visible = nico_ng.filter_comments(
                        comments, level=settings["level"],
                        ng_words=settings["words"],
                        ng_user_ids=settings["user_ids"])
                    nico_api.build_ass_file(visible, ass_path, font_scale=self.danmaku_scale)
                self.signals.cache_ready.emit(
                    token, detail, url, local_path, ass_path, comments, resume_pos,
                    not same_video,
                )
            except Exception as e:
                self.signals.cache_failed.emit(token, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def on_cache_progress(self, msg: str):
        """"85" のような数字は進捗率、それ以外の文言はそのまま出す"""
        if not self._cache_busy:
            return
        msg = (msg or "").strip()
        if not msg:
            self.cache_play_btn.setText("準備中...")
        elif msg.isdigit():
            self.cache_play_btn.setText(f"準備中 {msg}%")
        else:
            self.cache_play_btn.setText(msg)

    def on_cache_failed(self, token: int, msg: str):
        self._cache_busy = False
        self.cache_play_btn.setEnabled(True)
        self.cache_play_btn.setText("一括読込再生")
        if token != self._cache_token:
            return
        self.signals.error.emit(f"一括読込再生の準備に失敗しました: {msg}")

    def on_cache_ready(self, token: int, detail, url: str, local_path: str,
                       ass_path: str, comments, resume_pos: float, is_new: bool):
        self._cache_busy = False
        self.cache_play_btn.setEnabled(True)
        self.cache_play_btn.setText("一括読込再生")

        if token != self._cache_token:
            # 準備中に別の動画へ切り替わっていたら、作ったファイルは捨てる
            self._schedule_delete(local_path, 1.0)
            if is_new and ass_path:
                self._schedule_delete(ass_path, 1.0)
            return
        # ローカル再生に切り替わるので、進行中のストリーム解決は捨てる
        self._stream_resolve_token += 1
        self._load_token += 1
        self._loading_video = False
        self._load_prev_state = None
        self._resolved_stream = None
        self._resolved_stream_at = 0.0
        self._pending_stream_start = 0.0
        if not local_path or not os.path.exists(local_path):
            self.signals.error.emit("一括読込再生の一時ファイルが見つかりませんでした")
            return

        old_video, old_ass = self._temp_video_path, self._temp_ass_path
        self._temp_video_path = local_path
        if is_new:
            self._temp_ass_path = ass_path
            self._play_ass_path = ass_path
            self.current_comments = comments or []
            self.current_url = url
            self._set_playback_title(detail.get("title", ""))
            self.panel.set_video_detail(detail)
            visible = self._visible_comments_or_notify(comments)
            self.panel.set_comments(
                visible,
                hidden_count=len(comments or []) - len(visible))
            self.panel.switch_to_comment_tab()
            self.duration_sec = float(detail.get("duration") or 0.0)
            self.current_pos = None

        # ローカルファイル再生では連結シークは使わない
        self._concat_urls = None
        # ローカルファイルなのでフリーズ監視・自動復帰は止める
        self._retry_count = 0
        self._avsync_retry_count = 0
        self._video_retry_count = 0
        self._video_dry_since = None
        self._audio_retry_count = 0
        # 音声枯渇からの復帰を同じ位置で繰り返さないための記録
        self._audio_resume_at = 0.0
        self._audio_resume_pos = None
        self._audio_dry_since = None
        self._video_eof_since = None
        self._video_eof_retry_count = 0
        self._desync_since = None
        self._last_tick_pos = None
        self._last_progress_time = time.monotonic()
        self._is_resuming = False

        resume_from = float(resume_pos or 0.0)
        if resume_from <= 2.0:
            resume_from = 0.0
        self._set_player_start(
            f"{resume_from:.2f}" if resume_from > 0 else "none",
            "一括読込の再開位置")
        self.player["sub-files"] = [self._play_ass_path]
        self.player.sub_visibility = self.danmaku_btn.isChecked()
        # 新しく開く動画なので、前の動画の低 fps 用 vf を外してから再生する
        self._reset_low_fps_boost()
        self._playing_local = True
        self.player.play(local_path)
        self.player.pause = False
        if resume_from > 0:
            self.current_pos = resume_from

        # 前の一時ファイルは、新しいファイルへ切り替えた後で消す
        if old_video and old_video != local_path:
            self._schedule_delete(old_video, 2.0)
        if old_ass and old_ass != self._play_ass_path:
            self._schedule_delete(old_ass, 2.0)

        generation = self._playback_generation()

        def after_open():
            try:
                if self._wait_until_playing_current(generation):
                    self._select_danmaku_sid("一括読込後")
            except Exception as e:
                _log(f"[danmaku] 一括読込後の字幕選択に失敗: {e}")
            finally:
                # start が残ると次の再生も途中から始まってしまうので戻す
                # （世代が変わっていたら新動画側には触らない）
                if generation == self._playback_generation():
                    self._set_player_start("none", "一括読込後のリセット")

        threading.Thread(target=after_open, daemon=True).start()

    def sync_tick(self):
        # 動画左上のタイトルオーバーレイ（マウス位置を見るので早い段階で更新する）
        self._update_title_overlay()
        self._sync_pause_button()
        dur = self.duration_sec or 0.0
        try:
            if not dur:
                dur = self.player.duration or 0.0
        except Exception:
            pass
        pos = None
        for prop in ("time_pos", "playback_time"):
            try:
                val = getattr(self.player, prop)
                if val is not None:
                    pos = float(val)
                    break
            except Exception:
                pass
        if pos is None:
            pos = self.current_pos
        if pos is None and dur > 0:
            try:
                pct = self.player.percent_pos
                if pct is not None:
                    pos = (float(pct) / 100.0) * dur
            except Exception:
                pass
        if pos is None:
            return

        # --- フリーズ（時間停止）検知ウォッチドッグ ---
        # eof-reached が立たないままバッファ待ち等で止まるケースを、
        # 進捗が4秒間動かないことで検知して自動復帰させる
        now = time.monotonic()
        paused = False
        try:
            paused = bool(self.player.pause)
        except Exception:
            pass
        if paused or self._is_resuming or self._loading_video:
            # 一時停止中・自動復帰のシーク中は誤発動させない
            self._last_progress_time = now
        elif self._last_tick_pos is None or abs(pos - self._last_tick_pos) > 0.05:
            # 再生が進んでいる
            self._last_tick_pos = pos
            self._last_progress_time = now
        else:
            # 再生中なのに時間が進んでいない
            limit = (dur - 4.0) if dur > 10 else 999999
            if (now - self._last_progress_time >= 4.0
                    and 2.0 < pos < limit
                    and self._retry_count < 3
                    and not self._playing_local):
                self._retry_count += 1
                self._last_progress_time = now
                print(f"[stall-resume] {pos:.1f}s で再生が止まったため再接続するよ ({self._retry_count}/3)")
                self._resume_at(pos)

        # --- 映像フリーズ（A/V デシンク）検知ウォッチドッグ ---
        # 音声だけが進み続けると time_pos は動くので上の stall-resume では拾えない。
        # mpv の avsync（音声と映像の同期ずれ秒）が 2.5 秒以上の状態が 2 秒続いたら、
        # 映像だけ止まって音だけ進んでいるとみなして自動復帰させる。
        avsync = None
        if paused or self._is_resuming or self.is_seeking or self._loading_video:
            # 一時停止・復帰シーク・スライダー操作中は判定しない（誤検知防止）
            self._desync_since = None
        elif pos > 1.0 and not self._playing_local:
            try:
                raw = self.player.avsync
                if raw is not None:
                    avsync = float(raw)
            except Exception:
                avsync = None
        if avsync is not None:
            if abs(avsync) >= 2.5:
                if self._desync_since is None:
                    self._desync_since = now
                elif (now - self._desync_since >= 2.0
                        and self._avsync_retry_count < 3):
                    self._avsync_retry_count += 1
                    self._desync_since = None
                    self._last_progress_time = now
                    print(f"[avsync-resume] pos={pos:.1f}s avsync={avsync:.2f}s", flush=True)
                    self._resume_at(pos)
            elif abs(avsync) < 1.5:
                # ズレが戻ったら状態をクリア（1.5〜2.5 はヒステリシスで保持）
                self._desync_since = None

        # --- ストリーム枯渇（映像／音声バッファ切れ）検知ウォッチドッグ ---
        # avsync が更新されないまま片側だけ止まるケースがあるため、
        # demuxer-cache-state の ts-per-stream からストリーム別のキャッシュ残量を見て、
        # 片側は十分あるのに他方だけ尽きていたら自動復帰させる。
        video_dur = None
        audio_dur = None
        if paused or self._is_resuming or self.is_seeking or self._playing_local or self._loading_video:
            self._video_dry_since = None
            self._audio_dry_since = None
        elif pos > 1.0:
            cache_state = None
            try:
                cache_state = self.player.demuxer_cache_state
            except Exception:
                cache_state = None
            if isinstance(cache_state, dict):
                for st in (cache_state.get("ts-per-stream") or []):
                    if not isinstance(st, dict):
                        continue
                    try:
                        cdur = float(st.get("cache-duration"))
                    except (TypeError, ValueError):
                        continue
                    if st.get("type") == "video" and video_dur is None:
                        video_dur = cdur
                    elif st.get("type") == "audio" and audio_dur is None:
                        audio_dur = cdur
        if video_dur is not None and audio_dur is not None:
            if audio_dur >= 5.0 and video_dur <= 0.3:
                if self._video_dry_since is None:
                    self._video_dry_since = now
                elif (now - self._video_dry_since >= 2.0
                        and self._video_retry_count < 3):
                    self._video_retry_count += 1
                    self._video_dry_since = None
                    self._last_progress_time = now
                    print(f"[video-dry-resume] pos={pos:.1f}s v_cache={video_dur:.2f}s a_cache={audio_dur:.2f}s", flush=True)
                    self._resume_at(pos)
            else:
                self._video_dry_since = None
            # 音声ストリームだけ枯渇するケース（音声が途中で聞こえなくなる）
            # 終端付近は音声キャッシュが 0 になるのが正常なので判定しない。
            # 再生位置ごと止まっているときは stall-resume の担当なので触らない。
            near_end = bool(dur and dur > 0 and pos >= dur - 2.0)
            progressing = (now - self._last_progress_time) <= 1.0
            action = "clear" if (near_end or not progressing) else audio_dry_action(
                now=now, pos=pos, since=self._audio_dry_since,
                video_dur=video_dur, audio_dur=audio_dur,
                retry_count=self._audio_retry_count,
                last_resume_at=self._audio_resume_at,
                last_resume_pos=self._audio_resume_pos)
            if action == "clear":
                self._audio_dry_since = None
                # しばらく音声が途切れずに進んだら復帰回数を戻す（長い動画で
                # 上限に達したまま何もできなくなるのを防ぐ）
                if (self._audio_retry_count
                        and now - self._audio_resume_at >= AUDIO_DRY_RESET_AFTER):
                    self._audio_retry_count = 0
            elif action == "watch":
                if self._audio_dry_since is None:
                    self._audio_dry_since = now
            elif action == "cool":
                # 同じ位置での空振り復帰を避ける（次の判定まで様子を見る）
                self._audio_dry_since = now
            elif action == "giveup":
                self._audio_dry_since = None
            elif action == "resume":
                self._audio_retry_count += 1
                self._audio_dry_since = None
                self._audio_resume_at = now
                self._audio_resume_pos = pos
                self._last_progress_time = now
                print(f"[audio-dry-resume] pos={pos:.1f}s v_cache={video_dur:.2f}s a_cache={audio_dur:.2f}s ({self._audio_retry_count}/{AUDIO_DRY_MAX_RETRY})", flush=True)
                self._resume_at(pos)
        else:
            # キャッシュ状態が取れないときは判定せず、古い計測を残さない
            self._video_dry_since = None
            self._audio_dry_since = None

        # --- 映像の終端打ち切り（特定位置での eof）検知ウォッチドッグ ---
        # 実機ログでは、domand の .m3u8 を直接 mpv に渡すと 924.0s などで
        # 映像側だけ eof=1 になり、a_cache が読めない（--）ため上の枯渇判定
        # （audio_dur is not None が条件）も発火せず止まっていた。音声キャッシュ
        # が読めなくても、映像が尽きた／終端前に eof・idle が続いたら復帰する。
        if paused or self._is_resuming or self.is_seeking or self._playing_local or self._loading_video:
            self._video_eof_since = None
        elif pos > 1.0:
            eof_reached = bool(self._mpv_raw("eof-reached", False))
            idle_active = bool(self._mpv_raw("idle-active", False))
            action = video_dry_action(
                now=now, pos=pos, dur=dur, since=self._video_eof_since,
                video_dur=video_dur, eof_reached=eof_reached,
                idle_active=idle_active,
                progressing=(now - self._last_progress_time) <= 1.0,
                retry_count=self._video_eof_retry_count,
                last_resume_at=self._video_eof_resume_at,
                last_resume_pos=self._video_eof_resume_pos)
            if action == "clear":
                self._video_eof_since = None
                # しばらく正常に進んだら復帰回数を戻す（上限に達したまま
                # 何もできなくなるのを防ぐ）
                if (self._video_eof_retry_count
                        and now - self._video_eof_resume_at >= VIDEO_EOF_RESET_AFTER):
                    self._video_eof_retry_count = 0
            elif action == "watch":
                if self._video_eof_since is None:
                    self._video_eof_since = now
            elif action == "cool":
                # 同じ位置での空振り復帰を避ける（次の判定まで様子を見る）
                self._video_eof_since = now
            elif action == "giveup":
                self._video_eof_since = None
            elif action == "resume":
                self._video_eof_retry_count += 1
                self._video_eof_since = None
                self._video_eof_resume_at = now
                self._video_eof_resume_pos = pos
                self._last_progress_time = now
                print(
                    f"[video-eof-resume] pos={pos:.1f}s "
                    f"v_cache={_fmt_tick_value(video_dur)} a_cache={_fmt_tick_value(audio_dur)} "
                    f"eof={eof_reached} idle={idle_active} "
                    f"({self._video_eof_retry_count}/{VIDEO_EOF_MAX_RETRY})",
                    flush=True,
                )
                self._resume_at(pos)
        else:
            self._video_eof_since = None

        # 詳細ログ（--verbose / ⚙ のチェック）: 1秒に1回の状態1行
        self._verbose_tick(pos, video_dur, audio_dur, avsync)

        self.panel.highlight_comment_at(pos)
        pm, ps = divmod(int(pos), 60)
        if dur and dur > 0:
            if not self.is_seeking:
                self.seek_slider.setValue(int(min(1.0, pos / dur) * 1000))
            dm, ds = divmod(int(dur), 60)
            self.time_label.setText(f"{pm:02d}:{ps:02d} / {dm:02d}:{ds:02d}")
        else:
            self.time_label.setText(f"{pm:02d}:{ps:02d} / --:--")

    def _update_title_overlay(self):
        """マウスが動画エリアに乗っている間だけ、左上にタイトルを浮かべる

        mpv の描画に上書きされないよう別窓（VideoTitleOverlay）を
        動画エリアのグローバル矩形の左上へ追従させる。全画面時も同じ。
        """
        ov = getattr(self, "title_overlay", None)
        if ov is None:
            return
        try:
            rect = QRect(self.video_container.mapToGlobal(QPoint(0, 0)),
                         self.video_container.size())
            visible = bool(self.isVisible()) and not bool(self.isMinimized())
            active = bool(self.isActiveWindow())
            show = title_overlay_should_show(
                rect, QCursor.pos(), visible, active, bool(self._overlay_title))
        except Exception:
            show = False
        if show:
            ov.show_title(self._overlay_title, rect)
        elif ov.isVisible():
            ov.hide()

    def _toggle_pause_debounced(self):
        """クリックが mpv と Qt の両方から届いても二重に切り替えないようにする"""
        now = time.monotonic()
        if now - self._last_click_toggle < 0.25:
            return
        self._last_click_toggle = now
        try:
            self.toggle_pause()
        except Exception as e:
            _log(f"[click] 再生/一時停止の切り替えに失敗: {e}")

    def eventFilter(self, obj, event):
        if obj is self.video_container:
            if (event.type() == QEvent.Type.MouseButtonPress
                    and event.button() == Qt.LeftButton):
                self._toggle_pause_debounced()
        # スペースキーで再生 / 一時停止（メイン・分離パネル・全画面の共通）
        if self._handle_space_key(event, obj):
            return True
        # ← / → 10秒シーク、↑ / ↓ 音量、F 全画面
        if self._handle_playback_key(event, obj):
            return True
        return super().eventFilter(obj, event)

    def _hotkey_windows(self) -> list:
        """キーボード操作を受け付けるウィンドウ（メイン・分離パネル・全画面）"""
        allowed = []
        for win in (self, getattr(self, "detached_win", None),
                    getattr(self, "fs_overlay", None),
                    getattr(self, "title_overlay", None)):
            if isinstance(win, QWidget):
                allowed.append(win)
        return allowed

    def _handle_playback_key(self, event, obj=None) -> bool:
        """← / → / ↑ / ↓ / F を再生操作として扱ったら True（イベントは消費する）

        文字入力中・ダイアログ表示中・別ウィンドウのキーは何もしない。
        押しっぱなしの連続入力では一度だけ動かす（スペースと同じ）。
        """
        if event.type() != QEvent.Type.KeyPress:
            return False
        app = QApplication.instance()
        action = playback_key_action(
            key=event.key(), modifiers=event.modifiers(),
            focus_widget=app.focusWidget() if app is not None else None,
            target_widget=obj,
            active_modal=app.activeModalWidget() if app is not None else None,
            active_popup=app.activePopupWidget() if app is not None else None,
            allowed_windows=self._hotkey_windows())
        if action is None:
            return False
        if not event.isAutoRepeat():
            self._run_playback_key(action)
        event.accept()
        return True

    def _run_playback_key(self, action: str):
        """playback_key_action が返した動作を実行する"""
        if action == "seek_back":
            self.seek_relative(-PLAYBACK_SEEK_STEP)
        elif action == "seek_forward":
            self.seek_relative(PLAYBACK_SEEK_STEP)
        elif action == "volume_up":
            self.nudge_volume(PLAYBACK_VOLUME_STEP)
        elif action == "volume_down":
            self.nudge_volume(-PLAYBACK_VOLUME_STEP)
        elif action == "fullscreen":
            self.toggle_video_fullscreen()

    def _handle_space_key(self, event, obj=None) -> bool:
        """スペースキーを再生/一時停止として扱ったら True（イベントは消費する）

        文字入力中・ダイアログ表示中は何もしない（そのまま空白を打てる）。
        押しっぱなしの連続入力では一度だけ切り替える。
        """
        if event.type() != QEvent.Type.KeyPress or event.key() != Qt.Key_Space:
            return False
        mods = event.modifiers()
        if mods & (Qt.ShiftModifier | Qt.ControlModifier
                   | Qt.AltModifier | Qt.MetaModifier):
            return False
        if not self._space_should_toggle(obj):
            return False
        if not event.isAutoRepeat():
            self._toggle_pause_debounced()
        event.accept()
        return True

    def _space_should_toggle(self, obj=None) -> bool:
        """このスペースキーで再生 / 一時停止を切り替えてよい状況か

        URL 欄・検索欄・コメント入力欄などの文字入力中（空白を打ちたいとき）と、
        ダイアログ・メニューが開いている間は切り替えない。
        """
        app = QApplication.instance()
        if app is None:
            return False
        allowed = []
        for win in (self, getattr(self, "detached_win", None),
                    getattr(self, "fs_overlay", None),
                    getattr(self, "title_overlay", None)):
            if isinstance(win, QWidget):
                allowed.append(win)
        return space_should_toggle_playback(
            focus_widget=app.focusWidget(), target_widget=obj,
            active_modal=app.activeModalWidget(),
            active_popup=app.activePopupWidget(),
            allowed_windows=allowed)

    def toggle_pause(self):
        self.player.pause = not bool(self.player.pause)
        self._sync_pause_button()

    def _sync_pause_button(self):
        """再生中は一時停止アイコン、一時停止中は再生アイコンを下部バーに出す"""
        try:
            paused = bool(self.player.pause)
        except Exception:
            paused = False
        color = nico_icons.icon_color(self._icon_theme)
        self.pause_btn.setIcon(
            nico_icons.make_icon("play" if paused else "pause", color, 18))

    def toggle_danmaku(self, checked: bool):
        self.player.sub_visibility = checked
        self.danmaku_btn.setToolTip(
            "弾幕コメント: ON（押すと OFF）" if checked else "弾幕コメント: OFF（押すと ON）"
        )

    def change_volume(self, val: int):
        self.player.volume = val

    def nudge_volume(self, delta: int):
        """↑ / ↓ キーで音量を少しずつ変える（表示スライダーとも同期する）

        スライダーを動かすと valueChanged → change_volume で mpv にも届く。
        表示と実際の音量がずれないよう、必ずスライダー経由で変える。
        """
        try:
            current = int(self.panel.vol_slider.value())
            delta = int(delta)
        except (TypeError, ValueError):
            return
        target = max(0, min(100, current + delta))
        self.panel.vol_slider.setValue(target)
        if target == current:
            # 0 / 100 の端にいるときは valueChanged が来ないので直接合わせる
            self.change_volume(target)

    def _on_speed_combo_changed(self, index: int):
        """下操作バーの再生速度コンボが変わったとき"""
        try:
            value = self.speed_combo.itemData(index)
        except Exception as e:
            _log(f"[speed] 再生速度コンボの値取得に失敗: {e}")
            value = None
        if value is None:
            # 表示だけ変わって速度が変わらない状態にしない
            try:
                idx = self.speed_combo.findData(
                    getattr(self, "playback_speed", None))
                if idx >= 0:
                    self.speed_combo.blockSignals(True)
                    try:
                        self.speed_combo.setCurrentIndex(idx)
                    finally:
                        self.speed_combo.blockSignals(False)
            except Exception as e:
                _log(f"[speed] 再生速度コンボの表示を戻せませんでした: {e}")
            return
        self.set_playback_speed(value)

    def set_playback_speed(self, value, persist: bool = True):
        """mpv の再生速度（speed）を変える。設定にも保存する"""
        speed = normalize_playback_speed(value)
        self.playback_speed = speed
        try:
            self.player.speed = speed
        except Exception as e:
            _log(f"[speed] 再生速度の変更に失敗: {e}")
        if persist:
            self.config["playback_speed"] = speed
            if nico_api.save_config(self.config) is False:
                _notify_config_save_failed(self)

    def toggle_repeat(self, checked: bool):
        """リピート再生のオン／オフ（mpv の loop-file を切り替える）

        アイコンはテーマ色を基準に、ON のときだけアクセント色へ変える。
        """
        try:
            self.player["loop-file"] = "inf" if checked else "no"
        except Exception as e:
            # トグルだけ ON のままリピートが効かない状態にしない。
            # 表示を元の状態へ戻し（信号を止めて再帰させない）、知らせる
            _log(f"[repeat] リピート設定に失敗: {e}")
            checked = not checked
            try:
                self.repeat_btn.blockSignals(True)
                self.repeat_btn.setChecked(checked)
            except Exception:
                pass
            finally:
                try:
                    self.repeat_btn.blockSignals(False)
                except Exception:
                    pass
            _notify_comment_status(self, "リピート設定に失敗しました")
        try:
            color = nico_icons.icon_color(self._icon_theme, accent=bool(checked))
            self.repeat_btn.setIcon(nico_icons.make_icon("repeat", color, 20))
        except Exception:
            pass

    def toggle_contplay(self, checked: bool):
        """連続再生のオン／オフ（アイコンの色だけ切り替える。その場のトグル）"""
        try:
            color = nico_icons.icon_color(self._icon_theme, accent=bool(checked))
            self.contplay_btn.setIcon(nico_icons.make_icon("contplay", color, 20))
        except Exception:
            pass

    def play_from_queue(self, video_id: str, queue_ids, index: int):
        """一覧からの再生: 連続再生用のキューを受け取ってから再生する"""
        try:
            ids = [str(v) for v in (queue_ids or []) if v]
            idx = int(index)
        except (TypeError, ValueError):
            ids, idx = [], -1
        if video_id not in ids:
            ids = [video_id]
            idx = 0
        self._play_queue = ids
        self._play_queue_index = idx
        self._queue_hop = True
        self._contplay_log(f"[contplay] キューを設定しました "
                           f"({idx + 1}/{len(ids)} 件目から再生)")
        self.load_video(video_id)

    def _on_queue_next_requested(self):
        """動画が最後まで再生されたとき（メインスレッド）: 連続再生なら次へ"""
        if getattr(self, "_loading_video", False):
            return
        if not self.contplay_btn.isChecked():
            self._contplay_log("[contplay] 連続再生がオフのため、次へは進みません")
            return
        # リピート ON の間は次へ進まない（loop-file=inf ではそもそも
        # end-file が来ないが、途中で切り替えた場合に備えて明示する）
        if self.repeat_btn.isChecked():
            self._contplay_log("[contplay] リピートがオンのため、次へは進みません")
            return
        nxt = self._play_queue_index + 1
        if not self._play_queue or nxt >= len(self._play_queue):
            self._contplay_log(
                f"[contplay] キューの最後のため、次へは進みません "
                f"({self._play_queue_index + 1}/{len(self._play_queue)})")
            return
        # 二重発火ガード: 終わった動画がキューの現在位置と一致するときだけ
        # 進める。eof-reached と end-file の両方から合図が来ても、1回進めた
        # あとは現在位置が次の動画を指すため、同じ終了で2回は進まない
        current = str((self.current_detail or {}).get("id") or "")
        if current != self._play_queue[self._play_queue_index]:
            self._contplay_log(
                f"[contplay] 再生中の動画がキュー位置と違うため、次へは進みません "
                f"(再生中: {current} / キュー位置: "
                f"{self._play_queue[self._play_queue_index]})")
            return
        self._play_queue_index = nxt
        self._queue_hop = True
        self._contplay_log(
            f"[contplay] 次の動画へ進みます ({nxt + 1}/{len(self._play_queue)})")
        self.load_video(self._play_queue[nxt])

    # --- コメント投稿（左パネル最下部の投稿バー）-------------------------
    def toggle_command_panel(self):
        """「コマンド」ボタンでポップアップを開閉する（ボタンの上に出す）"""
        if self.cmd_panel.isVisible():
            self.cmd_panel.hide()
            return
        self.cmd_panel.adjustSize()
        g = self.cmd_btn.mapToGlobal(QPoint(0, 0))
        x = g.x()
        y = g.y() - self.cmd_panel.height() - 4
        if y < 0:
            y = g.y() + self.cmd_btn.height() + 4
        self.cmd_panel.move(x, y)
        self.cmd_panel.show()
        self.cmd_panel.raise_()

    def _update_cmd_summary(self):
        """コマンドボタン横の短い要約（例: 184・上・大・赤）を更新する"""
        try:
            summary = self.cmd_panel.summary()
            commands = self.cmd_panel.commands()
        except Exception as e:
            # 実際は設定済みでも「なし」に見えるので理由を残す
            _log(f"[comment] コマンド要約の取得に失敗: {e}")
            summary, commands = "", []
        self.cmd_summary_lbl.setText(summary)
        self.cmd_summary_lbl.setToolTip(
            "選択中のコマンド: " + (" ".join(commands) if commands else "なし（通常コメント）"))

    def _set_comment_status(self, text: str, error: bool = False,
                            auto_clear: bool = False):
        """投稿バー内の小さな状態表示（ダイアログを出さずに邪魔しない）"""
        self.comment_status_lbl.setText(text)
        if self._icon_theme == "dark":
            color = "#ff6b6b" if error else "#5ad18a"
        else:
            color = "#c0392b" if error else "#1e7e46"
        self.comment_status_lbl.setStyleSheet(f"font-size:11px; color:{color};")
        self.comment_status_lbl.setToolTip(text)
        self.comment_status_lbl.setVisible(bool(text))
        self._comment_status_token += 1
        if auto_clear:
            token = self._comment_status_token
            QTimer.singleShot(6000, lambda: self._clear_comment_status(token))

    def _clear_comment_status(self, token: int):
        if token != self._comment_status_token:
            return
        self.comment_status_lbl.clear()
        self.comment_status_lbl.setVisible(False)

    def send_comment(self):
        """入力欄のコメントを現在の再生位置に投稿する（Enter / 送信ボタン）"""
        if self._comment_sending:
            return
        body = self.comment_input.text().strip()
        if not body:
            self._set_comment_status("コメントを入力してください", error=True, auto_clear=True)
            return
        if not self.current_detail:
            self._set_comment_status("動画を読み込んでから送信できます", error=True, auto_clear=True)
            return

        commands = self.cmd_panel.commands()
        try:
            vpos_ms = int(round(max(0.0, float(self.current_pos or 0.0)) * 1000))
        except (TypeError, ValueError):
            vpos_ms = 0

        self._comment_sending = True
        self.comment_send_btn.setEnabled(False)
        self.comment_send_btn.setText("送信中")
        self._set_comment_status("送信中...")
        detail = self.current_detail

        def worker():
            try:
                result = nico_api.post_comment(detail, body, commands, vpos_ms)
                self.signals.comment_posted.emit(result)
            except Exception as e:
                message = getattr(e, "message", None) or str(e)
                self.signals.comment_post_failed.emit(message)

        threading.Thread(target=worker, daemon=True).start()

    def on_comment_posted(self, result: dict):
        """投稿成功: コメント一覧・弾幕・入力欄にすぐ反映する"""
        self._comment_sending = False
        self.comment_send_btn.setEnabled(True)
        self.comment_send_btn.setText("送信")

        result = result or {}
        # 投稿中に別の動画へ切り替わっていたら、この結果は今の一覧に足さない
        posted_video = str(result.get("video_id") or "")
        current_video = str((self.current_detail or {}).get("id") or "")
        belongs_here = not posted_video or not current_video or posted_video == current_video
        style = nico_api.comment_style_from_commands(result.get("commands"))
        try:
            vpos = int(result.get("vposMs") or 0)
        except (TypeError, ValueError):
            vpos = 0
        comment = {
            "vposMs": vpos,
            "body": result.get("body", ""),
            "pos": style["pos"],
            "color": style["color"],
            "size": style["size"],
        }
        if comment["body"] and belongs_here:
            self.current_comments.append(comment)
            self.current_comments.sort(key=lambda c: c.get("vposMs", 0))
            # 再生中の弾幕（ASS）に即時反映
            self._regenerate_danmaku()
            # コメント一覧にも差し込む（全件作り直さない）。
            # 自分の NG に当たる投稿なら一覧にも出さない（弾幕と揃える）
            hidden = False
            try:
                settings = self.ng_settings()
                hidden = nico_ng.should_hide_comment(
                    comment, level=settings["level"],
                    ng_words=settings["words"],
                    ng_user_ids=settings["user_ids"])
            except Exception:
                hidden = False
            if not hidden:
                try:
                    self.panel.add_comment(comment)
                except Exception as e:
                    _log(f"[comment] コメント一覧への反映に失敗: {e}")

        self.comment_input.clear()
        no = result.get("no")
        self._set_comment_status(
            f"送信しました（#{no}）" if no else "送信しました",
            error=False, auto_clear=True)

    def on_comment_post_failed(self, message: str):
        self._comment_sending = False
        self.comment_send_btn.setEnabled(True)
        self.comment_send_btn.setText("送信")
        self._set_comment_status((message or "送信に失敗しました").replace("\n", " "),
                                 error=True)

    def seek_to(self, sec: float):
        if self._concat_seek(sec):
            return
        self.player.seek(sec, reference="absolute")

    def seek_relative(self, delta: float):
        if getattr(self, "_concat_urls", None):
            try:
                cur = self.player.time_pos
            except Exception:
                cur = None
            if cur is not None:
                self.seek_to(max(0.0, float(cur) + float(delta)))
                return
        self.player.seek(delta, reference="relative")

    def _recover_concat_urls(self):
        """_concat_urls の記録が無い場合に、再生中の URL から復元する

        中継の連結 URL は /s/<token>/stream/video.mp4（音声は audio.mp4）
        という決まった形なので、再生中 URL がその形なら記録し直せる。
        """
        current = ""
        for prop in ("path", "stream-open-filename"):
            try:
                value = self.player[prop]
            except Exception:
                value = None
            if value:
                current = str(value)
                break
        base = current.split("?")[0]
        if not base.endswith("/stream/video.mp4"):
            return None
        audio = base[:-len("video.mp4")] + "audio.mp4"
        self._concat_urls = (base, audio)
        self._concat_log(
            f"[concat-seek] 連結 URL を再生中の URL から復元した: {base}")
        return self._concat_urls

    def _concat_seek(self, sec: float) -> bool:
        """連結配信中の遠距離シークを「その位置から連結し直す再生」で実現する

        連結ストリームは非 seekable なので、mpv の通常シークは
        キャッシュ範囲外では効かない。対象位置を含むセグメントから
        連結し直した URL（中継の ``?start=`` 指定）で再生し直し、
        mpv の開始位置指定で秒位置まで合わせる。現在位置から 2 秒以内の
        微調整だけ通常シークに任せて False を返す（呼び出し側が続ける）。
        """
        urls = getattr(self, "_concat_urls", None)
        if not urls:
            urls = self._recover_concat_urls()
        if not urls:
            self._concat_log(
                f"[concat-seek] 連結 URL が記録されていないため通常シーク: "
                f"target={sec:.1f}s")
            return False
        video_url, audio_url = urls
        # キャッシュ範囲内かは demuxer-cache-state の seekable-ranges では
        # 確実に判断できない（実機ログで、mpv 本体は「Cached seek not
        # possible」と蹴る位置でも範囲内扱いになり、通常シークに落ちて
        # いた）。そのため判定には使わず、現在位置から 2 秒以内の
        # 微調整だけ通常シークに任せ、それ以外はすべて連結し直す。
        try:
            cur = self.player.time_pos
        except Exception:
            cur = None
        if cur is not None and abs(float(cur) - sec) <= 2.0:
            return False

        def with_start(url):
            if not url:
                return None
            return url + ("&" if "?" in url else "?") + f"start={sec:.2f}"

        self._concat_log(f"[concat-seek] 遠距離シーク {sec:.1f}s: "
                         f"その位置から連結し直して再生する")
        try:
            source = nico_stream.StreamInfo(
                video_url=with_start(video_url),
                audio_url=with_start(audio_url),
                http_headers={}, cookies=None,
                title=getattr(self, "_overlay_title", "") or "",
            )
            nico_stream.apply_to_player(self.player, source, log=_log)
            self._set_player_start(f"{sec:.2f}", "連結シーク",
                                   log_fn=self._concat_log)
            self.player.play(source.video_url)
            self.player.pause = False
        except Exception as e:
            self._concat_log(
                f"[concat-seek] 再生し直しに失敗したため通常シークに任せる: "
                f"{type(e).__name__}: {e}")
            return False
        self._select_embedded_sub()
        threading.Thread(target=self._concat_seek_cleanup,
                         args=(sec, self._playback_generation()),
                         daemon=True).start()
        return True

    def _concat_seek_cleanup(self, sec: float, generation=None):
        """連結シークの後始末: start 指定を戻し、ずれた場合だけ保険で寄せる"""
        if generation is None:
            generation = self._playback_generation()
        if not self._wait_until_playing_current(generation):
            return
        self._set_player_start("none", "連結シーク後のリセット",
                               log_fn=self._concat_log)
        if generation != self._playback_generation():
            return
        try:
            cur = self.player.time_pos
        except Exception as e:
            self._concat_log(f"[concat-seek] 再生位置の確認に失敗: {e}")
            return
        try:
            if cur is not None and abs(float(cur) - sec) > 5.0:
                self._concat_log(
                    f"[concat-seek] 再生位置が {float(cur):.1f}s で目標 "
                    f"{sec:.1f}s とずれているためシークで寄せる")
                self.player.seek(sec, reference="absolute")
        except Exception as e:
            self._concat_log(f"[concat-seek] 位置ずれ補正シークに失敗: {e}")

    def on_seek_start(self):
        self.is_seeking = True

    def on_seek_end(self):
        self.is_seeking = False
        # シークバーの表示（sync_tick）と同じく全体長を優先する
        dur = self.duration_sec or self.player.duration
        if dur and dur > 0:
            target = (self.seek_slider.value() / 1000.0) * dur
            self.seek_to(target)

    def _cleanup_for_exit(self):
        """終了時の後始末（通常終了とアップデート再起動で共通。一度だけ）"""
        if getattr(self, "_exit_cleanup_done", False):
            return
        self._exit_cleanup_done = True
        try:
            self.timer.stop()
        except Exception:
            pass
        # 設定・ログイン・分離パネル等の別窓を残さない（設定窓は閉じても
        # 隠れるだけの作りなので、表示したままメインを閉じると残ってしまう）
        for win in (getattr(self, "settings_dlg", None),
                    getattr(self, "_login_dlg", None),
                    getattr(self, "detached_win", None),
                    getattr(self, "_update_progress_dlg", None)):
            try:
                if win is not None:
                    win.hide()
            except Exception:
                pass
        try:
            self.fs_overlay.hide()
            self.title_overlay.hide()
            self.player.terminate()
        except Exception:
            pass
        # ローカル HLS 中継を止める（mpv を終了してから）
        self._close_hls_proxy()
        # 一時キャッシュは終了時に消しておく（掴まれていたら少し待って再試行）
        for path in (self._temp_video_path, self._temp_ass_path):
            if not path:
                continue
            for _ in range(5):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                    break
                except Exception:
                    time.sleep(0.2)
        self._temp_video_path = None
        self._temp_ass_path = None

    def closeEvent(self, event):
        self._cleanup_for_exit()
        event.accept()


if __name__ == "__main__":
    # --verbose は詳細ログの判定（import 時の CLI_VERBOSE_REQUESTED）で見たあと、
    # Qt には渡さないように取り除く
    sys.argv = [a for a in sys.argv if a not in ("--verbose", "--debug-log")]
    # タスクバーの独自アイコンは QApplication を作る前の AppUserModelID から決まる
    apply_windows_app_user_model_id()
    app = QApplication(sys.argv)
    apply_app_icon(app)
    win = NicoPlayerWindow()
    win.show()
    sys.exit(app.exec())
