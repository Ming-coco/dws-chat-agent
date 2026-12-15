"""桌面通知：有消息挂起待审核时在右下角弹一条。

用 Windows 自带的 Toast，不依赖第三方包。点击通知会打开管理中心的
待审核页面。

默认的 Toast 太素，一条灰底白字很容易被当成常规提醒划过去。这里做了
三件事让它显眼：标题带告警符号、正文先把「谁找你」放最前、停留更久。
scenario=urgent 让它在部分系统上停留更久；不放声音，免得打扰。

失败不能影响主流程：通知只是提醒，弹不出来顶多是晚一点看到，
不该让挂起本身出错。所以这里所有异常都吞掉并返回 False。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

LOG = logging.getLogger(__name__)

# Toast 里点击跳转的地址
_PAGE_URL = "http://127.0.0.1:8765/pending?id={pending_id}"

# PowerShell 脚本：用 Windows 运行时 API 发一条 Toast。
# 标题和正文都从环境变量读，避免命令行里出现引号转义问题。
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

$title = $env:DWS_NOTIFY_TITLE
$body = $env:DWS_NOTIFY_BODY
$url = $env:DWS_NOTIFY_URL

$template = @"
<toast activationType="protocol" launch="$url" scenario="urgent">
  <visual>
    <binding template="ToastGeneric">
      <text>$title</text>
      <text>$body</text>
      <text placement="attribution">点开去处理</text>
    </binding>
  </visual>
  <audio silent="true"/>
</toast>
"@

$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($template)
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('dws-chat-agent').Show($toast)
"""


def _truncate(text: str, limit: int) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def notify_pending(pending_id: int, label: str, draft: str) -> bool:
    """弹一条「有消息待确认」的通知。

    非 Windows 平台直接返回 False——这个功能只在本地开发机上用得上。
    """
    if os.name != "nt":
        return False

    # 标题带告警符号，正文先说是谁找、要干什么，再放草稿
    env = {
        **os.environ,
        "DWS_NOTIFY_TITLE": _truncate(f"⚠ 需要你确认 · {label}", 60),
        "DWS_NOTIFY_BODY": _truncate(f"拟回复：{draft}" if draft else "这条回复需要你定夺", 120),
        "DWS_NOTIFY_URL": _PAGE_URL.format(pending_id=pending_id),
    }

    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                _SCRIPT,
            ],
            capture_output=True,
            env=env,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as error:  # noqa: BLE001
        LOG.warning("toast notification failed: %s", error)
        return False

    if result.returncode != 0:
        detail = (result.stderr or b"").decode("utf-8", "replace").strip()[:300]
        LOG.warning("toast notification returned %s: %s", result.returncode, detail)
        return False
    return True


if __name__ == "__main__":
    # 手工试一下通知效果：python -m dws_dm_agent.notify
    ok = notify_pending(1, "示例联系人", "这条回复需要你确认之后才会发出去")
    print("sent" if ok else "failed")
    sys.exit(0 if ok else 1)
