<p align="center">
  <img src="docs/logo.png" width="120" alt="ClipV logo">
</p>

<h1 align="center">ClipV</h1>

<p align="center">
  Linux 桌面剪贴板历史管理器 —— 类 Windows <code>Win+V</code> 体验
</p>

<p align="center">
  <img src="https://img.shields.io/badge/platform-Linux-blue" alt="Platform">
  <img src="https://img.shields.io/badge/python-3.9%2B-blue" alt="Python">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="License">
</p>

按 `Super+V` 打开 ClipV。直接输入关键词，按 `↑` / `↓` 选择，`Enter` 回贴，
`Ctrl+Enter` 只复制。历史和图片保存在本机，不需要账号或联网。

| 深色面板 | 浅色面板 |
| :---: | :---: |
| ![深色面板](docs/screenshots/panel.png) | ![浅色面板](docs/screenshots/panel-light.png) |

| 图片悬停预览 | 快捷键设置 |
| :---: | :---: |
| ![悬停预览](docs/screenshots/hover-preview.png) | ![快捷键](docs/screenshots/hotkey-dialog.png) |

以上为使用示例数据渲染的 GTK3 窗口。右上角可设置呼出快捷键、切换外观或关闭面板。

## 功能特性

- **分类筛选**：全部、文本、链接、图片、已固定。单条 HTTP(S) 地址归入链接，存储与回贴仍是纯文本；不会访问链接。
- **文本 + 图片**：捕获文字、截图与图像；同类型重复内容更新来源和时间，保留固定状态和条目编号。
- **图片悬停预览**：鼠标停留在缩略图上自动弹出放大预览（最大 480×360、等比缩放不放大超过原图），快速扫过不打扰
- **全局呼出**：`Super+V` 呼出/隐藏面板；托盘右键「设置快捷键…」图形化改键，立即生效
- **实时搜索**：分类与搜索可叠加，长文本展示命中附近的片段；搜索和回贴面向实际存入的全文，而非预览。
- **粘贴保护**：X11 在粘贴前复核目标窗口；目标改变时仅复制。Wayland 无法指定目标，焦点由桌面管理。
- **固定与清理**：固定条目不受容量限制。底部清空按钮或快捷键需在 2.5 秒内用同一方式再次确认，范围是全部非固定记录，不限于当前筛选。
- **本地存储**：SQLite 和 PNG 文件没有额外加密。忽略列表及敏感标记不能识别所有秘密信息，请勿依赖它们保护所有密码。
- **轻量**：复用系统 GTK3 / PyGObject；列表仅创建视口附近的控件，缩略图按需加载。
- **系统托盘**：支持的桌面可通过托盘显示面板、设置快捷键、查看「关于」与退出；无托盘时仍可用命令行和桌面快捷键。

## 安装

### 方式一：deb 安装包（推荐）

适用于 Debian / Ubuntu / Linux Mint 等发行版。从 [Releases](../../releases) 下载
`clipv_<版本>_all.deb`，然后：

```bash
sudo apt install ./clipv_2.4.0_all.deb    # 在 deb 所在目录执行；文件名随版本变化
```

系统依赖（`python3`、`python3-gi`、`gir1.2-gtk-3.0`、`python3-gi-cairo`、`python3-xlib`）
由 apt 自动解析安装。卸载：`sudo apt remove clipv`（配置与历史数据保留）。

**升级后**请从托盘退出旧进程，或运行 `clipv stop`；再执行 `clipv`。无需迁移历史库、重设快捷键或清空历史。

Wayland 后台采集需安装 `wl-clipboard`（`sudo apt install wl-clipboard`），且合成器需支持 data-control。
自动粘贴可选 `ydotool` 或 `wtype`。若目标程序不响应，可用 `Ctrl+Enter` 后手动粘贴，
或运行 `clipv config set paste.auto_paste false`。

### 方式二：源码运行（开发）

```bash
git clone https://github.com/ArvinLiubaby/ClipV.git
cd ClipV
./install.sh          # 检查系统 GTK 依赖，生成 ~/.local/bin/clipv 入口
```

## 快速开始

```bash
clipv doctor              # 环境与能力诊断（会话类型、依赖、降级提示）
clipv shortcut install    # 按需绑定 Super+V；若已有其他自定义命令占用，请先改键
clipv autostart enable    # 登录后自动启动
clipv                     # 手动呼出面板
```

之后按 `Super+V` 呼出面板。要改键，点面板右上角的键盘图标，或使用托盘菜单「设置快捷键…」，录入后点击「保存」。如果桌面不支持自动绑定，在系统快捷键中将组合键指向 `clipv toggle`。

## 快捷键

| 操作 | 默认快捷键 | 可配置 |
| :--- | :--- | :---: |
| 呼出/隐藏面板 | `Super+V` | ✅ |
| 选中搜索词 | `Ctrl+F` | — |
| 全部 / 文本 / 链接 / 图片 / 已固定 | `Alt+1` 至 `Alt+5` | — |
| 上一条 / 下一条 | `↑` / `↓` | — |
| 首条 / 末条 | `Home` / `End` | — |
| 向上 / 向下翻页 | `PageUp` / `PageDown` | — |
| 确认回贴 | `Enter` | — |
| 仅复制到剪贴板 | `Ctrl+Enter` | — |
| 关闭面板 | `Esc` | — |
| 固定/取消固定 | `Ctrl+P` | — |
| 删除当前条目 | `Delete` | — |
| 清空非固定历史 | `Ctrl+Shift+Delete` | — |

## 常用命令

| 命令 | 功能 |
| :--- | :--- |
| `clipv` / `clipv toggle` | 呼出/隐藏面板（守护进程未运行自动拉起） |
| `clipv list [-n N] [--query Q] [--json]` | 列出历史记录（不依赖守护进程） |
| `clipv add [文本]` | 新增一条历史（无参数读 stdin），供脚本集成 |
| `clipv clear [--all]` | 清空非固定历史；`--all` 含固定条目（二次确认） |
| `clipv config show/set/get/reset` | 查看或修改配置 |
| `clipv shortcut install/remove/edit` | 绑定/解绑/图形化设置全局快捷键（Cinnamon、GNOME 系支持自动配置与还原） |
| `clipv about` | 打开关于对话框（版本 / 仓库地址 / 许可） |
| `clipv autostart enable/disable` | 登录自启动（XDG autostart） |
| `clipv daemon [--detached]` / `clipv stop` | 启动/停止守护进程 |
| `clipv doctor` | 环境与能力诊断 |
| `clipv version` | 版本信息 |

## 配置

配置文件：`~/.config/clipv/config.json`（`clipv config edit` 打开编辑）。

| 配置项 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `hotkey.toggle` | `Super+V` | 呼出热键（建议用图形化设置修改） |
| `history.max_items` | `100` | 非固定历史条数上限（1–10000） |
| `history.max_item_kb` | `512` | 单条文本的 KiB 上限，截断标记计入上限 |
| `paste.delay_ms` | `120` | 执行自动粘贴前的等待时长（毫秒） |
| `paste.auto_paste` | `true` | 选中后是否自动注入 `Ctrl+V` 粘贴 |
| `ignore.apps` | 常见密码管理器 | 忽略的应用（WM_CLASS，仅 X11） |
| `storage.path` | 空（默认） | 历史数据库路径，修改后需重启；图片目录独立，请勿用多个数据库共享同一图片目录 |
| `ui.theme` | `auto` | `auto` / `dark` / `light` |

## 平台支持

| 能力 | X11 | Wayland |
| :--- | :--- | :--- |
| 剪贴板监听 | ✅ 文本 + 图片（含来源应用/忽略列表） | ✅ 文本 + 图片，需 `wl-clipboard`（`wl-paste --watch`）且合成器支持 data-control；不可用时降级提示 |
| 全局热键 | ✅ 守护进程自主注册 | ⚠️ 需桌面环境绑定 `clipv toggle`；`clipv shortcut install` 可自动配置 GNOME 系与 Cinnamon |
| 自动粘贴 | ✅ 内置 XTest，无需外部工具 | ⚠️ 需 `ydotool` / `wtype` |
| 来源应用识别 | 按活动窗口估计 | 不可用，面板省略来源 |
| 忽略 / 敏感内容 | ✅ `ignore.apps` 按来源应用忽略 | ⚠️ 仅跳过 KDE 标记的敏感剪贴板（密码管理器提示） |
| 图片悬停预览 | 自绘预览卡 | 使用 GTK 原生图片提示，位置与延迟由桌面决定 |
| 面板精确定位 | ✅ 鼠标所在显示器居中 | ⚠️ 由合成器决定 |

`clipv doctor` 会报告当前会话的实际能力与降级建议。

## 从源码构建

```bash
packaging/build_deb.sh                              # 构建 deb → dist/clipv_<版本>_all.deb
/usr/bin/python3 -m unittest discover -s tests -v   # 使用安装了 GTK 的系统解释器
xvfb-run -a /usr/bin/python3 -m unittest discover -s tests  # 可选：隔离的 X11 显示（需 xvfb）
```

## 设计文档

架构组件、降级矩阵、目录结构与关键交互时序详见 [docs/design.md](docs/design.md)。

## 许可

本项目采用 [MIT License](LICENSE) 开源。

- 任意用途（含商业使用）、修改、分发、再许可与私人使用
- 唯一要求：在副本中保留版权声明与许可声明
