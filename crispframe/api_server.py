"""本机 REST API：让其他项目批量驱动 CrispFrame 存档压缩（2026-12-01）。

设计定版：
- 仅绑定 127.0.0.1（本机自动化，不对局域网暴露）；由 GUI 存档页开关承载。
  API 使用存档页设置的并发路数，手动批次与 API Worker 互斥。
- 本模块 Qt-free：不 import PySide6。GET 由 HTTP 线程直读线程安全的
  JobRegistry；写操作（提交/取消/暂停/恢复）经调用方注入的回调阻塞转发到
  GUI 线程（回调内部用 Qt 队列信号 + 结果队列交接，见 archive_page._ApiBridge）
- 存档语义与手动一致：输出默认落源片目录 *.cf.archive-crfN.ext（可用
  output_dir / name 自定义目录与文件名模板，解析在 crispframe.output）、三项
  验证、未过验证成品保留；重提交同一源片 = 分片断点续跑；成品已存在 → skipped

端点（JSON；错误体 {"error": str}）：
  GET  /                     端点自述
  GET  /health               服务/版本/队列状态
  POST /jobs                 提交批量 {"files":[...], "crf"?, "container"?,
                                        "output_dir"?, "name"?}
                             → 202 {"group_id", "jobs":[...], "skipped":[{path,reason}]}
  GET  /jobs                 全部任务（本会话）
  GET  /jobs/{id}            单任务详情
  POST /jobs/{id}/cancel     取消（queued 移除 / running 终止当前文件删残件，
                             批内其余不受影响；终态 → 409）
  POST /queue/pause          暂停引擎：终止当前文件所在段（分片保留），排队组冻结
  POST /queue/resume         恢复引擎：paused 任务自动重排队（分片续跑），继续调度
"""
from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .output import DEFAULT_NAME, OutputError, normalize_dir, validate_template

MAX_BATCH = 256          # 单次提交文件数上限
MAX_BODY = 4 * 1024 * 1024
CALL_TIMEOUT = 15.0      # 写回调等待 GUI 线程的时限（GUI 卡死时返回 504 而非挂死）

TERMINAL_STATES = frozenset({"done", "failed", "skipped", "canceled"})
ACTIVE_STATES = frozenset({"queued", "running", "paused"})


@dataclass
class JobRecord:
    id: int
    path: str
    group_id: int
    crf: int
    container: str
    output_dir: str = ""         # 输出目录（绝对路径）；"" = 源片所在目录
    name: str = DEFAULT_NAME     # 成品文件名模板（crispframe.output）
    output: str = ""             # 解析好的成品绝对路径（提交时定下，恢复/续跑沿用）
    state: str = "queued"       # queued/running/done/failed/skipped/canceled/paused
    message: str = ""           # 终态原因 / 输出名（done）
    done_s: float = 0.0
    total_s: float = 0.0
    fps: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


class JobRegistry:
    """线程安全任务簿。写只在 GUI 线程发生；GET 由 HTTP 线程持锁直读。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: dict[int, JobRecord] = {}
        self._next_id = 1

    def create(self, path: str, group_id: int, crf: int, container: str,
               output_dir: str = "", name: str = DEFAULT_NAME, output: str = "") -> int:
        with self._lock:
            jid = self._next_id
            self._next_id += 1
            self._jobs[jid] = JobRecord(jid, path, group_id, crf, container,
                                        output_dir, name, output)
            return jid

    def _with(self, job_id: int, fn):        # 内部：持锁改动单条
        rec = self._jobs.get(job_id)
        if rec is not None:
            fn(rec)
        return rec

    def mark_running(self, job_id: int):
        with self._lock:
            self._with(job_id, lambda r: setattr(r, "state", "running"))

    def set_progress(self, job_id: int, done_s: float, total_s: float):
        with self._lock:
            self._with(job_id, lambda r: (
                setattr(r, "done_s", float(done_s)),
                setattr(r, "total_s", float(total_s))))

    def set_fps(self, job_id: int, fps: float):
        with self._lock:
            self._with(job_id, lambda r: setattr(r, "fps", float(fps)))

    def finish(self, job_id: int, state: str, message: str = "", *,
               completed_s: float | None = None):
        assert state in TERMINAL_STATES | {"paused"}
        with self._lock:
            def _f(r: JobRecord):
                r.state = state
                r.message = message
                if state == "done" and completed_s is not None and completed_s > 0:
                    r.done_s = r.total_s = float(completed_s)
                    r.fps = 0.0
            self._with(job_id, _f)

    def get(self, job_id: int) -> JobRecord | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            return JobRecord(**asdict(rec)) if rec else None

    def snapshot(self) -> list[dict]:
        with self._lock:
            return [JobRecord(**asdict(r)).to_dict() for r in self._jobs.values()]

    def active_paths(self) -> set[str]:
        with self._lock:
            return {r.path for r in self._jobs.values() if r.state in ACTIVE_STATES}

    def active_outputs(self) -> list[tuple[int, str]]:
        """未终态任务的 (id, 成品路径)——输出目录自定义后，不同源片可能撞同一路径，
        提交预检据此拒绝冲突（键控见 archive_page._claimed_outputs）。"""
        with self._lock:
            return [(r.id, r.output) for r in self._jobs.values()
                    if r.state in ACTIVE_STATES and r.output]

    def paused_records(self) -> list[JobRecord]:
        with self._lock:
            return [JobRecord(**asdict(r)) for r in self._jobs.values()
                    if r.state == "paused"]


class ApiError(Exception):
    """路由处理器抛出 → 转成 HTTP 状态码 + {"error": ...}。"""

    def __init__(self, status: int, error: str):
        super().__init__(error)
        self.status = status
        self.error = error


class ApiServer:
    """ThreadingHTTPServer 封装（daemon 线程）。

    submit_cb(payload)->dict / cancel_cb(job_id)->dict / pause_cb()->dict /
    resume_cb()->dict 在 HTTP 线程内阻塞调用，由 GUI 侧转发到主线程执行。"""

    def __init__(self, port: int, registry: JobRegistry, *,
                submit_cb, cancel_cb, pause_cb, resume_cb,
                version: str = __version__, parallel_cb=None):
        self.request_port = port
        self.registry = registry
        self._submit_cb = submit_cb
        self._cancel_cb = cancel_cb
        self._pause_cb = pause_cb
        self._resume_cb = resume_cb
        self.version = version
        self._parallel_cb = parallel_cb
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # —— 生命周期 ——
    def start(self):
        self._srv = ThreadingHTTPServer(
            ("127.0.0.1", self.request_port), self._make_handler())
        self._srv.daemon_threads = True
        self._thread = threading.Thread(
            target=self._srv.serve_forever, kwargs={"poll_interval": 0.2},
            daemon=True, name="crispframe-api")
        self._thread.start()

    def stop(self):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    @property
    def port(self) -> int:
        """实际绑定端口（请求 port=0 时为系统分配的临时端口）。"""
        return self._srv.server_address[1] if self._srv else self.request_port

    # —— 路由处理器 ——
    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):    # 静默：GUI 日志框不打 HTTP 噪声
                pass

            def _json(self, status: int, obj) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    raise ApiError(400, "Content-Length 非法")
                if n <= 0 or n > MAX_BODY:
                    raise ApiError(400, f"请求体大小越界（1 ~ {MAX_BODY} 字节）")
                raw = self.rfile.read(n)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as e:
                    raise ApiError(400, f"JSON 解析失败：{e}") from e
                if not isinstance(data, dict):
                    raise ApiError(400, "请求体必须是 JSON 对象")
                return data

            def _call(self, fn, *args):
                """写回调统一包装：超时/回调异常 → 人话 HTTP 错误。"""
                try:
                    return fn(*args)
                except TimeoutError as e:
                    raise ApiError(504, f"GUI 线程未在 {CALL_TIMEOUT}s 内响应：{e}") from e
                except ApiError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise ApiError(500, f"内部错误：{e}") from e

            def do_GET(self):
                try:
                    seg = self.path.split("?", 1)[0].strip("/").split("/")
                    if self.path == "/" or seg == [""]:
                        self._json(200, _INDEX)
                    elif seg == ["health"]:
                        jobs = server.registry.snapshot()
                        self._json(200, {
                            "ok": True, "service": "crispframe-api",
                            "version": server.version,
                            "parallel": server._parallel_cb() if server._parallel_cb else 1,
                            "busy": any(j["state"] in ACTIVE_STATES for j in jobs),
                            "queued": sum(j["state"] == "queued" for j in jobs),
                            "running": sum(j["state"] == "running" for j in jobs),
                            "paused": sum(j["state"] == "paused" for j in jobs),
                        })
                    elif seg == ["jobs"]:
                        self._json(200, {"jobs": server.registry.snapshot()})
                    elif len(seg) == 2 and seg[0] == "jobs":
                        if not seg[1].isdigit():
                            raise ApiError(400, f"任务 id 必须是整数：{seg[1]!r}")
                        rec = server.registry.get(int(seg[1]))
                        if rec is None:
                            raise ApiError(404, f"任务不存在：{seg[1]}")
                        self._json(200, rec.to_dict())
                    else:
                        raise ApiError(404, f"未知路径：{self.path}")
                except ApiError as e:
                    self._json(e.status, {"error": e.error})

            def do_POST(self):
                try:
                    seg = self.path.split("?", 1)[0].strip("/").split("/")
                    if seg == ["jobs"]:
                        payload = self._read_json()
                        _validate_submit(payload)
                        self._json(202, self._call(server._submit_cb, payload))
                    elif len(seg) == 3 and seg[0] == "jobs" and seg[2] == "cancel":
                        if not seg[1].isdigit():      # 与 GET /jobs/{id} 同口径 400
                            raise ApiError(400, f"任务 id 必须是整数：{seg[1]!r}")
                        self._json(200, self._call(server._cancel_cb, int(seg[1])))
                    elif seg == ["queue", "pause"]:
                        self._json(200, self._call(server._pause_cb))
                    elif seg == ["queue", "resume"]:
                        self._json(200, self._call(server._resume_cb))
                    else:
                        raise ApiError(404, f"未知路径：{self.path}")
                except ApiError as e:
                    self._json(e.status, {"error": e.error})

            def do_PUT(self):
                self._json(405, {"error": "仅支持 GET/POST"})

            do_DELETE = do_PUT
            do_PATCH = do_PUT

        return Handler


_INDEX = {
    "service": "crispframe-api",
    "version": __version__,
    "endpoints": [
        "GET /health",
        "POST /jobs            {files:[...], crf?, container?, output_dir?, name?}",
        "GET  /jobs",
        "GET  /jobs/{id}",
        "POST /jobs/{id}/cancel",
        "POST /queue/pause",
        "POST /queue/resume",
    ],
}


# —— 提交体 schema 校验（HTTP 侧权威检查；文件系统级检查在 GUI 侧做） ——
_containers_cache: set[str] | None = None


def _valid_containers() -> set[str]:
    """SVT-AV1 可用容器键（与 GUI 下拉同源；ffmpeg muxers 结果缓存）。"""
    global _containers_cache
    if _containers_cache is None:
        from .codec import available_containers
        _containers_cache = set(available_containers("svtav1"))
    return _containers_cache


_SUBMIT_FIELDS = {"files", "crf", "container", "output_dir", "name"}


def _validate_submit(payload: dict) -> None:
    # 未知字段直接 400：output_dir / name 写错字段名若被静默忽略，成品会落到
    # 源片目录而不是调用方要的地方——宁可当场报错
    extra = sorted(set(payload) - _SUBMIT_FIELDS)
    if extra:
        raise ApiError(400, f"未知字段：{'、'.join(extra)}"
                             f"（支持：{'、'.join(sorted(_SUBMIT_FIELDS))}）")
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise ApiError(400, 'files 必须是非空字符串数组，如 {"files": ["D:/a.mkv"]}')
    if len(files) > MAX_BATCH:
        raise ApiError(400, f"单次提交最多 {MAX_BATCH} 个文件（收到 {len(files)}）")
    for f in files:
        if not isinstance(f, str) or not f.strip():
            raise ApiError(400, f"files 含非字符串或空路径项：{f!r}")
    crf = payload.get("crf")
    if crf is not None and (isinstance(crf, bool) or not isinstance(crf, int)
                            or not 0 <= crf <= 63):
        raise ApiError(400, f"crf 必须是 0-63 的整数（收到 {crf!r}）")
    container = payload.get("container")
    if container is not None:
        if not isinstance(container, str) or container not in _valid_containers():
            raise ApiError(400, f"container 不支持（可用：{sorted(_valid_containers())}）")
    # 输出设置：空串 = 默认（源片目录 / 默认名）。这里只查与具体源片无关的
    # 部分（模板语法 / 目录绝对且合法）；逐文件的渲染、冲突、建目录在 GUI 侧
    name = payload.get("name")
    if name:
        if not isinstance(name, str):
            raise ApiError(400, f"name 必须是字符串（文件名模板），收到 {name!r}")
        try:
            validate_template(name)
        except OutputError as e:
            raise ApiError(400, f"name 不合法：{e}") from None
    output_dir = payload.get("output_dir")
    if output_dir:
        if not isinstance(output_dir, str):
            raise ApiError(400, f"output_dir 必须是字符串（绝对路径），收到 {output_dir!r}")
        try:
            normalize_dir(output_dir)
        except OutputError as e:
            raise ApiError(400, f"output_dir 不合法：{e}") from None
