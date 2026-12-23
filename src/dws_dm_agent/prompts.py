from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Mapping


_PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
# include 单独匹配，避免和变量占位符混在一起：
# {{include:rules/code-change.md}} 里的冒号和路径不是合法变量名。
_INCLUDE = re.compile(r"\{\{include:([^}]+)\}\}")

STAGE_PROMPT_VARIABLES = frozenset(
    {
        "self_name", "self_alias", "agent_name", "worker_name", "contact_name",
        "contact_alias", "contact_user_id", "contact_open_dingtalk_id",
        # conversation_kind 区分单聊与群聊；group_reminder 只在群聊时非空，
        # 承载「回复全群可见」这类只在群里成立的约束，单聊时渲染成空行。
        "conversation_kind", "group_reminder",
        # console_reminder 只在「控制台群」非空：那种群里提问的人就是本人，
        # 回复不需要对外客套，也不该自称是替谁办事。
        "console_reminder",
        "session_id", "prior_attempt",
        # project_root 是 agent 的 cwd（沙盒内主项目）；projects_json 只含
        # 该联系人自己负责的项目。刻意不暴露 workspace_root / worktree_root：
        # 它们是容器路径，写进提示词等于提示模型去浏览别的项目。
        "project_root", "projects_json", "delivery_dir", "recent_context_json",
        "current_messages_json", "active_tasks_json", "now",
    }
)
SUPPLEMENT_PROMPT_VARIABLES = frozenset(
    {
        "supplement_messages_json", "session_id", "contact_name",
        "contact_alias", "self_name", "conversation_kind",
    }
)

# 缺失时可以安全渲染成空串的变量：它们承载的是「补充说明」而不是事实。
# 缺一句群聊提醒会让措辞差一点，但不该让整轮回复直接失败——10-28 那天就是
# 因为 group_reminder 没传进渲染，连续 4 次「处理过程中发生异常，未完成回复」。
SOFT_MISSING_VARIABLES = frozenset(
    {
        "group_reminder",
        "console_reminder",
        "prior_attempt",
        "projects_json",
        "recent_context_json",
        "active_tasks_json",
    }
)


def expand_includes(template: str, base_dir: Path, *, _depth: int = 0) -> str:
    """把 {{include:相对路径}} 展开成文件内容。

    规则按主题拆成多个文件，主模板只保留骨架和拼装顺序。
    缺文件时直接抛错而不是渲染成空串：少一条规则和少一个占位符不一样，
    前者会让模型带着不完整的约束开始工作，出问题还看不出原因。
    """
    if _depth > 3:
        raise ValueError("prompt include nested too deeply")

    def replace(match: re.Match[str]) -> str:
        relative = match.group(1).strip()
        path = (base_dir / relative).resolve()
        # 只允许读 base_dir 下面的文件，防止写错路径把系统文件塞进提示词
        if base_dir.resolve() not in path.parents:
            raise ValueError(f"prompt include escapes base dir: {relative}")
        if not path.is_file():
            raise FileNotFoundError(f"prompt include not found: {relative}")
        return expand_includes(
            path.read_text(encoding="utf-8"), path.parent, _depth=_depth + 1
        ).strip()

    return _INCLUDE.sub(replace, template)


def render_prompt(template: str, variables: Mapping[str, Any]) -> str:
    """渲染模板。

    缺失的变量分两类处理：
      - SOFT_MISSING_VARIABLES 里的，渲染成空串（调用方会记一条 warning）；
      - 其余照旧抛错，因为它们缺失意味着上下文本身没准备好，静默继续会
        让模型在缺事实的情况下作答。
    """
    present = set(_PLACEHOLDER.findall(template))
    missing = sorted(present - set(variables))
    if missing:
        hard = [name for name in missing if name not in SOFT_MISSING_VARIABLES]
        if hard:
            raise ValueError(f"missing prompt variables: {', '.join(hard)}")
        logging.getLogger(__name__).warning(
            "prompt rendered with empty soft variables: %s", ", ".join(missing)
        )
    return _PLACEHOLDER.sub(lambda match: str(variables.get(match.group(1), "")), template)


def validate_template_variables(template: str, allowed: frozenset[str]) -> None:
    unknown = sorted(set(_PLACEHOLDER.findall(template)) - allowed)
    if unknown:
        raise ValueError(f"unsupported prompt variables: {', '.join(unknown)}")
