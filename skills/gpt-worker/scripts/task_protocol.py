"""验证派工单的 Markdown 结构，并保留第 0 段原始字符。"""

import re
from pathlib import Path


HEADING = re.compile(r"^##[ \t]+([0-9]+)\.(?:[ \t].*)?$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
OBVIOUS_PLACEHOLDER = re.compile(
    r"(?i)(?:tbd|todo|n\s*/\s*a|none|null|待定|待补充|待填写|待确认|占位符?|"
    r"(?:请)?(?:在此)?(?:填写|粘贴|填入|补充)(?:内容|说明|用户原话|目标)?|"
    r"insert here|placeholder|x{2,}|示例)"
)
BRACKET_PLACEHOLDER = re.compile(r"<[^<>]+>|\[[^\[\]]+\](?!\()|\{[^{}]+\}|【[^】]+】|（[^）]+）")


def has_content(body):
    for line in re.sub(r"<!--.*?-->", "", body, flags=re.S).splitlines():
        if FENCE.fullmatch(line):
            continue
        line = re.sub(r"^\s*(?:[-*+>]\s+|\d+[.)]\s+)*", "", line)
        line = line.strip(" *#`~_.。:：…\t")
        # 排除“目标：<填入目标>”等仅含标签和占位符的行。
        _, separator, tail = line.partition("：")
        if not separator:
            _, separator, tail = line.partition(":")
        if separator and (
            BRACKET_PLACEHOLDER.fullmatch(tail.strip()) or OBVIOUS_PLACEHOLDER.fullmatch(tail.strip())
        ):
            continue
        if BRACKET_PLACEHOLDER.fullmatch(line) or OBVIOUS_PLACEHOLDER.fullmatch(line):
            continue
        if any(char.isalnum() for char in line):
            return True
    return False


def user_quote(text):
    sections = []
    fence = None
    offset = 0
    # 只以 CRLF、LF 或 CR 划分行，保留原文中的其他 Unicode 字符。
    for line in re.findall(r"[^\r\n]*(?:\r\n|\r|\n|\Z)", text):
        value = line.rstrip("\r\n")
        delimiter = FENCE.fullmatch(value)
        if delimiter:
            marks, suffix = delimiter.groups()
            if fence is None:
                fence = marks
            elif marks[0] == fence[0] and len(marks) >= len(fence) and not suffix.strip():
                fence = None
        elif fence is None and (heading := HEADING.fullmatch(value)):
            sections.append((heading[1], offset, offset + len(line)))
        offset += len(line)

    if [number for number, _, _ in sections] != list("012345"):
        raise ValueError("派工单必须按顺序各含一段 Markdown 标题（## 0. 至 ## 5.）")
    if text[:sections[0][1]].strip():
        raise ValueError("派工单必须从第 0 段开始")
    bodies = [
        text[end:sections[index + 1][1] if index < 5 else len(text)]
        for index, (_, _, end) in enumerate(sections)
    ]
    for index, body in enumerate(bodies):
        if not has_content(body):
            raise ValueError(f"派工单第 {index} 段为空或仅包含占位符")
    return bodies[0]


def read_task(path):
    # Path.read_text 会转换换行符，续跑比较需要保留原样。
    return Path(path).read_bytes().decode("utf-8")
