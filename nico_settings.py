"""設定ウィンドウ（⚙）

アプリ本体（NicoPlayerWindow）の状態をそのまま読み書きするだけの窓なので、
各操作は host（本体）側のメソッドを呼びに行く。

nico_player.py から切り離してあるのは、更新確認まわりの表示を
mpv や WebEngine 抜きでテストできるようにするため。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QPushButton,
    QSlider, QSpinBox, QVBoxLayout,
)

import nico_api
import nico_vo


def _saved_verbose(host) -> bool:
    """本体があればその値を、無ければ保存済み設定を読む（設定窓の初期値）"""
    try:
        return bool(host.config.get("mpv_verbose_log", False))
    except Exception:
        return False


class SettingsDialog(QDialog):
    """設定: アカウント・最前面・文字サイズ・テーマ・再生・ログ・アップデートを1つの窓にまとめる"""

    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.setWindowTitle("設定")
        self.setMinimumWidth(440)
        self.setModal(False)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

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
        root.addWidget(acc_box)

        # --- 2. ウィンドウ ---
        win_box = QGroupBox("ウィンドウ")
        win_lay = QVBoxLayout(win_box)
        self.ontop_chk = QCheckBox("常に最前面に固定する")
        self.ontop_chk.setToolTip(
            "ほかのソフトを使っているときも、このウィンドウ（分離したパネルを含む）を最前面に表示します。"
        )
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
        root.addWidget(theme_box)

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
        root.addWidget(gpu_box)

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
        root.addWidget(log_box)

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
            "見つかっても自動では更新しません。更新するかどうかは確認してから選べます。"
        )
        self.auto_update_chk.setChecked(bool(host.config.get("check_updates_on_startup", True)))
        self.auto_update_chk.toggled.connect(self.host.set_check_updates_on_startup)
        info_lay.addWidget(self.auto_update_chk)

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
            self.verbose_chk.blockSignals(True)
            self.verbose_chk.setChecked(bool(enabled))
            self.verbose_chk.blockSignals(False)
            if bool(enabled):
                path_fn = getattr(self.host, "_verbose_log_path", None)
                path = path_fn() if callable(path_fn) else "nico_verbose.log"
                self.verbose_path_lbl.setText(f"保存先: {path}")
            else:
                self.verbose_path_lbl.setText(
                    "チェックすると、nico_verbose.log（アプリと同じフォルダ）に書き出します。")
        except Exception:
            pass
        # デコード方式のコンボも本体側の値に合わせる
        try:
            index = self.vo_combo.findData(getattr(self.host, "vo_mode", "auto"))
            if index >= 0:
                self.vo_combo.blockSignals(True)
                self.vo_combo.setCurrentIndex(index)
                self.vo_combo.blockSignals(False)
        except Exception:
            pass
        try:
            index = self.hwdec_combo.findData(getattr(self.host, "hwdec_mode", "auto"))
            if index >= 0:
                self.hwdec_combo.blockSignals(True)
                self.hwdec_combo.setCurrentIndex(index)
                self.hwdec_combo.blockSignals(False)
        except Exception:
            pass
        try:
            self.version_lbl.setText(f"バージョン: v{nico_api.CURRENT_VERSION}")
            self.auto_update_chk.blockSignals(True)
            self.auto_update_chk.setChecked(
                bool(self.host.config.get("check_updates_on_startup", True))
            )
            self.auto_update_chk.blockSignals(False)
        except Exception:
            pass
        # 開く前に確認が終わっていても、最新の状態をそのまま出す
        updater = getattr(self.host, "updater", None)
        if updater is not None:
            self.set_update_checking(updater.checking)
            self.set_update_status(updater.status_text)

    # --- アップデート表示 ---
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
        self.light_btn.blockSignals(True)
        self.dark_btn.blockSignals(True)
        self.light_btn.setChecked(not dark)
        self.dark_btn.setChecked(dark)
        self.light_btn.blockSignals(False)
        self.dark_btn.blockSignals(False)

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
        except Exception:
            return
        setter = getattr(self.host, "set_vo_mode", None)
        if not (mode and callable(setter)):
            return
        setter(mode)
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
        except Exception:
            return
        setter = getattr(self.host, "set_hwdec", None)
        if mode and callable(setter):
            setter(mode)

    def _on_verbose_changed(self, enabled: bool):
        """詳細ログのチェックが変わったら、保存と即時反映を本体に頼む"""
        setter = getattr(self.host, "set_mpv_verbose", None)
        if not callable(setter):
            return
        try:
            setter(bool(enabled))
        except Exception:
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

    def _on_scale_changed(self, value: int):
        pct = int(value) * 10
        self.scale_lbl.setText(f"{pct}%")
        self.host.set_danmaku_scale(pct)

    def closeEvent(self, event):
        # ✕ で閉じても破棄せず隠すだけ（次に開くとき同じ窓を使い回す）
        event.ignore()
        self.hide()
