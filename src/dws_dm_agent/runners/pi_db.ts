/**
 * db_query 工具扩展（front 与 worker 都挂载，只读）：
 *   按项目名连「设置 → 项目配置」里登记的数据库，执行一条只读查询，
 *   把结果按表格文本交回模型。用来回答「这家的记录在不在」「这个字段
 *   存的是什么」这类需要看真实数据的问题。
 *
 * 防护分三层，任何一层都不靠模型的自觉：
 *   · 后端 db_tools.py 做语法白名单、单语句、强制 LIMIT；
 *   · 最关键的是 SET TRANSACTION READ ONLY，由 MySQL 自己拦住写操作；
 *   · 本扩展不接受任何「写」的参数，只有 sql / project / database / limit。
 *
 * 凭据只经环境变量传递（DWS_STATE_DIR 指到 state 目录），不进提示词。
 *
 * 挂载条件：profile 的 options.database 不为 false，由 pi.py 决定是否追加
 * --extension。未启用时工具不会注册，模型也看不到。
 */
import { Type } from "@earendil-works/pi-ai";
import { defineTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";

/** 单次查询的兜底超时（毫秒）；库慢时不拖住整轮。 */
const DB_TOOL_TIMEOUT_MS = 60_000;

function textResult(value: unknown) {
	return {
		content: [{ type: "text" as const, text: JSON.stringify(value) }],
		details: {},
	};
}

async function callDbTool(request: unknown) {
	const script = process.env.DWS_DB_SCRIPT;
	if (!script) {
		throw new Error("dws db tool is not configured for this session");
	}
	const child = spawn(process.env.DWS_DB_PYTHON || "python3", [script], {
		stdio: ["pipe", "pipe", "pipe"],
	});
	const lines = createInterface({ input: child.stdout });
	return await new Promise<unknown>((resolve, reject) => {
		const timer = setTimeout(() => {
			child.kill();
			reject(new Error("dws db tool timed out"));
		}, DB_TOOL_TIMEOUT_MS);
		lines.on("line", (line) => {
			clearTimeout(timer);
			child.kill();
			try {
				resolve(JSON.parse(line));
			} catch (error) {
				reject(new Error(`dws db tool returned invalid JSON: ${error}`));
			}
		});
		child.on("error", reject);
		child.stderr.on("data", () => {
			// 后端始终以 stdout JSON 表达结果，stderr 只作排障。
		});
		child.stdin.write(`${JSON.stringify(request)}\n`);
	});
}

const dbQuery = defineTool({
	name: "db_query",
	label: "Query database (read-only)",
	description:
		"Run one read-only SQL query against a project's configured database " +
		"and get the rows back as text. Use it when the answer depends on what " +
		"is actually stored — whether a record exists, what a column holds, how " +
		"many rows match. Only SELECT / SHOW / DESCRIBE / EXPLAIN / WITH are " +
		"accepted; the connection itself is put in a READ ONLY transaction, so " +
		"any write is refused by the database rather than merely discouraged. " +
		"Pass project when several projects have databases configured; omit it " +
		"when only one does. Never put credentials in the SQL or the reply.",
	parameters: Type.Object({
		sql: Type.String({
			description:
				"One SELECT/SHOW/DESCRIBE/EXPLAIN statement. Multiple statements are rejected.",
		}),
		project: Type.Optional(
			Type.String({
				description:
					"Project name as configured in settings. Required when more than one project has a database.",
			}),
		),
		database: Type.Optional(
			Type.String({
				description:
					"Which configured database of that project; defaults to the first one.",
			}),
		),
		limit: Type.Optional(
			Type.Number({
				description: "Max rows to return, default 200, capped at 2000.",
			}),
		),
	}),
	async execute(_toolCallId, params) {
		const request: Record<string, unknown> = {
			tool: "db_query",
			args: {
				sql: params.sql,
				...(params.project !== undefined ? { project: params.project } : {}),
				...(params.database !== undefined ? { database: params.database } : {}),
				...(params.limit !== undefined ? { limit: params.limit } : {}),
			},
		};
		return textResult(await callDbTool(request));
	},
});

export default function (pi: ExtensionAPI) {
	pi.registerTool(dbQuery);
}
