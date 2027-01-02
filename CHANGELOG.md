# 更新日志

## [Unreleased]

### 新增

- **节点实际选中展示与按地区/国家选择**：`guard.resolve_selection` 沿策略组链解析真实出口节点，`/api/proxy/status` 的 `current_node` 不再显示「自动选择」策略组名，并新增 `current_region` / `current_status` / `current_latency_ms` / `selection_mode` / `preferred_region` / `regions`；`node_region` 支持中英文地名与常见缩写（词边界匹配）。新增 `POST /api/proxy/select`（具体节点 / 按地区最快 / 恢复自动）与 `POST /api/proxy/preference`（`proxy.preferred_region` 优先地区，看板选择后立即写回 `config.json` 并自动切到该地区最快可用节点，无可用节点回退全局自动）。看板去掉 1280px 上限以铺满全屏与宽屏，守护卡展示「当前实际选中」节点名、地区/国家与连接状态，延迟面板增加优先地区下拉、地区筛选 chips、节点搜索、按地区选最快与逐节点「选用」按钮。全量单元测试 489 例。
- **托管代理模式（P2-M1，实验性）**：新增 `proxy` 配置块（`mode` 默认 `attached`，可选 `managed`；`kernel_path` 支持手动指定内核）。managed 模式下本工具托管 mihomo 内核子进程：`config_gen` 生成内核配置（7899+ 端口避让、127.0.0.1 随机控制接口 + secret、`proxy-providers` 直连订阅 URL、保守默认规则、`kernel-info.json` 0600 落盘）；`kernel_fetch` 按需下载锁定版本 `v1.19.17`（gz 与解压后双重 sha256 校验，网络失败重试，已存在校验通过则跳过）；`kernel.py` 管理内核生命周期（`kernel.lock` 防双内核、/version 健康检查、崩溃指数退避重启、连续失败提醒、退出联动停内核并清系统代理、kernel.log 轮转）；`guard` 双模式分支——managed 的 `ensure` = 启动内核 + `enable_system_proxy`（新增，含管理员授权回退），`stop` = 先清系统代理再停内核，控制接口与端口复用 kernel-info，守护循环接入内核保活；`run` / `app` 启动拉起内核、退出联动清理；`doctor` 新增 `[6a] 托管模式自检`，`proxy status` 显示代理模式；发行物 Resources 附 `THIRD_PARTY_NOTICES.md` 与 GPL-3.0 许可（安装包不含内核二进制，见合规说明）。
- **节点延迟面板与 7 天历史**：`guard` 配置新增 `delay_sample_interval`（默认 300 秒，`60 ~ 3600`），守护循环按间隔对策略组候选节点并发测速并写入新表 `node_delays`（`SCHEMA_VERSION` 升至 2，旧库自动迁移；样本保留 7 天，随保留策略清理）；新增 `GET /api/proxy/delays`（各节点最新延迟、近 7 天按小时聚合的均值 / 最低 / 最高、成功率与最近采样时间，守护未运行时也可读取历史），看板「代理守护」卡新增可展开延迟面板：每节点一行，显示按健康 / 偏慢 / 超时着色的当前延迟、7 天 SVG 迷你趋势与最近采样时间。
- **趋势周期环比**：`Analytics.trend` 新增 `compare` 参数，`GET /api/trend?compare=1` 附带上一等长周期区间与总量 `compare{since,until,totals,delta_bytes,delta_ratio}`（上一周期无数据时 `delta_ratio=null`），看板趋势卡展示「较上一周期」变化。
- **排行深化**：`GET /api/rankings` 各维度条目新增 `avg_bytes`（平均每条连接流量）、`prev_total` 与 `delta_ratio`（与上一等长周期同维度总量比较），并新增 `others`（超出显示条数的长尾名目合计：条数、总量与占比），看板排行列表同步展示均值、环比与「其他」行。
- **采集器单实例保护**：新增 `collector.lock`（`instance.py` 提供 `COLLECTOR_LOCK_NAME`），`collect` / `run` / `app` 启动时先取锁，已有采集实例运行时打印持有者 PID 并以非零码退出（`app` 同时保留 `app.lock` 的窗口唤起语义；锁随进程退出释放）。
- **CI 矩阵**：`tests.yml` 改为 `macos-latest` + Python `3.12` / `3.13` 矩阵（`fail-fast: false`），两个版本并行跑全量单测。
- **restore 已删除订阅语义**：恢复订阅文件备份时若对应条目已从 `profiles.yaml` 删除，自动从 `profile-backups/` 的 `profiles.yaml` 备份（新 → 旧）中按文件名找回该条目、加回当前配置后一并恢复订阅文件（不改变当前订阅）；找不到条目时报 `not_found` 并提示改用 profiles 备份整体恢复，且此时不再退出 Clash Verge；恢复 `profiles.yaml` 备份时若存在引用缺失文件的条目，结果中列出缺失文件提示。
- **P1 批次测试**：新增 `node_delays` 存储与迁移测试、守护延迟采样测试、`/api/proxy/delays` / 趋势环比 / 排行深化接口测试、采集器单实例锁测试（`test_instance.py` 扩展至 10 例）与订阅恢复找回条目 / 缺失文件提示测试（`test_profiles_ext.py` 扩展至 36 例）；全部单元测试共 422 例。
- **日报 / 周报**：`Analytics.report(kind, anchor, top_n)` 按本地时区生成自然日 / 自然周（周一起始）流量报表——总量与上传 / 下载 / 连接数、与上一等长周期的环比、订阅用量、应用 / 网站 / 节点 TopN；`GET /api/report`（`format=json|md|csv`，md/csv 作为附件下载）、CLI `report --period day|week --date --top --format -o`，看板「流量看板」工具栏新增「下载日报 / 下载周报」。
- **应用内更新检查**：新增 `update_check.py`（`UpdateChecker`，查询 GitHub 最新 Release、版本比较、结果缓存到 `meta.update_check_cache`，失败静默），配置新增 `update_check` 块（`enabled`、`check_interval_hours`，默认 24 小时）；`GET /api/update` 与 CLI `check-update`，看板发现新版本时顶部提示并跳转 Release（不下载、不替换 `.app`）。
- **代理守护增强**：`/configs` 的 `tun.enable` 只读识别（TUN 生效且内核运行时视为 `proxy_active`，不触发自动 ensure，`stop` 返回 `tun_active` 并提示在 Clash Verge 中关闭 TUN）；系统状态探测异常时标记 `degraded`、`level=unknown` 并暂停自动动作；手动关闭标记持久化到 `meta.guard_manual_stop`（跨重启生效，手动开启或恢复 `ok` 才清除）；自动动作达到每小时上限时发一次 warn 提醒「自动守护已达每小时上限」（同一小时去重，恢复后重置）。
- **发布资产与文档**：Release 附件改为 ASCII 文件名 `Clash-Traffic-Monitor-<ver>-macOS-<arch>.{zip,dmg}`（避免 GitHub 清洗中文文件名）；`build_app.sh` 生成的 DMG 内附 `/Applications` 快捷方式；README / DESIGN 移除「手动模式」「未实现开机自启」等过时表述并补充 TUN / 探测异常 / 手动关闭持久化说明。
- **安装包瘦身**：`menubar.spec` 去掉重复打包的 `app.icns`（`BUNDLE` 图标已写入 `Contents/Resources/app.icns`）、启用 `optimize=2` 并排除未使用模块（`multiprocessing`、`concurrent.futures.process`、`decimal`、`statistics`、`xmlrpc`、`tarfile` 等）；`build_app.sh` 对 `Contents/Frameworks` 内 `.dylib` / `.so` 执行 `strip -x`（主可执行文件尾部含 PYZ 归档不 strip）；DMG 改用 ULFO（LZFSE）。产物：`.app` 约 25 MB → 21 MB，`.zip` 12.1 MB → 10.2 MB，`.dmg` 13.0 MB → 10.3 MB。
- **GitHub Actions 自动打包发布**：新增 `.github/workflows/release.yml`（推送 `v*` 标签或手动触发），在 `macos-latest` + Python 3.13 上跑全量单测、校验标签与 `config.py.__version__` 一致、生成图标与 `.app`，并发布带 `.zip` / `.dmg` 与 `CHANGELOG.md` 版本说明的 GitHub Release；版本号统一取自 `__version__`，`build_app.sh` 新增 `hdiutil` 生成 `.dmg` 产物。
- **自动守护策略**：`config.json` 新增 `guard.policy` 块（默认全开）——`auto_ensure`（代理未开启且非用户主动关闭时自动开启）、`auto_fix`（节点不可用 / 延迟超标时自动切换，`fix_trigger` 可选 `offline` / `slow` / `never`）、`bad_stable_seconds`（异常稳定 N 秒才触发，防抖）、`fix_cooldown_seconds` 与 `max_fixes_per_hour`（自动动作共用冷却与每小时上限，ensure 与 fix 同一套计数）、`respect_manual_stop`（手动关闭后不自动重开）；每轮守护循环自动巡检，动作以 `source=auto` 记录并接入提醒中心；新增 `POST /api/guard/policy`（热生效并写回 `config.json`），看板守护卡提供策略开关与摘要，`/api/proxy/status` 返回 `policy`。
- **开机自启**：新增 `autostart.py` 管理 `~/Library/LaunchAgents/com.wonderpeterliu.clash-traffic-monitor.plist`（登录自启、异常退出自动重启）；CLI 新增 `launchd install / uninstall / status`；菜单栏新增「开机自启」勾选项；`doctor` 新增 `[6b]` 自启自检段；配置新增 `autostart` 块。
- **订阅流量历史与预测**：新增 `subscription_snapshots` 表，每次读取或更新订阅时记录 `used / total / expire` 快照（数值变化立即写，否则至少间隔 `subscriptions.snapshot_interval` 秒）；`usage_forecast` 基于近 7 天快照计算日均消耗与「预计可用 N 天」，订阅卡片展示近 30 天 SVG 消耗曲线；`/api/subscriptions` 返回 `forecast / low_quota / expiring_soon`，余量不足与即将到期以徽章与进度条警示显示。
- **提醒与系统通知**：新增 `notifications.py`（`AlertCenter`）与 `notifications` 表，支持订阅余量不足（12 小时冷却）、即将到期（24 小时）、代理状态正常↔异常（10 分钟）、代理 / 订阅动作结果与自动更新失败提醒；去重冷却跨重启生效；可选 macOS 通知中心弹窗（`osascript`）；监控面板新增「提醒」卡，菜单栏在存在 24 小时内警告时显示 `⚠` 与最新标题；新增 `GET /api/notifications`；配置新增 `alerts` 块（阈值、开关、通知渠道）。
- **订阅自动更新调度**：后台线程按 `subscriptions.auto_update_check_interval` 巡检，对 `allow_auto_update=true` 且到期的远程订阅自动更新；仅在 Clash Verge 未运行时写盘（GUI 运行期间跳过）；失败自动重试一次，再次失败提醒并退避 30 分钟；复用订阅写锁；配置新增 `subscriptions` 块。`run` / `serve` / `app` 均启动调度线程（`app` 退出时停止）。
- **备份与恢复**：`GET /api/subscriptions` 返回 `backups` 列表（目标、类型、时间、大小）；`POST /api/subscriptions/action` 新增 `restore` 动作（需 `confirm: true`，校验备份名与内容，恢复前再次备份当前配置，沿用退出 → 原子写 → 重启流程）；订阅管理视图底部新增「备份与恢复」面板与两段式确认按钮；新错误码 `bad_backup` / `restore_failed`。
- **配置与菜单栏**：`config.json` 支持 `alerts`（`enabled`、`low_quota_ratio`、`expire_days`、`notify_guard`、`notify_actions`、`system_notifications`）与 `subscriptions`（`auto_update_enabled`、`auto_update_check_interval`、`auto_update_retry_delay`、`snapshot_interval`），未知字段与越界值在启动时报错；菜单栏 `format_status` 支持提醒标记与悬停摘要。
- **测试**：新增 `tests/test_update_check.py`（8 例）、`tests/test_notifications.py`（22 例）、`tests/test_profiles_ext.py`（30 例）、`tests/test_alert_integration.py`（4 例）、`tests/test_guard_policy.py`（18 例）与 `tests/test_autostart.py`（8 例），`tests/test_profiles_web.py` 扩展至 14 例、`tests/test_proxy_web.py` 扩展至 22 例，`tests/test_analytics.py` 扩展至 31 例（含 `ReportTests`）、`tests/test_web.py` 扩展至 17 例（含报表与更新接口）；全部单元测试共 401 例；在临时数据目录 + 真实数据库副本上用无头 Chromium 完成新界面只读自检（7 张监控卡片、预测曲线、备份面板、恢复待确认态、桌面与 390px 无横向溢出、无 JS 错误）。
- **订阅管理**：看板「订阅管理」视图读取 Clash Verge 的 `profiles.yaml` 与 `profiles/*.yaml`，展示每个订阅的名称、来源主机、节点 / 策略组、当前节点、已用 / 总量 / 剩余流量、到期与更新时间；支持新增订阅（名称 + 订阅地址 + 可选 User-Agent）、更新订阅、设为当前、删除订阅（两段式确认）与解析异常提示。写盘流程：按需退出 Clash Verge GUI → 备份 `profiles.yaml` 与订阅文件到 `<数据目录>/profile-backups/`（保留最近 20 份）→ 原子写 → 重新启动 GUI 并等待就绪；GUI 未运行时只写盘并提示下次启动生效。
- **监控面板与视图导航**：看板新增「监控面板 / 订阅管理 / 流量看板」三视图导航（`aria-current`、`localStorage` 记住上次视图）；监控面板聚合采集状态、当前订阅与当前节点、代理守护摘要、当前筛选范围的流量概览、各订阅余量进度条与最近代理 / 订阅操作动态，并提供快捷入口。
- **Web API**：新增 `GET /api/subscriptions`（脱敏订阅快照，绝不返回订阅地址原文）与 `POST /api/subscriptions/action`（`add` / `update` / `activate` / `delete`，与 `POST /api/proxy/action` 共用令牌、同源、`Content-Type`、体积校验）；后台执行、结果经 `last_action` 轮询，错误码 `busy → 409`、`unavailable → 503`、其余 `400`（附 `code`）。
- **安全与隐私**：订阅地址（含访问令牌）不写入日志、数据库、看板响应或页面，接口只返回 `url_host`；新增订阅默认不切换为当前；当前订阅不可删除；页脚隐私说明补充订阅管理的写入边界。
- **测试**：新增 `tests/test_profiles.py`（35 例）与 `tests/test_profiles_web.py`（10 例），全部单元测试共 290 例；在真实 Clash Verge 配置与数据库副本上完成只读端到端自检（无头 Chromium，桌面与 390px 移动端三视图无横向溢出、无 JS 错误）。

### 修复

- **自动开启代理失败后无限重试**：此前 `policy_tick` 只对自动修复（`fix`）施加冷却与每小时上限，`ensure` 失败（如找不到 Clash Verge、启动超时、`enable_system_proxy=false`）后防抖计时不清零，会每个采样周期重试一次；现在自动开启与自动修复共用同一份动作历史，`fix_cooldown_seconds` 冷却与 `max_fixes_per_hour` 每小时上限对两者同时生效。
- **手动关闭在重启后失效**：此前 `stop` 后的「用户主动关闭」只存在内存，程序重启即丢失，新一轮守护循环会立即自动开启代理；现在写入 `meta.guard_manual_stop`，重启后恢复，直到手动开启或代理恢复为 `ok` 才清除。
- **系统状态探测异常误触发自动动作**：此前探测命令失败时快照被当作「代理未开启 / 离线」，可能触发自动开启或自动修复；现在标记 `degraded` 与 `degraded_reason`、`level=unknown`，暂停自动策略，`ensure` 返回 `probe_degraded` 并提示检查本机系统命令。
- **TUN 模式被误判为代理未开启**：此前只检查系统代理与端口，TUN 生效时仍会尝试 `ensure` 或误报离线；现在只读识别 `/configs` 的 `tun.enable`，TUN 生效且内核运行时视为 `proxy_active`，`stop` 返回 `tun_active` 并提示在 Clash Verge 内关闭 TUN。
- **自动动作达每小时上限时静默**：此前达到 `max_fixes_per_hour` 后仅记录不再动作，用户无感知；现在每次达上限发一条 warn 提醒（同一小时去重，恢复后重置计数），提示自动守护暂停至窗口重置。

## [1.0.0] - 2026-12-30

首个公开版本。

### 新增

- **流量采集与存储**：自动探测 Clash Verge Rev 服务模式 Unix 套接字与外部控制端口，读取 `secret`（仅内存）；每秒轮询 `/connections`，将连接快照增量写入 SQLite（WAL），只保留应用名、目标域名 / IP、协议、规则、节点与订阅等元数据。
- **订阅与节点映射**：读取 `profiles.yaml` 与 `profiles/*.yaml`，用节点名反查所属订阅，支持重名节点消歧。
- **统计分析**：总览、订阅分布、流量构成、趋势（自动 / 固定粒度）、节点 / 订阅 / 网站 / 应用排行、分页明细、条件 CSV 导出。
- **本地看板**：单文件 HTML（零外部请求、严格 CSP），响应式布局、移动端卡片化明细、滚动渐入、趋势图悬停与键盘查看、5 秒自动刷新、错误横幅与空状态。
- **命令行**：`run` / `collect` / `serve` / `doctor` / `export`，支持 `config.json` 与环境变量。
- **macOS 菜单栏应用**：`app` 子命令与 PyInstaller 打包的 `.app`（`LSUIElement`、单实例锁、浮层看板、完整窗口、实时 `↑ / ↓` 速率、休眠唤醒重连）。
- **代理守护（手动模式）**：每 30 秒采样代理状态（端口监听 + 系统代理指向 + 经代理 204 + 当前节点）；看板面板、菜单栏菜单与 `proxy` 子命令提供「重新检测 / 开启代理 / 一键修复 / 关闭代理 / 节点切换 / 延迟测试」；`stop` 需二次确认，`fix` 带冷却与限流；不自动执行任何动作，不修改 Clash 配置文件。
- **安全边界**：HTTP 服务仅监听回环地址，唯一写接口 `POST /api/proxy/action` 强制页面 token + 同源 + `Content-Type` + 体积校验。
- **文档与测试**：`README.md`、`docs/DESIGN.md` 与 13 个测试文件共 245 个单元测试。

[1.0.0]: https://github.com/WonderPeterLiu/clash-verge-traffic-monitor/releases/tag/v1.0.0
