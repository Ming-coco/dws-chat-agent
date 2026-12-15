from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
from datetime import datetime, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from typing import Any, Callable, ContextManager, Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

from .prompts import (
    STAGE_PROMPT_VARIABLES,
    SUPPLEMENT_PROMPT_VARIABLES,
    expand_includes,
    validate_template_variables,
)
from .runners.runtime import AgentRuntime, SUPPORTED_PROTOCOLS
from . import sandbox



LOG = logging.getLogger("dws-chat-agent")

class ConfigBusyError(RuntimeError):
    pass


class ConfigConflictError(RuntimeError):
    pass


_PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
# 和 prompts.expand_includes 用同一个语法；这里只用来列出子文件供设置页编辑。
_INCLUDE_PATTERN = re.compile(r"\{\{include:([^}]+)\}\}")


def _count_pending(database: Path) -> int:
    """还没处理完的待审核条数。

    首页要显示这个数字，所以放在 snapshot 里一起轮询，省一次请求。
    表不存在或读失败都当 0——看板不该因为这块查不出来就不显示。
    """
    try:
        import sqlite3

        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=5)
        try:
            row = connection.execute(
                "SELECT COUNT(*) FROM pending_messages WHERE status = 'pending'"
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            connection.close()
    except Exception:  # noqa: BLE001
        return 0


def _skill_description(text: str) -> str:
    """取 SKILL.md 头部 front matter 里的 description。

    pi 靠这段文字判断该不该读这个 skill，设置页也拿它当摘要。
    """
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip()
    return ""


_DEFAULT_PROTOCOLS = {
    "codex": "codex-app-server",
    "claude": "claude-stream-json",
    "claude-code": "claude-stream-json",
    "pi": "pi-rpc",
}
_PROFILE_FIELDS = {
    "driver",
    "protocol",
    "command",
    "model",
    "reasoning_effort",
    "read_only",
    "timeout_seconds",
}
_STAGE_FIELDS = {"label", "agent", "prompt"}
_AUTO_FIELDS = {
    "ack_enabled",
    "ack",
    "progress_enabled",
    "max_progress_updates",
}
_ACK_VARIABLES = frozenset(
    {"request_count", "contact_name", "contact_alias", "self_name"}
)


class AgentConfigStore:
    """Safe, revisioned editor for public agent/workflow/prompt configuration."""

    def __init__(
        self,
        config_path: Path,
        workspace_root: Path,
        *,
        on_apply: Callable[[Mapping[str, Any]], None] | None = None,
        is_idle: Callable[[], bool] | None = None,
        mutation_lock: ContextManager[None] | None = None,
        contacts: Sequence[Mapping[str, Any]] = (),
        groups: Sequence[Mapping[str, Any]] = (),
    ) -> None:
        self.config_path = config_path.resolve()
        self.config_dir = self.config_path.parent
        self.workspace_root = workspace_root.resolve()
        self.on_apply = on_apply
        self.is_idle = is_idle or (lambda: True)
        self._contacts = self._merge_contacts(contacts, allow_empty=True)
        self._groups = self._merge_groups(list(groups), allow_empty=True)
        self._lock = threading.Lock()
        self._mutation_lock = mutation_lock or threading.RLock()

    def _revision(self, raw_bytes: bytes, workflows: Mapping[str, Any]) -> str:
        """把 config.json 和它引用的提示词文件一起算进版本号。

        设置页会把提示词正文整份读进内存，保存时再整份写回。如果版本号只覆盖
        config.json，那么「页面打开后、保存前」有人直接改了 prompts/*.md，
        页面上那份旧正文就会把新改动覆盖掉，而且表面上没有任何冲突提示。
        （真实发生过：在设置页移除白名单，把刚加的提示词规则冲回了旧版本。）
        """
        digest = hashlib.sha256(raw_bytes)
        for text_path in sorted(self._prompt_kinds(workflows)):
            path = self._editable_prompt_path(text_path)
            if path is None:
                continue
            digest.update(b"\0" + str(path).encode("utf-8") + b"\0")
            try:
                digest.update(path.read_bytes())
            except OSError:
                digest.update(b"<missing>")
        return digest.hexdigest()

    def snapshot(self) -> dict[str, Any]:
        raw_bytes = self.config_path.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("config root must be an object")
        agents: dict[str, dict[str, Any]] = {}
        for raw_name, raw_profile in raw.get("agents", {}).items():
            if not isinstance(raw_profile, Mapping):
                continue
            name = str(raw_name)
            command = raw_profile.get("command")
            if not isinstance(command, list):
                command = [str(raw_profile.get("binary") or raw_profile.get("driver") or "")]
            agents[name] = {
                "driver": str(raw_profile.get("driver") or ""),
                "protocol": str(
                    raw_profile.get("protocol")
                    or _DEFAULT_PROTOCOLS.get(
                        str(raw_profile.get("driver") or "").lower(), ""
                    )
                ),
                "command": [str(item) for item in command],
                "model": str(raw_profile.get("model") or ""),
                "reasoning_effort": str(raw_profile.get("reasoning_effort") or ""),
                "read_only": bool(raw_profile.get("read_only", False)),
                "timeout_seconds": float(raw_profile.get("timeout_seconds", 60)),
            }
        workflows = self._public_workflows(raw.get("workflows", {}))
        raw_contacts = raw.get("contacts")
        contacts = self._merge_contacts(
            raw_contacts if isinstance(raw_contacts, list) else self._contacts,
            allow_empty=True,
        )
        prompts: dict[str, str] = {}
        locked_prompts: list[str] = []
        # include 进去的子文件单独返回：主文件里只有 {{include:...}} 指令，
        # 直接展示出来是一堆占位符，看不到实际规则；但也不能把子文件内容
        # 展开进主文件，否则保存一次就把拆分结构写死了。
        prompt_includes: dict[str, list[dict[str, str]]] = {}
        for text_path in sorted(self._prompt_kinds(workflows)):
            path = self._editable_prompt_path(text_path)
            if path is None:
                locked_prompts.append(text_path)
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except OSError:
                content = ""
            prompts[text_path] = content
            children: list[dict[str, str]] = []
            for relative in _INCLUDE_PATTERN.findall(content):
                child = (path.parent / relative.strip()).resolve()
                try:
                    child.relative_to(self.config_dir)
                except ValueError:
                    # 指到配置目录外的 include 不展示也不允许编辑
                    continue
                if not child.is_file():
                    children.append({"path": relative.strip(), "content": "", "missing": "1"})
                    continue
                try:
                    children.append(
                        {"path": relative.strip(), "content": child.read_text(encoding="utf-8")}
                    )
                except OSError:
                    children.append({"path": relative.strip(), "content": ""})
            if children:
                prompt_includes[text_path] = children

        # 按需加载的 skill：pi 只把名字和描述列进提示词，正文在被匹配时才读。
        # 这里把它们一并回给设置页，否则页面上看不到这部分规则。
        prompt_skills: list[dict[str, str]] = []
        skills_root = self.config_dir / "prompts" / "skills"
        if skills_root.is_dir():
            for entry in sorted(skills_root.iterdir()):
                skill_file = entry / "SKILL.md"
                if not entry.is_dir() or not skill_file.is_file():
                    continue
                try:
                    text = skill_file.read_text(encoding="utf-8")
                except OSError:
                    continue
                prompt_skills.append(
                    {
                        "name": entry.name,
                        "path": f"prompts/skills/{entry.name}/SKILL.md",
                        "description": _skill_description(text),
                        "content": text,
                    }
                )
        return {
            "revision": self._revision(raw_bytes, workflows),
            "supportedProtocols": list(SUPPORTED_PROTOCOLS),
            "agents": agents,
            "workflows": workflows,
            "dws": {
                "ai_tag": bool(raw.get("dws", {}).get("ai_tag", False))
                if isinstance(raw.get("dws"), Mapping)
                else False,
            },
            "contacts": contacts,
            "groups": self._merge_groups(raw.get("groups"), allow_empty=True),
            "prompts": prompts,
            "promptIncludes": prompt_includes,
            "promptSkills": prompt_skills,
            "lockedPrompts": locked_prompts,
        }

    def save(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise ValueError("configuration payload must be an object")
        with self._lock, self._mutation_lock:
            if not self.is_idle():
                raise ConfigBusyError("有会话正在执行或排队，请空闲后再保存配置")
            current_bytes = self.config_path.read_bytes()
            current = json.loads(current_bytes.decode("utf-8"))
            if not isinstance(current, dict):
                raise ValueError("config root must be an object")
            # 版本号要比对的不仅是 config.json，还有提示词文件——否则页面里那份
            # 旧提示词会在保存时静默盖掉别人刚做的修改。
            current_revision = self._revision(
                current_bytes, self._public_workflows(current.get("workflows", {}))
            )
            if str(payload.get("revision") or "") != current_revision:
                raise ConfigConflictError("配置或提示词已被其他操作修改，请重新载入后再保存")
            candidate = copy.deepcopy(current)
            candidate["agents"] = self._merge_agents(
                current.get("agents", {}), payload.get("agents")
            )
            candidate["workflows"] = self._merge_workflows(
                current.get("workflows", {}), payload.get("workflows")
            )
            candidate["dws"] = self._merge_dws(
                current.get("dws", {}), payload.get("dws")
            )
            candidate["contacts"] = self._merge_contacts(
                payload.get("contacts"), allow_empty=True
            )
            candidate["groups"] = self._merge_groups(
                payload.get("groups", current.get("groups", [])),
                allow_empty=True,
            )
            # 单聊和群聊可以只留一类，但不能两类都空 —— 那样服务没有任何监听目标。
            if not candidate["contacts"] and not candidate["groups"]:
                raise ValueError("至少保留一个单聊联系人或一个群聊")
            # 子文件先落盘：主文件的 include 是展开读盘的，
            # 顺序反了会拿旧内容去校验，改完立刻报变量错误。
            include_updates = self._validated_include_updates(
                candidate["workflows"], payload.get("promptIncludes", {}), payload.get("prompts", {})
            )
            prompt_updates = self._validated_prompt_updates(
                candidate["workflows"], payload.get("prompts", {})
            )
            skill_updates = self._validated_skill_updates(payload.get("promptSkills", []))
            self._validate_candidate(candidate)

            originals = {
                path: (path.read_bytes() if path.exists() else None)
                for path in {**include_updates, **prompt_updates, **skill_updates}
            }
            try:
                for path, content in include_updates.items():
                    self._atomic_write(path, content.encode("utf-8"))
                for path, content in skill_updates.items():
                    self._atomic_write(path, content.encode("utf-8"))
                for path, content in prompt_updates.items():
                    self._atomic_write(path, content.encode("utf-8"))
                serialized = (
                    json.dumps(candidate, ensure_ascii=False, indent=2) + "\n"
                ).encode("utf-8")
                self._atomic_write(self.config_path, serialized)
                if self.on_apply is not None:
                    self.on_apply(candidate)
            except Exception:
                self._atomic_write(self.config_path, current_bytes)
                for path, content in originals.items():
                    if content is None:
                        path.unlink(missing_ok=True)
                    else:
                        self._atomic_write(path, content)
                raise
            return self.snapshot()

    @staticmethod
    def _public_workflows(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            return {"active": "", "presets": {}}
        public: dict[str, Any] = {
            "active": str(value.get("active") or ""),
            "presets": {},
        }
        presets = value.get("presets", {})
        if not isinstance(presets, Mapping):
            return public
        for raw_name, raw_preset in presets.items():
            if not isinstance(raw_preset, Mapping):
                continue
            preset: dict[str, Any] = {
                "supplement_strategy": str(
                    raw_preset.get("supplement_strategy") or "steer"
                ),
                "supplement_prompt": str(
                    raw_preset.get("supplement_prompt") or ""
                ),
                "auto_messages": {
                    key: copy.deepcopy(item)
                    for key, item in (
                        raw_preset.get("auto_messages", {}).items()
                        if isinstance(raw_preset.get("auto_messages"), Mapping)
                        else []
                    )
                    if key in _AUTO_FIELDS
                },
            }
            for stage_name in ("front", "worker"):
                raw_stage = raw_preset.get(stage_name)
                if not isinstance(raw_stage, Mapping):
                    continue
                preset[stage_name] = {
                    key: copy.deepcopy(item)
                    for key, item in (
                        raw_stage.items() if isinstance(raw_stage, Mapping) else []
                    )
                    if key in _STAGE_FIELDS
                }
            public["presets"][str(raw_name)] = preset
        return public

    @staticmethod
    def _merge_dws(current: Any, submitted: Any) -> dict[str, Any]:
        current = current if isinstance(current, Mapping) else {}
        merged = copy.deepcopy(dict(current))
        if isinstance(submitted, Mapping) and "ai_tag" in submitted:
            merged["ai_tag"] = bool(submitted["ai_tag"])
        return merged

    @staticmethod
    def _merge_contacts(
        submitted: Any, *, allow_empty: bool = False
    ) -> list[dict[str, Any]]:
        if not isinstance(submitted, Sequence) or isinstance(submitted, (str, bytes)):
            raise ValueError("contacts must be a list")
        contacts: list[dict[str, Any]] = []
        for item in submitted:
            if not isinstance(item, Mapping):
                raise ValueError("contact must be an object")
            contact: dict[str, Any] = {
                "alias": str(item.get("alias") or "").strip(),
                "display_name": str(item.get("display_name") or "").strip(),
                "user_id": str(item.get("user_id") or "").strip(),
                "open_dingtalk_id": str(item.get("open_dingtalk_id") or "").strip(),
            }
            limits = {
                "alias": 80,
                "display_name": 120,
                "user_id": 512,
                "open_dingtalk_id": 512,
            }
            if any(
                len(value) > limits[key]
                or any(ord(char) < 32 for char in value)
                for key, value in contact.items()
            ) or not all(
                contact[key] for key in ("alias", "display_name", "open_dingtalk_id")
            ):
                raise ValueError("contact fields are missing or invalid")
            contact["projects"] = AgentConfigStore._merge_projects(
                item.get("projects")
            )
            # 「是否自动回复」开关：bool 不能走上面的长度/控制字符校验，
            # 所以放在校验之后单独归一。缺省开启，老配置无需修改。
            contact["reply_enabled"] = bool(item.get("reply_enabled", True))
            contacts.append(contact)
        if not contacts and not allow_empty:
            raise ValueError("at least one whitelist contact is required")
        if len(contacts) > 100:
            raise ValueError("contact whitelist cannot exceed 100 users")
        for key in ("alias", "user_id", "open_dingtalk_id"):
            values = [item[key] for item in contacts if item[key]]
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate contact {key}")
        return contacts

    @staticmethod
    def _merge_groups(
        submitted: Any, *, allow_empty: bool = False
    ) -> list[dict[str, Any]]:
        """群聊目标：只认 openConversationId，群没有 userId。

        allowed_senders 留空表示群内任何人 @ 都响应；填了就只认这些人。
        """
        if submitted is None:
            if allow_empty:
                return []
            raise ValueError("groups must be a list")
        if not isinstance(submitted, Sequence) or isinstance(submitted, (str, bytes)):
            raise ValueError("groups must be a list")
        groups: list[dict[str, Any]] = []
        for item in submitted:
            if not isinstance(item, Mapping):
                raise ValueError("group must be an object")
            alias = str(item.get("alias") or "").strip()
            conversation_id = str(
                item.get("open_conversation_id") or item.get("conversation_id") or ""
            ).strip()
            display_name = str(
                item.get("display_name") or item.get("title") or alias
            ).strip()
            if not alias or not conversation_id:
                raise ValueError("group alias and open_conversation_id are required")
            if len(alias) > 80 or len(display_name) > 120 or len(conversation_id) > 512:
                raise ValueError(f"group fields are too long: {alias}")
            if any(ord(char) < 32 for char in alias + conversation_id):
                raise ValueError(f"group fields contain control characters: {alias}")
            groups.append(
                {
                    "alias": alias,
                    "display_name": display_name,
                    "open_conversation_id": conversation_id,
                    "projects": AgentConfigStore._merge_projects(
                        item.get("projects")
                    ),
                    "allowed_senders": AgentConfigStore._merge_senders(
                        item.get("allowed_senders")
                    ),
                    # 控制台开关必须原样保留：设置页不认识这个字段，丢掉它
                    # 会让「直接说话就响应」在每次保存后静默失效。
                    "console": bool(item.get("console", False)),
                    "self_mention": bool(item.get("self_mention", False)),
                    # 同上：设置页新增的「是否自动回复」开关，必须原样保留并
                    # 回写，否则每次保存都会把它抹回默认（开着）。
                    "reply_enabled": bool(item.get("reply_enabled", True)),
                }
            )
        if len(groups) > 100:
            raise ValueError("group list cannot exceed 100 entries")
        for key in ("alias", "open_conversation_id"):
            values = [item[key] for item in groups if item[key]]
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate group {key}")
        return groups

    @staticmethod
    def _merge_senders(submitted: Any) -> list[str]:
        """群里允许触发的人：openDingTalkId 或显示名，留空表示不限。"""
        if submitted is None:
            return []
        if isinstance(submitted, str):
            submitted = [submitted]
        if not isinstance(submitted, Sequence):
            raise ValueError("allowed_senders must be a list")
        if len(submitted) > 200:
            raise ValueError("a group cannot whitelist more than 200 senders")
        senders: list[str] = []
        for entry in submitted:
            if not isinstance(entry, str):
                raise ValueError("allowed sender must be a string")
            value = entry.strip()
            if not value:
                continue
            if len(value) > 512 or any(ord(char) < 32 for char in value):
                raise ValueError(f"invalid allowed sender: {entry!r}")
            if value not in senders:
                senders.append(value)
        return senders

    @staticmethod
    def _merge_projects(submitted: Any) -> list[str]:
        """项目名只能是 workspace_root 下的单层目录名，禁止路径与保留名。"""
        if submitted is None:
            return []
        if isinstance(submitted, str):
            submitted = [submitted]
        if not isinstance(submitted, Sequence):
            raise ValueError("contact projects must be a list")
        if len(submitted) > 20:
            raise ValueError("a contact cannot own more than 20 projects")
        names: list[str] = []
        for entry in submitted:
            if not isinstance(entry, str):
                raise ValueError("project name must be a string")
            name = sandbox.normalize_project_name(entry)
            if name is None:
                raise ValueError(
                    f"invalid project name (single directory, no path separators): {entry!r}"
                )
            if name not in names:
                names.append(name)
        return names

    @staticmethod
    def _merge_agents(current: Any, submitted: Any) -> dict[str, Any]:
        if not isinstance(submitted, Mapping) or not submitted:
            raise ValueError("at least one agent profile is required")
        current = current if isinstance(current, Mapping) else {}
        merged: dict[str, Any] = {}
        for raw_name, raw_profile in submitted.items():
            name = str(raw_name)
            if not _PROFILE_NAME.fullmatch(name):
                raise ValueError(f"invalid agent profile name: {name}")
            if not isinstance(raw_profile, Mapping):
                raise ValueError(f"agent profile must be an object: {name}")
            profile = copy.deepcopy(
                current.get(name, {}) if isinstance(current.get(name), Mapping) else {}
            )
            for key in _PROFILE_FIELDS:
                if key in raw_profile:
                    profile[key] = copy.deepcopy(raw_profile[key])
            command = profile.get("command")
            if (
                not isinstance(command, list)
                or not command
                or len(command) > 32
                or any(
                    not isinstance(item, str)
                    or not item.strip()
                    or len(item) > 2048
                    or "\x00" in item
                    or "\n" in item
                    for item in command
                )
            ):
                raise ValueError(f"agent command is invalid: {name}")
            protocol = str(profile.get("protocol") or "")
            if protocol not in SUPPORTED_PROTOCOLS:
                raise ValueError(f"unsupported agent protocol: {protocol or name}")
            timeout = float(profile.get("timeout_seconds", 60))
            if timeout < 0 or timeout > 86400:
                raise ValueError(f"agent timeout must be between 0 and 86400: {name}")
            profile["timeout_seconds"] = int(timeout) if timeout.is_integer() else timeout
            profile["driver"] = str(profile.get("driver") or "custom")[:80]
            profile["model"] = str(profile.get("model") or "")[:200]
            profile["reasoning_effort"] = str(
                profile.get("reasoning_effort") or ""
            )[:80]
            profile["read_only"] = bool(profile.get("read_only", False))
            profile.pop("binary", None)
            merged[name] = profile
        return merged

    @classmethod
    def _merge_workflows(cls, current: Any, submitted: Any) -> dict[str, Any]:
        if not isinstance(submitted, Mapping):
            raise ValueError("workflows configuration must be an object")
        current = current if isinstance(current, Mapping) else {}
        raw_presets = submitted.get("presets")
        if not isinstance(raw_presets, Mapping) or not raw_presets:
            raise ValueError("at least one workflow preset is required")
        current_presets = current.get("presets", {})
        current_presets = current_presets if isinstance(current_presets, Mapping) else {}
        presets: dict[str, Any] = {}
        for raw_name, raw_preset in raw_presets.items():
            name = str(raw_name)
            if not _PROFILE_NAME.fullmatch(name):
                raise ValueError(f"invalid workflow preset name: {name}")
            if not isinstance(raw_preset, Mapping):
                raise ValueError(f"workflow preset must be an object: {name}")
            preset = copy.deepcopy(
                current_presets.get(name, {})
                if isinstance(current_presets.get(name), Mapping)
                else {}
            )
            preset["supplement_strategy"] = str(
                raw_preset.get("supplement_strategy") or "steer"
            )
            preset["supplement_prompt"] = str(
                raw_preset.get("supplement_prompt") or ""
            )
            raw_auto = raw_preset.get("auto_messages", {})
            if not isinstance(raw_auto, Mapping):
                raise ValueError(f"workflow auto_messages must be an object: {name}")
            auto = copy.deepcopy(
                preset.get("auto_messages", {})
                if isinstance(preset.get("auto_messages"), Mapping)
                else {}
            )
            for key in _AUTO_FIELDS:
                if key in raw_auto:
                    auto[key] = copy.deepcopy(raw_auto[key])
            auto.pop("progress", None)
            auto.pop("progress_interval_seconds", None)
            validate_template_variables(str(auto.get("ack") or ""), _ACK_VARIABLES)
            preset["auto_messages"] = auto
            for stage_name in ("front", "worker"):
                raw_stage = raw_preset.get(stage_name)
                if not isinstance(raw_stage, Mapping):
                    if stage_name == "front":
                        preset.pop("front", None)
                        continue
                    raise ValueError(f"workflow {name} requires stage: {stage_name}")
                stage = copy.deepcopy(
                    preset.get(stage_name, {})
                    if isinstance(preset.get(stage_name), Mapping)
                    else {}
                )
                for key in _STAGE_FIELDS:
                    if key in raw_stage:
                        stage[key] = copy.deepcopy(raw_stage[key])
                preset[stage_name] = stage
            presets[name] = preset
        active = str(submitted.get("active") or "")
        if active not in presets:
            raise ValueError(f"active workflow preset does not exist: {active or '(empty)'}")
        result = copy.deepcopy(dict(current))
        result["active"] = active
        result["presets"] = presets
        return result

    def _validated_include_updates(
        self,
        workflows: Mapping[str, Any],
        submitted: Any,
        prompts_submitted: Any,
    ) -> dict[Path, str]:
        """校验被 include 的子规则文件。

        只允许改「主模板里确实 include 了」的那些路径，避免借这个入口
        写到配置目录里的任意文件。
        """
        if not submitted:
            return {}
        if not isinstance(submitted, Mapping):
            raise ValueError("promptIncludes must be an object")
        kinds = self._prompt_kinds(workflows)
        updates: dict[Path, str] = {}

        for text_path, entries in submitted.items():
            text_path = str(text_path)
            if text_path not in kinds:
                raise ValueError(f"prompt is not referenced by a workflow: {text_path}")
            owner = self._editable_prompt_path(text_path)
            if owner is None:
                continue
            # 主文件用提交上来的新内容算允许范围（用户可能刚加了 include）；
            # 没提交主文件就直接读盘。
            if isinstance(prompts_submitted, Mapping) and text_path in prompts_submitted:
                owner_text = str(prompts_submitted[text_path])
            else:
                try:
                    owner_text = owner.read_text(encoding="utf-8")
                except OSError:
                    owner_text = ""
            allowed = {item.strip() for item in _INCLUDE_PATTERN.findall(owner_text)}
            if not isinstance(entries, list):
                raise ValueError(f"promptIncludes entry must be a list: {text_path}")

            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                relative = str(entry.get("path") or "").strip()
                content = entry.get("content")
                if relative not in allowed:
                    raise ValueError(
                        f"{relative} 不在 {text_path} 的 include 列表里，拒绝写入"
                    )
                if not isinstance(content, str) or len(content) > 250_000:
                    raise ValueError(f"prompt must be text under 250000 characters: {relative}")
                if "\x00" in content:
                    raise ValueError(f"prompt contains an invalid null byte: {relative}")
                target = (owner.parent / relative).resolve()
                try:
                    target.relative_to(self.config_dir)
                except ValueError:
                    raise ValueError(f"include 指向配置目录外，不可编辑：{relative}") from None
                updates[target] = content
        return updates

    def _validated_skill_updates(self, submitted: Any) -> dict[Path, str]:
        """校验按需加载的 SKILL.md 改动。

        只接受 prompts/skills/<名字>/SKILL.md 这个形状的路径，
        避免借这个入口写到配置目录里的任意文件。
        """
        if not submitted:
            return {}
        if not isinstance(submitted, list):
            raise ValueError("promptSkills must be an array")

        skills_root = (self.config_dir / "prompts" / "skills").resolve()
        updates: dict[Path, str] = {}
        for entry in submitted:
            if not isinstance(entry, Mapping):
                continue
            content = entry.get("content")
            if not isinstance(content, str):
                continue
            relative = str(entry.get("path") or "").strip()
            if not relative.startswith("prompts/skills/"):
                raise ValueError(f"skill 路径不合法：{relative}")
            target = (self.config_dir / relative).resolve()
            try:
                target.relative_to(skills_root)
            except ValueError:
                raise ValueError(f"skill 路径越界：{relative}") from None
            if target.name != "SKILL.md":
                raise ValueError(f"skill 只允许编辑 SKILL.md：{relative}")
            if len(content) > 250_000:
                raise ValueError(f"skill 内容过长：{relative}")
            if "\x00" in content:
                raise ValueError(f"skill 含非法空字节：{relative}")
            # 没改就不写，省得每次保存都碰一遍文件
            try:
                if target.is_file() and target.read_text(encoding="utf-8") == content:
                    continue
            except OSError:
                pass
            updates[target] = content
        return updates

    def _validated_prompt_updates(
        self, workflows: Mapping[str, Any], submitted: Any
    ) -> dict[Path, str]:
        if not isinstance(submitted, Mapping):
            raise ValueError("prompts must be an object")
        kinds = self._prompt_kinds(workflows)
        unknown = sorted(set(str(key) for key in submitted) - set(kinds))
        if unknown:
            raise ValueError(f"prompt is not referenced by a workflow: {unknown[0]}")
        updates: dict[Path, str] = {}
        for text_path, raw_content in submitted.items():
            text_path = str(text_path)
            path = self._editable_prompt_path(text_path)
            if path is None:
                raise ValueError(f"dashboard cannot edit prompt outside config directory: {text_path}")
            if not isinstance(raw_content, str) or len(raw_content) > 250_000:
                raise ValueError(f"prompt must be text under 250000 characters: {text_path}")
            if "\x00" in raw_content:
                raise ValueError(f"prompt contains an invalid null byte: {text_path}")
            for kind in kinds[text_path]:
                # 先把 include 展开再校验：规则拆到 rules/ 之后，
                # 主模板里只有 include 指令，变量都在被引入的文件里。
                # 展开失败（缺文件）也算校验失败，理由和渲染时一致。
                try:
                    expanded = expand_includes(raw_content, path.parent)
                except (OSError, ValueError) as error:
                    raise ValueError(f"prompt include failed: {text_path}: {error}") from error
                validate_template_variables(
                    expanded,
                    SUPPLEMENT_PROMPT_VARIABLES
                    if kind == "supplement"
                    else STAGE_PROMPT_VARIABLES,
                )
            updates[path] = raw_content
        return updates

    def _validate_candidate(self, candidate: Mapping[str, Any]) -> None:
        workflows = candidate.get("workflows", {})
        presets = workflows.get("presets", {}) if isinstance(workflows, Mapping) else {}
        for preset_name in presets:
            check = copy.deepcopy(dict(candidate))
            check["workflows"]["active"] = preset_name
            AgentRuntime.from_config(
                check, self.config_path, self.workspace_root
            )
        self._validate_contact_projects(candidate.get("contacts"))
        self._validate_contact_projects(candidate.get("groups"))

    def _validate_contact_projects(self, contacts: Any) -> None:
        """保存前确认每个项目目录真实存在，避免错误拖到消息处理阶段才暴露。"""
        if not isinstance(contacts, Sequence) or isinstance(contacts, (str, bytes)):
            return
        for item in contacts:
            if not isinstance(item, Mapping):
                continue
            alias = str(item.get("alias") or "?")
            for name in item.get("projects") or ():
                target = self.workspace_root / str(name)
                if not target.is_dir():
                    raise ValueError(
                        f"{alias} 的项目目录不存在：{target}"
                    )

    @staticmethod
    def _prompt_kinds(workflows: Mapping[str, Any]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        presets = workflows.get("presets", {}) if isinstance(workflows, Mapping) else {}
        if not isinstance(presets, Mapping):
            return result
        for preset in presets.values():
            if not isinstance(preset, Mapping):
                continue
            supplement = str(preset.get("supplement_prompt") or "")
            if supplement:
                result.setdefault(supplement, set()).add("supplement")
            for stage_name in ("front", "worker"):
                stage = preset.get(stage_name, {})
                prompt = str(stage.get("prompt") or "") if isinstance(stage, Mapping) else ""
                if prompt:
                    result.setdefault(prompt, set()).add("stage")
        return result

    def _editable_prompt_path(self, text_path: str) -> Path | None:
        path = Path(text_path).expanduser()
        path = path.resolve() if path.is_absolute() else (self.config_dir / path).resolve()
        try:
            path.relative_to(self.config_dir)
        except ValueError:
            return None
        if path.suffix.lower() not in {".md", ".txt"}:
            return None
        return path

    @staticmethod
    def _atomic_write(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = path.stat().st_mode if path.exists() else 0o600
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)


class LocalThreadingHTTPServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # Avoid HTTPServer's reverse-DNS lookup, which can stall for ~40s on macOS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class DashboardServer:
    """Small localhost operations dashboard backed by the existing audit store."""

    def __init__(
        self,
        database: Path,
        html: Path,
        contacts: Mapping[str, str],
        timezone: tzinfo,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        config_store: AgentConfigStore | None = None,
        contact_search: Callable[[str], list[dict[str, Any]]] | None = None,
        group_lister: Callable[[], list[dict[str, Any]]] | None = None,
        project_lister: Callable[[], list[str]] | None = None,
        project_store: Any = None,
        trace_lister: Any = None,
        trace_loader: Any = None,
        sandbox_status: Callable[[], dict[str, Any]] | None = None,
        sandbox_refresh: Callable[[], dict[str, Any]] | None = None,
        # 待审核消息的接口处理器；为 None 时相关路由返回 404
        pending_handler: Any = None,
    ) -> None:
        # 待审核消息的接口处理器；为 None 时相关路由返回 404
        self.pending_handler = pending_handler
        self.database = database.resolve()
        self.html = html.resolve()
        self.settings_html = self.html.with_name("settings.html")
        # 待确认页面，和看板同一目录
        self.pending_html = self.html.with_name("pending.html")
        self.diamond_html = self.html.with_name("diamond-preview.html")
        self.diamond_css = self.html.with_name("diamond-preview.css")
        self.diamond_favicon = self.html.with_name("diamond-favicon.svg")
        self.theme_js = self.html.with_name("theme.js")
        self.projects_js = self.html.with_name("settings-projects.js")
        self.app_css = self.html.with_name("app.css")
        self.favicon = self.html.with_name("favicon.svg")
        self.contacts = dict(contacts)
        self.timezone = timezone
        self.host = host
        self.port = port
        self.config_store = config_store
        self.contact_search = contact_search
        self.group_lister = group_lister
        self.project_lister = project_lister
        # 项目配置（服务器、数据库连接信息）。没注入时接口不注册，
        # 设置页里那块面板保持隐藏。
        self.project_store = project_store
        self.trace_lister = trace_lister
        self.trace_loader = trace_loader
        self.sandbox_status = sandbox_status
        self.sandbox_refresh = sandbox_refresh
        self.server: LocalThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        dashboard = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                request_url = urlsplit(self.path)
                path = request_url.path
                if path in {"/favicon.ico", "/favicon.svg"}:
                    if not dashboard.favicon.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.favicon.read_bytes(),
                        "image/svg+xml",
                        cache_control="public, max-age=86400",
                    )
                    return
                if path == "/diamond-favicon.svg":
                    if not dashboard.diamond_favicon.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.diamond_favicon.read_bytes(),
                        "image/svg+xml",
                        cache_control="public, max-age=86400",
                    )
                    return
                if path == "/settings-projects.js":
                    if not dashboard.projects_js.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.projects_js.read_bytes(),
                        "text/javascript; charset=utf-8",
                    )
                    return
                if path == "/theme.js":
                    if not dashboard.theme_js.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.theme_js.read_bytes(),
                        "text/javascript; charset=utf-8",
                    )
                    return
                if path == "/app.css":
                    if not dashboard.app_css.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.app_css.read_bytes(),
                        "text/css; charset=utf-8",
                    )
                    return
                if path == "/diamond-preview.css":
                    if not dashboard.diamond_css.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.diamond_css.read_bytes(),
                        "text/css; charset=utf-8",
                    )
                    return
                if path in {"/", "/diamond-preview", "/diamond-preview.html"}:
                    # 只保留钻石版首页：两个页面的功能是重复的，
                    # 维护两套只会让改动漏掉一边。
                    if not dashboard.diamond_html.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.diamond_html.read_bytes(),
                        "text/html; charset=utf-8",
                        content_security_policy=(
                            "default-src 'self'; "
                            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                            "font-src 'self' https://fonts.gstatic.com; "
                            "script-src 'self' 'unsafe-inline'; connect-src 'self'"
                        ),
                    )
                    return
                if path in {"/settings", "/settings.html"}:
                    if not dashboard.settings_html.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        dashboard.settings_html.read_bytes(),
                        "text/html; charset=utf-8",
                    )
                    return
                if path in {"/pending", "/pending.html"}:
                    pending_html = dashboard.pending_html
                    if not pending_html.is_file():
                        self.send_error(404)
                        return
                    self._send(
                        pending_html.read_bytes(),
                        "text/html; charset=utf-8",
                    )
                    return
                if path == "/api/snapshot":
                    payload = json.dumps(
                        dashboard.snapshot(), ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    self._send(payload, "application/json; charset=utf-8")
                    return
                if path == "/api/config" and dashboard.config_store is not None:
                    try:
                        payload = json.dumps(
                            dashboard.config_store.snapshot(),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                    except Exception as exc:
                        self._send_json(
                            {"error": f"读取配置失败：{exc}"}, status=500
                        )
                        return
                    self._send(payload, "application/json; charset=utf-8")
                    return
                if path == "/api/contacts/search" and dashboard.contact_search is not None:
                    query = parse_qs(request_url.query).get("q", [""])[0].strip()
                    if not query or len(query) > 80 or any(ord(char) < 32 for char in query):
                        self._send_json({"error": "请输入 1–80 个字符的搜索词"}, status=400)
                        return
                    try:
                        results = dashboard.contact_search(query)
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, status=400)
                        return
                    except Exception as exc:
                        self._send_json({"error": f"钉钉用户搜索失败：{exc}"}, status=502)
                        return
                    self._send_json({"results": results})
                    return
                if path == "/api/groups" and dashboard.group_lister is not None:
                    try:
                        listing = dashboard.group_lister()
                    except Exception as exc:
                        self._send_json({"error": f"获取群列表失败：{exc}"}, status=502)
                        return
                    # lister 现在会一并返回当前组织，用来告诉用户列表被谁裁剪过。
                    if isinstance(listing, Mapping):
                        self._send_json(dict(listing))
                    else:
                        self._send_json({"groups": list(listing or [])})
                    return
                if path == "/api/projects" and dashboard.project_lister is not None:
                    try:
                        projects = dashboard.project_lister()
                    except Exception as exc:
                        self._send_json({"error": f"读取项目目录失败：{exc}"}, status=500)
                        return
                    self._send_json({"projects": projects})
                    return
                if path == "/api/project-config" and dashboard.project_store is not None:
                    try:
                        query = (
                            parse_qs(self.path.split("?", 1)[1])
                            if "?" in self.path
                            else {}
                        )
                        name = (query.get("name") or [""])[0].strip()
                        if not name:
                            self._send_json(
                                {"projects": dashboard.project_store.list_configured()}
                            )
                            return
                        config = dashboard.project_store.load(name)

                        # 显示密码：只有本机请求才允许，且每次记日志。
                        # 面板本来只监听 127.0.0.1，这里再兜一层：
                        # 万一被改成对外监听，也不能把明文密码送出去。
                        reveal = (query.get("reveal") or [""])[0].strip()
                        if reveal:
                            client = self.client_address[0] if self.client_address else ""
                            if client not in {"127.0.0.1", "::1", "localhost"}:
                                LOG.warning(
                                    "password reveal denied client=%s project=%s",
                                    client,
                                    name,
                                )
                                self._send_json(
                                    {"error": "只有本机可以查看密码"}, status=403
                                )
                                return
                            LOG.warning(
                                "password reveal project=%s client=%s", name, client
                            )
                            secrets: dict[str, str] = {}
                            if reveal == "server":
                                secrets["password"] = config.server.password
                            elif reveal.startswith("frontend:"):
                                try:
                                    index = int(reveal.split(":", 1)[1])
                                    secrets["password"] = config.frontends[
                                        index
                                    ].login_password
                                except (ValueError, IndexError):
                                    self._send_json(
                                        {"error": "前端序号无效"}, status=400
                                    )
                                    return
                            elif reveal.startswith("database:"):
                                try:
                                    index = int(reveal.split(":", 1)[1])
                                    secrets["password"] = config.databases[
                                        index
                                    ].password
                                except (ValueError, IndexError):
                                    self._send_json(
                                        {"error": "数据库序号无效"}, status=400
                                    )
                                    return
                            else:
                                self._send_json({"error": "未知的 reveal 目标"}, status=400)
                                return
                            self._send_json(secrets)
                            return

                        payload = {
                            "config": config.to_dict(mask_password=True),
                            "saved": dashboard.project_store.exists(name),
                        }
                        self._send_json(payload)
                    except Exception as exc:  # noqa: BLE001
                        # 之前这里不捕获，异常会让连接直接断开、前端只看到
                        # 「连接被意外关闭」，完全不知道发生了什么。
                        import traceback

                        LOG.exception("project-config failed: %s", exc)
                        try:
                            self._send_json(
                                {"error": f"{type(exc).__name__}: {exc}"}, status=500
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    return
                if path == "/api/traces":
                    if dashboard.trace_lister is None:
                        self.send_error(404)
                        return
                    try:
                        query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                        target = (query.get("file") or [""])[0].strip()
                        if target:
                            # 展开单个：返回完整步骤
                            payload = dashboard.trace_loader(target) if dashboard.trace_loader else None
                            if payload is None:
                                self._send_json({"error": "找不到该记录"}, status=404)
                                return
                            self._send_json(payload)
                        else:
                            self._send_json({"traces": dashboard.trace_lister()})
                    except Exception as exc:  # noqa: BLE001
                        self._send_json({"error": str(exc)}, status=500)
                    return
                if path == "/api/sandbox" and dashboard.sandbox_status is not None:
                    try:
                        report = dashboard.sandbox_status()
                    except Exception as exc:
                        self._send_json({"error": f"读取沙盒状态失败：{exc}"}, status=500)
                        return
                    self._send_json(report)
                    return
                if path == "/api/pending" and dashboard.pending_handler is not None:
                    try:
                        # 支持 ?status=all 看历史，默认只看待处理
                        query = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                        status = (query.get("status") or ["pending"])[0]
                        self._send_json(
                            dashboard.pending_handler("list", 0, {"status": status})
                        )
                    except Exception as exc:  # noqa: BLE001
                        self._send_json({"error": str(exc)}, status=500)
                    return
                if path.startswith("/api/pending/") and dashboard.pending_handler is not None:
                    parts = path[len("/api/pending/"):].split("/")
                    raw_id = parts[0] if parts else ""
                    try:
                        pending_id = int(raw_id)
                    except ValueError:
                        self._send_json({"error": "id 必须是数字"}, status=400)
                        return
                    try:
                        self._send_json(dashboard.pending_handler("detail", pending_id))
                    except Exception as exc:  # noqa: BLE001
                        payload = getattr(exc, "payload", None) or {"error": str(exc)}
                        status = getattr(exc, "status", 500)
                        self._send_json(payload, status=status)
                    return
                self.send_error(404)

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                # 每个路径检查自己的依赖，不要共用一个总开关：
                # 之前写成 config_store is None or path not in {...}，
                # 没有 config_store 时连别的接口也一起 404 了。
                allowed = {
                    "/api/config": dashboard.config_store is not None,
                    "/api/sandbox/rebuild": dashboard.sandbox_refresh is not None,
                    "/api/project-config": dashboard.project_store is not None,
                }
                # 待审核的三个写操作共用前缀，单独判断
                is_pending_write = (
                    dashboard.pending_handler is not None
                    and path.startswith("/api/pending/")
                    and path.rsplit("/", 1)[-1] in {"resolve", "dismiss"}
                )
                if not allowed.get(path, False) and not is_pending_write:
                    self.send_error(404)
                    return
                origin = self.headers.get("Origin")
                allowed_origins = {
                    dashboard.url,
                    f"http://localhost:{dashboard.port}",
                }
                if origin and origin not in allowed_origins:
                    self._send_json({"error": "不允许的请求来源"}, status=403)
                    return
                if is_pending_write:
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    body: dict[str, Any] = {}
                    if length > 0:
                        if length > 200_000:
                            self._send_json({"error": "请求大小无效"}, status=413)
                            return
                        try:
                            parsed = json.loads(self.rfile.read(length) or b"{}")
                            if isinstance(parsed, Mapping):
                                body = dict(parsed)
                        except json.JSONDecodeError:
                            self._send_json({"error": "请求不是合法 JSON"}, status=400)
                            return
                    parts = path[len("/api/pending/"):].split("/")
                    try:
                        pending_id = int(parts[0])
                    except (ValueError, IndexError):
                        self._send_json({"error": "id 必须是数字"}, status=400)
                        return
                    action = parts[-1]
                    try:
                        result = dashboard.pending_handler(
                            action, pending_id, body
                        )
                    except Exception as exc:  # noqa: BLE001
                        payload = getattr(exc, "payload", None) or {"error": str(exc)}
                        status = getattr(exc, "status", 500)
                        self._send_json(payload, status=status)
                        return
                    self._send_json(result)
                    return
                if path == "/api/sandbox/rebuild":
                    if dashboard.sandbox_refresh is None:
                        self.send_error(404)
                        return
                    try:
                        report = dashboard.sandbox_refresh()
                    except Exception as exc:
                        self._send_json({"error": f"重建沙盒失败：{exc}"}, status=500)
                        return
                    self._send_json(report)
                    return
                if path == "/api/project-config":
                    if dashboard.project_store is None:
                        self.send_error(404)
                        return
                    try:
                        length = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        length = 0
                    if length <= 0 or length > 200_000:
                        self._send_json({"error": "请求大小无效"}, status=413)
                        return
                    try:
                        value = json.loads(self.rfile.read(length))
                        if not isinstance(value, Mapping):
                            raise ValueError("请求必须是 JSON object")
                        from .project_config import ProjectConfig

                        config = ProjectConfig.from_dict(dict(value))
                        saved_path = dashboard.project_store.save(config)
                    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                        self._send_json({"error": str(exc)}, status=400)
                        return
                    except Exception as exc:  # noqa: BLE001
                        self._send_json({"error": f"保存失败：{exc}"}, status=500)
                        return
                    self._send_json({"saved": True, "file": saved_path.name})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 1_500_000:
                    self._send_json({"error": "配置请求大小无效"}, status=413)
                    return
                try:
                    value = json.loads(self.rfile.read(length))
                    if not isinstance(value, Mapping):
                        raise ValueError("配置必须是 JSON object")
                    saved = dashboard.config_store.save(value)
                except ConfigBusyError as exc:
                    self._send_json({"error": str(exc)}, status=409)
                    return
                except ConfigConflictError as exc:
                    self._send_json({"error": str(exc)}, status=409)
                    return
                except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                except Exception as exc:
                    self._send_json({"error": f"保存配置失败：{exc}"}, status=500)
                    return
                self._send_json(saved)

            def _send_json(self, value: Mapping[str, Any], status: int = 200) -> None:
                self._send(
                    json.dumps(
                        value, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8"),
                    "application/json; charset=utf-8",
                    status=status,
                )

            def _send(
                self,
                payload: bytes,
                content_type: str,
                *,
                status: int = 200,
                cache_control: str = "no-store",
                content_security_policy: str | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Security-Policy",
                    content_security_policy
                    or (
                        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                        "script-src 'self' 'unsafe-inline'; connect-src 'self'"
                    ),
                )
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self.server = LocalThreadingHTTPServer((self.host, self.port), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="dws-agent-dashboard",
            daemon=True,
        )
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        if self.thread:
            self.thread.join(timeout=5)

    def snapshot(self, limit: int = 100) -> dict[str, Any]:
        runtime = self._runtime()
        active_conversations = {
            item.get("conversationId") for item in runtime.get("active", [])
        }
        # 显式关闭：with sqlite3.connect(...) 只管理事务，不会释放文件句柄。
        # 泄漏的句柄会让 Windows 上的临时目录删不掉（测试里表现为 PermissionError）。
        connection = sqlite3.connect(
            f"file:{self.database.as_posix()}?mode=ro", uri=True
        )
        try:
            connection.row_factory = sqlite3.Row
            recent = self._recent_runs(connection, limit)
            queued = self._queued(connection, active_conversations)
            summary = self._summary(connection, runtime, queued)
        finally:
            connection.close()
        active = []
        for item in runtime.get("active", []):
            visible = dict(item)
            visible.pop("conversationId", None)
            active.append(visible)
        service = {
            "running": bool(runtime),
            "mode": runtime.get("mode", "unknown"),
            "pid": runtime.get("pid"),
            "heartbeatAt": runtime.get("heartbeatAt"),
            "contacts": runtime.get("contacts", len(self.contacts)),
            "capacity": runtime.get("capacity", 0),
        }
        return {
            "generatedAt": datetime.now(self.timezone).isoformat(),
            "service": service,
            "workflow": runtime.get("workflow", {}),
            "summary": summary,
            "active": active,
            "queue": queued,
            "recent": recent,
        }

    def _runtime(self) -> dict[str, Any]:
        """从数据库读运行状态。

        以前读 runtime.json，但服务在写、看板在读，Windows 上替换文件会
        被读句柄挡住；放进 audit.sqlite3 的单行表后就没有这个竞争了。
        """
        try:
            connection = sqlite3.connect(
                f"file:{self.database}?mode=ro", uri=True, timeout=5
            )
            try:
                row = connection.execute(
                    "SELECT payload FROM runtime_state WHERE id = 1"
                ).fetchone()
            finally:
                connection.close()
            if not row:
                return {}
            value = json.loads(row[0])
            return value if isinstance(value, dict) else {}
        except Exception:  # noqa: BLE001 读不到就当没有运行中任务
            return {}

    def _queued(
        self, connection: sqlite3.Connection, active_conversations: set[Any]
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            """
            SELECT conversation_id, contact_user_id, MIN(received_at) AS received_at,
                   COUNT(*) AS batch_size, SUM(content_length) AS content_length,
                   GROUP_CONCAT(request_preview, CHAR(10)) AS request_preview
            FROM (
                SELECT * FROM events WHERE status = 'queued' ORDER BY received_at ASC
            )
            GROUP BY conversation_id, contact_user_id
            ORDER BY received_at ASC
            """
        ).fetchall()
        return [
            {
                "contactName": self.contacts.get(row["contact_user_id"], "未知联系人"),
                "receivedAt": row["received_at"],
                "batchSize": row["batch_size"],
                "contentLength": row["content_length"],
                "requestPreview": (row["request_preview"] or "")[:500],
            }
            for row in rows
            if row["conversation_id"] not in active_conversations
        ]

    def _recent_runs(
        self, connection: sqlite3.Connection, limit: int
    ) -> list[dict[str, Any]]:
        rows = connection.execute(
            """
            SELECT session_id, contact_name, started_at, finished_at, action, status,
                   handled, reason, codex_exit_code, request_preview, trace_id
            FROM runs ORDER BY finished_at DESC LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            result.append(
                {
                    "sessionId": row["session_id"],
                    "contactName": row["contact_name"],
                    "startedAt": row["started_at"],
                    "finishedAt": row["finished_at"],
                    "action": row["action"],
                    "status": row["status"],
                    "handled": row["handled"],
                    "reason": row["reason"],
                    "requestPreview": row["request_preview"],
                    "codexExitCode": row["codex_exit_code"],
                    # 链路追踪 id：前端按它去找这次处理的调用链
                    "traceId": row["trace_id"] or "",
                }
            )
        return result

    def _summary(
        self,
        connection: sqlite3.Connection,
        runtime: Mapping[str, Any],
        queued: list[dict[str, Any]],
    ) -> dict[str, int]:
        day_start = datetime.now(self.timezone).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).isoformat()
        rows = connection.execute(
            "SELECT status FROM runs WHERE finished_at >= ?",
            (day_start,),
        ).fetchall()
        sent = errors = 0
        for row in rows:
            sent += row["status"] in {"sent", "shadow"}
            errors += row["status"] == "error"
        # 待审核数：顶栏那个入口要显示，跟着快照一起轮询，省一次请求
        pending = 0
        try:
            found = connection.execute(
                "SELECT COUNT(*) FROM pending_messages WHERE status = 'pending'"
            ).fetchone()
            pending = int(found[0]) if found else 0
        except Exception:  # noqa: BLE001 表还没有时不算错
            pending = 0
        return {
            "active": len(runtime.get("active", [])),
            "queued": len(queued),
            "sentToday": sent,
            "errorsToday": errors,
            "pendingReview": pending,
        }
