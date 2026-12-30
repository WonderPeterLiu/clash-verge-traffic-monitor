"""macOS .app 启动入口：双击应用等同于执行 ``clash-traffic-monitor app``。"""
from __future__ import annotations

import sys

from clash_traffic_monitor.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["app", *sys.argv[1:]]))
