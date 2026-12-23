from __future__ import annotations

from pathlib import Path
from typing import Any


# 本服务自有工具：no_reply 控制结果 + 事项记忆读写，front/worker 都挂载。
_DWS_TOOL_NAMES = ("no_reply", "hold_for_review", "task_record", "task_lookup")

# 规则按任务拆成 skill，模型判断任务匹配时再读全文，不必全部常驻提示词。
# 用显式 --skill 指定目录，并关掉自动发现：pi 默认会扫用户目录，
# 那会把别的工具集（比如编辑器里的 skill）一并带进钉钉对话。
_SKILLS_DIR = Path(__file__).resolve().parents[3] / "prompts" / "skills"


def command(profile: Any, mount_escalate: bool = False, *, model_override: str | None = None) -> list[str]:
    result = [*profile.command, "--mode", "rpc", "--no-session"]
    if _SKILLS_DIR.is_dir():
        result.extend(["--no-skills", "--skill", str(_SKILLS_DIR)])
    model = model_override or profile.model
    if model:
        result.extend(["--model", model])
    if profile.reasoning_effort:
        result.extend(["--thinking", profile.reasoning_effort])
    # 扩展白名单：options.extensions 非空时禁用自动发现，只加载显式列出的扩展；
    # 空/缺省时保持 pi 默认的扩展发现行为（加载全部已安装扩展）。
    extensions = profile.options.get("extensions")
    if extensions:
        result.append("--no-extensions")
        for extension in extensions:
            result.extend(["--extension", str(extension)])
    # 服务工具扩展始终加载（no_reply/task_record/task_lookup），不受白名单影响。
    result.extend(["--extension", str(Path(__file__).with_name("pi_dws_tools.ts"))])
    # bash 危险命令拦截：只订阅 tool_call 事件，不注册工具。
    # 放在这里而不是 worker 专属，front 也可能调 bash。
    result.extend(["--extension", str(Path(__file__).with_name("pi_guard.ts"))])
    if mount_escalate:
        result.extend(["--extension", str(Path(__file__).with_name("pi_escalate.ts"))])
    # issue 读取默认随仓库提供：config.json 常被 gitignore，把开关只放在
    # 那里会让新部署拿不到这个能力。默认挂载，需要时用 options.jira=false
    # 显式关闭；关闭时不加载扩展，模型既看不到工具也无法伪造调用。
    mount_jira = profile.options.get("jira") is not False
    if mount_jira:
        result.extend(["--extension", str(Path(__file__).with_name("pi_jira.ts"))])
    # GitLab 流水线查询同样默认随仓库提供，理由与 jira 一致：不依赖
    # gitignore 的 config.json，新部署拉下代码就有。options.gitlab=false 关闭。
    mount_gitlab = profile.options.get("gitlab") is not False
    if mount_gitlab:
        result.extend(["--extension", str(Path(__file__).with_name("pi_gitlab.ts"))])
    # 浏览器验收同理：默认挂载，依赖的是机器上已有的 Edge/Chrome，
    # 不引入第三方包，换机器拉下仓库即可用。options.browser=false 关闭。
    mount_browser = profile.options.get("browser") is not False
    if mount_browser:
        result.extend(["--extension", str(Path(__file__).with_name("pi_browser.ts"))])
    # 页面体检（部署后确认系统有没有被改坏）：默认挂载。底层是独立的
    # e2e_runner 包，不依赖 agent 内部结构。options.e2e=false 关闭。
    mount_e2e = profile.options.get("e2e") is not False
    if mount_e2e:
        result.extend(["--extension", str(Path(__file__).with_name("pi_e2e.ts"))])
    # 考勤查询：默认挂载。只读，用来回答「某人是不是请假了」这类问题。
    mount_attendance = profile.options.get("attendance") is not False
    if mount_attendance:
        result.extend(["--extension", str(Path(__file__).with_name("pi_attendance.ts"))])
    # 镜像导出：默认挂载。用的是项目级 token，只能触发导出流水线。
    mount_export = profile.options.get("export") is not False
    if mount_export:
        result.extend(["--extension", str(Path(__file__).with_name("pi_export.ts"))])
    # 只读数据库查询：默认挂载。连的是「设置 → 项目配置」里登记的库，
    # 写操作由 MySQL 的 READ ONLY 事务拦住，不靠模型自觉。
    mount_db = profile.options.get("database") is not False
    if mount_db:
        result.extend(["--extension", str(Path(__file__).with_name("pi_db.ts"))])
    configured_tools = profile.options.get(
        "tools", "read,grep,find,ls" if profile.read_only else ""
    )
    if configured_tools is not None:
        tool_names = [
            name.strip() for name in str(configured_tools).split(",") if name.strip()
        ]
        if mount_escalate and "escalate" not in tool_names:
            tool_names.append("escalate")
        if tool_names:
            # 只在已经显式限制工具集时追加服务工具；未限制时保持全量工具，
            # 否则 worker 会被误收窄成只有这三个工具。
            # jira_issue / gitlab_* 同理：worker 的 tools 是空串（不限制），
            # 若在此无条件追加会凭空生成 --tools，把 read/write/bash 全部收走。
            if mount_jira and "jira_issue" not in tool_names:
                tool_names.append("jira_issue")
            if mount_gitlab:
                for name in ("gitlab_project", "gitlab_pipeline", "gitlab_group"):
                    if name not in tool_names:
                        tool_names.append(name)
            if mount_browser and "browser_run" not in tool_names:
                tool_names.append("browser_run")
            if mount_e2e:
                for name in ("e2e_run", "e2e_discover", "e2e_list_configs"):
                    if name not in tool_names:
                        tool_names.append(name)
            for name in _DWS_TOOL_NAMES:
                if name not in tool_names:
                    tool_names.append(name)
            result.extend(["--tools", ",".join(tool_names)])
        elif profile.read_only:
            result.append("--no-tools")
    if profile.options.get("provider"):
        result.extend(["--provider", str(profile.options["provider"])])
    result.extend(profile.extra_args)
    return result
