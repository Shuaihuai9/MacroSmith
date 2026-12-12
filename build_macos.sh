#!/usr/bin/env bash
# MacroSmith — macOS 构建（Nuitka standalone + .app 包）
#
# 用法：在一台装了 Xcode Command Line Tools 的 Mac 上，项目根目录执行
#     bash build_macos.sh
# 产物：dist/MacroSmith.app
#
# 工具链（与 Windows 端同一套组合，别盲目升级）：
#   nuitka==4.2.1   PySide6 6.8.x   Python 3.13
#   macOS 端额外需要 pyobjc（pynput 在 darwin 上的依赖）
#
# 与 build_nuitka.bat 的差异
# --------------------------
# * 没有 exe，产物是 .app 包；版本号从 ui/main_window.py 的 APP_VERSION 读，
#   避免在 Windows 那 4 处之外再硬编码一个第 5 处；
# * 没有 --windows-uac-admin：macOS 的「权限」是辅助功能授权，由程序自己引导
#   （见 core/platform/macos/permissions.py），不需要提权重启；
# * 多了一步 ad-hoc 签名。macOS 按签名识别「同一个程序」，不签名的话
#   辅助功能授权每次重建都会失效。
set -euo pipefail

cd "$(dirname "$0")"

APP_NAME="MacroSmith"
BUILD_DIR="build_nuitka"
DIST_DIR="dist"
BUNDLE_ID="com.shuaihuai9.macrosmith"

# ---------------------------------------------------------------- 0. 版本号
# 唯一来源是 ui/main_window.py 的 APP_VERSION（见 PROJECT_BIBLE 版本号规则）
VERSION="$(sed -n 's/^APP_VERSION = "\(.*\)"$/\1/p' ui/main_window.py | head -1)"
if [ -z "${VERSION}" ]; then
  echo "[ERROR] 无法从 ui/main_window.py 读取 APP_VERSION"
  exit 1
fi
echo "[0/6] 版本：${VERSION}"

# ------------------------------------------------- 1. 解释器与依赖自检
PY="${PYTHON:-python3}"
if ! ${PY} -c "import nuitka, PySide6" >/dev/null 2>&1; then
  echo "[ERROR] ${PY} 缺少 nuitka 或 PySide6。请安装："
  echo "    ${PY} -m pip install 'nuitka==4.2.1' 'PySide6==6.8.3'"
  exit 1
fi
if ! ${PY} -c "import objc, Quartz, AppKit" >/dev/null 2>&1; then
  echo "[ERROR] 缺少 pyobjc（pynput 在 macOS 上的依赖）。请安装："
  echo "    ${PY} -m pip install pyobjc-framework-Quartz \\"
  echo "        pyobjc-framework-ApplicationServices pyobjc-framework-Cocoa"
  exit 1
fi
echo "[1/6] 解释器：$(${PY} -c 'import sys; print(sys.executable)')"
${PY} -m nuitka --version | head -3

if [ ! -f "main.py" ]; then
  echo "[ERROR] 当前目录没有 main.py，请在项目根目录执行"
  exit 1
fi
if [ ! -f "assets/icon.png" ]; then
  echo "[ERROR] 缺少 assets/icon.png（生成 .icns 需要它）"
  exit 1
fi

# ------------------------------------------------------- 2. 图标 → .icns
ICNS="assets/icon.icns"
if [ ! -f "${ICNS}" ]; then
  echo "[2/6] 由 assets/icon.png 生成 ${ICNS} ..."
  WORK="$(mktemp -d)"
  ICONSET="${WORK}/icon.iconset"
  mkdir -p "${ICONSET}"
  for size in 16 32 128 256 512; do
    sips -z "${size}" "${size}" assets/icon.png \
      --out "${ICONSET}/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    sips -z "${double}" "${double}" assets/icon.png \
      --out "${ICONSET}/icon_${size}x${size}@2x.png" >/dev/null
  done
  iconutil -c icns "${ICONSET}" -o "${ICNS}"
  rm -rf "${WORK}"
else
  echo "[2/6] 复用已存在的 ${ICNS}"
fi

# --------------------------------------------------------------- 3. 构建
echo "[3/6] 开始构建（首次 10-20 分钟，别关窗口）..."
${PY} -m nuitka \
  --standalone \
  --enable-plugin=pyside6 \
  --macos-create-app-bundle \
  --macos-app-name="${APP_NAME}" \
  --macos-app-icon="${ICNS}" \
  --macos-app-mode=gui \
  --include-package=pynput \
  --include-package=objc \
  --include-package=Quartz \
  --include-package=AppKit \
  --include-package=Foundation \
  --include-package=CoreFoundation \
  --include-data-files=assets/icon.png=assets/icon.png \
  --include-data-files=assets/icon.ico=assets/icon.ico \
  --assume-yes-for-downloads \
  --remove-output \
  --output-dir="${BUILD_DIR}" \
  --output-filename="${APP_NAME}" \
  main.py

# 说明：Windows 端的 --file-version / --product-version / --company-name
# 等选项是 win32 资源专用的，macOS 上不写；版本号等元数据统一在第 4 步
# 用 PlistBuddy 写进 Info.plist，避免出现两套来源。

APP_SRC="$(find "${BUILD_DIR}" -maxdepth 2 -name '*.app' -type d | head -1)"
if [ -z "${APP_SRC}" ]; then
  echo "[ERROR] 没找到 .app 产物，检查上面的 Nuitka 输出"
  exit 1
fi

# ------------------------------------------- 4. 落到 dist/ 并补 Info.plist
mkdir -p "${DIST_DIR}"
DEST="${DIST_DIR}/${APP_NAME}.app"
rm -rf "${DEST}"
# 用 ditto 而不是 cp -R：它按 macOS 的方式复制 .app（保留符号链接与元数据）
ditto "${APP_SRC}" "${DEST}"
PLIST="${DEST}/Contents/Info.plist"

plist_set() {
  # 存在就改，不存在就加（PlistBuddy 对两种情况的命令不一样）
  /usr/libexec/PlistBuddy -c "Set :$1 $2" "${PLIST}" >/dev/null 2>&1 \
    || /usr/libexec/PlistBuddy -c "Add :$1 $2" "${PLIST}" >/dev/null 2>&1 \
    || echo "  [warn] 写入 $1 失败（可忽略）"
}

echo "[4/6] 补 Info.plist ..."
plist_set "CFBundleIdentifier" "string ${BUNDLE_ID}"
plist_set "CFBundleName" "string ${APP_NAME}"
plist_set "CFBundleDisplayName" "string ${APP_NAME}"
plist_set "CFBundleShortVersionString" "string ${VERSION}"
plist_set "CFBundleVersion" "string ${VERSION}"
plist_set "NSHighResolutionCapable" "bool true"
plist_set "LSMinimumSystemVersion" "string 11.0"
plist_set "NSHumanReadableCopyright" "string Copyright Shuaihuai9"

# 辅助功能授权的 TCC 记录绑定「Bundle ID + 签名」。用 Developer ID 签名时
# 重建后授权仍然有效；只用 ad-hoc 签名的话，每次重建都要重新勾一次。
echo "      签名 ..."
if [ -n "${SIGN_IDENTITY:-}" ]; then
  codesign --force --deep --options runtime \
    --sign "${SIGN_IDENTITY}" "${DEST}"
  echo "      已用 ${SIGN_IDENTITY} 签名"
else
  codesign --force --deep --sign - "${DEST}"
  echo "      已用 ad-hoc 签名（重建后需重新授权辅助功能）"
fi

# ------------------------------------------------------------ 5. 打 DMG
# 标准「拖进应用程序」布局：一个 .app + 一个 Applications 快捷方式。
# UDZO = 压缩只读镜像，体积最小，双击即挂载，不需要额外工具。
DMG="${DIST_DIR}/${APP_NAME}-${VERSION}-macOS.dmg"
STAGE_ROOT="$(mktemp -d)"
STAGE="${STAGE_ROOT}/dmg"
mkdir -p "${STAGE}"
ditto "${DEST}" "${STAGE}/${APP_NAME}.app"
ln -s /Applications "${STAGE}/Applications"
rm -f "${DMG}"
echo "[5/6] 生成 DMG（可能压缩 1-2 分钟）..."
hdiutil create \
  -volname "${APP_NAME}" \
  -srcfolder "${STAGE}" \
  -format UDZO \
  -ov "${DMG}" >/dev/null
rm -rf "${STAGE_ROOT}"

# --------------------------------------------------------------- 6. 自检
echo "[6/6] 自检 ..."
BIN="${DEST}/Contents/MacOS/${APP_NAME}"
if [ ! -x "${BIN}" ]; then
  BIN="$(find "${DEST}/Contents/MacOS" -maxdepth 1 -type f -perm -111 | head -1)"
fi
if [ -n "${BIN}" ] && [ -x "${BIN}" ]; then
  # --check 会建一个窗口跑 36 项自检；失败只提示，不判构建失败
  "${BIN}" --check | tail -5 || true
else
  echo "  [warn] 没找到可执行文件，跳过 --check"
fi

echo
echo "[OK] 安装包：$(pwd)/${DMG}"
echo "     应用本体：$(pwd)/${DEST}"
echo "     拿到别的 Mac 上：双击 DMG → 把 ${APP_NAME} 拖进「应用程序」→ 首次运行按提示授权"
echo "     首次启动会提示授予「辅助功能」权限（见 core/platform/macos/permissions.py）"
