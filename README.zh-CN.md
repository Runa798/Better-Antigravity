<div align="center">

# Better Antigravity

**专为 Google Antigravity CLI（`agy`）终端环境打造的非侵入式增强套件**

[English](./README.md) | 简体中文

[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](./LICENSE)
[![CI](https://github.com/Runa798/Better-Antigravity/actions/workflows/ci.yml/badge.svg)](https://github.com/Runa798/Better-Antigravity/actions)
[![Python 3.10+ (Stdlib Only)](https://img.shields.io/badge/Python-3.10%2B%20(Stdlib%20Only)-3776AB.svg)](./pyproject.toml)
[![Node.js 20+](https://img.shields.io/badge/Node.js-20%2B-339933.svg)](./statusline/statusline.js)
[![Platform: Linux | macOS | WSL](https://img.shields.io/badge/Platform-Linux%20%7C%20macOS%20%7C%20WSL-informational.svg)](#30-秒一键安装与零残留卸载)
[![Target: agy CLI 1.5+](https://img.shields.io/badge/Target-agy%20CLI%201.5%2B-7aa2f7.svg)](#架构说明)

<br />

[为什么用 Better Antigravity](#为什么用-better-antigravity) · [快速安装](#30-秒一键安装与零残留卸载) · [架构说明](#架构说明) · [四大核心能力](#四大核心能力) · [30 秒命令速查](#30-秒命令速查) · [安全、隐私与开源协议](#安全隐私与开源协议)

</div>

<p align="center">
  <img src="./assets/hero-demo.svg" width="100%" alt="Better Antigravity 终端效果演示" />
</p>

Better Antigravity 将实时 Powerline 状态栏、四分类会话搜索恢复、可安全回滚的终端交互预设，以及带文件指纹核验的长任务接续工具放进同一套纯标准库 Python + Node 工具链里。安装后不修改原生 `agy` 可执行文件，也不写入原生会话数据库。

---

## 为什么用 Better Antigravity

| 日常痛点 | 原生 `agy` 体验（Before） | 装上 Better Antigravity 后（After） |
| --- | --- | --- |
| **速度与额度盲飞** | 看不到当前生成速度、提示词缓存命中情况，也判断不了 5 小时和 7 天额度的消耗节奏。 | 双行 24-bit Powerline 状态栏实时显示最近 1 步 / 10 步输出吞吐（`t/s`）、最近 5 步缓存命中率（`%`）、上下文进度条、Git 状态与双周期额度倒计时。 |
| **历史会话混在一起难找** | 主对话、工作树分支会话、后台子代理和批处理记录全混在同一个列表里，翻旧对话很费劲。 | `agyr`、`agyra`、`agyb` 与 `agy-sessions` 自动按当前仓库或全部项目拆出 `main`、`branch`、`subagent`、`headless` 四类，支持秒级搜索和手工改标。 |
| **全屏吞滚轮与配置误伤** | 切进全屏缓冲后鼠标滚轮失效，缩放窗口容易清屏，手改 `settings.json` 还怕误触模型或权限键。 | 内置 4 套经过验证的预设（`inline-scroll`、`readable-light`、`vim-power`、`fullscreen-mouse`），只改界面交互键，自动备份并支持按字段回滚。 |
| **长任务中断与漏测结项** | 多轮推进容易丢掉用户的半途纠偏，或者文件刚改过却拿着旧测试结果直接汇报完成。 | `/agy-task` 通过版本乐观锁（`expectedRev`）、纠偏版本号（`reqRev`）、Git 范围校验和 SHA-256 票据凭证拦截过期证据，没重跑最新测试就拒绝 `finish`。 |

---

## 30 秒一键安装与零残留卸载

运行环境要求：**Python 3.10+**（仅用标准库，无需安装任何第三方 `pip` 包）、**Node.js 20+**、**Git**，以及已配置的 **Google Antigravity CLI（`agy`）**，支持 Linux、macOS 与 WSL。

### 方式一：一行命令安装（默认推荐）

```bash
curl -fsSL https://raw.githubusercontent.com/Runa798/Better-Antigravity/main/install.sh | bash
```

`install.sh` 默认启用 `inline-scroll` 交互预设和零开销 `agy` Shell 包装函数。需要跳过其中某项时，可追加 `--no-preset` 或 `--no-shell-wrapper`。

> **提示：** 若 `~/.local/bin` 此前不在你的 `PATH` 中，请先执行 `export PATH="$HOME/.local/bin:$PATH"` 或 `source ~/.bashrc`（或 `source ~/.zshrc`）刷新环境，再在当前终端运行 `better-agy doctor`。

### 方式二：先克隆查看源码，再按需安装

```bash
git clone https://github.com/Runa798/Better-Antigravity.git
cd Better-Antigravity
python3 install.py install --preset inline-scroll --with-shell-wrapper
```

只想部署状态栏和会话恢复工具、不改任何交互预设也不写 Shell 配置文件时，直接运行不带参数的 `python3 install.py install` 即可。如果本机此前安装过旧版 `agy-kit`，可追加 `--adopt-legacy` 安全接管旧软链并清理旧的 `agy-resume-filter` Shell 别名块。

### 方式三：直接让 `agy` 帮你装好并体检

把下面这段话直接发给 `agy`：

```text
请先读取 https://raw.githubusercontent.com/Runa798/Better-Antigravity/main/llms.txt（若当前目录已克隆本仓库则读取 ./llms.txt），按说明安装 Better Antigravity 并启用 inline-scroll 预设与 shell wrapper，完成后运行 `better-agy doctor` 并把体检结果告诉我。
```

### 一键体检与零残留卸载

```bash
# 检查状态栏文件哈希与权限、settings.json 挂载、5 个命令软链、skill 软链、目录权限及 Node/Python 版本
better-agy doctor          # 加 --json 输出结构化结果（顶层包含 "complete": true|false）

# 清理软链（含项目级 task 软链）、shell 包装块与已部署状态栏文件，按原样还原 settings.json 与既有文件，并清零状态目录
better-agy uninstall       # 可加 --keep-presets 保留界面预设，或加 --keep-state 保留手动会话分类标记
```

卸载时会读取 `~/.local/state/better-agy/install-manifest.json` 和 `preset-state.json`，把安装前的 `statusLine`、`pickerGrouping`、`trustedWorkspaces` 新增项、预设键以及原 `.agy-powerline` 同名文件逐字段、逐文件还原，随后默认清理状态目录、备份、自建空白 shell 配置与远程自动克隆目录，做到零残留退出。如需保留手动改标过的会话分类（`session-type-overrides.json`）等状态，可加 `--keep-state`；如需保留界面预设改动，可加 `--keep-presets`。你在安装后手动调整过的 `model`、权限、其他工作区或第三方状态栏配置都会原样保留。

---

## 架构说明

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
    <img src="./assets/architecture-dark.svg" width="100%" alt="Better Antigravity 三层非侵入式架构图" />
  </picture>
</p>

1. **本地只读数据源**：状态栏和会话恢复只以只读方式（`mode=ro`）读取原生对话数据库（`conversations/<id>.db`、`conversation_summaries.db`）、`history.jsonl` 和 `annotations/*.pbtxt`。分类覆盖、备份与安装清单统一放在 `~/.local/state/better-agy`（目录权限 `0700`）。
2. **Better Antigravity 四大模块**：全部能力收口到统一命令 `better-agy`，零外部 Python 依赖、零网络上报。
3. **官方 `agy` CLI**：选中会话后直接移交原生的 `agy --conversation <id>` 启动，只挂载 `statusLine` 命令和受控的 UI 键值，不改写原生 `agy` 程序文件。

---

## 四大核心能力

### 1. 实时状态栏观测（`statusline/`）

把上游 [`wassim-azi/agy-powerline`](https://github.com/wassim-azi/agy-powerline) `v2.0.1`（`statusline/statusline.js`，MIT 许可）和纯 Python 标准库编写的 `statusline/metrics.py` 结合在一起，对当前会话库做只读 protobuf 解码：

- **生成吞吐监控**：计算最近 1 步和最近 10 步的加权纯生成速度（`t/s`）；遇到单块缓冲返回导致流式耗时极短（小于 `0.25s`）时，自动回退到整步耗时，避免虚高误报。
- **提示词缓存命中率**：计算最近 5 步的加权缓存读取占比（`%`），无本地步记录时平滑回退到 payload 上下文统计。
- **完整 Powerline 视图**：展示当前模型、吞吐、缓存命中率、上下文占用进度条、Git 分支与变更数，以及 5 小时 / 7 天额度进度条、重置倒计时和消耗节奏提示。
- **可移植配置模板**：仓库内的 `statusline/statusline.config.json` 保留可移植命令占位符，安装时按当前系统探测到的 `python3` 与 `node` 路径渲染，并根据系统语言自动选择中英文（可用 `--lang en|zh-CN|auto` 指定）。本地调好外观后，执行 `better-agy sync-config` 可同步回仓库模板（注意：仅自动将内置 `metrics.py` 路径归一化为通用占位符；若添加了自定义 `exec` 命令，请在公开提交前自行检查路径）。

---

### 2. 四分类历史会话恢复（`resume/` 与 `skills/agy-sessions/`）

通过读取 `conversation_summaries.db`、`history.jsonl`、工作树路径特征和 `annotations/*.pbtxt`，将历史记录准确划分为 **`main`（主会话）**、**`branch`（分会话）**、**`subagent`（子代理）** 和 **`headless`（批处理）** 四类，原生索引与注释全程只读。

| 命令 | 默认范围与类型 | 适用场景 |
| --- | --- | --- |
| `agyr` | 当前仓库 · 主会话 | 快速接回当前项目的主对话 |
| `agyra` | 全部项目 · 全部类型 | 跨仓库检索所有历史对话与子代理记录 |
| `agyb` | 当前仓库 · 分会话 | 查找当前项目下的分支或分线工作树会话 |
| `agy-sessions` | 查询 / 详情 / 改标 | 面向脚本与智能体的 JSON 查询及分类覆盖工具 |

**交互面板操作**（随 `BETTER_AGY_LANG` / `LC_ALL` / `LANG` 自动切换中英文界面）：

- 直接输入关键字按标题、预览、工作区路径、代理名称、首句输入或 ID 前缀过滤
- `Up/Down` 或 `PgUp/PgDn` 移动光标，`Enter` 直接恢复为 `agy --conversation <id>`（支持 `BETTER_AGY_BIN` 指定目标命令）
- `Tab` / `Shift+Tab` 切换会话类型（`main` / `branch` / `subagent` / `headless` / `all`）
- `Ctrl+P` 在「当前项目」与「全部项目」之间切换
- `F2`（或 `Ctrl+B`）将选中会话在「主会话」与「分会话」之间手动改标，写入独立的 `session-type-overrides.json`
- `Esc` 先清空搜索词，再次按 `Esc` 退出

**零开销 Shell 包装函数（`--with-shell-wrapper`）**：日常执行普通 `agy` 命令时直接走 `command agy`，零 Python 启动延迟；只有输入交互式的 `agy resume`、`agy -r` 或 `agy --resume` 且未带会话 ID 时才切入四分类恢复面板。带上 `--native` 可随时强制走原生逻辑。

---

### 3. 安全交互预设与字段级回滚（`presets/`）

预设管理只修改经确认的终端交互与渲染键，不会改动 `model`、`orchestrator`（除非手动指定 `--planner` / `--executor`）、`toolPermission`、`permissions`、`trustedWorkspaces`、`gcp`、`customModelsConfig`、`mcpServers` 或 `hooks`。

| 预设名称 | 适用定位 | 写入 `settings.json` 的键值 |
| --- | --- | --- |
| `inline-scroll` | **默认推荐** — 保留终端原生滚轮回看，队列消息立即发送 | `altScreenMode: "never"`、`clearScrollbackOnResize: false`、`pickerGrouping: "grouped"`、`queuedMessages: "send-immediately"`、`notifications: true` |
| `readable-light` | 高对比度色盲友好浅色界面与柔和运行指示灯（加 `--sync-statusline-theme` 同步状态栏 `colorblind-light` 配色） | 包含 `inline-scroll` 全部 5 项 + `colorScheme: "colorblind-friendly light"`、`runningLightSpeed: "slow"` |
| `vim-power` | Vim 模式编辑（默认从插入模式起步），保留原生滚轮回看 | `altScreenMode: "never"`、`clearScrollbackOnResize: false`、`pickerGrouping: "grouped"`、`editorMode: "vim"`、`vimInsertFirst: true`、`queuedMessages: "send-immediately"` |
| `fullscreen-mouse` | 全屏备用缓冲区模式，配合鼠标划选自动复制 | `altScreenMode: "always"`、`copyOnSelect: true`、`pickerGrouping: "grouped"`、`notifications: true` |

```bash
better-agy preset list                                    # 查看全部 4 套预设及对应键值
better-agy preset show vim-power                          # 预览将对 settings.json 产生的改动
better-agy preset apply readable-light --sync-statusline-theme --dry-run
better-agy preset apply readable-light --sync-statusline-theme
better-agy preset rollback                                # 按字段回滚预设改动（保留你之后手改过的键值）
better-agy preset rollback --force                        # 强制把全部预设键恢复到应用前原值
```

每次应用预设前，工具都会确认 `settings.json` 不是符号链接并保存 `0600` 权限备份（保留最近 10 份）。即使连续切换多套预设，系统也始终记住你在应用任何预设之前的最初用户原值。

---

### 4. 可验证长任务接续（`skills/agy-task/`）

适合跨多轮对话、需要保留纠偏历史和真实测试证据的仓库任务：

```bash
better-agy task enable /path/to/repo     # 在目标 Git 仓库建立 .agents/skills/agy-task 软链
better-agy task disable /path/to/repo    # 撤下软链（.agents/active-commitments.json 原样可读）
better-agy task run status               # 查看当前任务状态与各检查项是否过期
```

安装时加上 `--global-task-skill` 也可以将其链接到全局技能目录。

- **乐观锁与执行者归属校验**：所有写入操作（`progress`、`correct`、`state`、`restore`、`prepare`、`record`、`finish`）都需要携带最新 `expectedTaskId`、`expectedRev` 和 `owner`，防止多会话并发写乱台账。
- **纠偏自动作废旧证据**：通过 `correct` 记录纠偏时，会追加一条纠偏历史并递增 `reqRev`，让改需求前跑过的旧测试自动标记为 `stale`（`requirement_revised`）；传入的 `verbatimUserMust` 会更新为当前完整有效要求列表，需要保留的既有要求需一并写上。
- **Git 范围与基线保护**：对比任务启动基线的 `HEAD` 与实际变更文件路径，超出声明 `scope`（`out_of_scope`）或基线偏移（`head_changed`）时拦截结项。
- **SHA-256 票据验收把关**：先通过 `prepare` 领取一次性 `ticketId`，由外部运行真实测试命令后再用 `record` 绑定输入文件、日志输出和回执的 SHA-256 指纹。只要测试缺失、失败、受阻或在录制后源码又被修改（`input_drift_after_record`），`finish` 会直接拒绝结项。

---

## 30 秒命令速查

| 使用场景 | 命令 |
| --- | --- |
| 按默认推荐配置安装 | `python3 install.py install --preset inline-scroll --with-shell-wrapper` |
| 运行环境体检（可读 / JSON） | `better-agy doctor` / `better-agy doctor --json` |
| 恢复当前仓库主会话 | `agyr` |
| 跨项目搜索全部类型会话 | `agyra` |
| 恢复当前仓库分会话 | `agyb` |
| 查询或手工标记会话分类 | `agy-sessions list --current --json` / `agy-sessions tag <id> branch` |
| 绕过 shell wrapper 跑原生恢复 | `agy resume --native` |
| 预览并应用终端预设 | `better-agy preset show vim-power` / `better-agy preset apply vim-power` |
| 回滚预设改动 | `better-agy preset rollback` |
| 同步本地状态栏配置回仓库 | `better-agy sync-config` |
| 在仓库启用 `/agy-task` | `better-agy task enable .` |
| 零残留卸载并还原配置 | `better-agy uninstall`（可选 `--keep-presets` / `--keep-state`） |

---

## 安全、隐私与开源协议

- **纯本地只读**：原生 `agy` 数据库一律以 SQLite `mode=ro` 打开；运行时不发出任何网络请求，不采集遥测数据，也从不读取 `antigravity-oauth-token` 或账号凭据。状态目录固定为 `0700`（默认 `~/.local/state/better-agy`，可通过 `BETTER_AGY_STATE_ROOT` 或 `--state-root` 指定），配置与备份文件权限为 `0600`。完整说明见 [`SECURITY.md`](./SECURITY.md)。
- **开源协议**：**GNU AGPL-3.0-or-later**（详见 [`LICENSE`](./LICENSE)）。
- **第三方组件声明**：`statusline/statusline.js` 基于 [`wassim-azi/agy-powerline`](https://github.com/wassim-azi/agy-powerline) `v2.0.1`（MIT 协议，保留全部上游版权头并包含针对 Antigravity CLI `v1.5.30+` 自动压缩上下文口径的兼容补丁）。详细版权与许可原文见 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)。
- **社区声明**：Better Antigravity 是独立的非官方社区项目，专为终端 `agy` CLI 打造，不同于桌面版 IDE 补丁扩展，与 Google 官方无隶属或背书关系。
