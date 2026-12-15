"""用 .venv 的 64 位 Python 在 Windows 上构建 Glass 便携包。"""
import hashlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

from crispframe import __version__

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
NAME = "CrispFrame-Glass"
ZIP = BUILD / f"{NAME}-{__version__}-win64.zip"


def _embed(runtime: Path) -> None:
    ver = ".".join(map(str, sys.version_info[:3]))
    archive = BUILD / f"python-{ver}-embed-amd64.zip"
    if not archive.exists():
        url = f"https://www.python.org/ftp/python/{ver}/{archive.name}"
        download = runtime.parent / archive.name
        urllib.request.urlretrieve(url, download)
        with zipfile.ZipFile(download) as zf:
            if zf.testzip():
                raise ValueError("嵌入式 Python 下载损坏")
        download.rename(archive)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(runtime)
    stem = f"python{sys.version_info.major}{sys.version_info.minor}"
    pth = runtime / f"{stem}._pth"
    if not pth.is_file() or not (runtime / f"{stem}.zip").is_file():
        raise ValueError("嵌入式 Python 版本不匹配")
    pth.write_text(f"{stem}.zip\n.\nLib\\site-packages\napp\nimport site\n", encoding="ascii")


def _launcher(work: Path, stage: Path) -> None:
    # 不读取 launcher 下可能过期的 exe、obj、res。
    src = ROOT / "launcher"
    if (src / "crispframe.ico").read_bytes() != (ROOT / "crispframe/appicon.ico").read_bytes():
        raise ValueError("启动器与 Qt 图标不一致")
    for name in ("build_launcher.bat", "launcher.c", "app.rc", "crispframe.ico"):
        shutil.copy2(src / name, work / name)
    subprocess.run(["cmd.exe", "/d", "/c", "build_launcher.bat"], cwd=work, check=True)
    shutil.copy2(work / "CrispFrame.exe", stage / "CrispFrame.exe")


def _assemble(stage: Path) -> None:
    runtime = stage / "runtime"
    _embed(runtime)
    for name in ("PySide6", "shiboken6"):
        shutil.copytree(Path(sys.prefix) / "Lib/site-packages" / name,
                        runtime / "Lib/site-packages" / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "*.log"))
    app = runtime / "app"
    (app / "crispframe").mkdir(parents=True)
    for name in ("gui.py", "archive_page.py"):
        shutil.copy2(ROOT / name, app / name)
    for source in [*(ROOT / "crispframe").glob("*.py"), ROOT / "crispframe/appicon.ico"]:
        shutil.copy2(source, app / "crispframe" / source.name)
    from crispframe.ffutils import ffmpeg, ffprobe
    (stage / "ffmpeg").mkdir()
    for name, locate in (("ffmpeg.exe", ffmpeg), ("ffprobe.exe", ffprobe)):
        cached = BUILD / "ffmpeg_bundle" / name
        shutil.copy2(cached if cached.is_file() else locate(), stage / "ffmpeg" / name)
    shutil.copy2(ROOT / "DIST_README.md", stage / "使用说明.md")
    subprocess.run([str(runtime / "python.exe"), "-I", "-B", "-c",
                    "import archive_page, gui, crispframe.glass, crispframe.api_server; "
                    f"assert crispframe.__version__ == {__version__!r}"], cwd=stage, check=True)


def main() -> None:
    if sys.platform != "win32" or sys.maxsize <= 2**32 or Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        raise SystemExit(r"请用 .\.venv\Scripts\python.exe make_dist.py（Windows x64）")
    if tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] != __version__:
        raise SystemExit("pyproject.toml 与应用版本不一致")
    BUILD.mkdir(exist_ok=True)
    if ZIP.exists():
        raise SystemExit(f"已有同名包，请先移走再构建：{ZIP}")
    with tempfile.TemporaryDirectory(prefix="glass-", dir=BUILD) as folder:
        work = Path(folder)
        stage = work / NAME
        stage.mkdir()
        _launcher(work, stage)
        _assemble(stage)
        output = work / ZIP.name
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    zf.write(path, path.relative_to(work))
        with zipfile.ZipFile(output) as zf:
            if bad := zf.testzip():
                raise ValueError(f"ZIP 校验失败：{bad}")
        with output.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        output.rename(ZIP)  # Windows 同名拒绝覆盖，完整校验后再发布。
        print(f"{ZIP}\nSHA-256 {digest}")


if __name__ == "__main__":
    main()
