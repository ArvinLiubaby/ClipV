#!/usr/bin/env bash
# ClipV 开发模式安装：检查系统 GTK 依赖，源码直接运行，生成 ~/.local/bin/clipv 入口。
#
# ClipV 现在是"系统 Python 包"架构：GUI 栈（GTK3/PyGObject）使用发行版系统包，
# 无 venv、无 pip 安装、无 PySide6/Qt 依赖。生产分发请用 packaging/build_deb.sh。
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
# 与 deb 入口保持一致；桌面依赖通常不在用户的虚拟环境中。
PYTHON="${CLIPV_PYTHON:-/usr/bin/python3}"
if ! "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    echo "需要 Python 3.9+，可用 CLIPV_PYTHON 指定解释器绝对路径。" >&2
    exit 1
fi

echo "==> ClipV 安装脚本（开发模式）"
echo "    项目目录：$PROJECT_DIR"

# 1) 检查系统依赖（Debian/Ubuntu 包名）
MISSING=()
check_pkg() {
    local mod="$1" pkg="$2"
    if ! "$PYTHON" -c "import $mod" >/dev/null 2>&1; then
        MISSING+=("$pkg")
    fi
}
"$PYTHON" -c "import gi; gi.require_version('Gtk', '3.0'); from gi.repository import Gtk" \
    >/dev/null 2>&1 || MISSING+=("python3-gi gir1.2-gtk-3.0")
check_pkg "cairo" "python3-gi-cairo"
check_pkg "Xlib" "python3-xlib"
check_pkg "nacl.bindings.crypto_secretstream" "python3-nacl"
check_pkg "PIL.Image" "python3-pil"

if [ ${#MISSING[@]} -gt 0 ]; then
    echo "错误：缺少系统依赖，请先安装：" >&2
    echo "    sudo apt install ${MISSING[*]}" >&2
    exit 1
fi
echo "==> 系统依赖检查通过（GTK3 / PyGObject / python-xlib / PyNaCl / Pillow）"

# 2) 生成可执行入口：包装脚本直接调系统 python3（开发模式，源码即运行）
mkdir -p "$BIN_DIR"
if [ -L "$BIN_DIR/clipv" ] || { [ -e "$BIN_DIR/clipv" ] && ! grep -q "ClipV 开发模式启动器" "$BIN_DIR/clipv" 2>/dev/null; }; then
    echo "警告：$BIN_DIR/clipv 已存在且不是本项目的入口，跳过创建" >&2
else
    {
        printf '%s\n' '#!/usr/bin/env bash' '# ClipV 开发模式启动器'
        printf 'exec env PYTHONPATH=%q"${PYTHONPATH:+:$PYTHONPATH}" %q -m clipv "$@"\n' "$PROJECT_DIR" "$PYTHON"
    } > "$BIN_DIR/clipv"
    chmod +x "$BIN_DIR/clipv"
    echo "==> 已创建入口：$BIN_DIR/clipv"
fi
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) echo "提示：请把 $BIN_DIR 加入 PATH：export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac

echo
echo "==> 安装完成，后续步骤："
echo "    clipv doctor              # 环境诊断"
echo "    clipv shortcut install    # 绑定全局快捷键（如已被占用会提示）"
echo "    clipv autostart enable    # 登录自启动"
echo "    clipv                     # 呼出面板"
echo
echo "生成 deb：bash packaging/build_deb.sh；只安装该命令输出的对应版本。"
