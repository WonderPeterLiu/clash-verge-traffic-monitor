# Clash Verge 流量监控

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](pyproject.toml)
[![Platform: macOS / Linux / Windows](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey.svg)](#环境要求)
[![Tests: 489 passing](https://img.shields.io/badge/Tests-489%20passing-brightgreen.svg)](#测试)

基于 Clash Verge（Mihomo 内核）的本机 VPN 流量监控工具：统计整体流量与经各订阅、代理节点、网站、本地应用/工具的上传 / 下载流量，提供趋势、排行、连接明细与 CSV 导出，并自带一个只监听回环地址的本地看板与 macOS 菜单栏桌面应用（`.app`）。

**只记录连接与流量元数据**——不采集网页内容、URL 路径、查询串、账号密码或 Cookie；Clash 的 `secret` 只保存在内存中，不落盘、不进日志、不进接口响应。

另内置**代理守护**：持续检测系统代理 / TUN 模式是否真正生效、经代理能否联网，在看板、菜单栏或命令行手动执行「开启代理 / 一键修复节点 / 关闭代理」；也可启用 `guard.policy` 自动守护（默认开启：代理未开启自动拉起、节点异常或延迟超标自动切换，带防抖、冷却、每小时上限，尊重手动关闭标记），不修改任何 Clash 配置文件。

---

## 功能一览

- **真实环境适配**：自动探测 Clash Verge Rev 服务模式 Unix 套接字（`/var/run/clash-verge-service/users/<uid>/verge-mihomo.sock`）与普通外部控制端口（`external-controller`），自动从运行配置读取 `secret`。
- **订阅归属识别**：读取 `profiles.yaml` 与 `profiles/*.yaml`，用节点名反查所属订阅；支持重名节点按「当前订阅 → 策略链分组 → 配置顺序」消歧，内置 `DIRECT` / `REJECT` 等目标归入「直连」「拦截」。
- **应用识别**：通过 Clash 控制接口把 `find-process-mode` 设为 `always`（仅运行时设置），把可执行路径规范化为应用名（如 `Google Chrome`、`WeChat`、`WorkBuddy`），不保存完整路径与用户名。
- **本地存储**：SQLite（WAL 模式），连接快照增量写入，记录累计上传 / 下载字节与活跃状态；默认保留 90 天已结束记录。
- **统计分析**：总览、订阅分布、流量构成、趋势（自定义粒度，可带上一等长周期环比）、节点 / 订阅 / 网站 / 应用排行（含平均每连接流量、较上一周期变化与长尾「其他」合计）、分页明细、条件导出 CSV。
- **本地看板**：单文件 HTML（全部样式与脚本内联，零外部请求），响应式布局、移动端卡片化明细、滚动渐入动画、图表悬停与键盘逐点查看、自动刷新、错误提示与空状态，完整无障碍语义。
- **macOS 菜单栏应用**：原生 `NSStatusItem` 显示菜单栏模板图标与实时 `↑ / ↓` 速率，左键弹出 440×720 看板浮层，右键菜单或 `⌘O` 打开完整看板窗口；Dock 显示图标与运行指示、单实例、关闭窗口继续采集、休眠唤醒自动重连；`packaging/` 提供一键打包脚本，生成 `.app` 与 zip。
- **代理守护**：每 30 秒检测混合端口监听、系统代理指向（或只读识别 TUN 模式）、经代理联网（HTTP 204）与策略组当前节点，判据与 `clash-plus-monitor` 一致；看板「代理守护」面板、菜单栏右键菜单与 `proxy` 子命令均可查看状态或手动开启代理 / 一键修复节点 / 关闭代理；节点修复同地区优先、冷却 120 秒、每小时最多 3 次；关闭代理需二次确认（必要时触发系统管理员授权）；系统状态探测异常时标记 `degraded` 并暂停自动动作；TUN 开启且内核运行时视为代理已开启，不触发自动拉起，也不会修改 TUN 配置。
- **自动守护策略（可选）**：`guard.policy` 支持「异常自动开启代理（`auto_ensure`）」与「节点不可用 / 延迟超标自动切换（`auto_fix`）」，异常需稳定持续 `bad_stable_seconds` 秒才触发，自动动作共用冷却与每小时上限（`ensure` 失败不会每周期重试），达到上限时发一次 warn 提醒「需人工介入」；尊重手动关闭标记（持久化到 `meta.guard_manual_stop`，重启后仍不自动重开，手动开启或恢复 `ok` 才清除）；TUN 模式只读识别为已开启，系统状态探测异常时标记 `degraded` 并暂停自动动作；看板守护卡可直接开关（立即生效并写回 `config.json`），动作以 `source=auto` 接入提醒中心。
- **节点延迟历史与按地区选择**：守护循环按 `guard.delay_sample_interval`（默认 300 秒，`60 ~ 3600`）对策略组候选节点并发测速，结果写入 `node_delays` 表（保留 7 天，随保留策略清理）；`GET /api/proxy/delays` 返回各节点最新延迟、地区与近 7 天按小时聚合的历史，看板「代理守护」卡显示当前实际选中的节点名称、地区/国家与连接状态（沿策略组链解析，不显示策略组名），延迟面板支持按地区筛选、节点搜索、按国家选最快节点与逐节点手动切换；`proxy.preferred_region` 可在看板直接设置并持久化，自动选择模式下优先切到该地区延迟最低的可用节点，无可用节点时回退全局自动。
- **应用内更新检查**：看板启动时经 `GET /api/update` 查询 GitHub 最新 Release（结果缓存 24 小时，`update_check` 配置可开关与调间隔），发现新版本时页面顶部提示并给出 Release 链接；只提示，不下载、不替换已安装的 `.app`；离线 / 限流 / 解析失败静默不影响使用；CLI 提供 `check-update`。
- **日报与周报**：`report` 子命令与 `GET /api/report` 按本地自然日 / 自然周（周一起始）生成流量报表——总量、上传 / 下载、连接数、与上一周期环比、订阅用量、应用 / 网站 / 节点 TopN，支持 JSON / Markdown / CSV 导出；看板「流量看板」工具栏提供「下载日报 / 下载周报」。
- **开机自启**：`launchd install / uninstall / status` 管理用户级 LaunchAgent（登录自启、异常退出自动重启），菜单栏菜单提供「开机自启」勾选项；`doctor` 输出自启状态自检段。
- **订阅管理**：看板「订阅管理」视图读取 Clash Verge `profiles.yaml` 与 `profiles/*.yaml`，列出每个订阅的名称、来源主机、节点 / 策略组数量、当前节点、已用 / 总量 / 剩余流量、到期与更新时间；支持新增订阅（填写名称 + 订阅地址，可选 User-Agent，服务端拉取并解析校验）、更新订阅、设为当前、删除订阅（两段式确认）。写操作前自动备份 `profiles.yaml` 与订阅文件到 `<数据目录>/profile-backups/`（最多保留 20 份），Clash Verge 运行时先退出、写盘后再启动，失败时回滚提示；订阅地址原文含访问令牌，不写入日志、数据库或接口响应（只返回 `url_host`）。
- **监控面板**：看板默认视图，聚合采集状态、当前订阅与当前节点、代理守护状态、当前筛选范围的流量概览、各订阅余量进度条、最近提醒与最近代理 / 订阅操作动态，可一键跳转「订阅管理」与「流量看板」；与「订阅管理」「流量看板」通过顶部视图导航切换并记住上次视图。
- **订阅流量历史与预测**：每次读取或更新订阅时把 `used / total / expire` 快照写入 SQLite（`subscription_snapshots` 表），订阅卡片展示近 30 天消耗曲线（SVG 迷你折线图）、近 7 天日均消耗与「预计可用 N 天」；余量低于阈值时进度条与徽章标红（「余量不足」），临近到期显示「即将到期」。
- **提醒与系统通知**：订阅余量不足、即将到期、代理状态正常↔异常、自动 / 手动操作结果与订阅更新失败会写入 `notifications` 表并（可选）通过 macOS 通知中心弹出提醒，带冷却去重（跨重启生效）；监控面板新增「提醒」卡展示最近提醒，菜单栏在存在未读警告时显示 `⚠` 并在悬停提示中显示最新标题；阈值与开关在 `config.json` 的 `alerts` 块配置。
- **订阅自动更新调度**：后台线程按 `subscriptions.auto_update_check_interval` 周期巡检，对 `allow_auto_update=true` 且已到 `update_interval` 的远程订阅自动执行更新；仅在 Clash Verge 未运行时写盘（GUI 运行期间跳过，避免与其内存副本互相覆盖），失败自动重试一次，再次失败才提醒并退避 30 分钟；复用订阅操作写锁，与手动操作互斥。
- **备份与恢复**：看板「订阅管理」视图底部列出 `<数据目录>/profile-backups/` 中的 `profiles.yaml` 与订阅文件备份（目标、类型、时间、大小），支持一键恢复（两段式确认）；恢复前再次备份当前配置，沿用「退出 Clash Verge → 原子写回 → 重启 GUI」流程，并校验备份内容是否为目标类型。恢复订阅文件备份时若对应订阅条目已被删除，会自动从 `profiles.yaml` 备份（新 → 旧）中找回该条目并加回当前 `profiles.yaml`；找不到条目时明确报错且不退出 Clash Verge。恢复 `profiles.yaml` 备份时，若其中有订阅引用的文件已缺失，会在结果中列出提示。
- **健壮性**：采集失败不污染已有数据并自动重连；单条异常连接跳过不影响整批；控制接口 / 存储 / 参数错误都有明确提示；统计接口只读，仅三个写接口（`POST /api/proxy/action`、`POST /api/subscriptions/action`、`POST /api/guard/policy`，均带 CSRF token 与同源校验）+ CSP 安全响应头。

---

## 环境要求

| 项目 | 要求 |
| --- | --- |
| 操作系统 | macOS / Linux / Windows（主要面向 macOS 上的 Clash Verge Rev 服务模式） |
| Python | 3.10 及以上（打包与 `app` 子命令建议使用 Python 3.13） |
| 依赖 | `PyYAML >= 6.0`（其余全部使用标准库）；从源码运行菜单栏应用另需 `pyobjc-framework-Cocoa`、`pyobjc-framework-WebKit` |
| 桌面应用 | macOS 12 及以上；预构建包为 Apple Silicon（arm64），Intel 需在本机重新打包 |
| Clash | Clash Verge Rev（Mihomo 内核），已启动并开启外部控制接口 |

已在 macOS + Clash Verge Rev（Mihomo `v1.19.35`，服务模式 Unix 套接字，5 个订阅 / 85 个节点）上完成真机验证（含打包后的菜单栏 `.app` 与代理守护的真实「关闭代理 → 开启代理」往返）。

---

## 安装

```bash
git clone https://github.com/WonderPeterLiu/clash-verge-traffic-monitor.git
cd clash-verge-traffic-monitor

# 方式一：venv + pip（推荐）
python3 -m venv .venv
.venv/bin/python -m pip install -e .

# 方式二：uv
uv venv .venv
uv pip install --python .venv/bin/python .
# 若需可编辑安装：再执行 .venv/bin/python -m pip install -e .（部分 uv 版本构建可编辑包会报临时目录错误）
```

安装后可使用控制台命令 `clash-traffic-monitor`（未安装包时也可以用 `.venv/bin/python -m clash_traffic_monitor`，效果相同）。下文统一用 `clash-traffic-monitor` 表示。

可选：从源码运行菜单栏应用需要额外安装 PyObjC（仅 macOS；PyObjC 对最新 Python 版本支持滞后，建议使用 Python 3.13 虚拟环境，如打包环境 `.appenv`）：

```bash
.venv/bin/python -m pip install -e '.[app]'
```

---

## 快速开始

```bash
# 1. 诊断：检查配置目录、订阅映射、Clash 控制接口、应用识别与数据库
clash-traffic-monitor doctor

# 2. 启动采集器 + 本地看板（推荐），--open 自动打开浏览器
clash-traffic-monitor run --open

# 3. 浏览器访问 http://127.0.0.1:8787/
```

停止：在终端按 `Ctrl+C`。采集器会优雅退出，把仍标记为「活跃」的记录归档为「已结束」。

---

## macOS 桌面应用

菜单栏应用把采集器、本地看板与菜单栏壳运行在同一个进程里，不需要打开终端；与命令行版本共用同一个数据目录与数据库。

### 直接使用

打包产物位于 `dist/`：

- `dist/Clash 流量监控.app`：双击启动；
- `dist/Clash 流量监控-1.0.0-macOS-arm64.zip`：便于备份或迁移，解压后得到同名 `.app`；
- `dist/Clash 流量监控-1.0.0-macOS-arm64.dmg`：macOS 磁盘镜像，双击挂载后拖入「应用程序」。

也可以直接从 GitHub Releases 下载对应版本的 `.zip` / `.dmg`（由 `.github/workflows/release.yml` 在打 tag 时自动打包发布）。

把 `.app` 拖进「应用程序」即可。应用采用本机 ad-hoc 签名；如果经过网络传输带上了隔离属性，首次打开需在 Finder 中右键 →「打开」，或执行：

```bash
xattr -dr com.apple.quarantine "/Applications/Clash 流量监控.app"
```

### 菜单栏与窗口行为

- **菜单栏图标**：常驻模板图标（`↑↓`，自动适配深浅色），右侧实时显示 `↑上传 ↓下载` 速率（如 `↑1.2M ↓8.4K`）；存在 24 小时内的警告 / 错误提醒时标题追加 `⚠`，悬停提示补充最新提醒标题；Clash 未连接时显示「Clash 未连接」，点击仍可查看历史数据。
- **左键点击**：弹出 / 收起 440×720 看板浮层（复用移动端卡片布局）。
- **右键点击**：弹出菜单，可「打开完整看板」「刷新看板」，查看代理状态并执行「重新检测代理 / 开启代理 / 一键修复 / 关闭代理…」，或「退出」。状态行实时显示「代理状态：正常（节点）/ 未开启 / 已开启但无法联网 / 正在…」，当前不可用的动作自动置灰；「关闭代理…」会先弹出确认框。
- **应用主菜单**：`⌘O` 打开完整看板窗口（1280×860）、`⌘R` 刷新、`⌘Q` 退出。
- **Dock 图标与菜单栏**：Dock 显示应用图标与运行指示，顶部菜单栏同时保留状态图标与实时速率；关闭完整窗口只是隐藏，采集继续；选择「退出」或发送 `SIGTERM` 时停止采集、归档活跃连接并释放单实例锁。
- **单实例**：已在运行时再次打开应用会向已有实例发送通知并显示看板，不会产生第二个进程。
- **休眠唤醒**：系统唤醒后自动让采集器重新探测 Clash 控制接口。
- **本地端口**：看板只监听 `127.0.0.1` 的随机空闲端口，随主进程退出而释放。

### 命令行参数

`app` 子命令（与 `run` 共用通用参数与采集参数：`--interval`、`--config`、`--clash-dir`、`--db`、`--controller`、`--process-matching` 等）：

| 参数 | 说明 |
| --- | --- |
| `--hidden` | 启动时只显示菜单栏图标，不自动弹出浮层 |
| `--window` | 启动时直接打开完整看板窗口 |

双击 `.app` 等价于执行 `app`（默认弹出浮层）。需要在终端带参数启动打包应用时，直接运行包内可执行文件（`open --args` 不会把参数传给本应用）：

```bash
"/Applications/Clash 流量监控.app/Contents/MacOS/clash-traffic-monitor-app" --hidden
"/Applications/Clash 流量监控.app/Contents/MacOS/clash-traffic-monitor-app" --window
```

从源码运行（需已安装 PyObjC，见「安装」）：

```bash
.venv/bin/clash-traffic-monitor app            # 默认弹出浮层
.venv/bin/clash-traffic-monitor app --hidden   # 仅菜单栏
.venv/bin/clash-traffic-monitor app --window   # 直接打开完整窗口
```

### 数据与日志

- 数据目录与 CLI 相同（macOS：`~/Library/Application Support/clash-verge-traffic-monitor/`）：
  - `traffic.db`：连接与统计元数据；
  - `app.lock`：菜单栏应用单实例锁（`flock`，记录持有者 PID）；
  - `collector.lock`：采集器单实例锁（`app` / `run` / `collect` 共用，同一数据目录只允许一个采集实例）；
  - `kernel/`：托管代理模式（`proxy.mode = "managed"`）的 mihomo 内核与配置（`bin/` 内核二进制、`config.yaml` 内核配置、`kernel-info.json` 端口与密钥、`kernel.log` 内核日志，均不含于安装包，按需生成）；
  - `app.log`：打包应用的运行日志（启动、Clash 连接、看板页面加载、退出与错误摘要；单文件 1 MB，保留 2 个轮转备份）。
- 同一数据目录的采集实例互斥由 `collector.lock` 保证：第二个采集进程会打印持有者 PID 并退出，不会出现两个采集器写同一份统计元数据。

### 重新打包

打包使用独立的 Python 3.13 虚拟环境（PyInstaller 与 PyObjC 对 3.13 支持稳定；本仓库打包环境为 `.appenv`，已加入 `.gitignore`）：

```bash
uv venv .appenv --python 3.13
uv pip install --python .appenv/bin/python PyYAML pyobjc-framework-Cocoa pyobjc-framework-WebKit pyinstaller
./packaging/build_app.sh
```

脚本依次执行：PyInstaller 按 `packaging/menubar.spec` 生成 onedir `.app` → 清理 `dist/` 中未打包的 onedir 目录 → 对 `Contents/Frameworks` 内 `.dylib` / `.so` 执行 `strip -x` 去除本地符号表 → ad-hoc 重新签名并校验 → 用 `ditto` 生成 `dist/Clash 流量监控-1.0.0-macOS-<arch>.zip` → 用 `hdiutil -format ULFO` 生成同名 `.dmg`。版本号统一取自 `clash_traffic_monitor/config.py` 的 `__version__`（`build_app.sh` 与 `menubar.spec` 共同读取）。若提示缺少 `app.icns`，先按下文「应用图标」运行 `python3 packaging/build_icons.py`。

自动发布：推送 `v<版本号>` 标签（需与 `config.py` 的 `__version__` 一致），或在 Actions 页手动触发 `Release` 工作流；CI 在 `macos-latest` + Python 3.13 上依次执行单测、版本一致性校验、`build_icons.py`、`build_app.sh`，并从 `CHANGELOG.md` 提取该版本说明（无对应小节时回退 `[Unreleased]`），用 `gh release create` 把 `.zip` 与 `.dmg` 附到同名 Release。

打包要点：

- `packaging/macos_app_entry.py` 是 `.app` 入口，固定传入 `app` 子命令；
- Info.plist 关键项：`LSUIElement=false`（Dock 显示图标与运行指示，运行时激活策略为 `NSApplicationActivationPolicyRegular`）、`CFBundleIdentifier=local.clash-verge-traffic-monitor`、`NSAppTransportSecurity.NSAllowsLocalNetworking=true`（允许 WKWebView 加载回环 HTTP 看板）；
- 静态资源（`index.html`、`menubar.png`、`menubar@2x.png`）作为包数据放入 `Contents/Resources/clash_traffic_monitor/static/`；`app.icns` 仅作为 `BUNDLE` 图标写入 `Contents/Resources/app.icns`（不在 `static/` 重复一份）；`PyYAML`、`objc`、`AppKit`、`Foundation`、`WebKit` 由 PyInstaller 自动收集；
- 安装包瘦身：`menubar.spec` 使用 `optimize=2`（去掉文档字符串与 assert）并排除未使用模块（`multiprocessing`、`decimal`、`statistics`、`xmlrpc`、`tarfile` 等）；`build_app.sh` 仅对 `Contents/Frameworks` 下的 `.dylib` / `.so` 执行 `strip -x`（主可执行文件尾部由 PyInstaller 追加了 PYZ 归档，不能 strip）；DMG 使用 ULFO（LZFSE，macOS 10.11+ 原生支持，本应用最低要求 macOS 12）。当前产物约：`.app` 21 MB、`.zip` 10.2 MB、`.dmg` 10.3 MB；
- 预构建包为 Apple Silicon（arm64）、ad-hoc 签名、未公证，适用于本机；Intel Mac 需在 Intel 机器上重新执行打包脚本；
- 分发给他人需要 Apple Developer ID 签名与公证，否则 Gatekeeper 会拦截。

### 应用图标

- 图标与菜单栏模板图是 `packaging/build_icons.py` 的生成产物，不纳入版本控制（见 `.gitignore`）：`clash_traffic_monitor/static/app.icns`、`clash_traffic_monitor/static/menubar.png`、`clash_traffic_monitor/static/menubar@2x.png` 与 `packaging/icons/`。
- 首次打包前（或想让菜单栏使用模板图标时）运行以下命令生成（需要 Pillow 与 numpy，并使用 macOS 自带的 `iconutil`）：

```bash
python3 packaging/build_icons.py
```

- 生成内容：`packaging/icons/app_master_1024.png`（母版）、`packaging/icons/AppIcon.iconset/`（各尺寸）、`clash_traffic_monitor/static/app.icns`（蓝青渐变 + 上升柱状图）与 `menubar.png` / `menubar@2x.png`（18pt 菜单栏模板图）。`packaging/build_app.sh` 在缺少 `app.icns` 时会提示先运行该脚本。
- 需要调整图标时，修改 `packaging/build_icons.py` 后重新运行即可。
- 打包后的菜单栏优先加载模板图；模板图缺失时退回系统符号 `arrow.up.arrow.down`。

---

## 命令参考

| 命令 | 说明 |
| --- | --- |
| `run` | 同时运行采集器与本地看板（推荐；同时运行代理守护，每 30 秒检测） |
| `app` | 以 macOS 菜单栏应用运行：采集 + 本地看板 + 菜单栏实时速率 + 代理守护（需要 PyObjC） |
| `collect` | 仅运行采集器，适合交给 launchd / systemd 等托管（不运行代理守护） |
| `serve` | 仅启动看板，展示数据库中已有的历史数据（不需要 Clash 在运行；不运行代理守护，操作接口返回 503） |
| `proxy` | 代理守护：查看状态、持续监测、手动开启代理 / 修复节点 / 关闭代理、查看节点与延迟、手动切换节点 |
| `launchd` | 开机自启：`launchd install` / `launchd uninstall` / `launchd status` 管理用户级 LaunchAgent（仅 macOS） |
| `doctor` | 诊断配置、订阅、控制接口、应用识别、数据库、代理守护策略与开机自启并输出结论 |
| `export` | 按条件导出连接明细 CSV（默认输出到标准输出，`-o FILE` 写入文件） |
| `report` | 生成日报 / 周报：`--period day\|week`、`--date YYYY-MM-DD`、`--top N`、`--format md\|csv\|json`、`-o FILE` |
| `check-update` | 检查 GitHub 最新 Release 是否有新版本（只提示与链接，不自动替换） |

通用参数（各命令按需支持）：

| 参数 | 说明 | 默认 |
| --- | --- | --- |
| `--config FILE` | JSON 应用配置文件 | `<数据目录>/config.json`（存在时） |
| `--clash-dir DIR` | Clash Verge 配置目录 | 自动探测 |
| `--db FILE` | SQLite 数据库路径 | `<数据目录>/traffic.db` |
| `--retention-days N` | 已结束记录的保留天数，`0` 表示不清理 | `90` |
| `--interval SEC` | 连接快照轮询间隔，范围 `0.2 ~ 60` | `1.0` |
| `--controller URL` | 显式指定控制接口，如 `http://127.0.0.1:9097` 或 `unix:///path.sock` | 自动探测 |
| `--process-matching` / `--no-process-matching` | 是否自动将 `find-process-mode` 设为 `always` 以识别本地应用 | 开启 |
| `--host HOST` | 看板监听地址（默认只绑定回环地址） | `127.0.0.1` |
| `--port PORT` | 看板监听端口（`app` 始终使用随机空闲端口） | `8787` |
| `--open` | 启动后自动打开浏览器 | 关闭 |
| `--hidden` | `app` 专用：启动时不自动弹出浮层，仅显示菜单栏图标 | 关闭 |
| `--window` | `app` 专用：启动时直接打开完整看板窗口 | 关闭 |

`export` 额外参数：

```bash
clash-traffic-monitor export --range 24h --subscription 宝妈云 --sort total --order desc -o export.csv
clash-traffic-monitor export --since 2026-12-29T00:00 --until 2026-12-30T00:00 --app "Google Chrome"
```

支持 `--range`（`1h` / `6h` / `24h` / `7d` / `30d` / `90d` / `all`）、`--since` / `--until`（ISO-8601 或 epoch 秒 / 毫秒）、`--subscription`、`--node`、`--site`、`--app`、`--search`、`--sort`（`time` / `upload` / `download` / `total`）、`--order`（`asc` / `desc`）。

日报 / 周报与更新检查：

```bash
clash-traffic-monitor report --period day -o daily.md                 # 今日日报（Markdown）
clash-traffic-monitor report --period week --top 10 --format csv -o weekly.csv
clash-traffic-monitor check-update                                      # 查询最新 Release（只提示）
```

### 代理守护（`proxy`）

`proxy` 子命令与看板、菜单栏共用同一套检测与动作逻辑（macOS 可用；其他平台仅提示不支持，不影响流量统计）。

```bash
# 检测一次并输出代理状态（只读，不写数据库；正常退出码 0，其余 1）
clash-traffic-monitor proxy status
clash-traffic-monitor proxy status --json --no-online

# 持续监测（每 30 秒，只监测不操作；Ctrl+C 停止）
clash-traffic-monitor proxy watch --interval 30

# 手动操作
clash-traffic-monitor proxy ensure        # 开启代理：已开启则不做任何事
clash-traffic-monitor proxy fix           # 一键修复：当前节点异常时切换到同地区低延迟节点
clash-traffic-monitor proxy stop --yes    # 关闭代理：需 --yes 确认，不加只提示不改动

# 节点查看与手动切换
clash-traffic-monitor proxy nodes [--group 宝妈云] [--json]
clash-traffic-monitor proxy delay 日本03
clash-traffic-monitor proxy switch 日本02 [--group 宝妈云]
```

| 动作 | 行为 | 安全约束 |
| --- | --- | --- |
| `status` / `watch` / `nodes` / `delay` | 只读检测：系统代理是否指向混合端口、端口是否监听、经代理访问测试地址是否 HTTP 204、当前策略组 / 节点与延迟 | 不写数据库（`status`）或仅更新最近检测快照（`watch`），不执行任何操作 |
| `ensure`（开启代理） | `vpn_on=false` 时：退出旧 Clash Verge → `open -a` 启动 → 最多 45 秒轮询直到端口监听且系统代理指向该端口；已开启直接返回 | 不做任何改动当 `vpn_on=true`；`verge.yaml` 中 `enable_system_proxy=false` 时只提示、不修改配置 |
| `fix`（一键修复） | 仅当代理已开启且控制接口可用：测当前节点延迟，`0 < delay ≤ latency_threshold_ms` 视为正常；否则按「同地区优先 → 其他地区」批次并发测候选节点，切换到延迟最低的健康节点并校验 `now` | 冷却 120 秒 / 每小时最多 3 次（跨进程持久化）；排除内置目标、自动组与广告 / 流量提示节点；全部超时不切换 |
| `stop`（关闭代理） | 只对**指向 Clash 混合端口**且已启用的 web / socks 系统代理执行 `networksetup … off`（保留服务器与端口字符串，可逆），随后退出 Clash Verge；必要时通过一次系统管理员授权执行 | 必须二次确认（看板两段式点击 / 菜单栏确认框 / CLI `--yes`）；不改任何 Clash 配置文件；无匹配项时幂等成功 |
| `switch`（手动切换） | 指定策略组与节点，校验目标存在且策略组为 `Selector`，切换后校验 `now` | 仅用户显式执行，记录事件到 `guard_events` |

`proxy` 动作均为手动触发；`run` / `app` 只做周期性状态检测，不会自动执行任何动作。冷却与每小时切换次数记录在数据库 `meta.guard_switch_history`，应用重启后仍生效。

---

## 应用配置与环境变量

### 配置文件（`config.json`，可选）

默认位于数据目录（macOS：`~/Library/Application Support/clash-verge-traffic-monitor/config.json`）。顶层必须是 JSON 对象，未知字段会被拒绝以避免拼写错误静默失效。相对路径按配置文件所在目录解析。

```json
{
  "clash_dir": "/Users/you/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev",
  "controller": "http://127.0.0.1:9097",
  "poll_interval": 1.0,
  "retention_days": 90,
  "web_host": "127.0.0.1",
  "web_port": 8787,
  "process_matching": true,
  "db_path": "./data/traffic.db",
  "guard": {
    "enabled": true,
    "interval": 30,
    "online_probe": true,
    "test_url": "https://www.gstatic.com/generate_204",
    "latency_threshold_ms": 3000,
    "probe_timeout_ms": 5000,
    "selector_group": "",
    "app_path": "",
    "mixed_port": 0,
    "policy": {
      "auto_ensure": true,
      "auto_fix": true,
      "fix_trigger": "slow",
      "bad_stable_seconds": 90,
      "fix_cooldown_seconds": 300,
      "max_fixes_per_hour": 3,
      "respect_manual_stop": true
    }
  },
  "alerts": {
    "enabled": true,
    "low_quota_ratio": 0.1,
    "expire_days": 3,
    "notify_guard": true,
    "notify_actions": true,
    "system_notifications": true
  },
  "subscriptions": {
    "auto_update_enabled": true,
    "auto_update_check_interval": 60,
    "auto_update_retry_delay": 60,
    "snapshot_interval": 300
  },
  "autostart": {
    "enabled": false
  }
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `clash_dir` | 字符串 | Clash Verge 配置目录（找不到时默认自动探测） |
| `controller` | 字符串 | 外部控制接口，`host:port`、`http(s)://…` 或 `unix:///path.sock` |
| `poll_interval` | 数字 | 轮询间隔秒数（`0.2 ~ 60`） |
| `retention_days` | 整数 | 保留天数（`>= 0`，`0` 不清理） |
| `web_host` / `web_port` | 字符串 / 整数 | 看板监听地址与端口（`1 ~ 65535`） |
| `process_matching` | 布尔 | 是否开启应用识别 |
| `db_path` | 字符串 | SQLite 文件路径 |
| `proxy` | 对象 | 代理模式设置，字段见下表（未知字段会被拒绝） |
| `guard` | 对象 | 代理守护设置，字段见下表（未知字段会被拒绝） |
| `alerts` | 对象 | 提醒与系统通知设置，字段见下表（未知字段会被拒绝） |
| `subscriptions` | 对象 | 订阅自动更新与快照调度设置，字段见下表（未知字段会被拒绝） |
| `autostart` | 对象 | 开机自启声明（`enabled` 布尔，默认 `false`；实际安装由 `launchd` 子命令或菜单栏勾选管理） |
| `update_check` | 对象 | 应用内更新检查设置，字段见下表（未知字段会被拒绝） |

`proxy` 字段（代理模式，均可省略）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `mode` | 字符串 | `attached` | `attached`：依附 Clash Verge（现状，默认）；`managed`：托管 mihomo 内核（P2-M1 实验性，见下文「托管代理模式」） |
| `kernel_path` | 字符串 | 空（按需下载） | 手动指定的内核二进制路径；留空时首次启用托管模式自动从 mihomo Releases 下载（sha256 校验）到 `<数据目录>/kernel/bin/` |
| `preferred_region` | 字符串 | 空（不限） | 自动选择优先地区（如 `日本`、`美国`、`香港`；支持中英文地名与常见缩写识别）；看板选择后立即写回 `config.json` 并切换出口，每轮延迟采样后保活，无可用节点时回退全局自动 |

托管代理模式（`proxy.mode = "managed"`，P2-M1 实验性）：

- 本工具自行启动 / 停止 mihomo 内核子进程（锁定 `v1.19.17`，独立进程组，`kernel.lock` 防双内核），通过 localhost 控制接口驱动，统计、守护、看板能力与依附模式完全一致；
- 内核配置由 `config_gen` 生成到 `<数据目录>/kernel/config.yaml`：代理端口从 7899 起自动避让占用，控制接口绑定 127.0.0.1 + 随机端口与 secret（`kernel-info.json`，0600），`proxy-providers` 直接指向订阅 URL，内置保守规则（局域网 / 国内直连、其余走代理）；
- `proxy ensure` / `stop` 语义：managed 的「开启代理」= 启动内核 + 设置系统代理（`networksetup`，需要授权时走管理员授权）；「关闭代理」= 先清系统代理、再停内核（不留悬空指向）；内核崩溃由守护循环按指数退避自动重启，连续失败发提醒；
- `run` / `app` 启动时自动拉起内核、退出时自动停内核并清系统代理；`doctor` 新增 `[6a] 托管模式自检`；`proxy status` 显示当前代理模式；
- 首次启动需联网下载内核（约 12 MB 压缩包）与 geoip 数据；内核日志在 `<数据目录>/kernel/kernel.log`（轮转，不含订阅 URL 与 secret）。订阅管理 / 托管订阅库仍在 P2-M2 规划中（见 `docs/P2-standalone-proxy-feasibility.md`）。

`guard` 字段（均可省略，省略时取默认值）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enabled` | 布尔 | `true` | 是否启用代理守护检测；`false` 时 `run` / `app` 不检测，看板操作返回明确提示 |
| `interval` | 数字 | `30` | 状态检测间隔秒数（`5 ~ 600`） |
| `online_probe` | 布尔 | `true` | 端口监听时是否经代理访问 `test_url` 判断能否联网 |
| `test_url` | 字符串 | `https://www.gstatic.com/generate_204` | 在线探测地址（`http(s)://`），期望返回 204 |
| `latency_threshold_ms` | 整数 | `3000` | 节点延迟阈值，超过视为异常（`100 ~ 60000`） |
| `probe_timeout_ms` | 整数 | `5000` | 单次在线探测 / 节点测速超时（`500 ~ 30000`） |
| `selector_group` | 字符串 | 空（自动） | 指定策略组；留空时自动选择节点数最多的非内置 `Selector` 组 |
| `app_path` | 字符串 | 空（自动） | Clash Verge 应用路径；留空时按候选路径与 `/Applications` 自动查找 |
| `mixed_port` | 整数 | `0`（自动） | 覆盖混合端口（`0 ~ 65535`）；`0` 表示优先取控制接口 `/configs` 的 `mixed-port`，其次配置文件，最后 `7897` |
| `delay_sample_interval` | 整数 | `300` | 节点延迟历史采样间隔秒数（`60 ~ 3600`）；采样结果写入 `node_delays` 表供看板延迟面板展示，失败仅记录不影响守护 |

`guard.policy` 字段（自动守护策略，均可省略，默认全开）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `auto_ensure` | 布尔 | `true` | 检测到「代理未开启」且非用户主动关闭时自动执行开启代理（以 `source=auto` 记录并提醒） |
| `auto_fix` | 布尔 | `true` | 节点异常时自动切换节点 |
| `fix_trigger` | 字符串 | `slow` | 自动修复触发级别：`offline` 仅节点不可用、`slow` 不可用或延迟超过 `latency_threshold_ms`、`never` 不自动切换 |
| `bad_stable_seconds` | 数字 | `90` | 异常稳定持续该秒数后才触发（`0 ~ 3600`，`0` 立即触发），避免瞬时抖动 |
| `fix_cooldown_seconds` | 数字 | `300` | 自动动作（开启代理 / 修复节点）最小间隔（`30 ~ 3600`），与手动切换冷却取更严者 |
| `max_fixes_per_hour` | 整数 | `3` | 自动动作每小时上限（`1 ~ 20`），开启与修复共用计数，不影响手动切换 |
| `respect_manual_stop` | 布尔 | `true` | 用户手动关闭代理成功后，本轮运行期间不再自动开启 |

> 代理守护**不会修改** `verge.yaml` / `clash-verge.yaml` 等 Clash 配置；若 `verge.yaml` 中 `enable_system_proxy=false`，「开启代理」只会提示你在 Clash Verge 设置中打开系统代理。

`update_check` 字段（应用内更新检查，均可省略）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enabled` | 布尔 | `true` | 是否允许看板与 `check-update` 查询 GitHub 最新 Release；`false` 时不发起请求 |
| `check_interval_hours` | 整数 | `24` | 查询结果缓存时长（小时，`1 ~ 168`），过期后再次请求 |

`alerts` 字段（均可省略）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `enabled` | 布尔 | `true` | 是否启用提醒（`false` 时不写提醒记录也不发系统通知） |
| `low_quota_ratio` | 数字 | `0.1` | 余量占总量的比例低于该值时提醒并标记「余量不足」（`0.01 ~ 0.9`） |
| `expire_days` | 整数 | `3` | 距到期不超过该天数时提醒并标记「即将到期」（`1 ~ 60`） |
| `notify_guard` | 布尔 | `true` | 代理状态在「正常 ↔ 异常」之间切换时提醒 |
| `notify_actions` | 布尔 | `true` | 自动 / 手动操作结果与订阅更新失败时提醒 |
| `system_notifications` | 布尔 | `true` | 是否通过 macOS 通知中心（`osascript`）弹出系统通知；`false` 只记录到看板 |

`subscriptions` 字段（均可省略）：

| 字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `auto_update_enabled` | 布尔 | `true` | 是否按 `update_interval` 自动更新到期订阅；仅在 Clash Verge 未运行时执行 |
| `auto_update_check_interval` | 数字 | `60` | 后台巡检间隔秒数（`5 ~ 3600`），同时负责刷新快照与提醒 |
| `auto_update_retry_delay` | 数字 | `60` | 自动更新首次失败后的重试等待秒数（`5 ~ 3600`）；再次失败则提醒并退避 30 分钟 |
| `snapshot_interval` | 数字 | `300` | 订阅流量快照的最短写入间隔秒数（`30 ~ 86400`），数值变化时立即写入 |

### 环境变量

| 变量 | 说明 |
| --- | --- |
| `CVTM_DATA_DIR` | 覆盖数据目录（数据库与默认配置的位置） |
| `CVTM_CLASH_DIR` | 覆盖 Clash Verge 配置目录 |
| `CVTM_CONFIG` | 指定应用配置文件路径 |
| `CVTM_CONTROLLER` | 覆盖控制接口地址 |
| `CVTM_SECRET` | 覆盖控制接口的 `secret`（不写入任何文件） |

优先级：**命令行参数 > 环境变量 > 应用配置 > 默认值**。

---

## 隐私边界

| 采集并存储 | 不采集 / 不存储 |
| --- | --- |
| 连接建立时间、最近观察时间、是否活跃、结束时间 | 网页内容、请求 / 响应体 |
| 应用 / 工具的可读名称（如 `Google Chrome`） | 完整可执行路径、系统用户名、PID |
| 目标网站域名或 IP 字面量（如 `www.workbuddy.cn`） | URL 路径、查询串、协议、端口、账号密码 |
| 代理出口节点名、策略组名、所属订阅名 | Clash 配置中的节点服务器地址、密码、UUID 等 |
| 网络类型（`tcp` / `udp`）、连接类型（`HTTP`、`TLS` 等）、命中规则名 | Clash 控制接口的 `secret`（仅内存持有，脱敏显示） |
| 上传 / 下载累计字节数 | 任何可识别到具体网页行为的 Cookie、Token、Header |

其他保护措施：

- `secret` 仅存在于内存中的 `ClashEndpoint`（`repr=False`），`doctor` 与接口只显示「已读取（不显示）」，状态接口不含 `secret` 字段。
- 应用识别结果经过规范化：macOS 取最外层 `.app` 包名（嵌套 Helper 会归并到主应用），其它平台取可执行文件 basename 并去掉 `.exe` / `.AppImage`；超长名称截断为 64 字符。
- 看板首页附带严格 CSP（`default-src 'self'`、`connect-src 'self'` 等）、`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`Cache-Control: no-store`。
- 所有看板与统计接口只读；写接口只有三个：`POST /api/proxy/action`（代理守护手动操作）、`POST /api/subscriptions/action`（订阅管理）与 `POST /api/guard/policy`（守护策略热更新），都必须携带页面注入的随机 `X-CVTM-Token`（`hmac.compare_digest` 校验）、同源 `Origin` 与 `Sec-Fetch-Site`、`Content-Type: application/json`，请求体不超过 4096 字节；其他路径或方法的写请求统一返回 `405`。
- 代理守护只读取系统网络服务的代理开关、Clash `/configs`、`/proxies` 与节点延迟；不修改任何 Clash 配置文件；关闭系统代理只切换「启用开关」，保留服务器与端口字符串（可逆）。
- 订阅管理只读写 Clash Verge 的 `profiles.yaml` 与 `profiles/*.yaml`，且仅在用户通过看板（或测试）显式触发 `add` / `update` / `activate` / `delete` / `restore`、或后台自动更新调度触发 `update` 时写盘；写入前把原文件备份到 `<数据目录>/profile-backups/`（最多保留 20 份）。订阅地址（含访问令牌）只出现在 `profiles.yaml` 与 `POST /api/subscriptions/action` 的请求体中，接口响应只返回 `url_host`，日志只记录操作类型、订阅名称 / uid、结果码与结果说明，不记录订阅地址、User-Agent 原文或订阅内容。
- 订阅流量快照表 `subscription_snapshots` 只保存 `uid`、时间、已用 / 总量 / 到期数值；提醒表 `notifications` 只保存类别、级别、标题、正文与去重键（`sub_low:<uid>` 等），正文只含订阅名称、流量 / 时间与结果说明，不含订阅地址、节点服务器、账号或网页内容。系统通知经由本机 `osascript` 发送给通知中心，不经过网络。
- 代理守护事件表 `guard_events` 只记录操作类型、结果码、中文结果说明、策略组 / 节点名与延迟等元数据，不记录任何账号、密码或网络内容。
- 页面所有动态文本都经过 HTML 转义后再插入 DOM，避免订阅节点名、域名等元数据形成注入。
- CSV 导出对以 `= + - @ \t \r` 开头的单元格加 `'` 前缀，防止表格软件公式注入。
- 应用运行日志 `app.log` 只记录采集器状态、代理状态变化 / 操作结果、看板页面加载与错误摘要，不记录 `secret`、访问网址、进程路径或连接明细。
- 数据只写入本机 SQLite 文件，不上传任何远端。

---

## 工作原理

```
Clash Verge (Mihomo)                 clash-traffic-monitor                        浏览器
┌─────────────────────┐   GET /connections   ┌──────────────────────────┐   HTTP(127.0.0.1)  ┌──────────┐
│ 连接表 + 累计字节   │ ◄─────────────────── │ collector.py 轮询(1s)    │ ◄───────────────── │ 看板页面 │
│ find-process-mode   │ ───────────────────► │  → normalize.py 规范化   │   JSON / CSV       │ index.html│
└─────────────────────┘  PATCH /configs     │  → subscriptions.py 归属 │                    └──────────┘
        ▲                 (always)           │  → storage.py SQLite WAL │
        │                                    └────────────┬─────────────┘
   profiles.yaml + profiles/*.yaml                       │
   （读取订阅 → 节点映射）                     analytics.py 统计口径（总览/趋势/排行/明细/CSV）
```

1. **配置发现**：`config.py` 定位 Clash Verge 配置目录，按优先级生成控制接口候选：显式 `controller` → 服务模式 Unix 套接字 → 配置中的 `external-controller-unix` → 配置中的 `external-controller`；`secret` 从 `clash-verge.yaml` / `config.yaml` 读取。
2. **连接采集**：`collector.py` 每秒请求 `/connections`，解析每条连接的 `id`、`start`、`upload`、`download`、`chains`、`rule` 与 `metadata`。
3. **元数据规范化**：`normalize.py` 只保留应用名、目标域名 / IP、协议类型、规则名；`subscriptions.py` 把 `chains[0]`（出口节点）映射到所属订阅。
4. **增量存储**：`storage.py` 按连接 `id` UPSERT：字节数取历史最大值（只增不减），`started_at` 取最早值；本快照中消失的活跃连接被标记为已结束（`ended_at = last_seen_at`）。
5. **应用识别**：采集器启动时及每 15 秒检查 `/configs` 的 `find-process-mode`，不是 `always` 就通过 `PATCH /configs` 临时开启（不修改你的配置文件；切换配置或重启 Clash 后会自动重设）。
6. **统计与展示**：`analytics.py` 统一所有统计口径，`web.py` 暴露只读 JSON / CSV 接口，`static/index.html` 每 5 秒（可关闭）自动刷新。
7. **菜单栏应用**：`app` 在同一进程内启动采集线程、看板线程与 `NSApplication` 主循环（`menubar.py`）；采集器每轮按全库累计字节增量计算实时上传 / 下载速率并写入 `meta`，经 `/api/status` 的 `rates` 暴露给菜单栏与浮层状态；单实例锁（`instance.py`，数据目录 `app.lock`）保证重复启动只会唤起已有实例，`app` / `run` / `collect` 另共用 `collector.lock`，同一数据目录同时只允许一个采集实例。
8. **代理守护**：`guard.py` 的 `ProxyGuard` 在 `run` / `app` 中每 30 秒采样一次：控制接口 `/configs` 读取混合端口与 `tun.enable` → 端口是否监听 → `networksetup` 读取系统代理是否指向 `127.0.0.1:<端口>` → 经该端口访问测试地址是否 HTTP 204 → `/proxies` 取当前策略组与节点；TUN 开启且内核运行时视为 `proxy_active=true`；系统状态探测异常时快照 `degraded=true`、`level=unknown`，自动策略暂停；结果写入 `meta.guard_status` 并由 `/api/proxy/status` 暴露。同步执行器 `execute()` 与后台执行器 `start_action()` 执行 `ensure / fix / stop`（`system_control.py` 负责进程退出与重启、系统代理开关、联网探测；`stop` 在 TUN 生效时拒绝并提示在 Clash Verge 中关闭 TUN），每次动作写入 `guard_events`；`proxy` 子命令、看板面板与菜单栏菜单共用同一执行器。手动关闭标记持久化在 `meta.guard_manual_stop`（跨重启生效，手动开启或状态恢复 `ok` 时清除）。每轮采样后执行一次策略巡检 `policy_tick()`：`guard.policy` 允许时，「代理未开启」稳定持续后自动 `ensure`、「节点不可用 / 延迟超标」稳定持续后自动 `fix`（均以 `source=auto` 记录并接入提醒），带防抖、共用冷却与每小时上限，达到上限时发一次 warn 提醒；策略可由看板开关经 `POST /api/guard/policy` 热更新并写回 `config.json`。
9. **订阅管理**：`profiles.py` 的 `ProfilesService` 读取 `profiles.yaml` / `profiles/*.yaml` 生成脱敏快照（`GET /api/subscriptions`）；`start_action()` 校验参数后由后台线程执行 `add / update / activate / delete`：新订阅与更新均先下载解析校验再进入写盘流程，写盘时按需退出 Clash Verge GUI → 备份 → 原子写 → 重新启动 GUI，结果与错误码记录在 `last_action`，由看板 1.5 秒轮询展示。

更详细的模块职责、数据表结构、接口契约与算法说明见 [docs/DESIGN.md](docs/DESIGN.md)。

---

## 统计口径

全站（看板、Web API、CLI 导出）使用同一套口径，保证**逐字节对账**：

1. **时间归属**：每条连接的全部字节按 `started_at`（连接建立时间，本地时区）归入时间桶。因此：
   `趋势各桶之和 = 排行各项之和 = 明细各行之和 = 总览总流量`。
2. **累计字节**：记录的是监控观察期间看到的连接累计值。首次观察时已存在的连接会带上它自建立以来的累计字节，之后随连接活跃持续更新；字节数只增不减。
3. **流量分类**（互斥且加总等于总流量）：
   - **代理流量**：出口节点不是 `DIRECT` / `PASS` / `COMPATIBLE` / `REJECT` / `REJECT-DROP` / `REJECT-TINYGIF` 等内置目标；
   - **直连流量**：出口节点为 `DIRECT` / `PASS` / `COMPATIBLE`；
   - **拦截流量**：出口节点为 `REJECT*`。
4. **未识别应用流量**：`app = 未知应用` 的流量（通常是应用识别开启前已建立的连接，或系统进程），它不是与上面三类并列的第四类，而是横切统计，界面中会注明。
5. **占比**：`share = 该项总流量 / 当前筛选范围总流量`，保留 6 位小数，界面按 1 位小数百分比显示（极小值显示 `<0.1%`）。
6. **趋势粒度**：支持 `5m` / `30m` / `1h` / `6h` / `1d` 与 `auto`；`auto` 规则：`≤2h → 5m`、`≤12h → 30m`、`≤48h → 1h`、`≤14d → 6h`、更长 → `1d`。空桶补零；单次响应最多 4000 个桶，超出提示选择更粗粒度。夏令时切换日按真实时间桶枚举（春季跳过不存在的小时、秋季重复的小时生成两个不同时间戳的桶），不会重复计数或漏计。
7. **活跃 / 已结束**：仍出现在最近一次快照中为「活跃」；从快照消失即为「已结束」，`结束时间` 取最后一次观察到的时间。
8. **保留策略**：每 6 小时清理一次超过保留天数且已结束的记录；活跃连接永不清理。

---

## 本地看板

启动 `run` 后访问 `http://127.0.0.1:8787/`：

- **顶部状态**：采集器是否存活、Clash 是否连通、内核版本、控制接口类型（Unix 套接字 / HTTP）、应用识别状态、最近采集时间与耗时；异常时给出明确原因。
- **视图导航**：顶栏下方提供「监控面板 / 订阅管理 / 流量看板」三个视图（`aria-current` 标记当前项，选择结果写入 `localStorage`），切换时按需渲染并保持 5 秒自动刷新；页脚隐私说明常驻。
- **监控面板（默认视图）**：代理守护面板（见下）+ 监控概览卡片：采集状态（Clash 版本、控制接口、最近采集、轮询间隔、连接记录数、数据库大小与保留期）、当前订阅（来源主机、当前节点、节点 / 策略组、已用 / 总量、到期与更新时间）、代理守护摘要、当前筛选范围的流量概览（总量、上传 / 下载、代理 / 直连占比、连接数）、各订阅余量进度条（余量低于 `alerts.low_quota_ratio` 时进度条变为警示色）、最近提醒（最多 8 条，警告级别高亮）与最近动态（合并代理守护事件与最近一次订阅操作结果）。
- **订阅管理**：状态条显示 Clash Verge 运行状态、订阅数量与当前订阅；「新增订阅」表单（名称、订阅地址、可选 User-Agent）在浏览器端先做必填与协议校验，提交后服务端拉取解析并写入；订阅卡片展示当前徽章、类型、余量 / 到期徽章、来源主机、流量进度条、近 30 天消耗曲线、日均消耗与「预计可用 N 天」、节点 / 策略组、当前节点、更新时间、更新间隔 / 自动更新、到期时间与解析异常提示；操作按钮 `更新订阅 / 设为当前 / 删除` 在忙碌时禁用并按 1.5 秒轮询结果，`删除` 需 5 秒内再次点击「确认删除」才提交，当前订阅不可删除；操作记录（成功 / 失败及原因）显示在表单下方提示条。底部「备份与恢复」面板列出近期备份（目标文件、类型、时间、大小），点击「恢复此备份」变为「确认恢复」后再次点击才提交，5 秒内未确认自动复位。
- **代理守护面板**：显示代理级别（代理正常 / 代理未开启 / 已开启但无法联网 / 未知）、提示文案与事实项（Clash Verge 运行状态、系统代理是否指向端口、端口监听、经代理联网及延迟、控制接口、当前节点与策略组、手动关闭标记）；按状态显示「重新检测 / 开启代理 / 一键修复 / 关闭代理」按钮，执行中禁用并显示进度，动作完成后自动轮询结果；「关闭代理」需在两段式确认（5 秒内再次点击「确认关闭代理」）后才会执行；面板底部列出最近 4 条代理操作记录。`serve` 模式或守护未运行时显示「代理守护未运行」并回退到上次保存的状态（不可操作）。
- **筛选区**：时间范围（`1 小时 / 6 小时 / 24 小时 / 7 天 / 30 天 / 全部 / 自定义`）、订阅、代理节点、网站、应用 / 工具、搜索框（防抖）、趋势粒度、排行条数、重置。所有筛选同时作用于总览、趋势、排行、明细与导出。
- **核心指标**：总流量（上传 / 下载）、代理流量、直连流量、未知应用流量、连接记录数（活跃数）、代理节点数。
- **流量趋势**：下载 / 上传堆叠柱状图；悬停显示时间与三项数值；聚焦后可用 `←` `→` `Home` `End` 逐点查看，`Esc` 退出；图表可访问性摘要与「统计口径说明」折叠面板。
- **订阅流量分布 & 流量构成**：按订阅的上传 / 下载 / 占比进度条；代理 / 直连 / 拦截构成条与未知应用提示。
- **流量排行**：`代理节点 / 订阅 / 网站 / 应用 / 工具` 四个标签页（支持方向键切换），点击任一条目即可按该维度筛选，再次点击取消。
- **连接明细**：时间（可排序）、应用 / 工具、网站、代理节点、订阅、上传（可排序）、下载（可排序）、合计（可排序）、状态；分页与每页条数切换；`导出 CSV` 继承当前筛选与排序。
- **自动刷新**：默认每 5 秒刷新一次，可随时关闭；悬停 / 聚焦图表期间会延迟图表重绘，明细表中选中文字时会暂停替换表格，避免打断查看与复制；轮询刷新不会重播柱状动画。
- **响应式与无障碍**：移动端明细自动切换为卡片布局、无横向溢出；跳转链接、语义化标题与表格标题、`aria-pressed` / `aria-sort` / `aria-current` / `aria-live`、可见焦点样式，并尊重 `prefers-reduced-motion` 与深浅色偏好。

---

## Web API

除写接口（`POST /api/proxy/action`、`POST /api/subscriptions/action`、`POST /api/guard/policy`）外，所有接口仅支持 `GET`，只绑定本机回环地址。错误统一返回 `{"error": "说明"}`（写接口部分错误附 `code`）：参数不合法 `400`、未知接口 `404`、方法不允许 `405`、存储暂时不可用 `503`；写接口另有 `403`（令牌 / 来源校验失败）、`409`（已有操作正在进行）、`413`（请求体过大）、`415`（Content-Type 不符）。

| 接口 | 查询参数 | 说明 |
| --- | --- | --- |
| `GET /` | — | 单文件看板页面（响应时注入本次启动的随机 CSRF token） |
| `GET /api/status` | — | 采集器心跳、Clash 连接、应用识别、存储统计与实时速率 `rates{upload_bps, download_bps}` |
| `GET /api/options` | — | 筛选项：订阅 / 节点 / 网站 / 应用及各总流量 |
| `GET /api/overview` | 筛选参数 | 总览、分类占比、订阅分布 |
| `GET /api/trend` | 筛选参数 + `interval=auto\|5m\|30m\|1h\|6h\|1d` + `compare=1` | 趋势时间桶（含补零）与峰值；`compare=1` 时附带上一等长周期总量与环比 `compare{since,until,totals,delta_bytes,delta_ratio}` |
| `GET /api/rankings` | 筛选参数 + `limit=1..100` | 节点 / 订阅 / 网站 / 应用排行（含 `avg_bytes`、`prev_total`、`delta_ratio` 与长尾 `others` 合计） |
| `GET /api/details` | 筛选参数 + `page`、`page_size=1..200`、`sort=time\|upload\|download\|total`、`order=asc\|desc` | 分页连接明细 |
| `GET /api/export.csv` | 筛选参数 + `sort`、`order` | 导出 CSV（UTF-8 带 BOM，`Content-Disposition: attachment`） |
| `GET /api/report` | `kind=day\|week`、`date=YYYY-MM-DD`、`top=1..20`、`format=json\|md\|csv` | 日报 / 周报：自然日或自然周（周一起始，按本地时区）汇总、环比与 TopN；`md` / `csv` 作为附件下载 |
| `GET /api/update` | — | 应用内更新检查：返回当前版本、最新 Release、是否有更新与 Release 链接（24 小时缓存，失败静默） |
| `GET /api/proxy/status` | — | 代理守护状态快照（含自动守护策略 `policy`；`current_node` 为沿策略组链解析的实际出口节点，并附 `current_region` / `current_status` / `current_latency_ms` / `selection_mode` / `preferred_region` / `regions`） |
| `GET /api/proxy/delays` | — | 节点延迟面板数据：各节点地区、最新延迟、近 7 天按小时聚合历史（均值 / 最低 / 最高）、成功率与最近采样时间 |
| `POST /api/proxy/action` | — | 手动代理操作（写接口，见下） |
| `POST /api/proxy/select` | — | 节点选择（写接口）：`{"node": "日本03"}` 手动选中具体节点、`{"region": "日本"}` 选该地区最快节点、`{"auto": true}` 恢复自动选择 |
| `POST /api/proxy/preference` | — | 设置自动选择优先地区（写接口）：`{"preferred_region": "日本"}` 立即生效并写回 `config.json`，空字符串表示不限 |
| `POST /api/guard/policy` | — | 更新自动守护策略（写接口）：请求体为 `guard.policy` 字段的子集，立即热生效并写回 `config.json`，返回 `200 {"policy": {...}}`；未知字段 / 非法值返回 `400`（`code: "bad_params"`），守护未运行返回 `503` |
| `GET /api/subscriptions` | — | Clash Verge 订阅状态快照：当前订阅、各订阅元数据 / 流量 / 预测、备份列表、提醒阈值与自动更新状态（见下） |
| `POST /api/subscriptions/action` | — | 订阅管理操作 `add` / `update` / `activate` / `delete` / `restore`（写接口，见下） |
| `GET /api/notifications` | — | 最近 30 条提醒记录与提醒开关（见下） |

**筛选参数**：`range`（`1h` / `6h` / `24h` / `7d` / `30d` / `90d` / `all`，默认 `24h`）、`since` / `until`（ISO-8601 或 epoch 秒 / 毫秒；提供任意一个即进入自定义窗口，`until` 缺省为当前时间）、`subscription`、`node`、`site`、`app`（精确匹配，最长 200 字符）、`search`（在应用 / 网站 / 节点 / 订阅中不区分大小写子串匹配，最长 100 字符）。

`/api/overview` 响应示例：

```json
{
  "range": {"since": 1787000000000, "until": 1787086400000},
  "totals": {"upload": 1000, "download": 2000, "total": 3000, "connections": 8, "active": 2},
  "proxied": {"upload": 600, "download": 1200, "total": 1800, "connections": 4, "nodes": 2, "share": 0.6},
  "direct": {"upload": 400, "download": 800, "total": 1200, "connections": 3, "share": 0.4},
  "blocked": {"upload": 0, "download": 0, "total": 0, "connections": 1, "share": 0.0},
  "unknown_app": {"upload": 200, "download": 300, "total": 500, "connections": 2, "share": 0.166667},
  "subscriptions": [
    {"key": "宝妈云", "connections": 4, "active": 1, "upload": 600, "download": 1200, "total": 1800, "share": 0.6, "is_proxied": true}
  ]
}
```

CSV 列：`时间, 应用/工具, 访问网站, 代理节点, 订阅, 上传(字节), 下载(字节), 合计(字节), 状态, 网络, 连接类型, 规则, 结束时间`。

### 代理守护接口

**`GET /api/proxy/status`** 返回代理守护状态（`/api/status` 的顶层结构保持不变）：

```json
{
  "running": true,
  "enabled": true,
  "mode": "monitor",
  "checked_at": 1798565202207,
  "level": "ok",
  "summary": "代理正常",
  "hint": "系统代理已生效，经代理联网正常（120 ms）。",
  "gui_running": true,
  "core_running": true,
  "port_listening": true,
  "system_proxy_on": true,
  "system_proxy_services": ["Ethernet"],
  "api_listening": true,
  "online": true,
  "http_code": 204,
  "latency_ms": 120,
  "vpn_on": true,
  "ok": true,
  "mixed_port": 7897,
  "selector_group": "宝妈云",
  "current_node": "日本03",
  "node_count": 12,
  "suppressed": false,
  "error": null,
  "action": null,
  "last_action": null,
  "events": []
}
```

- 级别 `level`：`ok`（系统代理已生效且经代理联网正常）/ `offline`（系统代理已生效但经代理无法联网）/ `off`（系统代理或端口未就绪）/ `unknown`（守护未运行或已关闭）。
- `action` 为正在执行的操作（`{running, kind, started_at, message, source}` 或 `null`）；`last_action` 为最近一次操作结果；`events` 为最近 5 条操作记录。
- 守护未运行（如 `serve` 模式）时返回 `running=false`、`level=unknown`、`summary="代理守护未运行"`，其余字段回退到 `meta.guard_status` 中上次保存的状态，并附 `events`。

**`POST /api/proxy/action`** 触发一次手动操作。请求体为 JSON 对象 `{"action": "check|ensure|fix|stop", "confirm": true|false}`（`confirm` 仅对 `stop` 必要）。成功返回 `202 {"accepted": true, "action": "..."}`。

必须满足的安全校验（按顺序）：

1. 请求头 `X-CVTM-Token` 必须等于看板页面 `<meta name="cvtm-token">` 中由本次服务启动时生成的随机 token，否则 `403`；
2. 存在 `Origin` 时必须在白名单内（`http://127.0.0.1:<port>` / `http://localhost:<port>` / `http://[::1]:<port>`），否则 `403`；
3. 存在 `Sec-Fetch-Site` 时只允许 `same-origin` 或 `none`，否则 `403`；
4. `Content-Type` 必须为 `application/json`，否则 `415`；
5. 请求体必须是长度不超过 4096 字节的非空 JSON 对象，否则 `400` / `413`；
6. 服务未运行代理守护（`serve` 模式）时返回 `503`；守护被禁用返回 `400`（`code: "disabled"`）；
7. `action` 只接受 `check` / `ensure` / `fix` / `stop`，否则 `400`；`stop` 未带 `confirm: true` 返回 `400`（`code: "confirm_required"`）；已有操作进行中返回 `409`（`code: "busy"`）。

### 订阅管理接口

**`GET /api/subscriptions`** 返回订阅状态快照（由 `profiles.py` 读取 `profiles.yaml` 与 `profiles/*.yaml` 生成，**不包含订阅地址原文与访问令牌**）：

```json
{
  "available": true,
  "reason": null,
  "current_uid": "RJcxKy7emRal",
  "clash_running": true,
  "profiles": [
    {
      "uid": "RJcxKy7emRal",
      "name": "宝妈云",
      "type": "remote",
      "is_current": true,
      "file": "RJcxKy7emRal.yaml",
      "url_host": "static.mp4dns.online",
      "node_count": 12,
      "group_count": 3,
      "selected": [{"name": "宝妈云", "now": "日本02"}],
      "upload": 17716740096,
      "download": 152786227968,
      "used": 170669332115,
      "total": 322122547200,
      "remaining": 151453215085,
      "expire": 0,
      "updated": 1798731025,
      "update_interval": 1440,
      "allow_auto_update": true,
      "parse_error": null,
      "forecast": {
        "daily_used": 1583333333,
        "days_left": 5.4,
        "history": [{"at_ms": 1798700000000, "used": 12000000000}],
        "sample_span_seconds": 259200
      },
      "low_quota": false,
      "expiring_soon": false
    }
  ],
  "backups": [
    {
      "name": "profiles-1798700000000-1.yaml",
      "target": "profiles.yaml",
      "kind": "profiles",
      "stamp_ms": 1798700000000,
      "mtime": 1798700000000,
      "size": 838
    }
  ],
  "alerts": {
    "enabled": true,
    "low_quota_ratio": 0.1,
    "expire_days": 3,
    "notify_guard": true,
    "notify_actions": true,
    "system_notifications": true
  },
  "auto_update": {"enabled": true, "running": true},
  "busy": false,
  "action": null,
  "last_action": null,
  "generated_at": 1798731026000
}
```

- `profiles` 只包含 `type` 为 `remote` / `local` 的订阅条目（`merge` / `script` / `rules` 等片段不列出）；`url_host` 仅为 `host[:port]`。
- `used = upload + download`；`remaining` 仅在 `total > 0` 时为 `max(0, total - used)`，否则为 `null`。
- 流量与到期来自 `profiles.yaml` 的 `extra{upload,download,total,expire}`（由 Clash Verge 更新订阅时记录）；`expire` / `updated` 为 Unix 秒，`0` 表示无到期。
- `forecast`：`daily_used` 为近 7 天按快照线性折算的日均消耗（字节 / 天，样本跨度不足 1 小时或快照不足时为 `null`）；`days_left` 为 `remaining / daily_used`（保留 1 位小数，`remaining` 未知或日均消耗为 0 时为 `null`）；`history` 为近 30 天快照（最多 40 个点，`{at_ms, used}`），`sample_span_seconds` 为参与计算的样本跨度。`used` 回退（套餐重置或换订阅）时只统计回退后的点。
- `low_quota`：`total > 0` 且 `remaining / total < alerts.low_quota_ratio`；`expiring_soon`：`expire > 0` 且距到期不超过 `alerts.expire_days` 天。
- `backups` 为 `<数据目录>/profile-backups/` 中文件名符合 `<stem>-<毫秒>-<序号>.yaml` 的备份（新→旧，最多 50 条），`kind` 为 `profiles`（`stem == "profiles"`）或 `subscription`，`target` 为对应订阅文件名。
- `auto_update`：`enabled` 为配置开关，`running` 表示后台调度线程是否存活（`run` / `serve` / `app` 模式均启动）。
- `available=false` 时 `reason` 给出原因（如「订阅管理未启用：未找到 Clash Verge 配置目录」），`profiles` 为空。
- `action` 为正在执行的操作（`{kind, uid, name, source, started_at}` 或 `null`），`source` 为 `web` / `cli` / `auto`；`last_action` 为最近一次结果 `{kind, ok, code, message, uid, name, source, finished_at}`。

**`POST /api/subscriptions/action`** 触发一次订阅操作，成功返回 `202 {"accepted": true, "action": "add"}`，结果通过轮询 `GET /api/subscriptions` 的 `last_action` 读取。

| `action` | 请求体字段 | 说明 |
| --- | --- | --- |
| `add` | `name`（必填，≤80 字符）、`url`（必填，`http` / `https`，≤2048 字符）、`user_agent`（可选，≤256 字符） | 服务端下载并解析订阅（须为含 `proxies` 或 `proxy-providers` 的 YAML，≤8 MB，15 秒超时），写入 `profiles/<uid>.yaml` 并在 `profiles.yaml` 中追加条目（默认不切换为当前） |
| `update` | `uid` | 用 `option.user_agent`（缺省 `clash.meta`）重新下载订阅，覆盖订阅文件并刷新 `updated` 与 `extra` 流量信息 |
| `activate` | `uid` | 把 `profiles.yaml` 的 `current` 设为该订阅 |
| `delete` | `uid`、`confirm: true` | 删除条目与订阅文件；`confirm` 不为 `true` 返回 `400`（`code: "confirm_required"`）；当前订阅返回 `400`（`code: "in_use"`） |
| `restore` | `backup`（备份文件名，须匹配 `<stem>-<毫秒>-<序号>.yaml`）、`confirm: true` | 从 `profile-backups/` 恢复 `profiles.yaml` 或订阅文件；`confirm` 不为 `true` 返回 `400`（`code: "confirm_required"`）；文件名不合法 `bad_params`；备份不存在或对应订阅已删除 `not_found`；内容无法解析或类型不符 `bad_backup`；恢复前先备份当前配置 |

安全校验与代理操作相同：`X-CVTM-Token` → `Origin` → `Sec-Fetch-Site` → `Content-Type` → 请求体 ≤4096 字节 JSON 对象；随后业务校验，`busy` 返回 `409`，服务不可用返回 `503`，其余 `ProfilesError`（`bad_action` / `bad_params` / `confirm_required` / `not_found` / `unsupported` / `bad_content` / `fetch_failed` / `too_large` / `in_use` / `quit_failed` / `restart_failed` / `bad_backup` / `restore_failed` / …）返回 `400` 并附 `code`。

写盘流程：若 Clash Verge GUI 正在运行，先退出 GUI（`osascript quit`，8 秒超时；退出失败则中止且不改任何文件）→ 备份 `profiles.yaml`（及被覆盖 / 删除 / 恢复的订阅文件）到 `<数据目录>/profile-backups/` → 原子写（临时文件 + `os.replace`）→ 重新启动 Clash Verge 并最多等待 20 秒确认启动；GUI 未运行时只写盘，结果消息注明「修改将在下次启动时生效」。订阅地址仅在 `add` 的请求体与 `profiles.yaml` 的条目中出现，不写入日志、数据库、看板响应或页面。

**自动更新调度**：`run` / `serve` / `app` 启动后台线程，每 `subscriptions.auto_update_check_interval` 秒调用一次巡检：先刷新订阅状态（记录快照、计算预测、触发余量 / 到期提醒），再在 `auto_update_enabled=true` 且 Clash Verge **未运行** 时，对 `allow_auto_update=true`、`update_interval > 0`、`updated > 0` 且已到期（或处于首次失败后的重试时刻）的远程订阅发起 `update`（`source="auto"`）。Clash Verge 运行期间跳过（由 Clash Verge 自行更新，避免与 GUI 的内存副本冲突）。自动更新首次失败不提醒并在 `auto_update_retry_delay` 秒后重试一次，第二次失败才写入提醒并退避 30 分钟，成功后退避与失败计数清零；已有操作进行中时本轮巡检中止。

其它路径的 `POST` 与任意路径的 `PUT` / `PATCH` / `DELETE` 仍返回 `405 {"error": "只支持只读 GET 请求"}`。

### 提醒接口

**`GET /api/notifications`** 返回最近 30 条提醒（新→旧，不含去重键）：

```json
{
  "enabled": true,
  "items": [
    {
      "id": 12,
      "at_ms": 1798731025000,
      "kind": "subscription",
      "level": "warn",
      "title": "订阅「宝妈云」即将到期",
      "message": "到期时间 2027-01-03（还剩 3 天）"
    }
  ],
  "generated_at": 1798731026000
}
```

- `level`：`info` / `warn` / `err`；`kind`：`subscription`（余量 / 到期）、`guard`（状态切换）、`guard_action`（代理操作结果）、`subscription_action`（订阅操作 / 自动更新结果）。
- 提醒规则与冷却：余量不足 12 小时、即将到期 24 小时、代理状态切换 10 分钟、代理操作结果 5 分钟、订阅操作 / 自动更新失败 2 分钟（同一 `dedupe_key` 冷却期内不重复记录也不重复弹通知；冷却状态持久化，重启后仍生效）；`restore` 成功与自动来源的成功操作会记录 `info` 提醒，普通手动成功不提醒。
- `alerts.enabled=false` 时只返回空列表与 `enabled=false`。
- 提醒卡与菜单栏摘要均以最近 20 条提醒为准：存在 24 小时内的 `warn` / `err` 时菜单栏标题追加 `⚠`。

---

## 数据存储

- 默认路径：macOS `~/Library/Application Support/clash-verge-traffic-monitor/traffic.db`；Linux `~/.local/share/clash-verge-traffic-monitor/traffic.db`；Windows `%LOCALAPPDATA%\clash-verge-traffic-monitor\traffic.db`（可用 `--db`、`db_path`、`CVTM_DATA_DIR` 覆盖）。
- SQLite 开启 WAL 与 `busy_timeout=5000`，支持采集进程与看板进程同时访问同一数据库。
- `connections` 表：`id`（主键）、`started_at`、`first_seen_at`、`last_seen_at`、`ended_at`、`active`、`app`、`site`、`proxy_node`、`proxy_group`、`subscription`、`network`、`connection_type`、`rule`、`chains_json`、`upload_bytes`、`download_bytes`、`updated_at`；在时间、订阅、节点、网站、应用、活跃状态上建立索引。
- `meta` 表：运行状态键值（JSON），包括采集器启停时间、最近轮询结果、错误信息、应用识别状态、控制接口类型、内核版本、保留天数，以及代理守护的 `guard_status`（最近一次检测快照）与 `guard_switch_history`（最近 1 小时内的节点切换时间戳）。
- `guard_events` 表：代理守护操作记录——`id`、`at_ms`、`kind`（`ensure` / `fix` / `stop` / `switch`）、`ok`、`code`（结果码）、`message`（中文结果说明）、`detail_json`（策略组、节点、延迟等元数据）；随保留策略一并清理。
- `subscription_snapshots` 表：订阅流量历史快照——`id`、`uid`、`at_ms`、`used`、`total`、`expire`，`UNIQUE(uid, at_ms)`，按 `(uid, at_ms)` 建索引；`used / total` 变化时立即写入，否则至少间隔 `subscriptions.snapshot_interval` 秒记录一次；用于近 30 天消耗曲线与日均消耗 / 可用天数预测；随保留策略清理。
- `notifications` 表：提醒记录——`id`、`at_ms`、`kind`、`level`（`info` / `warn` / `err`）、`title`、`message`、`dedupe_key`（冷却去重用，不出现在接口响应中），按时间与 `(dedupe_key, at_ms)` 建索引；随保留策略清理，并最多保留最近 500 条。
- 数据库结构版本由 `meta.schema_version` 记录；新增表使用 `CREATE TABLE IF NOT EXISTS` 自动迁移，遇到高于当前程序支持的版本会拒绝打开并提示，避免误写。
- 菜单栏应用在同一数据目录额外使用 `app.lock`（单实例锁）与 `app.log`（打包模式运行日志），不写入连接数据。
- `profile-backups/`：订阅管理每次写盘前的备份（`<原文件名>-<毫秒时间戳>-<序号>.yaml`，保留最近 20 份，按前缀裁剪），仅用于误操作恢复，不包含在数据库内；看板「备份与恢复」面板可直接从这些备份恢复。

---

## 异常处理与故障排查

| 现象 | 处理方式 |
| --- | --- |
| 未找到 Clash Verge 配置目录 | `doctor` 给出明确提示；`run` 仍可启动看板展示历史数据，采集线程持续重试；可用 `--clash-dir` / `CVTM_CLASH_DIR` 指定 |
| 所有控制接口不可用 | 采集器按指数退避重试（上限 5 秒），界面状态显示「Clash 未连接」与最近错误；已有数据不受影响 |
| 采集请求失败 / 超时 | 不写入/不归档任何连接，只记录 `last_error` 与连续失败次数；连续 2 次失败后重新探测控制接口；恢复后自动清零并重新探测 |
| `/connections` 返回异常数据 | 单条连接解析异常会被跳过并计入 `last_skipped`，其余连接正常入库；非列表 / 非对象的 `connections` 视为接口格式异常 |
| 存储写入失败 | 该轮采集标记为失败并记录错误，不修改已有数据；看板接口返回 `503` 与友好提示 |
| `find-process-mode` 无法修改 | 记录「开启失败」，采集继续；看板提示可通过 Clash Verge 设置把 `find-process-mode` 改为 `always` |
| 端口被占用 | 启动时提示「无法监听 127.0.0.1:8787…」，可用 `--port` 更换 |
| 本地看板接口异常 | 页面顶部显示错误横幅与「重试」按钮；单个面板失败不影响其它面板展示 |
| 配置错误 | `config.json` 非法 JSON、未知字段、类型或范围不合法都会在启动阶段报错退出，并指出具体字段 |
| 订阅文件损坏 / 路径越界 | 单个订阅文件解析失败只跳过该订阅并记录警告；`profiles` 目录之外的路径一律拒绝 |
| 菜单栏图标显示「Clash 未连接」 | 与 `run` 相同：检查 Clash Verge 是否运行、控制接口能否访问；点击图标仍可查看历史数据，恢复后自动重连并显示速率 |
| 打包应用无界面或启动即退出 | 查看 `~/Library/Application Support/clash-verge-traffic-monitor/app.log` 最后几条记录；确认数据目录可写、没有同时运行另一个采集器 |
| `app` 子命令提示需要 PyObjC | 安装可选依赖 `pip install 'clash-verge-traffic-monitor[app]'`（建议 Python 3.13），或直接使用打包好的 `.app` |
| 没有收到 macOS 系统通知 | 确认 `alerts.enabled` 与 `alerts.system_notifications` 为 `true`、系统「通知中心」允许脚本 / 终端通知；看板「提醒」卡与 `GET /api/notifications` 可核对是否已记录，同一提醒在冷却期内不会重复弹出 |
| 自动更新没有执行 | 仅在 Clash Verge **未运行** 时执行（GUI 运行期间由其自行更新）；确认 `subscriptions.auto_update_enabled` 与订阅的 `option.allow_auto_update` 为 `true`、`updated` 已超过 `update_interval`；失败后首次等待 `auto_update_retry_delay` 重试，再次失败后退避 30 分钟 |
| 恢复备份提示 `bad_backup` / `not_found` | 备份文件须来自本程序（`profile-backups/` 下 `<stem>-<毫秒>-<序号>.yaml`）且内容为有效 `profiles.yaml` 或含 `proxies` / `proxy-providers` 的订阅配置；订阅备份要求对应订阅条目仍存在 |
| 「开启代理」提示 `enable_system_proxy=false` | 本程序不会修改 Clash 配置：请在 Clash Verge 设置中开启「系统代理」（或把 `verge.yaml` 中该项改为 `true`）后再试 |
| 「开启代理」提示找不到 Clash Verge 应用 | 确认已安装 Clash Verge，或在 `guard.app_path` 指定应用路径 |
| 「开启代理」超时（45 秒内未生效） | 检查 Clash Verge 是否正常启动、订阅是否加载成功；可先运行 `clash-traffic-monitor proxy status` 与 `doctor` 查看卡在哪一步 |
| 「关闭代理」提示已取消管理员授权 | `networksetup` 在部分系统配置下需要管理员授权；取消后系统代理与 Clash Verge 保持原状，可重试并允许授权，或在 Clash Verge / 系统设置中手动关闭系统代理 |
| 「一键修复」提示冷却 / 达到上限 | 同一节点切换 120 秒内不能再次切换，每小时最多 3 次；可等待或使用 `proxy nodes` / `proxy switch` 手动选择节点 |
| 「一键修复」提示所有候选节点超时 | 当前订阅节点整体不可用或本机网络异常；可查看 `proxy nodes` 并用 `proxy delay` 逐个测速，或在 Clash Verge 中切换订阅 / 节点 |
| 看板显示「代理守护未运行」且按钮不可用 | `serve` 模式或 `proxy` 单独命令不会启动守护；请使用 `run` 或 `app`，`POST /api/proxy/action` 返回 `503` 即属此情况 |
| 看板点击按钮提示 403 | 页面打开时间过久（服务重启后 token 已更换）或来源校验失败；刷新页面后重试 |
| 打包应用被 Gatekeeper 拦截（仅网络传输后出现） | Finder 中右键 →「打开」，或 `xattr -dr com.apple.quarantine` 去除隔离属性 |

常用排查命令：

```bash
clash-traffic-monitor doctor                 # 一键诊断
curl -s http://127.0.0.1:8787/api/status     # 查看采集器心跳
sqlite3 "$HOME/Library/Application Support/clash-verge-traffic-monitor/traffic.db" "select count(*), sum(active) from connections;"
```

---

## 测试

```bash
# 全部单元测试（标准库 unittest，无需额外依赖）
.venv/bin/python -m unittest discover -s tests -v

# 或按模块运行
.venv/bin/python -m unittest tests.test_analytics -v
```

覆盖范围：应用与站点规范化、订阅索引与重名消歧、配置合并与校验（含 `guard` / `alerts` / `subscriptions` 配置块）、控制接口候选发现、连接解析与去隐私化、采集器应用识别 / 实时速率 / 失败恢复 / 常驻循环 / 保留策略、SQLite 存储与并发读写、统计口径（总览 / 趋势 / 排行 / 明细 / CSV / 夏令时边界）、Web 接口与安全响应头、代理守护（`system_control` 系统层命令模拟与代理开关解析；`guard` 状态采样 / 分类 / `ensure` / `fix` / `stop` / 冷却限流 / 事件记录 / 后台循环 / 节点与延迟辅助 / 自动守护策略（防抖、触发、冷却、上限、热更新）；`autostart` LaunchAgent 安装 / 卸载 / 状态；`POST /api/proxy/action` 令牌、来源、Content-Type、体积与错误码；`proxy` 子命令输出与参数；状态转移与动作结果接入提醒；`launchd` 子命令与策略开关 `/api/guard/policy`；手动关闭标记持久化、探测异常 `degraded`、TUN 识别与上限提醒）、日报 / 周报（自然日与自然周周期解析、汇总与环比、Markdown / CSV 渲染、`/api/report`）、应用内更新检查（版本比较、24 小时缓存、失败静默、`/api/update` 与配置开关）、订阅管理（`profiles.py` 的 URL / 名称 / UA / uid 校验、状态快照脱敏与解析异常、新增 / 更新 / 设为当前 / 删除的写盘内容、备份与裁剪、GUI 退出失败中止、重启失败与超时、未运行不重启、忙碌互斥）、订阅扩展（`usage_forecast` 消耗预测与降采样、快照记录与冷却、余量与到期标记、备份列表与校验、`restore` 往返 / 无效内容 / 订阅缺失、自动更新到期判断 / GUI 运行跳过 / 禁用 / 忙碌 / 失败重试与退避 / 调度线程起停）、提醒（规则与冷却、持久化去重、动作结果、菜单栏摘要、AppleScript 转义、配置校验、`/api/notifications`）、单实例锁与信号唤起、菜单栏速率与代理菜单格式化、`app` 参数、边界与错误输入。共 489 个用例（`tests/test_node_selection.py` 覆盖实际节点链解析、地区识别与优先地区自动选择，`tests/test_proxy_web.py` 含 `/api/proxy/select` 与 `/api/proxy/preference` 用例，`tests/test_config_gen.py`、`tests/test_kernel.py`、`tests/test_kernel_fetch.py` 为托管模式新增，`tests/test_guard.py` 含 managed 分支用例与 `is_running` 契约测试，`tests/test_collector.py` 含 managed 控制端点用例，`tests/test_config.py` 含 `proxy` 块用例；`tests/test_update_check.py`、新版 `test_guard_policy.py`、新版 `test_analytics.py` 报表用例与 `tests/test_web.py` 新接口用例为近期新增，`tests/test_config.py` / `tests/test_notifications.py` 同步扩展）。

本次交付还在真实 Clash Verge 环境用无头 Chromium 对看板做了端到端自检：既有看板交互 54 项断言在打包应用上全部通过（54/54）；代理守护面板 21 项断言（状态展示、`重新检测`、两段式关闭确认、5 秒复位、移动端无横向溢出、无 JS / 控制台错误）中 20 项通过——唯一未通过项是脚本把当前节点名硬编码为测试当时的 `日本03`，而本次环境实际为 `日本02`，属环境差异；并完成真实往返验收：`proxy stop --yes`（关闭 Ethernet 的 web / socks 系统代理并退出 Clash Verge，无需管理员授权）→ 看板显示「代理未开启」→ 点击「开启代理」重启 Clash Verge 并恢复为「代理正常」→ 再经看板两段式确认关闭、再开启（14 项断言全部通过）；`proxy status` / `nodes` / `delay` / `switch` 与 `doctor` 均在真实环境验证。测试脚本未随仓库分发。

本轮订阅管理 / 监控面板交付在真实 Clash Verge 环境（5 个订阅）用无头 Chromium 做了端到端只读自检：默认监控面板 6 张概览卡片与真实数据（采集状态、当前订阅、代理守护、流量概览、订阅余量、最近动态）、订阅管理 5 张卡片字段（当前徽章、来源主机、流量进度条、节点 / 策略组、当前节点、更新时间、到期时间、操作按钮）、表单校验提示跨刷新周期保留且不触发请求、删除两段式确认（仅点击一次进入「确认删除」，5 秒后自动复位，全程 0 次 POST）、视图切换与刷新后保持（`localStorage`）、流量看板切回后图表按实际宽度重绘、1280px 与 390px 下三个视图均无横向溢出、无 JS / 控制台错误，全部通过。写操作（新增 / 更新 / 设为当前 / 删除）仅通过单元测试与临时目录夹具验证，未对真实订阅执行。

打包后的 `.app` 另做了真机验证：菜单栏图标与实时速率、浮层与完整窗口加载真实数据（含代理守护面板）、`app.log` 出现「代理守护启动」与采样摘要、随机回环端口 `/api/proxy/status` 返回 `running=true` 且 `level=ok`、页面 token 缺失 403 / 带 token `check` 与 `ensure` 202 且 `ensure` 返回 `already_on`、`SIGTERM` 优雅退出（日志出现「采集器已停止 / 代理守护已停止」、活跃记录归档为 0、锁释放）、`codesign --verify --deep --strict` 通过、zip 解压后启动正常。

本轮（订阅预测 / 提醒 / 自动更新 / 备份恢复）在临时数据目录 + 真实数据库副本 + 合成订阅配置上用无头 Chromium 做了端到端自检：监控面板渲染 7 张概览卡（新增「提醒」卡显示到期提醒）、订阅管理 3 张卡片的余量 / 到期徽章、2 条 SVG 消耗曲线与「日均消耗 / 预计可用 N 天」、备份与恢复面板列出 2 份备份、点击「恢复此备份」进入「确认恢复」待确认态（未发送 POST）、1280px 与 390px 下三个视图均无横向溢出、无 JS / 控制台错误（截图见本地验收产物，未随仓库分发）。自动更新调度与 `restore` 写盘仅通过单元测试与临时目录夹具验证，未对真实订阅执行。

---

## 目录结构

```
clash-verge-traffic-monitor/
├── README.md
├── LICENSE                       # MIT 许可证
├── CHANGELOG.md                  # 更新日志
├── pyproject.toml
├── .github/workflows/
│   ├── tests.yml                 # CI：macOS 上以 Python 3.12 / 3.13 矩阵运行全部单元测试
│   └── release.yml               # 打 tag / 手动触发：自动打包 .app/.zip/.dmg 并发布 Release
├── docs/
│   └── DESIGN.md                 # 详细设计：模块、数据表、接口契约、算法、打包与口径
├── packaging/
│   ├── build_app.sh              # 一键打包：PyInstaller → 签名 → zip / dmg
│   ├── build_icons.py            # 生成 app.icns 与菜单栏模板图（Pillow + numpy）
│   ├── menubar.spec              # PyInstaller 打包配置（onedir + BUNDLE）
│   ├── macos_app_entry.py        # .app 入口（等价 app 子命令）
│   └── icons/                    # 图标生成产物（build_icons.py 生成，不入库）
├── clash_traffic_monitor/
│   ├── __init__.py               # 版本号
│   ├── __main__.py               # python -m clash_traffic_monitor 入口
│   ├── cli.py                    # 命令行：run / app / collect / serve / proxy / doctor / export
│   ├── config.py                 # 配置目录 / 控制接口 / 应用配置（含 guard 块）/ 环境变量
│   ├── clash_api.py              # Mihomo 外部控制接口客户端（HTTP 与 Unix 套接字，支持节点、延迟与切换）
│   ├── subscriptions.py          # 订阅文件 → 节点 → 订阅归属映射
│   ├── normalize.py              # 应用名与网站域名规范化（去隐私）
│   ├── models.py                 # ObservedConnection 数据结构
│   ├── collector.py              # 轮询、解析、应用识别开关、实时速率、失败恢复、保留清理
│   ├── storage.py                # SQLite WAL 持久化与快照同步（含 guard_events / subscription_snapshots / notifications）
│   ├── analytics.py              # 统计口径：总览 / 趋势 / 排行 / 明细 / CSV / 日报周报
│   ├── web.py                    # 本地 HTTP 服务、只读 API、代理 / 订阅操作接口、提醒接口、安全响应头
│   ├── guard.py                  # 代理守护：状态采样与分类、ensure / fix / stop、自动守护策略、冷却限流、节点辅助
│   ├── autostart.py              # 开机自启：LaunchAgent plist 构建、安装 / 卸载 / 状态查询
│   ├── update_check.py           # 应用内更新检查：GitHub Releases 查询、版本比较与 24 小时缓存
│   ├── profiles.py               # 订阅管理：profiles.yaml 快照、add / update / activate / delete / restore、预测、自动更新调度、备份与原子写
│   ├── notifications.py          # 提醒判定与冷却、持久化、macOS 系统通知、菜单栏摘要
│   ├── system_control.py         # macOS 系统层：进程退出 / 启动、系统代理开关读取与关闭、端口 / 联网探测
│   ├── instance.py               # 单实例锁（app.lock / collector.lock）与 SIGUSR1 唤起
│   ├── menubar.py                # macOS 菜单栏应用（NSStatusItem + NSPopover + WKWebView + 代理菜单）
│   └── static/
│       ├── index.html            # 单文件本地看板（内联 CSS / JS，无外部依赖）
│       ├── app.icns              # 应用图标（生成产物）
│       ├── menubar.png           # 菜单栏模板图 18pt（生成产物）
│       └── menubar@2x.png        # 菜单栏模板图 36pt（生成产物）
├── tests/
│   ├── test_normalize.py
│   ├── test_subscriptions.py
│   ├── test_config.py
│   ├── test_storage.py
│   ├── test_analytics.py
│   ├── test_collector.py
│   ├── test_web.py
│   ├── test_system_control.py
│   ├── test_guard.py
│   ├── test_guard_policy.py      # 自动守护策略：防抖、触发、冷却限流与热更新测试
│   ├── test_autostart.py         # 开机自启 LaunchAgent 管理测试
│   ├── test_update_check.py      # 更新检查：版本比较、缓存、静默失败与开关测试
│   ├── test_proxy_web.py
│   ├── test_proxy_cli.py
│   ├── test_instance.py
│   ├── test_menubar.py
│   ├── test_profiles.py          # 订阅管理服务层单元测试
│   ├── test_profiles_ext.py      # 预测、快照、备份恢复与自动更新调度测试
│   ├── test_profiles_web.py      # 订阅管理 / 提醒 HTTP 接口与页面标记测试
│   ├── test_notifications.py     # 提醒规则、冷却、系统通知与菜单栏摘要测试
│   └── test_alert_integration.py # 代理守护接入提醒与 CLI 组装测试
└── dist/                         # 打包产物（生成目录，不入库）
    ├── Clash 流量监控.app
    └── Clash 流量监控-1.0.0-macOS-arm64.zip
```

---

## 已知边界

- 只能统计**流经 Clash 内核**的连接；未走系统代理 / TUN 的流量不在范围内。
- 只能观察监控运行期间的连接：首次启动前已结束的连接不会出现；启动时仍活跃的连接会带上自建立以来的累计字节，但无法还原其逐时分布（全部归入建立时间桶）。
- 采集依赖 1 秒级轮询 `/connections`：生命周期短于轮询间隔且已关闭的连接可能观察不到（Clash 只返回当前活跃连接）。
- 应用名称来自 Mihomo 的进程匹配，部分系统进程、命令行工具或无法读取进程信息的连接会显示为「未知应用」；同一应用的不同 Helper 可能归并到主应用（macOS `.app` 包）。
- 订阅归属通过节点名反查，节点名在多个订阅中重复且无法用当前订阅 / 策略组区分时，按「当前订阅 → 配置顺序」稳定选取。
- 未提供数据加密与多用户隔离：数据只存在本机，默认依赖操作系统的用户目录权限保护；不要把 `web_host` 暴露到不可信网络。
- 仅支持 Clash / Mihomo 系列外部控制接口（`/version`、`/configs`、`/connections`），不适用于 Clash 原版已废弃的旧 REST API 差异较大的定制版本。
- 桌面菜单栏应用目前仅支持 macOS；Windows / Linux 继续使用 CLI + 浏览器看板。
- 预构建 `.app` 仅包含 Apple Silicon（arm64）架构、ad-hoc 签名且未公证，适用于本机；开机自启通过 `launchd install` 启用。
- 消耗预测基于本程序记录的快照：样本跨度不足 1 小时或仅有一个快照时只展示曲线不给日均 / 可用天数；快照随 `retention_days` 清理，长期预测窗口为近 7 天、展示窗口为近 30 天；预测为线性折算，不反映套餐重置规则或未来用量突变。
- 提醒中的系统通知仅在 macOS 上通过 `osascript` 发送（非 macOS 只记录到看板 / 接口）；提示音与横幅样式由系统「通知中心」设置决定。
- 自动更新仅在 Clash Verge 未运行时写盘，GUI 运行期间跳过；调度线程在 `run` / `serve` / `app` 模式启动，进程退出即停止，不常驻后台服务；更新失败重试一次，再次失败后退避 30 分钟。
- `restore` 仅接受本程序生成的备份文件名（`profile-backups/<stem>-<毫秒>-<序号>.yaml`）并校验内容；订阅备份按文件名 stem 匹配当前 `profiles.yaml` 中仍存在的订阅条目，条目已被删除时自动从 `profiles.yaml` 备份（新 → 旧）中找回并加回当前配置；任何备份中都不存在该条目时报 `not_found`（此时不会退出 Clash Verge），可改用 `profiles.yaml` 备份整体恢复。
- 同一数据目录的采集实例由 `collector.lock` 互斥：`app` / `run` / `collect` 启动时先取锁，已有实例运行时打印持有者 PID 并以非零码退出（`app` 的窗口唤起仍由 `app.lock` 负责）。
- 通过 `open --args` 启动 `.app` 时参数不会传入本应用；需要 `--hidden` / `--window` 时直接执行包内可执行文件。
- 代理守护的 TUN 识别为只读：仅读取控制接口 `/configs` 的 `tun.enable`，不会开启或关闭 TUN；TUN 生效时点「关闭代理」会提示先在 Clash Verge 中关闭 TUN 模式。仍未实现空闲自动关闭与定时守护。
- 手动关闭标记持久化在本机数据库：关闭代理后重启监控 / 电脑仍保持「手动关闭」状态，自动守护不会重开，直到手动点击「开启代理」或代理被外部恢复为正常（`ok`）才清除。
- 监控自身的系统状态探测失败（如 `ps` / `networksetup` 不可用）时，守护状态显示「监控探测异常」并暂停自动 ensure / fix，不把探测故障当作代理异常处理。
- 代理守护的 VPN 判定同时支持「系统代理 + 端口监听」与只读识别的 TUN 模式；系统代理之外的手动代理或仅浏览器代理扩展不会被视为已开启。
- 应用内更新检查只查询公开仓库的 GitHub Releases 最新正式版：结果缓存 `check_interval_hours`（默认 24 小时）并写入 `meta.update_check_cache`；离线 / 限流 / 解析失败静默记录为 `ok=false`（24 小时内不重复请求，`check-update` 强制刷新）；只提示新版本与 Release 链接，不下载、不替换 `.app`。
- 日报 / 周报按本地时区自然日 / 自然周（周一 00:00 起）统计，与看板口径一致（按连接建立时间归属）；环比为与紧邻的上一等长周期比较，上一周期无数据时 `delta_ratio=null`；报表只读数据库，不新增表。
- `stop` 只关闭「指向 Clash 混合端口」的 web / socks 系统代理并退出 Clash Verge GUI，不停止 root 运行的内核服务（`verge-mihomo`），因此停止后端口可能仍在监听，直到 Clash 服务自身释放；这不影响 `vpn_on=false` 的判定。
- 订阅管理通过 `profiles.yaml` 读写 Clash Verge 配置：Clash Verge GUI 运行时写操作会退出并重新启动 GUI（约数秒中断），如果 Clash Verge 本身禁止退出或启动失败会返回明确的错误码（`quit_failed` / `restart_failed`），此时需在 Clash Verge 内手动处理；写盘前备份保留最近 20 份，可在 `<数据目录>/profile-backups/` 找回。
- 订阅管理仅支持 `remote` / `local` 订阅条目，新增只创建 `remote` 订阅；`update` 使用 Clash Verge 记录的订阅地址与 `option.user_agent`（缺省 `clash.meta`），部分服务商按 User-Agent 返回不同格式，必要时在新增时填写正确的 User-Agent。
- 订阅流量 / 到期信息取自 `profiles.yaml` 的 `extra` 字段（由 Clash Verge 更新订阅时写入）；本地订阅或服务商未返回 `subscription-userinfo` 时显示「未提供流量信息」。
- `fix` 依赖 Clash 控制接口的节点延迟测试与策略组切换；仅在当前节点延迟超阈值或失败时切换，不保证新节点能访问所有目标网站。
- 代理守护的系统操作仅支持 macOS（`networksetup` / `open` / `pgrep` / `pkill` / `osascript`）；其他平台只提供流量统计功能。

---

## 贡献

欢迎通过 [Issue](https://github.com/WonderPeterLiu/clash-verge-traffic-monitor/issues) 反馈问题或提出建议，也欢迎提交 Pull Request：

- 提交前运行 `.venv/bin/python -m unittest discover -s tests`，确保全部测试通过；
- 调整统计口径或 SQL 时同步补充 `tests/test_analytics.py` 的不变式断言；调整界面后重新做看板自检；
- 提交信息建议遵循 Conventional Commits（`feat:` / `fix:` / `docs:` / `test:` / `chore:`）。

---

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
