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
* mpv のシークで切られた通信（``ConnectionResetError`` / ``BrokenPipeError``）は
  静かに捨てる。

Qt / mpv に依存しないので、テストからそのまま起動できる。
"""

from __future__ import annotations

import hashlib
import os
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


# ---------------------------------------------------------------------------
# 登録されたストリーム
# ---------------------------------------------------------------------------

@dataclass
class ProxyStream:
    """中継に登録した結果（mpv に渡すローカル URL）"""

    token: str
    video_url: str
    audio_url: Optional[str] = None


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

    def write_body(self, data: bytes):
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # mpv のシークで切られただけ。静かに捨てる。
            pass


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


def aes128_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """AES-128-CBC 復号（末尾の端数ブロックは切り捨てる）"""
    round_keys = _aes128_expand_key(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data) - 15, 16):
        block = list(data[off:off + 16])
        dec = _aes_decrypt_block(block, round_keys)
        out += bytes(d ^ p for d, p in zip(dec, prev))
        prev = block
    return bytes(out)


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
        except Exception:
            return None
        if len(data) != 16:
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
                except Exception:
                    pass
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
                    except Exception:
                        pass
        line = (f"[hls-proxy:dump] track={track} {label} size={len(data)} "
                f"boxes={boxes} saved={path}{suffix}")
        if partial:
            line += f" partial={len(data)}/{expected}"
        self._log(line)

    # --- 上流の取得 -----------------------------------------------------
    def _open(self, url: str, headers: dict, range_header: Optional[str] = None):
        """上流 URL を開く（リトライ付き）。失敗時は HlsProxyError"""
        request_headers = dict(headers or {})
        if range_header:
            request_headers["Range"] = range_header
        # 本文を書き換えるので圧縮は要求しない
        if not any(k.lower() == "accept-encoding" for k in request_headers):
            request_headers["Accept-Encoding"] = "identity"

        last_error = None
        for attempt in range(1, self.retries + 1):
            try:
                request = urllib.request.Request(url, headers=request_headers, method="GET")
                return urllib.request.urlopen(request, timeout=self.timeout)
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
            handler.write_body(first)
            if dump_buf is not None:
                dump_buf += first
            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                handler.write_body(chunk)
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

    @staticmethod
    def _copy_range_headers(response, handler: _ProxyHandler):
        for name in ("Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            value = response.headers.get(name)
            if value:
                try:
                    handler.send_header(name, value)
                except Exception:
                    pass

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
                elif stripped.startswith("#EXT-X-MEDIA") or stripped.startswith("#EXT-X-SESSION"):
                    kind = "media"
                out.append(_URI_ATTR_RE.sub(
                    self._uri_replacer(stream, base_url, kind, track), line))
                continue
            target = urllib.parse.urljoin(base_url, stripped)
            if is_media:
                duration = pending_duration or 0.0
                cumulative += duration
                out.append(self._ref_url(
                    stream, target, kind="segment",
                    index=next_index, end=cumulative, track=track))
                next_index += 1
                pending_duration = None
            else:
                out.append(self._ref_url(stream, target, kind="playlist", track=track))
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
        """サーバーを止める（何度呼んでも安全）"""
        server = getattr(self, "_server", None)
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread = getattr(self, "_thread", None)
        if thread is not None and thread.is_alive():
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
