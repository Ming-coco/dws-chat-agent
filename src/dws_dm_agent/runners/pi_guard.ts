/**
 * 工具调用守卫：在工具真正执行前挡一道。
 *
 * 覆盖三类会改东西的工具：
 *   · bash / powershell —— 按命令内容判断危险操作
 *   · write / edit      —— 按目标路径判断是否碰敏感文件
 *
 * 思路和 Claude Code 的 permission hook 一样：命中就 block，并把原因回给
 * 模型，让它换个做法或者挂起等人处理，而不是硬来。
 *
 * 这挡的是误操作和手滑，不是沙箱。真要做不可逆的事，仍然需要人确认。
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

/** bash 命中就直接拒绝的模式。 */
const DENY_RULES: Array<{ pattern: RegExp; why: string }> = [
	// 递归删除根目录 / 家目录
	{
		pattern: /\brm\s+(-[a-zA-Z]*[rR][a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*[rR])\s+(\/|~|\$HOME|\/[a-z]+\/?\s*$)/,
		why: "递归强制删除根目录或家目录",
	},
	{
		pattern: /\brm\s+-[a-zA-Z]*[rR][a-zA-Z]*f[a-zA-Z]*\s+[^\s]*(\.\.\/|^\*$|\s\*\s)/,
		why: "递归强制删除可能波及整个目录",
	},
	// 磁盘/分区
	{ pattern: /\bmkfs(\.\w+)?\b/, why: "格式化文件系统" },
	{ pattern: /\bdd\s+.*\bof=\/dev\//, why: "直接写裸设备" },
	{ pattern: /\b(shutdown|reboot|halt|poweroff)\b/, why: "关机或重启机器" },
	// 权限与账号
	{ pattern: /\bchmod\s+(-R\s+)?777\s+\/(\s|$)/, why: "把根目录权限开到 777" },
	{ pattern: /\bchown\s+-R\s+.*\s+\/(\s|$)/, why: "递归改根目录属主" },
	// git 不可逆
	{ pattern: /\bgit\s+push\s+.*(--force|-f)(\s|$)/, why: "强制推送会覆盖远端历史" },
	{ pattern: /\bgit\s+reset\s+--hard\b/, why: "硬重置会丢本地改动" },
	{ pattern: /\bgit\s+clean\s+-[a-zA-Z]*[fxd]/, why: "清理未跟踪文件会丢内容" },
	{ pattern: /\bgit\s+branch\s+-D\b/, why: "强制删分支会丢未合并的提交" },
	// 数据库写（db_query 本身只读，防的是绕过它直接连库）
	{
		pattern: /\b(mysql|psql|sqlcmd|mongo)\b[^\n]*\s(-e|--execute|-c)\s*['"]?\s*(DROP|DELETE|TRUNCATE|UPDATE|ALTER|INSERT)\b/i,
		why: "直接对数据库执行写操作",
	},
	// 外发数据
	{
		pattern: /\bcurl\b[^\n]*\s(-d|--data|--data-binary|--data-raw|-F|--form|-T|--upload-file)\s[^\n]*https?:\/\//,
		why: "把内容上传到外部地址",
	},
	{ pattern: /\b(scp|rsync)\b[^\n]+@[^\s:]+:/, why: "向远端主机传输文件" },
	// 用解释器内联发请求，绕过上面的 curl 规则
	{
		pattern: /(python|node|ruby|perl)[^\n]*\s(-c|-e|--eval)\s[^\n]*(urllib|requests|http\.client|httpx|fetch\(|axios|net\.connect)/i,
		why: "用脚本内联发网络请求，可能是绕过外发限制",
	},
	{ pattern: /\bwget\b[^\n]*--post-(data|file)\b/, why: "把内容上传到外部地址" },
	// 动别人的机器
	{
		pattern: /\b(ssh|sshpass)\b[^\n]*\s(pssh|kill|rm|dd|mkfs|shutdown|reboot)\b/,
		why: "通过 ssh 在远端执行破坏性命令",
	},
	// Windows
	{ pattern: /\bdel\s+\/[sS]\s+\/[qQ]/, why: "Windows 递归删除" },
	{ pattern: /\bformat\s+[a-zA-Z]:/, why: "格式化磁盘" },
	{ pattern: /\brd\s+\/[sS]\s+\/[qQ]\s+[a-zA-Z]:\\/, why: "Windows 递归删除整个盘" },
	// 直接用 API 改仓库代码（绕过 git 命令）。一律拦，不只是导出仓库——
	// agent 没有「替人改远端的仓库文件」这个职责，真要改应该走提交和评审。
	{
		pattern: /\/projects\/[^\n]*(repository\/files|repository\/commits|repository\/branches)[^\n]*(POST|PUT|PATCH|-X\\s*(POST|PUT|PATCH))/i,
		why: "不允许通过 API 直接改远端仓库的文件或提交，改代码请走分支流程",
	},
	// 往配置或凭据文件里写东西——这些改坏了服务直接起不来
	{
		pattern: />\s*[^\s|&]*\.env\b/,
		why: "覆盖 .env 会破坏凭据",
	},
	{
		pattern: />\s*[^\s|&]*config\.json\b/,
		why: "直接覆盖 config.json 会破坏服务配置",
	},
	{
		pattern: /\bsed\s+-i\b[^\n]*\.env\b/,
		why: "就地改 .env 会破坏凭据",
	},
];

/** 明显安全的命令前缀。先认这些，减少误伤。 */
const SAFE_PREFIX =
	/^\s*(ls|cat|head|tail|wc|grep|rg|find|fd|git\s+(status|log|diff|show|branch(\s|$)|remote|fetch)|pwd|echo|which|where|type|node\s+--version|python\s+--version|npm\s+(ls|list|view)|docker\s+ps|docker\s+images|du|df|date|whoami|id|env|printenv)\b/;

/** 不允许写的路径模式：凭据、配置、系统目录、仓库元数据。 */
const PROTECTED_PATH_RULES: Array<{ pattern: RegExp; why: string }> = [
	// .env.example / .env.sample 是模板，没有真凭据，放行
	{ pattern: /(^|[\\/])\.env(?!\.(example|sample|template))[^\\/]*$/i, why: ".env 里是凭据" },
	{ pattern: /(^|[\\/])config\.json$/i, why: "config.json 是服务配置" },
	{ pattern: /(^|[\\/])\.git[\\/]config$/i, why: "改 .git/config 会动远端地址" },
	{ pattern: /(^|[\\/])id_[rd]sa(\.pub)?$/i, why: "SSH 私钥" },
	{ pattern: /(^|[\\/])\.ssh[\\/]/i, why: "SSH 目录" },
	{ pattern: /(^|[\\/])\.aws[\\/]credentials$/i, why: "AWS 凭据" },
	{ pattern: /(^|[\\/])\.npmrc$/i, why: "npm 凭据" },
	{ pattern: /(^|[\\/])\.git-credentials$/i, why: "git 凭据" },
	// Windows 系统目录
	{ pattern: /^[a-zA-Z]:[\\/](Windows|Program Files|Program Files \(x86\))([\\/]|$)/i, why: "系统目录" },
	// Linux 系统目录
	{ pattern: /^\/(etc|boot|sys|proc|dev)\//, why: "系统目录" },
	{ pattern: /^\/(usr\/(bin|lib)|bin|sbin)\//, why: "系统程序目录" },
];

/**
 * 导出镜像仓库：只许触发流水线，不许改代码。
 * 仓库路径来自环境变量，代码里不留具体项目名。
 */
const EXPORT_REPO = (() => {
	const configured = (process.env.GITLAB_EXPORT_PROJECT || "").trim();
	if (!configured) {
		return null;
	}
	// 只用最后一段做匹配，避免正则里出现斜杠带来的转义问题
	const tail = configured.split("/").filter(Boolean).pop() || "";
	return tail ? new RegExp(tail.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i") : null;
})();

function checkCommand(command: string): { blocked: boolean; reason: string } {
	const text = String(command || "");

	// 整条命令只要沾到导出仓库，又出现改仓库的动作，就拒绝。
	// 单独查是因为 cd 进去之后的 git commit 本身不带仓库名。
	if (EXPORT_REPO && EXPORT_REPO.test(text) && /\bgit\s+(push|commit|merge|rebase|reset|checkout|switch|branch\s+-[dD])\b/.test(text)) {
		return {
			blocked: true,
			reason: "导出镜像仓库只允许触发流水线，不允许改代码或推送。需要改请找维护人。",
		};
	}

	// 用 ; && || | 串起来的复合命令，逐段检查，别让后一段躲过去
	const segments = text.split(/\s*(?:;|&&|\|\||\|)\s*/).filter(Boolean);
	for (const segment of segments) {
		for (const rule of DENY_RULES) {
			if (rule.pattern.test(segment)) {
				return {
					blocked: true,
					reason: `${rule.why}。这条命令不允许自动执行，请换一种做法，或调用 hold_for_review() 交给人处理。`,
				};
			}
		}
	}

	// 整条都像只读命令时放行
	if (SAFE_PREFIX.test(text)) {
		return { blocked: false, reason: "" };
	}
	return { blocked: false, reason: "" };
}

function checkPath(target: string): { blocked: boolean; reason: string } {
	const text = String(target || "").trim();
	if (!text) {
		return { blocked: false, reason: "" };
	}
	// 统一分隔符，便于匹配
	const normalized = text.replace(/\\/g, "/");

	for (const rule of PROTECTED_PATH_RULES) {
		if (rule.pattern.test(normalized)) {
			return {
				blocked: true,
				reason: `${rule.why}，不允许自动改写。需要动它请调用 hold_for_review() 交给人处理。`,
			};
		}
	}
	return { blocked: false, reason: "" };
}

export default function (pi: ExtensionAPI) {
	pi.on("tool_call", async (event) => {
		const name = event.toolName;

		// 命令类：按内容判断
		if (name === "bash" || name === "powershell") {
			const input = event.input as { command?: string } | undefined;
			const verdict = checkCommand(input?.command ?? "");
			if (verdict.blocked) {
				return { block: true, reason: verdict.reason };
			}
			return undefined;
		}

		// 写文件类：按目标路径判断
		if (name === "write" || name === "edit") {
			const input = event.input as { path?: string; file_path?: string } | undefined;
			const target = input?.path ?? input?.file_path ?? "";
			const verdict = checkPath(target);
			if (verdict.blocked) {
				return { block: true, reason: verdict.reason };
			}
			return undefined;
		}

		return undefined;
	});
}
