"""镜像交付：导出 → 下载 → 传服务器 → docker load。

有些服务器上没有 Harbor 的拉取权限，只能走这条路：
把镜像从 Harbor 导出成 tar.gz，下下来，传上去，本地 load。

每一步都可以单独调，也可以一把跑完：
  export_image      只导出，拿流水线号和下载链接
  export_download   把导出的包下到本地
  image_transfer    传到服务器并 docker load
  image_deliver     export → download → transfer 一条龙

凭据都在项目配置里（state/projects/<项目>.json 的 server 段），
不额外引入新文件。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_REF = "test"


def _export_project() -> str:
    """导出流水线所在的项目。

    放在配置里而不是写死在代码里：同一个仓库可能被不同部署复用，
    项目路径属于部署信息，不该跟着代码走。
    """
    value = os.environ.get("GITLAB_EXPORT_PROJECT", "").strip()
    if not value:
        raise ExportError(
            "没有配置导出项目。请在 .env 里设置 GITLAB_EXPORT_PROJECT=<组/项目路径>"
        )
    return value

POLL_INTERVAL_SECONDS = 6
POLL_TIMEOUT_SECONDS = 600
HTTP_TIMEOUT_SECONDS = 30
DOWNLOAD_CHUNK = 1024 * 256


class ExportError(Exception):
    """可以转述给模型的失败原因。"""


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


# ---------------------------------------------------------------- 凭据与请求


def _secret_path() -> Path:
    configured = os.environ.get("DWS_EXPORT_TOKEN_FILE")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "state" / "secrets" / "gitlab-export-token"


def _load_token() -> str:
    path = _secret_path()
    try:
        token = path.read_text(encoding="ascii").strip()
    except OSError as error:
        raise ExportError(f"读不到导出凭据（{path}）") from error
    if not token:
        raise ExportError("导出凭据文件是空的")
    return token


def _base_url() -> str:
    value = (os.environ.get("GITLAB_BASE_URL") or "").strip()
    if not value:
        raise ExportError("没有配置 GitLab 地址。请在 .env 里设置 GITLAB_BASE_URL")
    return value.rstrip("/")


def _project_path() -> str:
    return urllib.parse.quote(_export_project(), safe="")


def _request(
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> Any:
    token = _load_token()
    url = _base_url() + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None
    headers = {"PRIVATE-TOKEN": token}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        detail = error.read(400).decode("utf-8", "replace")
        if error.code == 401:
            raise ExportError("导出凭据无效或已过期") from error
        if error.code == 403:
            raise ExportError("导出凭据没有这个操作的权限") from error
        raise ExportError(f"GitLab 返回 {error.code}：{detail[:200]}") from error
    except urllib.error.URLError as error:
        raise ExportError(f"连不上 GitLab：{error.reason}") from error
    return json.loads(raw) if raw.strip() else None


def _pipeline(pipeline_id: int) -> dict[str, Any]:
    return _request("GET", f"/api/v4/projects/{_project_path()}/pipelines/{pipeline_id}")


def _jobs(pipeline_id: int) -> list[dict[str, Any]]:
    result = _request(
        "GET", f"/api/v4/projects/{_project_path()}/pipelines/{pipeline_id}/jobs"
    )
    return result if isinstance(result, list) else []


def _job_log(job_id: int) -> str:
    token = _load_token()
    url = f"{_base_url()}/api/v4/projects/{_project_path()}/jobs/{job_id}/trace"
    request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raise ExportError(f"读日志失败：HTTP {error.code}") from error
    except urllib.error.URLError as error:
        raise ExportError(f"读日志时连不上 GitLab：{error.reason}") from error


def _find_download_links(log: str) -> list[str]:
    links: list[str] = []
    for match in re.finditer(r"https?://[^\s'\"<>]+", log):
        url = match.group(0).rstrip(".,;)")
        if any(marker in url for marker in ("oss", "aliyuncs", ".zip", ".tar")):
            if url not in links:
                links.append(url)
    return links


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------- 导出


def _trigger(ref: str, images: list[str], name_from_image: bool, prefix: str) -> dict[str, Any]:
    variables = [
        {"key": "IMAGE_LIST", "value": " ".join(images)},
        {"key": "NAME_FROM_IMAGE", "value": "true" if name_from_image else "false"},
    ]
    if not name_from_image and prefix:
        variables.append({"key": "FILE_PREFIX", "value": prefix})
    return _request(
        "POST",
        f"/api/v4/projects/{_project_path()}/pipeline",
        body={"ref": ref, "variables": variables},
    )


def export_images(
    images: list[str],
    ref: str,
    name_from_image: bool,
    prefix: str,
    wait: bool,
) -> dict[str, Any]:
    if not images:
        raise ExportError("需要至少一个镜像地址")

    pipeline = _trigger(ref, images, name_from_image, prefix)
    pipeline_id = pipeline.get("id")
    if not pipeline_id:
        raise ExportError("触发成功但没拿到流水线编号")

    base = _base_url()
    lines = [
        f"已触发导出流水线 #{pipeline_id}（分支 {ref}）",
        f"镜像：{' '.join(images)}",
        f"查看进度：{base}/{EXPORT_PROJECT}/-/pipelines/{pipeline_id}",
    ]
    if not wait:
        lines.append("")
        lines.append("没有等待结果。要看状态再说一声。")
        return {
            "text": "\n".join(lines),
            "pipelineId": pipeline_id,
            "status": pipeline.get("status", "created"),
        }

    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    status = pipeline.get("status") or "created"
    while time.monotonic() < deadline:
        time.sleep(POLL_INTERVAL_SECONDS)
        current = _pipeline(pipeline_id)
        status = current.get("status") or status
        if status in {"success", "failed", "canceled", "skipped"}:
            break

    lines.append(f"最终状态：{status}")

    links: list[str] = []
    if status == "success":
        for job in _jobs(pipeline_id):
            if job.get("status") != "success":
                continue
            links.extend(_find_download_links(_job_log(job["id"])))
        if links:
            lines.append("")
            lines.append("下载地址（2 小时内有效）：")
            for link in links[:5]:
                lines.append(f"  {link}")
        else:
            lines.append("作业成功了但日志里没找到下载链接，去进度页搜 https://")
    elif status == "failed":
        failed = [job for job in _jobs(pipeline_id) if job.get("status") == "failed"]
        if failed:
            job = failed[0]
            log = _job_log(job["id"])
            lines.append(f"失败的作业：{job.get('name')}")
            lines.append("日志尾部：")
            lines.append(_truncate(log[-1200:], 1200))
    elif status not in {"canceled", "skipped"}:
        lines.append("等待超时，流水线可能还在跑。")

    return {
        "text": "\n".join(lines),
        "pipelineId": pipeline_id,
        "status": status,
        "links": links,
    }


def pipeline_status(pipeline_id: int, fetch_log: bool) -> dict[str, Any]:
    pipeline = _pipeline(pipeline_id)
    base = _base_url()
    lines = [
        f"流水线 #{pipeline_id}：{pipeline.get('status')}",
        f"分支：{pipeline.get('ref')}",
        f"链接：{base}/{EXPORT_PROJECT}/-/pipelines/{pipeline_id}",
    ]
    jobs = _jobs(pipeline_id)
    if jobs:
        lines.append("")
        lines.append("作业：")
        for job in jobs:
            lines.append(f"  · {job.get('name')} - {job.get('status')}")

    links: list[str] = []
    if fetch_log:
        for job in jobs:
            if job.get("status") not in {"success", "failed"}:
                continue
            log = _job_log(job["id"])
            if job.get("status") == "success":
                links = _find_download_links(log)
                if links:
                    lines.append("")
                    lines.append("下载地址：")
                    for link in links[:5]:
                        lines.append(f"  {link}")
                    break
            else:
                lines.append("")
                lines.append(f"作业 {job.get('name')} 失败，日志尾部：")
                lines.append(_truncate(log[-1500:], 1500))
                break

    return {"text": "\n".join(lines), "status": pipeline.get("status"), "links": links}


# ---------------------------------------------------------------- 下载


def _images_dir() -> Path:
    configured = os.environ.get("DWS_IMAGES_DIR")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[3] / "state" / "images"


def download(url: str, filename: str = "") -> dict[str, Any]:
    """下载导出包到本地。文件名从 URL 里取，去掉签名参数。"""
    if not url.startswith("http"):
        raise ExportError("需要一个 http(s) 下载地址")

    name = filename.strip()
    if not name:
        path_part = urllib.parse.urlparse(url).path
        name = Path(path_part).name or f"image-{int(time.time())}.tar.gz"
        if not name.endswith((".tar.gz", ".tgz", ".tar", ".zip")):
            name += ".tar.gz"

    target_dir = _images_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / name

    request = urllib.request.Request(url, headers={"User-Agent": "dws-chat-agent"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, target.open("wb") as handle:
            shutil.copyfileobj(response, handle, DOWNLOAD_CHUNK)
    except urllib.error.HTTPError as error:
        raise ExportError(f"下载失败：HTTP {error.code}（链接可能已过期，重新导出一次）") from error
    except urllib.error.URLError as error:
        raise ExportError(f"下载时连不上：{error.reason}") from error

    size_mb = round(target.stat().st_size / (1024 * 1024), 1)
    return {
        "text": f"已下载到 {target}（{size_mb} MB）",
        "path": str(target),
        "sizeMb": size_mb,
    }


# ---------------------------------------------------------------- 传服务器


def _load_project(project: str) -> dict[str, Any]:
    state_dir = Path(os.environ.get("DWS_STATE_DIR") or (Path(__file__).resolve().parents[3] / "state"))
    path = state_dir / "projects" / f"{project}.json"
    if not path.is_file():
        available = sorted(p.stem for p in (state_dir / "projects").glob("*.json"))
        raise ExportError(
            f"没有项目 {project} 的配置。已有：{', '.join(available) or '（无）'}"
        )
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _connect(server: dict[str, Any]):  # noqa: ANN202
    try:
        import paramiko
    except ImportError as error:
        raise ExportError("缺少 paramiko，无法 SSH") from error

    host = str(server.get("host") or "").strip()
    user = str(server.get("user") or "").strip()
    password = server.get("password") or ""
    port = int(server.get("port") or 22)
    if not host or not user or not password:
        raise ExportError("项目配置里缺少服务器地址、用户名或密码")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username=user, password=password, timeout=20)
    except Exception as error:  # noqa: BLE001
        raise ExportError(f"连不上 {host}：{type(error).__name__}: {error}") from error
    return client


def _run(client, command: str, timeout: int = 900) -> tuple[str, str]:  # noqa: ANN001
    _, stdout, stderr = client.exec_command(command, timeout=timeout)
    return (
        stdout.read().decode("utf-8", "replace").strip(),
        stderr.read().decode("utf-8", "replace").strip(),
    )


def transfer(project: str, local_path: str, remote_dir: str, load: bool) -> dict[str, Any]:
    """把 tar.gz 传到服务器并（可选）docker load。"""
    source = Path(local_path)
    if not source.is_file():
        raise ExportError(f"本地没有这个文件：{local_path}")

    config = _load_project(project)
    server = config.get("server") or {}
    deploy_dir = str(server.get("deployDir") or server.get("deploy_dir") or "").strip()
    target_dir = remote_dir.strip() or deploy_dir or "/tmp"
    remote_path = f"{target_dir.rstrip('/')}/{source.name}"

    client = _connect(server)
    lines: list[str] = []
    try:
        _run(client, f"mkdir -p {target_dir}")

        size_mb = round(source.stat().st_size / (1024 * 1024), 1)
        lines.append(f"上传 {source.name}（{size_mb} MB）→ {remote_path}")
        sftp = client.open_sftp()
        try:
            sftp.put(str(source), remote_path)
        finally:
            sftp.close()

        out, _ = _run(client, f"ls -lh {remote_path} | awk '{{print $5}}'")
        lines.append(f"服务器上已有：{out or '（大小未知）'}")

        if load:
            lines.append("开始 docker load…")
            out, err = _run(client, f"cd {target_dir} && docker load -i {source.name}", timeout=1800)
            if out:
                lines.append(out[-800:])
            if err and "Loaded image" not in err:
                lines.append(f"stderr: {err[-400:]}")
            if "Loaded image" not in (out + err):
                raise ExportError(f"docker load 可能失败：{(err or out)[-300:]}")

            # 列出刚加载的镜像名，方便下一步改 compose
            out, _ = _run(
                client,
                f"docker images --format '{{{{.Repository}}}}:{{{{.Tag}}}}' | head -5",
            )
            if out:
                lines.append("服务器上的镜像（前 5 个）：")
                for line in out.splitlines():
                    lines.append(f"  {line}")
    finally:
        client.close()

    return {"text": "\n".join(lines), "remotePath": remote_path}


# ---------------------------------------------------------------- 一条龙


def deliver(
    project: str,
    images: list[str],
    ref: str,
    name_from_image: bool,
    prefix: str,
    remote_dir: str,
    load: bool,
) -> dict[str, Any]:
    """导出 → 下载 → 传服务器 → load。"""
    steps: list[str] = []

    exported = export_images(images, ref, name_from_image, prefix, wait=True)
    steps.append(exported["text"])
    if exported.get("status") != "success":
        return {"text": "\n\n".join(steps), "stopped": "导出失败"}
    links = exported.get("links") or []
    if not links:
        return {"text": "\n\n".join(steps), "stopped": "没拿到下载链接"}

    downloaded = download(links[0])
    steps.append(downloaded["text"])

    transferred = transfer(project, downloaded["path"], remote_dir, load)
    steps.append(transferred["text"])

    return {
        "text": "\n\n".join(steps),
        "pipelineId": exported.get("pipelineId"),
        "localPath": downloaded["path"],
        "remotePath": transferred["remotePath"],
    }


# ---------------------------------------------------------------- 入口


def handle(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        return {"ok": False, "error": "请求格式不对"}
    tool = str(request.get("tool") or "").strip()
    args = request.get("args")
    if not isinstance(args, dict):
        args = {}

    def as_images(value: Any) -> list[str]:
        if isinstance(value, str):
            return [item for item in value.replace(",", " ").split() if item]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        return []

    try:
        if tool == "export_image":
            return {
                "ok": True,
                **export_images(
                    as_images(args.get("images")),
                    str(args.get("ref") or DEFAULT_REF),
                    args.get("name_from_image") is not False,
                    str(args.get("file_prefix") or ""),
                    args.get("wait") is not False,
                ),
            }
        if tool == "export_status":
            pipeline_id = int(args.get("pipeline_id") or 0)
            if not pipeline_id:
                raise ExportError("需要 pipeline_id")
            return {"ok": True, **pipeline_status(pipeline_id, bool(args.get("fetch_log")))}
        if tool == "export_download":
            url = str(args.get("url") or "").strip()
            if not url:
                raise ExportError("需要下载地址 url")
            return {"ok": True, **download(url, str(args.get("filename") or ""))}
        if tool == "image_transfer":
            return {
                "ok": True,
                **transfer(
                    str(args.get("project") or ""),
                    str(args.get("local_path") or ""),
                    str(args.get("remote_dir") or ""),
                    args.get("load") is not False,
                ),
            }
        if tool == "image_deliver":
            return {
                "ok": True,
                **deliver(
                    str(args.get("project") or ""),
                    as_images(args.get("images")),
                    str(args.get("ref") or DEFAULT_REF),
                    args.get("name_from_image") is not False,
                    str(args.get("file_prefix") or ""),
                    str(args.get("remote_dir") or ""),
                    args.get("load") is not False,
                ),
            }
        return {"ok": False, "error": f"未知工具：{tool}"}
    except ExportError as error:
        return {"ok": False, "error": str(error)}
    except Exception as error:  # noqa: BLE001 桥接层不能崩
        return {"ok": False, "error": f"{type(error).__name__}: {error}"}


def main() -> int:
    try:
        raw = sys.stdin.buffer.readline().decode("utf-8", "replace")
        request = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as error:
        _emit({"ok": False, "error": f"请求不是合法 JSON：{error}"})
        return 0
    _emit(handle(request))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
