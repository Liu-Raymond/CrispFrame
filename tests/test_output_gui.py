"""GUI 输出目录 / 文件名离屏测试（真 ffmpeg 小文件）。

覆盖：实时预览与逐行成品路径、开始前预检（设置错误中止 / 冲突与已存在跳过）、
自定义落点真实编码落盘、完成的行移出列表、编码中计划冻结（中途改设置不影响
本批）、与在队 API 任务的输出冲突、换了输出目录仍从源片目录的分片续跑。
运行：.venv/Scripts/python.exe -I -X utf8 tests/test_output_gui.py
"""
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QListWidgetItem, QSizePolicy

APP = QApplication.instance() or QApplication(sys.argv[:1])

from archive_page import ArchivePage, _PLANNED_ROLE
from crispframe.archive_job import parts_dir, run_segmented
from crispframe.codec import CodecSettings
from crispframe.ffutils import VideoInfo, ffmpeg, probe
from crispframe.verify import verify_output

fails = []
slot_errors: list[str] = []      # Qt 槽函数里的未捕获异常（Qt 只打印不传播，必须自己抓）


def _record_exception(t, v, tb):
    import traceback
    slot_errors.append("".join(traceback.format_exception(t, v, tb)))
    sys.__excepthook__(t, v, tb)      # 照常打印：主流程的异常不会被这个钩子吞掉


sys.excepthook = _record_exception


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}", flush=True)
    if not cond:
        fails.append(name)


def pump_until(pred, timeout=120, what=""):
    t0 = time.time()
    while time.time() - t0 < timeout:
        APP.processEvents()
        if pred():
            return True
        time.sleep(0.02)
    print(f"   [超时] 等待 {what}（{timeout}s）")
    return False


def idle(page: ArchivePage) -> bool:
    """引擎与探测线程全部收工。"""
    return (page.worker is None and not page._api_workers
            and not page._probe_workers and not page._probing)


def make_src(path: Path, dur: float, w=320, h=240) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=24:duration={dur}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(path)], check=True)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def add(page: ArchivePage, *paths: Path) -> None:
    page.set_files(list(paths))
    pump_until(lambda: all(p in dict(page._items) for p in paths), what="探测回填")


def row_text(page: ArchivePage, src: Path) -> str:
    r = page._row_of(src)
    return page.file_list.item(r).text() if r >= 0 else ""


def log_text(page: ArchivePage) -> str:
    return page.log_box.toPlainText()


def set_dir(page: ArchivePage, text: str) -> None:
    """改输出目录并立即结算预演（文本框输入带 300ms 防抖，这里不等它到时）。"""
    page.out_dir.setText(text)
    page.flush_output_preview()


def set_name(page: ArchivePage, text: str) -> None:
    page.name_box.setEditText(text)
    page.flush_output_preview()


def main() -> int:
    # mock 关机命令（与 test_shutdown_ui 同款）：本套件会勾上「完成后关机」验证关机闸，
    # 绝不真关机
    import archive_page as ap_mod
    real_run = ap_mod.subprocess.run
    sd_calls = {"shutdown": 0}

    def fake_run(cmd, *a, **k):
        if cmd[:1] == ["shutdown"]:
            sd_calls["shutdown"] += 1

            class _R:
                returncode = 0
            return _R()
        return real_run(cmd, *a, **k)

    ap_mod.subprocess.run = fake_run
    td = Path(tempfile.mkdtemp(prefix="cf_gui_"))
    page = ArchivePage()
    try:
        # ---- G1 默认状态 ----
        check("G1 默认文件名模板", page.name_box.currentText() == "{name}.cf.archive-crf{crf}")
        check("G1 空列表预览 = 源片目录 + 示例名",
              page.out_preview.fullText() == r"输出 → 源文件所在目录\示例.cf.archive-crf30.mkv")
        check("G1 预设含 {name} 与 {parent} 方案", page.name_box.count() >= 3)
        # 布局守卫：新控件只占两行，不能把文件列表的弹性高度吃回去（旧版最小高度 494；
        # 首版带提示行 + 可折行预览时 593。离屏缺字体，数值是方框字形口径）
        check("G1 新控件不挤占列表：页面最小高度 ≤ 570", page.minimumSizeHint().height() <= 570)
        check("G1 预览标签水平方向不撑窗口（长路径走中间省略）",
              page.out_preview.sizePolicy().horizontalPolicy() == QSizePolicy.Ignored)

        # ---- G2 预览：同名源片 + 自定义目录 + {parent} 模板 ----
        a, b = td / "A" / "clip.mkv", td / "B" / "clip.mkv"
        make_src(a, 2)
        make_src(b, 2)
        out = td / "Out"
        set_dir(page, str(out))
        set_name(page, "{parent} - {name}")
        add(page, a, b)
        APP.processEvents()
        check("G2 预览指向自定义目录的成品",
              page.out_preview.fullText() == f"输出 → {out}\\A - clip.mkv")
        check("G2 预览完整文本进 tooltip", page.out_preview.toolTip() == page.out_preview.fullText())
        check("G2 每行显示各自的成品路径",
              row_text(page, a) == f"{a}\n→ {out}\\A - clip.mkv"
              and row_text(page, b) == f"{b}\n→ {out}\\B - clip.mkv")
        check("G2 预览不建目录（纯演算）", not out.exists())

        # ---- G3 真实编码落盘 + 完成的行移出列表 ----
        ha, hb = sha(a), sha(b)
        page._start()
        check("G3 开始时才建输出目录", out.is_dir())
        pump_until(lambda: page.worker is None, what="G3 批次完成")
        APP.processEvents()
        check("G3 两个成品按模板落盘", (out / "A - clip.mkv").exists() and (out / "B - clip.mkv").exists())
        vr = verify_output(out / "A - clip.mkv", a, strict_metadata=True)
        check("G3 成品通过严格验证", vr.ok)
        check("G3 源片目录没有成品/分片残留",
              sorted(p.name for p in a.parent.iterdir()) == ["clip.mkv"]
              and sorted(p.name for p in b.parent.iterdir()) == ["clip.mkv"])
        check("G3 完成的文件移出列表与 _items",
              page.file_list.count() == 0 and not page._items)
        check("G3 手动占用簿清空", not page._manual_outputs)
        check("G3 源片未改动", sha(a) == ha and sha(b) == hb)
        check("G3 日志点名完整成品路径", f"✓ {out}\\A - clip.mkv" in log_text(page))

        # ---- G4 同名源片 + 默认名 + 同一目录 = 冲突：后者跳过并留在列表 ----
        c, d = td / "C" / "clip.mkv", td / "D" / "clip.mkv"
        make_src(c, 2)
        make_src(d, 2)
        out2 = td / "Out2"
        set_dir(page, str(out2))
        set_name(page, "{name}.cf.archive-crf{crf}")
        add(page, c, d)
        APP.processEvents()
        check("G4 预览阶段就点名冲突", "⚠ 输出路径冲突" in row_text(page, d)
              and "→" in row_text(page, c))
        page._items.reverse()          # 模拟探测完成顺序与列表显示顺序相反（真实情况下随机）
        page._start()
        pump_until(lambda: page.worker is None, what="G4 批次完成")
        APP.processEvents()
        check("G4 只有显示在前的先到者产出（与预览一致，不随探测顺序变）",
              (out2 / "clip.cf.archive-crf30.mkv").exists())
        check("G4 冲突者留在列表", len(page._items) == 1 and page._items[0][0] == d
              and page._row_of(d) >= 0 and page._row_of(c) < 0)
        check("G4 日志说明冲突原因", "[跳过] clip.mkv: 输出路径冲突" in log_text(page))
        set_name(page, "{parent} - {name}")     # 改模板化解后再跑
        APP.processEvents()
        check("G4 改模板后冲突消失", "→" in row_text(page, d) and "⚠" not in row_text(page, d))
        page._start()
        pump_until(lambda: page.worker is None, what="G4 续跑完成")
        APP.processEvents()
        check("G4 化解后产出", (out2 / "D - clip.mkv").exists() and page.file_list.count() == 0)

        # ---- G5 成品 = 源片：全部跳过、不起线程、源片无损 ----
        e = td / "E" / "clip.mkv"
        make_src(e, 2)
        he = sha(e)
        set_dir(page, "")
        set_name(page, "{name}")                 # 源片目录 + 同名同容器 = 源片自己
        add(page, e)
        APP.processEvents()
        check("G5 预览点名「与源文件相同」", "⚠ 输出路径与源文件相同" in page.out_preview.fullText())
        page.shutdown_cb.setChecked(True)                 # 挂机关机勾着：有文件没存成就不能倒计时
        page._start()
        pump_until(lambda: page.worker is None, what="G5 批次收尾")
        APP.processEvents()
        check("G5 没有占用任何成品路径", not page._manual_outputs)
        check("G5 日志说明", "输出路径与源文件相同" in log_text(page))
        check("G5 批次记为未全部完成", "有文件未完成存档" in log_text(page))
        check("G5 全部被预检跳过 → 不启动关机倒计时", page._sd_timer is None)
        check("G5 源片原封不动", sha(e) == he and e.exists())

        ok_src = td / "OK" / "clip.mkv"                   # 正例对照：闸本身是通的
        make_src(ok_src, 2)
        page._clear()
        set_dir(page, str(td / "OutOK"))
        set_name(page, "{name}.cf.archive-crf{crf}")
        add(page, ok_src)
        page._start()
        pump_until(lambda: page.worker is None, what="G5 对照组完成")
        APP.processEvents()
        check("G5 对照：全部成功时倒计时照常启动",
              page._sd_timer is not None and page._sd_timer.isActive())
        page._cancel_shutdown()
        page.shutdown_cb.setChecked(False)

        # ---- G6 设置不合法：中止本次开始 ----
        f, g = td / "F" / "clip.mkv", td / "G" / "clip.mkv"
        make_src(f, 2)
        make_src(g, 2)
        set_name(page, "{nam}")
        APP.processEvents()
        check("G6 预览变警示", page.out_preview.fullText().startswith("⚠ 输出设置有误")
              and "未知占位符" in page.out_preview.fullText())
        add(page, e, f, g)                  # 列表在对照组里清空过，这里重新加入三个同名源片
        APP.processEvents()
        n = len(log_text(page))
        page._start()
        check("G6 未知占位符 → 不开始", page.worker is None and len(log_text(page)) > n
              and "未开始存档" in log_text(page)[n:])
        set_name(page, "{name}.cf.archive-crf{crf}")
        set_dir(page, "relative/out")
        APP.processEvents()
        page._start()
        check("G6 相对目录 → 不开始", page.worker is None and "必须是绝对路径" in page.out_preview.fullText())

        # ---- G7 已有成品：开始时即跳过（不覆盖） ----
        out7 = td / "Out7"
        set_dir(page, str(out7))
        APP.processEvents()
        out7.mkdir()
        keep = out7 / "clip.cf.archive-crf30.mkv"
        keep.write_bytes(b"existing-product")
        APP.processEvents()
        check("G7 预览是快照：盘上事后冒出的文件不会自动反映",
              all("输出已存在" not in row_text(page, s) for s in (e, f, g)))
        page._sync_output_preview()                        # 任何设置/列表变动都会重算
        check("G7 重算后预览点名输出已存在",
              all("⚠ 输出已存在" in row_text(page, s) for s in (e, f, g)))
        page._start()
        pump_until(lambda: page.worker is None, what="G7 批次收尾")
        APP.processEvents()
        check("G7 已有成品未被覆盖", keep.read_bytes() == b"existing-product")
        check("G7 日志点名输出已存在", "[跳过] clip.mkv: 输出已存在" in log_text(page))
        check("G7 被跳过的留在列表", page._row_of(e) >= 0 and page._row_of(f) >= 0
              and page._row_of(g) >= 0)
        check("G7 没有占用成品路径", not page._manual_outputs)

        # ---- G8 编码中计划冻结：中途改输出设置不影响本批落点 ----
        page._clear()
        APP.processEvents()
        long_ = td / "H" / "long.mkv"
        make_src(long_, 40, w=640, h=360)
        frozen = td / "Frozen"
        set_dir(page, str(frozen))
        set_name(page, "{name}.cf.archive-crf{crf}")
        add(page, long_)
        APP.processEvents()
        page._start()
        APP.processEvents()
        it = page.file_list.item(page._row_of(long_))
        planned = it.data(_PLANNED_ROLE)
        check("G8 开始即定下本批成品路径", planned == str(frozen / "long.cf.archive-crf30.mkv"))
        set_dir(page, str(td / "Elsewhere"))         # 编码中改设置
        set_name(page, "{parent}/{name}")
        APP.processEvents()
        check("G8 编码中的行仍显示开始时的计划",
              str(frozen / "long.cf.archive-crf30.mkv") in row_text(page, long_))
        set_name(page, "{nam")                    # 编码中把模板整个改坏
        APP.processEvents()
        check("G8 设置中途变成非法也不影响在跑的行",
              page.out_preview.fullText().startswith("⚠ 输出设置有误")
              and str(frozen / "long.cf.archive-crf30.mkv") in row_text(page, long_))
        set_name(page, "{name}.cf.archive-crf{crf}")
        APP.processEvents()
        pump_until(lambda: page.worker is None, what="G8 长片完成")
        APP.processEvents()
        check("G8 成品落在开始时定下的位置", (frozen / "long.cf.archive-crf30.mkv").exists()
              and not (td / "Elsewhere").exists())
        check("G8 批次结束后行回到实时演算（此处已完成应已移出）", page.file_list.count() == 0)

        # ---- G9 与在队 API 任务撞输出路径：手动开始时跳过 ----
        out9 = td / "Out9"
        set_dir(page, str(out9))                    # 与 API 任务同一输出目录、同一默认名
        set_name(page, "{name}.cf.archive-crf{crf}")
        p_src, q_src = td / "P" / "x" / "clip.mkv", td / "Q" / "y" / "clip.mkv"
        make_src(p_src, 2)
        make_src(q_src, 2)
        page._queue_paused = True                           # 冻结引擎：API 任务只排队
        resp = page._api_submit({"files": [str(p_src)], "output_dir": str(out9)})
        jid = resp["jobs"][0]["id"]
        pump_until(lambda: not page._probe_workers, what="G9 API 探测")
        rec = page.registry.get(jid)
        check("G9 API 任务记下解析好的成品路径",
              rec.output == str(out9 / "clip.cf.archive-crf30.mkv")
              and rec.output_dir == str(out9) and out9.is_dir())
        add(page, q_src)
        APP.processEvents()
        check("G9 手动列表预览点名与 API 任务冲突", "输出路径冲突" in row_text(page, q_src)
              and f"任务 #{jid}" in row_text(page, q_src))
        page._start()
        check("G9 手动任务被跳过（API 先占），文件留在列表并点名任务号",
              page._row_of(q_src) >= 0 and not page._manual_outputs
              and f"[跳过] clip.mkv: 输出路径冲突" in log_text(page)
              and f"任务 #{jid}" in log_text(page))
        pump_until(lambda: page.worker is None, what="G9 批次收尾")
        APP.processEvents()
        # 既有语义「手动开始 = 显式恢复引擎」：手动批次收尾时引擎已解冻，排队的 API
        # 任务会被拉起（改动前"全部在运行期被跳过"时同样如此）——取消它收尾
        page._api_cancel(jid)
        pump_until(lambda: page.registry.get(jid).state == "canceled" and not page._api_workers,
                   timeout=60, what="G9 API 任务取消落定")
        check("G9 收尾后 API 任务已取消、成品路径空着",
              not (out9 / "clip.cf.archive-crf30.mkv").exists())
        page._queue_paused = False
        page._clear()
        APP.processEvents()

        # ---- G10 列表键控：移除选中 / 清空后可重新加入 ----
        z = td / "Z" / "clip.mkv"
        make_src(z, 2)
        add(page, z)
        page.file_list.item(0).setSelected(True)
        page._remove_selected()
        APP.processEvents()
        check("G10 移除选中", page.file_list.count() == 0 and not page._items)
        add(page, z)
        check("G10 移除后可重新加入", page._row_of(z) >= 0)
        page._clear()
        APP.processEvents()
        check("G10 清空", page.file_list.count() == 0 and not page._probing)

        # ---- G12 预览重算性能：每敲一个字符全列表演算一遍，大列表不能卡打字 ----
        # （曾因逐行 Path.resolve() 做到 400 行 700ms/键；目录键缓存后约 10ms/键）
        bulk_dir = td / "bulk"
        for i in range(400):                              # 不走探测线程，按真实列表结构直接灌
            p = bulk_dir / f"剧集 {i // 20:03d}" / f"第 {i:03d} 集" / "video.mkv"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x")
            it = QListWidgetItem()
            it.setData(Qt.UserRole, str(p))
            page.file_list.addItem(it)
            page._items.append((p, VideoInfo(p, 1920, 1080, 24.0, 10, 1.0)))
        set_dir(page, str(bulk_dir / "Out"))
        set_name(page, "{name} [{crf}]")
        APP.processEvents()
        times = []
        for k in range(3):                                  # set_name = 改文本 + 立即结算预演
            t0 = time.perf_counter()
            set_name(page, "{name} [{crf}] v" + str(k))
            times.append((time.perf_counter() - t0) * 1000)
        per_key = min(times)                             # 取最快的一次：机器负载不该误报
        check(f"G12 400 行全列表重算 {per_key:.0f}ms（阈值 200ms）", per_key < 200)
        page._clear()
        APP.processEvents()
        shutil.rmtree(bulk_dir, ignore_errors=True)

        # ---- G13 文本输入防抖：停顿 300ms 才重算（逐字输入网络路径不逐键阻塞） ----
        page.out_dir.setText(str(td / "Debounced"))
        APP.processEvents()
        check("G13 输入后不立即重算（防抖挂起）",
              "Debounced" not in page.out_preview.fullText() and page._preview_timer.isActive())
        pump_until(lambda: "Debounced" in page.out_preview.fullText(), timeout=5, what="防抖到时重算")
        check("G13 停顿后自动重算",
              str(td / "Debounced") in page.out_preview.fullText()
              and not page._preview_timer.isActive())
        page.out_dir.setText("")                              # 恢复默认，供后续场景
        page.flush_output_preview()

        # ---- G14 输出目录不可达：只探一次即收手，不逐行等系统超时（Reviewer M1） ----
        net_src = td / "N" / "clip.mkv"
        make_src(net_src, 2)
        add(page, net_src)
        dead = r"\\192.0.2.1\share\out"
        hits = {"scandir": 0, "plan": 0}
        real_scandir, real_plan = os.scandir, ap_mod.plan_output

        def dead_scandir(_p):
            hits["scandir"] += 1
            raise OSError(64, "指定的网络名不再可用")

        def counting_plan(*a, **k):
            hits["plan"] += 1
            return real_plan(*a, **k)

        os.scandir, ap_mod.plan_output = dead_scandir, counting_plan
        try:
            set_dir(page, dead)
            check("G14 预览：目录只探一次，整表标警示而不逐行访问",
                  hits == {"scandir": 1, "plan": 0}
                  and "输出目录无法访问" in page.out_preview.fullText())
            n = len(log_text(page))
            page._start()
            APP.processEvents()
            check("G14 开始：沿用探测失败的结论（5 秒内不再等一次超时），不起 Worker，日志说明原因",
                  hits == {"scandir": 1, "plan": 0} and page.worker is None
                  and "输出目录无法访问" in log_text(page)[n:])
        finally:
            os.scandir, ap_mod.plan_output = real_scandir, real_plan
        page._clear()
        set_dir(page, "")

        # ---- G11 分片与输出位置无关：换输出目录仍从源片目录的分片续跑 ----
        src11 = td / "S" / "clip.mkv"
        make_src(src11, 6)
        info = probe(src11)
        cs = CodecSettings()
        cs.crf, cs.container, cs.bit_depth = 30, "matroska", 8
        state = {"pause": False}
        logs1: list[str] = []

        def pause_after_seg1(m: str):
            logs1.append(m)
            if "段 1 完成" in m:
                state["pause"] = True

        first = td / "First" / "clip.cf.archive-crf30.mkv"
        r = run_segmented(info, src11, first, cs, seg_secs=2, pause_check=lambda: state["pause"],
                          log_cb=pause_after_seg1)
        pd = parts_dir(src11, cs)
        n_seg = -(-int(info.duration * 10) // int(2 * 10))   # 与 run_segmented 同款向上取整
        check("G11 首轮在段 2 前暂停，分片留在源片目录", r == "pause" and pd.exists()
              and not first.exists() and not (td / "First").exists())
        logs2: list[str] = []
        second = td / "Second" / "改名后的成品.mkv"           # 换目录又换名字
        r = run_segmented(info, src11, second, cs, seg_secs=2, log_cb=logs2.append)
        check("G11 换输出目录/文件名后识别出旧分片并续跑完成",
              r == "ok" and any(f"发现未完成存档：1/{n_seg} 段有效" in m for m in logs2)
              and sum("▶ 段" in m for m in logs2) == n_seg - 1)   # 段 1 不重编
        check("G11 成品落在新位置且通过严格验证",
              second.exists() and verify_output(second, src11, strict_metadata=True).ok)
        check("G11 续跑后分片清理、旧位置无残留", not pd.exists() and not (td / "First").exists())

        pump_until(lambda: idle(page), timeout=30, what="收尾线程")
    finally:
        # 页面与探测线程都必须走完再退出（QThread 运行中被销毁会崩）
        pump_until(lambda: idle(page), timeout=30, what="finally 线程收尾")
        APP.processEvents()
        shutil.rmtree(td, ignore_errors=True)
        ap_mod.subprocess.run = real_run

    if slot_errors:
        print("   [槽函数异常]\n" + "\n".join(slot_errors))
    check("G0 全程无未捕获异常（槽函数 / 线程）", not slot_errors)
    check("G0 关机命令从未被调用", sd_calls["shutdown"] == 0)
    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
