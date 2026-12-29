"""存档压缩页：SVT-AV1 分段直编（断点续跑/暂停）+ 编码后三项验证。

与旧增强界面完全分离：画质只有 CRF 一个旋钮，编码固定 SVT-AV1 preset4
（定版存档基线），容器可选（VIDEO_CONTAINERS 全清单），位深自动跟随源片，
输出默认到源文件所在目录，目录与文件名可自定义（解析/校验统一在
crispframe.output，GUI / API / CLI 三入口同一套规则）。分段编排（断点续跑/暂停/
合并）在 crispframe.archive_job；逐核相关性调度在 crispframe.affinity
（任务管理器式对话框，编码中即时生效）。

引擎复用 crispframe.pipeline.run_passthrough（单进程直编，色彩/时基元数据
passthrough）与 crispframe.verify（体积/元数据/全量解码查错）。
"""
from __future__ import annotations

import os
import queue
import shutil
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QPushButton,
                               QProgressBar, QSlider, QSizePolicy, QSpinBox, QTextEdit,
                               QVBoxLayout, QWidget)

from PySide6.QtCore import QRectF, QSize
from PySide6.QtGui import QKeySequence, QPainter, QPixmap, QShortcut
from PySide6.QtWidgets import QApplication, QFrame, QMenu, QScrollArea
from crispframe.glass import Canvas, DropButton, Glass, QueueDelegate, ArchiveCombo, Switch, film, icon, stylesheet
from crispframe import affinity
from crispframe.api_server import (CALL_TIMEOUT, ApiError, ApiServer,
                                   JobRegistry, TERMINAL_STATES)
from crispframe.archive_job import parts_dir, run_segmented
from crispframe.codec import (VIDEO_CONTAINERS, available_containers,
                              archive_pix_fmt, CodecSettings)
from crispframe.ffutils import SUBPROC_FLAGS, VideoInfo, probe
from crispframe.logs import run_log
from crispframe.output import (DEFAULT_NAME, NAME_PRESETS, DirListings, OutputError,
                               OutputSpec, TargetClaims, check_output_dir,
                               ensure_output_dir, is_custom, normalize_dir, path_key,
                               plan_output, resolve_output, same_file, validate_spec)
from crispframe.pipeline import PassthroughCanceled
from crispframe.stage_log import StageLog
from crispframe.verify import human_size, probe_stream_meta, verify_output

_CRF_NOTES = {25: "稳", 27: "稳", 30: "甜点", 32: "省"}
_PLANNED_ROLE = Qt.UserRole + 1     # 列表项：本批开始时定下的成品路径（编码中冻结显示）
_MAX_ACTIVE_PROBES = 2                  # 共用 I/O 额度（手动队列与 API 合计）
_WARN_COLOR = "#e0a75a"
_PREVIEW_COLOR = "#9aa0a8"


class ProbeWorker(QThread):
    """轻量探测：只取 VideoInfo。"""
    probed = Signal(str, object, str)   # path, VideoInfo | None, err

    def __init__(self, paths: list[Path]):
        super().__init__()
        self.paths = paths

    def run(self):
        for p in self.paths:
            try:
                self.probed.emit(str(p), probe(p, timeout=30), "")
            except Exception as e:  # noqa: BLE001
                self.probed.emit(str(p), None, f"{p.name}: {e}")


class ArchiveWorker(QThread):
    taskProgress = Signal(str, int, int)   # 文件名, done, total（编码/验证统一为秒）
    fpsTick = Signal(float)                # 当前编码速率；不含已续跑的分段
    stageChanged = Signal(str, str, float) # 文件名、阶段、单调墙钟起点
    log = Signal(str)
    fileStarted = Signal(str)              # 全路径（API 任务簿按全路径记账）
    fileDone = Signal(str, bool, str)      # 源片全路径, 成功, 消息（全路径 = 列表键控）
    allDone = Signal(bool, str)

    def __init__(self, items: list[tuple], crf: int,
                 container: str = "matroska", affinity_ids: list[int] | None = None):
        super().__init__()
        # items：(源片, VideoInfo) 或 (源片, VideoInfo, 成品路径[, 预检跳过原因])——
        # 成品路径是开始/提交时按输出设置解析好的目标（crispframe.output），缺省 =
        # 默认规则（源片目录）；带跳过原因的条目不编码，只照常报未完成
        self.items = items
        self.canvas_blur = 0
        self.crf = crf
        self.container = container
        self.affinity_ids = affinity_ids   # None=不干预；list=逐核勾选集合
        self._cancel = False               # 放弃：终止当前段并删分片（整批）
        self._cancel_path: Path | None = None   # API 逐文件取消：只终止该文件
        self._pause = False                # 暂停：当前段跑完（或被立即终止）后保留分片
        self._halt = False                 # 托盘退出软停：暂停语义 + 跳过剩余文件
        self._proc = None                  # 当前段 ffmpeg 进程（相关性切换用）

    def cancel(self):
        self._cancel = True

    def cancel_file(self, path: Path):
        """API 逐文件取消：只终止该文件（残件删除），批内其余文件继续。"""
        self._cancel_path = Path(path)

    def halt(self):
        """托盘退出软停：走暂停路径（终止当前段/等段界），完成后跳过剩余文件。"""
        self._halt = True
        self._pause = True
        if self._proc is not None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def pause(self):
        self._pause = True
        # 立即终止当前段 ffmpeg：run_passthrough 收到 rc≠0+零 stderr →
        # SilentTermination → archive_job 的 pause 分支（残段丢、完成段留）
        if self._proc is not None:
            try:
                self._proc.terminate()
            except OSError:
                pass

    def set_affinity(self, ids: list[int]) -> None:
        """编码中即时切换相关性（GUI 线程调用；Win32 调用线程安全）。"""
        self.affinity_ids = ids
        if self._proc is not None and ids:
            if affinity.apply(self._proc, ids):
                self.log.emit(f"  相关性已切换：CPU {', '.join(map(str, sorted(ids)))}")
            else:
                self.log.emit("  ⚠ 相关性切换失败（本机不支持）")

    def run(self):
        ok_all = True
        for item in self.items:
            src, info = item[0], item[1]
            out = item[2] if len(item) > 2 else None       # 预解析的成品路径（可缺省）
            skip = item[3] if len(item) > 3 else None      # 开始前预检已判跳过的原因
            if skip:
                # 原因已在开始前的预检里入日志；这里照常报"未完成"——批次是否
                # "全部完成"（进而「完成后关机」）必须把没存成的文件算进去
                self.fileDone.emit(str(src), False, skip)
                ok_all = False
                continue
            if self._cancel:
                self.fileDone.emit(str(src), False, "已放弃")
                ok_all = False
                continue
            self.fileStarted.emit(str(src))
            try:
                if not self._process_one(src, info, out):
                    ok_all = False
            except Exception as e:  # noqa: BLE001
                self.log.emit(f"[错误] {src.name}: {e}")
                self.fileDone.emit(str(src), False, str(e))
                ok_all = False
            if self._halt:              # 托盘退出软停：跳过剩余文件
                break
        if self._cancel:
            self.allDone.emit(False, "已放弃")
        elif self._halt:
            self.allDone.emit(False, "已停止（进度保留，重新打开可续跑）")
        else:
            self.allDone.emit(ok_all, "全部完成" if ok_all else "有文件未完成存档")

    def _on_proc(self, proc):
        self._proc = proc
        if self._pause:
            # 暂停/软停在 ffmpeg 启动前落下的竞态：段循环顶部的 pause_check 已
            # 跳过，必须等进程一起来就补终止（否则首段会跑完整段才暂停）
            try:
                proc.terminate()
            except OSError:
                pass
            return
        if self.affinity_ids:
            affinity.apply(proc, self.affinity_ids)

    def _process_one(self, src: Path, info: VideoInfo, out: Path | None = None) -> bool:
        """单文件：输出目标预检 → 像素格式预检 → 分段直编（断点续跑）→ 三项验证。

        out = 开始/提交时解析好的成品路径（输出目录 + 文件名模板，见
        crispframe.output）；None = 默认规则（源片目录 *.cf.archive-crfN）。
        失败/放弃清分片。"""
        cs = CodecSettings()              # 定版基线：svtav1 / preset4 / matroska / 10bit
        cs.canvas_blur = self.canvas_blur
        cs.crf = self.crf
        cs.container = self.container
        ext = VIDEO_CONTAINERS[self.container]["ext"]
        if out is None:
            out = resolve_output(src, cs.crf, ext, OutputSpec())
        custom_dir = path_key(out.parent) != path_key(src.parent)
        # 运行期复查：提交/开始时的预检之后可能已过几小时，盘上情况会变
        if same_file(src, out):
            self.log.emit(f"[跳过] {src.name}: 输出路径与源文件相同（归档不能覆盖源片），"
                          f"请修改输出目录或文件名")
            self.fileDone.emit(str(src), False, "输出路径与源文件相同")
            return False
        if os.path.lexists(out):
            # 存档成品不做静默覆盖（含验证未过的保留件——2026-12-06 起验证
            # 未过不再删成品）；要重编需先手动移走/删除已有文件
            self.log.emit(f"[跳过] {src.name}: 输出已存在（不覆盖，请先处理已有文件）")
            self.fileDone.emit(str(src), False, "输出已存在")
            return False
        if custom_dir:
            self.log.emit(f"  输出 → {out}")
            try:
                ensure_output_dir(out)    # 预检时已建；中途被移走也能补回
            except OutputError as e:
                self.log.emit(f"[跳过] {src.name}: {e}")
                self.fileDone.emit(str(src), False, "输出目录不可用")
                return False

        # 像素格式映射（严格元数据一致只保证表内格式）：4:2:2/4:4:4 等
        # 不支持源在此预检拒绝，不空转编码
        pix = archive_pix_fmt(probe_stream_meta(src)["pix_fmt"])
        if pix is None:
            self.log.emit(f"[跳过] {src.name}: 源像素格式超出严格一致支持范围"
                          f"（仅 yuv420p / yuv420p10le 可保持输出元数据一致），"
                          f"请用 ffmpeg 直编或先转 4:2:0")
            self.fileDone.emit(str(src), False, "源像素格式不支持")
            return False
        cs.bit_depth, _ = pix
        # 分片写在源片目录、成品写在输出目录（默认二者同盘）：各自提醒余量
        free_checks = [(src.parent, "源片盘" if custom_dir else "输出盘")]
        if custom_dir:
            free_checks.append((out.parent, "输出盘"))
        for d, label in free_checks:
            free = shutil.disk_usage(d).free
            if free < src.stat().st_size / 4:
                self.log.emit(f"⚠ {src.name}: {label}剩余 {human_size(free)}，"
                              f"建议至少留源片体积 25% 的余量")

        cont_label = VIDEO_CONTAINERS[self.container]["label"]
        self.log.emit(f"▶ {src.name}: {info.width}x{info.height}@{info.fps:.3f} "
                      f"{cs.encoding_label()} → {cont_label.split('（')[0]}"
                      f"（分段直编，每段 {run_seg_secs()}s，全流保留，色彩/时基跟随源），"
                      f"完成后自动验证")
        t0 = time.perf_counter()
        stages = StageLog(self.log.emit, lambda text, now: self.stageChanged.emit(src.name, text, now))
        try:
            with stages:
                result = run_segmented(
                    info, src, out, cs,
                    cancel_check=lambda: self._cancel or self._cancel_path == src,
                    pause_check=lambda: self._pause,
                    progress_cb=lambda d, t: self.taskProgress.emit(src.name, int(d), int(t)),
                    fps_cb=lambda fps: self.fpsTick.emit(fps),
                    log_cb=self.log.emit,
                    on_process=self._on_proc, stage_callback=stages)
        except PassthroughCanceled:
            self.log.emit(f"  {src.name}: 已放弃，分片与残件已删除")
            self.fileDone.emit(str(src), False, "已放弃")
            return False
        except OutputError as e:
            # 编码途中才暴露的输出位置问题（如输出目录被换成指回源片目录的联接点），
            # 合并前拦下：此时分片都还在，改好输出位置重跑只需补合并
            self.log.emit(f"  [错误] {e}")
            self.log.emit("  已编好的分片保留：修正输出位置后重新开始，只需补合并、不用重编")
            self.fileDone.emit(str(src), False, "输出位置失效（分片保留）")
            return False
        self._proc = None
        if result == "pause":
            self.log.emit(f"  {src.name}: 已暂停——分片保留，可随时关闭软件；"
                          f"重新加入该源片点「继续存档」即可续跑")
            self.fileDone.emit(str(src), False, "已暂停（可续跑）")
            return False
        if result != "ok":
            self.log.emit("  存档失败：分片与残件已删除（源片保留）")
            self.fileDone.emit(str(src), False, "存档失败")
            return False
        # 输出到别的目录时点名完整路径（成品不在源片旁边，得让人找得到）
        self.log.emit(f"✓ {out if custom_dir else out.name}  编码 "
                      f"{time.perf_counter() - t0:.0f}s / {human_size(out.stat().st_size)}")

        verdict = self._verify(src, out)
        pd = parts_dir(src, cs)
        if verdict == "pass":
            shutil.rmtree(pd, ignore_errors=True)   # 验证通过才清分片
            self.fileDone.emit(str(src), True, out.name)
            return True
        # 验证未过/被放弃：成品保留（2026-12-06 用户定版——校验误报不该让
        # 几小时编码白费，配合 logs/ 事后排查）。分片内容已合并进成品，清掉
        # 省空间；成品保持 .cf.archive 终名，重跑同源片会被"输出已存在"拦住，
        # 复检用 --verify-only，人工处置后再归档
        shutil.rmtree(pd, ignore_errors=True)
        where = out if custom_dir else out.name
        if verdict == "cancel":
            self.log.emit(f"  已放弃验证：成品已保留在 {where}"
                          f"（未验证，请勿直接当成品归档）")
            self.fileDone.emit(str(src), False, "已放弃验证（成品已保留）")
        else:
            self.log.emit(f"  验证未通过：成品已保留在 {where}"
                          f"（未归档，请勿直接当成品使用；可复查校验输出或"
                          f"用 --verify-only 复检）")
            self.fileDone.emit(str(src), False, "验证未通过（成品已保留）")
        return False

    def _verify(self, src: Path, out: Path) -> str:
        """返回 'pass' / 'fail' / 'cancel'。"""
        self.log.emit("  验证：体积 / 元数据 / 全量解码查错（约数分钟到半小时，可放弃）...")
        with StageLog(self.log.emit, lambda text, now: self.stageChanged.emit(src.name, text, now)) as stages:
            vr = verify_output(
                out, src, strict_metadata=True, canvas_blur=bool(self.canvas_blur), stage_callback=stages,
                progress_callback=lambda dn, t: self.taskProgress.emit(src.name, dn, t),
                cancel_check=lambda: self._cancel or self._cancel_path == src)
        for line in vr.lines + vr.failures:
            self.log.emit("  " + line)
        if vr.canceled:
            return "cancel"
        if vr.ok:
            self.log.emit("  结论: ✓ 验证全部通过，可归档")
            return "pass"
        self.log.emit("  ⚠ 验证未通过，不要删除源片！")
        return "fail"


def run_seg_secs() -> int:
    from crispframe.archive_job import SEG_SECS
    return SEG_SECS


VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".avi", ".webm", ".mov", ".ts", ".m2ts", ".flv"}


@dataclass
class _ApiGroup:
    """一次 API 批量提交 = 一个分组（组内同 crf/container/输出设置，组间串行调度）。

    entries 每项 = [job_id, 源片 Path, VideoInfo|None, 成品 Path]；成品路径在提交时
    按 output_dir / name 解析定下（crispframe.output），探测回填只改第 3 项。"""
    id: int
    crf: int
    container: str
    entries: list                 # [job_id, Path, VideoInfo|None, 输出 Path]
    probing: int = 0              # 未完成探测的条数；归零才可调度


class _ApiBridge(QObject):
    """HTTP 线程 → GUI 线程：跨线程信号自动走队列投递，槽内写任务簿/开 Worker。"""
    submitRequested = Signal(object, object)   # payload, result_q
    cancelRequested = Signal(object, object)   # job_id, result_q
    pauseRequested = Signal(object)            # result_q
    resumeRequested = Signal(object)           # result_q


class AffinityDialog(QDialog):
    """任务管理器式逐核相关性设置：每个逻辑处理器独立勾选。"""

    def __init__(self, parent, current_ids: list[int] | None):
        super().__init__(parent)
        self.setWindowTitle("设置 CPU 相关性（编码中即时生效）")
        self.selected_ids: list[int] | None = None
        try:
            p_cores, e_cores = affinity.topology()
        except Exception as e:  # noqa: BLE001
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.critical(self, "设置相关性", f"本机拓扑读取失败：{e}")
            self._all: list[int] = []
            return
        p_set, e_set = set(p_cores), set(e_cores)
        self._all = sorted(p_set | e_set)
        self._boxes: dict[int, QCheckBox] = {}
        v = QVBoxLayout(self)

        tip = QLabel("勾选允许参与编码的逻辑处理器；编码进行中确认后立即生效。"
                     "全选 = 不干预（系统默认调度）。")
        tip.setWordWrap(True)
        v.addWidget(tip)

        rows = QHBoxLayout()
        for group_name, ids in (("大核（P）", sorted(p_set)),
                                ("小核（E）", sorted(e_set))):
            gb = QGroupBox(group_name)
            gv = QGridLayout(gb)
            for r, i in enumerate(ids):
                cb = QCheckBox(f"CPU {i}")
                cb.setChecked(current_ids is None or i in current_ids)
                cb.stateChanged.connect(self._sync_ok)
                self._boxes[i] = cb
                gv.addWidget(cb, r // 2, r % 2)
            rows.addWidget(gb)
        v.addLayout(rows)

        pb = QHBoxLayout()
        for text, ids in (("全选", self._all),
                          ("全大核", p_cores),
                          ("全小核", e_cores),
                          ("反选", None)):
            b = QPushButton(text)
            b.clicked.connect(lambda _, ids=ids: self._preset(ids))
            pb.addWidget(b)
        pb.addStretch()
        v.addLayout(pb)

        bb = QHBoxLayout()
        bb.addStretch()
        ok = QPushButton("确定")
        ok.setObjectName("startBtn")
        ok.clicked.connect(self.accept)
        bb.addWidget(ok)
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        bb.addWidget(cancel)
        v.addLayout(bb)
        self._sync_ok()

    def _preset(self, ids: list[int] | None):
        if ids is None:                       # 反选
            for i, cb in self._boxes.items():
                cb.setChecked(i not in self.selected_now())
            return
        for i, cb in self._boxes.items():
            cb.setChecked(i in ids)
        self._sync_ok()

    def selected_now(self) -> list[int]:
        return [i for i, cb in self._boxes.items() if cb.isChecked()]

    def _sync_ok(self):
        for b in self.findChildren(QPushButton):
            if b.objectName() == "startBtn":
                b.setEnabled(bool(self.selected_now()))

    def accept(self):
        sel = self.selected_now()
        if not sel:
            return
        self.selected_ids = sel
        super().accept()


class _ElidedLabel(QLabel):
    """单行省略号标签：完整文本进 tooltip，显示时按可用宽度中间省略（路径两头
    都留得住）。水平 SizePolicy.Ignored——再长的路径也不会把窗口顶宽、不抢列表高度。"""
    def __init__(self):
        super().__init__()
        self._full = ""
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setFullText(self, text: str):
        self._full = text
        self.setToolTip(text)
        self._relayout()

    def fullText(self) -> str:
        return self._full

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._relayout()

    def _relayout(self):
        shown = self.fontMetrics().elidedText(
            self._full, Qt.ElideMiddle, max(1, self.width() - 2 * self.margin()))
        if shown != self.text():               # resizeEvent 里不重复触发布局
            super().setText(shown)


@dataclass
class _DisplayStage:
    name: str
    label: str
    started: float
    fps: float | None = None

    def render(self, now):
        secs = int(max(0, now - self.started))
        elapsed = f"{secs // 3600}:{(secs // 60) % 60:02d}:{secs % 60:02d}" if secs >= 3600 else f"{secs // 60}:{secs % 60:02d}"
        rate = f" · 当前 {self.fps:.1f} 帧/s" if self.fps is not None else ""
        return f"{self.label} · {elapsed}{rate}"


class ArchivePage(Canvas):
    """存档压缩页：拖入视频 + CRF 旋钮 + 暂停/放弃 + 逐核相关性 + 进度与验证日志。"""

    taskProgress = Signal(str, int, int)   # 上浮给主窗口（托盘 tooltip）
    allDone = Signal(bool, str)            # 上浮给主窗口（气泡通知/托盘退出排空）

    threadsDrained = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[tuple[Path, VideoInfo]] = []
        self._probing: set[Path] = set()
        self._probe_workers: list[ProbeWorker] = []  # 全部未退休的探测：运行中 + 等待启动
        self._probe_backlog = deque()               # (worker, 手动列表代数 / API 为 None)
        self._active_probes = 0
        self._gen = 0                  # 清空即换代：在途探测的回填按代丢弃
        self.worker: ArchiveWorker | None = None
        self._affinity_ids: list[int] | None = None   # None=不干预
        # 输出目标预演：源路径字符串 → (成品路径 | None, 原因 | None)；编码中的行
        # 冻结显示开始时定下的计划（_PLANNED_ROLE）
        self._plans: dict[str, tuple[Path | None, str | None]] = {}
        self._plans_error: str | None = None
        self._manual_outputs: list[str] = []   # 本批手动任务占用的成品路径（冲突预检）
        # 已报 allDone、但线程尚未真正结束的手动批次 Worker：最后一个引用要等 finished
        # 才能放手（见 _on_worker_finished）
        self._retiring: list[ArchiveWorker] = []
        # 文本框输入防抖：停顿 300ms 再做全列表演算
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(300)
        self._preview_timer.timeout.connect(self._sync_output_preview)
        self.setAcceptDrops(True)

        # —— API 服务状态（开关在下方 UI 行；引擎与手动任务共用） ——
        self.registry = JobRegistry()
        self.api_server: ApiServer | None = None
        self._bridge = _ApiBridge()
        self._bridge.submitRequested.connect(self._api_do_submit)
        self._bridge.cancelRequested.connect(self._api_do_cancel)
        self._bridge.pauseRequested.connect(self._api_do_pause)
        self._bridge.resumeRequested.connect(self._api_do_resume)
        self._api_groups: list[_ApiGroup] = []     # 待调度的 API 分组（FIFO）
        self._api_seq = 0
        self._api_workers: dict[ArchiveWorker, tuple[int, Path, Path]] = {}
        self._api_progress_slots: dict[ArchiveWorker, int] = {}
        self._display_stages: dict[ArchiveWorker, _DisplayStage] = {}
        self._stage_timer = QTimer(self)
        self._stage_timer.setInterval(1000)
        self._stage_timer.timeout.connect(self._refresh_stage_display)
        self._api_parallel = 1
        self._api_had_failure = False
        self._queue_paused = False                 # 引擎级暂停：冻结 API 队列调度
        self._api_stopping = False                 # 托盘退出软停：不再启动后续组

        self.dark = QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        self.setMinimumSize(810, 490)
        self._icons = []
        self._theme_mode = "system"

        def label(text, role="caption"):
            w = QLabel(text)
            w.setObjectName(role)
            return w

        def button(text, callback, symbol=None, obj="", tip=""):
            b = QPushButton(text)
            b.setObjectName(obj)
            b.setCursor(Qt.PointingHandCursor)
            if tip:
                b.setToolTip(tip)
            b.setAccessibleName(text or tip)
            if callback:
                b.clicked.connect(callback)
            if symbol:
                self._icons.append((b, symbol))
                b.setIconSize(QSize(18, 18))
            return b

        def line():
            divider = QWidget()
            divider.setFixedHeight(1)
            divider.setObjectName("divider")
            return divider

        def horizontal(parent, gap=8):
            h = QHBoxLayout()
            h.setSpacing(gap)
            parent.addLayout(h)
            return h

        layout = QVBoxLayout(self)
        layout.setContentsMargins(21, 15, 21, 16)
        layout.setSpacing(10)
        head = horizontal(layout)
        logo = QLabel()
        self._logo = logo
        logo.setFixedSize(44, 44)
        head.addWidget(logo)
        head.addWidget(label("CrispFrame", "brand"))
        head.addStretch()
        self.aff_btn = button("处理器", self._open_affinity, "cpu",
                              tip="设置 CPU 相关性，编码中即时生效")
        head.addWidget(self.aff_btn)
        self.api_button = button("API 服务", self._show_api, "api",
                                 tip="设置本机 API、端口及并行通道")
        head.addWidget(self.api_button)
        self.theme_button = button("", self._show_themes, "theme", "small", "外观：跟随系统")
        head.addWidget(self.theme_button)

        body = QHBoxLayout()
        body.setSpacing(12)
        layout.addLayout(body, 1)
        self.queue = Glass(self, "queue")
        body.addWidget(self.queue, 1)
        q = QVBoxLayout(self.queue)
        q.setContentsMargins(19, 17, 19, 13)
        q.setSpacing(9)
        tools = horizontal(q)
        self.queue_title = label("视频队列", "heading")
        tools.addWidget(self.queue_title)
        tools.addStretch()
        rm = button("移除", self._remove_selected, tip="移除选中的视频（Delete）")
        clear = button("清空", self._clear, tip="清空列表，不删除源文件")
        self._list_btns = (clear, rm)
        tools.addWidget(rm)
        tools.addWidget(clear)
        self.add_btn = button("添加视频", self._pick, "plus", "add", "选择视频（Ctrl+O）")
        tools.addWidget(self.add_btn)
        self.drop = DropButton(self)
        self.drop.clicked.connect(self._pick)
        q.addWidget(self.drop, 1)
        self.file_list = QListWidget()
        self.file_list.setAccessibleName("待归档视频")
        self.file_list.setItemDelegate(QueueDelegate(self))
        self.file_list.setSelectionMode(QListWidget.ExtendedSelection)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.file_list.setMouseTracking(True)
        self.file_list.setUniformItemSizes(True)
        self.file_list.setVisible(False)
        q.addWidget(self.file_list, 1)

        self.inspector = Glass(self)
        self.inspector.setFixedWidth(342)
        body.addWidget(self.inspector)
        right = QVBoxLayout(self.inspector)
        right.setContentsMargins(21, 18, 16, 16)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right.addWidget(scroll)
        pane = QWidget()
        pane.setObjectName("details")
        scroll.setWidget(pane)
        settings = QVBoxLayout(pane)
        settings.setContentsMargins(1, 0, 6, 0)
        settings.setSpacing(9)
        heading = horizontal(settings)
        heading.addWidget(label("归档设置", "heading"))
        heading.addStretch()
        self.encoder_tag = label("SVT-AV1", "tag")
        heading.addWidget(self.encoder_tag)
        reset = button("", self._reset_settings, "reset", "small", "恢复默认画质、容器和输出设置")
        heading.addWidget(reset)
        settings.addSpacing(2)
        crf = horizontal(settings)
        crf.addWidget(label("画质", "subtitle"))
        crf.addStretch()
        self.crf_lab = label("CRF 30", "value")
        crf.addWidget(self.crf_lab)
        self.crf_slider = QSlider(Qt.Horizontal)
        self.crf_slider.setRange(22, 35)
        self.crf_slider.setValue(30)
        self.crf_slider.setMinimumHeight(26)
        self.crf_slider.setAccessibleName("画质 CRF，越小越清晰")
        self.crf_slider.setToolTip(self._notes_text())
        self.crf_slider.valueChanged.connect(self._sync_crf)
        settings.addWidget(self.crf_slider)
        scale = horizontal(settings)
        scale.addWidget(label("更清晰"))
        scale.addStretch()
        self.crf_notes = label("均衡 · 推荐", "tag")
        scale.addWidget(self.crf_notes)
        scale.addStretch()
        scale.addWidget(label("更小体积"))
        settings.addSpacing(3)
        canvas = horizontal(settings)
        canvas.addWidget(label("背景模糊", "subtitle"))
        self.blur_box = ArchiveCombo()
        self.blur_box.setAccessibleName("背景模糊")
        self.blur_box.addItems(["关闭 · 原分辨率", "1 · 轻柔", "2 · 适中", "3 · 磨砂", "4 · 强烈"])
        self.blur_box.setToolTip("开启后使用 H.264 高保真填充，主体按原像素居中，不缩放、不裁剪。仅左右扩展至约 16:9（2160×3840 → 6828×3840），并填充同步模糊背景")
        canvas.addWidget(self.blur_box, 1)
        self._fill_index = 0
        settings.addWidget(label("输出容器", "subtitle"))
        self.container_box = ArchiveCombo()
        self.container_box.setAccessibleName("输出容器")
        self._containers = available_containers("svtav1")
        for key, spec in self._containers.items():
            self.container_box.addItem(spec["label"], key)
            self.container_box.setItemData(self.container_box.count()-1, spec["note"], Qt.ToolTipRole)
        self.container_box.setCurrentIndex(0)
        settings.addWidget(self.container_box)
        self.container_hint = label("")
        self.container_hint.setWordWrap(True)
        settings.addWidget(self.container_hint)
        self.container_box.currentIndexChanged.connect(self._container_changed)
        self._container_changed()
        settings.addWidget(line())
        settings.addWidget(label("保存到", "subtitle"))
        dest = horizontal(settings)
        self.out_dir = QLineEdit()
        self.out_dir.setAccessibleName("输出目录")
        self.out_dir.setPlaceholderText("与源视频相同的文件夹")
        self.out_dir.setClearButtonEnabled(True)
        self.out_dir.setToolTip("留空时保存在源文件夹。更换输出目录不影响已完成分片的续跑。")
        dest.addWidget(self.out_dir, 1)
        self.out_browse = button("", self._pick_out_dir, "folder", "small", "浏览输出目录")
        dest.addWidget(self.out_browse)
        settings.addWidget(label("文件名模板", "subtitle"))
        self.name_box = ArchiveCombo()
        self.name_box.setEditable(True)
        self.name_box.setAccessibleName("文件名模板")
        self.name_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.name_box.addItems(NAME_PRESETS)
        self.name_box.setCurrentIndex(-1)
        self.name_box.setEditText(DEFAULT_NAME)
        self.name_box.setToolTip("{name} 源文件名　{crf} 画质　{parent} 上级目录。自动追加扩展名。")
        settings.addWidget(self.name_box)
        self.out_preview = _ElidedLabel()
        self.out_preview.setObjectName("caption")
        settings.addSpacing(3)
        settings.addWidget(line())
        self.preview_heading = label("文件名预览", "subtitle")
        settings.addWidget(self.preview_heading)
        settings.addWidget(self.out_preview)
        settings.addStretch()
        self.tip = label(self._tip_text())
        self.tip.setWordWrap(True)
        settings.addWidget(self.tip)

        # Advanced settings remain live while the modeless dialog is closed.
        self.api_dialog = QDialog(self)
        self.api_dialog.setWindowTitle("本机 API 服务")
        self.api_dialog.setMinimumWidth(420)
        api = QVBoxLayout(self.api_dialog)
        api.setContentsMargins(22, 20, 22, 20)
        api.setSpacing(14)
        self.api_cb = Switch("启用本机 API 服务")
        self.api_cb.toggled.connect(self._api_toggle)
        self.api_cb.toggled.connect(self._refresh_api_button)
        api.addWidget(self.api_cb)
        api.addWidget(label("仅监听 127.0.0.1，供本机其他程序提交归档任务。"))
        ar = horizontal(api)
        ar.addWidget(label("监听端口", "subtitle"))
        ar.addStretch()
        self.api_port = QSpinBox()
        self.api_port.setRange(1024, 65535)
        self.api_port.setValue(8366)
        self.api_port.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.api_port.setMinimumWidth(95)
        self.api_port.setAccessibleName("API 端口")
        ar.addWidget(self.api_port)
        pr = horizontal(api)
        pr.addWidget(label("并行任务", "subtitle"))
        pr.addStretch()
        self.api_parallel = QButtonGroup(self)
        for lanes, text in ((1, "单路"), (2, "双路")):
            b = button(text, None)
            b.setCheckable(True)
            b.setChecked(lanes == self._api_parallel)
            self.api_parallel.addButton(b, lanes)
            pr.addWidget(b)
        self.api_parallel.idClicked.connect(self._set_api_parallel)
        self.api_status = label("未启用")
        self.api_status.setWordWrap(True)
        self.api_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        api.addWidget(self.api_status)
        api.addWidget(button("完成", self.api_dialog.close), 0, Qt.AlignRight)

        self.dock = Glass(self)
        layout.addWidget(self.dock)
        dock = QVBoxLayout(self.dock)
        dock.setContentsMargins(18, 14, 18, 14)
        dock.setSpacing(7)
        bar = horizontal(dock)
        self.log_btn = button("日志", None, "log", tip="展开或收起运行日志（Ctrl+L）")
        self.log_btn.setCheckable(True)
        bar.addWidget(self.log_btn)
        self.status = _ElidedLabel()
        self.status.setObjectName("status")
        self.status.setFullText("等待添加视频")
        bar.addWidget(self.status, 1)
        self.shutdown_cb = Switch("完成后关机")
        self.shutdown_cb.setToolTip("全部成功后倒计时 60 秒，可随时取消关机")
        bar.addWidget(self.shutdown_cb)
        self.abandon_btn = button("放弃", self._confirm_abandon, obj="stopBtn",
                                  tip="终止任务并丢弃未完成的编码分片")
        bar.addWidget(self.abandon_btn)
        self.pause_btn = button("暂停", self._pause, tip="暂停并保留已完成分片")
        bar.addWidget(self.pause_btn)
        self.start_btn = button("开始存档", self._start, obj="startBtn")
        bar.addWidget(self.start_btn)
        self.cancel_sd_btn = button("取消关机", self._cancel_shutdown, obj="stopBtn")
        self.cancel_sd_btn.hide()
        bar.addWidget(self.cancel_sd_btn)
        self._sd_timer: QTimer | None = None
        self.bar = QProgressBar()
        self.bar.setAccessibleName("归档进度")
        self.bar.setValue(0)
        self.progress = QWidget()
        tracks = QVBoxLayout(self.progress)
        tracks.setContentsMargins(0, 0, 0, 0)
        tracks.addWidget(self.bar)
        self.api_progress_panel = QWidget()
        progress_grid = QGridLayout(self.api_progress_panel)
        progress_grid.setContentsMargins(0, 0, 0, 0)
        progress_grid.setHorizontalSpacing(16)
        progress_grid.setVerticalSpacing(4)
        self._api_progress_items = []
        for slot in range(2):
            lane = label(f"通道 {slot + 1} · 等待任务")
            lane.setTextFormat(Qt.PlainText)
            lane.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            meter = QProgressBar()
            meter.setRange(0, 1)
            meter.setValue(0)
            progress_grid.addWidget(lane, 0, slot)
            progress_grid.addWidget(meter, 1, slot)
            progress_grid.setColumnStretch(slot, 1)
            self._api_progress_items.append((lane, meter))
        self.api_progress_panel.hide()
        tracks.addWidget(self.api_progress_panel)
        dock.addWidget(self.progress)
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.document().setMaximumBlockCount(500)   # 仅限 UI；会话文件仍收全量日志
        self.log_box.setAccessibleName("运行日志")
        self.log_box.setPlaceholderText("任务开始后，这里会显示编码和验证记录。")
        self.log_box.setMinimumHeight(64)
        self.log_box.setMaximumHeight(128)
        self.log_box.hide()
        self.log_btn.toggled.connect(self.log_box.setVisible)
        dock.addWidget(self.log_box)

        QShortcut(QKeySequence.Open, self, activated=self._pick)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self.log_btn.click)
        delete = QShortcut(QKeySequence.Delete, self.file_list, activated=rm.click)
        delete.setContext(Qt.WidgetShortcut)
        self.file_list.itemSelectionChanged.connect(self._sync_queue)
        self.container_box.setToolTip("选择输出容器。字幕和音轨的处理方式取决于容器。")
        self._apply_theme()
        self.add_btn.setFocus()
        QApplication.styleHints().colorSchemeChanged.connect(self._system_theme)
        self._sync_buttons()

        # —— 输出设置 → 成品路径预览（控件全部建好后再接信号，避免半构造期触发） ——
        # 两个文本框走防抖：每敲一个字符都全列表演算既费 CPU，逐字输入网络路径
        # （UNC / 断开的映射盘）时每次还要等系统超时；其余控件即时刷新
        self.out_dir.textChanged.connect(self._queue_output_preview)
        self.name_box.currentTextChanged.connect(self._queue_output_preview)
        self.crf_slider.valueChanged.connect(self._queue_output_preview)   # 拖动只防抖后演算
        self.blur_box.currentIndexChanged.connect(self._blur_changed)
        self.container_box.currentIndexChanged.connect(self._sync_output_preview)
        self.file_list.currentItemChanged.connect(lambda *_: self._sync_preview_label())
        self._sync_output_preview()

    def _system_theme(self, scheme):
        if self._theme_mode == "system":
            self.dark = scheme == Qt.ColorScheme.Dark
            self._apply_theme()

    def _show_themes(self):
        menu = QMenu(self)
        for mode, name in (("system", "跟随系统"), ("light", "浅色"), ("dark", "深色")):
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(self._theme_mode == mode)
            action.setData(mode)
        selected = menu.exec(self.theme_button.mapToGlobal(self.theme_button.rect().bottomLeft()))
        if selected:
            self._theme_mode = selected.data()
            self.theme_button.setToolTip("外观：" + selected.text())
            self.dark = (QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
                         if self._theme_mode == "system" else self._theme_mode == "dark")
            self._apply_theme()
        menu.deleteLater()

    def _apply_theme(self):
        self.setStyleSheet(stylesheet(self.dark))
        for b, symbol in self._icons:
            color = ("#9dcaff" if self.dark else "#125dc5") if symbol == "plus" else (
                     "#e3edff" if self.dark else "#263d61")
            b.setIcon(icon(symbol, color))
        logo = QPixmap(132, 132)
        logo.fill(Qt.transparent)
        paint = QPainter(logo)
        film(paint, QRectF(0, 0, 132, 132))
        paint.end()
        logo.setDevicePixelRatio(3)
        self._logo.setPixmap(logo)
        self.update()
        self.file_list.viewport().update()
        self.out_preview._relayout()

    def _container_changed(self, *_):
        spec = self._containers[self._container_key()]
        self.container_hint.setText(spec["note"])
        self.container_hint.setToolTip(spec["note"])

    def _blur_changed(self, level):
        previous, self._fill_index = self._fill_index, level
        if bool(previous) != bool(level):
            if level:
                self._previous_container = self.container_box.currentIndex()
                self.container_box.setCurrentIndex(self.container_box.findData("mp4"))
            else:
                self.container_box.setCurrentIndex(self._previous_container)
            self.container_box.setEnabled(not level)
            self.crf_slider.setEnabled(not level)
            self.encoder_tag.setText("H.264" if level else "SVT-AV1")
            self._sync_crf(self.crf_slider.value())
            if level:
                self.crf_lab.setText("高保真")
                self.crf_notes.setText("中心画质优先")
            if self.name_box.currentText() == CodecSettings(canvas_blur=previous).output_template():
                self.name_box.setEditText(CodecSettings(canvas_blur=level).output_template())
            self._sync_output_preview()
        self._sync_start_text()

    def _reset_settings(self):
        self.crf_slider.setValue(30)
        self.blur_box.setCurrentIndex(0)
        self.container_box.setCurrentIndex(0)
        self.out_dir.clear()
        self.name_box.setEditText(DEFAULT_NAME)
        self.flush_output_preview()

    def _show_api(self):
        self.api_dialog.show()
        self.api_dialog.raise_()
        self.api_dialog.activateWindow()

    def _refresh_api_button(self):
        self.api_button.setText("API 已开启" if self.api_server is not None else "API 服务")

    def _confirm_abandon(self):
        from PySide6.QtWidgets import QMessageBox
        if not self._workers():
            return
        answer = QMessageBox.question(
            self, "放弃本批存档？",
            "编码中的分片会被丢弃，验证中的成品会保留但未经验证。\n如需保留已完成的分片，请选择暂停。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes and self._workers():
            self._abandon()

    def _sync_queue(self):
        count = self.file_list.count()
        busy = bool(self._workers())
        self.queue_title.setText(f"视频队列 · {count}" if count else "视频队列")
        if self.queue.solid != bool(count):
            self.queue.solid = bool(count)
            self.queue.update()
        self.drop.setVisible(not count)
        self.file_list.setVisible(bool(count))
        clear, rm = self._list_btns
        clear.setVisible(bool(count))
        rm.setVisible(bool(count))
        clear.setEnabled(bool(count) and not busy)
        rm.setEnabled(bool(self.file_list.selectedItems()) and not busy)
        if not busy and count:
            msg = f"正在读取 {len(self._probing)} 个视频" if self._probing else f"已添加 {count} 个视频"
            if self._plans_error:
                msg = "输出设置有误：" + self._plans_error
            elif any(err for _, err in self._plans.values()):
                msg = "部分文件无法输出，请检查队列中的提示"
            self.status.setFullText(msg)

    def dragLeaveEvent(self, event):
        self.dragging = False
        self.drop.update()
        event.accept()

    def _queue_output_preview(self, *_):
        self._preview_timer.start()

    def flush_output_preview(self):
        """立即执行挂起的预演（测试 / 开始前需要读到最新结果时用）。"""
        self._sync_output_preview()

    # —— 文件管理 ——
    def _pick(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频", "", "视频 (*.mp4 *.mkv *.avi *.webm *.mov *.ts *.m2ts *.flv)")
        self.set_files([Path(f) for f in files])

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            self.dragging = True
            self.drop.update()
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dropEvent(self, e):
        self.dragging = False
        self.drop.update()
        e.acceptProposedAction()
        files = [Path(u.toLocalFile()) for u in e.mimeData().urls()]
        self.set_files([f for f in files if f.suffix.lower() in VIDEO_EXTS])

    def set_files(self, paths: list[Path]):
        """拖入/选择入口：入队探测，完成一个亮一个。"""
        if paths:
            self.file_list.setVisible(True)
        gen = self._gen
        for p in paths:
            if (p in self._probing or any(s == p for s, _ in self._items)
                    or self._row_of(p) >= 0):
                continue
            self._probing.add(p)
            it = QListWidgetItem()
            it.setData(Qt.UserRole, str(Path(p)))    # 键 = 源片路径；显示文本另算
            self.file_list.addItem(it)
            w = ProbeWorker([p])
            w.probed.connect(lambda ps, info, err, g=gen: self._on_probed(ps, info, err, g))
            self._queue_probe(w, gen)
        self._sync_output_preview()

    def _queue_probe(self, worker, generation):
        # 构造 QThread 不启动系统线程。等有名额才 start；两条入口共享额度。
        self._probe_workers.append(worker)
        self._probe_backlog.append((worker, generation))
        worker.finished.connect(self._on_probe_finished)
        self._dispatch_probes()

    def _dispatch_probes(self):
        while self._probe_backlog and self._active_probes < _MAX_ACTIVE_PROBES:
            worker, gen = self._probe_backlog.popleft()
            if self._api_stopping or (gen is not None and gen != self._gen):
                self._probe_workers.remove(worker)
                worker.deleteLater()  # 未 start，无须 wait；旧一代的回填也不该再发送
                continue
            self._active_probes += 1
            worker.start()

    def _on_probe_finished(self):
        # 在页面所属线程释放。不要用默认参数捕获发信者，否则信号会间接持有自己。
        worker = self.sender()
        worker.wait()
        self._probe_workers.remove(worker)
        worker.deleteLater()
        self._active_probes -= 1
        self._dispatch_probes()
        if not self.is_draining():
            self.threadsDrained.emit()

    def is_draining(self) -> bool:
        return bool(self._retiring or self._probe_workers)

    def _on_probed(self, path_str: str, info, err: str, gen: int = -1):
        p = Path(path_str)
        if gen != self._gen:
            return                     # 旧代回填不能移除新一轮同名路径的“探测中”
        self._probing.discard(p)
        if err:
            self._take_item(p)
            self._gui_log(f"[跳过] {err}")
            return
        self._items.append((p, info))
        self._sync_start_text()
        # 断点探测：同 CRF/容器设置的分片目录存在 → 提示续跑
        cs = CodecSettings()
        cs.crf = self.crf_slider.value()
        cs.container = self._container_key()
        cs.canvas_blur = self.blur_box.currentIndex()
        if parts_dir(p, cs).exists():
            self._gui_log(f"[续跑] {p.name}: 发现未完成的存档分片，"
                                f"点「继续存档」将从断点继续（CRF/容器需与上次一致）")
        self._sync_buttons()

    def _row_of(self, p: Path) -> int:
        """源片路径 → 列表行号（-1 = 不在）。列表按 Qt.UserRole 存路径键控——
        显示文本可能带第二行成品路径，不能拿文本匹配。"""
        key = str(Path(p))
        for r in range(self.file_list.count()):
            if self.file_list.item(r).data(Qt.UserRole) == key:
                return r
        return -1

    def _take_item(self, p: Path):
        while (r := self._row_of(p)) >= 0:
            self.file_list.takeItem(r)
        self._sync_output_preview()

    def _remove_selected(self):
        for it in self.file_list.selectedItems():
            p = Path(it.data(Qt.UserRole))
            if p in self._probing:
                continue    # 探测中的无法取消，等回填后再移除
            self._items = [x for x in self._items if x[0] != p]
            self.file_list.takeItem(self.file_list.row(it))
        self._sync_buttons()
        self._sync_output_preview()
        if not self.file_list.count():
            self.status.setFullText("等待添加视频")

    def _clear(self):
        self._gen += 1                 # 在途探测的回填按代丢弃，防"隐形"文件
        self._items.clear()
        self._probing.clear()
        self.file_list.clear()
        self.file_list.setVisible(False)
        self._sync_buttons()
        self._sync_output_preview()
        self.drop.setVisible(True)
        if not self._workers():
            self.status.setFullText("等待添加视频")

    def is_busy(self) -> bool:
        """主窗口托盘保活判断：任务运行中或 API 队列有待跑组 = True。"""
        return self.worker is not None or bool(self._api_workers) or bool(self._api_groups)

    def prepare_exit(self):
        self._api_stopping = True
        self.setEnabled(False)
        self._cancel_shutdown(silent=True)

    def halt(self):
        """托盘退出软停（主窗口调用）：当前段结束后停止，分片保留可续跑；
        API 待跑分组一并取消（重开软件重新提交即可从分片续跑）。"""
        run_log().info("托盘退出软停：清空 %d 个排队组", len(self._api_groups))
        self._api_stopping = True
        for g in self._api_groups:
            for e in g.entries:
                r = self.registry.get(e[0])
                if r and r.state in ("queued", "running"):
                    self.registry.finish(e[0], "canceled", "应用退出，任务未执行")
        self._api_groups.clear()
        self._api_sync_status()
        workers = self._workers()
        if workers:
            for worker in workers:
                worker.halt()
        else:
            # 引擎空闲（只有排队组被清）：不会有 allDone 回来，必须直发终结
            # 信号，否则 gui.py 的 _quit_pending 永不解锁、退出按钮永久卡死
            self.allDone.emit(False, "已停止（队列已清空）")

    def _sync_buttons(self):
        busy = bool(self._workers())
        self._sync_progress_display()
        self.start_btn.setEnabled(bool(self._items) and not busy)
        for b in self._list_btns:
            b.setEnabled(bool(self._items) and not busy)
        self.pause_btn.setVisible(busy)
        self.pause_btn.setEnabled(busy)
        self.start_btn.setVisible(not busy)
        self.progress.setVisible(busy)
        self._sync_queue()
        self.abandon_btn.setVisible(busy)
        self.abandon_btn.setEnabled(busy)

    # —— 设置 ——
    def _notes_text(self) -> str:
        return "  ".join(f"{v}={n}" for v, n in sorted(_CRF_NOTES.items())) + \
               "（越小质量越高、体积越大；默认 30 是挂机存档甜点）"

    def _tip_text(self) -> str:
        return "自动验证通过前，请保留源视频。"

    def _container_key(self) -> str:
        return self.container_box.currentData() or "matroska"

    def _sync_crf(self, v: int):
        self.crf_lab.setText(f"CRF {v}")
        self.crf_notes.setText("均衡 · 推荐" if v == 30 else "偏重画质" if v < 30 else "偏重体积")

    # —— 输出目标（目录 + 文件名模板 → 成品路径；规则与校验在 crispframe.output） ——
    def _pick_out_dir(self):
        d = QFileDialog.getExistingDirectory(self, "选择输出目录", self.out_dir.text() or "")
        if d:
            self.out_dir.setText(d)

    def _output_spec(self) -> OutputSpec:
        return OutputSpec(dir=self.out_dir.text(), name=self.name_box.currentText())

    def _target_ext(self) -> str:
        return VIDEO_CONTAINERS[self._container_key()]["ext"]

    def _claimed_outputs(self) -> dict[str, str]:
        """已被占用的成品路径 → 占用者（在队 API 任务 + 本批手动任务）。
        输出目录可自定义后，不同源片可能撞到同一路径，提交/开始前据此拦冲突。"""
        seed = self._claimed_api_outputs()
        for o in self._manual_outputs:
            seed.setdefault(path_key(o), "本会话手动任务")
        return seed

    def _claimed_api_outputs(self) -> dict[str, str]:
        return {path_key(o): f"任务 #{jid}" for jid, o in self.registry.active_outputs()}

    def _checked_spec(self) -> OutputSpec | None:
        """读取并校验输出设置；不合法时日志点名、返回 None（本次开始中止）。"""
        spec = self._output_spec()
        try:
            validate_spec(spec)
        except OutputError as e:
            self._gui_log(f"[提示] 未开始存档——{e}")
            return None
        return spec

    def _sync_output_preview(self):
        """输出设置一变就全列表演算（纯计算，不动盘上任何东西）：每行标出成品
        路径或被跳过的原因；编码中的行冻结显示开始时定下的计划。"""
        self._preview_timer.stop()           # 本次已是最新的，挂起的防抖作废
        spec = self._output_spec()
        listings = DirListings()             # 目录清单只取一次，逐行判断纯查表
        try:
            validate_spec(spec)
            check_output_dir(spec, listings)   # 输出目录只探这一次（见 check_output_dir）
            self._plans_error = None
        except OutputError as e:
            self._plans_error = str(e)
        rows = [self.file_list.item(r) for r in range(self.file_list.count())]
        plans: dict[str, tuple[Path | None, str | None]] = {}
        # 占用簿只种 API 任务的成品：手动在跑批次的成品就是下面的"计划行"，
        # 由计划行自己 claim（种进去会自己和自己撞）
        claims = TargetClaims(self._claimed_api_outputs())
        sources = {}                       # 本批源片：成品不得落在它们任何一个上
        for it in rows:
            p = Path(it.data(Qt.UserRole))
            sources[path_key(p)] = p.name
        # 先登记全部计划行（编码中的批次先占位），再演算其余行——两遍混在一起会
        # 让排在前面的非计划行先占到位，轮到计划行时自己撞自己
        for it in rows:
            planned = it.data(_PLANNED_ROLE)
            if planned:
                plans[it.data(Qt.UserRole)] = (Path(planned), None)
                claims.force(Path(planned), Path(it.data(Qt.UserRole)).name)   # 路径实际已被它占着
        if self._plans_error is None:
            for it in rows:
                sp = it.data(Qt.UserRole)
                if sp in plans:
                    continue
                try:
                    out = plan_output(Path(sp), self.crf_slider.value(), self._target_ext(),
                                      spec, claims=claims, batch_sources=sources,
                                      create_dir=False, exists=listings.has)
                    claims.claim(out, Path(sp).name)
                    plans[sp] = (out, None)
                except OutputError as e:
                    plans[sp] = (None, str(e))
        else:
            for it in rows:
                plans.setdefault(it.data(Qt.UserRole), (None, None))
        self._plans = plans
        custom = self._plans_error is None and is_custom(spec)
        for it in rows:
            self._render_item(it, custom)
        self._sync_preview_label()

    def _render_item(self, it: QListWidgetItem, custom: bool):
        """默认输出时列表与从前一样只显示源片路径；自定义后每行多一行「→ 成品」。
        编码中的行不管当前设置如何，都显示开始时定下的计划。"""
        sp = it.data(Qt.UserRole)
        show_target = custom or it.data(_PLANNED_ROLE) is not None
        out, err = self._plans.get(sp, (None, None))
        if err:
            it.setText(f"{sp}\n⚠ {err}")
            it.setToolTip(f"{sp}\n{err}")
            it.setForeground(QColor(_WARN_COLOR))
        elif out is not None and show_target:
            it.setText(f"{sp}\n→ {out}")
            it.setToolTip(f"{sp}\n→ {out}")
            it.setData(Qt.ForegroundRole, None)
        else:
            it.setText(sp)
            it.setToolTip(f"{sp}\n→ {out}" if out is not None else sp)
            it.setData(Qt.ForegroundRole, None)

    def _sync_preview_label(self):
        """预览行跟随当前选中的文件（没有选中 = 第一行；空列表 = 示例）。"""
        cur = self.file_list.currentItem() or (
            self.file_list.item(0) if self.file_list.count() else None)
        if self._plans_error is not None:
            text, color = f"⚠ 输出设置有误：{self._plans_error}", _WARN_COLOR
        elif cur is None:
            spec = self._output_spec()
            try:
                # 示例源片带一级文件夹：含 {parent} 的模板才演算得出来
                sample = resolve_output(Path("示例文件夹") / "示例.mkv",
                                        self.crf_slider.value(), self._target_ext(),
                                        spec).name
                d = normalize_dir(spec.dir)
                text = "输出 → " + (os.path.join(str(d), sample) if d
                                   else os.path.join("源文件所在目录", sample))
                color = _PREVIEW_COLOR
            except OutputError as e:      # 与具体源片无关的模板问题（如保留设备名）
                text, color = f"⚠ {e}", _WARN_COLOR
        else:
            out, err = self._plans.get(cur.data(Qt.UserRole), (None, None))
            if err:
                text, color = f"⚠ {err}", _WARN_COLOR
            else:
                text, color = f"输出 → {out}", _PREVIEW_COLOR
            n_bad = sum(e is not None for _, e in self._plans.values())
            if n_bad:
                text += f"　（{n_bad} 个文件的输出目标有问题，开始时会被跳过）"
                color = _WARN_COLOR
        self.preview_heading.setText("输出提示" if color == _WARN_COLOR else "保存位置预览")
        self.out_preview.setFullText(text)
        style = "warning" if color == _WARN_COLOR else "caption"
        if self.out_preview.objectName() != style:
            self.out_preview.setObjectName(style)
            self.out_preview.style().unpolish(self.out_preview)
            self.out_preview.style().polish(self.out_preview)
        self._sync_queue()

    # —— 相关性 ——
    def _open_affinity(self):
        dlg = AffinityDialog(self, self._affinity_ids)
        if dlg.exec() and dlg.selected_ids:
            self._affinity_ids = dlg.selected_ids
            self._gui_log(f"相关性：CPU {', '.join(map(str, sorted(self._affinity_ids)))}"
                                f"（{'已即时生效' if self._workers() else '下一段起生效'}）")
            for worker in self._workers():
                worker.set_affinity(self._affinity_ids)

    def _workers(self):
        return ([self.worker] if self.worker else []) + list(self._api_workers)

    def _set_api_parallel(self, lanes: int):
        self._api_parallel = lanes
        self._api_maybe_start()
        self._api_sync_status()
        self._sync_progress_display()

    def _sync_progress_display(self):
        dual = self.worker is None and (self._api_parallel == 2 or len(self._api_workers) == 2)
        self.api_progress_panel.setVisible(dual)
        self.bar.setVisible(not dual)
        if not dual and len(self._api_progress_slots) == 1:
            slot = next(iter(self._api_progress_slots.values()))
            _, lane_bar = self._api_progress_items[slot]
            self.bar.setRange(0, lane_bar.maximum())
            self.bar.setValue(lane_bar.value())

    # —— 运行 ——
    def _on_stage(self, name: str, label: str, started: float):
        worker = self.sender()
        if worker not in self._workers():
            return
        self._display_stages[worker] = _DisplayStage(name, label, started)
        slot = self._api_progress_slots.get(worker)
        if slot is not None:
            lane = self._api_workers[worker]
            self.registry.set_progress(lane[0], 0, 0)
            self.registry.set_fps(lane[0], 0)
            self._api_progress_items[slot][1].setRange(0, 0)
        if self.api_progress_panel.isHidden():
            self.bar.setRange(0, 0)       # 未观测到进度，不把上一阶段的 100% 冒充当前进度
        if not self._stage_timer.isActive():
            self._stage_timer.start()
        self._refresh_stage_display()

    def _refresh_stage_display(self):
        if not self._display_stages:
            self._stage_timer.stop()
            return
        now = time.perf_counter()
        active = []
        for worker, state in self._display_stages.items():
            detail = state.render(now)
            active.append(detail)
            slot = self._api_progress_slots.get(worker)
            if slot is not None:
                self._api_progress_items[slot][0].setText(f"通道 {slot + 1} · {state.name} · {detail}")
        title = active[0] if len(active) == 1 else f"{len(active)} 个任务 · 各通道进度见下方"
        self.window().setWindowTitle("CrispFrame — " + title)

    def _on_fps(self, fps: float):
        worker = self.sender()
        state = self._display_stages.get(worker)
        if state is not None:
            state.fps = fps
            self._refresh_stage_display()
        lane = self._api_workers.get(worker)
        if lane:
            self.registry.set_fps(lane[0], fps)

    def _gui_log(self, msg: str):
        """GUI 日志框 + 会话文件双写（内存框关窗即失，文件保留 1 天）。"""
        box = self.log_box
        box.append(msg)
        self.status.setFullText(msg.replace("\n", " "))
        run_log().info(msg)

    def _on_worker_log(self, msg: str):
        self._gui_log(msg)

    def _on_task_progress(self, name: str, dn: int, t: int):
        worker = self.sender()
        lane = self._api_workers.get(worker)
        if lane:
            self.registry.set_progress(lane[0], dn, t)
            _, lane_bar = self._api_progress_items[self._api_progress_slots[worker]]
            if t:
                lane_bar.setMaximum(t)
                lane_bar.setValue(dn)
            if not self.api_progress_panel.isHidden():
                return
        if t:
            self.bar.setMaximum(t)
            self.bar.setValue(dn)

    def _start(self):
        if self._api_stopping or self._workers() or not self._items:
            return
        spec = self._checked_spec()
        if spec is None:
            return
        listings = DirListings()
        try:
            # 输出目录只探这一次（顺手建出来）：不可达的网络路径上逐行访问会冻住
            # 界面几十秒到几分钟
            check_output_dir(spec, listings, create=True)
        except OutputError as e:
            self._gui_log(f"[提示] 未开始存档——{e}")
            return
        crf, ext = self.crf_slider.value(), self._target_ext()
        # 按列表显示顺序处理（_items 是探测完成顺序，谁先探完是随机的）：冲突时
        # "先到者产出"必须是用户看得见的那一行，也与预览逐行标出的一致
        row_of = {self.file_list.item(r).data(Qt.UserRole): r
                  for r in range(self.file_list.count())}
        batch = sorted(list(self._items),
                       key=lambda x: row_of.get(str(Path(x[0])), len(row_of)))
        # 开始前预检（逐文件）：解析成品路径、不覆盖源片/已有成品、批内不撞路径、
        # 输出目录可建。有问题的文件当场在日志点名原因，并随批次交给 Worker 报
        # "未完成"（留在列表里便于改设置后重跑）——不能在这里悄悄剔除，否则其余
        # 文件全成功会报"全部完成"并放行「完成后关机」
        claims = TargetClaims(self._claimed_outputs())
        batch_sources = {path_key(s): s.name for s, _ in batch}
        ready: list[tuple] = []
        for src, info in batch:
            try:
                out = plan_output(src, crf, ext, spec, claims=claims,
                                  batch_sources=batch_sources,
                                  create_dir=False, exists=listings.has)
            except OutputError as e:
                self._gui_log(f"[跳过] {src.name}: {e}")
                ready.append((src, info, None, str(e)))
                continue
            claims.claim(out, src.name)
            r = self._row_of(src)
            if r >= 0:
                self.file_list.item(r).setData(_PLANNED_ROLE, str(out))
            ready.append((src, info, out, None))
        self._sync_output_preview()
        self._manual_outputs = [str(i[2]) for i in ready if i[2] is not None]
        self._queue_paused = False         # 手动开始 = 显式恢复引擎
        self._api_begin_worker(ready, crf, self._container_key())

    def _api_begin_worker(self, items: list[tuple], crf: int, container: str):
        """手动/API 共用的 Worker 启动与信号接线。"""
        self._cancel_shutdown(silent=True)
        self._base_title = self.window().windowTitle()
        self.worker = ArchiveWorker(items, crf, container,
                                    affinity_ids=self._affinity_ids)
        self.worker.canvas_blur = self.blur_box.currentIndex()
        self.worker.taskProgress.connect(self._on_task_progress)
        self.worker.stageChanged.connect(self._on_stage)
        self.worker.fpsTick.connect(self._on_fps)
        self.worker.log.connect(self._on_worker_log)
        self.worker.fileDone.connect(self._on_file_done)
        self.worker.allDone.connect(self._on_all_done)
        self.worker.finished.connect(self._on_worker_finished)
        self.worker.taskProgress.connect(self.taskProgress)   # 上浮（托盘 tooltip）
        self._sync_buttons()
        self.status.setFullText("正在准备归档…")
        self.bar.setValue(0)
        self.worker.start()

    def _on_file_done(self, name: str, ok: bool, msg: str):
        worker = self.sender()
        self._display_stages.pop(worker, None)
        lane = self._api_workers.get(worker)
        if lane:
            jid, source, _ = lane
            rec = self.registry.get(jid)
            if rec and rec.state != "canceled":
                state = ("done" if ok else "paused" if "暂停" in msg else
                         "canceled" if "放弃" in msg else
                         "skipped" if any(k in msg for k in (
                             "输出已存在", "像素格式", "输出路径", "输出目录")) else "failed")
                run_log().info("任务终态 %s：%s（%s）", state, source, msg)
                # Unmeasurable verification stages report 0/0 while running.
                # On success publish the actual probed source duration atomically
                # with the terminal state, not the last stage's unknown progress.
                completed_s = (worker.items[0][1].duration
                               if state == "done" and worker.items else None)
                self.registry.finish(jid, state, msg, completed_s=completed_s)
            self._api_sync_status()
            return
        if ok:
            # 完成的文件移出列表（产物已落盘），未完成的留在列表便于重跑。
            # name 是源片全路径——列表按路径键控，只拿 basename 匹配不上，
            # 行就会一直留在列表里
            p = Path(name)
            self._items = [x for x in self._items if x[0] != p]
            self._take_item(p)
        elif "暂停" in msg or "放弃" in msg:
            self._sync_start_text()

    def _on_all_done(self, ok: bool, msg: str):
        if self.worker is not None:
            self._retiring.append(self.worker)   # 等 finished 再放手（_on_worker_finished）
        self.worker = None
        self._manual_outputs = []
        # 本批结束：没跑完的行回到实时演算（编码期间冻结显示的是开始时的计划）
        for r in range(self.file_list.count()):
            self.file_list.item(r).setData(_PLANNED_ROLE, None)
        self._sync_output_preview()
        self._finish_workers(ok, msg)

    def _on_worker_finished(self):
        """手动批次的线程真正结束了，才放开它的最后一个引用。

        allDone 是 run() 的最后一句发出的，主线程处理它时往往早于线程退出。此时若把
        引用放光，run() 返回后在还没完全退出时析构自己——这是 Qt 的致命错误
        （"QThread: Destroyed while thread is still running"，进程当场退出），
        时序相关所以偶发。finished 到达时线程已在收尾，这时析构才是安全的。"""
        w = self.sender()
        if w in self._retiring:
            w.wait()
            self._retiring.remove(w)
            w.deleteLater()
            if not self.is_draining():
                self.threadsDrained.emit()

    def _finish_workers(self, ok: bool, msg: str):
        self._gui_log(f"— {msg} —")
        if self._workers():
            self._sync_buttons()
            if not self._queue_paused and not self._api_stopping:
                self._api_requeue_paused()
                self._api_maybe_start()
            self._api_sync_status()
            return
        self._sync_buttons()
        self.status.setFullText(msg)
        self._stage_timer.stop()
        self._display_stages.clear()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        self.window().setWindowTitle(getattr(self, "_base_title", "CrispFrame — 视频归档压缩"))
        self.start_btn.setText("开始存档")
        if not self._queue_paused and not self._api_stopping:
            # 排空窗口里 resume 迟到的 paused 任务一并重排（Reviewer M2）；
            # 手动批次结束（点过开始=显式恢复引擎）同样让位给排队组
            self._api_requeue_paused()
            self._api_maybe_start()
        self.allDone.emit(ok, msg)          # 上浮（气泡通知/托盘退出排空）
        # 整个队列排空（无待跑组且未拉起下一组）才算"全部完成"，才允许关机倒计时
        if not self.is_busy() and not self.registry.paused_records():
            if ok and not self._api_stopping and not self._api_had_failure and self.shutdown_cb.isChecked():
                self._begin_shutdown_countdown()
            self._api_had_failure = False
        self._api_sync_status()

    # —— 自动关机 ——
    def _begin_shutdown_countdown(self, seconds: int = 60):
        self._shutdown_left = seconds
        self._gui_log(f"全部完成：{seconds} 秒后自动关机"
                            f"（点「取消关机」可中止）")
        self.cancel_sd_btn.setVisible(True)
        self._sync_shutdown_btn()
        self._sd_timer = QTimer(self)
        self._sd_timer.setInterval(1000)
        self._sd_timer.timeout.connect(self._shutdown_tick)
        self._sd_timer.start()

    def _sync_shutdown_btn(self):
        self.cancel_sd_btn.setText(f"取消关机（{self._shutdown_left}s）")

    def _shutdown_tick(self):
        self._shutdown_left -= 1
        if self._shutdown_left <= 0:
            self._cancel_shutdown(silent=True)
            self._gui_log("正在关机…")
            subprocess.run(["shutdown", "/s", "/t", "0"],
                           capture_output=True, **SUBPROC_FLAGS)
            return
        self._sync_shutdown_btn()

    def _cancel_shutdown(self, silent: bool = False):
        if self._sd_timer is not None:
            self._sd_timer.stop()
            self._sd_timer = None
        self.cancel_sd_btn.setVisible(False)
        if not silent:
            self._gui_log("已取消自动关机")

    # —— API 服务（HTTP 桥接 + 分组调度；服务本体在 crispframe.api_server） ——
    def _api_toggle(self, checked: bool):
        if checked:
            self.api_port.setEnabled(False)
            try:
                self._api_start_server(self.api_port.value())
            except OSError as e:
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.critical(self, "API 服务", f"端口绑定失败（可能被占用）：{e}")
                self.api_cb.blockSignals(True)
                self.api_cb.setChecked(False)
                self.api_cb.blockSignals(False)
                self.api_port.setEnabled(True)
        else:
            if self.api_server is not None:
                self.api_server.stop()
                self.api_server = None
                run_log().info("API 服务停止")
            self.api_port.setEnabled(True)
            self.api_status.setText("未启用")

    def _api_start_server(self, port: int):
        """启 HTTP 服务（port=0 → 系统分配临时端口，测试用）。"""
        srv = ApiServer(
            port, self.registry,
            submit_cb=self._blocking_cb(self._bridge.submitRequested),
            cancel_cb=self._blocking_cb(self._bridge.cancelRequested),
            pause_cb=self._blocking_cb(self._bridge.pauseRequested),
            resume_cb=self._blocking_cb(self._bridge.resumeRequested),
            parallel_cb=lambda: self._api_parallel)
        srv.start()
        self.api_server = srv
        run_log().info("API 服务启动：127.0.0.1:%d", srv.port)
        self._api_sync_status()

    def _blocking_cb(self, signal):
        """HTTP 线程调用：发队列信号给 GUI 线程并阻塞等结果（ApiError 原样上抛）。"""
        def cb(*args):
            q: queue.Queue = queue.Queue(1)
            signal.emit(*args, q)
            try:
                result = q.get(timeout=CALL_TIMEOUT)
            except queue.Empty as e:
                raise TimeoutError(f"GUI 线程 {CALL_TIMEOUT}s 未响应") from e
            if isinstance(result, ApiError):
                raise result
            return result
        return cb

    def _api_do_submit(self, payload, result_q):
        resp = None
        try:
            resp = self._api_submit(payload)
        except Exception as e:  # noqa: BLE001
            resp = e if isinstance(e, ApiError) else ApiError(500, str(e))
        result_q.put(resp)

    def _api_submit(self, payload: dict) -> dict:
        """提交批量（GUI 线程）：文件系统级预检 → 建任务 → 入组 → 探测 → 调度。"""
        if self._api_stopping:
            raise ApiError(409, "应用正在退出，不再接受新任务")
        crf = int(payload.get("crf", 30))
        container = payload.get("container", "matroska")
        files = [Path(f) for f in payload["files"]]
        ext = VIDEO_CONTAINERS[container]["ext"]
        # 输出设置（空 = 默认）：语法与绝对路径已在 HTTP 侧校验（400）；这里是逐文件
        # 的落盘预检——渲染文件名、不盖源片与已有成品、不撞在队任务、输出目录可建。
        # 输出目录只探一次：不可达时整单拒绝（一次系统超时，而不是每个文件等一遍）。
        # 建目录推迟到第一个预检过关的文件之后——整单都被跳过时不留空目录
        listings = DirListings()
        try:
            spec = OutputSpec(dir=payload.get("output_dir"),
                              name=payload.get("name") or DEFAULT_NAME)
            validate_spec(spec)
            make_dir = check_output_dir(spec, listings) == "absent"
        except OutputError as e:
            raise ApiError(400, str(e)) from None
        d = normalize_dir(spec.dir)
        spec = OutputSpec(dir=str(d) if d else None, name=spec.name)
        self._api_seq += 1
        group = _ApiGroup(self._api_seq, crf, container, [])
        jobs, skipped = [], []
        active = self.registry.active_paths()
        claims = TargetClaims(self._claimed_outputs())
        batch_sources = {path_key(p): p.name for p in files if p.exists()}
        gui_paths = {x[0] for x in self._items} | self._probing
        seen: set[str] = set()
        for p in files:
            sp = str(p)
            reason = None
            if not p.exists():
                reason = "文件不存在"
            elif p.suffix.lower() not in VIDEO_EXTS:
                reason = f"不支持的扩展名：{p.suffix or '（无）'}"
            elif sp in seen:
                reason = "同批次内重复路径"
            elif sp in active or p in gui_paths:
                reason = "已在本会话队列/列表中"
            else:
                try:
                    out = plan_output(p, crf, ext, spec, claims=claims,
                                      batch_sources=batch_sources,
                                      create_dir=False, exists=listings.has)
                    if make_dir:                   # 预检过关才建目录，且只建一次
                        check_output_dir(spec, create=True)
                        make_dir = False
                except OutputError as e:
                    reason = str(e)
            if reason:
                skipped.append({"path": sp, "reason": reason})
                continue
            seen.add(sp)
            out = out if out.is_absolute() else Path.cwd() / out
            jid = self.registry.create(sp, group.id, crf, container,
                                       spec.dir or "", spec.name, str(out))
            claims.claim(out, f"任务 #{jid}")
            group.entries.append([jid, p, None, out])
            group.probing += 1
            rec = self.registry.get(jid)
            jobs.append(rec.to_dict() if rec else {"id": jid, "path": sp})
            self._api_probe(group, jid, p)
        if group.entries:
            self._api_groups.append(group)
            self._api_maybe_start()
        self._gui_log(f"API 提交组 #{group.id}：入队 {len(jobs)} / 跳过 {len(skipped)}")
        self._api_sync_status()
        return {"group_id": group.id, "jobs": jobs, "skipped": skipped}

    def _api_probe(self, group: _ApiGroup, jid: int, p: Path):
        """入组条目的轻量探测（VideoInfo 是 Worker 启动的必要条件）。"""
        w = ProbeWorker([p])
        w.probed.connect(lambda ps, info, err, g=group, j=jid:
                         self._on_api_probed(g, j, Path(ps), info, err))
        self._queue_probe(w, None)

    def _on_api_probed(self, group: _ApiGroup, jid: int, p: Path, info, err: str):
        r = self.registry.get(jid)
        if r is not None and r.state == "queued":
            if err:
                self.registry.finish(jid, "failed", err)
                self._gui_log(f"[API 跳过] {p.name}: {err}")
            else:
                for e in group.entries:
                    if e[0] == jid:
                        e[2] = info
                        break
        # probing 计数无条件递减：任务可能在探测期间被取消/接管（守卫只跳过
        # 记账）——漏减会让分组永远"探测中"，堵死整条调度队列
        group.probing -= 1
        if group.probing <= 0 and group in self._api_groups:
            self._api_maybe_start()
        self._api_sync_status()

    def _api_maybe_start(self):
        """按 FIFO 将就绪文件派发给空闲的 API Worker。"""
        if self._api_stopping or self.worker is not None or self._queue_paused:
            return
        while self._api_groups and len(self._api_workers) < self._api_parallel:
            g = self._api_groups[0]
            if g.probing > 0:
                return
            g.entries = [e for e in g.entries
                         if (record := self.registry.get(e[0])) and record.state == "queued"]
            if not g.entries:
                self._api_groups.pop(0)
                continue
            jid, source, info, output = g.entries[0]     # 成品路径提交时已定（output_dir / name）
            output = Path(output)
            if any(source == p or output == archived for _, p, archived in self._api_workers.values()):
                return
            g.entries.pop(0)
            if not g.entries:
                self._api_groups.pop(0)
            self._api_start_worker(jid, source, info, output, g)

    def _api_start_worker(self, jid, source, info, output, group):
        self._cancel_shutdown(silent=True)
        if not self._api_workers:
            self._base_title = self.window().windowTitle()
        worker = ArchiveWorker([(source, info, Path(output))], group.crf, group.container,
                               self._affinity_ids)
        self._api_workers[worker] = jid, source, output
        slot = next(i for i in range(2) if i not in self._api_progress_slots.values())
        self._api_progress_slots[worker] = slot
        label, lane_bar = self._api_progress_items[slot]
        label.setText(f"通道 {slot + 1} · {source.name}")
        label.setToolTip(str(source))
        lane_bar.setRange(0, 1)
        lane_bar.setValue(0)
        worker.taskProgress.connect(self._on_task_progress)
        worker.taskProgress.connect(self.taskProgress)
        worker.stageChanged.connect(self._on_stage)
        worker.fpsTick.connect(self._on_fps)
        worker.log.connect(self._on_worker_log)
        worker.fileDone.connect(self._on_file_done)
        worker.finished.connect(self._api_worker_finished)
        self.registry.mark_running(jid)
        self._gui_log(f"— API 批次 #{group.id} 开始任务 #{jid} —")
        self._sync_buttons()
        self._api_sync_status()
        worker.start()

    def _api_worker_finished(self):
        worker = self.sender()
        worker.wait()
        self._display_stages.pop(worker, None)
        jid, _, _ = self._api_workers.pop(worker)
        slot = self._api_progress_slots.pop(worker)
        label, lane_bar = self._api_progress_items[slot]
        label.setText(f"通道 {slot + 1} · 等待任务")
        label.setToolTip("")
        lane_bar.setRange(0, 1)
        lane_bar.setValue(0)
        rec = self.registry.get(jid)
        if rec and rec.state == "running":
            self.registry.finish(jid, "failed", "存档线程未报告结果")
            rec = self.registry.get(jid)
        worker.deleteLater()
        ok = bool(rec and rec.state == "done")
        if not rec or rec.state in {"failed", "canceled", "skipped"}:
            self._api_had_failure = True
        msg = ("已停止（进度保留，重新打开可续跑）" if self._api_stopping
               else "任务完成" if ok else "有文件未完成存档")
        self._finish_workers(ok, msg)

    def _api_do_cancel(self, job_id, result_q):
        resp = None
        try:
            resp = self._api_cancel(int(job_id))
        except Exception as e:  # noqa: BLE001
            resp = e if isinstance(e, ApiError) else ApiError(500, str(e))
        result_q.put(resp)

    def _api_cancel(self, jid: int) -> dict:
        rec = self.registry.get(jid)
        if rec is None:
            raise ApiError(404, f"任务不存在：{jid}")
        if rec.state in TERMINAL_STATES:
            raise ApiError(409, f"任务已结束（{rec.state}），无法取消")
        if rec.state == "running":
            for worker, (active_id, path, _) in self._api_workers.items():
                if active_id == jid:
                    worker.cancel_file(path)
                    break
        else:
            for g in self._api_groups:
                before = len(g.entries)
                g.entries = [e for e in g.entries if e[0] != jid]
                if len(g.entries) != before:
                    break
        self.registry.finish(jid, "canceled", "已取消")
        self._gui_log(f"API 取消任务 #{jid}：{Path(rec.path).name}")
        self._api_sync_status()
        return {"id": jid, "state": "canceled"}

    def _api_do_pause(self, result_q):
        self._pause()                    # 与手动暂停同一语义：终止当前段 + 冻结引擎
        result_q.put({"paused": True})

    def _api_do_resume(self, result_q):
        resp = None
        try:
            resp = self._api_resume()
        except Exception as e:  # noqa: BLE001
            resp = e if isinstance(e, ApiError) else ApiError(500, str(e))
        result_q.put(resp)

    def _api_resume(self) -> dict:
        """恢复引擎：paused 任务按原参数重排队（分片指纹一致 → 断点续跑）。"""
        if self._api_stopping:
            raise ApiError(409, "应用正在退出，不再恢复任务")
        self._queue_paused = False
        requeued = self._api_requeue_paused()
        self._gui_log(f"API 恢复：重排 {len(requeued)} 个 paused 任务")
        self._api_maybe_start()
        self._api_sync_status()
        return {"resumed": True, "requeued": requeued}

    def _api_requeue_paused(self) -> list:
        """所有 paused 任务按原参数建新任务重排队，旧任务标记为已接管。

        输出目录 / 文件名模板 / 解析好的成品路径原样带过去：paused 期间该路径
        一直被占着（新提交撞上会被拒），所以接管任务沿用同一路径是安全的。"""
        requeued = []
        by_settings: dict[tuple[int, str], list] = {}
        for rec in self.registry.paused_records():
            by_settings.setdefault((rec.crf, rec.container), []).append(rec)
        for (crf, container), recs in by_settings.items():
            self._api_seq += 1
            g = _ApiGroup(self._api_seq, crf, container, [])
            for rec in recs:
                nid = self.registry.create(rec.path, g.id, crf, container,
                                           rec.output_dir, rec.name, rec.output)
                g.entries.append([nid, Path(rec.path), None, Path(rec.output)])
                g.probing += 1
                self.registry.finish(rec.id, "canceled",
                                     f"已由任务 #{nid} 接管（分片续跑）")
                requeued.append({"id": nid, "path": rec.path, "resumes": rec.id})
                self._api_probe(g, nid, Path(rec.path))
            self._api_groups.append(g)
        return requeued

    def _api_sync_status(self):
        if self.api_server is None:
            self.api_status.setText("未启用")
            return
        jobs = self.registry.snapshot()
        n_q = sum(j["state"] == "queued" for j in jobs)
        n_r = sum(j["state"] == "running" for j in jobs)
        n_p = sum(j["state"] == "paused" for j in jobs)
        self.api_status.setText(
            f"http://127.0.0.1:{self.api_server.port} · 运行中"
            f"（排队 {n_q} / 编码 {n_r} / 暂停 {n_p}）")

    def _sync_start_text(self):
        """有任一源片带分片 → 按钮变「继续存档」。"""
        cs = CodecSettings()
        cs.crf = self.crf_slider.value()
        cs.container = self._container_key()
        cs.canvas_blur = self.blur_box.currentIndex()
        has_parts = any(parts_dir(p, cs).exists() for p, _ in self._items)
        self.start_btn.setText("继续存档" if has_parts else "开始存档")

    def _pause(self):
        self._queue_paused = True          # 手动暂停同样冻结 API 队列（点开始/恢复即续）
        workers = self._workers()
        if workers:
            for worker in workers:
                worker.pause()
            self.pause_btn.setEnabled(False)
            self._gui_log("暂停中：当前段已终止作废（已完成段保留）…")

    def _abandon(self):
        workers = self._workers()
        if workers:
            for worker in workers:
                worker.cancel()
            self.abandon_btn.setEnabled(False)
            self._gui_log("放弃中：编码阶段删除分片与残件，验证阶段成品保留（未验证）…")
        else:
            cs = CodecSettings()
            cs.crf = self.crf_slider.value()
            cs.container = self._container_key()
            cs.canvas_blur = self.blur_box.currentIndex()
            for p, _ in self._items:
                d = parts_dir(p, cs)
                if d.exists():
                    for f in d.iterdir():
                        f.unlink(missing_ok=True)
                    d.rmdir()
                    self._gui_log(f"已清除 {p.name} 的未完成分片")
            self._sync_start_text()
