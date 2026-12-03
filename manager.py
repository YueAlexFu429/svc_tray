#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
服务管家 (svc_tray) — Windows 托盘程序，统一管理本机一堆 DIY 常驻服务

管什么:
  任意「有端口 / 有命令行 / 只是常驻」的本地服务，能力统一为：
  启停、重启、端口/PID/运行时长状态、日志实时 tail、网页内嵌（WebView2）、开机自启。

怎么加服务（两种）:
  1. 内置定义：直接改下面的 SERVICES（适合固定不变的服务）
  2. 面板里加：面板「服务」页 → ＋ 添加本地服务（存 config.json，不用改代码/重启）
     —— 日常都用这个，SERVICES 里只留了两个示例。

组成:
  - 内置 HTTP 服务  127.0.0.1:8766  管理面板 UI + /api/*
  - pystray 托盘图标（右下角）
  - pywebview (WebView2) 面板窗口；点关闭=隐藏到托盘
  - 壁纸模式：把面板 SetParent 到 Progman，变成桌面背景（见「壁纸模式」段）
  - 开机自启: install_autostart.vbs 写入 启动文件夹, 以 --boot 启动并拉起勾选自启的服务

用法:
  python  manager.py           # 直接打开面板
  pythonw manager.py --boot    # 开机自启入口: 延迟拉起自启服务, 窗口先隐藏
"""
from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import prod_proxy   # 本目录：生产站本地反代（同站化，见该文件顶部说明）


# ============ 进程 DPI 意识（必须在创建任何窗口之前设，越早越好） ============
# pywebview 只在 webview.start() 里调 SetProcessDPIAware()（= System-Aware 级）。
# System-Aware 的坑：多屏缩放不一致时，它读到的坐标是被系统"虚拟化"过的，
# Progman 矩形与实际物理桌面不符 → 壁纸要么铺不满、要么铺错屏；
# 而且用户改缩放后同一套坐标的含义会变 → 桌面表现"有问题"。
# 这里提前升到 Per-Monitor-V2：坐标始终是物理像素，Progman 矩形即真实桌面。
# ⚠️ 进程 DPI 意识只能设一次：先设了，pywebview 之后那次 SetProcessDPIAware 会失败（无害）。
def _set_dpi_awareness() -> str:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (DPI_AWARENESS_CONTEXT)-4
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return "per-monitor-v2"
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PROCESS_PER_MONITOR_DPI_AWARE
        return "per-monitor"
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        return "system"
    except Exception:
        pass
    return "none"


_DPI_MODE = _set_dpi_awareness()

HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"
LOG_DIR.mkdir(exist_ok=True)
CONFIG_FILE = HERE / "config.json"
PANEL_PORT = 8766

SYSTEM_PY = sys.executable               # 用启动管家的解释器跑示例服务

import psutil  # noqa: E402


# ============================ 配置 ============================

def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_config(cfg: dict):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")


CONFIG = load_config()


def autostart_enabled(svc_id: str) -> bool:
    return bool(CONFIG.get("autostart", {}).get(svc_id, SVC_DEFAULT_AUTOSTART.get(svc_id, False)))


def watchdog_enabled(svc_id: str) -> bool:
    """该服务是否以 watchdog 守护方式启动 (仅对有 cmd_watchdog 的服务有效)。"""
    return bool(CONFIG.get("watchdog", {}).get(svc_id, False))


def wallpaper_enabled() -> bool:
    return bool(CONFIG.get("wallpaper", {}).get("enabled", False))


def set_wallpaper_enabled(v: bool):
    CONFIG.setdefault("wallpaper", {})["enabled"] = bool(v)
    save_config(CONFIG)


# ============================ 服务定义 ============================

# 开机自启默认值（面板上的勾选框会覆盖它，存 config.json 的 autostart 段）
SVC_DEFAULT_AUTOSTART = {}

# 内置服务定义（下面两个只是示例，日常加服务用面板的「＋ 添加本地服务」）。
#   dict 字段:
#     id            唯一标识（自定义服务不允许占用内置 id）
#     name / desc   卡片标题 / 副标题
#     cwd           工作目录（"" = 继承管家进程的 cwd）
#     cmd           启动命令 argv 列表（批处理要写成 ["cmd","/c", r"...\x.bat"]）
#     cmd2          可选：第二个进程，随服务一起启停（例如日志守护）
#     cmd_watchdog  可选：带 watchdog 的启动方式（面板会多一个「带/不带 watchdog」选择器）
#     env_extra     额外环境变量
#     port          端口（0=无端口；状态判定优先看它是否 LISTENING）
#     web           网页地址（空则不挂「网页」标签页）
#     allowed_names 停止时允许按端口杀的进程名（外部启动的服务靠它）
#     managed       False = 仅监控，不接管启停
SERVICES = {
    # 示例 1：能被完整托管的本地站点 —— 启停 + 状态 + 日志 + 内嵌网页
    "demo_site": dict(
        id="demo_site", name="Demo 静态站",
        desc="python -m http.server · 端口 8080 · 演示：启停 + 网页内嵌",
        cwd=str(HERE / "examples" / "site"),
        cmd=[SYSTEM_PY, "-m", "http.server", "8080", "--bind", "127.0.0.1"],
        env_extra={"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
        port=8080, web="http://127.0.0.1:8080/",
        allowed_names=("python", "pythonw"),
    ),
    # 示例 2：已经在别处跑着的服务（本地大模型）—— 只监控，不抢启停
    #   这类服务通常由计划任务或别的守护拉起，管家只负责「看得见」：状态、日志、网页。
    #   要接管启停就把 managed 改成 True，并填好 cmd 与 allowed_names。
    "demo_llm": dict(
        id="demo_llm", name="本地大模型 (llama.cpp / Ollama)",
        desc="外部启动 · 端口 8000 · 演示：仅监控 + 日志 tail",
        cwd="",
        cmd=["llama-server.exe", "--host", "127.0.0.1", "--port", "8000"],
        env_extra={},
        port=8000, web="http://127.0.0.1:8000/",
        allowed_names=("llama-server", "ollama"),
        managed=False,
    ),
}

# 只读外链页面：不是本机服务 —— 没有进程/端口，不参与启停与日志，
# 只作为入口挂到面板「网页」标签页。
# ⚠ prod=True 的会在子标签上打红色「生产」徽标，并在页面里常驻红色警示横幅（明确区分生产/本地）。
#
# proxy=True ⇒ 由本机 prod_proxy 反向代理成 http://127.0.0.1:<port>/ 再内嵌（原理见 prod_proxy.py）。
#   为什么必须反代：若目标站的会话 Cookie 是 `SameSite=lax`，直接内嵌属于【跨站】→ Cookie 不发送
#   → 密码登录成功也留不住会话、一直弹回 /login。搬到 127.0.0.1 的另一个端口后与面板【同站】
#   （SameSite 只比 scheme+host，不含端口）→ Cookie 正常收发 → 内嵌登录可用。
#
# 加一条外链（不需要反代）：
#   dict(id="intranet", name="内网站点", url="https://intranet.example.com/",
#        badge="", note="", prod=False)
# 需要反代的再加：proxy=True, proxy_port=8799
#   （端口被占会自动改挑空闲端口，实际端口回填到 web_url）
EXTERNAL_SITES = []


# ============================ 自定义服务（面板「＋ 添加本地服务」） ============================
# 设计目标：加一个本地服务【不用改代码、不用重启管家】。
#   - 定义存在 config.json 的 "services" 段（列表，一项一个服务）；
#   - 保存时同时写盘 + 写进内存里的 SERVICES（立刻生效）；
#   - 管家启动时 load_custom_services() 把它们合并进 SERVICES，于是
#     状态/启停/日志/网页/开机自启/或全部启停 全部自动复用既有逻辑，零分支。
# 典型例子（本地大模型 llama.cpp）：
#   启动命令 C:\llm\start_server.bat，端口 8000，
#   日志 C:\llm\logs\server.log，进程名匹配 llama-server
#   —— 它本来就由计划任务开机拉起，管家只需「看见」并可选启停。
#
# 「仅监控（managed=False）」：只显示状态/日志/网页，不接管启停（防止和计划任务/别的守护抢进程）。

_BUILTIN_IDS = frozenset(SERVICES.keys())     # 内置 id 不允许被自定义服务占用


def _split_cmd(s: str) -> list:
    """把用户填的命令行拆成 argv：支持双引号包裹带空格的路径，其余按空白切。
    .bat/.cmd 脚本自动前置 `cmd /c`（Popen 不能直接执行批处理文件）。"""
    s = (s or "").strip()
    if not s:
        return []
    parts, buf, quote = [], [], None
    for ch in s:
        if quote:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
        elif ch in "\"'":
            quote = ch
        elif ch.isspace():
            if buf:
                parts.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    if parts and parts[0].lower().endswith((".bat", ".cmd")):
        parts = ["cmd", "/c"] + parts
    return parts


def _svc_id_ok(s: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_]{0,23}", s or ""))


def _auto_id(name: str, cmd_text: str) -> str:
    """按名称/命令推断一个合法 id；中文名推不出来就用 customN。"""
    base = re.sub(r"[^a-z0-9_]+", "_", (name or "").lower()).strip("_")
    if not base:
        first = _split_cmd(cmd_text)[:1]
        if first:
            base = re.sub(r"[^a-z0-9_]+", "_", Path(first[0]).stem.lower()).strip("_")
    if base and base[0].isdigit():
        base = "s_" + base
    base = (base or "custom")[:20]
    sid, n = base, 1
    while sid in SERVICES or sid in _BUILTIN_IDS:
        n += 1
        sid = f"{base}{n}"
    return sid


def _build_custom_entry(it: dict) -> dict:
    """把 config.json 里的一条自定义服务定义，转成与内置服务同构的 SERVICES 项。"""
    cmd = it.get("cmd") or []
    if isinstance(cmd, str):
        cmd = _split_cmd(cmd)
    names = it.get("allowed_names") or ()
    if isinstance(names, str):
        names = tuple(x.strip().lower() for x in names.replace("，", ",").split(",") if x.strip())
    if not names and cmd and cmd[0].lower() != "cmd":
        # 没填进程名就按启动命令的可执行文件推断（例：llama-server.exe → "llama-server"）。
        # ⚠️ cmd /c *.bat 推不出来（真实子进程是 bat 里起的），这种得手填。
        _base = Path(cmd[0]).name.split(".")[0].lower()
        if _base:
            names = (_base,)
    try:
        port = int(it.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    web = (it.get("web") or "").strip()
    if not web and port:
        web = f"http://127.0.0.1:{port}/"
    return dict(
        id=it["id"], name=it.get("name") or it["id"],
        desc=(it.get("desc") or "").strip(),
        cwd=(it.get("cwd") or "").strip(),
        cmd=cmd,
        env_extra={"PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
        port=port, web=web,
        allowed_names=tuple(names),
        custom=True,
        managed=bool(it.get("managed", True)),
        log_file=(it.get("log_file") or "").strip(),
        cmd_text=(it.get("cmd_text") or "").strip(),
        proc_match=(it.get("proc_match") or "").strip(),
    )


def load_custom_services():
    """启动时把 config.json 里的自定义服务合并进 SERVICES。损坏的条目跳过（不拖垮管家）。"""
    for it in (CONFIG.get("services") or []):
        try:
            sid = str(it.get("id") or "").strip().lower()
            if not _svc_id_ok(sid) or sid in _BUILTIN_IDS:
                continue
            it = dict(it, id=sid)
            SERVICES[sid] = _build_custom_entry(it)
        except Exception:
            continue


def upsert_custom_service(p: dict) -> dict:
    """新增/修改一条自定义服务：校验 → 写 config.json → 立刻写进 SERVICES（无需重启）。"""
    name = (p.get("name") or "").strip()
    if not name:
        return {"ok": False, "msg": "服务名称不能为空"}
    managed = bool(p.get("managed", True))
    cmd_text = (p.get("cmd_text") or "").strip()
    cmd = _split_cmd(cmd_text)
    if managed and not cmd:
        return {"ok": False, "msg": "启动命令不能为空（选「仅监控」才可以不填）"}
    try:
        port = int(p.get("port") or 0)
    except (TypeError, ValueError):
        return {"ok": False, "msg": "端口必须是数字"}
    if port < 0 or port > 65535:
        return {"ok": False, "msg": "端口范围 0-65535"}

    old_id = str(p.get("id") or "").strip().lower()
    is_edit = bool(old_id)
    if is_edit:
        cur = SERVICES.get(old_id)
        if not cur or not cur.get("custom"):
            return {"ok": False, "msg": "只能修改自定义服务"}
        sid = old_id
    else:
        want = str(p.get("new_id") or "").strip().lower()
        sid = want if _svc_id_ok(want) else _auto_id(name, cmd_text)
        if sid in _BUILTIN_IDS:
            return {"ok": False, "msg": f"「{sid}」是内置服务的标识，请换一个"}
        if not _svc_id_ok(sid):
            return {"ok": False, "msg": "标识只能用 24 位以内的小写字母/数字/下划线"}
        if sid in SERVICES:
            return {"ok": False, "msg": f"标识「{sid}」已被占用"}

    entry = {"id": sid, "name": name,
             "desc": (p.get("desc") or "").strip(),
             "cwd": (p.get("cwd") or "").strip(),
             "cmd_text": cmd_text, "cmd": cmd,
             "port": port,
             "web": (p.get("web") or "").strip(),
             "log_file": (p.get("log_file") or "").strip(),
             "allowed_names": (p.get("allowed_names") or "").strip(),
             "proc_match": (p.get("proc_match") or "").strip(),
             "managed": managed}
    items = [x for x in (CONFIG.get("services") or []) if x.get("id") != sid]
    items.append(entry)
    CONFIG["services"] = items
    save_config(CONFIG)
    SERVICES[sid] = _build_custom_entry(entry)     # 立刻生效
    _write_log("manager", f"自定义服务{'修改' if is_edit else '新增'}: {sid} ({name})")
    return {"ok": True, "msg": f"已保存「{name}」", "id": sid}


def delete_custom_service(sid: str) -> dict:
    """删除自定义服务定义（不动进程；运行中的先要求停止）。"""
    s = SERVICES.get(sid)
    if not s or not s.get("custom"):
        return {"ok": False, "msg": "只能删除自定义服务"}
    if svc_status(sid).get("status") != "stopped":
        return {"ok": False, "msg": "服务还在运行，请先停止再删除"}
    CONFIG["services"] = [x for x in (CONFIG.get("services") or []) if x.get("id") != sid]
    CONFIG.get("autostart", {}).pop(sid, None)
    save_config(CONFIG)
    SERVICES.pop(sid, None)
    _proc_by_svc.pop(sid, None)
    _started_at.pop(sid, None)
    _write_log("manager", f"自定义服务删除: {sid}")
    return {"ok": True, "msg": f"已删除「{s['name']}」"}

# ============================ 进程/端口工具 ============================

_proc_by_svc: dict[str, list[subprocess.Popen]] = {}
_started_at: dict[str, float] = {}
_log_fh: dict[str, object] = {}


def port_pid(port: int) -> int | None:
    """返回监听该端口的 PID（取第一个 LISTENING）。"""
    if not port:
        return None
    try:
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and c.laddr.port == port and c.pid:
                return c.pid
    except Exception:
        pass
    return None


def proc_name(pid: int | None) -> str:
    try:
        return psutil.Process(pid).name().lower()
    except Exception:
        return ""


def _match_cmdline_processes(keywords: list[str]) -> list[psutil.Process]:
    """按命令行关键字匹配进程（用于 guard.py / serve.py 这类外部启动的进程）。"""
    hits = []
    me = os.getpid()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if p.info["pid"] == me:
                continue
            cl = " ".join(p.info["cmdline"] or []).lower()
            if all(k.lower() in cl for k in keywords):
                hits.append(p)
        except Exception:
            continue
    return hits


def _kill_tree(pid: int):
    try:
        p = psutil.Process(pid)
        for ch in p.children(recursive=True):
            try:
                ch.kill()
            except Exception:
                pass
        p.kill()
    except Exception:
        pass


# ============================ 服务操作 ============================

def _open_log(svc_id: str):
    if svc_id not in _log_fh or _log_fh[svc_id].closed:
        _log_fh[svc_id] = open(LOG_DIR / f"{svc_id}.log", "ab")
    return _log_fh[svc_id]


def _write_log(svc_id: str, line: str):
    try:
        fh = _open_log(svc_id)
        fh.write(("\n==== " + time.strftime("%Y-%m-%d %H:%M:%S") + f" [服务管家] {line} ====\n").encode("utf-8"))
        fh.flush()
    except Exception:
        pass


def svc_start(svc_id: str) -> dict:
    s = SERVICES[svc_id]

    if not s.get("managed", True):
        return {"ok": False, "msg": "该服务为「仅监控」模式，管家不接管启停"}

    if svc_status(svc_id)["status"] in ("running",):
        return {"ok": True, "msg": "已在运行"}

    use_wd = bool(s.get("cmd_watchdog")) and watchdog_enabled(svc_id)
    cmd = s["cmd_watchdog"] if use_wd else s["cmd"]
    if not cmd:
        return {"ok": False, "msg": "该服务没有配置启动命令"}

    env = dict(os.environ)
    env.update(s.get("env_extra", {}))
    env.setdefault("PYTHONIOENCODING", "utf-8")
    cwd = s.get("cwd") or None       # 自定义服务可以不填工作目录（= 继承管家进程的 cwd）
    try:
        fh = _open_log(svc_id)
        p = subprocess.Popen(
            cmd, cwd=cwd, env=env,
            stdout=fh, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        procs = [p]
        if s.get("cmd2"):
            fh2 = _open_log(svc_id + "_guard")
            p2 = subprocess.Popen(
                s["cmd2"], cwd=cwd, env=env,
                stdout=fh2, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            procs.append(p2)
        _proc_by_svc[svc_id] = procs
        _started_at[svc_id] = time.time()
        _write_log(svc_id, "启动" + ("(watchdog 守护)" if use_wd else "") + ": " + " ".join(cmd))
        return {"ok": True, "msg": "已启动"}
    except Exception as e:
        _write_log(svc_id, "启动失败: " + repr(e))
        return {"ok": False, "msg": f"启动失败: {e}"}


def svc_stop(svc_id: str) -> dict:
    s = SERVICES[svc_id]

    if not s.get("managed", True):
        return {"ok": False, "msg": "该服务为「仅监控」模式，管家不接管启停"}

    stopped = []
    # 1) 自己管理的进程
    for p in _proc_by_svc.get(svc_id, []):
        try:
            if p.poll() is None:
                _kill_tree(p.pid)
                stopped.append(p.pid)
        except Exception:
            pass
    _proc_by_svc.pop(svc_id, None)

    # 2) 外部启动: 按端口 PID
    pid = port_pid(s["port"])
    if pid and proc_name(pid).split(".")[0] in s["allowed_names"]:
        _kill_tree(pid)
        stopped.append(pid)

    # 3) engine 特殊: watchdog 模式下先杀守护 powershell, 否则它 10 秒后会把引擎重新拉起
    if svc_id == "engine":
        for p in _match_cmdline_processes(["watchdog_services.ps1"]):
            try:
                _kill_tree(p.info["pid"])
                stopped.append(p.info["pid"])
            except Exception:
                pass

    # 4) acm 特殊: 按命令行匹配 guard.py / serve.py (外部 pythonw 启动的)
    if svc_id == "acm":
        for kw in (["guard.py"], ["serve.py"]):
            for p in _match_cmdline_processes(kw):
                try:
                    _kill_tree(p.info["pid"])
                    stopped.append(p.info["pid"])
                except Exception:
                    pass

    _write_log(svc_id, "停止: pid=" + (",".join(map(str, stopped)) if stopped else "无"))
    time.sleep(0.4)
    st = svc_status(svc_id)["status"]
    return {"ok": True, "msg": "已停止" if st != "running" else "仍有进程在监听, 请检查"}


def svc_status(svc_id: str) -> dict:
    s = SERVICES[svc_id]
    out = {"id": svc_id, "name": s["name"], "desc": s["desc"],
           "port": s["port"], "web": s["web"], "autostart": autostart_enabled(svc_id),
           "has_watchdog": bool(s.get("cmd_watchdog")),
           "watchdog": watchdog_enabled(svc_id) if s.get("cmd_watchdog") else False,
           # 自定义服务（面板可增删改）与「仅监控」标记；内置服务 custom=False
           "custom": bool(s.get("custom")),
           "managed": bool(s.get("managed", True)),
           # 编辑表单回填用：原始命令行 / 工作目录 / 进程名 / 命令行关键字 / 日志文件
           "cmd_text": s.get("cmd_text") or "",
           "cwd": s.get("cwd") or "",
           "allowed_names": ",".join(s.get("allowed_names") or ()),
           "proc_match": s.get("proc_match") or "",
           "log_file": s.get("log_file") or ""}

    # 自己的进程还活着?
    own = [p for p in _proc_by_svc.get(svc_id, []) if p.poll() is None]
    pid = port_pid(s["port"])
    if not pid and not own and s.get("proc_match"):
        # 无端口的常驻进程（例：只在托盘里跑的东西）靠命令行关键字判活
        hits = _match_cmdline_processes([s["proc_match"]])
        if hits:
            pid = hits[0].info["pid"]
    if pid or own:
        out["status"] = "running"
        out["pid"] = pid or own[0].pid
        out["uptime"] = int(time.time() - _started_at[svc_id]) if svc_id in _started_at else None
        # 外部启动且自己没起过 → 标记
        if not own:
            out["status"] = "running_ext"
        return out

    out["status"] = "stopped"
    out["pid"] = None
    out["uptime"] = None
    return out


# ============================ 壁纸模式（把面板贴到桌面层） ============================
# 机制：把面板窗口 SetParent 到 Progman（桌面窗口），并置于 SHELLDLL_DefView（图标层）之上。
#       于是它就是「桌面背景」：最小化所有窗口 / Win+D 露出来的就是它，鼠标点击原生可用，
#       普通窗口永远在它之上，不占任务栏、不进 Alt+Tab。
#
# 踩坑（实测，别改回去）：
#   1. 壁纸窗口必须【可见创建】（hidden=False）。隐藏创建的窗口里 Chromium 把页面判为不可见
#      （document.visibilityState=hidden），WebView2 直接不绘制 → 表现是"贴上了但桌面空白"。
#      实测对照：hidden=True 恒 hidden；hidden=False 恒 visible。
#   2. 覆盖范围取【单块屏】的矩形（默认主屏，`_panel_rect()`），不要取 Progman/整个虚拟桌面 ——
#      跨屏（如双 1920 拼成 3840 宽）会让面板里的内嵌网页与卡片版式明显错乱（用户 2026-11-03 明确要求不跨屏）。
#      取屏矩形也不能用裸 GetSystemMetrics：进程 DPI 上下文与 Progman 不一致时会算错虚拟桌面尺寸，
#      所以统一走 GetMonitorInfoW（PMv2 下与 Progman 同坐标系）。
#   3. 退出壁纸模式 = 从 Progman 摘出（SetParent None）+ 隐藏；再次开启 = 显示 + 重贴，
#      实测隐藏→显示→重贴后渲染正常（visibilityState 仍是 visible）。
#   4. SetParent 后子窗口 z 序用 SetWindowPos(HWND_TOP=0) 顶到 DefView 之上，并在自检里
#      用 RealChildWindowFromPoint 验证"桌面该点最上层是我"，explorer 重启/分辨率变化由守护线程纠正。

WP_TITLE = "服务管家·桌面壁纸"
WP_FLAG = "wm=1"

_wp_window = None
_wp_hwnd = None
_wp_lock = threading.RLock()
_w32 = None

WL_STYLE, WL_EXSTYLE = -16, -20
WS_CHILD, WS_POPUP, WS_CAPTION, WS_THICKFRAME = 0x40000000, 0x80000000, 0x00C00000, 0x00040000
WS_MINIMIZEBOX, WS_MAXIMIZEBOX, WS_SYSMENU = 0x00020000, 0x00010000, 0x00080000
WS_EX_TOOLWINDOW = 0x00000080
SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0010, 0x0040
HWND_TOP = 0


def _wp_log(msg: str):
    try:
        with open(LOG_DIR / "wallpaper.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def _init_w32():
    """声明 Win32 签名（64 位下不声明会把 HWND 截断成 32 位）。
    ⚠️ 每一项都单独 try：某个符号写错/这个 DLL 没有（例如 GetTickCount 在 kernel32 而不是
       user32）时只跳过它，不能把整张表带崩 —— 之前写错一个符号导致 _init_w32 直接抛异常，
       壁纸自检和 /api/status 全挂（2026-11-03 踩过）。"""
    global _w32
    if _w32 is not None:
        return _w32
    u = ctypes.windll.user32

    def _decl(name, argtypes, restype):
        try:
            fn = getattr(u, name)
            fn.argtypes = argtypes
            fn.restype = restype
        except Exception as e:
            _wp_log(f"Win32 签名声明失败 {name}: {e!r}")

    _decl("SetParent", [wintypes.HWND, wintypes.HWND], wintypes.HWND)
    _decl("GetParent", [wintypes.HWND], wintypes.HWND)
    _decl("GetWindowLongW", [wintypes.HWND, ctypes.c_int], ctypes.c_long)
    _decl("SetWindowLongW", [wintypes.HWND, ctypes.c_int, ctypes.c_long], ctypes.c_long)
    _decl("SetWindowPos", [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                           ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL)
    _decl("ShowWindow", [wintypes.HWND, ctypes.c_int], wintypes.BOOL)
    _decl("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)], wintypes.BOOL)
    _decl("FindWindowW", [wintypes.LPCWSTR, wintypes.LPCWSTR], wintypes.HWND)
    _decl("IsWindow", [wintypes.HWND], wintypes.BOOL)
    _decl("IsWindowVisible", [wintypes.HWND], wintypes.BOOL)
    _decl("RealChildWindowFromPoint", [wintypes.HWND, wintypes.POINT], wintypes.HWND)
    _decl("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD)
    _decl("EnumWindows", [ctypes.c_void_p, wintypes.LPARAM], wintypes.BOOL)
    _decl("MonitorFromPoint", [wintypes.POINT, wintypes.DWORD], wintypes.HANDLE)
    _decl("GetMonitorInfoW", [wintypes.HANDLE, ctypes.c_void_p], wintypes.BOOL)
    _decl("EnumDisplayMonitors", [wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p, wintypes.LPARAM], wintypes.BOOL)
    _decl("GetCursorPos", [ctypes.POINTER(wintypes.POINT)], wintypes.BOOL)
    _decl("WindowFromPoint", [wintypes.POINT], wintypes.HWND)
    _decl("GetAsyncKeyState", [ctypes.c_int], ctypes.c_short)
    _w32 = u
    return u


def find_own_hwnd(title_kw: str):
    """按标题找本进程的窗口（EnumWindows 只列顶层窗口，子窗口不会命中）。"""
    u = _init_w32()
    hits = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(h, _lp):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value == os.getpid():
            buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(h, buf, 256)
            if title_kw in buf.value:
                hits.append(h)
        return True

    u.EnumWindows(_cb, 0)
    return hits[0] if hits else None


def _progman():
    return _init_w32().FindWindowW("Progman", None)


def _monitor_rects():
    """枚举所有显示器：[(x, y, w, h, 是否主屏), ...]（物理像素，PMv2 下与 Progman 一致）。"""
    u = _init_w32()
    out = []

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, wintypes.HDC,
                        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    def _cb(hmon, _hdc, _lprc, _lp):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            out.append((r.left, r.top, r.right - r.left, r.bottom - r.top,
                        bool(mi.dwFlags & 1)))   # 1 = MONITORINFOF_PRIMARY
        return True

    try:
        u.EnumDisplayMonitors(None, None, _cb, 0)
    except Exception as e:
        _wp_log("枚举显示器失败: " + repr(e))
    return out


def wallpaper_monitor_index() -> int:
    """当前生效的显示器序号（0 起，按系统枚举顺序）。未设置时 = 主屏。"""
    want = CONFIG.get("wallpaper", {}).get("monitor", "primary")
    mons = _monitor_rects()
    if isinstance(want, int) and mons:
        return max(0, min(int(want), len(mons) - 1))
    for i, m in enumerate(mons):
        if m[4]:
            return i
    return 0


def monitors_info() -> list:
    """给前端下拉框用：每块屏的序号/尺寸/是否主屏。"""
    out = []
    for i, (x, y, w, h, prim) in enumerate(_monitor_rects()):
        out.append({"i": i, "x": x, "y": y, "w": w, "h": h, "primary": prim,
                    "label": f"{w}×{h}" + ("（主屏）" if prim else "")})
    return out


def set_wallpaper_monitor(idx: int):
    CONFIG.setdefault("wallpaper", {})["monitor"] = int(idx)
    save_config(CONFIG)


def _panel_rect():
    """★ 面板只铺【一个屏幕】，不跨屏 —— 跨屏（3840 宽）会让面板里的内嵌网页/卡片版式错乱。
    铺在哪块屏由 `wallpaper.monitor` 决定（用户在面板右上角下拉框里选），未选时回落主屏。
    桌面（Progman）本身仍是整个虚拟桌面，我们只做它的一块 1920×1080 子窗口。"""
    mons = _monitor_rects()
    if mons:
        idx = max(0, min(wallpaper_monitor_index(), len(mons) - 1))
        return mons[idx][:4]
    u = _init_w32()
    return (0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))


def _rect_of(hwnd):
    r = wintypes.RECT()
    _init_w32().GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def _wp_verify(hwnd) -> bool:
    """自检：父窗口是 Progman、可见、尺寸吻合、且面板中心点最上层就是自己（=鼠标能点到）。"""
    u = _init_w32()
    try:
        if not u.IsWindow(hwnd) or u.GetParent(hwnd) != _progman():
            return False
        if not u.IsWindowVisible(hwnd):
            return False
        if _rect_of(hwnd) != _panel_rect():
            return False
        rx, ry, rw, rh = _panel_rect()
        top = u.RealChildWindowFromPoint(_progman(), wintypes.POINT(rx + rw // 2, ry + rh // 2))
        return top == hwnd
    except Exception as e:
        _wp_log("自检异常: " + repr(e))
        return False


def _wp_form():
    """壁纸窗口背后的 WinForms Form 实例（pywebview 按 window.uid 注册在 BrowserView.instances）。"""
    if _wp_window is None:
        return None
    try:
        from webview.platforms import winforms as _wf
        return _wf.BrowserView.instances.get(getattr(_wp_window, "uid", None))
    except Exception:
        return None


def _wp_disable_autoscale() -> bool:
    """★ 缩放变化后桌面出问题的根因之一：pywebview 的 Form 设了
    AutoScaleDimensions=(96,96) + AutoScaleMode=Dpi（winforms.py L202-203）。
    缩放一变，WinForms 会按 DPI 比例自己重算窗体尺寸，直接覆盖我们 SetWindowPos
    出来的「铺满桌面」尺寸。把它改成 None，窗体尺寸就只由本程序控制。
    ⚠️ WinForms 控件属性必须回 GUI 线程设，否则抛 Cross-thread 异常（pywebview 自己也是
       用 InvokeRequired/Invoke 这一套）。"""
    f = _wp_form()
    if f is None:
        return False
    try:
        from System.Windows.Forms import AutoScaleMode
        # ⚠️ AutoScaleMode.None 的成员名是 Python 关键字，不能写 .None，必须 getattr
        mode = getattr(AutoScaleMode, "None")
    except Exception:
        mode = 0   # AutoScaleMode.None

    def _apply():
        try:
            f.AutoScaleMode = mode
        except Exception:
            pass

    try:
        from System import Func, Type
        if getattr(f, "InvokeRequired", False):
            f.Invoke(Func[Type](_apply))
        else:
            _apply()
        return getattr(f, "AutoScaleMode", None) == mode
    except Exception as e:
        _wp_log("关闭 WinForms 自动缩放失败: " + repr(e))
        return False


def _wp_apply_post_park():
    """贴层后必须做的收尾：关掉 WinForms 自动缩放（窗口可能刚注册，重试几次）。"""
    for _ in range(20):
        if _wp_disable_autoscale():
            _wp_log("已关闭壁纸窗口的 WinForms 自动缩放（DPI 变化不会再改它的尺寸）")
            return True
        time.sleep(0.1)
    _wp_log("未能关闭自动缩放（窗口未注册？），依靠守护线程重贴兜底")
    return False


_wp_repark = threading.Event()


def _wp_repark_now(*_a):
    """显示配置变了（分辨率/缩放改动、explorer 重启）→ 叫醒守护线程立刻重贴，不用等下一个周期。"""
    _wp_repark.set()


# ---------- 空闲判定（真正决定"多久没操作就锁"的地方） ----------
# ⚠️ 不能只靠页面里的 mousemove：面板里的「网页」标签页是**跨域 iframe**（端口与面板不同），
#    里面的鼠标/滚轮/键盘事件不会冒泡到面板页，于是在网页里操作时面板仍以为"没人动"，
#    10 秒到点照锁（用户 2026-11-03 报的就是这个）。
#    改为由宿主每秒读一次【系统级最后输入时间】（任何窗口的鼠标/键盘都算），够 10 秒才锁。
# 判"在不在操作面板"必须只看【面板本身】。两种错误做法都踩过：
#   × 只看系统级输入空闲 —— 用户明确否掉："我就是怕操作其他界面误点"，
#     他在别的窗口动鼠标键盘时面板必须照样锁，不能因此续命。
#   × 只看页面里的 mousemove —— 面板「网页」标签页是跨域 iframe（端口与面板不同），
#     里面的鼠标事件不冒泡到面板页，会在网页里操作时误锁。
# 正解：轮询光标是否【正压在面板上】（WindowFromPoint 祖先链确认没被别的窗口盖住）+ 有动作。
ACT_POLL_S = 0.4
_wp_idle_err_logged = False


def _wp_cursor_over_panel() -> bool:
    """光标是否正压在【壁纸面板】上（别的窗口盖在上面时返回 False）。"""
    u = _init_w32()
    hwnd = _wp_hwnd or find_own_hwnd(WP_TITLE)
    if not hwnd or not u.IsWindow(hwnd):
        return False
    pt = wintypes.POINT()
    if not u.GetCursorPos(ctypes.byref(pt)):
        return False
    x, y, w, h = _rect_of(hwnd)
    if not (x <= pt.x < x + w and y <= pt.y < y + h):
        return False
    # 光标下最上层是谁：沿祖先链找面板；中途碰到别的进程窗口 = 面板被盖住 = 不算在操作面板
    pid = wintypes.DWORD()
    h2 = u.WindowFromPoint(pt)
    for _ in range(16):
        if not h2:
            return False
        if h2 == hwnd:
            return True
        u.GetWindowThreadProcessId(h2, ctypes.byref(pid))
        if pid.value != os.getpid():
            return False
        h2 = u.GetParent(h2)
    return False


def _wp_button_down() -> bool:
    """左/右/中键是否有按下（GetAsyncKeyState 最高位=按下）。"""
    u = _init_w32()
    for vk in (0x01, 0x02, 0x04):
        try:
            if u.GetAsyncKeyState(vk) & 0x8000:
                return True
        except Exception:
            pass
    return False


def _wp_activity_watch():
    """只在【光标压在面板上】且光标有移动/鼠标键按下时，给页面续命 10 秒计时。
    在别的窗口里操作一律不算 —— 这样"在别处干活时它自己锁上，避免误点"（用户要求）。"""
    _wp_log("面板活动监听线程已启动（光标是否压在面板上，每 0.4 秒一次）")
    last = None
    while True:
        time.sleep(ACT_POLL_S)
        try:
            if not wallpaper_enabled() or _wp_window is None:
                last = None
                continue
            u = _init_w32()
            pt = wintypes.POINT()
            if not u.GetCursorPos(ctypes.byref(pt)):
                continue
            cur = (pt.x, pt.y)
            moved = last is not None and cur != last
            last = cur
            if not moved and not _wp_button_down():
                continue
            if _wp_cursor_over_panel():
                _wp_window.evaluate_js("window.__svcAct&&window.__svcAct()")
        except Exception as e:
            if not _wp_idle_err_logged:
                _wp_idle_err_logged = True
                _wp_log("面板活动监听异常: " + repr(e))


def _wp_hook_display_events():
    """订阅 .NET 的显示设置变更事件，让缩放/分辨率一改就立刻修正（而不是最多等 5 秒）。
    `Microsoft.Win32.SystemEvents` 要等 pywebview 把 winforms 后端加载起来（clr 初始化）后才
    导入得到，所以这里反复重试真正的 import（本函数由独立守护线程调用，不会拖慢贴层）。"""
    last = None
    for _ in range(200):                      # 最多重试 20 秒
        try:
            from Microsoft.Win32 import SystemEvents
            SystemEvents.DisplaySettingsChanged += _wp_repark_now
            SystemEvents.UserPreferenceChanged += _wp_repark_now
            _wp_log("已订阅显示设置变更事件（DisplaySettingsChanged / UserPreferenceChanged）")
            return True
        except Exception as e:
            last = e
            time.sleep(0.1)
    _wp_log("订阅显示变更事件失败（不影响功能，仅恢复慢一点）: " + repr(last))
    return False


def _wp_park(hwnd):
    """贴层：转成 Progman 子窗口 + 顶到图标层之上 + 铺满桌面。"""
    u = _init_w32()
    st = u.GetWindowLongW(hwnd, WL_STYLE)
    u.SetWindowLongW(hwnd, WL_STYLE,
                     (st & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX |
                             WS_MAXIMIZEBOX | WS_SYSMENU)) | WS_CHILD)
    u.SetWindowLongW(hwnd, WL_EXSTYLE, u.GetWindowLongW(hwnd, WL_EXSTYLE) | WS_EX_TOOLWINDOW)
    time.sleep(0.2)
    u.SetParent(hwnd, _progman())
    rx, ry, rw, rh = _panel_rect()
    u.SetWindowPos(hwnd, ctypes.c_void_p(HWND_TOP), rx, ry, rw, rh,
                   SWP_NOACTIVATE | SWP_SHOWWINDOW)
    u.ShowWindow(hwnd, 5)   # SW_SHOW


def wallpaper_on() -> dict:
    global _wp_window, _wp_hwnd
    with _wp_lock:
        u = _init_w32()
        try:
            if _wp_window is None:
                import webview
                # 小尺寸可见创建 → 贴层后立刻铺满，缩短闪一下的时间
                _wp_window = webview.create_window(
                    WP_TITLE, f"http://127.0.0.1:{PANEL_PORT}/?{WP_FLAG}",
                    x=0, y=0, width=320, height=220, frameless=True,
                    easy_drag=False, resizable=False)   # ⚠️ 必须可见创建，见本节踩坑 1
                _wp_log("壁纸窗口已创建（可见）")
            hwnd = _wp_hwnd or find_own_hwnd(WP_TITLE)
            for _ in range(60):
                if hwnd:
                    break
                time.sleep(0.1)
                hwnd = find_own_hwnd(WP_TITLE)
            if not hwnd:
                return {"ok": False, "msg": "壁纸窗口未出现"}
            _wp_hwnd = hwnd
            _wp_park(hwnd)
            _wp_apply_post_park()
            time.sleep(0.3)
            ok = _wp_verify(hwnd)
            _wp_log(f"贴层{'成功' if ok else '自检未通过'} hwnd={hex(hwnd)} rect={_rect_of(hwnd)} 主屏={_panel_rect()}")
            return {"ok": ok, "msg": "已铺到桌面（壁纸模式开）" if ok else "已贴层但自检未通过，见 logs/wallpaper.log"}
        except Exception as e:
            _wp_log("贴层异常: " + repr(e))
            return {"ok": False, "msg": f"贴层失败: {e}"}


def wallpaper_off() -> dict:
    global _wp_hwnd
    with _wp_lock:
        u = _init_w32()
        hwnd = _wp_hwnd or find_own_hwnd(WP_TITLE)
        if not hwnd:
            return {"ok": True, "msg": "壁纸模式已关"}
        try:
            u.SetParent(hwnd, None)
            st = u.GetWindowLongW(hwnd, WL_STYLE)
            u.SetWindowLongW(hwnd, WL_STYLE, (st & ~WS_CHILD) | WS_POPUP)
            u.SetWindowLongW(hwnd, WL_EXSTYLE, u.GetWindowLongW(hwnd, WL_EXSTYLE) & ~WS_EX_TOOLWINDOW)
            u.ShowWindow(hwnd, 0)   # SW_HIDE
            _wp_log(f"已收回桌面 hwnd={hex(hwnd)}")
            return {"ok": True, "msg": "已收回桌面（壁纸模式关）"}
        except Exception as e:
            _wp_log("收回异常: " + repr(e))
            return {"ok": False, "msg": f"收回失败: {e}"}


def wallpaper_apply(enabled: bool) -> dict:
    set_wallpaper_enabled(enabled)
    return wallpaper_on() if enabled else wallpaper_off()


# ---- 外链页：独立顶层窗口 ----
# 顶层窗口 = 第一方上下文 → 会话 Cookie / 飞书 OAuth 才能正常走完。
# 跨域 iframe 里登不进去（第三方 Cookie 被拦 + OAuth 不允许 iframe 跳转），所以 embed=False 的外链走这里。
_ext_windows: dict = {}


def open_external_window(site_id: str) -> dict:
    site = next((s for s in EXTERNAL_SITES if s.get("id") == site_id), None)
    if not site:
        return {"ok": False, "msg": f"未知外链页: {site_id}"}
    with _wp_lock:   # 与壁纸窗口创建共用一把锁，避免并发 create_window
        try:
            w = _ext_windows.get(site_id)
            if w is not None:
                try:
                    w.show()
                    w.restore()
                except Exception:
                    pass
                return {"ok": True, "msg": f"已切到「{site['name']}」窗口"}
            import webview
            title = (f"⚠ 生产环境 · {site['name']}" if site.get("prod") else site["name"])
            w = webview.create_window(title, site["url"],
                                      width=1440, height=920, min_size=(900, 600))
            _ext_windows[site_id] = w
            _wp_log(f"已打开外链独立窗口 {site_id} prod={bool(site.get('prod'))} url={site['url']}")
            return {"ok": True, "msg": f"已打开「{site['name']}」独立窗口（登录一次即可）"}
        except Exception as e:
            _wp_log("打开外链窗口失败: " + repr(e))
            return {"ok": False, "msg": f"打开失败: {e}"}



def wallpaper_switch_monitor(idx: int) -> dict:
    """换屏幕：存配置；壁纸模式开着的话立刻重贴到新屏。"""
    mons = _monitor_rects()
    if mons:
        idx = max(0, min(int(idx), len(mons) - 1))
    set_wallpaper_monitor(idx)
    if wallpaper_enabled():
        return wallpaper_on()
    return {"ok": True, "msg": f"已选第 {idx + 1} 块屏（壁纸模式未开，未移动）"}


def _wp_watchdog():
    """自检并自愈：窗口在不在、父窗口还是不是 Progman（explorer 重启会脱层）、
    尺寸对不对（分辨率/多屏/缩放变化）、z 序还在图标层之上吗、页面有没有被 Chromium 判为不可见。
    等待用 _wp_repark 事件：显示设置一变（SystemEvents 回调）立刻醒来重贴，否则最多 5 秒一轮。"""
    global _wp_hwnd
    tick = 0
    while True:
        repark = _wp_repark.wait(5)     # 显示配置变了会被 set() → 立刻醒
        if repark:
            _wp_repark.clear()
            _wp_log("收到显示设置变更事件，立刻重贴")
        if not wallpaper_enabled():
            continue
        tick += 1
        try:
            u = _init_w32()
            with _wp_lock:
                hwnd = _wp_hwnd or find_own_hwnd(WP_TITLE)
                if not hwnd or not u.IsWindow(hwnd):
                    _wp_log("自检: 壁纸窗口不在了，重新贴层")
                    _wp_hwnd = None
                    wallpaper_on()
                    continue
                _wp_hwnd = hwnd
                bad = (u.GetParent(hwnd) != _progman() or not u.IsWindowVisible(hwnd)
                       or _rect_of(hwnd) != _panel_rect() or not _wp_verify(hwnd))
                if bad or repark:
                    _wp_log(f"自检: 贴层状态异常，重新贴层 (事件触发={repark})")
                    _wp_park(hwnd)
                    _wp_apply_post_park()
            # 每 30 秒问一次页面：Chromium 若判为不可见会停止绘制，用隐藏/显示推它一把
            if tick % 6 == 0 and _wp_window is not None:
                try:
                    vis = _wp_window.evaluate_js("document.visibilityState")
                    if vis and vis != "visible":
                        _wp_log(f"自检: 页面 visibilityState={vis}，强制重显")
                        u.ShowWindow(hwnd, 0)
                        time.sleep(0.3)
                        u.ShowWindow(hwnd, 5)
                except Exception:
                    pass
        except Exception as e:
            _wp_log("自检异常: " + repr(e))


# ============================ HTTP 服务 ============================

PANEL_FILE = HERE / "panel.html"


def panel_ver() -> str:
    """面板文件版本 = mtime+size；前端轮询比对，变化即自动 reload（改样式无需手动刷新）。"""
    try:
        st = PANEL_FILE.stat()
        return f"{int(st.st_mtime)}-{st.st_size}"
    except Exception:
        return "0-0"

MIME = {".html": "text/html", ".js": "text/javascript", ".css": "text/css",
        ".png": "image/png", ".svg": "image/svg+xml", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):   # 静默
        pass

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            body = PANEL_FILE.read_bytes()
            self._send(200, body, "text/html; charset=utf-8")
        elif path == "/api/status":
            data = {"services": [svc_status(k) for k in SERVICES], "now": time.strftime("%H:%M:%S"),
                    "ver": panel_ver(), "wallpaper": {"enabled": wallpaper_enabled()},
                    "monitors": monitors_info(), "monitor": wallpaper_monitor_index(),
                    "external": EXTERNAL_SITES}
            self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/log":
            qs = dict(p.split("=", 1) for p in self.path.split("?")[1].split("&") if "=" in p)
            svc = qs.get("id", "")
            try:
                seek = int(qs.get("seek", "0"))
            except ValueError:
                seek = 0
            if SERVICES.get(svc, {}).get("log_file"):
                # 自定义服务可以指向任意日志文件（例：llama-server 的 server.log）
                f = Path(SERVICES[svc]["log_file"])
            else:
                f = LOG_DIR / f"{svc}.log"
            try:
                size = f.stat().st_size
                seek = min(seek, size)
                with open(f, "rb") as fh:
                    fh.seek(seek)
                    raw = fh.read(200_000)
                    nxt = fh.tell()
                chunk = raw.decode("utf-8", "replace")
                self._send(200, json.dumps({"size": size, "next": nxt, "text": chunk}, ensure_ascii=False).encode("utf-8"))
            except FileNotFoundError:
                self._send(200, json.dumps({"size": 0, "next": 0, "text": "(暂无日志)"}, ensure_ascii=False).encode("utf-8"))
            except Exception as e:
                self._send(500, json.dumps({"error": repr(e)}).encode("utf-8"))
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self):
        path = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            payload = {}
        if path in ("/api/start", "/api/stop", "/api/restart"):
            svc = payload.get("id", "")
            if svc not in SERVICES:
                self._send(400, b'{"ok":false,"msg":"unknown service"}')
                return
            if path == "/api/restart":
                svc_stop(svc)
                time.sleep(1.0)
                res = svc_start(svc)
            elif path == "/api/start":
                res = svc_start(svc)
            else:
                res = svc_stop(svc)
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/config":
            key = payload.get("id", "")
            if key in SERVICES:
                CONFIG.setdefault("autostart", {})[key] = bool(payload.get("autostart"))
                save_config(CONFIG)
            self._send(200, b'{"ok":true}')
        elif path == "/api/watchdog":
            key = payload.get("id", "")
            if key in SERVICES and SERVICES[key].get("cmd_watchdog"):
                CONFIG.setdefault("watchdog", {})[key] = bool(payload.get("watchdog"))
                save_config(CONFIG)
            self._send(200, b'{"ok":true}')
        elif path == "/api/wallpaper":
            if "monitor" in payload:
                res = wallpaper_switch_monitor(int(payload.get("monitor") or 0))
            else:
                res = wallpaper_apply(bool(payload.get("enabled")))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/open_ext":
            res = open_external_window(str(payload.get("id") or ""))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/service/save":
            res = upsert_custom_service(payload)
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/service/delete":
            res = delete_custom_service(str(payload.get("id") or ""))
            self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"))
        elif path == "/api/all":
            action = payload.get("action", "")
            results = {}
            for k in SERVICES:
                if action == "start":
                    results[k] = svc_start(k)["ok"]
                elif action == "stop":
                    results[k] = svc_stop(k)["ok"]
            self._send(200, json.dumps({"ok": True, "results": results}).encode("utf-8"))
        else:
            self._send(404, b'{"error":"not found"}')


def start_prod_proxies():
    """给 proxy=True 的外链页起本机反代并写入 web_url（内嵌地址）。
    目的：把跨站内嵌变【同站】，否则 SameSite=lax 的登录 Cookie 收发不了。"""
    for s in EXTERNAL_SITES:
        if not s.get("proxy"):
            continue
        want = int(s.get("proxy_port") or 0)
        port = None
        for p in ([want, 0] if want else [0]):
            try:
                port = prod_proxy.start(s["url"], p, log=_wp_log)
                break
            except OSError as e:
                _wp_log(f"外链 {s['id']} 反代端口 {p} 占用/失败: {e!r}，改挑空闲端口")
            except Exception as e:
                _wp_log(f"外链 {s['id']} 反代启动失败: {e!r}")
                break
        if port:
            s["web_url"] = f"http://127.0.0.1:{port}/"


def start_server():
    httpd = ThreadingHTTPServer(("127.0.0.1", PANEL_PORT), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    start_prod_proxies()


# ============================ 开机自启拉起 ============================

def boot_autostart():
    time.sleep(25)
    for k, s in SERVICES.items():
        if not autostart_enabled(k):
            continue
        st = svc_status(k)
        if st["status"] == "running":
            continue
        svc_start(k)
        time.sleep(2)


# ============================ 托盘 + 窗口 ============================

def build_icon(size=64):
    """服务管家图标（托盘 + 任务栏共用一套绘制）：三根紫柱。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    k = size / 64.0
    def r(x0, y0, x1, y1, c):
        d.rectangle([x0 * k, y0 * k, x1 * k, y1 * k], fill=c)
    r(14, 34, 24, 50, (124, 58, 237, 255))
    r(27, 24, 37, 50, (168, 118, 255, 255))
    r(40, 14, 50, 50, (214, 184, 255, 255))
    return img


ICO_FILE = HERE / "icon.ico"


def ensure_ico() -> Path:
    """生成多尺寸 icon.ico（供任务栏/资源管理器使用），与托盘同图。"""
    try:
        if ICO_FILE.exists() and ICO_FILE.stat().st_size > 0:
            return ICO_FILE
        build_icon(256).save(ICO_FILE, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                                              (128, 128), (256, 256)])
    except Exception:
        pass
    return ICO_FILE


def apply_window_icon():
    """把任务栏图标换成 icon.ico：等窗口出现后发 WM_SETICON（pywebview 不提供 icon 参数）。"""
    import ctypes
    from ctypes import wintypes
    ico = ensure_ico()
    if not ico.exists():
        return
    u = ctypes.windll.user32
    WM_SETICON, IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x0080, 1, 0x10, 0x40
    # ⚠️ 64 位下必须显式声明签名，否则 HWND/HICON 会被截断成 32 位，SendMessage 打到别处
    u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.SendMessageW.restype = ctypes.c_ssize_t
    u.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                             ctypes.c_int, ctypes.c_int, wintypes.UINT]
    u.LoadImageW.restype = wintypes.HANDLE
    hicon = u.LoadImageW(None, str(ico), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    if not hicon:
        return

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lp):
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == os.getpid():
            buf = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(hwnd, buf, 256)
            if "服务管家" in buf.value:
                _cb.hits.append(hwnd)
        return True

    _cb.hits = []
    try:
        for _ in range(80):
            _cb.hits.clear()
            u.EnumWindows(_cb, 0)
            if _cb.hits:
                break
            time.sleep(0.5)
        for h in _cb.hits:
            u.SendMessageW(h, WM_SETICON, 1, hicon)   # ICON_BIG  → 任务栏/Alt+Tab
            u.SendMessageW(h, WM_SETICON, 0, hicon)   # ICON_SMALL → 标题栏
            # 类图标兜底：任务栏按钮/任务视图在部分情况下读类图标
            u.SetClassLongPtrW(h, -14, hicon)         # GCLP_HICON
            u.SetClassLongPtrW(h, -34, hicon)         # GCLP_HICONSM
        with open(LOG_DIR / "manager_icon.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S") + f" hicon={hicon} hits={len(_cb.hits)} "
                    f"hwnds={[hex(x) for x in _cb.hits]}\n")
    except Exception:
        import traceback
        try:
            with open(LOG_DIR / "manager_icon.log", "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + traceback.format_exc() + "\n")
        except Exception:
            pass


def make_tray():
    import pystray

    menu = pystray.Menu(
        pystray.MenuItem("打开面板", on_tray_open, default=True),
        pystray.MenuItem("刷新面板", on_tray_reload),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("壁纸模式（铺满桌面）", on_tray_wallpaper,
                         checked=lambda item: wallpaper_enabled()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("启动全部服务", lambda: [svc_start(k) for k in SERVICES]),
        pystray.MenuItem("停止全部服务", lambda: [svc_stop(k) for k in SERVICES]),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", on_tray_quit),
    )
    icon = pystray.Icon("svc_tray", build_icon(64), "服务管家", menu)
    threading.Thread(target=icon.run, daemon=True).start()
    return icon


_tray_icon = None
_window = None


def on_tray_open(icon=None, item=None):
    global _window
    try:
        if _window is not None:
            _window.show()
            return
    except Exception:
        pass
    webbrowser.open(f"http://127.0.0.1:{PANEL_PORT}/")


def on_tray_reload(icon=None, item=None):
    """强制重载面板页面（改了 panel.html / 卡住时用）。"""
    try:
        if _window is not None:
            _window.evaluate_js("location.reload(true)")
    except Exception:
        pass


def on_tray_wallpaper(icon=None, item=None):
    """托盘开关壁纸模式；贴层/收回要在后台线程做（创建窗口会阻塞几百毫秒）。"""
    def _run():
        res = wallpaper_apply(not wallpaper_enabled())
        try:
            if icon is not None:
                icon.update_menu()
        except Exception:
            pass
        _write_log("manager", "壁纸模式 " + res.get("msg", ""))

    threading.Thread(target=_run, daemon=True).start()


def on_tray_quit(icon=None, item=None):
    # 退出管家不等于停服务 —— 托管进程保持运行
    try:
        _tray_icon.stop()
    except Exception:
        pass
    os._exit(0)


def set_appid():
    """独立 AppUserModelID：任务栏不与其它 pythonw 窗口混编组，图标按本进程窗口取。"""
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Alex.svcTray")
    except Exception:
        pass


def make_window(boot=False):
    import webview
    global _window
    _window = webview.create_window(
        "服务管家", f"http://127.0.0.1:{PANEL_PORT}/",
        width=1180, height=820, min_size=(960, 640),
        hidden=True,   # 恒先隐藏：打好图标再显示, 否则任务栏会缓存 pythonw 默认图标
    )

    def on_closing():
        try:
            _window.hide()
            return False   # 取消关闭 → 隐藏到托盘
        except Exception:
            return None

    try:
        _window.events.closing += on_closing
    except Exception:
        pass


def _icon_then_show():
    """先给窗口打图标, 再首次显示 —— 顺序反了任务栏会缓存默认图标。"""
    apply_window_icon()
    try:
        _window.show()
    except Exception:
        pass


def main():
    boot = "--boot" in sys.argv
    set_appid()
    load_custom_services()      # 合并 config.json 里的自定义服务（面板「＋ 添加本地服务」加的）
    start_server()
    make_tray()
    if boot:
        threading.Thread(target=boot_autostart, daemon=True).start()
    make_window(boot=boot)
    threading.Thread(target=_icon_then_show, daemon=True).start()
    # 壁纸模式：由守护线程负责贴层（开机时若 config 里是开的，5 秒内自动铺上）
    threading.Thread(target=_wp_watchdog, daemon=True).start()
    # 订阅显示设置变更事件（要等 webview 后端起来才订得到，故独立线程里等，不拖慢贴层）
    threading.Thread(target=_wp_hook_display_events, daemon=True).start()
    # 锁定判定：只认"光标压在面板上"的活动（别的窗口里操作不算，避免误点桌面面板）
    threading.Thread(target=_wp_activity_watch, daemon=True).start()
    _wp_log(f"启动完成 DPI 意识={_DPI_MODE}")
    import webview
    webview.start()


if __name__ == "__main__":
    main()
