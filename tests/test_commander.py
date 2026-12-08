"""通过守卫及调度器的真实命令行入口验证插件，无需引擎账户。"""

import concurrent.futures
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "gpt-worker" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from private_data import data_root
from task_protocol import user_quote


EXAMPLE = ROOT / "examples" / "read-only-audit.md"
RESUME_EXAMPLE = ROOT / "examples" / "read-only-audit-resume.md"
TASK = EXAMPLE.read_text(encoding="utf-8")
RESUMED = RESUME_EXAMPLE.read_text(encoding="utf-8")

ENGINE_SCRIPT = r"""
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
event = os.environ.get("TEST_ENGINE_EVENT", "")
if args == ["exec", "resume", "--help"]:
    print("Usage: codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]")
    if event != "resume-no-image":
        print("  -i, --image <FILE>")
    sys.exit(0)

def send(message):
    print(json.dumps(message, ensure_ascii=False), flush=True)

send({"type": "test.observed", "argv": args, "cwd": os.getcwd(), "stdin": sys.stdin.read()})
session = os.environ.get("TEST_SESSION", "test-session")
if Path(sys.argv[0]).name == "claude":
    send({"type": "system", "subtype": "init", "session_id": session, "model": "示例模型"})
    if event == "actions":
        send({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "先从项目文件排查"},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "复现.png"}},
            {"type": "tool_use", "name": "Grep", "input": {"pattern": "错误", "path": "src", "output_mode": "content"}},
            {"type": "tool_use", "name": "Bash", "input": {"command": "pwd"}},
        ]}})
        send({"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": [
                {"type": "text", "text": "拒绝执行\nDECISION_NEEDED: 这是工具结果"},
            ]},
        ]}})
    if event == "claude-decision":
        send({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "DECISION_NEEDED: 共享数据库仍在使用，请选择"},
        ]}})
        time.sleep(20)
    send({"type": "result", "result": "已检查 Claude 文件。", "num_turns": 3,
          "usage": {"input_tokens": 11, "cache_read_input_tokens": 7, "output_tokens": 5}})
else:
    if event != "without-session-event":
        send({"type": "thread.started", "thread_id": session})
    def item(kind, name, **fields):
        send({"type": f"item.{kind}", "item": {"type": name, **fields}})
    if event == "actions":
        send({"type": "turn.started"})
        item("completed", "reasoning", text="先检查文件")
        item("completed", "agent_message", text="执行说明 " + "细" * 220 + "完整尾部")
        item("started", "command_execution", command="git diff --stat")
        item("updated", "command_execution", aggregated_output="命令中间输出")
        item("completed", "command_execution", exit_code=1, aggregated_output="首个错误\n\n另一个错误\n")
        item("completed", "file_change", changes=[
            {"kind": "add", "path": "新增.md"}, {"kind": "update", "path": "修改.md"},
            {"kind": "delete", "path": "删除.md"},
        ])
        item("started", "mcp_tool_call", server="docs", tool="read")
        item("completed", "mcp_tool_call", server="docs", tool="read", error={"message": "读取失败"})
        item("completed", "web_search", query="排查文档")
        send({"type": "turn.completed", "usage": {"input_tokens": 27, "cached_input_tokens": 12, "output_tokens": 9}})
    if event == "plain":
        item("completed", "agent_message", text="正在检查缓存")
        print("DECISION_NEEDED: 缓存已存在，请选择保留或重建", flush=True)
        time.sleep(20)
    if event == "event":
        item("completed", "command_execution", exit_code=0,
             aggregated_output="检查结束\nDECISION_NEEDED：缓存已存在，请用户选择")
    if event == "assistant":
        item("completed", "agent_message", text="检查有结果\nDECISION_NEEDED：缓存已存在，请用户选择")
        time.sleep(20)
    if event == "json-plain":
        send({"summary": "DECISION_NEEDED: 需要业务决定"})
    if event == "typed-message":
        send({"type": "message", "text": "DECISION_NEEDED: 需要业务决定"})
        time.sleep(20)
    if event == "no-decision":
        text = ("DECISION_NEEDED:\nDECISION_NEEDED: 无\nDECISION_NEEDED: NONE。\nDECISION_NEEDED: 无风险。\n"
                "**DECISION_NEEDED / 发现的风险**\n本次引用 DECISION_NEEDED: 示例\n"
                "DECISION_NEEDED: ...\n```text\nDECISION_NEEDED: 样例信号\n```")
        item("completed", "agent_message", text=text)
        item("completed", "reasoning", text="DECISION_NEEDED: 核查中考虑过的选项")
    report = Path(args[args.index("-o") + 1])
    report.unlink()
    if event != "missing-report":
        receipt = {
            "report": "DECISION_NEEDED: 选项 A 或 B",
            "no-decision": "**DECISION_NEEDED / 发现的风险**\nDECISION_NEEDED: none",
        }.get(event, "已检查 Codex 文件。")
        report.write_text(receipt, encoding="utf-8")
        report.chmod(0o644)
sys.exit(int(os.environ.get("TEST_ENGINE_EXIT", "0")))
"""


class ProtocolTests(unittest.TestCase):
    def test_examples_and_later_original_quote(self):
        first = user_quote(TASK)
        self.assertTrue(user_quote(RESUMED).startswith(first))
        self.assertIn("顺便确认", user_quote(RESUMED))

    def test_literal_heading_in_code_fence(self):
        body = "请核对这个示例。\n\n```markdown\n## 3. 原话自带标题\n```\n\n"
        text = TASK[:TASK.index("\n") + 1] + body + TASK[TASK.index("## 1."):]
        self.assertEqual(user_quote(text), body)

    def test_preserves_raw_whitespace_and_line_endings(self):
        self.assertEqual(user_quote(TASK.replace("\n", "\r\n")), user_quote(TASK).replace("\n", "\r\n"))

    def test_rejects_missing_duplicate_out_of_order_and_extra_sections(self):
        variants = {
            "缺段": TASK.replace("## 2.", "### 2."),
            "重复": TASK.replace("## 2.", "## 1."),
            "错序": TASK.replace("## 2.", "## 3.").replace("## 3. 范围", "## 2. 范围"),
            "多段": TASK + "\n## 6. 其他\n超出范围",
            "前言": "第 0 段之前的私有解释\n" + TASK,
        }
        for name, broken in variants.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                user_quote(broken)

    def test_rejects_empty_and_placeholder_content_in_every_section(self):
        start = [match.start() for match in re.finditer(r"(?m)^## [0-5]\.", TASK)]
        for section in range(6):
            end = start[section + 1] if section < 5 else len(TASK)
            heading_end = TASK.index("\n", start[section]) + 1
            for body in ("\n", "- <待填写>\n", "- 目标：TODO\n", "……\n",
                         "<!-- 隐藏的占位说明 -->\n", "```text\n```\n"):
                with self.subTest(section=section, body=body):
                    with self.assertRaisesRegex(ValueError, f"第 {section} 段"):
                        user_quote(TASK[:heading_end] + body + TASK[end:])


class PluginCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=ROOT, prefix=".commander-tests-")
        self.addCleanup(folder.cleanup)
        self.fixture = Path(folder.name).resolve()
        self.env = os.environ.copy()
        for key in ("PLUGIN_ROOT", "PLUGIN_DATA", "COMMANDER_EXEMPT_PHRASES",
                    "COMMANDER_DISABLE_PHRASES", "COMMANDER_RESUME_PHRASES",
                    "COMMANDER_ENABLE_SEARCH", "TEST_ENGINE_EVENT", "TEST_ENGINE_EXIT", "TEST_SESSION"):
            self.env.pop(key, None)
        self.env["COMMANDER_DATA_DIR"] = str(self.fixture / "data")
        self.workspace = self.fixture / "工作 目录"
        self.workspace.mkdir()

    def invoke(self, script, *args, prompt=None, env=None):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / script), *map(str, args)],
            input=prompt, text=True, capture_output=True, env=self.env if env is None else env,
            cwd=ROOT, timeout=7,
        )


class GuardTests(PluginCase):
    def hook(self, event="PreToolUse", message="请核查项目", tool="write_to_file", args=None, artifact=True,
             conversation="test/session"):
        payload = {
            "hookEventName": event, "cwd": str(self.workspace), "conversationId": conversation,
            "artifactDirectoryPath": str(self.fixture / "会话产物"), "lastUserInput": message,
            "toolCall": {"name": tool, "args": args or {"TargetFile": "main.py"}},
        }
        if not artifact:
            del payload["artifactDirectoryPath"]
        result = self.invoke("commander_guard.py", prompt=json.dumps(payload))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_work_decision(self, decision, **prompt):
        self.assertEqual(self.hook(**prompt)["decision"], decision)
        self.assertEqual(self.hook(tool="run_command", args={"CommandLine": "python3 -m unittest"},
                                   **prompt)["decision"], decision)

    def assert_mode_message(self, message, expected):
        result = self.hook("PreInvocation", message=message)
        self.assertEqual(set(result), {"injectSteps"})
        self.assertEqual(len(result["injectSteps"]), 1)
        self.assertIn(expected, result["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_hook_config_contains_only_required_events(self):
        config = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(list(config), ["antigravity-commander"])
        events = config["antigravity-commander"]
        self.assertEqual(set(events), {"SessionStart", "PreInvocation", "PreToolUse", "Stop"})
        handlers = events["SessionStart"] + events["PreInvocation"] + events["PreToolUse"][0]["hooks"] + events["Stop"]
        self.assertEqual(len(handlers), 4)
        for handler in handlers:
            self.assertEqual(handler["command"], "python3 skills/gpt-worker/scripts/commander_guard.py")
            self.assertEqual(handler["type"], "command")
            self.assertEqual(handler["timeout"], 5)

    def test_disable_phrases_inject_direct_mode(self):
        phrases = ("不要用 codex", "不要用codex", "关闭派单", "本会话不要派单", "no codex", "disable delegation",
                   "不要用 codex：帮我修代码", "关闭派单: 帮我修代码", "本会话不要派单\n帮我修代码",
                   "  不要用   CoDeX。  ", "NO  CODEX!", "DISABLE DELEGATION\r\nFix it")
        for message in phrases:
            with self.subTest(message=message):
                self.hook("SessionStart")
                self.assert_mode_message(message, "本会话已进入直连模式")
                self.assert_work_decision("ask")

    def test_direct_mode_survives_stop_without_counting_tools(self):
        self.hook(tool="view_file")
        self.assert_mode_message("不要用 codex：帮我修代码", "本会话已进入直连模式")
        directory = self.fixture / "data" / ".guard"
        state, = directory.glob("*.json")
        saved = {"direct_mode": True, "prompt": "", "count": 0}
        self.assertEqual(json.loads(state.read_text()), saved)
        self.assertEqual(self.hook("Stop", message="不要用 codex：帮我修代码"), {"decision": ""})
        self.assertEqual(self.hook("PreInvocation"), {})
        self.assert_work_decision("ask")
        for _ in range(3):
            self.assertEqual(self.hook(tool="view_file")["decision"], "ask")
        self.assertEqual(self.hook("Stop"), {"decision": ""})
        self.assertEqual(json.loads(state.read_text()), saved)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        self.assert_work_decision("ask", message="继续修改项目")

    def test_stop_can_switch_modes_in_turns_without_tools(self):
        self.assertEqual(self.hook("Stop", message="关闭派单"), {"decision": ""})
        self.assert_work_decision("ask")
        self.assertEqual(self.hook("Stop", message="恢复派单"), {"decision": ""})
        self.assert_work_decision("deny")
        self.assertEqual(list((self.fixture / "data" / ".guard").glob("*.json")), [])

    def test_pre_tool_can_switch_modes_without_pre_invocation(self):
        self.assert_work_decision("ask", message="不要用codex")
        self.assert_work_decision("ask")
        self.assert_work_decision("deny", message="恢复派单：请排查")
        self.assert_work_decision("deny")

    def test_resume_phrases_inject_and_restore_normal_guard(self):
        phrases = ("恢复派单", "开启派单", "resume delegation", "enable delegation", "恢复派单：请排查",
                   "  ReSuMe   DeLeGaTiOn！ ", "开启派单\n请排查", "ENABLE DELEGATION: investigate")
        for message in phrases:
            with self.subTest(message=message):
                self.assert_mode_message("关闭派单", "本会话已进入直连模式")
                self.assert_mode_message(message, "本会话已恢复指挥官模式")
                self.assert_work_decision("deny")
                self.assert_work_decision("deny", message=message)
                self.hook("Stop", message=message)
                self.assert_work_decision("deny", message="请核查下一项")

    def test_resume_phrase_keeps_two_step_budget(self):
        self.hook(message="关闭派单")
        for decision in ("ask", "ask", "deny"):
            self.assertEqual(self.hook(message="恢复派单：请排查", tool="view_file")["decision"], decision)

    def test_new_sessions_use_normal_guard(self):
        self.hook("PreInvocation", message="不要用 codex")
        self.assert_work_decision("deny", conversation="other/session")
        self.assert_work_decision("ask")
        self.hook("SessionStart", message="不要用 codex")
        self.assert_work_decision("deny")
        state, = (self.fixture / "data" / ".guard").glob("*.json")
        self.assertEqual(json.loads(state.read_text()), {"direct_mode": False, "prompt": "", "count": 0})

    def test_ordinary_questions_do_not_switch_mode(self):
        messages = ("请解释为什么不要用 codex", "什么时候应该关闭派单", "如果恢复派单会怎样",
                    "能不能不要用 codex 呢", "关闭派单是什么意思", "恢复派单？", "no codex please",
                    "不要用 codex，就用你自己的能力", "关闭派单!!", "no\ncodex")
        for decision in ("deny", "ask"):
            if decision == "ask":
                self.hook("PreInvocation", message="关闭派单")
            for message in messages:
                with self.subTest(decision=decision, message=message):
                    self.assertEqual(self.hook("PreInvocation", message=message), {})
                    self.assertEqual(self.hook(message=message)["decision"], decision)
                    self.hook("Stop", message=message)
                    self.assertEqual(self.hook()["decision"], decision)

    def test_custom_mode_phrases_require_exact_matches(self):
        self.env["COMMANDER_DISABLE_PHRASES"] = "  自己处理 ;\n keep   it local ; 重名口令 "
        self.env["COMMANDER_RESUME_PHRASES"] = "  交还执行者 ;\n back to worker ; 重名口令 "
        with self.subTest(mode="关闭"):
            self.assertEqual(self.hook("PreInvocation", message="请解释自己处理"), {})
            self.hook("Stop", message="keep it local please")
            self.assert_work_decision("deny")
            self.assert_mode_message("  KEEP  IT LOCAL!  ", "本会话已进入直连模式")
            self.assert_work_decision("ask")
        with self.subTest(mode="恢复"):
            self.assertEqual(self.hook("PreInvocation", message="交还执行者是什么意思"), {})
            self.hook("Stop", message="why back to worker?")
            self.assert_work_decision("ask")
            self.assert_mode_message("交还执行者\n请处理", "本会话已恢复指挥官模式")
            self.assert_work_decision("deny")
        self.assert_work_decision("ask", message="自己处理: 检查文件")
        self.assert_work_decision("deny", message="BACK TO WORKER：检查文件")
        self.assert_work_decision("ask", message="关闭派单")
        self.assert_work_decision("deny", message="重名口令")

    def test_single_turn_exemption_does_not_enable_direct_mode(self):
        message = "不要派单：帮我修代码"
        self.assertEqual(self.hook("PreInvocation", message=message), {})
        self.assert_work_decision("ask", message=message)
        self.hook("Stop", message=message)
        self.assert_work_decision("deny")

    def test_old_state_keeps_light_tool_budget(self):
        self.assertEqual(self.hook(tool="view_file")["decision"], "ask")
        state, = (self.fixture / "data" / ".guard").glob("*.json")
        previous = json.loads(state.read_text())
        state.write_text(json.dumps({"turn": previous["prompt"], "count": 1}))
        self.assertEqual(self.hook(tool="view_file")["decision"], "ask")
        self.assertEqual(self.hook(tool="view_file")["decision"], "deny")

    def test_precise_chinese_and_english_exemptions(self):
        for message in ("你自己改", "  你自己改：修改这个文件", "HANDLE IT YOURSELF: edit",
                        "do not delegate", "不要派单"):
            with self.subTest(message=message):
                self.assertEqual(self.hook(message=message)["decision"], "ask")
        for message in ("请解释为什么不能直接改", "请解释「你自己改」", "你自己改是什么意思",
                        "Why say do not delegate?", "handle it yourself-ish"):
            with self.subTest(message=message):
                self.assertEqual(self.hook(message=message)["decision"], "deny")

    def test_custom_phrase_still_requires_exact_match_or_prefix(self):
        self.env["COMMANDER_EXEMPT_PHRASES"] = " 本轮直办 ;\n take over "
        self.assertEqual(self.hook(message="TAKE OVER: edit")["decision"], "ask")
        self.assertEqual(self.hook(message="本轮直办")["decision"], "ask")
        self.assertEqual(self.hook(message="请解释本轮直办")["decision"], "deny")

    def test_start_uses_shell_quoted_paths_and_explicit_log_dir(self):
        root = self.fixture / "插件 '一' $路径"
        data = self.fixture / "状态 '二'"
        self.env.update(PLUGIN_ROOT=str(root), PLUGIN_DATA=str(data))
        response = self.hook("SessionStart")
        message = response["injectSteps"][0]["systemMessage"]["systemMessage"]
        command = shlex.split(message.splitlines()[2])
        self.assertEqual(command[:2], ["python3", str(root / "skills/gpt-worker/scripts/dispatch.py")])
        self.assertEqual(command[command.index("--cwd") + 1], str(self.workspace))
        self.assertEqual(command[command.index("--log-dir") + 1], str(data / "runs"))
        self.assertEqual(self.hook(tool="run_command", args={"CommandLine": message.splitlines()[2]})["decision"], "ask")

    def test_fallback_paths_use_script_root_and_commander_data(self):
        response = self.hook("SessionStart")
        message = response["injectSteps"][0]["systemMessage"]["systemMessage"]
        command = shlex.split(message.splitlines()[2])
        self.assertEqual(command[1], str(SCRIPTS / "dispatch.py"))
        self.assertEqual(command[-1], str(self.fixture / "data" / "runs"))
        with patch.dict(os.environ, {}, clear=True), patch("pathlib.Path.home", return_value=self.fixture):
            self.assertEqual(data_root(), self.fixture / ".local/state/antigravity-commander")

    def test_light_budget_combines_tools_and_resets_on_stop(self):
        self.assertEqual(self.hook(tool="view_file")["decision"], "ask")
        self.assertEqual(self.hook(tool="web_search")["decision"], "ask")
        light = {"CommandLine": "pwd"}
        self.assertEqual(self.hook(tool="run_command", args=light)["decision"], "deny")
        states = self.fixture / "data" / ".guard"
        self.assertEqual(stat.S_IMODE(states.stat().st_mode), 0o700)
        for path in states.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn("请核查项目", path.read_text())
        self.assertEqual(self.hook("Stop"), {"decision": ""})
        self.assertEqual(self.hook(tool="run_command", args=light)["decision"], "ask")

    def test_parallel_hook_calls_share_one_budget(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            replies = list(pool.map(lambda _: self.hook(tool="view_file")["decision"], range(5)))
        self.assertCountEqual(replies, ["ask", "ask", "deny", "deny", "deny"])

    def test_write_exception_only_for_artifacts_and_heavy_tools_go_to_worker(self):
        path = self.fixture / "会话产物" / "核查.local-task.md"
        self.assertEqual(self.hook(args={"TargetFile": str(path)})["decision"], "ask")
        self.assertEqual(self.hook(args={"TargetFile": str(path.parent / ".." / "main.py")})["decision"], "deny")
        self.assertEqual(self.hook(tool="grep_search")["decision"], "deny")
        for command in ("python3 -m unittest", "git status --short && npm test",
                        f"python3 {shlex.quote(str(SCRIPTS / 'dispatch.py'))}; echo 其他",
                        "ls $(whoami)", "ls " + "x" * 1000 + " ; test"):
            with self.subTest(command=command[:40]):
                self.assertEqual(self.hook(tool="run_command", args={"CommandLine": command})["decision"], "deny")
        for _ in range(3):
            self.assertEqual(self.hook(tool="run_command", args={"CommandLine": "git diff --stat"})["decision"], "ask")

    def test_no_artifact_directory_allows_only_private_task_files(self):
        response = self.hook("SessionStart", artifact=False)
        message = response["injectSteps"][0]["systemMessage"]["systemMessage"]
        command = shlex.split(message.splitlines()[2])
        task = Path(command[command.index("--task-file") + 1])
        self.assertEqual(task, self.fixture / "data/tasks/核查.local-task.md")
        for path in (task.parent, task.parent.parent):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(self.hook(args={"TargetFile": str(task)}, artifact=False)["decision"], "ask")
        self.assertEqual(self.hook(args={"TargetFile": str(task)})["decision"], "deny")
        other = self.fixture / "临时文件.md"
        symlink = task.parent / "链接.md"
        symlink.symlink_to(other)
        for path in (self.workspace / "项目.md", other, symlink, task.with_suffix(".json"),
                     task.parent / "../外部.md", task.parent):
            with self.subTest(path=path):
                self.assertEqual(self.hook(args={"TargetFile": str(path)}, artifact=False)["decision"], "deny")
        self.assertEqual(self.hook(tool="delete_file", args={"TargetFile": str(task)}, artifact=False)["decision"], "deny")
        task.parent.chmod(0o755)
        self.assertEqual(self.hook(args={"TargetFile": str(task)}, artifact=False)["decision"], "deny")

    def test_invalid_input_leaves_host_approval_in_place(self):
        response = self.invoke("commander_guard.py", prompt="{")
        self.assertEqual(response.returncode, 0)
        self.assertEqual(json.loads(response.stdout), {"decision": "ask"})


class DispatchTests(PluginCase):
    def setUp(self):
        super().setUp()
        binaries = self.fixture / "bin"
        binaries.mkdir()
        for name in ("codex", "claude"):
            binary = binaries / name
            binary.write_text("#!/usr/bin/env python3\n" + ENGINE_SCRIPT, encoding="utf-8")
            binary.chmod(0o700)
        self.env["PATH"] = os.pathsep.join((str(binaries), self.env.get("PATH", "")))
        self.logs = self.fixture / "data" / "runs"

    def run_task(self, *args, task=EXAMPLE, env=None):
        return self.invoke("dispatch.py", "--cwd", self.workspace, "--task-file", task, *args, env=env)

    def runs(self, log_dir=None):
        return sorted((log_dir or self.logs).glob("*Z-*"))

    def last_run(self):
        return self.runs()[-1]

    def state(self):
        return json.loads((self.last_run() / "status.json").read_text(encoding="utf-8"))

    def observed(self):
        lines = (self.last_run() / "events.jsonl").read_text(encoding="utf-8").splitlines()
        return json.loads(lines[0])

    def task_file(self, name, content):
        path = self.fixture / name
        path.write_bytes(content.encode("utf-8"))
        return path

    def test_codex_first_run_passes_permissions_cwd_and_prompt(self):
        result = self.run_task("--model", "example-model", "--extra-arg=--strict-config")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        event = self.observed()
        self.assertEqual(event["argv"][:8], ["-a", "never", "-c", 'web_search="disabled"',
                                             "exec", "-s", "read-only", "-C"])
        self.assertEqual(event["argv"][8], str(self.workspace))
        self.assertIn("--model=example-model", event["argv"])
        self.assertIn("--strict-config", event["argv"])
        self.assertNotIn("--search", event["argv"])
        self.assertEqual(event["cwd"], str(self.workspace))
        self.assertEqual(event["stdin"], TASK)
        self.assertEqual(self.state()["status"], "completed")
        self.assertIn("[会话] test-session", result.stdout)

    def test_terminal_previews_35_lines_and_keeps_full_private_log(self):
        quote = user_quote(TASK)
        long_task = TASK.replace(quote, "".join(f"用户原文第 {i:02d} 行\n" for i in range(1, 40)) + "\n", 1)
        long_task = long_task.replace("\n", "\r\n")
        task = self.task_file("长派工单.md", long_task)
        lines = long_task.splitlines()
        result = self.run_task("--title", "定位问题", task=task)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        output = result.stdout.splitlines()
        start = output.index("【派工单正文】") + 1
        self.assertEqual(output[start:start + 35], lines[:35])
        self.assertNotIn(lines[35], result.stdout)
        self.assertIn(f"共 {len(lines)} 行", output[start + 35])
        for detail in ("定位问题", "引擎 codex", "模式 read-only", str(self.workspace),
                       str(self.last_run()), str(self.last_run() / "task.md"), str(self.last_run() / "report.md")):
            self.assertIn(detail, result.stdout)
        log = self.last_run() / "terminal.log"
        self.assertIn(long_task.encode(), log.read_bytes())
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

        quiet = self.run_task("--quiet-task", "--resume", "test-session", task=task)
        self.assertEqual(quiet.returncode, 0, quiet.stderr + quiet.stdout)
        self.assertIn("[续跑会话] test-session", quiet.stdout)
        self.assertNotIn("【派工单正文】", quiet.stdout)
        self.assertNotIn(lines[1], quiet.stdout)
        self.assertIn(long_task.encode(), (self.last_run() / "terminal.log").read_bytes())

    def test_codex_realtime_actions_with_complete_private_details(self):
        result = self.run_task(env={**self.env, "TEST_ENGINE_EVENT": "actions"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for rendered in (
            "[推理] 先检查文件", "[说明] 执行说明", "[命令] git diff --stat",
            "[命令结果] 退出码 1｜输出 3 行｜首行 首个错误", "[改文件] 新增 新增.md",
            "[改文件] 修改 修改.md", "[改文件] 删除 删除.md", "[MCP 工具] docs.read",
            "[MCP 工具失败] docs.read", "读取失败", "[联网] 排查文档",
            "[完成] token 输入 27，缓存命中 12，输出 9",
        ):
            with self.subTest(rendered=rendered):
                self.assertIn(rendered, result.stdout)
        self.assertEqual(result.stdout.count("[命令结果]"), 1)
        self.assertNotIn("完整尾部", result.stdout)
        self.assertIn("完整尾部", (self.last_run() / "terminal.log").read_text())
        self.assertIn("另一个错误", (self.last_run() / "events.jsonl").read_text())

    def test_claude_realtime_actions_show_model_tool_input_errors_and_usage(self):
        result = self.run_task("--engine", "claude", env={**self.env, "TEST_ENGINE_EVENT": "actions"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for rendered in (
            "[模型] 示例模型", "[说明] 先从项目文件排查", "[工具] Read｜文件 复现.png",
            "[工具] Grep｜目录 src｜匹配模式 错误｜输出模式 content", "[工具] Bash｜命令 pwd",
            "[工具失败] 拒绝执行", "[完成] 轮数 3｜token 输入 11，缓存命中 7，输出 5",
        ):
            with self.subTest(rendered=rendered):
                self.assertIn(rendered, result.stdout)
        self.assertEqual(self.state()["status"], "completed")

    def test_codex_dispatch_and_resume_accept_multiple_images(self):
        images = [self.task_file("截图 一.png", "示例"), self.task_file("截图二.png", "示例")]
        result = self.run_task("--image", images[0].relative_to(ROOT), "--image", images[1])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        expected = ["-i", str(images[0]), "-i", str(images[1]), "--", "-"]
        self.assertEqual(self.observed()["argv"][-len(expected):], expected)
        self.assertEqual(self.observed()["stdin"], TASK)

        result = self.run_task("--resume", "test-session", "--image", images[0], "--image", images[1], task=RESUME_EXAMPLE)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(self.observed()["argv"][-len(expected):], expected)
        self.assertEqual(self.observed()["stdin"], RESUMED)

    def test_codex_resume_reports_when_cli_cannot_attach_images(self):
        image = self.task_file("截图.png", "示例")
        result = self.run_task("--resume", "test-session", "--image", image, task=RESUME_EXAMPLE,
                               env={**self.env, "TEST_ENGINE_EVENT": "resume-no-image"})
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("续跑不支持 --image", result.stderr)
        self.assertEqual(self.runs(), [])

    def test_image_must_exist_and_be_a_readable_regular_file(self):
        fifo = self.fixture / "管道.png"
        os.mkfifo(fifo)
        for path in (self.fixture / "不存在.png", self.workspace, fifo):
            with self.subTest(path=path):
                result = self.run_task("--image", path)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("--image 必须指向存在的常规文件", result.stderr)
        if os.geteuid() != 0:
            unreadable = self.task_file("不可读.png", "示例")
            unreadable.chmod(0o000)
            result = self.run_task("--image", unreadable)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("无法读取 --image 文件", result.stderr)
        self.assertEqual(self.runs(), [])

    def test_claude_attaches_paths_without_editing_the_task(self):
        images = [self.task_file("工作 目录/截图 一.png", "示例"), self.task_file("工作 目录/截图二.png", "示例")]
        result = self.run_task("--engine", "claude", "--image", images[0], "--image", images[1])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        observed = self.observed()
        self.assertIn("--tools=Read,Glob,Grep", observed["argv"])
        self.assertNotIn("-i", observed["argv"])
        self.assertTrue(observed["stdin"].startswith(TASK))
        appendix = observed["stdin"][len(TASK):]
        self.assertIn("Read", appendix)
        for image in images:
            self.assertIn(str(image), appendix)
        self.assertEqual((self.last_run() / "task.md").read_bytes(), EXAMPLE.read_bytes())
        result = self.run_task("--engine", "claude", "--image", self.task_file("目录外.png", "示例"))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("Read 只能读取工作目录内", result.stderr)

    def test_search_is_an_explicit_opt_in(self):
        result = self.run_task("--search")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("--search", self.observed()["argv"])
        self.assertNotIn('web_search="disabled"', self.observed()["argv"])
        env = {**self.env, "COMMANDER_ENABLE_SEARCH": "1"}
        result = self.run_task(env=env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("--search", self.observed()["argv"])

    def test_extra_args_cannot_modify_security_parameters(self):
        blocked = (
            "-s", "-sdanger-full-access", "--sandbox=workspace-write", "--full-auto",
            "--dangerously-bypass-approvals-and-sandbox", "-a", "--ask-for-approval=never",
            "-c", '-c=sandbox_mode="danger-full-access"', "--config", "-C", "--cd",
            "--search", "--remote", "--permission-mode=bypassPermissions", "--", "--add-dir",
        )
        for flag in blocked:
            with self.subTest(flag=flag):
                result = self.run_task(f"--extra-arg={flag}")
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("拒绝透传引擎参数", result.stderr)
        self.assertEqual(self.runs(), [])

    def test_resume_applies_sandbox_and_cwd_before_resume_and_updates_index(self):
        self.assertEqual(self.run_task().returncode, 0)
        result = self.run_task("--resume", "test-session", "--mode", "workspace-write", task=RESUME_EXAMPLE)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        argv = self.observed()["argv"]
        i = argv.index("exec")
        self.assertEqual(argv[i:i + 7], ["exec", "-s", "workspace-write", "-C", str(self.workspace),
                                         "resume", "test-session"])
        self.assertEqual(self.observed()["stdin"], RESUMED)
        reverted = self.run_task("--resume", "test-session", "--previous-task-file", EXAMPLE)
        self.assertEqual(reverted.returncode, 2, reverted.stdout)
        self.assertIn("第 0 段只能", reverted.stderr)
        self.assertEqual(len(self.runs()), 2)

    def test_resuming_requires_real_id_and_previous_snapshot(self):
        for session in ("last", "../other", "unknown-session"):
            with self.subTest(session=session):
                result = self.run_task("--resume", session)
                self.assertEqual(result.returncode, 2, result.stdout)
        self.assertEqual(self.runs(), [])
        result = self.run_task("--resume", "test-session", "--previous-task-file", EXAMPLE, task=RESUME_EXAMPLE)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_previous_quote_cannot_be_deleted_rephrased_or_reformatted(self):
        original = self.task_file("原始.md", TASK.replace("\n", "\r\n"))
        self.assertEqual(self.run_task(task=original).returncode, 0)
        current = self.last_run()
        self.assertEqual((current / "task.md").read_bytes(), original.read_bytes())
        candidates = (
            TASK,
            TASK.replace("帮我核对这个插件在清单中声明的名称和版本。", "").replace("\n", "\r\n"),
            TASK.replace("名称和版本", "版本和名称", 1).replace("\n", "\r\n"),
            TASK.replace("。只读取", "。 只读取", 1).replace("\n", "\r\n"),
        )
        for text in candidates:
            modified = self.task_file("修改.md", text)
            result = self.run_task("--resume", "test-session", task=modified)
            self.assertEqual(result.returncode, 2, result.stdout)
            self.assertIn("第 0 段只能", result.stderr)
        appended = self.task_file("追加.md", RESUMED.replace("\n", "\r\n"))
        result = self.run_task("--resume", "test-session", task=appended)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_resume_with_index_rejects_a_different_work_directory(self):
        self.assertEqual(self.run_task().returncode, 0)
        result = self.run_task("--resume", "test-session", "--cwd", self.fixture, task=RESUME_EXAMPLE)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("工作目录与原会话不一致", result.stderr)

    def test_resume_updates_index_when_engine_omits_session_event(self):
        self.assertEqual(self.run_task().returncode, 0)
        env = {**self.env, "TEST_ENGINE_EVENT": "without-session-event"}
        result = self.run_task("--resume", "test-session", task=RESUME_EXAMPLE, env=env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        stale = self.run_task("--resume", "test-session")
        self.assertEqual(stale.returncode, 2, stale.stdout)

    def test_parallel_resumes_check_latest_snapshot_under_lock(self):
        self.assertEqual(self.run_task().returncode, 0)
        tasks = [
            self.task_file("方案甲.md", RESUMED),
            self.task_file("方案乙.md", RESUMED.replace("顺便确认", "改为检查", 1)),
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda task: self.run_task("--resume", "test-session", task=task), tasks))
        self.assertCountEqual([result.returncode for result in results], [0, 2])
        self.assertIn("第 0 段只能", next(result.stderr for result in results if result.returncode == 2))
        self.assertEqual(len(self.runs()), 2)

    def test_resume_rejects_an_engine_returning_another_session(self):
        self.assertEqual(self.run_task().returncode, 0)
        env = {**self.env, "TEST_SESSION": "wrong-session"}
        result = self.run_task("--resume", "test-session", task=RESUME_EXAMPLE, env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("会话 ID 与请求续跑的会话不一致", result.stdout)
        self.assertEqual(self.state()["status"], "failed")

    def test_private_files_and_report_permissions_after_recreation(self):
        result = self.run_task()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        for path in (self.logs, *self.logs.rglob("*")):
            expected = 0o700 if path.is_dir() else 0o600
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected, str(path))
        self.assertEqual({item.name for item in self.last_run().iterdir()},
                         {"task.md", "terminal.log", "events.jsonl", "report.md", "status.json"})

    def test_shared_existing_log_folder_is_rejected(self):
        self.logs.mkdir(parents=True, mode=0o755)
        self.logs.chmod(0o755)
        result = self.run_task()
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("数据目录须为私有目录", result.stderr)
        self.assertEqual(stat.S_IMODE(self.logs.stat().st_mode), 0o755)

    def test_parallel_runs_use_distinct_private_directories(self):
        def run(index):
            env = {**self.env, "TEST_SESSION": f"concurrent-{index}"}
            return self.run_task(env=env)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(run, range(6)))
        self.assertTrue(all(result.returncode == 0 for result in results), results)
        self.assertEqual(len(self.runs()), 6)
        for directory in self.runs():
            self.assertRegex(directory.name, r"^\d{8}T\d{6}\.\d{6}Z-[0-9a-f]{12}$")
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual((directory / "task.md").read_text(encoding="utf-8"), TASK)

    def test_log_dir_option_overrides_plugin_and_environment(self):
        self.env["PLUGIN_DATA"] = str(self.fixture / "plugin-data")
        default = self.run_task()
        self.assertEqual(default.returncode, 0, default.stderr + default.stdout)
        self.assertEqual(len(self.runs(self.fixture / "plugin-data/runs")), 1)
        explicit = self.fixture / "override"
        result = self.run_task("--log-dir", explicit)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(len(self.runs(explicit)), 1)
        self.assertEqual(self.runs(), [])

    def test_decision_marker_stops_stream_and_returns_structured_status(self):
        for scenario in ("plain", "assistant", "typed-message", "report", "claude-decision"):
            with self.subTest(scenario=scenario):
                env = {**self.env, "TEST_ENGINE_EVENT": scenario}
                engine = "claude" if scenario == "claude-decision" else "codex"
                result = self.run_task("--engine", engine, env=env)
                self.assertEqual(result.returncode, 42, result.stderr + result.stdout)
                self.assertIn("DECISION_NEEDED:", result.stdout)
                state = self.state()
                self.assertEqual(state["status"], "decision_needed")
                self.assertEqual(state["exit_code"], 42)
                self.assertTrue(state["decision"])
                self.assertEqual(state["session_id"], "test-session")
                receipt = (self.last_run() / "report.md").read_text(encoding="utf-8")
                self.assertIn(state["decision"], receipt)

    def test_decision_examples_and_command_output_do_not_stop_dispatch(self):
        for scenario in ("no-decision", "event", "json-plain"):
            with self.subTest(scenario=scenario):
                env = {**self.env, "TEST_ENGINE_EVENT": scenario}
                result = self.run_task(env=env)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertNotIn("[业务分叉]", result.stdout)
                self.assertEqual(self.state()["status"], "completed")
                self.assertIsNone(self.state()["decision"])

    def test_missing_receipt_is_created_with_private_permissions(self):
        result = self.run_task(env={**self.env, "TEST_ENGINE_EVENT": "missing-report"})
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(stat.S_IMODE((self.last_run() / "report.md").stat().st_mode), 0o600)

    def test_engine_exit_42_alone_is_not_a_business_decision(self):
        result = self.run_task(env={**self.env, "TEST_ENGINE_EXIT": "42"})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(self.state()["status"], "failed")
        self.assertEqual(self.state()["engine_exit_code"], 42)

    def test_claude_read_only_and_resume_use_restricted_file_tools(self):
        result = self.run_task("--engine", "claude")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        argv = self.observed()["argv"]
        self.assertIn("--restricted", argv)
        self.assertIn("plan", argv)
        self.assertIn("--tools=Read,Glob,Grep", argv)
        self.assertEqual(self.observed()["stdin"], TASK)
        result = self.run_task("--engine", "claude", "--mode", "workspace-write", "--resume",
                               "test-session", task=RESUME_EXAMPLE)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("acceptEdits", self.observed()["argv"])
        self.assertIn("--tools=Read,Glob,Grep,Edit,Write", self.observed()["argv"])
        self.assertIn("已检查 Claude 文件", (self.last_run() / "report.md").read_text(encoding="utf-8"))
        result = self.run_task("--engine", "claude", "--search")
        self.assertEqual(result.returncode, 2)


if __name__ == "__main__":
    unittest.main()
