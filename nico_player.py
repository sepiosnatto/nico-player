import os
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
import yt_dlp
from PySide6.QtCore import Qt, QTimer, Signal, QObject, QUrl, QEvent
from PySide6.QtGui import QKeySequence, QShortcut, QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLineEdit, QPushButton, QSlider, QLabel, QSplitter, QMessageBox,
    QDialog, QCheckBox, QSpinBox, QGroupBox, QProgressDialog, QTextBrowser
)
from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView

import nico_api
import nico_updater
from nico_panel import SidePanelWidget, DetachedPanelWindow


# ffmpeg が無いと yt-dlp は映像+音声の結合ができず、
# 「You have requested merging of multiple formats but ffmpeg is not installed.」で失敗する
FFMPEG_MISSING_MSG = (
    "ffmpeg が見つかりませんでした。\n"
    "ターミナルで「pip install imageio-ffmpeg」を実行するか、\n"
    "ffmpeg.exe をアプリと同じフォルダに置いてからもう一度試してね！"
)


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
    except Exception:
        # imageio-ffmpeg 未導入・取得失敗時は「見つからない」扱いにする
        pass
    return None


def _log(line: str):
    """コンソールを持たない起動（pythonw / コンソール無し exe）でも落ちないように出す"""
    try:
        print(line, flush=True)
    except Exception:
        pass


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


class ExitFsOverlay(QWidget):
    """動画全画面時に右上へ薄く浮かぶ戻すボタン"""
    exit_requested = Signal()

    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        btn = QPushButton("↙ 戻す")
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


class MainSignals(QObject):
    video_loaded = Signal(dict, str, str, list)
    login_checked = Signal(str)
    error = Signal(str)
    download_done = Signal(str)
    # 📦 安定再生（一時キャッシュ再生）: 進捗 / 準備完了 / 失敗
    cache_progress = Signal(str)
    cache_ready = Signal(int, object, str, str, str, object, float, bool)
    cache_failed = Signal(int, str)
    # mpv の property_observer は libmpv の別スレッドから呼ばれるため、
    # そこから Qt のタイマーを直接張らず、メインスレッドへシグナルで渡す
    resume_requested = Signal(float)
    # 🔄 アプリ内アップデート: 確認結果 / ダウンロード進捗 / 準備完了 / 失敗
    # ワーカースレッドから GUI を触らないよう、必ずシグナル経由で戻す
    update_check_finished = Signal(object, str, bool)
    update_progress = Signal(int, str)
    update_ready = Signal(object)
    update_failed = Signal(str)


class LoginDialog(QDialog):
    """アプリ内完結のログイン専用ブラウザウィンドウ"""
    cookies_updated = Signal()

    def __init__(self, profile: QWebEngineProfile, captured_cookies: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("ニコニコ動画 ログイン（完了したら✕で閉じてね）")
        self.resize(900, 700)
        self.captured_cookies = captured_cookies
        self._closing_done = False

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        info = QLabel("ログイン後、右上✕で閉じるとプレミアム機能・高画質がすぐ反映されるよ！")
        done_btn = QPushButton("✅ ログイン完了（閉じる）")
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
        if "account.nicovideo.jp" in u:
            self._saw_login_page = True
            return
        if self._saw_login_page and "nicovideo.jp" in u:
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


class SettingsDialog(QDialog):
    """⚙ 設定: ログイン・最前面・文字サイズ・テーマを1つの窓にまとめる

    アプリ本体（NicoPlayerWindow）の状態をそのまま読み書きするだけの
    窓なので、各操作は host（本体）側のメソッドを呼びに行く。
    """

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setWindowTitle("⚙ 設定")
        self.setMinimumWidth(440)
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # --- 1. アカウント ---
        acc_box = QGroupBox("アカウント")
        acc_lay = QVBoxLayout(acc_box)
        acc_lay.setSpacing(6)
        self.account_lbl = QLabel("🔑 未ログイン")
        self.account_lbl.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.login_btn = QPushButton("ログイン画面を開く")
        self.login_btn.setCursor(Qt.PointingHandCursor)
        self.login_btn.setToolTip(
            "ニコニコ動画のログイン画面を開くよ\n"
            "（ログイン後、✕で閉じればプレミアム画質や履歴がすぐ使えるようになる）"
        )
        self.login_btn.clicked.connect(self.host.open_login_dialog)
        acc_lay.addWidget(self.account_lbl)
        acc_lay.addWidget(self.login_btn)
        root.addWidget(acc_box)

        # --- 2. ウィンドウ ---
        win_box = QGroupBox("ウィンドウ")
        win_lay = QVBoxLayout(win_box)
        self.ontop_chk = QCheckBox("📌 常に最前面に固定する")
        self.ontop_chk.setToolTip("ほかのソフトを使っていても、この窓（分離したパネルも）を一番前に出す")
        self.ontop_chk.toggled.connect(self.host.set_always_on_top)
        win_lay.addWidget(self.ontop_chk)
        root.addWidget(win_box)

        # --- 3. コメント文字サイズ ---
        size_box = QGroupBox("コメント文字サイズ")
        s_lay = QVBoxLayout(size_box)
        s_lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("コメント欄のサイズ:"))
        row1.addStretch(1)
        self.font_spin = QSpinBox()
        self.font_spin.setRange(10, 24)
        self.font_spin.setSingleStep(1)
        self.font_spin.setSuffix(" pt")
        self.font_spin.setFixedWidth(86)
        self.font_spin.setValue(getattr(host, "comment_font_size", 13))
        self.font_spin.valueChanged.connect(self._on_font_changed)
        row1.addWidget(self.font_spin)
        s_lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("動画上のコメントサイズ:"))
        row2.addStretch(1)
        s_lay.addLayout(row2)

        row3 = QHBoxLayout()
        # 10%刻みにするため、スライダーは 7〜15（=70%〜150%）で持つ
        self.scale_slider = QSlider(Qt.Horizontal)
        self.scale_slider.setRange(7, 15)
        self.scale_slider.setSingleStep(1)
        self.scale_slider.setPageStep(1)
        self.scale_slider.setTickPosition(QSlider.TicksBelow)
        self.scale_slider.setTickInterval(1)
        try:
            self.scale_slider.setValue(int(round(host.danmaku_scale * 10)))
        except Exception:
            self.scale_slider.setValue(10)
        self.scale_slider.valueChanged.connect(self._on_scale_changed)
        self.scale_lbl = QLabel(f"{self.scale_slider.value() * 10}%")
        self.scale_lbl.setFixedWidth(48)
        self.scale_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row3.addWidget(self.scale_slider, 1)
        row3.addWidget(self.scale_lbl)
        s_lay.addLayout(row3)
        root.addWidget(size_box)

        # --- 4. テーマ ---
        theme_box = QGroupBox("テーマ")
        t_lay = QVBoxLayout(theme_box)
        t_lay.setSpacing(6)
        self.theme_state_lbl = QLabel("現在: ☀ ライト")
        t_lay.addWidget(self.theme_state_lbl)
        t_row = QHBoxLayout()
        self.light_btn = QPushButton("☀ ライト")
        self.dark_btn = QPushButton("🌙 ダーク")
        for b in (self.light_btn, self.dark_btn):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(28)
        self.light_btn.clicked.connect(lambda: self.host.set_theme("light"))
        self.dark_btn.clicked.connect(lambda: self.host.set_theme("dark"))
        t_row.addWidget(self.light_btn)
        t_row.addWidget(self.dark_btn)
        t_lay.addLayout(t_row)
        root.addWidget(theme_box)

        # --- 5. アプリ情報 / アップデート ---
        info_box = QGroupBox("アプリ情報")
        info_lay = QVBoxLayout(info_box)
        info_lay.setSpacing(6)
        self.version_lbl = QLabel(f"バージョン: v{nico_api.CURRENT_VERSION}")
        self.version_lbl.setStyleSheet("font-weight: bold; font-size: 13px;")
        info_lay.addWidget(self.version_lbl)

        self.auto_update_chk = QCheckBox("起動時にアップデートを確認する")
        self.auto_update_chk.setToolTip(
            "新しいバージョンが出ていないかを起動時に1回だけ確認するよ\n"
            "（見つかっても勝手には更新しない。確認してから決められます）"
        )
        self.auto_update_chk.setChecked(bool(host.config.get("check_updates_on_startup", True)))
        self.auto_update_chk.toggled.connect(self.host.set_check_updates_on_startup)
        info_lay.addWidget(self.auto_update_chk)

        up_row = QHBoxLayout()
        self.update_btn = QPushButton("🔄 アップデートを確認")
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.clicked.connect(lambda: self.host.check_for_updates(manual=True))
        up_row.addWidget(self.update_btn)
        up_row.addStretch(1)
        info_lay.addLayout(up_row)

        self.update_status_lbl = QLabel("")
        self.update_status_lbl.setWordWrap(True)
        info_lay.addWidget(self.update_status_lbl)
        root.addWidget(info_box)

        root.addStretch(1)
        close_row = QHBoxLayout()
        close_row.addStretch(1)
        self.close_btn = QPushButton("閉じる")
        self.close_btn.setFixedHeight(28)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        close_row.addWidget(self.close_btn)
        root.addLayout(close_row)

        self.sync_from_host()

    # --- 本体の状態を窓へ反映 ---
    def sync_from_host(self):
        self.update_account(getattr(self.host, "_login_status", ""))
        self.update_theme(self.host.config.get("theme", "light"))
        try:
            self.font_spin.blockSignals(True)
            self.font_spin.setValue(getattr(self.host, "comment_font_size", 13))
            self.font_spin.blockSignals(False)
            self.scale_slider.blockSignals(True)
            self.scale_slider.setValue(max(7, min(15, int(round(self.host.danmaku_scale * 10)))))
            self.scale_slider.blockSignals(False)
            self.scale_lbl.setText(f"{self.scale_slider.value() * 10}%")
        except Exception:
            pass
        self.ontop_chk.blockSignals(True)
        self.ontop_chk.setChecked(bool(getattr(self.host, "_on_top", False)))
        self.ontop_chk.blockSignals(False)
        try:
            self.version_lbl.setText(f"バージョン: v{nico_api.CURRENT_VERSION}")
            self.auto_update_chk.blockSignals(True)
            self.auto_update_chk.setChecked(
                bool(self.host.config.get("check_updates_on_startup", True))
            )
            self.auto_update_chk.blockSignals(False)
        except Exception:
            pass

    # --- アップデート表示 ---
    def set_update_checking(self, checking: bool):
        try:
            self.update_btn.setEnabled(not checking)
            self.update_status_lbl.setText("確認中…" if checking else self.update_status_lbl.text())
        except Exception:
            pass

    def set_update_status(self, text: str):
        try:
            self.update_status_lbl.setText(text or "")
        except Exception:
            pass

    def show_update_result(self, text_good: bool, text: str):
        """手動チェックの結果を設定画面にも出す（色は簡易的に変える）"""
        self.set_update_status(("✅ " if text_good else "⚠ ") + text)

    def update_account(self, status: str):
        if status == "premium":
            self.account_lbl.setText("👑 プレミアム会員")
            self.account_lbl.setToolTip("プレミアム会員でログイン中（高画質・履歴などが使える）")
        elif status == "normal":
            self.account_lbl.setText("🟢 一般会員")
            self.account_lbl.setToolTip("一般会員でログイン中")
        elif not status:
            self.account_lbl.setText("… ログイン状態を確認中...")
            self.account_lbl.setToolTip("")
        else:
            self.account_lbl.setText("🔑 未ログイン")
            self.account_lbl.setToolTip("ログインするとプレミアム画質・履歴・フォロー新着が使えるよ")

    def update_theme(self, theme: str):
        dark = theme == "dark"
        self.theme_state_lbl.setText("現在: 🌙 ダーク" if dark else "現在: ☀ ライト")
        self.light_btn.blockSignals(True)
        self.dark_btn.blockSignals(True)
        self.light_btn.setChecked(not dark)
        self.dark_btn.setChecked(dark)
        self.light_btn.blockSignals(False)
        self.dark_btn.blockSignals(False)

    # --- 操作 ---
    def _on_font_changed(self, value: int):
        self.host.set_comment_font_size(value)

    def _on_scale_changed(self, value: int):
        pct = int(value) * 10
        self.scale_lbl.setText(f"{pct}%")
        self.host.set_danmaku_scale(pct)

    def closeEvent(self, event):
        # ✕ で閉じても破棄せず隠すだけ（次に開くとき同じ窓を使い回す）
        event.ignore()
        self.hide()


class NicoPlayerWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("ニコ動 ASS弾幕プレイヤー（統合版）")
        self.resize(1220, 700)

        self.signals = MainSignals()
        self.signals.video_loaded.connect(self.on_video_loaded)
        self.signals.login_checked.connect(self.on_login_checked)
        self.signals.error.connect(self.on_error)
        self.signals.download_done.connect(self.on_download_done)
        self.signals.resume_requested.connect(self._on_resume_requested)
        self.signals.cache_progress.connect(self.on_cache_progress)
        self.signals.cache_ready.connect(self.on_cache_ready)
        self.signals.cache_failed.connect(self.on_cache_failed)

        self.duration_sec = 0.0
        self.current_pos = None
        self.is_seeking = False
        self.is_fullscreen_mode = False
        self._was_maximized_before_fs = False
        self.current_url = ""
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
        self.config = nico_api.load_config()
        # コメント欄の文字サイズ（⚙ 設定で変更。未保存なら 13pt）
        try:
            self.comment_font_size = int(self.config.get("comment_font_size", 13))
        except (TypeError, ValueError):
            self.comment_font_size = 13
        self.comment_font_size = max(10, min(24, self.comment_font_size))
        self.ass_path = os.path.join(BASE_DIR, "_danmaku_temp.ass")
        # 実際に mpv へ渡している ASS（一時キャッシュ再生中はキャッシュ側を指す）
        self._play_ass_path = self.ass_path
        # 📦 安定再生（一時キャッシュ再生）用の状態
        self.cache_dir = os.path.join(tempfile.gettempdir(), "nico_player_cache")
        self._temp_video_path = None
        self._temp_ass_path = None
        self._playing_local = False
        self._cache_busy = False
        self._cache_token = 0
        # ⚙ 設定（ログイン・最前面・文字サイズ・テーマ）の表示用状態
        self._login_status = ""
        self._downloading = False
        self._on_top = False
        self.settings_dlg = None
        # 🔄 アプリ内アップデート用の状態
        self._update_check_running = False
        self._update_cancel = None
        self._update_progress_dlg = None
        # いま再生中の動画のコメント（弾幕サイズ変更で作り直すために保持）
        self.current_comments = []

        # WebEngine 永続プロファイル & Cookie キャプチャ
        self.web_profile = QWebEngineProfile("nico_profile", self)
        self.web_profile.setPersistentStoragePath(nico_api.PROFILE_DIR)
        self.web_profile.setPersistentCookiesPolicy(QWebEngineProfile.ForcePersistentCookies)
        self.captured_cookies = {}
        self._login_dlg = None

        store = self.web_profile.cookieStore()
        store.cookieAdded.connect(self._on_cookie_added)
        store.loadAllCookies()

        # --- UI 構築 ---
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        # 上部バー
        self.top_bar_widget = QWidget()
        top_bar = QHBoxLayout(self.top_bar_widget)
        top_bar.setContentsMargins(0, 0, 0, 0)
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("ニコニコ動画のURL または sm番号（例: sm41250626）")
        self.url_input.returnPressed.connect(lambda: self.load_video(self.url_input.text()))

        self.play_btn = QPushButton("▶ 再生")
        self.play_btn.setToolTip("読込・再生")
        self.play_btn.clicked.connect(lambda: self.load_video(self.url_input.text()))

        self.cache_play_btn = QPushButton("📦 安定再生")
        self.cache_play_btn.setToolTip(
            "ストリーミングが途中で止まる動画向け：\n"
            "一時フォルダに高速ダウンロードしてからローカル再生するよ\n"
            "（別の動画に切り替えるか、アプリを閉じると自動で消える）"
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

        self.vol_slider = QSlider(Qt.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(80)
        self.vol_slider.setFixedWidth(90)
        self.vol_slider.valueChanged.connect(self.change_volume)

        # ⚙ 設定: アカウント・最前面・文字サイズ・テーマを、
        # ドロップダウンメニューではなく専用の別ウィンドウにまとめる
        self.settings_btn = QPushButton("⚙")
        self.settings_btn.setToolTip("設定を開く（アカウント・最前面・文字サイズ・テーマ）")
        self.settings_btn.setFixedWidth(34)
        self.settings_btn.setCursor(Qt.PointingHandCursor)
        self.settings_btn.clicked.connect(self.open_settings)

        for b in (self.play_btn, self.cache_play_btn, self.save_btn,
                  self.danmaku_btn, self.settings_btn):
            b.setFixedHeight(28)
            b.setCursor(Qt.PointingHandCursor)

        top_bar.addWidget(self.url_input, 1)
        top_bar.addWidget(self.play_btn)
        top_bar.addWidget(self.cache_play_btn)
        top_bar.addWidget(self.save_btn)
        top_bar.addWidget(self.danmaku_btn)
        top_bar.addWidget(QLabel("🔊"))
        top_bar.addWidget(self.vol_slider)
        top_bar.addWidget(self.settings_btn)
        root.addWidget(self.top_bar_widget)

        # 中央スプリッター（左: 動画、右: 4タブパネル）
        self.splitter = QSplitter(Qt.Horizontal)
        self.video_container = QWidget()
        self.video_container.setStyleSheet("background-color: #000000;")
        self.video_container.setMinimumSize(480, 320)
        # mpv の映像を貼るため、ネイティブウィンドウを確実に作らせる
        self.video_container.setAttribute(Qt.WA_DontCreateNativeAncestors)
        self.video_container.setAttribute(Qt.WA_NativeWindow)
        self.video_container.installEventFilter(self)

        self.panel = SidePanelWidget()
        self.panel.setMinimumWidth(300)
        self.panel.play_requested.connect(self.load_video)
        self.panel.seek_requested.connect(self.seek_to)
        self.panel.detach_toggled.connect(self.set_panel_detached)
        self.panel.magnet_toggled.connect(self._on_magnet_toggled)
        self.panel.maximize_toggled.connect(self.toggle_maximize)

        self.detached_win = DetachedPanelWindow()
        self.detached_win.closed_to_dock.connect(lambda: self.set_panel_detached(False))

        self.fs_overlay = ExitFsOverlay()
        self.fs_overlay.exit_requested.connect(self.exit_video_fullscreen)

        self.splitter.addWidget(self.video_container)
        self.splitter.addWidget(self.panel)
        self.splitter.setSizes([840, 360])
        root.addWidget(self.splitter, 1)

        # 下部操作バー
        self.ctrl_bar_widget = QWidget()
        ctrl_bar = QHBoxLayout(self.ctrl_bar_widget)
        ctrl_bar.setContentsMargins(0, 0, 0, 0)
        ctrl_bar.setSpacing(6)
        self.pause_btn = QPushButton("⏸")
        self.pause_btn.setToolTip("再生 / 一時停止")
        self.pause_btn.setFixedWidth(40)
        self.pause_btn.clicked.connect(self.toggle_pause)

        self.back10_btn = QPushButton("⏪ 10秒")
        self.back10_btn.clicked.connect(lambda: self.seek_relative(-10))
        self.fwd10_btn = QPushButton("10秒 ⏩")
        self.fwd10_btn.clicked.connect(lambda: self.seek_relative(10))

        self.seek_slider = QSlider(Qt.Horizontal)
        self.seek_slider.setRange(0, 1000)
        self.seek_slider.sliderPressed.connect(self.on_seek_start)
        self.seek_slider.sliderReleased.connect(self.on_seek_end)

        self.time_label = QLabel("00:00 / 00:00")

        self.panel_toggle_btn = QPushButton("💬 パネル")
        self.panel_toggle_btn.setCheckable(True)
        self.panel_toggle_btn.setChecked(True)
        self.panel_toggle_btn.setToolTip("右パネルの表示 / 非表示を切り替え（最大化中でも動画だけにできるよ）")
        self.panel_toggle_btn.toggled.connect(self.toggle_panel_visible)

        self.win_max_btn = QPushButton("窓最大化")
        self.win_max_btn.setToolTip("ウィンドウ全体を最大化 / 元に戻す")
        self.win_max_btn.clicked.connect(self.toggle_maximize)

        self.full_btn = QPushButton("📺 全画面")
        self.full_btn.setToolTip("動画だけ全画面にする（Esc または F11 で戻る）")
        self.full_btn.clicked.connect(self.toggle_video_fullscreen)

        for b in (self.pause_btn, self.back10_btn, self.fwd10_btn,
                  self.panel_toggle_btn, self.win_max_btn, self.full_btn):
            b.setFixedHeight(28)
            b.setCursor(Qt.PointingHandCursor)

        ctrl_bar.addWidget(self.pause_btn)
        ctrl_bar.addWidget(self.back10_btn)
        ctrl_bar.addWidget(self.fwd10_btn)
        ctrl_bar.addWidget(self.seek_slider, 1)
        ctrl_bar.addWidget(self.time_label)
        ctrl_bar.addWidget(self.panel_toggle_btn)
        ctrl_bar.addWidget(self.win_max_btn)
        ctrl_bar.addWidget(self.full_btn)
        root.addWidget(self.ctrl_bar_widget)

        QShortcut(QKeySequence("Escape"), self, activated=self.exit_video_fullscreen)
        QShortcut(QKeySequence("F11"), self, activated=self.toggle_video_fullscreen)

        # mpv 初期化
        ytdlp_path = shutil.which("yt-dlp") or os.path.join(os.path.dirname(sys.executable), "Scripts", "yt-dlp.exe")
        mpv_kwargs = {
            "wid": str(int(self.video_container.winId())),
            "keep_open": "yes",
            "ytdl": True,
            "sub_auto": "no",
            "input_default_bindings": True,
            "input_vo_keyboard": True,
            "cache": "yes",
            "cache_on_disk": "no",
            "demuxer_max_bytes": "500MiB",
            "demuxer_readahead_secs": 120,
            "network_timeout": 30,
            "demuxer_lavf_o": "max_reload=1000",
            # HTTP/HLS レベルの自動再接続（値を "4xx,5xx" で渡すため [] で引用）
            "stream_lavf_o": (
                "reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,"
                "reconnect_on_http_error=[4xx,5xx],reconnect_delay_max=10"
            ),
            "log_handler": self._on_mpv_log,
            # 上の log_handler には warn 以上だけを流す（info/debug は出さない）
            "loglevel": "warn",
        }
        if os.path.exists(ytdlp_path):
            mpv_kwargs["script_opts"] = f"ytdl_hook-ytdl_path={ytdlp_path}"

        self.player = mpv.MPV(**mpv_kwargs)
        # HTTP/3 (QUIC) 起因で映像ストリームだけ切れるのを避けるため HTTP/2 を試す。
        # 対応していない libmpv ビルドでも落ちないように best-effort で設定する。
        try:
            self.player["curl-http-version"] = "2"
        except Exception:
            pass
        self.player.volume = 80
        self._apply_mpv_ytdl_options()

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
                self.duration_sec = float(val)

        @self.player.property_observer("eof-reached")
        def _obs_eof(_name, val):
            # このコールバックは libmpv のスレッドから来る。
            # QTimer.singleShot をここで張ってもイベントループが無く発火しないので、
            # メインスレッド側のスロットへシグナルで渡す。
            if (val and self.current_url and self.duration_sec > 15
                    and not self._playing_local):
                pos = self.current_pos or 0.0
                if 3.0 < pos < self.duration_sec - 5.0 and self._retry_count < 3:
                    self._retry_count += 1
                    print(f"[auto-resume] {pos:.1f}s で途中停止したため再接続するよ ({self._retry_count}/3)")
                    self.signals.resume_requested.emit(pos)

        @self.player.event_callback("end-file")
        def _obs_end_file(event):
            # 終了理由をログに残して、フリーズか停止かを切り分けられるようにする
            print(f"[mpv:end-file] {event}")

        # UI同期タイマー
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.sync_tick)
        self.timer.start(200)

        # 起動時ログイン状態チェック & テーマ適用 & 保存済みの文字サイズを適用
        self.apply_theme(self.config.get("theme", "light"))
        self.panel.set_comment_font_size(self.comment_font_size)
        QTimer.singleShot(800, self.refresh_login_status)
        # 起動後に 1 回だけ、新しいバージョンが出ていないかを静かに確認する
        # （設定でオフにできる。見つかっても勝手には更新せず、確認ダイアログを出す）
        if bool(self.config.get("check_updates_on_startup", True)):
            QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))
        # 前回の一時キャッシュが残っていたら掃除する（24時間より古いものだけ）
        threading.Thread(target=self._cleanup_old_cache, daemon=True).start()

    def _on_cookie_added(self, cookie):
        domain = cookie.domain()
        if "nicovideo.jp" not in domain:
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
        opts = "sub-langs=-all"
        if os.path.exists(nico_api.COOKIES_TXT_PATH):
            opts += ",cookies=nico_cookies.txt"
        self.player["ytdl-raw-options"] = opts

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
        self.settings_dlg.raise_()
        self.settings_dlg.activateWindow()

    # --- 🔄 アプリ内アップデート ---------------------------------------
    def set_check_updates_on_startup(self, enabled: bool):
        """設定の「起動時にアップデートを確認する」を保存する"""
        self.config["check_updates_on_startup"] = bool(enabled)
        nico_api.save_config(self.config)

    def check_for_updates(self, manual: bool = True):
        """GitHub Releases に新しいバージョンがあるか調べる（1回だけ・バックグラウンド）"""
        if self._update_check_running:
            if manual:
                QMessageBox.information(self, "アップデート確認", "いま確認中だよ。少しだけ待ってね。")
            return
        self._update_check_running = True
        if self.settings_dlg is not None:
            self.settings_dlg.set_update_checking(True)

        def worker():
            try:
                release = nico_api.fetch_latest_release()
                self.signals.update_check_finished.emit(release, "", manual)
            except nico_api.UpdateCheckError as e:
                self.signals.update_check_finished.emit(None, e.message, manual)
            except Exception as e:
                self.signals.update_check_finished.emit(
                    None, f"アップデートを確認できませんでした: {e}", manual
                )

        threading.Thread(target=worker, daemon=True).start()

    def on_update_check_finished(self, release, error: str, manual: bool):
        self._update_check_running = False
        if self.settings_dlg is not None:
            self.settings_dlg.set_update_checking(False)

        # リポジトリが非公開・リリース未作成・通信エラーのときは、
        # 起動時の自動チェックなら静かにスキップする（ダイアログを出さない）
        if error:
            _log(f"[update] 更新確認をスキップ: {error}")
            if self.settings_dlg is not None:
                self.settings_dlg.show_update_result(False, error)
            if manual:
                QMessageBox.information(self, "アップデート確認", error)
            return

        latest = (release or {}).get("version") or (release or {}).get("tag_name") or ""
        if release and nico_api.is_newer_version(latest, nico_api.CURRENT_VERSION):
            _log(f"[update] 新しいバージョン: v{latest} (現在 v{nico_api.CURRENT_VERSION})")
            if self.settings_dlg is not None:
                self.settings_dlg.show_update_result(True, f"新しいバージョン v{latest} があるよ")
            # 勝手にダウンロードはせず、必ず「今すぐ更新 / あとで」を選んでもらう
            self.show_update_dialog(release)
            return

        msg = f"最新版です（v{nico_api.CURRENT_VERSION}）。"
        if self.settings_dlg is not None:
            self.settings_dlg.show_update_result(True, msg)
        if manual:
            QMessageBox.information(self, "アップデート確認", msg)

    def show_update_dialog(self, release: dict):
        """新バージョンの案内（バージョン・リリースノート・選択肢）を出す"""
        latest = release.get("version") or release.get("tag_name") or ""
        frozen = nico_updater.is_frozen()

        dlg = QDialog(self)
        dlg.setWindowTitle("🔄 アップデートのお知らせ")
        dlg.setMinimumWidth(560)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(14, 14, 14, 12)
        lay.setSpacing(8)

        head = QLabel(f"新しいバージョン v{latest} が出ています！")
        head.setStyleSheet("font-size: 15px; font-weight: bold;")
        lay.addWidget(head)
        lay.addWidget(QLabel(f"いま: v{nico_api.CURRENT_VERSION}  →  最新: v{latest}"))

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
        page_btn = QPushButton("🌐 リリースページを開く")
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
        dlg.exec()

    def _start_self_update(self, release: dict):
        """「今すぐ更新」が選ばれたときだけ、ダウンロード〜差し替えを始める"""
        if not nico_updater.is_frozen():
            QMessageBox.information(
                self, "アップデート",
                "ソース版では自動更新できないよ。「git pull」で更新するか、"
                "GitHub Releases から exe 版を取得してください。",
            )
            return
        if not release.get("zip_url"):
            QMessageBox.warning(
                self, "アップデート",
                "リリースに配布用の zip が見つかりませんでした。\n"
                "GitHub のリリースページから手動でダウンロードしてください。",
            )
            return

        self._update_cancel = threading.Event()
        dlg = QProgressDialog("アップデートをダウンロードしています…", "キャンセル", 0, 100, self)
        dlg.setWindowTitle("🔄 アップデート")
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
                    release, progress=self._report_update_progress, cancel=self._update_cancel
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
        # 一拍おいてから終了する（ヘルパーはこのプロセスの終了を待っている）
        QTimer.singleShot(1500, QApplication.quit)

    def on_update_failed(self, message: str):
        self._update_cancel = None
        dlg = self._update_progress_dlg
        self._update_progress_dlg = None
        if dlg is not None:
            dlg.close()
        if message == "__cancelled__":
            _log("[update] ユーザーがアップデートを中止した")
            if self.settings_dlg is not None:
                self.settings_dlg.show_update_result(False, "アップデートを中止しました")
            return
        _log(f"[update] 失敗: {message}")
        if self.settings_dlg is not None:
            self.settings_dlg.show_update_result(False, "アップデートに失敗しました")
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
        nico_api.save_config(self.config)

    def set_danmaku_scale(self, percent: int):
        """動画上の弾幕サイズ（%）を保存し、再生中の動画へも即反映する"""
        try:
            percent = int(percent)
        except (TypeError, ValueError):
            return
        percent = max(50, min(200, percent))
        self.config["danmaku_scale"] = round(percent / 100.0, 2)
        nico_api.save_config(self.config)
        self._regenerate_danmaku()

    def _regenerate_danmaku(self):
        """今のコメントで ASS を作り直し、再生中の動画へもすぐ反映する"""
        comments = self.current_comments or []
        path = self._play_ass_path
        if not comments or not path:
            return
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
        """mpv に ASS を読み直させる（sub-reload が使えなければ sub-files 再設定）"""
        for call in (
            lambda: self.player.command("sub-reload"),
            lambda: self.player.sub_reload(),
        ):
            try:
                call()
                return
            except Exception:
                continue
        try:
            self.player["sub-files"] = [self._play_ass_path]
            self.player.sub_visibility = self.danmaku_btn.isChecked()
            self.player.sid = 1
        except Exception:
            pass

    def set_theme(self, theme: str):
        """テーマを指定して切替（設定にも保存し、設定ウィンドウにも反映）"""
        theme = "dark" if theme == "dark" else "light"
        self.config["theme"] = theme
        nico_api.save_config(self.config)
        self.apply_theme(theme)

    def open_login_dialog(self):
        # exec() のネストイベントループと WebEngine の破棄が競合してアプリが落ちるため、
        # ダイアログは1つだけ作って使い回し、閉じるときは破棄せず隠すだけにする
        if self._login_dlg is None:
            self._login_dlg = LoginDialog(self.web_profile, self.captured_cookies, self)
            self._login_dlg.cookies_updated.connect(self.refresh_login_status)
        self._login_dlg._closing_done = False
        self._login_dlg._saw_login_page = False
        if "account.nicovideo.jp" not in self._login_dlg.web.url().toString():
            self._login_dlg.web.setUrl(QUrl("https://account.nicovideo.jp/login"))
        self._login_dlg.show()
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
            self.detached_win.show()
            self.resize(max(640, self.width() - 360), self.height())
        else:
            self.detached_win.hide()
            self.panel.setParent(None)
            self.splitter.addWidget(self.panel)
            self.panel.set_detached_state(False)
            self.resize(self.width() + 360, self.height())
            self.splitter.setSizes([max(500, self.width() - 360), 360])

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

    def toggle_theme(self):
        cur = self.config.get("theme", "light")
        self.set_theme("dark" if cur == "light" else "light")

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
                QSplitter::handle { background-color: #2b2d31; }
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
            """)
        # QSS を貼り直すとウィジェットのフォントが初期化されることがあるので、
        # 設定中のコメント文字サイズを掛け直す（テーマ切替でサイズが戻らないように）
        self.panel.set_comment_font_size(self.comment_font_size)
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
        self.url_input.setText(url)
        self.current_url = url
        # 準備中の「📦 安定再生」があれば、その結果はもう古いので捨てる
        self._cache_token += 1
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
        self.play_btn.setEnabled(False)
        self.play_btn.setText("読込中...")
        self._apply_mpv_ytdl_options()
        # 復帰時に設定した start（開始位置）が残っていると通常再生が途中から
        # 始まってしまうので、新規読み込み時は必ずデフォルトに戻す
        try:
            self.player["start"] = "none"
        except Exception:
            pass

        def worker():
            try:
                detail, comments = nico_api.fetch_video_detail_and_comments(url)
                nico_api.build_ass_file(comments, self.ass_path, font_scale=self.danmaku_scale)
                self.signals.video_loaded.emit(detail, url, self.ass_path, comments)
            except Exception as e:
                self.signals.error.emit(str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_mpv_log(self, level, component, message):
        # ログは fatal/error/warn のみ。info 以下はノイズになるので捨てる
        if level not in ("fatal", "error", "warn"):
            return
        text = (message or "").strip()
        if not text:
            return
        print(f"[mpv:{level}] {component}: {text}", flush=True)

    def _on_resume_requested(self, sec: float):
        """メインスレッド上で自動復帰をスケジュールする（_obs_eof からシグナル経由で呼ばれる）"""
        QTimer.singleShot(200, lambda s=sec: self._resume_at(s))

    def _resume_at(self, sec: float):
        if not self.current_url:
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
        # 再接続時も yt-dlp のオプション（Cookie 等）を効かせ直す
        self._apply_mpv_ytdl_options()
        # play() してから seek する方式だと、映像トラックだけ 0 秒から開かれて
        # シークバーだけ先に進む（A/V が別々に開かれる）ことがあるため、
        # mpv の start オプションで「最初からこの秒数で開く」ように指定する
        try:
            self.player["start"] = f"{sec:.2f}"
        except Exception:
            pass
        self.player.play(self.current_url)
        self.player.pause = False

        def seek_worker():
            try:
                self.player.wait_until_playing(timeout=20)
                self.player.sid = 1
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
                if cur_f is None or abs(cur_f - sec) > 5.0:
                    print(f"[resume-seek-fallback] pos={cur_f} target={sec:.1f}s", flush=True)
                    self.player.seek(sec, reference="absolute")
            except Exception:
                pass
            finally:
                # start を戻さないと次の通常再生もその秒数から始まってしまう
                try:
                    self.player["start"] = "none"
                except Exception:
                    pass
                # シーク完了（または失敗）で監視を再開する
                self._is_resuming = False
                self._last_progress_time = time.monotonic()

        threading.Thread(target=seek_worker, daemon=True).start()

    def on_video_loaded(self, detail: dict, url: str, ass_path: str, comments: list):
        self.play_btn.setEnabled(True)
        self.play_btn.setText("▶ 再生")
        self.setWindowTitle(f"{detail.get('title', '')} - ニコ動プレイヤー")
        # ストリーミング再生へ戻ったので、前の一時キャッシュは手放す
        self._playing_local = False
        self._play_ass_path = ass_path
        self.current_comments = comments or []
        self._release_temp_cache(2.0)

        self.panel.set_video_detail(detail)
        self.panel.set_comments(comments)
        self.panel.switch_to_comment_tab()

        self.current_pos = None
        self._retry_count = 0
        self._avsync_retry_count = 0
        self._video_dry_since = None
        self._video_retry_count = 0
        self._audio_dry_since = None
        self._audio_retry_count = 0
        self._last_tick_pos = None
        self._last_progress_time = time.monotonic()
        self._is_resuming = False
        self._desync_since = None
        self.duration_sec = float(detail.get("duration") or 0.0)
        if self.duration_sec > 0:
            dm, ds = divmod(int(self.duration_sec), 60)
            self.time_label.setText(f"00:00 / {dm:02d}:{ds:02d}")

        # 前回の復帰処理で設定した start が残っていないようにリセットする
        try:
            self.player["start"] = "none"
        except Exception:
            pass
        self.player["sub-files"] = [ass_path]
        self.player.sub_visibility = self.danmaku_btn.isChecked()
        self.player.play(url)
        self.player.pause = False

        def select_sub():
            try:
                self.player.wait_until_playing()
                self.player.sid = 1
            except Exception:
                pass

        threading.Thread(target=select_sub, daemon=True).start()

    def on_error(self, msg: str):
        self.play_btn.setEnabled(True)
        self.play_btn.setText("▶ 再生")
        if self._downloading:
            self._set_downloading(False)
        if not self._cache_busy:
            self.cache_play_btn.setEnabled(True)
            self.cache_play_btn.setText("📦 安定再生")
        QMessageBox.warning(self, "エラー", msg)

    def _set_downloading(self, downloading: bool):
        """上部バーの「⬇ 動画を保存」を保存中 / 通常に切り替える"""
        self._downloading = downloading
        if downloading:
            self.save_btn.setEnabled(False)
            self.save_btn.setText("…")
            self.save_btn.setToolTip("保存中...（終わると通知するよ）")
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
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
                self.signals.download_done.emit(nico_api.DOWNLOAD_DIR)
            except Exception as e:
                self.signals.error.emit(f"保存エラー: {e}")

        threading.Thread(target=worker, daemon=True).start()

    def on_download_done(self, save_dir: str):
        self._set_downloading(False)
        QMessageBox.information(self, "保存完了", f"動画を保存したよ！\n{save_dir}")

    # --- 📦 安定再生（ローカル一時キャッシュ再生） ---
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
        """📦 安定再生: yt-dlp で一時フォルダへ落としてからローカル再生する"""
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
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                local_path = self._cached_file_from_info(info, cache_dir, vid)
                if not local_path or not os.path.exists(local_path):
                    raise RuntimeError(
                        "一時ファイルの作成に失敗したよ（ffmpeg が入っているか確認してね）"
                    )

                if same_video:
                    detail, comments, ass_path = None, None, cur_ass
                else:
                    self.signals.cache_progress.emit("情報取得中...")
                    detail, comments = nico_api.fetch_video_detail_and_comments(url)
                    ass_path = os.path.join(cache_dir, f"{vid}_{int(time.time() * 1000)}.ass")
                    nico_api.build_ass_file(comments, ass_path, font_scale=self.danmaku_scale)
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
        self.cache_play_btn.setText("📦 安定再生")
        if token != self._cache_token:
            return
        self.signals.error.emit(f"安定再生の準備に失敗: {msg}")

    def on_cache_ready(self, token: int, detail, url: str, local_path: str,
                       ass_path: str, comments, resume_pos: float, is_new: bool):
        self._cache_busy = False
        self.cache_play_btn.setEnabled(True)
        self.cache_play_btn.setText("📦 安定再生")

        if token != self._cache_token:
            # 準備中に別の動画へ切り替わっていたら、作ったファイルは捨てる
            self._schedule_delete(local_path, 1.0)
            if is_new and ass_path:
                self._schedule_delete(ass_path, 1.0)
            return
        if not local_path or not os.path.exists(local_path):
            self.signals.error.emit("安定再生の一時ファイルが見つからなかったよ")
            return

        old_video, old_ass = self._temp_video_path, self._temp_ass_path
        self._temp_video_path = local_path
        if is_new:
            self._temp_ass_path = ass_path
            self._play_ass_path = ass_path
            self.current_comments = comments or []
            self.current_url = url
            self.setWindowTitle(f"{detail.get('title', '')} - ニコ動プレイヤー")
            self.panel.set_video_detail(detail)
            self.panel.set_comments(comments or [])
            self.panel.switch_to_comment_tab()
            self.duration_sec = float(detail.get("duration") or 0.0)
            self.current_pos = None

        # ローカルファイルなのでフリーズ監視・自動復帰は止める
        self._retry_count = 0
        self._avsync_retry_count = 0
        self._video_retry_count = 0
        self._video_dry_since = None
        self._audio_retry_count = 0
        self._audio_dry_since = None
        self._desync_since = None
        self._last_tick_pos = None
        self._last_progress_time = time.monotonic()
        self._is_resuming = False

        resume_from = float(resume_pos or 0.0)
        if resume_from <= 2.0:
            resume_from = 0.0
        try:
            self.player["start"] = f"{resume_from:.2f}" if resume_from > 0 else "none"
        except Exception:
            pass
        self.player["sub-files"] = [self._play_ass_path]
        self.player.sub_visibility = self.danmaku_btn.isChecked()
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

        def after_open():
            try:
                self.player.wait_until_playing(timeout=20)
                self.player.sid = 1
            except Exception:
                pass
            finally:
                # start が残ると次の再生も途中から始まってしまうので戻す
                try:
                    self.player["start"] = "none"
                except Exception:
                    pass

        threading.Thread(target=after_open, daemon=True).start()

    def sync_tick(self):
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
        if paused or self._is_resuming:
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
        if paused or self._is_resuming or self.is_seeking:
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
        if paused or self._is_resuming or self.is_seeking or self._playing_local:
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
            if video_dur >= 5.0 and audio_dur <= 0.3:
                if self._audio_dry_since is None:
                    self._audio_dry_since = now
                elif (now - self._audio_dry_since >= 2.0
                        and self._audio_retry_count < 3):
                    self._audio_retry_count += 1
                    self._audio_dry_since = None
                    self._last_progress_time = now
                    print(f"[audio-dry-resume] pos={pos:.1f}s v_cache={video_dur:.2f}s a_cache={audio_dur:.2f}s", flush=True)
                    self._resume_at(pos)
            else:
                self._audio_dry_since = None
        else:
            # キャッシュ状態が取れないときは判定せず、古い計測を残さない
            self._video_dry_since = None
            self._audio_dry_since = None

        self.panel.highlight_comment_at(pos)
        pm, ps = divmod(int(pos), 60)
        if dur and dur > 0:
            if not self.is_seeking:
                self.seek_slider.setValue(int(min(1.0, pos / dur) * 1000))
            dm, ds = divmod(int(dur), 60)
            self.time_label.setText(f"{pm:02d}:{ps:02d} / {dm:02d}:{ds:02d}")
        else:
            self.time_label.setText(f"{pm:02d}:{ps:02d} / --:--")

    def _toggle_pause_debounced(self):
        """クリックが mpv と Qt の両方から届いても二重に切り替えないようにする"""
        now = time.monotonic()
        if now - self._last_click_toggle < 0.25:
            return
        self._last_click_toggle = now
        try:
            self.toggle_pause()
        except Exception as e:
            print(f"[click] 再生/一時停止の切り替えに失敗: {e}")

    def eventFilter(self, obj, event):
        if obj is self.video_container:
            if (event.type() == QEvent.Type.MouseButtonPress
                    and event.button() == Qt.LeftButton):
                self._toggle_pause_debounced()
        return super().eventFilter(obj, event)

    def toggle_pause(self):
        self.player.pause = not bool(self.player.pause)
        self._sync_pause_button()

    def _sync_pause_button(self):
        """再生中は ⏸、一時停止中は ▶ を下部バーに出す"""
        try:
            paused = bool(self.player.pause)
        except Exception:
            return
        text = "▶" if paused else "⏸"
        if self.pause_btn.text() != text:
            self.pause_btn.setText(text)

    def toggle_danmaku(self, checked: bool):
        self.player.sub_visibility = checked
        self.danmaku_btn.setToolTip(
            "弾幕コメント: ON（押すと OFF）" if checked else "弾幕コメント: OFF（押すと ON）"
        )

    def change_volume(self, val: int):
        self.player.volume = val

    def seek_to(self, sec: float):
        self.player.seek(sec, reference="absolute")

    def seek_relative(self, delta: float):
        self.player.seek(delta, reference="relative")

    def on_seek_start(self):
        self.is_seeking = True

    def on_seek_end(self):
        self.is_seeking = False
        dur = self.player.duration or self.duration_sec
        if dur and dur > 0:
            target = (self.seek_slider.value() / 1000.0) * dur
            self.player.seek(target, reference="absolute")

    def closeEvent(self, event):
        self.timer.stop()
        try:
            self.fs_overlay.hide()
            self.detached_win.hide()
            if self._login_dlg is not None:
                self._login_dlg.hide()
            self.player.terminate()
        except Exception:
            pass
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
        event.accept()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = NicoPlayerWindow()
    win.show()
    sys.exit(app.exec())
