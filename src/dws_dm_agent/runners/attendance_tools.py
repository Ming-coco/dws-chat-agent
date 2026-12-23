"""考勤查询：请假、打卡、考勤摘要。

agent 之前答不了「某人今天是不是请假了」这类问题——它手上只有代码、
单据和数据库，看得到业务数据看不到人。这里把 dws 的考勤能力接进来。

stdin  一行 JSON：{"tool": "attendance_leave", "args": {...}}
stdout 一行 JSON：{"ok": true, "text": "..."} 或 {"ok": false, "error": "..."}
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any

# dws 可执行文件。和 jira/gitlab 一样，路径由环境变量给，读不到就用 PATH。
TIMEOUT_SECONDS = 60

# 审批类型在 dws 里的取值
_TYPE_ALIASES = {
    "leave": "leave",
    "请假": "leave",
    "overtime": "overtime",
    "加班": "overtime",
    "trip": "trip",
    "外出": "trip",
    "出差": "trip",
    "patch": "patch",
    "补卡": "patch",
}


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


class AttendanceError(Exception):
    """可以转述给模型的失败原因。"""


def _dws(*args: str) -> dict[str, Any]:
    """调一次 dws 并要求 json 输出。"""
    import os

    binary = os.environ.get("DWS_BIN") or "dws"
    command = [binary, *args, "--format", "json"]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_SECONDS,
        )
    except FileNotFoundError as error:
        raise AttendanceError(
            "找不到 dws 命令，考勤查询需要本机装好钉钉 CLI"
        ) from error
    except subprocess.TimeoutExpired as error:
        raise AttendanceError("考勤查询超时，稍后再试") from error

    raw = (completed.stdout or "").strip()
    if not raw:
        detail = (completed.stderr or "").strip()[:300]
        raise AttendanceError(f"考勤查询没有返回内容：{detail or '无输出'}")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise AttendanceError(f"考勤查询返回的不是 JSON：{raw[:200]}") from error

    if isinstance(payload, dict) and payload.get("ok") is False:
        message = (payload.get("error") or {}).get("message") or "查询失败"
        raise AttendanceError(str(message)[:300])
    return payload


def _ms_to_local(value: Any) -> str:
    """dws 的时间是毫秒时间戳，转成本地时间字符串。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return str(value or "")
    if number <= 0:
        return ""
    return datetime.fromtimestamp(number / 1000).strftime("%Y-%m-%d %H:%M")


def _default_range(start: str = "", end: str = "") -> tuple[str, str]:
    """没给时间范围时默认查最近 14 天。"""
    today = datetime.now()
    if not end:
        end = today.strftime("%Y-%m-%d")
    if not start:
        start = (today - timedelta(days=14)).strftime("%Y-%m-%d")
    return start, end


def describe_leave(user_id: str, kinds: str, start: str, end: str) -> dict[str, Any]:
    """查请假/加班/出差/补卡审批单。"""
    uid = (user_id or "").strip()
    if not uid:
        raise AttendanceError("需要 user_id：查谁的考勤")

    accepted = []
    for piece in (kinds or "leave").replace("，", ",").split(","):
        key = piece.strip().lower()
        mapped = _TYPE_ALIASES.get(key) or _TYPE_ALIASES.get(piece.strip())
        if mapped and mapped not in accepted:
            accepted.append(mapped)
    if not accepted:
        accepted = ["leave"]

    start, end = _default_range(start, end)
    payload = _dws(
        "attendance", "+list-approve",
        "--users", uid,
        "--types", ",".join(accepted),
        "--start", start,
        "--end", end,
    )
    data = payload.get("data") or {}
    approvals = data.get("approvals") or []

    lines = [f"查询范围 {start} ~ {end}，类型 {'/'.join(accepted)}"]
    if not approvals:
        lines.append("没有对应的审批单。")
        return {"text": "\n".join(lines), "count": 0}

    lines.append(f"共 {len(approvals)} 条：")
    for item in sorted(approvals, key=lambda x: x.get("beginTime") or 0, reverse=True):
        begin = _ms_to_local(item.get("beginTime"))
        finish = _ms_to_local(item.get("endTime"))
        duration = item.get("duration") or ""
        unit = "天" if item.get("durationUnit") == "DAY" else (item.get("durationUnit") or "")
        name = item.get("subType") or item.get("tagName") or "审批"
        lines.append(f"  · {name} {duration}{unit}  {begin} → {finish}")
    return {"text": "\n".join(lines), "count": len(approvals)}


def describe_check(user_id: str, start: str, end: str) -> dict[str, Any]:
    """查打卡流水。不传 user_id 时查本人。"""
    uid = (user_id or "").strip()
    start, end = _default_range(start, end)

    if uid:
        payload = _dws(
            "attendance", "+check-record",
            "--users", uid,
            "--start", start,
            "--end", end,
        )
    else:
        payload = _dws("attendance", "+my-attendance")

    data = payload.get("data") or payload
    records = data.get("records") or []
    if not records:
        return {"text": f"{start} ~ {end} 没有打卡记录。", "count": 0}

    lines = [f"打卡记录 {start} ~ {end}，共 {len(records)} 次："]
    for item in records:
        when = _ms_to_local(item.get("userCheckTime") or item.get("gmtCreate"))
        kind = "上班" if item.get("checkType") == "OnDuty" else "下班"
        place = item.get("deviceName") or item.get("userAddress") or ""
        legal = "" if item.get("isLegal") == "Y" else "（异常）"
        lines.append(f"  · {when} {kind} {place}{legal}")
    return {"text": "\n".join(lines), "count": len(records)}


def handle(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        return {"ok": False, "error": "请求格式不对"}
    tool = str(request.get("tool") or "").strip()
    args = request.get("args")
    if not isinstance(args, dict):
        args = {}

    try:
        if tool == "attendance_leave":
            result = describe_leave(
                str(args.get("user_id") or ""),
                str(args.get("types") or "leave"),
                str(args.get("start") or ""),
                str(args.get("end") or ""),
            )
            return {"ok": True, **result}
        if tool == "attendance_check":
            result = describe_check(
                str(args.get("user_id") or ""),
                str(args.get("start") or ""),
                str(args.get("end") or ""),
            )
            return {"ok": True, **result}
        return {"ok": False, "error": f"未知工具：{tool}"}
    except AttendanceError as error:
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
