"""
ShellBreaker (便捷解压) 自更新核心引擎。

仅使用 Python 标准库（零第三方依赖），提供：
1. SemVer 版本解析与比较；
2. 双通道更新检测（GitHub Releases API + ETag / 12h 本地缓存节流 + 免配额 latest.json 回退 + 可选镜像前缀）；
3. 64KB 流式下载、HTTP Range 断点续传、四重完整性校验（大小 + MZ 头 + SHA-256 + --version 预演自检）；
4. 零外部脚本纯 .exe 混合自举热替换（快路径原地重命名、exFAT/杀软锁兜底自举、UAC 提权与 explorer.exe 降权防 UIPI）。
"""
from __future__ import annotations

import ctypes
import hashlib
import html as html_lib
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from core.version import APP_NAME, GITHUB_REPO, __version__

logger = logging.getLogger("ShellBreaker.Updater")

# --------------- 常量定义 ---------------
UPDATE_CHECK_INTERVAL_SEC = 12 * 3600  # 12 小时自动检查节流
DEFAULT_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
DEFAULT_FALLBACK_JSON_URL = (
    f"https://github.com/{GITHUB_REPO}/releases/latest/download/latest.json"
)
DEFAULT_RELEASE_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
TARGET_ASSET_NAME = "ShellBreaker.exe"
SHA256SUMS_NAMES = frozenset({"sha256sums.txt", "sha256sums"})
DOWNLOAD_CHUNK_SIZE = 64 * 1024

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMVER_RE = re.compile(
    r"^(?P<core>\d+(?:\.\d+)*)(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_PRE_TAG_RE = re.compile(r"^(?P<label>[A-Za-z]+)?\.?(?P<num>\d+)?")
_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)

_PRE_RANK_MAP = {
    "dev": 0,
    "a": 1,
    "alpha": 1,
    "b": 2,
    "beta": 2,
    "rc": 3,
}

# Win32 常量
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_OBJECT_0 = 0x00000000


# --------------- 异常与数据模型 ---------------
class UpdateError(Exception):
    """自更新基础异常。"""


class UpdateNetworkError(UpdateError):
    """更新检查或下载过程中的网络异常。"""


class UpdateVerificationError(UpdateError):
    """更新包完整性、SHA-256 摘要或预演自检失败。"""


class UpdateCancelledError(UpdateError):
    """用户取消下载更新。"""


@dataclass
class ReleaseInfo:
    version: str               # 去掉前导 v，如 "1.3.0"
    tag_name: str              # 如 "v1.3.0"
    published_at: str
    changelog: str
    exe_download_url: str      # 官方 ShellBreaker.exe 下载 URL
    html_url: str              # GitHub Release 页面 URL
    exe_size: int = 0
    exe_sha256: str = ""       # 小写 64 位十六进制 SHA-256
    via_mirror_metadata: bool = False


# --------------- 版本解析与比较 ---------------
def normalize_version(v: str) -> str:
    """规范化版本号字符串：去除首尾空白及前导 v/V。"""
    text = str(v or "").strip()
    if text.startswith(("v", "V")):
        text = text[1:].strip()
    return text


def parse_semver(v: str) -> tuple[int, ...]:
    """
    解析 SemVer 版本号为可严格比较的整数元组：
    (major, minor, patch, patch4, release_flag, pre_rank, pre_num)
    其中正式版 release_flag=1，预发布版 release_flag=0（确保 1.3.0-rc1 < 1.3.0，且 1.3.0-rc1 > 1.2.1）。
    """
    norm = normalize_version(v)
    if not norm:
        return (0, 0, 0, 0, 0, 0, 0)

    match = _SEMVER_RE.match(norm)
    if not match:
        # 兜底提取开头数字段
        nums = re.findall(r"\d+", norm)
        if not nums:
            return (0, 0, 0, 0, 0, 0, 0)
        core = [int(x) for x in nums[:4]]
        while len(core) < 4:
            core.append(0)
        return (core[0], core[1], core[2], core[3], 1, 0, 0)

    core_parts = [int(p) for p in match.group("core").split(".")[:4]]
    while len(core_parts) < 4:
        core_parts.append(0)

    pre = match.group("pre")
    if not pre:
        return (core_parts[0], core_parts[1], core_parts[2], core_parts[3], 1, 0, 0)

    pre_low = pre.strip().lower()
    pm = _PRE_TAG_RE.match(pre_low)
    label = (pm.group("label") or "") if pm else ""
    num_str = (pm.group("num") or "") if pm else ""
    if not num_str:
        # 处理如 rc.2 / beta.10 等带点分段
        extra_nums = re.findall(r"\d+", pre_low)
        num_str = extra_nums[0] if extra_nums else "0"
    pre_rank = _PRE_RANK_MAP.get(label, 0)
    pre_num = int(num_str) if num_str.isdigit() else 0
    return (core_parts[0], core_parts[1], core_parts[2], core_parts[3], 0, pre_rank, pre_num)


def is_newer_version(remote_ver: str, local_ver: Optional[str] = None) -> bool:
    """判断远端版本号是否严格高于本地版本号（默认与 core.version.__version__ 比较）。"""
    norm_remote = normalize_version(remote_ver)
    if not norm_remote or not re.search(r"\d", norm_remote):
        return False
    local = __version__ if local_ver is None else local_ver
    return parse_semver(norm_remote) > parse_semver(local)


# --------------- 路径、缓存与网络辅助 ---------------
def _get_app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _get_local_appdata_update_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(base) / APP_NAME / "updates"


def _get_default_cache_path() -> Path:
    return _get_app_root() / "logs" / "update_cache.json"


def _get_fallback_cache_path() -> Path:
    return _get_local_appdata_update_dir() / "update_cache.json"


def _is_dir_writable(directory: Path) -> bool:
    """通过创建并立即删除隐藏探针文件检测目录真实可写性。"""
    probe: Optional[Path] = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe = directory / f".sb_probe_{os.getpid()}_{time.monotonic_ns()}.tmp"
        with open(probe, "wb") as f:
            f.write(b"1")
        return True
    except OSError:
        return False
    finally:
        if probe is not None:
            try:
                if probe.exists():
                    probe.unlink()
            except OSError:
                pass


def get_staging_dir(target_exe: Optional[Path] = None) -> Path:
    """
    获取更新包暂存目录：
    优先检测 target_exe 所在目录是否可写，不可写（如 Program Files）则回退至 %LOCALAPPDATA%\\ShellBreaker\\updates\\。
    """
    if target_exe is None:
        if getattr(sys, "frozen", False):
            target_dir = Path(sys.executable).resolve().parent
        else:
            target_dir = _get_app_root()
    else:
        target_dir = Path(target_exe).resolve().parent

    if _is_dir_writable(target_dir):
        return target_dir

    fallback = _get_local_appdata_update_dir()
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _normalize_mirror_prefix(mirror_prefix: str) -> str:
    prefix = str(mirror_prefix or "").strip()
    if not prefix:
        return ""
    if "://" not in prefix:
        prefix = f"https://{prefix}"
    parsed = urllib.parse.urlparse(prefix)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    if not prefix.endswith("/"):
        prefix += "/"
    return prefix


def apply_mirror_prefix(url: str, mirror_prefix: str) -> str:
    """规范化拼接可选 GitHub 镜像加速前缀。"""
    norm_prefix = _normalize_mirror_prefix(mirror_prefix)
    if not norm_prefix:
        return url
    if url.startswith(norm_prefix):
        return url
    return f"{norm_prefix}{url}"


def _build_opener(url: str) -> urllib.request.OpenerDirector:
    """构建支持 Windows 系统代理（Clash/v2rayN）的 opener，同时确保本地环回直连不被代理劫持。"""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(urllib.request.ProxyHandler())


def _default_headers(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    headers = {
        "User-Agent": f"{APP_NAME}/{__version__}",
    }
    if extra:
        headers.update(extra)
    return headers


def _extract_digest_sha256(raw: Any) -> str:
    """从 'sha256:<64hex>' 或纯 64 位十六进制字符串中提取规范小写 SHA-256。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.lower().startswith("sha256:"):
        text = text[7:].strip()
    if _SHA256_HEX_RE.match(text):
        return text.lower()
    return ""


def _extract_sha256_from_text(text: str, target_filename: str = TARGET_ASSET_NAME) -> str:
    """
    从 SHA256SUMS.txt 或 Release body 文本中精准提取目标文件（默认 ShellBreaker.exe）对应的 64 位 SHA-256。
    严格限定命中行包含目标文件名，避免误取 .zip 等其他产物的哈希。
    """
    if not text:
        return ""
    escaped = re.escape(target_filename)
    name_pat = re.compile(rf"(?<![A-Za-z0-9._-]){escaped}(?![A-Za-z0-9._-])", re.IGNORECASE)
    hash_pat = re.compile(r"\b([0-9a-fA-F]{64})\b")

    # 优先逐行匹配：目标文件名与 64 位哈希在同一行
    for line in text.splitlines():
        if name_pat.search(line):
            hm = hash_pat.search(line)
            if hm:
                return hm.group(1).lower()

    # 兜底：若目标文件名和哈希分在相邻两行（如 markdown 列表标题 + 下一行代码块）
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if name_pat.search(line) and idx + 1 < len(lines):
            hm = hash_pat.search(lines[idx + 1])
            if hm:
                return hm.group(1).lower()
    return ""


def _release_from_dict(data: Any) -> Optional[ReleaseInfo]:
    if not isinstance(data, dict):
        return None
    version = normalize_version(str(data.get("version") or data.get("tag_name") or ""))
    if not version:
        return None
    tag_name = str(data.get("tag_name") or f"v{version}").strip()
    return ReleaseInfo(
        version=version,
        tag_name=tag_name,
        published_at=str(data.get("published_at") or "").strip(),
        changelog=str(data.get("changelog") or "").strip(),
        exe_download_url=str(data.get("exe_download_url") or "").strip(),
        html_url=str(data.get("html_url") or DEFAULT_RELEASE_PAGE_URL).strip(),
        exe_size=int(data.get("exe_size") or 0),
        exe_sha256=_extract_digest_sha256(data.get("exe_sha256")),
        via_mirror_metadata=bool(data.get("via_mirror_metadata", False)),
    )


def _load_update_cache(cache_path: Optional[Path]) -> dict[str, Any]:
    candidates = [cache_path] if cache_path is not None else [
        _get_default_cache_path(),
        _get_fallback_cache_path(),
    ]
    for path in candidates:
        if path is None or not path.is_file():
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError, ValueError) as e:
            logger.debug(f"读取更新缓存失败 ({path}): {e}")
    return {}


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _save_update_cache(cache_path: Optional[Path], payload: dict[str, Any]) -> None:
    if cache_path is not None:
        try:
            _atomic_write_json(cache_path, payload)
        except OSError as e:
            logger.warning(f"写入更新缓存失败 ({cache_path}): {e}")
        return

    primary = _get_default_cache_path()
    try:
        _atomic_write_json(primary, payload)
        return
    except OSError as e:
        logger.debug(f"写入默认更新缓存失败 ({primary}): {e}，尝试回退目录")
    try:
        _atomic_write_json(_get_fallback_cache_path(), payload)
    except OSError as e:
        logger.warning(f"写入回退更新缓存失败: {e}")


def _fetch_text(url: str, *, timeout: float, headers: Optional[dict[str, str]] = None) -> str:
    opener = _build_opener(url)
    req = urllib.request.Request(url, headers=_default_headers(headers))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return raw.decode("utf-8", errors="replace")


def _parse_github_release_payload(
    data: dict[str, Any], *, timeout: float
) -> ReleaseInfo:
    tag_name = str(data.get("tag_name") or "").strip()
    version = normalize_version(tag_name)
    published_at = str(data.get("published_at") or "").strip()
    changelog = str(data.get("body") or "").strip()
    html_url = str(data.get("html_url") or DEFAULT_RELEASE_PAGE_URL).strip()

    exe_download_url = ""
    exe_size = 0
    exe_sha256 = ""
    sums_url = ""

    assets = data.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip()
            low_name = name.lower()
            if low_name == TARGET_ASSET_NAME.lower():
                exe_download_url = str(asset.get("browser_download_url") or "").strip()
                try:
                    exe_size = int(asset.get("size") or 0)
                except (TypeError, ValueError):
                    exe_size = 0
                exe_sha256 = _extract_digest_sha256(asset.get("digest"))
            elif low_name in SHA256SUMS_NAMES and not sums_url:
                sums_url = str(asset.get("browser_download_url") or "").strip()

    if not exe_sha256 and sums_url:
        try:
            sums_text = _fetch_text(sums_url, timeout=min(float(timeout), 6.0))
            exe_sha256 = _extract_sha256_from_text(sums_text, TARGET_ASSET_NAME)
        except Exception as e:
            logger.debug(f"获取 SHA256SUMS.txt 失败（将回退解析 Release body）: {e}")

    if not exe_sha256 and changelog:
        exe_sha256 = _extract_sha256_from_text(changelog, TARGET_ASSET_NAME)

    return ReleaseInfo(
        version=version,
        tag_name=tag_name or (f"v{version}" if version else ""),
        published_at=published_at,
        changelog=changelog,
        exe_download_url=exe_download_url,
        html_url=html_url,
        exe_size=exe_size,
        exe_sha256=exe_sha256,
        via_mirror_metadata=False,
    )


def _parse_fallback_json_payload(
    data: dict[str, Any], *, via_mirror_metadata: bool
) -> ReleaseInfo:
    raw_tag = str(data.get("tag_name") or "").strip()
    raw_ver = str(data.get("version") or raw_tag).strip()
    version = normalize_version(raw_ver)
    tag_name = raw_tag or (f"v{version}" if version else "")
    published_at = str(data.get("published_at") or "").strip()
    changelog = str(data.get("changelog") or data.get("body") or data.get("notes") or "").strip()
    exe_download_url = str(
        data.get("exe_download_url") or data.get("download_url") or data.get("url") or ""
    ).strip()
    default_html = (
        f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}"
        if tag_name
        else DEFAULT_RELEASE_PAGE_URL
    )
    html_url = str(data.get("html_url") or data.get("release_url") or default_html).strip()
    try:
        exe_size = int(data.get("exe_size") or data.get("size") or 0)
    except (TypeError, ValueError):
        exe_size = 0
    exe_sha256 = _extract_digest_sha256(
        data.get("exe_sha256") or data.get("sha256") or data.get("digest")
    )
    if not exe_sha256 and changelog:
        exe_sha256 = _extract_sha256_from_text(changelog, TARGET_ASSET_NAME)

    return ReleaseInfo(
        version=version,
        tag_name=tag_name,
        published_at=published_at,
        changelog=changelog,
        exe_download_url=exe_download_url,
        html_url=html_url,
        exe_size=exe_size,
        exe_sha256=exe_sha256,
        via_mirror_metadata=via_mirror_metadata,
    )


_RELEASE_TAG_URL_RE = re.compile(r"/releases/tag/([^/?#]+)")
_EXPANDED_SHA256_RE = re.compile(r"sha256:([0-9a-fA-F]{64})", re.IGNORECASE)
_RELATIVE_TIME_RE = re.compile(
    r'<relative-time\b[^>]*\bdatetime=["\']([^"\']+)["\']', re.IGNORECASE
)
_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.IGNORECASE)


def _html_to_plain_changelog(raw_html: str) -> str:
    """将 GitHub Atom/Release HTML 片段清洗为干净易读的纯文本换行格式。"""
    if not raw_html:
        return ""
    text = str(raw_html).replace("\r\n", "\n").replace("\r", "\n")
    # 标题块
    text = re.sub(
        r"(?is)<h[1-6][^>]*>(.*?)</h[1-6]>",
        lambda m: f"\n\n### {m.group(1).strip()}\n",
        text,
    )
    # 列表项与换行标签
    text = re.sub(r"(?i)<li\b[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</li>", "", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n\n", text)
    text = re.sub(r"(?i)<p\b[^>]*>", "", text)
    text = re.sub(r"(?i)</(?:ul|ol|div|blockquote|pre)>", "\n", text)
    # 移除其余 HTML 标签并还原实体
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    lines = [line.rstrip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _parse_expanded_assets_html(
    html_text: str,
    *,
    base_origin: str,
    target_filename: str = TARGET_ASSET_NAME,
) -> tuple[str, str, str, str]:
    """
    解析 GitHub `releases/expanded_assets/<tag>` HTML 片段。
    返回 `(exe_download_url, exe_sha256, published_at, sums_download_url)`。
    """
    exe_download_url = ""
    exe_sha256 = ""
    published_at = ""
    sums_download_url = ""

    origin = base_origin.rstrip("/")
    target_low = target_filename.lower()

    def _resolve_href(raw_href: str) -> str:
        href = html_lib.unescape(str(raw_href or "").strip())
        if not href:
            return ""
        if href.startswith(("http://", "https://")):
            return href
        if href.startswith("/"):
            return f"{origin}{href}"
        return urllib.parse.urljoin(f"{origin}/", href)

    segments = re.split(r"(?i)<li\b", html_text or "")
    for seg in segments[1:]:
        hrefs = _HREF_RE.findall(seg)
        matched_target_href = ""
        matched_sums_href = ""
        for raw_href in hrefs:
            href_unescaped = html_lib.unescape(raw_href)
            parsed_path = urllib.parse.unquote(urllib.parse.urlparse(href_unescaped).path)
            if "/releases/download/" not in parsed_path:
                continue
            fname = parsed_path.rsplit("/", 1)[-1].lower()
            if fname == target_low:
                matched_target_href = href_unescaped
                break
            if fname in SHA256SUMS_NAMES and not matched_sums_href:
                matched_sums_href = href_unescaped

        if matched_target_href and not exe_download_url:
            exe_download_url = _resolve_href(matched_target_href)
            sha_m = _EXPANDED_SHA256_RE.search(seg)
            if sha_m:
                exe_sha256 = sha_m.group(1).lower()
            time_m = _RELATIVE_TIME_RE.search(seg)
            if time_m:
                published_at = time_m.group(1).strip()
        elif matched_sums_href and not sums_download_url:
            sums_download_url = _resolve_href(matched_sums_href)

    if not published_at:
        time_m = _RELATIVE_TIME_RE.search(html_text or "")
        if time_m:
            published_at = time_m.group(1).strip()

    return exe_download_url, exe_sha256, published_at, sums_download_url


def _parse_releases_atom(atom_xml: str, tag_name: str) -> tuple[str, str]:
    """
    从 GitHub `releases.atom` 提取指定 tag 的纯文本更新日志与更新时间。
    解析失败或未命中时返回 ("", "")，绝不抛异常阻断主流程。
    """
    if not atom_xml or not tag_name:
        return "", ""
    try:
        root = ET.fromstring(atom_xml)
    except ET.ParseError as e:
        logger.debug(f"解析 releases.atom XML 失败: {e}")
        return "", ""

    target_norm = tag_name.strip()
    target_ver = normalize_version(target_norm)

    def _local_name(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    for child in root:
        if _local_name(child.tag) != "entry":
            continue
        entry_id = ""
        entry_link = ""
        entry_content = ""
        entry_updated = ""
        for sub in child:
            lname = _local_name(sub.tag)
            if lname == "id" and sub.text:
                entry_id = sub.text.strip()
            elif lname == "link":
                href = str(sub.attrib.get("href") or "").strip()
                if href:
                    entry_link = href
            elif lname == "content" and sub.text:
                entry_content = sub.text
            elif lname == "updated" and sub.text:
                entry_updated = sub.text.strip()

        matched = False
        if entry_link:
            m = _RELEASE_TAG_URL_RE.search(entry_link)
            if m:
                link_tag = urllib.parse.unquote(m.group(1)).strip()
                if link_tag == target_norm or (
                    target_ver and normalize_version(link_tag) == target_ver
                ):
                    matched = True
        if not matched and entry_id:
            id_tail = urllib.parse.unquote(entry_id.rsplit("/", 1)[-1]).strip()
            if id_tail == target_norm or (
                target_ver and normalize_version(id_tail) == target_ver
            ):
                matched = True

        if matched:
            return _html_to_plain_changelog(entry_content), entry_updated

    return "", ""


def _derive_web_release_urls(
    web_release_url: str, tag_name: str
) -> tuple[str, str, str, str]:
    """
    基于 `.../releases/latest` 推导出 canonical_origin、tag 页、expanded_assets 与 releases.atom URL。
    兼容真实 github.com 与本地 127.0.0.1 测试服务器。
    """
    parsed = urllib.parse.urlparse(web_release_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path.endswith("/latest"):
        releases_base = path[: -len("/latest")]
    elif "/releases" in path:
        releases_base = path[: path.rindex("/releases") + len("/releases")]
    else:
        releases_base = f"/{GITHUB_REPO}/releases"

    quoted_tag = urllib.parse.quote(tag_name, safe="")
    html_url = f"{origin}{releases_base}/tag/{quoted_tag}"
    expanded_assets_url = f"{origin}{releases_base}/expanded_assets/{quoted_tag}"
    atom_url = f"{origin}{releases_base}.atom"
    return origin, html_url, expanded_assets_url, atom_url


def _check_via_github_web_release(
    *,
    web_release_url: str = DEFAULT_RELEASE_PAGE_URL,
    mirror_prefix: str = "",
    timeout: float = 8.0,
    local_ver: Optional[str] = None,
) -> Optional[ReleaseInfo]:
    """
    第 3 通道：GitHub Web 原生零配额回退通道（不消耗 api.github.com 限额）。
    - 步骤 A：请求 `releases/latest` 跟随 302 重定向获取最新 tag；若落回 `/releases`（无正式 Release）返回 None；
    - 步骤 B：请求 `releases/expanded_assets/<tag>` 提取下载链接与原生 SHA-256，
              并 best-effort 请求 `releases.atom` 提取更新日志。
    - 容错优化：若 `expanded_assets` 偶发失败但本地版本已不低于远端版本，仍返回最小 ReleaseInfo 以免误报错误。
    """
    norm_prefix = _normalize_mirror_prefix(mirror_prefix)
    candidates: list[tuple[str, bool]] = [(web_release_url, False)]
    if norm_prefix:
        mirrored = apply_mirror_prefix(web_release_url, norm_prefix)
        if mirrored != web_release_url:
            candidates.append((mirrored, True))

    last_err: Optional[Exception] = None
    for idx, (target_latest_url, is_mirror) in enumerate(candidates):
        has_next = idx + 1 < len(candidates)
        try:
            # 步骤 A：跟随 302 重定向快速探知最新 Tag
            opener = _build_opener(target_latest_url)
            req = urllib.request.Request(
                target_latest_url,
                headers=_default_headers(
                    {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"}
                ),
            )
            with opener.open(req, timeout=timeout) as resp:
                final_url = str(resp.geturl() or "").strip()

            tag_match = _RELEASE_TAG_URL_RE.search(final_url)
            if not tag_match:
                final_path = urllib.parse.urlparse(final_url).path.rstrip("/")
                if final_path.endswith("/releases"):
                    logger.info("GitHub 仓库尚无正式 Release，判定当前已是最新")
                    return None
                raise ValueError(f"无法从 Release 重定向地址提取标签: {final_url}")

            tag_name = urllib.parse.unquote(tag_match.group(1)).strip()
            version = normalize_version(tag_name)
            if not version:
                raise ValueError(f"无效的 Release 标签: {tag_name!r}")

            canonical_origin, canonical_html_url, canonical_assets_url, canonical_atom_url = (
                _derive_web_release_urls(web_release_url, tag_name)
            )
            fetch_assets_url = (
                apply_mirror_prefix(canonical_assets_url, norm_prefix)
                if is_mirror
                else canonical_assets_url
            )
            fetch_atom_url = (
                apply_mirror_prefix(canonical_atom_url, norm_prefix)
                if is_mirror
                else canonical_atom_url
            )

            # 步骤 B1：零配额拉取 expanded_assets 提取下载链接、原生 SHA-256 与发布时间
            exe_download_url = ""
            exe_sha256 = ""
            published_at = ""
            sums_url = ""
            try:
                assets_html = _fetch_text(
                    fetch_assets_url,
                    timeout=timeout,
                    headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
                )
                exe_download_url, exe_sha256, published_at, sums_url = (
                    _parse_expanded_assets_html(
                        assets_html,
                        base_origin=canonical_origin,
                        target_filename=TARGET_ASSET_NAME,
                    )
                )
            except Exception as assets_err:
                if not is_newer_version(version, local_ver):
                    logger.debug(
                        f"expanded_assets 拉取异常但本地已是最新版本 ({version}): {assets_err}"
                    )
                    return ReleaseInfo(
                        version=version,
                        tag_name=tag_name,
                        published_at="",
                        changelog="",
                        exe_download_url="",
                        html_url=canonical_html_url,
                        exe_size=0,
                        exe_sha256="",
                        via_mirror_metadata=is_mirror,
                    )
                if has_next:
                    raise
                raise assets_err

            if not exe_sha256 and sums_url:
                try:
                    fetch_sums_url = (
                        apply_mirror_prefix(sums_url, norm_prefix)
                        if is_mirror
                        else sums_url
                    )
                    sums_text = _fetch_text(
                        fetch_sums_url, timeout=min(float(timeout), 6.0)
                    )
                    exe_sha256 = _extract_sha256_from_text(sums_text, TARGET_ASSET_NAME)
                except Exception as sums_err:
                    logger.debug(f"Web 通道获取 SHA256SUMS 失败（已忽略）: {sums_err}")

            # 步骤 B2：best-effort 拉取 releases.atom 获取纯文本更新日志（失败不阻断）
            changelog = ""
            atom_updated = ""
            try:
                atom_xml = _fetch_text(
                    fetch_atom_url,
                    timeout=min(float(timeout), 6.0),
                    headers={"Accept": "application/atom+xml,application/xml;q=0.9,*/*;q=0.8"},
                )
                changelog, atom_updated = _parse_releases_atom(atom_xml, tag_name)
            except Exception as atom_err:
                logger.debug(f"Web 通道拉取 releases.atom 失败（已忽略）: {atom_err}")

            if not published_at and atom_updated:
                published_at = atom_updated
            if not exe_sha256 and changelog:
                exe_sha256 = _extract_sha256_from_text(changelog, TARGET_ASSET_NAME)

            return ReleaseInfo(
                version=version,
                tag_name=tag_name,
                published_at=published_at,
                changelog=changelog,
                exe_download_url=exe_download_url,
                html_url=canonical_html_url,
                exe_size=0,
                exe_sha256=exe_sha256,
                via_mirror_metadata=is_mirror,
            )
        except Exception as e:
            last_err = e
            logger.warning(
                f"GitHub Web 零配额回退通道请求失败 ({'镜像' if is_mirror else '直连'}): {e}"
            )

    if last_err is not None:
        raise last_err
    raise UpdateNetworkError("GitHub Web 零配额回退通道不可用")


# --------------- 三通道更新检查 ---------------
def check_for_updates(
    *,
    force: bool = False,
    mirror_prefix: str = "",
    timeout: float = 8.0,
    api_url: Optional[str] = None,
    fallback_json_url: Optional[str] = None,
    web_release_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
) -> Optional[ReleaseInfo]:
    """
    检查远端是否存在更新版本。
    - force=False 时执行 12 小时本地缓存节流；
    - 通道 1（主通道）：GitHub Releases API（携带 If-None-Match 节约配额）；
    - 通道 2（回退）：免配额 latest.json（直连 -> 可选镜像前缀）；
    - 通道 3（零配额兜底）：GitHub Web 原生 Release 页面重定向 + expanded_assets + releases.atom
      （默认在未覆写自定义 api_url/fallback_json_url 或显式传入 web_release_url 时启用）。
    发现新版本返回 ReleaseInfo，当前已是最新返回 None；全部通道均失败抛 UpdateNetworkError。
    """
    resolved_api_url = api_url or DEFAULT_API_URL
    resolved_fallback_url = fallback_json_url or DEFAULT_FALLBACK_JSON_URL
    if web_release_url is not None:
        resolved_web_release_url = web_release_url.strip()
    elif api_url is None and fallback_json_url is None:
        resolved_web_release_url = DEFAULT_RELEASE_PAGE_URL
    else:
        resolved_web_release_url = ""
    now = time.time()

    cache = _load_update_cache(cache_path)
    cached_release = _release_from_dict(cache.get("release"))
    cached_etag = str(cache.get("etag") or "").strip()
    cached_api_url = str(cache.get("api_url") or "").strip()
    try:
        last_check_ts = float(cache.get("last_check_ts") or 0.0)
    except (TypeError, ValueError):
        last_check_ts = 0.0

    # 12 小时节流
    if not force and last_check_ts > 0.0:
        elapsed = now - last_check_ts
        if 0.0 <= elapsed < UPDATE_CHECK_INTERVAL_SEC:
            if cached_release is not None and is_newer_version(cached_release.version):
                return cached_release
            return None

    # ---- 主通道：GitHub Releases API ----
    api_headers = {"Accept": "application/vnd.github+json"}
    if cached_etag and cached_release is not None and (
        not cached_api_url or cached_api_url == resolved_api_url
    ):
        api_headers["If-None-Match"] = cached_etag

    primary_error: Optional[Exception] = None
    should_fallback = False

    try:
        opener = _build_opener(resolved_api_url)
        req = urllib.request.Request(
            resolved_api_url,
            headers=_default_headers(api_headers),
        )
        with opener.open(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", resp.getcode())
            if status_code == 304:
                cache["last_check_ts"] = now
                cache["api_url"] = resolved_api_url
                _save_update_cache(cache_path, cache)
                if cached_release is not None and is_newer_version(cached_release.version):
                    return cached_release
                return None

            raw_body = resp.read().decode("utf-8", errors="replace")
            new_etag = str(resp.headers.get("ETag") or "").strip()
            payload = json.loads(raw_body)
            if not isinstance(payload, dict):
                raise UpdateNetworkError("GitHub Release API 返回格式异常")

            info = _parse_github_release_payload(payload, timeout=timeout)
            _save_update_cache(
                cache_path,
                {
                    "last_check_ts": now,
                    "etag": new_etag,
                    "api_url": resolved_api_url,
                    "release": asdict(info),
                },
            )
            return info if is_newer_version(info.version) else None

    except urllib.error.HTTPError as e:
        if e.code == 304:
            cache["last_check_ts"] = now
            cache["api_url"] = resolved_api_url
            _save_update_cache(cache_path, cache)
            if cached_release is not None and is_newer_version(cached_release.version):
                return cached_release
            return None
        primary_error = e
        if e.code in (403, 429) or e.code >= 500:
            should_fallback = True
            logger.warning(f"GitHub API 请求受限/异常 (HTTP {e.code})，切换免配额回退通道")
        else:
            logger.warning(f"GitHub API 返回 HTTP {e.code}: {e}")
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, json.JSONDecodeError) as e:
        primary_error = e
        should_fallback = True
        logger.warning(f"GitHub API 连接失败 ({e})，切换免配额回退通道")

    if not should_fallback:
        raise UpdateNetworkError(f"检查更新失败: {primary_error}") from primary_error

    # ---- 回退通道 2：latest.json（直连 -> 可选镜像前缀） ----
    fallback_candidates: list[tuple[str, bool]] = [(resolved_fallback_url, False)]
    norm_prefix = _normalize_mirror_prefix(mirror_prefix)
    if norm_prefix:
        mirrored = apply_mirror_prefix(resolved_fallback_url, norm_prefix)
        if mirrored != resolved_fallback_url:
            fallback_candidates.append((mirrored, True))

    last_err: Exception = primary_error or UpdateNetworkError("未知网络错误")
    for fb_url, is_mirror in fallback_candidates:
        try:
            raw_text = _fetch_text(fb_url, timeout=timeout)
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError("latest.json 顶层必须为 JSON 对象")
            info = _parse_fallback_json_payload(payload, via_mirror_metadata=is_mirror)
            if not info.version:
                raise ValueError("latest.json 缺少有效版本号")
            _save_update_cache(
                cache_path,
                {
                    "last_check_ts": now,
                    "etag": "",
                    "api_url": resolved_api_url,
                    "release": asdict(info),
                },
            )
            return info if is_newer_version(info.version) else None
        except Exception as e:
            last_err = e
            logger.warning(
                f"更新回退通道请求失败 ({'镜像' if is_mirror else '直连'}): {e}"
            )

    # ---- 回退通道 3：GitHub Web 原生零配额回退通道 ----
    if resolved_web_release_url:
        try:
            web_info = _check_via_github_web_release(
                web_release_url=resolved_web_release_url,
                mirror_prefix=mirror_prefix,
                timeout=timeout,
            )
            if web_info is None:
                _save_update_cache(
                    cache_path,
                    {
                        "last_check_ts": now,
                        "etag": "",
                        "api_url": resolved_api_url,
                        "release": None,
                    },
                )
                return None
            _save_update_cache(
                cache_path,
                {
                    "last_check_ts": now,
                    "etag": "",
                    "api_url": resolved_api_url,
                    "release": asdict(web_info),
                },
            )
            return web_info if is_newer_version(web_info.version) else None
        except Exception as e:
            last_err = e
            logger.warning(f"GitHub Web 零配额回退通道失败: {e}")

    raise UpdateNetworkError(f"检查更新失败（主通道与回退通道均不可用）: {last_err}") from last_err


# --------------- 流式下载、四重校验与 --version 预演自检 ---------------
def _compute_file_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def _stream_download_single_url(
    url: str,
    part_path: Path,
    *,
    expected_size: int,
    progress_cb: Optional[Callable[[int, int], None]],
    cancel_check: Optional[Callable[[], bool]],
    timeout: float,
) -> None:
    if cancel_check and cancel_check():
        raise UpdateCancelledError("已取消下载")

    existing_size = part_path.stat().st_size if part_path.is_file() else 0
    if expected_size > 0 and existing_size > expected_size:
        _safe_unlink(part_path)
        existing_size = 0
    elif expected_size > 0 and existing_size == expected_size:
        if progress_cb is not None:
            progress_cb(existing_size, expected_size)
        return

    extra_headers: dict[str, str] = {}
    if existing_size > 0:
        extra_headers["Range"] = f"bytes={existing_size}-"

    opener = _build_opener(url)
    req = urllib.request.Request(url, headers=_default_headers(extra_headers))

    try:
        resp = opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 416 and existing_size > 0:
            # 区间不可满足：若本地已完整则直接进入校验，否则清零重下
            if expected_size > 0 and existing_size == expected_size:
                if progress_cb is not None:
                    progress_cb(existing_size, expected_size)
                return
            _safe_unlink(part_path)
            req_fresh = urllib.request.Request(url, headers=_default_headers())
            resp = opener.open(req_fresh, timeout=timeout)
            existing_size = 0
        else:
            raise

    with resp:
        status = getattr(resp, "status", resp.getcode())
        content_length_raw = resp.headers.get("Content-Length")
        try:
            content_length = int(content_length_raw) if content_length_raw else 0
        except (TypeError, ValueError):
            content_length = 0

        if status == 206 and existing_size > 0:
            mode = "ab"
            downloaded = existing_size
            cr = str(resp.headers.get("Content-Range") or "").strip()
            cr_match = _CONTENT_RANGE_TOTAL_RE.match(cr)
            if cr_match:
                total_bytes = int(cr_match.group(1))
            elif content_length > 0:
                total_bytes = existing_size + content_length
            else:
                total_bytes = expected_size
        else:
            # 服务器返回 200（不支持 Range 或从头下发）：从头覆写
            mode = "wb"
            downloaded = 0
            total_bytes = content_length or expected_size

        if progress_cb is not None:
            progress_cb(downloaded, total_bytes)

        with open(part_path, mode) as out:
            while True:
                if cancel_check and cancel_check():
                    raise UpdateCancelledError("已取消下载")
                chunk = resp.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if progress_cb is not None:
                    progress_cb(downloaded, total_bytes)
            out.flush()


def download_and_verify_update(
    info: ReleaseInfo,
    *,
    target_exe: Optional[Path] = None,
    mirror_prefix: str = "",
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout: float = 15.0,
) -> Path:
    """
    下载并四重校验新版本 ShellBreaker.exe：
    0. 安全红线：缺少合法 64 位 SHA-256 立即拒绝；
    1. 64KB 流式写入 .part（支持镜像回退直连与同版本 HTTP Range 断点续传）；
    2. 校验文件大小与 PE 'MZ' 魔数头；
    3. 校验完整 SHA-256 必须与官方摘要严格一致；
    4. 原子重命名并执行 --version 预演自检验证归档完好、版本匹配且未被杀软破坏。
    """
    expected_sha256 = _extract_digest_sha256(info.exe_sha256)
    if not expected_sha256:
        raise UpdateVerificationError(
            "缺少官方 SHA-256 校验摘要，为确保安全已拒绝自动替换，请前往发布页手动下载"
        )
    if not info.exe_download_url:
        raise UpdateError("更新包下载地址为空，请前往发布页手动下载")

    staging_dir = get_staging_dir(target_exe)
    staging_dir.mkdir(parents=True, exist_ok=True)

    part_path = staging_dir / f"{TARGET_ASSET_NAME}.part"
    meta_path = staging_dir / f"{TARGET_ASSET_NAME}.part.meta"

    # 若暂存 .part 属于其他目标版本或摘要，清理旧残片避免跨版本误续传
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                meta.get("version") != info.version
                or meta.get("sha256") != expected_sha256
            ):
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
        except Exception:
            _safe_unlink(part_path)
            _safe_unlink(meta_path)

    try:
        meta_path.write_text(
            json.dumps({"version": info.version, "sha256": expected_sha256}),
            encoding="utf-8",
        )
    except OSError:
        pass

    candidate_urls: list[str] = []
    norm_prefix = _normalize_mirror_prefix(mirror_prefix)
    if norm_prefix:
        mirrored_url = apply_mirror_prefix(info.exe_download_url, norm_prefix)
        candidate_urls.append(mirrored_url)
    if info.exe_download_url not in candidate_urls:
        candidate_urls.append(info.exe_download_url)

    last_dl_err: Optional[Exception] = None
    last_verify_err: Optional[UpdateVerificationError] = None
    for idx, url in enumerate(candidate_urls):
        has_fallback = idx + 1 < len(candidate_urls)
        try:
            _stream_download_single_url(
                url,
                part_path,
                expected_size=max(0, int(info.exe_size or 0)),
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                timeout=timeout,
            )
            if cancel_check and cancel_check():
                raise UpdateCancelledError("已取消下载")

            # ---- 校验 ①：文件大小与 PE 'MZ' 魔数头 ----
            try:
                actual_size = part_path.stat().st_size
            except OSError as e:
                raise UpdateVerificationError(f"无法读取已下载的更新包: {e}") from e

            if actual_size < 2:
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
                raise UpdateVerificationError("下载的更新包为空或已损坏")

            if info.exe_size > 0 and actual_size != info.exe_size:
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
                raise UpdateVerificationError(
                    f"更新包大小校验失败（预期 {info.exe_size} 字节，实际 {actual_size} 字节）"
                )

            try:
                with open(part_path, "rb") as f:
                    magic = f.read(2)
            except OSError as e:
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
                raise UpdateVerificationError(f"无法读取更新包文件头: {e}") from e

            if magic != b"MZ":
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
                raise UpdateVerificationError(
                    "更新包不是有效的 Windows 可执行文件（缺少 MZ 文件头）"
                )

            # ---- 校验 ②：完整 SHA-256 强校验 ----
            actual_sha256 = _compute_file_sha256(part_path)
            if actual_sha256 != expected_sha256:
                _safe_unlink(part_path)
                _safe_unlink(meta_path)
                raise UpdateVerificationError(
                    f"更新包 SHA-256 校验失败（预期 {expected_sha256[:12]}...，实际 {actual_sha256[:12]}...），已删除损坏文件"
                )

            last_dl_err = None
            last_verify_err = None
            break
        except UpdateCancelledError:
            raise
        except UpdateVerificationError as e:
            last_verify_err = e
            if has_fallback:
                logger.warning(f"镜像产物校验失败 ({e})，自动回退直连重新下载")
                continue
            raise
        except Exception as e:
            last_dl_err = e
            if has_fallback:
                logger.warning(f"镜像下载失败 ({e})，自动回退直连重试")
            else:
                logger.error(f"更新包下载失败: {e}")

    if last_verify_err is not None:
        raise last_verify_err
    if last_dl_err is not None:
        raise UpdateNetworkError(f"下载更新包失败: {last_dl_err}") from last_dl_err

    if cancel_check and cancel_check():
        raise UpdateCancelledError("已取消下载")

    # ---- 校验 ③：原子重命名为 .new（非目标目录的只读暂存区则带 .exe 后缀以兼容 UAC runas） ----
    safe_ver = re.sub(r"[^0-9A-Za-z._-]", "_", info.version or "latest")
    if target_exe is not None:
        resolved_target_dir = Path(target_exe).resolve().parent
    elif getattr(sys, "frozen", False):
        resolved_target_dir = Path(sys.executable).resolve().parent
    else:
        resolved_target_dir = _get_app_root()

    if os.path.normcase(str(staging_dir.resolve())) == os.path.normcase(
        str(resolved_target_dir)
    ):
        new_path = staging_dir / f"{TARGET_ASSET_NAME}.new"
    else:
        new_path = staging_dir / f"ShellBreaker-{safe_ver}.exe"

    try:
        os.replace(part_path, new_path)
    except OSError as e:
        _safe_unlink(part_path)
        _safe_unlink(meta_path)
        raise UpdateVerificationError(f"更新包原子重命名失败: {e}") from e
    finally:
        _safe_unlink(meta_path)

    # ---- 校验 ④：--version 预演自检 ----
    try:
        proc = subprocess.run(
            [str(new_path), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        _safe_unlink(new_path)
        raise UpdateVerificationError(
            f"新版本预演自检失败（可能被杀毒软件拦截或归档受损）: {e}"
        ) from e

    if proc.returncode != 0:
        _safe_unlink(new_path)
        raise UpdateVerificationError(
            f"新版本预演自检返回异常退出码 {proc.returncode}"
        )

    out_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    reported_ver = normalize_version(out_lines[0]) if out_lines else ""
    expected_ver = normalize_version(info.version)
    if not reported_ver or reported_ver != expected_ver:
        _safe_unlink(new_path)
        raise UpdateVerificationError(
            f"新版本预演自检版本号不匹配（预期 {expected_ver}，实际 '{reported_ver}'）"
        )

    logger.info(f"更新包下载并四重校验通过: {new_path} (v{reported_ver})")
    return new_path


# --------------- 进程管理与零脚本纯 .exe 自举热替换 ---------------
def can_apply_self_update() -> tuple[bool, str]:
    """判断当前运行形态是否允许执行 .exe 原地自替换。"""
    if not getattr(sys, "frozen", False):
        return (
            False,
            "当前处于 Python 源码运行模式，为防止误覆盖解释器已禁用自动替换。",
        )
    return (True, "")


def _query_process_image_path_win32(pid: int) -> Optional[str]:
    """使用 Win32 QueryFullProcessImageNameW 获取指定 PID 的完整可执行文件路径。"""
    if sys.platform != "win32" or pid <= 0:
        return None
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
            if ok and buf.value:
                return buf.value
            return None
        finally:
            kernel32.CloseHandle(handle)
    except Exception as e:
        logger.debug(f"查询进程 {pid} 映像路径失败: {e}")
        return None


def collect_current_process_pids() -> list[int]:
    """
    收集需要新进程等待退出的旧进程 PID 列表：
    - 始终包含当前进程 os.getpid()；
    - Windows frozen 模式下检查 os.getppid() 的可执行文件路径，仅当与 sys.executable（或其 .old）一致时
      （即 PyInstaller --onefile C Bootloader 父进程）才将其加入列表，绝不盲目加入 explorer.exe。
    """
    cur_pid = os.getpid()
    pids = [cur_pid]

    if sys.platform == "win32" and getattr(sys, "frozen", False):
        ppid = os.getppid()
        if ppid > 0 and ppid != cur_pid:
            parent_img = _query_process_image_path_win32(ppid)
            if parent_img:
                try:
                    parent_norm = os.path.normcase(os.path.realpath(parent_img))
                    cur_exe_real = os.path.realpath(sys.executable)
                    allowed_norms = {
                        os.path.normcase(cur_exe_real),
                        os.path.normcase(f"{cur_exe_real}.old"),
                    }
                    if parent_norm in allowed_norms:
                        pids.append(ppid)
                except OSError:
                    pass
    return pids


def wait_for_pids_exit(pids: Sequence[int], timeout_sec: float = 15.0) -> bool:
    """使用 Win32 OpenProcess(SYNCHRONIZE) + WaitForSingleObject 等待所有指定 PID 彻底退出。"""
    cur_pid = os.getpid()
    valid_pids: list[int] = []
    for p in pids:
        try:
            iv = int(p)
        except (TypeError, ValueError):
            continue
        if iv > 0 and iv != cur_pid and iv not in valid_pids:
            valid_pids.append(iv)

    if not valid_pids:
        return True

    deadline = time.monotonic() + max(0.0, float(timeout_sec))

    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        for pid in valid_pids:
            handle = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
            if not handle:
                # 进程已不存在或已退出
                continue
            try:
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                res = kernel32.WaitForSingleObject(handle, remaining_ms)
                if res != _WAIT_OBJECT_0:
                    return False
            finally:
                kernel32.CloseHandle(handle)
        return True

    # 非 Windows 兜底
    for pid in valid_pids:
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
    return True


def _unlink_with_retry(path: Path, retries: int = 1) -> None:
    attempts = max(1, int(retries))
    delays = (0.1, 0.25, 0.5, 0.8)
    for i in range(attempts):
        try:
            if path.exists():
                path.unlink()
            return
        except OSError:
            if i + 1 >= attempts:
                return
            time.sleep(delays[min(i, len(delays) - 1)])


def cleanup_stale_update_files(
    exe_path: Optional[Path] = None, *, retries: int = 1
) -> None:
    """静默清理目标目录残留的 *.exe.old 文件（遇锁按 retries 退避重试，最终失败忽略留待下次启动清理）。"""
    if exe_path is not None:
        target_dir = Path(exe_path).resolve().parent
    elif getattr(sys, "frozen", False):
        target_dir = Path(sys.executable).resolve().parent
    else:
        target_dir = _get_app_root()

    try:
        if target_dir.is_dir():
            for entry in target_dir.iterdir():
                if entry.is_file() and entry.name.lower().endswith(".exe.old"):
                    _unlink_with_retry(entry, retries=retries)
    except OSError:
        pass

    # 若存在 UAC 临时提权副本（*.updater.exe），且非当前自身进程，顺手静默清理
    if exe_path is None:
        try:
            updates_dir = _get_local_appdata_update_dir()
            if updates_dir.is_dir():
                cur_exe_norm = os.path.normcase(os.path.realpath(sys.executable))
                for entry in updates_dir.iterdir():
                    if not entry.is_file():
                        continue
                    low = entry.name.lower()
                    if low.endswith(".updater.exe") or low.endswith(".exe.old"):
                        try:
                            if os.path.normcase(os.path.realpath(str(entry))) == cur_exe_norm:
                                continue
                            _unlink_with_retry(entry, retries=retries)
                        except OSError:
                            pass
        except OSError:
            pass


def is_process_elevated() -> bool:
    """检测当前进程是否以 Windows 管理员高完整性权限运行。"""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _move_or_copy_replace(src: Path, dst: Path) -> None:
    """优先同卷 os.replace，跨卷时先复制到目标同目录临时文件再原子 os.replace。"""
    try:
        os.replace(src, dst)
        return
    except OSError:
        tmp_dst = dst.with_name(f"{dst.name}.staging_{os.getpid()}.tmp")
        try:
            shutil.copy2(src, tmp_dst)
            os.replace(tmp_dst, dst)
            _safe_unlink(src)
        except Exception:
            _safe_unlink(tmp_dst)
            raise


def apply_self_update_and_relaunch(
    staged_new_exe: Path,
    *,
    target_exe: Optional[Path] = None,
    extra_wait_pids: Optional[Sequence[int]] = None,
) -> None:
    """
    执行零脚本纯 .exe 混合自举热替换并拉起新版本：
    - 源码模式下若未显式传入 target_exe，立即拒绝防止覆盖 python.exe；
    - 快路径（目标目录可写）：target -> .old，staged_new -> target（失败立即无损回滚），拉起新 target --wait-pids --cleanup-old；
    - 兜底路径 A（目标目录可写但运行中重命名遇 exFAT/杀软锁）：拉起 staged_new --apply-update --target ... --relaunch；
    - 兜底路径 B（目标目录不可写，如 Program Files）：通过 ShellExecuteW('runas') 请求 UAC 提权执行 --apply-update --elevated。
    """
    staged = Path(staged_new_exe).resolve()
    if not staged.is_file():
        raise UpdateError(f"待替换更新文件不存在: {staged}")

    if target_exe is None:
        ok, reason = can_apply_self_update()
        if not ok:
            raise UpdateError(reason)
        target = Path(sys.executable).resolve()
    else:
        target = Path(target_exe).resolve()

    pids = collect_current_process_pids()
    if extra_wait_pids:
        for p in extra_wait_pids:
            try:
                iv = int(p)
            except (TypeError, ValueError):
                continue
            if iv > 0 and iv not in pids:
                pids.append(iv)
    pids_csv = ",".join(str(p) for p in pids)

    if _is_dir_writable(target.parent):
        old_path = target.with_name(f"{target.name}.old")
        _safe_unlink(old_path)

        # ---- 快路径：原地原子重命名 ----
        target_existed = target.exists()
        moved_to_old = False
        fast_path_blocked = False
        try:
            if target_existed:
                os.replace(target, old_path)
                moved_to_old = True
        except OSError as e:
            logger.warning(f"快路径重命名运行中程序受阻 ({e})，切换兜底路径 A（新包自举）")
            fast_path_blocked = True

        if not fast_path_blocked:
            try:
                _move_or_copy_replace(staged, target)
            except OSError as e:
                # 第 2 步失败：立即内存级无损回滚！
                if moved_to_old and old_path.exists():
                    try:
                        os.replace(old_path, target)
                    except OSError as rb_err:
                        logger.error(f"更新回滚失败: {rb_err}")
                raise UpdateError(f"替换主程序失败（已自动回滚原程序）: {e}") from e

            try:
                subprocess.Popen(
                    [str(target), "--wait-pids", pids_csv, "--cleanup-old"],
                    cwd=str(target.parent),
                    env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                    close_fds=True,
                    creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                )
            except OSError as e:
                # 拉起失败：尽量还原原程序
                try:
                    if target.exists():
                        os.replace(target, staged)
                    if moved_to_old and old_path.exists():
                        os.replace(old_path, target)
                except OSError:
                    pass
                raise UpdateError(f"启动新版本进程失败: {e}") from e
            return

        # ---- 兜底路径 A：目标目录可写，但运行中改名遇 exFAT / 杀软锁 ----
        try:
            subprocess.Popen(
                [
                    str(staged),
                    "--apply-update",
                    "--target",
                    str(target),
                    "--wait-pids",
                    pids_csv,
                    "--relaunch",
                ],
                cwd=str(staged.parent),
                env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                close_fds=True,
                creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            )
            return
        except OSError as e:
            raise UpdateError(f"启动更新自举进程失败: {e}") from e

    # ---- 兜底路径 B：目标目录不可写（如 Program Files），请求 UAC 提权 ----
    uac_exe = staged
    created_uac_copy = False
    if uac_exe.suffix.lower() != ".exe":
        # Windows ShellExecuteW("runas") 依赖 .exe 关联，.new 后缀会返回 SE_ERR_NOASSOC (31)
        uac_exe = staged.with_name(f"{staged.stem}.updater.exe")
        try:
            shutil.copy2(staged, uac_exe)
            created_uac_copy = True
        except OSError as e:
            raise UpdateError(f"准备 UAC 更新程序失败: {e}") from e

    params = (
        f'--apply-update --target "{target}" '
        f"--wait-pids {pids_csv} --relaunch --elevated"
    )
    ret = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        str(uac_exe),
        params,
        str(uac_exe.parent),
        1,
    )
    if int(ret) <= 32:
        if created_uac_copy:
            _safe_unlink(uac_exe)
        raise UpdateError("未授予管理员权限，更新已取消")


# --------------- CLI 自举参数解析与 --apply-update 执行器 ---------------
def _parse_pid_csv(raw: str) -> list[int]:
    result: list[int] = []
    for part in str(raw or "").split(","):
        text = part.strip()
        if not text:
            continue
        try:
            pid = int(text)
            if pid > 0 and pid not in result:
                result.append(pid)
        except ValueError:
            continue
    return result


def parse_updater_startup_args(
    argv: Sequence[str],
) -> tuple[list[int], bool, list[str]]:
    """
    从完整 sys.argv 中解析并剥离内部自更新参数（--wait-pids <csv>、--cleanup-old），
    返回 (wait_pids, cleanup_old, cleaned_argv)，防止 PID 字符串被误当成待解压路径入队。
    """
    if not argv:
        return ([], False, [])

    cleaned: list[str] = [str(argv[0])]
    wait_pids: list[int] = []
    cleanup_old = False

    i = 1
    n = len(argv)
    while i < n:
        token = str(argv[i])
        if token == "--wait-pids":
            if i + 1 < n:
                wait_pids.extend(_parse_pid_csv(str(argv[i + 1])))
                i += 2
            else:
                i += 1
            continue
        if token.startswith("--wait-pids="):
            wait_pids.extend(_parse_pid_csv(token.split("=", 1)[1]))
            i += 1
            continue
        if token == "--cleanup-old":
            cleanup_old = True
            i += 1
            continue
        cleaned.append(token)
        i += 1

    return (wait_pids, cleanup_old, cleaned)


def run_cli_apply_update(
    argv: Sequence[str], *, source_exe: Optional[Path] = None
) -> int:
    """
    --apply-update CLI 自举替换模式入口：
    1. 等待 --wait-pids 指定的所有旧进程彻底退出；
    2. 将 <target> 备份为 <target>.old，将当前可执行文件复制到 <target>（带 5 次退避重试，失败自动回滚）；
    3. 若带 --relaunch：
       - 若带 --elevated 或当前进程处于管理员权限，通过 explorer.exe 委派降权启动（严防 UIPI 破坏拖拽）；
       - 否则直接拉起 [<target>, "--cleanup-old"]。
    """
    target_str = ""
    wait_pids: list[int] = []
    relaunch = False
    elevated = False

    i = 0
    n = len(argv)
    while i < n:
        tok = str(argv[i])
        if tok == "--target" and i + 1 < n:
            target_str = str(argv[i + 1]).strip().strip('"')
            i += 2
            continue
        if tok.startswith("--target="):
            target_str = tok.split("=", 1)[1].strip().strip('"')
            i += 1
            continue
        if tok == "--wait-pids" and i + 1 < n:
            wait_pids.extend(_parse_pid_csv(str(argv[i + 1])))
            i += 2
            continue
        if tok.startswith("--wait-pids="):
            wait_pids.extend(_parse_pid_csv(tok.split("=", 1)[1]))
            i += 1
            continue
        if tok == "--relaunch":
            relaunch = True
            i += 1
            continue
        if tok == "--elevated":
            elevated = True
            i += 1
            continue
        i += 1

    if not target_str:
        print("[Updater] 缺少 --target 参数", file=sys.stderr)
        return 2

    target = Path(target_str).resolve()
    src = Path(source_exe).resolve() if source_exe is not None else Path(sys.executable).resolve()
    if not src.is_file():
        print(f"[Updater] 源可执行文件不存在: {src}", file=sys.stderr)
        return 2

    if wait_pids:
        wait_for_pids_exit(wait_pids, timeout_sec=15.0)

    old_path = target.with_name(f"{target.name}.old")
    incoming_tmp = target.with_name(f"{target.name}.incoming.tmp")
    backoff_delays = (0.2, 0.5, 1.0, 1.5, 2.0)

    replaced = False
    last_err: Optional[Exception] = None
    for attempt in range(len(backoff_delays)):
        moved_old = False
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _safe_unlink(old_path)
            _safe_unlink(incoming_tmp)

            shutil.copy2(src, incoming_tmp)
            if target.exists():
                os.replace(target, old_path)
                moved_old = True
            os.replace(incoming_tmp, target)
            replaced = True
            break
        except OSError as e:
            last_err = e
            _safe_unlink(incoming_tmp)
            if moved_old and old_path.exists() and not target.exists():
                try:
                    os.replace(old_path, target)
                except OSError:
                    pass
            if attempt + 1 < len(backoff_delays):
                time.sleep(backoff_delays[attempt])

    if not replaced:
        print(f"[Updater] 替换目标文件失败 ({target}): {last_err}", file=sys.stderr)
        return 1

    if relaunch:
        try:
            if elevated or is_process_elevated():
                # 严防 Windows UIPI 高完整性进程阻断资源管理器拖拽：通过 explorer.exe 委派中完整性降权拉起
                subprocess.Popen(
                    ["explorer.exe", str(target)],
                    cwd=str(target.parent),
                    close_fds=True,
                )
            else:
                subprocess.Popen(
                    [str(target), "--cleanup-old"],
                    cwd=str(target.parent),
                    env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"),
                    close_fds=True,
                    creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                )
        except OSError as e:
            print(f"[Updater] 拉起新版本失败: {e}", file=sys.stderr)
            return 1

    return 0


__all__ = [
    "DEFAULT_API_URL",
    "DEFAULT_FALLBACK_JSON_URL",
    "ReleaseInfo",
    "UPDATE_CHECK_INTERVAL_SEC",
    "UpdateCancelledError",
    "UpdateError",
    "UpdateNetworkError",
    "UpdateVerificationError",
    "apply_mirror_prefix",
    "apply_self_update_and_relaunch",
    "can_apply_self_update",
    "check_for_updates",
    "cleanup_stale_update_files",
    "collect_current_process_pids",
    "download_and_verify_update",
    "get_staging_dir",
    "is_newer_version",
    "is_process_elevated",
    "normalize_version",
    "parse_semver",
    "parse_updater_startup_args",
    "run_cli_apply_update",
    "wait_for_pids_exit",
]
