# CrispFrame

开源的自托管**视频归档压缩工具**：用 SVT-AV1 恒定画质直编，把视频压成体积小、可长期保存、经过完整性验证的档案。PySide6 GUI + 命令行双入口，Windows 便携包开箱即用。

## 它做什么

- **存档压缩**：分段 ffmpeg 直编（SVT-AV1 恒定画质），定版配方
  crf30/preset4/tune=0，实测常见素材体积约为源片的 **1/9～1/120**
- **暂停/断点续跑**：长片按 10 分钟切段逐段直编——「暂停」随时可关软件，
  重新加入源片自动从断点继续；全部段完成后流拷贝合并并从源片回挂章节/元数据
  （分片清单写明每段时长，段边界严丝合缝——不带的话 concat 会把音轨预滚多算进
  每段偏移，每个边界空出预滚那么长；VFR 源段首落进画面空洞的分段按时间基准差补偿，
  不再整体提前。每条边界贴着下一段的第一帧切：开工前先让 FFmpeg 报一次这份源片的
  编码器时间网格和头几帧的位置，段尾用 trim 与下一段的 -ss 取同一个阈值，每一帧恰好
  归一段、片尾一帧不少——不做这两步的话，贴着帧切会前后两段互相推让、每个边界丢一帧。
  分片的编码器时基跟随源流时基，段尾 -t 与 trim、下一段 -ss 在同一个时基上比——时间戳
  不在帧率网格上的源片（帧周期慢慢漂移的录屏、时间戳跳变、VFR）段边界同样一帧不丢）
- **全流保留**：默认保留目标容器支持的多音轨、字幕、章节、全局元数据（基于 `-map 0`；数据流按既有策略去除）。运动视频轨
  重编，识别出的常规附带封面图原样保留。目标容器装不下的字幕自动转码（MP4 的 tx3g 字幕进 MKV → srt；
  字幕进 MP4 系 → mov_text）——转码在合并时直接从源片做，不经过分段，时间戳与画面严格
  对齐；转不了的（如位图字幕转文本）开工前就报错，不白编。音轨转码（AAC）同样不经过
  分段，合并时直接从源片整条转码，段边界处没有编码器预热的静音。各轨的 default/forced 标记与
  源片逐路相同、MKV 成品里各轨顺序与源片一致（MP4 系的封面轨由封装器排在最后）；封面在
  MKV 里存为 Matroska 封面附件、在 MP4 系里仍是封面轨
- **输出目录 / 文件名可自定义**：GUI 填「输出目录」+「文件名称」模板（`{name}` 源文件名 /
  `{crf}` 画质 / `{parent}` 源片所在文件夹名，扩展名由容器自动追加），列表逐行实时预览成品
  路径；CLI `--output-dir` / `--name`，API `output_dir` / `name`。留空 = 源片所在目录 +
  `源名.cf.archive-crfN`（与从前一致）。三个入口过同一套安全闸：**成品绝不覆盖源片**、
  不覆盖已有成品、同批/在队任务撞同一路径时明确拒绝并点名先占者（不静默改名）
- **忠实副本**：位深（8/10bit）、色彩空间、时基（含 VFR）跟随源片；输出元数据与源严格一致
- **容器全量化**：20 种输出容器，按编码器实测兼容矩阵动态过滤（muxer 层硬拒的不会出现在下拉里）
- **编码后自动三项验证**：体积报告 / 元数据严格比对（分辨率·像素格式逐项 + 帧率数值比对
  0.01fps 容差 + 时长误差<0.5s + 主视频包数核对；包数不同时再比较双方实际解码帧数）/**完整解码主画面与全部音轨查错**（后台线程收集，可停止；不是全部其他流的逐帧无损证明）——未通过则
  **成品保留**待人工处置（`--verify-only` 可单独复检），绝不静默误归档；保留件占终名，
  重提交同源片会被「输出已存在」拦下（重编需先移除或 CLI `--force`）。帧率用数值比对是因为
  MKV 毫秒时间戳无法精确表达 59.94/119.88 这类高分母帧率（纯 remux 也会被读成别的分数，
  伪差 ≤0.0001fps，真实帧率变化最小 0.024fps）
- **失败自愈**：SVT 对 8K 级分辨率（面积≥20M）拒绝 preset<5 → 自动升档 preset5；
  编码进程被外部无声终止（退出码非零且零错误输出）→ 报人话并自动重试一次
- **逐核 CPU 调度**：大小核混合架构上可按逻辑处理器勾选参与编码的核
  （任务管理器式对话框，编码中即时生效；CLI `--affinity`）
- **托盘保活**：任务运行中关闭窗口 = 缩到系统托盘后台继续跑（托盘 tooltip 显示进度、
  完成气泡通知）；托盘菜单「退出」为软停——当前段结束即停、已完成分片保留可续跑
- **持久运行日志**：GUI/CLI 关键事件写 `logs/run-*.log`（挂机被重启/断电打断后可
  事后排查）；每次启动一个会话文件，**自动只保留 1 天**（>24h 的旧文件下次启动清理）
- **像素格式守门**：4:2:2 / 4:4:4 等无法"元数据一致"的源在编码前预检拒绝并给出人话指引

## 快速开始

GUI：双击 `CrispFrame.exe`，拖入视频，选 CRF 与容器，点「开始存档」。要把成品放到别处，
填「输出目录」（不存在会自动创建）或改「文件名称」模板，列表里逐行可见成品将落在哪。

CLI：

```bash
python -m crispframe input.mkv                       # 存档（crf30/preset4 → MKV，自动验证）
python -m crispframe input.mkv --crf 27 --container mp4
python -m crispframe input.mkv --preset 5            # 更快的速度档
python -m crispframe input.mkv --output-dir E:\档案             # 换输出目录，文件名照默认
python -m crispframe input.mkv --output-dir E:\档案 --name "{parent} - {name}"   # 文件名模板
python -m crispframe input.mkv -o E:\档案\成片.mkv               # 完整路径（扩展名须与容器一致）
python -m crispframe 源.mkv --verify-only 成品.mkv    # 只验证已有成品（含与源逐项比对）
```

产物命名：默认 `{源名}.cf.archive-crf{N}.{容器}`，落在源片所在目录。`--output-dir` 换目录
（自动创建），`--name` 改文件名模板——占位符 `{name}` 源文件名 / `{crf}` 画质 / `{parent}`
源片所在文件夹名，字面大括号写 `{{ }}`，扩展名恒由容器追加（模板里不写）。同名产物不覆盖
（`--force` 覆盖）；成品路径与源片相同时直接拒绝，`--force` 也不例外——归档永远不会覆盖
源片。分片始终落在源片目录，与成品写到哪里无关：换了输出目录/文件名，之前暂停的分片照样续跑。

## 竖屏视频的背景模糊填充

在归档设置中选择「背景模糊」档位。默认关闭填充。开启后保留主体像素尺寸，左右各补偶数列至约 16:9，背景随视频同步变化。2160×3840 会输出 6828×3840，播放前请确认设备能解码该尺寸。成品是独立文件，不修改订阅项目。

关闭填充时使用原有 AV1 归档。开启后统一使用 H.264 高保真分区域编码，默认输出 MP4，优先保留中心细节，仍为有损编码。命令行使用 `--high-fidelity` 默认 2 档，也可直接指定 `--canvas-blur 1` 至 `--canvas-blur 4`。高保真需要 FFmpeg 支持 libx264 和 addroi。音轨默认复制，若 MP4 不支持源音轨，可在命令行加 `--container matroska`。导出示例：

```powershell
python -m crispframe input.mp4 --high-fidelity --canvas-blur 3 -o wallpaper.mp4
```

## 关键参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--crf` | 30 | 25-27 稳 / 30 甜点 / 32 省 |
| `--preset` | 4 | SVT 速度档 1-13，越小越慢越省 |
| `--container` | mkv | mkv / mp4 / mov / webm / avi / ts …（按本机 ffmpeg 实测过滤；也接受 `.mp4` 这类扩展名写法） |
| `--output-dir` / `--name` | 源片目录 / `{name}.cf.archive-crf{crf}` | 输出目录（自动创建）/ 文件名模板（见上） |
| `-o` | — | 成品完整路径；指向目录 = 用默认文件名，未给 `--container` 时按扩展名选容器 |
| `--no-verify` | 关 | 跳过编码后验证（不推荐） |
| `--force` | 关 | 覆盖已存在的同名产物 |
| `--affinity` | auto | auto / all / p（仅大核）/ e（仅小核）/ 逻辑核编号列表 |
| `--restart` | 关 | 清除未完成分片，从头开始存档 |

8K 级分辨率（宽×高 ≥ 20M 像素，如 4K×2 直出）会自动上调 preset ≥5——SVT-AV1 上游限制。

## HTTP API（批量自动化）

**完整文档见 [API.md](API.md)**（端点详解 / 状态机 / 错误码 / 完整示例）。

GUI 存档页勾选「API 服务」即在本机起 REST 服务（默认端口 8366，仅监听
127.0.0.1，局域网不可访问）。其他程序提交文件列表即可批量压缩：任务与 GUI
共用同一引擎串行执行（编码中提交自动排队），GUI 日志区实时可见，任务运行中
关窗缩托盘后 API 照常可用。

| 端点 | 说明 |
|---|---|
| `GET /health` | 服务/版本/队列状态 |
| `POST /jobs` | `{"files": [...], "crf"?: 30, "container"?: "matroska", "output_dir"?: "E:/档案", "name"?: "{parent} - {name}"}` → 202 |
| `GET /jobs` · `GET /jobs/{id}` | 任务列表 / 详情（state、进度秒、fps、成品路径 `output`、终态原因） |
| `POST /jobs/{id}/cancel` | 取消（排队移除；编码中只终止该文件，批内其余继续） |
| `POST /queue/pause` · `POST /queue/resume` | 暂停引擎（分片保留）/ 恢复（paused 任务自动重排队续跑） |

任务状态：`queued → running → done / failed / skipped / canceled / paused`。
语义与手动存档一致：输出默认落源片目录 `*.cf.archive-crfN.ext`，可用 `output_dir`（绝对路径，
自动创建）/ `name`（文件名模板）自定义，任务记录的 `output` 字段就是成品的绝对路径；编码后
自动三项验证、未过验证**成品保留**（复检用 `--verify-only`；重提交同源片会因成品
已存在被 skipped）；**重提交未完成的源片 = 分片断点续跑**。

curl 示例：

```bash
curl -X POST http://127.0.0.1:8366/jobs -H "Content-Type: application/json" \
     -d '{"files": ["D:/videos/a.mkv", "D:/videos/b.mp4"], "crf": 30}'
curl http://127.0.0.1:8366/jobs/1
```

Python 示例：

```python
import http.client, json, time

def api(method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", 8366, timeout=30)
    c.request(method, path, json.dumps(body) if body else None,
              {"Content-Type": "application/json"} if body else {})
    r = c.getresponse(); data = json.loads(r.read()); c.close()
    return r.status, data

st, resp = api("POST", "/jobs", {"files": ["D:/videos/a.mkv", "D:/videos/b.mp4"]})
while any(j["state"] in ("queued", "running") for j in api("GET", "/jobs")[1]["jobs"]):
    time.sleep(5)
for j in api("GET", "/jobs")[1]["jobs"]:
    print(j["path"], j["state"], j["message"])
```

注：API 任务簿在软件会话内存中，重启软件后旧任务 id 失效（重新提交即可续跑）；
「完成后关机」复选框对 API 批次同样生效（整个队列排空才计时）。

## 实测参考

| 源 | 产物 | 压缩比 |
|---|---|---|
| 2.5GB 4K60 H.264 真人片 | 288MB AV1 | ~9:1 |
| 95GB FFV1 4:4:4 无损母带（44min） | 786MB AV1 | ~124:1 |
| 26.6MB 1080p 动漫 | 3.0MB AV1 | ~9:1 |

（crf30/preset4；体积与内容强相关，以上为参考点。）

## 构建 Glass 便携包

在 Windows x64 上安装 Visual Studio 2022 Build Tools（C++ 和 Windows SDK），用项目虚拟环境安装 requirements.txt。把 ffmpeg.exe 和 ffprobe.exe 放到 build/ffmpeg_bundle/，也可使用系统已配置的工具。

运行 `.\.venv\Scripts\python.exe make_dist.py`。脚本按当前 Python 版本缓存官方嵌入包，从源码和当前图标编译启动器，生成 `build/CrispFrame-Glass-<版本>-win64.zip` 并输出 SHA-256。解压后运行 `CrispFrame-Glass/CrispFrame.exe`。同版本重建请先移走原 ZIP。旧目录、运行日志和已有启动器不会作为打包输入。

## 目录结构

```
crispframe/        包（cli / codec / pipeline / verify / ffutils / api_server / output）
archive_page.py    存档 GUI 页（含 API 服务开关与任务调度）
gui.py             应用壳
make_dist.py       便携包构建
launcher/          Windows 启动器
tests/             测试（verify / api / 分段 / 自愈重试 / 逐流修正（封面图·字幕转码）/ 托盘保活 / 关机 / 输出目标 / CLI / GUI 输出）
```

## 已知限制

- 只做压缩不改内容：无超分/插帧/降噪（AI 处理请用专业工具，处理完的成品同样可以用本工具归档）
- 源像素格式仅支持 yuv420p / yuv420p10le（4:2:2/4:4:4 源需先转 4:2:0——SVT-AV1 不支持其他采样）
- 编码为 CPU 软编：速度取决于核心数（4K60 约 0.3-1x 实时），不依赖独立显卡
- 封面图：图像字节原样保留。MKV 成品里是 Matroska 封面附件（cover.jpg / cover.png），MP4 系
  成品里仍是封面轨；MKV 目标下封面编码不是 JPEG/PNG（罕见）时留作一路单帧视频轨
- 按源片布局合并被 FFmpeg 拒绝时自动退回通用合并：存档照常完成、日志里有 ⚠ 提示，此时
  各轨的 default 标记与封面形态不保证与源片一致
- 段边界的位置是预测出来的（固定帧率 + 时间戳取整到流时基的模型，边界的条数不限）：时间戳
  不规则的 VFR 源退到离预计位置一小格之前；时间戳慢慢漂移或有跳变的源片头几帧的网格外推到
  边界会偏。这两种情况划分照样精确（分片的编码器时基跟随源流时基，帧的归属不依赖预测），
  只是该段的首帧可能不在整格上、最多早一帧；FFmpeg 报不出时间网格的源片（日志有 ℹ 提示）
  按名义时长切，同样不丢帧。预测准的源片第 2 段起的画面与源片分毫不差

## License

MIT
