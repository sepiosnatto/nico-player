"""設定ウィンドウ（⚙）

アプリ本体（NicoPlayerWindow）の状態をそのまま読み書きするだけの窓なので、
各操作は host（本体）側のメソッドを呼びに行く。

nico_player.py から切り離してあるのは、更新確認まわりの表示を
mpv や WebEngine 抜きでテストできるようにするため。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGroupBox,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton, QScrollArea,
    QSlider, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

import nico_api
import nico_ng
import nico_vo


def _log(line: str):
    """コンソールを持たない起動でも落ちないように出す（失敗の記録用）"""
    try:
        print(line, flush=True)
    except Exception:
        pass


class _blocked_signals:
    """with の間だけウィジェットの信号を止め、失敗しても必ず解除する

    blockSignals(True) の後に例外が出ると信号が止まったままになり、
    以後の操作が本体へ伝わらなくなるため、解除は finally で保証する。
    """

    def __init__(self, widget):
        self._widget = widget

    def __enter__(self):
        self._widget.blockSignals(True)
        return self._widget

    def __exit__(self, *exc):
        self._widget.blockSignals(False)
        return False


def _saved_verbose(host) -> bool:
    """本体があればその値を、無ければ保存済み設定を読む（設定窓の初期値）"""
    try:
        return bool(host.config.get("mpv_verbose_log", False))
    except Exception:
        return False


class SettingsDialog(QDialog):
    """設定: 基本・コメント・再生・ログ・アプリ情報のタブに分けてまとめる"""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setWindowTitle("設定")
        self.setMinimumWidth(440)
        self.setModal(False)

        # 設定項目が増えて1画面に収まらなくなったため、用途ごとにタブへ分ける。
        # 各タブの中身はスクロールできる箱に入れ、小さい画面でも届くようにする。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        def make_tab(title):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            page = QWidget()
            scroll.setWidget(page)
            lay = QVBoxLayout(page)
            lay.setContentsMargins(12, 12, 12, 12)
            lay.setSpacing(10)
            self.tabs.addTab(scroll, title)
            return lay

        basic_lay = make_tab("基本")
        comment_lay = make_tab("コメント")
        playback_lay = make_tab("再生・ログ")
        info_tab_lay = make_tab("アプリ情報")

        # --- 1. アカウント ---
        acc_box = QGroupBox("アカウント")
        acc_lay = QVBoxLayout(acc_box)
        acc_lay.setSpacing(6)
        self.account_lbl = QLabel("未ログイン")
        self.account_lbl.setStyleSheet("font-weight: bold; font-size: 14px;")
        self.login_btn = QPushButton("ログイン画面を開く")
        self.login_btn.setCursor(Qt.PointingHandCursor)
        self.login_btn.setToolTip(
            "ニコニコ動画のログイン画面を開きます。\n"
            "ログイン後にウィンドウを閉じると、プレミアム画質や履歴が使えるようになります。"
        )
        self.login_btn.clicked.connect(self.host.open_login_dialog)
        acc_lay.addWidget(self.account_lbl)
        acc_lay.addWidget(self.login_btn)
        basic_lay.addWidget(acc_box)

        # --- 2. ウィンドウ ---
        win_box = QGroupBox("ウィンドウ")
        win_lay = QVBoxLayout(win_box)
        self.ontop_chk = QCheckBox("常に最前面に固定する")
        self.ontop_chk.setToolTip(
            "ほかのソフトを使っているときも、このウィンドウ（分離したパネルを含む）を最前面に表示します。"
        )
        self.ontop_chk.toggled.connect(self.host.set_always_on_top)
        win_lay.addWidget(self.ontop_chk)
        basic_lay.addWidget(win_box)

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
        comment_lay.addWidget(size_box)

        # --- 4. コメント NG（共有 NG + 自分の NG）---
        # 公式のコメント非表示レベル（score のしきい値）と、自分の NG を
        # 1 つの欄にまとめる。どの操作もすぐコメント欄・弾幕に反映される。
        ng_box = QGroupBox("コメント NG")
        ng_lay = QVBoxLayout(ng_box)
        ng_lay.setSpacing(6)

        level_row = QHBoxLayout()
        level_row.addWidget(QLabel("共有 NG（コメントスコア）:"))
        level_row.addStretch(1)
        self.ng_level_combo = QComboBox()
        for value, label, threshold in nico_ng.SHARED_NG_LEVELS:
            text = label if threshold is None else f"{label}（{threshold:,} 以下）"
            self.ng_level_combo.addItem(text, value)
        self.ng_level_combo.setToolTip(
            "ニコニコ動画のコメントスコア（score）による非表示レベルです。\n"
            "オフ: スコアで隠しません\n"
            "弱: -10000 以下のコメントを非表示\n"
            "中: -4800 以下を非表示（既定）\n"
            "強: -1000 以下を非表示\n"
            "設定するとコメント欄と弾幕の両方にすぐ反映されます。"
        )
        self.ng_level_combo.currentIndexChanged.connect(self._on_ng_level_changed)
        level_row.addWidget(self.ng_level_combo)
        ng_lay.addLayout(level_row)

        ng_note = QLabel(
            "右パネルのコメント一覧で行を右クリックすると、その本文をそのまま "
            "「NG ワード」に、その投稿者を「NG ユーザーID」に追加できます。")
        ng_note.setWordWrap(True)
        ng_note.setStyleSheet("color: #888888; font-size: 11px;")
        ng_lay.addWidget(ng_note)

        ng_lay.addWidget(QLabel("NG ワード（本文に含まれていたら隠す）:"))
        self.ng_word_list = QListWidget()
        self.ng_word_list.setFixedHeight(84)
        self.ng_word_list.setToolTip(
            "NG ワードの一覧。大文字小文字・全角半角の違いは無視します。\n"
            "/キーワード/ のように / で囲むと正規表現として使えます。")
        ng_lay.addWidget(self.ng_word_list)

        word_row = QHBoxLayout()
        self.ng_word_input = QLineEdit()
        self.ng_word_input.setPlaceholderText("NG ワードを入力（例: 荒らし /事前/）")
        self.ng_word_input.returnPressed.connect(self._on_ng_word_added)
        self.ng_word_add_btn = QPushButton("追加")
        self.ng_word_add_btn.setFixedWidth(56)
        self.ng_word_add_btn.clicked.connect(self._on_ng_word_added)
        self.ng_word_del_btn = QPushButton("削除")
        self.ng_word_del_btn.setFixedWidth(56)
        self.ng_word_del_btn.setToolTip("一覧で選んだ NG ワードを外します")
        self.ng_word_del_btn.clicked.connect(self._on_ng_word_removed)
        word_row.addWidget(self.ng_word_input, 1)
        word_row.addWidget(self.ng_word_add_btn)
        word_row.addWidget(self.ng_word_del_btn)
        ng_lay.addLayout(word_row)

        ng_lay.addWidget(QLabel("NG ユーザーID（投稿者のIDで隠す）:"))
        self.ng_user_list = QListWidget()
        self.ng_user_list.setFixedHeight(84)
        self.ng_user_list.setToolTip(
            "NG ユーザーIDの一覧。コメント一覧の右クリック「この投稿者を NG に追加」\n"
            "や、ここに直接 ID を入力して追加できます。")
        ng_lay.addWidget(self.ng_user_list)

        user_row = QHBoxLayout()
        self.ng_user_input = QLineEdit()
        self.ng_user_input.setPlaceholderText("ユーザーIDを入力（例: 12345）")
        self.ng_user_input.returnPressed.connect(self._on_ng_user_added)
        self.ng_user_add_btn = QPushButton("追加")
        self.ng_user_add_btn.setFixedWidth(56)
        self.ng_user_add_btn.clicked.connect(self._on_ng_user_added)
        self.ng_user_del_btn = QPushButton("削除")
        self.ng_user_del_btn.setFixedWidth(56)
        self.ng_user_del_btn.setToolTip("一覧で選んだ NG ユーザーIDを外します")
        self.ng_user_del_btn.clicked.connect(self._on_ng_user_removed)
        user_row.addWidget(self.ng_user_input, 1)
        user_row.addWidget(self.ng_user_add_btn)
        user_row.addWidget(self.ng_user_del_btn)
        ng_lay.addLayout(user_row)
        comment_lay.addWidget(ng_box)

        # --- 4. テーマ ---
        theme_box = QGroupBox("テーマ")
        t_lay = QVBoxLayout(theme_box)
        t_lay.setSpacing(6)
        self.theme_state_lbl = QLabel("現在: ライト")
        t_lay.addWidget(self.theme_state_lbl)
        t_row = QHBoxLayout()
        self.light_btn = QPushButton("ライト")
        self.dark_btn = QPushButton("ダーク")
        for b in (self.light_btn, self.dark_btn):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(28)
        self.light_btn.clicked.connect(lambda: self.host.set_theme("light"))
        self.dark_btn.clicked.connect(lambda: self.host.set_theme("dark"))
        t_row.addWidget(self.light_btn)
        t_row.addWidget(self.dark_btn)
        t_lay.addLayout(t_row)
        basic_lay.addWidget(theme_box)

        # --- 5. 再生（GPU） ---
        # 「やっぱり重たい、本当に GPU になってる？」に、ターミナルを見なくても
        # 答えられるように、直近の再生で mpv が実際に使ったデコーダを出す。
        gpu_box = QGroupBox("再生（GPU）")
        g_lay = QVBoxLayout(gpu_box)
        g_lay.setSpacing(4)

        # 映像出力方式の切替（vo=gpu + gpu-api=d3d11 で映像が 1fps まで落ちた
        # 実機の切り分け用）。vo は mpv の起動時オプションなので、変更は
        # 設定に保存だけして次回起動から反映する。
        vo_row = QHBoxLayout()
        vo_row.addWidget(QLabel("映像出力:"))
        vo_row.addStretch(1)
        self.vo_combo = QComboBox()
        # 値と並びは nico_vo.VO_MODES と同じ（定義を一か所にまとめてある）
        for label, value in nico_vo.VO_MODE_LABELS:
            self.vo_combo.addItem(label, value)
        self.vo_combo.setToolTip(
            "映像の描画方法（mpv の vo）を選びます。\n"
            "自動（mpv お任せ）: vo / gpu-api を指定せず mpv の既定に任せる（推奨）\n"
            "GPU / Direct3D 11: vo=gpu + gpu-api=d3d11（Windows 向け）\n"
            "GPU / OpenGL: vo=gpu + gpu-api=opengl\n"
            "Direct3D（軽量・互換）: vo=direct3d（古い環境向け）\n"
            "※変更はアプリを再起動すると反映されます。"
        )
        current_vo = getattr(host, "vo_mode", None) or getattr(host, "VO_DEFAULT", "auto")
        vo_idx = self.vo_combo.findData(current_vo)
        if vo_idx >= 0:
            self.vo_combo.setCurrentIndex(vo_idx)
        self.vo_combo.currentIndexChanged.connect(self._on_vo_mode_changed)
        vo_row.addWidget(self.vo_combo)
        g_lay.addLayout(vo_row)

        self.vo_note_lbl = QLabel("※映像出力の変更はアプリ再起動後に反映されます。")
        self.vo_note_lbl.setWordWrap(True)
        self.vo_note_lbl.setStyleSheet("color: #888888; font-size: 11px;")
        g_lay.addWidget(self.vo_note_lbl)

        # デコード方式の切替（auto で GPU に乗らない環境で auto-copy / no を
        # すぐ試せるようにする）。変更は設定に保存し、次の再生・シークから反映。
        hw_row = QHBoxLayout()
        hw_row.addWidget(QLabel("デコード方式:"))
        hw_row.addStretch(1)
        self.hwdec_combo = QComboBox()
        for label, value in (
            ("自動（auto）", "auto"),
            ("コピーバック（auto-copy）", "auto-copy"),
            ("D3D11 コピーバック（d3d11va-copy）", "d3d11va-copy"),
            ("D3D11（d3d11va）", "d3d11va"),
            ("自動・安全のみ（auto-safe）", "auto-safe"),
            ("無効・CPU（no）", "no"),
        ):
            self.hwdec_combo.addItem(label, value)
        self.hwdec_combo.setToolTip(
            "動画のデコード方法を選びます。\n"
            "auto: GPU デコードを試す（推奨）\n"
            "auto-copy: GPU でデコードしてからメモリにコピーする（映像が乱れるとき用）\n"
            "d3d11va-copy: Windows の D3D11 デコーダ（コピーバック）を名指しで使う\n"
            "d3d11va: Windows の D3D11 デコーダを名指しで使う（auto で GPU に乗らないとき）\n"
            "auto-safe: 安全とされるデコーダのみ使う\n"
            "no: CPU でデコードする\n"
            "変更は次の再生・シークから反映されます。"
        )
        current = getattr(host, "hwdec_mode", None) or getattr(host, "HWDEC_DEFAULT", "auto")
        idx = self.hwdec_combo.findData(current)
        if idx >= 0:
            self.hwdec_combo.setCurrentIndex(idx)
        self.hwdec_combo.currentIndexChanged.connect(self._on_hwdec_changed)
        hw_row.addWidget(self.hwdec_combo)
        g_lay.addLayout(hw_row)

        self.diag_lbl = QLabel("再生状態: 未再生")
        self.diag_lbl.setWordWrap(True)
        self.diag_lbl.setStyleSheet("font-size: 12px;")
        self.diag_detail_lbl = QLabel("")
        self.diag_detail_lbl.setWordWrap(True)
        self.diag_detail_lbl.setStyleSheet("color: #888888; font-size: 11px;")
        self.diag_detail_lbl.setToolTip(
            "動画を再生すると、mpv が実際に使っているデコーダを表示します。\n"
            "hwdec が no ならソフトウェアデコード（CPU）で動いています。\n"
            "ターミナルにも [mpv:diag] で同じ内容を1回だけ出します。"
        )
        self.diag_lbl.setToolTip(self.diag_detail_lbl.toolTip())
        g_lay.addWidget(self.diag_lbl)
        g_lay.addWidget(self.diag_detail_lbl)
        playback_lay.addWidget(gpu_box)

        # --- 6. ログ（切り分け用） ---
        # 「特定の秒数で映像だけ止まる」の原因を調べるとき、ターミナルを開かずに
        # チェックひとつで詳細ログを残せるようにする（EXE 起動だとコンソールが無い）。
        log_box = QGroupBox("ログ（切り分け用）")
        log_lay = QVBoxLayout(log_box)
        log_lay.setSpacing(4)
        self.verbose_chk = QCheckBox("再生の詳細ログを出す（デバッグ）")
        self.verbose_chk.setToolTip(
            "通常再生で映像が止まるときの原因を調べるためのログです。\n"
            "チェックすると、mpv の詳しいログと1秒ごとの再生状態（[diag:tick]）を\n"
            "nico_verbose.log に書き出します。この画面を閉じて再生しても反映されます。\n"
            "ふだんはオフのままで構いません。"
        )
        self.verbose_chk.setChecked(bool(getattr(host, "mpv_verbose", _saved_verbose(host))))
        self.verbose_chk.toggled.connect(self._on_verbose_changed)
        log_lay.addWidget(self.verbose_chk)
        self.verbose_path_lbl = QLabel(
            "チェックすると、nico_verbose.log（アプリと同じフォルダ）に書き出します。")
        self.verbose_path_lbl.setWordWrap(True)
        self.verbose_path_lbl.setStyleSheet("color: #888888; font-size: 11px;")
        log_lay.addWidget(self.verbose_path_lbl)
        playback_lay.addWidget(log_box)

        # --- 7. アプリ情報 / アップデート ---
        info_box = QGroupBox("アプリ情報")
        info_lay = QVBoxLayout(info_box)
        info_lay.setSpacing(6)
        self.version_lbl = QLabel(f"バージョン: v{nico_api.CURRENT_VERSION}")
        self.version_lbl.setStyleSheet("font-weight: bold; font-size: 13px;")
        info_lay.addWidget(self.version_lbl)

        self.auto_update_chk = QCheckBox("起動時にアップデートを確認する")
        self.auto_update_chk.setToolTip(
            "起動時に1回だけ、新しいバージョンが出ていないかを確認します。\n"
            "下の「起動時に自動でアップデートする」がオンなら、見つかったときに\n"
            "確認なしで更新して再起動します（exe 版で起動しているときだけ）。"
        )
        self.auto_update_chk.setChecked(bool(host.config.get("check_updates_on_startup", True)))
        self.auto_update_chk.toggled.connect(self.host.set_check_updates_on_startup)
        info_lay.addWidget(self.auto_update_chk)

        self.auto_download_chk = QCheckBox("起動時に自動でアップデートする")
        self.auto_download_chk.setToolTip(
            "起動時の確認で新しいバージョンが見つかったとき、確認ダイアログを出さずに\n"
            "そのままダウンロードして入れ替え、アプリを自動で起動し直します。\n"
            "exe 版で起動しているときだけ働きます（Python のソース版では通知だけ）。\n"
            "上の「起動時にアップデートを確認する」をオフにすると、確認自体が\n"
            "進まないので自動更新も行われません。"
        )
        self.auto_download_chk.setChecked(
            bool(host.config.get("auto_update_on_startup", True)))
        # 本体側に保存用のメソッドがあればつなぐ（無い差し替え用の本体でも落ちない）
        save_auto = getattr(self.host, "set_auto_update_on_startup", None)
        if callable(save_auto):
            self.auto_download_chk.toggled.connect(save_auto)
        info_lay.addWidget(self.auto_download_chk)
        # 確認自体がオフなら自動更新は働かないので、チェックを触れないようにする
        self._sync_auto_download_state()
        self.auto_update_chk.toggled.connect(self._on_check_updates_toggled)

        up_row = QHBoxLayout()
        self.update_btn = QPushButton("アップデートを確認")
        self.update_btn.setCursor(Qt.PointingHandCursor)
        self.update_btn.clicked.connect(lambda: self.host.check_for_updates(manual=True))
        up_row.addWidget(self.update_btn)
        up_row.addStretch(1)
        info_lay.addLayout(up_row)

        self.update_status_lbl = QLabel("")
        self.update_status_lbl.setWordWrap(True)
        info_lay.addWidget(self.update_status_lbl)
        info_tab_lay.addWidget(info_box)

        for lay in (basic_lay, comment_lay, playback_lay, info_tab_lay):
            lay.addStretch(1)
        close_row = QHBoxLayout()
        close_row.setContentsMargins(12, 8, 12, 12)
        close_row.addStretch(1)
        self.close_btn = QPushButton("閉じる")
        self.close_btn.setFixedHeight(28)
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.clicked.connect(self.hide)
        close_row.addWidget(self.close_btn)
        outer.addLayout(close_row)

        self.sync_from_host()
        # 一番背の高いタブ（コメント）がなるべく収まる高さで開く
        # （画面に収まらない分はタブ内スクロール）
        try:
            want_w = 476
            want_h = 720
            screen = self.screen() or QApplication.primaryScreen()
            limit = 800
            if screen is not None:
                limit = max(420, screen.availableGeometry().height() - 120)
            self.resize(want_w, min(want_h, limit))
        except Exception:
            pass
        # 更新確認の進み具合は、この窓が直接受け取る（mpv 無しのテストでも動く）
        updater = getattr(host, "updater", None)
        if updater is not None:
            updater.checking_changed.connect(self.set_update_checking)
            updater.status_changed.connect(self.set_update_status)

    # --- 本体の状態を窓へ反映 ---
    def sync_from_host(self):
        self.update_account(getattr(self.host, "_login_status", ""))
        self.update_theme(self.host.config.get("theme", "light"))
        try:
            with _blocked_signals(self.font_spin):
                self.font_spin.setValue(getattr(self.host, "comment_font_size", 13))
        except Exception as e:
            _log(f"[settings] コメント欄サイズの同期に失敗: {e}")
        try:
            with _blocked_signals(self.scale_slider):
                self.scale_slider.setValue(max(7, min(15, int(round(self.host.danmaku_scale * 10)))))
            self.scale_lbl.setText(f"{self.scale_slider.value() * 10}%")
        except Exception as e:
            _log(f"[settings] 弾幕スケールの同期に失敗: {e}")
        try:
            with _blocked_signals(self.ontop_chk):
                self.ontop_chk.setChecked(bool(getattr(self.host, "_on_top", False)))
        except Exception as e:
            _log(f"[settings] 最前面チェックの同期に失敗: {e}")
        # コメント NG（共有 NG レベル・NG ワード・NG ユーザーID）
        self.refresh_ng_lists()
        # 直近の再生のデコーダ情報（再生していなければ「未再生」）
        try:
            detail = ""
            diag = getattr(self.host, "playback_diag", None) or {}
            if diag and hasattr(self.host, "format_playback_diag"):
                detail = self.host.format_playback_diag(diag)
            self.update_playback_diag(
                getattr(self.host, "playback_diag_text", "") or "再生状態: 未再生",
                detail,
            )
        except Exception:
            pass
        # 詳細ログ（切り分け用）のチェックも本体側の値に合わせる
        try:
            enabled = getattr(self.host, "mpv_verbose", None)
            if enabled is None:
                enabled = self.host.config.get("mpv_verbose_log", False)
            with _blocked_signals(self.verbose_chk):
                self.verbose_chk.setChecked(bool(enabled))
            if bool(enabled):
                path_fn = getattr(self.host, "_verbose_log_path", None)
                path = path_fn() if callable(path_fn) else "nico_verbose.log"
                self.verbose_path_lbl.setText(f"保存先: {path}")
            else:
                self.verbose_path_lbl.setText(
                    "チェックすると、nico_verbose.log（アプリと同じフォルダ）に書き出します。")
        except Exception as e:
            _log(f"[settings] 詳細ログチェックの同期に失敗: {e}")
        # デコード方式のコンボも本体側の値に合わせる
        try:
            index = self.vo_combo.findData(getattr(self.host, "vo_mode", "auto"))
            if index >= 0:
                with _blocked_signals(self.vo_combo):
                    self.vo_combo.setCurrentIndex(index)
        except Exception as e:
            _log(f"[settings] 映像出力コンボの同期に失敗: {e}")
        try:
            index = self.hwdec_combo.findData(getattr(self.host, "hwdec_mode", "auto"))
            if index >= 0:
                with _blocked_signals(self.hwdec_combo):
                    self.hwdec_combo.setCurrentIndex(index)
        except Exception as e:
            _log(f"[settings] デコーダコンボの同期に失敗: {e}")
        try:
            self.version_lbl.setText(f"バージョン: v{nico_api.CURRENT_VERSION}")
        except Exception as e:
            _log(f"[settings] バージョン表示の同期に失敗: {e}")
        try:
            with _blocked_signals(self.auto_update_chk):
                self.auto_update_chk.setChecked(
                    bool(self.host.config.get("check_updates_on_startup", True))
                )
        except Exception as e:
            _log(f"[settings] アップデート確認チェックの同期に失敗: {e}")
        try:
            with _blocked_signals(self.auto_download_chk):
                self.auto_download_chk.setChecked(
                    bool(self.host.config.get("auto_update_on_startup", True))
                )
        except Exception as e:
            _log(f"[settings] 自動アップデートチェックの同期に失敗: {e}")
        try:
            self._sync_auto_download_state()
        except Exception as e:
            _log(f"[settings] 自動アップデート可否の同期に失敗: {e}")
        # 開く前に確認が終わっていても、最新の状態をそのまま出す
        updater = getattr(self.host, "updater", None)
        if updater is not None:
            self.set_update_checking(updater.checking)
            self.set_update_status(updater.status_text)

    # --- アップデート表示 ---
    def _on_check_updates_toggled(self, _enabled: bool):
        self._sync_auto_download_state()

    def _sync_auto_download_state(self):
        """「起動時にアップデートを確認する」がオフなら、自動更新は働かない

        チェックは残したまま（設定は消さない）触れないようにして、
        なぜ働かないかをツールチップで分かるようにする。
        """
        enabled = False
        try:
            enabled = bool(self.auto_update_chk.isChecked())
        except Exception:
            enabled = True
        try:
            self.auto_download_chk.setEnabled(enabled)
        except Exception:
            pass

    def set_update_checking(self, checking: bool):
        """確認中はボタンを押せなくする（状態ラベルの文言は status_changed が持つ）"""
        try:
            self.update_btn.setEnabled(not checking)
        except Exception:
            pass

    def set_update_status(self, text: str):
        try:
            self.update_status_lbl.setText(text or "")
        except Exception:
            pass

    def show_update_result(self, text_good: bool, text: str):
        """更新の適用結果を設定画面にも出す（失敗時だけ接頭辞を付ける）"""
        self.set_update_status(("" if text_good else "エラー: ") + text)

    def update_account(self, status: str):
        if status == "premium":
            self.account_lbl.setText("プレミアム会員")
            self.account_lbl.setToolTip("プレミアム会員でログイン中（高画質・履歴などが使えます）")
        elif status == "normal":
            self.account_lbl.setText("一般会員")
            self.account_lbl.setToolTip("一般会員でログイン中")
        elif not status:
            self.account_lbl.setText("ログイン状態を確認中...")
            self.account_lbl.setToolTip("")
        else:
            self.account_lbl.setText("未ログイン")
            self.account_lbl.setToolTip(
                "ログインすると、プレミアム画質・履歴・フォロー新着が使えます。"
            )

    def update_theme(self, theme: str):
        dark = theme == "dark"
        self.theme_state_lbl.setText("現在: ダーク" if dark else "現在: ライト")
        with _blocked_signals(self.light_btn), _blocked_signals(self.dark_btn):
            self.light_btn.setChecked(not dark)
            self.dark_btn.setChecked(dark)

    def update_playback_diag(self, summary: str, detail: str = ""):
        """⚙ の「再生（GPU）」欄を更新する（本体の再生開始時に呼ばれる）"""
        try:
            self.diag_lbl.setText(summary or "再生状態: 未再生")
            self.diag_detail_lbl.setText(detail or "")
        except Exception:
            pass

    def _on_vo_mode_changed(self, index: int):
        """映像出力のコンボが変わったら設定に保存し、再起動の注記を出す"""
        try:
            mode = self.vo_combo.itemData(index)
        except Exception as e:
            _log(f"[settings] 映像出力コンボの値取得に失敗: {e}")
            mode = None
        setter = getattr(self.host, "set_vo_mode", None)
        if not (mode and callable(setter)):
            # コンボだけ新しい値に見えて保存・適用されていない状態にしない
            _log("[settings] 映像出力の変更を適用できませんでした"
                 "（表示を本体の値へ戻します）")
            try:
                self.sync_from_host()
            except Exception as e:
                _log(f"[settings] 映像出力コンボを戻せませんでした: {e}")
            try:
                self.vo_note_lbl.setText(
                    "※映像出力の変更に失敗しました。表示は元の値に戻しています。")
            except Exception:
                pass
            return
        try:
            setter(mode)
        except Exception as e:
            _log(f"[settings] 映像出力の変更に失敗: {e}")
            try:
                self.sync_from_host()
            except Exception as e2:
                _log(f"[settings] 映像出力コンボを戻せませんでした: {e2}")
            try:
                self.vo_note_lbl.setText(
                    "※映像出力の変更に失敗しました。表示は元の値に戻しています。")
            except Exception:
                pass
            return
        # 再起動して初めて反映されるので、変えたことが分かる文にする
        try:
            label = self.vo_combo.itemText(index)
            self.vo_note_lbl.setText(
                f"※映像出力を「{label}」に変更しました。アプリ再起動後に反映されます。"
            )
        except Exception:
            pass

    def _on_hwdec_changed(self, index: int):
        """デコード方式のコンボが変わったら本体に即時適用してもらう"""
        try:
            mode = self.hwdec_combo.itemData(index)
        except Exception as e:
            _log(f"[settings] デコーダコンボの値取得に失敗: {e}")
            mode = None
        setter = getattr(self.host, "set_hwdec", None)
        if mode and callable(setter):
            try:
                setter(mode)
                return
            except Exception as e:
                _log(f"[settings] デコーダの変更に失敗: {e}")
        else:
            _log("[settings] デコーダの変更を適用できませんでした"
                 "（表示を本体の値へ戻します）")
        # コンボだけ新しい値に見えて実状態と食い違う状態にしない
        try:
            self.sync_from_host()
        except Exception as e:
            _log(f"[settings] デコーダコンボを戻せませんでした: {e}")

    def _resync_verbose_check(self):
        """詳細ログのチェックを本体の現在値へ戻す（信号を止めて再同期）"""
        enabled = getattr(self.host, "mpv_verbose", None)
        if enabled is None:
            config = getattr(self.host, "config", None) or {}
            enabled = config.get("mpv_verbose_log", False)
        with _blocked_signals(self.verbose_chk):
            self.verbose_chk.setChecked(bool(enabled))

    def _on_verbose_changed(self, enabled: bool):
        """詳細ログのチェックが変わったら、保存と即時反映を本体に頼む"""
        setter = getattr(self.host, "set_mpv_verbose", None)
        if not callable(setter):
            _log("[settings] 詳細ログの変更を適用できませんでした"
                 "（表示を本体の値へ戻します）")
            try:
                self._resync_verbose_check()
            except Exception as e:
                _log(f"[settings] 詳細ログチェックを戻せませんでした: {e}")
            return
        try:
            setter(bool(enabled))
        except Exception as e:
            # setter が途中まで適用している可能性もあるので本体から読み直す
            _log(f"[settings] 詳細ログの変更に失敗: {e}")
            try:
                self._resync_verbose_check()
            except Exception as e2:
                _log(f"[settings] 詳細ログチェックを戻せませんでした: {e2}")
            try:
                self.verbose_path_lbl.setText(
                    "詳細ログの設定に失敗しました。表示は本体の値に戻しています。")
            except Exception:
                pass
            return
        try:
            path_fn = getattr(self.host, "_verbose_log_path", None)
            path = path_fn() if callable(path_fn) else "nico_verbose.log"
            if enabled:
                self.verbose_path_lbl.setText(f"保存先: {path}")
            else:
                self.verbose_path_lbl.setText(
                    "チェックすると、nico_verbose.log（アプリと同じフォルダ）に書き出します。")
        except Exception:
            pass

    # --- 操作 ---
    def _on_font_changed(self, value: int):
        self.host.set_comment_font_size(value)

    # --- コメント NG ---
    def refresh_ng_lists(self):
        """NG レベル・NG ワード・NG ユーザーIDの一覧を本体の設定から入れ直す"""
        settings = None
        getter = getattr(self.host, "ng_settings", None)
        try:
            if callable(getter):
                settings = getter()
            else:
                settings = nico_ng.ng_settings_from_config(
                    getattr(self.host, "config", {}))
        except Exception as e:
            # 空設定に差し替えると「NGが全部消えた」ように見えるので、
            # 今の表示を残して理由だけ記録する
            _log(f"[settings] NG設定の取得に失敗（表示はそのまま）: {e}")
            return
        if not isinstance(settings, dict):
            _log("[settings] NG設定の形式が想定と違います（表示はそのまま）")
            return

        try:
            index = self.ng_level_combo.findData(settings.get("level"))
            if index >= 0:
                with _blocked_signals(self.ng_level_combo):
                    self.ng_level_combo.setCurrentIndex(index)
        except Exception as e:
            _log(f"[settings] 共有NGレベルコンボの同期に失敗: {e}")

        for widget, items in ((self.ng_word_list, settings.get("words") or []),
                              (self.ng_user_list, settings.get("user_ids") or [])):
            try:
                widget.clear()
                for item in items:
                    widget.addItem(str(item))
            except Exception:
                pass

    def _on_ng_level_changed(self, index: int):
        """共有 NG レベルのコンボが変わったら、本体に即時反映してもらう"""
        try:
            level = self.ng_level_combo.itemData(index)
        except Exception as e:
            _log(f"[settings] 共有NGレベルコンボの値取得に失敗: {e}")
            level = None
        setter = getattr(self.host, "set_shared_ng_level", None)
        if level and callable(setter):
            try:
                setter(level)
                return
            except Exception as e:
                _log(f"[settings] 共有NGレベルの変更に失敗: {e}")
        else:
            _log("[settings] 共有NGレベルの変更を適用できませんでした"
                 "（表示を本体の値へ戻します）")
        # コンボだけ新しい値に見えて実状態と食い違う状態にしない
        try:
            self.refresh_ng_lists()
        except Exception as e:
            _log(f"[settings] 共有NGレベルコンボを戻せませんでした: {e}")

    def _selected_text(self, widget) -> str:
        try:
            item = widget.currentItem()
            return item.text() if item is not None else ""
        except Exception:
            return ""

    def _on_ng_word_added(self):
        word = self.ng_word_input.text().strip()
        if not word:
            return
        adder = getattr(self.host, "add_ng_word", None)
        if callable(adder) and adder(word):
            self.ng_word_input.clear()
        self.refresh_ng_lists()

    def _on_ng_word_removed(self):
        word = self._selected_text(self.ng_word_list)
        if not word:
            return
        remover = getattr(self.host, "remove_ng_word", None)
        if callable(remover):
            remover(word)
        self.refresh_ng_lists()

    def _on_ng_user_added(self):
        user_id = self.ng_user_input.text().strip()
        if not user_id:
            return
        adder = getattr(self.host, "add_ng_user", None)
        if callable(adder) and adder(user_id):
            self.ng_user_input.clear()
        self.refresh_ng_lists()

    def _on_ng_user_removed(self):
        user_id = self._selected_text(self.ng_user_list)
        if not user_id:
            return
        remover = getattr(self.host, "remove_ng_user", None)
        if callable(remover):
            remover(user_id)
        self.refresh_ng_lists()

    def _on_scale_changed(self, value: int):
        pct = int(value) * 10
        self.scale_lbl.setText(f"{pct}%")
        self.host.set_danmaku_scale(pct)

    def closeEvent(self, event):
        # ✕ で閉じても破棄せず隠すだけ（次に開くとき同じ窓を使い回す）
        event.ignore()
        self.hide()
