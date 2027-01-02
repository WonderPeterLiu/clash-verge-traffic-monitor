# Clash Verge 流量监控 · 技术设计说明

本文描述实现结构、数据模型、接口契约与关键算法，便于后续维护与二次开发。使用说明见 [../README.md](../README.md)。

---

## 1. 目标与约束

- **观测对象**：本机 Clash Verge（Mihomo）内核当前活跃连接及其累计上传 / 下载字节。Clash 的 `/connections` 只返回活跃连接，不提供历史归档，因此本工具通过周期轮询 + 本地快照差分来重建连接生命周期。
- **多维度统计**：整体、订阅、代理节点、目标网站、本地应用 / 工具；输出总览、趋势、排行、明细与 CSV。
- **最低数据原则**：只保存连接与流量元数据；不读取或存储网页内容、URL 路径与查询串、账号密码、可执行文件完整路径。订阅链接、节点服务器地址与密码、控制接口 `secret` 均不落盘。
- **零额外服务**：仅依赖 Python 标准库与 PyYAML；HTTP 服务只监听本机回环地址，GET 接口只读，唯一的写接口 `POST /api/proxy/action` 仅用于手动代理守护动作并强制页面 token + 同源校验。
- **真实环境优先**：Clash Verge Rev 在服务模式下不开放 TCP 控制端口，仅提供 Unix 套接字 `/var/run/clash-verge-service/users/<uid>/verge-mihomo.sock`，必须优先支持。
- **桌面形态**：macOS 提供菜单栏应用（`app` 子命令与打包 `.app`），与 CLI / 浏览器看板共享同一采集、存储、统计与 Web 内核；打包使用 PyInstaller onedir + PyObjC，不引入新的运行时依赖。
- **代理守护**：复用 `clash-plus-monitor` 技能的判定口径（端口监听 + 系统代理指向 + 经代理 204），并支持 TUN 模式只读识别（`/configs` 的 `tun.enable` 且内核运行视为 `proxy_active`）；`guard.policy` 提供自动 `ensure` / `fix`（默认开启，带防抖、共用冷却与每小时上限，达到上限发 warn 提醒，手动关闭标记持久化到 `meta.guard_manual_stop`），系统状态探测异常时快照 `degraded=true` 并暂停自动动作；在 `run` / `app` 中周期检测并在看板、菜单栏与 `proxy` 子命令中提供手动「开启代理 / 一键修复节点 / 关闭代理 / 节点切换」；不主动修改 Clash 配置文件、不做空闲关闭。系统操作只通过 `networksetup` / `open` / `pgrep` / `pkill` / `osascript` 完成，关闭系统代理仅切换开关并保留服务器与端口字符串（可逆）；TUN 生效时 `stop` 返回 `tun_active` 并提示在 Clash Verge 内关闭 TUN。

---

## 2. 总体架构

```
┌──────────────────────────── clash_traffic_monitor 包 ────────────────────────────┐
│                                                                                   │
│  cli.py ──► config.py ──► clash_api.py（HTTP / Unix socket 客户端）               │
│    │            │                 ▲                                               │
│    │            ▼                 │ GET /version /configs /connections            │
│    │       subscriptions.py       │ PATCH /configs                                │
│    │            │                 │                                               │
│    │            ▼                 │                                               │
│    │        collector.py ─────────┴──► normalize.py ──► storage.py（SQLite WAL）  │
│    │                                                          │                   │
│    │                                                          ▼                   │
│    │                                                      analytics.py            │
│    │                                                          │                   │
│    ├──► guard.py ──► system_control.py（networksetup / open / pkill / 探测）     │
│    │        │             ▲                                                       │
│    │        └──► clash_api.py（/configs /proxies /delay，PUT 切换）             │
│    │                                                          │                   │
│    └──► web.py（仅 127.0.0.1 的 ThreadingHTTPServer） ◄───────┘                   │
│              │                                                                    │
│              └──► static/index.html（单文件看板 + 代理守护面板）                 │
└───────────────────────────────────────────────────────────────────────────────────┘
```

### 进程与线程模型

- `run` 命令：主线程运行 HTTP 服务（`serve_forever`），一个后台守护线程运行采集循环，另一个后台守护线程运行代理守护循环（`guard.run(stop_event)`，每 30 秒采样一次，动作在独立线程执行）；三者共享同一个 `Storage`（`RLock` 保护的单一 SQLite 连接，WAL 模式）。
- `collect` / `serve`：拆分为独立进程，可同时指向同一数据库文件（SQLite WAL 允许一写多读）；二者不启动代理守护（`serve` 只回退展示 `meta.guard_status` 快照）。
- `app` 命令（macOS 菜单栏应用）：主线程运行 `NSApplication` 事件循环（菜单栏 `NSStatusItem`、`NSPopover` + `WKWebView` 浮层、完整看板窗口），另有采集线程、代理守护线程与 HTTP 线程（绑定 `127.0.0.1` 随机空闲端口）；四者共享同一 `Storage`。`menubar.run_app()` 通过回调（`status_provider`、`quit_callback`、`stop_requested`、`consume_show_request`、`wake_callback`、`guard_status_provider`、`guard_action`）与 `cli.py` 协作，不直接依赖采集器与存储模块。
- 退出顺序：`stop_event.set()` → `guard.wake()` → join 采集线程 / 代理守护线程 → `guard.wait_idle(4.0)` 等待正在执行的动作线程（动作中的 `ensure` / `stop` 轮询通过 `stop_event` 立即取消）→ 关闭 HTTP 服务与数据库。
- 采集线程与 HTTP 线程之间的唯一共享状态是 SQLite 中的 `connections` 与 `meta` 表（另有采集器内存状态供菜单栏读取），不依赖进程内缓存，因此拆分进程与组合运行行为一致。

---

## 3. 模块规格

### 3.1 `config.py` — 配置发现与合并

- `candidate_clash_dirs()`：按平台给出 Clash Verge 配置目录候选（macOS 为 `~/Library/Application Support/io.github.clash-verge-rev.clash-verge-rev` 等 4 个；Windows 为 `%APPDATA%` / `%LOCALAPPDATA%`；Linux 为 XDG 目录），要求目录内存在 `clash-verge.yaml` / `config.yaml` / `profiles.yaml` 之一。
- `discover_endpoints()` 候选控制接口优先级：
  1. 显式 `controller`（CLI `--controller`、`CVTM_CONTROLLER`、配置 `controller`）；
  2. 服务模式 Unix 套接字（`/var/run/clash-verge-service/users/<uid>/verge-mihomo.sock`、`/run/...`，仅当文件存在）；
  3. 运行配置中的 `external-controller-unix`（存在时）；
  4. 运行配置中的 `external-controller`，经 `normalize_controller()` 规范化（`:9097` → `http://127.0.0.1:9097`，`0.0.0.0` / `*` / `::` 改写为回环地址，保留 IPv6 方括号）。
- `secret` 读取顺序：`CVTM_SECRET` → `clash-verge.yaml` → `config.yaml`；只存在于 `ClashEndpoint.secret` 字段（`field(repr=False)`）。
- `resolve_settings()` 合并优先级：CLI > 环境变量 > 应用配置（`config.json`）> 默认值。校验：`poll_interval ∈ [0.2, 60]`、`retention_days ≥ 0`、`web_port ∈ [1, 65535]`、`web_host` 非空、`process_matching` 为布尔。应用配置出现未知字段直接报错。
- `GUARD_DEFAULTS` 与 `guard` 配置块：`enabled=true`、`interval=30.0`、`online_probe=true`、`test_url=https://www.gstatic.com/generate_204`、`latency_threshold_ms=3000`、`probe_timeout_ms=5000`、`selector_group=""`、`app_path=""`、`mixed_port=0`。`_validate_guard_config()` 拒绝未知字段与非法类型（布尔不算整数），范围：`interval ∈ [5, 600]`、`latency_threshold_ms ∈ [100, 60000]`、`probe_timeout_ms ∈ [500, 30000]`、`mixed_port ∈ [0, 65535]`、`test_url` 必须 `http(s)://`；字符串字段去首尾空白。`resolve_settings()` 把文件块合并到默认值之上写入 `MonitorSettings.guard`（独立副本）。
- `UPDATE_CHECK_DEFAULTS` 与 `update_check` 配置块：`enabled=true`、`check_interval_hours=24`；`_validate_update_check_config()` 拒绝未知字段，`enabled` 必须为布尔，`check_interval_hours` 为 `[1, 168]` 的整数；`resolve_settings()` 合并到默认值之上写入 `MonitorSettings.update_check`（独立副本）。
- 默认数据目录：macOS `~/Library/Application Support/clash-verge-traffic-monitor`，Linux `$XDG_DATA_HOME` 或 `~/.local/share/clash-verge-traffic-monitor`，Windows `%LOCALAPPDATA%\clash-verge-traffic-monitor`。

### 3.2 `clash_api.py` — 控制接口客户端

- 仅使用 `http.client` 与 `socket`。`_UnixHTTPConnection` 覆写 `connect()` 连接 `AF_UNIX` 套接字；TCP 支持 `http://` 与 `https://`（含 base path）。
- 所有请求带 `Authorization: Bearer <secret>`（存在时）与自定义 `User-Agent`；每次请求新建连接、用后关闭，天然规避长连接失效问题。
- 异常分层：
  - `ClashAPIError`（基类，含 `status`）；
  - `ClashAuthError`（401 / 403，提示检查 secret）；
  - `ClashUnavailableError`（连接失败 / 超时 / 套接字不存在，附可读原因）；
  - `ClashControllerError`（所有候选接口均不可用，汇总各候选失败原因）。
- `discover_controller()` 依次对候选调用 `GET /version`，返回第一个成功的 `DiscoveredController`。
- 响应校验：`/version`、`/configs` 必须是 JSON 对象；`/connections` 必须是对象且 `connections` 为列表或缺失（缺失视为空）。
- 代理守护辅助方法：`get_proxies()`（`GET /proxies`，校验 `proxies` 为对象）、`get_proxy(name)`（`GET /proxies/{quote(name)}`）、`select_proxy(group, name)`（`PUT /proxies/{quote(group)}`，body `{"name": name}`）、`get_delay(name, url, timeout_ms=5000)`（`GET /proxies/{name}/delay?url=…&timeout=…`，HTTP 超时取 `max(2.0, timeout_ms/1000 + 2.0)`，非数值 `delay` 抛 `ClashAPIError`）。所有请求方法支持可选 `timeout` 覆盖默认 5 秒。

### 3.3 `subscriptions.py` — 订阅与节点映射

- 数据来源：`<clash_dir>/profiles.yaml`（`current` 与 `items`）与 `profiles/<file>`。只处理 `type ∈ {remote, local}` 的条目（`merge` / `script` / `rules` / `proxies` / `groups` 属于片段，不是独立订阅）。
- 安全：`_safe_profile_path()` 把文件路径解析后校验仍位于 `profiles/` 目录内，越界路径跳过并记录警告。
- 节点名清洗：以「剩余流量 / 套餐到期 / 距离下次 / 到期时间 / 官网 / 流量重置 / expire / remaining / traffic」开头的条目视为信息型占位，不参与映射。
- 索引结构：`node_candidates`（精确）、`_node_ci`（不区分大小写兜底）、`group_candidates`（代理组名）、`profiles_by_name`。
- `resolve(node, chains) -> (proxy_node, proxy_group, subscription)`：
  1. 内置目标（`DIRECT` / `PASS` / `COMPATIBLE` → 直连；`REJECT*` → 拦截）直接返回大写节点名；
  2. 节点名精确匹配 → 若命中多个订阅，`_pick()` 依次按「仅一个当前订阅 → 策略链分组与订阅分组有交集 → 当前订阅优先、再按配置顺序」消歧；
  3. 不区分大小写匹配兜底（保留原始节点名拼写）；
  4. 节点未收录（例如订阅刚刷新）时，用策略链中的订阅名或代理组名反查所属订阅；
  5. 仍无法归属 → `未识别订阅`。

### 3.4 `normalize.py` — 去隐私规范化

**应用名 `normalize_app(processPath, process)`**

| 输入形态 | 处理 |
| --- | --- |
| macOS `.app` 包内可执行文件 / 嵌套 Helper | 取路径中**最外层** `.app` 之前的名字（正则 `(?:^\|/)([^/]+)\.app(?:/\|$)`），Helper 归并到主应用 |
| Windows `.exe` 路径 | 取 basename，去 `.exe` 后缀 |
| Linux 可执行文件 / `.AppImage` | 取 basename，去 `.AppImage` 后缀 |
| 无路径仅有进程名 | 取进程名 basename |
| 命中别名表（chrome、code、wechat、node、qq、dingtalk、mihomo 等） | 映射为可读名（`Google Chrome`、`Visual Studio Code`、`WeChat`、`Node.js` 等） |
| 空值 / 非法 / 超长 | 返回 `未知应用` 或截断至 64 字符；去除控制字符 |

**目标网站 `normalize_site(host, destinationIP, sniffHost)`**

1. 优先从 `host`、`sniffHost` 中提取合法主机名（接受 URL 时取 `urlsplit().hostname`，自动剥离 scheme、userinfo、路径、查询串、fragment、端口；统一小写并去掉尾部点）；
2. 若 `host` 实为 IP 字面量，则依次对 `host`、`sniffHost`、`destinationIP` 做 IP 规范化（含 `[IPv6]:port`、`%zone` 处理）；
3. 全部缺失或非法 → `未知目标`。主机名正则限制为 `[0-9a-z\u0080-\U0010ffff._:-]`，长度 ≤ 253，拒绝空白、控制字符与 `..`。

### 3.5 `collector.py` — 采集管线

**连接解析 `parse_connection(raw, now_ms, index)`**（字段映射）

| Mihomo 字段 | 存储字段 | 变换 |
| --- | --- | --- |
| `id` | `id` | 必须为非空字符串，≤128 字符 |
| `start` | `started_at` | ISO-8601 → epoch ms（纳秒截断为微秒）；缺失 / 非法 / 超过当前时间 5 分钟以上 → `now_ms` |
| `upload` / `download` | `upload_bytes` / `download_bytes` | 非布尔转非负整数；两者之和为 0 → 整条丢弃 |
| `chains[]` | `chains` + `proxy_node` / `proxy_group` / `subscription` | 去空、去非字符串、最多 12 项；`chains[0]` 交给 `SubscriptionIndex.resolve` |
| `rule` | `rule` | 仅保留 `[A-Za-z0-9_.\- ]`，≤40 字符 |
| `metadata.processPath/process` | `app` | `normalize_app` |
| `metadata.host/destinationIP/sniffHost` | `site` | `normalize_site` |
| `metadata.network` | `network` | 白名单字符、小写、≤16 |
| `metadata.type` | `connection_type` | 白名单字符、≤24 |
| 其他（`processPath` 原文、`destinationPort`、`sniffHost` 原文、`uid`、`inboundUser` 等） | 不存储 | — |

**应用识别状态机**

- `_apply_process_matching()`：读取 `/configs` 的 `find-process-mode`；若为 `always` → 状态 `enabled`；否则 `PATCH /configs {"find-process-mode": "always"}` 后复查，成功 → `patched`；复查仍非 `always` 或调用异常 → `failed`；配置显式关闭 → `off`。
- 复查频率：启动时一次，之后每 15 秒（`PROCESS_MODE_RECHECK_SECONDS`）在轮询成功后检查，以应对切换配置 / 重启 Clash 将运行时设置重置为 `strict`。
- `process_matching_state`、`process_mode` 写入 `meta`，由状态接口呈现给看板；`patched` 状态会提示「开启前已存在的连接可能仍显示为未知应用」。

**单轮轮询 `poll_once()`**

1. `GET /connections`，失败 → `_write_failure_meta()`（不调用存储同步，已有数据与活跃状态保持不变）；
2. 每 60 秒刷新一次订阅索引（`_load_index`），失败保留上一份；
3. 逐条 `parse_connection`，单条异常计数到 `skipped` 并继续；
4. `storage.sync_snapshot(parsed, at)`：失败 → 记录错误，不修改数据；
5. `_maybe_prune(at)`：每 6 小时按保留天数清理已结束记录；
6. 写入 `meta`（最近轮询时间 / 成功时间 / 错误 / 连续失败次数 / 耗时 / 观测数等）。

**常驻循环 `run(stop_event)`**

- 启动：写 `collector_started_at` 等初始 meta，`close_stale_active()` 归档上次异常退出的遗留活跃记录。
- 未连接时按退避重连：`backoff = min(max(poll_interval, 1.0) × 1.6^(n-1), 5.0)`；每天只在前 1 次和每 10 次失败时输出警告日志。
- 连接后按 `poll_once()` → 成功则等待 `poll_interval - elapsed`；失败则按 `min(max(poll_interval, 1.0) × failures, 5.0)` 退避，连续失败 ≥ 2 次时丢弃客户端并重新探测候选接口（`REDISCOVER_AFTER_FAILURES`）。
- 退出（`stop_event` 或 SIGINT/SIGTERM）：`close_stale_active()` 归档活跃记录，写入 `collector_stopped_at`、清空 `collector_pid`、将速率归零。

**实时速率与进程内状态**

- `_update_rates_success(at)`：每轮成功同步后调用 `storage.traffic_totals()` 取全库累计上传 / 下载字节，与上次成功采样按毫秒时间差求增量，得到 `upload_bps` / `download_bps`（整数，字节/秒），写入 `meta.upload_rate_bps` / `download_rate_bps` / `rates_at`。首次成功采样没有历史基线，速率为 0。
- `_reset_rates(connected=False)`：连接失败、断开重连、归档清理与正常退出时清空采样基线并把内存速率清零，避免显示过期速率。
- `snapshot_state()`：加锁返回 `{connected, upload_bps, download_bps, last_success_at}`，供菜单栏定时器每 0.5 秒读取；`request_rediscover()`：置位重新探测事件，常驻循环在下一轮丢弃旧客户端并重新执行控制接口发现（休眠唤醒后调用）。

### 3.6 `storage.py` — SQLite 持久化

```sql
CREATE TABLE connections (
    id               TEXT PRIMARY KEY,
    started_at       INTEGER NOT NULL,
    first_seen_at    INTEGER NOT NULL,
    last_seen_at     INTEGER NOT NULL,
    ended_at         INTEGER,
    active           INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    app              TEXT NOT NULL,
    site             TEXT NOT NULL,
    proxy_node       TEXT NOT NULL,
    proxy_group      TEXT NOT NULL DEFAULT '',
    subscription     TEXT NOT NULL,
    network          TEXT NOT NULL DEFAULT '',
    connection_type  TEXT NOT NULL DEFAULT '',
    rule             TEXT NOT NULL DEFAULT '',
    chains_json      TEXT NOT NULL DEFAULT '[]',
    upload_bytes     INTEGER NOT NULL DEFAULT 0 CHECK (upload_bytes >= 0),
    download_bytes   INTEGER NOT NULL DEFAULT 0 CHECK (download_bytes >= 0),
    updated_at       INTEGER NOT NULL
);
-- 索引：started_at / subscription / proxy_node / site / app / (active, last_seen_at)
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE guard_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms       INTEGER NOT NULL,
    kind        TEXT NOT NULL,              -- ensure / fix / stop / switch
    ok          INTEGER NOT NULL CHECK (ok IN (0, 1)),
    code        TEXT NOT NULL DEFAULT '',   -- 结果码，如 enabled / cooldown / stopped
    message     TEXT NOT NULL,              -- 中文结果说明
    detail_json TEXT NOT NULL DEFAULT '{}'  -- 策略组 / 节点 / 延迟等元数据
);
-- 索引：guard_events(at_ms)
CREATE TABLE subscription_snapshots (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    uid    TEXT NOT NULL,
    at_ms  INTEGER NOT NULL,
    used   INTEGER NOT NULL CHECK (used >= 0),
    total  INTEGER NOT NULL CHECK (total >= 0),
    expire INTEGER NOT NULL DEFAULT 0,
    UNIQUE (uid, at_ms)
);
CREATE TABLE notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms      INTEGER NOT NULL,
    kind       TEXT NOT NULL,               -- subscription / guard / guard_action / subscription_action
    level      TEXT NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'warn', 'err')),
    title      TEXT NOT NULL,
    message    TEXT NOT NULL,
    dedupe_key TEXT NOT NULL DEFAULT ''
);
CREATE TABLE node_delays (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at_ms      INTEGER NOT NULL,
    node       TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    delay_ms   INTEGER NOT NULL CHECK (delay_ms >= -1),  -- -1 表示超时 / 失败
    UNIQUE (at_ms, node, group_name)
);
-- 索引：(uid, at_ms) / notifications(at_ms) / notifications(dedupe_key, at_ms) / node_delays(at_ms) / node_delays(node, at_ms)
```

**快照同步 `sync_snapshot(observed, now_ms)`（单事务）**

- 过滤 `id` 为空或 `upload + download == 0` 的条目，同一 `id` 重复出现时后者覆盖前者；
- `INSERT ... ON CONFLICT(id) DO UPDATE`：`started_at = MIN(旧值, 新值)`、`upload_bytes/download_bytes = MAX(旧值, 新值)`、`active = 1`、`ended_at = NULL`，元数据字段取最新快照；
- 不在本快照中的活跃记录：`active = 0, ended_at = last_seen_at`（最后一次被观察到的时间）；
- 返回 `SyncResult(observed, inserted, closed)`。

**其他操作**：`close_stale_active()`（归档全部活跃记录，用于启动恢复与退出）；`prune(retention_days, now)` 只删除 `active = 0 且 last_seen_at < cutoff` 的记录；`traffic_totals()` 返回全库累计 `(upload, download)` 字节，用于实时速率计算；`meta` 读写用 JSON 编解码，损坏值读取时回退默认值；`schema_version` 高于程序支持值时抛出 `StorageError` 拒绝打开。WAL + `synchronous=NORMAL` + `busy_timeout=5000`，类内 `RLock` 串行化共享连接访问。

`meta` 主要键：`schema_version`、`collector_started_at`、`collector_stopped_at`、`collector_pid`、`monitor_version`、`poll_interval`、`retention_days`、`process_matching_enabled`、`process_matching_state`、`process_mode`、`controller_kind`、`clash_version`、`subscriptions_loaded`、`nodes_mapped`、`last_poll_at`、`last_poll_ok`、`last_success_at`、`last_error`、`last_error_at`、`consecutive_failures`、`last_poll_ms`、`last_observed`、`last_skipped`、`last_inserted`、`last_closed`、`upload_rate_bps`、`download_rate_bps`、`rates_at`、`guard_status`（最近一次代理检测快照）、`guard_switch_history`（最近 1 小时内的节点切换时间戳列表）。

代理守护接口：`add_guard_event(kind, ok, code, message, detail=None, now_ms=None) -> int`、`recent_guard_events(limit=10)`（新 → 旧，返回 `{id, at_ms, kind, ok, code, message, detail}`）、`prune()` 同时清理早于保留期的 `guard_events`。

订阅快照与提醒接口：`add_subscription_snapshots(rows: [(uid, used, total, expire)], at_ms=None) -> int`（`INSERT OR IGNORE`，同 `(uid, at_ms)` 去重，返回实际新增条数）、`subscription_snapshots(since_ms=None, uid=None, limit=5000)`（按 `at_ms ASC, id ASC`，返回 `{uid, at_ms, used, total, expire}`）；`add_notification(kind, level, title, message, dedupe_key="", at_ms=None) -> dict`（非法 `level` 降级为 `info`）、`recent_notifications(limit=20)`（新 → 旧，不返回 `dedupe_key`）、`last_notification_at(dedupe_key) -> int | None`（`MAX(at_ms)`，用于跨重启冷却）。`prune()` 一并删除早于保留期的 `subscription_snapshots` 与 `notifications`，并保证 `notifications` 最多保留最近 500 条。`SCHEMA_VERSION` 为 2：`node_delays` 表同样以 `CREATE TABLE IF NOT EXISTS` 幂等创建，`_migrate` 把旧库（`schema_version < 2`）的版本号升级为 2。

节点延迟接口：`add_node_delays(rows: [(node, group_name, delay_ms)], at_ms=None) -> int`（`INSERT OR IGNORE`，同 `(at_ms, node, group_name)` 去重，`delay_ms` 下限 `-1`，同事务清理超过 7 天的旧样本，返回实际新增条数）、`node_delay_samples(since_ms=None, until_ms=None, *, node=None, group_name=None, limit=50000)`（按 `at_ms ASC, id ASC`，返回 `{at_ms, node, group_name, delay_ms}`）、`latest_node_delays(since_ms=None) -> {node: {at_ms, delay_ms}}`（按节点取最新一次采样，供按地区选点与状态展示）、`prune_node_delays(now_ms=None) -> int`；`NODE_DELAY_RETENTION_DAYS = 7`，`prune()` 一并清理。

### 3.7 `analytics.py` — 统计口径实现

**过滤模型 `Filters(since_ms, until_ms, subscription, node, site, app, search, range_key)`**

- `resolve_filters(params, now_ms, tz)` 解析：`range`（`1h` / `6h` / `24h` / `7d` / `30d` / `90d` / `all`，默认 `24h`）或 `since` / `until` 自定义窗口（任意时间戳格式：epoch 秒 / 毫秒、带时区 ISO-8601、无时区 ISO 按本地时区解释；`until` 缺省为 `now`）。维度过滤为精确等值；`search` 以小写 `instr()` 在 `app / site / proxy_node / subscription` 中做子串匹配。
- `details` / `export_csv` 排序字段白名单：`time → started_at`、`upload → upload_bytes`、`download → download_bytes`、`total → upload_bytes + download_bytes`；方向仅 `asc` / `desc`。

**分类 SQL 谓词**（`subscriptions.BUILTIN_NODES` 生成）

- 代理：`UPPER(proxy_node) NOT IN ('DIRECT','PASS','COMPATIBLE','REJECT','REJECT-DROP','REJECT-TINYGIF')`
- 直连：`UPPER(proxy_node) IN ('DIRECT','PASS','COMPATIBLE')`
- 拦截：`UPPER(proxy_node) IN ('REJECT','REJECT-DROP','REJECT-TINYGIF')`

三者互斥且并集为全部记录，故恒有 `proxied.total + direct.total + blocked.total = totals.total`。

**趋势算法**

1. 以 `_floor_local(started_at, interval, tz)` 把每条记录归入本地时间桶（5m / 30m / 1h 取整到对应分钟或整点，6h 取 0/6/12/18 时，1d 取本地零点）。
2. 起点为 `_floor_local(actual_since)`；`range=all` 时 `actual_since` 取筛选后最早记录的 `started_at`（无记录返回空点集）。
3. `_bucket_sequence(start_key, end_key, interval, tz)` 枚举区间内全部真实桶：按本地「墙上时间」步进，同时尝试 `fold=0/1` 两个可能时刻，并用 `_floor_local(ts) == ts` 校验，因此春令时不存在的本地小时不会生成桶、秋令时重复的本地小时会生成两个不同时间戳的桶；桶数超过 `MAX_BUCKETS = 4000` 抛出 `AnalyticsError`。
4. 缺失桶补零；`peak` 为总量最大的桶（全零时为 `None`）。因每个桶键与步骤 1 的归桶键来自同一 `_floor_local`，趋势各桶之和恒等于总览总量。

**明细与导出**

- 明细返回 `started_at, app, site, proxy_node, subscription, upload, download, total, active, ended_at, last_seen_at, network, connection_type, rule`，页码超出范围时收敛到最后一页。
- CSV 列顺序固定；时间用带本地时区偏移的 ISO-8601（如 `2026-12-29T10:00:00+08:00`）；状态为「活跃 / 已结束」；以 `= + - @ \t \r` 开头的文本单元格前加 `'`（`_csv_safe`）防公式注入；BOM 由 Web/CLI 层按需添加，导出函数本身不写 BOM 以便管道使用。

**日报与周报**

- `resolve_period(kind, anchor, tz) -> (label, start_ms, end_ms)`：`kind ∈ {day, week}`；`anchor` 为 `YYYY-MM-DD`（缺省取本地今天），非法抛 `AnalyticsError`。`day` 取锚点自然日 `[00:00, 次日 00:00)`，`label=YYYY-MM-DD`；`week` 取所在 ISO 周 `[周一 00:00, 下周一 00:00)`，`label=YYYY-Www`。时区按 `tz` 本地时间计算。
- `Analytics.report(kind="day", anchor=None, top_n=5)`：校验 `top_n ∈ [1, 20]`；对当前周期区间与紧邻的上一等长周期分别 `overview`，当前周期再 `rankings`；返回 `{kind, label, period{kind, label, start_ms, end_ms, start, end, timezone}, totals{upload, download, total, connections}, compare{start_ms, end_ms, totals, delta_bytes, delta_ratio}, subscriptions[{key, upload, download, total, connections, share}], apps, sites, nodes, generated_at}`，`delta_ratio = None` 当上一周期用量为 0。
- `render_report_markdown(report)` 输出「流量日报 / 周报」标题、统计区间、总流量、环比（上一周期无数据时说明）、订阅用量与应用 / 网站 / 节点 Top 表；`render_report_csv(report)` 表头 `section,name,upload_bytes,download_bytes,total_bytes,connections,share`，行含 `totals`、`previous_totals` 与各排行（文本经 `_csv_safe`）；无数据时显示 `（无数据）` 而非报错。

### 3.8 `web.py` — 本地服务与状态汇总

- `ThreadingHTTPServer`（`daemon_threads=True`、`allow_reuse_address=True`）绑定 `settings.web_host:web_port`；启动时读取一次 `static/index.html` 缓存在内存；端口占用等 OSError 转为 `WebServerError`。
- 路由与错误映射见 README 的 API 表格；`AnalyticsError → 400`、`StorageError / sqlite3.Error → 503`（不泄露内部错误细节，仅记日志）、`BrokenPipeError / ConnectionResetError` 静默、其余异常 `500` 并记录堆栈。
- 响应头：`Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`，HTML 响应附加 `Content-Security-Policy`（`default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'`）。
- `build_status(storage, settings, now_ms)`：从 `meta` + `storage.stats()` 计算
  - `alive = anchor 非空 且 未停止（stopped_at 早于 started_at） 且 now - anchor ≤ max(5000, 4 × poll_interval × 1000)`，其中 `anchor = max(started_at, last_poll_at)`；
  - `clash_connected = alive 且 last_poll_ok`；非存活时 `consecutive_failures` 归零、不显示控制器、`rates` 归零；
  - `process_matching.enabled/state/mode/ok/hint` 按「未运行 / 关闭 / enabled / patched / off / 未知」生成中文提示；
  - `rates = {upload_bps, download_bps}`：仅当 `alive 且 clash_connected` 时取 `meta.upload_rate_bps / download_rate_bps`（非负整数），否则为 0；
  - 输出结构：`server_time, timezone, monitor_version, rates{…}, collector{…}, clash{version, controller_kind, controller_label}, process_matching{…}, storage{…}, retention_days`。
- `format_dashboard_url(host, port)`：`0.0.0.0 / :: / *` 映射为 `127.0.0.1`，IPv6 加方括号；`app` 使用该函数拼接随机端口地址。
- 代理守护路由：
  - `GET /api/proxy/status` → `build_proxy_status(storage, guard)`：有守护时取 `guard.status(include_events=True)`；无守护（`serve`）或异常时回退：以 `default_proxy_status()` 为底，把 `meta.guard_status` 中除 `running / level / summary / hint / action / events` 外的字段填回，强制 `running=false`、`level=unknown`、`summary="代理守护未运行"`、`action=None`，附 `recent_guard_events(5)` 与 `last_action=events[0]`。`/api/status` 顶层键保持不变。
  - `GET /api/subscriptions` → `MonitorHTTPServer.profiles`（`ProfilesService`）存在时返回 `service.status()`；不存在时返回固定形状（`available=false`、`reason="订阅管理未启用：未找到 Clash Verge 配置目录"`、`profiles=[]`、`backups=[]`、`alerts={}`、`auto_update={enabled: false, running: false}`）。
  - `GET /api/notifications` → `_notifications_payload()`：`{enabled, items: alerts.list_notifications(30), generated_at}`，`alerts` 缺省时以 `AlertCenter(settings, storage)` 构造；`no-store`。
  - `GET /api/report` → 参数 `kind`（`day` / `week`，默认 `day`）、`date`（`YYYY-MM-DD`，默认今天）、`top`（`parse_limit(..., 5, 20)`）、`format`（`json` / `md` / `csv`，默认 `json`）：调用 `analytics.report(...)`；`md` / `csv` 作为附件下载（`Content-Disposition`，文件名 `clash-traffic-report-<label>.<fmt>`，csv 带 UTF-8 BOM），非法周期 / 日期 / Top / 格式由 `AnalyticsError` 转 400。
  - `GET /api/update` → `self.updates.check()`（`UpdateChecker`），返回 `{enabled, current, checked_at, has_update, latest, url, published_at, error}`；`update_check.enabled=false` 时附 `disabled=true` 且不请求网络；缓存未过期直接返回缓存结果。
- CLI 组装：`_create_alerts(settings, storage)` 创建共享 `AlertCenter` 并注入 `_create_guard`、`_create_profiles` 与 Web 服务；`run` / `serve` 在启动后调用 `profiles.start_scheduler(stop_event)`，退出时 `stop_scheduler(timeout=2.0)`；`cmd_app` 同样启动调度线程，并把 `alerts.menubar_summary` 作为 `alert_provider` 传给 `menubar.run_app`。
- 写接口共用校验 `_validate_write_request()`：`MonitorHTTPServer.csrf_token = secrets.token_urlsafe(24)`（每次启动随机）；`GET /` 响应时把 `index.html` 字节中的 `__CVTM_TOKEN__` 占位符替换为实际 token（`<meta name="cvtm-token">`）。处理顺序：`X-CVTM-Token` `hmac.compare_digest`（403）→ `Origin` 白名单 `http://127.0.0.1|localhost|[::1]:<port>`（缺失允许，否则 403）→ `Sec-Fetch-Site ∈ {same-origin, none}`（缺失允许，否则 403）→ `Content-Type` 必须 `application/json`（415）→ `_read_json_body(limit=4096)`（Content-Length 缺失/非法 400、空体 400、超限 413、非 JSON 或非对象 400）。
- 代理守护路由（写接口）：
  - 校验通过后守护缺失 503 → `action ∈ {check, ensure, fix, stop}`（400）→ `check` 调 `request_check()`，其余调 `start_action(action, confirm=(confirm is True), source="web")`；`GuardError` 中 `busy → 409`，其余（`confirm_required` / `disabled` / `bad_action`）→ 400 `{"error", "code"}`；成功 `202 {"accepted": true, "action": ...}`。存储异常映射 503。
- 订阅管理路由（写接口）：
  - `POST /api/subscriptions/action`：校验通过后 `service` 为 `None` → 503；`action ∉ {add, update, activate, delete, restore}` → 400「不支持的订阅操作，仅支持 add / update / activate / delete / restore」；调用 `service.start_action(action, data, source="web")` 后台执行；`ProfilesError`：`busy → 409`，`unavailable → 503`，其余 → 400 `{"error", "code": exc.code}`；成功 `202 {"accepted": true, "action": action}`。
  - 写盘、备份与回滚细节见 3.14；`do_POST` 接受 `/api/proxy/action` 与 `/api/subscriptions/action`，其余路径走 `_method_not_allowed`（405）；`PUT / PATCH / DELETE` 统一 405。

### 3.9 `static/index.html` — 单文件看板

**约束**：零外部请求（满足 CSP 与离线使用）；所有样式在 `<style>`、脚本在单个 `<script>` 内；所有动态文本经 `esc()` 转义后写入，事件委托使用索引 / 固定标识而非拼接原始值到属性。

**状态模型**：`range / sinceIso / untilIso / subscription / node / site / app / search / interval / limit / rankTab / page / pageSize / sort / order / autoRefresh / view`，以及缓存 `optionsData / trendData / rankingsData / overviewData / statusData / proxyData / subscriptionData / notificationData` 与挂起渲染状态 `pendingTrend / pendingDetails`；代理守护相关状态为 `proxyPollTimer / proxyLocalMsg / stopArmedUntil / stopArmTimer`；订阅管理相关状态为 `subLocalMsg / subPollTimer / deleteArmedUid / deleteArmedUntil / deleteArmTimer / restoreArmedName / restoreArmedUntil / restoreArmTimer / pendingAddClear`；监控面板使用 `lastMonitorHtml` 做渲染签名去重。

**刷新管线**：`loadAll()` 并发请求 `status / proxy / subscriptions / notifications / overview / trend / rankings / details`（`Promise.allSettled`），使用递增序号丢弃过期响应；成功的面板分别渲染，失败的汇总到顶部错误横幅并可点击「重试」；`AbortController` 8 秒超时；自动刷新每 5 秒、页面隐藏时跳过，可通过「自动刷新」开关关闭。横幅区分两类来源：数据刷新错误（成功刷新后自动清除）与本地表单校验提示（`setFormBanner`，置 `formBanner` 标记；后台定时刷新成功时保留，仅在用户手动刷新 / 重置 / 重新应用合法范围 / 点击重试后清除），避免自动刷新把「开始时间必须早于结束时间」等校验提示瞬间清掉。

**视图切换**：`#viewNav` 下三个按钮 `监控面板 / 订阅管理 / 流量看板` 分别对应 `#viewMonitor` / `#viewSubscriptions` / `#viewBoard`（`hidden` 切换，`aria-current="page"` 标记当前项，选择写入 `localStorage["cvtm.view"]`，刷新后恢复）。`switchView(view, save, scrollTop)` 切换后给该视图内 `.reveal` 元素补 `.in`，切到「流量看板」时立即以实际宽度重绘趋势图，切到「监控面板」时重绘概览卡片，首次切到「订阅管理」时在未加载数据的情况下补拉 `/api/subscriptions`。`[data-goto]` 按钮（监控面板内的快捷入口）通过事件委托调用 `switchView`。

**监控面板**：`renderMonitor()` 读取 `statusData / proxyData / overviewData / subscriptionData / notificationData` 渲染 7 张卡片——采集状态（Clash 版本、控制接口、最近采集 / 最后尝试、轮询间隔、连接记录、数据库与保留期）、当前订阅（来源主机、当前节点 · 策略组、节点 / 策略组数、已用 / 总量、到期、更新时间）、代理守护（级别、事实项、未运行提示）、流量概览（当前筛选范围的总量、上传 / 下载、代理 / 直连占比、连接数）、订阅余量（`total > 0` 的订阅按已用比例绘制进度条，余量低于 `alerts.low_quota_ratio` 时变警示色）、提醒（`notificationData.items` 最近 8 条，`warn` / `err` 高亮；提醒关闭 / 无数据时给出说明）与最近动态（合并代理守护 `events` 与 `subscriptionData.last_action`，按时间倒序取前 6 条）。面板顶部 `#monitorMeta` 显示自动刷新状态与更新时间。`renderStatus` / `renderProxy` / `renderOverview` / `renderNotifications` / `renderSubscriptions` 结束时都会调用 `renderMonitor()`；卡片 HTML 与上次相同（`lastMonitorHtml`）时跳过 DOM 替换，避免 5 秒轮询打断按钮焦点。

**订阅管理**：`renderSubscriptions(data)` 渲染状态条（Clash Verge 运行状态、订阅数量、当前订阅、进行中的操作与自动更新状态；不可用时显示 `reason`）、操作提示条（优先级：本地校验消息 `subLocalMsg` > 进行中提示 > 10 分钟内的 `last_action` 结果）与订阅卡片；忙碌或不可用时禁用表单与按钮。卡片展示当前徽章、类型、「余量不足」（`p.low_quota`）与「即将到期」（`p.expiring_soon`）徽章、流量进度条（或「未提供流量信息」）、`forecastHtml(p)`（近 30 天快照 SVG 折线 `sub-spark`、近 7 天日均消耗与「预计可用 N 天」，≤3 天标警示、≤7 天标提醒，样本不足时显示「趋势数据积累中 / 近期无消耗」）、来源主机、节点 / 策略组、当前节点（`selectedNodeOf` 取首个非 `GLOBAL` 且有 `now` 的条目）、更新时间（`tsMs` 兼容秒 / 毫秒时间戳）、更新间隔 / 自动更新、到期时间（`expireText`，`0` 显示「长期 / 无到期」）与解析异常提示；当前订阅不显示「设为当前」且「删除」禁用。`sendSubscriptionAction(action, payload)` 读取 `<meta name="cvtm-token">` POST `/api/subscriptions/action`，成功后清空本地消息并刷新，`busy` 时以 1.5 秒间隔轮询 `/api/subscriptions`；`删除` 为两段式确认：首次点击进入 5 秒待确认（按钮变「确认删除」），再次点击才发送 `confirm: true`，超时自动复位；新增表单在浏览器端校验名称必填与 `http(s)` 前缀（不通过时只显示本地提示、不发请求），提交成功后由 `pendingAddClear` 在下一次刷新时清空表单，失败则保留用户输入；输入框编辑时清除本地校验提示。`renderBackups(d)` 在 `#backupList` 列出 `d.backups`（目标文件、类型徽章、备份文件名、时间、大小）与「恢复此备份」按钮；`#backupList` 点击委托实现恢复两段式确认：首次点击置 `restoreArmedName` 并变「确认恢复」（`.danger.armed`），5 秒内再次点击同一备份才发送 `{action: "restore", backup, confirm: true}`，超时或点击其它备份复位并重绘，忙碌时禁用，重绘前后恢复按钮焦点。`renderSubscriptions` 在 `#subCards` 重绘前后记录并恢复按钮焦点。

**图表隐藏渲染**：`renderTrend` 在容器宽度为 0（视图隐藏）时直接返回，避免以兜底宽度绘制 SVG 撑宽布局；切回「流量看板」时由 `switchView` 与 `ResizeObserver` 以实际宽度重绘；`.chart-svg` 额外设置 `max-width:100%;height:auto` 作为兜底。

**代理守护面板**：`renderProxy(data)` 按 `level` 显示 ▲ 状态（`ok` 代理正常 / `off` 代理未开启 / `offline` 已开启但无法联网 / 未运行 `unknown`），并渲染事实项（Clash Verge 运行、系统代理是否指向端口、端口监听、经代理联网与延迟、控制接口、当前节点 · 策略组、手动关闭标记）；按钮显隐：`重新检测` 始终可用；`开启代理` 仅 `running && !vpn_on`；`一键修复` 仅 `running && vpn_on && (!online || level==='offline')`；`关闭代理` 仅 `running && (vpn_on || system_proxy_on)`；`action.running` 时全部禁用并显示进度（`正在开启 / 修复 / 关闭 / 检测…`），并以 1.5 秒间隔轮询 `/api/proxy/status`。`sendProxyAction(action, confirm)` 读取 `<meta name="cvtm-token">`（占位符或缺失时报错提示刷新），带 `X-CVTM-Token` 与 `{action, confirm}` POST 到 `/api/proxy/action`；成功清空本地消息，`check` 延时 0.7 / 2.6 秒拉取，其余立即刷新。`关闭代理` 为两段式确认：首次点击进入 5 秒待确认（按钮变「确认关闭代理」并提示后果），再次点击才发 `confirm: true`；超时自动复位，期间不发送请求。面板底部渲染最近 4 条事件（`开启代理/修复节点/关闭代理/切换节点` 标签）。CSS 全局规则 `[hidden]{display:none!important}` 确保带 `.btn{display:inline-flex}` 的隐藏按钮不会显示。

**防打断机制**（对比刷新前后 `viewSignature()`，由时间范围、自定义区间、维度筛选、搜索、粒度组成）：

- 仅当 `viewSignature` 变化时才播放柱子 / 排行条 / 分布条的生长动画，定时轮询只原位更新数值；
- 指针悬停或键盘聚焦在图表上（且签名未变）时，新到的趋势数据暂存 `pendingTrend`，离开 / 失焦后以无动画方式补绘；
- 明细表中存在非折叠文本选区时，新到的明细暂存 `pendingDetails`，通过 `selectionchange` 在选区取消后补绘。

**图表**：SVG 堆叠柱状图（下载在下、上传在上），Y 轴取 nice ceiling 的 4 等分网格，X 轴标签数量按可用宽度自适应；日期标签在 `1d` 粒度、跨天或跨度超过 24 小时时显示为 `MM-DD HH:mm`，否则 `HH:mm`；`ResizeObserver` 防抖重绘（不带动画）。悬停使用列高亮 + 固定定位浮层；聚焦后 `←/→/Home/End/Esc` 可逐点查看，浮层内容含时间、下载、上传、合计。图表附带 `role="img"`、`aria-label` 及隐藏的整图摘要（`#trendAria`）。

**响应式与无障碍**：移动优先 CSS；≤760px 时明细表 `thead` 隐藏、每行变为带 `data-label` 前缀的卡片；滚动渐入通过 `IntersectionObserver` 给 `.reveal` 添加 `.in`；`prefers-reduced-motion` 下禁用所有动画并直接显示内容；支持 `prefers-color-scheme` 深浅色；跳转链接、`:focus-visible`、`aria-pressed`（时间范围 / 排行行）、`aria-selected` + 方向键（排行标签页）、`aria-sort`（明细表头）、`aria-current="page"`（分页）、`aria-live`（状态胶囊、错误横幅）。

### 3.10 `instance.py` — 单实例锁与唤起

- `SingleInstanceLock(data_dir, name=APP_LOCK_NAME)`：以 `O_RDWR | O_CREAT`（权限 `0600`）打开 `<数据目录>/<name>`，POSIX 使用 `fcntl.flock(LOCK_EX | LOCK_NB)`，Windows 使用 `msvcrt.locking(LK_NBLCK)`；获取成功后截断并写入当前 PID。进程退出（包括异常退出）时由内核自动释放 `flock`，不会残留死锁。
- `APP_LOCK_NAME = "app.lock"` 仅约束 `app`（窗口唤起语义）；`COLLECTOR_LOCK_NAME = "collector.lock"` 由 `collect` / `run` / `app` 共同持有（`cli._acquire_collector_lock`），保证同一数据目录同时只有一个采集实例；第二个采集进程打印持有者 PID 提示后以非零码退出。
- `holder_pid()`：读取锁文件中的数字 PID（仅用于向已有实例发送唤起信号，不作为加锁依据）。
- `notify_show_request(pid)`：向持锁进程发送 `SIGUSR1`（非 POSIX 平台返回 `False`）；`cmd_app` 在加锁失败时调用它并打印「应用已在运行，已请求显示看板。」后返回 0。

### 3.11 `menubar.py` — macOS 菜单栏壳

- 顶层仅依赖标准库；`format_rate_compact()`（`0B / 512B / 1.5K / 12M`）、`format_rate_full()`（`12.3 KB/s`）与 `format_status(state, alert=None)`（菜单栏标题 + 悬停提示，未连接返回「Clash 未连接」；`alert.count > 0` 时标题追加 ` ⚠`、tooltip 追加 ` · N 条提醒：最新标题`）不依赖 PyObjC，可直接单元测试。
- `run_app(..., alert_provider=None)`：在函数内延迟导入 `AppKit`、`WebKit`、`objc` 与 `Foundation`，缺失时抛出 `MenubarError` 并给出安装提示，保证非 macOS 环境与 `run/collect/serve/doctor/export` 不受影响。`tick()` 读取 `alert_provider()` 并传入 `format_status`，标题或 tooltip 变化都会更新按钮。
- `format_guard_menu(state)`（纯函数，可单测）：把代理守护状态映射为右键菜单状态行文本（`代理状态：正常（节点）` / `未开启` / `已开启但无法联网` / `正在…` / `代理守护已关闭` / `代理守护未运行` / `未知`）与各动作可用性（`check`、`ensure`、`fix`、`stop`），与看板按钮规则一致。
- **UI 组成**：
  - `NSApplication`（`Regular` 策略，Dock 显示图标与运行指示，同时保留 `NSStatusItem` 菜单栏图标）；主菜单提供 `⌘O` 打开完整看板、`⌘R` 刷新、`⌘Q` 退出。
  - `NSStatusItem`（`NSVariableStatusItemLength`）：模板图标优先加载 `static/menubar.png`（自动配对 `@2x`），缺失时退回 SF Symbol `arrow.up.arrow.down`；标题使用等宽数字字体，每 0.5 秒由 `NSTimer` 调用 `tick()` 更新。
  - 左键：`NSPopover`（`Transient`，440×720）内嵌 `WKWebView` 加载 `url`，每次弹出前重载。右键：临时把菜单挂到状态项并 `performClick_` 弹出（打开完整看板 / 刷新看板 / 代理状态行 / 重新检测代理 / 开启代理 / 一键修复 / 关闭代理… / 退出）；菜单 `setAutoenablesItems_(False)`，由 `tick()` 每 0.5 秒根据 `guard_status_provider()` 调用 `refresh_guard_menu()` 更新状态行文本与各项 `setEnabled_`。
  - 完整窗口：`NSWindow`（1280×860，最小 720×560），`windowShouldClose_` 仅 `orderOut_` 隐藏，不结束进程。
  - `WKWebView` 导航代理：记录加载完成 / 失败日志；`webViewWebContentProcessDidTerminate_` 时自动重新加载。
- **回调协作**：`tick()` 每 0.5 秒调用 `status_provider()` 更新菜单栏标题、读取 `guard_status_provider()` 刷新代理菜单；`consume_show_request()` 返回真时显示浮层（若已显示则仅激活应用，不切换为关闭）；`stop_requested()` 返回真时调用 `app.terminate_`；`applicationWillTerminate_` 调用 `quit_callback`（幂等）；`NSWorkspaceDidWakeNotification` 触发 `wake_callback`。菜单栏的代理动作调用 `guard_action(kind)`：`check` 非阻塞请求立即检测；`ensure` / `fix` 后台启动；`stop` 先用 `NSAlert` 弹出「关闭代理？」确认框（默认按钮「关闭代理」，第二个「取消」），确认后才调用 `guard.start_action("stop", confirm=True, source="menubar")`；失败结果（如 `busy`）以 `NSAlert` 提示，不执行任何操作。
- **模板图**：`menubar.png`（18×18）与 `menubar@2x.png`（36×36）为纯黑 + alpha 的 `↑↓` 双箭头，`setTemplate_(True)` 后由系统按菜单栏明暗自动反色。

### 3.12 `guard.py` — 代理守护状态机与动作

**判定模型**（与 `clash-plus-monitor` 一致）

```
port_listening   = TCP 连接 127.0.0.1:<混合端口> 成功
system_proxy_on  = 任一网络服务的 web 或 socks 代理已启用且 Server ∈ {127.0.0.1, localhost, ::1} 且 Port == 混合端口
vpn_on           = port_listening and system_proxy_on
online           = 经 http://127.0.0.1:<端口> 访问 test_url 得到 HTTP 204
ok               = vpn_on and online
```

分类 `_classify(snapshot) -> (level, summary, hint)`：
- `guard.enabled=false` → `unknown` / 代理守护已关闭；
- `ok` → `ok` / 代理正常（提示含延迟毫秒）；
- `vpn_on && !online` → `offline` / 已开启但无法联网（提示含 `HTTP <code>` 或「连接失败或超时」，建议一键修复节点）；
- 其余 → `off` / 代理未开启，按「Clash 未运行 / 端口在监听但系统代理未指向 / 系统代理指向但端口未监听 / GUI 在运行但未开启 / 其他」给出具体提示。

**端口解析 `_resolve_port(configs)`**：`guard.mixed_port > 0` 优先；否则控制接口 `/configs.mixed-port`；否则配置文件（`clash-verge.yaml` / `config.yaml` 的 `mixed-port` 或 `port` → `verge.yaml` 的 `verge_mixed_port`，缓存结果）；最后默认 `7897`。

**策略组解析 `_pick_group(proxies, group_override="")`**：显式 `selector_group` 必须是 `Selector`；否则在非内置（排除 `GLOBAL`、`DIRECT`、`REJECT*`、`PASS`、`COMPATIBLE`、`自动选择`、`故障转移`、`url-test`、`fallback`）、`all` 非空的 `Selector` 组中取节点数最多者。

**节点筛选**：`is_candidate_node(name)` 排除内置目标名与含广告 / 信息关键词（流量、重置、到期、过期、教程、官网、客户端、安卓、第三方、订阅、套餐、下载、解决、舍弃、剩余、expire、remaining、traffic；ASCII 关键词不区分大小写）。`node_region(name)` 跳过前导符号后按中文地名关键词（按长度倒序）识别规范地区名（如 狮城→新加坡、澳洲→澳大利亚、迪拜→阿联酋），用于同地区优先。

**采样 `sample(probe_online=None, persist=True)`**（`_sample_lock` 串行）：
1. `_probe_api()`：`/version` 不在采样中调用，直接 `GET /configs`；失败清空 `_client` 并记录 `api_error`；从 `/configs` 只读读取 `tun.enable` 记入 `tun_enabled`；
2. 控制器读取 `gui_running / core_running / port_listening(port) / system_proxy_services(port)`，该读取抛异常时快照标记 `degraded=true`、`degraded_reason=<异常摘要>`，级别判为 `unknown`（「监控探测异常」）并跳过本轮的自动策略与提醒；
3. 仅当端口监听且允许在线探测（`guard.online_probe` 或参数覆盖）时执行 `probe_online("127.0.0.1", port, test_url, probe_timeout_ms)`；
4. 控制接口可用时 `GET /proxies` 取策略组、当前节点、候选节点数；
5. `tun_active = tun_enabled 且 (内核运行 或 端口监听)`，`proxy_active = vpn_on 或 tun_active`，`ok = proxy_active 且 online`；写入 `_snapshot`；`persist=True` 时写 `meta.guard_status`；级别变化写日志并调用 `alerts.handle_guard_level(prev_level, snapshot)`（首次采样不提醒）；`ok` 时清除手动关闭标记 `_suppressed` 并同步清除 `meta.guard_manual_stop`。

快照字段与 README `/api/proxy/status` 示例一致；`status(include_events=True)` 在快照副本上附加运行时字段 `running`（守护循环是否在跑）、`action`、`suppressed`、`last_action`、`events`（最近 5 条 `guard_events`；无 `last_action` 时取 `events[0]`）。`_snapshot` 最后一次检测结果在进程内以深拷贝返回，避免调用方修改。

**后台循环 `run(stop_event)`**：`enabled=false` 直接返回；否则置 `_started=True`，循环「若当前有动作在执行则跳过采样 → 采样 → 在 `_wake_condition` 上等待 `interval` 秒或被 `wake()` / `request_check()` 唤醒」；`finally` 置 `_started=False`。`request_check()` 置位 `_check_pending` 并唤醒；`wake()` 仅唤醒；`wait_idle(timeout)` 等待动作线程退出。

**动作调度**：
- `execute(kind, confirm=True, source="cli") -> GuardActionResult`：同步执行（`proxy` 子命令用）；`_action_lock.acquire(blocking=False)` 失败返回 `busy`；`stop` 且 `confirm=False` 返回 `confirm_required`；`disabled` 返回 `disabled`；`bad_action` 返回 `bad_action`。
- `start_action(kind, confirm=False, source="web") -> bool`：`check` 只调用 `request_check()`；其余动作获取 `_action_lock` 后置 `_action`、启动 `guard-<kind>` 守护线程执行；参数/忙碌/禁用分别抛 `GuardError(code=...)`（`confirm_required` / `busy` / `disabled` / `bad_action`）。
- `_begin_action` / `_finish_action`：置/清 `_action = {running, kind, started_at, message, source}`；结束时写 `guard_events`、更新 `_last_action`、`meta.guard_status` 并调用 `alerts.handle_guard_action(kind, result, source)`（失败提醒；`source="auto"` 的成功也提醒，手动成功不提醒；`busy` / `confirm_required` / `bad_params` / `bad_action` / `tun_active` 不计）；`stop` 成功（`stopped` / `already_off`）时调用 `_set_suppressed(True)`，把手动关闭标记写入内存与 `meta.guard_manual_stop`（跨重启生效），`ensure` 成功或采样恢复 `ok` 时清除。
- `_alert_policy_limit(kind, limit, now_wall)`：自动动作达每小时上限时调用 `alerts.handle_guard_policy_limit(kind, limit)` 发一次 warn 提醒（同一小时内不重复，策略不再需要动作时重置 `_limit_alerted_at`）。
- 动作结果统一为 `GuardActionResult(ok, code, message, detail)` 并 `to_dict()`。

**动作 `_action_ensure()`（开启代理）**：先采样，`degraded=true` → `probe_degraded`；`proxy_active=true`（含 TUN 生效）→ `(True, "already_on", …)` 并清 `_suppressed`；`verge.yaml` 的 `enable_system_proxy` 为 `false`/`"false"` → `system_proxy_disabled`；找不到应用目录 → `app_not_found`；`quit_gui()`（取消标志已置位返回 `cancelled`）→ `start_app()` 失败 `launch_failed` → 每 1.5 秒检查 `_quick_vpn_on()`（端口监听且（系统代理服务非空 或 TUN 模式开启））直到 `ensure_timeout_seconds`（45 秒）→ 再 `sample()`；`proxy_active=true` → 清 `_suppressed` 并 `enabled`（detail: `mixed_port, vpn_on, tun_active, online`），否则 `ensure_timeout`。

**动作 `_action_stop()`（关闭代理）**：先采样；`tun_active=true` → `tun_active`（不修改 TUN 配置，提示在 Clash Verge 中关闭 TUN 模式后重试）；`!vpn_on && !system_proxy_on` → 置 `_suppressed`，`(True, "already_off", …)`；调用 `controller.disable_system_proxy(port)`，失败 → `proxy_disable_failed`（不退出 GUI）；成功 → `quit_gui()` → 最多 `stop_timeout_seconds`（20 秒）等待系统代理不再指向该端口或端口不再监听（root 内核服务可能稍后释放端口，无需等到超时）→ 再 `sample()`；`!vpn_on` → 置 `_suppressed`，`stopped`（消息含系统代理关闭说明与 GUI 是否已退出），否则 `stop_timeout`。

**动作 `_action_fix()`（一键修复）**：
1. 采样；控制接口不可用 → `api_unavailable`；`!vpn_on` → `vpn_off`；
2. `get_proxies()` 取组（无组 `group_not_found`）；当前节点非候选 → `not_proxy_node`；
3. 测当前节点：`0 < delay ≤ latency_threshold_ms` → `(True, "healthy", …)`；
4. 冷却：`_clock()` 与 `guard_switch_history` 中最后一次切换相差 `< 120 秒` → `cooldown`（提示需等待秒数）；1 小时内已切换次数 `≥ 3` → `rate_limited`；
5. 候选 = 其他候选节点；按「同地区（当前节点地区可识别且有同地区节点）→ 其他地区」两批依次执行 `_measure_many`（`ThreadPoolExecutor`，最多 6 并发，只保留 `0 < delay ≤ 阈值` 的健康结果），某批有健康者即停止，取延迟最小者（并列取原顺序）；
6. 无健康者 → `all_timeout`（detail 含 `tested`）；
7. `select_proxy(group, target)` 后 `get_proxy(group)` 校验 `now == target`：不等 → `switch_unverified`，异常 → `switch_failed`；成功记录切换时间到 `guard_switch_history` 并持久化，再 `sample()`，返回 `switched`（detail: `group, from, to, delay_ms, same_region, current_delay_ms, tested`；消息含「同地区」标记）。

**CLI 辅助**：`describe_group(group_name="") -> (group, current, nodes[{name, region, candidate, current}])`（显式组须存在且为 `Selector`，否则 `group_not_found` / `not_selector`）；`delay_node(name) -> int`（失败 -1）；`switch_node(name, group_name="") -> str`（校验非空 `bad_argument`、节点存在 `node_not_found`、切换后校验 `now`，写 `switch` 事件并重新采样）。以上在控制接口不可用时抛 `GuardError(code="api_unavailable")`。

**结果码**：`already_on`、`enabled`、`already_off`、`stopped`、`healthy`、`switched`，以及失败码 `probe_degraded`、`tun_active`、`system_proxy_disabled`、`app_not_found`、`launch_failed`、`ensure_timeout`、`proxy_disable_failed`、`stop_timeout`、`api_unavailable`、`vpn_off`、`group_not_found`、`not_proxy_node`、`cooldown`、`rate_limited`、`no_candidates`、`all_timeout`、`switch_failed`、`switch_unverified`、`cancelled`、`busy`、`confirm_required`、`disabled`、`bad_action`。

**自动守护策略（`guard.policy`，默认全开）**：构造时合并 `GUARD_POLICY_DEFAULTS` 与配置的 `policy` 子块（未知键忽略、非法值回退默认），策略随 `sample()` 快照与 `status()` 以 `policy` 字段暴露。每轮后台循环采样后执行 `policy_tick()`：
1. 守护关闭、停机请求中、两策略均关或动作执行中 → 直接返回（后两者清空防抖计时）；
2. `_policy_wants(snapshot)` 判定需求：`level=off` 且 `auto_ensure` 且非（`respect_manual_stop` 且 `_suppressed`）→ `ensure`；`level=offline` 且 `auto_fix` 且 `fix_trigger≠never` → `fix`；`level=ok` 且 `fix_trigger=slow` 且 `latency_ms ≥ latency_threshold_ms` → `fix`；其余无需求 → 清空 `_bad_since`；
3. 防抖：`_bad_since`（单调时钟）首次记为当前，`stable_for < bad_stable_seconds` 时本轮跳过（`0` 立即触发）；
4. 动作前检查自动动作共用限流：`_auto_history`（挂钟，ensure 与 fix 共用）冷却 `fix_cooldown_seconds`、每小时 `max_fixes_per_hour` 次，超限跳过（不影响手动切换配额）；ensure 失败后同样受此约束，不会每个采样周期无限重试；
5. 通过 `start_action(kind, source="auto")` 执行（复用动作互斥与 `guard_events` 审计，成败均接入提醒中心；`busy` 静默跳过），动作开始后记录 `_auto_history`。

**策略热更新 `update_policy(patch)`**：仅接受已知键，布尔 / 枚举直接校验，数值字段截断到合法区间（越界值不回退默认而是夹取），返回当前策略；Web 层 `POST /api/guard/policy` 先做完整校验（未知字段 / 非法值 → 400 `bad_params`，守护未运行 → 503）再调用，成功后把策略写回 `config.json` 的 `guard.policy` 块（原子写，失败仅记日志）。

### 3.13 `system_control.py` — macOS 系统探测与受限操作层

- 仅使用标准库；`MacSystemController(app_path="", gui_procs=("clash-verge","mihomo-party","ClashX Meta"), core_procs=("verge-mihomo","mihomo","clash"), runner=None, networksetup=None, candidate_apps=None, search_bases=None)`。外部命令全部经可注入的 `runner(command, timeout) -> CompletedProcess` 执行（默认 `_default_runner` 将 `FileNotFoundError` / `TimeoutExpired` / `OSError` 归一为退出码 127 / 124 / 126），便于单测完全模拟系统。
- `find_clash_app()`：先按候选路径（`/Applications/Clash Verge.app`、`~/Applications/…`、Mihomo Party、ClashX Meta）判断目录存在，再扫描 `/Applications`、`~/Applications` 中名称匹配 `clash|mihomo` 的 `.app`；`app_path` 属性缓存结果。
- 进程：`process_running(names)` 逐个 `pgrep -x <name>`（退出码 0 视为运行）；`gui_running()` / `core_running()`。
- `quit_gui(timeout=8.0)`：未运行直接返回；优先 `_terminate_with_nsapp()`（延迟导入 PyObjC `NSRunningApplication.runningApplicationsWithBundleIdentifier_(CLASH_BUNDLE_IDS)` 并 `.terminate()`，避免 Apple Events 授权弹窗；PyObjC 不可用返回 False），用 NSApp 时宽限 `timeout/2` 秒，否则 0.2 秒；仍未退出则 `pkill -x <每个 GUI 进程名>` 并再等 `max(0.5, timeout/2)` 秒。不触碰 root 内核服务。
- `start_app()`：`open -a <app_path>`，返回码 0 视为成功。
- `port_listening(port, host="127.0.0.1", timeout=0.8)`：`socket.connect_ex`，非法端口返回 False。
- `probe_online(host, port, test_url, timeout_ms=5000) -> (code|None, ms|-1)`：构造带 `ProxyHandler({"http": proxy, "https": proxy})` 的 opener（IPv6 加方括号）访问 `test_url`，成功返回状态码与耗时，任何异常返回 `(None, -1)`。
- 系统代理读取：`list_network_services()` 解析 `networksetup -listallnetworkservices`（跳过表头、`*` 开头与含 `denotes` 行）；`proxy_info(service, kind) -> (enabled, server, port)` 解析 `-getwebproxy` / `-getsocksfirewallproxy`，正则使用 `[ \t]*`（不能用 `\s*`，否则空 `Server:` 行会跨行匹配到下一行）；`system_proxy_services(port)` 返回所有 web 或 socks 已启用且 `Server ∈ LOOPBACK_SERVERS`、`Port == port` 的服务（去重，保持系统顺序）。
- `disable_system_proxy(port, authorize=True, auth_timeout=120.0) -> (ok, message)`：无匹配项 → `(True, "系统代理未指向 Clash 端口（无需改动）")`；逐个 `networksetup -setwebproxystate|-setsocksfirewallproxystate <service> off`（只关开关，保留 Server/Port 字符串）；复查若仍有匹配项且 `authorize=True`，用 `osascript -e 'do shell script "<quoted commands>" with administrator privileges'` 弹一次授权执行；`stderr` 含 `cancel` 或 `-128` → `(False, "已取消管理员授权，系统代理未更改（Clash Verge 保持运行）。")`；其他失败带错误摘要；授权后复查仍有残留 → False。`authorize=False` 时不弹授权，直接返回需要管理员权限的失败说明。
- `is_supported()`：`sys.platform == "darwin"`。不修改任何 Clash 配置文件。
- `enable_system_proxy(port, authorize=True, auth_timeout=120.0) -> (ok, message)`（managed 模式专用）：对所有网络服务写入 `networksetup -setwebproxy|-setsecurewebproxy|-setsocksfirewallproxy <service> 127.0.0.1 <port>`；部分失败且 `authorize=True` 时仅对失败服务经一次 osascript 管理员授权重试；无网络服务返回失败说明。

### 3.13b `config_gen.py` / `kernel_fetch.py` / `kernel.py` — 托管代理模式（P2-M1）

`proxy.mode = "managed"` 时本工具托管 mihomo 内核子进程（锁定 `v1.19.17` / `a001b1b`，常量在 `config.py`；合规说明见 `THIRD_PARTY_NOTICES.md`）：

- `config_gen.py`：`build_kernel_config()` 生成内核配置字典——`mixed-port` 由 `find_mixed_port()` 从 7899 起探测占用；`external-controller` 绑定 `127.0.0.1:<随机端口>` + `generate_secret()`（`secrets.token_urlsafe(24)`）；`find-process-mode: always`、`profile.store-selected: true`、`bind-address: 127.0.0.1`；节点用 `proxy-providers` 直接指向订阅 URL（不解析订阅），provider 名清洗去重；策略组骨架「自动选择（url-test）/ 手动选择（select）/ 代理（select）」；保守规则（回环与私有网段、`GEOIP,CN` 直连、`MATCH,代理`）；无订阅时直连兜底启动。`write_kernel_config()` 原子写入 `kernel/config.yaml` 与 `kernel-info.json`（均 0600，后者存 version / 端口 / secret 供启动复用）；`validate_kernel_config()` 校验关键字段。
- `kernel_fetch.py`：`fetch_kernel()` 按需下载 `mihomo-darwin-<arch>-<version>.gz`（`url_opener` 可注入），gz 与解压后双重 sha256 校验（官方附件实测值表）；已存在且校验通过跳过；校验失败不重试，网络错误按 `retries` 重试，最终失败经 AlertCenter 提醒并提示 `proxy.kernel_path` 兜底；临时文件原子替换、`chmod 0755`。
- `kernel.py`：`KernelManager` 以 `Popen([binary, -d kernel_dir, -f config.yaml], start_new_session=True)` 启动独立进程组，`kernel.lock`（复用 `SingleInstanceLock`）防双内核；启动后轮询 `/version`（`start_timeout_seconds` 默认 30 秒，为首启 geoip 下载留时），进程早退 / 健康检查超时 / 内核缺失分别报 `start_failed` / `start_timeout` / `kernel_missing`，失败自动释放锁；`stop()` 先 SIGTERM（进程组）超时 SIGKILL 并释放锁；`ensure_alive()` 供守护循环周期调用——崩溃后指数退避重启（2s → 30s 封顶），连续 3 次失败发 err 提醒、恢复发 info 提醒；`kernel.log` 按 app.log 策略轮转（不含订阅 URL 与 secret）；`control_endpoint()` / `managed_port()` 供 guard 与看板复用 kernel-info 端点。
- `guard.py` 双模式：`proxy_mode` 取自 `settings.proxy`（默认 attached）；managed 下 `_action_ensure` = 启动内核（`already_running` 视为就绪）→ `enable_system_proxy` → 等待 `proxy_active`，`_action_stop` = 先 `disable_system_proxy`（防悬空指向，失败则不停内核）再停内核；`_discover_client` / `_resolve_port` / `_initial_port_hint` 优先使用 kernel-info 端点与端口；`_loop_sample` 接入 `ensure_alive()`；快照新增 `proxy_mode` 字段。attached 行为不变。
- `cli.py`：`run` / `app` 启动时 `_managed_kernel_startup()`（失败仅提示，不阻断看板），退出时 `_managed_kernel_shutdown()`（先停内核、再清指向托管端口的系统代理）；`doctor` 新增 `[6a] 托管模式自检`（二进制 / 配置 / 端口）；`proxy status` 显示代理模式。

### 3.13b-2 实际节点解析、地区筛选与优先地区自动选择

- **地区识别**：`guard.node_region(name)` 从节点名提取规范地区名（如 `日本`、`美国`、`香港`、`中国台湾`），支持中文地名、英文国名/城市与常见缩写（英文按 `(?<![A-Za-z0-9])...(?![A-Za-z0-9])` 词边界匹配，避免 `GB` 等单位误判）；`_REGION_CANONICAL` 为合法地区白名单。
- **策略组链解析**：`resolve_selection(proxies, group)` 沿 `now` 逐层解析（最多 8 层、防环），输出 `SelectionInfo(group, current, actual_node, region, selection_mode, chain)`；`selection_mode` 区分 `auto`（URLTest/Fallback/LoadBalance 或指向「自动选择」）、`manual`、`direct`、`unknown`。`_probe` 用真实节点填充快照 `current_node`，并附 `current_selector` / `current_region` / `current_status` / `current_latency_ms` / `selection_mode` / `preferred_region` / `regions`（各地区节点数与可用最快延迟），不再把「自动选择」策略组名误当成节点名。
- **手动与地区选择**：`selector_group_for_node()` 找可承载目标节点的 Selector；托管模式下若「代理」组当前未指向「手动选择」，先 `PUT /proxies/代理 {"name":"手动选择"}` 再 `PUT /proxies/手动选择 {"name":<node>}`，保证切换实际生效。`select_node(node)` 选具体节点，`select_region(region)` 按最近 24 小时延迟采样挑该地区最快可用节点，`restore_auto()` 恢复内核全局自动选择。
- **优先地区自动选择**：`proxy.preferred_region` 通过 `update_proxy_preference()` 原子写回 `config.json`（保留其余配置，0600）；`set_preferred_region()` 立即调用 `apply_preferred_region(force=True)`，`_maybe_sample_delays()` 在每轮延迟采样后按优先地区保活。若出口地区已符合优先地区则不重复切换；若该地区无可用节点（无采样或全部超时/超阈值），回退内核自动选择并从接口返回 `fallback=true`。
- **Web 与前端**：新增 `POST /api/proxy/select`（`node` / `region` / `auto`）与 `POST /api/proxy/preference`（`preferred_region`），均复用写接口令牌、来源与 Content-Type 校验；`/api/proxy/status`、`/api/proxy/delays` 透传 `current_region`、`preferred_region`、`selection_mode` 与每节点 `region`。看板去掉 1280px 上限以适配全屏/宽屏，守护卡展示「当前实际选中」（节点、地区、连接状态、延迟、模式）与「恢复自动选择」，延迟面板提供优先地区下拉、地区筛选 chips、搜索、按地区选最快与逐节点「选用」。

### 3.13c `autostart.py` — 开机自启 LaunchAgent 管理

- 仅管理本应用自己的用户级 LaunchAgent：`~/Library/LaunchAgents/com.wonderpeterliu.clash-traffic-monitor.plist`，不触碰其他 Agent / Daemon，不改系统级配置。
- `default_program_arguments()`：打包运行（`sys.frozen`）指向当前二进制 + `app` 参数；源码运行为 `python -m clash_traffic_monitor app`。
- `build_plist(args)`：`Label`、`ProgramArguments`、`RunAtLoad: true`、`KeepAlive: {SuccessfulExit: false}`（干净退出不重启、异常退出自动重启）、`ProcessType: Background`、`LimitLoadToSessionType: Aqua`。
- `install(args=None, home=None, runner=None)`：写 plist（父目录自动创建，`OSError → write_failed`）→ `launchctl bootout gui/<uid>/<label>`（覆盖旧实例）→ `launchctl bootstrap gui/<uid> <plist>`（失败仅警告，重新登录后生效）→ 返回 `{installed, loaded, plist_path}`；`args` 全空 → `bad_program`。
- `uninstall(home=None, runner=None)`：不存在直接幂等返回；否则 bootout 后删除文件（`OSError → delete_failed`）。
- `status(home=None, runner=None)` → `{installed, loaded, plist_path, label, program, valid}`；`valid` 要求 plist 可解析、`Label` 匹配且含启动命令；`loaded` 用 `launchctl print gui/<uid>/<label>` 判定。外部命令经可注入 `runner` 执行，单测完全模拟。
- 接入：CLI `launchd install / uninstall / status`；`doctor` `[6b]` 自检段；菜单栏「开机自启」勾选项（`autostart_provider` / `autostart_toggle` 回调，切换后弹确认提示并刷新菜单勾选态）。

### 3.14 `profiles.py` — 订阅管理服务

**职责**：读取 Clash Verge 的 `profiles.yaml` 与 `profiles/*.yaml` 生成脱敏快照，并在用户显式触发（或后台自动更新调度）时执行 `add / update / activate / delete / restore`；记录订阅流量快照、计算消耗预测并触发提醒检查；不参与流量采集与统计。

**常量**：`DEFAULT_USER_AGENT="clash.meta"`、`DEFAULT_UPDATE_INTERVAL=1440`（分钟）、`MAX_URL_LENGTH=2048`、`MAX_NAME_LENGTH=80`、`MAX_UA_LENGTH=256`、`MAX_SUBSCRIPTION_BYTES=8MB`、`FETCH_TIMEOUT_SECONDS=15.0`、`ACTIONS=("add","update","activate","delete","restore")`、`FORECAST_WINDOW_DAYS=7`、`FORECAST_HISTORY_DAYS=30`、`FORECAST_MIN_SPAN_SECONDS=3600`、`FORECAST_MAX_POINTS=40`、`_BACKUP_NAME_RE`、`_BACKUP_FILE_RE=r"^(?P<stem>.+)-(?P<ms>\d{10,})-(?P<seq>\d+)(?P<suffix>\.ya?ml)$"`；模块级解析缓存 `_PARSE_CACHE: path -> (mtime_ns, size, {node_count, group_count})`，原子写后移除对应键。

**纯函数**：
- 校验（均抛 `ProfilesError(code="bad_params")`）：`validate_profile_name`（去首尾空白，非空、≤80 字符、无控制字符）、`validate_subscription_url`（仅 `http` / `https` 且必须有主机名，长度 ≤2048，控制字符拒绝）、`validate_user_agent`（≤256 字符、无控制字符，可空）、`validate_uid`（非空、无控制字符、长度受限）、`validate_backup_name`（去空白，非空，拒绝 `/`、`\`、`..`，须同时匹配 `_BACKUP_NAME_RE` 与 `_BACKUP_FILE_RE`）；`url_host(url)` 只返回 `host[:port]`（解析失败返回空串）；`parse_subscription_userinfo(header)` 只接受纯数字的 `upload / download / total / expire`；`_count_nodes_and_groups(data)` 统计 `proxies` 数与 `proxy-groups` 数，排除 `_PLACEHOLDER_NODE_RE` 占位节点。
- `usage_forecast(points, remaining, *, now_ms=None, window_days=7, min_span_seconds=3600) -> {daily_used, days_left, history, sample_span_seconds}`：接受 `{at_ms, used}` 或 `(at_ms, used)` 序列；过滤非法项、按时间排序、同时间戳保留后者；最后一次 `used` 回落（套餐重置 / 换订阅）时丢弃回落前的点重新计数；仅窗口内的点参与日均计算，但 `history` 保留全部点并 `_downsample_points` 到最多 40 个（保留首尾）；有效跨度 `< 3600` 秒 → `daily_used=None`；`delta == 0` → `daily_used=0, days_left=None`；`remaining is None` → `days_left=None`；否则 `daily_used=round(delta/span_days)`、`days_left=round(remaining/daily_used, 1)`。

**`ProfilesService(settings, *, controller=None, fetch=None, clock=time.time, monotonic=time.monotonic, sleep=time.sleep, storage=None, alerts=None)`**：`controller` 缺省为 `MacSystemController(app_path=guard.app_path)`；`fetch(url, user_agent) -> (text, headers)` 缺省走 `urllib`（`User-Agent`、`Accept: */*`，15 秒超时，HTTP 错误 → `fetch_failed`「下载订阅失败：服务器返回 HTTP xxx」、超时 / 网络错误 → `fetch_failed`、超过 8 MB → `too_large`、`utf-8-sig` 解码）；类属性 `restart_timeout_seconds=20.0`、`restart_poll_seconds=0.3`、`backup_keep=20`、`auto_update_failure_backoff=1800.0`。订阅配置从 `settings.subscriptions` 合并 `SUBSCRIPTIONS_DEFAULTS`：`auto_update_enabled`、`auto_update_check_interval`（≥5）、`auto_update_retry_delay`（≥1）、`snapshot_interval`（≥10）；提醒阈值从 `settings.alerts` 合并 `ALERTS_DEFAULTS`。`profiles_path` / `profiles_dir` / `backups_dir = data_dir / "profile-backups"` 由 `settings` 派生；`unavailable_reason()` 在未找到配置目录或 `profiles.yaml` 不存在时返回中文原因；`_safe_profile_path(filename)` 拒绝越出 `profiles/` 目录的路径；`busy` 由互斥锁 `_action_lock.acquire(False)` 保证，后台调度与手动操作共用该锁。

**`status()`**：返回 `{available, reason, current_uid, clash_running, profiles[], backups[], alerts{}, auto_update{enabled, running}, busy, action, last_action, generated_at}`。每个 profile：`uid, name, type(remote|local), is_current, file, url_host, node_count, group_count, selected[{name, now}], upload, download, used, total, remaining, expire, updated, update_interval, allow_auto_update, parse_error`，并追加 `forecast{…}, low_quota, expiring_soon`。`used = upload + download`，`remaining = max(0, total - used) if total > 0 else None`；只列出 `type ∈ {remote, local}` 的条目（`merge / script / rules / proxies / groups` 片段不列出）；**不包含 `url`**，日志也不记录订阅地址。读取失败（`bad_profiles` 等）时 `available=false` 并在 `reason` 给出原因。`status()` 末尾调用 `_enrich_profiles(profiles)`：
1. `_record_snapshots(profiles, now_ms)`：仅 `uid` 非空且 `total > 0`；以 `(used, total, expire)` 为签名，签名变化或距上次记录 `≥ snapshot_interval` 时写入 `subscription_snapshots`（`mono` 来自注入的 `monotonic`）；存储失败只记 debug 日志、不影响状态返回。
2. 读取近 30 天快照按 `uid` 分组，调用 `usage_forecast` 写入 `profile.forecast`；
3. `low_quota = total > 0 且 remaining / total < alerts.low_quota_ratio`；`expiring_soon = expire > 0 且 expire - now ≤ alerts.expire_days * 86400`；
4. `alerts.evaluate_subscriptions(profiles)` 触发余量 / 到期提醒（每次 `status()` 都检查，靠提醒冷却去重）。

**`start_action(action, payload=None, *, source="web")`**：校验动作与参数（`_validate_payload`：`add` → `{name, url, user_agent}`；`update` / `activate` → `{uid}`；`delete` → `{uid, confirm: true}`；`restore` → `{backup, confirm: true}`；确认缺失抛 `confirm_required`，备份名校验失败抛 `bad_params`）→ `_require_available()`（`unavailable`）→ 获取 `_action_lock`（否则 `busy`）→ 记录 `_action = {kind, uid, name, source, started_at}` → 启动后台线程执行 `_run_action` 并立即返回（HTTP 202）。`execute(action, payload, *, source)` 为同步版本，供测试 / 脚本直接使用并返回结果。`_run_action` 结束时写 `_last_action = {kind, ok, code, message, uid, name, source, finished_at}` 并释放锁；`source == "auto"` 且 `kind == "update"` 时先经 `_handle_auto_result(result)` 更新自动更新状态（成功清零失败计数 / `retry_at` / `backoff_until`；第 1 次失败设置 `retry_at = monotonic() + auto_update_retry_delay` 并返回“将重试”不提醒；第 2 次失败设置 `backoff_until = monotonic() + auto_update_failure_backoff` 并返回不重试）；随后（未进入重试时）调用 `alerts.handle_action_result(result)`；`ProfilesError` 记 `code`，未知异常记日志并归为 `error`。

**五个动作**（均先完成网络下载与解析校验，再进入 `_apply_change(mutate)`）：
- `_apply_change(mutate)`：GUI 运行中（`controller.gui_running()`）先 `controller.quit_gui(timeout=8.0)`，退出失败 → `quit_failed` 且不改任何文件；随后执行 `mutate()`；若此前未运行，返回消息追加「（Clash Verge 未运行，修改将在下次启动时生效）」；GUI 原本运行则 `controller.start_app()`，失败 → `restart_failed`「修改已写入，但无法启动…」，成功则按 `restart_poll_seconds` 轮询 `gui_running()` 直至 `restart_timeout_seconds`，超时 → `restart_failed`。
- `add`：`_fetch(url, ua or DEFAULT_USER_AGENT)` → `_parse_subscription`（须为映射且含 `proxies` 列表或 `proxy-providers` 映射，否则 `bad_content`）→ 在 `mutate` 内备份 `profiles.yaml`、生成 12 位字母数字 `_new_uid`、写 `profiles/<uid>.yaml`、追加条目 `{uid, type:"remote", name, file, url, updated(秒), extra{upload, download, total, expire}, option{update_interval:1440, allow_auto_update:True}[, user_agent]}`；`profiles.yaml` 写入失败时回滚删除新订阅文件。成功消息附「（新订阅默认不切换，点击「设为当前」后生效）」。
- `update`：要求 `remote` 且有 `url`（否则 `unsupported` / `no_url`）；UA 取 `option.user_agent` 否则 `DEFAULT_USER_AGENT`；下载解析后备份 `profiles.yaml` 与原订阅文件，覆盖订阅文件、更新 `updated`，有 `subscription-userinfo` 时覆盖 `extra`。
- `activate`：已是当前 → 无操作消息「「X」已是当前订阅，无需切换」；否则备份并写 `doc["current"] = uid`。
- `delete`：当前订阅 → `in_use`；否则备份 `profiles.yaml`、移除条目、写回、删除订阅文件（删除文件失败只记 warning）。
- `restore`（`_do_restore`）：`_resolve_backup(name)` 校验文件名并确保解析后的路径位于 `profile-backups/` 内、文件存在（否则 `not_found`）；读取文本并 `yaml.safe_load`（`OSError` → `restore_failed`，YAML 错误 → `bad_backup`）；`profiles` 类型要求顶层为映射且 `items`（若存在）为列表；`subscription` 类型要求含 `proxies` 列表或 `proxy-providers` 映射（否则 `bad_backup`）；`mutate` 内：`profiles` → 先 `_backup(profiles.yaml)` 再 `_atomic_write_text`；`subscription` → 从备份文件名正则取 `stem`，在当前 `profiles.yaml` 条目中按 `Path(file).stem == stem` 查找（找不到 → `not_found`「备份对应的订阅已不存在（可能已被删除），无法恢复其文件」），先备份 `profiles.yaml` 与当前订阅文件（若存在），再原子写回订阅文件；结果消息为「已从备份恢复 profiles.yaml」或「已从备份恢复订阅文件「名称」」，`uid / name` 为对应订阅。

**备份与原子写**：`_backup(path)` 复制到 `<data_dir>/profile-backups/<stem>-<毫秒时间戳>-<序号><suffix>`，再按 `<stem>-*<suffix>` 前缀只保留最近 `backup_keep=20` 份（`OSError` → `backup_failed`）；`list_backups(limit=50)` 扫描备份目录（忽略不匹配 `_BACKUP_FILE_RE` 的文件），返回新 → 旧的 `{name, target, kind, stamp_ms, mtime, size}`；`_atomic_write_text(path, text)` / `_atomic_write_yaml(path, data)` 写同目录临时文件后 `os.replace`（`OSError` → `write_failed`）。

**自动更新调度**：
- `auto_update_tick() -> {"triggered": [uid…], "skipped": None|"disabled"|"unavailable"|"gui_running"}`：先 `status()` 刷新快照 / 预测 / 提醒（失败只记 debug）；`auto_update_enabled=false`、配置不可用、Clash Verge 运行中时直接返回对应 `skipped`；遍历 `remote` 条目，要求 `allow_auto_update=true`、`update_interval > 0`、`updated > 0`；`_auto_state[uid] = {failures, retry_at, backoff_until}`（`monotonic` 时钟）：退避期内跳过；`retry_at` 未到则跳过（不因到期提前重试）；`retry_at` 已到进入重试模式（无论是否到期）；否则要求 `now - updated >= update_interval * 60`（`updated` ≥ 1e11 视为毫秒）；非重试模式清零 `failures`；`start_action("update", {"uid": uid}, source="auto")`，`busy` 则中止本轮（`break`），其它错误记日志继续。
- `start_scheduler(stop_event=None) -> bool` 启动守护线程，每 `auto_update_check_interval` 秒调用一次 `auto_update_tick()`，`stop_event.wait(interval)` 可被立即唤醒，退出时随线程结束；`stop_scheduler(timeout=2.0)` 置位事件并 join；`scheduler_running()` 反映线程存活。

**错误码**（`ProfilesError.code`）：`bad_action`、`bad_params`、`confirm_required`、`unavailable`、`busy`、`bad_profiles`、`backup_failed`、`write_failed`、`quit_failed`、`restart_failed`、`fetch_failed`、`too_large`、`bad_content`、`not_found`、`unsupported`、`no_url`、`in_use`、`uid_failed`、`bad_backup`、`restore_failed`、`error`；Web 层映射：`busy → 409`、`unavailable → 503`、其余 `400`（附 `code`）。

### 3.15 `notifications.py` — 提醒判定、持久化与系统通知

**职责**：集中判定订阅余量 / 到期、代理状态切换、代理与订阅动作结果，按 `dedupe_key + cooldown` 去重后写入 `notifications` 表并（可选）调用 macOS 通知中心；为菜单栏提供摘要。

**构造**：`AlertCenter(settings, storage, *, notifier=None, clock=time.time, monotonic=time.monotonic)`；从 `settings.alerts` 合并 `ALERTS_DEFAULTS`，提供 `public_config()` 与 `list_notifications(limit=30)`；`summary_ttl = 5.0`。

**记录 `record(kind, level, title, message, *, dedupe_key="", cooldown_seconds=0.0, notify_system=True)`**：`enabled=false` → `None`；`dedupe_key` 非空且 `cooldown_seconds > 0` 时 `_in_cooldown`（先查内存 `_sent`，未命中再查 `storage.last_notification_at(key)` 回填，实现跨重启冷却，判断 `now - last < cooldown`）→ 冷却中返回 `None`；写库（`StorageError` 只告警并返回临时 dict）；更新 `_sent`、清空摘要缓存；`notifier(title, message)` 异常只告警不影响记录。

**规则与冷却矩阵**：

| 场景 | kind / level | 去重键 | 冷却 | 标题 / 说明要点 |
| --- | --- | --- | --- | --- |
| 余量不足（`remaining/total < low_quota_ratio`） | `subscription` / `warn` | `sub_low:<uid>` | 12 小时 | 「订阅「名称」流量余量不足」；剩余 / 总量、百分比、已用 |
| 即将到期（`expire - now ≤ expire_days` 天） | `subscription` / `warn` | `sub_expire:<uid>` | 24 小时 | 「订阅「名称」即将到期」；到期日期 + 还剩 N 天 / 已过期 N 天 |
| 代理 `ok → 非 ok`（非 `suppressed`） | `guard` / `warn` | `guard:<level>` | 10 分钟 | 「代理状态异常」；`代理状态从正常变为「label」，当前节点 X。hint` |
| 代理 `off/offline → ok` | `guard` / `info` | `guard:ok` | 10 分钟 | 「代理已恢复正常（节点：X）」 |
| 代理动作失败（`code` 不在 `busy / confirm_required / bad_params / bad_action / tun_active`） | `guard_action` / `warn` | `guard_action:<kind>:fail` | 5 分钟 | 「代理操作失败：开启代理 / 修复节点 / 关闭代理」 |
| 自动动作达每小时上限 | `guard` / `warn` | `guard:policy_limit:<kind>` | 1 小时 | 「自动守护已达每小时上限」；已自动开启代理 / 切换节点 N 次，暂停至窗口重置 |
| 代理动作成功且 `source="auto"`（手动成功不提醒） | `guard_action` / `info` | `guard_action:<kind>:ok` | 60 秒 | 「代理操作完成：…」 |
| 订阅动作失败（非跳过码） | `subscription_action` / `warn` | `sub_action:<kind>:<uid|name>:fail` | 2 分钟 | 自动来源 `update` → 「订阅自动更新失败」，否则「{动作}失败」；消息 `「name」：message` |
| `restore` 成功 | `subscription_action` / `info` | `sub_action:restore:<uid|name>:ok` | 2 分钟 | 「已从备份恢复配置」 |
| 订阅动作成功且 `source="auto"` | `subscription_action` / `info` | `sub_action:<kind>:<uid|name>:ok` | 2 分钟 | 「订阅自动更新成功」/「自动{动作}成功」 |

`kind` 不在 `subscription` / `guard` / `guard_action` / `subscription_action` 时原样保存；`level` 非法值降级为 `info`。首次 `sample()`（`prev_level=None`）不触发状态提醒；`notify_guard` / `notify_actions` 分别控制两类提醒是否启用。`record` 的冷却检查、写库与内存去重表更新在同一把可重入锁 `_lock` 内完成（通知回调在锁外执行），避免启动时调度线程与 Web 请求并发触发同一条提醒造成重复记录。

**系统通知**：`_default_notifier(title, message)` 仅 `sys.platform == "darwin"` 时执行 `osascript -e 'display notification "<message>" with title "<title>"'`（超时 5 秒，`check=False`，失败 / 超时静默记 debug）；`_applescript_quote` 转义 `\` 与 `"`、移除换行并截断 300 字符。

**菜单栏摘要 `menubar_summary()`**：按 `monotonic` 缓存 5 秒；取最近 20 条提醒，统计其中 `level ∈ {warn, err}` 且 `at_ms` 在 24 小时内的条数并取最新一条标题，返回 `{"count", "title"}`；`menubar.format_status` 据 `count > 0` 追加 ` ⚠` 与悬停提示。

**配置校验（`config.py`）**：`ALERTS_DEFAULTS` / `SUBSCRIPTIONS_DEFAULTS` / `UPDATE_CHECK_DEFAULTS` 并入 `resolve_settings`；`CONFIG_FILE_KEYS` 增加 `alerts`、`subscriptions` 与 `update_check`；`_validate_alerts_config`（布尔开关；`low_quota_ratio ∈ [0.01, 0.9]`；`expire_days` 整数 `[1, 60]`）、`_validate_subscriptions_config`（`auto_update_enabled` 布尔；`auto_update_check_interval` / `auto_update_retry_delay ∈ [5, 3600]`；`snapshot_interval ∈ [30, 86400]`）与 `_validate_update_check_config`（`enabled` 布尔；`check_interval_hours` 整数 `[1, 168]`）拒绝未知字段与越界值并抛出带字段名的 `ConfigError`。

### 3.16 `update_check.py` — 应用内更新检查

- `parse_version(value) -> tuple[int, ...]`：去 `v / V` 前缀取前导数字段；`is_newer(latest, current)` 按位比较、缺位补 0。`RELEASES_LATEST_URL` 指向本仓库 `releases/latest`，`RELEASES_PAGE_URL` 为 Releases 页面地址。
- `fetch_latest_release(timeout=5.0)`：`urllib.request` 请求 GitHub API（`Accept: application/vnd.github+json`、`User-Agent: ClashTrafficMonitor/<__version__>`），返回 `{tag_name, html_url, published_at, name}`；网络 / 解析异常由调用方捕获。
- `UpdateChecker(settings, storage, *, fetcher=None, clock=time.time)`：`enabled` 取 `settings.update_check.enabled`，`interval_seconds = check_interval_hours × 3600`，`current = __version__`；`check(force=False)`：禁用时直接返回 `disabled=true`；缓存（`meta.update_check_cache`，含 `checked_at`）未过期直接返回；否则调用 `fetcher`（默认 `fetch_latest_release`），成功比较版本写入 `{checked_at, ok: true, latest, tag, has_update, url, published_at, error: null}`，异常写入 `{checked_at, ok: false, has_update: false, error: 摘要}`，结果写回缓存；标签无法解析版本时抛 `ValueError`。检查只提示并跳转 Release，不下载、不替换 `.app`。

---

## 4. macOS 应用打包与运行

**包结构（PyInstaller 6 onedir + BUNDLE，arm64）**

```
Clash 流量监控.app/
└── Contents/
    ├── Info.plist                        # LSUIElement=false（Dock 图标）、Bundle ID、版本、ATS 本地网络例外
    ├── MacOS/clash-traffic-monitor-app   # 窗口化引导程序（无终端窗口）
    ├── Resources/
    │   ├── app.icns
    │   ├── clash_traffic_monitor/static/{index.html, menubar.png, menubar@2x.png, app.icns}
    │   ├── objc/ AppKit/ Foundation/ WebKit/ yaml/
    │   └── libpython3.13.dylib
    └── _CodeSignature/                   # ad-hoc 签名
```

**入口与启动流程**

1. `packaging/macos_app_entry.py` 调用 `main(["app", *sys.argv[1:]])`，双击 `.app` 等价于 `clash-traffic-monitor app`。
2. `cli.cmd_app`：获取 `SingleInstanceLock`（失败则通知已有实例并退出）→ 打包模式下把日志追加到 `<数据目录>/app.log`（`RotatingFileHandler`，1 MB × 3）→ 以 `web_host="127.0.0.1"`、`web_port=0` 创建 `MonitorHTTPServer` 并取实际随机端口 → 构造 `ProxyGuard`（失败降级为无守护）→ 启动采集线程、代理守护线程与 Web 线程 → 调用 `menubar.run_app(..., guard_status_provider=…, guard_action=…)` 进入主循环；日志出现“代理守护启动”。
3. 退出：菜单「退出」/`⌘Q` → `app.terminate_` → `applicationWillTerminate_` → `cleanup()`；`SIGTERM`/`SIGINT` 置位 `stop_event` → 0.5 秒内 `tick()` 调用 `request_quit()`。`cleanup()` 幂等：置位 `stop_event` 并 `guard.wake()` → 停止采集（join 至多 8 秒，采集器自行归档活跃记录并清零速率）→ join 守护线程并 `guard.wait_idle(4.0)` 等待进行中的动作收尾 → 关闭服务器 → join Web 线程 → 关闭数据库 → 释放锁。
4. 单实例唤起：第二个进程加锁失败 → `notify_show_request(holder)` 发送 `SIGUSR1` → 已有实例 `show_event` 在 `tick()` 中被消费并弹出浮层；已有浮层正在显示时只激活应用。
5. 休眠唤醒：`NSWorkspaceDidWakeNotification` → `collector.request_rediscover()` → 下一轮循环重新探测控制接口。

**打包配置 `packaging/menubar.spec`**

- `Analysis`：入口 `packaging/macos_app_entry.py`；`datas` 打入 `index.html` / 菜单栏模板图（`app.icns` 只作为 `BUNDLE` 图标，不再复制到 `static/`）；`hiddenimports` 通过 `collect_submodules()` 收集 `objc / AppKit / Foundation / WebKit`；`excludes` 排除 `tkinter / PIL / numpy / pytest / matplotlib / IPython` 以及未使用的 `multiprocessing`、`concurrent.futures.process`、`decimal`、`_pydecimal`、`statistics`、`fractions`、`xmlrpc`、`tarfile`、`sqlite3.dump`、`sqlite3.__main__`（`concurrent.futures` 本身保留，`guard.py` 使用 `ThreadPoolExecutor`；`numbers` / `PyObjCTools` 为 PyObjC 导入链所需，不可排除）；`optimize=2`（`-OO`，去除文档字符串与 `assert`）。
- `EXE(console=False, name="clash-traffic-monitor-app")` + `COLLECT` + `BUNDLE(name="Clash 流量监控.app")`。
- `Info.plist` 关键项：`CFBundleIdentifier=local.clash-verge-traffic-monitor`、`CFBundleShortVersionString=1.0.0`、`LSUIElement=false`、`LSMinimumSystemVersion=12.0`、`NSHighResolutionCapable=true`、`NSAppTransportSecurity={"NSAllowsLocalNetworking": true}`（允许 `WKWebView` 访问回环 HTTP 看板）；运行时 `menubar.py` 设置 `NSApplicationActivationPolicyRegular`，Dock 显示图标与运行指示，同时保留顶部菜单栏状态图标。
- `packaging/build_app.sh`：从 `config.py` 的 `__version__` 解析版本号 → `PyInstaller --noconfirm --clean` → 删除 `dist/` 中多余的 onedir 目录 → 对 `Contents/Frameworks` 内 `.dylib` / `.so` 执行 `strip -x`（约减 2.3 MB；`Contents/MacOS` 主可执行文件尾部由 PyInstaller 追加 PYZ 归档，不能 strip）→ `codesign --force --deep --sign -`（ad-hoc）→ `codesign --verify --deep --strict` → `ditto -c -k --sequesterRsrc --keepParent` 生成 `dist/Clash 流量监控-<version>-macOS-<arch>.zip` → `hdiutil create -format ULFO`（LZFSE，比 UDZO 约小 1 MB）生成同名 `.dmg`（镜像内含 `/Applications` 快捷方式）；`menubar.spec` 的 `APP_VERSION` 同样从 `__version__` 读取，形成单一版本来源。
- 图标由 `packaging/build_icons.py` 生成：1024 母版（蓝青渐变圆角方形 + 4 根上升圆角柱，末柱琥珀色；柱下柔和投影）→ 10 个 iconset 尺寸 → `iconutil -c icns` 输出 `static/app.icns`；同时输出菜单栏模板图。
- 运行期不依赖源码树：包内静态资源经 `Path(__file__).parent / "static"` 定位（PyInstaller 重定向至 `Contents/Resources/clash_traffic_monitor/static`）。
- 已知约束：
  - 通过 `open --args` 启动时参数不会传入应用，需要 `--hidden` / `--window` 时直接运行 `Contents/MacOS/clash-traffic-monitor-app`；
  - 预构建包为 arm64、ad-hoc 签名、未公证；Intel 机器需重新打包；
  - `app.lock` 仅约束 `app` 命令（窗口唤起）；采集实例互斥由 `app` / `run` / `collect` 共同持有的 `collector.lock` 保证。

**自动发布 `.github/workflows/release.yml`**

- 触发：推送 `v*` 标签或 Actions 手动触发；权限仅 `contents: write`，运行环境 `macos-latest` + Python 3.13。
- 流程：`pip install -e ".[app]" pyinstaller pillow numpy` → 全量单测 → 校验 `v${TAG}` 与 `config.py.__version__` 一致 → `python packaging/build_icons.py` → `PYTHON=python packaging/build_app.sh` → 从 `CHANGELOG.md` 提取版本小节（缺失时回退 `[Unreleased]`）生成 `release-notes.md` → `gh release create v${VERSION} dist/*.zip dist/*.dmg --notes-file release-notes.md`（使用内置 `GITHUB_TOKEN`，无需 PAT）。
- 图标不入库（`.gitignore`），故 CI 每次从 `build_icons.py` 确定性生成；版本单一来源为 `__version__`，避免 tag、Info.plist 与 zip/dmg 文件名漂移。

---

## 5. 关键时序

**一次采集轮询**

```
collector.poll_once
  ├─ client.get_connections()            ── 失败 → 记录 meta 错误，返回
  ├─ 必要时加载订阅索引（每 60s）
  ├─ parse_connection × N                ── 异常条目跳过并计数
  ├─ storage.sync_snapshot(parsed, at)   ── 单事务 UPSERT + 归档消失连接
  ├─ _maybe_prune(at)（每 6h）           ── 删除过期已结束记录
  └─ storage.set_meta_many(…)            ── 心跳与统计
```

**一次看板刷新**

```
浏览器（5s 定时 / 用户操作）
  ├─ GET /api/status        → build_status(meta + stats)
  ├─ GET /api/proxy/status  → build_proxy_status(storage, guard)
  ├─ GET /api/subscriptions → ProfilesService.status()（脱敏快照 + 预测 + 备份 + 提醒 / 自动更新配置）
  ├─ GET /api/notifications → AlertCenter.list_notifications(30)（最近提醒）
  ├─ GET /api/overview      ┐
  ├─ GET /api/trend         ├─ analytics.*（同一 Filters）
  ├─ GET /api/rankings      │
  └─ GET /api/details       ┘
        │
        ▼
  Promise.allSettled → 按序渲染（动画 / 悬停 / 选区门控）→ 错误横幅或清除
```

**一次后台巡检**（`run` / `serve` / `app` 的调度线程，每 `subscriptions.auto_update_check_interval` 秒）

```
ProfilesService._scheduler_loop（stop.wait(interval)）
  └─ auto_update_tick()
       ├─ status()                       ── 记录订阅快照 → 读取 30 天快照 → 计算预测 → 生成余量与到期提醒（失败只记 debug）
       ├─ auto_update_enabled=false → skipped="disabled"
       ├─ 配置不可用 → skipped="unavailable"
       ├─ Clash Verge GUI 运行中 → skipped="gui_running"（避免与 GUI 内存副本冲突）
       └─ 遍历 remote 订阅（allow_auto_update、update_interval>0、updated>0）
            ├─ 退避期 / 重试等待期内跳过
            ├─ 已到期（now-updated ≥ interval×60）或重试时刻已到
            └─ start_action("update", {"uid"}, source="auto")
                 ├─ 锁被占用 → 本轮中止（break）
                 └─ 完成后 _handle_auto_result：
                      成功 → failures=0、清 retry_at / backoff_until → alerts.handle_action_result（记录「订阅自动更新成功」）
                      失败 #1 → retry_at = mono + retry_delay，暂不提醒
                      失败 #2 → backoff_until = mono + 1800s → alerts.handle_action_result（记录「订阅自动更新失败」并弹系统通知）
```

**一次备份恢复**（看板「备份与恢复」）

```
点击「恢复此备份」→ 按钮变「确认恢复」（5 秒内再次点击才提交；超时 / 点其它备份复位）
  └─ POST /api/subscriptions/action {action: "restore", backup, confirm: true}
       ├─ _validate_write_request → service 可用 → action 白名单 → 202
       └─ _run_action → _do_restore
            ├─ _resolve_backup：文件名格式 + 路径位于 profile-backups/ 内 + 文件存在（否则 not_found）
            ├─ 读取并 YAML 解析 → 校验 profiles / subscription 结构（bad_backup / restore_failed）
            ├─ mutate：profiles → 备份当前 profiles.yaml → 原子写回
            │          subscription → 按 stem 查找当前条目（不存在 → not_found）
            │                         备份 profiles.yaml 与当前订阅文件 → 原子写回订阅文件
            ├─ _apply_change：GUI 运行中先退出、写后重启；未运行只写盘
            └─ finally：_last_action、释放锁 → alerts.handle_action_result（恢复成功记 info 提醒）
```

**一次代理守护采样**（`guard.enabled=true` 时每 30 秒，手动动作完成后立即触发）

```
guard._loop（wake 事件或间隔到期）
  └─ sample(persist=True)
       ├─ controller.port_listening(port)?          ── 端口不监听 → off
       ├─ controller.system_proxy_on(port)?         ── 系统代理未指向 → off（vpn_on=false）
       ├─ 解析混合端口（override > /configs mixed-port > 配置文件 > 7897）
       ├─ 解析策略组（默认组 > 首个 Selector 组）    ── 失败 → vpn_on=true, online=false, level=offline
       ├─ 当前节点 = proxies[group].now（节点筛选同 3.12）
       ├─ probe_online(proxy_host:port, test_url)   ── GET → HTTP 204 即 online=true
       ├─ 分类 → level ∈ {ok, offline, off, unknown}；vpn_on && online → ok
       ├─ 维护事件游标：level 变化 → 记录事件（进入/离开 suppressed 同理）
       └─ storage.set_meta("guard_status", snapshot) ── 仅元数据，不含域名/节点延迟明细
```

**一次代理动作**（看板 `POST /api/proxy/action` / 菜单栏菜单项 / CLI `proxy <action>` 共用 `guard.execute`）

```
guard.execute(action, confirm=…)
  ├─ action ∈ {check, ensure, fix, stop} ?          ── 否 → bad_action
  ├─ enabled ?                                       ── 否 → disabled
  ├─ _busy 已被占用？                                ── 是 → busy（Web 409，CLI 退出码 1）
  ├─ ensure / fix / stop 在锁内标 busy → 后台线程执行；check 仅 request_check() 唤醒采样
  │    ├─ ensure：已开（port_listening && system_proxy_on）→ already_on，不动
  │    │         否则 quit_gui → start_app("Clash Verge") → 每 1s 轮询 ≤45s
  │    │               ├─ 期间 app 报 enable_system_proxy=false → 记录提示并继续
  │    │               └─ 到期仍不满足 → ensure_timeout
  │    ├─ fix：vpn_on 为假 → vpn_off；当前节点延迟 ≤3000ms → healthy，切节点
  │    │       否则 同地区候选并发测速 → 最低延迟且切换成功 → fixed
  │    │       否则 其他地区候选 → 切换；冷却 120s / 每小时 3 次 → cooldown / rate_limited
  │    │       切换后校验 now == 目标节点 → switch_unverified；写 meta guard_switch_history
  │    └─ stop：confirm 为假 → confirm_required（Web 需 body.confirm=true；CLI 需 --yes；菜单弹确认框）
  │            已关（!port_listening && !system_proxy_on）→ already_off
  │            关闭指向 Clash 端口的系统代理开关（networksetup，免授权；失败时回退 osascript 管理员授权）
  │            轮询等待 系统代理全部关闭 或 端口不再监听 ≤20s → stopped；否则 stop_timeout
  └─ 结束：写 guard_events（kind/ok/code/message/detail）、更新运行时 last_action（含 source=web/menubar/cli）、清 busy、persist 状态、wake 采样
```

**一次订阅操作**（看板 `POST /api/subscriptions/action`）

```
POST /api/subscriptions/action {action, ...}
  ├─ _validate_write_request()                     ── 失败 → 403 / 415 / 400 / 413
  ├─ service 缺失？                                ── 是 → 503
  ├─ action ∉ {add, update, activate, delete, restore} ? ── 是 → 400
  ├─ service.start_action(action, data, source="web")
  │    ├─ _validate_payload（add: name/url/ua；update/activate: uid；delete/restore: 需 confirm is True；restore 校验备份名格式）── 失败 → 400(+code)
  │    ├─ _require_available()                     ── 不可用 → 503
  │    ├─ _action_lock.acquire(False)              ── 已占用 → 409（busy）
  │    ├─ 记录 _action → 启动后台线程 → 立即返回 202 {"accepted": true, "action": ...}
  │    └─ 后台线程 _run_action
  │         ├─ add：fetch → 解析校验 → _apply_change(备份 → 写 <uid>.yaml → 写 profiles.yaml；失败回滚)
  │         │       校验失败（fetch_failed / too_large / bad_content）不改动任何文件
  │         ├─ update：取原 url 与 UA → fetch → 解析 → _apply_change(备份 → 覆盖文件 / extra / updated → 写 profiles.yaml)
  │         ├─ activate：已是当前 → 无操作；否则 _apply_change(备份 → current=uid → 写 profiles.yaml)
  │         ├─ delete：当前 → in_use；否则 _apply_change(备份 → 移除条目 → 写 profiles.yaml → 删订阅文件)
  │         └─ restore：_resolve_backup → 内容校验 → _apply_change(再备份当前配置 → 写回 profiles.yaml 或订阅文件)
  │       _apply_change：GUI 运行中 → quit_gui(8s，失败 → quit_failed，不写盘)
  │                      → mutate() → GUI 原本运行 → start_app() 并轮询 gui_running() ≤20s（失败 / 超时 → restart_failed）
  │                      → GUI 原本未运行 → 消息附「修改将在下次启动时生效」
  └─ 结束：_handle_auto_result（仅 source=auto 的 update）→ 写 _last_action{kind, ok, code, message, uid, name, source, finished_at}，释放锁
        → alerts.handle_action_result（失败提醒；restore / 自动成功记 info）
        │
        ▼
看板 1.5s 轮询 GET /api/subscriptions → 渲染 last_action 结果与刷新卡片（完成后恢复 5s 刷新）
```

**菜单栏应用启动与退出**

```
cmd_app
  ├─ SingleInstanceLock.acquire() ── 失败 → holder_pid → SIGUSR1 → 打印提示并返回 0
  ├─ Storage + MonitorHTTPServer(127.0.0.1:0) → 实际随机端口 → url
  ├─ 构造 ProxyGuard（`_create_guard`；GuardError 时记日志并降级为无守护）
  ├─ collector 线程 + guard 线程 + web 线程启动
  └─ menubar.run_app(url, status_provider=collector.snapshot_state,
                     guard_status_provider=guard.status, guard_action=…)
        ├─ 主线程 NSApplication.run()
        ├─ 0.5s NSTimer：snapshot_state → 更新菜单栏标题；消费 show_event；
        │               读取 guard_status_provider → refresh_guard_menu（状态标题 + 动作可用性）
        ├─ 左键 → NSPopover(WKWebView → url)；右键 / ⌘O → 菜单或完整窗口
        ├─ 菜单动作：检测 / 开启代理 / 一键修复 / 关闭代理…（stop 先弹 NSAlert 确认）
        │              失败 → NSAlert 提示；成功 → 立即刷新菜单
        └─ 退出（菜单 / ⌘Q / SIGTERM）→ cleanup()
              ├─ stop_event.set() → guard.wake()
              ├─ collector.join()（归档活跃记录、速率清零）
              ├─ guard.join() + guard.wait_idle(4.0)（等待进行中的动作安全收尾）
              ├─ server.shutdown / close → web.join
              ├─ storage.close()
              └─ lock.release()
```

---

## 6. 对账不变式

对任意筛选条件 `F`：

1. `overview(F).proxied.total + direct.total + blocked.total = totals.total`
2. `sum(trend(F, interval).points[].total) = overview(F).totals.total`（含补零桶与 DST 切换日）
3. `sum(rankings(F, limit≥全部项).<dimension>[].total) = overview(F).totals.total`，对 `nodes / subscriptions / sites / apps` 均成立
4. `sum(details(F, 全部分页).items[].total) = overview(F).totals.total`
5. `details(F, page_size=k).total = len(export_csv(F) 数据行) = overview(F).totals.connections`
6. 每条记录的 `total = upload + download`，字节数非负；同一连接字节只增不减

上述不变式由 `tests/test_analytics.py` 直接断言。

---

## 7. 隐私与威胁模型

| 资产 | 处理 |
| --- | --- |
| 浏览内容 / URL | 不读取；Clash `/connections` 本身不返回内容，`host` 仅保留主机名部分 |
| 应用可执行路径 / 用户名 | 规范化后丢弃；测试断言 `repr(item)` 不含路径与用户名 |
| 订阅 URL / 节点凭据 / 控制 secret | 流量统计链路不读取订阅 URL；节点 server/password 不读取；secret 只驻留内存，接口仅返回「已读取（不显示）」之类的状态。订阅管理仅在 `add` 请求体与 `profiles.yaml` 条目中接触订阅 URL（含访问令牌），接口响应只返回 `url_host`（`host[:port]`），看板页面只展示 `url_host`；日志只记录操作类型、订阅名称 / uid、结果码与中文消息，不记录 URL、User-Agent 原文或订阅内容；用户提交的新订阅地址不回显到输入框或页面提示 |
| 数据库文件 | 仅本机用户目录，权限由操作系统与用户主目录保护；不含加密（依赖磁盘加密如 FileVault 作为补充） |
| Web 接口 | 默认仅 127.0.0.1；统计接口只读 GET；写接口三个：`POST /api/proxy/action`、`POST /api/subscriptions/action` 与 `POST /api/guard/policy`（见 3.8 / 3.14：页面注入随机会话 token + `hmac.compare_digest` 校验、`Origin` 白名单、`Sec-Fetch-Site`、`Content-Type: application/json`、body ≤ 4096 字节、动作白名单，失败返回 400/403/409/413/415/503）；严格 CSP；`no-store`；未知接口 404；错误信息不暴露堆栈或系统路径；若用户显式改为非回环地址会输出警告日志 |
| 代理守护的读取面 | 只读 Clash `/configs`（mixed-port）、`/proxies`（当前节点与策略组）、`/proxies/<name>/delay`（测速）；不读取订阅 URL、节点 server/password 或规则集内容；不修改任何 Clash 配置文件（`enable_system_proxy=false` 只在状态中提示“由 Clash 设置决定”） |
| 代理守护的系统操作面 | 仅四类受控操作：`open -a` / `osascript` 唤起 Clash Verge、`pkill` 退出 GUI（仅 GUI，不触 root 内核服务）、`networksetup` 读写系统代理开关与 `osascript … with administrator privileges` 回退（仅在 `networksetup` 报需要授权时弹出系统授权，不改 Server/Port 配置）、`curl`/Python 发起经代理的在线探测请求（默认 `http://www.gstatic.com/generate_204`，可用 `guard.test_url` 覆盖）；动作仅 `check / ensure / fix / stop`，全部需用户显式触发，v1 无自动动作 |
| 订阅管理的写入面 | 仅 `profiles.yaml` 与 `profiles/*.yaml`（Clash Verge 自身的订阅配置），不改 `config.yaml` / `verge.yaml` / 系统代理 / 节点选择；每次写盘前将原文件备份到 `<数据目录>/profile-backups/`（最多 20 份，按前缀裁剪）；仅 `add / update / activate / delete / restore` 五个动作，前四个需用户在看板显式触发并携带写接口校验，自动更新仅按 `subscriptions.auto_update_enabled` 对到期且 `allow_auto_update` 的远程订阅执行 `update` 且要求 Clash Verge 未运行；`add` / `update` 的下载仅允许 `http/https`，大小上限 8 MB、15 秒超时，解析只取 YAML 结构与节点 / 策略组数量；`delete` 拒绝删除当前订阅并要求 `confirm=true`；`restore` 只接受 `profile-backups/` 中符合命名格式的备份并校验内容，同样要求 `confirm=true` |
| 订阅快照与提醒数据 | `subscription_snapshots` 仅保存 `uid`、时间、已用 / 总量 / 到期数值；`notifications` 仅保存类别、级别、标题、正文与去重键，正文只含订阅名称 / uid、流量与时间或动作结果说明，不含订阅地址、节点服务器、凭据或网页内容；`/api/notifications` 不返回 `dedupe_key`；系统通知通过本机 `osascript` 调用通知中心，不经过网络，`alerts.system_notifications=false` 可完全关闭 |
| 订阅操作结果 | 运行时 `last_action` 与接口 `action` / `last_action` 只包含动作类型、`uid`、订阅名称、来源（`web` / `cli` / `auto`）、成功与否、结果码、中文消息与时间戳；`uid` 为新生成的随机字母数字（不透明）；不保存订阅内容或地址 |
| 守护事件 `guard_events` 表 | 仅保存动作类型、结果码、中文消息、切换的节点名与延迟等元数据（`detail_json`）与时间；来源 `source`（web / menubar / cli）只保存在运行时 `action` / `last_action` 中，不落盘；不保存请求体、域名或凭据 |
| Web 接口轮询校验 | `POST` 校验顺序固定：token → Origin → Sec-Fetch-Site → Content-Type → 长度/JSON → action 白名单 → guard 可用 → 执行；被动读到的 `guard_status` 缺失时回退到 meta 快照与最近事件 |
| 渲染层 XSS | 前端全部动态文本转义；CSP 禁止外部脚本与图片；`base-uri 'none'`、`frame-ancestors 'none'` |
| 导出文件 | 公式注入前缀转义；仅用户主动下载时生成 |
| 应用运行日志 `app.log` | 仅记录采集器 / 守护启停、采样摘要（代理状态、当前节点与策略组名）、web 页面加载、动作结果与错误摘要；不记录 `secret`、访问域名、进程路径或连接明细 |
| 单实例锁 `app.lock` / `collector.lock` | 仅保存持锁进程 PID，权限 `0600` |
| 打包应用网络面 | 看板绑定随机回环端口；ATS 仅放开本地网络（`NSAllowsLocalNetworking`），不放开任意外部 HTTP |

---

## 8. 错误处理矩阵

| 层 | 错误 | 行为 |
| --- | --- | --- |
| 配置 | 目录 / 文件缺失、JSON / YAML 损坏、未知字段、范围非法 | `ConfigError`，CLI 打印中文原因并退出码 1；单个运行配置文件损坏时跳过并警告 |
| 控制接口 | 连接拒绝 / 超时 / 401 / 非 JSON | 对应 `ClashAPIError` 子类；发现阶段汇总所有候选失败原因；轮询阶段写入 `last_error` 并退避重试 / 重新探测 |
| 订阅 | `profiles.yaml` 结构异常 | `ConfigError` 上报；单个订阅文件损坏或越界只跳过该项并记录警告 |
| 解析 | 单条连接非对象 / 缺字段 / 零流量 / 异常 | 返回 `None` 或计入 `skipped`，不影响整批 |
| 存储 | 打开失败、写入失败、版本过高、已关闭 | `StorageError`；采集侧记录错误不破坏已有数据；Web 侧返回 503 通用提示并记日志 |
| 统计 | 非法时间范围、粒度、排序、分页、过长过滤条件、过多桶 | `AnalyticsError` → Web 400 / CLI 退出码 1，附中文说明 |
| Web | 404 / 405 / 端口占用 / 客户端断开 / 未知异常 | 对应状态码与 JSON；断连静默；未知异常 500 并记录堆栈 |
| Web 写接口 | 缺少或错误 token、非法 `Origin` / `Sec-Fetch-Site` → 403；`Content-Type` 缺失或非 JSON → 415；`Content-Length` 缺失 → 400；body 非对象 / 非法 JSON / 未知 action → 400；body 超过 4096 字节 → 413；guard / 订阅服务未运行 → 503；动作进行中 → 409；`guard.enabled=false` → 400（`disabled`）；非 `POST` 写方法 → 405；两个写接口共用 `_validate_write_request()` |
| 订阅管理 · 校验 | 非法名称 / 订阅地址 / User-Agent / uid；未知动作；删除未带 `confirm: true` | `ProfilesError` → Web `400`（附 `code`）；不进入执行、不改任何文件 |
| 订阅管理 · 调度 | 动作进行中 / 服务不可用 | `busy → 409`；`unavailable → 503`；被拒绝的请求不写 `last_action` |
| 订阅管理 · 下载 | HTTP 错误 / 超时 / 网络错误、超过 8 MB、内容不是含 `proxies` 或 `proxy-providers` 的 YAML | `fetch_failed` / `too_large` / `bad_content`；不写任何文件 |
| 订阅管理 · 写盘 | 备份失败、写入失败、订阅不存在、本地订阅不支持在线更新、无订阅地址、删除当前订阅、GUI 退出失败、重启失败或超时 | `backup_failed` / `write_failed` / `not_found` / `unsupported` / `no_url` / `in_use` / `quit_failed`（未改任何文件）/ `restart_failed`（修改已写入，提示手动启动）；`profiles.yaml` 写入失败时回滚删除新订阅文件；结果均记录 `last_action` 并显示在看板提示条 |
| 订阅管理 · 状态读取 | 配置目录缺失、`profiles.yaml` 损坏、条目路径越界、单个订阅文件解析失败 | 目录缺失 / 文件缺失 → `available=false` + `reason`；`profiles.yaml` 损坏 → `available=false` + `reason`；越界路径跳过；单个订阅文件解析失败只在该项 `parse_error` 显示，不影响其他订阅 |
| 代理守护 · 采样 | 控制接口不可达 / 策略组缺失 / 系统命令不可用 | 采样本身不抛异常：系统状态探测异常时 `degraded=true`、`level="unknown"`（「监控探测异常」）并暂停自动策略；`vpn_on=true` 但探测失败 → `level="offline"`；信息不足以判定 → `level="unknown"`；无 guard 或未采样 → meta 中无 `guard_status`，接口回退为 `null` |
| 代理守护 · 动作 | 动作进行中、动作非法、守护已关闭、关闭未确认 | `GuardError(code)`：`busy` → Web 409 / CLI 退出码 1；`bad_action` / `disabled` / `confirm_required` → Web 400 / CLI 退出码 1；被拒绝的请求不写 `guard_events`；真正执行的动作（含内部异常 → `error`）结果写 `guard_events` 与运行时 `last_action` |
| 代理守护 · `ensure` | 已开启 / 找不到 Clash Verge / 45 秒内未就绪 / Clash 设置 `enable_system_proxy=false` / 用户取消 | `already_on`（不重启、不动进程）；`app_not_found`；`ensure_timeout`；`enable_system_proxy=false` 时行动作完成仍记录提示（不修改 Clash 配置）；全部返回 `(ok=False, message=中文原因)`，菜单栏弹提示框 |
| 代理守护 · `fix` | 未开启 / 无候选 / 全超时 / 冷却中 / 超频 / 接口不可用 / 目标非代理节点 / 切换未生效或失败 | `vpn_off` / `no_candidates` / `all_timeout` / `cooldown` / `rate_limited` / `api_unavailable` / `not_proxy_node` / `switch_unverified` / `switch_failed`；不修改 Clash 配置，只调用 `PUT /proxies/<group>` 切换当前节点；切换历史写 meta `guard_switch_history`（跨实例持久冷却） |
| 代理守护 · `stop` | 未确认 / 已关闭 / 关闭系统代理失败 / 授权被取消 / 20 秒超时 / TUN 生效 | `tun_active`（只读识别，不修改 TUN 配置，提示在 Clash Verge 中关闭 TUN）；`confirm_required`（前端两段式确认、CLI `--yes`、菜单栏 `NSAlert`）；`already_off`；`proxy_disable_failed`；授权取消返回中文提示不重试；`stop_timeout`。**不停止** root 内核服务 `verge-mihomo`，只关闭指向 Clash 端口的系统代理开关后退出 GUI |
| 代理守护 · 系统控制 | 非 macOS / 系统命令超时 / 输出格式意外 | `SystemControlError`；`ProxyGuard` 构造时返回 `unsupported_platform` 提示，`run` / `app` 降级为无守护（记日志），`doctor` 打印原因，`proxy` 子命令退出码 1 |
| 订阅管理 · 修复与恢复 | 备份文件名非法 / 缺失、备份不存在、内容损坏或类型不符、恢复时对应订阅已删除、写入或读取失败 | `bad_params`（校验阶段即拒绝，不进入执行）/ `not_found` / `bad_backup` / `restore_failed`；校验失败与读取失败不改任何文件；`restore` 成功前会再次备份当前配置，结果写 `last_action` 并记 `info` 提醒 |
| 订阅管理 · 自动更新 | 后台巡检出错、网络失败、锁被手动操作占用、Clash Verge 运行中、配置禁用 | 巡检与提醒失败只记 debug 日志不影响主流程；GUI 运行 / 禁止 / 不可用返回 `skipped`；`busy` 中止本轮；自动 `update` 失败首次静默重试一次，再次失败写 `warn` 提醒与系统通知并退避 30 分钟；成功记 `info` 提醒 |
| 提醒 | 系统通知发送失败、写提醒表失败、提醒被禁用 | `notifier` 异常 / 超时只记 warning，不影响记录与业务；写库失败返回临时提醒 dict；`alerts.enabled=false` 不写库也不通知；同一 `dedupe_key` 冷却期内（含跨重启）不重复写入与通知 |
| 菜单栏应用 | 代理动作失败 / 忙碌 / 动作进行中重复点击 | 菜单项在 busy 时 `setEnabled_(False)` 禁用；失败弹 `NSAlert` 中文原因；成功立即刷新菜单标题；不阻塞主线程（动作在 guard 后台线程执行） |
| 菜单栏应用 | 守护降级（PyObjC 缺失或 guard 构造失败） | 菜单显示“代理守护已关闭”，四项动作禁用；采集与看板照常运行 |
| 菜单栏应用 | 缺少 PyObjC / 非 macOS | `MenubarError` 或 `ConfigError`，CLI 输出中文原因并返回 1；不影响其它子命令 |
| 菜单栏应用 | 重复启动 | 加锁失败 → 通知已有实例（`SIGUSR1`）并返回 0，不产生第二个进程 |
| 菜单栏应用 | `WKWebView` 加载失败或内容进程终止 | 写入 `app.log`；内容进程终止时自动重新加载看板；菜单栏与采集独立继续运行 |
| 菜单栏应用 | 收到 `SIGTERM` / `SIGINT` 或菜单退出 | 0.5 秒内退出主循环，`cleanup()` 归档活跃连接、关闭服务与数据库、释放锁 |

---

## 9. 测试策略

- **单元测试**（`tests/`，标准库 `unittest`，401 个用例）：以真实文件系统临时目录构造 Clash 配置 / 订阅，以替身客户端（`FakeClient`）驱动采集器，不依赖真实 Clash；固定时区构造统计样本断言逐字节对账与排序、分页、CSV、DST 切换日；`ThreadingHTTPServer` 绑定随机端口验证接口、错误码、响应头与并发读取；`test_instance.py` 验证单实例锁互斥、释放与 `SIGUSR1` 唤起；`test_menubar.py` 验证速率格式化、状态文案、`format_guard_menu` 与 `app` 参数解析（PyObjC 相关逻辑真机验证）。
  - 代理守护相关：`test_guard.py`（48 例）用 `FakeClient` / `FakeController` 与注入时钟、单调时钟、sleep 覆盖端口优先级、策略组与节点筛选、`sample` 分类与事件、`ensure` / `stop` / `fix` 全部分支（含冷却与每小时 3 次限流、切换历史跨实例持久化）、后台循环与 `start_action`、CLI 辅助函数；`test_system_control.py`（18 例）用 `FakeMacState` 模拟 `pgrep` / `pkill` / `open` / `networksetup` / `osascript`，覆盖代理输出解析（含空 `Server:` 行）、免授权关闭与管理员授权回退、进程检测与退出、端口监听与在线探测；`test_proxy_web.py`（22 例）验证页面 token 注入、`/api/proxy/status` 实时与回退、四个动作的成功/确认/冲突/禁用、token/Origin/Sec-Fetch-Site/Content-Type/body 校验顺序与 403/409/413/415/503、非 POST 方法 405 与无 guard 回退；`test_proxy_cli.py`（13 例）覆盖 `proxy` 各子命令输出与退出码、`watch`、`doctor` 守护段与 `_create_guard` 降级；`test_config.py` 追加 `GuardConfigTests` / `GuardSettingsTests`（含 `guard.policy`、`autostart` 与 `update_check` 校验）；`test_guard_policy.py`（18 例）覆盖策略默认值与快照暴露、防抖后自动 ensure、恢复清零、`respect_manual_stop` 与手动关闭跨重启持久化、探测异常 `degraded` 跳过自动动作、TUN 模式识别与 `tun_active`、离线自动 fix 与冷却 / 每小时上限及其 warn 提醒、ensure 冷却与每小时上限（与 fix 共用历史）、`fix_trigger` 各档、ok 高延迟 slow 触发、双关不动、`update_policy` 截断与未知键忽略、busy 跳过；`test_autostart.py`（8 例）覆盖 plist 构造、安装 / 卸载幂等、写失败、空启动命令拒绝、状态与 invalid 内容；`test_proxy_web.py` 追加 `GuardPolicyWebTests`（往返与写回配置、`/api/proxy/status` 暴露 policy、校验错误码、无 token 403、GET 404/405）。
  - 订阅管理与扩展：`test_profiles.py`（35 例）在临时 Clash 配置目录中用 `FakeController` 与 `FakeFetcher` 覆盖校验函数、状态快照（不泄露 URL / token、坏 YAML、越界路径）、`add` / `update` / `activate` / `delete` 全部分支、备份裁剪与忙碌互斥；`test_profiles_ext.py`（30 例）覆盖 `usage_forecast`（空 / 短跨度 / 重置回落 / 零消耗 / 周边界 / 降采样 / 非法项 / 重复时间戳）、快照首次 / 变化 / 间隔写入、余量与到期标记、备份列表与裁剪、`restore` 确认 / 往返 / 订阅文件恢复 / 订阅缺失 / 内容损坏（`bad_backup`）、自动更新到期判断 / GUI 运行跳过 / 禁用 / 手动订阅跳过 / 忙碌 / 失败重试一次后通知并退避 / 成功后恢复 / 巡检刷新快照与提醒 / 调度线程起停；`test_profiles_web.py`（14 例）验证页面含三视图与新增标记、`GET /api/subscriptions` 载荷、`restore` 确认与 202、未知动作文案含 `restore`、`GET /api/notifications` 结构与去重键不下发、原有用例全部保留。
  - 提醒与集成：`test_notifications.py`（22 例）覆盖快照 / 提醒存储接口、`format_bytes`、余量 / 到期规则与冷却、`dedupe_key` 跨重启冷却、代理状态切换（含 `suppressed` 与冷却）、代理动作与订阅动作结果（失败 / 自动成功 / 恢复成功 / 手动成功静默 / 跳过码）、自动动作达每小时上限 warn 提醒的去重与重置、菜单栏摘要缓存窗口、`format_status` 警告标记、AppleScript 字符串转义与通知失败降级、`alerts` / `subscriptions` 配置校验；`test_alert_integration.py`（4 例）覆盖 `ProxyGuard.sample` 状态转移写提醒与弹通知、动作失败提醒、手动成功静默与 `source="auto"` 成功提醒、`_create_alerts` 组装。
  - 报表与更新检查：`test_analytics.py`（31 例，含 `ReportTests`）验证日报总量 / 上一周期环比、周报周一至周一与 ISO 周标签、Markdown / CSV 渲染、非法周期 / 日期 / `top_n` 报错与无数据周期返回空报表；`test_web.py`（17 例）验证 `/api/report` 的 json / md / csv 响应头与附件文件名、非法参数 400，以及 `/api/update` 返回 `UpdateChecker` 结果；`test_update_check.py`（8 例）覆盖版本解析与比较、发现新版本并缓存、同版本 / 旧版本、请求失败静默并缓存、禁用时不发请求、不可解析标签报错与 `fetch_latest_release` 请求参数解析。
- **真实环境联调**：`doctor` 在 Clash Verge Rev 服务模式（Unix 套接字 + secret）下验证接口可用与守护段输出；`run` 连续采集验证应用名、订阅 / 节点映射与活跃 / 结束状态流转，并对真实控制接口验证 `proxy status` / `nodes` / `delay` 只读命令、无 token 写请求 403、带 token `check` 202、`ensure` 在已开启时不重启进程、`stop` 免管理员授权成功并回到 `off`、从看板确认 `stop → ensure` 往返。看板用无头 Chromium 做端到端断言并截图复核桌面与 390px 移动端布局：代理面板 21 项与真实往返 14 项；订阅管理 / 监控面板交付在真实 Clash Verge 配置（5 个订阅）与真实数据库副本上以只读方式验证。本轮（预测 / 提醒 / 自动更新 / 备份恢复）在临时数据目录 + 真实数据库副本 + 合成订阅配置与种子快照上验证：监控面板 7 张卡片（含提醒卡）、订阅卡片余量 / 到期徽章与 2 条 SVG 消耗曲线、日均消耗与预计可用天数、备份列表 2 条、恢复按钮进入「确认恢复」待确认态（0 次 POST）、三视图 1360px 与 390px 无横向溢出、无 JS / 控制台错误；写操作（`restore` / 自动更新 / 真实订阅更新）未对真实订阅执行。
- **打包应用真机验证**：从 `dist/Clash 流量监控.app` 与解压后的 zip 启动，验证菜单栏模板图标与实时速率、浮层与完整窗口加载真实看板数据、`app.log` 出现“代理守护启动”与采样摘要、随机端口 `/api/proxy/status` 返回 `running=true` 且 `level=ok`、页面代理面板与动作、单实例唤起、`SIGTERM` 退出后活跃记录为 0 且锁释放、`codesign --verify --deep --strict` 通过、Dock 图标与运行指示正常且菜单栏图标同时可见。
- **调整口径或 SQL 时**：优先补充 `test_analytics.py` 的不变式断言，确保六条对账关系继续成立；调整界面或菜单栏时重新运行 `node --check` 与端到端/打包验证；调整守护逻辑时同步 `test_guard.py` / `test_system_control.py` 与真实往返验收（确保结束时 Clash 状态恢复为 `ok`）。

---

## 10. 扩展点

- **新增统计维度**（如按规则 `rule`、按连接类型）：在 `connections` 表加列与索引 → `ObservedConnection` / `parse_connection` 写入 → `Filters`、`_where`、`rankings`、CSV 列与前端筛选、排行标签页同步扩展。
- **自定义应用别名**：在 `normalize._APP_ALIASES` 追加映射，或在 `normalize_app` 中接入用户提供的规则文件（注意仍只输出可读名称）。
- **新的导出格式**：在 `analytics.py` 增加序列化方法并在 `cli.py` / `web.py` 暴露路由，复用同一 `Filters`。
- **鉴权 / 远程访问**：当前看板仅回环、唯一的写接口需页面注入的随机会话 token + 同源校验，不适用于跨站或远程调用；若需远程访问，应在反向代理层加 TLS 与独立认证，不建议直接把 `web_host` 改为 `0.0.0.0`。
- **代理守护自动化（已实现基础档）**：`guard.policy` 提供「异常稳定后自动 `ensure` / 自动 `fix`」（默认全开，防抖 + 独立冷却 + 每小时上限 + 尊重手动关闭标记）；后续可扩展「空闲时自动关闭代理」（基于连接空闲时长）与按时段生效的策略窗口，沿用现有 `policy_tick` 骨架、冷却限流与 `guard_events` 审计。
- **代理守护扩展**：`ProxyGuard` 已把 `controller` / `client_factory` / 时钟 / sleep 作为可替换属性，便于加入其他平台控制器（Linux `gsettings` / `nmcli`、Windows 注册表 `ProxyEnable`）或新的动作（如重载配置、切换策略组）；`format_guard_menu` 为纯函数，新增菜单项只需扩展 `GUARD_ACTION_TEXT` 与 `build_menus` 的 `guard_specs`。
- **通知渠道扩展**：`AlertCenter(notifier=…)` 已把系统通知抽象为 `(title, message)` 回调，默认实现为 macOS `osascript`；可替换为 `UNUserNotificationCenter`（需用户授权与前台展示设置）、Webhook 或企业 IM，并保持去重键、冷却与 `notifications` 表结构不变。
- **长期服务化**：`collect` / `serve` 已可独立运行，可分别交给 launchd（macOS）、systemd（Linux）或 Windows 服务包装器托管。
- **菜单栏扩展**：`menubar.run_app()` 的回调接口可接入流量阈值通知（`NSUserNotification` / `UNUserNotificationCenter`）、开机自启（`SMAppService` 登录项）与多语言菜单；`build_app.sh` 可用于签名与公证流程（替换 `codesign --sign -` 为 Developer ID 并追加 `notarytool`）。
- **Windows / Linux 桌面化**：采集、存储、统计、Web 层与平台无关，可在 `cli.py` 增加对应托盘壳（如 pystray / Win32）并复用同一随机回环端口看板与单实例锁。
