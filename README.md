# nico-player

ニコニコ動画のコメントを ASS 字幕として mpv に重ねて表示する、デスクトップ向けプレイヤー。
PySide6 の UI ＋ mpv（python-mpv）での再生 ＋ 右側パネル（ホーム / コメント / 履歴 / 検索）で構成しています。

**ビルドした exe を配るときの詳しい使い方は [使い方ガイド.md](使い方ガイド.md) にまとめています**（画面写真つき・`images/` を一緒に置いてください）。

## 主な機能

- ニコニコ動画の URL / `sm` 番号を入れるだけで再生（取得は yt-dlp）
- コメントを ASS 字幕として動画の上に重ねて表示。流れるコメント・上下固定コメントに対応
- 右パネル：`🏠 ホーム`（おすすめ / フォロー新着）、`💬 コメント`（一覧・概要）、`🕒 履歴`、`🔍 検索`
- `📦 安定再生`：一度ローカルの一時フォルダに落としてから再生。途中で止まる動画向け
- `⬇` で MP4 保存（`downloads/` へ）
- 右パネルを別ウィンドウに分離（`↗ 分離` / `🧲 追従`）
- `⚙` 設定ウィンドウ：アカウント（ログイン）、常に最前面、コメントの文字サイズ、テーマ

## ファイル構成

| ファイル | 役割 |
| --- | --- |
| `nico_player.py` | エントリポイント。メインウィンドウ・mpv 再生・ASS 弾幕生成・設定ウィンドウ・ログイン |
| `nico_panel.py` | 右側パネル（ホーム / コメント・概要 / 履歴 / 検索）と分離ウィンドウ |
| `nico_api.py` | ニコニコ動画 API 呼び出し、Cookie 保存、設定ファイル読み書き、ASS 生成 |
| `使い方ガイド.md` / `images/` | 配布用の使い方ガイド（画面写真つき） |

## 必要なもの

- Python 3.10 以上（動作確認は Windows）
- 依存パッケージ

```
pip install PySide6 PySide6-WebEngine python-mpv yt-dlp requests imageio-ffmpeg
```

- **`imageio-ffmpeg`**: `📦 安定再生` と `⬇` 保存で使う ffmpeg（映像+音声の結合に必要）を同梱してくれます。
  自分で用意した `ffmpeg.exe` を `PATH` かこのフォルダに置いても構いません（その順に探します）。
- **`pycryptodomex`（任意）**: 暗号化ストリーム（AES-128）の復号が速くなります。`pip install pycryptodomex`
- **libmpv**: `libmpv-2.dll`（Windows 版 mpv の `libmpv-2.dll`）を、このリポジトリと同じフォルダに置いてください。
  `nico_player.py` は起動時に自分のフォルダを `PATH` と DLL 検索パスへ追加します。

## 起動

```
python nico_player.py
```

## 使い方の流れ

1. 上部バー右端の `⚙` を押して設定ウィンドウを開き、「アカウント」の `ログイン画面を開く` からニコニコ動画にログインします（ログイン後は `👑 プレミアム会員` / `🟢 一般会員` の表示に変わります）。Cookie はフォルダ内の `nico_cookies.txt` に保存されます。
2. 上部の入力欄に動画 URL か動画 ID（`sm...` / `so...` など）を入れて `▶ 再生`（Enter でも同じ）。
3. 右側パネルでコメント一覧・投稿者情報・タグ・履歴・検索を確認できます。コメントをクリックするとその時間へシークします。
4. `💬` ボタンで弾幕コメントの表示を ON / OFF、パネルは `↗ 分離` で分離ウィンドウにも出せます。
5. 動画が途中で止まってしまうときは `📦 安定再生`。いま観ている動画を残したいときは `⬇` で MP4 保存します。

## ビルド（配布用 exe）

PyInstaller で `--onedir` ビルドします。

```
pyinstaller --noconsole --onedir --add-binary "libmpv-2.dll;." --collect-all imageio_ffmpeg --collect-all Cryptodome nico_player.py
```

- `dist\nico_player\nico_player.exe` ができます。
- **配るのは `nico_player.exe` 単体ではなく `dist\nico_player` フォルダごと** です（`_internal` に DLL や ffmpeg などの部品が入っています）。
- 受け取った人が迷わないよう、`使い方ガイド.md` と `images\` を `dist\nico_player\` に入れてから zip にまとめると親切です。
- `--collect-all Cryptodome` は `pycryptodomex` を入れた環境向けの指定です。入れていないときはこの部分を外してください（無くても再生・保存はできます）。
- 配るフォルダには `nico_cookies.txt` / `web_profile\` / `nico_config.json` / `downloads\` を入れないでください（ログイン情報は相手のアカウントとして使えてしまいます）。

## ローカルに作られるファイル（Git 管理外）

`.gitignore` で以下を除外しています。個人の Cookie や設定、ビルド成果物はコミットしないでください。

```
__pycache__/  *.pyc  nico_cookies.txt  nico_config.json  web_profile/  downloads/
_danmaku_temp.ass  *.dll  *.exe  build/  dist/  *.spec
```

- `nico_cookies.txt` … ログイン Cookie（**他人に渡さない**）
- `nico_config.json` … テーマ・文字サイズなどの設定
- `web_profile/` … ログイン用 WebEngine のプロファイル
- `downloads/` … `⬇` で保存した MP4
- `_danmaku_temp.ass` … 再生時に生成される一時的な ASS 字幕
- `%TEMP%\nico_player_cache` … `📦 安定再生` 用の一時ファイル（別の動画に切り替える／アプリを閉じると削除）

## メモ

- ニコニコ動画の仕様変更で API（`nico_api.py`）が通らなくなることがあります。
- Cookie が切れたら（およそ 30 日）、`⚙` → `ログイン画面を開く` からログインし直すと `nico_cookies.txt` が更新されます。
