"""输出目标解析测试：文件名模板 / Windows 文件名校验 / 输出目录 / 源片保护闸 /
路径冲突占位 / API 提交体 schema / run_segmented 最后防线。

纯逻辑（不编码）；唯一动到 ffmpeg 的是 API schema 里的容器可用性探测。
运行：.venv/Scripts/python.exe -I -X utf8 tests/test_output_target.py
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crispframe.api_server import (ApiError, JobRegistry, _validate_submit)
from crispframe.archive_job import parts_dir, run_segmented
from crispframe.codec import CodecSettings, container_key_for
from crispframe.ffutils import VideoInfo
from crispframe.output import (DEFAULT_NAME, OutputError, OutputSpec, TargetClaims,
                               normalize_dir, path_key, plan_output, render_name,
                               resolve_output, same_file, validate_spec)

fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}")
    if not cond:
        fails.append(name)


def raises(fn, *a, **k) -> str:
    """断言抛 OutputError，返回其消息（不抛则返回空串）。"""
    try:
        fn(*a, **k)
    except OutputError as e:
        return str(e)
    return ""


def main() -> int:
    SRC = Path(r"D:\videos\anime\E01\a.mkv")

    # ---- A. 文件名模板 ----
    check("A1 默认：源片目录 + {name}.cf.archive-crf{crf}",
          resolve_output(SRC, 30, ".mkv", OutputSpec())
          == Path(r"D:\videos\anime\E01\a.cf.archive-crf30.mkv"))
    check("A2 自定义目录 + CRF 进文件名",
          resolve_output(SRC, 27, ".mp4", OutputSpec(dir=r"E:\档案"))
          == Path(r"E:\档案\a.cf.archive-crf27.mp4"))
    check("A3 {name} 沿用源文件名",
          resolve_output(SRC, 30, ".mkv", OutputSpec(name="{name}")) == SRC)
    check("A4 {parent} 源片所在文件夹名",
          resolve_output(SRC, 30, ".mkv", OutputSpec(name="{parent} - {name}"))
          == Path(r"D:\videos\anime\E01\E01 - a.mkv"))
    check("A5 字面大括号 {{ }}",
          render_name("{{x}} {name}", SRC, 30) == "{x} a")
    check("A6 代入值不会被再次扫描（源片名字面含 {name}）",
          render_name(DEFAULT_NAME, Path(r"D:\v\{name}.mkv"), 30)
          == "{name}.cf.archive-crf30")
    msg = raises(render_name, "{nam}", SRC, 30)
    check("A7 未知占位符报错并列出可用项", "未知占位符" in msg and "{parent}" in msg)
    check("A8a 格式说明符 {crf:>3} 不支持", "未知占位符" in raises(render_name, "{crf:>3}", SRC, 30))
    check("A8b 转换 {name!r} 不支持", "未知占位符" in raises(render_name, "{name!r}", SRC, 30))
    check("A9a 左括号落单", "不成对" in raises(render_name, "{name", SRC, 30))
    check("A9b 右括号落单", "不成对" in raises(render_name, "a } b", SRC, 30))
    check("A10a 空模板", "不能为空" in raises(render_name, "", SRC, 30))
    check("A10b 纯空格模板", "不能为空" in raises(render_name, "   ", SRC, 30))
    check("A10c 非字符串模板", "不能为空" in raises(render_name, None, SRC, 30))
    check("A11 磁盘根目录源片没有 {parent}", "没有上级文件夹名"
          in raises(render_name, "{parent}", Path(r"D:\a.mkv"), 30))

    # ---- B. Windows 文件名（经 resolve_output：渲染结果 + 扩展名整体校验） ----
    def bad_name(template) -> str:
        return raises(resolve_output, SRC, 30, ".mkv", OutputSpec(name=template))

    for bad in ('{name}:', '<{name}>', '{name}"', '{name}|', '{name}?', 'a/b{name}',
                '{name}*', "{name}\\x"):
        check(f"B1 非法字符 {bad!r}", "不允许的字符" in bad_name(template=bad))
    check("B2 扩展名恒追加 → 文件名不可能以空格/点结尾（模板末尾空格落在扩展名前）",
          resolve_output(SRC, 30, ".mkv", OutputSpec(name="{name} ")).name == "a .mkv")
    check("B3 保留设备名 con.mkv", "保留设备名" in bad_name("con"))
    check("B4 保留设备名带后缀 nul.x.mkv", "保留设备名" in bad_name("nul.{name}"))
    check("B5 con_ 前缀不是保留名",
          resolve_output(SRC, 30, ".mkv", OutputSpec(name="con_{name}")).name == "con_a.mkv")
    check("B6 超长文件名", "超过 255" in bad_name("{name}" + "x" * 300))
    check("B7 中文/空格/括号/逗号等正常字符放行",
          resolve_output(SRC, 30, ".mkv", OutputSpec(name="第 01 集（修正） {name}, v2")).name
          == "第 01 集（修正） a, v2.mkv")

    # ---- C. 输出目录 ----
    check("C1 空目录 = None（源片目录）", normalize_dir("") is None and normalize_dir(None) is None
          and normalize_dir("   ") is None)
    check("C2 相对目录拒绝", "必须是绝对路径" in raises(normalize_dir, "out/x"))
    check("C3 盘符相对路径拒绝", "必须是绝对路径" in raises(normalize_dir, "E:out"))
    check("C4 资源管理器「复制为路径」的引号被剥掉",
          normalize_dir('"E:\\Out"') == Path(r"E:\Out"))
    check("C5 Path 对象也接受", normalize_dir(Path(r"E:\Out")) == Path(r"E:\Out"))
    check("C6 目录含非法字符", "输出目录不合法" in raises(normalize_dir, r"E:\a<b\c"))
    check("C7 UNC 路径放行", normalize_dir(r"\\nas\share\out") == Path(r"\\nas\share\out"))
    check("C8 validate_spec 汇总（模板 + 目录）",
          "未知占位符" in raises(validate_spec, OutputSpec(name="{x}"))
          and "必须是绝对路径" in raises(validate_spec, OutputSpec(dir="rel")))
    check("C9 目录组件不能以点结尾（Windows 会静默剥掉）",
          "输出目录不合法" in raises(normalize_dir, r"E:\Out.\x"))
    check("C10 目录中间组件不能以空格结尾",
          "输出目录不合法" in raises(normalize_dir, r"E:\Out \x"))
    check("C11 目录整体首尾空白被清理", normalize_dir(r"  E:\Out  ") == Path(r"E:\Out"))

    # ---- D. 路径比较 ----
    with tempfile.TemporaryDirectory(prefix="cf_out_") as td_s:
        td = Path(td_s)
        src = td / "A" / "a.mkv"
        src.parent.mkdir()
        src.write_bytes(b"source-bytes")
        other = td / "a.mkv"
        other.write_bytes(b"other")
        link = td / "A" / "hardlink.mkv"     # 源片的硬链接（成品路径恰好指向它）
        os.link(src, link)

        check("D1 自身", same_file(src, src))
        check("D2 大小写不敏感", same_file(src, td / "A" / "A.MKV"))
        check("D3 .. 回折", same_file(src, td / "A" / "B" / ".." / "a.mkv"))
        check("D4 同名不同目录 = 不同文件", not same_file(src, other))
        check("D5 硬链接识别为同一文件", same_file(src, link))
        check("D6 尚不存在的目标按路径键比较",
              same_file(td / "new" / ".." / "A" / "a.mkv", td / "A" / "a.mkv"))
        check("D7 path_key 大小写折叠", path_key(td / "A") == path_key(str(td) + r"\a"))

        # ---- E. plan_output（提交/开始前的完整预检） ----
        out_dir = td / "归档" / "新建"
        spec = OutputSpec(dir=str(out_dir), name="{parent} - {name}")
        planned = plan_output(src, 30, ".mkv", spec, create_dir=False)
        check("E1 纯演算不建目录", planned == out_dir / "A - a.mkv" and not out_dir.exists())
        check("E2 正式预检才建目录", plan_output(src, 30, ".mkv", spec) == planned
              and out_dir.is_dir())

        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(name="{name}"))
        check("E3 成品 = 源片 → 拒绝", "输出路径与源文件相同" in msg)
        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(name="{name}"), force=True)
        check("E3b --force 也不许覆盖源片", "输出路径与源文件相同" in msg)
        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(dir=str(td), name="{name}"),
                     batch_sources={path_key(other): other.name})
        check("E4 成品 = 本批另一个源片 → 点名", "本批源片 a.mkv" in msg)
        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(name="hardlink"))
        check("E5 成品路径是源片的硬链接 → 同样拒绝", "输出路径与源文件相同" in msg)

        planned.write_bytes(b"product")
        msg = raises(plan_output, src, 30, ".mkv", spec)
        check("E6 已有成品不覆盖", "输出已存在" in msg)
        check("E7 force 放行已有成品", plan_output(src, 30, ".mkv", spec, force=True) == planned)
        planned.unlink()

        claims = TargetClaims()
        first = plan_output(src, 30, ".mkv", spec, claims=claims)
        check("E8 失败不占位：预检通过但未 claim", claims.check(first) is None)
        claims.claim(first, "任务 #7")
        msg = raises(plan_output, src, 30, ".mkv", spec, claims=claims)
        check("E9 与在队任务撞路径 → 点名先占者", "输出路径冲突" in msg and "任务 #7" in msg
              and "{parent}" in msg)
        check("E9b 冲突消息里的占位符是单括号", "{{parent}}" not in msg)
        twin = td / "B" / "a.mkv"            # 同名源片、不同文件夹 → 默认名下同一成品路径
        twin.parent.mkdir()
        twin.write_bytes(b"twin")
        plain = OutputSpec(dir=str(out_dir), name=DEFAULT_NAME)
        twin_claims = TargetClaims()
        out_a = plan_output(src, 30, ".mkv", plain, claims=twin_claims)
        twin_claims.claim(out_a, src.name)
        msg = raises(plan_output, twin, 30, ".mkv", plain, claims=twin_claims)
        check("E10 同名源片默认名进同一目录 → 冲突并点名", "输出路径冲突" in msg and "a.mkv" in msg)
        check("E11 加 {parent} 即化解", plan_output(twin, 30, ".mkv", spec, claims=twin_claims)
              == out_dir / "B - a.mkv")

        (td / "f").write_bytes(b"")
        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(dir=str(td / "f")))
        check("E12 输出目录是个文件", "是一个文件，不是目录" in msg)
        msg = raises(plan_output, src, 30, ".mkv", OutputSpec(dir=r"Q:\nope\out"))
        check("E13 不存在的盘 → 人话", "输出目录不可用" in msg)

        # ---- F. run_segmented 最后防线：成品落点 = 源片 ----
        before = src.read_bytes()
        info = VideoInfo(src, 640, 360, 24.0, 10, 1.0)
        msg = raises(run_segmented, info, src, src, CodecSettings())
        check("F1 run_segmented 拒绝 成品=源片", "输出路径与源文件相同" in msg)
        check("F2 源片内容原封不动", src.read_bytes() == before == b"source-bytes")
        check("F3 没有建分片目录", not parts_dir(src, CodecSettings()).exists())

    # ---- G. 容器键 / 扩展名互查 ----
    check("G1 容器键", container_key_for("matroska") == "matroska")
    check("G2 扩展名（不带点）", container_key_for("mp4") == "mp4")
    check("G3 扩展名（带点、大写）", container_key_for(".MPG") == "mpeg")
    check("G4 未知", container_key_for("xyz") is None and container_key_for("") is None)

    # ---- H. 任务簿：输出字段 ----
    reg = JobRegistry()
    j1 = reg.create(r"D:\a.mkv", 1, 30, "matroska", r"E:\Out", "{name}", r"E:\Out\a.mkv")
    j2 = reg.create(r"D:\b.mkv", 1, 30, "matroska")
    rec = reg.get(j1)
    check("H1 记录带 output_dir / name / output",
          (rec.output_dir, rec.name, rec.output) == (r"E:\Out", "{name}", r"E:\Out\a.mkv"))
    check("H2 默认值为空串", reg.get(j2).output == "" and reg.get(j2).output_dir == "")
    check("H3 to_dict 暴露新字段", {"output", "output_dir", "name"} <= set(rec.to_dict()))
    check("H4 active_outputs 只列未终态且有路径的任务",
          reg.active_outputs() == [(j1, r"E:\Out\a.mkv")])
    reg.finish(j1, "done", "a.mkv")
    check("H5 终态后不再占用", reg.active_outputs() == [])

    # ---- I. API 提交体 schema ----
    def api_err(payload) -> ApiError | None:
        try:
            _validate_submit(payload)
        except ApiError as e:
            return e
        return None

    files = [r"D:\videos\a.mkv"]
    check("I1 合法：output_dir + name", api_err({"files": files, "output_dir": r"E:\Out",
                                                  "name": "{parent} - {name}"}) is None)
    check("I2 空串 = 默认", api_err({"files": files, "output_dir": "", "name": ""}) is None)
    e = api_err({"files": files, "name": "{nam}"})
    check("I3 模板含未知占位符 → 400", e is not None and e.status == 400 and "name 不合法" in e.error)
    e = api_err({"files": files, "name": 5})
    check("I4 name 非字符串 → 400", e is not None and e.status == 400)
    e = api_err({"files": files, "output_dir": "relative/out"})
    check("I5 相对 output_dir → 400", e is not None and e.status == 400 and "绝对路径" in e.error)
    e = api_err({"files": files, "output_dir": ["E:\\Out"]})
    check("I6 output_dir 非字符串 → 400", e is not None and e.status == 400)
    e = api_err({"files": files, "outputdir": r"E:\Out"})
    check("I7 字段名写错（outputdir）→ 400 而不是静默忽略",
          e is not None and e.status == 400 and "未知字段" in e.error and "outputdir" in e.error)
    e = api_err({"files": files, "preset": 4})
    check("I8 其他未知字段同样 400", e is not None and e.status == 400)

    # ---- J. 不可达的输出目录：系统错误不裸露、只探一次（Reviewer M1 / M2） ----
    import subprocess
    from crispframe.output import check_output_dir, ensure_output_dir

    def err_of(fn, *a, **k):
        """返回 OutputError 实例；不抛返回 None；抛了别的类型直接让测试崩（那正是要抓的）。"""
        try:
            fn(*a, **k)
        except OutputError as e:
            return e
        return None

    def dead_exists(self, *a, **k):
        raise OSError(64, "指定的网络名不再可用")     # 断网的 UNC：3.13 的 Path.exists 会抛

    with tempfile.TemporaryDirectory(prefix="cf_out_") as td_s:
        td = Path(td_s)
        src = td / "A" / "a.mkv"
        src.parent.mkdir()
        src.write_bytes(b"x")
        real_exists = Path.exists
        Path.exists = dead_exists
        try:
            e = err_of(ensure_output_dir, td / "net" / "x.mkv")
            check("J1 ensure_output_dir：Path.exists 抛系统错误 → OutputError 人话",
                  e is not None and "输出目录不可用" in str(e))
            e = err_of(plan_output, src, 30, ".mkv", OutputSpec(dir=str(td / "net")))
            check("J2 plan_output：不泄漏裸 OSError", e is not None and "输出目录不可用" in str(e))
        finally:
            Path.exists = real_exists

        hits = {"n": 0}
        real_scandir = os.scandir

        def dead_scandir(_p):
            hits["n"] += 1
            raise OSError(64, "指定的网络名不再可用")

        os.scandir = dead_scandir
        try:
            e = err_of(check_output_dir, OutputSpec(dir=r"\\192.0.2.1\share\out"))
            check("J3 不可达的输出目录：探测一次即给人话",
                  e is not None and "输出目录无法访问" in str(e) and hits["n"] == 1)
        finally:
            os.scandir = real_scandir
        check("J4 未指定输出目录 → None（不探测）", check_output_dir(OutputSpec()) is None)
        check("J5 尚不存在 → absent", check_output_dir(OutputSpec(dir=str(td / "new" / "dir"))) == "absent")
        check("J6 已存在 → ok", check_output_dir(OutputSpec(dir=str(td))) == "ok")
        (td / "f2").write_bytes(b"")
        e = err_of(check_output_dir, OutputSpec(dir=str(td / "f2")))
        check("J7 是个文件 → 人话", e is not None and "是一个文件，不是目录" in str(e))

        Path.exists = dead_exists
        try:
            out = plan_output(src, 30, ".mkv", OutputSpec(dir=str(td / "new" / "dir"), name="{name}"),
                              exists=lambda _p: False, create_dir=False)
            check("J8 exists=False 全程不访问磁盘", out == td / "new" / "dir" / "a.mkv")
            e = err_of(plan_output, src, 30, ".mkv", OutputSpec(name="{name}"),
                       exists=lambda _p: False, create_dir=False)
            check("J9 exists=False 仍拦「成品 = 源片」（路径键）",
                  e is not None and "输出路径与源文件相同" in str(e))
        finally:
            Path.exists = real_exists

        e = err_of(run_segmented, VideoInfo(src, 640, 360, 24.0, 10, 1.0), src,
                   parts_dir(src, CodecSettings()) / "x.mkv", CodecSettings())
        check("J10 成品放进本源片的分片目录 → 拒绝（否则合并后被清掉）",
              e is not None and "分片目录" in str(e))
        e = err_of(run_segmented, VideoInfo(src, 640, 360, 24.0, 10, 1.0), src,
                   parts_dir(src, CodecSettings()) / "sub" / "x.mkv", CodecSettings())
        check("J10b 嵌在分片目录里再深一层同样拒绝",
              e is not None and "分片目录" in str(e))

        # 目录键：尚不存在的目录只缓存 _ABSENT_TTL 秒——之后被替换成联接点，两条写法
        # 要认得出是同一目录；TTL 内几百行共用一次探测（网络目录上每次探测都是往返）
        import crispframe.output as out_mod
        import time
        ghost, real = td / "ghost", td / "real"
        real.mkdir()
        check("J11a 尚不存在的目录键可比", path_key(ghost / "a.mkv") == path_key(str(ghost) + r"\A.MKV"))
        probes = {"n": 0}
        real_isdir = os.path.isdir
        os.path.isdir = lambda p: probes.__setitem__("n", probes["n"] + 1) or real_isdir(p)
        try:
            path_key(ghost / "b.mkv")
            path_key(td / "c.mkv")
            check("J11c TTL 内不重新探测（已存在的目录长期缓存）", probes["n"] == 0)
        finally:
            os.path.isdir = real_isdir
        link = subprocess.run(["cmd", "/c", "mklink", "/J", str(ghost), str(real)], capture_output=True)
        if link.returncode == 0:
            try:
                time.sleep(out_mod._ABSENT_TTL + 0.2)      # 等「尚不存在」的键过期
                check("J11b 目录被替换为联接点后，键认得出同一目录",
                      path_key(ghost / "a.mkv") == path_key(real / "a.mkv"))
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(ghost)], capture_output=True)   # 只删联接本身
        else:
            print("   （本机建不了联接点，J11b 跳过）")

        # ---- K. 目录清单（Reviewer R2-M2 / L1 L2 L3）：逐行判断纯查表；探测失败有结论缓存 ----
        from crispframe.output import DirListings

        (td / "A" / "done.mkv").write_bytes(b"")
        listings = DirListings()
        check("K1 已在的成品：查表命中（不分大小写）", listings.has(td / "A" / "DONE.MKV"))
        check("K2 没有的成品：查表未命中", not listings.has(td / "A" / "zzz.mkv"))
        check("K3 尚不存在的目录：里面什么都没有", not listings.has(td / "nope" / "a.mkv"))
        hits["n"] = 0
        os.scandir = dead_scandir
        try:
            listings.has(td / "A" / "x.mkv")
            listings.has(td / "nope" / "x.mkv")
            check("K4 同一目录只列一次", hits["n"] == 0)
        finally:
            os.scandir = real_scandir

        listings = DirListings()
        check("K5 check_output_dir 顺手登记清单",
              check_output_dir(OutputSpec(dir=str(td / "A")), listings) == "ok"
              and listings.has(td / "A" / "done.mkv"))
        real_lexists = os.path.lexists
        os.path.lexists, Path.exists = dead_exists, dead_exists     # 逐行 stat 一碰就崩
        try:
            e = err_of(plan_output, src, 30, ".mkv", OutputSpec(dir=str(td / "A"), name="done"),
                       create_dir=False, exists=listings.has)
            check("K6 经清单判定「输出已存在」", e is not None and "输出已存在" in str(e))
            out = plan_output(src, 30, ".mkv", OutputSpec(dir=str(td / "A"), name="free"),
                              create_dir=False, exists=listings.has)
            check("K7 逐行预检经清单完成，不 stat 成品", out == td / "A" / "free.mkv")
            e = err_of(plan_output, src, 30, ".mkv", OutputSpec(dir=str(td / "A"), name="a"),
                       create_dir=False, exists=listings.has)
            check("K8 经清单仍拦「成品 = 源片」（卷号 + 文件号）",
                  e is not None and "输出路径与源文件相同" in str(e))
        finally:
            os.path.lexists, Path.exists = real_lexists, real_exists

        listings = DirListings()
        st = check_output_dir(OutputSpec(dir=str(td / "made" / "deep")), listings, create=True)
        check("K9 create=True 建出目录、报 absent、清单为空",
              st == "absent" and (td / "made" / "deep").is_dir()
              and not listings.has(td / "made" / "deep" / "x.mkv"))
        check("K10 预览探测不建目录",
              check_output_dir(OutputSpec(dir=str(td / "preview" / "d"))) == "absent"
              and not (td / "preview").exists())

        free = next((l for l in "QZYXWVUTSRPONMKLJIHGF" if not os.path.exists(f"{l}:\\")), None)
        if free:
            e = err_of(check_output_dir, OutputSpec(dir=f"{free}:\\nope\\out"))
            check("K11 盘不存在 → 「不可用」而不是「尚不存在」",
                  e is not None and "输出目录不可用" in str(e))
        else:
            print("   （本机没有空闲盘符，K11 跳过）")
        (td / "A" / "blocker").write_bytes(b"")
        e = err_of(check_output_dir, OutputSpec(dir=str(td / "A" / "blocker" / "sub")))
        check("K12 祖先是文件 → 点名那个文件",
              e is not None and "是一个文件" in str(e) and "blocker" in str(e))

        def dead53(_p):
            raise FileNotFoundError(2, "找不到网络名。", None, 53)   # Python 把 53 也归到这一类

        os.scandir = dead53
        try:
            e = err_of(check_output_dir, OutputSpec(dir=str(td / "win53")))
            check("K13 主机名解析失败（WinError 53）→ 无法访问，不当成「尚不存在」",
                  e is not None and "输出目录无法访问" in str(e))
        finally:
            os.scandir = real_scandir

        out_mod._failed_dirs.clear()
        hits["n"] = 0
        os.scandir = dead_scandir
        try:
            err_of(check_output_dir, OutputSpec(dir=str(td / "dead")))
            err_of(check_output_dir, OutputSpec(dir=str(td / "dead")))
            check("K14 探测失败的结论有缓存：连敲几个字符只等一次超时", hits["n"] == 1)
        finally:
            os.scandir = real_scandir
            out_mod._failed_dirs.clear()

        # 8.3 短名是同一个文件的别名：目录清单里只有长名，预检不能因此放行
        import ctypes

        def short_name_of(path):
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
            return Path(buf.value) if n else None

        long = td / "LongFileNameForShortNameTest.mkv"
        long.write_bytes(b"x")
        other = td / "AnotherVeryLongFileName.mkv"
        other.write_bytes(b"y")
        short, short_other = short_name_of(long), short_name_of(other)
        if short is not None and short.name != long.name:
            listings = DirListings()
            check_output_dir(OutputSpec(dir=str(td)), listings)
            check("K15a 前提：清单里只有长名", not listings.has(short))
            e = err_of(plan_output, long, 30, ".mkv",
                       OutputSpec(dir=str(td), name=short.stem),
                       create_dir=False, exists=listings.has)
            check("K15 模板手打源片的 8.3 短名 → 预检就拦「成品 = 源片」",
                  e is not None and "输出路径与源文件相同" in str(e))
            e = err_of(plan_output, long, 30, ".mkv",
                       OutputSpec(dir=str(td), name=short_other.stem),
                       create_dir=False, exists=listings.has)
            check("K15b 短名指向别的已有文件 → 输出已存在",
                  e is not None and "输出已存在" in str(e))
        else:
            print("   （本机未生成 8.3 短名，K15 跳过）")

    check("J12 设备命名空间路径拒绝", "设备命名空间" in raises(normalize_dir, r"\\.\D:\x"))

    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
