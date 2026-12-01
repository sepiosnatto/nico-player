# サードパーティ製ソフトウェアのライセンス

## 本体のライセンス（MIT）

このリポジトリのソースコード（`nico_player.py` / `nico_panel.py` / `nico_settings.py` /
`nico_update_check.py` / `nico_updater.py` / `nico_vo.py` / `nico_stream.py` / `nico_api.py`）と
文書（`README.md`・`使い方ガイド.md` など）は **MIT License**（[LICENSE](LICENSE)）です。

`LICENSE` には MIT License の標準的な全文だけを置き、適用範囲や同梱物の扱いに関する補足は
このファイルにまとめています。

## 同梱・依存するソフトウェア

動かすために使っているライブラリや、配布用 zip に同梱されるバイナリには、
それぞれ別のライセンスが適用されます。以下は 2026-12-01 時点で、PyPI・GitHub の
公開メタデータを確認してまとめたものです。

| コンポーネント | バージョンの目安 | ライセンス | 入手元 |
| --- | --- | --- | --- |
| PySide6 / PySide6-WebEngine / Shiboken6（Qt for Python） | 6.12 系 | LGPL-3.0-only または GPL-2.0-only または GPL-3.0-only（本アプリは LGPL-3.0 で利用） | https://pypi.org/project/PySide6/ （メタデータ: `License-Expression: LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only`） |
| python-mpv | 1.0.8 | GPLv2+ または LGPLv2.1+ のデュアル（本アプリは LGPLv2.1+ で利用） | https://github.com/jaseg/python-mpv （`LICENSE.GPL` / `LICENSE.LGPL`） |
| libmpv / mpv（`libmpv-2.dll`） | mpv git `bcde6b93cc` 相当（例: 20261111 ビルド） | mpv 本体は GPLv2+ / LGPLv2.1+ のデュアル。Windows 向け配布ビルド（shinchiro/mpv-winbuild-cmake）は GPL コンポーネントを含む **GPLv2+** | https://github.com/mpv-player/mpv ・ https://github.com/shinchiro/mpv-winbuild-cmake |
| yt-dlp | 2026.11.23 系 | Unlicense | https://pypi.org/project/yt-dlp/ ・ https://github.com/yt-dlp/yt-dlp |
| imageio-ffmpeg | 0.8.x | BSD-2-Clause | https://pypi.org/project/imageio-ffmpeg/ ・ https://github.com/imageio/imageio-ffmpeg |
| ffmpeg（imageio-ffmpeg が同梱する `ffmpeg.exe`） | imageio-ffmpeg の同梱版 | FFmpeg 本体のライセンス（ビルドにより LGPL / GPL） | https://ffmpeg.org/legal.html |
| pycryptodomex | 3.24 系 | BSD-2-Clause および Public Domain | https://pypi.org/project/pycryptodomex/ ・ https://www.pycryptodome.org |
| requests | 2.34 系 | Apache-2.0 | https://pypi.org/project/requests/ |
| Python 本体 | 3.12（ビルド用） | PSF-2.0 | https://www.python.org/ |

## 配布物（Release の zip）について

配布用の `nico_player-windows-x64.zip` には、上の表のうち PySide6（Qt の DLL）、
libmpv（`libmpv-2.dll`）、imageio-ffmpeg（`ffmpeg.exe`）、pycryptodomex、requests、yt-dlp が
同梱されます。ライセンス上、次の点に留意しています。

- **Qt / PySide6（LGPL-3.0）**: Qt の DLL は `_internal/` 以下に独立したファイルとして
  同梱しており、利用者が同じ ABI の DLL に差し替えられます（LGPL が求める
  「再リンクの手段」を確保）。PySide6 のライセンス全文は PyPI の配布物
  （`PySide6_Essentials` の `LICENSE` ファイル）に含まれています。
- **libmpv（GPLv2+）**: `libmpv-2.dll` は exe と同じフォルダに単体ファイルとして置いてあり、
  利用者が差し替え・削除できます。GPLv2 の全文は `licenses/mpv-LICENSE.GPL` に同梱し、
  対応するソースは上記 mpv のリポジトリ（ビルドに使われたコミット `bcde6b93cc`）と、
  ビルドスクリプトのリポジトリで公開されています。
- **ffmpeg**: imageio-ffmpeg が同梱する `ffmpeg.exe` は FFmpeg 本体のライセンスに従います。
  詳細は https://ffmpeg.org/legal.html を参照してください。

## ライセンス全文の入手先

- MIT: このリポジトリの [LICENSE](LICENSE)
- LGPL-3.0: https://www.gnu.org/licenses/lgpl-3.0.html
- GPL-2.0: https://www.gnu.org/licenses/old-licenses/gpl-2.0.html
- LGPL-2.1: https://www.gnu.org/licenses/old-licenses/lgpl-2.1.html
- Apache-2.0: https://www.apache.org/licenses/LICENSE-2.0
- BSD-2-Clause: https://opensource.org/license/bsd-2-clause
- Unlicense: https://unlicense.org/

## 注意

このプロジェクトはニコニコ動画の非公式なサードパーティ製ツールで、株式会社ドワンゴおよび
ニコニコ動画とは一切関係ありません。「ニコニコ動画」「niconico」などの名称・商標は
それぞれの権利者に帰属します。
