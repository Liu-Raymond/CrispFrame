"""CLI 输出目录 / 文件名端到端测试（真 ffmpeg 小文件 + 编码后自动验证）。

覆盖：--output-dir / --name、-o 的目录与扩展名语义、--container 认扩展名、
各类拒绝分支（源片保护 / 模板错误 / 扩展名与容器不一致 / 参数互斥）、
不覆盖已有成品与 --force。
运行：.venv/Scripts/python.exe -I -X utf8 tests/test_output_cli.py
"""
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crispframe.ffutils import ffmpeg

PY = sys.executable

fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}", flush=True)
    if not cond:
        fails.append(name)


def cli(*args) -> tuple[int, str]:
    """跑一次 CLI（源码布局：cwd=仓库根，-m crispframe）。"""
    r = subprocess.run([PY, "-X", "utf8", "-m", "crispframe", *map(str, args)],
                       cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return r.returncode, r.stdout + r.stderr


def make_src(path: Path, dur: float = 2) -> None:
    subprocess.run(
        [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size=320x240:rate=24:duration={dur}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(path)], check=True)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="cf_cli_") as td_s:
        td = Path(td_s)
        src_dir = td / "in" / "第 1 季"
        src_dir.mkdir(parents=True)
        src = src_dir / "demo.mkv"
        make_src(src)
        src_hash = sha(src)
        default_out = src.with_name("demo.cf.archive-crf30.mkv")

        def run(name, *args, rc=0, has=(), has_not=()):
            code, out = cli(*args)
            ok = code == rc and all(h in out for h in has) and not any(h in out for h in has_not)
            check(name, ok)
            if not ok:
                print("   --- 实际 rc=%d ---\n%s" % (code, out[-600:]))
            return out

        # ---- 默认行为不变 ----
        run("C1 默认：源片目录 *.cf.archive-crf30.mkv（回归）", src,
            has=("→ matroska", f"输出: {default_out}", "验证全部通过"))
        check("C1 成品落盘", default_out.exists())

        # ---- 新参数 ----
        out1 = td / "归档" / "新建" / "多级"
        run("C2 --output-dir（多级不存在自动建）+ --name {parent}", src,
            "--output-dir", out1, "--name", "{parent} - {name}",
            has=(f"输出: {out1}\\第 1 季 - demo.mkv", "验证全部通过"))
        check("C2 成品按模板落盘", (out1 / "第 1 季 - demo.mkv").exists())

        out2 = td / "out2"
        run("C3 只换目录，文件名照默认", src, "--output-dir", out2,
            has=(f"输出: {out2}\\demo.cf.archive-crf30.mkv"))
        check("C3 成品落盘", (out2 / "demo.cf.archive-crf30.mkv").exists())

        run("C4 相对 --output-dir 按当前目录解析（CLI 语义）", src,
            "--output-dir", "tmp/cf_cli_rel", rc=0, has=("验证全部通过"))
        check("C4 相对目录成品", (ROOT / "tmp" / "cf_cli_rel" / "demo.cf.archive-crf30.mkv").exists())

        # ---- -o ----
        out3 = td / "out3"                         # 尚不存在、无扩展名 → 当目录
        run("C5 -o 尚不存在的无扩展名路径 = 目录", src, "-o", out3,
            has=(f"输出: {out3}\\demo.cf.archive-crf30.mkv"))
        check("C5 目录被创建并落盘", (out3 / "demo.cf.archive-crf30.mkv").exists())

        x = td / "out4" / "x.mp4"                  # 未给 --container：按扩展名选容器
        run("C6 -o x.mp4 未给 --container → 按扩展名选 mp4", src, "-o", x,
            has=("→ mp4，", f"输出: {x}"))
        check("C6 mp4 成品落盘", x.exists())

        run("C7 -o x.mkv 与 --container mp4 不一致 → 拒绝", src, "-o", td / "y.mkv",
            "--container", "mp4", rc=2, has=("不一致",))
        run("C8 -o x.webm（SVT-AV1 不兼容的扩展名）→ 拒绝", src, "-o", td / "y.webm",
            rc=2, has=("对不上可用容器", ".mp4"))
        run("C9 -o 与 --output-dir / --name 互斥", src, "-o", td / "y.mkv", "--name", "{name}",
            rc=2, has=("不能与",))
        (td / "plainfile").write_bytes(b"")
        run("C10 -o 指向已存在的无扩展名文件 → 拒绝", src, "-o", td / "plainfile",
            rc=2, has=("没有扩展名",))

        # ---- --container 认扩展名 ----
        out5 = td / "out5"
        run("C11 --container .mp4（扩展名 = 容器键）", src, "--container", ".mp4",
            "--output-dir", out5, has=("→ mp4，", "验证全部通过"))
        check("C11 mp4 成品", (out5 / "demo.cf.archive-crf30.mp4").exists())

        # ---- 拒绝分支 ----
        before = sha(src)
        run("C12 {name} + 同目录同扩展名 = 源片 → 拒绝（--force 也不行）", src,
            "--name", "{name}", "--container", "matroska", "--force",
            rc=2, has=("输出路径与源文件相同",))
        check("C12 源片原封不动", sha(src) == src_hash)
        run("C13 模板含未知占位符", src, "--name", "{nam}", rc=2, has=("未知占位符",))
        run("C14 保留设备名", src, "--name", "con", "--output-dir", td / "out9",
            rc=2, has=("保留设备名",))
        run("C15 模板大括号不成对", src, "--name", "{name", rc=2, has=("不成对",))

        # ---- 不覆盖已有成品 / --force ----
        run("C16 已有成品不覆盖", src, "--output-dir", out2, rc=2,
            has=("输出已存在", "--force 覆盖"))
        run("C17 已有成品 + --force 重编", src, "--output-dir", out2, "--force",
            has=("验证全部通过"))
        run("C18 -o 目录 + 已有成品 → 不覆盖", src, "-o", out3, rc=2, has=("输出已存在",))
        run("C19 -o 目录 + 已有成品 + --force", src, "-o", out3, "--force",
            has=("验证全部通过"))

        # ---- C22 输出到不可达的网络路径：rc=2 + 人话，不裸露回溯（Reviewer R2-M1） ----
        # 不真连网络（一次系统超时要 5~40 秒）：把死路径上的系统调用换成 WinError 64
        # 「指定的网络名不再可用」。进程内调用 main()：真漏出系统错误测试会直接崩。
        # 注意 3.13.15 的 os.path.exists/isdir/lexists 是 C 内置（nt._path_*），不经
        # os.stat——只替换 os.stat 拦不住它们，必须逐个换掉
        import contextlib
        import io
        import os
        from crispframe import cli as cli_mod

        dead_host = r"\\192.0.2.1"
        probes = []                     # 死路径上的每一次系统调用（修前每条都是真探网络）

        def dead(p):
            return isinstance(p, (str, Path)) and str(p).lower().startswith(dead_host)

        patched = []

        def guard(mod, name):
            real = getattr(mod, name)

            def wrapper(*a, **k):
                if any(dead(p) for p in a):
                    probes.append(name)
                    raise OSError(64, "指定的网络名不再可用")
                return real(*a, **k)
            patched.append((mod, name, real))
            setattr(mod, name, wrapper)

        for mod, name in ((os, "stat"), (os, "lstat"), (os, "scandir"), (os, "listdir"),
                          (os.path, "exists"), (os.path, "isdir"), (os.path, "lexists"),
                          (os.path, "isfile"), (os.path, "samefile"), (os.path, "realpath"),
                          (Path, "exists"), (Path, "is_dir"), (Path, "resolve")):
            guard(mod, name)
        buf = io.StringIO()
        seen = []                      # 断言挪到 with 外面做：check() 的输出不能被重定向吞掉
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                for label, extra in (("--output-dir", ["--output-dir", dead_host + r"\out"]),
                                     ("-o 无扩展名目录", ["-o", dead_host + r"\out"]),
                                     ("-o 完整文件路径", ["-o", dead_host + r"\out\x.mkv"])):
                    rc = cli_mod.main([str(src), *extra])
                    seen.append((label, rc, buf.getvalue()))
                    buf.seek(0)
                    buf.truncate()
        finally:
            for mod, name, real in reversed(patched):
                setattr(mod, name, real)
        for label, rc, text in seen:
            ok = (rc == 2 and "错误:" in text and "输出目录" in text
                  and "Traceback" not in text)
            check(f"C22 不可达的网络输出路径（{label}）→ rc=2 人话、无回溯", ok)
            if not ok:
                print("   --- 实际 rc=%d ---\n%s" % (rc, text[-600:]))
        # 输出目录先探一次、不可达就地收手：真机上每次系统调用都是一个超时（5~30 秒），
        # 逐个探要等 70~160 秒才报错。两个不同的目录各探一次 + 余量
        check(f"C22 死路径上只探了 {len(probes)} 次 {probes}（≤ 3）就收手", len(probes) <= 3)

        check("C20 源片自始至终未被改动", sha(src) == src_hash)
        check("C21 源片目录只多出默认成品，没有别的产物",
              sorted(p.name for p in src_dir.iterdir())
              == ["demo.cf.archive-crf30.mkv", "demo.mkv"])

    shutil.rmtree(ROOT / "tmp" / "cf_cli_rel", ignore_errors=True)   # C4 的相对目录产物

    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
