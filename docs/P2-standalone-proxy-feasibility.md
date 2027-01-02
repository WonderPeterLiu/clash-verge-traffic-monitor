# P2 立项：独立代理模式（托管 Mihomo 内核）——可行性拆解与决策记录

> 状态：**已立项（2027-01-02），按 M1 → M2 → M3 分期实施**。
> 决策记录（§7 全部按建议通过）：① 同仓库双模式；② 内核按需下载 + 手动路径兜底；③ 长期保留 attached 模式；④ TUN 不进 P2（M3 另立项）；⑤ 端口段 7899+，数据目录复用并新增 `kernel/` 子目录；⑥ `THIRD_PARTY_NOTICES.md` 立即补入仓库，发行物内附许可随 M1 打包脚本落地。
> 前置结论：P2 的本质是让本工具从「Clash Verge 的监控/守护层」升级为「自带内核托管的代理工具」，统计与守护层几乎全复用，新增的是**内核生命周期管理 + 配置生成 + 自有订阅库**三块。

---

## 1. 目标与产品形态

**目标**：用户不安装/不运行 Clash Verge GUI，只常驻本工具的 `.app`（或 CLI `run`），即可完成代理 + 流量统计 + 自动守护全流程。

两种形态可选：

| 方案 | 说明 | 优点 | 缺点 |
| --- | --- | --- | --- |
| A. 同仓库双模式（推荐） | 现有「依附模式」保留，新增 `proxy.mode = "managed"`（托管内核）配置 | 向后兼容、统计层零改动、老用户无感 | 配置与代码路径出现双分支，测试面翻倍 |
| B. 新仓库/新产品 | fork 出独立产品，监控能力内嵌 | 定位清晰、不受历史包袱约束 | 统计/守护/订阅代码要整体搬迁，长期双仓维护 |

推荐 A：`mode = "attached"`（现状）与 `mode = "managed"` 并存，`doctor` 增加模式自检。

## 2. 架构方案（新增部分）

```
┌─ 本工具进程 ─────────────────────────────┐
│ collector / analytics / guard / profiles │  ← 全部复用，仅 ensure/stop 目标改变
│  ├─ kernel.py（新增）：内核生命周期管理     │
│  ├─ config_gen.py（新增）：生成内核配置    │
│  └─ subscriptions（改造）：自有订阅库      │
└──────────────┬───────────────────────────┘
               │ localhost 控制接口（secret + 127.0.0.1）
        ┌──────▼──────┐
        │ mihomo 内核  │  ← 独立子进程，非链接、非内嵌
        └─────────────┘
```

关键设计：**内核是独立子进程，通过 localhost REST API 驱动**（与现状访问 Clash Verge 完全同构），这是合规与工程两方面的最优解（见 §4）。

### 2.1 `kernel.py` — 内核生命周期管理（新增）

- 启动：`subprocess.Popen(mihomo, -d <数据目录>/kernel/, -f config.yaml)`，`start_new_session=True`；
- 健康检查：轮询 `/version`（复用 `clash_api.py`）；
- 崩溃重启：监测进程退出 → 指数退避重启 → 连续失败发提醒（复用 `AlertCenter`）；
- 退出联动：`SIGTERM`/菜单栏「退出」时先停内核、再关系统代理（避免留下悬空的系统代理指向）；
- 内核日志：落 `kernel.log`（轮转，同 `app.log` 策略），日志中不得出现订阅 URL 与 secret；
- 复用 `collector.lock` 语义：managed 模式下新增 `kernel.lock` 防止双内核。

### 2.2 `config_gen.py` — 内核配置生成（新增）

生成的 `config.yaml` 固定模板 + 用户数据注入：

- `mixed-port`：独立端口段（如 7899），**避开 Clash Verge 默认 7897**，启动时检测端口占用；
- `external-controller`：随机回环端口 + 随机 `secret`（现状探测逻辑已支持读取 secret，改为生成时即知）；
- `find-process-mode: always`：应用识别依赖项，直接写进模板（依附模式下是运行时 PATCH，managed 模式可持久化）；
- `profile.store-selected: true`：节点选择持久化；
- 节点来源：**`proxy-providers` 直接指向订阅 URL**——mihomo 原生支持远程订阅拉取与解析，自己只生成 provider 定义与策略组骨架，**不重复造订阅解析轮子**（这是比预期省 1 周的关键决策）；
- 规则：内置一份保守默认规则集（直连国内 / 代理其余 / 广告拦截可选），首版不暴露规则编辑 UI。

### 2.3 订阅库改造（`profiles.py` → 双模式）

- attached 模式：现状不变（读写 Clash Verge `profiles.yaml`）；
- managed 模式：自有订阅库（SQLite 新表 `subscriptions`：uid / name / url_host / updated / extra…，**订阅 URL 明文只存 SQLite**，接口仍只回 `url_host`）；备份/恢复改为对该表与 provider 快照的备份；
- 自动更新调度复用：到期触发 `PUT /configs?force=true` 重载或调 provider 的 `PUT /providers/proxies/:name` 热更新，**无需退出/重启任何东西**（比依附模式的「退 GUI→写盘→重启 GUI」体验更好）；
- 迁移工具：`doctor --migrate-from-verge` 一键从 Clash Verge `profiles.yaml` 导入订阅 URL 列表（可选，M2）。

### 2.4 守护层适配（`guard.py` / `system_control.py`）

| 动作 | attached（现状） | managed（新增分支） |
| --- | --- | --- |
| ensure | 启动 Clash Verge app + 开系统代理 | 启动内核子进程 + 开系统代理 |
| stop | 提示在 Clash Verge 内操作 / 退 GUI | 停内核 + 关系统代理（语义更完整） |
| fix | 不变（同一控制接口） | 不变 |
| TUN | 只读识别 | **P2 不做**（见 §5 风险） |

### 2.5 内核获取与分发

| 方案 | 说明 | 评估 |
| --- | --- | --- |
| 按需下载（推荐） | 首次启用 managed 模式时从 mihomo Releases 下载 `darwin-<arch>.gz`，校验 sha256 后落 `<数据目录>/kernel/` | 安装包不膨胀（P1-1 瘦身成果保住）；需处理网络失败重试与版本固定 |
| 打包进 `.app` | 构建时拉取并嵌入 | +30~40 MB，违背瘦身方向；但离线可用 |
| 用户自带 | 手动指定内核路径 | 兜底选项，UI 提供路径输入 |

版本策略：锁定已知可用版本（记录在 `config.py` 常量），升级走提示 + 用户确认，不自动追新。

## 3. 统计层：零改动

`collector.py` / `storage.py` / `analytics.py` / 前端全部照旧——它们只依赖控制接口协议，与「谁在跑内核」无关。这是 P2 成本可控的根本原因。

## 4. 许可证与合规（已核实，2027-01 查证）

mihomo（MetaCubeX）当前为 **GPL-3.0**，且 README 明确附加条款：**非 MetaCubeX 关联的下游项目名称不得包含 "mihomo" 一词**（本工具名不含，无冲突）。

分发义务（只要 Release 附件或安装包包含内核二进制即触发 GPL §6）：

1. 发行物内附 GPL-3.0 全文（`licenses/GPL-3.0.txt`）；
2. 声明内核精确版本与构建 tag，并提供对应 revision 的上游源码链接（"指向 latest" 不算合规）；
3. 不得修改/再许可内核二进制、不得剥离其声明；
4. **保持"独立进程 + localhost 通信"的聚合方式**，不把内核代码链接/内嵌进本工具二进制——聚合（mere aggregation）是社区通行做法，但需注意这只是立场而非司法定论；
5. 若选择「按需下载」方案（运行时用户自行获取），发行物本身不含 GPL 二进制，义务显著减轻——这是推荐下载方案的另一个理由。

结论：合规可做，无阻断性障碍；建议仓库新增 `THIRD_PARTY_NOTICES.md` 无论选哪种分发方案。

## 5. 风险清单

| 风险 | 等级 | 缓解 |
| --- | --- | --- |
| 与 Clash Verge 共存冲突（端口、系统代理指向互相覆盖） | 高 | 独立端口段 + 启动时检测 7897 占用 + 文档明确二选一；不做双内核共存 |
| TUN 需要 root（LaunchDaemon / 安装系统服务，参考 Clash Verge service 模式） | 高 | **P2 不做 TUN**，仅系统代理模式；TUN 列入 P3 单独立项 |
| 内核崩溃 / 订阅全挂导致断网 | 中 | 崩溃自动重启 + 提醒；`stop` 动作同时清系统代理，保证用户可回退 |
| mihomo 配置模板随版本漂移 | 中 | 版本锁定 + 冒烟自检（启动后校验 `/configs` 关键字段）|
| 订阅 URL 明文入库 | 中 | 沿用现有隐私边界：日志/接口/前端仍只回 `url_host`；文档明示存储位置 |
| 双模式测试面翻倍 | 中 | CI 矩阵按模式分跑（managed 用假内核脚本即可，不必真内核）|

## 6. 分期路线与工作量（单人等效估算）

| 里程碑 | 内容 | 估算 |
| --- | --- | --- |
| M1 | `kernel.py` + `config_gen.py` + guard 双模式 + 按需下载器 + CLI `proxy mode managed` 冒烟 | 1.5~2 周 |
| M2 | 自有订阅库 + 备份/恢复 + 自动更新热重载 + Verge 迁移工具 + 看板 UI（模式切换/内核状态/订阅管理适配） | 1.5~2 周 |
| M3 | TUN（root 服务化，单独立项）+ 规则编辑 + Windows/Linux | 另行评估 |

M1 结束即可在本机日常自用验证；M2 结束才建议对外发 Release（触发 GPL 分发义务，见 §4）。

## 7. 需要拍板的决策点

1. 双模式（同仓库）还是新产品（新仓库）？→ 建议**双模式**；
2. 内核分发：按需下载还是打包进 `.app`？→ 建议**按需下载**（合规 + 包体双赢）；
3. 是否长期保留 attached 模式？→ 建议**保留**（Clash Verge 用户群仍在，且它是统计工具的本源）；
4. P2 是否包含 TUN？→ 建议**不包含**（root 服务化风险高，M3 再说）；
5. 端口与数据目录：独立端口段（7899+）+ 复用现有数据目录（新增 `kernel/` 子目录）？
6. GPL 合规文件（`THIRD_PARTY_NOTICES.md` + 发行物内附许可）由本次改动补齐还是随 M1 做？

确认以上决策点后，可按 §6 的 M1 拆出具体任务清单开工。
