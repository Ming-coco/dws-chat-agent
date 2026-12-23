/**
 * 镜像导出工具扩展（默认挂载）。
 *
 *   export_image    触发 devops 导出流水线，等结果，取回 OSS 下载链接
 *   export_status   查某次流水线的状态和下载链接
 *
 * 这个能力用的是项目级 token，权限比 .env 里那些只读凭据高，所以：
 *   · 凭据单独放在 state/secrets/，guard 挡着别的工具读它
 *   · 只能对配置里指定的那一个导出项目操作
 *   · 只调「触发流水线」和「读状态/日志」，不碰代码
 */
import { Type } from "@earendil-works/pi-ai";
import {
	defineTool,
	type ExtensionAPI,
} from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { createInterface } from "node:readline";

// 导出可能要跑几分钟，这里给足时间
const EXPORT_TIMEOUT_MS = 660_000;

function textResult(value: unknown) {
	return {
		content: [{ type: "text" as const, text: JSON.stringify(value) }],
		details: {},
	};
}

async function callExportTool(request: unknown) {
	const script = process.env.DWS_EXPORT_SCRIPT;
	if (!script) {
		throw new Error("dws export tool is not configured for this session");
	}
	const child = spawn(process.env.DWS_EXPORT_PYTHON || "python3", [script], {
		stdio: ["pipe", "pipe", "pipe"],
	});
	const lines = createInterface({ input: child.stdout });
	return await new Promise<unknown>((resolve, reject) => {
		const timer = setTimeout(() => {
			child.kill();
			reject(new Error("dws export tool timed out"));
		}, EXPORT_TIMEOUT_MS);
		lines.on("line", (line) => {
			clearTimeout(timer);
			child.kill();
			try {
				resolve(JSON.parse(line));
			} catch (error) {
				reject(new Error(`dws export tool returned invalid JSON: ${error}`));
			}
		});
		child.on("error", reject);
		child.stderr.on("data", () => {
			// 后端始终以 stdout JSON 表达结果，stderr 只作排障。
		});
		child.stdin.write(`${JSON.stringify(request)}\n`);
	});
}

const exportImage = defineTool({
	name: "export_image",
	label: "Export images to OSS",
	description:
		"Trigger the devops image-export pipeline: it pulls the given images from Harbor, " +
		"packs them and uploads to OSS, then prints a time-limited download link (2 hours). " +
		"Pass full image references with tags. By default it waits for the pipeline and " +
		"returns the download link; set wait to false to just kick it off. " +
		"Only this one export project is reachable — it cannot touch any other repository.",
	parameters: Type.Object(
		{
			images: Type.Array(Type.String(), {
				description:
					"Full image references including tag, e.g. registry.example.com/group/app:1.2.3",
			}),
			ref: Type.Optional(
				Type.String({ description: "Branch of the export project, default test." }),
			),
			name_from_image: Type.Optional(
				Type.Boolean({
					description:
						"true packages each image into its own archive (default); false packs all into one.",
				}),
			),
			file_prefix: Type.Optional(
				Type.String({
					description: "Archive name prefix, used when name_from_image is false.",
				}),
			),
			wait: Type.Optional(
				Type.Boolean({
					description: "Wait for completion and return the link. Default true.",
				}),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callExportTool({
				tool: "export_image",
				args: {
					images: params.images,
					...(params.ref !== undefined ? { ref: params.ref } : {}),
					...(params.name_from_image !== undefined
						? { name_from_image: params.name_from_image }
						: {}),
					...(params.file_prefix !== undefined
						? { file_prefix: params.file_prefix }
						: {}),
					...(params.wait !== undefined ? { wait: params.wait } : {}),
				},
			}),
		);
	},
});

const exportStatus = defineTool({
	name: "export_status",
	label: "Check export pipeline",
	description:
		"Check an export pipeline's status, its jobs, and (when finished successfully) " +
		"the OSS download link found in the job log. Use it when an export was started " +
		"without waiting, or when the link needs to be fetched again.",
	parameters: Type.Object(
		{
			pipeline_id: Type.Number({
				description: "Pipeline id returned when the export was triggered.",
			}),
			fetch_log: Type.Optional(
				Type.Boolean({
					description: "Read job logs to find the download link. Default false.",
				}),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callExportTool({
				tool: "export_status",
				args: {
					pipeline_id: params.pipeline_id,
					...(params.fetch_log !== undefined ? { fetch_log: params.fetch_log } : {}),
				},
			}),
		);
	},
});

const exportDownload = defineTool({
	name: "export_download",
	label: "Download exported archive",
	description:
		"Download an exported image archive from the OSS link to the local images directory. " +
		"The link comes from export_image or export_status and expires in 2 hours, so download " +
		"promptly after exporting.",
	parameters: Type.Object(
		{
			url: Type.String({ description: "Signed OSS download link." }),
			filename: Type.Optional(
				Type.String({ description: "Override the saved filename." }),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callExportTool({
				tool: "export_download",
				args: {
					url: params.url,
					...(params.filename !== undefined ? { filename: params.filename } : {}),
				},
			}),
		);
	},
});

const imageTransfer = defineTool({
	name: "image_transfer",
	label: "Upload and load image on server",
	description:
		"Upload an archived image to a project's server over SFTP and run docker load there. " +
		"Use it when the target server cannot pull from Harbor and must take the image as a " +
		"file. Server and credentials come from the project config; nothing secret is passed " +
		"through this tool.",
	parameters: Type.Object(
		{
			project: Type.String({ description: "Project name as configured in settings." }),
			local_path: Type.String({
				description: "Local archive path, usually returned by export_download.",
			}),
			remote_dir: Type.Optional(
				Type.String({
					description: "Directory on the server; defaults to the project deploy dir.",
				}),
			),
			load: Type.Optional(
				Type.Boolean({ description: "Run docker load after uploading. Default true." }),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callExportTool({
				tool: "image_transfer",
				args: {
					project: params.project,
					local_path: params.local_path,
					...(params.remote_dir !== undefined ? { remote_dir: params.remote_dir } : {}),
					...(params.load !== undefined ? { load: params.load } : {}),
				},
			}),
		);
	},
});

const imageDeliver = defineTool({
	name: "image_deliver",
	label: "Export and deliver an image",
	description:
		"One shot: export the images, download the archive, upload it to the project's server " +
		"and docker load it. Use it when an image is needed on a server that cannot pull from " +
		"Harbor. Picking a different container afterwards is a separate deploy call.",
	parameters: Type.Object(
		{
			project: Type.String({ description: "Project name as configured in settings." }),
			images: Type.Array(Type.String(), {
				description: "Full image references including tag.",
			}),
			ref: Type.Optional(
				Type.String({ description: "Export project branch, default test." }),
			),
			name_from_image: Type.Optional(
				Type.Boolean({ description: "One archive per image (default true)." }),
			),
			file_prefix: Type.Optional(
				Type.String({ description: "Archive prefix when name_from_image is false." }),
			),
			remote_dir: Type.Optional(
				Type.String({ description: "Directory on the server." }),
			),
			load: Type.Optional(
				Type.Boolean({ description: "Run docker load after upload. Default true." }),
			),
		},
		{ additionalProperties: false },
	),
	async execute(_toolCallId, params) {
		return textResult(
			await callExportTool({
				tool: "image_deliver",
				args: {
					project: params.project,
					images: params.images,
					...(params.ref !== undefined ? { ref: params.ref } : {}),
					...(params.name_from_image !== undefined
						? { name_from_image: params.name_from_image }
						: {}),
					...(params.file_prefix !== undefined
						? { file_prefix: params.file_prefix }
						: {}),
					...(params.remote_dir !== undefined ? { remote_dir: params.remote_dir } : {}),
					...(params.load !== undefined ? { load: params.load } : {}),
				},
			}),
		);
	},
});

export default function (pi: ExtensionAPI) {
	pi.registerTool(exportImage);
	pi.registerTool(exportStatus);
	pi.registerTool(exportDownload);
	pi.registerTool(imageTransfer);
	pi.registerTool(imageDeliver);
}
