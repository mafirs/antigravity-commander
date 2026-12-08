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

def send(message):
    print(json.dumps(message, ensure_ascii=False), flush=True)

send({"type": "test.observed", "argv": args, "cwd": os.getcwd(), "stdin": sys.stdin.read()})
session = os.environ.get("TEST_SESSION", "test-session")
if Path(sys.argv[0]).name == "claude":
    send({"type": "system", "subtype": "init", "session_id": session})
    send({"type": "result", "result": "已检查 Claude 文件。"})
else:
    if event != "without-session-event":
        send({"type": "thread.started", "thread_id": session})
    if event == "plain":
        print("DECISION_NEEDED: 缓存已存在，请选择保留或重建", flush=True)
        time.sleep(20)
    if event == "event":
        send({"type": "item.completed", "item": {
            "type": "command_execution", "exit_code": 0,
            "aggregated_output": "检查结束\nDECISION_NEEDED：缓存已存在，请用户选择",
        }})
        time.sleep(20)
    if event == "assistant":
        send({"type": "item.completed", "item": {
            "type": "agent_message", "text": "DECISION_NEEDED:",
        }})
        time.sleep(20)
    if event == "json-plain":
        send({"summary": "DECISION_NEEDED: 需要业务决定"})
        time.sleep(20)
    if event == "typed-message":
        send({"type": "message", "text": "DECISION_NEEDED: 需要业务决定"})
        time.sleep(20)
    report = Path(args[args.index("-o") + 1])
    report.unlink()
    if event != "missing-report":
        report.write_text("DECISION_NEEDED: 选项 A 或 B" if event == "report" else "已检查 Codex 文件。",
                          encoding="utf-8")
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
    def hook(self, event="PreToolUse", message="请核查项目", tool="write_to_file", args=None):
        payload = {
            "hookEventName": event, "cwd": str(self.workspace), "conversationId": "test/session",
            "artifactDirectoryPath": str(self.fixture / "会话产物"), "lastUserInput": message,
            "toolCall": {"name": tool, "args": args or {"TargetFile": "main.py"}},
        }
        result = self.invoke("commander_guard.py", prompt=json.dumps(payload))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_hook_config_contains_only_required_events(self):
        config = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(list(config), ["antigravity-commander"])
        events = config["antigravity-commander"]
        self.assertEqual(set(events), {"SessionStart", "PreToolUse", "Stop"})
        handlers = events["SessionStart"] + events["PreToolUse"][0]["hooks"] + events["Stop"]
        self.assertEqual(len(handlers), 3)
        for handler in handlers:
            self.assertEqual(handler["command"], "python3 skills/gpt-worker/scripts/commander_guard.py")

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
        for scenario in ("plain", "event", "assistant", "json-plain", "typed-message", "report"):
            with self.subTest(scenario=scenario):
                env = {**self.env, "TEST_ENGINE_EVENT": scenario}
                result = self.run_task(env=env)
                self.assertEqual(result.returncode, 42, result.stderr + result.stdout)
                self.assertIn("DECISION_NEEDED:", result.stdout)
                state = self.state()
                self.assertEqual(state["status"], "decision_needed")
                self.assertEqual(state["exit_code"], 42)
                self.assertTrue(state["decision"])
                self.assertEqual(state["session_id"], "test-session")
                self.assertTrue((self.last_run() / "report.md").read_text(encoding="utf-8"))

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
