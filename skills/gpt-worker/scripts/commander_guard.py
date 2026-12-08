#!/usr/bin/env python3
"""Antigravity 会话启动提示与分级派单守卫。"""

import hashlib
import json
import os
import re
import shlex
import sys
from pathlib import Path

sys.dont_write_bytecode = True
from private_data import atomic_text, data_root, exclusive_lock, private_directory


WRITE_TOOLS = {
    "apply_patch", "create_file", "delete_file", "edit_file", "multi_replace_file_content",
    "replace_file_content", "write_file", "write_to_file",
}
READ_TOOLS = {"list_dir", "read_file", "view_file", "view_file_outline"}
HEAVY_TOOLS = {"find_by_name", "grep_search", "search_code"}
SEARCH_TOOLS = {"search_web", "web_search"}
EXEMPT_PHRASES = ("你自己改", "你自己查", "不要派单", "handle it yourself", "do not delegate")
SHELL_WORD = r"""(?:[\w./@%+=,:-]|'[^'\r\n]*'|"[^"`$\\!\r\n]*")+"""
SIMPLE_COMMAND = re.compile(rf"{SHELL_WORD}(?:[ \t]+{SHELL_WORD})*")
VERIFY_FLAGS = {
    "status": {"--short", "--porcelain"},
    "diff": {"--stat", "--name-only", "--check", "--cached", "--no-ext-diff", "--no-textconv"},
    "rev-parse": {"--show-toplevel", "--is-inside-work-tree"},
}


def dispatch_path():
    root = os.environ.get("PLUGIN_ROOT")
    plugin = Path(root).expanduser() if root else Path(__file__).resolve().parents[3]
    return (plugin / "skills" / "gpt-worker" / "scripts" / "dispatch.py").resolve()


def workspace(payload):
    directories = payload.get("workspacePaths") or []
    return Path(payload.get("cwd") or (directories[0] if directories else Path.cwd())).resolve()


def private_task_directory():
    return private_directory(private_directory(data_root()) / "tasks")


def start_message(payload):
    cwd = workspace(payload)
    artifact_dir = payload.get("artifactDirectoryPath")
    task_dir = Path(artifact_dir).resolve() if artifact_dir else private_task_directory()
    location = "当前会话的产物目录" if artifact_dir else "插件的私有 tasks 目录"
    example = shlex.join([
        "python3", str(dispatch_path()), "--mode", "read-only", "--cwd", str(cwd),
        "--title", "只读核查", "--task-file", str(task_dir / "核查.local-task.md"),
        "--log-dir", str(data_root() / "runs"),
    ])
    return (
        "指挥官模式已启动。轻量查询可直接处理。项目修改、测试、构建和多步排查通过 gpt-worker 派单。"
        "派单前逐字记录用户原话，遇业务分叉时交由用户决定，收到回执后独立核验。\n"
        f"先在{location}创建六段派工单，再运行下面的命令。"
        "用户已授权项目写入时，将模式改为 workspace-write。\n"
        f"{example}\n"
        "续跑用 --resume 加原会话 ID。Codex 实时搜索须使用 --search 显式开启。"
    )


def user_exempt(raw):
    text = raw.strip().casefold()
    extra = re.split(r"[\n;]", os.environ.get("COMMANDER_EXEMPT_PHRASES", ""))
    phrases = [*EXEMPT_PHRASES, *(word.strip().casefold() for word in extra if word.strip())]
    return any(text == phrase or text.startswith((phrase + "：", phrase + ":")) for phrase in phrases)


def state_paths(conversation):
    key = hashlib.blake2b(conversation.encode("utf-8"), digest_size=16).hexdigest()
    directory = data_root() / ".guard"
    return directory, directory / f"{key}.json", directory / f"{key}.lock"


def bump_counter(conversation, user_input):
    directory, state, lock = state_paths(conversation)
    private_directory(directory.parent)
    private_directory(directory)
    turn = hashlib.blake2b(user_input.encode("utf-8"), digest_size=16).hexdigest()
    with exclusive_lock(lock):
        previous = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
        count = previous.get("count", 0) + 1 if previous.get("turn") == turn else 1
        atomic_text(state, json.dumps({"turn": turn, "count": count}))
    return count


def clear_counter(conversation):
    directory, state, lock = state_paths(conversation)
    if directory.is_dir():
        with exclusive_lock(lock):
            state.unlink(missing_ok=True)


def tool_path(args, cwd):
    for key in ("AbsolutePath", "TargetFile", "Path", "file_path", "path", "DirectoryPath"):
        if isinstance(value := args.get(key), str) and value:
            return cwd / Path(value).expanduser()
    return None


def local_command(command):
    """只识别单个简单命令，禁止借复合命令获得派单和验收豁免。"""
    if not SIMPLE_COMMAND.fullmatch(command.strip(" \t")):
        return None
    return shlex.split(command)


def verify_command(words):
    if len(words) < 3 or words[0] != "git":
        return False
    operation, *arguments = words[1:]
    if "--" in arguments and operation in {"status", "diff"}:
        arguments = arguments[:arguments.index("--")]
    return all(flag in VERIFY_FLAGS.get(operation, set()) for flag in arguments) and (
        bool(arguments) or operation in {"status", "diff"}
    )


def pre_tool(payload):
    call = payload.get("toolCall") or {}
    tool = str(call.get("name") or "").lower()
    args = call.get("args") or {}
    user_input = str(payload.get("lastUserInput") or "")
    if user_exempt(user_input):
        return {"decision": "ask"}

    cwd = workspace(payload)
    artifact_dir = payload.get("artifactDirectoryPath")
    artifact = Path(artifact_dir).resolve() if artifact_dir else None
    if tool in WRITE_TOOLS | READ_TOOLS:
        path = tool_path(args, cwd)
        target = path.resolve() if path else None
        if target and artifact and target.is_relative_to(artifact) and not cwd.is_relative_to(artifact):
            return {"decision": "ask"}
        if path and not artifact and tool != "delete_file":
            task_dir = data_root() / "tasks"
            if (path.parent == task_dir and path.suffix == ".md" and target == path
                    and not cwd.is_relative_to(task_dir)):
                try:
                    private_task_directory()
                except OSError as error:
                    return {"decision": "deny", "reason": str(error)}
                return {"decision": "ask"}
        if tool in WRITE_TOOLS:
            reason = "项目或业务文件的修改需要派单。"
        elif target and (target == dispatch_path().parents[1] / "SKILL.md" or target.is_relative_to(data_root() / "runs")):
            return {"decision": "ask"}
        else:
            reason = ""
    elif tool in HEAVY_TOOLS:
        reason = "递归搜索或代码库检索需要派单。"
    elif tool == "run_command":
        words = local_command(str(args.get("CommandLine") or args.get("command") or ""))
        if words and (
            words[:2] == ["python3", str(dispatch_path())] or verify_command(words)
        ):
            return {"decision": "ask"}
        if words and words[0] in {"pwd", "ls", "cat", "head", "tail", "wc", "stat", "which"}:
            reason = ""
        else:
            reason = "终端写操作、复合命令、测试、构建和重型排查需要派单。"
    elif tool in SEARCH_TOOLS:
        reason = ""
    else:
        return {"decision": "ask"}

    if not reason:
        conversation = str(payload.get("conversationId") or "default")
        if bump_counter(conversation, user_input) <= 2:
            return {"decision": "ask"}
        reason = "本轮轻量操作已超过两步。"
    return {"decision": "deny", "reason": reason + "请使用 gpt-worker，按启动提示提交六段派工单。"}


def main():
    os.umask(0o077)
    event = ""
    try:
        payload = json.load(sys.stdin)
        event = payload.get("hookEventName")
        if event == "SessionStart":
            result = {"injectSteps": [{"systemMessage": {"systemMessage": start_message(payload)}}]}
        elif event == "PreToolUse":
            result = pre_tool(payload)
        elif event == "Stop":
            clear_counter(str(payload.get("conversationId") or "default"))
            result = {"decision": ""}
        else:
            result = {}
    except (AttributeError, ValueError, OSError, TypeError) as error:
        # 钩子故障时交还 Antigravity 自身的工具审批。
        print(f"指挥官守卫异常：{error}", file=sys.stderr)
        result = {} if event == "SessionStart" else {"decision": "" if event == "Stop" else "ask"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
