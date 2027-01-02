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

以上为使用示例数据渲染的 GTK3 窗口。当前版本 **2.7.0** 累积包含 2.4.1 可靠性、2.5 交互与隐私、2.6 效率工具和 2.7 本地数据管理。代码按同一版本交付，无需逐级安装。右上角可多选、暂停记录、切换外观和打开设置；小屏幕可用「更多」菜单或快捷键。

## 功能特性

- **分类与搜索**：全部、文本、链接、图片、已固定、片段。按全文识别 SQL、JSON、路径、颜色及链接；本地识别不执行内容、不访问链接或探测普通路径。空格分词做 AND 匹配，可用 `app:firefox type:link 文档` 或 `type:sql events`，右下「更多」筛选近 24 小时、7 天、30 天。文本分类包含 SQL 等子类，`type:text` 精确匹配普通文本。来源仅限系统可识别的应用。
- **预览和编辑**：F2 查看内容、查找命中或缩放图片。可对副本进行 JSON 美化/压缩、去空行、逐行去重、修剪首尾空白和大小写转换。超 512 Ki 字符或超 64 Ki 字符单行按页只读显示；复制仍使用已存全文。采集前已截断的文字不能恢复。
- **常用片段**：Ctrl+S 指定名称、分组、备注、顺序，自动固定；片段页按分组、序号和时间排列。清空名称保存可解除片段身份，仍保留固定。
- **批量操作**：Ctrl+B 后点选或用方向键和空格标记，按选择顺序用换行合并文本，或确认后删除。每批最多 100 条，合并上限 10 MiB；图片可多选删除，不会把内部路径拼入正文。编辑副本及合并文本不主动插入历史。
- **文本 + 图片**：捕获文字、截图与图像；同类型重复内容更新来源和时间，保留固定状态和条目编号。
- **图片悬停预览**：鼠标停留在缩略图上自动弹出放大预览（最大 480×360、等比缩放不放大超过原图），快速扫过不打扰
- **全局呼出**：`Super+V` 呼出/隐藏面板；托盘右键「设置快捷键…」图形化改键，立即生效
- **实时搜索**：分类与搜索可叠加，长文本展示命中附近的片段；搜索和回贴面向实际存入的全文，而非预览。
- **粘贴保护**：X11 激活目标前及发送粘贴按键前复核剪贴板所有者，目标或所有者改变就取消。该检查不是原子操作。Wayland 无法指定目标，仅能在已收到新采集事件时取消未发出的请求；敏感场景使用仅复制。
- **固定与清理**：固定组可折叠，满容量时取消固定会将当前条目移至最近、淘汰更早的普通记录。面板仅在「全部」且无筛选时允许全局清空；更多菜单或快捷键先显示影响数量，需在 6 秒内点「确认清空」或按 `Ctrl+Shift+Enter`。按 Esc 取消。仅最近一笔单条/批量删除支持 10 秒内撤销，全局清空和自动淘汰不支持。
- **本地存储**：SQLite 和 PNG 文件没有额外加密。忽略列表及敏感标记不能识别所有秘密信息，请勿依赖它们保护所有密码。
- **轻量**：复用系统 GTK3 / PyGObject；列表仅创建视口附近的控件，缩略图按需加载。
- **系统托盘**：支持的桌面可通过托盘显示面板、设置快捷键、查看「关于」与退出；无托盘时仍可用命令行和桌面快捷键。

## 安装

### 方式一：deb 安装包（推荐）

适用于 Debian / Ubuntu / Linux Mint 等发行版。使用本地构建产物，或从 [Releases](../../releases) 获取已发布的版本。建议在升级前备份数据。以下命令在安装包所在目录执行：

```bash
sudo apt install ./clipv_2.7.0_all.deb
```

系统依赖（`python3 >= 3.9`、`python3-gi`、`gir1.2-gtk-3.0`、`python3-gi-cairo`、`python3-xlib`、`python3-nacl >= 1.5` 和 `python3-pil`）由 apt 自动解析安装。卸载：`sudo apt remove clipv`（配置与历史数据保留）。

**升级后**请从托盘退出旧进程，或运行 `clipv stop`；等待旧进程退出后再执行 `clipv`，并用 `clipv doctor` 核对。2.4.0 历史库首次打开时自动补充分类和片段字段，不需要删除历史或重绑热键。旧的公共图片目录只读保留，新的图片按数据库路径分开管理。不要将已升级的历史库直接交给旧进程继续使用。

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

之后按 `Super+V` 呼出面板。要改键，打开右上角设置 →「呼出快捷键」，或使用托盘菜单「设置快捷键…」，录入后点击「保存」。如果桌面不支持自动绑定，在系统快捷键中将组合键指向 `clipv toggle`。

## 快捷键

| 操作 | 默认快捷键 | 可配置 |
| :--- | :--- | :---: |
| 呼出/隐藏面板 | `Super+V` | ✅ |
| 选中搜索词 | `Ctrl+F` | — |
| 全部 / 文本 / 链接 / 图片 / 已固定 / 片段 | `Alt+1` 至 `Alt+6` | — |
| 设置中心 / 查看与编辑 | `Ctrl+,` / `F2` | — |
| 常用片段 / 批量模式 | `Ctrl+S` / `Ctrl+B` | — |
| 批量标记 / 合并复制 | `Space` / `Enter` | — |
| 撤销最近一笔删除（10 秒） | `Ctrl+Z` | — |
| 上一条 / 下一条 | `↑` / `↓` | — |
| 首条 / 末条 | `Home` / `End` | — |
| 向上 / 向下翻页 | `PageUp` / `PageDown` | — |
| 确认回贴 | `Enter` | — |
| 仅复制到剪贴板 | `Ctrl+Enter` | — |
| 关闭面板 | `Esc` | — |
| 固定/取消固定 | `Ctrl+P` | — |
| 删除当前条目（搜索词非空时只编辑搜索词） | `Delete` | — |
| 请求清空 / 确认 | `Ctrl+Shift+Delete` / `Ctrl+Shift+Enter` | — |

## 常用命令

| 命令 | 功能 |
| :--- | :--- |
| `clipv` / `clipv toggle` | 呼出/隐藏面板（守护进程未运行自动拉起） |
| `clipv list [-n N] [--query Q] [--category sql] [--days 7] [--json]` | 组合查询；不依赖守护进程，输出含历史原文，请勿写入公共日志 |
| `clipv settings` | 打开外观、采集、隐私、数据四页设置 |
| `clipv pause [分钟]` / `clipv resume` | 默认暂停 15 分钟，传 -1 持续暂停；重启后有效 |
| `clipv usage` | 本库条数、固定、片段、图片和字节用量 |
| `clipv backup FILE` / `clipv verify FILE` | 在终端输入口令，加密导出或完整校验 |
| `clipv restore FILE NEW_DB` | 只恢复到新库，原库不自动替换 |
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
| `storage.path` | 空（默认） | 历史库绝对路径。请先退出再切换；修改后重启，不自动搬移原数据 |
| `ui.theme` | `auto` | `auto` / `dark` / `light` |
| `ui.density` | `standard` | 标准 680×760，`compact` 紧凑 580×650 |
| `ui.width` / `ui.height` | `0` | 0 自适应或分别指定 360–1440 / 420–1600 |
| `ui.collapse_pinned` | `false` | 收起固定组，搜索时仍显示全部匹配 |
| `daemon.poll_interval_ms` | `100` | X11 防抖等待。无 privacy 段的旧配置中 350 按旧默认改为 100，其他值保留；必要时重新设定 350 |
| `privacy.pause_until` | `0` | 0 记录、-1 持续暂停，正值为截止时间（秒）；首选界面或 `clipv pause` |
| `privacy.skip_sensitive` | `false` | 启用后跳过部分疑似口令、密钥或验证码；不是完整的内容检测 |
| `history.retention_days` | `0` | 0 不过期；1–3650 天，固定记录与片段不淘汰 |
| `history.image_quota_mb` | `0` | 0 不限；按库内引用的 PNG 总 MiB 淘汰最旧的非固定图片，固定图片超限时仍保留 |

### 备份与恢复

在「设置 → 数据」选择加密备份、恢复到新库；也可在本地终端执行：

```bash
clipv backup "$HOME/clipv-history.clipvbak"
clipv verify "$HOME/clipv-history.clipvbak"
clipv restore "$HOME/clipv-history.clipvbak" "$HOME/clipv-restored.db"
```

口令在提示时输入（至少 8 个字符，建议使用独立长口令），不接受命令参数中的口令。备份包含历史、固定状态、片段信息及可校验的托管 PNG，不含应用配置或系统快捷键。采用 PyNaCl 的 Argon2id 和认证加密流。**加密的是导出文件，不是日常数据库。** 错误口令或损坏的备份不会替换原库。请选择本地、支持硬链接的目录，并使用全新文件名。上限为 4 GiB、10 万条、编码后单条 16 MiB；静态 PNG 单张最多 64 MiB 和 3200 万像素。图片丢失、损坏或不属于本库时会中止，不静默丢图。

旧库文本中的空字符（NUL）会原样备份及恢复。为防止系统剪贴板在空字符处截断，含此字符的记录不直接回贴或合并；按 `F2` 可确认复制或回贴将空字符显示为 `␀` 的副本，原记录不变。

恢复后继续使用旧库。要切换，先退出 ClipV，再运行 `clipv config set storage.path "$HOME/clipv-restored.db"` 并重新启动。恢复库沿用当前的条数和过期策略，启用前请检查设置。图片按数据库实际路径隔离，跨设备或跨目录迁移请使用完整备份，不单独搬移数据库文件。

## 平台支持

| 能力 | X11 | Wayland |
| :--- | :--- | :--- |
| 剪贴板监听 | ✅ 文本 + 图片（含来源应用/忽略列表） | ✅ 文本 + 图片，需 `wl-clipboard`（`wl-paste --watch`）且合成器支持 data-control；不可用时降级提示 |
| 全局热键 | ✅ 守护进程自主注册 | ⚠️ 需桌面环境绑定 `clipv toggle`；`clipv shortcut install` 可自动配置 GNOME 系与 Cinnamon |
| 自动粘贴 | ✅ 内置 XTest，无需外部工具 | ⚠️ 需 `ydotool` / `wtype` |
| 来源应用识别 | 按活动窗口估计 | 不可用，面板省略来源 |
| 忽略 / 敏感内容 | `ignore.apps` 估计来源、敏感标记、可选文本规则、暂停采集 | 敏感标记、可选文本规则、暂停采集；无法按应用过滤 |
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
