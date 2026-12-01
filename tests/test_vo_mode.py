"""映像出力方式（vo_mode）の定義・保存・適用と ⚙ 設定のコンボのテスト

実行:
    python -m unittest discover -s tests -t . -v

nico_vo.py は Qt / mpv に依存しないので、定義と mpv への渡し方は
どこでも実行できる。本体（nico_player）・設定画面（nico_settings）との
つなぎ込みは、Qt / mpv が無い環境ではソースを読んで確かめ、
読み込める環境では実際に動かして確かめる。
"""

import os
import sys
import types
import unittest
from unittest import mock

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_DIR)

import nico_vo  # noqa: E402


def _src(filename):
    with open(os.path.join(REPO_DIR, filename), encoding="utf-8") as f:
        return f.read()


def _block(src, start, end):
    i = src.index(start)
    return src[i:src.index(end, i)]


def _import_player():
    """mpv / yt_dlp / WebEngine が無い環境でも、あるなら nico_player を返す

    ここで確かめるのは設定の読み書きだけなので、動画を出す WebEngine は
    スタブで足りる（本体の起動には本物の PySide6 が要る）。
    """
    for name in ("mpv", "yt_dlp"):
        if name in sys.modules:
            continue
        try:
            __import__(name)
        except Exception:
            stub = types.ModuleType(name)

            class _MPV(dict):
                def __init__(self, **kwargs):
                    super().__init__(kwargs)

                def __getattr__(self, attr):
                    return mock.Mock()

            stub.MPV = _MPV
            stub.YoutubeDL = mock.Mock
            stub.utils = mock.Mock
            sys.modules[name] = stub
    try:
        import PySide6.QtWebEngineCore  # noqa: F401
    except Exception:
        # WebEngine が載っていない PySide6（X11 のライブラリ不足など）
        try:
            import PySide6
        except Exception:
            return None

        class _Widget:
            def __init__(self, *args, **kwargs):
                pass

        core = types.ModuleType("PySide6.QtWebEngineCore")
        core.QWebEngineProfile = _Widget
        core.QWebEnginePage = _Widget
        web = types.ModuleType("PySide6.QtWebEngineWidgets")
        web.QWebEngineView = _Widget
        sys.modules["PySide6.QtWebEngineCore"] = core
        sys.modules["PySide6.QtWebEngineWidgets"] = web
        PySide6.QtWebEngineCore = core
        PySide6.QtWebEngineWidgets = web
    try:
        import nico_player  # noqa: E402
    except Exception:
        return None
    return nico_player


# --------------------------------------------------------------------------
# 定義と mpv への渡し方（どこでも実行できる）
# --------------------------------------------------------------------------
class VoDefinitionTest(unittest.TestCase):
    def test_modes(self):
        self.assertEqual(nico_vo.VO_MODES,
                         ("auto", "gpu-d3d11", "gpu-opengl", "direct3d"))
        # 実機で vo=gpu + gpu-api=d3d11 が 1fps になったので既定は auto
        self.assertEqual(nico_vo.VO_DEFAULT, "auto")
        self.assertIn(nico_vo.VO_DEFAULT, nico_vo.VO_MODES)

    def test_labels_cover_modes_in_order(self):
        labels = nico_vo.VO_MODE_LABELS
        self.assertEqual(tuple(value for _label, value in labels),
                         nico_vo.VO_MODES)
        for label, _value in labels:
            self.assertTrue(str(label).strip())

    def test_normalize(self):
        for mode in nico_vo.VO_MODES:
            self.assertEqual(nico_vo.normalize_vo_mode(mode), mode)
        self.assertEqual(nico_vo.normalize_vo_mode(" GPU-OpenGL "), "gpu-opengl")
        # 知らない値・空・None は既定（auto）へ
        for bad in ("", None, "gpu", "opengl", 123):
            self.assertEqual(nico_vo.normalize_vo_mode(bad), "auto")

    def test_vo_kwargs_auto_passes_nothing(self):
        """auto は vo / gpu-api を指定しない（mpv の既定 = 従来の軽い状態）"""
        self.assertEqual(nico_vo.vo_kwargs("auto"), {})
        self.assertEqual(nico_vo.vo_kwargs(None), {})
        self.assertEqual(nico_vo.vo_kwargs("知らない値"), {})

    def test_vo_kwargs_gpu_d3d11(self):
        self.assertEqual(nico_vo.vo_kwargs("gpu-d3d11"),
                         {"vo": "gpu", "gpu-api": "d3d11"})

    def test_vo_kwargs_gpu_opengl(self):
        self.assertEqual(nico_vo.vo_kwargs("gpu-opengl"),
                         {"vo": "gpu", "gpu-api": "opengl"})

    def test_vo_kwargs_direct3d(self):
        kwargs = nico_vo.vo_kwargs("direct3d")
        self.assertEqual(kwargs, {"vo": "direct3d"})
        self.assertNotIn("gpu-api", kwargs)


# --------------------------------------------------------------------------
# 本体（nico_player）へのつなぎ込み
# --------------------------------------------------------------------------
class PlayerWiringTest(unittest.TestCase):
    def setUp(self):
        self.src = _src("nico_player.py")
        self.kwargs = _block(self.src, "mpv_kwargs = {",
                             "self.player = create_mpv_player(")

    def test_mpv_kwargs_has_no_hardcoded_vo(self):
        """vo / gpu-api は直書きせず、設定値（vo_mode）から入れる"""
        self.assertNotIn('"vo": "gpu"', self.kwargs)
        self.assertNotIn('"gpu-api"', self.kwargs)
        self.assertIn("mpv_kwargs.update(vo_kwargs(self.vo_mode))", self.kwargs)

    def test_vo_kwargs_applied_before_player_creation(self):
        idx_update = self.src.index("mpv_kwargs.update(vo_kwargs(self.vo_mode))")
        idx_create = self.src.index("self.player = create_mpv_player(")
        self.assertLess(idx_update, idx_create)

    def test_default_is_auto_and_config_key(self):
        self.assertIn("VO_DEFAULT = nico_vo.VO_DEFAULT", self.src)
        self.assertIn("VO_MODES = nico_vo.VO_MODES", self.src)
        self.assertIn('self.vo_mode = self._load_vo_mode()', self.src)
        self.assertIn('.get("vo_mode", self.VO_DEFAULT)', self.src)
        self.assertIn('self.config["vo_mode"] = mode', self.src)

    def test_fallback_still_drops_vo_and_gpu_api(self):
        """古い libmpv では gpu-api → vo の順に外す（hwdec は残す）"""
        block = _block(self.src, "MPV_FALLBACKS = (", "\n)")
        self.assertNotIn('"hwdec"', block)
        self.assertIn('("profile", "gpu-api")', block)
        self.assertIn('("profile", "gpu-api", "vo")', block)

    def test_runtime_load_save(self):
        """config からの読み込みと、コンボ変更時の保存"""
        module = _import_player()
        if module is None:
            self.skipTest("nico_player を読み込めない環境（Qt / mpv なし）")
        host = types.SimpleNamespace(config={"vo_mode": "gpu-opengl"},
                                     VO_MODES=module.VO_MODES,
                                     VO_DEFAULT=module.VO_DEFAULT)
        self.assertEqual(module.NicoPlayerWindow._load_vo_mode(host), "gpu-opengl")
        # 未設定・知らない値は auto
        for cfg in ({}, {"vo_mode": "gpu"}, {"vo_mode": None}):
            self.assertEqual(
                module.NicoPlayerWindow._load_vo_mode(
                    types.SimpleNamespace(config=cfg,
                                          VO_MODES=module.VO_MODES,
                                          VO_DEFAULT=module.VO_DEFAULT)), "auto")

        host = types.SimpleNamespace(config={"theme": "light"},
                                     VO_MODES=module.VO_MODES,
                                     VO_DEFAULT=module.VO_DEFAULT)
        with mock.patch.object(module.nico_api, "save_config") as save:
            module.NicoPlayerWindow.set_vo_mode(host, "direct3d")
        self.assertEqual(host.config["vo_mode"], "direct3d")
        self.assertEqual(host.vo_mode, "direct3d")
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0]["vo_mode"], "direct3d")
        # 知らない値は保存せず、今の値のまま
        with mock.patch.object(module.nico_api, "save_config") as save:
            module.NicoPlayerWindow.set_vo_mode(host, "gpu")
        save.assert_not_called()
        self.assertEqual(host.vo_mode, "direct3d")

    def test_config_roundtrip_uses_json(self):
        """選んだ値が nico_config.json に保存され、次の起動で読み戻せる"""
        module = _import_player()
        if module is None:
            self.skipTest("nico_player を読み込めない環境（Qt / mpv なし）")
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "nico_config.json")
            attrs = {"VO_MODES": module.VO_MODES,
                     "VO_DEFAULT": module.VO_DEFAULT}
            with mock.patch.object(module.nico_api, "CONFIG_PATH", path):
                host = types.SimpleNamespace(config={"theme": "light"}, **attrs)
                module.NicoPlayerWindow.set_vo_mode(host, "gpu-opengl")
                with open(path, encoding="utf-8") as f:
                    saved = json.load(f)
            self.assertEqual(saved["vo_mode"], "gpu-opengl")
            self.assertEqual(saved["theme"], "light")  # 他の設定を消していない
            # 次の起動（読み込み側）
            self.assertEqual(
                module.NicoPlayerWindow._load_vo_mode(
                    types.SimpleNamespace(config=saved, **attrs)),
                "gpu-opengl")


# --------------------------------------------------------------------------
# ⚙ 設定（nico_settings）のコンボ
# --------------------------------------------------------------------------
class SettingsComboTest(unittest.TestCase):
    def setUp(self):
        self.src = _src("nico_settings.py")

    def test_vo_row_exists_with_shared_labels(self):
        self.assertIn('QLabel("映像出力:")', self.src)
        self.assertIn("for label, value in nico_vo.VO_MODE_LABELS", self.src)

    def test_restart_note(self):
        """vo は起動時オプションなので、再起動が要ることを画面に出す"""
        self.assertIn("映像出力の変更はアプリ再起動後に反映されます", self.src)
        self.assertIn("アプリ再起動後に反映されます", self.src)

    def test_change_handler_saves(self):
        self.assertIn("self.vo_combo.currentIndexChanged.connect(self._on_vo_mode_changed)",
                      self.src)
        block = _block(self.src, "def _on_vo_mode_changed", "def _on_hwdec_changed")
        self.assertIn('getattr(self.host, "set_vo_mode", None)', block)
        self.assertIn("setter(mode)", block)

    def test_sync_from_host_updates_combo(self):
        block = _block(self.src, "def sync_from_host", "def set_update_checking")
        self.assertIn('self.vo_combo.findData(getattr(self.host, "vo_mode", "auto"))', block)
        self.assertIn("self.vo_combo.setCurrentIndex(index)", block)

    def test_runtime_change_updates_note(self):
        try:
            import nico_settings
        except Exception:
            self.skipTest("PySide6 を読み込めない環境")
        calls = []

        class _Combo:
            def itemData(self, index):
                return "gpu-opengl"

            def itemText(self, index):
                return "GPU / OpenGL"

        class _Label:
            text = ""

            def setText(self, text):
                self.text = text

        fake_self = types.SimpleNamespace(
            host=types.SimpleNamespace(set_vo_mode=calls.append),
            vo_combo=_Combo(),
            vo_note_lbl=_Label(),
        )
        nico_settings.SettingsDialog._on_vo_mode_changed(fake_self, 2)
        self.assertEqual(calls, ["gpu-opengl"])
        self.assertIn("GPU / OpenGL", fake_self.vo_note_lbl.text)
        self.assertIn("再起動", fake_self.vo_note_lbl.text)


class SettingsDialogVoRowTest(unittest.TestCase):
    """⚙ 設定の「再生（GPU）」に映像出力のコンボが並び、変えると保存される

    PySide6 が無い環境ではテストごとスキップする。
    """

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication, QWidget
        except Exception as e:  # pragma: no cover - 環境依存
            raise unittest.SkipTest(f"PySide6 を読み込めない環境: {e}")
        cls.QWidget = QWidget
        cls.app = QApplication.instance() or QApplication([])

    def _host(self, vo_mode):
        host = self.QWidget()
        host.config = {"theme": "light", "vo_mode": vo_mode}
        host.comment_font_size = 13
        host.danmaku_scale = 1.0
        host._login_status = ""
        host._on_top = False
        host.playback_diag = {}
        host.playback_diag_text = "再生状態: 未再生"
        host.vo_mode = vo_mode
        host.hwdec_mode = "auto"
        host.updater = None
        host.vo_changes = []

        def set_vo_mode(mode):
            host.vo_changes.append(mode)
            host.vo_mode = mode
            host.config["vo_mode"] = mode

        host.open_login_dialog = lambda: None
        host.set_always_on_top = lambda _v: None
        host.set_comment_font_size = lambda _v: None
        host.set_danmaku_scale = lambda _v: None
        host.set_theme = lambda _t: None
        host.set_check_updates_on_startup = lambda _v: None
        host.check_for_updates = lambda **_kw: None
        host.format_playback_diag = lambda _d: ""
        host.set_vo_mode = set_vo_mode
        return host

    def test_combo_shows_saved_mode(self):
        import nico_settings
        host = self._host("gpu-opengl")
        dlg = nico_settings.SettingsDialog(host)
        self.assertEqual(dlg.vo_combo.currentData(), "gpu-opengl")
        # 選べる値は nico_vo の定義と同じ
        values = tuple(dlg.vo_combo.itemData(i) for i in range(dlg.vo_combo.count()))
        self.assertEqual(values, nico_vo.VO_MODES)
        dlg.deleteLater()
        host.deleteLater()

    def test_unknown_saved_mode_falls_back_to_auto(self):
        import nico_settings
        host = self._host("auto")
        host.vo_mode = "gpu"  # 古い・壊れた設定値
        dlg = nico_settings.SettingsDialog(host)
        self.assertEqual(dlg.vo_combo.currentData(), "auto")
        dlg.deleteLater()
        host.deleteLater()

    def test_changing_combo_saves_and_notes_restart(self):
        import nico_settings
        host = self._host("auto")
        dlg = nico_settings.SettingsDialog(host)
        index = dlg.vo_combo.findData("gpu-d3d11")
        dlg.vo_combo.setCurrentIndex(index)  # 信号が _on_vo_mode_changed を呼ぶ
        self.assertEqual(host.vo_changes, ["gpu-d3d11"])
        self.assertEqual(host.config["vo_mode"], "gpu-d3d11")
        self.assertIn("再起動", dlg.vo_note_lbl.text())
        self.assertIn("Direct3D 11", dlg.vo_note_lbl.text())
        dlg.deleteLater()
        host.deleteLater()


if __name__ == "__main__":
    unittest.main()