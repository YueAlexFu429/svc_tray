# svc_tray · 本地服务管家

> Windows 托盘小工具：把本机一堆 DIY 常驻服务（自建前后端、本地大模型、定时脚本、看板）收进一个暗色面板里，统一管**启停 / 状态 / 日志 / 网页**，并能把整个面板铺成**桌面壁纸**。

![服务管家面板](assets/panel.png)

不是 Windows 服务，不装守护进程，不碰注册表。就是一个 Python 托盘程序 + 一个内置 HTTP 面板（`127.0.0.1:8766`）+ WebView2 窗口。

## 为什么做这个

本地开发久了会出现这些情况：

- 好几个服务散在不同目录，每个都要开一个终端 `python xxx.py`，关掉窗口服务就死；
- 想知道某个服务是在跑还是挂了，只能去 `netstat` 或任务管理器翻；
- 日志刷在终端里，滚过去就找不到；
- 每个服务的 Web 界面开一堆浏览器标签，还和别的标签混在一起；
- 想让它开机自动跑，用 `nssm` 注册成 Windows 服务，结果 GUI 程序在 Session 0 里弹不出窗口。

`svc_tray` 把这五件事合成一个：**托盘图标 + 卡片式面板**。点「启动」就起进程（`CREATE_NO_WINDOW`，输出进日志文件），点「停止」按 PID 树杀，端口在听就是运行中，有网页地址就内嵌到面板的第三个标签页里。

## 功能

- **服务卡片**：运行中 / 运行中·外部启动 / 已停止、PID、已运行时长、端口
- **启停重启**：`CREATE_NO_WINDOW` 拉起，stdout/stderr 追加到 `logs/<id>.log`；停止按端口 PID 树杀（限进程名，防误杀）
- **外部启动识别**：服务不是管家起的（比如被计划任务拉起）也能认出来，标记成「运行中·外部启动」，仍可停止
- **日志实时 tail**：按服务分文件，增量读取（只读新增字节，不重读整个文件），自动滚动
- **网页内嵌**：每个有端口/网址的服务在「网页」标签页占一个子标签，WebView2 里直接看，不占浏览器标签
- **只读外链页**：把外部站点也挂进来；跨域登录有问题的站可以用内置反向代理「同站化」（见下文）
- **开机自启**：面板上每个服务一个勾选框；管家自身可用 `install_autostart.vbs` 装到启动文件夹
- **壁纸模式**：面板 `SetParent` 到 `Progman`，变成真正的桌面背景（Win+D 露出的就是它），带锁定/自动锁定
- **面板里加服务**：`＋ 添加本地服务` 填表即生效，不用改代码、不用重启（存 `config.json`）

## 快速开始

```bat
:: 1. 依赖
pip install pystray pillow pywebview psutil

:: 2. 启动（或双击 start_manager.bat）
python manager.py
```

首次运行会在同目录生成 `config.json` 和 `logs/`（两者都已被 `.gitignore` 排除）。

- 面板：<http://127.0.0.1:8766>（只监听回环）
- 点窗口的 `×` = 隐藏到托盘，不退出
- 托盘右键：打开面板 / 刷新面板 / 启动全部 / 停止全部 / 壁纸模式 / 退出（**退出不杀已托管的服务**）

环境要求：Windows 10/11（依赖 WebView2 运行时，Win11 自带）、Python 3.10+。

## 怎么加服务

### 方式一：面板里加（推荐）

「服务」页左上角 **＋ 添加本地服务**，填表保存即刻生效。定义存进 `config.json` 的 `services` 数组。

| 字段 | 说明 |
| --- | --- |
| 服务名称 | 卡片标题 |
| 标识 | 存盘用的 id（小写字母/数字/下划线，≤24 位），留空自动生成；保存后不可改 |
| 简介 | 卡片副标题 |
| 工作目录 | 可空，空则继承管家进程的 cwd |
| 启动命令 | exe / bat / 带参命令行；路径含空格用英文双引号包住。`.bat`/`.cmd` 会自动用 `cmd /c` 起 |
| 端口 | 0 = 无端口。状态判定优先看这个端口是否 LISTENING |
| 网页地址 | 留空则按端口自动填 `http://127.0.0.1:<port>/`；填了就出现在「网页」标签页 |
| 日志文件 | 可空，空则用 `logs/<标识>.log`（进程 stdout/stderr）；填了就读那个文件 |
| 进程名匹配 | 停止/判活时允许杀的进程名（逗号分隔）。`cmd /c *.bat` 推不出真实子进程，这种必须手填 |
| 命令行关键字 | 无端口服务（只在托盘里跑的进程）靠它判活 |
| 仅监控 | 勾上后不接管启停，只显示状态/日志/网页，适合由计划任务或别处守护的服务 |

要点：

- **停止的判定链**：先杀管家自己 `Popen` 出来的进程 → 再按端口 PID 杀（进程名必须在「进程名匹配」里）→ 否则回「仍有进程在监听, 请检查」。所以**外部启动的服务想能被停止，必须填对进程名**。
- **删除只删定义，不动进程**；还在运行的服务会拒绝删除。
- 内置服务的 id 不允许被自定义服务占用，内置服务本身也不能改/删。

### 方式二：改代码里的 `SERVICES`

适合固定不变、要特殊行为的服务（自定义进程、watchdog 启动方式、特殊类型）。字段见 `manager.py` 里 `SERVICES` 上方的注释，常用几个：

```python
SERVICES = {
    "my_api": dict(
        id="my_api", name="我的 API",
        desc="FastAPI · 端口 9000",
        cwd=r"C:\path\to\your\app",
        cmd=[sys.executable, "-m", "uvicorn", "main:app", "--port", "9000"],
        env_extra={"PYTHONUNBUFFERED": "1"},
        port=9000, web="http://127.0.0.1:9000/docs",
        allowed_names=("python",),
    ),
}
```

可选字段：`cmd2`（随服务一起启停的第二个进程）、`cmd_watchdog`（带 watchdog 的启动方式，面板会多一个分段选择器）、`managed=False`（仅监控）。

## 壁纸模式（把面板铺成桌面背景）

把面板窗口 `SetParent` 到 `Progman`（桌面窗口），并置于 `SHELLDLL_DefView`（图标层）之上 —— 于是它就是**桌面背景**：Win+D 露出来的就是它，鼠标点击原生可用，普通窗口永远在它上面，不占任务栏、不进 Alt+Tab。

- 开关：托盘右键 →「壁纸模式（铺满桌面）」；或面板右上角「铺到桌面 / 收回桌面」。状态存 `config.json` 的 `wallpaper.enabled`，开机自启时若为开，5 秒内自动铺上。
- 只覆盖**一块屏**（默认主屏），不跨屏 —— 铺满双屏时页面宽 3840，内嵌网页与卡片版式会明显错乱。面板右上角有屏幕下拉框可换屏。
- **锁定**：壁纸窗口默认锁定，左上角显示「桌面壁纸 · 已锁定」+ 一个脉动的解锁按钮，全屏遮罩拦住一切点击（含内嵌 iframe）。解锁后 **10 秒无操作自动锁定**，窗口切走也立即上锁。

### 踩坑（实测结论，别改回去）

这 15 条是踩了两天换来的，照着做能省很多时间：

1. **壁纸窗口必须可见创建**（`hidden=False`）。隐藏创建的窗口里 Chromium 把页面判为不可见（`document.visibilityState=hidden`），WebView2 **直接不绘制** → 表现是"贴层成功但桌面一片空"。所以代码里是"小尺寸可见创建 → 贴层后立刻铺满"，只为缩短闪一下的时间。
2. **覆盖范围取「一块屏」的矩形，不要取 `Progman` / 整个虚拟桌面**。取整桌面 = 跨屏，宽 3840 时内嵌网页与卡片版式错乱。也**不要用裸 `GetSystemMetrics(SM_CXVIRTUALSCREEN)`** —— 进程 DPI 上下文和 `Progman` 不一致时会算出错尺寸（同一台机器实测两种上下文分别报 3840 和 1920 宽）。
3. **`z-index` 只能加在锁按钮/状态文字上**。加到按钮容器上，等于把「全部停止」这些也抬到遮罩之上，锁定时照样能点（实测点中了「收回桌面」把壁纸收掉了）。遮罩 `z-index:50`，锁按钮 `z-index:60`。
4. **收回/再开是"摘出 + 隐藏" / "显示 + 重贴"**（不销毁窗口）：实测隐藏→显示→重贴之后 `visibilityState` 仍是 `visible`、渲染正常。
5. **壁纸窗口是 `Progman` 的子窗口，`EnumWindows` 找不到它**（只列顶层窗口）。所以句柄要自己记，只在"贴层前/窗口消失后"才去遍历查找。
6. **自愈**：守护线程每 5 秒自检 —— 窗口是否还在、父窗口是否还是 `Progman`（explorer 重启会脱层）、矩形是否吻合、`RealChildWindowFromPoint(Progman, 桌面中心)` 是否仍是自己（=z 序还在图标层之上）；异常就重贴。每 30 秒问一次页面 `visibilityState`，被 Chromium 判为不可见就隐藏/显示推它一把。
7. 调试用 `evaluate_js` 时注意：**pywebview 下发会把选择器里的空格吞掉**，`'.hbtn button'` 会变成 `.hbtnbutton`（返回 0 个），用不带空格的选择器或 `getElementById`。
8. **锁按钮必须放 header 最左侧**，不能靠 `margin-left:auto` 推到右边 —— 靠右在多屏下等于放到第二块屏最右缘，主屏上根本看不到（"找不到解锁按钮"）。锁定提示条同理放顶部，底部会被任务栏盖住。
9. **进程 DPI 意识必须升到 Per-Monitor-V2，且只能在 import webview 之前设**。pywebview 自己只在 `webview.start()` 里调 `SetProcessDPIAware()`（= System 级）；System 级在多屏缩放不一致时坐标是被"虚拟化"过的，`Progman` 矩形与实际物理桌面不符 → 改缩放后壁纸铺不满/铺错尺寸。**进程 DPI 意识只能设一次**，所以 pywebview 之后那次调用会失败（无害）。
10. **必须关掉壁纸窗口 WinForms 的自动缩放**。pywebview 的 `Form` 设了 `AutoScaleDimensions=(96,96)` + `AutoScaleMode=Dpi`：缩放一变，WinForms 会按 DPI 比例重算窗体尺寸，直接覆盖 `SetWindowPos` 出来的"铺满桌面"尺寸。取 `BrowserView.instances[window.uid]` 设 `AutoScaleMode = getattr(AutoScaleMode, "None")`（**成员名 `None` 是 Python 关键字，不能写 `.None`**），且必须回 GUI 线程设。
11. **显示设置变更用 .NET 事件即时响应**：`SystemEvents.DisplaySettingsChanged` / `UserPreferenceChanged` 回调 set 事件唤醒重贴，改缩放/分辨率、explorer 重启不再等 5 秒。订阅要等 pywebview 把 winforms 后端加载起来才导入得到，所以放在**独立守护线程里反复重试 import**。
12. **"无操作"的判定范围只能是面板本身**。用 `GetLastInputInfo` 判系统级输入空闲是错的（在别的窗口干活时会误锁，或者反过来该锁不锁）；只用页面 `mousemove` 也不行 —— 「网页」标签页是**跨域 iframe**，里面的鼠标/滚轮事件不冒泡到面板页。正解：每 0.4 秒 `GetCursorPos` + `WindowFromPoint` 沿**祖先链**确认光标正压在面板上（遇到别的进程窗口就算被盖住），且有移动或鼠标键按下，才给页面续命。
13. **`_init_w32()` 里每个符号必须单独 try**。`GetTickCount` 在 **kernel32** 而不是 user32；加载期抛异常会让初始化整体失败 → 壁纸自检每 5 秒报错、`/api/status` 直接断连（面板白屏）。
14. **图标必须"先打图标再显示"**。任务栏在窗口首次显示时采样图标并缓存，显示后再 `WM_SETICON` 只改标题栏、任务栏不刷新。64 位下 ctypes 调 Win32 **必须显式声明 argtypes/restype**，否则 HWND/HICON 被当 32 位截断，`SendMessage` 静默打空。
15. **校验图标是否生效不能跨进程比 HICON 数值**（句柄按进程分配，值必然不同），要在同进程内查或直接看任务栏。

## 网页内嵌与「同站」反代

内嵌 iframe 要目标站不发 `X-Frame-Options: DENY`。本地服务一般没问题，但**外部站点登录**通常会踩另一个坑：

会话 Cookie 是 `SameSite=lax` 的站，直接内嵌时 iframe 属于**跨站**第三方上下文 → Lax Cookie 不会被发送/存储 → 账号密码登录成功后 `location.href='/'` 立刻被弹回 `/login`（表现是"登进去又跳回来、退出不了也刷新不了"）。

`prod_proxy.py` 的解法：把该站搬到 `http://127.0.0.1:<port>/` 再内嵌。它与面板 `http://127.0.0.1:8766` 属于**同站**（SameSite 只比较 scheme + host，**不含端口**）→ Cookie 恢复正常收发 → 密码登录可用。

反代只动头部、不动正文（零 CPU）：`Set-Cookie`（去 `Domain`/去 `Secure`/强制 `Path=/`/`SameSite=None`→`Lax`）、`Origin`+`Referer`（改回真实源站，过 CSRF 校验）、`Location`（绝对地址改到本地端口）、去掉 `X-Frame-Options`/HSTS/CSP 的 `frame-ancestors`+`upgrade-insecure-requests`；并支持 **WebSocket 升级隧道**。响应统一 `Connection: close` + `read1` 流式转发，SSE / 长轮询也能透传。

在 `EXTERNAL_SITES` 里加一条即可（前端零改动）：

```python
dict(id="my_site", name="我的站点", url="https://intranet.example.com/",
     prod=True,                      # 红色「生产」徽标 + 常驻警示横幅
     proxy=True, proxy_port=8799)    # 需要跨域登录时才加这两行
```

> 扫码登录仍然不可用（OAuth 授权页不允许在 iframe 内跳转），用账号密码。

## HTTP API

面板是纯前端，所有数据走这几个接口（全部只监听 `127.0.0.1`）：

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/status` | 全部服务状态 + 外链页 + 壁纸/屏幕信息 + 面板版本号 |
| POST | `/api/start` `/api/stop` `/api/restart` | 单个服务启停，body `{"id": "..."}` |
| POST | `/api/all` | 全部启停，body `{"action": "start"\|"stop"}` |
| GET | `/api/log?id=&seek=` | 增量读日志，返回 `{text, next}` |
| POST | `/api/service/save` | 新增/修改自定义服务 |
| POST | `/api/service/delete` | 删除自定义服务定义（不动进程） |
| POST | `/api/config` | 改开机自启，body `{"id": ..., "autostart": bool}` |
| POST | `/api/watchdog` | 改 watchdog 启动方式 |
| POST | `/api/wallpaper` | 铺/收桌面、换屏 |
| POST | `/api/open_ext` | 用独立窗口打开外链页 |

面板文件改了怎么生效：`/api/status` 每次返回面板文件版本（mtime+size），前端每 2 秒比对，**文件一改自动 reload**。只有 `manager.py` 改动才需要重启管家。

## 已知边界

- 「外部启动」的服务停止时按端口 PID 杀，**限 python / pythonw 类进程名**（可配），避免误杀别的程序；进程名不匹配就杀不掉，会明确提示。
- 内嵌页需要目标服务不发 `X-Frame-Options` 拒绝头；发的话只能「独立窗口」打开。
- 壁纸模式会盖住主屏的桌面图标层（图标与右键菜单点不到），要使用时点「收回桌面」。
- 管家的「退出」只退出自己，**不杀已托管的服务**；反过来管家被强杀，服务也活着（独立进程）。

## 许可

MIT
