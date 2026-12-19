#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoDL 显卡空闲监控（算力市场 list 页口径，按机器统计）

    python autodl_monitor.py                 # 交互式：选区域 → 选卡型 → 实时面板
    python autodl_monitor.py watch           # 按配置常驻
    python autodl_monitor.py machines        # 逐台机器
    python autodl_monitor.py once            # 只查一次
    python autodl_monitor.py doctor          # 接口自检

接口都是官网前端自用的，字段可能变；脚本做了容错和降级。
"""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import random
import re
import socket
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
import tempfile
from pathlib import Path
from typing import Any, Optional

try:
    import requests
except ImportError:  # pragma: no cover
    sys.stderr.write("缺少依赖：requests\n请先执行： pip install requests\n")
    raise SystemExit(1)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

API_BASE = "https://www.autodl.com"
REGION_LIST_API = f"{API_BASE}/api/v1/region/list"
GPU_STOCK_API = f"{API_BASE}/api/v1/machine_pro/gpu_type"
MARKET_STOCK_API = f"{API_BASE}/api/v1/machine/region/gpu_type"
MARKET_MACHINE_LIST_API = f"{API_BASE}/api/v1/user/machine/list"
MARKET_URL = f"{API_BASE}/market/list"

CONFIG_NAME = "config.json"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_NOTIFY = {
    "console": True,
    "beep": True,
    "toast": True,
    "popup": True,
    "pushplus": True,
    "pushplus_token": "",
}

DEFAULT_REQUEST = {"timeout": 15, "retries": 3, "proxy": ""}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


_VERBOSE = True


def set_verbose(flag: bool) -> None:
    """GUI 模式下关掉库里的提示输出，避免往 stdout 乱写。"""
    global _VERBOSE
    _VERBOSE = bool(flag)


def vprint(*args: Any, **kwargs: Any) -> None:
    if _VERBOSE and sys.stdout is not None:
        print(*args, **kwargs)


def setup_console() -> None:
    """Windows 控制台改成 UTF-8，避免中文乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def norm(text: Any) -> str:
    """用于模糊匹配：全角转半角、小写、去掉空格和常见分隔符。"""
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[\s\-_/\\（）()【】\[\]·.]+", "", s)


def now_str(fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    return datetime.now().strftime(fmt)


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return default


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #


class AutoDLError(RuntimeError):
    """接口返回非 Success，或网络/解析失败。"""

    def __init__(self, code: str, msg: str = "") -> None:
        super().__init__(f"{code}: {msg}" if msg else code)
        self.code = code
        self.msg = msg


@dataclass
class Region:
    name: str
    data_center: str
    signs: list[str] = field(default_factory=list)

    @property
    def sign_text(self) -> str:
        return ", ".join(self.signs)


@dataclass
class GpuStock:
    gpu_type: str
    alias: str
    idle: int
    total: int

    @property
    def label(self) -> str:
        if self.alias and norm(self.alias) != norm(self.gpu_type):
            return f"{self.gpu_type} ({self.alias})"
        return self.gpu_type


# on_line 取这些值时，网页上这张机器卡片是「已租完 / 不可用」状态
OFFLINE_ON_LINE = (3, 4, 5, 6)
# on_line 取这些值：机器根本没上架，网页列表里连卡片都没有，总数也不算它
DELISTED_ON_LINE = (3, 4, 5)


@dataclass
class Machine:
    """算力市场 list 页上的一台机器（一条卡片）。"""

    machine_id: str
    region_name: str
    region_sign: str
    gpu_name: str
    idle: int                 # gpu_idle_num：这台机器还能租几张卡
    gpu_number: int           # gpu_number：机器上一共几张卡
    max_instance_num: int     # 最多能开几个实例
    binding_instance_num: int  # 已经占用的实例数
    on_line: int
    price: float              # 元/小时（按量计费基准价）
    alias: str = ""
    cuda: str = ""
    cpu: str = ""
    mem: str = ""
    expand_bytes: int = 0     # max_data_disk_expand_size：数据盘最多还能扩多少

    @property
    def expand_gb(self) -> int:
        """网页卡片上「可扩容 X GB」的那个数。"""
        return self.expand_bytes // (1024 ** 3)

    @property
    def has_free_slot(self) -> bool:
        """网页上是否还能点「X卡可租」：空卡、还有实例额度、机器在线."""
        return (
            self.idle > 0
            and self.max_instance_num > self.binding_instance_num
            and self.on_line not in OFFLINE_ON_LINE
        )

    @property
    def is_blocked(self) -> bool:
        """机器没上架（网页列表里没有这张卡），默认直接屏蔽。"""
        return self.on_line in DELISTED_ON_LINE

    @property
    def is_full(self) -> bool:
        """在架但满了/不可创建：网页上显示「已租完」，仍计入总数。"""
        return self.on_line in OFFLINE_ON_LINE and not self.is_blocked

    @property
    def label(self) -> str:
        return f"{self.region_name} / {self.machine_id}" + (f" ({self.alias})" if self.alias else "")


@dataclass
class Snapshot:
    """一轮检查的结果，市场口径和 Pro 口径统一成这个结构。"""

    source: str
    gpu_name: str
    alias: str
    idle: int
    total: int
    machines: list[Machine] = field(default_factory=list)
    rentable: list[Machine] = field(default_factory=list)
    min_price: float = 0.0
    hidden: int = 0  # 被屏蔽掉的不可用机器台数
    filtered_out: int = 0  # 被「可扩容 >= N GB」筛掉的台数
    machine_id: str = ""  # 只追踪某台机器时，这里是它的 ID

    @property
    def label(self) -> str:
        if self.alias and norm(self.alias) != norm(self.gpu_name):
            return f"{self.gpu_name} ({self.alias})"
        return self.gpu_name


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    region: str = "西北B区"
    gpu: str = "5090D"
    machine_id: str = ""  # 非空 = 只追踪这一台机器
    min_idle: int = 1
    interval: int = 45
    min_expand_gb: int = 0  # 只要数据盘可扩容 >= 这么多 GB 的机器；0 = 不筛
    log_file: str = "monitor.log"
    # 数据口径：market = 算力市场 list 页（需要 authorization）；pro = 公开的容器实例Pro 池；
    # auto = 有 token 走 market，没有就走 pro。
    source: str = "market"
    # 可选：网页请求头里的 Authorization。market 口径必须填。
    authorization: str = ""
    authorization_exp: int = 0  # token 过期时间（unix 秒），0 = 未知
    notify: dict = field(default_factory=lambda: dict(DEFAULT_NOTIFY))
    request: dict = field(default_factory=lambda: dict(DEFAULT_REQUEST))

    @classmethod
    def load(cls, path: Path) -> "Config":
        cfg = cls()
        if path.exists():
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            try:
                raw = json.loads(text)
            except Exception:
                # 文件被改坏（比如手工编辑时写进了多余内容）：备份并尽量抢救 token
                try:
                    path.with_suffix(path.suffix + ".bad").write_text(text, encoding="utf-8")
                except Exception:
                    pass
                raw = {}
                match = re.search(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", text)
                if match:
                    raw["authorization"] = match.group(0)
                print(f"[warn] 配置文件解析失败，已备份为 {path.name}.bad"
                      + ("，并从中恢复了 token" if match else "，先按默认配置启动"))
            cfg = cls._from_dict(raw)
        env_token = os.environ.get("AUTODL_AUTHORIZATION", "").strip()
        if env_token:
            cfg.authorization = env_token
            cfg.authorization_exp = jwt_expiry(env_token)
        if cfg.authorization and not cfg.authorization_exp:
            cfg.authorization_exp = jwt_expiry(cfg.authorization)
        return cfg

    @classmethod
    def _from_dict(cls, raw: dict) -> "Config":
        cfg = cls()
        for key in ("region", "gpu", "machine_id", "log_file", "authorization"):
            if isinstance(raw.get(key), str) and raw[key].strip():
                setattr(cfg, key, raw[key].strip())
        if isinstance(raw.get("source"), str) and raw["source"].strip() in ("market", "pro", "auto"):
            cfg.source = raw["source"].strip()
        for key in ("min_idle", "interval", "min_expand_gb"):
            if key in raw:
                setattr(cfg, key, to_int(raw[key], getattr(cfg, key)))
        if isinstance(raw.get("notify"), dict):
            cfg.notify.update({k: v for k, v in raw["notify"].items() if k in DEFAULT_NOTIFY})
        if isinstance(raw.get("request"), dict):
            cfg.request.update({k: v for k, v in raw["request"].items() if k in DEFAULT_REQUEST})
        return cfg

    def to_dict(self) -> dict:
        return {
            "region": self.region,
            "gpu": self.gpu,
            "machine_id": self.machine_id,
            "min_idle": self.min_idle,
            "interval": self.interval,
            "min_expand_gb": self.min_expand_gb,
            "log_file": self.log_file,
            "source": self.source,
            "authorization": self.authorization,
            "authorization_exp": self.authorization_exp,
            "notify": dict(self.notify),
            "request": dict(self.request),
        }

    def masked(self) -> dict:
        data = self.to_dict()
        token = str(data.get("authorization") or "")
        if token:
            data["authorization"] = (token[:6] + "***" + token[-4:]) if len(token) > 12 else "***"
        return data

    def token_valid(self) -> bool:
        """缓存的 token 还能不能用（按 JWT 的 exp 判断）。"""
        if not self.authorization:
            return False
        if not self.authorization_exp:
            return True  # 不知道过期时间就先试，失败了再让用户重新登录
        return self.authorization_exp > int(time.time()) + 60

    def set_token(self, token: str) -> None:
        self.authorization = (token or "").strip()
        self.authorization_exp = jwt_expiry(self.authorization) or int(time.time()) + 7 * 86400

    def save(self, path: Path) -> None:
        """先写临时文件再替换，避免写一半被中断留下坏文件。"""
        text = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# API 客户端
# --------------------------------------------------------------------------- #

_APP_VERSION: Optional[str] = None


def to_sub_user_url(url: str) -> str:
    """子账号要把 api/v1/xxx 改写成 api/v1/sub_user/xxx（官网前端同款逻辑）。"""
    if "/api/v1/sub_user/" in url:
        return url
    return url.replace("/api/v1/", "/api/v1/sub_user/", 1)


def fetch_app_version(force: bool = False) -> str:
    """官网所有接口都带 AppVersion 头，值来自 https://www.autodl.com/version.json。"""
    global _APP_VERSION
    if _APP_VERSION is not None and not force:
        return _APP_VERSION
    try:
        resp = requests.get(
            f"{API_BASE}/version.json", timeout=5, headers={"User-Agent": DEFAULT_UA}
        )
        _APP_VERSION = str((resp.json() or {}).get("version") or "")
    except Exception:
        _APP_VERSION = ""
    return _APP_VERSION


# --------------------------------------------------------------------------- #
# 登录（微信扫码）——拿 Authorization，缓存起来，过期才重新登录
# --------------------------------------------------------------------------- #


def jwt_expiry(token: str) -> int:
    """从 Authorization 的 JWT 里解出 exp（秒级时间戳）；解不出返回 0。"""
    try:
        part = str(token).split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part))
        return to_int(payload.get("exp"), 0)
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# 官网登录窗口：开一个独立浏览器窗口让用户正常登录，登录后自动读出 token 并关闭
# --------------------------------------------------------------------------- #

LOGIN_URL = f"{API_BASE}/login"


def is_admin() -> bool:
    """当前进程是不是以管理员身份运行（登录窗口在某些机器上需要）。"""
    try:
        import ctypes

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_browser() -> Optional[str]:
    """找本机的 Edge / Chrome。"""
    candidates = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        candidates += [
            os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
        ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _cdp_eval(port: int, expression: str) -> str:
    """在浏览器的页面里执行一段 JS，返回字符串结果（读 token、清缓存都靠它）。"""
    try:
        targets = requests.get(f"http://127.0.0.1:{port}/json", timeout=2).json()
    except Exception:
        return ""
    try:
        import websocket  # type: ignore
    except ImportError:
        return ""

    pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]
    # 优先操作 autodl 那个标签页，别对着 about:blank 读
    pages.sort(key=lambda t: 0 if "autodl.com" in str(t.get("url", "")) else 1)
    for target in pages:
        ws_url = target.get("webSocketDebuggerUrl")
        if not ws_url:
            continue
        try:
            conn = websocket.create_connection(ws_url, timeout=3, suppress_origin=True)
        except Exception:
            continue
        try:
            conn.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Runtime.evaluate",
                        "params": {"expression": expression, "returnByValue": True},
                    }
                )
            )
            reply = json.loads(conn.recv())
            value = reply.get("result", {}).get("result", {}).get("value")
            return value if isinstance(value, str) else ""
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return ""


def _cdp_read_token(port: int) -> str:
    """连上浏览器调试端口，读 localStorage.token。"""
    value = _cdp_eval(port, "window.localStorage.getItem('token') || ''")
    if value.count(".") == 2 and len(value) > 20:
        return value
    return ""


def verify_token(token: str) -> bool:
    """验证拿到的 Authorization 能不能用（只有 AuthorizeFailed 才算无效）。"""
    if not token:
        return False
    try:
        resp = requests.post(
            MARKET_MACHINE_LIST_API,
            headers={
                "Authorization": token,
                "Content-Type": "application/json",
                "User-Agent": DEFAULT_UA,
                "AppVersion": fetch_app_version(),
            },
            json={
                "charge_type": "payg",
                "region_sign_list": [],
                "gpu_type_name": [],
                "page_index": 1,
                "page_size": 1,
                "default_order": True,
            },
            timeout=15,
        )
        body = resp.json()
    except Exception:
        return True  # 网络异常时不下结论，别把可能有效的登录态丢掉
    return str(body.get("code") or "") != "AuthorizeFailed"


def _port_open(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except Exception:
        return False


def _tail(path: Path, limit: int = 300) -> str:
    """取日志文件末尾，压成一行，用来解释浏览器为什么起不来。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-2:])[:limit]


def _cdp_navigate(port: int, url: str) -> bool:
    """让已有的页面跳到指定地址（Page.navigate 比改 location 稳）。"""
    try:
        targets = requests.get(f"http://127.0.0.1:{port}/json", timeout=2).json()
    except Exception:
        return False
    pages = [t for t in targets if isinstance(t, dict) and t.get("type") == "page"]
    pages.sort(key=lambda t: 0 if "autodl.com" in str(t.get("url", "")) else 1)
    if not pages:
        return False
    try:
        import websocket  # type: ignore
    except ImportError:
        return False
    ws_url = pages[0].get("webSocketDebuggerUrl")
    if not ws_url:
        return False
    try:
        conn = websocket.create_connection(ws_url, timeout=3, suppress_origin=True)
        conn.send(json.dumps({"id": 1, "method": "Page.navigate", "params": {"url": url}}))
        conn.recv()
        conn.close()
        return True
    except Exception:
        return False


def _page_has_content(port: int) -> bool:
    """页面有没有渲染出东西；空白页（全白）时返回 False。"""
    value = _cdp_eval(port, "document.body ? String(document.body.innerText.trim().length) : '0'")
    try:
        return int(value or "0") > 40
    except ValueError:
        return True


def _cdp_close_browser(port: int) -> None:
    """通过调试端口让浏览器自己关掉（比直接 kill 干净，窗口一定会消失）。"""
    try:
        info = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=2).json()
        ws_url = info.get("webSocketDebuggerUrl")
    except Exception:
        return
    if not ws_url:
        return
    try:
        import websocket  # type: ignore
    except ImportError:
        return
    try:
        conn = websocket.create_connection(ws_url, timeout=3, suppress_origin=True)
        conn.send(json.dumps({"id": 1, "method": "Browser.close"}))
        time.sleep(0.3)
        conn.close()
    except Exception:
        pass


def login_via_browser(
    timeout: float = 600,
    on_status: Optional[Any] = None,
    should_stop: Optional[Any] = None,
    profile_dir: Optional[Any] = None,
) -> str:
    """打开官网登录页，登录成功后读出 localStorage.token，然后自己把窗口关掉。"""
    exe = find_browser()
    if not exe:
        raise AutoDLError("NoBrowser", "没找到 Edge 或 Chrome，没法打开登录页")

    port = 9341
    base_profile = (
        Path(profile_dir)
        if profile_dir
        else Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AutoDLMonitor" / "login_profile"
    )
    err_file = Path(tempfile.gettempdir()) / "autodl_login_browser.log"
    err_handle = None
    proc = None

    def launch(pdir: Path):
        nonlocal err_handle
        pdir.mkdir(parents=True, exist_ok=True)
        err_handle = open(err_file, "wb")
        return subprocess.Popen(
            [
                exe,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={pdir}",
                "--remote-allow-origins=*",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-popup-blocking",
                f"--app={LOGIN_URL}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=err_handle,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def wait_port(seconds: float) -> bool:
        """等调试端口起来；进程活着就继续等，别急着重开窗口。"""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if should_stop and should_stop():
                raise AutoDLError("Cancelled", "已取消登录")
            if _port_open(port):
                return True
            if proc is not None and proc.poll() is not None:
                return _port_open(port)
            time.sleep(0.25)
        return _port_open(port)

    # 上次没关掉的登录窗口：直接复用，绝不再开第二个
    reused = _port_open(port)
    if reused:
        if on_status:
            on_status("检测到已经打开的登录窗口，直接用它 ...")
    else:
        if on_status:
            on_status("正在打开登录窗口 ...")
        last_tail = ""
        for attempt in range(2):
            pdir = base_profile if attempt == 0 else Path(tempfile.mkdtemp(prefix="autodl_login_"))
            try:
                proc = launch(pdir)
            except Exception as exc:
                raise AutoDLError("NoBrowser", f"启动浏览器失败：{exc}")
            # 冷启动可能要十几秒，给足时间；只有进程真的退了才换配置重试
            if wait_port(25.0):
                break
            last_tail = _tail(err_file) or last_tail
            try:
                proc.terminate()
            except Exception:
                pass
            proc = None
        if not _port_open(port):
            raise AutoDLError(
                "BrowserFailed",
                f"浏览器启动后立刻退出：{last_tail or '浏览器被系统或安全软件拦了'}",
            )

    try:
        deadline = time.time() + timeout
        last_note = ""
        next_page_check = time.time() + 6
        opened_home = False
        fallback_used = False
        blank_reported = False
        reloads = 0
        page_info = ""
        while time.time() < deadline:
            if should_stop and should_stop():
                raise AutoDLError("Cancelled", "已取消登录")
            token = _cdp_read_token(port)
            if token:
                if verify_token(token):
                    if on_status:
                        on_status("登录成功，正在保存 ...")
                    _cdp_close_browser(port)  # 登录成功就把窗口关掉
                    return token
                # 读到的是旧登录（已过期）：清掉，让用户在窗口里重新登一次
                if on_status:
                    on_status("检测到旧登录已过期，已清掉，请在窗口里重新登录 ...")
                _cdp_eval(port, "localStorage.removeItem('token')")
                _cdp_eval(port, "location.reload()")
                time.sleep(2.0)
            if proc is None and not _port_open(port):
                raise AutoDLError("WindowClosed", "登录窗口被关掉了，还没读到登录态")
            if proc is not None and proc.poll() is not None and not _port_open(port):
                raise AutoDLError(
                    "WindowClosed",
                    f"登录窗口被关掉了，还没读到登录态。{_tail(err_file)}".strip(),
                )

            if time.time() >= next_page_check:
                next_page_check = time.time() + 8
                page_info = _cdp_eval(
                    port,
                    "location.href + ' | ' + document.title + ' | ' + "
                    "String(document.body ? document.body.innerText.length : 0)",
                )
                if not _page_has_content(port):
                    if reloads < 2:
                        reloads += 1
                        if on_status:
                            on_status(f"登录页是空白的，正在重新加载（{reloads}/2）...")
                        _cdp_eval(port, "location.reload()")
                    elif not opened_home:
                        opened_home = True
                        if on_status:
                            on_status("登录页还是空白，已经切到官网首页 ...")
                        _cdp_navigate(port, f"{API_BASE}/")
                    elif not fallback_used:
                        # 配置目录可能被上次提权运行弄坏了：换临时配置重开
                        fallback_used = True
                        if on_status:
                            on_status("登录页依旧空白，可能登录配置损坏，正在换临时配置重开 ...")
                        _cdp_close_browser(port)
                        time.sleep(1.5)
                        proc = launch(Path(tempfile.mkdtemp(prefix="autodl_login_")))
                        wait_port(20.0)
                        reloads = 0
                        opened_home = False
                    elif not blank_reported:
                        blank_reported = True
                        raise AutoDLError(
                            "BlankPage",
                            "登录页一直是空白：重载、切首页、换配置都试过了。"
                            + ("" if is_admin() else "可以试试右键「以管理员身份运行」。")
                            + "也可能是网络/代理问题。",
                        )

            note = "等待登录 ...（在打开的窗口里扫码或输入账号）"
            if note != last_note and on_status:
                on_status(note)
                last_note = note
            time.sleep(1.0)

        raise AutoDLError(
            "LoginTimeout",
            f"等太久没完成登录（页面：{page_info or '未知'}）",
        )
    finally:
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        if err_handle is not None:
            try:
                err_handle.close()
            except Exception:
                pass


class AutoDLClient:
    def __init__(
        self,
        timeout: float = 15,
        retries: int = 3,
        proxy: str = "",
        authorization: str = "",
        source: str = "market",
    ) -> None:
        self.timeout = float(timeout)
        self.retries = max(1, to_int(retries, 3))
        self.authorization = (authorization or "").strip()
        self.source = source if source in ("market", "pro", "auto") else "market"
        # 记录本次库存用的是哪套口径：market（算力市场/按量计费）或 pro（容器实例Pro）
        self.last_source = ""
        # 子账号必须走 /api/v1/sub_user/... 路由（官网前端也是这么改写的）
        self.sub_user = False
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_UA,
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Referer": f"{API_BASE}/create",
                "Origin": API_BASE,
            }
        )
        version = fetch_app_version()
        if version:
            self.session.headers["AppVersion"] = version
        if self.authorization:
            self.session.headers["Authorization"] = self.authorization
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    # ---------- 底层请求 ----------
    def _request(self, method: str, url: str, payload: Optional[dict] = None) -> Any:
        """
        官网前端每个请求都会带 AppVersion，且子账号会被改写到 api/v1/sub_user/... 。
        这里对「无权限」类错误自动试一次子账号路由，成功后记住，后续请求直接走它。
        """
        if self.sub_user:
            url = to_sub_user_url(url)

        try:
            return self._request_once(method, url, payload)
        except AutoDLError as exc:
            if self.sub_user or "权限" not in f"{exc.msg}{exc.code}":
                raise
            alt = to_sub_user_url(url)
            if alt == url:
                raise
            data = self._request_once(method, alt, payload)
            self.sub_user = True
            vprint("[info] 检测到子账号，已自动切换到 api/v1/sub_user/ 路由（不影响使用）。")
            return data

    def _request_once(self, method: str, url: str, payload: Optional[dict] = None) -> Any:
        last_error: Optional[AutoDLError] = None
        delay = 1.0

        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.request(method, url, json=payload, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = AutoDLError("NetworkError", f"{type(exc).__name__}: {exc}")
            else:
                if resp.status_code == 404:
                    raise AutoDLError("NotFound", f"接口不存在（官网可能改版）：{url}")
                try:
                    body = resp.json()
                except ValueError:
                    last_error = AutoDLError("BadResponse", f"HTTP {resp.status_code}: {resp.text[:200]}")
                else:
                    code = str(body.get("code", ""))
                    if code == "Success":
                        return body.get("data")
                    msg = str(body.get("msg") or "").strip()
                    error = AutoDLError(code or f"HTTP{resp.status_code}", msg)
                    if code in ("AuthorizeFailed", "NotFound", "RequestParameterIsWrong") or "权限" in msg:
                        raise error  # 重试没有意义
                    last_error = error

            if attempt < self.retries:
                sleep_for = delay + random.uniform(0, delay * 0.3)
                time.sleep(sleep_for)
                delay = min(delay * 2, 20.0)

        raise last_error or AutoDLError("Unknown", "请求失败")

    # ---------- 区域 ----------
    def regions(self) -> list[Region]:
        raw = self._request("GET", REGION_LIST_API) or []
        grouped: dict[tuple[str, str], Region] = {}
        order: list[tuple[str, str]] = []

        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("region_name") or "").strip()
            data_center = str(item.get("data_center") or "").strip()
            sign = str(item.get("region_sign") or "").strip()
            if not name or not data_center:
                continue
            key = (name, data_center)
            if key not in grouped:
                grouped[key] = Region(name=name, data_center=data_center)
                order.append(key)
            if sign and sign not in grouped[key].signs:
                grouped[key].signs.append(sign)

        return [grouped[k] for k in order]

    # ---------- 库存（型号级） ----------
    def pro_stock(self, region: Region) -> list[GpuStock]:
        """公开接口：容器实例Pro 池子（无需登录，只有西北B区/北京B区有数据）。"""
        raw = self._request("POST", GPU_STOCK_API, {"data_center_list": [region.data_center]})
        self.last_source = "pro"
        return parse_stock_payload(raw)

    def market_stock(self, region: Region) -> list[GpuStock]:
        """登录接口：该区域各型号的可创建数量（创建实例页的 GPU 下拉框口径）。"""
        raw = self._request(
            "POST", MARKET_STOCK_API, {"region_sign_list": region.signs or [region.data_center]}
        )
        self.last_source = "market"
        return parse_stock_payload(raw)

    def gpu_stock(self, region: Region) -> list[GpuStock]:
        """按 source 选接口：market = list 页口径，pro = Pro 池，auto = 有 token 就 market。"""
        if self.source == "market":
            return self.market_stock(region)
        if self.source == "pro":
            return self.pro_stock(region)
        if self.authorization:
            try:
                return self.market_stock(region)
            except AutoDLError as exc:
                if exc.code == "AuthorizeFailed":
                    vprint("[warn] Authorization 失效，退回公开的 Pro 库存（不是 list 页的数字）。")
        return self.pro_stock(region)

    # ---------- 机器列表（list 页口径） ----------
    def machines(
        self, region: Region, gpu_name: str = "", page_size: int = 90, max_pages: int = 30
    ) -> list[Machine]:
        """
        POST /api/v1/user/machine/list —— 和「算力市场 / 实例列表」页面完全相同的数据源。
        参数取自官网前端（charge_type、region_sign_list、gpu_type_name、分页等）。
        必须带登录态 Authorization，否则返回 AuthorizeFailed。
        """
        if not self.authorization:
            raise AutoDLError(
                "AuthorizeFailed",
                "list 页的数据要登录才能读：请把浏览器里的 Authorization 填进 config.json 的 authorization",
            )

        machines: list[Machine] = []
        page = 1
        while page <= max_pages:
            payload = {
                "charge_type": "payg",
                "region_sign": "",
                "region_sign_list": region.signs or [region.data_center],
                "gpu_type_name": [gpu_name] if gpu_name else [],
                "machine_tag_name": [],
                "gpu_idle_num": 0,
                "mount_net_disk": False,
                "instance_disk_size_order": "",
                "date_range": "",
                "date_from": "",
                "date_to": "",
                "page_index": page,
                "page_size": page_size,
                "pay_price_order": "",
                "gpu_idle_type": "",
                "default_order": True,
            }
            data = self._request("POST", MARKET_MACHINE_LIST_API, payload) or {}
            rows = (data.get("list") if isinstance(data, dict) else data) or []
            machines.extend(parse_machine_rows(rows))
            total = to_int(data.get("result_total"), len(machines)) if isinstance(data, dict) else len(machines)
            if len(rows) < page_size or len(machines) >= total:
                break
            page += 1

        self.last_source = "market"
        return machines


def parse_stock_payload(raw: Any) -> list[GpuStock]:
    """兼容两种结构：平铺列表，或「型号名当 key」的列表/字典；字段名也有多种写法。"""
    stocks: list[GpuStock] = []

    def add(name: Any, detail: dict) -> None:
        gpu_type = str(name or "").strip()
        if not gpu_type:
            return
        idle: Optional[int] = None
        total: Optional[int] = None
        for key in ("gpu_idle_num", "idle_gpu_num", "gpu_idle", "idle_num", "idle"):
            if detail.get(key) is not None:
                idle = to_int(detail[key])
                break
        for key in ("gpu_total_number", "gpu_total_num", "total_gpu_num", "gpu_total", "total"):
            if detail.get(key) is not None:
                total = to_int(detail[key])
                break
        stocks.append(
            GpuStock(
                gpu_type=gpu_type,
                alias=str(detail.get("user_define_name") or detail.get("gpu_alias") or "").strip(),
                idle=idle or 0,
                total=total or 0,
            )
        )

    if isinstance(raw, dict):
        raw = [raw]

    for item in raw or []:
        if not isinstance(item, dict):
            continue
        if item.get("gpu_type") or item.get("gpu_name"):  # 形状 1：平铺
            add(item.get("gpu_type") or item.get("gpu_name"), item)
            continue
        for name, detail in item.items():  # 形状 2/3：以显卡名为 key
            if isinstance(detail, dict):
                add(name, detail)

    stocks.sort(key=lambda s: (s.idle == 0, s.gpu_type))
    return stocks


def machine_price(row: dict) -> float:
    """从机器数据里取按量计费价（元/小时）。接口里价格单位通常是 元*1000。"""
    for key in ("payg_price", "pay_price", "price"):
        if row.get(key) is not None:
            return round(to_int(row[key]) / 1000.0, 3)

    sku = row.get("machine_sku_info")
    if isinstance(sku, list):
        for item in sku:
            if not isinstance(item, dict):
                continue
            for level in item.get("level_config") or []:
                if not isinstance(level, dict):
                    continue
                if level.get("level_name") not in (None, "normal_user"):
                    continue
                for key in ("current_price", "discounted_price"):
                    if level.get(key) is not None:
                        return round(to_int(level[key]) / 1000.0, 3)
    return 0.0


def parse_machine_rows(rows: Any) -> list[Machine]:
    """把 user/machine/list 的 list 数组解析成 Machine（字段名按官网前端实际使用的来）。"""
    out: list[Machine] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        machine_id = str(row.get("machine_id") or "").strip()
        if not machine_id:
            continue
        gpu_name = str(row.get("gpu_name") or row.get("gpu_type") or "").strip()
        if not gpu_name:
            for key in ("gpu_type_info", "machine_base_info"):
                info = row.get(key)
                if isinstance(info, dict):
                    gpu_name = str(info.get("gpu_name") or info.get("gpu_type") or "").strip()
                    if gpu_name:
                        break

        cpu = to_int(row.get("cpu_per_gpu"))
        mem = to_int(row.get("mem_per_gpu"))
        out.append(
            Machine(
                machine_id=machine_id,
                region_name=str(row.get("region_name") or "").strip(),
                region_sign=str(row.get("region_sign") or "").strip(),
                gpu_name=gpu_name,
                idle=to_int(row.get("gpu_idle_num")),
                gpu_number=to_int(row.get("gpu_number")),
                max_instance_num=to_int(row.get("max_instance_num")),
                binding_instance_num=to_int(row.get("binding_instance_num")),
                on_line=to_int(row.get("on_line")),
                price=machine_price(row),
                alias=str(row.get("machine_alias") or "").strip(),
                cuda=str(row.get("highest_cuda_version") or "").strip(),
                cpu=f"{cpu} vCPU/卡" if cpu else "",
                mem=f"{mem} GB/卡" if mem else "",
                expand_bytes=to_int(row.get("max_data_disk_expand_size")),
            )
        )
    return out


# --------------------------------------------------------------------------- #
# 匹配
# --------------------------------------------------------------------------- #


def match_score(candidate: str, query: str) -> int:
    c, q = norm(candidate), norm(query)
    if not c or not q:
        return 0
    if c == q:
        return 100
    if c.startswith(q):
        return 80
    if q in c:
        return 60
    if c in q:
        return 40
    return 0


def resolve_region(regions: list[Region], query: str) -> tuple[Optional[Region], list[Region]]:
    """返回 (命中的区域, 其他候选)。查询可以用 地区名 / data_center / region_sign。"""
    q = norm(query)
    exact = [
        r
        for r in regions
        if norm(r.name) == q or norm(r.data_center) == q or any(norm(s) == q for s in r.signs)
    ]
    if exact:
        return exact[0], exact[1:]

    partial = [
        r
        for r in regions
        if q in norm(r.name) or q in norm(r.data_center) or any(q in norm(s) for s in r.signs)
    ]
    if partial:
        return partial[0], partial[1:]
    return None, []


def resolve_gpu(stocks: list[GpuStock], query: str) -> tuple[Optional[GpuStock], list[GpuStock]]:
    scored: list[tuple[int, GpuStock]] = []
    for stock in stocks:
        score = max(match_score(stock.gpu_type, query), match_score(stock.alias, query))
        if score:
            scored.append((score, stock))

    if not scored:
        return None, []
    # 同分时优先「更短、更精确」的型号名，保证匹配结果稳定（不受当前库存影响）
    scored.sort(key=lambda x: (-x[0], len(norm(x[1].gpu_type)), x[1].gpu_type))
    best = scored[0][0]
    top = [s for sc, s in scored if sc == best]
    # 只返回真正同分的候选，用于提示「你写的名字有歧义」
    return top[0], top[1:]


# --------------------------------------------------------------------------- #
# 提醒
# --------------------------------------------------------------------------- #


class Notifier:
    def __init__(self, notify_cfg: dict, verbose: bool = False) -> None:
        self.cfg = {**DEFAULT_NOTIFY, **(notify_cfg or {})}
        self.verbose = verbose

    @staticmethod
    def toast_backend() -> str:
        """当前可用的 Windows 通知后端，用于启动时提示。"""
        for module, name in (("winotify", "winotify"), ("plyer", "plyer")):
            try:
                if importlib.util.find_spec(module):
                    return name
            except Exception:
                pass
        return "powershell 气泡" if sys.platform == "win32" else "none"

    # ---------- 控制台 ----------
    def console(self, title: str, body: str) -> None:
        line = "=" * 64
        print("\n" + line)
        print(f"  {title}")
        print(line)
        for row in body.splitlines():
            print(f"  {row}")
        print(line + "\n")
        sys.stdout.flush()

    # ---------- 声音 ----------
    def beep(self) -> None:
        """有卡提示音：两遍上行三音，约 1 秒，比单声更抓耳。"""
        try:
            import winsound  # type: ignore

            pattern = ((988, 110), (1319, 110), (1760, 260))
            for _ in range(2):
                for freq, duration in pattern:
                    winsound.Beep(freq, duration)
        except Exception:
            try:
                sys.stdout.write("\a")
                sys.stdout.flush()
            except Exception:
                pass

    # ---------- Windows 通知 ----------
    def toast(self, title: str, body: str) -> bool:
        if self._toast_winotify(title, body):
            return True
        if self._toast_plyer(title, body):
            return True
        return self._toast_balloon(title, body)

    def _toast_winotify(self, title: str, body: str) -> bool:
        try:
            from winotify import Notification  # type: ignore
        except Exception:
            return False
        try:
            Notification(app_id="AutoDL 显卡监控", title=title, msg=body).show()
            return True
        except Exception as exc:
            if self.verbose:
                print(f"[warn] winotify 通知失败：{exc}")
            return False

    def _toast_plyer(self, title: str, body: str) -> bool:
        try:
            from plyer import notification  # type: ignore
        except Exception:
            return False
        try:
            notification.notify(title=title, message=body, app_name="AutoDL 显卡监控", timeout=15)
            return True
        except Exception as exc:
            if self.verbose:
                print(f"[warn] plyer 通知失败：{exc}")
            return False

    def _toast_balloon(self, title: str, body: str) -> bool:
        """
        零依赖兜底：用 PowerShell + WinForms 托盘气泡弹提示。

        不用 Windows.UI.Notifications 的 Toast API —— 未打包的进程没有 package identity，
        调 CreateToastNotifier 会直接抛 0x80073D54，等于不弹。
        """
        if sys.platform != "win32":
            return False

        def quote(text: str) -> str:
            return str(text).replace("'", "''")

        script = f"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = [System.Drawing.SystemIcons]::Information
$n.Visible = $true
$n.BalloonTipTitle = '{quote(title)}'
$n.BalloonTipText = '{quote(body)}'
$n.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
$n.ShowBalloonTip(8000)
Start-Sleep -Seconds 8
$n.Visible = $false
$n.Dispose()
"""
        try:
            encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
            subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except Exception as exc:
            if self.verbose:
                print(f"[warn] 气泡通知失败：{exc}")
            return False

    # ---------- 网络推送 ----------
    def pushplus(self, title: str, body: str) -> None:
        """PushPlus：推到微信（https://www.pushplus.plus 微信扫码拿 token）。"""
        token = str(self.cfg.get("pushplus_token") or "").strip()
        if not token or not self.cfg.get("pushplus", True):
            return
        try:
            resp = requests.post(
                "https://www.pushplus.plus/send",
                json={"token": token, "title": title, "content": body, "template": "txt"},
                timeout=10,
            )
            data = resp.json() if resp.content else {}
            if data.get("code") != 200:
                vprint(f"[warn] PushPlus 推送失败：{data.get('msg') or data}")
        except Exception as exc:
            vprint(f"[warn] PushPlus 推送失败：{exc}")

    # ---------- 对外 ----------
    def send(self, title: str, body: str, console: bool = True) -> None:
        if console and self.cfg.get("console", True):
            self.console(title, body)
        if self.cfg.get("beep", True):
            self.beep()
        if self.cfg.get("toast", True):
            self.toast(title, body)
        try:
            self.pushplus(title, body)
        except Exception as exc:
            vprint(f"[warn] 推送异常：{exc}")


# --------------------------------------------------------------------------- #
# 监控逻辑
# --------------------------------------------------------------------------- #


@dataclass
class AlertState:
    available: bool = False
    last_alert_at: Optional[float] = None
    alerts_sent: int = 0
    checks: int = 0
    errors: int = 0


def build_snapshot(
    client: AutoDLClient,
    region: Region,
    cfg: Config,
    gpu_name: Optional[str] = None,
    min_expand_gb: Optional[int] = None,
    machine_id: Optional[str] = None,
) -> Snapshot:
    """
    取一轮快照：
      market —— 先拿到该区域的型号列表，定位到具体型号，再拉「每台机器」（和 list 页一致）；
      pro    —— 直接取公开的池子库存。
    gpu_name 传了就跳过型号解析（watch 循环里复用，省一次请求、也避免型号来回跳）。
    """
    if client.source == "pro":
        stocks = client.pro_stock(region)
        stock, others = resolve_gpu(stocks, cfg.gpu)
        if stock is None:
            raise AutoDLError("NoSuchGpu", f"{region.name} 没有匹配「{cfg.gpu}」的显卡")
        if others:
            vprint(f"[!] 「{cfg.gpu}」有歧义，同时匹配到 {len(others)} 个型号，使用 {stock.label}。")
        return Snapshot(
            source="pro",
            gpu_name=stock.gpu_type,
            alias=stock.alias,
            idle=stock.idle,
            total=stock.total,
        )

    # ---------- market：list 页口径 ----------
    wanted = (machine_id or "").strip()
    target = None
    alias = ""

    if wanted:
        # 只追踪某台机器：先按已知型号找（快），找不到再全区域扫一遍
        if gpu_name:
            subset = client.machines(region, gpu_name)
            target = next((m for m in subset if norm(m.machine_id) == norm(wanted)), None)
        if target is None:
            machines = client.machines(region, "")
            target = next((m for m in machines if norm(m.machine_id) == norm(wanted)), None)
        else:
            machines = [target]
        if target is None:
            return Snapshot(
                source="market",
                gpu_name=gpu_name or cfg.gpu,
                alias="",
                idle=0,
                total=0,
                machine_id=wanted,
            )
        machines = [target]
        gpu_name = target.gpu_name
    else:
        if not gpu_name:
            gpu_name, alias = resolve_market_gpu_name(client, region, cfg.gpu)
        machines = client.machines(region, gpu_name)
        if gpu_name:
            machines = [m for m in machines if norm(m.gpu_name) == norm(gpu_name)]

    # 没上架的机器（网页列表里没有）直接屏蔽；on_line=6 属于「在架但已满」，仍计入总数
    listed = [m for m in machines if not m.is_blocked]
    listed.sort(key=lambda m: (0 if m.has_free_slot else 1, m.price or 9e9, -m.idle))

    # 数据盘可扩容容量筛选（默认 0 = 不筛）
    min_expand = cfg.min_expand_gb if min_expand_gb is None else min_expand_gb
    filtered_out = 0
    if min_expand > 0 and not wanted:
        before = len(listed)
        listed = [m for m in listed if m.expand_gb >= min_expand]
        filtered_out = before - len(listed)

    rentable = [m for m in listed if m.has_free_slot and m.idle >= cfg.min_idle]
    prices = [m.price for m in rentable if m.price > 0]

    return Snapshot(
        source="market",
        gpu_name=gpu_name,
        alias=alias,
        # 空闲 = 现在真能租到的卡数（和网页上 空闲/总数 的分子一致）
        idle=sum(m.idle for m in listed if m.has_free_slot),
        # 总数 = 该区域该型号的全部卡数（含未上架那台），和网页 GPU 选项里的 (0/248) 对齐
        total=sum(m.gpu_number for m in machines),
        machines=listed,
        rentable=sorted(rentable, key=lambda m: (m.price or 9e9, -m.idle)),
        min_price=min(prices) if prices else 0.0,
        hidden=len(machines) - len([m for m in machines if not m.is_blocked]),
        filtered_out=filtered_out,
        machine_id=wanted,
    )


def collect_gpu_names(client: AutoDLClient, region: Region, max_pages: int = 3) -> list[GpuStock]:
    """收集该区域有哪些型号（型号接口 → 机器列表 → 公开 Pro 型号表）。"""
    try:
        stocks = client.market_stock(region)
        if stocks:
            return stocks
    except AutoDLError:
        pass

    names: dict[str, GpuStock] = {}
    try:
        for machine in client.machines(region, max_pages=max_pages):
            if machine.gpu_name:
                names.setdefault(machine.gpu_name, GpuStock(machine.gpu_name, "", 0, 0))
    except AutoDLError:
        pass

    if not names:
        try:
            for stock in client.pro_stock(region):
                names.setdefault(stock.gpu_type, stock)
        except AutoDLError:
            pass

    return sorted(names.values(), key=lambda s: s.gpu_type)


def resolve_market_gpu_name(client: AutoDLClient, region: Region, query: str) -> tuple[str, str]:
    """把用户写的 5090D 之类，解析成接口里的精确型号名（如 RTX 5090 D）+ 别名。"""
    stocks = collect_gpu_names(client, region)
    if not stocks:
        raise AutoDLError(
            "NoGpuData",
            "没拿到该区域的型号列表：可能是 token 没有这个接口的权限（子账号/权限限制），"
            "先用 `python autodl_monitor.py doctor` 看看各接口的返回",
        )

    stock, others = resolve_gpu(stocks, query)
    if stock is not None:
        if others:
            vprint(f"[!] 「{query}」有歧义，使用 {stock.label}。")
        return stock.gpu_type, stock.alias

    available = "、".join(s.gpu_type for s in stocks)
    raise AutoDLError(
        "NoSuchGpu",
        f"{region.name} 没有匹配「{query}」的显卡。该区域可选型号：{available}",
    )


def snapshot_available(snapshot: Snapshot, cfg: Config) -> bool:
    if snapshot.source == "market":
        return len(snapshot.rentable) > 0
    return snapshot.idle >= cfg.min_idle


def build_alert(region: Region, snapshot: Snapshot, cfg: Config) -> tuple[str, str]:
    """PushPlus / 系统通知的文案。"""
    title = f"AutoDL 有卡了：{region.name} {snapshot.gpu_name}"
    price = f"￥{snapshot.min_price:.2f}/时" if snapshot.min_price else "-"
    lines = [
        f"区域：{region.name}",
        f"显卡：{snapshot.gpu_name}",
        f"可租机器：{len(snapshot.rentable)} 台（每台空闲 >= {cfg.min_idle} 卡）",
        f"空闲卡数：{snapshot.idle}卡 / 共 {snapshot.total} 卡",
        f"最低价：{price}",
        f"时间：{now_str()}",
    ]
    return title, "\n".join(lines)


class Logger:
    def __init__(self, path: str) -> None:
        self.path = Path(path) if path else None

    def write(self, text: str) -> None:
        if not self.path:
            return
        try:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(f"{now_str()} {text}\n")
        except Exception:
            pass


