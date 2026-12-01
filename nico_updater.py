"""nico-player の自己アップデート処理（GUI に依存しない部分）

exe 版で起動しているとき、GitHub Releases の zip をダウンロード・展開し、
本体が終了してからフォルダの中身を差し替えて新しい exe を起動する
PowerShell ヘルパーを生成する。

Qt を import しないので、GUI なしでそのまま単体テストできる。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

APP_EXE_NAME = "nico_player.exe"

# 新しいファイルと一緒に必ず残すもの（ユーザーのデータ）
REQUIRED_FILES = (APP_EXE_NAME, "libmpv-2.dll")
PRESERVE_FILES = ("nico_cookies.txt", "nico_config.json")
PRESERVE_DIRS = ("web_profile", "downloads")

# 本体の終了を待つ上限（秒）。これを過ぎたら強制終了して差し替える。
WAIT_SECONDS = 30

CREATE_NO_WINDOW = 0x08000000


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


def extract_zip(zip_path: str, dest_dir: str) -> str:
    """zip を dest_dir へ展開して dest_dir を返す

    フォルダの外へ書き出すような危険なパス（../ や絶対パス）は無視する。
    """
    os.makedirs(dest_dir, exist_ok=True)
    root = os.path.abspath(dest_dir)
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            name = _zip_member_name(info)
            safe = os.path.normpath(name.replace("\\", "/")).lstrip("/")
            if not safe or safe == "." or safe.startswith(".."):
                continue
            target = os.path.join(root, safe)
            if info.is_dir() or name.endswith("/"):
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target) or root, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
    return root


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


def validate_package(root: str) -> list:
    """差し替えに必要なファイルが揃っているか調べ、足りないものを返す"""
    return [f for f in REQUIRED_FILES if not os.path.isfile(os.path.join(root, f))]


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


def prepare_update(release: dict, work_dir=None, progress=None, cancel=None) -> dict:
    """zip のダウンロード〜展開〜中身の確認までを行い、結果を返す

    戻り値: work_dir / zip_path / package_root / target_dir / pid
    失敗したときは作った作業フォルダを片付けて UpdateError を投げる。
    """
    url = (release or {}).get("zip_url") or ""
    if not url:
        raise UpdateError("配布用の zip が見つかりませんでした（リリースに添付されていないみたい）。")

    created = work_dir is None
    if created:
        work_dir = tempfile.mkdtemp(prefix="nico_update_")
    zip_name = os.path.basename(str(release.get("zip_name") or "nico_player-windows-x64.zip"))
    zip_path = os.path.join(work_dir, zip_name or "nico_player-windows-x64.zip")

    try:
        download_file(url, zip_path, progress=progress, cancel=cancel)
        if cancel is not None and cancel.is_set():
            raise UpdateCancelled("ダウンロードを中止しました。")
        pkg_dir = extract_zip(zip_path, os.path.join(work_dir, "pkg"))
        root = find_package_root(pkg_dir)
        if not root:
            raise UpdateError("zip の中に nico_player.exe が見つかりませんでした。")
        missing = validate_package(root)
        if missing:
            raise UpdateError("zip の中身が足りません: " + ", ".join(missing))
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
                        work_dir=None, log_path=None, version: str = "") -> str:
    """フォルダを差し替えて新しい exe を起動する PowerShell スクリプトを書き出す

    日本語を含むフォルダ名でも文字化けしないよう、スクリプトは UTF-8 (BOM 付き)で
    保存し、`powershell -File` から実行する。version を渡すと、更新成功後に
    installed_version.txt へその版を書き残す（次回起動時のバージョン表示用）。
    """
    target_dir = os.path.abspath(target_dir)
    package_root = os.path.abspath(package_root)
    if log_path is None:
        log_path = os.path.join(tempfile.gettempdir(), "nico_player_update.log")
    script_path = os.path.join(tempfile.gettempdir(), f"nico_player_update_{int(pid)}.ps1")

    preserve_files = ", ".join(_ps_quote(f) for f in PRESERVE_FILES)
    preserve_dirs = ", ".join(_ps_quote(os.path.join(target_dir, d)) for d in PRESERVE_DIRS)
    work_dir_line = _ps_quote(work_dir) if work_dir else "$null"
    version_line = _ps_quote(version) if version else "$null"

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
            Start-Process -FilePath $exe -WorkingDirectory $TargetDir | Out-Null
            Write-Log "started $exe"
        }}
    }} catch {{
        Write-Log "failed to start app: $($_.Exception.Message)"
    }}
}}

function Restore-Backup {{
    try {{
        if (Test-Path -LiteralPath $BackupDir) {{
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
    }} catch {{
        Write-Log "restore failed: $($_.Exception.Message)"
    }}
}}

Write-Log '--- update helper start ---'
Write-Log "target=$TargetDir"
Write-Log "source=$SourceDir"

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
    $internalDir = Join-Path $TargetDir '_internal'
    if (Test-Path -LiteralPath $internalDir) {{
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

    # 4) 差し替え結果を確認して、古いバックアップを片付ける
    if (-not (Test-Path -LiteralPath (Join-Path $TargetDir $ExeName))) {{
        throw "$ExeName not found after copy"
    }}
    if (Test-Path -LiteralPath $BackupDir) {{
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
    }}
    if (Test-Path -LiteralPath $exeBackup) {{
        Remove-Item -LiteralPath $exeBackup -Force -ErrorAction SilentlyContinue
    }}
    if ($NewVersion) {{
        try {{
            Set-Content -LiteralPath (Join-Path $TargetDir 'installed_version.txt') -Value $NewVersion -Encoding ASCII
            Write-Log "wrote installed_version.txt ($NewVersion)"
        }} catch {{
            Write-Log "version file failed: $($_.Exception.Message)"
        }}
    }}
    Write-Log 'update completed'
    Start-App
}} catch {{
    Write-Log "update failed: $($_.Exception.Message)"
    Restore-Backup
    try {{
        # コンソールを出さずに動いているので、失敗だけは画面で知らせる
        $ws = New-Object -ComObject WScript.Shell
        $ws.Popup("アップデートに失敗しました。`n$($_.Exception.Message)`n`nログ: $LogPath", 20, 'nico-player アップデート', 48) | Out-Null
    }} catch {{ }}
    Start-App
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


def apply_update(release: dict, progress=None, cancel=None) -> dict:
    """ダウンロード〜ヘルパー起動までを通しで行う（呼び出し側はこのあと終了する）"""
    info = prepare_update(release, progress=progress, cancel=cancel)
    try:
        script = build_update_script(
            info["target_dir"], info["package_root"], info["pid"],
            work_dir=info["work_dir"], version=str(release.get("version") or ""),
        )
        proc = launch_update_helper(script)
    except Exception:
        shutil.rmtree(info["work_dir"], ignore_errors=True)
        raise
    info["script_path"] = script
    info["process"] = proc
    return info
