"""アプリ内アップデートの確認処理と、メイン画面に出す更新のお知らせ

nico_player.py から使う。mpv や WebEngine には依存しないので、テストでは
Qt（オフスクリーン）だけでも動かせる。

「確認中…」のまま終わらない不具合の再発防止のため、確認の状態
（確認中かどうか・状態ラベルに出す文言・見つかった最新リリース）は
このクラスだけが持ち、結果は必ず checking_changed(False) を経てから
各シグナルで通知する。GUI 側はシグナルを接続するだけでよい。

確認処理はワーカースレッドで動くが、GUI を触るのはシグナル経由
（Qt がメインスレッドへ配送する）だけにしてある。
"""

import threading

from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtWidgets import QPushButton, QSizePolicy

import nico_api

# 確認が返ってこないまま「確認中」が残り続けないよう、この時間で打ち切る
CHECK_TIMEOUT_MS = 60000

STATUS_CHECKING = "確認中です。"
STATUS_UP_TO_DATE = "最新版です（v{}）。"
STATUS_NEW_VERSION = "新しいバージョン v{} があります。"


class UpdateChecker(QObject):
    """GitHub Releases の最新版を調べ、結果をシグナルで知らせる"""

    # 確認中かどうか（開始で True、終了で必ず False）
    checking_changed = Signal(bool)
    # 設定画面の状態ラベルに出す文言
    status_changed = Signal(str)
    # 新しいバージョンあり: (release, manual)
    new_version_available = Signal(object, bool)
    # 最新版だった: (manual)
    up_to_date = Signal(bool)
    # 確認できなかった: (画面に出せるメッセージ, manual)
    failed = Signal(str, bool)

    def __init__(self, parent=None, fetch=None):
        # 第1引数は QObject の親（`UpdateChecker(self)` と書けるようにする）。
        # 以前は第1引数が fetch だったため、`UpdateChecker(self)` が
        # ウィンドウを fetch 関数として掴み、起動時の確認が
        # 「'NicoPlayerWindow' object is not callable」で必ず失敗していた。
        if parent is not None and not isinstance(parent, QObject):
            # 旧い呼び方（UpdateChecker(fetch) のように関数を1つ渡す）や
            # QObject でない値にも落ちないようにする
            if callable(parent) and fetch is None:
                parent, fetch = None, parent
            else:
                parent = None
        super().__init__(parent)
        # テストで差し替えられるように保持する（関数以外は既定に戻す）
        self._fetch = fetch if callable(fetch) else nico_api.fetch_latest_release
        self._checking = False
        self._status = ""
        self._latest_release = None
        self._manual = True
        # タイムアウトと完了が二重に走らないようにするための世代番号
        self._token = 0
        # 確認が返らないときに「確認中」を解除するためのタイマー
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timer)
        self._timer_token = 0

    # ------------------------------------------------------------- 状態
    @property
    def checking(self) -> bool:
        return self._checking

    @property
    def status_text(self) -> str:
        return self._status

    @property
    def latest_release(self) -> dict:
        """新バージョンが見つかっているときのリリース情報（無ければ None）"""
        return self._latest_release

    def set_status(self, text: str):
        """状態ラベルの文言を外から更新する（ダウンロード中止・失敗の表示など）"""
        self._status = text or ""
        self.status_changed.emit(self._status)

    def _set_checking(self, checking: bool):
        self._checking = bool(checking)
        self.checking_changed.emit(self._checking)

    # ------------------------------------------------------------- 実行
    def check(self, manual: bool = True) -> bool:
        """確認を開始する。開始できたら True、すでに確認中なら False"""
        if self._checking:
            return False
        self._token += 1
        token = self._token
        self._manual = bool(manual)
        self._set_checking(True)
        self.set_status(STATUS_CHECKING)
        # fetch が返らない場合でも「確認中」を必ず解除する
        # （タイマーはメインスレッドで動くので、ワーカーからは触らない）
        self._timer_token = token
        self._timer.start(CHECK_TIMEOUT_MS)

        def worker():
            try:
                release = self._fetch()
            except nico_api.UpdateCheckError as e:
                self._finish(token, None, e.message, manual)
            except Exception as e:  # 想定外の例外も握りつぶさず画面に出す
                self._finish(
                    token, None,
                    f"アップデートを確認できませんでした: {e}", manual,
                )
            else:
                self._finish(token, release, "", manual)

        threading.Thread(target=worker, daemon=True).start()
        return True

    def _on_timer(self):
        # 別の確認が始まっていれば、古いタイマーは無視する
        if not self._checking or self._timer_token != self._token:
            return
        self._on_timeout(self._token)

    def _on_timeout(self, token: int):
        if token != self._token or not self._checking:
            return
        self._finish(
            token, None,
            "アップデートの確認が時間内に完了しませんでした。"
            "通信状況を確認して、もう一度お試しください。",
            self._manual,
        )

    def _finish(self, token: int, release, error: str, manual: bool):
        """ワーカースレッド／タイムアウトのどちらから来ても一度だけ完了させる"""
        if token != self._token:
            return
        self._token += 1  # 同じ確認の二重完了を防ぐ
        # どの経路（404・通信エラー・正常）でも必ず「確認中」を解除する
        self._set_checking(False)

        if error:
            self._latest_release = None
            self.set_status(error)
            self.failed.emit(error, manual)
            return

        if not isinstance(release, dict):
            # 想定外の形（None・真偽値など）が返ってきても止まらない
            self._latest_release = None
            self.set_status("GitHub の応答を読み取れませんでした。")
            self.failed.emit("GitHub の応答を読み取れませんでした。", manual)
            return

        latest = release.get("version") or release.get("tag_name") or ""
        if nico_api.is_newer_version(latest, nico_api.CURRENT_VERSION):
            self._latest_release = release
            self.set_status(STATUS_NEW_VERSION.format(latest))
            self.new_version_available.emit(release, manual)
            return

        self._latest_release = None
        self.set_status(STATUS_UP_TO_DATE.format(nico_api.CURRENT_VERSION))
        self.up_to_date.emit(manual)


class UpdateNotice(QPushButton):
    """右パネル（SidePanelWidget）の一番下に出す更新のお知らせ

    新しいバージョンが見つかったときだけ表示し、通常時は非表示のまま
    場所を取らない。押すと更新の確認ダイアログを開く。
    """

    def __init__(self, parent=None):
        super().__init__("", parent)
        self.setObjectName("updateNotice")
        self.setFlat(True)
        # レイアウトでは文字の高さだけを使う
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)
        self.apply_theme("light")
        self.hide()

    def apply_theme(self, theme: str):
        """ライト / ダークのテーマに合わせて文字色を整える"""
        if theme == "dark":
            color, hover = "#7ec0ff", "#a9d4ff"
        else:
            color, hover = "#0a66c2", "#084c8d"
        self.setStyleSheet(
            "QPushButton {"
            f"  color: {color};"
            "  background: transparent;"
            "  border: none;"
            "  padding: 0 2px;"
            "  font-size: 12px;"
            "  text-align: right;"
            "}"
            f"QPushButton:hover {{ color: {hover}; text-decoration: underline; }}"
        )

    def show_version(self, version: str):
        version = (version or "").strip()
        self.setText(f"アップデートがあります（v{version}）")
        self.setToolTip(
            f"新しいバージョン v{version} が公開されています。"
            "クリックすると更新の確認を開きます。"
        )
        self.show()

    def clear_version(self):
        self.setText("")
        self.setToolTip("")
        self.hide()
