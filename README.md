# nico-player

ニコニコ動画のコメントを ASS 字幕として mpv に重ねて表示する、デスクトップ向けプレイヤー。
PySide6 の UI ＋ mpv（python-mpv）での再生 ＋ 右側パネル（ホーム / コメント / 履歴 / 検索）で構成しています。

## ファイル構成

| ファイル | 役割 |
| --- | --- |
| `nico_player.py` | エントリポイント。メインウィンドウ・mpv 再生・ASS 弾幕生成・ログイン |
| `nico_panel.py` | 右側パネル（ホーム / コメント・概要 / 履歴 / 検索）と分離ウィンドウ |
| `nico_api.py` | ニコニコ動画 API 呼び出し、Cookie 保存、設定ファイル読み書き |

## 必要なもの

- Python 3.10 以上（動作確認は Windows）
- 依存パッケージ

```
pip install PySide6 PySide6-WebEngine python-mpv yt-dlp requests
```

- **libmpv**: `libmpv-2.dll`（Windows 版 mpv の `libmpv-2.dll`）を、このリポジトリと同じフォルダに置いてください。
  `nico_player.py` は起動時に自分のフォルダを `PATH` と DLL 検索パスへ追加します。

## 起動

```
python nico_player.py
```

## 使い方の流れ

1. 起動後、右側パネル上部の `🔑 ログイン` ボタンからニコニコ動画にログインします。ログイン専用ウィンドウで認証すると、Cookie がフォルダ内の `nico_cookies.txt` に保存されます（ログイン後は `🟢 一般` / `👑 プレ` の表示に変わります）。
2. 上部の入力欄に動画 URL か動画 ID（`sm...` / `so...` など）を入れて再生。
3. 右側パネルでコメント一覧・投稿者情報・タグ・履歴・検索を確認できます。コメントをクリックするとその時間へシークします。
4. `💬` ボタンで弾幕コメントの表示を ON / OFF、パネルは分離ウィンドウにも出せます。

## ローカルに作られるファイル（Git 管理外）

`.gitignore` で以下を除外しています。個人の Cookie や設定、ビルド成果物はコミットしないでください。

```
__pycache__/  *.pyc  nico_cookies.txt  nico_config.json  web_profile/  downloads/
_danmaku_temp.ass  *.dll  *.exe  build/  dist/  *.spec
```

- `nico_cookies.txt` … ログイン Cookie（**他人に渡さない**）
- `nico_config.json` … テーマなどの設定
- `web_profile/` … ログイン用 WebEngine のプロファイル
- `_danmaku_temp.ass` … 再生時に生成される一時的な ASS 字幕

## メモ

- ニコニコ動画の仕様変更で API（`nico_api.py`）が通らなくなることがあります。
- Cookie が切れたらログインし直すと `nico_cookies.txt` が更新されます。
