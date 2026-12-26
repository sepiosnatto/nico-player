"""nico-player の自己アップデート処理（GUI に依存しない部分）

exe 版で起動しているとき、GitHub Releases の zip をダウンロード・展開し、
本体が終了してからフォルダの中身を差し替えて新しい exe を起動する
PowerShell ヘルパーを生成する。

Qt を import しないので、GUI なしでそのまま単体テストできる。
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

APP_EXE_NAME = "nico_player.exe"

# リリースに添付する zip の名前（nico_api.py と同じ値。片方だけ変えないこと）
FULL_PACKAGE_NAME = "nico_player-windows-x64.zip"
UPDATE_PACKAGE_NAME = "nico_player-update.zip"

# 新しいファイルと一緒に必ず残すもの（ユーザーのデータ）
REQUIRED_FILES = (APP_EXE_NAME, "libmpv-2.dll")
PRESERVE_FILES = ("nico_cookies.txt", "nico_config.json")
PRESERVE_DIRS = ("web_profile", "downloads")

# runtime_compat.txt に書ける値（変な値は読まない）
RUNTIME_COMPAT_VALUE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

# 本体の終了を待つ上限（秒）。これを過ぎたら強制終了して差し替える。
WAIT_SECONDS = 30

CREATE_NO_WINDOW = 0x08000000

# zip 展開の上限（zip 爆弾対策）。フル版 zip は展開後でも 1GB 前後なので、
# 十分な余裕を持たせつつ、異常な膨張は止める。
MAX_EXTRACTED_BYTES = 4 * 1024 * 1024 * 1024
MAX_EXTRACTED_ENTRIES = 20000
# 圧縮率の上限（展開後 / 圧縮前）。通常のパッケージは数倍程度。
MAX_COMPRESSION_RATIO = 200

# Windows のドライブ指定（C:/... や C:相対）を見分ける
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# GitHub Release アセットの digest（"sha256:<64hex>" 形式）
_SHA256_DIGEST_RE = re.compile(r"sha256:([0-9a-fA-F]{64})")


class UpdateError(Exception):
    """アップデートの準備・実行に失敗したときの例外（画面に出せる日本語メッセージ）"""


class UpdateCancelled(UpdateError):
    """ユーザーがダウンロードを中止したとき"""


def is_frozen() -> bool:
    """PyInstaller の exe として起動しているか"""
    return bool(getattr(sys, "frozen", False))


def app_dir() -> str:
    """アプリのフォルダ（exe 版なら exe のあるフォルダ、ソース版ならスクリプトのフォルダ）"""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(sys.argv[0]))


# ---------------------------------------------------------------------------
# zip の展開とパッケージの判定
# ---------------------------------------------------------------------------

def _zip_member_name(info: zipfile.ZipInfo) -> str:
    """zip 内のファイル名を取り出す

    Windows の Compress-Archive などは日本語名を UTF-8 で入れるのに
    UTF-8 フラグ（0x800）を立てないことがある。その場合は zipfile が
    cp437 として読んでしまうので、UTF-8 として読み直して文字化けを防ぐ。
    """
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        return name.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name


def _safe_zip_target(root: str, name: str):
    """zip 内の名前から展開先パスを作る。危険な名前なら None を返す

    ../ や絶対パスだけでなく、Windows のドライブ指定（C:/...、C:相対）や
    UNC パス（//server/...）も弾く。os.path.join は Windows で絶対パスを
    渡されると root を捨てるため、名前の形と展開先の両方で確認する。
    """
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        return None
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if any(_DRIVE_RE.match(p) for p in parts):
        return None
    target = os.path.abspath(os.path.join(root, *parts))
    try:
        if os.path.commonpath([root, target]) != root:
            return None
    except ValueError:
        # Windows でドライブが違う場合など
        return None
    return target


def extract_zip(zip_path: str, dest_dir: str) -> str:
    """zip を dest_dir へ展開して dest_dir を返す

    フォルダの外へ書き出すような危険なパス（../、絶対パス、ドライブ指定、
    UNC パス）は無視する。展開総量・件数・圧縮率が上限を超えたら
    UpdateError を投げて止める（zip 爆弾対策）。
    """
    os.makedirs(dest_dir, exist_ok=True)
    root = os.path.abspath(dest_dir)
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_EXTRACTED_ENTRIES:
            raise UpdateError("zip の中身が多すぎます。ダウンロードし直してください。")
        declared_total = sum(max(info.file_size, 0) for info in infos)
        if declared_total > MAX_EXTRACTED_BYTES:
            raise UpdateError("zip の展開後サイズが大きすぎます。ダウンロードし直してください。")
        try:
            compressed_total = os.path.getsize(zip_path)
        except OSError:
            compressed_total = 0
        if (compressed_total > 0 and declared_total > 10 * 1024 * 1024
                and declared_total > compressed_total * MAX_COMPRESSION_RATIO):
            raise UpdateError("zip の圧縮率が異常です。ダウンロードし直してください。")
        written = 0
        for info in infos:
            name = _zip_member_name(info)
            target = _safe_zip_target(root, name)
            if target is None:
                continue
            if info.is_dir() or name.endswith("/"):
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target) or root, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_EXTRACTED_BYTES:
                        raise UpdateError(
                            "zip の展開後サイズが大きすぎます。ダウンロードし直してください。"
                        )
                    dst.write(chunk)
    return root


def _sha256_of_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def verify_downloaded_zip(zip_path: str, expected_size: int = 0,
                          expected_digest: str = "") -> None:
    """ダウンロードした zip が壊れていないか確かめる

    リリース情報の size が分かっている場合は一致を要求する。GitHub が
    アセットごとに公開する SHA-256 digest（"sha256:<64hex>"）が
    正しい形式で渡された場合は、ダウンロードしたファイルのハッシュと
    照合し、不一致なら必ず止める。digest が無い・形式が想定外の場合は
    ハッシュ照合をせず、サイズ照合と zip 検証にフォールバックする
    （digest の無い古いリリースからの更新を壊さないため）。
    あわせて zip として開けて中身があることも確認する
    （CRC の全件検査まではしない）。問題があれば UpdateError を投げる。
    """
    try:
        actual = os.path.getsize(zip_path)
    except OSError as e:
        raise UpdateError(f"ダウンロードしたファイルが見つかりません: {e}") from e
    if actual <= 0:
        raise UpdateError("ダウンロードしたファイルが空です。もう一度お試しください。")
    if expected_size and actual != expected_size:
        raise UpdateError(
            f"ダウンロードしたファイルのサイズが合いません"
            f"（{actual} バイト、想定 {expected_size} バイト）。"
            "通信が途中で切れた可能性があります。もう一度お試しください。"
        )
    m = _SHA256_DIGEST_RE.fullmatch(str(expected_digest or "").strip())
    if m:
        try:
            actual_digest = _sha256_of_file(zip_path)
        except OSError as e:
            raise UpdateError(f"ダウンロードしたファイルを読めません: {e}") from e
        if actual_digest != m.group(1).lower():
            raise UpdateError(
                "ダウンロードしたファイルのハッシュ（SHA-256）が"
                "リリース情報と合いません。通信が途中で切れたか、"
                "ファイルが差し替わった可能性があります。もう一度お試しください。"
            )
    try:
        with zipfile.ZipFile(zip_path) as zf:
            if not zf.infolist():
                raise UpdateError("zip の中身が空です。もう一度お試しください。")
    except zipfile.BadZipFile as e:
        raise UpdateError("ダウンロードしたファイルが zip として開けません。もう一度お試しください。") from e


def find_package_root(extract_dir: str):
    """展開先から nico_player.exe のあるフォルダを探す

    トップが `nico_player/` 1 フォルダならその中、直下に exe があるなら
    そのまま。念のため 2 階層下まで探す。見つからなければ None。
    """
    extract_dir = os.path.abspath(extract_dir)
    if os.path.isfile(os.path.join(extract_dir, APP_EXE_NAME)):
        return extract_dir
    try:
        entries = sorted(os.listdir(extract_dir))
    except OSError:
        return None
    for name in entries:
        if name == "__MACOSX" or name.startswith("."):
            continue
        sub = os.path.join(extract_dir, name)
        if not os.path.isdir(sub):
            continue
        if os.path.isfile(os.path.join(sub, APP_EXE_NAME)):
            return sub
        try:
            sub_entries = sorted(os.listdir(sub))
        except OSError:
            continue
        for name2 in sub_entries:
            sub2 = os.path.join(sub, name2)
            if os.path.isdir(sub2) and os.path.isfile(os.path.join(sub2, APP_EXE_NAME)):
                return sub2
    return None


def validate_package(root: str, kind: str = "full") -> list:
    """差し替えに必要なファイルが揃っているか調べ、足りないものを返す

    軽量更新 zip（kind="update"）には _internal や libmpv-2.dll が入らず、
    アプリ本体と文書だけなので、exe があることだけを確かめる。
    """
    files = (APP_EXE_NAME,) if kind == "update" else REQUIRED_FILES
    missing = []
    for f in files:
        path = os.path.join(root, f)
        # 0 バイトの exe / dll は壊れたパッケージとして扱う
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            missing.append(f)
    return missing


# ---------------------------------------------------------------------------
# どちらの zip を使うか（軽量更新 / フル版）
# ---------------------------------------------------------------------------

def _to_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def select_update_asset(release_info, local_runtime_compat) -> dict:
    """リリース情報と手元の土台世代から、使う zip を選ぶ

    軽量更新 zip（UPDATE_PACKAGE_NAME）は、リリース本文の
    <!-- runtime-compat: X --> と手元の runtime_compat.txt が一致するときだけ使う。
    マーカーが無い・値が違う・軽量 zip が添付されていないときは、
    安全側に倒してフル版（FULL_PACKAGE_NAME）を選ぶ。

    戻り値: {"kind": "update" | "full", "name", "url", "size", "digest",
             "runtime_compat"}（digest は GitHub の SHA-256。無ければ ""）
    """
    info = release_info if isinstance(release_info, dict) else {}
    local = str(local_runtime_compat or "").strip()
    marker = str(info.get("runtime_compat") or "").strip()
    update_url = str(info.get("update_zip_url") or "").strip()

    if update_url and local and marker and marker == local:
        return {
            "kind": "update",
            "name": str(info.get("update_zip_name") or UPDATE_PACKAGE_NAME),
            "url": update_url,
            "size": _to_int(info.get("update_zip_size")),
            "digest": str(info.get("update_zip_digest") or "").strip(),
            "runtime_compat": marker,
        }

    return {
        "kind": "full",
        "name": str(info.get("zip_name") or FULL_PACKAGE_NAME),
        "url": str(info.get("zip_url") or "").strip(),
        "size": _to_int(info.get("zip_size")),
        "digest": str(info.get("zip_digest") or "").strip(),
        "runtime_compat": marker,
    }


# ---------------------------------------------------------------------------
# 起動時の確認で、どう振る舞うかを決める
# ---------------------------------------------------------------------------

# 手動で「アップデートを確認」したとき（従来どおり確認ダイアログを出す）
STARTUP_ACTION_DIALOG = "dialog"
# exe 版で自動更新がオン: 確認ダイアログを出さず、そのまま更新して再起動する
STARTUP_ACTION_AUTO = "auto"
# ソース版・設定オフ・配布 zip なし: 右パネルの通知だけ出す
STARTUP_ACTION_NOTICE = "notice"


def startup_update_action(manual: bool, frozen: bool, auto_enabled: bool,
                          asset=None) -> str:
    """起動後（または手動の確認）で新しい版が見つかったときの振る舞いを決める

    - manual=True（手動の「アップデートを確認」）… 常に確認ダイアログ
    - exe 版（frozen）+ 設定「起動時に自動でアップデートする」オン +
      配布 zip の URL がある … 確認ダイアログなしで自動更新
    - ソース版 / 設定オフ / zip なし … 右パネルの通知だけ

    戻り値は STARTUP_ACTION_DIALOG / STARTUP_ACTION_AUTO / STARTUP_ACTION_NOTICE。
    GUI も Qt も使わないので、そのまま単体テストできる。
    """
    if manual:
        return STARTUP_ACTION_DIALOG
    if not frozen:
        return STARTUP_ACTION_NOTICE
    if not auto_enabled:
        return STARTUP_ACTION_NOTICE
    info = asset if isinstance(asset, dict) else {}
    if not str(info.get("url") or "").strip():
        return STARTUP_ACTION_NOTICE
    return STARTUP_ACTION_AUTO


_runtime_compat_warned = False


def installed_runtime_compat() -> str:
    """手元のアプリの土台世代（nico_api があればそちらに任せる）

    読めない場合は "" を返し、更新アセット選択は安全側（フル版 zip）に
    倒れる。なぜ軽量更新にならなかったか追えるよう、理由を一度だけ出す。
    """
    global _runtime_compat_warned
    try:
        import nico_api

        return nico_api.load_installed_runtime_compat()
    except Exception as e:
        if not _runtime_compat_warned:
            _runtime_compat_warned = True
            try:
                print(f"[update] 土台世代を読み取れませんでした"
                      f"（フル版zipで更新します）: {e}", flush=True)
            except Exception:
                pass
        return ""


def _read_compat_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            value = f.read().strip()
    except OSError:
        return ""
    return value if RUNTIME_COMPAT_VALUE_RE.fullmatch(value or "") else ""


def package_runtime_compat(root: str, fallback: str = "") -> str:
    """展開したパッケージが持つ runtime_compat.txt の値（無ければ fallback）

    更新後にこの値を手元の runtime_compat.txt へ書き写す。フル版 zip にも
    同梱されているので、土台が新しくなったときは自動でそちらに揃う。
    """
    return _read_compat_file(os.path.join(root, "runtime_compat.txt")) or (fallback or "").strip()


# ---------------------------------------------------------------------------
# ダウンロードと準備
# ---------------------------------------------------------------------------

def download_file(url: str, dest_path: str, progress=None, cancel=None,
                  timeout: int = 30, chunk_size: int = 64 * 1024) -> str:
    """zip を dest_path へダウンロードする

    progress(done_bytes, total_bytes) を都度呼ぶ（total が不明なら 0）。
    cancel に threading.Event を渡すと、途中で中止できる。
    """
    import requests

    headers = {"User-Agent": "nico-player"}
    token = (os.environ.get("NICO_PLAYER_GITHUB_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        with requests.get(url, headers=headers, stream=True, timeout=timeout,
                          allow_redirects=True) as res:
            res.raise_for_status()
            try:
                total = int(res.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            done = 0
            with open(dest_path, "wb") as f:
                for chunk in res.iter_content(chunk_size=chunk_size):
                    if cancel is not None and cancel.is_set():
                        raise UpdateCancelled("ダウンロードを中止しました。")
                    if not chunk:
                        continue
                    f.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        try:
                            progress(done, total)
                        except Exception:
                            pass
    except UpdateCancelled:
        raise
    except Exception as e:
        raise UpdateError(f"ダウンロードに失敗しました: {e}") from e
    return dest_path


def prepare_update(release: dict, work_dir=None, progress=None, cancel=None,
                   asset=None, local_runtime_compat=None) -> dict:
    """使う zip を選び、ダウンロード〜展開〜中身の確認までを行って結果を返す

    asset を渡さなければ release と手元の土台世代から
    select_update_asset() で選ぶ（軽量更新 zip があればそちら、
    土台が違う・マーカーが無いときはフル版）。

    戻り値: work_dir / zip_path / package_root / target_dir / pid /
            asset / runtime_compat（更新後に書き写す土台世代。空なら触らない）
    失敗したときは作った作業フォルダを片付けて UpdateError を投げる。
    """
    release = release if isinstance(release, dict) else {}
    if asset is None:
        if local_runtime_compat is None:
            local_runtime_compat = installed_runtime_compat()
        asset = select_update_asset(release, local_runtime_compat)
    kind = "update" if asset.get("kind") == "update" else "full"

    url = str(asset.get("url") or "")
    if not url:
        if kind == "update":
            raise UpdateError("軽量更新の zip が見つかりませんでした（リリースに添付されていません）。")
        raise UpdateError("配布用の zip が見つかりませんでした（リリースに添付されていません）。")

    created = work_dir is None
    if created:
        work_dir = tempfile.mkdtemp(prefix="nico_update_")
    default_name = UPDATE_PACKAGE_NAME if kind == "update" else FULL_PACKAGE_NAME
    zip_name = os.path.basename(str(asset.get("name") or default_name))
    zip_path = os.path.join(work_dir, zip_name or default_name)

    try:
        download_file(url, zip_path, progress=progress, cancel=cancel)
        if cancel is not None and cancel.is_set():
            raise UpdateCancelled("ダウンロードを中止しました。")
        verify_downloaded_zip(
            zip_path,
            _to_int(asset.get("size")),
            str(asset.get("digest") or ""),
        )
        pkg_dir = extract_zip(zip_path, os.path.join(work_dir, "pkg"))
        root = find_package_root(pkg_dir)
        if not root:
            raise UpdateError("zip の中に nico_player.exe が見つかりませんでした。")
        missing = validate_package(root, kind)
        if missing:
            raise UpdateError("zip の中身が足りません: " + ", ".join(missing))
        # 軽量 zip に runtime_compat.txt が無い場合はリリース本文のマーカーを使う
        runtime_compat = package_runtime_compat(
            root, asset.get("runtime_compat") if kind == "update" else ""
        )
    except Exception:
        if created:
            shutil.rmtree(work_dir, ignore_errors=True)
        raise

    return {
        "work_dir": work_dir,
        "zip_path": zip_path,
        "package_root": root,
        "target_dir": app_dir(),
        "pid": os.getpid(),
        "asset": asset,
        "runtime_compat": runtime_compat,
    }


# ---------------------------------------------------------------------------
# 差し替えヘルパー（PowerShell）
# ---------------------------------------------------------------------------

def _ps_quote(value: str) -> str:
    """PowerShell のシングルクォート文字列にする（' は '' に重ねる）"""
    return "'" + str(value).replace("'", "''") + "'"


def _find_powershell() -> str:
    """Windows PowerShell（powershell.exe）の場所を返す"""
    if os.name != "nt":
        return "powershell"
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(cand):
        return cand
    found = shutil.which("powershell")
    return found or cand


def build_update_script(target_dir: str, package_root: str, pid: int,
                        work_dir=None, log_path=None, version: str = "",
                        runtime_compat: str = "", replace_internal=None) -> str:
    """フォルダを差し替えて新しい exe を起動する PowerShell スクリプトを書き出す

    日本語を含むフォルダ名でも文字化けしないよう、スクリプトは UTF-8 (BOM 付き)で
    保存し、`powershell -File` から実行する。version を渡すと、更新成功後に
    installed_version.txt へその版を書き残す（次回起動時のバージョン表示用）。
    runtime_compat を渡すと runtime_compat.txt も書き換える。

    replace_internal は省略すると「パッケージに _internal が入っているか」で決まる。
    軽量更新 zip には _internal が入らないので、既存の _internal を退避・削除
    せずそのまま使う（コピーするのは zip に入っているファイルだけ）。
    """
    target_dir = os.path.abspath(target_dir)
    package_root = os.path.abspath(package_root)
    if replace_internal is None:
        replace_internal = os.path.isdir(os.path.join(package_root, "_internal"))
    if log_path is None:
        log_path = os.path.join(tempfile.gettempdir(), "nico_player_update.log")
    script_path = os.path.join(tempfile.gettempdir(), f"nico_player_update_{int(pid)}.ps1")

    preserve_files = ", ".join(_ps_quote(f) for f in PRESERVE_FILES)
    preserve_dirs = ", ".join(_ps_quote(os.path.join(target_dir, d)) for d in PRESERVE_DIRS)
    work_dir_line = _ps_quote(work_dir) if work_dir else "$null"
    version_line = _ps_quote(version) if version else "$null"
    compat_line = _ps_quote(runtime_compat) if runtime_compat else "$null"
    replace_line = "$true" if replace_internal else "$false"

    script = f"""# nico-player 自動アップデート用ヘルパー（アプリが自動生成）
# 本体の終了を待ってから、展開済みの新しいファイルでフォルダを差し替え、
# 新しい {APP_EXE_NAME} を起動する。ユーザーのデータは消さない。
$ErrorActionPreference = 'Stop'
$TargetDir     = {_ps_quote(target_dir)}
$SourceDir     = {_ps_quote(package_root)}
$WorkDir       = {work_dir_line}
$AppPid        = {int(pid)}
$LogPath       = {_ps_quote(log_path)}
$ExeName       = {_ps_quote(APP_EXE_NAME)}
$NewVersion    = {version_line}
$NewRuntimeCompat = {compat_line}
$ReplaceInternal  = {replace_line}
$PreserveFiles = @({preserve_files})
$PreserveDirs  = @({preserve_dirs})
$BackupDir     = Join-Path $TargetDir '_internal.old-update'

function Write-Log([string]$Message) {{
    try {{
        $line = '[{{0}}] {{1}}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    }} catch {{ }}
}}

function Start-App {{
    try {{
        $exe = Join-Path $TargetDir $ExeName
        if (Test-Path -LiteralPath $exe) {{
            $proc = Start-Process -FilePath $exe -WorkingDirectory $TargetDir -PassThru
            Write-Log "started $exe (pid=$($proc.Id))"
            return $proc
        }}
    }} catch {{
        Write-Log "failed to start app: $($_.Exception.Message)"
    }}
    return $null
}}

function Restore-Backup {{
    try {{
        if ($ReplaceInternal -and (Test-Path -LiteralPath $BackupDir)) {{
            $internalDir = Join-Path $TargetDir '_internal'
            if (Test-Path -LiteralPath $internalDir) {{
                Remove-Item -LiteralPath $internalDir -Recurse -Force -ErrorAction SilentlyContinue
            }}
            Move-Item -LiteralPath $BackupDir -Destination $internalDir -Force
            Write-Log 'restored _internal from backup'
        }}
        $exeBackup = Join-Path $TargetDir ($ExeName + '.old-update')
        if (Test-Path -LiteralPath $exeBackup) {{
            $exePath = Join-Path $TargetDir $ExeName
            if (Test-Path -LiteralPath $exePath) {{
                Remove-Item -LiteralPath $exePath -Force -ErrorAction SilentlyContinue
            }}
            Move-Item -LiteralPath $exeBackup -Destination $exePath -Force
            Write-Log 'restored exe from backup'
        }}
        $dllBackup = Join-Path $TargetDir 'libmpv-2.dll.old-update'
        if (Test-Path -LiteralPath $dllBackup) {{
            $dllPath = Join-Path $TargetDir 'libmpv-2.dll'
            if (Test-Path -LiteralPath $dllPath) {{
                Remove-Item -LiteralPath $dllPath -Force -ErrorAction SilentlyContinue
            }}
            Move-Item -LiteralPath $dllBackup -Destination $dllPath -Force
            Write-Log 'restored libmpv-2.dll from backup'
        }}
    }} catch {{
        Write-Log "restore failed: $($_.Exception.Message)"
    }}
}}

Write-Log '--- update helper start ---'
Write-Log "target=$TargetDir"
Write-Log "source=$SourceDir"
Write-Log "replace _internal=$ReplaceInternal"

try {{
    # 1) 本体が終わるまで待つ（最大 {WAIT_SECONDS} 秒）。終わらなければ強制終了する。
    $deadline = (Get-Date).AddSeconds({WAIT_SECONDS})
    while ((Get-Date) -lt $deadline) {{
        if (-not (Get-Process -Id $AppPid -ErrorAction SilentlyContinue)) {{ break }}
        Start-Sleep -Milliseconds 300
    }}
    if (Get-Process -Id $AppPid -ErrorAction SilentlyContinue) {{
        Write-Log 'app is still running; stopping it'
        Stop-Process -Id $AppPid -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
    }}
    Write-Log 'app stopped'

    # 2) 旧 _internal と exe を退避（コピーに失敗したら元に戻せるように）
    #    軽量更新（$ReplaceInternal = $false）のときは _internal に触らない。
    $internalDir = Join-Path $TargetDir '_internal'
    if ($ReplaceInternal -and (Test-Path -LiteralPath $internalDir)) {{
        if (Test-Path -LiteralPath $BackupDir) {{
            Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
        }}
        Move-Item -LiteralPath $internalDir -Destination $BackupDir -Force
        Write-Log 'old _internal moved to _internal.old-update'
    }}
    $exePath = Join-Path $TargetDir $ExeName
    $exeBackup = Join-Path $TargetDir ($ExeName + '.old-update')
    if (Test-Path -LiteralPath $exePath) {{
        if (Test-Path -LiteralPath $exeBackup) {{
            Remove-Item -LiteralPath $exeBackup -Force -ErrorAction SilentlyContinue
        }}
        Move-Item -LiteralPath $exePath -Destination $exeBackup -Force
        Write-Log 'old exe moved to nico_player.exe.old-update'
    }}
    # libmpv-2.dll も退避しておく（失敗時に旧 exe + 新 dll の混成にしないため。
    # 軽量更新 zip には dll が入らないので、フル版のときだけ退避する）
    $dllPath = Join-Path $TargetDir 'libmpv-2.dll'
    $dllBackup = Join-Path $TargetDir 'libmpv-2.dll.old-update'
    if ($ReplaceInternal -and (Test-Path -LiteralPath $dllPath)) {{
        if (Test-Path -LiteralPath $dllBackup) {{
            Remove-Item -LiteralPath $dllBackup -Force -ErrorAction SilentlyContinue
        }}
        Move-Item -LiteralPath $dllPath -Destination $dllBackup -Force
        Write-Log 'old libmpv-2.dll moved to libmpv-2.dll.old-update'
    }}

    # 3) 新しいファイルを上書きコピー（クッキー・設定・プロファイル・保存先は除外）
    $robocopyArgs = @(
        $SourceDir, $TargetDir,
        '/E', '/IS', '/IT', '/R:3', '/W:1', '/NFL', '/NDL', '/NJH', '/NJS', '/NP'
    )
    foreach ($f in $PreserveFiles) {{ $robocopyArgs += @('/XF', $f) }}
    foreach ($d in $PreserveDirs) {{ $robocopyArgs += @('/XD', $d) }}
    & robocopy @robocopyArgs | Out-Null
    $rc = $LASTEXITCODE
    Write-Log "robocopy exit=$rc"
    if ($null -eq $rc) {{ throw 'robocopy not found' }}
    if ($rc -ge 8) {{ throw "robocopy failed (exit $rc)" }}

    # 4) 差し替え結果を確認する（0 バイトの exe は壊れたものとして扱う）
    $newExe = Join-Path $TargetDir $ExeName
    if (-not (Test-Path -LiteralPath $newExe)) {{
        throw "$ExeName not found after copy"
    }}
    if ((Get-Item -LiteralPath $newExe).Length -le 0) {{
        throw "$ExeName is empty after copy"
    }}

    # 5) 新版を起動して、すぐ落ちないことを確かめてからバックアップを片付ける。
    #    起動直後に終了したら失敗として扱い、catch 側で旧版へ戻す。
    #    （ユーザーが数秒で閉じた場合も戻ってしまうが、壊れた更新で
    #      戻れなくなるよりは安全側に倒す）
    $proc = Start-App
    if ($null -eq $proc) {{ throw 'failed to start new version' }}
    $aliveDeadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $aliveDeadline) {{
        if ($proc.HasExited) {{ throw "new version exited immediately (code $($proc.ExitCode))" }}
        Start-Sleep -Milliseconds 300
        $proc.Refresh()
    }}
    if ($proc.HasExited) {{ throw "new version exited immediately (code $($proc.ExitCode))" }}
    Write-Log 'new version is running; removing backups'
    if (Test-Path -LiteralPath $BackupDir) {{
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }}
    if (Test-Path -LiteralPath $exeBackup) {{
        Remove-Item -LiteralPath $exeBackup -Force -ErrorAction SilentlyContinue
    }}
    if (Test-Path -LiteralPath $dllBackup) {{
        Remove-Item -LiteralPath $dllBackup -Force -ErrorAction SilentlyContinue
    }}
    if ($NewVersion) {{
        try {{
            Set-Content -LiteralPath (Join-Path $TargetDir 'installed_version.txt') -Value $NewVersion -Encoding ASCII
            Write-Log "wrote installed_version.txt ($NewVersion)"
        }} catch {{
            Write-Log "version file failed: $($_.Exception.Message)"
        }}
    }}
    if ($NewRuntimeCompat) {{
        try {{
            Set-Content -LiteralPath (Join-Path $TargetDir 'runtime_compat.txt') -Value $NewRuntimeCompat -Encoding ASCII
            Write-Log "wrote runtime_compat.txt ($NewRuntimeCompat)"
        }} catch {{
            Write-Log "runtime compat file failed: $($_.Exception.Message)"
        }}
    }}
    Write-Log 'update completed'
}} catch {{
    Write-Log "update failed: $($_.Exception.Message)"
    Restore-Backup
    try {{
        # コンソールを出さずに動いているので、失敗だけは画面で知らせる
        $ws = New-Object -ComObject WScript.Shell
        $ws.Popup("アップデートに失敗しました。`n$($_.Exception.Message)`n`nログ: $LogPath", 20, 'nico-player アップデート', 48) | Out-Null
    }} catch {{ }}
    $null = Start-App
}} finally {{
    Start-Sleep -Seconds 1
    if ($WorkDir) {{
        try {{ Remove-Item -LiteralPath $WorkDir -Recurse -Force }} catch {{ }}
    }}
    try {{ Remove-Item -LiteralPath $PSCommandPath -Force }} catch {{ }}
}}
"""
    # PS 5.1 は BOM が無いと UTF-8 の日本語を ANSI として読んでしまう
    with open(script_path, "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(script)
    return script_path


def launch_update_helper(script_path: str):
    """差し替えスクリプトを別プロセスで起動する（本アプリはこのあと終了する）"""
    if os.name != "nt":
        raise UpdateError("自動アップデートは Windows 版でのみ使えます。")
    powershell = _find_powershell()
    cmd = [
        powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
        "-WindowStyle", "Hidden", "-File", script_path,
    ]
    try:
        return subprocess.Popen(
            cmd,
            creationflags=CREATE_NO_WINDOW,
            cwd=tempfile.gettempdir(),
            close_fds=True,
        )
    except Exception as e:
        raise UpdateError(f"更新プログラムを起動できませんでした: {e}") from e


def apply_update(release: dict, progress=None, cancel=None,
                 asset=None, local_runtime_compat=None) -> dict:
    """ダウンロード〜ヘルパー起動までを通しで行う（呼び出し側はこのあと終了する）"""
    info = prepare_update(
        release, progress=progress, cancel=cancel,
        asset=asset, local_runtime_compat=local_runtime_compat,
    )
    try:
        script = build_update_script(
            info["target_dir"], info["package_root"], info["pid"],
            work_dir=info["work_dir"], version=str(release.get("version") or ""),
            runtime_compat=info.get("runtime_compat") or "",
        )
        proc = launch_update_helper(script)
    except Exception:
        shutil.rmtree(info["work_dir"], ignore_errors=True)
        raise
    info["script_path"] = script
    info["process"] = proc
    return info
