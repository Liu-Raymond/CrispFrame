"""存档压缩页：SVT-AV1 分段直编（断点续跑/暂停）+ 编码后三项验证。

与旧增强界面完全分离：画质只有 CRF 一个旋钮，编码固定 SVT-AV1 preset4
（定版存档基线），容器可选（VIDEO_CONTAINERS 全清单），位深自动跟随源片，
输出到源文件所在目录。分段编排（断点续跑/暂停/合并）在 crispframe.archive_job；
逐核相关性调度在 crispframe.affinity（任务管理器式对话框，编码中即时生效）。

引擎复用 crispframe.pipeline.run_passthrough（单进程直编，色彩/时基元数据
passthrough）与 crispframe.verify（体积/元数据/全量解码查错）。
"""
from __future__ import annotations

import queue
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFileDialog,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel,
                               QListWidget, QPushButton, QProgressBar, QSlider,
                               QSpinBox, QTextEdit, QVBoxLayout, QWidget)

from crispframe import affinity
from crispframe.api_server import (CALL_TIMEOUT, ApiError, ApiServer,
                                   JobRegistry, TERMINAL_STATES)
from crispframe.archive_job import parts_dir, run_segmented
from crispframe.codec import (VIDEO_CONTAINERS, available_containers,
                              archive_pix_fmt, CodecSettings)
from crispframe.ffutils import SUBPROC_FLAGS, VideoInfo, probe
from crispframe.logs import run_log
from crispframe.pipeline import PassthroughCanceled
from crispframe.verify import human_size, probe_stream_meta, verify_output

_CRF_NOTES = {25: "稳", 27: "稳", 30: "甜点", 32: "省"}


class ProbeWorker(QThread):
    """轻量探测：只取 VideoInfo。"""
    probed = Signal(str, object, str)   # path, VideoInfo | None, err

    def __init__(self, paths: list[Path]):
        super().__init__()
        self.paths = paths

    def run(self):
        for p in self.paths:
            try:
                self.probed.emit(str(p), probe(p), "")
            except Exception as e:  # noqa: BLE001
                self.probed.emit(str(p), None, f"{p.name}: {e}")


class ArchiveWorker(QThread):
    taskProgress = Signal(str, int, int)   # 文件名, done, total（编码/验证统一为秒）
    fpsTick = Signal(float)                # 整片实时帧率（2s 节流）
    log = Signal(str)
    fileStarted = Signal(str)              # 全路径（API 任务簿按全路径记账）
    fileDone = Signal(str, bool, str)      # 文件名, 成功, 消息
    allDone = Signal(bool, str)

    def __init__(self, items: list[tuple[Path, VideoInfo]], crf: int,
                 container: str = "matroska", affinity_ids: list[int] | None = None):
        super().__init__()
        self.items = items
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
        for src, info in self.items:
            if self._cancel:
                self.fileDone.emit(src.name, False, "已放弃")
                ok_all = False
                continue
            self.fileStarted.emit(str(src))
            try:
                if not self._process_one(src, info):
                    ok_all = False
            except Exception as e:  # noqa: BLE001
                self.log.emit(f"[错误] {src.name}: {e}")
                self.fileDone.emit(src.name, False, str(e))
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

    def _process_one(self, src: Path, info: VideoInfo) -> bool:
        """单文件：预检 → 分段直编（断点续跑）→ 三项验证。失败/放弃清分片。"""
        cs = CodecSettings()              # 定版基线：svtav1 / preset4 / matroska / 10bit
        cs.crf = self.crf
        cs.container = self.container
        ext = VIDEO_CONTAINERS[self.container]["ext"]
        out = src.with_name(f"{src.stem}.cf.archive-crf{self.crf}{ext}")
        if out.exists():
            # 存档成品不做静默覆盖（含验证未过的保留件——2026-12-06 起验证
            # 未过不再删成品）；要重编需先手动移走/删除已有文件
            self.log.emit(f"[跳过] {src.name}: 输出已存在（不覆盖，请先处理已有文件）")
            self.fileDone.emit(src.name, False, "输出已存在")
            return False

        # 像素格式映射（严格元数据一致只保证表内格式）：4:2:2/4:4:4 等
        # 不支持源在此预检拒绝，不空转编码
        pix = archive_pix_fmt(probe_stream_meta(src)["pix_fmt"])
        if pix is None:
            self.log.emit(f"[跳过] {src.name}: 源像素格式超出严格一致支持范围"
                          f"（仅 yuv420p / yuv420p10le 可保持输出元数据一致），"
                          f"请用 ffmpeg 直编或先转 4:2:0")
            self.fileDone.emit(src.name, False, "源像素格式不支持")
            return False
        cs.bit_depth, _ = pix
        free = shutil.disk_usage(out.parent).free
        if free < src.stat().st_size / 4:
            self.log.emit(f"⚠ {src.name}: 输出盘剩余 {human_size(free)}，"
                          f"建议至少留源片体积 25% 的余量")

        cont_label = VIDEO_CONTAINERS[self.container]["label"]
        self.log.emit(f"▶ {src.name}: {info.width}x{info.height}@{info.fps:.3f} "
                      f"SVT-AV1 crf{cs.crf}/preset{cs.preset} → {cont_label.split('（')[0]}"
                      f"（分段直编，每段 {run_seg_secs()}s，全流保留，色彩/时基跟随源），"
                      f"完成后自动验证")
        t0 = time.perf_counter()
        try:
            result = run_segmented(
                info, src, out, cs,
                cancel_check=lambda: self._cancel or self._cancel_path == src,
                pause_check=lambda: self._pause,
                progress_cb=lambda d, t: self.taskProgress.emit(src.name, int(d), int(t)),
                fps_cb=lambda fps: self.fpsTick.emit(fps),
                log_cb=self.log.emit,
                on_process=self._on_proc)
        except PassthroughCanceled:
            self.log.emit(f"  {src.name}: 已放弃，分片与残件已删除")
            self.fileDone.emit(src.name, False, "已放弃")
            return False
        self._proc = None
        if result == "pause":
            self.log.emit(f"  {src.name}: 已暂停——分片保留，可随时关闭软件；"
                          f"重新加入该源片点「继续存档」即可续跑")
            self.fileDone.emit(src.name, False, "已暂停（可续跑）")
            return False
        if result != "ok":
            self.log.emit("  存档失败：分片与残件已删除（源片保留）")
            self.fileDone.emit(src.name, False, "存档失败")
            return False
        self.log.emit(f"✓ {out.name}  编码 {time.perf_counter() - t0:.0f}s / "
                      f"{human_size(out.stat().st_size)}")

        verdict = self._verify(src, out)
        pd = parts_dir(src, cs)
        if verdict == "pass":
            shutil.rmtree(pd, ignore_errors=True)   # 验证通过才清分片
            self.fileDone.emit(src.name, True, out.name)
            return True
        # 验证未过/被放弃：成品保留（2026-12-06 用户定版——校验误报不该让
        # 几小时编码白费，配合 logs/ 事后排查）。分片内容已合并进成品，清掉
        # 省空间；成品保持 .cf.archive 终名，重跑同源片会被"输出已存在"拦住，
        # 复检用 --verify-only，人工处置后再归档
        shutil.rmtree(pd, ignore_errors=True)
        if verdict == "cancel":
            self.log.emit(f"  已放弃验证：成品已保留在 {out.name}"
                          f"（未验证，请勿直接当成品归档）")
            self.fileDone.emit(src.name, False, "已放弃验证（成品已保留）")
        else:
            self.log.emit(f"  验证未通过：成品已保留在 {out.name}"
                          f"（未归档，请勿直接当成品使用；可复查校验输出或"
                          f"用 --verify-only 复检）")
            self.fileDone.emit(src.name, False, "验证未通过（成品已保留）")
        return False

    def _verify(self, src: Path, out: Path) -> str:
        """返回 'pass' / 'fail' / 'cancel'。"""
        self.log.emit("  验证：体积 / 元数据 / 全量解码查错（约数分钟到半小时，可放弃）...")
        vr = verify_output(
            out, src, strict_metadata=True,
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


VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".webm", ".mov", ".ts", ".m2ts", ".flv"}


@dataclass
class _ApiGroup:
    """一次 API 批量提交 = 一个分组（组内同 crf/container，组间串行调度）。"""
    id: int
    crf: int
    container: str
    entries: list                 # [job_id, Path, VideoInfo|None]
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


class ArchivePage(QWidget):
    """存档压缩页：拖入视频 + CRF 旋钮 + 暂停/放弃 + 逐核相关性 + 进度与验证日志。"""

    taskProgress = Signal(str, int, int)   # 上浮给主窗口（托盘 tooltip）
    allDone = Signal(bool, str)            # 上浮给主窗口（气泡通知/托盘退出排空）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._items: list[tuple[Path, VideoInfo]] = []
        self._probing: set[Path] = set()
        self._probe_workers: list[ProbeWorker] = []
        self._gen = 0                  # 清空即换代：在途探测的回填按代丢弃
        self.worker: ArchiveWorker | None = None
        self._affinity_ids: list[int] | None = None   # None=不干预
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
        self._api_active_group: _ApiGroup | None = None
        self._api_current: Path | None = None      # worker 正在处理的文件
        self._api_job_by_path: dict[Path, int] = {}   # 活动组内 全路径→job_id
        self._queue_paused = False                 # 引擎级暂停：冻结 API 队列调度
        self._api_stopping = False                 # 托盘退出软停：不再启动后续组

        v = QVBoxLayout(self)
        v.setContentsMargins(48, 32, 48, 24)
        title = QLabel("存档压缩")
        title.setStyleSheet("font-size:22px;font-weight:bold;")
        v.addWidget(title)
        sub = QLabel("SVT-AV1 恒定画质分段直编 · 暂停后可关闭软件、重新打开自动续跑 · "
                     "保留全部音轨/字幕/章节 · 位深/色彩/时基跟随源片 · 容器可选 · "
                     "编码后自动验证完整性")
        sub.setStyleSheet("color:#9aa0a8;")
        sub.setWordWrap(True)
        v.addWidget(sub)

        self.drop = QPushButton("＋ 拖入视频文件，或点击选择")
        self.drop.setObjectName("dropZone")
        self.drop.setFixedHeight(120)
        self.drop.clicked.connect(self._pick)
        v.addWidget(self.drop)

        self.file_list = QListWidget()
        self.file_list.setVisible(False)
        v.addWidget(self.file_list, 1)

        crow = QHBoxLayout()
        crow.addWidget(QLabel("输出容器"))
        self.container_box = QComboBox()
        self._containers = available_containers("svtav1")
        for key, spec in self._containers.items():
            self.container_box.addItem(f"{spec['label']} — {spec['note']}", key)
        self.container_box.setCurrentIndex(0)     # 默认 MKV
        self.container_box.currentIndexChanged.connect(
            lambda _: (self.tip.setText(self._tip_text()),
                       self._sync_crf(self.crf_slider.value())))
        crow.addWidget(self.container_box, 1)
        self.aff_btn = QPushButton("设置相关性…")
        self.aff_btn.setToolTip("逐逻辑处理器勾选（大核/小核分组），编码中确认即时生效；"
                                "默认不干预")
        self.aff_btn.clicked.connect(self._open_affinity)
        crow.addWidget(self.aff_btn)
        self.shutdown_cb = QCheckBox("完成后关机")
        self.shutdown_cb.setToolTip("全部任务成功完成后 60 秒自动关机（挂机过夜用；"
                                    "期间可点「取消关机」）")
        crow.addWidget(self.shutdown_cb)
        v.addLayout(crow)

        row = QHBoxLayout()
        row.addWidget(QLabel("画质 CRF"))
        self.crf_slider = QSlider(Qt.Horizontal)
        self.crf_slider.setRange(22, 35)
        self.crf_slider.setValue(30)
        self.crf_slider.valueChanged.connect(self._sync_crf)
        row.addWidget(self.crf_slider, 1)
        self.crf_lab = QLabel("CRF 30")
        self.crf_lab.setMinimumWidth(64)
        row.addWidget(self.crf_lab)
        v.addLayout(row)
        self.crf_notes = QLabel(self._notes_text())
        self.crf_notes.setStyleSheet("color:#8a8f98;font-size:11px;")
        v.addWidget(self.crf_notes)
        self.tip = QLabel(self._tip_text())
        self.tip.setStyleSheet("color:#8a8f98;font-size:11px;")
        self.tip.setWordWrap(True)
        v.addWidget(self.tip)

        arow = QHBoxLayout()
        self.api_cb = QCheckBox("API 服务")
        self.api_cb.setToolTip("本机 REST 服务：其他程序提交视频批量压缩、查询进度\n"
                               "（仅监听 127.0.0.1，局域网不可访问）")
        self.api_cb.toggled.connect(self._api_toggle)
        arow.addWidget(self.api_cb)
        arow.addWidget(QLabel("端口"))
        self.api_port = QSpinBox()
        self.api_port.setRange(1024, 65535)
        self.api_port.setValue(8366)
        self.api_port.setEnabled(False)
        arow.addWidget(self.api_port)
        self.api_status = QLabel("未启用")
        self.api_status.setStyleSheet("color:#8a8f98;")
        arow.addWidget(self.api_status)
        arow.addStretch()
        v.addLayout(arow)

        bar = QHBoxLayout()
        clear = QPushButton("清空列表")
        clear.clicked.connect(self._clear)
        bar.addWidget(clear)
        rm = QPushButton("移除选中")
        rm.clicked.connect(self._remove_selected)
        bar.addWidget(rm)
        self._list_btns = (clear, rm)
        bar.addStretch()
        self.aff_live_btn = QPushButton("相关性…")
        self.aff_live_btn.setVisible(False)
        self.aff_live_btn.clicked.connect(self._open_affinity)
        bar.addWidget(self.aff_live_btn)
        self.abandon_btn = QPushButton("放弃")
        self.abandon_btn.setVisible(False)
        self.abandon_btn.setToolTip("终止任务：编码中删除分片残件、从头再来；"
                                    "验证中成品保留（未验证）")
        self.abandon_btn.clicked.connect(self._abandon)
        bar.addWidget(self.abandon_btn)
        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setVisible(False)
        self.pause_btn.setToolTip("立即暂停：当前段作废、已完成段保留，"
                                  "可随时关闭软件；重新加入源片即可续跑")
        self.pause_btn.clicked.connect(self._pause)
        bar.addWidget(self.pause_btn)
        self.start_btn = QPushButton("开始存档")
        self.start_btn.setObjectName("startBtn")
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._start)
        bar.addWidget(self.start_btn)
        self.cancel_sd_btn = QPushButton("取消关机")
        self.cancel_sd_btn.setVisible(False)
        self.cancel_sd_btn.setObjectName("stopBtn")
        self.cancel_sd_btn.clicked.connect(self._cancel_shutdown)
        bar.addWidget(self.cancel_sd_btn)
        v.addLayout(bar)
        self._sd_timer: QTimer | None = None

        self.bar = QProgressBar()
        v.addWidget(self.bar)
        self.log_box = QTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(180)
        v.addWidget(self.log_box)

    # —— 文件管理 ——
    def _pick(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择视频", "", "视频 (*.mp4 *.mkv *.avi *.webm *.mov *.ts *.m2ts *.flv)")
        self.set_files([Path(f) for f in files])

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dragMoveEvent(self, e):
        e.acceptProposedAction()

    def dropEvent(self, e):
        files = [Path(u.toLocalFile()) for u in e.mimeData().urls()]
        self.set_files([f for f in files if f.suffix.lower() in VIDEO_EXTS])

    def set_files(self, paths: list[Path]):
        """拖入/选择入口：入队探测，完成一个亮一个。"""
        if paths:
            self.file_list.setVisible(True)
        gen = self._gen
        for p in paths:
            if (p in self._probing or any(s == p for s, _ in self._items)
                    or self.file_list.findItems(str(p), Qt.MatchExactly)):
                continue
            self._probing.add(p)
            self.file_list.addItem(str(p))
            w = ProbeWorker([p])
            self._probe_workers.append(w)
            w.probed.connect(lambda ps, info, err, g=gen: self._on_probed(ps, info, err, g))
            w.finished.connect(
                lambda w=w: self._probe_workers.remove(w) if w in self._probe_workers else None)
            w.start()

    def _on_probed(self, path_str: str, info, err: str, gen: int = -1):
        p = Path(path_str)
        self._probing.discard(p)
        if gen != self._gen:
            return                     # 列表已被清空（换代）：丢弃在途回填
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
        if parts_dir(p, cs).exists():
            self._gui_log(f"[续跑] {p.name}: 发现未完成的存档分片，"
                                f"点「继续存档」将从断点继续（CRF/容器需与上次一致）")
        self._sync_buttons()

    def _take_item(self, p: Path):
        for it in self.file_list.findItems(str(p), Qt.MatchExactly):
            self.file_list.takeItem(self.file_list.row(it))

    def _remove_selected(self):
        for it in self.file_list.selectedItems():
            p = Path(it.text())
            if p in self._probing:
                continue    # 探测中的无法取消，等回填后再移除
            self._items = [x for x in self._items if x[0] != p]
            self.file_list.takeItem(self.file_list.row(it))
        self._sync_buttons()

    def _clear(self):
        self._gen += 1                 # 在途探测的回填按代丢弃，防"隐形"文件
        self._items.clear()
        self._probing.clear()
        self.file_list.clear()
        self.file_list.setVisible(False)
        self._sync_buttons()
        self.drop.setVisible(True)

    def is_busy(self) -> bool:
        """主窗口托盘保活判断：任务运行中或 API 队列有待跑组 = True。"""
        return self.worker is not None or bool(self._api_groups)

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
        if self.worker:
            self.worker.halt()
        else:
            # 引擎空闲（只有排队组被清）：不会有 allDone 回来，必须直发终结
            # 信号，否则 gui.py 的 _quit_pending 永不解锁、退出按钮永久卡死
            self.allDone.emit(False, "已停止（队列已清空）")

    def _sync_buttons(self):
        busy = self.worker is not None
        self.start_btn.setEnabled(bool(self._items) and not busy)
        for b in self._list_btns:
            b.setEnabled(bool(self._items) and not busy)
        self.pause_btn.setVisible(busy)
        self.pause_btn.setEnabled(busy)
        self.aff_live_btn.setVisible(busy)
        self.abandon_btn.setVisible(busy)
        self.abandon_btn.setEnabled(busy)

    # —— 设置 ——
    def _notes_text(self) -> str:
        return "  ".join(f"{v}={n}" for v, n in sorted(_CRF_NOTES.items())) + \
               "（越小质量越高、体积越大；默认 30 是挂机存档甜点）"

    def _tip_text(self) -> str:
        key = self._container_key()
        ext = self._containers.get(key, {"ext": ".mkv"})["ext"]
        return (f"输出到源文件所在目录（*.cf.archive-crfN{ext}）。长片的全量解码验证"
                f"可能需要数十分钟；验证通过前请勿删除源片。")

    def _container_key(self) -> str:
        return self.container_box.currentData() or "matroska"

    def _sync_crf(self, v: int):
        self.crf_lab.setText(f"CRF {v}")

    # —— 相关性 ——
    def _open_affinity(self):
        dlg = AffinityDialog(self, self._affinity_ids)
        if dlg.exec() and dlg.selected_ids:
            self._affinity_ids = dlg.selected_ids
            self._gui_log(f"相关性：CPU {', '.join(map(str, sorted(self._affinity_ids)))}"
                                f"（{'已即时生效' if self.worker else '下一段起生效'}）")
            if self.worker:
                self.worker.set_affinity(self._affinity_ids)

    # —— 运行 ——
    def _on_fps(self, fps: float):
        """实时帧率上顶层窗口标题（ArchivePage 是中央控件，自身标题不可见）。"""
        self.window().setWindowTitle(
            f"CrispFrame — 存档中 · 实时 {fps:.1f} 帧/s")
        j = self._api_job_by_path.get(self._api_current) \
            if self._api_current is not None else None
        if j is not None:
            self.registry.set_fps(j, fps)

    def _gui_log(self, msg: str):
        """GUI 日志框 + 会话文件双写（内存框关窗即失，文件保留 1 天）。"""
        box = self.log_box
        box.append(msg)
        run_log().info(msg)

    def _on_worker_log(self, msg: str):
        self._gui_log(msg)

    def _on_task_progress(self, name: str, dn: int, t: int):
        if t:
            self.bar.setMaximum(t)
            self.bar.setValue(dn)
        j = self._api_job_by_path.get(self._api_current) \
            if self._api_current is not None else None
        if j is not None:
            self.registry.set_progress(j, dn, t)

    def _start(self):
        if self.worker or not self._items:
            return
        self._queue_paused = False         # 手动开始 = 显式恢复引擎
        self._api_begin_worker(list(self._items), self.crf_slider.value(),
                               self._container_key())

    def _api_begin_worker(self, items: list[tuple[Path, VideoInfo]],
                          crf: int, container: str):
        """手动/API 共用的 Worker 启动与信号接线。"""
        self._cancel_shutdown(silent=True)
        self._base_title = self.window().windowTitle()
        self._api_current = None
        self.worker = ArchiveWorker(items, crf, container,
                                    affinity_ids=self._affinity_ids)
        self.worker.taskProgress.connect(self._on_task_progress)
        self.worker.fpsTick.connect(self._on_fps)
        self.worker.log.connect(self._on_worker_log)
        self.worker.fileStarted.connect(self._on_file_started)
        self.worker.fileDone.connect(self._on_file_done)
        self.worker.allDone.connect(self._on_all_done)
        self.worker.taskProgress.connect(self.taskProgress)   # 上浮（托盘 tooltip）
        self._sync_buttons()
        self.bar.setValue(0)
        self.worker.start()

    def _on_file_started(self, path_str: str):
        self._api_current = Path(path_str)
        j = self._api_job_by_path.get(self._api_current)
        if j is not None:
            r = self.registry.get(j)
            if r is not None and r.state == "queued":   # 已取消的任务不复活
                self.registry.mark_running(j)

    def _on_file_done(self, name: str, ok: bool, msg: str):
        # API 任务簿记账（按全路径；fileDone 信号只有 basename，借 _api_current 对上）
        if self._api_current is not None and self._api_current.name == name:
            j = self._api_job_by_path.pop(self._api_current, None)
            if j is not None:
                state = ("done" if ok else
                         "paused" if "暂停" in msg else
                         "canceled" if "放弃" in msg else
                         "skipped" if ("输出已存在" in msg or "像素格式" in msg)
                         else "failed")
                run_log().info("任务终态 %s：%s（%s）", state,
                               self._api_current, msg)
                self.registry.finish(j, state, msg)
            self._api_current = None
            self._api_sync_status()
        if ok:
            # 完成的文件移出列表（产物已落盘），未完成的留在列表便于重跑
            p = Path(name)
            self._items = [x for x in self._items if x[0] != p]
            self._take_item(p)
        elif "暂停" in msg or "放弃" in msg:
            self._sync_start_text()

    def _on_all_done(self, ok: bool, msg: str):
        self._gui_log(f"— {msg} —")
        self.worker = None
        self._sync_buttons()
        self.bar.setValue(0)
        self.window().setWindowTitle(getattr(self, "_base_title", "CrispFrame — 视频归档压缩"))
        self.start_btn.setText("开始存档")
        # 活动组收尾：没跑到的文件统一取消。暂停时剩余文件会被逐个置 paused
        # （worker 循环逐个在段界退出），落在 paused_records 里由恢复路径重排；
        # 此处 remaining 只剩 halt 跳过/异常残留
        g, self._api_active_group = self._api_active_group, None
        if g is not None:
            for e in g.entries:
                r = self.registry.get(e[0])
                if r and r.state in ("queued", "running"):
                    self._api_job_by_path.pop(e[1], None)
                    self.registry.finish(e[0], "canceled", "任务已停止")
        if not self._queue_paused and not self._api_stopping:
            # 排空窗口里 resume 迟到的 paused 任务一并重排（Reviewer M2）；
            # 手动批次结束（点过开始=显式恢复引擎）同样让位给排队组
            self._api_requeue_paused()
            self._api_maybe_start()
        self.allDone.emit(ok, msg)          # 上浮（气泡通知/托盘退出排空）
        # 整个队列排空（无待跑组且未拉起下一组）才算"全部完成"，才允许关机倒计时
        if (ok and not self._api_groups and self.worker is None
                and self.shutdown_cb.isChecked()):
            self._begin_shutdown_countdown()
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
            resume_cb=self._blocking_cb(self._bridge.resumeRequested))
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
        self._api_seq += 1
        group = _ApiGroup(self._api_seq, crf, container, [])
        jobs, skipped = [], []
        active = self.registry.active_paths()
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
            elif p.with_name(f"{p.stem}.cf.archive-crf{crf}{ext}").exists():
                reason = "输出已存在（不覆盖；可能是已归档成品或验证未过保留件）"
            if reason:
                skipped.append({"path": sp, "reason": reason})
                continue
            seen.add(sp)
            jid = self.registry.create(sp, group.id, crf, container)
            group.entries.append([jid, p, None])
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
        self._probe_workers.append(w)
        w.probed.connect(lambda ps, info, err, g=group, j=jid:
                         self._on_api_probed(g, j, Path(ps), info, err))
        w.finished.connect(
            lambda w=w: self._probe_workers.remove(w) if w in self._probe_workers else None)
        w.start()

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
        """空闲且未暂停时调度队首就绪组（严格 FIFO）。"""
        if self._api_stopping or self.worker is not None or self._queue_paused:
            return
        while self._api_groups:
            g = self._api_groups[0]
            if g.probing > 0:
                return                  # 队首仍在探测：等待，不越队
            self._api_groups.pop(0)
            live = [e for e in g.entries
                    if (r := self.registry.get(e[0])) and r.state == "queued"]
            if not live:
                continue                # 全部被取消/失败：丢弃空组
            for jid, p, _info in live:
                self._api_job_by_path[p] = jid
            self._api_active_group = g
            self._gui_log(f"— API 批次 #{g.id} 开始（{len(live)} 个文件，"
                                f"crf{g.crf} → {VIDEO_CONTAINERS[g.container]['ext']}）—")
            self._api_begin_worker([(p, info) for _j, p, info in live],
                                   g.crf, g.container)
            return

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
            # 只终止该文件（残件随 PassthroughCanceled 删除），批内其余继续——
            # fileDone 稍后到达会重复 finish 同一任务，幂等无害
            if self.worker is not None:
                self.worker.cancel_file(Path(rec.path))
        else:
            g_hit = False
            for g in self._api_groups:
                before = len(g.entries)
                g.entries = [e for e in g.entries if e[0] != jid]
                if len(g.entries) != before:
                    g_hit = True
                    break
            # 活动批次内尚未轮到的任务：不在待跑组里，必须转 cancel_file——
            # worker 循环到达时 cancel_check 立即成立（残件即删，不编码），
            # 否则任务会在标记 canceled 后"复活"跑完（Reviewer HIGH 实证）
            if (not g_hit and rec.state == "queued"
                    and self._api_active_group is not None
                    and self.worker is not None):
                self.worker.cancel_file(Path(rec.path))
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
        self._queue_paused = False
        requeued = self._api_requeue_paused()
        self._gui_log(f"API 恢复：重排 {len(requeued)} 个 paused 任务")
        self._api_maybe_start()
        self._api_sync_status()
        return {"resumed": True, "requeued": requeued}

    def _api_requeue_paused(self) -> list:
        """所有 paused 任务按原参数建新任务重排队，旧任务标记为已接管。"""
        requeued = []
        by_settings: dict[tuple[int, str], list] = {}
        for rec in self.registry.paused_records():
            by_settings.setdefault((rec.crf, rec.container), []).append(rec)
        for (crf, container), recs in by_settings.items():
            self._api_seq += 1
            g = _ApiGroup(self._api_seq, crf, container, [])
            for rec in recs:
                nid = self.registry.create(rec.path, g.id, crf, container)
                g.entries.append([nid, Path(rec.path), None])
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
        has_parts = any(parts_dir(p, cs).exists() for p, _ in self._items)
        self.start_btn.setText("继续存档" if has_parts else "开始存档")

    def _pause(self):
        self._queue_paused = True          # 手动暂停同样冻结 API 队列（点开始/恢复即续）
        if self.worker:
            self.worker.pause()
            self.pause_btn.setEnabled(False)
            self._gui_log("暂停中：当前段已终止作废（已完成段保留）…")

    def _abandon(self):
        if self.worker:
            self.worker.cancel()
            self.abandon_btn.setEnabled(False)
            self._gui_log("放弃中：编码阶段删除分片与残件，验证阶段成品保留（未验证）…")
        else:
            cs = CodecSettings()
            cs.crf = self.crf_slider.value()
            cs.container = self._container_key()
            for p, _ in self._items:
                d = parts_dir(p, cs)
                if d.exists():
                    for f in d.iterdir():
                        f.unlink(missing_ok=True)
                    d.rmdir()
                    self._gui_log(f"已清除 {p.name} 的未完成分片")
            self._sync_start_text()
