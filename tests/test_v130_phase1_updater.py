"""
v1.3.0 Phase 1 在线自更新核心引擎、UI 交互与 CLI 自举替换专项回归测试套件。

覆盖范围：
1. SemVer 版本解析与比较（parse_semver / is_newer_version / normalize_version）
2. 本地 127.0.0.1 ThreadingHTTPServer 模拟双通道检查：
   - GitHub API digest / SHA256SUMS.txt / Release body 提取 SHA-256
   - ETag + If-None-Match 304 缓存命中与 12h 本地缓存节流
   - 403 限流回退 latest.json + mirror_prefix 拼接与镜像回退直连（网络错误与坏包回退）
3. 流式下载、HTTP Range 206 断点续传、四重校验（缺 SHA-256 拒绝、MZ 拒绝、SHA-256 篡改拒绝、--version 预检拒绝）
4. 源码模式保护、MainWindow 活跃任务延迟更新守卫、UpdateDialog 下载/取消/QThread 安全回收/忽略版本、浅深主题无黑底像素校验、SettingsPage & NavigationView 更新控件
5. apply_self_update_and_relaunch 快路径替换、失败无损回滚、Path A 自举兜底、run_cli_apply_update（含 UIPI 降权）、CLI 参数剥离相性

全部用例 100% 临时目录隔离、零公网外发请求、严禁污染工作区配置。
"""
from __future__ import annotations

import copy
import gc
import hashlib
import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QMessageBox

_APP = QApplication.instance() or QApplication(sys.argv)

import core.sandbox as sandbox_mod
import core.updater as updater_mod
import data.config_manager as cfg_mod
import main as main_mod
from core.sandbox import robust_rmtree
from core.updater import (
    ReleaseInfo,
    UpdateCancelledError,
    UpdateError,
    UpdateNetworkError,
    UpdateVerificationError,
    apply_mirror_prefix,
    apply_self_update_and_relaunch,
    can_apply_self_update,
    check_for_updates,
    cleanup_stale_update_files,
    download_and_verify_update,
    is_newer_version,
    normalize_version,
    parse_semver,
    parse_updater_startup_args,
    run_cli_apply_update,
)
from data.config_manager import ConfigManager, DEFAULT_CONFIG
from data.password_manager import PasswordManager
from ui.main_window import MainWindow
from ui.pages.settings_page import SettingsPage
from ui.theme.theme_manager import ensure_theme, set_theme
from ui.widgets.navigation import NavigationView
from ui.widgets.update_dialog import UpdateDialog, UpdateNoticeDialog


def _pump_events(duration_ms: int = 40) -> None:
    loop = QEventLoop()
    QTimer.singleShot(duration_ms, loop.quit)
    loop.exec()


def _wait_until(predicate, timeout_sec: float = 3.0, step_ms: int = 20) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        _pump_events(step_ms)
    return bool(predicate())


class _IsolatedEnvMixin:
    """隔离 ConfigManager / PasswordManager / SANDBOX_ROOT，避免污染仓库与用户配置。"""

    def _setup_isolated_env(self, prefix: str = "sb_v130_p1_") -> None:
        self.scratch = Path(tempfile.mkdtemp(prefix=prefix))
        self._orig_sandbox_root = sandbox_mod.SANDBOX_ROOT
        sandbox_mod.SANDBOX_ROOT = self.scratch / "sandbox"

        self.cfg = ConfigManager()
        with self.cfg._lock:
            self._orig_cfg_path = cfg_mod.CONFIG_PATH
            self._orig_cfg_data = copy.deepcopy(self.cfg._data)
            self._orig_cfg_loaded = self.cfg._loaded

            self.tmp_cfg_path = self.scratch / "config.json"
            cfg_mod.CONFIG_PATH = self.tmp_cfg_path
            self.cfg._data = copy.deepcopy(DEFAULT_CONFIG)
            self.cfg._loaded = True
            self.cfg.save()

        self.pwd_mgr = PasswordManager()
        self._orig_pwd_file = self.pwd_mgr._file
        self._orig_pwd_cache = copy.deepcopy(self.pwd_mgr._cache)
        self._orig_pwd_loaded = self.pwd_mgr._loaded

        self.tmp_pwd_path = self.scratch / "passwords.json"
        self.pwd_mgr._file = self.tmp_pwd_path
        self.pwd_mgr._cache = []
        self.pwd_mgr._loaded = True

    def _teardown_isolated_env(self) -> None:
        sandbox_mod.SANDBOX_ROOT = self._orig_sandbox_root

        with self.cfg._lock:
            cfg_mod.CONFIG_PATH = self._orig_cfg_path
            self.cfg._data = self._orig_cfg_data
            self.cfg._loaded = self._orig_cfg_loaded

        self.pwd_mgr._file = self._orig_pwd_file
        self.pwd_mgr._cache = self._orig_pwd_cache
        self.pwd_mgr._loaded = self._orig_pwd_loaded

        robust_rmtree(self.scratch)


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _MockUpdateServer:
    """本地 127.0.0.1 可编程更新测试服务器。"""

    def __init__(self, handler_fn):
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self._handler_fn = handler_fn

        server_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_GET(self):  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                with server_ref._lock:
                    server_ref.requests.append({"path": self.path, "headers": headers})
                server_ref._handler_fn(self, headers)

        self._httpd = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def _send_bytes(handler: http.server.BaseHTTPRequestHandler, status: int, body: bytes, extra_headers=None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    if extra_headers:
        for k, v in extra_headers.items():
            handler.send_header(k, v)
    handler.end_headers()
    if body:
        handler.wfile.write(body)


def _send_json(handler: http.server.BaseHTTPRequestHandler, status: int, obj: dict, extra_headers=None) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    if extra_headers:
        hdrs.update(extra_headers)
    _send_bytes(handler, status, raw, hdrs)


# ==================== 1. SemVer 版本解析与比较 ====================


class TestSemVerComparison(unittest.TestCase):
    def test_normalize_and_parse_semver(self):
        self.assertEqual(normalize_version("  v1.3.0  "), "1.3.0")
        self.assertEqual(normalize_version("V2.0.1-rc1"), "2.0.1-rc1")
        self.assertEqual(normalize_version(""), "")

        self.assertLess(parse_semver("1.2.1"), parse_semver("1.2.2"))
        self.assertLess(parse_semver("1.2.9"), parse_semver("1.3.0"))
        self.assertLess(parse_semver("1.3.0-alpha.1"), parse_semver("1.3.0-beta.1"))
        self.assertLess(parse_semver("1.3.0-beta.2"), parse_semver("1.3.0-rc1"))
        self.assertLess(parse_semver("1.3.0-rc1"), parse_semver("1.3.0-rc2"))
        self.assertLess(parse_semver("1.3.0-rc2"), parse_semver("1.3.0"))
        self.assertGreater(parse_semver("1.3.0-rc1"), parse_semver("1.2.1"))

    def test_is_newer_version(self):
        self.assertTrue(is_newer_version("v1.3.0", "1.2.1"))
        self.assertTrue(is_newer_version("1.2.2", "1.2.1"))
        self.assertTrue(is_newer_version("1.3.0", "1.3.0-rc1"))
        self.assertFalse(is_newer_version("1.2.1", "1.2.1"))
        self.assertFalse(is_newer_version("1.2.0", "1.2.1"))
        self.assertFalse(is_newer_version("1.2.1-rc1", "1.2.1"))
        self.assertFalse(is_newer_version("", "1.2.1"))
        self.assertFalse(is_newer_version("invalid", "1.2.1"))

    def test_apply_mirror_prefix(self):
        orig = "https://github.com/woachy/ShellBreaker/releases/download/v1.3.0/ShellBreaker.exe"
        self.assertEqual(apply_mirror_prefix(orig, ""), orig)
        self.assertEqual(
            apply_mirror_prefix(orig, "https://ghfast.top"),
            f"https://ghfast.top/{orig}",
        )
        self.assertEqual(
            apply_mirror_prefix(orig, "https://ghfast.top/"),
            f"https://ghfast.top/{orig}",
        )
        # 幂等不重复拼接
        mirrored = apply_mirror_prefix(orig, "https://ghfast.top/")
        self.assertEqual(apply_mirror_prefix(mirrored, "https://ghfast.top/"), mirrored)


# ==================== 2. 双通道检查、ETag 304、403 回退、12h 节流、镜像 ====================


class TestCheckForUpdatesHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_p1_chk_"))
        self.cache_path = self.tmp / "update_cache.json"

    def tearDown(self):
        robust_rmtree(self.tmp)

    def test_github_api_etag_304_and_12h_throttle(self):
        sha = "a" * 64
        etag = '"etag-v130"'

        def handle(req, headers):
            if req.path == "/api/latest":
                if headers.get("if-none-match") == etag:
                    req.send_response(304)
                    req.send_header("Content-Length", "0")
                    req.end_headers()
                    return
                _send_json(
                    req,
                    200,
                    {
                        "tag_name": "v9.9.9",
                        "published_at": "2026-12-03T12:00:00Z",
                        "body": "新增在线自更新功能",
                        "html_url": "https://github.com/woachy/ShellBreaker/releases/tag/v9.9.9",
                        "assets": [
                            {
                                "name": "ShellBreaker.exe",
                                "size": 31457280,
                                "browser_download_url": "https://example.invalid/ShellBreaker.exe",
                                "digest": f"sha256:{sha}",
                            }
                        ],
                    },
                    extra_headers={"ETag": etag},
                )
            else:
                _send_bytes(req, 404, b"not found")

        with _MockUpdateServer(handle) as srv:
            api_url = f"{srv.base_url}/api/latest"
            # 第一次检查：命中 API 200 并写入缓存与 ETag
            info1 = check_for_updates(force=True, api_url=api_url, cache_path=self.cache_path)
            self.assertIsNotNone(info1)
            self.assertEqual(info1.version, "9.9.9")
            self.assertEqual(info1.exe_sha256, sha)
            self.assertFalse(info1.via_mirror_metadata)
            self.assertEqual(len(srv.requests), 1)

            # 第二次检查（force=False）：命中 12h 节流缓存，不发起任何 HTTP 请求
            info2 = check_for_updates(force=False, api_url=api_url, cache_path=self.cache_path)
            self.assertIsNotNone(info2)
            self.assertEqual(info2.version, "9.9.9")
            self.assertEqual(len(srv.requests), 1)

            # 第三次检查（force=True）：携带 If-None-Match，收到 304 复用缓存
            info3 = check_for_updates(force=True, api_url=api_url, cache_path=self.cache_path)
            self.assertIsNotNone(info3)
            self.assertEqual(info3.version, "9.9.9")
            self.assertEqual(len(srv.requests), 2)
            self.assertEqual(srv.requests[1]["headers"].get("if-none-match"), etag)

    def test_sha256_extraction_from_sums_asset_and_body(self):
        sha_sums = "b" * 64
        sha_body = "c" * 64

        def handle(req, _headers):
            if req.path == "/api/sums":
                _send_json(
                    req,
                    200,
                    {
                        "tag_name": "v9.1.0",
                        "body": "release notes without hash",
                        "assets": [
                            {
                                "name": "ShellBreaker.exe",
                                "size": 1024,
                                "browser_download_url": f"{srv.base_url}/bin/ShellBreaker.exe",
                            },
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": f"{srv.base_url}/bin/SHA256SUMS.txt",
                            },
                        ],
                    },
                )
            elif req.path == "/bin/SHA256SUMS.txt":
                body = (
                    f"{'f' * 64}  ShellBreaker-v9.1.0.zip\n"
                    f"{sha_sums.upper()}  ShellBreaker.exe\n"
                ).encode("utf-8")
                _send_bytes(req, 200, body)
            elif req.path == "/api/body":
                _send_json(
                    req,
                    200,
                    {
                        "tag_name": "v9.2.0",
                        "body": f"- ShellBreaker-v9.2.0.zip: {'e' * 64}\n- ShellBreaker.exe: `{sha_body}`",
                        "assets": [
                            {
                                "name": "ShellBreaker.exe",
                                "size": 2048,
                                "browser_download_url": f"{srv.base_url}/bin/ShellBreaker.exe",
                            }
                        ],
                    },
                )
            else:
                _send_bytes(req, 404, b"")

        with _MockUpdateServer(handle) as srv:
            info_sums = check_for_updates(
                force=True,
                api_url=f"{srv.base_url}/api/sums",
                cache_path=self.tmp / "c1.json",
            )
            self.assertIsNotNone(info_sums)
            self.assertEqual(info_sums.exe_sha256, sha_sums)

            info_body = check_for_updates(
                force=True,
                api_url=f"{srv.base_url}/api/body",
                cache_path=self.tmp / "c2.json",
            )
            self.assertIsNotNone(info_body)
            self.assertEqual(info_body.exe_sha256, sha_body)

    def test_403_rate_limit_fallback_to_latest_json_and_mirror(self):
        sha = "d" * 64

        def handle(req, _headers):
            if req.path == "/api/403":
                _send_json(req, 403, {"message": "API rate limit exceeded"})
            elif req.path == "/latest.json":
                # 直连 latest.json 成功
                _send_json(
                    req,
                    200,
                    {
                        "version": "9.5.0",
                        "tag_name": "v9.5.0",
                        "published_at": "2026-12-03T08:00:00Z",
                        "changelog": "fallback direct",
                        "exe_download_url": f"{srv.base_url}/dl/ShellBreaker.exe",
                        "exe_size": 12345,
                        "exe_sha256": sha,
                    },
                )
            elif req.path == "/latest_fail.json":
                _send_bytes(req, 502, b"bad gateway")
            elif req.path.startswith("/mirror/"):
                _send_json(
                    req,
                    200,
                    {
                        "version": "9.6.0",
                        "tag_name": "v9.6.0",
                        "changelog": "fallback mirror",
                        "exe_download_url": f"{srv.base_url}/dl/ShellBreaker.exe",
                        "exe_sha256": sha,
                    },
                )
            else:
                _send_bytes(req, 404, b"")

        with _MockUpdateServer(handle) as srv:
            # 1) 403 -> 直连 latest.json 成功
            info_direct = check_for_updates(
                force=True,
                api_url=f"{srv.base_url}/api/403",
                fallback_json_url=f"{srv.base_url}/latest.json",
                cache_path=self.tmp / "fb1.json",
            )
            self.assertIsNotNone(info_direct)
            self.assertEqual(info_direct.version, "9.5.0")
            self.assertFalse(info_direct.via_mirror_metadata)

            # 2) 403 -> 直连 latest_fail.json 502 -> 回退镜像前缀成功且标记 via_mirror_metadata=True
            info_mirror = check_for_updates(
                force=True,
                mirror_prefix=f"{srv.base_url}/mirror/",
                api_url=f"{srv.base_url}/api/403",
                fallback_json_url=f"{srv.base_url}/latest_fail.json",
                cache_path=self.tmp / "fb2.json",
            )
            self.assertIsNotNone(info_mirror)
            self.assertEqual(info_mirror.version, "9.6.0")
            self.assertTrue(info_mirror.via_mirror_metadata)

            # 3) 主通道与回退通道全挂 -> 抛 UpdateNetworkError
            with self.assertRaises(UpdateNetworkError):
                check_for_updates(
                    force=True,
                    api_url=f"{srv.base_url}/api/403",
                    fallback_json_url=f"{srv.base_url}/latest_fail.json",
                    cache_path=self.tmp / "fb3.json",
                )

    def test_403_and_404_fallback_to_github_web_release_channel(self):
        sha_v140 = "e" * 64
        state = {"mode": "v140"}

        def _send_redirect(req, location: str) -> None:
            req.send_response(302)
            req.send_header("Location", location)
            req.send_header("Content-Length", "0")
            req.end_headers()

        def handle(req, _headers):
            if req.path == "/api/403":
                _send_json(req, 403, {"message": "API rate limit exceeded"})
                return
            if req.path == "/releases/latest/download/latest.json":
                _send_bytes(req, 404, b"Not Found")
                return

            if req.path == "/woachy/ShellBreaker/releases/latest":
                mode = state["mode"]
                if mode == "empty":
                    _send_redirect(req, f"{srv.base_url}/woachy/ShellBreaker/releases")
                elif mode == "v121":
                    _send_redirect(req, f"{srv.base_url}/woachy/ShellBreaker/releases/tag/v1.2.1")
                else:
                    _send_redirect(req, f"{srv.base_url}/woachy/ShellBreaker/releases/tag/v9.4.0")
                return

            if req.path == "/woachy/ShellBreaker/releases":
                _send_bytes(req, 200, b"<html><body>No releases yet</body></html>")
                return

            if req.path == "/woachy/ShellBreaker/releases/tag/v1.2.1":
                _send_bytes(req, 200, b"<html><body>v1.2.1</body></html>")
                return

            if req.path == "/woachy/ShellBreaker/releases/tag/v9.4.0":
                _send_bytes(req, 200, b"<html><body>v9.4.0</body></html>")
                return

            if req.path == "/woachy/ShellBreaker/releases/expanded_assets/v1.2.1":
                html_v121 = (
                    '<ul><li class="Box-row">'
                    '<a href="/woachy/ShellBreaker/releases/download/v1.2.1/ShellBreaker.exe">ShellBreaker.exe</a>'
                    '<span class="Truncate-text">sha256:' + ("1" * 64) + '</span>'
                    '<relative-time datetime="2026-11-24T04:33:01Z">2026-11-24</relative-time>'
                    '</li></ul>'
                ).encode("utf-8")
                _send_bytes(req, 200, html_v121)
                return

            if req.path == "/woachy/ShellBreaker/releases/expanded_assets/v9.4.0":
                html_v140 = (
                    '<ul>'
                    '<li class="Box-row">'
                    '<a href="/woachy/ShellBreaker/releases/download/v9.4.0/ShellBreaker-v9.4.0.zip">ShellBreaker-v9.4.0.zip</a>'
                    '<span class="Truncate-text">sha256:' + ("9" * 64) + '</span>'
                    '</li>'
                    '<li class="Box-row">'
                    '<a href="/woachy/ShellBreaker/releases/download/v9.4.0/ShellBreaker.exe">ShellBreaker.exe</a>'
                    '<span class="Truncate-text">sha256:' + sha_v140 + '</span>'
                    '<clipboard-copy value="sha256:' + sha_v140 + '"></clipboard-copy>'
                    '<relative-time datetime="2026-12-03T16:00:00Z">2026-12-03</relative-time>'
                    '</li>'
                    '</ul>'
                ).encode("utf-8")
                _send_bytes(req, 200, html_v140)
                return

            if req.path == "/woachy/ShellBreaker/releases.atom":
                atom = (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom">'
                    '<entry>'
                    '<id>tag:github.com,2008:Repository/1/v9.4.0</id>'
                    '<updated>2026-12-03T16:00:05Z</updated>'
                    '<link rel="alternate" type="text/html" href="https://github.com/woachy/ShellBreaker/releases/tag/v9.4.0"/>'
                    '<title>ShellBreaker v9.4.0</title>'
                    '<content type="html">&lt;h3&gt;新增&lt;/h3&gt;&lt;ul&gt;'
                    '&lt;li&gt;零配额网页通道&lt;/li&gt;&lt;li&gt;莫奈提示框&lt;/li&gt;'
                    '&lt;/ul&gt;</content>'
                    '</entry>'
                    '<entry>'
                    '<id>tag:github.com,2008:Repository/1/v1.2.1</id>'
                    '<updated>2026-11-24T04:33:08Z</updated>'
                    '<link rel="alternate" type="text/html" href="https://github.com/woachy/ShellBreaker/releases/tag/v1.2.1"/>'
                    '<content type="html">&lt;p&gt;v1.2.1 notes&lt;/p&gt;</content>'
                    '</entry>'
                    '</feed>'
                ).encode("utf-8")
                _send_bytes(req, 200, atom, {"Content-Type": "application/atom+xml; charset=utf-8"})
                return

            _send_bytes(req, 404, b"")

        with _MockUpdateServer(handle) as srv:
            api_url = f"{srv.base_url}/api/403"
            fb_url = f"{srv.base_url}/releases/latest/download/latest.json"
            web_url = f"{srv.base_url}/woachy/ShellBreaker/releases/latest"

            # 1) 403 + 404 -> 302 到 /releases/tag/v1.2.1（低于当前版本） -> 返回 None 零报错
            state["mode"] = "v121"
            res_old = check_for_updates(
                force=True,
                api_url=api_url,
                fallback_json_url=fb_url,
                web_release_url=web_url,
                cache_path=self.tmp / "web_old.json",
            )
            self.assertIsNone(res_old)

            # 2) 403 + 404 -> 302 到 /releases（尚无正式 Release）-> 返回 None 零报错
            state["mode"] = "empty"
            res_empty = check_for_updates(
                force=True,
                api_url=api_url,
                fallback_json_url=fb_url,
                web_release_url=web_url,
                cache_path=self.tmp / "web_empty.json",
            )
            self.assertIsNone(res_empty)

            # 3) 403 + 404 -> 302 到 /releases/tag/v9.4.0 -> 完整解析 exe_download_url、SHA-256、published_at 与纯文本日志
            state["mode"] = "v940"
            res_new = check_for_updates(
                force=True,
                api_url=api_url,
                fallback_json_url=fb_url,
                web_release_url=web_url,
                cache_path=self.tmp / "web_new.json",
            )
            self.assertIsNotNone(res_new)
            self.assertEqual(res_new.version, "9.4.0")
            self.assertEqual(res_new.tag_name, "v9.4.0")
            self.assertEqual(
                res_new.exe_download_url,
                f"{srv.base_url}/woachy/ShellBreaker/releases/download/v9.4.0/ShellBreaker.exe",
            )
            self.assertEqual(res_new.exe_sha256, sha_v140)
            self.assertEqual(res_new.published_at, "2026-12-03T16:00:00Z")
            self.assertIn("### 新增", res_new.changelog)
            self.assertIn("- 零配额网页通道", res_new.changelog)
            self.assertFalse(res_new.via_mirror_metadata)


# ==================== 3. 下载、断点续传、镜像回退与四重校验 ====================


class TestDownloadAndVerify(unittest.TestCase):
    def setUp(self):
        # Windows CI 的 TEMP 可能含 RUNNER~1，和更新器一样使用规范化路径。
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_p1_dl_")).resolve()
        self.target_exe = self.tmp / "ShellBreaker.exe"
        self.target_exe.write_bytes(b"MZ" + b"\x00" * 100)
        # 256 KB 合法 MZ 前缀载荷
        self.payload = b"MZ" + (b"SHELLBREAKER_UPDATE_PAYLOAD_" * 9500)
        self.payload_sha = hashlib.sha256(self.payload).hexdigest()

    def tearDown(self):
        robust_rmtree(self.tmp)

    def _mock_preflight_ok(self, version: str):
        return patch(
            "core.updater.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=0, stdout=f"{version}\n", stderr=""
            ),
        )

    def test_missing_sha256_rejected_before_network(self):
        hit = []

        def handle(req, _headers):
            hit.append(req.path)
            _send_bytes(req, 200, self.payload)

        with _MockUpdateServer(handle) as srv:
            info = ReleaseInfo(
                version="1.3.0",
                tag_name="v1.3.0",
                published_at="",
                changelog="",
                exe_download_url=f"{srv.base_url}/ShellBreaker.exe",
                html_url="https://example.invalid",
                exe_size=len(self.payload),
                exe_sha256="",
            )
            with self.assertRaises(UpdateVerificationError):
                download_and_verify_update(info, target_exe=self.target_exe)
            self.assertEqual(hit, [])

    def test_streaming_progress_and_http_range_206_resume(self):
        seen_ranges: list[str] = []

        def handle(req, headers):
            rng = headers.get("range", "")
            seen_ranges.append(rng)
            if rng.startswith("bytes="):
                start = int(rng.split("=", 1)[1].split("-", 1)[0])
                chunk = self.payload[start:]
                _send_bytes(
                    req,
                    206,
                    chunk,
                    extra_headers={
                        "Content-Range": f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}"
                    },
                )
            else:
                _send_bytes(req, 200, self.payload)

        with _MockUpdateServer(handle) as srv:
            info = ReleaseInfo(
                version="1.3.0",
                tag_name="v1.3.0",
                published_at="",
                changelog="",
                exe_download_url=f"{srv.base_url}/ShellBreaker.exe",
                html_url="https://example.invalid",
                exe_size=len(self.payload),
                exe_sha256=self.payload_sha,
            )

            # 预置前半段 .part 与同版本 .part.meta 模拟断点续传
            split_at = 70_000
            part_path = self.tmp / "ShellBreaker.exe.part"
            meta_path = self.tmp / "ShellBreaker.exe.part.meta"
            part_path.write_bytes(self.payload[:split_at])
            meta_path.write_text(
                json.dumps({"version": "1.3.0", "sha256": self.payload_sha}),
                encoding="utf-8",
            )

            progress_events: list[tuple[int, int]] = []
            with self._mock_preflight_ok("1.3.0"):
                staged = download_and_verify_update(
                    info,
                    target_exe=self.target_exe,
                    progress_cb=lambda dl, tot: progress_events.append((dl, tot)),
                )

            self.assertEqual(staged, self.tmp / "ShellBreaker.exe.new")
            self.assertTrue(staged.is_file())
            self.assertEqual(staged.read_bytes(), self.payload)
            self.assertEqual(seen_ranges, [f"bytes={split_at}-"])
            self.assertTrue(len(progress_events) >= 2)
            self.assertEqual(progress_events[0][0], split_at)
            self.assertEqual(progress_events[-1], (len(self.payload), len(self.payload)))
            self.assertFalse(part_path.exists())
            self.assertFalse(meta_path.exists())

    def test_mirror_failure_and_corrupt_mirror_fallback_to_direct(self):
        # 场景 A：镜像 500 -> 回退直连成功
        # 场景 B：镜像返回 200 篡改 HTML -> 校验失败自动回退直连成功
        mode = {"mirror": "500"}
        paths_hit: list[str] = []

        def handle(req, _headers):
            paths_hit.append(req.path)
            if req.path.startswith("/mirror/"):
                if mode["mirror"] == "500":
                    _send_bytes(req, 500, b"mirror down")
                else:
                    _send_bytes(req, 200, b"<html>blocked by proxy</html>")
            elif req.path == "/direct/ShellBreaker.exe":
                _send_bytes(req, 200, self.payload)
            else:
                _send_bytes(req, 404, b"")

        with _MockUpdateServer(handle) as srv:
            info = ReleaseInfo(
                version="1.3.0",
                tag_name="v1.3.0",
                published_at="",
                changelog="",
                exe_download_url=f"{srv.base_url}/direct/ShellBreaker.exe",
                html_url="https://example.invalid",
                exe_size=len(self.payload),
                exe_sha256=self.payload_sha,
            )

            with self._mock_preflight_ok("1.3.0"):
                staged1 = download_and_verify_update(
                    info,
                    target_exe=self.target_exe,
                    mirror_prefix=f"{srv.base_url}/mirror/",
                )
            self.assertTrue(staged1.is_file())
            self.assertTrue(paths_hit[0].startswith("/mirror/"))
            self.assertEqual(paths_hit[1], "/direct/ShellBreaker.exe")
            staged1.unlink()

            paths_hit.clear()
            mode["mirror"] = "corrupt"
            with self._mock_preflight_ok("1.3.0"):
                staged2 = download_and_verify_update(
                    info,
                    target_exe=self.target_exe,
                    mirror_prefix=f"{srv.base_url}/mirror/",
                )
            self.assertTrue(staged2.is_file())
            self.assertTrue(paths_hit[0].startswith("/mirror/"))
            self.assertEqual(paths_hit[1], "/direct/ShellBreaker.exe")

    def test_tampered_sha256_and_bad_preflight_rejected(self):
        tampered = b"MZ" + b"X" * (len(self.payload) - 2)

        def handle(req, _headers):
            if req.path == "/tampered":
                _send_bytes(req, 200, tampered)
            elif req.path == "/valid":
                _send_bytes(req, 200, self.payload)
            else:
                _send_bytes(req, 404, b"")

        with _MockUpdateServer(handle) as srv:
            # 1) SHA-256 篡改拒绝，且 .part 被删除
            bad_info = ReleaseInfo(
                version="1.3.0",
                tag_name="v1.3.0",
                published_at="",
                changelog="",
                exe_download_url=f"{srv.base_url}/tampered",
                html_url="https://example.invalid",
                exe_size=len(tampered),
                exe_sha256=self.payload_sha,
            )
            with self.assertRaises(UpdateVerificationError):
                download_and_verify_update(bad_info, target_exe=self.target_exe)
            self.assertFalse((self.tmp / "ShellBreaker.exe.part").exists())

            # 2) --version 预检版本号不匹配拒绝，且 .new 被删除
            ok_info = ReleaseInfo(
                version="1.3.0",
                tag_name="v1.3.0",
                published_at="",
                changelog="",
                exe_download_url=f"{srv.base_url}/valid",
                html_url="https://example.invalid",
                exe_size=len(self.payload),
                exe_sha256=self.payload_sha,
            )
            with patch(
                "core.updater.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="1.2.1\n", stderr=""
                ),
            ):
                with self.assertRaises(UpdateVerificationError):
                    download_and_verify_update(ok_info, target_exe=self.target_exe)
            self.assertFalse((self.tmp / "ShellBreaker.exe.new").exists())

            # 3) --version 非零退出码拒绝
            with patch(
                "core.updater.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="", stderr="broken"
                ),
            ):
                with self.assertRaises(UpdateVerificationError):
                    download_and_verify_update(ok_info, target_exe=self.target_exe)
            self.assertFalse((self.tmp / "ShellBreaker.exe.new").exists())


# ==================== 4. 替换、回滚、自举 CLI 与参数剥离 ====================


def test_startup_cleanup_filters_names_before_file_probes(tmp_path, monkeypatch):
    app, cache = tmp_path / "app", tmp_path / "updates"
    app.mkdir()
    cache.mkdir()
    running = cache / "current.updater.exe"
    keep = [app / "normal.zip", app / "manual.updater.exe", cache / "update_cache.json", running]
    stale = [app / "test.EXE.OLD", cache / "test.updater.exe", cache / "test.exe.old"]
    for path in keep + stale:
        path.touch()
    folder = app / "folder.exe.old"
    folder.mkdir()
    monkeypatch.setattr(updater_mod, "_get_app_root", lambda: app)
    monkeypatch.setattr(updater_mod, "_get_local_appdata_update_dir", lambda: cache)
    monkeypatch.setattr(sys, "executable", str(running))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    checked = []
    is_file = Path.is_file

    def track(path):
        checked.append(path)
        return is_file(path)

    with monkeypatch.context() as local:
        local.setattr(Path, "is_file", track)
        cleanup_stale_update_files()
    assert not set(keep[:3]).intersection(checked)
    assert folder.is_dir() and all(path.exists() for path in keep)
    assert not any(path.exists() for path in stale)


class TestSelfUpdateReplaceAndCLI(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_p1_rep_")).resolve()

    def tearDown(self):
        robust_rmtree(self.tmp)

    def test_source_mode_guard(self):
        ok, reason = can_apply_self_update()
        self.assertFalse(ok)
        self.assertIn("源码", reason)

        staged = self.tmp / "ShellBreaker.exe.new"
        staged.write_bytes(b"MZnew")
        with self.assertRaises(UpdateError):
            apply_self_update_and_relaunch(staged)

        with patch.object(sys, "frozen", True, create=True):
            ok_frozen, reason_frozen = can_apply_self_update()
            self.assertTrue(ok_frozen)
            self.assertEqual(reason_frozen, "")

    def test_legacy_restart_hook_only_for_direct_update_child(self):
        import runpy

        hook = PROJECT_ROOT / "scripts" / "pyi_update_restart.py"
        argv = ["ShellBreaker.exe", "--wait-pids", "10,11", "--cleanup-old"]
        with patch("subprocess.Popen") as spawn, patch("os._exit") as exit_process:
            for args, parent in ((argv, 12), (argv[:3], 11), (["ShellBreaker.exe", "--version"], 10)):
                with patch.object(sys, "argv", args), patch("os.getppid", return_value=parent):
                    runpy.run_path(str(hook))
            spawn.assert_not_called()
            exit_process.assert_not_called()
            with patch.object(sys, "argv", argv), patch("os.getppid", return_value=11):
                runpy.run_path(str(hook))
            spawn.assert_called_once()
            self.assertEqual(spawn.call_args.args[0], [sys.executable, *argv[1:]])
            self.assertEqual(spawn.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            exit_process.assert_called_once_with(0)

    def test_fast_path_replace_and_lossless_rollback(self):
        target = self.tmp / "ShellBreaker.exe"
        staged = self.tmp / "ShellBreaker.exe.new"
        target.write_bytes(b"MZ_OLD_V121")
        staged.write_bytes(b"MZ_NEW_V130")

        spawned: list[list[str]] = []

        def fake_popen(cmd, **kwargs):
            self.assertEqual(kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            spawned.append(list(cmd))
            return MagicMock()

        with patch("core.updater.subprocess.Popen", side_effect=fake_popen):
            apply_self_update_and_relaunch(staged, target_exe=target, extra_wait_pids=[999999])

        self.assertEqual(target.read_bytes(), b"MZ_NEW_V130")
        old_path = self.tmp / "ShellBreaker.exe.old"
        self.assertTrue(old_path.is_file())
        self.assertEqual(old_path.read_bytes(), b"MZ_OLD_V121")
        self.assertFalse(staged.exists())
        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], str(target))
        self.assertIn("--wait-pids", spawned[0])
        self.assertIn("--cleanup-old", spawned[0])

        # cleanup_stale_update_files 清理 .exe.old
        cleanup_stale_update_files(target, retries=2)
        self.assertFalse(old_path.exists())

        # 第 2 步替换失败 -> 无损回滚原程序
        staged2 = self.tmp / "ShellBreaker.exe.new"
        staged2.write_bytes(b"MZ_BROKEN_REPLACE")
        with patch(
            "core.updater._move_or_copy_replace",
            side_effect=PermissionError("simulated lock"),
        ):
            with self.assertRaises(UpdateError):
                apply_self_update_and_relaunch(staged2, target_exe=target)

        self.assertEqual(target.read_bytes(), b"MZ_NEW_V130")
        self.assertFalse(old_path.exists())

    def test_fallback_path_a_and_cli_apply_update(self):
        target = self.tmp / "ShellBreaker.exe"
        staged = self.tmp / "ShellBreaker.exe.new"
        target.write_bytes(b"MZ_V121")
        staged.write_bytes(b"MZ_V130")

        # 模拟运行中改名被杀软/exFAT 拦截 -> 走兜底路径 A 拉起 staged --apply-update
        spawned: list[list[str]] = []
        with patch("core.updater.os.replace", side_effect=PermissionError("locked")), patch(
            "core.updater.subprocess.Popen",
            side_effect=lambda cmd, **kw: spawned.append(list(cmd)) or MagicMock(),
        ):
            apply_self_update_and_relaunch(staged, target_exe=target)

        self.assertEqual(len(spawned), 1)
        self.assertEqual(spawned[0][0], str(staged))
        self.assertIn("--apply-update", spawned[0])
        self.assertIn("--relaunch", spawned[0])

        # 直接执行 run_cli_apply_update（普通权限 relaunch）
        relaunched: list[list[str]] = []
        with patch("core.updater.is_process_elevated", return_value=False), patch(
            "core.updater.subprocess.Popen",
            side_effect=lambda cmd, **kw: relaunched.append(list(cmd)) or MagicMock(),
        ):
            rc = run_cli_apply_update(
                ["--apply-update", "--target", str(target), "--relaunch"],
                source_exe=staged,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(target.read_bytes(), b"MZ_V130")
        self.assertEqual((self.tmp / "ShellBreaker.exe.old").read_bytes(), b"MZ_V121")
        self.assertEqual(relaunched, [[str(target), "--cleanup-old"]])

        # --elevated 时必须通过 explorer.exe 降权拉起防 UIPI
        relaunched.clear()
        with patch(
            "core.updater.subprocess.Popen",
            side_effect=lambda cmd, **kw: relaunched.append(list(cmd)) or MagicMock(),
        ):
            rc_uac = run_cli_apply_update(
                ["--apply-update", "--target", str(target), "--relaunch", "--elevated"],
                source_exe=staged,
            )
        self.assertEqual(rc_uac, 0)
        self.assertEqual(relaunched, [["explorer.exe", str(target)]])

    def test_cli_arg_stripping_and_normal_archive_compat(self):
        # 更新重启参数被干净剥离，不会当成压缩包路径入队
        pids, cleanup_old, cleaned = parse_updater_startup_args(
            ["ShellBreaker.exe", "--wait-pids", "1234,5678", "--cleanup-old"]
        )
        self.assertEqual(pids, [1234, 5678])
        self.assertTrue(cleanup_old)
        self.assertEqual(cleaned, ["ShellBreaker.exe"])
        self.assertEqual(main_mod.extract_cli_paths(cleaned), [])

        # 即使直接把未剥离参数传给 extract_cli_paths，也不会把 PID CSV 当作路径
        self.assertEqual(
            main_mod.extract_cli_paths(
                ["ShellBreaker.exe", "--wait-pids", "1234,5678", "--cleanup-old", r"D:\a.zip"]
            ),
            [os.path.abspath(r"D:\a.zip")],
        )

        # 普通拖入/命令行压缩包路径完全不受影响
        self.assertEqual(
            main_mod.extract_cli_paths(["ShellBreaker.exe", r"D:\a.zip"]),
            [os.path.abspath(r"D:\a.zip")],
        )


# ==================== 5. UI 交互、QThread 生命周期、离屏视觉与活跃任务守卫 ====================


class TestUpdaterUIAndGuards(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_env("sb_v130_p1_ui_")
        ensure_theme(_APP)
        set_theme("light")

    def tearDown(self):
        set_theme("light")
        gc.collect()
        _pump_events(30)
        self._teardown_isolated_env()

    def _sample_info(self, version: str = "1.3.0") -> ReleaseInfo:
        return ReleaseInfo(
            version=version,
            tag_name=f"v{version}",
            published_at="2026-12-03T10:00:00Z",
            changelog="- 新增在线检查更新与流式断点续传\n- 安装包体积显著瘦身",
            exe_download_url="http://127.0.0.1/ShellBreaker.exe",
            html_url="https://github.com/woachy/ShellBreaker/releases/tag/v1.3.0",
            exe_size=30 * 1024 * 1024,
            exe_sha256="a" * 64,
        )

    def test_update_dialog_ignore_version_persists_to_config(self):
        dlg = UpdateDialog(self._sample_info("1.3.0"))
        dlg.btn_ignore.click()
        _pump_events(30)

        self.assertTrue(dlg.ignored_version)
        self.assertEqual(self.cfg.get("ignored_update_version"), "1.3.0")
        dlg.close()

    def test_update_dialog_download_source_mode_and_mid_download_cancel_qthread_safe(self):
        # 1) 源码模式下载完成 -> 展示友好提示与“打开所在文件夹”，不自动关闭覆盖 python.exe
        fake_staged = self.scratch / "ShellBreaker.exe.new"
        fake_staged.write_bytes(b"MZok")

        def fake_dl_ok(info, *, mirror_prefix="", progress_cb=None, cancel_check=None, **kw):
            if progress_cb:
                progress_cb(1024, 2048)
                progress_cb(2048, 2048)
            return fake_staged

        dlg = UpdateDialog(self._sample_info("1.3.0"))
        with patch("core.updater.download_and_verify_update", side_effect=fake_dl_ok):
            dlg.btn_download.click()
            self.assertTrue(_wait_until(lambda: dlg.staged_exe_path is not None, timeout_sec=3.0))

        self.assertTrue(_wait_until(lambda: not UpdateDialog._ACTIVE_THREADS, timeout_sec=3.0))
        self.assertTrue(dlg.btn_open_folder.isVisibleTo(dlg))
        self.assertFalse(dlg.btn_download.isVisibleTo(dlg))
        self.assertTrue(dlg.info_bar.isVisibleTo(dlg))
        dlg.close()
        del dlg
        gc.collect()

        # 2) 下载中途直接关闭/取消对话框 -> QThread 安全退出回收，绝不触发销毁崩溃
        started = threading.Event()

        def fake_dl_slow(info, *, mirror_prefix="", progress_cb=None, cancel_check=None, **kw):
            started.set()
            for i in range(200):
                if cancel_check and cancel_check():
                    raise UpdateCancelledError("已取消下载")
                if progress_cb:
                    progress_cb(i * 1024, 200 * 1024)
                time.sleep(0.01)
            return fake_staged

        dlg2 = UpdateDialog(self._sample_info("1.3.1"))
        with patch("core.updater.download_and_verify_update", side_effect=fake_dl_slow):
            dlg2.btn_download.click()
            self.assertTrue(started.wait(timeout=2.0))
            _pump_events(30)
            # 模拟用户直接关闭对话框（reject / close）
            dlg2.reject()
            dlg2.close()
            del dlg2
            gc.collect()
            self.assertTrue(_wait_until(lambda: not UpdateDialog._ACTIVE_THREADS, timeout_sec=3.0))

    def test_offscreen_light_and_dark_no_black_pollution(self):
        def sample_rgb(widget, pt):
            widget.show()
            _APP.processEvents()
            img = QImage(widget.size(), QImage.Format.Format_ARGB32)
            img.fill(QColor(0, 0, 0, 0))
            widget.render(img)
            c = img.pixelColor(pt[0], pt[1])
            return (c.red(), c.green(), c.blue(), c.alpha())

        for mode in ("light", "dark"):
            set_theme(mode)
            _pump_events(30)
            dlg = UpdateDialog(self._sample_info("1.3.0"))
            dlg.adjustSize()
            dlg.show()
            _APP.processEvents()
            cg = dlg.card.geometry()
            card_rgba = sample_rgb(dlg, (cg.right() - 15, cg.top() + 15))
            edit_rgba = sample_rgb(
                dlg.changelog_edit,
                (dlg.changelog_edit.width() - 10, dlg.changelog_edit.height() - 10),
            )

            sp = SettingsPage()
            sp.resize(900, 700)
            sp.show()
            _APP.processEvents()
            about_rgba = sample_rgb(
                sp.grp_about,
                (sp.grp_about.width() - 20, sp.grp_about.height() - 20),
            )

            self.assertGreater(card_rgba[3], 200)
            self.assertNotEqual(card_rgba[:3], (0, 0, 0))
            self.assertNotEqual(edit_rgba[:3], (0, 0, 0))
            self.assertNotEqual(about_rgba[:3], (0, 0, 0))
            if mode == "light":
                self.assertGreater(card_rgba[0], 220)
                self.assertGreater(about_rgba[0], 220)

            dlg.close()
            sp.close()

    def test_settings_page_and_navigation_update_controls(self):
        sp = SettingsPage()
        sp.reload_from_config()
        self.assertTrue(sp.cb_auto_check_update.isChecked())
        self.assertEqual(sp.edit_update_mirror.text(), "")

        # 非法镜像前缀拦截不写盘
        sp.edit_update_mirror.setText("ftp://bad-mirror/")
        sp._on_update_mirror_finished()
        self.assertEqual(self.cfg.get("update_mirror_prefix"), "")
        self.assertFalse(sp.flush())

        # 合法镜像前缀保存成功
        sp.edit_update_mirror.setText("https://ghfast.top/")
        sp._on_update_mirror_finished()
        self.assertEqual(self.cfg.get("update_mirror_prefix"), "https://ghfast.top/")
        self.assertTrue(sp.flush())

        # 检查更新按钮防连点状态
        triggered = []
        sp.check_update_requested.connect(lambda: triggered.append(True))
        sp.btn_check_update.click()
        self.assertEqual(triggered, [True])
        self.assertFalse(sp.btn_check_update.isEnabled())
        sp.set_update_checking(False)
        self.assertTrue(sp.btn_check_update.isEnabled())
        sp.close()

        # NavigationView 新版本圆点徽标
        nav = NavigationView()
        self.assertFalse(nav.has_update_badge())
        nav.set_update_badge(True, "1.3.0")
        self.assertTrue(nav.has_update_badge())
        self.assertTrue(nav.btn_settings.has_badge())
        nav.set_update_badge(False)
        self.assertFalse(nav.has_update_badge())
        nav.close()

    def test_main_window_deferred_update_guard_with_active_work(self):
        win = MainWindow()
        try:
            # pytest / offscreen 环境下严禁启动自动公网检查
            self.assertFalse(win._should_auto_check_update())

            fake_staged = self.scratch / "ShellBreaker.exe.new"
            fake_staged.write_bytes(b"MZ130")

            # 模拟处于 frozen 模式且存在活跃解压任务 -> 用户选择“待当前任务完成后再更新”
            class _FakeDeferBox:
                Icon = QMessageBox.Icon
                ButtonRole = QMessageBox.ButtonRole

                def __init__(self, parent=None):
                    self._buttons = []
                    self._clicked = None

                def setIcon(self, _icon):
                    pass

                def setWindowTitle(self, _t):
                    pass

                def setText(self, _t):
                    pass

                def addButton(self, text, _role):
                    btn = types.SimpleNamespace(text=text)
                    self._buttons.append(btn)
                    return btn

                def setDefaultButton(self, btn):
                    self._clicked = btn

                def exec(self):
                    return 0

                def clickedButton(self):
                    return self._clicked

            with patch("core.updater.can_apply_self_update", return_value=(True, "")), patch.object(
                win._task_queue, "has_unfinished_work", return_value=True
            ), patch("ui.main_window.QMessageBox", _FakeDeferBox), patch(
                "core.updater.apply_self_update_and_relaunch"
            ) as mock_apply:
                applied = win._execute_self_update(fake_staged)
                self.assertFalse(applied)
                self.assertEqual(win._deferred_update_exe, fake_staged)
                mock_apply.assert_not_called()

            # 任务完成后触发延迟提示回调（无活跃任务时弹出提示）
            prompted = []
            with patch.object(win._task_queue, "has_unfinished_work", return_value=False), patch.object(
                win, "_prompt_deferred_update", side_effect=lambda: prompted.append(True)
            ):
                win._maybe_trigger_deferred_update()
                self.assertTrue(_wait_until(lambda: bool(prompted), timeout_sec=1.0))
        finally:
            win.close()

    def test_update_notice_dialog_and_startup_modal_queue_handoff(self):
        # 1) UpdateNoticeDialog 双模式与浅/深色无边框莫奈主题渲染（无黑底污染）
        for mode in ("light", "dark"):
            set_theme(mode)
            _pump_events(20)

            dlg_ok = UpdateNoticeDialog(mode="up_to_date")
            dlg_ok.adjustSize()
            dlg_ok.show()
            _APP.processEvents()
            self.assertTrue(bool(dlg_ok.property("framelessDialog")))
            self.assertIn("当前已是最新版本", dlg_ok.notice_label.text())
            self.assertFalse(dlg_ok.btn_cancel.isVisible())
            dlg_ok.accept()
            dlg_ok.close()

            dlg_err = UpdateNoticeDialog(mode="error", detail="HTTP 503 Service Unavailable")
            dlg_err.adjustSize()
            dlg_err.show()
            _APP.processEvents()
            self.assertIn("HTTP 503", dlg_err.notice_label.text())
            self.assertIsNotNone(dlg_err.btn_open_release)
            with patch("ui.widgets.update_dialog.QDesktopServices.openUrl") as mock_open:
                dlg_err.btn_open_release.click()
                mock_open.assert_called_once()
            self.assertTrue(dlg_err.opened_release_page)
            dlg_err.close()

        set_theme("light")
        _pump_events(20)

        # 2) 主窗口手动检查失败 / 已是最新走无边框 UpdateNoticeDialog（不再弹原生 QMessageBox）
        #    以及启动自检发现新版本时，即便当前已有模态弹窗打开，仍须排入 _modal_queue 并在之后弹出 UpdateDialog
        win = MainWindow()
        try:
            shown_notices: list[tuple[str, str]] = []

            class _FakeNoticeDialog:
                def __init__(self, *, mode="up_to_date", detail="", release_url="", parent=None):
                    shown_notices.append((mode, detail))

                def exec(self):
                    return 1

            with patch("ui.main_window.UpdateNoticeDialog", _FakeNoticeDialog):
                win._on_update_check_done(True, None, "")
                win._on_update_check_done(True, None, "模拟超时")

            self.assertEqual(
                shown_notices,
                [("up_to_date", ""), ("error", "模拟超时")],
            )

            # 模拟当前已有模态窗口打开（如正在输入密码），此时启动自检返回新版本 ReleaseInfo
            opened_updates: list[str] = []

            class _FakeUpdateDialog:
                def __init__(self, info, mirror_prefix="", parent=None):
                    self.staged_exe_path = None
                    opened_updates.append(info.version)

                def exec(self):
                    return 0

            win._modal_dialog_open = True
            info_new = self._sample_info("9.8.0")
            with patch("ui.main_window.UpdateDialog", _FakeUpdateDialog):
                win._on_update_check_done(False, info_new, "")
                # 正在有模态框时先入队不强抢；旧模态结束后 _drain_modal_queue 自动弹出 UpdateDialog
                self.assertEqual(opened_updates, [])
                self.assertTrue(
                    any(item[0] == "update_dialog" for item in win._modal_queue)
                )

                win._modal_dialog_open = False
                win._drain_modal_queue()
                self.assertEqual(opened_updates, ["9.8.0"])
                self.assertEqual(len(win._modal_queue), 0)
        finally:
            win.close()


if __name__ == "__main__":
    unittest.main()
