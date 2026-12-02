"""Windows のタイトルバーをアプリのテーマ（ダーク / ライト）に合わせる

Windows 10 1809 以降は DwmSetWindowAttribute でタイトルバーの明暗を
切り替えられる。属性 ID は 20（DWMWA_USE_IMMERSIVE_DARK_MODE）。
古いビルドでは 19 が同じ意味なので、20 が失敗したら 19 を試す。

Windows 以外（テスト環境を含む）では何もせず False を返す。
Qt の部品に依存しないので、GUI を起動せずにテストできる。
"""

import sys

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19


def apply_dark_title_bar(window, dark: bool) -> bool:
    """トップレベルウィンドウのタイトルバーをダーク / ライトにする

    window は QWidget（winId() を持つもの）。成功したら True。
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        hwnd = int(window.winId())
        if not hwnd:
            return False
        value = ctypes.c_int(1 if dark else 0)
        for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE,
                     DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            try:
                result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_uint(attr),
                    ctypes.byref(value),
                    ctypes.sizeof(value),
                )
            except Exception:
                continue
            if result == 0:
                return True
        return False
    except Exception:
        # DwmApi が無い・winId がまだ無い等でも、アプリは止めない
        return False


def apply_to_windows(windows, dark: bool) -> int:
    """複数のウィンドウへまとめて適用し、成功した数を返す"""
    applied = 0
    for window in windows:
        if window is None:
            continue
        try:
            if apply_dark_title_bar(window, dark):
                applied += 1
        except Exception:
            continue
    return applied
