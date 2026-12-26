"""ローカル HLS 中継（プロキシ）サーバー

通常再生（HLS）で、上流（ニコ動 domand）の一時エラーや「特定の秒数で映像だけ
``eof`` になって打ち切られる」問題に耐えるための、127.0.0.1 上の小さな中継。

    mpv ──▶ http://127.0.0.1:<port>/s/<token>/video.m3u8 ──▶ 上流 .m3u8
                     └─ /s/<token>/r/<id>（セグメント・キー・init）

中継がやること:

* ``.m3u8`` を上流からリトライ付きで取得し、``#EXT-X-KEY`` / ``#EXT-X-MAP`` /
  セグメント URI をローカルの短い参照 URL へ書き換える。署名トークン付きの
  上流 URL はここで吸収され、mpv のログには出ない。
* セグメント／キー／init の取得では、登録時の ``User-Agent`` / ``Referer`` /
  ``Cookie`` を付けて上流へ中継する（``Range`` はそのまま転送）。
* ネットワークエラー・タイムアウト・5xx/429 は短いバックオフで数回リトライ。
  だめなら ``[hls-proxy:err]`` を伏字 URL で記録して 502 を返す
  （mpv 側の再接続・ウォッチドッグが拾える状態にする）。
* 診断ログ: メディアプレイリストを返すたび（内容が変わったときだけ）に
  ``[hls-proxy:playlist]`` へセグメント数・合計尺・``#EXT-X-ENDLIST`` の
  有無・最終セグメントを記録する。映像と音声で合計尺が食い違えば
  ``[hls-proxy:warn]`` も出す。「映像だけ途中で eof になる」場合に、
  上流プレイリスト自体が短いのか、途中のセグメント取得で失敗したのか、
  mpv/ffmpeg 側が要求を止めたのかを切り分けるための材料。
  セグメント参照にはプレイリスト内での番号と終了秒を紐づけておき、
  失敗ログとプレイリスト再読込時のログで「最後に要求されたセグメント」が
  トラック別に分かるようにする。配信できたセグメントの到達点（最大番号）は
  ``[hls-proxy:seg]`` に記録するので、中継が何番まで配ったか（＝ mpv/ffmpeg
  が何番まで要求したか）が再生後に追える。プレイリスト診断には
  ``#EXT-X-DISCONTINUITY`` / ``#EXT-X-KEY`` / ``#EXT-X-MAP`` が何番目の
  セグメントから効くか（``events=discontinuity@155`` など）も併記する。
* セグメント実物の保存（任意）: 環境変数 ``NICO_HLS_DUMP_SEGS`` に
  番号（例 ``154,155``）を指定すると、そのセグメントと init（MAP）を
  ``NICO_HLS_DUMP_DIR``（既定 ``hls_seg_dump``）へ保存し、box 構造と
  ``tfdt`` を ``[hls-proxy:dump]`` に記録する。環境変数の代わりに、
  作業フォルダかモジュールのフォルダへ ``hls_dump_segs.txt``（中身は
  番号をカンマ区切りで並べたもの）を置いても有効になる。``Range``
  付きの要求でも先頭からのものは保存し、全体より短い場合は
  ``_partial`` 付きで残す（``moof``／``tfdt`` は先頭側にあるため）。
  セグメントが AES-128 暗号化されている場合は、プレイリストの
  ``#EXT-X-KEY`` で鍵を取得して先頭だけ復号し（復号済みの先頭は
  ``.dec-head`` として併せて保存）、復号後の box を記録する。
  デマルチプレクサが特定のセグメントから先を読まない場合に、その
  セグメントの中身を前のセグメントと比べるための材料。
* 連結配信: ``/s/<token>/stream/video.mp4`` / ``audio.mp4`` では、
  init セグメントと全メディアセグメントを（AES-128 暗号化されていれば
  復号しながら）1本の fMP4 として返す。mpv には HLS のデマルチプレクサを
  経由させず、通常の MP4 として読ませるための形式で、「特定のセグメント
  境界から先が読めなくなる」問題を回避する。先頭からの順次読みには
  そのまま流し、``Range`` 要求には全体サイズを確定させて 206 で応える
  （シーク対応）。init の尺（mvhd など）が 0 の場合は、プレイリストの
  合計尺で埋めてから返す。
* mpv のシークで切られた通信（``ConnectionResetError`` / ``BrokenPipeError``）は
  静かに捨てる。

Qt / mpv に依存しないので、テストからそのまま起動できる。
"""

from __future__ import annotations

import hashlib
import os
import sys
import re
import secrets
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

#: 書き換えたプレイリストの Content-Type（mpv / ffmpeg は拡張子が無くても
#: これで HLS と判断できる）
PLAYLIST_CONTENT_TYPE = "application/vnd.apple.mpegurl"

#: 同時に保持するストリーム登録数（古いものから捨ててメモリ肥大を防ぐ）
MAX_STREAMS = 5
#: 1ストリームあたりに保持する参照（セグメント等）の数
MAX_REFS_PER_STREAM = 4000
#: 上流取得のリトライ回数とバックオフ（秒）
DEFAULT_RETRIES = 3
DEFAULT_BACKOFF = 0.4
DEFAULT_TIMEOUT = 15.0
#: リトライ対象の HTTP ステータス
RETRY_HTTP_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
#: 上流の読み取り単位
CHUNK_SIZE = 64 * 1024
#: これを超える本文はメモリに溜めず、そのまま流す（巨大セグメント対策）
STREAMING_THRESHOLD = 32 * 1024 * 1024

#: プレイリスト中の ``URI="..."``（EXT-X-KEY / MAP / MEDIA / PART など）
_URI_ATTR_RE = re.compile(r'(?i)(URI=")([^"]*)(")')


# ---------------------------------------------------------------------------
# ログの伏字
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = (
    (re.compile(r"(?i)(cookie\s*[:=]\s*)([^\s,;\]]+)"), r"\1***"),
    (re.compile(r"(?i)((?:user_)?session[_a-z]*\s*=\s*)[^\s,;&\]]+"), r"\1***"),
    (re.compile(
        r"(?i)((?:hdnts|hls_token|dmc_token|access_token|token|signature|sig|"
        r"api[_-]?key|auth)\s*=\s*)[^\s,;&\]]+"), r"\1***"),
    (re.compile(r"(?i)(authorization\s*:\s*(?:bearer|basic)?\s*)[^\s,;\]]+"), r"\1***"),
)


def redact_text(text) -> str:
    """ログ1行から Cookie・署名トークンらしき値を伏せる"""
    out = str(text or "")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_url(url) -> str:
    """URL をログに出せる形にする（クエリ＝署名トークンは丸ごと伏せる）"""
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return "***"
    if not parts.scheme or not parts.netloc:
        return _SECRET_PATTERNS[1][0].sub(r"\1***", text)
    query = "?***" if parts.query else ""
    return redact_text(f"{parts.scheme}://{parts.netloc}{parts.path}{query}")


def is_hls_url(url) -> bool:
    """mpv に直接渡す HLS（.m3u8）の URL か

    ``http(s)://`` で、パスまたはクエリに ``.m3u8`` / ``m3u8`` を含むもの。
    """
    text = str(url or "").strip()
    lowered = text.lower()
    if not lowered.startswith(("http://", "https://")):
        return False
    if ".m3u8" in lowered:
        return True
    try:
        parts = urllib.parse.urlsplit(lowered)
    except ValueError:
        return False
    if parts.path.endswith(".m3u"):
        return True
    try:
        query = urllib.parse.parse_qs(parts.query)
    except ValueError:
        return False
    return any("m3u8" in str(value) for values in query.values() for value in values)


def cookie_header_value(cookies) -> str:
    """yt-dlp の ``cookies`` 文字列を Cookie ヘッダ用の ``name=value; ...`` に直す

    nico_stream と同じ規則（Domain / Path などの属性は落とす）。中継だけを
    単体で使う場面もあるので、ここでも同じ変換を持っておく。
    """
    if not cookies:
        return ""
    attributes = {"domain", "path", "expires", "max-age", "secure", "httponly", "samesite"}
    pairs = []
    for stem in str(cookies).split(";"):
        stem = stem.strip()
        if not stem or "=" not in stem:
            continue
        name, _, value = stem.partition("=")
        name = name.strip()
        value = value.strip()
        if not name or name.lower() in attributes:
            continue
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


#: Cookie を送ってよいドメイン（境界付き末尾一致）。nico_stream と同じ規則。
#: プレイリストに外部ホストのセグメント／鍵が混ざっても、登録時の
#: Cookie をそこへ付けない。
COOKIE_DOMAINS = ("nicovideo.jp", "nimg.jp")


def host_matches_domain(host, domain) -> bool:
    """ホスト名がドメインそのものか、そのサブドメインか（境界付き末尾一致）"""
    host = str(host or "").strip().lower().rstrip(".")
    domain = str(domain or "").strip().lower().lstrip(".").rstrip(".")
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def url_allows_cookies(url) -> bool:
    """この URL のホストへ Cookie を送ってよいか"""
    try:
        host = urllib.parse.urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return False
    return any(host_matches_domain(host, d) for d in COOKIE_DOMAINS)


def headers_for_url(url, headers) -> dict:
    """送信先ホストに合わせてヘッダを絞る（許可外ホストへ Cookie を付けない）"""
    out = dict(headers or {})
    if not url_allows_cookies(url):
        for key in [k for k in out if str(k).lower() == "cookie"]:
            del out[key]
    return out


class _CookieSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """リダイレクト先が許可ドメイン外なら Cookie を落として追う"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and not url_allows_cookies(newurl):
            for key in [k for k in new_req.headers
                        if str(k).lower() == "cookie"]:
                del new_req.headers[key]
            for key in [k for k in new_req.unredirected_hdrs
                        if str(k).lower() == "cookie"]:
                del new_req.unredirected_hdrs[key]
        return new_req

# ---------------------------------------------------------------------------
# 登録されたストリーム
# ---------------------------------------------------------------------------

@dataclass
class ProxyStream:
    """中継に登録した結果（mpv に渡すローカル URL）"""

    token: str
    video_url: str
    audio_url: Optional[str] = None
    #: 連結配信（init + 全セグメントを復号して1本にした MP4）の URL
    video_stream_url: Optional[str] = None
    audio_stream_url: Optional[str] = None


@dataclass
class _Stream:
    token: str
    video_url: str
    audio_url: Optional[str]
    headers: dict
    #: 参照 ID → 上流 URL（セグメント・キー・init・子プレイリスト）
    refs: "OrderedDict[str, str]" = field(default_factory=OrderedDict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    #: 参照 ID → 診断情報（kind / index=セグメント番号 / end=終了秒 / name / track）
    ref_info: dict = field(default_factory=dict)
    #: トラック名 → 最後に要求されたセグメントの診断情報（ref_info と同じ形）
    last_segment_by_track: dict = field(default_factory=dict)
    #: トラック名 → 配信済みセグメント番号の最大値（到達フロンティア）
    segment_frontier: dict = field(default_factory=dict)
    #: プレイリスト診断の重複抑制（キー → 前回出した要約の署名）
    playlist_seen: dict = field(default_factory=dict)
    #: トラック名（video / audio）→ メディアプレイリストの合計尺（秒）
    track_totals: dict = field(default_factory=dict)
    #: トラック名 → ``#EXT-X-KEY`` の情報（method / url / iv）診断の復号用
    key_info: dict = field(default_factory=dict)
    #: トラック名 → 取得済みの鍵バイト列（診断の復号用キャッシュ）
    key_bytes: dict = field(default_factory=dict)
    #: トラック名 → メディアプレイリストの目録（連結配信用）
    #: ``{"init_url": str|None, "segments": [(番号, URL)], "total": 秒}``
    catalogs: dict = field(default_factory=dict)
    #: トラック名 → 連結配信の読み取り口（遅延生成して保持）
    concat_readers: dict = field(default_factory=dict)


class HlsProxyError(RuntimeError):
    """上流から取得できなかった"""

    def __init__(self, message: str, url: str = "", status: Optional[int] = None):
        super().__init__(message)
        self.url = url
        self.status = status


# ---------------------------------------------------------------------------
# HTTP サーバー
# ---------------------------------------------------------------------------

class _ProxyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, *args, **kwargs):
        self._handler_threads = set()
        self._handler_threads_lock = threading.Lock()
        self._active_handlers = {}
        self.closing = threading.Event()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # close() で待てるよう、開始前にスレッドを登録する
        thread = threading.Thread(
            target=self.process_request_thread,
            args=(request, client_address),
            daemon=True,
        )
        with self._handler_threads_lock:
            self._handler_threads.add(thread)
        thread.start()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._handler_threads_lock:
                self._handler_threads.discard(threading.current_thread())

    def register_handler(self, handler):
        with self._handler_threads_lock:
            self._active_handlers[id(handler)] = handler

    def unregister_handler(self, handler):
        with self._handler_threads_lock:
            self._active_handlers.pop(id(handler), None)

    def close_active_handlers(self):
        with self._handler_threads_lock:
            handlers = list(self._active_handlers.values())
        for handler in handlers:
            handler.close_connection = True
            try:
                handler.connection.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                handler.connection.close()
            except Exception:
                pass

    def join_handler_threads(self, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        current = threading.current_thread()
        while True:
            with self._handler_threads_lock:
                threads = [t for t in self._handler_threads
                           if t is not current and t.is_alive()]
            if not threads:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in threads:
                thread.join(timeout=min(0.1, remaining))

    def handle_error(self, request, client_address):
        # クライアント（mpv 等）が接続を強制終了したときの traceback は
        # 動作に影響しないので、コンソールを汚さないよう握りつぶす
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class _ProxyHandler(BaseHTTPRequestHandler):
    """中継のリクエスト処理（1リクエスト＝1スレッド）"""

    server_version = "nico-hls-proxy/1.0"
    protocol_version = "HTTP/1.1"

    # 既定では stderr に1行ずつ出す。中継のログは HlsProxy 側でまとめる。
    def log_message(self, fmt, *args):  # noqa: A003 - 基底クラスの名前
        return

    def do_GET(self):  # noqa: N802 - 基底クラスの名前
        self._handle(head=False)

    def do_HEAD(self):  # noqa: N802 - 基底クラスの名前
        self._handle(head=True)

    def handle(self):
        register = getattr(self.server, "register_handler", None)
        if callable(register):
            register(self)
        try:
            super().handle()
        finally:
            unregister = getattr(self.server, "unregister_handler", None)
            if callable(unregister):
                unregister(self)

    # --- ルーティング ---------------------------------------------------
    def _handle(self, head: bool):
        proxy = getattr(self.server, "proxy", None)
        if proxy is None:
            self._send_text(503, "proxy closed")
            return
        try:
            parts = [p for p in urllib.parse.urlsplit(self.path).path.split("/") if p]
        except ValueError:
            parts = []
        if len(parts) == 3 and parts[0] == "s" and parts[2] in ("video.m3u8", "audio.m3u8"):
            stream = proxy.get_stream(parts[1])
            if stream is None:
                self._send_text(404, "unknown stream")
                return
            url = stream.video_url if parts[2] == "video.m3u8" else stream.audio_url
            if not url:
                self._send_text(404, "no such track")
                return
            track = "video" if parts[2] == "video.m3u8" else "audio"
            proxy.serve(stream, url, self, head=head, track=track)
            return
        if len(parts) == 4 and parts[0] == "s" and parts[2] == "stream" \
                and parts[3] in ("video.mp4", "audio.mp4"):
            stream = proxy.get_stream(parts[1])
            if stream is None:
                self._send_text(404, "unknown stream")
                return
            track = "video" if parts[3] == "video.mp4" else "audio"
            if track == "audio" and not stream.audio_url:
                self._send_text(404, "no such track")
                return
            # ?start=<秒>: その位置を含むセグメントから連結し直す
            # （非 seekable なストリームでの遠距離シークをアプリ側で
            # 実現するための指定。位置合わせはセグメント内の tfdt と
            # プレイヤーの開始位置指定が担う）
            query = urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query)
            start_sec = 0.0
            try:
                start_sec = max(0.0, float((query.get("start") or ["0"])[0]))
            except (TypeError, ValueError):
                start_sec = 0.0
            proxy.serve_concat(stream, track, self, head=head,
                               start_sec=start_sec)
            return
        if len(parts) == 4 and parts[0] == "s" and parts[2] == "r":
            stream = proxy.get_stream(parts[1])
            if stream is None:
                self._send_text(404, "unknown stream")
                return
            url = proxy.lookup_ref(stream, parts[3])
            if not url:
                self._send_text(404, "unknown ref")
                return
            proxy.serve(stream, url, self, head=head, ref_id=parts[3])
            return
        self._send_text(404, "not found")

    # --- 応答ヘルパ -----------------------------------------------------
    def _send_text(self, status: int, text: str):
        body = (text + "\n").encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def write_body(self, data: bytes) -> bool:
        """本文を書く。切断・終了中なら False（呼び出し側は配信を打ち切る）"""
        closing = getattr(self.server, "closing", None)
        if closing is not None and closing.is_set():
            return False
        try:
            self.wfile.write(data)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                OSError):
            # mpv のシークで切られた。呼び出し側へ知らせて止めてもらう
            self.close_connection = True
            return False


# ---------------------------------------------------------------------------
# MP4 box の要約（セグメント保存時の診断用）
# ---------------------------------------------------------------------------

def _iter_boxes(data: bytes, start: int, end: int):
    """``data[start:end]`` の範囲にある top-level box を順に返す

    ``(type, offset, size, header_size)`` のタプルを yield する。
    壊れた／途中で切れたデータでは、読める範囲で静かに止める。
    """
    pos = start
    while pos + 8 <= end:
        (size,) = struct.unpack_from(">I", data, pos)
        box_type = data[pos + 4:pos + 8].decode("latin-1", errors="replace")
        header = 8
        if size == 1:
            if pos + 16 > end:
                break
            (size,) = struct.unpack_from(">Q", data, pos + 8)
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            break
        yield box_type, pos, size, header
        pos += size


# ---------------------------------------------------------------------------
# AES-128（暗号化セグメントの復号診断用、標準ライブラリのみで実装）
# ---------------------------------------------------------------------------

def _gf_mul(a: int, b: int) -> int:
    """GF(2^8) の乗算（多項式 x^8+x^4+x^3+x+1）"""
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        high = a & 0x80
        a = (a << 1) & 0xFF
        if high:
            a ^= 0x1B
        b >>= 1
    return result


def _gf_inv(x: int) -> int:
    if x == 0:
        return 0
    result = 1
    base = x
    exp = 254
    while exp:
        if exp & 1:
            result = _gf_mul(result, base)
        base = _gf_mul(base, base)
        exp >>= 1
    return result


def _build_aes_tables():
    def rotl8(value: int, shift: int) -> int:
        return ((value << shift) | (value >> (8 - shift))) & 0xFF

    sbox = []
    for i in range(256):
        inv = _gf_inv(i)
        sbox.append(inv ^ rotl8(inv, 1) ^ rotl8(inv, 2)
                    ^ rotl8(inv, 3) ^ rotl8(inv, 4) ^ 0x63)
    inv_sbox = [0] * 256
    for i, s in enumerate(sbox):
        inv_sbox[s] = i
    mul = {c: [_gf_mul(x, c) for x in range(256)] for c in (2, 3, 9, 11, 13, 14)}
    return sbox, inv_sbox, mul


_AES_SBOX, _AES_INV_SBOX, _AES_MUL = _build_aes_tables()


def _aes128_expand_key(key: bytes):
    """AES-128 の鍵拡張（11個のラウンド鍵を返す）"""
    words = list(key)
    rcon = 1
    while len(words) < 176:
        temp = words[-4:]
        if len(words) % 16 == 0:
            temp = [_AES_SBOX[temp[1]] ^ rcon, _AES_SBOX[temp[2]],
                    _AES_SBOX[temp[3]], _AES_SBOX[temp[0]]]
            rcon = _gf_mul(rcon, 2)
        for byte in temp:
            words.append(words[-16] ^ byte)
    return [words[i * 16:(i + 1) * 16] for i in range(11)]


def _aes_shift_rows(state, inverse: bool = False):
    out = [0] * 16
    for r in range(4):
        for c in range(4):
            src = (c - r) % 4 if inverse else (c + r) % 4
            out[r + 4 * c] = state[r + 4 * src]
    return out


def _aes_mix_columns(state, inverse: bool = False):
    out = [0] * 16
    for c in range(4):
        a0, a1, a2, a3 = state[4 * c:4 * c + 4]
        if not inverse:
            m2, m3 = _AES_MUL[2], _AES_MUL[3]
            out[4 * c] = m2[a0] ^ m3[a1] ^ a2 ^ a3
            out[4 * c + 1] = a0 ^ m2[a1] ^ m3[a2] ^ a3
            out[4 * c + 2] = a0 ^ a1 ^ m2[a2] ^ m3[a3]
            out[4 * c + 3] = m3[a0] ^ a1 ^ a2 ^ m2[a3]
        else:
            m9, m11 = _AES_MUL[9], _AES_MUL[11]
            m13, m14 = _AES_MUL[13], _AES_MUL[14]
            out[4 * c] = m14[a0] ^ m11[a1] ^ m13[a2] ^ m9[a3]
            out[4 * c + 1] = m9[a0] ^ m14[a1] ^ m11[a2] ^ m13[a3]
            out[4 * c + 2] = m13[a0] ^ m9[a1] ^ m14[a2] ^ m11[a3]
            out[4 * c + 3] = m11[a0] ^ m13[a1] ^ m9[a2] ^ m14[a3]
    return out


def _aes_encrypt_block(block, round_keys):
    state = [b ^ k for b, k in zip(block, round_keys[0])]
    for rnd in range(1, 10):
        state = [_AES_SBOX[b] for b in state]
        state = _aes_shift_rows(state)
        state = _aes_mix_columns(state)
        state = [b ^ k for b, k in zip(state, round_keys[rnd])]
    state = [_AES_SBOX[b] for b in state]
    state = _aes_shift_rows(state)
    return [b ^ k for b, k in zip(state, round_keys[10])]


def _aes_decrypt_block(block, round_keys):
    state = [b ^ k for b, k in zip(block, round_keys[10])]
    for rnd in range(9, 0, -1):
        state = _aes_shift_rows(state, inverse=True)
        state = [_AES_INV_SBOX[b] for b in state]
        state = [b ^ k for b, k in zip(state, round_keys[rnd])]
        state = _aes_mix_columns(state, inverse=True)
    state = _aes_shift_rows(state, inverse=True)
    state = [_AES_INV_SBOX[b] for b in state]
    return [b ^ k for b, k in zip(state, round_keys[0])]


def aes128_cbc_encrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC 暗号化（16バイト倍数長のデータ専用、テスト用）"""
    round_keys = _aes128_expand_key(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data) - 15, 16):
        block = [b ^ p for b, p in zip(data[off:off + 16], prev)]
        enc = _aes_encrypt_block(block, round_keys)
        out += bytes(enc)
        prev = enc
    return bytes(out)


def _aes128_cbc_decrypt_slow(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC 復号（素朴な実装。検証用／フォールバック）"""
    round_keys = _aes128_expand_key(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data) - 15, 16):
        block = list(data[off:off + 16])
        dec = _aes_decrypt_block(block, round_keys)
        out += bytes(d ^ p for d, p in zip(dec, prev))
        prev = block
    return bytes(out)


# --- 高速な復号（連結配信では数 MB のセグメントを実時間で復号するため） ---
#
# 使えるものから順に使う:
#   1. PyCryptodome（``Crypto``）/ ``cryptography`` が入っていればそれ
#   2. OpenSSL の libcrypto を ctypes 経由（Python 同梱のものが拾える）
#   3. T-table 化した純 Python 実装（素朴な実装より大幅に速い）
# どれも NIST テストベクタで自己検証してから採用する。

def _build_aes_td_tables():
    """復号用 T-table（InvSubBytes + InvMixColumns を1回の引き算に畳む）"""
    m9, m11, m13, m14 = (_AES_MUL[9], _AES_MUL[11], _AES_MUL[13], _AES_MUL[14])

    def pack(b0, b1, b2, b3):
        return (b0 << 24) | (b1 << 16) | (b2 << 8) | b3

    td0, td1, td2, td3 = [], [], [], []
    for x in range(256):
        s = _AES_INV_SBOX[x]
        td0.append(pack(m14[s], m9[s], m13[s], m11[s]))
        td1.append(pack(m11[s], m14[s], m9[s], m13[s]))
        td2.append(pack(m13[s], m11[s], m14[s], m9[s]))
        td3.append(pack(m9[s], m13[s], m11[s], m14[s]))
    return td0, td1, td2, td3


_AES_TD = _build_aes_td_tables()


def _aes128_expand_key_words(key: bytes):
    """鍵拡張を 32bit ワード列（44個）で返す"""
    words = list(struct.unpack(">4I", key))
    rcon = 1
    for i in range(4, 44):
        temp = words[i - 1]
        if i % 4 == 0:
            # RotWord + SubWord + Rcon
            temp = ((_AES_SBOX[(temp >> 16) & 0xFF] << 24)
                    | (_AES_SBOX[(temp >> 8) & 0xFF] << 16)
                    | (_AES_SBOX[temp & 0xFF] << 8)
                    | _AES_SBOX[(temp >> 24) & 0xFF]) ^ (rcon << 24)
            rcon = _gf_mul(rcon, 2)
        words.append(words[i - 4] ^ temp)
    return words


def _inv_mix_word(word: int) -> int:
    m9, m11, m13, m14 = (_AES_MUL[9], _AES_MUL[11], _AES_MUL[13], _AES_MUL[14])
    a0, a1, a2, a3 = (word >> 24) & 0xFF, (word >> 16) & 0xFF, (word >> 8) & 0xFF, word & 0xFF
    return ((m14[a0] ^ m11[a1] ^ m13[a2] ^ m9[a3]) << 24
            | (m9[a0] ^ m14[a1] ^ m11[a2] ^ m13[a3]) << 16
            | (m13[a0] ^ m9[a1] ^ m14[a2] ^ m11[a3]) << 8
            | (m11[a0] ^ m13[a1] ^ m9[a2] ^ m14[a3]))


def _aes128_decrypt_round_keys(key: bytes):
    """等価逆暗号（Equivalent Inverse Cipher）用の復号ラウンド鍵"""
    words = _aes128_expand_key_words(key)
    round_keys = [words[40:44]]
    for r in range(1, 10):
        round_keys.append([_inv_mix_word(w) for w in words[40 - 4 * r:44 - 4 * r]])
    round_keys.append(words[0:4])
    return round_keys


def _aes128_cbc_decrypt_fast(key: bytes, iv: bytes, data: bytes) -> bytes:
    """T-table 化した純 Python の AES-128-CBC 復号"""
    td0, td1, td2, td3 = _AES_TD
    inv_sbox = _AES_INV_SBOX
    round_keys = _aes128_decrypt_round_keys(key)
    out = bytearray(len(data))
    prev = struct.unpack(">4I", iv)
    for off in range(0, len(data) - 15, 16):
        c0, c1, c2, c3 = struct.unpack_from(">4I", data, off)
        rk = round_keys[0]
        s0, s1, s2, s3 = c0 ^ rk[0], c1 ^ rk[1], c2 ^ rk[2], c3 ^ rk[3]
        for rnd in range(1, 10):
            rk = round_keys[rnd]
            s0, s1, s2, s3 = (
                td0[s0 >> 24] ^ td1[(s3 >> 16) & 0xFF] ^ td2[(s2 >> 8) & 0xFF] ^ td3[s1 & 0xFF] ^ rk[0],
                td0[s1 >> 24] ^ td1[(s0 >> 16) & 0xFF] ^ td2[(s3 >> 8) & 0xFF] ^ td3[s2 & 0xFF] ^ rk[1],
                td0[s2 >> 24] ^ td1[(s1 >> 16) & 0xFF] ^ td2[(s0 >> 8) & 0xFF] ^ td3[s3 & 0xFF] ^ rk[2],
                td0[s3 >> 24] ^ td1[(s2 >> 16) & 0xFF] ^ td2[(s1 >> 8) & 0xFF] ^ td3[s0 & 0xFF] ^ rk[3],
            )
        rk = round_keys[10]
        o0 = ((inv_sbox[s0 >> 24] << 24) | (inv_sbox[(s3 >> 16) & 0xFF] << 16)
              | (inv_sbox[(s2 >> 8) & 0xFF] << 8) | inv_sbox[s1 & 0xFF]) ^ rk[0] ^ prev[0]
        o1 = ((inv_sbox[s1 >> 24] << 24) | (inv_sbox[(s0 >> 16) & 0xFF] << 16)
              | (inv_sbox[(s3 >> 8) & 0xFF] << 8) | inv_sbox[s2 & 0xFF]) ^ rk[1] ^ prev[1]
        o2 = ((inv_sbox[s2 >> 24] << 24) | (inv_sbox[(s1 >> 16) & 0xFF] << 16)
              | (inv_sbox[(s0 >> 8) & 0xFF] << 8) | inv_sbox[s3 & 0xFF]) ^ rk[2] ^ prev[2]
        o3 = ((inv_sbox[s3 >> 24] << 24) | (inv_sbox[(s2 >> 16) & 0xFF] << 16)
              | (inv_sbox[(s1 >> 8) & 0xFF] << 8) | inv_sbox[s0 & 0xFF]) ^ rk[3] ^ prev[3]
        struct.pack_into(">4I", out, off, o0, o1, o2, o3)
        prev = (c0, c1, c2, c3)
    return bytes(out)


def _aes_backend_crypto():
    from Crypto.Cipher import AES

    def decrypt(key, iv, data):
        return AES.new(key, AES.MODE_CBC, iv).decrypt(data)

    return decrypt


def _aes_backend_cryptography():
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    def decrypt(key, iv, data):
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        return decryptor.update(data) + decryptor.finalize()

    return decrypt


def _aes_backend_openssl():
    import ctypes
    import ctypes.util

    names = []
    found = ctypes.util.find_library("crypto")
    if found:
        names.append(found)
    names += ["libcrypto.so.3", "libcrypto.so", "libcrypto-3-x64.dll",
              "libcrypto-3.dll", "libcrypto-1_1-x64.dll", "libcrypto-1_1.dll",
              "libcrypto.dll", "libeay32.dll"]
    lib = None
    for name in names:
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    if lib is None:
        raise ImportError("libcrypto が見つかりません")
    lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
    lib.EVP_CIPHER_CTX_new.argtypes = []
    lib.EVP_CIPHER_CTX_free.restype = None
    lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
    lib.EVP_aes_128_cbc.restype = ctypes.c_void_p
    lib.EVP_aes_128_cbc.argtypes = []
    lib.EVP_DecryptInit_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.EVP_DecryptUpdate.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_int),
                                      ctypes.c_char_p, ctypes.c_int]
    lib.EVP_CIPHER_CTX_set_padding.argtypes = [ctypes.c_void_p, ctypes.c_int]
    cipher = lib.EVP_aes_128_cbc()
    if not cipher:
        raise ImportError("EVP_aes_128_cbc が使えません")

    def decrypt(key, iv, data):
        ctx = lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new に失敗")
        try:
            if lib.EVP_DecryptInit_ex(ctx, cipher, None, key, iv) != 1:
                raise RuntimeError("EVP_DecryptInit_ex に失敗")
            lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
            out = ctypes.create_string_buffer(len(data) + 32)
            out_len = ctypes.c_int(0)
            if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(out_len), data, len(data)) != 1:
                raise RuntimeError("EVP_DecryptUpdate に失敗")
            return out.raw[:out_len.value]
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)

    return decrypt


_AES_BACKEND = None
_AES_BACKEND_LOCK = threading.Lock()
#: ネイティブ backend の呼び出しを直列化する（ctypes 経由の OpenSSL は
#: 並行呼び出しで落ちる環境があるため。復号自体は一瞬で終わるので
#: 直列化しても実時間再生には影響しない）
_AES_CALL_LOCK = threading.Lock()
#: 自己検証用（NIST SP 800-38A の CBC テストベクタ先頭ブロック）
_AES_TEST_KEY = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
_AES_TEST_IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
_AES_TEST_CIPHER = bytes.fromhex("7649abac8119b246cee98e9b12e9197d")
_AES_TEST_PLAIN = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")


def _aes_decrypt_backend():
    """使える最速の復号バックエンドを（検証して）返す"""
    global _AES_BACKEND
    if _AES_BACKEND is not None:
        return _AES_BACKEND
    with _AES_BACKEND_LOCK:
        if _AES_BACKEND is not None:
            return _AES_BACKEND
        backend = None
        for factory in (_aes_backend_crypto, _aes_backend_cryptography,
                        _aes_backend_openssl):
            try:
                candidate = factory()
                if candidate(_AES_TEST_KEY, _AES_TEST_IV, _AES_TEST_CIPHER) == _AES_TEST_PLAIN:
                    backend = candidate
                    break
            except Exception:
                continue
        if backend is None:
            if _aes128_cbc_decrypt_fast(
                    _AES_TEST_KEY, _AES_TEST_IV, _AES_TEST_CIPHER) == _AES_TEST_PLAIN:
                backend = _aes128_cbc_decrypt_fast
                kind = "純Python（fast）"
            else:  # pragma: no cover - 実装バグ時の最後の砦
                backend = _aes128_cbc_decrypt_slow
                kind = "純Python（slow）"
            # 候補ごとの失敗は通常ケースだが、全滅して純Pythonに落ちると
            # 復号が遅くなりうるので、そのことだけ一度記録する
            try:
                print(f"[hls-proxy] ネイティブAESが使えないため{kind}で復号します",
                      flush=True)
            except Exception:
                pass
        _AES_BACKEND = backend
        return backend


def aes128_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC 復号（末尾の端数ブロックは切り捨てる）

    連結配信で大きなセグメントも実時間で復号できるよう、利用可能な
    最速のバックエンド（ネイティブ実装優先）を使う。
    """
    count = len(data) - (len(data) % 16)
    if count <= 0:
        return b""
    backend = _aes_decrypt_backend()
    with _AES_CALL_LOCK:
        return backend(key, iv, data[:count])


def _range_start(range_header: Optional[str]) -> Optional[int]:
    """``Range`` ヘッダの開始オフセットを返す

    ヘッダが無い場合は 0（全体要求）。``bytes=123-`` のような形なら
    その開始位置。サフィックス指定（``bytes=-500``）など解釈できない
    場合は ``None``。
    """
    if not range_header:
        return 0
    match = re.match(r"bytes=(\d+)-", range_header.strip())
    if not match:
        return None
    return int(match.group(1))


def summarize_mp4_boxes(data: bytes) -> str:
    """fMP4 セグメント／init の box 構造を1行に要約する

    例: ``styp(24),moof(1056)[track=1,tfdt=82800000],mdat(4756032)``
    ``moov`` がある場合は ``mvhd`` の timescale も併記する。
    パースできない場合は ``?`` を返す。
    """
    try:
        parts = []
        for box_type, off, size, header in _iter_boxes(data, 0, len(data)):
            label = box_type
            extras = []
            if box_type == "moof":
                for t2, o2, s2, h2 in _iter_boxes(data, off + header, off + size):
                    if t2 != "traf":
                        continue
                    for t3, o3, s3, h3 in _iter_boxes(data, o2 + h2, o2 + s2):
                        payload = data[o3 + h3:o3 + s3]
                        if t3 == "tfhd" and len(payload) >= 8:
                            (track_id,) = struct.unpack_from(">I", payload, 4)
                            extras.append(f"track={track_id}")
                        elif t3 == "tfdt" and len(payload) >= 8:
                            if payload[0] == 1 and len(payload) >= 12:
                                (value,) = struct.unpack_from(">Q", payload, 4)
                            else:
                                (value,) = struct.unpack_from(">I", payload, 4)
                            extras.append(f"tfdt={value}")
            elif box_type == "moov":
                for t2, o2, s2, h2 in _iter_boxes(data, off + header, off + size):
                    if t2 != "mvhd":
                        continue
                    payload = data[o2 + h2:o2 + s2]
                    try:
                        if payload[0] == 1 and len(payload) >= 28:
                            (timescale,) = struct.unpack_from(">I", payload, 20)
                        elif len(payload) >= 20:
                            (timescale,) = struct.unpack_from(">I", payload, 12)
                        else:
                            continue
                    except (IndexError, struct.error):
                        continue
                    extras.append(f"timescale={timescale}")
            if extras:
                label += "[" + ",".join(extras) + "]"
            parts.append(f"{label}({size})")
        return ",".join(parts) or "?"
    except Exception:
        return "?"


def _parse_range_header(value: Optional[str]):
    """``Range`` ヘッダを ``(start, end)``（end は排他・末尾までなら None）に

    サフィックス指定（``bytes=-500``）は ``(None, 500)`` のように
    start=None で「末尾から数えた長さ」を返す。解釈できない場合は None。
    """
    match = re.match(r"bytes=(\d*)-(\d*)\s*$", (value or "").strip())
    if not match:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:
        return (None, int(last))
    start = int(first)
    end = int(last) + 1 if last else None
    return (start, end)


def _patch_init_durations(data: bytes, total_seconds: float, log=None) -> bytes:
    """init セグメントの尺（mvhd / tkhd / mehd の 0）をプレイリストの合計尺で埋める

    fMP4 の init は尺が 0 のことが多く、そのままだと mpv が全体の長さを
    知らないまま再生を始めてシークバーが機能しない。連結配信では
    プレイリストの ``#EXTINF`` 合計が正確な尺なので、moov 内の尺フィールド
    （0 のものだけ）をその値で書き換えたコピーを返す。パースできない・
    書き換える場所が無い場合は元のデータをそのまま返す。
    書き換えに失敗した場合は log（渡された場合）に理由を残す
    （再生は続くがシークバーが効かなくなるため）。
    """
    if not data or not total_seconds or total_seconds <= 0:
        return data
    try:
        buf = bytearray(data)
        moov = None
        for box_type, off, size, header in _iter_boxes(buf, 0, len(buf)):
            if box_type == "moov":
                moov = (off, size, header)
                break
        if moov is None:
            return data
        off, size, header = moov
        body, end = off + header, off + size

        def read_uint(pos: int, length: int) -> int:
            return int.from_bytes(buf[pos:pos + length], "big")

        def write_duration(pos: int, length: int, timescale: int):
            if pos + length > end or timescale <= 0:
                return
            if read_uint(pos, length) != 0:
                return  # 既に尺が入っているものは触らない
            value = int(round(total_seconds * timescale))
            value = min(value, (1 << (8 * length)) - 1)
            buf[pos:pos + length] = value.to_bytes(length, "big")

        timescale = 0
        trak_ranges = []
        mvex_ranges = []
        for box_type, o2, s2, h2 in _iter_boxes(buf, body, end):
            if box_type == "mvhd":
                payload = o2 + h2
                if buf[payload] == 1:
                    timescale = read_uint(payload + 20, 4)
                    write_duration(payload + 24, 8, timescale)
                else:
                    timescale = read_uint(payload + 12, 4)
                    write_duration(payload + 16, 4, timescale)
            elif box_type == "trak":
                trak_ranges.append((o2 + h2, o2 + s2))
            elif box_type == "mvex":
                mvex_ranges.append((o2 + h2, o2 + s2))
        if timescale > 0:
            for start2, end2 in trak_ranges:
                for box_type, o3, s3, h3 in _iter_boxes(buf, start2, end2):
                    if box_type != "tkhd":
                        continue
                    payload = o3 + h3
                    if buf[payload] == 1:
                        write_duration(payload + 28, 8, timescale)
                    else:
                        write_duration(payload + 20, 4, timescale)
            for start2, end2 in mvex_ranges:
                for box_type, o3, s3, h3 in _iter_boxes(buf, start2, end2):
                    if box_type != "mehd":
                        continue
                    payload = o3 + h3
                    if buf[payload] == 1:
                        write_duration(payload + 4, 8, timescale)
                    else:
                        write_duration(payload + 4, 4, timescale)
        return bytes(buf)
    except Exception as e:
        if log is not None:
            log(f"[hls-proxy] init の尺の書き換えに失敗: {type(e).__name__}: {e}")
        return data


# ---------------------------------------------------------------------------
# 連結配信
# ---------------------------------------------------------------------------

class _ConcatReader:
    """1トラック分を「init + 全セグメント（復号済み）」の1本のファイルとして見せる

    HLS のプレイリスト（目録）をもとに、バイト範囲の読み取りへ答える。
    セグメントの平文は遅延取得して少数だけキャッシュする。平文サイズは、
    実際に取得したときか、暗号文の末尾だけを復号してパディング長から
    逆算したときに確定する（シーク時のオフセット計算用）。
    """

    #: 平文セグメントを保持する数（映像は1個 約5MB なので控えめに）
    CACHE_SEGMENTS = 4

    def __init__(self, proxy: "HlsProxy", stream: _Stream, track: str, catalog: dict):
        self._proxy = proxy
        self._stream = stream
        self._track = track
        self._init_url = catalog.get("init_url")
        self._segments = list(catalog.get("segments") or [])
        self.total_seconds = float(catalog.get("total") or 0.0)
        self._lock = threading.Lock()
        self._init_plain: Optional[bytes] = None
        self._cipher_sizes: list = [None] * len(self._segments)
        self._plain_sizes: list = [None] * len(self._segments)
        self._cache: "OrderedDict[int, bytes]" = OrderedDict()

    @property
    def segment_count(self) -> int:
        return len(self._segments)

    # --- 暗号化まわり ---------------------------------------------------
    def _key_info(self) -> Optional[dict]:
        with self._stream.lock:
            info = self._stream.key_info.get(self._track)
            return dict(info) if info else None

    def _encrypted(self) -> bool:
        info = self._key_info()
        return bool(info) and str(info.get("method", "")).upper() == "AES-128"

    def _segment_iv(self, index: int) -> bytes:
        info = self._key_info()
        if info and info.get("iv") is not None:
            return info["iv"]
        return int(index).to_bytes(16, "big")

    def _decrypt_segment(self, pos: int, body: bytes) -> bytes:
        """セグメント全体の平文を返す（PKCS#7 パディングは取り除く）"""
        if not self._encrypted():
            return body
        key = self._proxy._fetch_key_bytes(self._stream, self._track)
        if key is None:
            raise HlsProxyError("暗号鍵を取得できません", url=self._segments[pos][1])
        index = self._segments[pos][0]
        plain = aes128_cbc_decrypt(key, self._segment_iv(index), body)
        if plain:
            pad = plain[-1]
            if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
                plain = plain[:-pad]
        return plain

    # --- 上流フェッチ ---------------------------------------------------
    def _fetch_all(self, url: str, range_header: Optional[str] = None):
        """上流から本文を全部読む（``(status, headers, body)`` を返す）"""
        response = self._proxy._open(url, self._stream.headers,
                                     range_header=range_header)
        try:
            chunks = []
            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                chunks.append(chunk)
            status = int(getattr(response, "status", 200) or 200)
            return status, response.headers, b"".join(chunks)
        finally:
            try:
                response.close()
            except Exception:
                pass

    # --- init -------------------------------------------------------------
    def init_bytes(self) -> bytes:
        with self._lock:
            cached = self._init_plain
        if cached is not None:
            return cached
        data = b""
        if self._init_url:
            _, _, data = self._fetch_all(self._init_url)
        data = _patch_init_durations(data, self.total_seconds,
                                     log=self._proxy._log)
        with self._lock:
            if self._init_plain is None:
                self._init_plain = data
            return self._init_plain

    # --- セグメントの平文とサイズ ---------------------------------------
    def _note_plain(self, pos: int, cipher_len: int, plain: bytes) -> bytes:
        with self._lock:
            self._cipher_sizes[pos] = cipher_len
            self._plain_sizes[pos] = len(plain)
            self._cache[pos] = plain
            self._cache.move_to_end(pos)
            while len(self._cache) > self.CACHE_SEGMENTS:
                self._cache.popitem(last=False)
        return plain

    def segment_plain(self, pos: int) -> bytes:
        with self._lock:
            cached = self._cache.get(pos)
            if cached is not None:
                self._cache.move_to_end(pos)
                return cached
        _, _, body = self._fetch_all(self._segments[pos][1])
        return self._note_plain(pos, len(body), self._decrypt_segment(pos, body))

    def cipher_size(self, pos: int) -> int:
        with self._lock:
            known = self._cipher_sizes[pos]
        if known is not None:
            return known
        url = self._segments[pos][1]
        status, headers, body = self._fetch_all(url, "bytes=0-0")
        total = None
        content_range = headers.get("Content-Range") or ""
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[1]
            if tail.isdigit():
                total = int(tail)
        if total is None:
            if status == 200 and body:
                # Range が無視されて全体が返ってきた → そのまま活用する
                self._note_plain(pos, len(body), self._decrypt_segment(pos, body))
                return len(body)
            raise HlsProxyError("セグメントのサイズが分かりません", url=url)
        with self._lock:
            self._cipher_sizes[pos] = total
        return total

    def plain_size(self, pos: int) -> int:
        with self._lock:
            known = self._plain_sizes[pos]
            cached = self._cache.get(pos)
        if known is not None:
            return known
        if cached is not None:
            return len(cached)
        if not self._encrypted():
            size = self.cipher_size(pos)
            with self._lock:
                self._plain_sizes[pos] = size
            return size
        total = self.cipher_size(pos)
        if total <= 32:
            return len(self.segment_plain(pos))
        # 暗号文の末尾2ブロックだけ復号すれば、パディング長から平文サイズが分かる
        url = self._segments[pos][1]
        status, _, tail = self._fetch_all(url, f"bytes={total - 32}-{total - 1}")
        if status == 200 and tail:
            self._note_plain(pos, len(tail), self._decrypt_segment(pos, tail))
            with self._lock:
                return self._plain_sizes[pos]
        if len(tail) == 32:
            key = self._proxy._fetch_key_bytes(self._stream, self._track)
            if key is not None:
                last = aes128_cbc_decrypt(key, tail[:16], tail[16:])
                pad = last[-1] if last else 0
                if 1 <= pad <= 16 and last[16 - pad:] == bytes([pad]) * pad:
                    size = total - pad
                    with self._lock:
                        self._plain_sizes[pos] = size
                    return size
        # 末尾だけでは決められない場合は全体を取得して確定させる
        return len(self.segment_plain(pos))

    def total_size(self) -> int:
        total = len(self.init_bytes())
        for pos in range(len(self._segments)):
            total += self.plain_size(pos)
        return total

    def sizes_complete(self) -> bool:
        with self._lock:
            return all(size is not None for size in self._plain_sizes)

    def known_total_size(self) -> Optional[int]:
        """サイズが全部分かっている場合だけ全体のバイト数を返す"""
        if not self.sizes_complete():
            return None
        with self._lock:
            return len(self._init_plain or b"") + sum(
                size for size in self._plain_sizes if size is not None)

    # --- 読み取り ---------------------------------------------------------
    def read(self, start: int, end: Optional[int]):
        """``[start, end)`` のバイト列を順に返す（``end=None`` は最後まで）"""
        if end is None:
            end = float("inf")
        init = self.init_bytes()
        if start < len(init) and end > 0:
            stop = min(len(init), end)
            if stop > start:
                yield init[start:stop]
        offset = len(init)
        for pos in range(len(self._segments)):
            with self._lock:
                known = self._plain_sizes[pos]
            if known is not None:
                if offset + known <= start:
                    offset += known
                    continue
                plain = self.segment_plain(pos)
            elif start > offset:
                # 読み飛ばすだけなら、平文サイズの確定（末尾プローブ）で済ませる
                size = self.plain_size(pos)
                if offset + size <= start:
                    offset += size
                    continue
                plain = self.segment_plain(pos)
            else:
                plain = self.segment_plain(pos)
            size = len(plain)
            seg_start, seg_end = offset, offset + size
            offset = seg_end
            if seg_start >= end:
                break
            lo = max(start - seg_start, 0)
            hi = min(size, end - seg_start)
            if hi > lo:
                yield plain[lo:hi]


# ---------------------------------------------------------------------------
# 中継本体
# ---------------------------------------------------------------------------

class HlsProxy:
    """127.0.0.1 で動く HLS 中継サーバー

    :param log: ログ1行を受け取る関数（``[hls-proxy] ...``）。伏字は済ませて渡す。
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0, log=None,
                 retries: int = DEFAULT_RETRIES, timeout: float = DEFAULT_TIMEOUT,
                 backoff: float = DEFAULT_BACKOFF,
                 max_streams: int = MAX_STREAMS,
                 dump_segments=None, dump_dir: Optional[str] = None):
        self._log_fn = log
        self.retries = max(1, int(retries))
        self.timeout = max(1.0, float(timeout))
        self.backoff = max(0.0, float(backoff))
        self.max_streams = max(1, int(max_streams))
        # セグメント実物の保存（診断用）: 番号の集合と保存先。
        # 未指定なら環境変数 NICO_HLS_DUMP_SEGS / NICO_HLS_DUMP_DIR を、
        # それも無ければ設定ファイル hls_dump_segs.txt を使う。
        self._dump_source = None
        if dump_segments is None:
            raw = os.environ.get("NICO_HLS_DUMP_SEGS", "")
            dump_segments = {
                int(token) for token in re.split(r"[,\s]+", raw.strip())
                if token.isdigit()
            }
            if dump_segments:
                self._dump_source = "env"
            else:
                from_file = self._read_dump_segments_file()
                if from_file:
                    dump_segments = from_file
                    self._dump_source = "file"
        self.dump_segments = {int(n) for n in (dump_segments or set())}
        if dump_dir is None:
            dump_dir = os.environ.get("NICO_HLS_DUMP_DIR") or "hls_seg_dump"
        self.dump_dir = dump_dir if self.dump_segments else None
        self._dumped = set()
        self._streams = OrderedDict()
        self._lock = threading.Lock()

        self._server = _ProxyHTTPServer((host or "127.0.0.1", int(port or 0)), _ProxyHandler)
        self._server.proxy = self
        self.host = self._server.server_address[0]
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="hls-proxy",
            daemon=True,
        )
        self._thread.start()
        self._log(f"[hls-proxy] 起動 http://{self.host}:{self.port}/")
        if self.dump_segments:
            numbers = ",".join(str(n) for n in sorted(self.dump_segments))
            source = f" source={self._dump_source}" if self._dump_source else ""
            self._log(f"[hls-proxy] セグメント保存 有効 segs={numbers} "
                      f"dir={self.dump_dir}{source}")

    # --- ログ -----------------------------------------------------------
    def _log(self, line: str):
        if self._log_fn is None:
            return
        try:
            self._log_fn(redact_text(line))
        except Exception:
            pass

    # --- 登録 -----------------------------------------------------------
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def register_stream(self, video_url: str, audio_url: Optional[str] = None,
                        http_headers=None, cookies=None,
                        title: str = "") -> ProxyStream:
        """ストリームを登録し、mpv に渡すローカル URL を返す

        :param http_headers: 上流へ送るヘッダ（User-Agent / Referer など）
        :param cookies: yt-dlp の ``cookies`` 文字列（属性混じりでもよい）
        """
        if not video_url:
            raise ValueError("video_url が空です")

        headers = {}
        for key, value in (http_headers or {}).items():
            if not key or value is None:
                continue
            text = str(value).strip()
            if text:
                headers[str(key)] = text
        cookie_value = ""
        if not any(k.lower() == "cookie" for k in headers):
            cookie_value = cookie_header_value(cookies)
            if cookie_value:
                headers["Cookie"] = cookie_value

        token = secrets.token_urlsafe(9)
        stream = _Stream(
            token=token,
            video_url=str(video_url),
            audio_url=str(audio_url) if audio_url else None,
            headers=headers,
        )
        with self._lock:
            self._streams[token] = stream
            self._streams.move_to_end(token)
            while len(self._streams) > self.max_streams:
                self._streams.popitem(last=False)

        base = f"{self.base_url}/s/{token}"
        self._log(
            f"[hls-proxy] 登録 token={token} video={redact_url(video_url)} "
            f"audio={'あり' if stream.audio_url else 'なし'} headers={len(headers)}"
        )
        return ProxyStream(
            token=token,
            video_url=f"{base}/video.m3u8",
            audio_url=f"{base}/audio.m3u8" if stream.audio_url else None,
            video_stream_url=f"{base}/stream/video.mp4",
            audio_stream_url=f"{base}/stream/audio.mp4" if stream.audio_url else None,
        )

    @property
    def stream_count(self) -> int:
        with self._lock:
            return len(self._streams)

    def get_stream(self, token: str) -> Optional[_Stream]:
        with self._lock:
            return self._streams.get(token)

    def lookup_ref(self, stream: _Stream, ref_id: str) -> Optional[str]:
        with stream.lock:
            url = stream.refs.get(ref_id)
            if url is not None:
                stream.refs.move_to_end(ref_id)
            return url

    # --- 参照 URL の発行 ------------------------------------------------
    def _ref_url(self, stream: _Stream, url: str, kind: str = "segment",
                 index: Optional[int] = None, end: Optional[float] = None,
                 track: Optional[str] = None) -> str:
        """上流 URL をローカルの短い参照 URL にする（同じ URL は同じ ID）

        診断用に、参照がプレイリスト内の何番目のセグメントで何秒に終わるかも
        記録しておく（失敗ログや再読込時のログで参照するため）。
        """
        url = str(url or "").strip()
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
        try:
            name = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
        except ValueError:
            name = ""
        with stream.lock:
            ref_id = digest
            existing = stream.refs.get(ref_id)
            if existing != url:
                suffix = 0
                while ref_id in stream.refs and stream.refs[ref_id] != url:
                    suffix += 1
                    ref_id = f"{digest}-{suffix}"
                stream.refs[ref_id] = url
                while len(stream.refs) > MAX_REFS_PER_STREAM:
                    evicted, _ = stream.refs.popitem(last=False)
                    stream.ref_info.pop(evicted, None)
            stream.refs.move_to_end(ref_id)
            stream.ref_info[ref_id] = {
                "kind": kind, "index": index, "end": end, "name": name,
                "track": track,
            }
        return f"/s/{stream.token}/r/{ref_id}"

    def _ref_info(self, stream: _Stream, ref_id: Optional[str]) -> Optional[dict]:
        if not ref_id:
            return None
        with stream.lock:
            info = stream.ref_info.get(ref_id)
            return dict(info) if info else None

    def _ref_context(self, stream: _Stream, ref_id: Optional[str]) -> str:
        """失敗ログなどに付ける参照の診断情報（例: `` seg#154 end=924.0s name=x.mp4``）"""
        if not ref_id:
            return ""
        with stream.lock:
            info = stream.ref_info.get(ref_id)
        if not info:
            return ""
        kind = str(info.get("kind") or "ref")
        parts = ["seg" if kind == "segment" else kind]
        if info.get("index") is not None:
            parts[0] += f"#{info['index']}"
        if info.get("end") is not None:
            parts.append(f"end={info['end']:.1f}s")
        if info.get("name"):
            parts.append(f"name={info['name']}")
        return " " + " ".join(parts)

    def _note_segment_request(self, stream: _Stream, ref_id: Optional[str]):
        """セグメントが要求されたことをトラック別に記録する（最後の要求位置の診断用）"""
        if not ref_id:
            return
        with stream.lock:
            info = stream.ref_info.get(ref_id)
            if info and info.get("kind") == "segment":
                stream.last_segment_by_track[info.get("track") or "-"] = dict(info)

    def _note_segment_served(self, stream: _Stream, ref_id: Optional[str],
                             size: Optional[str]):
        """セグメントを配信できたことを記録する

        そのトラックで初めて到達した番号（フロンティアの前進）のときだけ
        ``[hls-proxy:seg]`` を出す。再生が止まったとき、最後のこの行が
        「中継が何番まで配ったか」を示す。要求自体が来ていなければ
        mpv/ffmpeg 側が読みに来ていないことになる。
        """
        info = self._ref_info(stream, ref_id)
        if not info or info.get("kind") != "segment" or info.get("index") is None:
            return
        track = info.get("track") or "-"
        index = info["index"]
        with stream.lock:
            frontier = stream.segment_frontier.get(track)
            if frontier is not None and index <= frontier:
                return
            stream.segment_frontier[track] = index
        line = f"[hls-proxy:seg] track={track} seg#{index}"
        if info.get("end") is not None:
            line += f" end={info['end']:.1f}s"
        if info.get("name"):
            line += f" {info['name']}"
        if size:
            line += f" size={size}"
        self._log(line)

    # --- セグメント実物の保存（診断用） ---------------------------------
    def _note_key_info(self, stream: _Stream, line: str, base_url: str,
                       track: Optional[str]):
        """``#EXT-X-KEY`` 行から暗号化情報を記録する（保存診断の復号用）

        鍵そのものは記録しない。メソッド・鍵の上流 URL・明示 IV のみ。
        """
        method_match = re.search(r"METHOD=([A-Za-z0-9-]+)", line)
        if not method_match:
            return
        method = method_match.group(1)
        uri_match = re.search(r'URI="([^"]*)"', line)
        iv_match = re.search(r"IV=0x([0-9A-Fa-f]+)", line)
        iv = None
        if iv_match:
            try:
                iv = bytes.fromhex(iv_match.group(1).rjust(32, "0")[-32:])
            except ValueError:
                iv = None
        with stream.lock:
            stream.key_info[track or "-"] = {
                "method": method,
                "url": (urllib.parse.urljoin(base_url, uri_match.group(1))
                        if uri_match else None),
                "iv": iv,
            }

    def _fetch_key_bytes(self, stream: _Stream, track: str) -> Optional[bytes]:
        """診断の復号用に鍵を取得する（ストリーム内でキャッシュ）"""
        with stream.lock:
            cached = stream.key_bytes.get(track)
            info = stream.key_info.get(track)
        if cached is not None:
            return cached
        if not info or not info.get("url"):
            return None
        try:
            response = self._open(info["url"], stream.headers)
            try:
                data = response.read()
            finally:
                response.close()
        except Exception as e:
            # 呼び出し元が例外化するので失敗自体は表面化するが、
            # HTTPステータス等の原因が消えないようここで残す
            self._log(f"[hls-proxy:err] 暗号鍵の取得に失敗 track={track}: "
                      f"{type(e).__name__}: {e} {redact_url(info['url'])}")
            return None
        if len(data) != 16:
            self._log(f"[hls-proxy:err] 暗号鍵の長さが想定と違います "
                      f"track={track}: {len(data)} bytes {redact_url(info['url'])}")
            return None
        with stream.lock:
            stream.key_bytes[track] = data
        return data

    def _decrypt_dump_prefix(self, stream: _Stream, info: dict,
                             data: bytes) -> Optional[bytes]:
        """暗号化セグメントの先頭を復号して返す（box 要約用）

        ``moof``／``tfdt`` は先頭側にあるので、64KiB から始めて
        ``tfdt`` が取れるまで上限 512KiB まで広げる。鍵が無い・
        メソッドが AES-128 でない・IV が決まらない場合は ``None``。
        """
        track = info.get("track") or "-"
        with stream.lock:
            key_info = stream.key_info.get(track)
        if not key_info or str(key_info.get("method", "")).upper() != "AES-128":
            return None
        key = self._fetch_key_bytes(stream, track)
        if key is None:
            return None
        iv = key_info.get("iv")
        if iv is None:
            index = info.get("index")
            if index is None:
                return None
            iv = int(index).to_bytes(16, "big")
        limit = 64 * 1024
        plain = b""
        while True:
            count = min(len(data), limit)
            count -= count % 16
            if count <= 0:
                return None
            plain = aes128_cbc_decrypt(key, iv, data[:count])
            if ("tfdt=" in summarize_mp4_boxes(plain)
                    or count >= len(data) or limit >= 512 * 1024):
                return plain
            limit *= 4

    def _decrypt_dump_full(self, stream: _Stream, info: dict,
                           data: bytes) -> Optional[bytes]:
        """暗号化セグメントの全体を復号して返す（検証用の ``.dec`` 保存用）

        先頭だけの復号（ :meth:`_decrypt_dump_prefix` ）と同じ鍵・IV を
        使い、末尾の PKCS#7 パディングは取り除く。
        """
        track = info.get("track") or "-"
        with stream.lock:
            key_info = stream.key_info.get(track)
        if not key_info or str(key_info.get("method", "")).upper() != "AES-128":
            return None
        key = self._fetch_key_bytes(stream, track)
        if key is None:
            return None
        iv = key_info.get("iv")
        if iv is None:
            index = info.get("index")
            if index is None:
                return None
            iv = int(index).to_bytes(16, "big")
        count = len(data) - (len(data) % 16)
        if count <= 0:
            return None
        plain = aes128_cbc_decrypt(key, iv, data[:count])
        if plain:
            pad = plain[-1]
            if 1 <= pad <= 16 and plain[-pad:] == bytes([pad]) * pad:
                plain = plain[:-pad]
        return plain

    @staticmethod
    def _read_dump_segments_file() -> set:
        """設定ファイル ``hls_dump_segs.txt`` から保存対象の番号を読む

        探す場所は作業フォルダとこのモジュールのフォルダ。中身は
        ``154,155`` のように番号をカンマ／空白／改行で並べたもの
        （``#`` から始まる行はコメント）。無い・読めない場合は空集合。
        起動方法に左右される環境変数の代わりに使うための受け皿。
        """
        candidates = [
            os.path.join(os.getcwd(), "hls_dump_segs.txt"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "hls_dump_segs.txt"),
        ]
        for path in candidates:
            try:
                with open(path, encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError:
                continue
            numbers = set()
            for line in raw.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                for token in re.split(r"[,\s]+", line):
                    if token.isdigit():
                        numbers.add(int(token))
            if numbers:
                return numbers
        return set()

    def _dump_buffer_for(self, stream: _Stream, ref_id: Optional[str],
                         range_header: Optional[str]):
        """保存対象の参照なら収集中バッファを、対象外なら ``None`` を返す

        対象は ``dump_segments`` にある番号のセグメントと、init（MAP）。
        ``Range`` 付きでも、先頭（オフセット0）からの要求なら対象にする
        （ffmpeg はセグメント取得に ``Range: bytes=0-`` を付けることが
        ある）。途中から／解釈できない Range は対象外。同じ実物は
        ストリームごとに1回だけ保存する。
        """
        if not self.dump_segments:
            return None
        if _range_start(range_header) != 0:
            return None
        info = self._ref_info(stream, ref_id)
        if not info:
            return None
        kind = info.get("kind")
        if kind == "map":
            pass  # init は番号指定なしで常に対象（moov の比較に要る）
        elif kind == "segment" and info.get("index") in self.dump_segments:
            pass
        else:
            return None
        key = (stream.token, info.get("track") or "-", kind, info.get("index"))
        with self._lock:
            if key in self._dumped:
                return None
        return bytearray()

    def _save_dump(self, stream: _Stream, ref_id: Optional[str], data: bytes,
                   expected: Optional[int] = None):
        """収集したセグメント実物をファイルへ保存し、box 要約を記録する

        全体サイズ（``expected``）より短い場合は部分保存として
        ファイル名に ``_partial`` を付け、ログにも明記する。fMP4 の
        ``moof``／``tfdt`` は先頭側にあるので、部分でも切り分けに使える。
        """
        info = self._ref_info(stream, ref_id)
        if not info:
            return
        track = info.get("track") or "-"
        kind = info.get("kind") or "ref"
        name = str(info.get("name") or "segment.mp4")
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
        partial = expected is not None and len(data) < expected
        if kind == "map":
            filename = f"{track}_init_{safe_name}"
            label = "init"
        else:
            index = info.get("index")
            filename = f"{track}_{index:03d}_{safe_name}"
            label = f"seg#{index}"
        if partial:
            filename += "_partial"
        try:
            os.makedirs(self.dump_dir, exist_ok=True)
            path = os.path.join(self.dump_dir, filename)
            with open(path, "wb") as fh:
                fh.write(data)
        except Exception as e:
            self._log(f"[hls-proxy:err] セグメント保存に失敗 {type(e).__name__}: {e}")
            return
        with self._lock:
            self._dumped.add(
                (stream.token, track, kind, info.get("index")))
        boxes = summarize_mp4_boxes(data)
        suffix = ""
        if kind == "segment":
            # 暗号化セグメントは復号した先頭から box を読む
            try:
                plain = self._decrypt_dump_prefix(stream, info, data)
            except Exception:
                plain = None
            if plain is not None:
                boxes = summarize_mp4_boxes(plain)
                suffix += " decrypted=yes"
                try:
                    with open(path + ".dec-head", "wb") as fh:
                        fh.write(plain)
                except Exception as e:
                    self._log(f"[hls-proxy:err] ダンプ補助ファイル"
                              f"（.dec-head）の保存に失敗: "
                              f"{type(e).__name__}: {e}")
                # 全体を復号したファイルも残す（実プレイヤーでの再現検証用）
                try:
                    full = self._decrypt_dump_full(stream, info, data)
                except Exception:
                    full = None
                if full is not None:
                    try:
                        with open(path + ".dec", "wb") as fh:
                            fh.write(full)
                        suffix += " decfull=yes"
                    except Exception as e:
                        self._log(f"[hls-proxy:err] ダンプ補助ファイル"
                                  f"（.dec）の保存に失敗: "
                                  f"{type(e).__name__}: {e}")
        line = (f"[hls-proxy:dump] track={track} {label} size={len(data)} "
                f"boxes={boxes} saved={path}{suffix}")
        if partial:
            line += f" partial={len(data)}/{expected}"
        self._log(line)

    # --- 上流の取得 -----------------------------------------------------
    def _open(self, url: str, headers: dict, range_header: Optional[str] = None):
        """上流 URL を開く（リトライ付き）。失敗時は HlsProxyError"""
        request_headers = headers_for_url(url, headers)
        if range_header:
            request_headers["Range"] = range_header
        # 本文を書き換えるので圧縮は要求しない
        if not any(k.lower() == "accept-encoding" for k in request_headers):
            request_headers["Accept-Encoding"] = "identity"

        last_error = None
        for attempt in range(1, self.retries + 1):
            try:
                request = urllib.request.Request(url, headers=request_headers, method="GET")
                opener = urllib.request.build_opener(_CookieSafeRedirectHandler())
                return opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as e:
                last_error = e
                status = int(getattr(e, "code", 0) or 0)
                if status in RETRY_HTTP_STATUS and attempt < self.retries:
                    self._log(
                        f"[hls-proxy:retry] status={status} {attempt}/{self.retries} "
                        f"{redact_url(url)}"
                    )
                    self._backoff_sleep(attempt)
                    continue
                raise HlsProxyError(
                    f"上流から取得できません（status={status}）", url=url, status=status
                ) from e
            except (urllib.error.URLError, socket.timeout, TimeoutError,
                    ConnectionError, OSError) as e:
                last_error = e
                if attempt < self.retries:
                    self._log(
                        f"[hls-proxy:retry] {type(e).__name__} {attempt}/{self.retries} "
                        f"{redact_url(url)}"
                    )
                    self._backoff_sleep(attempt)
                    continue
                raise HlsProxyError(
                    f"上流に接続できません（{type(e).__name__}）", url=url
                ) from e
        raise HlsProxyError(f"上流から取得できません（{last_error}）", url=url)

    def _backoff_sleep(self, attempt: int):
        if self.backoff <= 0:
            return
        try:
            time.sleep(min(self.backoff * attempt, 2.0))
        except Exception:
            pass

    # --- 応答 -----------------------------------------------------------
    def serve(self, stream: _Stream, url: str, handler: _ProxyHandler, head: bool = False,
              track: Optional[str] = None, ref_id: Optional[str] = None):
        """上流の内容をそのまま／書き換えてクライアント（mpv）へ返す

        :param track: 直通プレイリストのとき ``"video"`` / ``"audio"``（診断用）
        :param ref_id: 参照経由のときの参照 ID（診断用）
        """
        self._note_segment_request(stream, ref_id)
        ref_ctx = self._ref_context(stream, ref_id)
        if track is None and ref_id:
            # 子プレイリスト経由の参照は、親プレイリストのトラックを引き継ぐ
            parent_info = self._ref_info(stream, ref_id)
            if parent_info:
                track = parent_info.get("track")
        range_header = None
        try:
            range_header = handler.headers.get("Range")
        except Exception:
            range_header = None
        try:
            response = self._open(url, stream.headers, range_header=range_header)
        except HlsProxyError as e:
            self._log(f"[hls-proxy:err] {e}{ref_ctx} {redact_url(url)}")
            handler._send_text(502, "hls-proxy: upstream error")
            return

        try:
            status = int(getattr(response, "status", 200) or 200)
            final_url = response.geturl() or url
            content_type = response.headers.get("Content-Type") or "application/octet-stream"
            content_length = response.headers.get("Content-Length")

            if head:
                handler.send_response(status)
                handler.send_header("Content-Type", content_type)
                if content_length is not None:
                    handler.send_header("Content-Length", content_length)
                self._copy_range_headers(response, handler)
                handler.end_headers()
                return

            first = response.read(CHUNK_SIZE)
            head = first.lstrip()
            if head.startswith(b"\xef\xbb\xbf"):
                head = head[3:]
            if head.startswith(b"#EXTM3U"):
                # プレイリスト（マスターでもメディアでも）→ 書き換えて返す
                body = first + response.read()
                if len(body) > STREAMING_THRESHOLD:  # pragma: no cover - 現実には起きない
                    self._log(f"[hls-proxy:err] プレイリストが大きすぎます {redact_url(final_url)}")
                    handler._send_text(502, "hls-proxy: playlist too large")
                    return
                text = body.decode("utf-8", errors="replace")
                self._log_playlist_diag(stream, url, text, track)
                rewritten = self._rewrite_playlist(stream, text, final_url, track=track)
                payload = rewritten.encode("utf-8")
                handler.send_response(status)
                handler.send_header("Content-Type", PLAYLIST_CONTENT_TYPE)
                handler.send_header("Content-Length", str(len(payload)))
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                handler.write_body(payload)
                return

            self._note_segment_served(stream, ref_id, content_length)
            dump_buf = self._dump_buffer_for(stream, ref_id, range_header)
            handler.send_response(status)
            handler.send_header("Content-Type", content_type)
            self._copy_range_headers(response, handler)
            if content_length is not None and int(content_length) <= STREAMING_THRESHOLD:
                handler.send_header("Content-Length", content_length)
            else:
                # 長さ不明・巨大: 区切りなしで流し、終わりで接続を閉じる
                handler.send_header("Connection", "close")
                handler.close_connection = True
            handler.end_headers()
            if not handler.write_body(first):
                return
            if dump_buf is not None:
                dump_buf += first
            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                if not handler.write_body(chunk):
                    # 切断されたら上流のダウンロードも止める
                    return
                if dump_buf is not None:
                    dump_buf += chunk
            if dump_buf is not None:
                expected = None
                content_range = response.headers.get("Content-Range") or ""
                if "/" in content_range:
                    tail = content_range.rsplit("/", 1)[1]
                    if tail.isdigit():
                        expected = int(tail)
                elif content_length is not None:
                    try:
                        expected = int(content_length)
                    except (TypeError, ValueError):
                        expected = None
                self._save_dump(stream, ref_id, bytes(dump_buf),
                                expected=expected)
        except HlsProxyError as e:
            self._log(f"[hls-proxy:err] {e}{ref_ctx} {redact_url(url)}")
            handler._send_text(502, "hls-proxy: upstream error")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # mpv のシークで切られた。静かに捨てる。
            return
        except Exception as e:
            self._log(f"[hls-proxy:err] {type(e).__name__}: {e}{ref_ctx} {redact_url(url)}")
            handler._send_text(502, "hls-proxy: error")
        finally:
            try:
                response.close()
            except Exception:
                pass

    def _copy_range_headers(self, response, handler: _ProxyHandler) -> bool:
        """Range 系の応答ヘッダを写す。206 から Content-Range が欠けると
        シークが壊れうるので、送れなかったヘッダは名前をログに残す"""
        ok = True
        for name in ("Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            value = response.headers.get(name)
            if value:
                try:
                    handler.send_header(name, value)
                except Exception as e:
                    ok = False
                    self._log(f"[hls-proxy:err] 応答ヘッダ {name} を"
                              f"送れませんでした: {type(e).__name__}: {e}")
        return ok

    # --- 連結配信 ---------------------------------------------------------
    def _ensure_catalog(self, stream: _Stream, track: str) -> bool:
        """連結配信用の目録（プレイリストの解析結果）がある状態にする

        mpv が先にプレイリストを取りに来ていれば目録はできている。
        そうでなければ、ここで上流プレイリストを取得して解析する。
        登録 URL がマスタープレイリストの場合は、対象トラックの
        子プレイリストをもう一段だけたどる。
        """
        with stream.lock:
            if track in stream.catalogs:
                return True
        url = stream.video_url if track == "video" else stream.audio_url
        for _ in range(2):
            if not url:
                return False
            try:
                response = self._open(url, stream.headers)
                try:
                    body = response.read()
                    final_url = response.geturl() or url
                finally:
                    response.close()
            except HlsProxyError:
                return False
            text = body.decode("utf-8", errors="replace")
            if "#EXTM3U" not in text:
                return False
            self._log_playlist_diag(stream, url, text, track)
            self._rewrite_playlist(stream, text, final_url, track=track)
            with stream.lock:
                if track in stream.catalogs:
                    return True
                # マスターだった場合: 対象トラックの子プレイリストを探す
                next_url = None
                for ref_id, ref_url in stream.refs.items():
                    info = stream.ref_info.get(ref_id) or {}
                    if info.get("kind") == "playlist" and info.get("track") == track:
                        next_url = ref_url
                        break
            url = next_url
        return False

    @staticmethod
    def _start_index(catalog: dict, start_sec: float) -> int:
        """開始秒を含むセグメントの位置（0始まり）を目録から求める"""
        segments = catalog.get("segments") or []
        durations = catalog.get("durations") or []
        if not segments or len(durations) != len(segments) or start_sec <= 0:
            return 0
        elapsed = 0.0
        for i, span in enumerate(durations):
            span = float(span or 0.0)
            if start_sec < elapsed + span - 1e-6:
                return i
            elapsed += span
        return len(segments) - 1

    def _concat_reader(self, stream: _Stream, track: str,
                       start_sec: float = 0.0) -> Optional[_ConcatReader]:
        with stream.lock:
            catalog = stream.catalogs.get(track)
        if catalog is None:
            return None
        first_index = self._start_index(catalog, start_sec)
        key = (track, first_index)
        with stream.lock:
            reader = stream.concat_readers.get(key)
        if reader is not None:
            return reader
        sub_catalog = dict(catalog)
        if first_index:
            sub_catalog["segments"] = list(catalog["segments"])[first_index:]
        reader = _ConcatReader(self, stream, track, sub_catalog)
        created = False
        with stream.lock:
            existing = stream.concat_readers.get(key)
            if existing is None:
                stream.concat_readers[key] = reader
                created = True
            else:
                reader = existing
        if created:
            start_note = f" start={start_sec:.1f}s" if first_index else ""
            self._log(
                f"[hls-proxy:stream] track={track} 連結配信 "
                f"segments={len(catalog.get('segments') or [])} "
                f"total={reader.total_seconds:.1f}s{start_note}"
            )
        return reader

    def serve_concat(self, stream: _Stream, track: str, handler: _ProxyHandler,
                     head: bool = False, start_sec: float = 0.0):
        """init + 全セグメント（復号済み）を1本の MP4 として返す

        HLS のデマルチプレクサを経由させないための配信形式。基本は
        先頭から順に流す 200 応答で、非 seekable なストリームとして
        扱わせる。206 + ``Accept-Ranges`` で seekable に見せると、
        mpv/FFmpeg の MP4 デマルチプレクサが再生開始前に全フラグメント
        の moof を走査してインデックスを構築し始めてしまい、長い動画
        では再生が始まらなくなる（実測: 233 セグメントで数分以上）。
        明示的な途中範囲の ``Range`` 要求にだけ 206 で応える。
        """
        if not self._ensure_catalog(stream, track):
            handler._send_text(502, "hls-proxy: catalog unavailable")
            return
        reader = self._concat_reader(stream, track, start_sec)
        if reader is None:
            handler._send_text(502, "hls-proxy: catalog unavailable")
            return
        content_type = "video/mp4" if track == "video" else "audio/mp4"
        range_header = None
        try:
            range_header = handler.headers.get("Range")
        except Exception:
            range_header = None
        parsed = _parse_range_header(range_header) if range_header else None
        if range_header and parsed is None:
            range_header = None  # 解釈できない Range は無視して全体を返す
        if parsed is not None:
            start, end = parsed
            if start == 0 and end is None:
                # 先頭からの open-ended な Range（プレイヤーの初回オープン）
                # は通常の GET として流す。206 で応えると seekable と判断
                # され、全フラグメント走査が始まってしまうため
                range_header = None
                parsed = None
            elif start is None and not reader.sizes_complete():
                # 末尾からの指定は、全体サイズが確定済みのときだけ受ける
                range_header = None
                parsed = None
        try:
            if range_header:
                total = reader.total_size()
                start, end = parsed
                if start is None:  # サフィックス指定（末尾から end バイト）
                    start = max(0, total - int(end))
                    end = total
                else:
                    end = total if end is None else min(end, total)
                if start >= total or end <= start:
                    handler.send_response(416)
                    handler.send_header("Content-Range", f"bytes */{total}")
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                handler.send_response(206)
                handler.send_header("Content-Type", content_type)
                handler.send_header(
                    "Content-Range", f"bytes {start}-{end - 1}/{total}")
                handler.send_header("Content-Length", str(end - start))
                handler.send_header("Accept-Ranges", "bytes")
                handler.send_header("Cache-Control", "no-store")
                handler.end_headers()
                if not head:
                    chunks = reader.read(start, end)
                    try:
                        for chunk in chunks:
                            if not handler.write_body(chunk):
                                break
                    finally:
                        chunks.close()
                return
            handler.send_response(200)
            handler.send_header("Content-Type", content_type)
            handler.send_header("Cache-Control", "no-store")
            if head:
                known_total = reader.known_total_size()
                if known_total is not None:
                    handler.send_header("Content-Length", str(known_total))
                handler.end_headers()
                return
            # 長さは未確定のまま流す（終わりで接続を閉じて区切る）
            handler.send_header("Connection", "close")
            handler.close_connection = True
            handler.end_headers()
            chunks = reader.read(0, None)
            try:
                for chunk in chunks:
                    if not handler.write_body(chunk):
                        # 切断されたらセグメント取得・復号も打ち切る
                        break
            finally:
                chunks.close()
        except HlsProxyError as e:
            self._log(f"[hls-proxy:err] {e} stream track={track}")
            handler._send_text(502, "hls-proxy: upstream error")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as e:
            self._log(f"[hls-proxy:err] {type(e).__name__}: {e} stream track={track}")
            handler._send_text(502, "hls-proxy: error")

    # --- プレイリストの診断 ---------------------------------------------
    @staticmethod
    def _playlist_summary(text: str) -> dict:
        """メディア／マスタープレイリストの要約（診断ログ用）

        ``segments`` は URI 行の数、``total`` は ``#EXTINF`` の合計秒、
        ``last`` は最後のセグメントのファイル名（クエリは含まない）。
        """
        segments = 0
        total = 0.0
        last = ""
        media_sequence = 0
        endlist = False
        is_master = False
        events = []
        # MEDIA-SEQUENCE はタグの出現位置（セグメント番号）の起点なので先に読む
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                try:
                    media_sequence = int(stripped.rsplit(":", 1)[1])
                except ValueError:
                    pass
                break
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            # 構造タグが「何番目のセグメントから効くか」を記録する。
            # 例: discontinuity@155 は 155 番のセグメントの手前に
            # #EXT-X-DISCONTINUITY があるということ。
            if stripped.startswith("#EXT-X-DISCONTINUITY") and not stripped.startswith(
                    "#EXT-X-DISCONTINUITY-SEQUENCE"):
                events.append(f"discontinuity@{media_sequence + segments}")
                continue
            if stripped.startswith("#EXT-X-KEY"):
                events.append(f"key@{media_sequence + segments}")
                continue
            if stripped.startswith("#EXT-X-MAP"):
                events.append(f"map@{media_sequence + segments}")
                continue
            if stripped.startswith("#EXTINF:"):
                try:
                    total += float(stripped[len("#EXTINF:"):].split(",", 1)[0])
                except ValueError:
                    pass
                continue
            if stripped.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                try:
                    media_sequence = int(stripped.rsplit(":", 1)[1])
                except ValueError:
                    pass
                continue
            if stripped.startswith("#EXT-X-ENDLIST"):
                endlist = True
                continue
            if stripped.startswith("#EXT-X-STREAM-INF"):
                is_master = True
                continue
            if stripped.startswith("#"):
                continue
            segments += 1
            try:
                last = urllib.parse.urlsplit(stripped).path.rsplit("/", 1)[-1]
            except ValueError:
                last = ""
        return {
            "segments": segments, "total": total, "last": last,
            "media_sequence": media_sequence, "endlist": endlist,
            "is_master": is_master, "events": events,
        }

    def _log_playlist_diag(self, stream: _Stream, url: str, text: str,
                           track: Optional[str]):
        """プレイリストの要約を記録する（同じ内容の再取得では繰り返さない）

        映像と音声で合計尺が食い違う場合は警告も出す。プレイリストが
        再取得されるたびに、前回までに要求された最後のセグメントも併記する
        ので、「どこまで要求が来て止まったか」が後から追える。
        """
        summary = self._playlist_summary(text)
        with stream.lock:
            info = stream.last_segment_by_track.get(track or "-")
            last_segment = dict(info) if info else None
        # 最後に要求されたセグメントが進んでいれば、同じプレイリストでも
        # 再度記録する（「どこまで要求が来たか」を再読込のたびに残すため）
        last_index = last_segment.get("index") if last_segment else None
        if summary["is_master"]:
            signature = ("master", summary["segments"])
        else:
            signature = ("media", summary["segments"], round(summary["total"], 3),
                         summary["endlist"], summary["last"], last_index,
                         tuple(summary["events"]))
        key = track or url
        mismatch = None
        with stream.lock:
            if stream.playlist_seen.get(key) == signature:
                return
            stream.playlist_seen[key] = signature
            if track in ("video", "audio") and not summary["is_master"]:
                stream.track_totals[track] = summary["total"]
                video_total = stream.track_totals.get("video")
                audio_total = stream.track_totals.get("audio")
                if (video_total is not None and audio_total is not None
                        and abs(video_total - audio_total) > 2.0):
                    mismatch = (video_total, audio_total)

        label = track or "-"
        if summary["is_master"]:
            self._log(
                f"[hls-proxy:playlist] track={label} master variants={summary['segments']} "
                f"{redact_url(url)}"
            )
            return
        line = (
            f"[hls-proxy:playlist] track={label} segments={summary['segments']} "
            f"total={summary['total']:.1f}s "
            f"endlist={'yes' if summary['endlist'] else 'no'} "
            f"seq={summary['media_sequence']} last={summary['last'] or '-'}"
        )
        if summary["events"]:
            line += " events=" + ",".join(summary["events"])
        if last_segment is not None:
            line += " last_requested="
            if last_segment.get("index") is not None:
                line += f"seg#{last_segment['index']}"
            if last_segment.get("end") is not None:
                line += f" end={last_segment['end']:.1f}s"
            if last_segment.get("name"):
                line += f" {last_segment['name']}"
        self._log(line + f" {redact_url(url)}")
        if mismatch is not None:
            self._log(
                f"[hls-proxy:warn] プレイリストの合計尺が映像と音声で食い違います "
                f"video={mismatch[0]:.1f}s audio={mismatch[1]:.1f}s "
                f"（短い方のプレイリストが途中で打ち切られている可能性）"
            )

    # --- プレイリストの書き換え -----------------------------------------
    def _rewrite_playlist(self, stream: _Stream, text: str, base_url: str,
                          track: Optional[str] = None) -> str:
        """``.m3u8`` の中身をローカル参照 URL に書き換える

        * ``#EXT-X-KEY`` / ``#EXT-X-MAP`` / ``#EXT-X-MEDIA`` などの ``URI="..."``
        * 行そのものが URI のセグメント（およびマスタープレイリストの子 m3u8）

        メディアプレイリストのセグメントには、診断用に
        ``#EXT-X-MEDIA-SEQUENCE`` 起点の番号と累積の終了秒を紐づける。
        """
        is_media = "#EXTINF" in text
        summary = self._playlist_summary(text) if is_media else None
        next_index = summary["media_sequence"] if summary else 0
        cumulative = 0.0
        pending_duration = None
        lines = text.splitlines()
        out = []
        # 連結配信用の目録（メディアプレイリストのときだけ集める）
        cat_init = None
        cat_segments = []
        cat_durations = []
        for line in lines:
            stripped = line.strip()
            if not stripped:
                out.append(line)
                continue
            if stripped.startswith("#EXTINF:"):
                try:
                    pending_duration = float(stripped[len("#EXTINF:"):].split(",", 1)[0])
                except ValueError:
                    pending_duration = None
                out.append(line)
                continue
            if stripped.startswith("#"):
                kind = "attr"
                if stripped.startswith("#EXT-X-KEY"):
                    kind = "key"
                    self._note_key_info(stream, stripped, base_url, track)
                elif stripped.startswith("#EXT-X-MAP"):
                    kind = "map"
                    map_match = re.search(r'URI="([^"]*)"', stripped)
                    if map_match:
                        cat_init = urllib.parse.urljoin(base_url, map_match.group(1))
                elif stripped.startswith("#EXT-X-MEDIA") or stripped.startswith("#EXT-X-SESSION"):
                    kind = "media"
                out.append(_URI_ATTR_RE.sub(
                    self._uri_replacer(stream, base_url, kind, track), line))
                continue
            target = urllib.parse.urljoin(base_url, stripped)
            if is_media:
                duration = pending_duration or 0.0
                cumulative += duration
                cat_segments.append((next_index, target))
                cat_durations.append(duration)
                out.append(self._ref_url(
                    stream, target, kind="segment",
                    index=next_index, end=cumulative, track=track))
                next_index += 1
                pending_duration = None
            else:
                out.append(self._ref_url(stream, target, kind="playlist", track=track))
        if is_media and track in ("video", "audio") and cat_segments:
            with stream.lock:
                stream.catalogs[track] = {
                    "init_url": cat_init,
                    "segments": cat_segments,
                    "durations": cat_durations,
                    "total": summary["total"] if summary else 0.0,
                    "sequence": summary["media_sequence"] if summary else 0,
                }
        body = "\n".join(out)
        if not body.endswith("\n"):
            body += "\n"
        return body

    def _uri_replacer(self, stream: _Stream, base_url: str, kind: str = "attr",
                      track: Optional[str] = None):
        def repl(match):
            target = urllib.parse.urljoin(base_url, match.group(2))
            return match.group(1) + self._ref_url(
                stream, target, kind=kind, track=track) + match.group(3)
        return repl

    # --- 終了 -----------------------------------------------------------
    def close(self):
        """サーバーを止める（何度呼んでも安全）

        配信中ハンドラへ終了を伝え、接続を閉じて書き込みを止め、
        ハンドラスレッドの終了を待つ。自スレッドからは待たない。
        """
        server = getattr(self, "_server", None)
        self._server = None
        if server is not None:
            closing = getattr(server, "closing", None)
            if closing is not None:
                closing.set()
            close_handlers = getattr(server, "close_active_handlers", None)
            if callable(close_handlers):
                close_handlers()
            # shutdown() は serve_forever のスレッド以外から呼ぶ必要がある。
            # ハンドラスレッドから呼ばれた場合は別スレッドで止める
            if threading.current_thread() is getattr(self, "_thread", None):
                threading.Thread(target=server.shutdown, daemon=True).start()
            else:
                try:
                    server.shutdown()
                except Exception:
                    pass
            try:
                server.server_close()
            except Exception:
                pass
            join_handlers = getattr(server, "join_handler_threads", None)
            if callable(join_handlers):
                join_handlers(timeout=3.0)
        thread = getattr(self, "_thread", None)
        if thread is not None and thread.is_alive() \
                and thread is not threading.current_thread():
            try:
                thread.join(timeout=3.0)
            except Exception:
                pass
        with self._lock:
            self._streams.clear()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


# 短い別名（呼び出し側を読みやすくする）
HlsProxyServer = HlsProxy
