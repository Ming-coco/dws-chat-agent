"""把某个项目的某个服务切到指定镜像并重启。

这是给 DSH 工具用的通用实现：项目连接信息来自 state/projects/<项目>.json，
镜像和容器名由调用方传进来。脚本只做「替换标签 → 拉取 → 起来 → 报状态」，
不猜要部署什么。

stdin  一行 JSON：{"tool": "deploy", "args": {project, service, image, ...}}
stdout 一行 JSON：{"ok": true, "text": "..."} 或 {"ok": false, "error": "..."}
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

# __file__ = <repo>/src/dws_dm_agent/runners/deploy_tools.py
# parents[0]=runners, [1]=dws_dm_agent, [2]=src, [3]=<repo>
STATE_DIR = Path(os.environ.get("DWS_STATE_DIR") or (Path(__file__).resolve().parents[3] / "state"))
PROJECTS = STATE_DIR / "projects"


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def _load_project(name: str) -> dict[str, Any]:
    path = PROJECTS / f"{name}.json"
    if not path.is_file():
        available = sorted(p.stem for p in PROJECTS.glob("*.json"))
        raise DeployError(
            f"没有项目 {name} 的配置。已配置的有：{', '.join(available) or '（无）'}。"
            "去「设置 → 项目配置」补上服务器信息。"
        )
    return json.loads(path.read_text(encoding="utf-8-sig"))


class DeployError(Exception):
    """可转述给模型的失败原因。"""


def _connect(server: dict[str, Any]):  # noqa: ANN202
    try:
        import paramiko
    except ImportError as error:
        raise DeployError("缺少 paramiko，无法 SSH：pip install paramiko") from error

    host = str(server.get("host") or "").strip()
    user = str(server.get("user") or "").strip()
    password = server.get("password") or ""
    port = int(server.get("port") or 22)
    if not host or not user:
        raise DeployError("项目配置里缺少服务器地址或用户名")
    if not password:
        raise DeployError("项目配置里没有服务器密码，当前只支持密码登录")

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username=user, password=password, timeout=20)
    except Exception as error:  # noqa: BLE001
        raise DeployError(f"连不上 {host}:{port}（{type(error).__name__}）：{error}") from error
    return client


def _run(client, command: str, timeout: int = 600) -> tuple[str, str]:  # noqa: ANN001
    _, stdout, stderr = client.exec_command(command, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace").strip()
    err = stderr.read().decode("utf-8", "replace").strip()
    return out, err


def deploy(args: dict[str, Any]) -> dict[str, Any]:
    project = str(args.get("project") or "").strip()
    service = str(args.get("service") or "").strip()
    image = str(args.get("image") or "").strip()

    if not project:
        raise DeployError("需要 project：要部署到哪个项目")
    if not service:
        raise DeployError("需要 service：要更新哪个容器的镜像")
    if not image or ":" not in image:
        raise DeployError("需要 image：完整镜像地址，形如 registry/仓库/名字:标签")

    config = _load_project(project)
    server = config.get("server") or {}
    # 配置文件里是驼峰 deployDir，早期版本写过 deploy_dir，两种都认
    deploy_dir = str(
        server.get("deployDir") or server.get("deploy_dir") or ""
    ).strip()
    if not deploy_dir:
        raise DeployError(f"项目 {project} 没有配置部署目录（deployDir）")

    client = _connect(server)
    steps: list[str] = []
    try:
        compose = f"{deploy_dir}/docker-compose.yml"
        out, _ = _run(client, f"test -f {compose} && echo yes || echo no")
        if out != "yes":
            raise DeployError(f"服务器上没有 {compose}")

        # 找到容器当前用的镜像，作为回滚线索
        out, _ = _run(
            client,
            f"grep -A3 '^  {service}:' {compose} | grep -m1 'image:' | sed 's/.*image: *//'",
        )
        previous = out.strip()
        if not previous:
            raise DeployError(f"在 {compose} 里找不到服务 {service} 的 image 配置")
        steps.append(f"当前镜像：{previous}")
        if previous == image:
            return {
                "ok": True,
                "text": f"{project} / {service} 已经是 {image}，没有变化。",
            }

        # 备份 compose，替换标签
        stamp = time.strftime("%Y%m%d%H%M%S")
        backup = f"{compose}.bak-{stamp}"
        out, err = _run(client, f"cp {compose} {backup} && echo ok")
        if out != "ok":
            raise DeployError(f"备份 compose 失败：{err or out}")
        steps.append(f"已备份：{backup}")

        out, err = _run(
            client,
            f"sed -i 's|{previous}|{image}|g' {compose} && grep -c '{image}' {compose}",
        )
        if not out.strip().isdigit():
            raise DeployError(f"替换镜像标签失败：{err or out}")
        steps.append(f"已把 {service} 的镜像改成 {image}")

        out, err = _run(client, f"docker pull {image} 2>&1 | tail -3", timeout=900)
        steps.append(f"拉取镜像：{out.splitlines()[-1] if out else '无输出'}")

        out, err = _run(
            client,
            f"cd {deploy_dir} && (docker-compose up -d {service} 2>&1 || docker compose up -d {service} 2>&1) | tail -6",
            timeout=900,
        )
        steps.append(f"重启：{out or err or '无输出'}")

        # 等一会儿看容器状态
        time.sleep(20)
        out, _ = _run(
            client,
            f"docker ps --filter name={service} --format '{{{{.Names}}}}\t{{{{.Status}}}}'",
        )
        steps.append(f"容器状态：{out or '未找到容器'}")
    finally:
        client.close()

    return {
        "ok": True,
        "text": f"{project} / {service} 已切换到 {image}\n\n" + "\n".join(steps),
        "previousImage": previous,
    }


def handle(request: dict[str, Any]) -> dict[str, Any]:
    tool = str(request.get("tool") or "")
    args = request.get("args") or {}
    try:
        if tool == "deploy":
            return deploy(args)
        return {"ok": False, "error": f"未知工具：{tool}"}
    except DeployError as error:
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
