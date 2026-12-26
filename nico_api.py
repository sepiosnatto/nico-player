import math
import os
import sys
import json
import re
import html
import time
import traceback
import requests
from collections import OrderedDict
from urllib.parse import urlsplit

BASE_DIR = os.path.dirname(os.path.abspath(sys.argv[0]))
COOKIES_TXT_PATH = os.path.join(BASE_DIR, "nico_cookies.txt")
PROFILE_DIR = os.path.join(BASE_DIR, "web_profile")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
CONFIG_PATH = os.path.join(BASE_DIR, "nico_config.json")


# 設定ファイル（nico_config.json）の既定値。
# ファイルに無いキーはこの値で補うので、古い設定ファイルのままでも
# 新しい項目（起動時の自動アップデートなど）が既定値で動く。
#   check_updates_on_startup … 起動時に新しい版を確認するか
#   auto_update_on_startup   … 見つかったときに確認なしで自動更新するか
#                              （exe 版で起動しているときだけ働く）
DEFAULT_CONFIG = {
    "theme": "light",
    "check_updates_on_startup": True,
    "auto_update_on_startup": True,
}


def _log(line: str):
    """コンソールを持たない起動でも落ちないように出す（失敗の記録用）"""
    try:
        print(line, flush=True)
    except Exception:
        pass


def _backup_corrupt_file(path: str, label: str):
    """読めなかったファイルを .bak へ退避する（次回保存で上書き消失させない）

    既に .bak がある場合は .bak.1、.bak.2 … とずらして、古い退避を消さない。
    退避自体に失敗してもアプリは止めず、理由だけログに残す。
    """
    if not os.path.isfile(path):
        _log(f"[{label}] 退避対象がファイルではありません: {path}")
        return
    bak = path + ".bak"
    n = 1
    while os.path.exists(bak):
        bak = f"{path}.bak.{n}"
        n += 1
    try:
        os.replace(path, bak)
        _log(f"[{label}] 読めなかったファイルを退避しました: {bak}")
    except Exception as e:
        _log(f"[{label}] 読めなかったファイルの退避にも失敗: {path}: {e}")


def load_config() -> dict:
    cfg = {}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = {}  # 初回起動など、ファイルが無いのは正常
    except Exception as e:
        # 破損・権限問題で無言で既定値に戻ると、次回保存で元の設定が消える。
        # 理由を残し、元ファイルは .bak へ退避してから既定値で続行する。
        _log(f"[config] 設定ファイルを読み込めませんでした: {CONFIG_PATH}: {e}")
        _backup_corrupt_file(CONFIG_PATH, "config")
        cfg = {}
    if not isinstance(cfg, dict):
        _log(f"[config] 設定ファイルの形式が想定と違います: {CONFIG_PATH}")
        _backup_corrupt_file(CONFIG_PATH, "config")
        cfg = {}
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    return merged


def save_config(cfg: dict) -> bool:
    """設定を保存する。成功したら True、失敗したら False（例外は投げない）

    以前は失敗を握りつぶしていたため、保存できたつもりで次回起動時に
    設定が戻る事故に気づけなかった。失敗はここでログに残し、呼び出し側は
    戻り値を見て利用者へ知らせる（例外にしないのは、保存の失敗で
    アプリ自体を落とさないため）。
    """
    try:
        # 既定値のキーが抜けていても、ファイルには全部書いておく
        if isinstance(cfg, dict):
            for key, value in DEFAULT_CONFIG.items():
                cfg.setdefault(key, value)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        _log(f"[config] 設定を保存できませんでした: {CONFIG_PATH}: {e}")
        return False
    return True


# ---------------------------------------------------------------------------
# バージョン情報とアプリ内アップデート（GitHub Releases）
# ---------------------------------------------------------------------------

# アプリのバージョン。リリースビルドでは release.yml がタグ（v1.2.3）から
# この行を書き換えてからビルドする。
APP_VERSION = "1.3.4"

GITHUB_REPO = "sepiosnatto/nico-player"
RELEASES_LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
UPDATE_ASSET_SUFFIX = ".zip"

# リリースに添付する zip の名前
#   FULL_PACKAGE_NAME   … 全部入り（初回インストール用・土台が変わったとき用）
#   UPDATE_PACKAGE_NAME … アプリ本体とガイドだけの軽量更新用
FULL_PACKAGE_NAME = "nico_player-windows-x64.zip"
UPDATE_PACKAGE_NAME = "nico_player-update.zip"

# アプリの「土台」（_internal・libmpv・同梱ライブラリの構成）の世代番号。
# libmpv や PySide6 などを足したり入れ替えたりして、軽量更新 zip だけでは
# 動かなくなる変更をしたときだけ上げる。リリース本文の
# <!-- runtime-compat: 1 --> と一致するときだけ軽量更新を使う。
RUNTIME_COMPAT_VERSION = "1"
RUNTIME_COMPAT_PATH = os.path.join(BASE_DIR, "runtime_compat.txt")
RUNTIME_COMPAT_MARKER_RE = re.compile(
    r"<!--\s*runtime-compat\s*:\s*([A-Za-z0-9._-]+)\s*-->"
)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"

NICO_COLORS = {
    "white": "#FFFFFF", "red": "#FF0000", "pink": "#FF8080",
    "orange": "#FFC000", "yellow": "#FFFF00", "green": "#00FF00",
    "cyan": "#00FFFF", "blue": "#0000FF", "purple": "#C000FF",
    "black": "#000000", "white2": "#CCCC99", "red2": "#CC0033",
    "orange2": "#FF6600", "yellow2": "#999900", "green2": "#00CC66",
    "cyan2": "#00CCCC", "blue2": "#3399FF", "purple2": "#6633CC",
}


def normalize_url(text: str) -> str:
    text = text.strip()
    if re.fullmatch(r"(sm|nm|so)\d+", text):
        return f"https://www.nicovideo.jp/watch/{text}"
    return text


def extract_video_id(text: str) -> str:
    m = re.search(r"((?:sm|nm|so)\d+)", text)
    return m.group(1) if m else ""


class UpdateCheckError(Exception):
    """更新チェックに失敗した理由（画面にそのまま出せる日本語メッセージ付き）"""

    def __init__(self, message: str, status_code=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _parse_version(text) -> tuple:
    """'v1.0.1' / '1.0.1' / 'v1.0.1-beta.2' のような文字列を比較用タプルにする

    先頭の v は無視し、数字の並びだけを見る（'v1.0.1' -> (1, 0, 1)）。
    '1.0.0-beta.2' のようなプレリリース表記は '-' 以降を捨てて比較する。
    """
    if text is None:
        return ()
    s = str(text).strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    s = re.split(r"[-+]", s, maxsplit=1)[0]
    parts = []
    for p in s.split("."):
        m = re.match(r"\d+", p.strip())
        if not m:
            break
        parts.append(int(m.group(0)))
    return tuple(parts)


def is_newer_version(latest, current) -> bool:
    """latest が current より新しいか（'v1.0.1' > '1.0.0' を正しく判定）"""
    lv = _parse_version(latest)
    cv = _parse_version(current)
    if not lv or not cv:
        return False
    n = max(len(lv), len(cv))
    lv = lv + (0,) * (n - len(lv))
    cv = cv + (0,) * (n - len(cv))
    return lv > cv


# 自動更新のヘルパーが更新後に書き残す「いま入っている版」ファイル
INSTALLED_VERSION_PATH = os.path.join(BASE_DIR, "installed_version.txt")


def load_installed_version(base: str = "") -> str:
    """実際に入っているバージョンを返す

    自動更新のヘルパーは、更新に成功すると installed_version.txt に新しい
    バージョンを書き残す。CI がタグから APP_VERSION を焼き込めていない
    ビルドでも、更新後の版を正しく認識できるように、ファイルの版が
    ソースの APP_VERSION より新しければそちらを使う。
    """
    base = base or APP_VERSION
    try:
        with open(INSTALLED_VERSION_PATH, "r", encoding="utf-8") as f:
            v = f.read().strip()
    except OSError:
        return base
    if re.fullmatch(r"\d+(?:\.\d+)*", v) and is_newer_version(v, base):
        return v
    return base


CURRENT_VERSION = load_installed_version()


def load_installed_runtime_compat(base: str = "") -> str:
    """いま入っているアプリの「土台世代」を返す

    自動更新のヘルパーが更新に成功すると runtime_compat.txt を書き残す。
    手動でフル版 zip を展開した場合はこのファイルが無いので、そのビルドの
    RUNTIME_COMPAT_VERSION をそのまま使う（同梱物の構成は変わっていない）。
    値がおかしいときも安全側に倒して RUNTIME_COMPAT_VERSION を返す。
    """
    default = (base or RUNTIME_COMPAT_VERSION).strip()
    try:
        with open(RUNTIME_COMPAT_PATH, "r", encoding="utf-8") as f:
            value = f.read().strip()
    except OSError:
        return default
    if re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value or ""):
        return value
    return default


def parse_runtime_compat(body: str) -> str:
    """リリース本文から <!-- runtime-compat: 1 --> の値取り出す（無ければ ""）

    "" は「このリリースがどの土台向けか分からない」という意味で、
    呼び出し側はフル版 zip を選ぶ（安全側）。
    """
    m = RUNTIME_COMPAT_MARKER_RE.search(body or "")
    return m.group(1) if m else ""


def _github_token() -> str:
    """リリース確認に使う任意のアクセストークン（非公開リポジトリ用）

    環境変数 NICO_PLAYER_GITHUB_TOKEN があれば使う。無ければ未認証で
    問い合わせる（公開リポジトリならそのままでよい）。
    """
    return (os.environ.get("NICO_PLAYER_GITHUB_TOKEN") or "").strip()


def fetch_latest_release(timeout: int = 10) -> dict:
    """GitHub Releases の最新版を取得する

    戻り値の例:
        {"tag_name": "v1.0.1", "version": "1.0.1", "name": ..., "body": ...,
         "html_url": ..., "published_at": ..., "zip_name": ...,
         "zip_url": ..., "zip_size": 12345678,
         "zip_digest": "sha256:<64hex>"}（digest は無いリリースもある）

    リリースが無い（404）・通信できない・応答がおかしいときは
    UpdateCheckError を投げる。メッセージはそのまま画面に出せる。
    """
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "nico-player"}
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        res = requests.get(RELEASES_LATEST_URL, headers=headers, timeout=timeout)
    except requests.RequestException:
        raise UpdateCheckError(
            "GitHub に接続できませんでした。インターネット接続を確認して、もう一度お試しください。"
        )

    if res.status_code == 404:
        raise UpdateCheckError(
            "まだ公開中のリリースがありません（準備中または非公開）。", 404
        )
    if res.status_code in (401, 403):
        raise UpdateCheckError(
            "GitHub のリリース情報にアクセスできませんでした（認証が必要か、回数制限に達した可能性）。",
            res.status_code,
        )
    if res.status_code != 200:
        raise UpdateCheckError(
            f"GitHub からリリース情報を取得できませんでした（HTTP {res.status_code}）。",
            res.status_code,
        )

    try:
        data = res.json()
    except ValueError:
        raise UpdateCheckError("GitHub の応答を読み取れませんでした。")
    if not isinstance(data, dict) or not data.get("tag_name"):
        raise UpdateCheckError("GitHub の応答にリリース情報が入っていませんでした。")

    tag = str(data.get("tag_name") or "").strip()
    zip_name, zip_url, zip_size, zip_digest = "", "", 0, ""
    update_name, update_url, update_size, update_digest = "", "", 0, ""
    other = None  # 想定外の名前の zip しか無いときの予備（Windows 版らしいものを優先）
    for asset in data.get("assets") or []:
        name = str(asset.get("name") or "")
        url = asset.get("browser_download_url") or ""
        if not name.lower().endswith(UPDATE_ASSET_SUFFIX) or not url:
            continue
        try:
            size = int(asset.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        # GitHub がアセットごとに公開する SHA-256（"sha256:<64hex>"）。
        # 古いリリースでは無いことがあるので、無ければ "" のままにする
        # （形式の検証はアップデーター側で行う）。
        digest = asset.get("digest")
        digest = digest.strip() if isinstance(digest, str) else ""
        if name == UPDATE_PACKAGE_NAME:
            update_name, update_url, update_size, update_digest = name, url, size, digest
        elif name == FULL_PACKAGE_NAME:
            zip_name, zip_url, zip_size, zip_digest = name, url, size, digest
        elif other is None or ("windows" in name.lower() and "windows" not in other[0].lower()):
            other = (name, url, size, digest)
    if not zip_url and other is not None:
        # 名前が変わった古い／新しいリリースでも拾えるようにしておく
        zip_name, zip_url, zip_size, zip_digest = other

    body = data.get("body") or ""

    return {
        "tag_name": tag,
        "version": tag[1:] if tag[:1] in ("v", "V") else tag,
        "name": data.get("name") or tag,
        "body": body,
        "html_url": data.get("html_url") or RELEASES_PAGE_URL,
        "published_at": data.get("published_at") or "",
        # 全部入り（初回・土台が変わったとき用）
        "zip_name": zip_name,
        "zip_url": zip_url,
        "zip_size": zip_size,
        "zip_digest": zip_digest,
        # 軽量更新用（本体とガイドだけ。無いリリースもある）
        "update_zip_name": update_name,
        "update_zip_url": update_url,
        "update_zip_size": update_size,
        "update_zip_digest": update_digest,
        # リリース本文の <!-- runtime-compat: 1 -->（無ければ ""）
        "runtime_compat": parse_runtime_compat(body),
    }


def host_matches_domain(host, domain) -> bool:
    """ホスト名がドメインそのものか、そのサブドメインか（境界付き末尾一致）

    部分文字列一致だと ``nicovideo.jp.evil.example`` や
    ``evilnicovideo.jp`` まで通ってしまうため、ドット境界で判定する。
    先頭ドット付き（Cookie の Domain 属性）も受け付ける。
    """
    host = str(host or "").strip().lower().rstrip(".")
    domain = str(domain or "").strip().lower().lstrip(".").rstrip(".")
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def url_host(url) -> str:
    """URL からホスト名を取り出す（取れなければ空文字）"""
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def url_host_matches(url, domain) -> bool:
    """URL のホストが指定ドメイン（境界付き）に属するか"""
    return host_matches_domain(url_host(url), domain)


def is_http_url(url) -> bool:
    """http / https の URL か（file:// 等を外部で開かないための判定）"""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)

def save_netscape_cookies(cookies: list, path: str = COOKIES_TXT_PATH):
    """QNetworkCookie から抽出した辞書リストを Netscape cookies.txt 形式で保存する"""
    lines = ["# Netscape HTTP Cookie File\n"]
    now = int(time.time()) + 86400 * 30
    for c in cookies:
        domain = c.get("domain", "")
        if not host_matches_domain(domain, "nicovideo.jp"):
            continue
        flag = "TRUE" if domain.startswith(".") else "FALSE"
        cpath = c.get("path", "/")
        secure = "TRUE" if c.get("secure", False) else "FALSE"
        exp = int(c.get("expires") or now)
        if exp <= 0:
            exp = now
        name = c.get("name", "")
        value = c.get("value", "")
        lines.append(f"{domain}\t{flag}\t{cpath}\t{secure}\t{exp}\t{name}\t{value}\n")
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def make_requests_session() -> requests.Session:
    """nico_cookies.txt を読み込んだ requests.Session を返す"""
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA})
    if os.path.exists(COOKIES_TXT_PATH):
        with open(COOKIES_TXT_PATH, "r", encoding="utf-8") as f:
            for line in f:
                if not line.strip() or line.startswith("#"):
                    continue
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) >= 7:
                    domain, _, cpath, _, _, name, value = parts[:7]
                    if host_matches_domain(domain, "nicovideo.jp"):
                        sess.cookies.set(name, value, domain=domain, path=cpath)
    return sess


def _json_has_premium_flag(obj) -> bool:
    """JSON(dict/list)を再帰的に走査して isPremium: true があるか調べる"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "isPremium" and v is True:
                return True
            if _json_has_premium_flag(v):
                return True
    elif isinstance(obj, list):
        return any(_json_has_premium_flag(v) for v in obj)
    return False


def check_login_status() -> str:
    """'premium' / 'normal' / 'guest' を判定する

    1) nvapi.nicovideo.jp/v1/users/me でユーザー情報を取り、isPremium を見る
    2) 失敗時は動画ページ(sm9)の server-response から premium フラグを探す
    """
    sess = make_requests_session()
    if not any("user_session" in c.name for c in sess.cookies):
        return "guest"

    # 1) API ベースの判定（HTMLの文字列揺れに依存しない）
    try:
        res = sess.get(
            "https://nvapi.nicovideo.jp/v1/users/me",
            headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
            timeout=10,
        )
        if res.status_code == 200:
            raw = res.text or ""
            is_premium = False
            try:
                data = res.json()
            except Exception:
                data = None
            if _json_has_premium_flag(data):
                is_premium = True
            elif isinstance(data, dict):
                user = data.get("user")
                if not isinstance(user, dict) and isinstance(data.get("data"), dict):
                    user = data["data"].get("user")
                if isinstance(user, dict) and user.get("isPremium") is True:
                    is_premium = True
                elif data.get("isPremium") is True:
                    is_premium = True
            if not is_premium and ('"isPremium":true' in raw or '"isPremium": true' in raw):
                is_premium = True
            return "premium" if is_premium else "normal"
        if res.status_code == 401:
            return "guest"
    except Exception:
        pass

    # 2) フォールバック: 動画ページの server-response を見る
    try:
        res = sess.get("https://www.nicovideo.jp/watch/sm9", timeout=10)
        text = res.text or ""
        if '"isPremium":true' in text or '"isPremium": true' in text:
            return "premium"
        if '"premium":{"isEnabled":true' in text or '"premium": {"isEnabled": true' in text:
            return "premium"
        if res.status_code == 200 and ('"isLogin":true' in text or '"isLogin": true' in text):
            return "normal"
        if res.status_code == 200:
            return "normal"
    except Exception as e:
        # Cookie があるのに確認できなかった場合。guest と同じ表示になるので、
        # 「未ログイン」と誤認しないよう理由だけは残す
        _log(f"[login] ログイン状態を確認できませんでした: {e}")

    return "guest"


def hex_to_ass_bgr(hex_color: str) -> str:
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return "&HFFFFFF&"
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&"


# ---------------------------------------------------------------------------
# 弾幕の見た目（公式ニコニコ動画のコメント表示に寄せる）
# ---------------------------------------------------------------------------
# 公式は「太字にしない・ほんのり透けた白文字・細い半透明の黒縁・控えめな影」。
# 黒文字だけは黒縁だと文字が潰れて読めないので、ASS タグで白縁
# （\3c&HFFFFFF&）を付ける（縁の太さはスタイルの Outline のまま）。
DANMAKU_FONT_NAME = "Yu Gothic UI"      # 公式に近い、スッキリしたゴシック
DANMAKU_PRIMARY_COLOUR = "&H1AFFFFFF"   # 白（約 90% 不透明・ちょい透け）
DANMAKU_OUTLINE_COLOUR = "&H30000000"   # 細い半透明の黒縁
DANMAKU_SHADOW_COLOUR = "&H80000000"    # 控えめな影
DANMAKU_BLACK_RGB_MAX = 0x40            # RGB の最大成分がこれ以下なら「黒系」
DANMAKU_BLACK_LUMA_MAX = 46.0           # 知覚輝度（0〜255）のしきい値


def is_black_comment_color(hex_color: str) -> bool:
    """黒（または黒に近い）コメント色か

    公式は黒文字に白い縁取りを付ける。黒縁のままだと文字が潰れて読めないため。
    青（#0000FF）のように輝度が低いだけの色を「黒」と誤判定しないよう、
    RGB の最大成分もあわせて見る。
    """
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) != 6:
        return False
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return False
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    return max(r, g, b) <= DANMAKU_BLACK_RGB_MAX and luma <= DANMAKU_BLACK_LUMA_MAX


def danmaku_outline_width(font_scale: float = 1.0) -> float:
    """縁取りの太さ（公式寄りの細め。文字サイズには控えめに追従）"""
    return max(1.0, 1.3 * font_scale)


def danmaku_shadow_width(font_scale: float = 1.0) -> float:
    """影の太さ（映像に馴染むよう控えめに）"""
    return max(0.3, 0.6 * font_scale)


def ms_to_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    cs = (ms % 1000) // 10
    total_sec = ms // 1000
    h, rem = divmod(total_sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def estimate_text_width(text: str, font_px: int) -> int:
    w = 0.0
    for ch in text:
        w += font_px if ord(ch) > 127 else font_px * 0.56
    return max(20, int(w))


def _scale_px(value: float, font_scale: float, minimum: int = 1) -> int:
    return max(minimum, int(round(value * font_scale)))


# ASS の設計解像度と、弾幕が画面を横切る時間（ミリ秒）
ASS_PLAY_W = 1280
ASS_PLAY_H = 720
FLOW_MS = 4000
FIXED_MS = 3000


def pick_lane(lanes: list, t: int) -> int:
    """固定コメント（上/下）用のレーン選択。

    lanes は各レーンの「その時刻までは埋まっている」終了時刻の配列。
    空いているレーンがあれば先頭（上コメントは上から、下コメントは下から）
    から順に使い、全部埋まっているときは最上段へ集中させず、
    最も早く空くレーンへ分散させる。
    """
    for i, ready in enumerate(lanes):
        if t >= ready:
            return i
    return min(range(len(lanes)), key=lambda i: (lanes[i], i))


def flow_ready_time(t_prev: int, tw_prev: int, tw_new: int,
                    play_w: int = ASS_PLAY_W, flow_ms: int = FLOW_MS) -> int:
    r"""同じレーンに続けて流してよい最初の時刻を返す。

    流れるコメントの中心は x1 = play_w + tw/2 + 20 から
    x2 = -(tw/2 + 20) へ flow_ms かけて等速で動く（\move と同じ）。
    文字幅が違うと速度も変わる（長い文字ほど速い）ので、時間だけの
    固定間隔では短いコメントの直後に長いコメントが追い越して重なる。
    次の2つを両方満たす時刻にする。

    1. 右端抜け: 新しいコメントが右端に入るとき、前のコメントの右端が
       画面右端（play_w）を完全に通過していること。
    2. 追い越し防止: 前のコメントが左端から消えるまで、新しいコメントの
       左端が前のコメントの右端に追いつかないこと（速度差の吸収）。
    """
    v_prev = (play_w + tw_prev + 40) / flow_ms
    v_new = (play_w + tw_new + 40) / flow_ms
    # 1. 前のコメントの右端が play_w を抜けるまで
    ready_entry = t_prev + (tw_prev + 20) / v_prev
    # 2. 前のコメントが左端から消える時刻（t_prev + flow_ms）に、
    #    新しいコメントの左端が前の右端（=-20）より右にいること
    ready_no_overtake = t_prev + flow_ms - (play_w + 40) / v_new
    return int(math.ceil(max(ready_entry, ready_no_overtake)))


def choose_flow_lane(lanes: list, t: int, tw_new: int,
                     play_w: int = ASS_PLAY_W, flow_ms: int = FLOW_MS) -> int:
    """流れるコメント用のレーン選択。

    lanes の各要素は (そのレーンに最後に入れたコメントの開始時刻, その幅)
    または None（未使用）。空きレーンを上から順に使い、全部埋まっている
    ときは最も早く流し始められるレーンへ分散させる。
    """
    best_i = 0
    best_ready = None
    for i, prev in enumerate(lanes):
        if prev is None:
            return i
        ready = flow_ready_time(prev[0], prev[1], tw_new, play_w, flow_ms)
        if t >= ready:
            return i
        if best_ready is None or ready < best_ready:
            best_ready = ready
            best_i = i
    return best_i


def build_ass_file(comments: list, out_path: str, font_scale: float = 1.0):
    """コメント一覧から mpv 用 ASS 弾幕ファイルを生成する

    font_scale: 弾幕の文字サイズ倍率（1.0 で従来と同じ見た目）。
                0.7〜1.5 程度を想定。文字サイズに合わせて行間・レーン数・
                流れる長さも一緒にスケールするので、大小どちらでも
                コメント同士が上下に重なりにくくなる。
    """
    try:
        font_scale = float(font_scale)
    except (TypeError, ValueError):
        font_scale = 1.0
    font_scale = max(0.3, min(3.0, font_scale))

    play_w, play_h = ASS_PLAY_W, ASS_PLAY_H
    flow_ms = FLOW_MS
    fixed_ms = FIXED_MS

    # 文字サイズ（Danmaku スタイルの基準 + 各コメントの big/small/medium）
    base_fs = _scale_px(38, font_scale, 10)
    big_fs = _scale_px(50, font_scale, 10)
    small_fs = _scale_px(30, font_scale, 8)

    # 行間・余白も文字サイズに合わせる（重なり防止）
    fixed_lane_h = _scale_px(44, font_scale, 16)
    flow_lane_h = _scale_px(46, font_scale, 16)
    fixed_margin = _scale_px(18, font_scale, 6)
    flow_top = _scale_px(36, font_scale, 8)

    # 画面に収まるレーン数を文字サイズから計算する
    # （弾幕は 11〜12 行まで。詰め込みすぎると窮屈で読みにくい）
    flow_lanes_n = max(1, min(12, (play_h - flow_top - 16) // flow_lane_h))
    # レーンが余っているときは、間隔を広げて画面上部にゆとりを持って散らす
    # （ただし文字サイズに対して空けすぎないよう、自然な行間の 1.25 倍まで）
    if flow_lanes_n > 1:
        spread = (play_h - flow_top - 16) // flow_lanes_n
        flow_lane_h = max(flow_lane_h, min(spread, int(flow_lane_h * 1.25)))
    fixed_lanes_n = max(1, min(6, (play_h // 2 - fixed_margin) // fixed_lane_h))

    outline_w = danmaku_outline_width(font_scale)
    shadow_w = danmaku_shadow_width(font_scale)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {play_w}
PlayResY: {play_h}
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Danmaku,{DANMAKU_FONT_NAME},{base_fs},{DANMAKU_PRIMARY_COLOUR},{DANMAKU_PRIMARY_COLOUR},{DANMAKU_OUTLINE_COLOUR},{DANMAKU_SHADOW_COLOUR},0,0,0,0,100,100,0,0,1,{outline_w:.1f},{shadow_w:.1f},5,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    naka_lanes = [None] * flow_lanes_n   # (開始時刻, 文字幅)
    ue_lanes = [0] * fixed_lanes_n
    shita_lanes = [0] * fixed_lanes_n
    lines = [header]

    for c in comments:
        t = c["vposMs"]
        pos = c["pos"]
        body = c["body"].replace("\\", "＼").replace("{", "｛").replace("}", "｝")
        if c["size"] == "big":
            fs = big_fs
        elif c["size"] == "small":
            fs = small_fs
        else:
            fs = base_fs
        color_tag = f"\\c{hex_to_ass_bgr(c['color'])}" if c["color"] != "#FFFFFF" else ""
        # 黒文字は黒縁だと潰れるので、白縁に切り替える（公式と同じ扱い）
        outline_tag = "\\3c&HFFFFFF&" if is_black_comment_color(c["color"]) else ""
        size_tag = f"\\fs{fs}" if fs != base_fs else ""

        if pos == "ue":
            chosen = pick_lane(ue_lanes, t)
            ue_lanes[chosen] = t + fixed_ms
            y = fixed_margin + (chosen % fixed_lanes_n) * fixed_lane_h
            tag = f"{{\\an8\\pos({play_w // 2},{y}){size_tag}{color_tag}{outline_tag}}}"
            lines.append(f"Dialogue: 1,{ms_to_ass_time(t)},{ms_to_ass_time(t + fixed_ms)},Danmaku,,0,0,0,,{tag}{body}\n")
        elif pos == "shita":
            chosen = pick_lane(shita_lanes, t)
            shita_lanes[chosen] = t + fixed_ms
            y = play_h - fixed_margin - (chosen % fixed_lanes_n) * fixed_lane_h
            tag = f"{{\\an2\\pos({play_w // 2},{y}){size_tag}{color_tag}{outline_tag}}}"
            lines.append(f"Dialogue: 1,{ms_to_ass_time(t)},{ms_to_ass_time(t + fixed_ms)},Danmaku,,0,0,0,,{tag}{body}\n")
        else:
            tw = estimate_text_width(body, fs)
            chosen = choose_flow_lane(naka_lanes, t, tw, play_w, flow_ms)
            naka_lanes[chosen] = (t, tw)
            y = flow_top + (chosen % flow_lanes_n) * flow_lane_h
            x1 = play_w + tw // 2 + 20
            x2 = -(tw // 2 + 20)
            tag = f"{{\\an5\\move({x1},{y},{x2},{y}){size_tag}{color_tag}{outline_tag}}}"
            lines.append(f"Dialogue: 0,{ms_to_ass_time(t)},{ms_to_ass_time(t + flow_ms)},Danmaku,,0,0,0,,{tag}{body}\n")

    with open(out_path, "w", encoding="utf-8-sig") as f:
        f.writelines(lines)


# ---------------------------------------------------------------------------
# シリーズ（前後の動画）
# ---------------------------------------------------------------------------
# 動画がどのシリーズに入っているかは、視聴ページの server-response には
# 含まれない（$watchV4 の series は null）。ニコ動の視聴ページ自身も
# watch/lazy という別 API を叩いて取得しているので、同じ手順を踏む。
#   1. 視聴ページの $watchV4.data から lazy.authKey と client.watchTrackId を取る
#   2. POST https://nvapi.nicovideo.jp/v4/watch/lazy/{動画ID}
#   3. 応答 data.series = {id, title, description, thumbnailUrl,
#                        video: {prev, next, first}}（各 * は動画か null）

SERIES_LAZY_URL = "https://nvapi.nicovideo.jp/v4/watch/lazy/{video_id}"


def _compact_series_video(v):
    """watch/lazy の動画オブジェクトから、表示に必要な id と title だけ残す"""
    if not isinstance(v, dict) or not v.get("id"):
        return None
    return {"id": str(v["id"]), "title": v.get("title", "")}


def parse_series_from_lazy(lazy_response) -> dict:
    """watch/lazy API の応答からシリーズ情報だけ取り出す。

    lazy_response は {"meta":..., "data": {...}} でも、data の中身そのものでもよい。
    シリーズ未所属（series が null）や想定外の形なら None を返す。
    """
    if not isinstance(lazy_response, dict):
        return None
    body = lazy_response.get("data")
    if not isinstance(body, dict):
        body = lazy_response
    series = body.get("series")
    if not isinstance(series, dict):
        return None
    video = series.get("video") or {}
    return {
        "id": series.get("id"),
        "title": series.get("title") or "",
        "prev": _compact_series_video(video.get("prev")),
        "next": _compact_series_video(video.get("next")),
    }


def fetch_series_info(sess, video_id: str, action_track_id: str, key_token: str) -> dict:
    """動画が属するシリーズ（シリーズ名・前の動画・次の動画）を取得する。

    所属していない・取得できなかった場合は None。シリーズが取れなくても
    動画の再生や概要表示は止めたくないので、例外は握りつぶす。
    """
    if not video_id or not action_track_id or not key_token:
        return None
    try:
        res = sess.post(
            SERIES_LAZY_URL.format(video_id=video_id),
            json={
                "actionTrackId": action_track_id,
                "keyToken": key_token,
                "noSideEffect": True,  # 視聴履歴や再生数を動かさない
            },
            headers={
                "X-Frontend-Id": "6",
                "X-Frontend-Version": "0",
                "X-Request-With": "https://www.nicovideo.jp",
                "Content-Type": "application/json",
            },
            timeout=10,
        )
        if res.status_code != 200:
            return None
        return parse_series_from_lazy(res.json())
    except Exception:
        return None


def _dig(obj, *keys):
    """辞書の階層を安全にたどる（途中で辞書でなくなったら None）"""
    cur = obj
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _dict_or_empty(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list_or_empty(value) -> list:
    return value if isinstance(value, list) else []


def _str_or_empty(value) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _int_or_zero(value) -> int:
    try:
        if isinstance(value, bool):
            return 0
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _empty_video_detail() -> dict:
    """詳細が取れなかったときの既定値（戻り値の形は通常時と同じ）"""
    return {
        "id": "",
        "title": "",
        "duration": 0,
        "description": "",
        "viewCount": 0,
        "commentCount": 0,
        "mylistCount": 0,
        "registeredAt": "",
        "tags": [],
        "thumb": "",
        "owner": {"id": "", "name": "投稿者不明", "type": "user",
                  "icon_url": ""},
        "series": None,
        "comment": {"server": "", "thread_id": "", "thread_key": ""},
    }


def _parse_watch_page_detail(w4) -> dict:
    """$watchV4.data から詳細を取り出す（欠けた部分は既定値で埋める）"""
    w4 = _dict_or_empty(w4)
    v = _dict_or_empty(w4.get("video"))
    owner_raw = _dict_or_empty(w4.get("owner"))
    tags_raw = _list_or_empty(
        _dict_or_empty(w4.get("tags") or w4.get("tag")).get("items"))

    # 投稿者アイコンは $watchV4.owner が匿名閲覧だと null のことがある。
    # その場合は metadata.jsonLd.owner.iconUrl（検索エンジン向けの構造化データ）
    # から拾う。どちらも無ければ空文字（UI 側は丸い代替アイコンを出す）。
    meta_owner = _dict_or_empty(_dig(w4, "metadata", "jsonLd", "owner"))
    owner_icon_url = (_str_or_empty(owner_raw.get("iconUrl"))
                      or _str_or_empty(meta_owner.get("iconUrl")))
    owner_type = "channel" if v.get("isChannelVideo") else (
        _str_or_empty(owner_raw.get("ownerType"))
        or _str_or_empty(meta_owner.get("type")) or "user")

    owner_id = (_str_or_empty(owner_raw.get("id"))
                or _str_or_empty(meta_owner.get("id")))
    owner_name = (_str_or_empty(owner_raw.get("nickname"))
                  or _str_or_empty(meta_owner.get("name")))
    if not owner_id and v.get("id"):
        try:
            t_res = requests.get(
                f"https://ext.nicovideo.jp/api/getthumbinfo/{v['id']}",
                timeout=5)
            m_uid = re.search(r"<user_id>([^<]+)</user_id>", t_res.text)
            m_uname = re.search(r"<user_nickname>([^<]+)</user_nickname>",
                                t_res.text)
            if m_uid:
                owner_id = m_uid.group(1)
            if m_uname:
                owner_name = html.unescape(m_uname.group(1))
        except Exception:
            pass

    count = _dict_or_empty(v.get("count"))
    thumbnail = _dict_or_empty(v.get("thumbnail"))
    detail = _empty_video_detail()
    detail.update({
        "id": _str_or_empty(v.get("id")),
        "title": _str_or_empty(v.get("title")),
        "duration": _int_or_zero(v.get("duration")),
        "description": _str_or_empty(v.get("description")),
        "viewCount": _int_or_zero(count.get("view")),
        "commentCount": _int_or_zero(count.get("comment")),
        "mylistCount": _int_or_zero(count.get("mylist")),
        "registeredAt": _str_or_empty(v.get("registeredAt"))[:10],
        "tags": [_str_or_empty(t.get("name")) for t in tags_raw
                 if isinstance(t, dict) and t.get("name")],
        "thumb": (_str_or_empty(thumbnail.get("middle"))
                  or _str_or_empty(thumbnail.get("normal"))),
        "owner": {
            "id": owner_id,
            "name": owner_name or "投稿者不明",
            "type": owner_type,
            "icon_url": owner_icon_url,
        },
    })
    return detail


def _fetch_comments(sess, w4) -> list:
    """コメント一覧を取得する（取れなければ空リスト。詳細は巻き添えにしない）"""
    comment_meta = _dict_or_empty(_dict_or_empty(w4).get("comment"))
    nv = _dict_or_empty(comment_meta.get("nvComment"))
    server = _str_or_empty(nv.get("server"))
    if not server or not nv.get("params") or not nv.get("threadKey"):
        return []
    try:
        c_res = sess.post(
            f"{server}/v1/threads",
            json={"params": nv["params"], "threadKey": nv["threadKey"],
                  "additionals": {}},
            headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0",
                     "Content-Type": "application/json"},
            timeout=15,
        )
        c_res.raise_for_status()
        threads = _list_or_empty(_dig(c_res.json(), "data", "threads"))
    except Exception as e:
        # 「コメントが無い動画」と区別できるよう、取得失敗は記録する
        # （再生自体はコメント無しで続ける）
        _log(f"[comment] コメントを取得できませんでした: {e}")
        return []

    comments = []
    for th in threads:
        if not isinstance(th, dict):
            continue
        for c in _list_or_empty(th.get("comments")):
            if not isinstance(c, dict):
                continue
            body = _str_or_empty(c.get("body")).replace("\n", " ")
            if not body:
                continue
            cmds = _list_or_empty(c.get("commands"))
            pos, color, size = "naka", "#FFFFFF", "medium"
            for cmd in cmds:
                if not isinstance(cmd, str):
                    continue
                if cmd in ("ue", "shita"):
                    pos = cmd
                elif cmd in ("big", "small"):
                    size = cmd
                elif cmd in NICO_COLORS:
                    color = NICO_COLORS[cmd]
                elif re.fullmatch(r"#[0-9a-fA-F]{6}", cmd):
                    color = cmd
            # score（コメントスコア）と userId（投稿者ID）は、コメント NG の
            # 判定（共有 NG のしきい値・NGユーザーID）に使う。API が返さない
            # 環境でも落ちないよう、無ければ None / "" のまま持たせる。
            comments.append({
                "vposMs": _int_or_zero(c.get("vposMs")),
                "body": body,
                "pos": pos,
                "color": color,
                "size": size,
                "no": c.get("no"),
                "userId": _str_or_empty(c.get("userId")),
                "score": c.get("score"),
            })

    comments.sort(key=lambda x: x["vposMs"])
    return comments


def fetch_video_detail_and_comments(watch_url: str):
    """動画の詳細情報（タイトル・概要・タグ・投稿者・シリーズ）とコメント一覧を取得する

    ページ構造が変わっても例外で全滅させず、取れた部分だけでも返す。
    取れなかった部分は空・既定値で埋める（戻り値の形は変えない）。
    ページ自体が取得できない場合（HTTP エラー）は従来どおり例外にする。
    """
    sess = make_requests_session()
    res = sess.get(watch_url, timeout=15)
    res.raise_for_status()

    w4 = {}
    m = re.search(r'<meta name="server-response" content="([^"]+)"',
                  res.text or "")
    if m:
        try:
            data = json.loads(html.unescape(m.group(1)))
        except Exception as e:
            # サイト構造変更の兆候を検知できる場所なので記録する
            _log(f"[watch] server-response を解析できませんでした: {e}")
            data = None
        w4 = _dict_or_empty(
            _dig(data, "data", "response", "$watchV4", "data"))

    # 詳細とコメントは別々に取り、一方の失敗でもう一方を失わない
    try:
        detail = _parse_watch_page_detail(w4)
    except Exception:
        # 空の詳細で続行するが、タイトル・動画IDが空になる影響があるため
        # トレースバック付きで残す
        _log("[watch] 動画詳細の解析に失敗しました:\n" + traceback.format_exc())
        detail = _empty_video_detail()

    # シリーズ（前後の動画）。取れなくても詳細表示は続ける
    try:
        detail["series"] = fetch_series_info(
            sess,
            detail["id"],
            _str_or_empty(_dig(w4, "client", "watchTrackId")),
            _str_or_empty(_dig(w4, "lazy", "authKey")),
        )
    except Exception:
        detail["series"] = None

    # コメント投稿先（メインスレッド）の情報を詳細に持たせておく。
    # 視聴ページによっては threads が無いので、その場合は空にして
    # 送信時に「動画を読み込み直してください」と案内する（落ちない）。
    comment_meta = _dict_or_empty(w4.get("comment"))
    nv = _dict_or_empty(comment_meta.get("nvComment"))
    main_thread = next(
        (t for t in _list_or_empty(comment_meta.get("threads"))
         if isinstance(t, dict) and t.get("isPostTarget")),
        None,
    )
    detail["comment"] = {
        "server": _str_or_empty(nv.get("server")),
        "thread_id": _str_or_empty((main_thread or {}).get("id")),
        "thread_key": _str_or_empty(nv.get("threadKey")),
    }

    comments = _fetch_comments(sess, w4)
    return detail, comments


def fetch_home_videos(kind: str = "recommend") -> list:
    """おすすめ動画 / フォロー中の新着動画を取得する"""
    sess = make_requests_session()
    headers = {"X-Frontend-Id": "6", "X-Frontend-Version": "0"}
    items = []
    if kind == "recommend":
        url = "https://nvapi.nicovideo.jp/v1/recommend?recipeId=video_top_recommend&site=nicovideo"
        res = sess.get(url, headers=headers, timeout=15)
        res.raise_for_status()
        for it in res.json().get("data", {}).get("items", []):
            c = it.get("content") or {}
            vid = c.get("id", "")
            if not vid:
                continue
            cnt = c.get("count") or {}
            th = c.get("thumbnail") or {}
            owner = c.get("owner") or {}
            items.append({
                "id": vid,
                "title": c.get("title", ""),
                "owner": owner.get("name") or "",
                "owner_id": str(owner.get("id") or ""),
                "owner_type": owner.get("ownerType") or owner.get("type") or "user",
                "view": cnt.get("view", 0),
                "comment": cnt.get("comment", 0),
                "date": (c.get("registeredAt") or "")[:10],
                "thumb": th.get("middleUrl") or th.get("url") or "",
            })
    else:
        url = "https://api.feed.nicovideo.jp/v1/activities/followings/video?context=my_timeline"
        res = sess.get(url, headers=headers, timeout=15)
        res.raise_for_status()
        for act in res.json().get("activities", []):
            c = act.get("content") or {}
            vid = c.get("id", "")
            if not vid:
                continue
            actor = act.get("actor") or {}
            th = c.get("thumbnail") or act.get("thumbnail") or {}
            thumb = (
                th.get("middleUrl") or th.get("url") or th.get("largeUrl")
                or c.get("thumbnailUrl") or act.get("thumbnailUrl") or ""
            )
            items.append({
                "id": vid,
                "title": c.get("title", ""),
                "owner": actor.get("name", ""),
                "owner_id": str(actor.get("id") or ""),
                "owner_type": "user",
                "owner_icon_url": actor.get("iconUrl") or "",
                "view": 0,
                "comment": 0,
                "date": (act.get("createdAt") or "")[:10],
                "thumb": thumb,
            })
    return items


# サムネイル・投稿者アイコンの取得サイズ上限（通常は数十KB程度）
MAX_IMAGE_BYTES = 4 * 1024 * 1024


def fetch_image_bytes(url: str, max_bytes: int = MAX_IMAGE_BYTES,
                      timeout: float = 8) -> bytes:
    """画像をサイズ上限付きで取得する（取れなければ空の bytes）

    ストリーミングで読み、上限を超えたら途中で打ち切って空を返す。
    巨大な応答を全部メモリに載せないための保険。
    """
    if not url or max_bytes <= 0:
        return b""
    try:
        with requests.get(url, timeout=timeout, stream=True) as res:
            if res.status_code != 200:
                return b""
            try:
                declared = int(res.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                declared = 0
            if declared > max_bytes:
                return b""
            chunks = []
            total = 0
            for chunk in res.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return b""
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception:
        return b""


class BoundedCache:
    """上限件数を超えたら古いものから少しずつ捨てる小さなキャッシュ

    参照したものは新しい扱いになる（LRU）。dict と同じように
    ``key in cache`` / ``cache[key]`` / ``cache[key] = value`` で使える。
    """

    def __init__(self, max_items: int = 400):
        self.max_items = max(1, int(max_items))
        self._items = OrderedDict()

    def __contains__(self, key) -> bool:
        return key in self._items

    def __getitem__(self, key):
        value = self._items[key]
        self._items.move_to_end(key)
        return value

    def __setitem__(self, key, value):
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self.max_items:
            self._items.popitem(last=False)

    def __len__(self) -> int:
        return len(self._items)

    def get(self, key, default=None):
        if key not in self._items:
            return default
        return self[key]

    def clear(self):
        self._items.clear()


def fetch_thumb_url_fallback(video_id: str) -> str:
    """サムネイルURLが空のときに getthumbinfo から補完する"""
    try:
        res = requests.get(f"https://ext.nicovideo.jp/api/getthumbinfo/{video_id}", timeout=6)
        m = re.search(r"<thumbnail_url>([^<]+)</thumbnail_url>", res.text)
        return m.group(1) if m else ""
    except Exception:
        return ""


def fetch_watch_history(page: int = 1, page_size: int = 50) -> list:
    """アカウントの視聴履歴を取得する（要ログイン・v2優先）"""
    sess = make_requests_session()
    headers = {"X-Frontend-Id": "6", "X-Frontend-Version": "0"}
    raw_items = []
    try:
        url_v2 = f"https://nvapi.nicovideo.jp/v2/users/me/watch/history?selectContentType=long&limit={page_size}"
        res = sess.get(url_v2, headers=headers, timeout=15)
        res.raise_for_status()
        raw_items = res.json().get("data", {}).get("items", [])
    except Exception as e:
        _log(f"[history] 履歴API v2 に失敗したため v1 で再試行: {e}")
        url_v1 = f"https://nvapi.nicovideo.jp/v1/users/me/watch/history?page={page}&pageSize={page_size}"
        res = sess.get(url_v1, headers=headers, timeout=15)
        res.raise_for_status()
        raw_items = res.json().get("data", {}).get("items", [])

    items = []
    for it in raw_items:
        v = it.get("video") or {}
        vid = v.get("id") or it.get("watchId") or ""
        if not vid:
            continue
        cnt = v.get("count") or {}
        th = v.get("thumbnail") or {}
        viewed = (it.get("viewedAt") or it.get("lastViewedAt") or "")[:16].replace("T", " ")
        owner = v.get("owner") or {}
        items.append({
            "id": vid,
            "title": v.get("title", ""),
            "owner": owner.get("name") or "",
            "owner_id": str(owner.get("id") or ""),
            "owner_type": owner.get("ownerType") or owner.get("type") or "user",
            "owner_icon_url": owner.get("iconUrl") or "",
            "view": cnt.get("view", 0),
            "comment": cnt.get("comment", 0),
            "date": viewed or (v.get("registeredAt") or "")[:10],
            "thumb": th.get("middleUrl") or th.get("url") or th.get("largeUrl") or "",
        })
    return items


# 検索の並び替え: アプリ内の並び替えキー（Snapshot API 形式）→
# nvapi の sortKey / sortOrder。未知のキーは再生数の多い順にする。
SEARCH_SORT_KEYS = {
    "-viewCounter": ("viewCount", "desc"),
    "+viewCounter": ("viewCount", "asc"),
    "-startTime": ("registeredAt", "desc"),
    "+startTime": ("registeredAt", "asc"),
    "-commentCounter": ("commentCount", "desc"),
    "+commentCounter": ("commentCount", "asc"),
    "-mylistCounter": ("mylistCount", "desc"),
    "-likeCounter": ("likeCount", "desc"),
    "-lastCommentTime": ("lastCommentTime", "desc"),
    "-lengthSeconds": ("duration", "desc"),
}


def _search_videos_nvapi(query: str, is_tag: bool, sort_key: str, page: int):
    """ニコニコ検索API v2 で検索する（100件ずつ）

    1回のリクエストで、動画ごとに owner.id（投稿者ID）と owner.name
    （投稿者名）まで返ってくる。Snapshot 検索API v2 は名前を持たないため、
    投稿者リンクを出すにはこちらが向いている。
    """
    key, order = SEARCH_SORT_KEYS.get(sort_key, ("viewCount", "desc"))
    params = {
        "pageSize": 100,
        "page": max(1, int(page)),
        "sortKey": key,
        "sortOrder": order,
    }
    if is_tag:
        # タグ検索は keyword ではなく tag パラメータ（tag にすると完全一致扱い）
        params["tag"] = query
    else:
        params["keyword"] = query
        params["targets"] = "title,description,tags"

    sess = make_requests_session()
    res = sess.get(
        "https://nvapi.nicovideo.jp/v2/search/video",
        params=params,
        headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
        timeout=15,
    )
    res.raise_for_status()
    data = res.json().get("data") or {}

    items = []
    for v in data.get("items") or []:
        vid = v.get("id", "")
        if not vid:
            continue
        owner = v.get("owner") or {}
        cnt = v.get("count") or {}
        th = v.get("thumbnail") or {}
        items.append({
            "id": vid,
            "title": v.get("title", ""),
            "owner": owner.get("name") or "",
            "owner_id": str(owner.get("id") or ""),
            "owner_type": owner.get("ownerType") or owner.get("type") or "user",
            "owner_icon_url": owner.get("iconUrl") or "",
            "view": cnt.get("view", 0),
            "comment": cnt.get("comment", 0),
            "date": (v.get("registeredAt") or "")[:10],
            "thumb": th.get("middleUrl") or th.get("url") or "",
        })
    try:
        total = int(data.get("totalCount") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        total = (max(1, int(page)) - 1) * 100 + len(items)
    return total, items


def _search_videos_snapshot(query: str, is_tag: bool, sort_key: str, page: int):
    """予備経路: スナップショット検索API v2（投稿者名は返らない）

    nvapi が 400/403 などで使えないときだけ使う。動画一覧自体は出せるので、
    検索そのものが失敗して何も出ないよりよい。
    """
    limit = 100
    offset = max(0, (page - 1) * limit)
    params = {
        "q": query,
        "targets": "tagsExact" if is_tag else "title,description,tags",
        "fields": "contentId,title,viewCounter,commentCounter,startTime,lengthSeconds,thumbnailUrl,userId,channelId",
        "_sort": sort_key,
        "_offset": offset,
        "_limit": limit,
        "_context": "nico_player",
    }
    res = requests.get("https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search", params=params, timeout=15)
    res.raise_for_status()
    j = res.json()
    total = j.get("meta", {}).get("totalCount", 0)
    items = []
    for v in j.get("data", []):
        user_id = str(v.get("userId") or "")
        channel_id = str(v.get("channelId") or "")
        items.append({
            "id": v.get("contentId", ""),
            "title": v.get("title", ""),
            "owner": "",
            "owner_id": channel_id or user_id,
            "owner_type": "channel" if channel_id and not user_id else "user",
            "owner_icon_url": "",
            "view": v.get("viewCounter", 0),
            "comment": v.get("commentCounter", 0),
            "date": (v.get("startTime") or "")[:10],
            "thumb": v.get("thumbnailUrl") or "",
        })
    return total, items


def search_videos(query: str, is_tag: bool = False, sort_key: str = "-viewCounter", page: int = 1):
    """動画を検索する（100件ずつ）。戻り値は (total, items)

    items の各要素は id / title / owner（投稿者名）/ owner_id（投稿者ID）/
    owner_type（user か channel）/ view / comment / date / thumb。
    投稿者名とIDが1回の検索で取れる nvapi を主経路にし、失敗したときだけ
    Snapshot 検索APIへ退避する。
    """
    try:
        return _search_videos_nvapi(query, is_tag, sort_key, page)
    except Exception as e:
        _log(f"[search] nvapi 検索に失敗したため Snapshot API で再試行: {e}")
        return _search_videos_snapshot(query, is_tag, sort_key, page)


def fetch_user_videos(user_id: str, page: int = 1):
    sess = make_requests_session()
    url = f"https://nvapi.nicovideo.jp/v3/users/{user_id}/videos?sortKey=registeredAt&sortOrder=desc&pageSize=50&page={page}"
    res = sess.get(url, headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"}, timeout=15)
    res.raise_for_status()
    data = res.json().get("data", {})
    total = data.get("totalCount", 0)
    items = []
    for it in data.get("items", []):
        e = it.get("essential") or {}
        cnt = e.get("count") or {}
        th = e.get("thumbnail") or {}
        owner = e.get("owner") or {}
        items.append({
            "id": e.get("id", ""),
            "title": e.get("title", ""),
            "owner": owner.get("name") or "",
            "owner_id": str(owner.get("id") or ""),
            "owner_type": owner.get("ownerType") or owner.get("type") or "user",
            "owner_icon_url": owner.get("iconUrl") or "",
            "view": cnt.get("view", 0),
            "comment": cnt.get("comment", 0),
            "date": (e.get("registeredAt") or "")[:10],
            "thumb": th.get("middleUrl") or th.get("url") or "",
        })
    return total, items


def fetch_user_series(user_id: str, page: int = 1):
    """投稿者のシリーズ一覧を1ページ分取得する。戻り値: (total, items)

    GET /v1/users/{userId}/series（niconico.py の実装で確認）。
    items は {id, title, description, thumb, item_count} の dict のリスト。
    """
    sess = make_requests_session()
    res = sess.get(
        f"https://nvapi.nicovideo.jp/v1/users/{user_id}/series",
        params={"pageSize": 100, "page": page},
        headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
        timeout=15,
    )
    res.raise_for_status()
    data = res.json().get("data", {})
    items = []
    for it in (data.get("items") or []):
        if not isinstance(it, dict) or not it.get("id"):
            continue
        items.append({
            "id": str(it["id"]),
            "title": it.get("title") or "",
            "description": it.get("description") or "",
            "thumb": it.get("thumbnailUrl") or "",
            "item_count": int(it.get("itemsCount") or 0),
        })
    return int(data.get("totalCount") or len(items)), items


def _essential_video(e) -> dict:
    """essential 形式の動画 dict を、行表示用の形に正規化する"""
    if not isinstance(e, dict):
        return {}
    cnt = e.get("count") if isinstance(e.get("count"), dict) else {}
    th = e.get("thumbnail") if isinstance(e.get("thumbnail"), dict) else {}
    owner = e.get("owner") if isinstance(e.get("owner"), dict) else {}
    return {
        "id": e.get("id") or "",
        "title": e.get("title") or "",
        "owner": owner.get("name") or "",
        "owner_id": str(owner.get("id") or ""),
        "owner_type": owner.get("ownerType") or owner.get("type") or "user",
        "owner_icon_url": owner.get("iconUrl") or "",
        "view": cnt.get("view", 0),
        "comment": cnt.get("comment", 0),
        "date": (e.get("registeredAt") or "")[:10],
        "thumb": th.get("middleUrl") or th.get("url") or "",
    }


def fetch_series_videos(series_id: str, page: int = 1):
    """シリーズの中身（話数順）を1ページ分取得する

    戻り値: (title, total, items)
    GET /v2/series/{seriesId}（niconico.py の実装で確認）。
    data.items[] は {meta, video} で、video が essential 形式。
    """
    sess = make_requests_session()
    res = sess.get(
        f"https://nvapi.nicovideo.jp/v2/series/{series_id}",
        params={"pageSize": 100, "page": page},
        headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
        timeout=15,
    )
    res.raise_for_status()
    data = res.json().get("data", {})
    detail = data.get("detail") if isinstance(data, dict) else None
    title = ""
    if isinstance(detail, dict):
        title = detail.get("title") or ""
    items = []
    for it in (data.get("items") or []):
        if not isinstance(it, dict):
            continue
        v = _essential_video(it.get("video") or it.get("essential") or {})
        if v.get("id"):
            items.append(v)
    return title, int(data.get("totalCount") or len(items)), items


def fetch_mylist_videos(mylist_id: str, page: int = 1):
    """公開マイリストの動画を 100 件ずつ取得する

    戻り値: (name, total, has_next, items)
    - total: マイリストの総件数（API の totalItemCount。無ければ取得できた件数から推定）
    - has_next: 次のページがあるか（API の hasNext。無ければ total から判定）
    """
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        page = 1
    sess = make_requests_session()
    url = f"https://nvapi.nicovideo.jp/v2/mylists/{mylist_id}?pageSize=100&page={page}"
    res = sess.get(url, headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"}, timeout=15)
    res.raise_for_status()
    ml = res.json().get("data", {}).get("mylist", {})
    items = []
    for it in ml.get("items", []):
        v = it.get("video") or {}
        cnt = v.get("count") or {}
        th = v.get("thumbnail") or {}
        owner = v.get("owner") or {}
        items.append({
            "id": v.get("id", ""),
            "title": v.get("title", ""),
            "owner": owner.get("name") or "",
            "owner_id": str(owner.get("id") or ""),
            "owner_type": owner.get("ownerType") or owner.get("type") or "user",
            "owner_icon_url": owner.get("iconUrl") or "",
            "view": cnt.get("view", 0),
            "comment": cnt.get("comment", 0),
            "date": (v.get("registeredAt") or "")[:10],
            "thumb": th.get("middleUrl") or th.get("url") or "",
        })

    total_raw = ml.get("totalItemCount")
    try:
        total = int(total_raw) if total_raw is not None else 0
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        # 総件数が返らない環境向けのフォールバック（このページまでの件数）
        total = (page - 1) * 100 + len(items)

    has_next = ml.get("hasNext")
    if has_next is None:
        has_next = page * 100 < total

    return ml.get("name", f"mylist/{mylist_id}"), total, bool(has_next), items


# ---------------------------------------------------------------------------
# 自分のマイリスト（マイページ用: 一覧の取得と動画の追加）
# ---------------------------------------------------------------------------

class MylistError(Exception):
    """マイリストの取得・追加に失敗した理由（画面にそのまま出せる日本語付き）"""

    def __init__(self, message: str, status_code=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


MYLIST_LOGIN_MSG = (
    "マイリストにはログインが必要です。"
    "右上の ⚙ 設定 →「ログイン」からニコニコ動画にログインしてください。"
)


def _mylist_count(ml: dict) -> int:
    """マイリストの件数を取り出す（API のキー名の揺れに備えて複数を試す）"""
    for key in ("itemCount", "itemsCount", "totalItemCount"):
        v = ml.get(key)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                pass
    return 0


def fetch_my_mylists() -> list:
    """自分のマイリスト一覧を返す（「とりあえずマイリスト」を含む）

    戻り値: [{"id": str, "name": str, "description": str, "item_count": int}]
    未ログイン・失敗時は MylistError（画面に出せる日本語メッセージ付き）。
    """
    sess = make_requests_session()
    if not any("user_session" in c.name for c in sess.cookies):
        raise MylistError(MYLIST_LOGIN_MSG, 401)
    res = sess.get(
        "https://nvapi.nicovideo.jp/v1/users/me/mylists",
        headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
        timeout=15,
    )
    if res.status_code in (401, 403):
        raise MylistError(MYLIST_LOGIN_MSG, res.status_code)
    res.raise_for_status()
    data = res.json().get("data", {})
    raw = data.get("mylists")
    if raw is None and isinstance(data, list):
        raw = data
    mylists = []
    for ml in raw or []:
        if not isinstance(ml, dict):
            continue
        mid = ml.get("id")
        if mid is None:
            continue
        mylists.append({
            "id": str(mid),
            "name": ml.get("name") or "（無題のマイリスト）",
            "description": ml.get("description") or "",
            "item_count": _mylist_count(ml),
            # そのマイリストの既定の並び順（中身取得時に本家へ合わせる）
            "sort_key": ml.get("defaultSortKey") or "",
            "sort_order": ml.get("defaultSortOrder") or "",
        })
    return mylists


def _playlist_video(item) -> dict:
    """プレイリスト API の1件を、行表示用の動画辞書に正規化する

    項目の入れ物は {video: {...}} / {content: {...}} / 動画そのもの、と
    揺れがあるため、ありそうな順に試して最初に dict が取れたものを使う。
    """
    if not isinstance(item, dict):
        return {}
    v = item.get("video")
    if not isinstance(v, dict):
        v = item.get("content")
    if not isinstance(v, dict):
        v = item
    cnt = v.get("count") if isinstance(v.get("count"), dict) else {}
    th = v.get("thumbnail")
    owner = v.get("owner") if isinstance(v.get("owner"), dict) else {}
    thumb = ""
    if isinstance(th, dict):
        thumb = th.get("middleUrl") or th.get("url") or ""
    elif isinstance(th, str):
        thumb = th
    if not thumb:
        thumb = v.get("thumbnailUrl") or ""
    return {
        "id": str(v.get("id") or item.get("id") or ""),
        "title": v.get("title") or "",
        "owner": owner.get("name") or "",
        "owner_id": str(owner.get("id") or ""),
        "owner_type": owner.get("ownerType") or owner.get("type") or "user",
        "owner_icon_url": owner.get("iconUrl") or "",
        "view": cnt.get("view", 0),
        "comment": cnt.get("comment", 0),
        "date": (v.get("registeredAt") or "")[:10],
        "thumb": thumb,
    }


def fetch_my_mylist_contents(mylist_id: str, sort_key: str = "",
                             sort_order: str = ""):
    """自分のマイリストの中身を全件取得する。戻り値: (name, items)

    自分のマイリストは、公開用エンドポイント（/v2/mylists/）では
    非公開分などが 403 になることがあるため、本家の再生で使われる
    プレイリスト API（/v1/playlist/mylist/）を使う。そちらが使えない
    ときは公開用エンドポイントへフォールバックする。
    とりあえずマイリスト（id が "deflist"）は専用の watch-later を使う。
    """
    sess = make_requests_session()
    if not any("user_session" in c.name for c in sess.cookies):
        raise MylistError(MYLIST_LOGIN_MSG, 401)
    headers = {"X-Frontend-Id": "6", "X-Frontend-Version": "0"}
    sk = sort_key or "registeredAt"
    so = sort_order or "desc"
    is_deflist = str(mylist_id) == "deflist"
    if is_deflist:
        url = ("https://nvapi.nicovideo.jp/v1/playlist/watch-later"
               f"?sortKey={sk}&sortOrder={so}")
    else:
        url = (f"https://nvapi.nicovideo.jp/v1/playlist/mylist/{mylist_id}"
               f"?sortKey={sk}&sortOrder={so}")
    res = sess.get(url, headers=headers, timeout=20)
    if res.status_code in (401, 403):
        if is_deflist:
            raise MylistError(MYLIST_LOGIN_MSG, res.status_code)
        return _fetch_mylist_contents_fallback(mylist_id)
    res.raise_for_status()
    data = res.json().get("data", {})
    playlist = data.get("playlist") if isinstance(data, dict) else None
    name = ""
    if isinstance(playlist, dict):
        name = playlist.get("title") or playlist.get("name") or ""
    items = []
    for it in (data.get("items") or []):
        v = _playlist_video(it)
        if v.get("id"):
            items.append(v)
    if not items and not is_deflist:
        return _fetch_mylist_contents_fallback(mylist_id, name)
    return name, items


def _fetch_mylist_contents_fallback(mylist_id: str, name: str = ""):
    """公開用エンドポイント（/v2/mylists/）で中身を全ページたどる予備経路"""
    items = []
    page = 1
    while page <= 10:
        n, _total, has_next, page_items = fetch_mylist_videos(mylist_id, page)
        if not name:
            name = n
        items.extend(page_items)
        if not has_next:
            break
        page += 1
    return name, items


def fetch_my_followings(page: int = 1):
    """自分がフォローしているユーザーの一覧を1ページ分取得する

    戻り値: (items, has_next, total)
    items は {id, name, icon_url, description} の dict のリスト。
    エンドポイントとレスポンス形は niconico.py（niconicolibs）の実装で確認:
    GET /v1/users/me/following/users?pageSize=100&page=N
    data.items[] が RelationshipUser、data.summary に hasNext / followees。
    """
    sess = make_requests_session()
    if not any("user_session" in c.name for c in sess.cookies):
        raise MylistError(MYLIST_LOGIN_MSG, 401)
    res = sess.get(
        "https://nvapi.nicovideo.jp/v1/users/me/following/users",
        params={"pageSize": 100, "page": page},
        headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
        timeout=15,
    )
    if res.status_code in (401, 403):
        raise MylistError(MYLIST_LOGIN_MSG, res.status_code)
    res.raise_for_status()
    data = res.json().get("data", {})
    summary = data.get("summary") if isinstance(data, dict) else None
    if not isinstance(summary, dict):
        summary = {}
    items = []
    for it in (data.get("items") or []):
        if not isinstance(it, dict) or not it.get("id"):
            continue
        icons = it.get("icons") if isinstance(it.get("icons"), dict) else {}
        items.append({
            "id": str(it["id"]),
            "name": it.get("nickname") or "",
            "icon_url": icons.get("small") or icons.get("large") or "",
            "description": (it.get("shortDescription")
                            or it.get("strippedDescription") or ""),
        })
    total = summary.get("followees")
    return items, bool(summary.get("hasNext")), int(total or 0)


def add_video_to_mylist(mylist_id: str, video_id: str) -> str:
    """自分のマイリストに動画を1件追加する。成功したら表示用の文言を返す

    失敗時は MylistError（画面に出せる日本語メッセージ付き）。
    """
    sess = make_requests_session()
    if not any("user_session" in c.name for c in sess.cookies):
        raise MylistError(MYLIST_LOGIN_MSG, 401)
    # 追加は JSON ボディではなくクエリパラメータで itemId を渡すのが本式
    # （PepperMint+ / ZenzaWatch の実装で確認）。X-Request-With には
    # 追加元の動画ページを入れる
    res = sess.post(
        f"https://nvapi.nicovideo.jp/v1/users/me/mylists/{mylist_id}/items"
        f"?itemId={video_id}",
        headers={
            "X-Frontend-Id": "6",
            "X-Frontend-Version": "0",
            "X-Request-With": f"https://www.nicovideo.jp/watch/{video_id}",
        },
        timeout=15,
    )
    if res.status_code in (200, 201, 204):
        return "マイリストに追加しました"
    if res.status_code in (401, 403):
        raise MylistError(MYLIST_LOGIN_MSG, res.status_code)
    # 二重追加などはエラーコード／本文から拾って、利用者に伝わる文言にする
    error_code = ""
    try:
        body = res.json()
        meta = body.get("meta") if isinstance(body, dict) else None
        if isinstance(meta, dict):
            error_code = str(meta.get("errorCode") or "")
    except Exception:
        body = None
    text = (res.text or "")
    if ("EXIST" in error_code.upper() or "DUPLICATE" in error_code.upper()
            or "already" in text.lower()):
        raise MylistError("この動画はすでにマイリストに入っています",
                          res.status_code)
    raise MylistError(
        f"マイリストに追加できませんでした（HTTP {res.status_code}）",
        res.status_code)


# ---------------------------------------------------------------------------
# コメント投稿（nvcomment API）
# ---------------------------------------------------------------------------
# 流れ（2022 年以降の現行 API。2026年時点も public.nvcomment.nicovideo.jp）:
#   1. 視聴ページの nvComment.server / threads[isPostTarget=true].id を使う
#   2. GET  https://nvapi.nicovideo.jp/v1/comment/keys/post?threadId=...
#      → data.postKey（未ログインは 401 UNAUTHORIZED）
#   3. POST {server}/v1/threads/{threadId}/comments
#      body: videoId / commands / body / vposMs / postKey
#      → meta.status 201 で成功（data.no がコメント番号）
COMMENT_KEYS_URL = "https://nvapi.nicovideo.jp/v1/comment/keys/post"
COMMENT_MAX_LENGTH = 75

COMMENT_HEADERS = {
    "X-Frontend-Id": "6",
    "X-Frontend-Version": "0",
    "Content-Type": "application/json",
}

# コマンドパレットに出す基本10色（NICO_COLORS の並びから）
COMMENT_COLOR_NAMES = (
    "white", "red", "pink", "orange", "yellow",
    "green", "cyan", "blue", "purple", "black",
)
COMMENT_POSITIONS = (("naka", "通常"), ("ue", "上"), ("shita", "下"))
COMMENT_SIZES = (("medium", "標準"), ("big", "大"), ("small", "小"))

LOGIN_REQUIRED_MSG = (
    "コメント送信にはログインが必要です。\n"
    "右上の ⚙ 設定 →「ログイン」からニコニコ動画にログインしてください。"
)


class CommentPostError(Exception):
    """コメント投稿に失敗した理由（画面にそのまま出せる日本語メッセージ付き）"""

    def __init__(self, message: str, status_code=None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def build_comment_commands(anonymous: bool = False, position: str = "naka",
                           size: str = "medium", color: str = "white",
                           extra: str = "") -> list:
    """UI の選択内容からニコ動のコマンド配列を作る

    - 184  : 匿名（ログイン中でも匿名コメントとして投稿）
    - ue / shita : 画面の上 / 下に固定（naka は指定なし）
    - big / small : 文字サイズ（medium は指定なし）
    - 色名 : 白は既定なので指定なし。NICO_COLORS に無い名前は無視する
    - extra : 自由入力欄。空白区切りで追加（重複は除く）
    """
    commands = []
    if anonymous:
        commands.append("184")
    if position in ("ue", "shita"):
        commands.append(position)
    if size in ("big", "small"):
        commands.append(size)
    if color and color != "white" and color in NICO_COLORS:
        commands.append(color)
    for token in re.split(r"[\s\u3000]+", (extra or "").strip()):
        if token and token not in commands:
            commands.append(token)
    return commands


def _commands_to_style(commands) -> dict:
    """コマンド配列から弾幕用の pos / size / color を取り出す

    取得したコメントと同じ形（pos / color / size）に合わせる。
    大文字の色名や #RRGGBB にも一応対応する。
    """
    pos, size, color = "naka", "medium", "#FFFFFF"
    for cmd in commands or []:
        if not isinstance(cmd, str):
            continue
        if cmd in ("ue", "shita"):
            pos = cmd
        elif cmd in ("big", "small"):
            size = cmd
        elif cmd in NICO_COLORS:
            color = NICO_COLORS[cmd]
        elif re.fullmatch(r"#[0-9a-fA-F]{6}", cmd):
            color = cmd
    return {"pos": pos, "size": size, "color": color}


def comment_style_from_commands(commands) -> dict:
    """投稿したコメントを画面・弾幕へ出すときの見た目"""
    return _commands_to_style(commands)


def describe_comment_commands(commands) -> str:
    """コマンドボタン横に出す短い要約（例: 184・上・大・赤）"""
    commands = commands or []
    parts = []
    if "184" in commands:
        parts.append("184")
    pos_name = dict(COMMENT_POSITIONS).get(
        next((c for c in commands if c in ("ue", "shita")), "naka"))
    size_name = dict(COMMENT_SIZES).get(
        next((c for c in commands if c in ("big", "small")), "medium"))
    color_cmd = next((c for c in commands if c in NICO_COLORS and c != "white"), None)
    color_names = {
        "white": "白", "red": "赤", "pink": "ピンク", "orange": "オレンジ",
        "yellow": "黄", "green": "緑", "cyan": "水色", "blue": "青",
        "purple": "紫", "black": "黒",
    }
    parts.append(pos_name)
    parts.append(size_name)
    parts.append(color_names.get(color_cmd, "白"))
    extras = [c for c in commands
              if c not in ("184", "ue", "shita", "big", "small") and c not in NICO_COLORS]
    if extras:
        parts.append(" ".join(extras))
    return "・".join(parts)


def comment_post_target(detail: dict):
    """詳細情報から (コメントサーバー, 投稿先スレッドID) を取り出す"""
    info = (detail or {}).get("comment") or {}
    server = str(info.get("server") or "").rstrip("/")
    thread_id = str(info.get("thread_id") or "")
    if not server or not thread_id:
        raise CommentPostError(
            "コメントの投稿先が分かりませんでした。動画を読み込み直してから送信してください。")
    return server, thread_id


def fetch_comment_post_key(thread_id: str, session=None) -> str:
    """投稿用の postKey を取得する（未ログインは CommentPostError）"""
    sess = session or make_requests_session()
    try:
        res = sess.get(
            COMMENT_KEYS_URL,
            params={"threadId": str(thread_id)},
            headers={"X-Frontend-Id": "6", "X-Frontend-Version": "0"},
            timeout=10,
        )
    except Exception as e:
        raise CommentPostError(f"コメントの送信準備に失敗しました（通信エラー）: {e}")

    status = int(getattr(res, "status_code", 0) or 0)
    try:
        data = res.json()
    except Exception:
        data = {}
    meta_code = int(((data.get("meta") or {}).get("status")) or status or 0)

    if status in (401, 403) or meta_code in (401, 403):
        raise CommentPostError(LOGIN_REQUIRED_MSG, status or meta_code)
    if status >= 400 or meta_code >= 400:
        raise CommentPostError(
            f"コメントの送信準備に失敗しました（サーバー応答 {status or meta_code}）",
            status or meta_code)
    post_key = ((data.get("data") or {}).get("postKey")) or ""
    if not post_key:
        raise CommentPostError("コメントの送信準備に失敗しました（postKey を取得できません）。")
    return post_key


def post_comment(detail: dict, body: str, commands=None, vpos_ms: int = 0,
                 session=None) -> dict:
    """ニコ動へコメントを1件投稿する

    戻り値: {"no": コメント番号, "id": コメントID, "body": 本文,
             "commands": コマンド配列, "vposMs": 投稿位置(ms)}
    失敗時は CommentPostError（画面にそのまま出せる message を持つ）。
    """
    body = (body or "").strip()
    if not body:
        raise CommentPostError("コメントが空です。")
    if len(body) > COMMENT_MAX_LENGTH:
        raise CommentPostError(
            f"コメントは{COMMENT_MAX_LENGTH}文字以内で入力してください（今は{len(body)}文字）。")

    commands = list(commands or [])
    server, thread_id = comment_post_target(detail)
    video_id = str((detail or {}).get("id") or "")
    post_key = fetch_comment_post_key(thread_id, session)
    sess = session or make_requests_session()

    try:
        vpos_ms = max(0, int(vpos_ms))
    except (TypeError, ValueError):
        vpos_ms = 0

    payload = {
        "videoId": video_id,
        "commands": commands,
        "body": body,
        "vposMs": vpos_ms,
        "postKey": post_key,
    }
    try:
        res = sess.post(
            f"{server}/v1/threads/{thread_id}/comments",
            json=payload,
            headers=COMMENT_HEADERS,
            timeout=15,
        )
    except Exception as e:
        raise CommentPostError(f"コメントを送信できませんでした（通信エラー）: {e}")

    status = int(getattr(res, "status_code", 0) or 0)
    try:
        data = res.json()
    except Exception:
        data = {}
    code = int(((data.get("meta") or {}).get("status")) or status or 0)

    if code == 201 or status == 201:
        info = data.get("data") or {}
        return {
            "no": info.get("no"),
            "id": str(info.get("id") or ""),
            "body": body,
            "commands": commands,
            "vposMs": vpos_ms,
            "video_id": video_id,
        }
    if code in (401, 403) or status in (401, 403):
        raise CommentPostError(LOGIN_REQUIRED_MSG, status or code)
    if code == 429 or status == 429:
        raise CommentPostError(
            "コメントを送信できませんでした。短時間に送信しすぎています。少し待ってからお試しください。",
            429)
    if code == 400 or status == 400:
        raise CommentPostError(
            "コメントを投稿できませんでした。NG ワードやコマンドの指定を確認してください。", 400)
    raise CommentPostError(
        f"コメントを送信できませんでした（サーバー応答 {status or code}）",
        status or code)


# ---------------------------------------------------------------------------
# ローカル視聴履歴（このアプリで観た動画）
# ---------------------------------------------------------------------------
# アカウントの視聴履歴はログインが無いと取れない。このアプリで再生した動画は
# owner（名前・ID・アイコン）付きでローカルにも残し、履歴タブのフォールバック
# として使う（アカウント履歴の各行にも同じ項目が入る）。
HISTORY_PATH = os.path.join(BASE_DIR, "nico_history.json")


def history_entry_from_detail(detail: dict) -> dict:
    """動画の詳細情報から履歴1件分（投稿者情報つき）を作る"""
    detail = detail or {}
    owner = detail.get("owner") or {}
    return {
        "id": detail.get("id", ""),
        "title": detail.get("title", ""),
        "owner": owner.get("name") or "",
        "owner_id": str(owner.get("id") or ""),
        "owner_type": owner.get("type") or "user",
        "owner_icon_url": owner.get("icon_url") or "",
        "date": detail.get("registeredAt", ""),
        "view": detail.get("viewCount", 0) or 0,
        "comment": detail.get("commentCount", 0) or 0,
        "thumb": detail.get("thumb", ""),
    }


def load_history_entries(path: str = "", limit: int = 0) -> list:
    """ローカル履歴を新しい順で読む（壊れていても空リストで返す）

    ファイルが無い（初回）は正常。破損している場合は、この後の記録で
    1件だけの履歴に上書きされて全消失しないよう、ログを残して
    元ファイルを .bak へ退避してから空リストで返す。
    """
    path = path or HISTORY_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        _log(f"[history] ローカル履歴を読み込めませんでした: {path}: {e}")
        _backup_corrupt_file(path, "history")
        return []
    if isinstance(data, dict):
        data = data.get("items") or []
    if not isinstance(data, list):
        _log(f"[history] ローカル履歴の形式が想定と違います: {path}")
        _backup_corrupt_file(path, "history")
        return []
    items = [e for e in data if isinstance(e, dict) and e.get("id")]
    if limit:
        items = items[:int(limit)]
    return items


def record_watch_history(detail: dict, path: str = "") -> list:
    """再生した動画をローカル履歴の先頭に記録する（同じ動画は最新へ移す）"""
    entry = history_entry_from_detail(detail)
    if not entry["id"]:
        return load_history_entries(path)
    path = path or HISTORY_PATH
    entries = [e for e in load_history_entries(path) if e.get("id") != entry["id"]]
    entries.insert(0, entry)
    entries = entries[:200]
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(entries, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        _log(f"[history] ローカル履歴の保存に失敗: {e}")
    return entries
