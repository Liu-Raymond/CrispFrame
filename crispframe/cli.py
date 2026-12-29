"""CrispFrame 命令行入口（存档压缩工具）。

用法：
  python -m crispframe input.mkv                        # 存档：SVT-AV1 crf30/preset4 → MKV
  python -m crispframe input.mkv --crf 27 --container mp4
  python -m crispframe input.mkv --affinity p           # 只用大核（或 e/0,2,4-7）
  python -m crispframe 源.mp4 --verify-only 成品.mkv     # 只验证已有成品

输出位置与文件名（默认 = 源片所在目录 *.cf.archive-crfN.<容器扩展名>）：
  python -m crispframe input.mkv --output-dir E:\档案          # 换目录，文件名照默认
  python -m crispframe input.mkv --name "{parent} - {name}"    # 文件名模板（不含扩展名）
  python -m crispframe input.mkv -o E:\档案\成片.mkv            # 完整路径
  占位符：{name} 源文件名 / {crf} 画质 / {parent} 源片所在文件夹名

分段存档：长片按 600s 切段逐段直编；Ctrl-C 或中途退出会保留已完成分片，
重新运行同一命令自动从断点续跑；--restart 清除分片从头再来。
分片始终落在源片目录，与输出位置无关——换了输出目录也能接着上次的分片续跑。
"""
import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import affinity
from .ffutils import probe
from .codec import (available_containers, container_key_for, CodecSettings,
                    VIDEO_CONTAINERS)
from .output import (DEFAULT_NAME, OutputError, OutputSpec, check_output_dir,
                     ensure_output_dir, guard_source, plan_output)
from .pipeline import PassthroughCanceled
from .archive_job import parts_dir, run_segmented
from .stage_log import StageLog
from .verify import human_size, verify_output


def archive_pix_fmt_probe(src: Path):
    from .codec import archive_pix_fmt
    from .verify import probe_stream_meta
    return archive_pix_fmt(probe_stream_meta(src)["pix_fmt"])


def _parse_affinity(spec: str):
    """解析 --affinity：返回逻辑处理器列表；"auto" 返回 None（不干预）；
    解析失败返回哨兵 "bad"。"""
    s = (spec or "auto").strip().lower()
    if not s or s == "auto":
        return None
    try:
        p_set, e_set = affinity.topology()
    except Exception as e:  # noqa: BLE001
        print(f"错误: 本机 CPU 拓扑读取失败（{e}），--affinity 不可用", file=sys.stderr)
        return "bad"
    all_cpus = sorted(set(p_set) | set(e_set))
    if s == "all":
        return all_cpus
    if s == "p":
        if not p_set:
            print("提示: 本机无大核（非混合架构），--affinity p 不生效", file=sys.stderr)
        return p_set
    if s == "e":
        if not e_set:
            print("提示: 本机无小核（非混合架构），--affinity e 不生效", file=sys.stderr)
        return e_set
    ids: list[int] = []
    try:
        for token in s.split(","):
            token = token.strip()
            if "-" in token:
                a, b = token.split("-")
                ids.extend(range(int(a), int(b) + 1))
            else:
                ids.append(int(token))
    except ValueError:
        print(f"错误: 无法解析 --affinity {spec!r}（支持 auto/all/p/e/"
              f"逗号编号如 0,2,4-7）", file=sys.stderr)
        return "bad"
    ids = sorted(set(ids))
    bad = [i for i in ids if i not in all_cpus]
    if bad or not ids:
        print(f"错误: --affinity {spec!r} 中的逻辑处理器不存在"
              f"（本机: {','.join(map(str, all_cpus))}）", file=sys.stderr)
        return "bad"
    return ids


def _bad(msg: str) -> int:
    print(f"错误: {msg}", file=sys.stderr)
    return 2


def _abs(p: Path) -> Path:
    """绝对化路径；解析不了（断网的 UNC 上 resolve() 会抛系统错误）就退回纯词法。"""
    try:
        return p.resolve()
    except OSError:
        return Path(os.path.abspath(p))


def _probe_output_dir(d) -> None:
    """输出目录先单独探一次，不可达就地报错（与 GUI / API 同一做法）。

    不可达的网络路径上每一次系统调用都要等到系统超时（实测一次 5~30 秒），而
    后面的预检还会再探好几次——实测要等 70~160 秒才报错。这里只探不建：建目录
    仍由后面的预检负责。"""
    check_output_dir(OutputSpec(dir=os.path.abspath(os.fspath(d))))


def _explicit_target(o: Path, src: Path, cs: CodecSettings, usable, *,
                     explicit_container: bool, force: bool = False) -> Path:
    """-o/--output 的落点（可能就地改写 cs.container）。

    - 目录（已存在，或尚不存在且没有扩展名）= 输出到该目录、文件名按默认规则
    - 文件路径：扩展名须是可用容器扩展名。未给 --container 时按扩展名选容器；
      显式给了且与扩展名不一致 → 报错（不悄悄换容器：字幕策略/分片扩展名都跟着容器走）
    "无扩展名"一律当目录：ffmpeg 写不出无扩展名的文件（猜不出封装格式），
    而想输出到新建目录的人很常见。
    这里的盘上判断一律用 os.path.exists/isdir：Path 版在不可达的网络路径上会抛
    系统错误，裸露给用户就是一段回溯——当成"不存在"往下走，由 plan_output 报人话"""
    _probe_output_dir(o.parent)           # 落点的上级目录先探一次（不可达就地报错）
    if not o.suffix:
        if os.path.exists(o) and not os.path.isdir(o):
            raise OutputError(f"输出路径没有扩展名、无法确定容器：{o}（请用容器扩展名，"
                              f"如 {cs.ext()}）")
        return plan_output(src, cs.crf, cs.ext(), OutputSpec(dir=str(_abs(o)), name=cs.output_template()),
                           force=force)
    if os.path.isdir(o):                  # 以 .mkv 之类结尾的已有目录：按目录对待
        return plan_output(src, cs.crf, cs.ext(), OutputSpec(dir=str(_abs(o)), name=cs.output_template()),
                           force=force)
    key = container_key_for(o.suffix.lower())
    if key is None or key not in usable:
        exts = "、".join(sorted(VIDEO_CONTAINERS[k]["ext"] for k in usable))
        raise OutputError(f"输出扩展名 {o.suffix} 对不上可用容器：{o.name}"
                          f"（可用：{exts}；扩展名须与容器一致）")
    if key != cs.container:
        if explicit_container:
            raise OutputError(f"输出扩展名 {o.suffix} 与 --container {cs.container} "
                              f"不一致：{o.name}")
        cs.container = key
    guard_source(src, o)
    ensure_output_dir(o)
    return o


def main(argv=None) -> int:
    # GBK 控制台下日志符号（▶/✓/⚠）会让 print 直接崩——降级为 ? 而非退出
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, OSError):
            pass
    from .logs import run_log, setup_logging
    setup_logging()                 # GUI --cli 透传时已配置：复用同一会话文件
    run_log().info("CLI 启动：%s", " ".join(argv) if argv else " ".join(sys.argv[1:]))
    _cont_list = "、".join(sorted(available_containers("svtav1")))
    ap = argparse.ArgumentParser(
        prog="crispframe",
        description="开源视频归档压缩工具：SVT-AV1 分段直编（全流保留、色彩/时基跟随源、"
                    "断点续跑），编码后自动三项验证（体积/元数据/全量解码查错）")
    ap.add_argument("input", type=Path, nargs="?", default=None,
                    help="输入视频；--verify-only 时可选作对照源")
    ap.add_argument("-o", "--output", type=Path, default=None,
                    help="成品完整路径。扩展名须是可用容器扩展名（未给 --container 时"
                         "按扩展名选容器）；指向目录（已存在，或尚不存在的无扩展名路径）"
                         "= 输出到该目录、文件名按默认规则。"
                         "默认与源同目录 *.cf.archive-crfN.mkv")
    ap.add_argument("--output-dir", type=Path, default=None,
                    help="输出目录（默认源文件所在目录；不存在会自动创建），文件名按 "
                         "--name；与 -o 互斥")
    ap.add_argument("--name", default=None,
                    help=f"成品文件名模板（不含扩展名，扩展名恒由容器决定），默认 "
                         f"'{DEFAULT_NAME}'；占位符 {{name}} 源文件名 / {{crf}} 画质 / "
                         f"{{parent}} 源片所在文件夹名；与 -o 互斥")
    ap.add_argument("--crf", type=int, default=None,
                    help="SVT-AV1 恒定画质（默认 30；25-27 稳 / 30 甜点 / 32 省）")
    ap.add_argument("--high-fidelity", action="store_true",
                       help="高保真填充（H.264 分区域编码，默认 MP4、模糊 2 档）")
    ap.add_argument("--canvas-blur", type=int, choices=range(5), default=None,
                    help="保持主体原像素，仅左右填充模糊背景至约 16:9，1–4 档，默认 0 关闭")
    ap.add_argument("--preset", default=None,
                    help="SVT 速度档 1-13（默认 4，越小越慢越省；8K 级源自动 ≥5）")
    ap.add_argument("--container", default=None,
                    help=f"输出容器（默认 mkv）。本机可选：{_cont_list}；"
                         "非 MKV 容器的字幕/多音轨兼容性有限（见清单说明）")
    ap.add_argument("--force", action="store_true", help="输出已存在时覆盖")
    ap.add_argument("--no-verify", action="store_true",
                    help="跳过编码后验证（不推荐，未验证前勿删源片）")
    ap.add_argument("--affinity", default="auto",
                    help="CPU 亲和性：auto（不干预，默认）/ all（全开）/ p（仅大核）/ "
                         "e（仅小核）/ 逗号分隔逻辑处理器编号（如 0,2,4-7）")
    ap.add_argument("--restart", action="store_true",
                    help="忽略/清除已有未完成分片，从头开始存档")
    ap.add_argument("--shutdown", action="store_true",
                    help="存档成功并验证通过后 60 秒自动关机（shutdown /a 可取消）")
    ap.add_argument("--verify-only", metavar="成品.mkv",
                    help="跳过编码，只对已有成品跑三项验证；位置参数可选作对照源"
                         "（python -m crispframe 源.mp4 --verify-only 成品.mkv）")
    args = ap.parse_args(argv)
    if args.output is not None and (args.output_dir is not None or args.name is not None):
        ap.error("-o/--output 已给出完整路径，不能与 --output-dir / --name 同用")

    # ---- --verify-only：只对已有成品跑验证，不编码（位置参数可选作对照源） ----
    if args.canvas_blur or args.high_fidelity:
        if args.crf is not None or args.preset is not None:
            ap.error("所选填充模式不使用 --crf 或 --preset")
        if args.canvas_blur == 0:
            ap.error("所选填充模式需要 1–4 档背景模糊")
    if args.canvas_blur is None:
        args.canvas_blur = 2 if args.high_fidelity else 0
    if args.verify_only:
        target = Path(args.verify_only)
        if not target.exists():
            print(f"文件不存在: {target}", file=sys.stderr)
            return 2
        src = None
        if args.input:
            if not args.input.exists():
                print(f"对照源不存在: {args.input}", file=sys.stderr)
                return 2
            src = args.input
        print(f"验证（体积/元数据/全量解码查错）: {target}")
        with StageLog(lambda m: print(m, flush=True)) as stages:
            vr = verify_output(target, src, strict_metadata=src is not None, canvas_blur=bool(args.canvas_blur), stage_callback=stages)
        for line in vr.lines:
            print("  " + line)
        for f in vr.failures:
            print("  " + f)
        if vr.ok:
            print("结论: ✓ 验证全部通过，可归档" if src else "结论: ✓ 解码零错误")
            return 0
        print("\n验证未通过，不要删除源片！" if src else "\n验证未通过！")
        return 1

    if not args.input:
        ap.error("需要输入视频路径（--verify-only 查看验证用法）")
    if not args.input.exists():
        print(f"输入不存在: {args.input}", file=sys.stderr)
        return 2

    # ---- 存档预检 ----
    cs = CodecSettings(canvas_blur=args.canvas_blur)
    spec = cs.spec()
    if args.crf is not None:
        cs.crf = max(spec.crf_range[0], min(spec.crf_range[1], args.crf))
    if args.preset is not None:
        p = args.preset[1:] if args.preset[:1] in ("p", "P") else args.preset
        cs.preset = max(spec.preset_range[0], min(spec.preset_range[1], int(p)))
    usable = available_containers("svtav1")
    if cs.canvas_blur:
        cs.container = "mp4"
        usable = {k: v for k, v in usable.items() if k in ("mp4", "matroska")}
        if args.container and container_key_for(args.container) not in usable:
            ap.error("高保真填充仅支持 MP4 或 MKV")
    if args.container:
        # 容器键与扩展名都认：--container mp4 与 --container .mp4 同义
        key = container_key_for(args.container)
        if key is None or key not in usable:
            ap.error(f"容器 {args.container} 与 SVT-AV1 不兼容或本机不可用；"
                     f"可选：{'、'.join(sorted(usable))}")
        cs.container = key
    # 像素格式映射（存档原则：输出元数据与源一致，验证严格比对 pix_fmt）；
    # 4:2:2/4:4:4 等格式在此预检拒绝，不空转编码
    pix = archive_pix_fmt_probe(args.input)
    if pix is None:
        print("错误: 源像素格式超出严格一致支持范围（仅 yuv420p / yuv420p10le "
              "可保持输出元数据一致）。请用 ffmpeg 直编或先把源转为 4:2:0。",
              file=sys.stderr)
        return 2
    cs.bit_depth, _ = pix

    # ---- 输出目标（与 GUI / API 同源：crispframe.output） ----
    try:
        if args.output is not None:
            out_path = _explicit_target(args.output, args.input, cs, usable,
                                        explicit_container=args.container is not None,
                                        force=args.force)
            if os.path.exists(out_path) and not args.force:
                return _bad(f"输出已存在: {out_path}（--force 覆盖）")
        else:
            if args.output_dir is not None:
                _probe_output_dir(args.output_dir)
            out_path = plan_output(
                args.input, cs.crf, cs.ext(),
                OutputSpec(dir=str(_abs(args.output_dir)) if args.output_dir else None,
                           name=args.name or cs.output_template()),
                force=args.force)
    except OutputError as e:
        msg = str(e)
        if msg.startswith("输出已存在"):      # 点名是哪个文件（模板渲染出来的名字）
            msg += f"：{e.out}" if e.out else ""
            if not args.force:
                msg += "（--force 覆盖）"
        return _bad(msg)
    free = shutil.disk_usage(out_path.parent).free
    src_bytes = args.input.stat().st_size
    if free < src_bytes / 4:
        print(f"警告: 输出所在盘剩余空间仅 {human_size(free)}，"
              f"建议至少留源片体积 25% 的余量")

    info = probe(args.input)
    print(f"输入: {info.width}x{info.height} @ {info.fps:.3f}fps, "
          f"{info.frames or '?'} 帧, {info.duration:.1f}s")

    # ---- 相关性解析 ----
    affinity_ids = _parse_affinity(args.affinity)
    if affinity_ids == "bad":
        return 2

    verify_tag = "编码后自动验证" if not args.no_verify else "验证已跳过"
    print(f"存档: {cs.encoding_label()} → {cs.container}，"
          f"分段直编（断点可续跑/暂停），全流保留（多音轨/字幕/章节），"
          f"色彩/时基跟随源，{verify_tag}")
    print(f"输出: {out_path}")
    if args.restart:
        d = parts_dir(args.input, cs)
        if d.exists():
            for f in d.iterdir():
                f.unlink(missing_ok=True)
            d.rmdir()
            print("已清除未完成分片，从头开始存档")
        else:
            print("没有未完成分片，直接开始")
    t0 = time.perf_counter()
    try:
        with StageLog(lambda m: print(m, flush=True)) as stages:
            result = run_segmented(
                info, args.input, out_path, cs,
                cancel_check=None,
                pause_check=None,
                progress_cb=lambda d, t: print(
                    f"\r编码进度 {d:.0f}/{t:.0f}s", end="", flush=True),
                stage_callback=stages,
                log_cb=lambda m: print(m, flush=True),
                on_process=(lambda proc: affinity.apply(proc, affinity_ids))
                if affinity_ids else None)
    except KeyboardInterrupt:
        run_log().info("Ctrl-C 暂停（分片保留）：%s", args.input)
        print("\n已暂停（分片保留）。继续存档：重新运行同一命令即可从断点续跑；"
              "放弃：加 --restart")
        return 130
    except PassthroughCanceled:
        print("\n已取消")
        return 130
    except OutputError as e:
        # 编码过程中才暴露的输出位置问题（如输出目录中途被换成指回源片的联接点）：
        # 此时只在合并前拦下，已编好的分片都还在
        run_log().info("存档中断（分片保留）：%s（%s）", args.input, str(e)[:300])
        print(f"\n[错误] {e}\n已编好的分片保留：修正输出位置后重新运行同一命令，"
              f"只需补合并、不用重编", file=sys.stderr)
        return 1
    except Exception as e:
        run_log().info("存档失败：%s（%s）", args.input, str(e)[:300])
        print(f"\n[错误] 存档失败（分片与残件已删除，源片保留）: {str(e)[:500]}",
              file=sys.stderr)
        return 1
    finally:
        print()
    if result == "pause":
        run_log().info("已暂停（分片保留）：%s", args.input)
        print("已暂停（分片保留）。继续存档：重新运行同一命令即可从断点续跑")
        return 130
    if result != "ok":
        return 1
    wall = time.perf_counter() - t0
    if out_path.exists():
        run_log().info("编码完成 %s：%ds / %s", out_path.name, int(wall),
                       human_size(out_path.stat().st_size))
        print(f"编码完成: {wall:.0f}s / {human_size(out_path.stat().st_size)}")

    if not args.no_verify:
        print("\n编码后验证（体积 / 元数据 / 全量解码查错）...")
        with StageLog(lambda m: print(m, flush=True)) as stages:
            vr = verify_output(out_path, args.input, strict_metadata=True, canvas_blur=bool(args.canvas_blur), stage_callback=stages)
        for line in vr.lines:
            print("  " + line)
        for f in vr.failures:
            print("  " + f)
        if vr.ok:
            shutil.rmtree(parts_dir(args.input, cs), ignore_errors=True)
            run_log().info("验证通过，可归档：%s", out_path)
            print("结论: ✓ 验证全部通过，可归档")
            if args.shutdown:
                run_log().info("60 秒后自动关机（--shutdown）")
                print("60 秒后自动关机（取消：shutdown /a）")
                subprocess.run(["shutdown", "/s", "/t", "60"], capture_output=True)
            return 0
        # 未过验证：成品保留（2026-12-06 定版——校验误报不应销毁已编码成品），
        # 分片内容已合并进成品故清理；人工复检（--verify-only）后再处置。
        # 注意保留件占终名：重跑同一命令会被"输出已存在"拦下（--force 重编）
        shutil.rmtree(parts_dir(args.input, cs), ignore_errors=True)
        if vr.canceled:
            run_log().info("放弃验证，成品已保留：%s", out_path)
            print("\n已放弃验证：成品已保留（源片保留）——未验证，请勿直接当作"
                  "可用归档使用；可用 --verify-only 复检后再处置")
        else:
            run_log().info("验证未通过，成品已保留：%s", out_path)
            print("\n验证未通过：成品已保留（源片保留）——请勿直接当作可用归档使用；"
                  "可复查上方校验输出，或用 --verify-only 复检后再处置。"
                  "重跑存档需先移除该成品或加 --force")
        return 1
    shutil.rmtree(parts_dir(args.input, cs), ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
