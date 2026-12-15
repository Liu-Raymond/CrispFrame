"""输出目标解析：源片 + 输出设置 → 成品路径（GUI / API / CLI 共用的唯一出口）。

成品路径 = 输出目录 + 文件名模板 + 容器扩展名：
- 输出目录留空 = 源片所在目录（默认，与历史行为一致）
- 文件名模板默认 "{name}.cf.archive-crf{crf}"。占位符：{name} 源文件名（不含
  扩展名）/ {crf} 画质 / {parent} 源片所在文件夹名；字面大括号写 {{ }}
- 扩展名恒由输出容器决定并自动追加（模板里不写扩展名，杜绝扩展名与容器错配）

分片目录不受输出设置影响，仍落在源片所在目录（按源片 + CRF + 容器键控，见
archive_job.parts_dir）：已编码的分片只取决于源片与编码参数，与成品写到哪里
无关——这样改了输出目录/文件名之后，之前暂停保留的分片照样续跑，也不会在
旧输出目录里留下孤儿分片。

安全闸（三个入口过同一套检查，见 plan_output）：
- 成品路径绝不能等于源片——自定义目录/名称后才可能出现，等于源片 = 归档覆盖源片
- 文件名必须是合法 Windows 文件名（非法字符 / 保留设备名 / 末尾点与空格）
- 同批 / 在队的多个任务落到同一路径 = 冲突，明确拒绝而不是静默改名或互相覆盖
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_NAME = "{name}.cf.archive-crf{crf}"
NAME_PRESETS = (DEFAULT_NAME, "{name}",
                "{parent} - {name}.cf.archive-crf{crf}", "{parent} - {name}")
PLACEHOLDERS = {                # 占位符 → 人话说明（GUI 提示与报错共用）
    "name": "源文件名（不含扩展名）",
    "crf": "画质 CRF",
    "parent": "源片所在文件夹名",
}

_TOKEN = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = ({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
             | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)})


class OutputError(ValueError):
    """输出设置 / 成品路径不合法。消息即人话，可直接进 GUI 日志与 API skipped.reason。

    out：出错时已解析出的成品路径（可能为 None）——CLI 用它把「哪个文件」点名到消息里，
    调用方不必自己再算一遍路径。"""

    def __init__(self, msg: str, out=None):
        super().__init__(msg)
        self.out = out


@dataclass(frozen=True)
class OutputSpec:
    dir: str | None = None       # 输出目录；None/"" = 源片所在目录
    name: str = DEFAULT_NAME     # 文件名模板（不含扩展名，扩展名恒由容器追加）


# ---------------------------------------------------------------- 路径比较

_ABSENT_TTL = 2.0          # 「尚不存在」的目录键多久内不重新探测（秒）
_dir_cache: dict[str, tuple[str, bool, float]] = {}    # 目录 → (键, 探测时已存在, 时刻)


def _cache_dir(d: str, key: str, exists: bool) -> str:
    if len(_dir_cache) >= 8192:
        _dir_cache.clear()
    _dir_cache[d] = (key, exists, time.monotonic())
    return key


def _dir_key(d: str) -> str:
    """目录的比较键：从最深的已存在祖先解析，尚不存在的各级原样拼接。

    Windows 上一次 resolve() 要十几次系统调用（实测约 0.4ms），网络目录上更是一次
    往返，而 GUI 列表每敲一个字符就把几百行全部重演一遍——已存在的目录长期缓存。
    尚不存在的目录不能长期缓存：它之后若被建成联接点，陈旧的键会认不出两条写法
    其实是同一目录（冲突检测会漏；源片保护走 samefile，不受影响），只缓存
    _ABSENT_TTL 秒——够一次重算内的几百行共用，下一次重算再看一眼盘。"""
    hit = _dir_cache.get(d)
    if hit is not None and (hit[1] or time.monotonic() - hit[2] < _ABSENT_TTL):
        return hit[0]
    try:
        if os.path.isdir(d):
            return _cache_dir(d, os.path.normcase(str(Path(d).resolve())), True)
    except OSError:
        pass                                  # 不可达的网络路径等：下面退回纯词法键
    p = Path(os.path.abspath(d))              # 词法规范化（折叠 ..）
    key = (os.path.normcase(str(p)) if p.parent == p
           else os.path.normcase(os.path.join(_dir_key(str(p.parent)), p.name)))
    return _cache_dir(d, key, False)


def path_key(p) -> str:
    """路径比较键（Windows 不分大小写）。

    文件名部分不含路径分隔符，直接拼在父目录键后面：已存在的各级目录链接照常
    被（缓存的）父目录键解析，省掉对每个文件单独 resolve()。"""
    p = Path(p)
    return os.path.normcase(os.path.join(_dir_key(str(p.parent)), p.name))


def same_file(a, b) -> bool:
    """两路径是否同一文件：都在盘上按卷号+文件号比（覆盖大小写/硬链接/联接点），
    否则退回路径键比较。先查 b——成品通常还不存在，一次 stat 就能走短路。"""
    try:
        if Path(b).exists() and Path(a).exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    return path_key(a) == path_key(b)


# ---------------------------------------------------------------- 文件名模板

def _unbalanced(template: str) -> None:
    raise OutputError(
        f"文件名模板大括号不成对：{template}（占位符写成 {{name}}，字面大括号写成 {{{{ }}}}）")


def validate_template(template) -> None:
    """模板语法检查（不需要源片）：非空、大括号成对、只含已知占位符。"""
    if not isinstance(template, str) or not template.strip():
        raise OutputError("文件名模板不能为空")
    help_ = " / ".join(f"{{{k}}} {v}" for k, v in PLACEHOLDERS.items())
    pos = 0
    for m in _TOKEN.finditer(template):
        if "{" in template[pos:m.start()] or "}" in template[pos:m.start()]:
            _unbalanced(template)
        key = m.group(1)
        if key is not None and key not in PLACEHOLDERS:
            raise OutputError(f"文件名模板含未知占位符 {{{key}}}（可用：{help_}）")
        pos = m.end()
    if "{" in template[pos:] or "}" in template[pos:]:
        _unbalanced(template)


def render_name(template: str, src, crf: int) -> str:
    """模板 + 源片 → 成品文件名（不含扩展名）。值原样代入，不会被再次扫描。"""
    validate_template(template)
    src = Path(src)
    values = {"name": src.stem, "crf": str(int(crf)), "parent": src.parent.name}

    def sub(m):
        token = m.group(0)
        if token == "{{":
            return "{"
        if token == "}}":
            return "}"
        key = m.group(1)
        if not values[key]:
            raise OutputError(
                f"文件名模板用了 {{{key}}}，但源片 {src.name} 没有上级文件夹名"
                f"（位于磁盘根目录）——请换一个模板")
        return values[key]

    return _TOKEN.sub(sub, template)


# ---------------------------------------------------------------- 文件名 / 目录

def validate_filename(name: str) -> None:
    """Windows 文件名合法性：非空、无非法字符、非保留设备名、不以点或空格结尾
    （这两者 Windows 会静默剥掉，成品名就与预期不符了）。"""
    if not name or not name.strip():
        raise OutputError("文件名为空")
    if _BAD_CHARS.search(name):
        raise OutputError(f'文件名含 Windows 不允许的字符 <>:"/\\|?*：{name}')
    if name != name.rstrip():
        raise OutputError(f"文件名不能以空格结尾：{name!r}")
    if name.endswith("."):
        raise OutputError(f"文件名不能以点结尾：{name!r}")
    if name.split(".", 1)[0].rstrip().upper() in _RESERVED:
        raise OutputError(f"文件名是 Windows 保留设备名（CON/NUL/COM1 等）：{name}")
    if len(name.encode("utf-16-le")) > 510:
        raise OutputError(f"文件名超过 255 个字符：{name[:40]}…")


def normalize_dir(dir_str) -> Path | None:
    """输出目录字符串 → 绝对 Path；空 → None（= 源片所在目录）。纯校验，不碰文件系统。

    相对路径按进程工作目录解析，跨进程调用方（API / 拖入文件的 GUI）极易踩错，
    一律要求绝对路径。"""
    s = (os.fspath(dir_str) if dir_str else "").strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":   # 资源管理器"复制为路径"带引号
        s = s[1:-1].strip()
    if not s:
        return None
    if s.startswith("\\\\.\\"):        # 设备命名空间（\\.\PhysicalDrive0 之类）：永远不是输出目录
        raise OutputError(f"输出目录不合法（设备命名空间路径）：{s}")
    p = Path(s)
    if not p.is_absolute():
        raise OutputError(f"输出目录必须是绝对路径（收到 {s!r}）")
    for part in p.parts[1:]:
        try:
            validate_filename(part)
        except OutputError as e:
            raise OutputError(f"输出目录不合法（{part}）：{e}") from None
    return p


def validate_spec(spec: OutputSpec) -> None:
    """输出设置整体检查（与具体源片无关的部分）。"""
    normalize_dir(spec.dir)
    validate_template(spec.name)


def is_custom(spec: OutputSpec) -> bool:
    """是否偏离默认（源片目录 + 默认名）——GUI 据此决定是否逐行显示成品路径。"""
    return bool(spec.dir and os.fspath(spec.dir).strip()) or spec.name != DEFAULT_NAME


# ---------------------------------------------------------------- 成品路径

def resolve_output(src, crf: int, container_ext: str, spec: OutputSpec) -> Path:
    """源片 → 成品完整路径。纯计算：不创建目录、不读写文件系统。"""
    d = normalize_dir(spec.dir)
    name = render_name(spec.name, src, crf) + container_ext
    validate_filename(name)
    return (d or Path(src).parent) / name


def guard_source(src, out, on_disk: bool | None = None) -> None:
    """源片保护闸：成品路径绝不能是源片本身（归档覆盖源片 = 数据丢失）。

    成品已在盘上 → 按卷号+文件号比（覆盖大小写/硬链接/联接点）；不在 → 只比路径键
    （盘上没有东西可比，也省掉对慢速/网络目录的访问）。on_disk=None 时自己探测。"""
    if on_disk is None:
        same = same_file(src, out)
    elif on_disk:
        try:
            same = os.path.samefile(src, out)
        except OSError:                       # 探测与比对之间被移走：退回带兜底的比法
            same = same_file(src, out)
    else:
        same = path_key(src) == path_key(out)
    if same:
        raise OutputError(
            f"输出路径与源文件相同（归档不能覆盖源片），请修改输出目录或文件名：{out}")


class DirListings:
    """一次预演 / 预检内的目录清单缓存：同一目录只列一次，之后「这个文件在不在」
    纯查表。网络目录上每次 stat 都是一次往返，逐行探测会把界面拖住。"""

    def __init__(self):
        self._names: dict[str, set[str]] = {}

    def remember(self, d, names) -> None:
        """登记一次已经列好的目录清单（check_output_dir 探测时顺手取的）。"""
        self._names[_dir_key(str(d))] = {n.lower() for n in names}

    def names(self, d) -> set[str]:
        key = _dir_key(str(d))
        hit = self._names.get(key)
        if hit is None:
            try:
                with os.scandir(d) as it:
                    hit = {e.name.lower() for e in it}
            except FileNotFoundError:
                hit = set()                  # 目录尚不存在：里面什么都没有
            except NotADirectoryError:
                raise OutputError(f"无法访问目录：{d} 是一个文件，不是目录") from None
            except OSError as e:
                raise OutputError(f"无法访问目录：{d}（{e.strerror or e}）") from e
            self._names[key] = hit
        return hit

    def has(self, path) -> bool:
        """成品是否已在盘上（只查表，不碰文件系统）。"""
        p = Path(path)
        return p.name.lower() in self.names(p.parent)


_FAILURE_TTL = 5.0          # 输出目录探测失败的结论缓存多久（秒）
_failed_dirs: dict[str, tuple[str, float]] = {}


def _fail_dir(d: Path, msg: str) -> None:
    """记下探测失败的结论并抛出。不可达的网络路径每敲一个字符都会触发重算，
    不能每次都等系统超时（实测一次 5~40 秒）。"""
    if len(_failed_dirs) >= 256:
        _failed_dirs.clear()
    _failed_dirs[str(d)] = (msg, time.monotonic())
    raise OutputError(msg)


def _list_dir(d: Path) -> set[str]:
    with os.scandir(d) as it:
        return {e.name.lower() for e in it}


def _path_error_winerror(e: OSError):
    """FileNotFoundError 是否真的只是「路径不存在」（Windows 错误码 2/3）。
    主机名解析失败（53）等也被 Python 归到这一类，那种情况重试多少次都没用。"""
    return getattr(e, "winerror", None) in (2, 3)


def check_output_dir(spec: OutputSpec, listings: DirListings | None = None,
                     create: bool = False) -> str | None:
    """输出目录的一次性探测——之后才逐行处理。

    网络路径上每次访问都可能等到系统超时（不可达的 UNC 实测单次 5~40 秒），
    逐行 stat 会把界面冻住几分钟，所以每个输出目录只探这一次。返回：
    "ok" 目录已在；"absent" 尚不存在（里面不可能有成品，调用方可跳过盘上检查）；
    None = 未指定输出目录（= 源片目录，逐行照常）。

    listings：传入时把目录里已有的文件名记进去，之后逐行判断「成品是否已存在」
    走 DirListings.has 纯查表。create=True：目录尚不存在就建出来（开始 / 提交用；
    预览只探测不建）。访问不了、祖先是文件、所在的盘不存在 → OutputError。"""
    d = normalize_dir(spec.dir)
    if d is None:
        return None
    hit = _failed_dirs.get(str(d))
    if hit is not None and time.monotonic() - hit[1] < _FAILURE_TTL:
        raise OutputError(hit[0])
    try:
        names = _list_dir(d)
    except NotADirectoryError:
        raise OutputError(f"输出目录不可用：{d} 是一个文件，不是目录") from None
    except FileNotFoundError as e:
        if not _path_error_winerror(e):
            _fail_dir(d, f"输出目录无法访问：{d}（{e.strerror or e}）")
        # 目录尚不存在，或它的某一级祖先是文件——向上找到第一个能列出的祖先来区分
        anc = d.parent
        while True:
            try:
                _list_dir(anc)
                break
            except NotADirectoryError:
                raise OutputError(
                    f"输出目录不可用：{anc} 是一个文件，不是目录") from None
            except FileNotFoundError as e2:
                if anc.parent == anc or not _path_error_winerror(e2):
                    _fail_dir(d, f"输出目录不可用：{d}（{e2.strerror or e2}）")
                anc = anc.parent
            except OSError as e2:
                _fail_dir(d, f"输出目录无法访问：{d}（{e2.strerror or e2}）")
        if create:
            try:
                d.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise OutputError(f"输出目录不可用：{d}（{e.strerror or e}）") from e
        if listings is not None:
            listings.remember(d, ())
        return "absent"
    except OSError as e:
        _fail_dir(d, f"输出目录无法访问：{d}（{e.strerror or e}）")
    if listings is not None:
        listings.remember(d, names)
    return "ok"


def ensure_output_dir(out) -> None:
    """创建输出目录（含多级）；失败转人话。

    探测也在 try 里：Python 3.13 的 Path.exists()/is_dir() 遇到不可忽略的
    Windows 错误码（如断网的 UNC，WinError 64）是抛异常而不是返回 False。"""
    d = Path(out).parent
    try:
        if d.exists() and not d.is_dir():
            raise OutputError(f"输出目录不可用：{d} 是一个文件，不是目录")
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise OutputError(f"输出目录不可用：{d}（{e.strerror or e}）") from e


class TargetClaims:
    """成品路径占用簿：同批 / 在队任务的输出路径去重。

    冲突一律明确拒绝（消息点名先占者），不静默改名——名称是用户/调用方明确
    要的，悄悄加序号反而让人找不到档案；也不放行——两个任务写同一个文件会
    互相覆盖还都报成功。"""

    def __init__(self, seed: dict[str, str] | None = None):
        self._owner: dict[str, str] = dict(seed or {})

    def check(self, out) -> None:
        owner = self._owner.get(path_key(out))
        if owner is not None:
            raise OutputError(
                f"输出路径冲突：与 {owner} 的成品路径相同（{Path(out).name}）；"
                f"同名源片输出到同一目录时，文件名模板加 {{parent}} 区分")

    def claim(self, out, owner: str) -> None:
        self.check(out)
        self._owner[path_key(out)] = owner

    def force(self, out, owner: str) -> None:
        """无条件登记占用者：编码中的计划行——那个路径实际已经被它占着。"""
        self._owner[path_key(out)] = owner


def plan_output(src, crf: int, container_ext: str, spec: OutputSpec, *,
                claims: TargetClaims | None = None,
                batch_sources: dict[str, str] | None = None,
                force: bool = False, create_dir: bool = True,
                exists=None) -> Path:
    """提交 / 开始前的完整预检，返回成品路径；任何一步不过抛 OutputError（人话）。

    解析 → 不等于源片 → 不等于本批其他源片 → 不覆盖已有成品（force 除外）→
    不与在队任务撞路径 → 输出目录可创建（create_dir=False 时只演算，用于预览；
    调用方已经 check_output_dir(create=True) 建好目录时也传 False）。
    exists：替代 os.path.lexists 的「成品是否已在盘上」判断——传 DirListings.has
    就不再逐行访问磁盘。
    只检查不占位：调用方确认接纳后自己 claims.claim()。
    三个入口都只接 OutputError，所以这里兜住一切 OSError，不让系统错误裸露。"""
    out = resolve_output(src, crf, container_ext, spec)
    try:
        return _plan_checks(src, out, claims=claims, batch_sources=batch_sources,
                            force=force, create_dir=create_dir, exists=exists)
    except OutputError as e:
        e.out = out                  # 哪个成品路径出了问题（给调用方点名用）
        raise
    except OSError as e:
        raise OutputError(f"无法访问输出位置：{e.strerror or e}", out) from e


def _plan_checks(src, out, *, claims, batch_sources, force, create_dir, exists) -> Path:
    on_disk = os.path.lexists(out) if exists is None else bool(exists(out))
    if exists is not None and not on_disk and "~" in Path(out).name:
        # 8.3 短名（LONGFI~1.MKV）是同一个文件的别名，目录清单里只有长名——按清单
        # 查会判成「不在盘上」。带 ~ 的名字老实探一次（极少见，不影响整表性能）
        on_disk = os.path.lexists(out)
    guard_source(src, out, on_disk)
    other = (batch_sources or {}).get(path_key(out))
    if other is not None:
        raise OutputError(
            f"输出路径与本批源片 {other} 相同（会覆盖它），请修改输出目录或文件名")
    if on_disk and not force:
        raise OutputError("输出已存在（不覆盖；可能是已归档成品或验证未过保留件）")
    if claims is not None:
        claims.check(out)
    if create_dir:
        ensure_output_dir(out)
    return out
