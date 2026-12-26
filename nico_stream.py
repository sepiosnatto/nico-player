"""ニコニコ動画の再生 URL を yt_dlp（Python ライブラリ）で解決する

これまでの「通常の再生」は mpv の ytdl_hook に任せていたため、mpv が外部の
``yt-dlp`` / ``yt-dlp.exe`` を起動できない環境（Python も yt-dlp.exe も無い
EXE 配布先）では再生が始まらなかった。「一括読込再生」は Python 同梱の
``yt_dlp`` を使っていたので動いていた、という差がそのまま不具合になっていた。

ここでは ``yt_dlp`` をライブラリとして呼び、mpv に渡す再生 URL（映像 / 音声 /
HTTP ヘッダ / Cookie）を取り出す。mpv 側は URL をそのまま再生するだけで、
外部プロセスには依存しない。

ニコニコ動画（domand）の典型的な返り値は次の 2 通り:

* 単一ストリーム: ``info["url"]`` に映像＋音声の URL が入る
* 分離ストリーム: ``info["requested_formats"]`` に映像（``vcodec != "none"``）と
  音声（``vcodec == "none"`` かつ ``acodec != "none"``）の 2 本が入り、
  トップレベルの ``url`` は ``None``。ヘッダは各 format の ``http_headers`` に
  ``User-Agent`` などが入る。

このモジュールは Qt / mpv に依存しないので、テストからそのまま呼べる。
"""

import html as _html
import itertools
import json
import os
import re
import time
import shutil
import subprocess
import sys
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Optional

#: 映像＋音声を別々に取る（結合は mpv 側が行うので ffmpeg は不要）
DEFAULT_FORMAT = "bestvideo+bestaudio/best"

#: 解決した URL を使い回す上限（秒）。ニコ動の HLS URL には有効期限があるので、
#: これを超えたら再接続時に取り直す。
STREAM_URL_TTL_SECONDS = 600.0

#: HLS / HTTP の通信切断に耐えるための ffmpeg(avformat) の再接続オプション。
#: ニコ動は映像と音声を別の HLS ストリームで配るので、一時的な切断でも
#: 「映像は進むのに音声だけ止まる」ことがある。
#:
#: 注意: ``stream-lavf-o`` は値をカンマで区切るため、``reconnect_on_http_error``
#: の ``4xx,5xx`` は mpv の固定長クォート ``%N%string``（N は UTF-8 のバイト数、
#: ここでは 7）で囲む。囲まないと黙って ``4xx`` だけになり、5xx では再接続しない。
STREAM_LAVF_RECONNECT = (
    "reconnect=1,reconnect_streamed=1,reconnect_on_network_error=1,"
    "reconnect_on_http_error=%7%4xx,5xx,reconnect_delay_max=5"
)

#: 先読み（キャッシュ）の秒数。音声が途切れないよう短すぎない値にする。
STREAM_CACHE_SECS = 60
#: 先読みで保持する最大バイト数（メモリ使用量の上限）。
STREAM_DEMUXER_MAX_BYTES = "500MiB"
#: 先読みの秒数（demuxer-readahead-secs）。
STREAM_READAHEAD_SECS = 120.0


def stream_resilience_options() -> dict:
    """通信切断耐性のために mpv へ入れるプロパティ（名前 → 値）

    mpv の初期化オプションではなく、再生のたびにプロパティとして入れる。
    古い libmpv ビルドが知らない名前でも、初期化全体を落とさずに無視できる。
    """
    return {
        "stream-lavf-o": STREAM_LAVF_RECONNECT,
        "cache-secs": STREAM_CACHE_SECS,
        "demuxer-max-bytes": STREAM_DEMUXER_MAX_BYTES,
        "demuxer-readahead-secs": STREAM_READAHEAD_SECS,
    }


class StreamResolveError(RuntimeError):
    """ストリーム URL を解決できなかった"""


#: yt-dlp の代表的なニコ動エラー（小文字の部分一致）と、ユーザー向けの案内。
#: 上から順に判定するので、より具体的なものを先に置く。
_STREAM_ERROR_GUIDES = (
    (
        ("no video formats found",),
        "この動画は再生できませんでした。\n"
        "DRM（著作権保護）やブラウザ専用の配信方式、または視聴権限の制限により、"
        "このアプリでは再生できない動画（一部の公式チャンネル動画など）の可能性があります。\n"
        "ブラウザでニコニコ動画を開いて再生してください。",
    ),
    (
        ("channel members only",),
        "この動画はチャンネル会員限定です。\n"
        "ニコニコ動画でチャンネルに加入しているアカウントでログインしているか確認してください。",
    ),
    (
        ("ppv video",),
        "この動画は有料（PPV）動画です。\n"
        "このアプリでは有料動画を再生できない場合があります。\n"
        "ブラウザのニコニコ動画で再生してください。",
    ),
    (
        ("premium members only",),
        "この動画はニコニコプレミアム会員限定です。\n"
        "プレミアム会員のアカウントでログインしているか確認してください。",
    ),
    (
        (
            "geo restriction",
            "geo-restricted",
            "not available from your location",
        ),
        "この動画は地域制限により、現在の場所からは再生できません。",
    ),
)


def format_stream_error_message(message: str) -> str:
    """ストリーム解決エラーの生文字列を、画面に出す日本語メッセージに整形する（純粋関数）

    代表的な yt-dlp のエラーは原因と対処が分かる日本語に置き換える。
    それ以外（ログイン・ネットワーク等）は従来どおりの案内に元のエラー詳細を添える。
    """
    raw = str(message or "").strip()
    lowered = raw.lower()
    for keywords, guide in _STREAM_ERROR_GUIDES:
        if any(keyword in lowered for keyword in keywords):
            return guide
    return (
        "動画の読み込みに失敗しました。\n"
        "ログイン状態やネットワークを確認して、もう一度お試しください。\n"
        f"詳細: {raw}"
    )


@dataclass
class StreamInfo:
    """mpv に渡す再生情報"""

    video_url: str
    audio_url: Optional[str] = None
    http_headers: dict = field(default_factory=dict)
    cookies: Optional[str] = None
    title: str = ""

    @property
    def has_audio(self) -> bool:
        """音声を別ストリームで渡すか"""
        return bool(self.audio_url)

    def summary(self) -> str:
        """ログ用の短い説明"""
        return (
            f"video={'あり' if self.video_url else 'なし'} "
            f"audio={'あり' if self.audio_url else 'なし'} "
            f"headers={len(self.http_headers or {})}"
        )


def is_latest(token, current_token) -> bool:
    """読み込み結果が最新の要求のものか（古い結果は捨てる）"""
    return token == current_token


# Set-Cookie の属性。Cookie ヘッダには入れない
_COOKIE_ATTRIBUTES = {
    "domain", "path", "expires", "max-age", "secure", "httponly", "samesite",
}


#: Cookie を送ってよいドメイン（境界付き末尾一致で判定する）。
#: 配信は delivery.domand.nicovideo.jp 等 nicovideo.jp 配下で、サムネイル等の
#: nimg.jp もニコ動の配信ドメイン。それ以外（プレイリストに混ざった外部
#: ホストやリダイレクト先）へログイン Cookie を漏らさない。
COOKIE_DOMAINS = ("nicovideo.jp", "nimg.jp")

#: yt-dlp（ライブラリ）での解決全体の上限（秒）。外部 yt-dlp.exe 経路の
#: 既定タイムアウトとそろえる。
RESOLVE_TIMEOUT_SECONDS = 90.0
#: yt-dlp のソケット単位のタイムアウト（秒）
RESOLVE_SOCKET_TIMEOUT_SECONDS = 15.0
#: dアニメ支店会員版への自動切り替えをたどる上限（無限再帰防止）
DANIME_LINK_MAX_DEPTH = 2


def host_matches_domain(host, domain) -> bool:
    """ホスト名がドメインそのものか、そのサブドメインか（境界付き末尾一致）"""
    host = str(host or "").strip().lower().rstrip(".")
    domain = str(domain or "").strip().lower().lstrip(".").rstrip(".")
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def cookie_domain_allowed(domain) -> bool:
    """Cookie の Domain 属性が送信許可ドメインか"""
    return any(host_matches_domain(domain, d) for d in COOKIE_DOMAINS)


def url_allows_cookies(url) -> bool:
    """この URL のホストへ Cookie を送ってよいか"""
    try:
        host = urllib.parse.urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return False
    return cookie_domain_allowed(host)


def _cookies_for_allowed_domain(cookies):
    """yt-dlp の cookies 文字列を、許可ドメインのものだけ残して返す

    Domain 属性が付いていて許可ドメインでなければ丸ごと捨てる。
    Domain 属性が無い場合は送信先側（プロキシ／mpv 反映時）で絞る。
    """
    if not cookies or not isinstance(cookies, str):
        return None
    for stem in cookies.split(";"):
        name, sep, value = stem.strip().partition("=")
        if sep and name.strip().lower() == "domain":
            return cookies if cookie_domain_allowed(value.strip()) else None
    return cookies

def cookie_header_value(cookies) -> str:
    """yt-dlp の ``cookies`` 文字列を Cookie ヘッダ用の ``name=value; ...`` に直す

    ``info["cookies"]`` は Set-Cookie 風で ``Domain=.nicovideo.jp; Path=/;``
    などの属性が混ざる。これをそのまま ``Cookie:`` ヘッダに入れると不正な値に
    なり、ニコ動の HLS プレイリストが 403 で取得できなくなる（実測）。
    属性を落として名前と値だけをつなぐ。
    """
    if not cookies:
        return ""
    pairs = []
    for stem in str(cookies).split(";"):
        stem = stem.strip()
        if not stem or "=" not in stem:
            continue
        name, _, value = stem.partition("=")
        name = name.strip()
        value = value.strip()
        if not name or name.lower() in _COOKIE_ATTRIBUTES:
            continue
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def _format_url(fmt) -> str:
    """format / info から再生に使う URL を取り出す

    分離ストリームでは ``url`` が HLS のメディアプレイリスト（m3u8）、
    単一ストリームでは ``url`` がそのまま再生 URL になる。
    """
    if not isinstance(fmt, dict):
        return ""
    for key in ("url", "manifest_url", "fragment_base_url"):
        value = fmt.get(key)
        if value:
            return str(value)
    return ""


def _has_video(fmt) -> bool:
    vcodec = (fmt or {}).get("vcodec")
    return bool(vcodec) and str(vcodec).lower() != "none"


def _is_audio_only(fmt) -> bool:
    fmt = fmt or {}
    acodec = fmt.get("acodec")
    vcodec = fmt.get("vcodec")
    has_audio = bool(acodec) and str(acodec).lower() != "none"
    no_video = (not vcodec) or str(vcodec).lower() == "none"
    return has_audio and no_video


def _merge_headers(*sources) -> dict:
    """http_headers を先勝ちでまとめる（キーの大文字小文字は無視）"""
    merged = {}
    seen = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key, value in src.items():
            if not key or not value:
                continue
            lowered = str(key).lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            merged[str(key)] = str(value)
    return merged


def stream_info_from_info(info) -> StreamInfo:
    """``yt_dlp`` の info dict から StreamInfo を作る（純粋関数）"""
    if not isinstance(info, dict):
        raise StreamResolveError("再生情報を取得できませんでした")

    requested = [
        f for f in (info.get("requested_formats") or [])
        if isinstance(f, dict) and _format_url(f)
    ]

    video_fmt = audio_fmt = None
    if requested:
        video_fmt = next((f for f in requested if _has_video(f)), None)
        if video_fmt is None:
            # 映像かどうか判定できない形式しか無い場合は先頭を使う
            video_fmt = requested[0]
        audio_fmt = next((f for f in requested if _is_audio_only(f)), None)
        if audio_fmt is video_fmt:
            audio_fmt = None
        video_url = _format_url(video_fmt)
        audio_url = _format_url(audio_fmt) if audio_fmt is not None else None
    else:
        video_url = _format_url(info)
        audio_url = None
        if not video_url:
            raise StreamResolveError(
                "再生 URL を取得できませんでした"
                f"（format={info.get('format') or info.get('format_id') or '不明'}）"
            )

    cookies = info.get("cookies") or None
    for fmt in (video_fmt, audio_fmt):
        if not cookies and isinstance(fmt, dict) and fmt.get("cookies"):
            cookies = fmt["cookies"]
    if not isinstance(cookies, str):
        cookies = None
    cookies = _cookies_for_allowed_domain(cookies)

    headers = _merge_headers(
        (video_fmt or {}).get("http_headers"),
        (audio_fmt or {}).get("http_headers"),
        info.get("http_headers"),
    )

    return StreamInfo(
        video_url=video_url,
        audio_url=audio_url,
        http_headers=headers,
        cookies=cookies,
        title=str(info.get("title") or info.get("fulltitle") or ""),
    )


def _short_error(err) -> str:
    text = str(err or "").strip().replace("\n", " ")
    return text[:300] if text else err.__class__.__name__


def resolve_stream(watch_url: str, cookiefile: Optional[str] = None,
                   ydl_factory=None, logger=None,
                   fmt: str = DEFAULT_FORMAT,
                   timeout: float = RESOLVE_TIMEOUT_SECONDS) -> StreamInfo:
    """watch URL から再生用の StreamInfo を取り出す（ネットワークアクセスあり）

    :param cookiefile: ログイン Cookie（Netscape 形式）。存在するときだけ渡す
    :param ydl_factory: テスト用。``yt_dlp.YoutubeDL`` と同じ呼び出し方のもの
    :param logger: yt-dlp のログ受け口（debug/info/warning/error）
    """
    if not watch_url:
        raise StreamResolveError("URL が空です")

    if ydl_factory is None:
        try:
            import yt_dlp
        except Exception as e:  # pragma: no cover - 通常は同梱されている
            raise StreamResolveError(f"yt_dlp を読み込めません: {e}") from e
        ydl_factory = yt_dlp.YoutubeDL

    opts = {
        "format": fmt,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "socket_timeout": RESOLVE_SOCKET_TIMEOUT_SECONDS,
    }
    if logger is not None:
        opts["logger"] = logger
    if cookiefile and os.path.exists(cookiefile):
        opts["cookiefile"] = cookiefile

    # extract_info が固まっても呼び出し側を無期限に待たせないよう、
    # 全体にも上限を付ける（ソケット単位の socket_timeout と併用）。
    result = {}

    def _extract():
        try:
            with ydl_factory(opts) as ydl:
                result["info"] = ydl.extract_info(watch_url, download=False)
        except BaseException as e:  # メイン側で包み直す
            result["error"] = e

    worker = threading.Thread(target=_extract, daemon=True,
                              name="ytdlp-resolve")
    worker.start()
    worker.join(timeout if timeout and timeout > 0 else None)
    if worker.is_alive():
        raise StreamResolveError(
            f"yt-dlp での取得がタイムアウトしました（{timeout:g}秒）")
    if "error" in result:
        e = result["error"]
        if isinstance(e, StreamResolveError):
            raise e
        raise StreamResolveError(_short_error(e)) from e
    info = result.get("info")

    return stream_info_from_info(info)


# --- domand 直接解決（yt-dlp が取れない会員限定・購入者限定動画用） ---

_DOMAND_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")


def _load_cookiefile_into_session(sess, cookiefile):
    """Netscape 形式の Cookie ファイルを requests セッションへ読み込む"""
    if not cookiefile or not os.path.exists(cookiefile):
        return False
    has_session = False
    with open(cookiefile, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.rstrip("\r\n").split("\t")
            if len(parts) < 7:
                continue
            domain, _flag, cpath, _secure, _exp, name, value = parts[:7]
            if not cookie_domain_allowed(domain):
                continue
            sess.cookies.set(name, value, domain=domain, path=cpath or "/")
            if name == "user_session":
                has_session = True
    return has_session


def parse_domand_master_playlist(text, videos, audios):
    """マスタープレイリストから最高品質の映像・音声プレイリスト URL を選ぶ

    videos / audios は api/watch の domand.videos / audios（qualityLevel 付き）。
    戻り値は (video_url, audio_url)。見つからなければ ("", "")。
    """
    def best_id(items):
        avail = [i for i in (items or []) if i.get("isAvailable") and i.get("id")]
        if not avail:
            return ""
        return max(avail, key=lambda i: i.get("qualityLevel") or 0)["id"]

    want_video = best_id(videos)
    want_audio = best_id(audios)
    video_url = audio_url = ""
    lines = [ln.strip() for ln in str(text or "").splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA:") and 'TYPE=AUDIO' in line:
            m = re.search(r'GROUP-ID="([^"]+)"', line)
            u = re.search(r'URI="([^"]+)"', line)
            if m and u and m.group(1) == want_audio:
                audio_url = u.group(1)
        elif line.startswith("#EXT-X-STREAM-INF:"):
            # 次の非コメント行がバリアント URL。ファイル名が映像IDと一致するもの
            for nxt in lines[i + 1:]:
                if not nxt or nxt.startswith("#"):
                    continue
                if want_video and f"/{want_video}.m3u8" in nxt:
                    video_url = nxt
                break
    return video_url, audio_url


def _domand_from_watch_page(sess, video_id, headers, diag=None):
    """視聴ページの server-response から domand 情報を取り出す（予備経路）

    api/watch/v3 で media が返らない購入者限定動画でも、ブラウザで見られる
    なら視聴ページ側には再生データが入っていることがある。
    戻り値は (data, domand) または (None, None)。
    diag（リスト）を渡すと、失敗理由を診断文字列用に追記する。
    """
    try:
        res = sess.get(f"https://www.nicovideo.jp/watch/{video_id}",
                       headers=headers, timeout=15)
        m = re.search(r'<meta name="server-response" content="([^"]+)"',
                      res.text or "")
        if not m:
            return None, None
        payload = json.loads(_html.unescape(m.group(1)))
        resp = ((payload.get("data") or {}).get("response") or {})
        data = resp.get("dataSet") or ((resp.get("$watchV4") or {}).get("data")) or {}
        domand = ((data.get("media") or {}).get("domand") or {})
        if domand.get("accessRightKey"):
            return data, domand
        if diag is not None:
            diag.append("watch_page=domandなし")
    except Exception as e:
        if diag is not None:
            diag.append(f"watch_page={_short_error(e)}")
    return None, None


def _find_video_ids(obj, found=None):
    """JSON を再帰的に走査して so/sm/nm 形式の動画IDを集める（診断用）"""
    if found is None:
        found = set()
    if isinstance(obj, dict):
        for v in obj.values():
            _find_video_ids(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _find_video_ids(v, found)
    elif isinstance(obj, str):
        found.update(re.findall(r"(?:sm|nm|so)\d{6,}", obj))
    return found


def _find_danime_linked_video(sess, video_id, headers, diag=None):
    """購入者限定動画に対応する dアニメ支店会員版の動画IDを探す

    公式視聴ページが叩く channelVideoDAnimeLinks API を使う。
    入会済み（isChannelMember）で linkedVideoId があればそれを返す。
    diag（リスト）を渡すと、確認自体の失敗理由を診断文字列用に追記する
    （「入会していない」と「確認できなかった」を区別するため）。
    """
    try:
        res = sess.get(
            "https://public-api.ch.nicovideo.jp/v1/user/channelVideoDAnimeLinks",
            headers=headers, params={"videoId": video_id}, timeout=15)
        items = ((res.json().get("data") or {}).get("items") or [])
        for item in items:
            linked = item.get("linkedVideoId") or ""
            if linked and linked != video_id and item.get("isChannelMember"):
                return linked
    except Exception as e:
        if diag is not None:
            diag.append(f"danime_link={_short_error(e)}")
    return ""


def resolve_stream_domand(watch_url: str, cookiefile: Optional[str] = None,
                          session_factory=None, _danime_depth: int = 0) -> StreamInfo:
    """domand のアクセス権を自前で取得して再生 URL を解決する

    yt-dlp が「No video formats found」になる会員限定・購入者限定（PPV）
    動画向けのフォールバック。ブラウザで視聴できるアカウントの Cookie が
    あれば、公式プレイヤーと同じ手順（api/watch → access-rights/hls）で
    マスタープレイリストを取り、最高品質の映像・音声を選ぶ。
    """
    m = re.search(r"((?:sm|nm|so)\d+)", watch_url or "")
    if not m:
        raise StreamResolveError("動画IDを特定できませんでした")
    video_id = m.group(1)

    if session_factory is None:
        try:
            import requests
        except Exception as e:
            raise StreamResolveError(f"requests を読み込めません: {e}") from e
        session_factory = requests.Session
    sess = session_factory()
    logged_in = _load_cookiefile_into_session(sess, cookiefile)
    headers = {
        "User-Agent": _DOMAND_UA,
        "X-Frontend-Id": "6",
        "X-Frontend-Version": "0",
    }
    path = "v3" if logged_in else "v3_guest"
    try:
        res = sess.get(
            f"https://www.nicovideo.jp/api/watch/{path}/{video_id}",
            headers=headers,
            params={"actionTrackId": f"AAAAAAAAAA_{int(time.time() * 1000)}"},
            timeout=15,
        )
        payload = res.json()
    except Exception as e:
        raise StreamResolveError(f"domand: 動画情報の取得に失敗: {_short_error(e)}") from e

    data = payload.get("data") or {}
    domand = ((data.get("media") or {}).get("domand") or {})
    videos = domand.get("videos") or []
    audios = domand.get("audios") or []
    access_key = domand.get("accessRightKey") or ""
    track_id = ((data.get("client") or {}).get("watchTrackId") or "")
    fallback_diag = []
    if not (videos and audios and access_key and track_id):
        # api/watch で駄目なら視聴ページ側の埋め込みデータを試す
        page_data, page_domand = _domand_from_watch_page(
            sess, video_id, headers, diag=fallback_diag)
        if page_domand:
            data, domand = page_data, page_domand
            videos = domand.get("videos") or []
            audios = domand.get("audios") or []
            access_key = domand.get("accessRightKey") or ""
            track_id = ((data.get("client") or {}).get("watchTrackId") or "")
    if not (videos and audios and access_key and track_id):
        # dアニメ支店入会済みなら会員版動画へ自動切り替え（コメントは元IDのまま）
        linked = (_find_danime_linked_video(sess, video_id, headers,
                                            diag=fallback_diag)
                  if _danime_depth < DANIME_LINK_MAX_DEPTH else "")
        if linked:
            return resolve_stream_domand(
                f"https://www.nicovideo.jp/watch/{linked}",
                cookiefile=cookiefile, session_factory=lambda: sess,
                _danime_depth=_danime_depth + 1)
        meta = payload.get("meta") or {}
        reason = data.get("reasonCode") or meta.get("errorCode") or ""
        viewer = data.get("viewer") or {}
        media = data.get("media") or {}
        diag = (f"status={meta.get('status')} logged_in={logged_in} "
                f"viewer={'あり' if viewer else 'なし'} "
                f"media_keys={sorted(media.keys())} "
                f"domand_keys={sorted(domand.keys())} "
                f"videos={len(videos)}(可{sum(1 for v in videos if v.get('isAvailable'))}) "
                f"audios={len(audios)}(可{sum(1 for a in audios if a.get('isAvailable'))}) "
                f"key={'あり' if access_key else 'なし'} "
                f"track={'あり' if track_id else 'なし'} "
                f"viewer_keys={sorted(viewer.keys())} "
                f"payment={str(data.get('payment'))[:600]} ppv={data.get('ppv')} "
                f"channel={str(data.get('channel'))[:300]} "
                f"delivery={str(media.get('delivery'))[:200]}")
        # watch/lazy 側に会員版への手がかりが無いか診断する
        lazy_ids = []
        try:
            auth_key = ((data.get("lazy") or {}).get("authKey") or "")
            if auth_key and track_id:
                lr = sess.post(
                    f"https://nvapi.nicovideo.jp/v4/watch/lazy/{video_id}",
                    headers={**headers, "Content-Type": "application/json"},
                    json={"actionTrackId": track_id, "keyToken": auth_key},
                    timeout=15,
                )
                lazy_ids = sorted(_find_video_ids(lr.json()) - {video_id})
        except Exception:
            pass
        diag += (f" lazy_ids={lazy_ids} data_keys={sorted(data.keys())} "
                 f"external={str(data.get('external'))[:400]} "
                 f"waku={str(data.get('waku'))[:200]} "
                 f"marquee={str(data.get('marquee'))[:200]} "
                 f"baseVideo={data.get('baseVideo')} "
                 f"fallback={' '.join(fallback_diag) or 'なし'}")
        raise StreamResolveError(
            "domand: 再生データが返りませんでした"
            + (f"（{reason}）" if reason else "")
            + f" [{diag}]"
            + "。視聴権のあるアカウントでログインしているか確認してください"
        )

    outputs = list(itertools.product(
        [v["id"] for v in videos if v.get("isAvailable") and v.get("id")],
        [a["id"] for a in audios if a.get("isAvailable") and a.get("id")],
    ))
    try:
        res = sess.post(
            f"https://nvapi.nicovideo.jp/v1/watch/{video_id}/access-rights/hls",
            headers={
                **headers,
                "Content-Type": "application/json",
                "X-Access-Right-Key": access_key,
                "X-Request-With": "https://www.nicovideo.jp",
            },
            params={"actionTrackId": track_id},
            data=json.dumps({"outputs": outputs}).encode(),
            timeout=15,
        )
        content_url = ((res.json().get("data") or {}).get("contentUrl") or "")
        if not content_url:
            raise StreamResolveError(
                f"domand: アクセス権の取得に失敗しました（HTTP {res.status_code}）")
        master = sess.get(content_url, headers=headers, timeout=15)
        master.raise_for_status()
    except StreamResolveError:
        raise
    except Exception as e:
        raise StreamResolveError(f"domand: アクセス権の取得に失敗: {_short_error(e)}") from e

    video_url, audio_url = parse_domand_master_playlist(master.text, videos, audios)
    if not video_url:
        raise StreamResolveError("domand: プレイリストから映像を選べませんでした")

    # access-rights の応答で付いた domand_bid 等を中継へ引き継ぐ
    cookie_pairs = "; ".join(
        f"{c.name}={c.value}" for c in sess.cookies
        if c.name and c.value and cookie_domain_allowed(getattr(c, "domain", "")))
    return StreamInfo(
        video_url=video_url,
        audio_url=audio_url or None,
        http_headers={"User-Agent": _DOMAND_UA,
                      "Referer": f"https://www.nicovideo.jp/watch/{video_id}"},
        cookies=cookie_pairs or None,
        title=str(((data.get("video") or {}).get("title")) or ""),
    )


def find_external_ytdlp(which=None, isfile=None) -> Optional[str]:
    """外部の yt-dlp 実行ファイルを探す（無ければ None）

    Python の yt_dlp での解決に失敗したときの保険。EXE 配布先には無いのが普通。
    """
    which = which or shutil.which
    isfile = isfile or os.path.isfile
    exe_name = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"

    # 正規の置き場所（アプリのフォルダ / Python の Scripts）。
    # カレントディレクトリは見ない：開いたフォルダに置かれた yt-dlp.exe を
    # 拾って実行してしまうのを防ぐ（PATH に "." が入っている場合も同様）。
    trusted_dirs = []
    try:
        trusted_dirs.append(os.path.dirname(os.path.abspath(sys.argv[0])))
    except Exception:
        pass
    try:
        trusted_dirs.append(os.path.dirname(sys.executable))
        trusted_dirs.append(os.path.join(os.path.dirname(sys.executable), "Scripts"))
    except Exception:
        pass

    try:
        found = which("yt-dlp")
        if found and isfile(found):
            found_dir = os.path.dirname(os.path.abspath(found))
            try:
                cwd = os.path.abspath(os.getcwd())
            except Exception:
                # カレントが分からないときは「カレントでない」と断定できない。
                # PATH 経由の候補は信頼できる置き場所にある場合だけ採用する
                # （fail-closed。開いたフォルダの yt-dlp.exe を拾わないため）
                cwd = None
            if cwd is None:
                if found_dir in trusted_dirs:
                    return found
            elif found_dir != cwd or found_dir in trusted_dirs:
                return found
    except Exception:
        pass

    candidates = [os.path.join(d, exe_name) for d in trusted_dirs if d]

    for cand in candidates:
        try:
            if cand and isfile(cand):
                return cand
        except Exception:
            continue
    return None


def resolve_stream_with_exe(exe_path: str, watch_url: str,
                            cookiefile: Optional[str] = None,
                            runner=None, timeout: int = 90) -> StreamInfo:
    """外部の yt-dlp(.exe) を ``-J`` で呼んで StreamInfo を取り出す（保険）

    mpv の ytdl_hook は使わず、ここで JSON を受け取って同じ経路で再生する。
    """
    if not exe_path:
        raise StreamResolveError("yt-dlp の実行ファイルが見つかりません")
    if not watch_url:
        raise StreamResolveError("URL が空です")

    cmd = [exe_path, "--no-warnings", "-J", "--no-playlist", "--format", DEFAULT_FORMAT]
    if cookiefile and os.path.exists(cookiefile):
        cmd += ["--cookies", cookiefile]
    cmd += ["--", watch_url]

    run = runner or subprocess.run
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if runner is None and os.name == "nt":
        # コンソール無し起動でも黒い窓が出ないようにする
        kwargs["creationflags"] = 0x08000000

    try:
        proc = run(cmd, **kwargs)
    except Exception as e:
        raise StreamResolveError(f"yt-dlp を実行できません: {e}") from e

    stdout = getattr(proc, "stdout", "") or ""
    returncode = getattr(proc, "returncode", 1)
    if returncode != 0 or not stdout.strip():
        stderr = (getattr(proc, "stderr", "") or "").strip().splitlines()
        detail = f": {stderr[-1]}" if stderr else ""
        raise StreamResolveError(f"yt-dlp での取得に失敗しました{detail}")

    try:
        info = json.loads(stdout)
    except Exception as e:
        raise StreamResolveError(f"yt-dlp の出力を解釈できません: {e}") from e

    return stream_info_from_info(info)


def _set_prop(player, name: str, value) -> bool:
    """mpv のプロパティを（使える方法で）設定する。失敗しても落とさない"""
    try:
        setter = getattr(player, "_set_property", None)
        if callable(setter):
            setter(name, value)
        else:
            player[name] = value
        return True
    except Exception:
        try:
            player.command("set", name, value)
            return True
        except Exception:
            return False


def apply_to_player(player, stream: StreamInfo, log=None) -> bool:
    """StreamInfo を mpv に反映する（play() の前に呼ぶ）

    * 音声が分離している場合は ``audio-files`` に音声 URL を入れる
    * ``User-Agent`` / ``Referer`` は mpv の専用プロパティへ
    * 残りのヘッダ（Cookie など）は ``http-header-fields`` へ
    * 通信切断・音声枯渇に耐えるための先読み/再接続設定を入れる

    :return: ``audio-files`` の設定に成功したか
    """
    log = log or (lambda *_a, **_k: None)
    headers = dict(stream.http_headers or {})

    # 再接続とキャッシュの設定は、ファイルを開く前に必ず入れておく
    # （再生中に音声だけ枯渇するのを減らす）
    for name, value in stream_resilience_options().items():
        if not _set_prop(player, name, value):
            log(f"[stream] {name} を設定できませんでした: {value}")

    # 大文字小文字を無視して専用プロパティ行きのヘッダを取り出す
    lowered = {str(k).lower(): k for k in headers}
    user_agent = headers.pop(lowered["user-agent"], None) if "user-agent" in lowered else None
    referer = headers.pop(lowered["referer"], None) if "referer" in lowered else None
    cookie = headers.pop(lowered["cookie"], None) if "cookie" in lowered else None
    if not cookie and stream.cookies:
        cookie = stream.cookies
    if cookie:
        cookie = cookie_header_value(cookie)
    # mpv はヘッダを映像・音声の両方へ付けるので、どちらか一方でも
    # 許可ドメイン外なら Cookie は付けない（外部ホストへ漏らさない）。
    if cookie and url_allows_cookies(stream.video_url) and (
            not stream.audio_url or url_allows_cookies(stream.audio_url)):
        headers["Cookie"] = cookie

    if stream.audio_url:
        ok = _set_prop(player, "audio-files", [stream.audio_url])
        if not ok:
            log(f"[stream] audio-files を設定できませんでした: {stream.audio_url[:80]}")
    else:
        ok = _set_prop(player, "audio-files", [])

    # Cookie を含むヘッダが入らないと 403 で再生失敗し、原因が残らない。
    # 失敗は名前だけログに残す（値＝Cookie 等は出さない）
    if not _set_prop(player, "user-agent", user_agent or ""):
        log("[stream] user-agent を設定できませんでした")
    if not _set_prop(player, "referrer", referer or ""):
        log("[stream] referrer を設定できませんでした")

    fields = [f"{k}: {v}" for k, v in headers.items() if v not in (None, "")]
    if not _set_prop(player, "http-header-fields", fields if fields else []):
        names = ", ".join(sorted(headers)) or "なし"
        log(f"[stream] http-header-fields を設定できませんでした（項目: {names}）")
    return ok
