#!/usr/bin/env python3
"""校验派工单、启动执行引擎，并实时保存机器证据。"""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from private_data import atomic_text, data_root, exclusive_lock, private_directory
from task_protocol import FENCE, read_task, user_quote


DECISION_EXIT = 42
DECISION_MARKER = re.compile(r"DECISION_NEEDED[:：](.*)")
DECISION_EMPTY = {
    "无", "暂无", "没有", "无风险", "无分叉", "无需决策", "无需用户决定", "不适用",
    "none", "n/a", "na", "null", "no decision needed", "not applicable",
}
TASK_PREVIEW_LINES = 35
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
SAFE_EXTRA_ARGS = {
    "codex": {"--strict-config"},
    "claude": {"--disable-slash-commands", "--no-chrome"},
}


def parse_args():
    parser = argparse.ArgumentParser(description="派发六段派工单并实时输出中文进度", allow_abbrev=False)
    parser.add_argument("--engine", choices=("codex", "claude"), default="codex", help="默认使用 Codex")
    parser.add_argument("--mode", choices=("read-only", "workspace-write"), default="read-only",
                        help="默认只读，工作区写入须经用户授权")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="执行工作目录")
    parser.add_argument("--title", default="未命名任务", help="终端显示的任务标题")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--task-file", type=Path, help="读取 UTF-8 派工单")
    source.add_argument("--prompt", help="直接提供派工单，传 - 则从标准输入读取")
    parser.add_argument("--resume", help="同一任务的原会话 ID")
    parser.add_argument("--previous-task-file", type=Path, help="续跑缺少索引时指定上轮派工单原件")
    parser.add_argument("--log-dir", type=Path, help="默认使用插件数据目录下的 runs")
    parser.add_argument("--quiet-task", action="store_true", help="终端不展示派工单正文，私有日志仍保留全文")
    parser.add_argument("--image", type=Path, action="append", default=[], help="附带可读图片，可重复传入")
    parser.add_argument("--model", help="指定模型")
    parser.add_argument("--search", action="store_true", help="开启 Codex 实时搜索")
    parser.add_argument("--extra-arg", action="append", default=[], help="仅接受列入白名单的引擎参数")
    args = parser.parse_args()

    for argument in args.extra_arg:
        if argument not in SAFE_EXTRA_ARGS[args.engine]:
            parser.error(f"拒绝透传引擎参数 {argument!r}，权限、审批和工作目录由调度器控制")
    if args.resume is not None and (args.resume == "last" or not SESSION_ID.fullmatch(args.resume)):
        parser.error("--resume 必须是明确的原会话 ID")
    if args.previous_task_file and not args.resume:
        parser.error("--previous-task-file 需要同时提供 --resume")
    if args.search and args.engine != "codex":
        parser.error("--search 仅支持 Codex")
    args.search = args.engine == "codex" and (args.search or os.environ.get("COMMANDER_ENABLE_SEARCH") == "1")
    args.cwd = args.cwd.expanduser().resolve()
    if not args.cwd.is_dir():
        parser.error(f"执行目录不存在：{args.cwd}")
    try:
        args.image = [readable_image(path) for path in args.image]
        if args.image and args.engine == "codex" and args.resume:
            require_resume_images()
        if args.engine == "claude" and any(not path.is_relative_to(args.cwd) for path in args.image):
            raise ValueError("Claude 的 Read 只能读取工作目录内的图片，请使用目录内的图片或选择 Codex")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        parser.error(str(error))
    args.log_dir = args.log_dir.expanduser().resolve() if args.log_dir else data_root() / "runs"
    return args


def readable_image(path):
    path = path.expanduser().resolve()
    try:
        if not path.is_file():
            raise ValueError(f"--image 必须指向存在的常规文件：{path}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as image:
            if not stat.S_ISREG(os.fstat(image.fileno()).st_mode):
                raise ValueError(f"--image 必须指向常规文件：{path}")
    except OSError as error:
        raise ValueError(f"无法读取 --image 文件 {path}：{error}") from error
    return path


def require_resume_images():
    help_result = subprocess.run(
        ["codex", "exec", "resume", "--help"], capture_output=True, text=True, timeout=5,
    )
    if help_result.returncode:
        raise ValueError("无法检查 codex exec resume 的图片支持，请检查本机 Codex CLI")
    if not re.search(r"(?m)^[ \t]*-i,[ \t]+--image\b", help_result.stdout):
        raise ValueError("当前 Codex CLI 的续跑不支持 --image，请升级 Codex 或在首单附带图片")


def engine_command(args, report):
    if args.engine == "codex":
        command = ["codex", "-a", "never"]
        command.extend(["--search"] if args.search else ["-c", 'web_search="disabled"'])
        command.extend(["exec", "-s", args.mode, "-C", str(args.cwd)])
        if args.resume:
            command.extend(["resume", args.resume])
        command.extend(["--json", "--skip-git-repo-check", "-o", str(report)])
    else:
        permissions = "plan" if args.mode == "read-only" else "acceptEdits"
        tools = "Read,Glob,Grep" if args.mode == "read-only" else "Read,Glob,Grep,Edit,Write"
        command = [
            "claude", "-p", "--output-format", "stream-json", "--verbose", "--safe-mode", "--restricted",
            "--strict-mcp-config", "--permission-prompts", "none", "--permission-mode", permissions,
            f"--tools={tools}",
        ]
        if args.resume:
            command.extend(["--resume", args.resume])
    if args.model:
        command.append(f"--model={args.model}")
    command.extend(args.extra_arg)
    if args.engine == "codex":
        for image in args.image:
            command.extend(["-i", str(image)])
        if args.image:
            command.append("--")
        command.append("-")
    return command


def load_task(args):
    if args.task_file:
        return read_task(args.task_file.expanduser())
    if args.prompt is None or args.prompt == "-":
        if args.prompt is None and sys.stdin.isatty():
            raise ValueError("请用 --task-file、--prompt 或标准输入提供派工单")
        return sys.stdin.buffer.read().decode("utf-8")
    return args.prompt


class SessionHistory:
    """同一会话的续跑串行执行，索引始终指向最近一次已启动的任务快照。"""

    def __init__(self, args, locks, quote):
        self.args = args
        self.locks = locks
        self.directory = private_directory(args.log_dir / ".sessions")
        self.session_id = args.resume
        self.index = self.lock(args.resume) if args.resume else None
        if args.resume:
            self.check_previous(quote)

    def lock(self, session_id):
        if not SESSION_ID.fullmatch(session_id):
            raise ValueError("引擎返回了无法保存的会话 ID")
        stem = self.directory / f"{self.args.engine}-{session_id}"
        self.locks.enter_context(exclusive_lock(stem.with_suffix(".lock")))
        return stem.with_suffix(".json")

    def check_previous(self, quote):
        previous_files = []
        if self.index.exists():
            previous = json.loads(self.index.read_text(encoding="utf-8"))
            if previous["cwd"] != str(self.args.cwd):
                raise ValueError("续跑工作目录与原会话不一致")
            previous_files.append(self.args.log_dir / previous["run"] / "task.md")
        if self.args.previous_task_file:
            previous_files.append(self.args.previous_task_file.expanduser())
        if not previous_files:
            raise ValueError("找不到上次派工单，请沿用原日志目录或明确传入 --previous-task-file")
        for path in previous_files:
            if not quote.startswith(user_quote(read_task(path))):
                raise ValueError("续跑第 0 段只能在上次原文末尾追加，原有字符必须完整保留")

    def remember(self, session_id, run_dir):
        if not session_id:
            return False
        if self.session_id and self.session_id != session_id:
            raise ValueError("执行引擎返回的会话 ID 与请求续跑的会话不一致")
        if self.index is None:
            self.index = self.lock(session_id)
        self.session_id = session_id
        atomic_text(self.index, json.dumps({"cwd": str(self.args.cwd), "run": run_dir.name}))
        return True


def run_directory(log_dir):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    path = log_dir / f"{stamp}-{secrets.token_hex(6)}"
    path.mkdir(mode=0o700, exist_ok=False)
    return path


def token_usage(event):
    usage = event.get("usage") or {}
    cached = usage.get("cached_input_tokens", usage.get("cache_read_input_tokens", 0))
    return f"token 输入 {usage.get('input_tokens', 0)}，缓存命中 {cached}，输出 {usage.get('output_tokens', 0)}"


def text_blocks(content):
    if isinstance(content, str):
        return content
    return "\n".join(
        block.get("text") or "" for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def codex_actions(kind, item):
    name = item.get("type")
    completed = kind == "item.completed"
    if name in {"agent_message", "reasoning"}:
        tag = "说明" if name == "agent_message" else "推理"
        return [(tag, item.get("text") or "")]
    if name == "command_execution":
        if kind == "item.started":
            return [("命令", item.get("command") or "")]
        if completed:
            lines = (item.get("aggregated_output") or "").splitlines()
            preview = f"｜首行 {lines[0]}" if lines else ""
            return [("命令结果", f"退出码 {item.get('exit_code')}｜输出 {len(lines)} 行{preview}")]
    if name == "file_change":
        labels = {"add": "新增", "update": "修改", "delete": "删除"}
        changes = item.get("changes") or []
        return [
            ("改文件", f"{labels.get(change.get('kind'), change.get('kind') or '变更')} {change['path']}")
            for change in changes
        ] or [("改文件", "应用文件修改")]
    if name == "mcp_tool_call":
        tool = f"{item.get('server', '')}.{item.get('tool', '')}".strip(".")
        if completed:
            if error := item.get("error"):
                return [("MCP 工具失败", f"{tool}｜{error}")]
            return [("MCP 工具完成", tool)]
        if kind == "item.started":
            return [("MCP 工具", tool)]
    if name == "web_search":
        action = item.get("action") or {}
        target = item.get("query") or action.get("query") or action.get("url") or action.get("pattern")
        return [("联网", target or str(action.get("type") or "搜索"))]
    if name == "error":
        return [("错误", item.get("message") or "")]
    if name and kind == "item.started":
        return [("进度", name)]
    return []


def claude_actions(kind, blocks):
    actions = []
    for block in blocks:
        name = block.get("type")
        if kind == "assistant" and name == "text":
            actions.append(("说明", block.get("text") or ""))
        elif kind == "assistant" and name == "thinking":
            actions.append(("推理", block.get("thinking") or ""))
        elif kind == "assistant" and name == "tool_use":
            inputs = block.get("input") or {}
            detail = "｜".join(
                f"{label} {inputs[key]}" for key, label in (
                    ("file_path", "文件"), ("path", "目录"), ("pattern", "匹配模式"),
                    ("output_mode", "输出模式"), ("mode", "模式"), ("command", "命令"),
                ) if key in inputs
            )
            tool = block.get("name") or ""
            actions.append(("工具", f"{tool}｜{detail}" if detail else tool))
        elif kind == "user" and name == "tool_result":
            tag = "工具失败" if block.get("is_error") else "工具结果"
            content = text_blocks(block.get("content") or [])
            actions.append((tag, content or (block.get("tool_use_id") or "")))
    return actions


def event_fields(event):
    """返回会话 ID、进度以及可作为回执和业务分叉依据的执行者文本。"""
    kind = event.get("type")
    if kind == "thread.started":
        return event.get("thread_id"), [], ""
    if kind == "system" and event.get("subtype") == "init":
        return event.get("session_id"), [("模型", event.get("model") or "未报告")], ""
    if kind == "turn.started":
        return None, [("进度", "开始执行")], ""
    if kind in {"item.started", "item.updated", "item.completed"}:
        item = event.get("item") or {}
        response = ""
        if kind == "item.completed" and item.get("type") == "agent_message":
            response = item.get("text") or ""
        return None, codex_actions(kind, item), response
    if kind in {"assistant", "user"}:
        blocks = (event.get("message") or {}).get("content") or []
        response = text_blocks(blocks) if kind == "assistant" else ""
        return None, claude_actions(kind, blocks), response
    if kind == "turn.completed":
        return None, [("完成", token_usage(event))], ""
    if kind == "result":
        response = event.get("result") or ""
        details = [("说明", response), ("完成", f"轮数 {event.get('num_turns', '未报告')}｜{token_usage(event)}")]
        details.extend(("错误", error) for error in event.get("errors") or [])
        return None, details, response if not event.get("is_error") else ""
    if kind in {"error", "turn.failed"}:
        body = event.get("message") or event.get("error") or ""
        if isinstance(body, dict):
            body = body.get("message") or ""
        return None, [("错误", body or kind)], ""
    if kind == "message":
        response = event.get("text") or ""
        return None, [("说明", response)], response
    output = [event[key] for key in ("text", "output", "message", "result") if isinstance(event.get(key), str)]
    return None, [("引擎输出", " ".join(output))], ""


def safe_line(text):
    return re.sub(r"[\x00-\x08\x0a-\x1f\x7f-\x9f]", " ", text)


def decision_in(text):
    fence = None
    for line in text.splitlines():
        if delimiter := FENCE.fullmatch(line):
            marks, suffix = delimiter.groups()
            if fence is None:
                fence = marks
            elif marks[0] == fence[0] and len(marks) >= len(fence) and not suffix.strip():
                fence = None
        elif fence is None and (match := DECISION_MARKER.fullmatch(line)):
            payload = match[1].strip()
            normalized = payload.strip(" *_.。!！?？\t").casefold()
            if normalized not in DECISION_EMPTY and any(char.isalnum() for char in normalized):
                return payload
    return None


def stop_engine(process, signum=signal.SIGTERM):
    # 即使引擎主进程已经退出，也通知其同组子进程。
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    finally:
        # 主进程可能先退出，仍须停止继承同一进程组的子进程。
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def read_receipt(report):
    # 从同一文件描述符收紧权限并读取，避免回执被替换成链接时读取其他文件。
    try:
        fd = os.open(report, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, encoding="utf-8", errors="replace") as receipt:
        if not stat.S_ISREG(os.fstat(receipt.fileno()).st_mode):
            raise OSError("引擎回执必须是普通文件")
        os.fchmod(receipt.fileno(), 0o600)
        return receipt.read()


def engine_input(args, run_dir, resources):
    task = resources.enter_context((run_dir / "task.md").open("rb"))
    if args.engine != "claude" or not args.image:
        return task
    prompt = resources.enter_context(tempfile.TemporaryFile(dir=run_dir))
    prompt.write(task.read())
    paths = "\n".join(f"- {json.dumps(str(path), ensure_ascii=False)}" for path in args.image)
    prompt.write(f"\n\n附带截图，请用 Read 工具查看以下文件路径：\n{paths}\n".encode("utf-8"))
    prompt.seek(0)
    return prompt


def stream_engine(args, history, run_dir, report, events, log):
    final = ""
    decision = None
    engine_exit = None
    remembered = False
    interrupted = None

    def handle_signal(signum, _frame):
        raise InterruptedError(signum)

    previous_signals = {
        signum: signal.signal(signum, handle_signal) for signum in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        with ExitStack() as resources:
            task = engine_input(args, run_dir, resources)
            process = resources.enter_context(subprocess.Popen(
                engine_command(args, report), cwd=args.cwd, stdin=task, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                start_new_session=True,
            ))
            try:
                for line in process.stdout:
                    events.write(line)
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = None
                    if isinstance(event, dict) and "type" in event:
                        session, actions, response = event_fields(event)
                    else:
                        session, actions, response = None, [("引擎输出", line.rstrip("\r\n"))], ""
                    if session:
                        if not remembered or session != history.session_id:
                            remembered = history.remember(session, run_dir)
                        log("会话", session)
                    final = response or final
                    for tag, message in actions:
                        if message:
                            log(tag, message)
                    # 非 JSON 的引擎文本沿用独立标记行，结构化工具输出只用于展示。
                    if decision := decision_in(line if event is None else response):
                        if not remembered and args.resume:
                            history.remember(args.resume, run_dir)
                        break
                if decision:
                    stop_engine(process)
                engine_exit = process.wait()
            except BaseException:
                stop_engine(process)
                raise
    except InterruptedError as error:
        interrupted = error.args[0]
        engine_exit = 128 + interrupted
        log("中止", f"收到信号 {interrupted}")
    finally:
        for signum, handler in previous_signals.items():
            signal.signal(signum, handler)

    saved_receipt = read_receipt(report)
    receipt = saved_receipt or final
    receipt_decision = decision_in(receipt)
    decision = decision or receipt_decision
    if decision and not receipt_decision:
        receipt = f"{receipt.rstrip()}\n\n" if receipt else ""
        receipt += f"DECISION_NEEDED: {decision}\n"
    if not saved_receipt or receipt != saved_receipt:
        atomic_text(report, receipt)
    if args.resume and not remembered and (receipt or engine_exit == 0):
        history.remember(args.resume, run_dir)
    return engine_exit, decision, interrupted


def dispatch(args, prompt, quote):
    if args.log_dir == data_root() / "runs":
        private_directory(args.log_dir.parent)
    private_directory(args.log_dir)
    with ExitStack() as locks:
        history = SessionHistory(args, locks, quote)
        run_dir = run_directory(args.log_dir)
        report = run_dir / "report.md"
        atomic_text(run_dir / "task.md", prompt)
        atomic_text(report, "")
        started = time.monotonic()
        with (run_dir / "terminal.log").open("x", encoding="utf-8", newline="", buffering=1) as terminal, (
            run_dir / "events.jsonl"
        ).open("x", encoding="utf-8", buffering=1) as events:
            def log(tag, message, compact=True):
                prefix = f"[{datetime.now():%H:%M:%S}] [{tag}] "
                detail = safe_line(str(message))
                terminal.write(prefix + detail + "\n")
                if compact and len(detail) > 220:
                    detail = detail[:219] + "…"
                print(prefix + detail, flush=True)

            log("派单", f"{args.title}｜引擎 {args.engine}｜模式 {args.mode}", compact=False)
            log("工作目录", args.cwd, compact=False)
            if args.resume:
                log("续跑会话", args.resume, compact=False)
            log("运行目录", run_dir, compact=False)
            log("回执", report, compact=False)
            terminal.write(f"【派工单正文】\n{prompt}")
            if not prompt.endswith("\n"):
                terminal.write("\n")
            if not args.quiet_task:
                print("【派工单正文】", flush=True)
                lines = prompt.splitlines()
                for line in lines[:TASK_PREVIEW_LINES]:
                    print(safe_line(line), flush=True)
                if len(lines) > TASK_PREVIEW_LINES:
                    print(f"…（共 {len(lines)} 行，完整派工单见 {safe_line(str(run_dir / 'task.md'))}）", flush=True)
            try:
                engine_exit, decision, interrupted = stream_engine(args, history, run_dir, report, events, log)
                status = "decision_needed" if decision else (
                    "interrupted" if interrupted else "failed" if engine_exit else "completed"
                )
                exit_code = DECISION_EXIT if decision else (1 if engine_exit == DECISION_EXIT else engine_exit)
                if exit_code < 0:
                    exit_code = 128 - exit_code
            except (OSError, ValueError, TypeError, KeyError) as error:
                log("错误", str(error))
                engine_exit, decision, status, exit_code = None, None, "failed", 1

            if decision:
                log("业务分叉", f"DECISION_NEEDED: {decision}")
            summary = {
                "status": status, "decision": decision, "exit_code": exit_code,
                "engine_exit_code": engine_exit, "engine": args.engine,
                "session_id": history.session_id, "elapsed_seconds": int(time.monotonic() - started),
            }
            atomic_text(run_dir / "status.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            log("结束", f"退出码 {exit_code}｜用时 {summary['elapsed_seconds']} 秒")
            log("回执", str(report))
        return exit_code


def main():
    os.umask(0o077)
    args = parse_args()
    try:
        prompt = load_task(args)
        quote = user_quote(prompt)
        return dispatch(args, prompt, quote)
    except (OSError, ValueError, KeyError) as error:
        print(f"派单失败：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
