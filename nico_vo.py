"""映像出力方式（vo_mode）の定義

`⚙ 設定` の「再生（GPU）」で選ぶ mpv の描画方法（vo / gpu-api）。
nico_player.py（起動時の mpv へ渡す）と nico_settings.py（コンボ）の両方から
使うので、Qt や mpv に依存しないこの小さなモジュールに置いている。

Windows 実機で vo=gpu + gpu-api=d3d11 にすると 1280x720@1.00fps まで落ち、
`Audio/Video desynchronisation detected!` が出る現象があったため、既定は
vo / gpu-api を指定しない auto（mpv お任せ）にしてある。
"""

# 保存できる値（nico_config.json の vo_mode）。順番は設定画面の並びと同じ
VO_MODES = ("auto", "gpu-d3d11", "gpu-opengl", "direct3d")
VO_DEFAULT = "auto"

# 設定画面に出す名前（値はうえの VO_MODES と同じ）
VO_MODE_LABELS = (
    ("自動（mpv お任せ）", "auto"),
    ("GPU / Direct3D 11", "gpu-d3d11"),
    ("GPU / OpenGL", "gpu-opengl"),
    ("Direct3D（軽量・互換）", "direct3d"),
)


def normalize_vo_mode(value) -> str:
    """vo_mode の値を確かめ、知らない値なら既定（auto）に戻す"""
    mode = str(value or "").strip().lower()
    return mode if mode in VO_MODES else VO_DEFAULT


def vo_kwargs(vo_mode) -> dict:
    """映像出力方式（vo_mode）から mpv に渡す vo / gpu-api を作る

    auto ではどちらも渡さない（mpv の既定に任せる = 従来の軽い状態）。
    vo は mpv 起動時オプションなので、変更はアプリ再起動後に反映される。
    """
    mode = normalize_vo_mode(vo_mode)
    if mode == "gpu-d3d11":
        return {"vo": "gpu", "gpu-api": "d3d11"}
    if mode == "gpu-opengl":
        return {"vo": "gpu", "gpu-api": "opengl"}
    if mode == "direct3d":
        return {"vo": "direct3d"}
    return {}
