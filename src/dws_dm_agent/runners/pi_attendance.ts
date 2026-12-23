/**
 * 考勤查询工具扩展（front 与 worker 都挂载，只读）：
 *   attendance_leave  查某人的请假/加班/出差/补卡审批单
 *   attendance_check  查打卡流水
 *
 * 为什么需要：agent 之前答不了「某人今天是不是请假了」——它手上只有代码、
 * 单据和数据库，看得到业务数据看不到人。这类问题只能走钉钉考勤。
 *
 * 只读：这两个工具只查，不提交、不审批、不改考勤。
 */
import { Type } from "@earendil-works/pi-ai";
import {
	defineTool,
	type ExtensionAPI,
} from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";

const ATTENDANCE_TIMEOUT_MS = 60_000;

function textResult(value: unknown) {
	return {
		content: [{ type: "text" as const, text: JSON.stringify(value) }],
		details: {},
	};
}

async function callAttendanceTool(request: unknown) {
	const script = process.env.DWS_ATTENDANCE_SCRIPT;
	if (!script) {
		throw new Error("dws attendance tool is not configured for this session");
	}
	const child = spawn(process.env.DWS_ATTENDANCE_PYTHON || "python3", [script], {
		stdio: ["pipe", "pipe", "pipe"],
	});
	const lines = createInterface({ input: child.stdout });
	return await new Promise<unknown>((resolve, reject) => {
		const timer = setTimeout(() => {
			child.kill();
			reject(new Error("dws attendance tool timed out"));
		}, ATTENDANCE_TIMEOUT_MS);
		lines.on("line", (line) => {
			clearTimeout(timer);
			child.kill();
			try {
				resolve(JSON.parse(line));
			} catch (error) {
				reject(new Error(`dws attendance tool returned invalid JSON: ${error}`));
			}
		});
		child.on("error", reject);
		child.stderr.on("data", () => {
			// 后端始终以 stdout JSON 表达结果，stderr 只作排障。
		});
		child.stdin.write(`${JSON.stringify(request)}\n`);
	});
}

const attendanceLeave = defineTool({
	name: "attendance_leave",
	label: "Query attendance approvals",
	description:
		"Read a person's attendance approvals for a date range — leave (请假), " +
		"overtime, business trips and card patches. Use it whenever the answer " +
		"depends on whether someone is on leave, working overtime, or out of the " +
		"office. Requires the DingTalk user id. Read-only: it never submits or " +
		"approves anything.",
	parameters: Type.Object(
		{
			user_id: Type.String({
				description: "DingTalk user id of the person to look up.",
			}),
			types: Type.Optional(
				Type.String({
					description:
						"Comma-separated: leave (default), overtime, trip, patch.",
				}),
			),
			start: Type.Optional(
				Type.String({ description: "Start date, YYYY-MM-DD. Defaults to 14 days ago." }),
			),
			end: Type.Optional(
				Type.String({ description: "End date, YYYY-MM-DD. Defaults to today." }),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callAttendanceTool({
				tool: "attendance_leave",
				args: {
					user_id: params.user_id,
					...(params.types !== undefined ? { types: params.types } : {}),
					...(params.start !== undefined ? { start: params.start } : {}),
					...(params.end !== undefined ? { end: params.end } : {}),
				},
			}),
		);
	},
});

const attendanceCheck = defineTool({
	name: "attendance_check",
	label: "Query clock-in records",
	description:
		"Read clock-in records. Omit user_id to look at your own; pass it to check " +
		"someone else's. Useful when you need to confirm whether a person actually " +
		"showed up, or whether a day's punch is missing. Read-only.",
	parameters: Type.Object(
		{
			user_id: Type.Optional(
				Type.String({
					description: "DingTalk user id; omit to query your own records.",
				}),
			),
			start: Type.Optional(
				Type.String({ description: "Start date, YYYY-MM-DD." }),
			),
			end: Type.Optional(
				Type.String({ description: "End date, YYYY-MM-DD." }),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callAttendanceTool({
				tool: "attendance_check",
				args: {
					...(params.user_id !== undefined ? { user_id: params.user_id } : {}),
					...(params.start !== undefined ? { start: params.start } : {}),
					...(params.end !== undefined ? { end: params.end } : {}),
				},
			}),
		);
	},
});

export default function (pi: ExtensionAPI) {
	pi.registerTool(attendanceLeave);
	pi.registerTool(attendanceCheck);
}
