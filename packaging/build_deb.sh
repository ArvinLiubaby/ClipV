#!/usr/bin/env bash
# =============================================================================
# ClipV deb 打包脚本（v2：GTK3 系统 Python 包模式）
# -----------------------------------------------------------------------------
# 用法：  packaging/build_deb.sh
# 产物：  dist/clipv_<版本>_all.deb（仅代码与文档，依赖由系统安装）
#
# 设计说明：
#   * ClipV 只面向 Linux 桌面，GUI 栈直接使用发行版系统包
#     （GTK3 / PyGObject，Cinnamon/Mint/Ubuntu 默认预装），
#     deb 内只有纯 Python 源码（Architecture: all），无 venv、无 Qt。
#   * 对比：Qt 系（PySide6/PyQt6）自包含方案体积硬下限 20~30MB
#     （libQt6Core/Gui/Widgets + ICU 数据），GTK3 方案小两个数量级。
#   * 使用系统 Python、GTK3、python-xlib 与 python3-nacl / python3-pil（备份和图片校验）。
#   * 无需 root 构建：dpkg-deb --root-owner-group 将文件属主置为 root:root。
#   * 构建目录位于原生文件系统（/tmp）：若项目盘为 NTFS/exFAT（fuseblk），
#     chmod 会失效导致 deb 内文件权限异常；产物最后拷贝回 dist/。
# =============================================================================
set -euo pipefail
umask 022   # 统一文件权限为 644/755（避免构建环境 umask 002 带入 664/775）

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

PKG_NAME="clipv"
VERSION="$(sed -n 's/^version = *"\(.*\)"/\1/p' pyproject.toml | head -1)"
if [ -z "$VERSION" ]; then
    echo "错误：无法从 pyproject.toml 解析版本号" >&2
    exit 1
fi
ARCH="all"   # 纯 Python 源码包，与 CPU 架构无关
BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/clipv-deb.XXXXXXXX")"
trap 'rm -r -- "$BUILD_DIR"' EXIT
ROOT="$BUILD_DIR/root"
DIST_DIR="$PROJECT_DIR/dist"
DEB_FILE="$DIST_DIR/${PKG_NAME}_${VERSION}_${ARCH}.deb"

# ---- [1/5] 目录准备 ----------------------------------------------------------
echo "==> [1/5] 准备构建目录"
mkdir -p "$ROOT/usr/lib/python3/dist-packages/clipv" \
         "$ROOT/usr/bin" \
         "$ROOT/usr/share/applications" \
         "$ROOT/usr/share/icons/hicolor/scalable/apps" \
         "$ROOT/usr/share/doc/$PKG_NAME" "$ROOT/DEBIAN"
mkdir -p "$DIST_DIR"

# ---- [2/5] 安装 Python 包源码 -------------------------------------------------
echo "==> [2/5] 拷贝 Python 源码到 dist-packages"
install -m 644 "$PROJECT_DIR"/clipv/*.py "$ROOT/usr/lib/python3/dist-packages/clipv/"

# ---- [3/5] 入口、图标与桌面集成 ----------------------------------------------
echo "==> [3/5] 生成启动器、安装图标与桌面文件"
cat > "$ROOT/usr/bin/clipv" <<'WRAP'
#!/bin/sh
# ClipV 启动器：系统 Python 包模式（GTK3/PyGObject 由 apt 依赖提供）
exec /usr/bin/python3 -m clipv "$@"
WRAP
chmod 755 "$ROOT/usr/bin/clipv"

cat > "$ROOT/usr/share/applications/clipv.desktop" <<'DESK'
[Desktop Entry]
Type=Application
Name=ClipV 剪贴板历史
Comment=类似 Win+V 的剪贴板历史面板；点击或按 Super+V 呼出
Exec=/usr/bin/clipv
Icon=clipv
Terminal=false
StartupNotify=false
Categories=Utility;
Keywords=clipboard;history;paste;
DESK
chmod 644 "$ROOT/usr/share/applications/clipv.desktop"

# 品牌图标：安装到 hicolor 主题（托盘与应用菜单统一使用）
cp "$PROJECT_DIR/packaging/icons/clipv.svg" \
   "$ROOT/usr/share/icons/hicolor/scalable/apps/clipv.svg"
chmod 644 "$ROOT/usr/share/icons/hicolor/scalable/apps/clipv.svg"

# ---- [4/5] 文档 --------------------------------------------------------------
echo "==> [4/5] 生成文档（版权/许可/变更日志/README）"
cat > "$ROOT/usr/share/doc/$PKG_NAME/copyright" <<'COPY'
ClipV — Linux 剪贴板历史管理工具（类似 Windows Win+V）
Copyright (C) 2026 arvin

License: MIT

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
COPY
chmod 644 "$ROOT/usr/share/doc/$PKG_NAME/copyright"

cp "$PROJECT_DIR/README.md" "$ROOT/usr/share/doc/$PKG_NAME/README.md"
chmod 644 "$ROOT/usr/share/doc/$PKG_NAME/README.md"
cp "$PROJECT_DIR/LICENSE" "$ROOT/usr/share/doc/$PKG_NAME/LICENSE"
chmod 644 "$ROOT/usr/share/doc/$PKG_NAME/LICENSE"

{
    echo "$PKG_NAME ($VERSION) unstable; urgency=low"
    echo
    echo "  * 2.7.0：可选保留周期和图片容量、用量统计、加密备份与恢复到新库。"
    echo "  * 2.6.0：分组片段、内容分类、组合搜索、批量合并与文本转换。"
    echo "  * 2.5.0：紧凑布局、设置中心、隐私暂停、全文及图片预览、撤销。"
    echo "  * 2.4.1：保护搜索编辑和清空操作、自动粘贴及跨库图片，缩短采集延时。"
    echo "  * 2.4.0：原生明暗主题与分类筛选、视口渲染、长文本搜索和回贴防误触；"
    echo "    Wayland 文本与图片、GNOME 快捷键；加强配置、图片文件和 IPC 可靠性。"
    echo "  * 2.3.2：Logo 与角标同源风格——图标改为深蓝绿渐变底 + 顶部翠绿"
    echo "    微光 + 翠绿 V（保留 48 网格族几何/尺寸）；计数字段角标改为翠绿"
    echo "    柔光胶囊（圆点 + 计数，仿参考图状态药丸）。"
    echo "  * 2.3.1：底部提示栏按键帽化——快捷键改为圆角键帽徽章 + 操作名"
    echo "    组合（↑↓ 选择 / Enter 粘贴 / Ctrl+P 固定 / Del 删除 / Esc 关闭），"
    echo "    toast 反馈复用同一位置；深浅主题与 README 截图同步。"
    echo "  * 2.3.0：面板视觉焕新——深蓝绿渐变底 + 顶部翠绿微光、翠绿强调色"
    echo "    （搜索框焦点/选中行/固定星标/滚动条）、「已固定」组头翠绿竖条、"
    echo "    计数胶囊徽标、搜索高亮随主题色；悬停预览卡与浅色主题同步换新。"
    echo "  * 2.2.1：剪贴板管线异步化——X11 选区读取移出 GTK 主线程（独立 X"
    echo "    连接 + 超时 + INCR 分块），源应用挂起不再冻结守护进程；图片"
    echo "    编码/转码移入工作线程；image/png 原始字节直存免重编码。"
    echo "  * 2.2.0：性能与交互优化——搜索 90ms 防抖 + 行部件复用；列表懒加载"
    echo "    （SQL 侧全文匹配，仅取回预览）；缩略图后台解码 + LRU 缓存；面板"
    echo "    隐藏后 malloc_trim 归还空闲堆；新增 Home/End/PageUp/PageDown 导航、"
    echo "    Ctrl+Enter 仅复制、「已固定」组头；删除按钮悬停不再跳动；预览卡"
    echo "    跟随深浅主题；细滚动条样式。"
    echo "  * 2.1.2：图片缩略图悬停自动弹出放大预览（最大 480×360，"
    echo "    等比缩放、不放大超过原图；延迟 250ms 弹出，移开即隐藏）。"
    echo "  * 2.1.1：托盘菜单新增「关于 ClipV」（版本 / GitHub 仓库地址 /"
    echo "    MIT 许可，链接可在浏览器打开）；clipv about 同入口。"
    echo "  * 2.1.0：新增图片剪贴板支持（大缩略图预览）；系统托盘图标"
    echo "    （右键可设置快捷键、退出）；Enter 确认后自动粘贴（类似 Win+V）；"
    echo "    面板可视面积放大 1.5 倍、底部提示字号加大；修复呼出后键盘"
    echo "    导航可能失灵（WM 拒绝聚焦时由 X11 层强制切换输入焦点）。"
    echo "  * 2.0.0 GTK3 原生重构：以发行版 GTK3/PyGObject 替代自包含"
    echo "    PySide6 运行时，deb 体积由 56MB 降至 100KB 以内。"
    echo
    echo " -- arvin <arvin@localhost>  $(date -R)"
} | gzip -9 -n > "$ROOT/usr/share/doc/$PKG_NAME/changelog.Debian.gz"
chmod 644 "$ROOT/usr/share/doc/$PKG_NAME/changelog.Debian.gz"

# ---- [5/5] 元数据与打包 ------------------------------------------------------
echo "==> [5/5] 生成 DEBIAN 元数据并打包"
chmod -R go-w "$ROOT"
INSTALLED_KB="$(du -sk "$ROOT" | cut -f1)"
cat > "$ROOT/DEBIAN/control" <<CTRL
Package: $PKG_NAME
Version: $VERSION
Architecture: $ARCH
Maintainer: arvin <arvin@localhost>
Installed-Size: $INSTALLED_KB
Depends: python3 (>= 3.9), python3-gi, gir1.2-gtk-3.0, python3-gi-cairo, python3-xlib, python3-nacl (>= 1.5), python3-pil
Recommends: libnotify-bin
Suggests: wl-clipboard, wtype, ydotool
Section: utils
Priority: optional
Description: 类似 Windows Win+V 的 Linux 剪贴板历史工具（GTK3 原生）
 常驻后台记录剪贴板历史，Super+V 呼出搜索面板；
 X11 全功能（全局热键/来源应用/自动粘贴），Wayland 降级可用；
 GTK3 原生实现，直接使用系统 GUI 库，包体积极小。
CTRL
chmod 644 "$ROOT/DEBIAN/control"

cat > "$ROOT/DEBIAN/postinst" <<'POST'
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    # 预编译字节码（可选，加速日常启动；失败不影响功能）
    /usr/bin/python3 -m compileall -q /usr/lib/python3/dist-packages/clipv/ \
        >/dev/null 2>&1 || true
    # 刷新图标缓存（让品牌图标立即在托盘/菜单可见；失败不影响功能）
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
        gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor \
            >/dev/null 2>&1 || true
    fi
    if [ -n "${2:-}" ]; then
        echo "ClipV 已升级。请退出旧进程后重新启动（clipv stop；随后运行 clipv），无需重置设置或快捷键。"
    fi
    echo "ClipV 安装完成。可选操作："
    echo "  clipv doctor            # 环境与能力诊断"
    echo "  clipv autostart enable  # 登录自启动"
    echo "  clipv shortcut install  # 按需配置 Cinnamon / GNOME 的呼出快捷键"
    echo "Wayland 后台采集需安装 wl-clipboard，且合成器支持 data-control。"
    echo "之后按 Super+V 即可呼出剪贴板历史面板。"
fi
exit 0
POST
chmod 755 "$ROOT/DEBIAN/postinst"

cat > "$ROOT/DEBIAN/postrm" <<'POST'
#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    echo "ClipV 已卸载。若守护进程仍在运行：注销并重新登录即可结束。"
    echo "用户数据（历史与配置）保留在 ~/.local/share/clipv 与 ~/.config/clipv。"
fi
exit 0
POST
chmod 755 "$ROOT/DEBIAN/postrm"

dpkg-deb --build --root-owner-group -Zzstd "$ROOT" "$BUILD_DIR/clipv.deb" >/dev/null

# ---- 验证 --------------------------------------------------------------------
echo "==> 验证打包产物"
CHECK_DIR="$BUILD_DIR/check"
mkdir -p "$CHECK_DIR"
dpkg-deb -x "$BUILD_DIR/clipv.deb" "$CHECK_DIR"
C_SITE="$CHECK_DIR/usr/lib/python3/dist-packages"
echo "     入口 shebang: $(head -1 "$CHECK_DIR/usr/bin/clipv")"
# 避免 Python 优先从当前工作区导入源码，把缺失模块误判为通过。
(
    cd "$CHECK_DIR"
    export PYTHONPATH="$C_SITE" PYTHONNOUSERSITE=1
    /usr/bin/python3 -m clipv version
    /usr/bin/python3 - "$C_SITE" "$VERSION" <<'PY'
from pathlib import Path
import sys
import clipv, clipv.appearance, clipv.panel, clipv.clipboard, clipv.daemon, clipv.wlclip
import clipv.settings_dialog, clipv.detail_dialog, clipv.backup, clipv.backup_dialog
import nacl.bindings.crypto_secretstream, PIL.Image
assert Path(clipv.__file__).resolve().parents[1] == Path(sys.argv[1]).resolve()
assert clipv.__version__ == sys.argv[2], "打包版本与源码版本不一致"
print("     解包路径、版本和应用模块导入 OK")
PY
)
/usr/bin/python3 -c "
import xml.etree.ElementTree as ET
ET.parse('$CHECK_DIR/usr/share/icons/hicolor/scalable/apps/clipv.svg')
print('     品牌图标 SVG 解析 OK（hicolor/scalable/apps/clipv.svg）')" \
    || { echo "错误：图标文件缺失或不是有效 SVG" >&2; exit 1; }
install -m 644 "$BUILD_DIR/clipv.deb" "$DEB_FILE"

echo
echo "==> 完成：$DEB_FILE"
echo "    大小：$(du -h "$DEB_FILE" | cut -f1)（安装大小 $(du -sh "$ROOT" | cut -f1)）"
echo "    安装：sudo apt install ./$(basename "$DEB_FILE")"
