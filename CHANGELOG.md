# 更新日志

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
