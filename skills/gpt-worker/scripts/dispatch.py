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
import time

sys.dont_write_bytecode = True
from private_data import atomic_text, data_root, exclusive_lock, private_directory
from task_protocol import read_task, user_quote


DECISION_EXIT = 42
DECISION_MARKER = re.compile(r"DECISION_NEEDED[:：][ \t]*([^\r\n]*)")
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
    args.log_dir = args.log_dir.expanduser().resolve() if args.log_dir else data_root() / "runs"
    return args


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


def event_fields(event):
    """提取会话 ID、进度类型、动作说明及应检查熔断的引擎输出。"""
    kind = event.get("type")
    if kind == "thread.started":
        return event.get("thread_id"), "会话", "", []
    if kind == "system" and event.get("subtype") == "init":
        return event.get("session_id"), "会话", "", []
    if kind in {"item.started", "item.updated", "item.completed"}:
        item = event.get("item") or {}
        name = item.get("type")
        if name == "agent_message":
            body = item.get("text") or ""
            return None, "说明", body, [body]
        if name == "command_execution":
            if kind == "item.started":
                return None, "命令", item.get("command") or "", []
            body = item.get("aggregated_output") or ""
            return None, "命令完成", f"退出码 {item.get('exit_code')} {body}", [body]
        if name == "file_change":
            files = "、".join(change["path"] for change in item.get("changes", []))
            return None, "改文件", files, []
        if name == "web_search":
            return None, "搜索", item.get("query") or "", []
        return None, "进度", name or "", []
    if kind in {"assistant", "user"}:
        blocks = (event.get("message") or {}).get("content") or []
        texts = []
        tools = []
        for block in blocks:
            if block.get("type") == "text":
                texts.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                name = block.get("name") or ""
                inputs = block.get("input") or {}
                tools.append(f"{name} {inputs.get('file_path') or inputs.get('pattern') or ''}")
            elif block.get("type") == "tool_result":
                content = block.get("content") or ""
                if isinstance(content, list):
                    texts.extend(part.get("text") or "" for part in content if isinstance(part, dict))
                elif isinstance(content, str):
                    texts.append(content)
        return None, "说明" if kind == "assistant" and texts else "工具", " ".join(texts or tools), texts
    if kind in {"result", "error", "turn.failed", "turn.completed"}:
        body = event.get("result") or event.get("message") or event.get("error") or ""
        if isinstance(body, dict):
            body = body.get("message") or ""
        return None, "引擎结果", body or kind, [body]
    output = [event[key] for key in ("text", "output", "message", "result") if isinstance(event.get(key), str)]
    return None, "引擎输出", " ".join(output), output


def short(text):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text)
    text = " ".join(text.split())
    return text if len(text) <= 180 else text[:179] + "…"


def decision_in(texts):
    for text in texts:
        if match := DECISION_MARKER.search(text):
            return match[1].strip() or "执行引擎已报告业务分叉"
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
        with (run_dir / "task.md").open("rb") as task, subprocess.Popen(
            engine_command(args, report), cwd=args.cwd, stdin=task, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            start_new_session=True,
        ) as process:
            try:
                for line in process.stdout:
                    events.write(line)
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        event = None
                    if isinstance(event, dict) and "type" in event:
                        session, tag, summary, output = event_fields(event)
                    else:
                        session, tag, summary, output = None, "引擎输出", line, [line]
                    if session:
                        if not remembered or session != history.session_id:
                            remembered = history.remember(session, run_dir)
                        log("会话", session)
                    if tag == "说明" or (isinstance(event, dict) and event.get("type") == "result"):
                        final = summary or final
                    if summary:
                        log(tag, summary)
                    if decision := decision_in(output):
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

    receipt = read_receipt(report)
    decision = decision or decision_in([receipt])
    if not receipt:
        receipt = final or (f"DECISION_NEEDED: {decision}\n" if decision else "")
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
        with (run_dir / "terminal.log").open("x", encoding="utf-8", buffering=1) as terminal, (
            run_dir / "events.jsonl"
        ).open("x", encoding="utf-8", buffering=1) as events:
            def log(tag, message):
                line = f"[{datetime.now():%H:%M:%S}] [{tag}] {short(message)}"
                print(line, flush=True)
                terminal.write(line + "\n")

            log("派单", f"{args.title}｜{args.engine}｜{args.mode}")
            log("记录", str(run_dir))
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
