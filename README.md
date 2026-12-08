# Antigravity 指挥官

让 Antigravity 确认需求、协调业务决定并独立验收。轻量查询由指挥官完成，修改项目、递归检索、测试和构建交给 Codex。Claude Code 可作为可选引擎。

## 安装前提

首版验证平台为 macOS，需要 Antigravity CLI、Python 3.10 及以上版本，以及已完成认证的 Codex CLI。脚本依赖 Unix 的 `fcntl`，当前版本暂不支持 Windows。启用 Claude Code 时还需要已完成认证、支持 `--restricted` 的 Claude Code CLI。

### 全局安装

全局安装后，当前用户可在各个项目中使用插件。已下载仓库时，可在仓库根目录验证并安装。

```bash
agy plugin validate "$PWD" --json
agy plugin install "$PWD"
```

也可以从 GitHub 直接安装。

```bash
agy plugin install "https://github.com/mafirs/antigravity-commander"
```

### 按项目启用

将插件目录放到目标项目根目录的 `.agents/plugins/antigravity-commander/`，确保 `plugin.json` 直接位于该目录中。Antigravity 会自动发现插件，项目级安装只在当前项目中生效，无需全局安装。

完成任一方式后，在目标项目中打开新的 Antigravity 会话。启动提示会显示当前工作区、派单脚本和日志目录。

## 派发任务

按照 [六段派工单规约](skills/gpt-worker/SKILL.md) 编写任务。派工单保存在宿主的会话产物目录。宿主未提供该目录时，使用启动提示里的私有 `tasks/` 目录。第 0 段保留用户原话，执行范围和技术说明写在后续段。以下命令从仓库根目录运行自带的示例。

```bash
python3 skills/gpt-worker/scripts/dispatch.py \
  --cwd "$PWD" --mode read-only --title "核查插件清单" \
  --task-file examples/read-only-audit.md
```

工作区写入需获得用户授权，并将 `--mode` 改为 `workspace-write`。首单和续跑都会把工作目录、沙箱模式和审批策略明确传给 Codex。默认关闭 Codex 的实时搜索，即使本机配置开启也一样。加 `--search` 或设置 `COMMANDER_ENABLE_SEARCH=1` 可启用。

Claude Code 用 `--engine claude` 选择。只读仅提供文件查看与检索工具，工作区写入另提供编辑和写入工具。Claude Code 的工具权限不同于 Codex 的操作系统沙箱。需要跑终端命令、测试或使用 Codex 实时搜索时，选择 Codex。

派单时可重复使用 `--image <路径>` 附带多张截图。路径须指向可读的常规文件。Codex 直接附图，续跑时会检查当前 CLI 是否支持附图，旧版本会提示升级。Claude 将路径附在发给引擎的提示末尾，由 `Read` 查看工作目录内的截图。原始派工单保持原样。

```bash
python3 skills/gpt-worker/scripts/dispatch.py \
  --cwd "$PWD" --mode read-only --title "排查截图里的报错" \
  --task-file examples/read-only-audit.md \
  --image "$PWD/截图一.png" --image "$PWD/截图二.png"
```

`--extra-arg=选项` 只接受固定白名单。Codex 可传 `--strict-config`，Claude Code 可传 `--disable-slash-commands` 和 `--no-chrome`。沙箱、审批、工作目录和底层任意配置参数由调度器控制。

## 协作节奏

方向或方案还不明确时，先派只读单查代码、配置和约束。遇到业务分叉，按决定的依赖顺序每轮问 1～3 题，同时给出可行性依据、代价和推荐项。拍板后，用几行白话确认目标、路线、范围和明确不做的事。用户确认后，把共识写入派工单第 2 段再执行。梳理方案时，可按需使用 Antigravity 内置的 [`/grill-me` 命令](https://antigravity.google/docs/commands/grill-me/)。

- 轻量查询和只读排查沿用分级派单。明确小改预计涉及 1～3 个文件，且不涉及接口、数据结构、权限或并发，获得写入授权后直接派单修改并验收。
- 预计超过 3 个文件，或涉及接口、数据结构、权限、并发，或存在业务空白或分叉，按大改处理。先只读定位，按需分轮拍板，给出方案等用户确认，再按写入授权派单执行并验证。
- 默认不自动提交、推送或创建 PR，由用户决定是否执行这些操作。

## 业务分叉与续跑

若执行中发现任务外的业务选择或不可逆影响，执行者立即停止写入，另起一行以 `DECISION_NEEDED:` 报告事实和选项。调度器检测到标记后停止引擎进程，保留回执与 `status.json`，返回专用退出码 `42`。如果引擎只在最终回执里给出标记，调度器在读取回执后也返回 `42`。

遇到“删 A、保 B”时，执行者须先核实 B 对共享资源的实际读写情况。因权限或沙箱限制改由宿主接手时也须先查。确认 B 无依赖后才动手，发现冲突立即用业务分叉标记写明影响并交用户决定。

用户作出决定后，将新原话追加到第 0 段末尾，原有字符和空行一并保留，再更新其他段的执行要求。用日志里的实际 ID 替换下方参数。引擎、日志目录和工作目录沿用首单。

```bash
python3 skills/gpt-worker/scripts/dispatch.py \
  --cwd "$PWD" --mode read-only --title "补查插件说明" \
  --resume "替换为原会话ID" --task-file examples/read-only-audit-resume.md
```

调度器用会话索引读取上次任务快照。索引不存在时，提供 `--previous-task-file` 指向可信的上次原始派工单。索引存在时，即使另传文件也会核对索引里的最新快照。同一会话的续跑按顺序执行。回执、检查命令的原始输出和相关文件变更由指挥官独立复核。

## 守卫与明确放行

守卫允许两步轻量读取、已识别的只读短命令或简单搜索。它会拦下直接修改项目文件、重型命令和超过两步的操作。派单命令和少量 Git 验收命令可以直接通过本插件守卫，仍走宿主正常审批。

### 单轮放行

内置口令为 `你自己改`、`你自己查`、`不要派单`、`handle it yourself` 和 `do not delegate`。可单独发送口令，也可在同一条消息开头用 `你自己改：请更新测试说明` 这样的形式明确授权，放行仅在本轮有效。中英文冒号均可，英文忽略大小写。通过 `COMMANDER_EXEMPT_PHRASES` 增加口令，用英文分号或换行分隔。

### 会话级关闭和恢复派单

- 关闭派单并进入直连模式。中文口令为 `不要用 codex`、`不要用codex`、`关闭派单`、`本会话不要派单`，英文口令为 `no codex`、`disable delegation`。通过 `COMMANDER_DISABLE_PHRASES` 添加口令。
- 恢复派单并退出直连模式。中文口令为 `恢复派单`、`开启派单`，英文口令为 `resume delegation`、`enable delegation`。通过 `COMMANDER_RESUME_PHRASES` 添加口令。

自定义口令用英文分号或换行分隔，两组口令重名时按恢复派单处理。消息去除首尾空白、忽略英文大小写并将内部连续空格合并后，须与整条口令一致，可带一个末尾的 `。`、`！` 或 `!`。也可将口令放在消息开头，紧跟 `：`、`:` 或换行再写任务，例如 `不要用 codex：帮我修代码`。`请解释为什么不要用 codex` 等普通提问不会切换模式。

直连模式在同一会话的后续轮次持续生效，指挥官直接使用自身工具，操作仍走 Antigravity 的正常审批。发送恢复口令后当轮即恢复拦截，新会话默认启用分级派单守卫。

## 日志与权限

- 首屏显示标题、引擎、模式、工作目录、续跑会话 ID（如有）、运行目录、回执路径及派工单正文前 35 行。`--quiet-task` 隐藏终端正文预览。`terminal.log` 始终保留正文全文及中文动作明细，`events.jsonl` 保留原始引擎输出。
- 派工单正文发送给所选引擎。执行前先确认正文和执行者能读取的内容适合交给该引擎。调度器同时在本机保留任务原文、引擎事件、终端日志和回执，这些文件可能含工作区路径或业务数据。
- 默认数据目录依次取 `PLUGIN_DATA`、`COMMANDER_DATA_DIR` 或 `~/.local/state/antigravity-commander`。守卫状态在 `.guard/`，日志在 `runs/`，无会话产物目录时派工单写到 `tasks/`。可用 `--log-dir` 指定私有日志目录。已有目标目录需由当前用户拥有，权限为 `0700`。
- 每次运行生成带微秒时间戳与随机后缀的独立目录，目录权限为 `0700`。其中的 `task.md`、`events.jsonl`、`terminal.log`、`report.md` 和 `status.json` 权限为 `0600`。即使执行引擎用 `read-only`，外层调度器也会写入这些本地文件。
- 守卫用于分配工作和保护主模型额度。Antigravity 将同一事件上的多个钩子合并并按顺序执行。钩子异常或超时时，宿主会继续执行正常审批流程，本守卫默认放行。操作权限还取决于宿主设置、执行引擎和本机策略。

## 本地验证

```bash
python3 -m unittest discover -s tests -v
agy plugin validate "$PWD" --json
```

单测使用内置标准库和模拟引擎，无需引擎账户。插件按 [Apache-2.0](LICENSE) 发布。
