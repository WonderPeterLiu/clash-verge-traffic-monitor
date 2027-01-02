#!/usr/bin/env bash
# 重新打包 macOS 菜单栏应用（需要 .appenv 中已安装 PyInstaller 与 PyObjC）。
# 用法：PYTHON=.appenv/bin/python packaging/build_app.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-.appenv/bin/python}"
# 允许 PYTHON 传 PATH 上的命令名（如 CI 里的 PYTHON=python）或相对/绝对路径
if RESOLVED_PYTHON="$(command -v "${PYTHON}" 2>/dev/null)"; then
  PYTHON="${RESOLVED_PYTHON}"
elif [ ! -x "${PYTHON}" ]; then
  echo "找不到 Python 环境：${PYTHON}（先用 uv venv .appenv && uv pip install --python .appenv/bin/python PyYAML pyobjc-framework-Cocoa pyobjc-framework-WebKit pyinstaller）" >&2
  exit 1
fi

APP_NAME="Clash 流量监控"
VERSION="$("${PYTHON}" -c 'import re, pathlib; print(re.search(r"^__version__ = \"([^\"]+)\"", pathlib.Path("clash_traffic_monitor/config.py").read_text(), re.M).group(1))')"
ARCH="$(uname -m)"
APP="dist/${APP_NAME}.app"
ZIP="dist/${APP_NAME}-${VERSION}-macOS-${ARCH}.zip"
DMG="dist/${APP_NAME}-${VERSION}-macOS-${ARCH}.dmg"

if [ ! -f "clash_traffic_monitor/static/app.icns" ]; then
  echo "缺少图标文件，请先运行：python3 packaging/build_icons.py（需要 Pillow 与 numpy）" >&2
  exit 1
fi

"${PYTHON}" -m PyInstaller --noconfirm --clean packaging/menubar.spec

# BUNDLE 组装完成后，PyInstaller 会在 dist/ 下留下未打包的 onedir 目录，清理掉
rm -rf "dist/clash-traffic-monitor-app" "${ZIP}" "${DMG}"

# 去除 Frameworks 内动态库与扩展模块的本地符号表（约减 2MB）；可执行文件本身
# 尾部由 PyInstaller 追加了 PYZ 归档，绝不能 strip，否则会破坏归档。
find "${APP}/Contents/Frameworks" -type f \( -name "*.dylib" -o -name "*.so" \) -exec strip -x {} +

# 附第三方许可与声明（mihomo 为 GPL-3.0，见 THIRD_PARTY_NOTICES.md；安装包不含内核二进制）
RESOURCES="${APP}/Contents/Resources"
mkdir -p "${RESOURCES}/licenses"
cp THIRD_PARTY_NOTICES.md "${RESOURCES}/"
cp licenses/GPL-3.0.txt "${RESOURCES}/licenses/"
# 安全确认：发行物内不得包含托管内核二进制（内核按需下载，见 docs/P2-standalone-proxy-feasibility.md）
if find "${APP}" -type f -name "mihomo-*" | grep -q .; then
  echo "错误：发行物内检测到内核二进制（应按需下载而非打包）" >&2
  exit 1
fi

# ad-hoc 签名并校验
codesign --force --deep --sign - "${APP}"
codesign --verify --deep --strict --verbose=2 "${APP}"

# 用 ditto 打包 zip，保留符号链接、扩展属性与签名信息
ditto -c -k --sequesterRsrc --keepParent "${APP}" "${ZIP}"

# 生成 dmg 镜像，便于 macOS 用户直接挂载安装；镜像内附 /Applications 快捷方式
DMG_STAGE="dist/dmg-staging"
rm -rf "${DMG_STAGE}"
mkdir -p "${DMG_STAGE}"
ditto "${APP}" "${DMG_STAGE}/${APP_NAME}.app"
ln -s /Applications "${DMG_STAGE}/Applications"
# ULFO（LZFSE）比 UDZO 约小 1MB，macOS 10.11+ 原生支持（本应用最低要求 macOS 12）
hdiutil create -quiet -volname "${APP_NAME}" -srcfolder "${DMG_STAGE}" -ov -format ULFO "${DMG}"
rm -rf "${DMG_STAGE}"

echo "已生成应用：${APP}"
echo "已生成压缩包：${ZIP}"
echo "已生成镜像：${DMG}"
