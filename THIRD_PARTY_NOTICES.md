# THIRD_PARTY_NOTICES

本仓库包含或依赖的第三方组件及相应许可信息。

## mihomo（Clash Meta 内核）

- **项目**：<https://github.com/MetaCubeX/mihomo>
- **许可**：**GNU General Public License v3.0（GPL-3.0）**，含上游附加条款。
- **锁定版本**：`v1.19.17`（发布于 2025-12-01）。
  - 精确源码（tag revision）：`a001b1b`，见
    <https://github.com/MetaCubeX/mihomo/releases/tag/v1.19.17>
  - 合规要求：对外发布时必须指向**精确 revision** 的源码，不得仅链接 `latest`。
- **分发方式**：
  - 本项目安装包（`.app` / DMG / zip）**不包含** mihomo 内核二进制；
  - 内核在用户启用托管代理模式（`proxy.mode = "managed"`）后**按需下载**，校验 sha256 后存放于用户数据目录 `kernel/bin/`；
  - 也支持用户通过 `proxy.kernel_path` 手动指定已存在的内核路径。
- **集成方式**：mihomo 以**独立子进程**运行（独立可执行文件，通过环境变量与配置文件传入参数），本项目与内核之间仅通过 **localhost 控制接口 REST API**（clash API 协议）通信，不进行静态或动态链接，构成 GPL 意义上的独立程序聚合。
- **下游命名**：本项目及发行物名称均**不含** "mihomo" 字样，符合 mihomo 仓库关于下游项目命名的附加条款。
- **升级策略**：内核版本随本项目版本常量锁定（见 `clash_traffic_monitor/config.py` 中托管模式相关常量，随 M1 落地）；升级内核版本时必须同步更新本文件的版本、revision 与源码链接。

## 许可义务（GPL-3.0 §6，仅当发行物包含内核二进制时触发）

1. 随发行物附完整 GPL-3.0 许可文本（M1 起，打包脚本会将 `licenses/GPL-3.0.txt` 写入发行物内）；
2. 提供获取对应**完整源码**的途径：指向上述精确 revision 的上游仓库，或随发行物提供；
3. 保持 mihomo 为独立进程，不与其链接、不合并为同一程序；
4. 修改版（如未来引入补丁内核）必须同样以 GPL-3.0 发布并标注修改。

## 其他

截至本文件编写时，除上述组件外，本项目运行时依赖均为 Python 标准库及 pip 依赖（其许可随各自包声明，见 `pyproject.toml` / 各包元数据），不涉及随发行物分发的第三方二进制。
