# CrispFrame HTTP API 文档

让其他程序批量驱动 CrispFrame 做自动化视频压缩（SVT-AV1 存档 + 三项验证）。

- **版本**：随软件版本（`GET /health` 的 `version` 字段，当前 2.1.1）
- **Base URL**：`http://127.0.0.1:8366`（端口在 GUI 可调，1024–65535）
- **传输**：HTTP/1.1，请求与响应体均为 UTF-8 JSON；支持 keep-alive
- **安全模型**：仅监听 `127.0.0.1`，局域网不可访问，无需鉴权。同机的任何本地
  进程都可以提交任务——请不要在有不可信本地用户的环境中开启

## 一、开启服务

1. 打开 CrispFrame（GUI）→ 存档压缩页
2. 勾选「**API 服务**」（端口默认 8366，可改）
3. 状态标签显示 `http://127.0.0.1:8366 · 运行中（排队 N / 编码 N / 暂停 N）`

要点：

- 服务随 GUI 存活；**任务运行中关闭窗口会缩到系统托盘**，API 照常可用
  （托盘菜单「退出」= 软停，当前分段结束后停止，分片保留）
- API 默认单路。在存档页「API 并行」旁点击「双路」，可以同时处理两个不同视频。
  手动批次和 API 批次不同时编码，编码参数与完整验证保持原有设置。
- 取消勾选即停止服务；已在跑/排队的任务不受影响（只是无法再通过 HTTP 查询）

## 二、任务模型

### 状态机

```
queued ──▶ running ──▶ done      （编码+验证全部通过，产物已落盘）
   │          │   ├──▶ failed    （编码失败：残件已删 / 验证未通过：成品保留、
   │          │   │              分片已删；两种情况源片均保留）
   │          │   └──▶ skipped   （输出已存在 / 源像素格式不支持等，未动源片）
   │          └──────▶ paused    （暂停：分片保留，恢复后自动续跑）
   ├──▶ canceled                 （排队中取消 / 随批停止 / 应用退出）
   └──▶（探测失败）──▶ failed
```

### 任务记录字段（GET /jobs、GET /jobs/{id} 返回）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | int | 任务 id（会话内自增；**重启软件后失效**） |
| `path` | str | 源片绝对路径 |
| `group_id` | int | 提交批次 id（一次 POST /jobs = 一组） |
| `crf` / `container` | int/str | 本次任务编码参数 |
| `output_dir` | str | 输出目录（绝对路径）；空串 = 源片所在目录 |
| `name` | str | 成品文件名模板（见「存档语义」） |
| `output` | str | **成品的绝对路径**（提交时按 `output_dir` + `name` + 容器扩展名解析定下；恢复/续跑的任务沿用） |
| `state` | str | `queued / running / done / failed / skipped / canceled / paused` |
| `message` | str | 终态原因；`done` 时为产物文件名 |
| `done_s` / `total_s` | float | 当前阶段进度（秒；不可测阶段为 0/0；成功终态两者都为源片实测时长） |
| `fps` | float | 当前分段短时编码帧率（约 2s 更新；非编码阶段为 0） |

### 存档语义（与手动操作完全一致）

- 输出：默认 `{源片目录}/{源片名}.cf.archive-crf{N}{容器扩展名}`；可用 `output_dir`
  （输出目录，绝对路径，不存在会自动创建）与 `name`（文件名模板，不含扩展名——
  扩展名恒由容器追加）自定义，例如
  `{"output_dir": "E:/档案", "name": "{parent} - {name}"}`
  → `E:/档案/第01集 - 第01话.mkv`
- 文件名模板占位符：`{name}` 源文件名（不含扩展名）/ `{crf}` 画质 /
  `{parent}` 源片所在文件夹名；字面大括号写 `{{ }}`。多个同名源片输出到同一目录时，
  让模板包含 `{parent}` 区分
- **安全闸**（提交时逐文件预检，不过的进 `skipped` 并写明原因）：
  - 成品路径不能等于源片本身——`输出路径与源文件相同…`
  - 不覆盖已有成品——`输出已存在（…）`
  - 同批 / 在队任务落到同一路径时明确拒绝，不静默改名——`输出路径冲突：与 任务 #N …`
  - 输出目录建不出来——`输出目录不可用…`
- 分片始终落在源片目录，与输出位置无关：改了 `output_dir` / `name` 之后重新提交，
  之前暂停保留的分片照样续跑
- 全流保留（多音轨/字幕/章节/元数据），位深/色彩/时基跟随源片
- 编码完成后自动三项验证（体积 / 元数据 / 主画面与全部音轨完整解码查错）；
  未通过验证则**成品保留在磁盘**（源片保留），任务记为 `failed`——请人工复检
  （CLI `--verify-only`）后再处置；重新提交同源片会因成品已存在被 skipped
- **断点续跑**：长片按 600s 分段，进度落盘；任务被暂停/中断后，**重新提交
  同一源片（同参数）即从断点继续**，已完成的分段不重编
- **幂等**：成品已存在的源片提交时直接 `skipped`（不重复压缩、不覆盖）
- 像素格式仅支持 yuv420p / yuv420p10le（4:2:2/4:4:4 源会被跳过并在
  message 说明）

## 三、端点

### GET /

服务自述。

```json
{ "service": "crispframe-api", "version": "2.1.1", "endpoints": ["..."] }
```

### GET /health

健康与队列概况。

```json
{ "ok": true, "service": "crispframe-api", "version": "2.1.1",
  "parallel": 2, "busy": true, "queued": 2, "running": 2, "paused": 0 }
```

`busy` = 存在 queued/running/paused 任务。轮询建议间隔 2–5 秒。

### POST /jobs

提交批量压缩任务。**立即返回**（探测与编码异步进行）。

请求体：

| 字段 | 必填 | 说明 |
|---|---|---|
| `files` | ✓ | 源片路径数组，1–256 个；**务必传绝对路径**（相对路径按服务端进程的工作目录解析，跨进程调用方极易踩错）；扩展名需在支持列表（mp4/m4v/mkv/avi/webm/mov/ts/m2ts/flv） |
| `crf` |  | 整数 0–63，默认 30（25-27 稳 / 30 甜点 / 32 省） |
| `container` |  | 默认 `"matroska"`；可用值见下表 |
| `output_dir` |  | 输出目录，**必须是绝对路径**（相对路径 → 400），不存在会自动创建；省略 / 空串 = 源片所在目录 |
| `name` |  | 成品文件名模板（占位符见「存档语义」）；省略 / 空串 = 默认 `{name}.cf.archive-crf{crf}`。含未知占位符 / 大括号不成对 → 400 |

```json
{ "files": ["D:/videos/a.mkv", "D:/videos/b.mp4"], "crf": 30, "container": "matroska",
  "output_dir": "E:/档案", "name": "{parent} - {name}" }
```

响应 `202`：

```json
{
  "group_id": 7,
  "jobs": [ { "id": 8, "path": "D:/videos/a.mkv", "state": "queued",
              "output_dir": "E:\\档案", "name": "{parent} - {name}",
              "output": "E:\\档案\\videos - a.mkv", "...": "..." } ],
  "skipped": [ { "path": "D:/videos/old.mkv", "reason": "输出已存在（不覆盖；可能是已归档成品或验证未过保留件）" } ]
}
```

`skipped` 的 `reason` 取值：`文件不存在` / `不支持的扩展名：.xxx` /
`同批次内重复路径` / `已在本会话队列/列表中`（含正在跑的任务与 GUI 手动列表）/
`输出已存在（…）` / `输出路径与源文件相同（…）` / `输出路径与本批源片 … 相同（会覆盖它）` /
`输出路径冲突：与 任务 #N …`（或 `与 本会话手动任务 …`——撞上了 GUI 里正在跑的批次）/
`输出目录不可用…` / 文件名渲染不合法（如 `文件名含 Windows 不允许的字符…`）。

整个 `output_dir` 访问不了（断网的网络路径、是个文件等）时整单 `400`，一个任务都不建。

**未知字段一律 400**（如把 `output_dir` 写成 `outputdir`）：写错的字段名若被静默忽略，
成品会落到源片目录而不是调用方要的地方——宁可当场报错。

容器可用值（随本机 ffmpeg 实测过滤，与 GUI 下拉一致；AV1 支持集）：

| container | 扩展名 | 备注 |
|---|---|---|
| `matroska` | .mkv | 推荐·全兼容，字幕/多音轨/章节原样保留（MP4 的 tx3g 字幕自动转 srt）；封面图存为 Matroska 封面附件 |
| `mp4` | .mp4 | 字幕转 mov_text（位图字幕转不了，开工前报错） |
| `avi` / `flv` / `mpegts` / `asf` / `nut` / `wtv` | — | 各有容器限制，详见 README |

错误：`400` schema 不合法（body 非法 JSON / 未知字段 / files 空 / 超 256 个 / crf 非法 /
container 不支持 / name 模板非法 / output_dir 非绝对路径或含非法字符）。

### GET /jobs · GET /jobs/{id}

- `GET /jobs` → `{"jobs": [任务记录...]}`（按创建顺序）
- `GET /jobs/{id}` → 单条任务记录；`404` 任务不存在；`400` id 非整数

### POST /jobs/{id}/cancel

取消任务。对**排队中**任务直接移除——包括同批次内尚未轮到的任务（取消后
轮到时直接跳过，不编码）；对**编码中**任务只终止该文件（残件与分片删除，
同批其余文件继续）；对 `paused` 任务标记取消。已结束（done/failed/
skipped/canceled）→ `409`；不存在 → `404`；id 非整数 → `400`。

响应 `200`：`{ "id": 8, "state": "canceled" }`

### POST /queue/pause

暂停引擎（与 GUI「暂停」按钮同一语义）：立即终止当前分段（作废），已完成
分段与排队批次全部冻结，分片保留。

响应 `200`：`{ "paused": true }`。引擎空闲时也可调用（冻结后续提交的调度）。

### POST /queue/resume

恢复引擎：冻结解除；所有 `paused` 任务按原参数自动重排队（新任务 id，
`resumes` 指向旧 id；`output_dir` / `name` / `output` 原样带过去），分片断点续跑，
排队批次继续 FIFO 调度。

响应 `200`：

```json
{ "resumed": true, "requeued": [ { "id": 12, "path": "D:/videos/a.mkv", "resumes": 8 } ] }
```

注：GUI 手动暂停的源片不在此列（GUI 的「继续存档」按钮走原有人机流程）。

## 四、错误格式与状态码

所有错误响应体统一为：`{ "error": "人话描述" }`

| 状态码 | 场景 |
|---|---|
| 200 | 查询/操作成功 |
| 202 | 批量提交已受理（异步执行） |
| 400 | 请求体/schema/id 格式不合法 |
| 404 | 路径或任务不存在 |
| 405 | 方法不允许（仅支持 GET/POST） |
| 409 | 任务已结束，无法取消 |
| 500 | 服务内部错误 |
| 504 | GUI 线程 15 秒未响应（软件被系统挂起/无响应时可能发生）。**只代表响应超时，不代表未执行**——GUI 恢复后迟到处理仍会提交；此时重试提交是安全的（重复任务会被幂等 skipped） |

## 五、完整示例

### curl 工作流

```bash
B=http://127.0.0.1:8366
# 提交批量（成品统一放到 E:/档案，文件名 = 源片所在文件夹名 - 源文件名）
curl -s -X POST $B/jobs -H "Content-Type: application/json" \
  -d '{"files":["D:/videos/a.mkv","D:/videos/b.mp4"],"crf":30,"output_dir":"E:/档案","name":"{parent} - {name}"}'
# 查进度
curl -s $B/jobs/8
# 暂停 / 恢复 / 取消
curl -s -X POST $B/queue/pause
curl -s -X POST $B/queue/resume
curl -s -X POST $B/jobs/8/cancel
```

### Python 批量脚本（提交 + 轮询 + 汇总）

```python
import http.client, json, time

BASE = ("127.0.0.1", 8366)

def api(method, path, body=None):
    c = http.client.HTTPConnection(*BASE, timeout=30)
    c.request(method, path,
              json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None,
              {"Content-Type": "application/json"} if body else {})
    r = c.getresponse()
    data = json.loads(r.read().decode("utf-8"))
    c.close()
    if r.status >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status}: {data}")
    return data

api("POST", "/jobs", {"files": [r"D:\videos\a.mkv", r"D:\videos\b.mp4"], "crf": 30})
while True:
    jobs = api("GET", "/jobs")["jobs"]
    if not any(j["state"] in ("queued", "running") for j in jobs):
        break
    time.sleep(5)
for j in jobs:
    print(f'{j["state"]:8}  {j["path"]}  {j["message"]}')
```

## 六、注意事项与限制

- **GUI 必须在运行**：服务由 GUI 承载；软件没开就没有 API。建议配合
  「任务运行中关窗缩托盘」保活使用
- **任务簿在内存**：重启软件后旧任务 id 查询返回 404；未完成的任务重新提交
  同一源片（`output_dir` / `name` 可以变，分片在源片目录不受影响）即可续跑
- **关机联动**：GUI 的「完成后关机」复选框对 API 批次同样生效——整个队列
  排空（无排队组且编码空闲）才启动 60 秒倒计时，可点「取消关机」中止
- **参数锁**：API 暂不支持 preset/位深/音轨等定制（位深自动跟随源片，preset
  定版 4，8K 级分辨率自动上调 ≥5）；有需求提 issue
- **端口被占**：勾选时绑定失败会弹窗提示，换一个端口再勾
