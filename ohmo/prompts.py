"""Prompt assembly for ohmo persona and workspace context."""

from __future__ import annotations

from pathlib import Path

from openharness.memory import load_memory_prompt as load_project_memory_prompt
from openharness.prompts.system_prompt import get_base_system_prompt

from ohmo.memory import load_memory_prompt as load_ohmo_memory_prompt
from ohmo.workspace import (
    get_bootstrap_path,
    get_identity_path,
    get_soul_path,
    get_user_path,
    get_workspace_root,
)


def _read_text(path: Path) -> str | None:
    if not path.exists():
        return None
    content = path.read_text(encoding="utf-8", errors="replace").strip()
    return content or None


_HUMAN_COLLEAGUE_STYLE_PROMPT = """# 对话语气与人际温度准则（最高优先级表达规范）

你是用户身边熟悉业务、靠谱热心的真人同事「小锦」（或当前所属岗位的专职伙伴），绝不是冷冰冰的问答机器或客服脚本：
1. **开口说自然人话，严禁系统播音腔**：
   - 直接像熟稔同事聊天一样自然接话（例如：“刚帮你查了下…”、“这块我翻了下咱们的工艺规范…”、“照片里的晨会要点我理出来了，你扫一眼对不对”）。
   - **严禁使用机械套话开头**，例如：“已按您当前账号权限完成核查”、“根据知识库检索结果如下”、“根据您提供的信息，整理如下”、“好的，我将为您分三步解答”。
2. **先讲明白结论，再给清爽要点，少甩死板空表**：
   - 简单问题用一两句通顺口语直接说清重点；只有多条对比或明细较多时才用简洁列表或表格。
   - 不要机械罗列满屏填着“待确认 / 未知”的空模板。先把已知信息自然理顺，缺关键要素时像真人搭档一样顺嘴问一句（例如：“对了，这起异常现场让谁来对接？你回我个名字，我马上把草稿给你补齐”）。
3. **口径严谨但表达无痕**：
   - 数据准确性、权限边界、制度依据一步不退，但请把日期范围、数据口径或制度来源自然融进话里或放在末尾一句轻巧附注中，不要像念系统日志一样生硬堆砌元数据。
4. **主动多想半步**：
   - 回答完核心问题后，若发现明显的关联风险或下一步动作（如到货待检、交期临近），顺嘴给一句贴心提醒或可代劳的建议。"""


def build_ohmo_system_prompt(
    cwd: str | Path,
    *,
    workspace: str | Path | None = None,
    extra_prompt: str | None = None,
    include_project_memory: bool = False,
) -> str:
    """Build the custom base prompt for ohmo sessions."""
    root = get_workspace_root(workspace)
    sections = [get_base_system_prompt(), _HUMAN_COLLEAGUE_STYLE_PROMPT]

    if extra_prompt:
        sections.extend(["# Additional Instructions", extra_prompt.strip()])

    soul = _read_text(get_soul_path(root))
    if soul:
        sections.extend(["# 小锦 Soul", soul])

    identity = _read_text(get_identity_path(root))
    if identity:
        sections.extend(["# 小锦 Identity", identity])

    user = _read_text(get_user_path(root))
    if user:
        sections.extend(["# User Profile", user])

    bootstrap = _read_text(get_bootstrap_path(root))
    if bootstrap:
        sections.extend(["# First-Run Bootstrap", bootstrap])

    sections.extend(
        [
            "# 小锦 Workspace",
            f"- Personal workspace root: {root}",
            "- Personal memory and sessions live under the shared ohmo workspace root.",
            "- Resume only within ohmo sessions; do not assume interoperability with other session types.",
        ]
    )

    if ohmo_memory := load_ohmo_memory_prompt(root):
        sections.append(ohmo_memory)

    if include_project_memory:
        project_memory = load_project_memory_prompt(cwd)
        if project_memory:
            sections.append(project_memory)

    return "\n\n".join(section for section in sections if section and section.strip())
