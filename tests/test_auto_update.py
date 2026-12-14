"""起動時の自動アップデート（auto_update_on_startup）の単体テスト

実行:
    python -m unittest discover -s tests -t . -v

確かめること:
  - nico_config.json の既定値（auto_update_on_startup は True）
  - 起動時の確認で新しい版が見つかったときの振る舞いの分岐
    （manual / frozen / 設定オンオフ / 配布 zip の有無）
  - ⚙ 設定画面のチェックボックス（表記・既定値・連動・保存）
  - 本体側の配線（確認なしで _start_self_update を呼ぶ・再起動前に確認を挟まない）
"""

import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nico_api  # noqa: E402
import nico_updater  # noqa: E402

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Qt が使えない環境でも、設定ファイル・分岐・配線の検査は実行できる
try:
    from PySide6.QtWidgets import QWidget as FakeHostBase  # noqa: E402
    HAVE_QT = True
except Exception:  # pragma: no cover - 環境依存
    FakeHostBase = object
    HAVE_QT = False

need_qt = unittest.skipUnless(HAVE_QT, "Qt (PySide6) が使えない環境のためスキップ")

ASSET_WITH_URL = {
    "kind": "update",
    "name": "nico_player-update.zip",
    "url": "https://example.com/nico_player-update.zip",
    "size": 1234,
}
ASSET_WITHOUT_URL = {"kind": "full", "name": "nico_player-windows-x64.zip", "url": ""}


# ------------------------------------------------------------ 設定ファイルの既定値
class ConfigDefaultTest(unittest.TestCase):
    """nico_config.json の auto_update_on_startup（既定 True）"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nico_cfg_")
        self.path = os.path.join(self.tmp, "nico_config.json")
        patcher = mock.patch.object(nico_api, "CONFIG_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))

    def write(self, data):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_missing_file_defaults_to_true(self):
        cfg = nico_api.load_config()
        self.assertIs(cfg["auto_update_on_startup"], True)
        self.assertIs(cfg["check_updates_on_startup"], True)
        self.assertEqual(cfg["theme"], "light")

    def test_old_config_without_key_gets_default_true(self):
        self.write({"theme": "dark"})
        cfg = nico_api.load_config()
        self.assertIs(cfg["auto_update_on_startup"], True)
        self.assertEqual(cfg["theme"], "dark")

    def test_saved_false_is_kept(self):
        self.write({"auto_update_on_startup": False})
        self.assertIs(nico_api.load_config()["auto_update_on_startup"], False)

    def test_broken_json_falls_back_to_defaults(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{ 壊れた json")
        cfg = nico_api.load_config()
        self.assertIs(cfg["auto_update_on_startup"], True)

    def test_save_writes_the_key_even_when_missing(self):
        nico_api.save_config({"theme": "light"})
        with open(self.path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIs(saved["auto_update_on_startup"], True)
        self.assertIs(saved["check_updates_on_startup"], True)

    def test_save_keeps_the_user_choice(self):
        nico_api.save_config({"auto_update_on_startup": False})
        with open(self.path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertIs(saved["auto_update_on_startup"], False)
        self.assertIs(nico_api.load_config()["auto_update_on_startup"], False)


# ------------------------------------------------------------------ 振る舞いの分岐
class StartupUpdateActionTest(unittest.TestCase):
    """manual / frozen / 設定オンオフ / zip の有無で、どう振る舞うか"""

    def decide(self, **kwargs):
        kwargs.setdefault("manual", False)
        kwargs.setdefault("frozen", True)
        kwargs.setdefault("auto_enabled", True)
        kwargs.setdefault("asset", ASSET_WITH_URL)
        return nico_updater.startup_update_action(**kwargs)

    def test_exe_with_auto_enabled_updates_without_dialog(self):
        self.assertEqual(self.decide(), nico_updater.STARTUP_ACTION_AUTO)

    def test_manual_always_shows_dialog(self):
        # 手動の「アップデートを確認」は、自動更新がオンでも従来どおりダイアログ
        self.assertEqual(self.decide(manual=True), nico_updater.STARTUP_ACTION_DIALOG)
        self.assertEqual(
            self.decide(manual=True, auto_enabled=False),
            nico_updater.STARTUP_ACTION_DIALOG,
        )
        self.assertEqual(
            self.decide(manual=True, frozen=False),
            nico_updater.STARTUP_ACTION_DIALOG,
        )

    def test_auto_disabled_only_shows_notice(self):
        self.assertEqual(
            self.decide(auto_enabled=False), nico_updater.STARTUP_ACTION_NOTICE)

    def test_source_version_only_shows_notice(self):
        # ソース版（is_frozen() == False）では自動更新を当てられない
        self.assertEqual(
            self.decide(frozen=False), nico_updater.STARTUP_ACTION_NOTICE)

    def test_no_distribution_zip_only_shows_notice(self):
        self.assertEqual(
            self.decide(asset=ASSET_WITHOUT_URL), nico_updater.STARTUP_ACTION_NOTICE)
        self.assertEqual(
            self.decide(asset=None), nico_updater.STARTUP_ACTION_NOTICE)
        self.assertEqual(
            self.decide(asset={}), nico_updater.STARTUP_ACTION_NOTICE)

    def test_full_package_is_also_auto_updatable(self):
        asset = {"kind": "full", "url": "https://example.com/nico_player-windows-x64.zip"}
        self.assertEqual(self.decide(asset=asset), nico_updater.STARTUP_ACTION_AUTO)

    def test_constants_are_distinct(self):
        values = {
            nico_updater.STARTUP_ACTION_AUTO,
            nico_updater.STARTUP_ACTION_NOTICE,
            nico_updater.STARTUP_ACTION_DIALOG,
        }
        self.assertEqual(len(values), 3)


# ------------------------------------------------------------------- 設定画面
class FakeHost(FakeHostBase):
    """SettingsDialog が読む本体側の状態だけを持つ差し替え用ウィジェット"""

    def __init__(self, config=None):
        super().__init__()
        self.config = dict(config or {})
        self.comment_font_size = 13
        self.danmaku_scale = 1.0
        self._login_status = "normal"
        self._on_top = False
        self.updater = None
        self.auto_saved = []

    def open_login_dialog(self):
        pass

    def set_always_on_top(self, *_a):
        pass

    def set_theme(self, theme):
        self.config["theme"] = theme

    def set_comment_font_size(self, *_a):
        pass

    def set_danmaku_scale(self, *_a):
        pass

    def set_check_updates_on_startup(self, enabled):
        self.config["check_updates_on_startup"] = bool(enabled)

    def set_auto_update_on_startup(self, enabled):
        self.config["auto_update_on_startup"] = bool(enabled)
        self.auto_saved.append(bool(enabled))

    def check_for_updates(self, manual=True):
        pass


@need_qt
class AutoUpdateCheckboxTest(unittest.TestCase):
    """⚙ 設定画面の「起動時に自動でアップデートする」"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self, config=None):
        from nico_settings import SettingsDialog
        host = FakeHost(config)
        dlg = SettingsDialog(host)
        self.addCleanup(self._dispose, dlg, host)
        return host, dlg

    def _dispose(self, dlg, host):
        dlg.hide()
        dlg.setParent(None)
        host.hide()
        host.setParent(None)
        self.app.processEvents()

    def test_label_is_plain_text(self):
        _host, dlg = self.make_dialog()
        self.assertEqual(dlg.auto_download_chk.text(), "起動時に自動でアップデートする")
        # アイコン＋文字の表記になっていない（文字だけ）
        self.assertFalse(any(ch in dlg.auto_download_chk.text() for ch in "⚙🔄⬇"))

    def test_default_is_checked(self):
        _host, dlg = self.make_dialog({"check_updates_on_startup": True})
        self.assertTrue(dlg.auto_download_chk.isChecked())

    def test_saved_off_is_reflected(self):
        _host, dlg = self.make_dialog(
            {"check_updates_on_startup": True, "auto_update_on_startup": False})
        self.assertFalse(dlg.auto_download_chk.isChecked())

    def test_toggle_saves_to_config(self):
        host, dlg = self.make_dialog({"check_updates_on_startup": True})
        dlg.auto_download_chk.setChecked(False)
        self.app.processEvents()
        self.assertIs(host.config["auto_update_on_startup"], False)
        self.assertEqual(host.auto_saved, [False])
        dlg.auto_download_chk.setChecked(True)
        self.app.processEvents()
        self.assertIs(host.config["auto_update_on_startup"], True)

    def test_disabled_when_startup_check_is_off(self):
        # 起動時の確認がオフなら、自動更新も働かないので触れない
        _host, dlg = self.make_dialog({"check_updates_on_startup": False})
        self.assertFalse(dlg.auto_update_chk.isChecked())
        self.assertFalse(dlg.auto_download_chk.isEnabled())

    def test_enabled_when_startup_check_is_on(self):
        _host, dlg = self.make_dialog({"check_updates_on_startup": True})
        self.assertTrue(dlg.auto_update_chk.isChecked())
        self.assertTrue(dlg.auto_download_chk.isEnabled())

    def test_turning_startup_check_off_disables_auto_checkbox(self):
        _host, dlg = self.make_dialog({"check_updates_on_startup": True})
        dlg.auto_update_chk.setChecked(False)
        self.app.processEvents()
        self.assertFalse(dlg.auto_download_chk.isEnabled())
        dlg.auto_update_chk.setChecked(True)
        self.app.processEvents()
        self.assertTrue(dlg.auto_download_chk.isEnabled())

    def test_sync_from_host_keeps_choice(self):
        host, dlg = self.make_dialog({"check_updates_on_startup": True})
        dlg.auto_download_chk.setChecked(False)
        self.app.processEvents()
        host.config["auto_update_on_startup"] = False
        dlg.sync_from_host()
        self.app.processEvents()
        self.assertFalse(dlg.auto_download_chk.isChecked())
        self.assertTrue(dlg.auto_download_chk.isEnabled())

    def test_tooltip_mentions_exe_only(self):
        _host, dlg = self.make_dialog()
        self.assertIn("exe 版", dlg.auto_download_chk.toolTip())


# ------------------------------------------------------------------- 本体の配線
def _read(name):
    with open(os.path.join(REPO_DIR, name), encoding="utf-8") as f:
        return f.read()


class WindowWiringTest(unittest.TestCase):
    """nico_player.py の配線（mpv 無しでも読めるソースで確認する）"""

    def setUp(self):
        self.src = _read("nico_player.py")

    def _method_body(self, name, next_name):
        start = self.src.index(f"def {name}(")
        end = self.src.index(f"def {next_name}(", start)
        return self.src[start:end]

    def test_new_version_uses_the_shared_decision(self):
        body = self._method_body("on_new_version_available", "on_up_to_date")
        self.assertIn("nico_updater.startup_update_action(", body)
        self.assertIn('self.config.get("auto_update_on_startup", True)', body)
        self.assertIn("nico_updater.is_frozen()", body)
        # 自動更新のときは確認ダイアログを出さず、そのまま開始する
        self.assertIn("STARTUP_ACTION_AUTO", body)
        self.assertIn("self._start_self_update(release, asset=asset, auto=True)", body)
        # 手動のときだけ詳細ダイアログ
        self.assertIn("STARTUP_ACTION_DIALOG", body)
        self.assertIn("self.show_update_dialog(release)", body)
        # 通知はどの分岐でも先に出す
        self.assertLess(body.index("self._show_update_notice(latest)"),
                        body.index("if action =="))

    def test_startup_check_runs_after_2_5_seconds(self):
        self.assertIn(
            "QTimer.singleShot(2500, lambda: self.check_for_updates(manual=False))",
            self.src,
        )
        self.assertIn('if bool(self.config.get("check_updates_on_startup", True)):', self.src)

    def test_start_self_update_accepts_auto_mode(self):
        body = self._method_body("_start_self_update", "_cancel_self_update")
        self.assertIn("def _start_self_update(self, release: dict, asset=None, auto: bool = False)", body)
        self.assertIn("if not nico_updater.is_frozen():", body)
        self.assertIn("起動時の自動アップデートをダウンロードしています…", body)

    def test_source_version_never_reaches_the_self_update_popup(self):
        """ソース版で起動時に「自動更新を適用できません」を出さないこと

        _start_self_update の中のポップアップは、ソース版では
        startup_update_action が NOTICE を返すので呼ばれない。
        """
        body = self._method_body("on_new_version_available", "on_up_to_date")
        # NOTICE の分岐で _start_self_update を呼んでいない
        notice_part = body[body.index("# ソース版・自動更新オフ"):]
        self.assertNotIn("_start_self_update", notice_part)

    def test_restart_has_no_confirmation_dialog(self):
        """更新後は確認なしで再起動する（進捗ダイアログのまま終わる）"""
        body = self._method_body("on_update_ready", "on_update_failed")
        self.assertIn("QApplication.quit", body)
        self.assertNotIn("QMessageBox", body)

    def test_failure_keeps_using_the_app(self):
        """ダウンロード失敗・中止でもアプリはそのまま使える（通知は残す）"""
        body = self._method_body("on_update_failed", "danmaku_scale")
        self.assertIn("__cancelled__", body)
        self.assertIn("QMessageBox.warning", body)
        # 通知は消していない（_hide_update_notice を呼ばない）
        self.assertNotIn("_hide_update_notice", body)

    def test_auto_setting_has_a_save_method(self):
        self.assertIn("def set_auto_update_on_startup(self, enabled: bool)", self.src)
        body = self._method_body("set_auto_update_on_startup", "check_for_updates")
        self.assertIn('self.config["auto_update_on_startup"] = bool(enabled)', body)
        self.assertIn("nico_api.save_config(self.config)", body)


if __name__ == "__main__":
    unittest.main()
