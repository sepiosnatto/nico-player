# nico-player

ニコニコ動画の動画を、コメントが画面を流れる「弾幕」付きのまま観られる Windows 用のデスクトッププレイヤーです。
PySide6 の UI ＋ mpv（python-mpv）での再生 ＋ 右側パネル（ホーム / コメント / 履歴 / 検索 / マイページ）で構成しています。
メイン画面は左右2ペインで、左ペイン（上バー・動画・下操作バー）が動画再生のすべて、右ペインが分離できるパネルです。

![メイン画面](images/main_window.png)

ブラウザで観るよりコメントが読みやすく、動画を MP4 で保存したり、コメント欄を別ウィンドウに切り離したりもできます。
ニコニコ動画の非公式なサードパーティ製ツールです（[注意と免責事項](#注意と免責事項)）。

## 主な機能

- ニコニコ動画の URL / `sm` 番号を入れるだけで再生（動画 URL の取得は yt-dlp。Python 同梱の `yt_dlp` を使うので、別途 `yt-dlp.exe` を用意しなくても通常再生できます）
- コメントを ASS 字幕として動画の上に重ねて表示。流れるコメント・上下固定のコメントに対応
- 右パネル：`🏠 ホーム`（おすすめ / フォロー新着）、`💬 コメント`（一覧・概要）、`🕒 履歴`、`🔍 検索`、`👤 マイページ`（自分のマイリスト / フォロー中ユーザー）
- 検索結果・履歴の各行に投稿者名と丸い投稿者アイコンを表示し、クリックでその投稿者の動画一覧へ（名前の横の `🌐` で投稿者ページをブラウザで開く）
- コメント投稿：下部の入力欄から、いま再生している位置へコメントを送信（要ログイン）。`184`（匿名）・位置・サイズ・色を選べるコマンドパレット付きで、投稿後は弾幕とコメント一覧にすぐ反映
- 概要タブに`📚 シリーズ名`と`前の動画` / `次の動画`ボタン（シリーズに属する動画のときだけ表示）
- `一括読込再生`：一時フォルダに一括ダウンロードしてから再生。途中で止まってしまう動画向け
- `⬇` で MP4 保存（`downloads/` へ）
- 右パネルを別ウィンドウに分離（`分離` / `追従`）。画面共有やデュアルディスプレイ向け
- `⚙` 設定ウィンドウ：「基本」「コメント」「再生・ログ」「アプリ情報」のタブに分かれ、アカウント（ログイン）、常に最前面、テーマ、コメントの文字サイズ、コメント NG、再生（GPU）の状態、映像出力（vo）とデコード方式、詳細ログ、アップデートを設定できます
- アプリ内アップデート：新しい版があるかを起動時に確認し、exe 版では**確認ダイアログなしで自動でダウンロード・差し替え・再起動**（`⚙` の `起動時に自動でアップデートする` でオフにできます。`起動時にアップデートを確認する` をオフにすれば確認自体が走りません）
- 更新は普段「軽量版（アプリ本体とガイドだけ・数MB）」で、`libmpv` などの土台が変わった版のときだけ自動で全部入りに切り替わります
- 右パネルは上下のバーに貫通されない独立した箱なので、`分離` で切り離される範囲がひと目で分かります
- 新しい版が見つかると、右パネルの一番下に「アップデートがあります（vX.Y.Z）」と表示（通常時は非表示）。押すと更新の確認が開きます（ソース版や自動更新オフのときは、この通知だけが出ます）
- ログインすると履歴・フォロー新着が使える（Cookie はフォルダ内に保存）
- **コメント NG**：共有 NG（コメントスコアのしきい値）と、自分の NGワード / NGユーザーID でコメントを隠せる（コメント一覧の右クリックからも追加）
- **再生速度**：`0.5x`〜`2.0x` を下操作バーのコンボで切り替え
- **キーボード操作**：`←` / `→` で10秒シーク、`↑` / `↓` で音量、`F` で全画面

### コメント NG（共有 NG・NGワード・NGユーザーID）

ニコニコ動画のコメントにはコメントスコア（`score`）が付いていて、公式と同じしきい値で非表示にできます（`⚙` 設定 →「コメント」タブ →「コメント NG」）。

| 共有 NG | 隠すコメント |
| --- | --- |
| オフ | スコアでは隠しません |
| 弱 | スコア -10000 以下 |
| 中（既定） | スコア -4800 以下 |
| 強 | スコア -1000 以下 |

- 自分の NG は **NG ワード**（本文の部分一致。大文字小文字・全角半角の違いは無視。`/キーワード/` で正規表現も使えます）と **NG ユーザーID** の2種類です
- 右パネルのコメント一覧で行を右クリックすると、**このワードを NG に追加…**（本文を初期値にした入力欄）と **この投稿者を NG に追加** が選べます
- 追加・変更はコメント一覧と動画上の弾幕（ASS 字幕）の両方にすぐ反映されます（弾幕は作り直して読み込み直します）
- 設定は `nico_config.json` の `ng_shared_level` / `ng_words` / `ng_user_ids` に保存されます

### 再生速度とキーボード操作

下操作バーの速度コンボで `0.5x` / `0.75x` / `1.0x` / `1.25x` / `1.5x` / `2.0x` を切り替えられます（mpv の `speed`。選んだ速度は次に起動したときも使います）。

| キー | 動作 |
| --- | --- |
| `←` / `→` | 10秒戻す / 10秒進める |
| `↑` / `↓` | 音量 +5 / -5（右パネルのスライダーとも同期） |
| `F` | 動画だけ全画面（もう一度 `F` か `Esc` で戻る） |
| `Space` | 再生 / 一時停止 |
| `F11` | 動画全画面の切り替え |

文字入力中（URL 欄・検索欄・コメント入力欄）やダイアログが開いている間は、キーを横取りしません。スライダーやコメント一覧にフォーカスがあるときの矢印キーは、その部品の操作を優先します。

## ダウンロードして使う（Windows）

Python のインストールは要りません。

1. [Releases](https://github.com/sepiosnatto/nico-player/releases) から最新版の `nico_player-windows-x64.zip` をダウンロードします。
2. zip を**解凍**して、できた `nico_player` フォルダを好きな場所に置きます。
3. フォルダの中の **`nico_player.exe` をダブルクリック**して起動します。
   - 初回は起動に数秒かかることがあります。
   - 「Windows によって PC が保護されました」と青い画面が出たら、「詳細情報」→「実行」で起動できます（署名のないアプリでよく出る警告です）。
4. 動画を見るにはインターネット接続が必要です。ログインすると履歴やフォロー新着も使えます。

> **`nico_player.exe` は `_internal` フォルダとセットで動きます。**
> `nico_player.exe` だけを別の場所にコピーすると起動できません。移動やバックアップのときは `nico_player` フォルダごと扱ってください。

操作の詳しい説明は、zip に同梱している **[使い方ガイド.md](使い方ガイド.md)**（画面写真つき）を読んでください。

## ソースコードから動かす

Windows で Python 3.10 以上を想定しています（動作確認は Windows ＋ Python 3.12）。

```powershell
git clone https://github.com/sepiosnatto/nico-player.git
cd nico-player

python -m venv .venv
.\.venv\Scripts\activate

pip install -r requirements.txt
```

**`libmpv-2.dll` をこのフォルダに置きます。** PyPI では入らないので、mpv の Windows 向け配布ビルドから取得してください。

- [shinchiro/mpv-winbuild-cmake の Releases](https://github.com/shinchiro/mpv-winbuild-cmake/releases) から `mpv-dev-x86_64-*.7z` をダウンロード
- 7-Zip で展開し、中の **`libmpv-2.dll`** を `nico_player.py` と同じフォルダにコピー

起動します。

```powershell
python nico_player.py
```

`nico_player.py` は起動時に自分のフォルダを `PATH` と DLL 検索パスへ追加するので、DLL はフォルダに置くだけで見つかります。

### 依存パッケージについて

| パッケージ | 用途 |
| --- | --- |
| `PySide6` / `PySide6-WebEngine` | UI と、ログインに使う WebView |
| `python-mpv` | mpv（`libmpv-2.dll`）での再生 |
| `yt-dlp` | 動画 URL・ストリームの取得 |
| `requests` | ニコニコ動画 API の呼び出し |
| `imageio-ffmpeg` | `一括読込再生` と `⬇` 保存で使う ffmpeg を同梱。自分で用意した `ffmpeg.exe` を `PATH` かこのフォルダに置いても構いません（その順に探します） |
| `pycryptodomex` | 暗号化ストリーム（AES-128）の復号を高速化（任意） |

## ファイル構成

| ファイル | 役割 |
| --- | --- |
| `nico_player.py` | エントリポイント。メインウィンドウ・mpv 再生・ASS 弾幕生成・ログイン |
| `nico_settings.py` | 設定ウィンドウ（アカウント・最前面・文字サイズ・テーマ・コメント NG・アップデート） |
| `nico_update_check.py` | アップデート確認の状態管理と、右パネル下部の更新通知 |
| `nico_updater.py` | 自己アップデートのダウンロードとフォルダの差し替え（GUI に依存しない部分） |
| `runtime_compat.txt` | 更新の「土台世代」。軽量更新を使ってよいかの判定に使う（リリース本文の `<!-- runtime-compat: N -->` と一致するときだけ軽量版） |
| `nico_vo.py` | 映像出力方式（`vo_mode`）の定義。設定のコンボと起動時の mpv で共用 |
| `nico_panel.py` | 右側パネル（ホーム / コメント・概要 / 履歴 / 検索 / マイページ）と分離ウィンドウ |
| `nico_api.py` | ニコニコ動画 API 呼び出し、Cookie 保存、設定ファイル読み書き、ASS 生成 |
| `nico_ng.py` | コメント NG（共有 NG のしきい値・NGワード・NGユーザーID）の判定。Qt に依存しない純粋な処理 |
| `nico_stream.py` | 通常再生のストリーム URL 解決（Python 同梱の `yt_dlp` → mpv。外部 `yt-dlp.exe` 不要） |
| `nico_hls_proxy.py` | HLS のローカル中継（127.0.0.1）。`.m3u8`・セグメント取得の自動リトライ、AES-128 復号とセグメントの連結配信（1本の fMP4 として mpv へ渡す）、mpv へ渡す URL からの Cookie／署名トークンの隔離 |
| `requirements.txt` | 依存パッケージ |
| `使い方ガイド.md` | 画面写真つきの操作ガイド（配布 zip にも同梱） |
| `images/` | README・ガイドで使うスクリーンショット |
| `.github/workflows/release.yml` | Windows 用 zip の自動ビルド（タグ push で Releases に添付） |
| `LICENSE` / `THIRD_PARTY_NOTICES.md` | 本体の MIT ライセンスと、同梱ライブラリのライセンス |

### リリースビルド

`v1.0.1` のようなタグを push すると、GitHub Actions が Windows 用の `nico_player-windows-x64.zip` を組み立てて Releases に添付します。手元でビルドする場合:

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --noconsole --onedir --name nico_player `
  --add-binary "libmpv-2.dll;." `
  --collect-all imageio_ffmpeg `
  --collect-all Cryptodome `
  nico_player.py
```

`dist/nico_player/` に `使い方ガイド.md`・`images/`・`LICENSE` をコピーしてから zip にしてください。

## 再生が止まるときの詳細ログ（切り分け用）

通常再生で特定の秒数だけ映像が止まる、音声だけ先に進む、といった症状の原因を調べるための詳細ログがあります。次のどれかで有効になります。

- `⚙` 設定 →「再生・ログ」タブ →「ログ（切り分け用）」→ **再生の詳細ログを出す（デバッグ）** にチェック（その場で反映されます）
- `python nico_player.py --verbose` で起動
- 環境変数 `NICO_MPV_VERBOSE=1` を付けて起動

有効にすると、mpv のログ（映像・音声・通信に関わる行）と、1秒ごとの再生状態が `[diag:tick]` として `nico_verbose.log`（アプリと同じフォルダ）に書き出されます。EXE をダブルクリックで起動しても記録が残ります。

```
[diag:tick] pos=15.23 v_cache=8.00 a_cache=7.90 avsync=0.12 eof=False paused=False idle=False buf=100.0 cache_dur=30.00 drop=0 dec_drop=0 mistimed=0 vf_fps=59.94
```

- `pos` … 再生位置（秒）／`v_cache` `a_cache` … 映像・音声のキャッシュ残量（秒）
- `avsync` … 音声と映像のずれ（秒）。大きいほど映像が遅れている
- `eof` `paused` `idle` … 終端・一時停止・読み込み待ち
- `buf` … バッファリングの進み具合（%）、`cache_dur` … 先読み済みの長さ（秒）
- `drop` `dec_drop` `mistimed` … 落としたフレーム数、`vf_fps` … 実際に描画できている fps

ふだんはオフのままで構いません（ログが増えます）。`nico_verbose.log` が 5MB を超えると、次に有効にしたときに `nico_verbose.log.1` へ退避します。Cookie や URL の署名トークンらしき値は `***` に伏せて書き出すので、そのまま人に送って調べてもらえます。

## HLS のローカル中継（自動リトライと連結配信）

通常再生（HLS）は、アプリ内で起動するローカル中継（`127.0.0.1` の空きポート）を経由して再生します。中継が上流（domand）から `.m3u8`・セグメント・キーを取得し、mpv には中継の URL だけを渡します。

Domand のセグメントは AES-128 で暗号化されていて、FFmpeg の HLS 読み込みでは映像が途中で終端扱いになってしまう問題がありました。そのため中継は、セグメントを復号しながら init セグメントと連結し、**1本の fMP4 ストリーム**（`http://127.0.0.1:<port>/s/<token>/stream/video.mp4`、音声は `audio.mp4`）として mpv に渡します（v1.1.0〜）。

- 上流の一時エラー（5xx / 429・タイムアウト・接続切れ）は短い間隔で最大3回まで自動リトライします
- 連結ストリームは途中位置から読めないため、現在位置から離れたシークはアプリ側で行います（連結 URL に `?start=<秒>` を付けて、その位置から連結し直す）。シークバーの全体長は、動画情報（API）由来の長さを表示します
- 中継のログは `[hls-proxy]` `[hls-proxy:retry]` `[hls-proxy:err]` として詳細ログ（`--verbose`）と `nico_verbose.log` に出ます。URL のクエリ（署名トークン）は `?***` に伏せます
- 中継を起動できないときは、従来どおり上流 URL を直接 mpv に渡します
- 映像だけが終端前に終わってしまう場合は、`[video-eof-resume]` を出して同じ位置から自動復帰します（8秒クールダウン・最大5回・120秒進んだら回数リセット）

## ローカルに作られるファイル（Git 管理外）

`.gitignore` で以下を除外しています。個人の Cookie や設定、ビルド成果物はコミットしないでください。

```
__pycache__/  *.pyc  nico_cookies.txt  nico_config.json  web_profile/  downloads/
_danmaku_temp.ass  *.dll  *.exe  build/  dist/  *.spec  nico_verbose.log*
```

- `nico_cookies.txt` … ログイン Cookie（他人に見せない・共有しない）
- `nico_config.json` … テーマ・文字サイズなどの設定
- `web_profile/` … ログイン用 WebEngine のプロファイル
- `downloads/` … `⬇` で保存した MP4
- `_danmaku_temp.ass` … 再生時に生成される一時的な ASS 字幕
- `nico_verbose.log` … 詳細ログ（`⚙` の「再生の詳細ログを出す」をチェックしたときだけ）
- `%TEMP%\nico_player_cache` … `一括読込再生` 用の一時ファイル（別の動画に切り替える／アプリを閉じると削除）

## 注意と免責事項

- 本アプリは**ニコニコ動画の非公式なサードパーティ製ツール**です。株式会社ドワンゴおよびニコニコ動画とは一切関係ありません。
- ニコニコ動画側の仕様変更や API の変更で、予告なく動かなくなることがあります。
- 動画のダウンロード・保存は、**私的利用の範囲**で、各サービスの利用規約を守って行ってください。保存した動画の再配布・公開はできません。
- 本アプリの使用によって生じた損害・不利益について、作者は責任を負いません。**自己責任で**ご利用ください。
- ログイン情報（`nico_cookies.txt`、`web_profile/`）はあなたのアカウントそのものです。他人に渡したり、リポジトリにコミットしたりしないでください。

## ライセンス

本体（`nico_player.py` / `nico_panel.py` / `nico_settings.py` / `nico_update_check.py` / `nico_updater.py` / `nico_vo.py` / `nico_stream.py` / `nico_api.py` と文書）は **MIT License**（[LICENSE](LICENSE)）です。

同梱・依存するサードパーティ製ソフトウェアは、それぞれのライセンスに従います。

| コンポーネント | ライセンス |
| --- | --- |
| PySide6 / Qt for Python | LGPL-3.0（または GPL / 商用） |
| python-mpv | GPLv2+ または LGPLv2.1+（本アプリは LGPLv2.1+ で利用） |
| libmpv / mpv（`libmpv-2.dll`） | GPLv2+（Windows 向け配布ビルド） |
| yt-dlp | Unlicense |
| imageio-ffmpeg | BSD-2-Clause |
| ffmpeg | FFmpeg 本体のライセンス（ビルドにより LGPL / GPL） |
| pycryptodomex | BSD-2-Clause / Public Domain |
| requests | Apache-2.0 |

詳しくは [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) を参照してください。
