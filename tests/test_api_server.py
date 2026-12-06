"""API 服务集成测试：离屏 GUI + 真 ffmpeg 全链路（提交→编码→验证→状态查询）。

覆盖：schema 校验（400/404/405）、批量提交/跳过预检、编码完成状态与产物落盘、
同 basename 双目录路径键控、幂等重提交（输出已存在）、引擎暂停/排队取消/
恢复（分片续跑）、运行中逐文件取消（批内其余继续）。
运行：.venv/Scripts/python.exe -I -X utf8 tests/test_api_server.py
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication(sys.argv[:1])

from archive_page import ArchivePage
from crispframe.archive_job import parts_dir
from crispframe.codec import CodecSettings
from crispframe.ffutils import ffmpeg

EX = ThreadPoolExecutor(max_workers=4)
PORT = None
fails = []


def check(name, cond):
    print(f"{'✓' if cond else '✗'} {name}", flush=True)
    if not cond:
        fails.append(name)


def _http(method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    conn.request(method, path, payload,
                 {"Content-Type": "application/json"} if payload else {})
    r = conn.getresponse()
    data = r.read()
    conn.close()
    try:
        return r.status, json.loads(data.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return r.status, data.decode("utf-8", "replace")


def call(method, path, body=None):
    """HTTP 调用 + 主线程泵事件（POST 需 GUI 线程处理，不泵会死锁）。"""
    fut = EX.submit(_http, method, path, body)
    t0 = time.time()
    while not fut.done():
        APP.processEvents()
        if time.time() - t0 > 90:
            raise AssertionError(f"HTTP 调用超时：{method} {path}")
        time.sleep(0.01)
    return fut.result()


def pump_until(pred, timeout=120, what="", dump=None):
    t0 = time.time()
    while time.time() - t0 < timeout:
        APP.processEvents()
        if pred():
            return
        time.sleep(0.05)
    msg = f"等待超时（{timeout}s）：{what}"
    if dump is not None:
        try:
            msg += f"；现场：{dump()}"
        except Exception as e:  # noqa: BLE001
            msg += f"；诊断失败：{e}"
    raise AssertionError(msg)


def jobs_state() -> dict[int, dict]:
    st, obj = call("GET", "/jobs")
    assert st == 200, obj
    return {j["id"]: j for j in obj["jobs"]}


def make_src(path: Path, dur: float, w=320, h=240, rate=24):
    subprocess.run(
        [ffmpeg(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate={rate}:duration={dur}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
         "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
         str(path)], check=True)


def main() -> int:
    global PORT
    with tempfile.TemporaryDirectory(prefix="cf_api_") as td_s:
        td = Path(td_s)
        dir_a, dir_b = td / "dirA", td / "dirB"
        dir_a.mkdir()
        dir_b.mkdir()
        movie_a = dir_a / "movie.mkv"     # 同 basename 双目录：路径键控
        movie_b = dir_b / "movie.mp4"
        long_a = dir_a / "long.mkv"       # S4/S5 用：拉长编码窗口（~15s）
        make_src(movie_a, 3)
        make_src(movie_b, 3)
        make_src(long_a, 120, w=640, h=360, rate=24)
        corrupt = td / "corrupt.mkv"
        data = movie_a.read_bytes()
        corrupt.write_bytes(data[: len(data) // 3])
        ghost = td / "ghost.mkv"          # 不存在

        page = ArchivePage()
        page._api_start_server(0)         # port=0 → 系统分配临时端口
        PORT = page.api_server.port

        # ---- S1 服务自述 / schema 校验 ----
        st, obj = call("GET", "/health")
        check("S1 /health 200", st == 200 and obj.get("service") == "crispframe-api")
        st, _ = call("GET", "/nope")
        check("S1 未知路径 404", st == 404)
        st, obj = call("GET", "/jobs/999")
        check("S1 未知任务 404", st == 404)
        st, obj = call("POST", "/jobs", {"files": []})
        check("S1 空 files 400", st == 400)
        st, obj = call("POST", "/jobs", {"files": ["a.mkv"], "crf": "x"})
        check("S1 crf 类型 400", st == 400)
        st, obj = call("POST", "/jobs", {"files": ["a.mkv"], "container": "nope"})
        check("S1 container 400", st == 400)
        st, _ = call("DELETE", "/jobs")
        check("S1 不允许的方法 405", st == 405)

        # ---- S2 批量全链路：2 完成 + 1 损坏失败 + 1 不存在跳过 ----
        st, obj = call("POST", "/jobs", {"files": [str(movie_a), str(movie_b),
                                                   str(corrupt), str(ghost)]})
        check("S2 提交 202", st == 202)
        check("S2 建任务 3 个", len(obj.get("jobs", [])) == 3)
        check("S2 跳过不存在 1 个",
              len(obj.get("skipped", [])) == 1
              and obj["skipped"][0]["reason"] == "文件不存在")
        ids = {j["id"]: Path(j["path"]) for j in obj["jobs"]}

        pump_until(lambda: all(j["state"] in ("done", "failed", "skipped", "canceled")
                               for j in jobs_state().values()),
                   timeout=180, what="S2 全部任务到终态")
        st = jobs_state()
        j_a = next(j for j in st.values() if j["path"] == str(movie_a))
        j_b = next(j for j in st.values() if j["path"] == str(movie_b))
        j_c = next(j for j in st.values() if j["path"] == str(corrupt))
        check("S2 dirA 完成", j_a["state"] == "done" and j_a["total_s"] > 0)
        check("S2 dirB 完成（同 stem 双目录，路径键控）", j_b["state"] == "done")
        check("S2 损坏文件失败", j_c["state"] == "failed")
        check("S2 dirA 产物落盘",
              (dir_a / "movie.cf.archive-crf30.mkv").exists())
        check("S2 dirB 产物落盘",
              (dir_b / "movie.cf.archive-crf30.mkv").exists())
        check("S2 验证未过成品保留（2026-12-06 定版）",
              (td / "corrupt.cf.archive-crf30.mkv").exists())
        check("S2 分片目录已清理", not parts_dir(movie_a, CodecSettings()).exists())
        st, obj = call("GET", f"/jobs/{j_a['id']}")
        check("S2 单任务详情", st == 200 and obj["path"] == str(movie_a))

        # ---- S3 幂等重提交：成品已存在 → skipped ----
        st, obj = call("POST", "/jobs", {"files": [str(movie_a)]})
        check("S3 重提交被跳过（输出已存在）",
              st == 202 and not obj["jobs"]
              and "输出已存在" in obj["skipped"][0]["reason"])

        # ---- S4 暂停 → 排队取消 → 恢复（分片续跑） ----
        st, obj = call("POST", "/jobs", {"files": [str(long_a)]})
        lid = obj["jobs"][0]["id"]
        pump_until(lambda: jobs_state()[lid]["state"] == "running"
                   and page.worker is not None
                   and page.worker._proc is not None,
                   timeout=60, what="S4 long 进入编码且 ffmpeg 已启动")
        st, obj = call("POST", "/queue/pause")
        check("S4 pause 200", st == 200 and obj.get("paused") is True)
        pump_until(lambda: jobs_state()[lid]["state"] == "paused"
                   and page.worker is None, timeout=30, what="S4 任务暂停落定")
        st, obj = call("GET", "/health")
        check("S4 health paused 计数", obj.get("paused") == 1 and obj.get("busy") is True)
        # 排队中的第二个文件：取消
        small_b = dir_b / "small_b.mkv"
        make_src(small_b, 2)
        st, obj = call("POST", "/jobs", {"files": [str(small_b)]})
        sid = obj["jobs"][0]["id"]
        st, obj = call("POST", f"/jobs/{sid}/cancel")
        check("S4 取消排队任务 200", st == 200 and obj["state"] == "canceled")
        st, obj = call("POST", f"/jobs/{sid}/cancel")
        check("S4 重复取消 409", st == 409)
        # 恢复：paused 任务原参数重排队（分片续跑），排队组继续调度
        st, obj = call("POST", "/queue/resume")
        check("S4 resume 重排 1 个", st == 200 and len(obj["requeued"]) == 1)
        new_id = obj["requeued"][0]["id"]
        check("S4 新任务 id 不同于原任务", new_id != lid)
        pump_until(lambda: jobs_state()[new_id]["state"]
                   in ("done", "failed"), timeout=300, what="S4 续跑完成",
                   dump=lambda: (f"states={[(j['id'], j['state'], j['message']) for j in page.registry.snapshot()]} "
                                 f"worker={page.worker is not None} "
                                 f"groups={[(g.id, g.probing, len(g.entries)) for g in page._api_groups]} "
                                 f"paused_flag={page._queue_paused} "
                                 f"probe_workers={len(page._probe_workers)}"))
        check("S4 续跑完成", jobs_state()[new_id]["state"] == "done")
        check("S4 产物落盘", (dir_a / "long.cf.archive-crf30.mkv").exists())
        check("S4 分片清理", not parts_dir(long_a, CodecSettings()).exists())
        st, obj = call("POST", "/queue/resume")
        check("S4 空恢复 200", st == 200 and obj["requeued"] == [])

        # ---- S5 运行中逐文件取消：批内其余继续 ----
        long_b = dir_b / "long_b.mkv"
        make_src(long_b, 120, w=640, h=360, rate=24)
        st, obj = call("POST", "/jobs", {"files": [str(long_b), str(small_b)]})
        jids = [j["id"] for j in obj["jobs"]]
        lid2, mid2 = jids[0], jids[1]
        pump_until(lambda: jobs_state()[lid2]["state"] == "running"
                   and page.worker is not None
                   and page.worker._proc is not None,
                   timeout=60, what="S5 long_b 进入编码且 ffmpeg 已启动")
        st, obj = call("POST", f"/jobs/{lid2}/cancel")
        check("S5 取消运行中任务 200", st == 200)
        pump_until(lambda: jobs_state()[mid2]["state"] == "done"
                   and jobs_state()[lid2]["state"] == "canceled",
                   timeout=300, what="S5 批内其余文件继续并完成")
        check("S5 被取消者无产物",
              not (dir_b / "long_b.cf.archive-crf30.mkv").exists())
        check("S5 被取消者分片已清", not parts_dir(long_b, CodecSettings()).exists())
        check("S5 其余文件照常完成",
              (dir_b / "small_b.cf.archive-crf30.mkv").exists())
        st, obj = call("GET", "/health")
        check("S5 收尾空闲", obj.get("busy") is False)

        # ---- S6 取消活动批次内"尚未轮到"的排队任务（Reviewer H1：不得复活） ----
        long_c = dir_a / "long_c.mkv"
        tiny_c = dir_a / "tiny_c.mkv"
        make_src(long_c, 120, w=640, h=360, rate=24)
        make_src(tiny_c, 2)
        st, obj = call("POST", "/jobs", {"files": [str(long_c), str(tiny_c)]})
        jids = [j["id"] for j in obj["jobs"]]
        lid3, tid3 = jids[0], jids[1]
        pump_until(lambda: jobs_state()[lid3]["state"] == "running"
                   and page.worker is not None
                   and page.worker._proc is not None,
                   timeout=60, what="S6 long_c 进入编码且 ffmpeg 已启动")
        check("S6 前置：tiny_c 尚在排队", jobs_state()[tid3]["state"] == "queued")
        st, obj = call("POST", f"/jobs/{tid3}/cancel")
        check("S6 取消排队中成员 200", st == 200)
        pump_until(lambda: jobs_state()[lid3]["state"] == "done"
                   and page.worker is None,
                   timeout=300, what="S6 批次排空")
        check("S6 被取消者终态保持 canceled", jobs_state()[tid3]["state"] == "canceled")
        check("S6 被取消者无产物",
              not (dir_a / "tiny_c.cf.archive-crf30.mkv").exists())
        check("S6 被取消者无分片", not parts_dir(tiny_c, CodecSettings()).exists())
        check("S6 批内其余照常完成", jobs_state()[lid3]["state"] == "done")

        # ---- S7 托盘退出悬挂（Reviewer H2）：引擎空闲+排队组冻结时 halt 必达 ----
        st, obj = call("POST", "/queue/pause")     # 空闲时冻结引擎
        check("S7 空闲冻结 200", st == 200)
        tiny_d = dir_a / "tiny_d.mkv"
        make_src(tiny_d, 2)
        st, obj = call("POST", "/jobs", {"files": [str(tiny_d)]})
        did = obj["jobs"][0]["id"]
        pump_until(lambda: jobs_state()[did]["state"] == "queued"
                   and page.worker is None and page._api_groups,
                   timeout=30, what="S7 冻结排队落定")
        st, obj = call("GET", "/health")
        check("S7 busy=True（托盘会走 halt 分支）", obj.get("busy") is True)
        done_msgs = []
        page.allDone.connect(lambda ok, m: done_msgs.append(m))
        page.halt()                                 # worker=None：必须直发 allDone
        check("S7 halt 直发终结信号（_quit_pending 必达解锁）", bool(done_msgs))
        check("S7 排队组已清空", not page._api_groups)
        check("S7 冻结任务标记 canceled", jobs_state()[did]["state"] == "canceled")
        st, obj = call("POST", "/jobs", {"files": [str(tiny_d)]})
        check("S7 halt 后提交被拒 409", st == 409)
        page.allDone.disconnect()

        # ---- 收尾 ----
        if page.worker is not None:
            pump_until(lambda: page.worker is None, timeout=60, what="收尾 worker 退出")
        page.api_server.stop()
        page.api_server = None

    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
