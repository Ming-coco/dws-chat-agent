"""DWS Chat Agent 内置工具：把当天（或指定日期）在本地工作区实际做的事，填成智管工时草稿。

用法（由 Agent 调用，也可手工）：
    python -m dws_dm_agent.tools.zhiguan_worklog fill              # 今天
    python -m dws_dm_agent.tools.zhiguan_worklog fill --date 2026-11-03
    python -m dws_dm_agent.tools.zhiguan_worklog fill --date 2026-11-03 --date 2026-11-04
    python -m dws_dm_agent.tools.zhiguan_worklog fill --dry-run    # 只算不写

设计约束：
  * 只创建草稿（save_worklog_draft），**不提交**（submit 需要 worklog:submit，默认没有授权）。
  * 工时按「有改动的目录」凑到 default_daily_hours，四舍五入到 0.5 小时；不做平均分配。
  * 目录 → 智管填写对象的映射写在 state/zhiguan/config.json 的 mappings 里；
    未确认的目录（confirmed=false）一律记到「日常工作」，不去猜项目。
  * 幂等：同一日期已有草稿或已有正式工时时跳过，避免重复写。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

DEFAULT_STATE_DIR = Path(__file__).resolve().parents[3] / "zhiguan_state"
CONFIG_NAME = "config.json"
TOKEN_NAME = "token.json"
LOG_NAME = "fill-log.jsonl"
HOLIDAY_CACHE = "holidays.json"
HOLIDAY_API = "https://timor.tech/api/holiday/year/%d"

# 首次运行如果本地还没有 token，就从这些位置导入（授权流程产出的临时文件）。
TOKEN_IMPORT_CANDIDATES = [
    Path(os.environ.get("TEMP", "")) / "dsh-MgYccB" / "zhiguan_mcp_token.json",
    Path(os.environ.get("TEMP", "")) / "zhiguan_mcp_token.json",
]


# --------------------------------------------------------------------------- utils


def log(msg: str) -> None:
    print(msg, flush=True)


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default
    return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- MCP


class AuthExpired(RuntimeError):
    """refresh_token 失效，必须人工重新授权。"""


class McpClient:
    def __init__(self, cfg: dict, state_dir: Path):
        self.cfg = cfg
        self.state_dir = state_dir
        self.base = cfg["mcp"]["base"]
        self.resource = cfg["mcp"]["resource"]
        self.client_id = cfg["mcp"]["client_id"]
        self.token_path = state_dir / cfg["mcp"].get("token_path", TOKEN_NAME)
        self.proto = "2025-06-18"
        self.session_id = None
        self.token = None

    # ---- oauth ----
    def load_token(self) -> dict:
        if not self.token_path.exists():
            self.import_token()
        tok = load_json(self.token_path, None)
        if not tok or not tok.get("access_token"):
            raise RuntimeError(
                "没有可用的智管 token（%s）。请先跑一次授权：\n"
                "  python -m dws_dm_agent.tools.zhiguan_auth" % self.token_path
            )
        self.token = tok
        return tok

    def import_token(self) -> bool:
        for cand in TOKEN_IMPORT_CANDIDATES:
            try:
                if cand.exists():
                    data = load_json(cand, None)
                    if data and data.get("access_token"):
                        save_json(self.token_path, data)
                        log("[token] 已从 %s 导入" % cand)
                        return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def refresh(self) -> dict:
        tok = self.token
        form = {
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": self.client_id,
            "resource": self.resource,
        }
        req = urllib.request.Request(
            self.base + "/api/work-hours/mcp/oauth/token",
            data=urllib.parse.urlencode(form).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                new = json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            detail = (exc.read() or b"").decode("utf-8", "replace")[:300]
            raise AuthExpired(
                "refresh_token 已失效（HTTP %s）%s\n"
                "需要重新授权：\n"
                "  python -m dws_dm_agent.tools.zhiguan_worklog authorize\n"
                "  python -m dws_dm_agent.tools.zhiguan_worklog authorize --code <回调里的 code>"
                % (exc.code, ("：" + detail) if detail else ""))
        new["obtained_at"] = int(time.time())
        new.setdefault("client_id", self.client_id)
        new.setdefault("resource", self.resource)
        if "refresh_token" not in new:
            new["refresh_token"] = tok["refresh_token"]
        self.token = new
        save_json(self.token_path, new)
        return new

    def ensure_token(self) -> dict:
        tok = self.load_token()
        expires_in = tok.get("expires_in", 3600)
        if time.time() > tok.get("obtained_at", 0) + expires_in - 120:
            log("[token] 已过期，正在刷新…")
            return self.refresh()
        return tok

    # ---- rpc ----
    def _post(self, payload, session_id=None, proto=None):
        req = urllib.request.Request(
            self.resource, data=json.dumps(payload).encode(), method="POST"
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        req.add_header("Authorization", "Bearer " + self.token["access_token"])
        if session_id:
            req.add_header("Mcp-Session-Id", session_id)
        if proto:
            req.add_header("MCP-Protocol-Version", proto)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, dict(r.headers), r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8", "replace")

    @staticmethod
    def _parse(raw, ctype):
        if "text/event-stream" in (ctype or ""):
            msgs = []
            for chunk in raw.split("\n\n"):
                data = [ln[5:].strip() for ln in chunk.splitlines() if ln.startswith("data:")]
                if data:
                    msgs.append("\n".join(data))
            return json.loads(msgs[-1]) if msgs else {}
        return json.loads(raw) if raw.strip() else {}

    def connect(self):
        self.ensure_token()
        status, headers, raw = self._post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": self.proto,
                    "capabilities": {},
                    "clientInfo": {"name": "dws-chat-agent", "version": "1.0"},
                },
            }
        )
        if status == 401:
            self.refresh()
            return self.connect()
        if status != 200:
            raise RuntimeError("initialize 失败 HTTP %s: %s" % (status, raw[:300]))
        ctype = headers.get("Content-Type") or headers.get("content-type")
        self.session_id = headers.get("Mcp-Session-Id") or headers.get("mcp-session-id")
        try:
            proto = (self._parse(raw, ctype).get("result") or {}).get("protocolVersion")
        except Exception:  # noqa: BLE001
            proto = None
        self.proto = proto or self.proto
        self._post(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            self.session_id,
            self.proto,
        )
        return self

    def call(self, name: str, arguments: dict, rid: int = 2) -> dict:
        status, headers, raw = self._post(
            {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            self.session_id,
            self.proto,
        )
        if status != 200:
            raise RuntimeError("tools/call %s 失败 HTTP %s: %s" % (name, status, raw[:400]))
        body = self._parse(raw, headers.get("Content-Type") or headers.get("content-type"))
        if body.get("error"):
            raise RuntimeError("tools/call %s 返回错误: %s" % (name, json.dumps(body["error"], ensure_ascii=False)))
        result = body.get("result") or {}
        content = result.get("content") or []
        text = content[0].get("text", "") if content else ""
        try:
            data = json.loads(text)
        except Exception:  # noqa: BLE001
            data = {"raw": text}
        data["_isError"] = bool(result.get("isError"))
        return data


# --------------------------------------------------------------------------- evidence


def run(cmd, cwd, timeout=60):
    try:
        out = subprocess.run(
            cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return out.stdout if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def git_repos(root: Path, max_depth: int = 3):
    """Find .git dirs under root (bounded depth, skip node_modules)."""
    repos = []
    root = Path(root)
    if not root.exists():
        return repos
    if (root / ".git").exists():
        repos.append(root)
    base_depth = len(root.parts)
    for dirpath, dirnames, _ in os.walk(root):
        cur = Path(dirpath)
        depth = len(cur.parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [
            d for d in dirnames
            if d not in (".git", "node_modules", ".venv", "__pycache__", "dist", "build", "target", ".idea")
        ]
        if (cur / ".git").exists() and cur != root:
            repos.append(cur)
    return repos


def git_identity(repo: Path) -> list:
    """这个仓库里配置的 git 身份；取不到就返回空表。"""
    seen, out = set(), []
    for key in ("user.email", "user.name"):
        for scope in (["--local"], ["--global"]):
            value = run(["git", "config"] + scope + [key], repo).strip()
            if value and value.lower() not in seen:
                seen.add(value.lower())
                out.append(value)
    return out


DEFAULT_GIT_AUTHOR = "hangyi"


def author_filters(cfg: dict, repo: Path) -> list:
    """哪些作者算「我」的提交。

    优先用 config.git_authors；没配就用仓库自己的 user.email / user.name；
    都取不到时才退回 DEFAULT_GIT_AUTHOR。别人的提交一律不算我的工时。
    """
    configured = [str(x) for x in (cfg.get("git_authors") or []) if str(x).strip()]
    if configured:
        return configured
    return git_identity(repo) or [DEFAULT_GIT_AUTHOR]


def is_my_commit(authors: list, name: str, email: str) -> bool:
    hay = ("%s <%s>" % (name or "", email or "")).lower()
    for pattern in authors:
        token = str(pattern or "").strip().lower()
        if token and token in hay:
            return True
    return False


def git_activity(repo: Path, day: datetime, authors: list | None = None) -> dict:
    since = day.replace(hour=0, minute=0, second=0).isoformat()
    until = (day + timedelta(days=1)).replace(hour=0, minute=0, second=0).isoformat()
    # 正文里常常写着「为什么改」「提升了多少」，只取标题会把最有用的信息丢掉
    out = run(
        ["git", "log", "--all", "--since=" + since, "--until=" + until,
         "--pretty=format:%ad%x1f%an%x1f%ae%x1f%s%x1f%b%x1e", "--date=format:%H:%M"],
        repo,
    )
    commits, times = [], []
    others = []
    for chunk in out.split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        parts = chunk.split("\x1f")
        if len(parts) < 4:
            continue
        stamp, name, email, subject = parts[0], parts[1], parts[2], parts[3].strip()
        body = parts[4] if len(parts) > 4 else ""
        if authors and not is_my_commit(authors, name, email):
            if subject and not subject.startswith("Merged notes"):
                others.append("%s:%s" % (name, subject))
            continue
        times.append(stamp)
        if subject and not subject.startswith("Merged notes"):
            commits.append({"subject": subject, "body": body})
    status = run(["git", "status", "--porcelain"], repo)
    dirty = len([l for l in status.splitlines() if l.strip()])
    return {"repo": repo.name, "commits": len(times),
            "subjects": [c["subject"] for c in commits], "details": commits,
            "first": (times[-1] if times else None),
            "last": (times[0] if times else None), "dirty": dirty, "times": times, "others": others}


# 这些目录/文件是工具自己产生的副产物，算进「今天改了 N 个文件」只会让日志变得没法看
DEFAULT_NOISE = [
    r"\\\.[^\\]+\\",          # 任意以点开头的目录：.idea / .acl-recovery / .pg-audit / .git 等
    r"\\node_modules\\", r"\\__pycache__\\", r"\\dist\\", r"\\build\\", r"\\target\\",
    r"\\tmp\\",
    r"\.class$", r"\.pyc$", r"\.log$", r"\.tmp$",
]


def file_activity(root: Path, day: datetime, patterns, max_depth: int) -> dict:
    """Count files modified that day, and remember a few representative paths."""
    start = day.replace(hour=0, minute=0, second=0)
    end = start + timedelta(days=1)
    ex = [re.compile(p) for p in list(DEFAULT_NOISE) + list(patterns)]
    count = 0
    samples = []
    root = Path(root)
    if not root.exists():
        return {"files": 0, "samples": [], "first": None, "last": None}
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        if len(cur.parts) - base_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [
            d for d in dirnames
            if not any(p.search(os.sep + d + os.sep) for p in ex)
        ]
        for name in filenames:
            fp = cur / name
            if any(p.search(str(fp)) for p in ex):
                continue
            try:
                mtime = datetime.fromtimestamp(fp.stat().st_mtime)
            except OSError:
                continue
            if start <= mtime < end:
                count += 1
                if len(samples) < 6:
                    samples.append((mtime.strftime("%H:%M"), str(fp.relative_to(root))))
    return {"files": count, "samples": samples}


# --------------------------------------------------------------------------- calendar

LEAVE_WORDS = ("请假", "休假", "年假", "病假", "事假", "调休", "婚假", "产假", "陪产假", "丧假", "公休")


def dws_executable(cfg: dict | None = None) -> str:
    """找到 dws 命令行；允许在 config 里用 calendar.dws 覆盖。"""
    override = ((cfg or {}).get("calendar") or {}).get("dws") or os.environ.get("ZHIGUAN_DWS_CMD")
    if override and Path(override).exists():
        return override
    for name in ("dws.cmd", "dws.exe", "dws"):
        found = shutil.which(name)
        if found:
            return found
    cand = Path(os.environ.get("APPDATA", "")) / "npm" / "dws.cmd"
    return str(cand)


def _dws_command(args: list) -> list:
    """构造 dws 调用命令。

    Windows 上的 dws.cmd 会把带换行的参数截断（邮件正文只留住第一行），
    所以只要能找到 node 和 dws.js，就直接用 node 调用，绕开 cmd.exe。
    """
    dws = dws_executable()
    js = Path(dws).parent / "node_modules" / "dingtalk-workspace-cli" / "bin" / "dws.js"
    if js.is_file():
        node = shutil.which("node") or shutil.which("node.exe")
        if node:
            return [node, str(js)] + args
    cmd = [dws] + args
    if os.name == "nt" and dws.lower().endswith((".cmd", ".bat")):
        cmd = ["cmd", "/c"] + cmd
    return cmd


def _run_dws(args: list, timeout: int = 90):
    cmd = _dws_command(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        log("[dws] 调用失败（%s）" % type(exc).__name__)
        return None
    out = (proc.stdout or "").strip()
    start = out.find("{")
    if start < 0:
        return None
    try:
        return json.loads(out[start:])
    except ValueError:
        return None


def calendar_events(day: date, cfg: dict) -> list:
    """读钉钉日历当天日程。读不到就返回空列表，绝不因为日历而中断填工时。"""
    cal = cfg.get("calendar") or {}
    if not cal.get("enabled", True):
        return []
    payload = _run_dws([
        "calendar", "event", "list",
        "--start", "%sT00:00:00+08:00" % day.isoformat(),
        "--end", "%sT23:59:59+08:00" % day.isoformat(),
        "--format", "json",
    ])
    if not payload:
        log("[calendar] %s 没读到日程（dws 不可用或无返回）" % day)
        return []

    raw = []
    for holder in (payload, payload.get("result") or {}, payload.get("data") or {}):
        if isinstance(holder, dict) and isinstance(holder.get("events"), list):
            raw = holder["events"]
            break

    events = []
    for ev in raw:
        title = (ev.get("summary") or ev.get("title") or "").strip()
        if not title:
            continue
        self_attendee = None
        for a in ev.get("attendees") or []:
            if a.get("self"):
                self_attendee = a
                break
        if self_attendee and self_attendee.get("responseStatus") == "declined":
            continue
        st = ((ev.get("start") or {}).get("dateTime") or "").strip()
        en = ((ev.get("end") or {}).get("dateTime") or "").strip()
        hours = 0.0
        if st and en:
            try:
                hours = (datetime.fromisoformat(en) - datetime.fromisoformat(st)).total_seconds() / 3600.0
            except ValueError:
                hours = 0.0
        all_day = bool(ev.get("isAllDay")) or st.endswith("T00:00:00+08:00") and hours >= 20
        rooms = [r.get("roomName") for r in (ev.get("meetingRooms") or []) if r.get("roomName")]
        events.append({
            "title": title,
            "start": st,
            "end": en,
            "hours": round(hours, 2),
            "all_day": all_day,
            "is_leave": any(w in title for w in LEAVE_WORDS),
            "room": "、".join(rooms),
            "attendees": len(ev.get("attendees") or []),
            "organizer": ((ev.get("organizer") or {}).get("displayName") or "").strip(),
        })
    log("[calendar] %s 读到 %d 条日程" % (day, len(events)))
    return events


def match_mapping_by_title(title: str, cfg: dict):
    """按关键词把会议挂到项目上；没有关键词就不猜。"""
    for m in cfg.get("mappings") or []:
        for kw in (m.get("keywords") or [m.get("name", "")]):
            if kw and kw in title:
                return m.get("name")
    return None


# --------------------------------------------------------------------------- chat

# 这些是「收到」「可以」之类的应声，写进工时没有任何信息量
ACK_WORDS = {
    "好的", "好", "是", "是的", "对", "对的", "可以", "行", "嗯", "恩", "ok", "OK", "收到",
    "没问题", "知道了", "明白", "了解了", "也行", "应该的", "谢谢", "感谢", "稍等", "在看",
    "我看下", "我看看", "稍后", "对的对的", "是的呢", "好嘞", "好滴", "已处理", "处理了",
}
MEDIA_MARK = re.compile(r"\[(?:图片|视频|文件|表情|语音)消息\]\([^)]*\)", re.IGNORECASE)
MEDIA_ID = re.compile(r"media[_-]?id\s*=\s*\S+|@?lQLP[A-Za-z0-9_-]{10,}|\$iwEcA[A-Za-z0-9_-]+", re.IGNORECASE)
MD_LINK = re.compile(r"\[([^\]]*)\]\((?:https?|ftp)[^)]*\)")
BARE_URL = re.compile(r"https?://\S+")
AT_MENTION = re.compile(r"@(?:[^\s@]+)")


def clean_chat_text(text: str, max_len: int = 60) -> str:
    """把一条聊天消息压成一句能写进工时的话。"""
    s = str(text or "")
    s = MEDIA_MARK.sub(" ", s)
    s = MEDIA_ID.sub(" ", s)
    s = MD_LINK.sub(r"\1", s)
    s = BARE_URL.sub(" ", s)
    s = AT_MENTION.sub(" ", s)
    s = s.replace("$$", "$").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip(" ，,。、:：;；")
    if len(s) > max_len:
        s = s[:max_len].rstrip("，,、 ") + "…"
    return s


def useful_chat_message(text: str, min_len: int = 8) -> bool:
    """够不够格进工时：太短、纯应声、纯链接/图片都不算。"""
    s = clean_chat_text(text, max_len=10_000)
    if len(s) < min_len:
        return False
    if s.strip().lower() in ACK_WORDS:
        return False
    # 只剩标点或单个词的，也没有信息量
    return bool(re.search(r"[\u4e00-\u9fa5a-zA-Z]", s))


def chat_activity(day: date, cfg: dict) -> list:
    """读当天钉钉聊天里**我发的**消息，作为工作痕迹。

    dws 不可用、没登录、没有聊天记录都只是返回空表，绝不影响填工时。
    """
    chat_cfg = cfg.get("chat") or {}
    if chat_cfg.get("enabled", True) is False:
        return []
    payload = _run_dws([
        "chat", "message", "list-all",
        "--start", "%s 00:00:00" % day.isoformat(),
        "--end", "%s 23:59:59" % day.isoformat(),
        "--page-all", "--no-reactions", "--format", "json",
    ], timeout=180)
    if not payload:
        log("[chat] %s 没读到聊天记录（dws 不可用或无返回）" % day)
        return []

    raw = []
    for holder in (payload, payload.get("result") or {}, payload.get("data") or {}):
        if isinstance(holder, dict) and isinstance(holder.get("conversationMessagesList"), list):
            raw = holder["conversationMessagesList"]
            break

    me = [str(x) for x in (chat_cfg.get("me") or []) if str(x).strip()]
    skip_titles = [str(x) for x in (chat_cfg.get("ignore_conversations") or []) if str(x).strip()]
    min_len = int(chat_cfg.get("min_chars", 8))
    per_conv = int(chat_cfg.get("max_messages_per_conversation", 2))

    messages = []
    for conv in raw:
        title = str((conv.get("messages") or [{}])[0].get("conversationTitle") or "").strip()
        if any(t and t in title for t in skip_titles):
            continue
        for msg in conv.get("messages") or []:
            sender = str(msg.get("sender") or "").strip()
            if msg.get("sendType") == "robot":
                continue
            if me and not any(m in sender for m in me):
                continue
            text = msg.get("text") or msg.get("content") or ""
            if not useful_chat_message(text, min_len):
                continue
            messages.append({
                "time": str(msg.get("createTime") or "")[11:16],
                "conversation": str(msg.get("conversationTitle") or "").strip(),
                "single": bool(msg.get("singleChat")),
                "text": clean_chat_text(text),
                "project": match_mapping_by_title(str(msg.get("conversationTitle") or ""), cfg) or "",
                "group": "" if msg.get("singleChat") else str(msg.get("conversationTitle") or "").strip(),
            })

    # 同一个会话只留最后几条，按时间排
    by_conv = defaultdict(list)
    for m in messages:
        by_conv[m["conversation"]].append(m)
    picked = []
    for title, items in by_conv.items():
        items.sort(key=lambda x: x["time"])
        picked.extend(items[-per_conv:])
    picked.sort(key=lambda x: x["time"])
    log("[chat] %s 我发了 %d 条有用消息，分布在 %d 个会话" % (day, len(picked), len(by_conv)))
    return picked


TECH_TOKEN = re.compile(
    r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"           # API_ZD_URL 这类常量
    r"|[a-zA-Z]+(?:[A-Z][a-z0-9]+)+"          # figureEngine 这类驼峰
    r"|\b[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\b"    # a.b 这类配置键/域名
    r"|/[a-zA-Z0-9_./-]{6,}"                  # 接口路径
)

# 这些开头的口气词会让人看不懂在说什么，去掉更清楚
FILLER_PREFIX = re.compile(r"^(?:哦对|哦|对|嗯|那|那个|所以|然后|还有|另外|其实|就是|先|我|我们)[，,、\s]*")

# 这些开头的消息是闲聊或寒暄，进不了「你在做什么」的叙述
CHITCHAT = re.compile(
    r"^(?:好像是|应该是|可能是|不知道|不清楚|哈|哈哈|谢谢|感谢|辛苦了|麻烦你|请问|你看|"
    r"怎么说|为什么|是不是|有没有|能不能|行不行|对不对)"
)


def best_line(msgs: list) -> str:
    """挑一条最能说明自己在做什么的消息。"""
    scored = []
    for m in msgs:
        text = m["text"]
        if CHITCHAT.match(FILLER_PREFIX.sub("", text)):
            continue
        # 有技术词、句子完整、不过长的，最像「在做的事」
        score = 0.0
        if TECH_TOKEN.search(text):
            score += 3
        if 12 <= len(text) <= 60:
            score += 2
        score += min(len(text), 80) / 40.0
        scored.append((score, text))
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    return FILLER_PREFIX.sub("", scored[0][1]).strip("，,。、 ")[:48]


def chat_topics(items: list, limit: int = 4) -> list:
    """从几条消息里挑出最有辨识度的技术词，用来概括「在聊什么」。"""
    counts, order = {}, []
    for m in items:
        for token in TECH_TOKEN.findall(m["text"]):
            token = token.strip("/")
            if len(token) < 5 or not re.search(r"[A-Za-z]", token):
                continue
            key = token.lower()
            if key not in counts:
                counts[key] = 0
                order.append(token)
            counts[key] += 1
    order.sort(key=lambda t: -counts[t.lower()])
    return order[:limit]


# 这些词后面跟的往往是「在做什么」，用来给技术词配动词
ACTION_HINTS = [
    (re.compile(r"升级|jdk|版本"), "升级"),
    (re.compile(r"配置|API_|URL|\.env|switch|开关"), "配置确认"),
    (re.compile(r"报错|异常|失败|崩|crash|error|Exception"), "排查报错"),
    (re.compile(r"排查|定位|看看|查下|查一下|原因"), "排查"),
    (re.compile(r"部署|发版|上线|重启|release|deploy"), "部署"),
    (re.compile(r"迁移|切库|换库|pg|postgres|mysql", re.IGNORECASE), "数据迁移"),
    (re.compile(r"需求|口径|口径|方案|确认下"), "需求对齐"),
    (re.compile(r"数据|跑批|落库|表|字段"), "数据处理"),
]


def chat_verb(text: str) -> str:
    for pattern, verb in ACTION_HINTS:
        if pattern.search(text):
            return verb
    return "讨论"


JUNK_TOKEN = re.compile(r"^(?:long_text|blob|tmp|temp|unnamed|image|img)", re.IGNORECASE)


def good_topic(token: str) -> bool:
    """这个技术词适合写进工时吗：哈希、临时文件名、纯编号都排除。"""
    if not token or len(token) < 5 or len(token) > 22:
        return False
    if JUNK_TOKEN.match(token):
        return False
    # 大小写混杂且没有分隔符的短串，基本都是 id / 文件名片段
    if re.search(r"[0-9]", token) and not re.search(r"[_./-]", token):
        return False
    # 连续的十六进制/随机串
    if re.search(r"[A-F0-9]{5,}", token):
        return False
    if not re.search(r"[A-Za-z]", token):
        return False
    # 要有分隔符，或者一段像样的词（连续 3 个小写字母以上），
    # 否则像 PwkYGx 这种随机大小写串就不是正经标识符
    if re.search(r"[_./-]", token):
        return True
    return bool(re.search(r"[a-z]{3,}|[A-Z]{3,}", token))


# 中文里的技术话题不长成标识符，靠这些词把「在聊什么事」捞出来
ZH_KEYWORDS = (
    "漏洞", "依赖", "基线", "镜像", "构建", "编译", "部署", "回滚", "升级", "迁移", "切库",
    "索引", "慢查询", "超时", "并发", "事务", "序列化", "分页", "导出", "报表", "权限",
    "鉴权", "缓存", "队列", "定时任务", "跑批", "对账", "口径", "字段", "表结构", "接口",
    "联调", "需求", "排查", "告警", "监控", "视图", "流程",
)
ZH_TOPIC = re.compile("(%s)" % "|".join(ZH_KEYWORDS))


def route_topic(text: str) -> str:
    """从一句话里挑一个中文技术话题，挑不到就返回空。

    只取关键词本身：前后各带两个字会把「端得漏洞是你」这种半截话带进来。
    """
    m = ZH_TOPIC.search(text or "")
    return m.group(1) if m else ""


LLM_TIMEOUT = 180


def llm_summarize(prompt: str, cfg: dict) -> str:
    """让模型把一段素材压成一句话；没配模型或调用失败就返回空，由调用方回退。"""
    chat_cfg = cfg.get("chat") or {}
    if chat_cfg.get("use_model", True) is False:
        return ""
    cmd = chat_cfg.get("model_command")
    if not cmd:
        cmd = [str(x) for x in (cfg.get("summarizer") or {}).get("command") or []]
    if not cmd:
        return ""
    try:
        proc = subprocess.run(
            cmd + ["--print"] if cmd[-1] == "claude" else cmd,
            input=prompt, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=LLM_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log("[chat] 模型总结不可用（%s），改用规则" % type(exc).__name__)
        return ""
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 or not text:
        log("[chat] 模型总结失败（exit=%s），改用规则" % proc.returncode)
        return ""
    # 模型偶尔会带上解释或前后缀，只取第一行有效内容
    for line in text.splitlines():
        line = line.strip().strip("。 ")
        if len(line) >= 6:
            return line
    return ""


CHAT_PROMPT = """把下面这段钉钉聊天记录概括成一句适合写进工时的话。

要求：
- 只写做了什么、在哪个项目或模块上，不写人名、不写谁和谁说的
- 合并重复的事，突出排查/修复/优化了什么
- 不超过 40 字，直接给结论，不要解释、不要引号、不要标点开头

聊天记录：
%s
"""


def summarize_chat_with_model(items: list, cfg: dict, max_len: int = 200) -> str:
    """把聊天记录交给模型总结；模型不可用时返回空。"""
    if not items:
        return ""
    lines = []
    for m in sorted(items, key=lambda x: x["time"])[:30]:
        who = "" if m.get("single") else (m.get("project") or m.get("conversation") or "")
        lines.append("- %s%s" % ("[%s] " % who if who else "", m["text"]))
    got = llm_summarize(CHAT_PROMPT % "\n".join(lines), cfg)
    if not got:
        return ""
    return ("沟通与协助：%s。" % got.rstrip("。"))[:max_len]


def summarize_chat(items: list, max_items: int = 4, max_len: int = 200,
                   cfg: dict | None = None) -> str:
    """把当天聊过的事压成一句「沟通与协助」。

    优先交给模型：规则拼出来的话永远是「跟进 X、Y 相关问题」，
    读起来像清单而不是「做了什么」。模型不可用时再退回关键词规则。
    """
    if not items:
        return ""
    if cfg is not None:
        by_model = summarize_chat_with_model(items, cfg, max_len=max_len)
        if by_model:
            return by_model

    topics, seen, projects = [], set(), []
    for m in sorted(items, key=lambda x: x["time"]):
        project = m.get("project") or ""
        if project and project not in projects:
            projects.append(project)
        for t in chat_topics([m], limit=3):
            if not good_topic(t) or t.lower() in seen:
                continue
            seen.add(t.lower())
            topics.append(t)

    # 一句英文标识符都没有的聊天（中文讨论需求、口径、漏洞）也要能说出来
    if len(topics) < max_items:
        for m in sorted(items, key=lambda x: x["time"]):
            t = route_topic(m["text"])
            if t and t not in seen:
                seen.add(t)
                topics.append(t)
            if len(topics) >= max_items:
                break

    if not topics and not projects:
        return ""

    parts = []
    if projects:
        parts.append("在 %s" % "、".join(projects[:2]))
    if topics:
        parts.append("跟进 %s 相关问题" % "、".join(topics[:max_items]))
    else:
        parts.append("跟进需求与问题")
    text = "沟通与协助：" + "，".join(parts) + "。"
    return text[:max_len]


PLATFORM_DIRS = {
    ".git", "node_modules", ".venv", "__pycache__", "dist", "build", "target",
    ".idea", ".vscode", "logs", "log", "state", "tmp", ".dsh-work", ".dsh-tmp",
}


def _squash(text) -> str:
    """归一化目录名/项目名，去掉空白与标点，便于互相包含判断。"""
    return re.sub(r"[\s\-_（）()【】\[\]·．.,，。/\\]+", "", str(text or "")).lower()


def workspace_root(cfg: dict) -> Path:
    """项目目录的父目录；新项目就是这里新出现的一级子目录。"""
    return Path((cfg.get("workspace_root") or cfg.get("workspace") or r"D:\workspace"))


def discover_dirs(cfg: dict) -> list:
    """动态列出 workspace_root 下的一级子目录（跳过隐藏目录与平台目录）。

    目录会不断增加，所以项目清单不能写死在 mappings 里；这里每跑一次就重新枚举。
    """
    if (cfg.get("discovery") or {}).get("enabled") is False:
        return []
    root = workspace_root(cfg)
    if not root.is_dir():
        return []
    ignore = {_squash(x) for x in ((cfg.get("discovery") or {}).get("ignore") or [])}
    out = []
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    for child in children:
        if not child.is_dir():
            continue
        if child.name.startswith((".", "_", "~$")):
            continue
        if child.name.lower() in PLATFORM_DIRS or _squash(child.name) in ignore:
            continue
        out.append(child)
    return out


def _path_key(path) -> str:
    try:
        return str(Path(path).resolve()).lower()
    except OSError:
        return str(path).lower()


def _lcs_len(a: str, b: str) -> int:
    """最长公共子串长度；目录名很短，O(n*m) 足够。"""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def auto_match(name: str, eligible: list, cfg: dict):
    """把新目录按名字匹配到智管可填对象；匹配不到或并列就返回 None，绝不硬猜。"""
    if not eligible:
        return None
    target = _squash(name)
    if len(target) < 2:
        return None
    need = int((cfg.get("discovery") or {}).get("match_min_chars", 3))
    scored = []
    for item in eligible:
        if item.get("targetType") == "DAILY":
            continue
        score = 0
        for field in ("name", "customerName", "code"):
            token = _squash(item.get(field))
            if len(token) < 2:
                continue
            if target in token:
                # 目录名被项目名整段包含，最强信号
                score = max(score, len(target) + 100)
            elif len(token) >= need and token in target:
                score = max(score, len(token) + 100)
            else:
                shared = _lcs_len(target, token)
                if shared >= need:
                    score = max(score, shared)
        if score:
            scored.append((score, item))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        # 两个项目打分并列，说明这个目录名说明不了归属，交给人来定
        return None
    item = scored[0][1]
    return {
        "name": name,
        "targetType": item.get("targetType"),
        "targetId": item.get("id"),
        "auto": True,
        "note": "按目录名自动匹配：%s" % (item.get("name") or item.get("code") or item.get("id")),
    }


def collect_day(cfg: dict, day: datetime, eligible: list | None = None, notes: list | None = None) -> dict:
    """Gather per-project activity evidence for one calendar day.

    目录来源是动态的：先算 config.mappings 里显式配置的目录（它们的 targetId 是人工确认过的），
    再把 workspace_root 下新出现、且有当天活动的目录一并纳入；新目录优先按已有映射的名字/关键词
    归一，其次按智管可填对象的名字自动匹配，都匹配不上的标记为未归属，交给上层并入主项目并在通知里点名。
    """
    patterns = cfg.get("exclude_patterns") or []
    depth = int(cfg.get("file_scan_depth", 4))
    min_files = int(cfg.get("min_files_without_commits", 10))

    sources = []
    seen = set()
    for m in cfg.get("mappings") or []:
        root = Path(m["workspace"])
        seen.add(_path_key(root))
        sources.append((m.get("name") or root.name, m, root))

    for root in discover_dirs(cfg):
        key = _path_key(root)
        if key in seen:
            continue
        seen.add(key)
        mapping = match_mapping_for_dir(root.name, cfg) or auto_match(root.name, eligible or [], cfg)
        sources.append((root.name, mapping, root))

    evidence = {}
    touched_only = []
    for name, mapping, root in sources:
        if not root.exists():
            continue
        repos = git_repos(root, max_depth=3)
        git_bits = [git_activity(r, day, author_filters(cfg, r)) for r in repos]
        others = [o for g in git_bits for o in g.get("others") or []]
        if others:
            log("[author] %s 有 %d 条别人的提交，不算进我的工时：%s"
                % (root.name, len(others), "；".join(others[:3]) + ("…" if len(others) > 3 else "")))
        # 只有“当天有提交”的仓库才算当天工作；长期存在的 dirty 工作树不算
        git_bits = [g for g in git_bits if g["commits"]]
        files = file_activity(root, day, patterns, depth)
        docs = [parse_worklog_doc(
            p,
            max_points=int(cfg.get("max_worklog_points", 3)),
            max_point_len=int(cfg.get("max_worklog_point_len", 90)),
        ) for p in find_worklog_docs(root, day)]
        docs = [d for d in docs if d]
        # 噪音过滤：既没有提交、也没有手写日志，只剩一堆 mtime 被刷新的文件
        # （切分支、批量解压、跑工具都会这样）。这种痕迹说不清做了什么，不写进工时。
        if not git_bits and not docs:
            if files["files"] >= min_files:
                label = (mapping or {}).get("name") or name
                # 没匹配到项目的新目录要单独标出来：这是「动态发现」最该让人知道的情况
                mark = "新目录 " if mapping is None else ""
                touched_only.append("%s%s（%d 个文件）" % (mark, label, files["files"]))
            continue

        key = (mapping or {}).get("name") or name
        bit = {
            "mapping": mapping,
            "git": sorted(git_bits, key=lambda g: -g["commits"]),
            "files": files,
            "docs": docs,
            "commits": sum(g["commits"] for g in git_bits),
            "dirs": [root.name],
        }
        if key in evidence:
            # 同一个项目的多个目录（如「区域产业链通用」与「区域产业链sql更新」）合并
            acc = evidence[key]
            acc["git"] = sorted(acc["git"] + bit["git"], key=lambda g: -g["commits"])
            acc["files"]["files"] += bit["files"]["files"]
            acc["files"]["samples"] = (acc["files"].get("samples") or []) + (bit["files"].get("samples") or [])
            acc["docs"] = acc["docs"] + bit["docs"]
            acc["commits"] += bit["commits"]
            acc["dirs"] = acc["dirs"] + bit["dirs"]
            if acc["mapping"] is None and mapping is not None:
                acc["mapping"] = mapping
        else:
            evidence[key] = bit
    if notes is not None:
        notes.extend(touched_only)
    return evidence


def match_mapping_for_dir(dirname: str, cfg: dict):
    """把一个新目录按名字/关键词挂到已有映射上；命中取最长匹配。"""
    target = _squash(dirname)
    if len(target) < 2:
        return None
    best = None
    for m in cfg.get("mappings") or []:
        for token in [m.get("name") or ""] + list(m.get("keywords") or []):
            tok = _squash(token)
            if len(tok) < 2:
                continue
            if tok in target or target in tok:
                if best is None or len(tok) > best[0]:
                    best = (len(tok), m)
    return best[1] if best else None


# --------------------------------------------------------------------------- compose


SKIP_SUBJECT = re.compile(r"^(merge|Merged notes|Revert|chore: release)", re.IGNORECASE)
# 这些是提交时随手写的占位话，或者 git stash 自己生成的行，写进工时没有任何信息量。
# stash 会伪装成提交：`On dev: 标题`、`index on dev: abc123 标题`、
# `untracked files on dev: abc123 标题`，三种都要挡掉。
JUNK_SUBJECT = re.compile(
    r"^((on|index on|untracked files? on|wip on)\s+\S+\s*:"
    r"|wip$|tmp$|临时|测试一下|能跑|改一下|小改|无$)",
    re.IGNORECASE,
)
JUNK_WORDS = {"能跑", "好了", "提交", "更新", "修改", "改动", "保存", "test", "tmp", "wip", "update", "fix"}


def clean_subject(s: str) -> str:
    s = re.sub(r"^[\U0001F300-\U0001FAFF\u2600-\u27BF]+\s*", "", s)
    s = re.sub(
        r"^(feat|fix|docs|chore|ci|refactor|perf|test|style|build|deps|revert|hotfix|release)"
        r"\s*\(\s*([^)]*)\s*\)\s*[:：]\s*",
        r"[\2] ", s, flags=re.IGNORECASE,
    )
    s = re.sub(
        r"^(feat|fix|docs|chore|ci|refactor|perf|test|style|build|deps|revert|hotfix|release)"
        r"\s*[:：]\s*",
        "", s, flags=re.IGNORECASE,
    )
    return s.strip()


def useful_subject(s: str) -> bool:
    """这条提交主题值不值得写进工时：太短、纯占位、git stash 产物都扔掉。"""
    text = clean_subject(s)
    if len(text) < 4:
        return False
    if JUNK_SUBJECT.match(text):
        return False
    if text.strip().lower() in JUNK_WORDS:
        return False
    return True


# 带「改之前 -> 改之后」「提升 43 倍」「少了 80%」这类结论的行，才算说得清成效
GAIN_HINT = re.compile(
    r"->|→|=>|倍|提升|降低|减少|下降|优化到|缩短|\d+(?:\.\d+)?\s*(?:%|ms|s|秒|分钟|小时|次|行|条)"
)


SECURITY_HINT = re.compile(r"漏洞|CVE-|security|高危|严重", re.IGNORECASE)
VERSION_BUMP = re.compile(r"([A-Za-z][\w.-]*)\s+([\d.]+)\s*(?:→|->)\s*([\d.]+)")
LEDGER_COUNT = re.compile(r"台账\s*(\d+)\s*条|(\d+)\s*条")


def summarize_security(subject: str, body: str) -> str:
    """依赖升级的提交正文是 CVE 清单，逐条列出来只会把工时撑爆。

    留三样东西：修了几处、升了哪几个依赖、升到哪一版。
    """
    bumps = []
    for m in VERSION_BUMP.finditer(body or ""):
        name, old, new = m.group(1), m.group(2), m.group(3)
        if name.lower() in ("cve",):
            continue
        entry = "%s %s→%s" % (name, old, new)
        if entry not in bumps:
            bumps.append(entry)
    counts = [int(x) for x in re.findall(r"台账\s*(\d+)\s*条", body or "")]
    head = clean_subject(subject)
    if bumps:
        listed = "、".join(bumps[:3])
        more = "等 %d 个依赖" % len(bumps) if len(bumps) > 3 else ""
        text = "%s（%s%s）" % (head, listed, more)
    else:
        text = head
    if counts:
        text = "%s，共 %d 条台账" % (text, sum(counts))
    return text[:110]


def commit_highlights(body: str, limit: int = 2, max_len: int = 70) -> list:
    """从提交正文里挑出「做了什么、提升多少」。

    提交标题一般只说「优化了跑批」，正文才写清楚改了哪几处、压测从多少降到多少。
    这里把「小标题 + 带数字的成效」配对成一句，避免变成纯罗列。
    """
    out = []
    section = ""
    # 先把折行的正文拼回整句：markdown 里一行常常只写半句，
    # 数字和结论往往在续行上，逐行判断会把「提升多少」丢掉
    items = []
    for raw in (body or "").splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.strip().endswith(("：", ":")) and len(line.strip()) <= 24:
            items.append(("section", line.strip()))
            continue
        if re.match(r"^\s*[-*•]\s+", line) or not items or items[-1][0] == "section":
            items.append(("line", line.strip()))
        else:
            kind, prev = items[-1]
            items[-1] = (kind, prev + line.strip())

    for kind, text in items:
        if kind == "section":
            section = text.rstrip("：:").lstrip("-*• ").strip()
            continue
        text = text.lstrip("-*• ").strip()
        if len(text) < 8 or not re.search(r"\d", text):
            continue
        if not GAIN_HINT.search(text):
            continue
        text = re.sub(r"\s+", " ", text)
        text = text.replace("->", "→").replace("=>", "→")
        # 「压测：10000 行…」这种，小标题说的就是这件事，不要再套一层
        text = re.sub(r"^[^：:]{1,24}[：:]\s*", "", text)
        text = re.sub(r"[（(]\s*[)）]", "", text).strip("，,、；;。 ")
        if section and section not in text:
            text = "%s：%s" % (section, text)
        if len(text) > max_len:
            text = text[:max_len].rstrip("，,、；;。 ") + "…"
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


WORKLOG_DIR_NAMES = {"工作日志", "日志", "日报", "worklog", "worklogs", "daily"}
WORKLOG_NAME_HINTS = ("工作日志", "日报", "周报")


def find_worklog_docs(root: Path, day: datetime, max_depth: int = 3):
    """Locate the hand-written daily log markdown for `day` under one project root.

    只认「工作日志」目录下的文件，或者名字里带「工作日志 / 日报」的。
    光凭文件名里有日期是不够的：`企业所属产业链查询-新旧实现梳理-20261117.md`
    这种技术文档也会命中，把整篇分析当成当天日志塞进工时。
    """
    root = Path(root)
    if not root.exists():
        return []
    stamps = [day.strftime("%Y-%m-%d"), day.strftime("%Y%m%d"), day.strftime("%m-%d")]
    base_depth = len(root.parts)
    hits = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        if len(cur.parts) - base_depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [
            d for d in dirnames
            if d not in (".git", "node_modules", ".venv", "__pycache__", "dist", "build", "target", ".dsh-work", ".dsh-tmp")
        ]
        in_worklog_dir = any(p.lower() in WORKLOG_DIR_NAMES for p in cur.parts[base_depth:])
        for name in filenames:
            if not name.endswith(".md"):
                continue
            if not any(s in name for s in stamps):
                continue
            if not in_worklog_dir and not any(h in name for h in WORKLOG_NAME_HINTS):
                continue
            hits.append(cur / name)
    return hits


def parse_worklog_doc(path: Path, max_len: int = 1200, max_points: int = 3,
                      max_point_len: int = 90) -> dict:
    """Pull the useful summary lines out of a hand-written daily log."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    lines = [ln.rstrip() for ln in text.splitlines()]

    topic = ""
    project = ""
    headlines = []
    for ln in lines[:40]:
        s = ln.strip()
        if s.startswith("**主题**") or s.startswith("> **主题**"):
            topic = s.split("：", 1)[-1].split(":", 1)[-1].strip()
        elif s.startswith("**项目**"):
            project = s.split("：", 1)[-1].split(":", 1)[-1].strip()
        elif s.startswith(">") and not topic and len(s) > 10:
            topic = s.lstrip("> ").strip()

    mainline = ""
    for ln in lines:
        s = ln.strip()
        if s.startswith("| 主线") or s.startswith("| 当日主线"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2:
                mainline = cells[1]
            break

    for ln in lines:
        s = ln.strip()
        if s.startswith("## "):
            title = s.lstrip("# ").strip()
            if re.match(r"^([一二三四五六七八九十]+、\s*)?(工时内容|智管内容|填写内容)$", title):
                continue
            if re.match(r"^[一二三四五六七八九十]+、\s*(当日总览|今日目标|今日工作|今日产出|遗留|当日结果|结论|总结)", title):
                continue
            title = re.sub(r"^[一二三四五六七八九十]+、\s*", "", title)
            if re.search(r"(当日结果|遗留|结论|总结|总览)$", title):
                continue
            if title:
                headlines.append(title)

    # 关键结论：形如 “**问题**：……” 的要点行
    points = []
    skip_labels = {"项目", "主题", "验证", "仓库", "产物", "涉及文件", "改法"}
    for ln in lines:
        s = ln.strip()
        m = re.match(r"^\*\*([^*]{2,12})\*\*[：:]\s*(.+)$", s)
        if not m or m.group(1) in skip_labels:
            continue
        label = m.group(1)
        body = m.group(2).replace("`", "").strip()
        body = re.split(r"[。；;]", body)[0].strip()
        if len(body) < 12:
            continue
        if len(body) > max_point_len:
            body = body[:max_point_len].rstrip("，,、 ") + "…"
        points.append("%s：%s" % (label, body))
        if len(points) >= max_points:
            break

    # 手写的「工时内容」段落原样使用，不再走自动摘要
    hand_written = []
    collecting = False
    for ln in lines:
        s = ln.strip()
        if re.match(r"^#{2,4}\s*([一二三四五六七八九十]+、\s*)?(工时内容|智管内容|填写内容)\s*$", s):
            collecting = True
            continue
        if collecting:
            if re.match(r"^#{1,4}\s", s):
                break
            if s:
                hand_written.append(s)
    content = "\n".join(hand_written).strip()

    return {"path": str(path), "topic": topic or project, "mainline": mainline,
            "headlines": headlines[:8], "points": points,
            "content": content, "chars": len(text)}


def _short_path(name: str) -> str:
    """文件路径只留两级，`fk-bi-zyzl\\src\\main\\resources\\a.xml` → `fk-bi-zyzl\\…\\a.xml`。"""
    parts = re.split(r"[\\/]+", str(name))
    if len(parts) <= 3:
        return str(name)
    return "%s\\…\\%s" % (parts[0], parts[-1])


def trim_content(text: str, cfg: dict) -> str:
    """按时长上限截断，并且一定在句末断开，不留半截句子。"""
    text = re.sub(r"\s+", " ", text).strip()
    limit = int(cfg.get("max_content_len", 1800))
    soft = int(cfg.get("soft_content_len", 0) or 0)
    if soft and len(text) > soft:
        log("[content] 正文 %d 字，超过精简建议值 %d 字，能压就再压一点" % (len(text), soft))
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = max(head.rfind(mark) for mark in "。；;")
    if cut >= limit // 3:
        return head[: cut + 1]
    return head.rstrip("，,、；;:： ") + "。"


def summarize_meetings(meetings: list, max_items: int = 3, max_len: int = 160) -> str:
    """把当天的会议压成一句。会议是「参会」，不占用代码工作量的说法。"""
    if not meetings:
        return ""
    picked = sorted(meetings, key=lambda e: -e["hours"])[:max_items]
    items = []
    for e in picked:
        start = (e.get("start") or "")[11:16]
        end = (e.get("end") or "")[11:16]
        span = "%s–%s" % (start, end) if start and end else ""
        tail = "，".join(x for x in (span, "%g 小时" % e["hours"] if e.get("hours") else "",
                                     e.get("room") or "") if x)
        items.append("%s（%s）" % (e["title"], tail) if tail else e["title"])
    return ("参会：%s。" % "；".join(items))[:max_len]


def skipped_notes(evidence: dict, cfg: dict) -> list:
    """SKIP 目录（内部工具等）当天真正提交了什么，压缩成一两句话。

    这些不占工时条目，但升级工具、写脚本也是活，丢掉就变成「今天没干活」。
    篇幅要压住：每个目录最多两句，避免喧宾夺主。
    """
    notes = []
    for name, ev in (evidence or {}).items():
        m = ev.get("mapping") or {}
        if m.get("targetType") != "SKIP":
            continue
        if not ev.get("commits"):
            continue
        subjects, seen = [], set()
        for g in ev["git"]:
            for item in (g.get("details") or [{"subject": s, "body": ""} for s in g["subjects"]]):
                s = item["subject"]
                if SKIP_SUBJECT.match(s) or not useful_subject(s):
                    continue
                c = clean_subject(s)
                if c.lower() in seen:
                    continue
                seen.add(c.lower())
                subjects.append(c)
                if len(subjects) >= 2:
                    break
            if len(subjects) >= 2:
                break
        if subjects:
            notes.append("%s：%s。" % (name, "；".join(subjects)))
    return notes


def summarize(mapping_name: str, ev: dict, cfg: dict) -> str:
    limit = int(cfg.get("max_commit_subjects", 6))
    max_heads = int(cfg.get("max_worklog_headlines", 5))
    max_points = int(cfg.get("max_worklog_points", 3))
    repo_limit = int(cfg.get("max_repos_in_content", 3))
    per_repo_limit = int(cfg.get("max_subjects_per_repo", 4))
    highlight_limit = int(cfg.get("max_highlights_per_commit", 2))
    parts = []
    for doc in ev.get("docs") or []:
        hand = (doc.get("content") or "").strip()
        if hand:
            text = "【%s】%s" % (mapping_name, hand.replace("**", ""))
            max_len = int(cfg.get("max_content_len", 1800))
            return trim_content(re.sub(r"\s*\n\s*", "", text), cfg)
        topic = (doc.get("topic") or "").strip()
        mainline = (doc.get("mainline") or "").strip()
        heads = [h for h in (doc.get("headlines") or []) if h and not h.startswith("遗留")]
        points = [p.rstrip("，,、；; ") for p in (doc.get("points") or []) if p]
        if topic:
            parts.append("【%s】%s" % (mapping_name, topic.replace("**", "")))
        if mainline:
            parts.append("当日主线：%s。" % re.sub(r"\s+", " ", mainline)[:220])
        if heads:
            parts.append("推进内容：%s。" % "；".join(heads[:max_heads]))
        if points:
            parts.append("要点：%s。" % "；".join(points[:max_points]))
        if parts:
            text = " ".join(parts).replace("**", "")
            max_len = int(cfg.get("max_content_len", 1800))
            return text[:max_len]

    # 按仓库分组写，别把所有仓库的提交混成一句「在 A、B、C 上推进：…」
    per_repo = []
    seen = set()
    for g in sorted(ev["git"], key=lambda g: -g["commits"]):
        picked = []
        details = g.get("details") or [{"subject": s, "body": ""} for s in g["subjects"]]
        for item in details:
            s = item["subject"]
            if SKIP_SUBJECT.match(s) or not useful_subject(s):
                continue
            c = clean_subject(s)
            key = c.lower()
            if key in seen:
                continue
            seen.add(key)
            # 标题说的是「做了什么」，正文里的压测/计数才是「提升多少」。
            # 安全修复例外：正文是 CVE 清单，只概括「升了哪几个依赖」。
            body = item.get("body") or ""
            if SECURITY_HINT.search(s) or SECURITY_HINT.search(body):
                picked.append({"text": summarize_security(s, body), "highlights": []})
            else:
                highlights = commit_highlights(body, limit=highlight_limit)
                picked.append({"text": c, "highlights": highlights})
            if len(picked) >= per_repo_limit:
                break
        if picked:
            per_repo.append((g["repo"], picked))
        if len(per_repo) >= repo_limit:
            break

    if per_repo:
        chunks = []
        for repo, picked in per_repo:
            lines = []
            for item in picked:
                if item["highlights"]:
                    # 有成效的单独成段：「做了什么（提升多少）」
                    lines.append("%s（%s）" % (item["text"], "；".join(item["highlights"])))
                else:
                    lines.append(item["text"])
            chunks.append("%s：%s。" % (repo, "；".join(lines)))
        parts.append("".join(chunks))
    elif [g for g in ev["git"] if g["commits"]]:
        names = [g["repo"] for g in ev["git"] if g["commits"]]
        parts.append("在 %s 上提交了代码改动。" % "、".join(names[:3]))
    elif any(g for g in ev["git"]):
        parts.append("在 %s 上做了本地调整。" % "、".join(g["repo"] for g in ev["git"][:3]))

    # 只有完全读不到提交时，才用文件清单兜底；有提交就别再报「改了 30 个文件」这种废话
    if not per_repo and ev["files"]["files"]:
        shown = "、".join(_short_path(name) for _, name in ev["files"]["samples"][:3])
        parts.append("改动集中在 %s 等 %d 个文件。" % (shown, ev["files"]["files"]))

    text = " ".join(parts) if parts else "处理 %s 相关日常事务与沟通。" % mapping_name
    max_len = int(cfg.get("max_content_len", 1800))
    return text[:max_len]


def merge_evidence(evidence: dict, names: list, mapping: dict) -> dict:
    """把若干「没匹配上项目」的目录合并成一份痕迹，挂到兜底项目上。"""
    git, docs = [], []
    files = {"files": 0, "samples": []}
    commits = 0
    dirs = []
    for n in names:
        ev = evidence[n]
        git += ev["git"]
        docs += ev.get("docs") or []
        files["files"] += ev["files"]["files"]
        files["samples"] += ev["files"].get("samples") or []
        commits += ev["commits"]
        dirs += ev.get("dirs") or [n]
    return {
        "mapping": mapping,
        "git": sorted(git, key=lambda g: -g["commits"]),
        "files": files,
        "docs": docs,
        "commits": commits,
        "dirs": dirs,
        "fallback": True,
    }


def allocate_hours(evidence: dict, cfg: dict) -> dict:
    """Split the day's hours by commit count, never below min, rounded to step."""
    total = float(cfg.get("default_daily_hours", 7.5))
    step = float(cfg.get("hour_step", 0.5))
    floor = float(cfg.get("min_hours_per_entry", 0.5))

    names = list(evidence)
    if not names:
        return {}

    weights = {}
    for n in names:
        ev = evidence[n]
        weights[n] = max(
            1.0,
            ev["commits"] * 1.0
            + len(ev.get("docs") or []) * 4.0
            + min(ev["files"]["files"], 60) * 0.06,
        )

    wsum = sum(weights.values())
    raw = {n: total * weights[n] / wsum for n in names}
    rounded = {n: max(floor, round(raw[n] / step) * step) for n in names}

    # re-balance so the sum matches the daily total
    diff = round(total - sum(rounded.values()), 2)
    guard = 0
    while abs(diff) >= step / 2 and guard < 200:
        target = max(rounded, key=lambda n: rounded[n]) if diff < 0 else min(rounded, key=lambda n: rounded[n])
        if diff > 0:
            rounded[target] = round(rounded[target] + step, 2)
            diff = round(diff - step, 2)
        else:
            if rounded[target] - step < floor:
                break
            rounded[target] = round(rounded[target] - step, 2)
            diff = round(diff + step, 2)
        guard += 1
    return rounded


# --------------------------------------------------------------------------- fill


def _fetch_holiday_payload(year: int) -> dict:
    """从 timor.tech 取一年的安排，返回 {"YYYY-MM-DD": 是否上班}。失败抛异常。"""
    req = urllib.request.Request(HOLIDAY_API % year, headers={"User-Agent": "dws-chat-agent"})
    with urllib.request.urlopen(req, timeout=15) as r:
        payload = json.loads(r.read().decode())
    table = {}
    for item in (payload.get("holiday") or {}).values():
        d = item.get("date")
        if d:
            table[d] = not bool(item.get("holiday"))
    return table


def load_holidays(state_dir: Path, year: int) -> dict:
    """节假日表：{"2026-10-01": False, "2026-10-10": True, ...}

    True  = 上班（含调休补班的周末）
    False = 不上班（法定假日）
    来源 timor.tech 的免费接口；按年缓存在 zhiguan_state/holidays.json。
    当年/次年的表超过 45 天会重新拉一次（新的放假安排通常在年底公布）；
    接口挂了就用缓存，缓存也没有就退回「周一到周五」。
    """
    path = Path(state_dir) / HOLIDAY_CACHE
    cache = load_json(path, {}) or {}
    raw = cache.get(str(year))
    if isinstance(raw, dict) and "days" in raw:
        fetched = raw.get("fetched_at") or ""
        fresh = False
        try:
            age = (datetime.now() - datetime.fromisoformat(fetched)).days
            fresh = year < datetime.now().year or age <= 45
        except (TypeError, ValueError):
            fresh = False
        if fresh and raw.get("days"):
            return raw["days"]
        table = raw.get("days") or {}
    elif isinstance(raw, dict):
        table = raw  # 兼容早期扁平格式
    else:
        table = {}

    try:
        fresh_table = _fetch_holiday_payload(year)
        if fresh_table:
            cache[str(year)] = {
                "fetched_at": datetime.now().isoformat(timespec="seconds"),
                "days": fresh_table,
            }
            try:
                save_json(path, cache)
            except OSError:
                pass
            log("[holiday] %d 年日历已更新（%d 条）" % (year, len(fresh_table)))
            return fresh_table
    except Exception as exc:  # noqa: BLE001
        log("[holiday] 取 %d 年节假日失败（%s），用本地缓存" % (year, type(exc).__name__))
    return table


def workday(d: date, state_dir: Path | None = None) -> bool:
    """今天要不要填工时：调休补班算上班，法定假日不算。"""
    if state_dir is not None:
        table = load_holidays(state_dir, d.year)
        key = d.isoformat()
        if key in table:
            return table[key]
    return d.weekday() < 5


def known_draft_ids(state_dir: Path) -> set:
    """Draft ids this tool has created before (so --force only overwrites its own drafts)."""
    ids = set()
    path = Path(state_dir) / LOG_NAME
    if not path.exists():
        return ids
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("draftId"):
                ids.add(rec["draftId"])
    except OSError:
        pass
    return ids


def fill_day(client: McpClient, cfg: dict, day: date, dry_run: bool = False, force: bool = False) -> dict:
    day_dt = datetime(day.year, day.month, day.day)
    ctx = client.call("get_worklog_context", {"workDate": day.isoformat(), "page": 0, "size": 50})
    if ctx.get("_isError"):
        return {"date": day.isoformat(), "status": "context_error", "detail": ctx}

    # 当天可以填的项目/产品（DAILY 日常工作排除在外，本项目约定所有工时都挂真实项目）
    eligible_list = [
        t for t in ((ctx.get("eligibleTargets") or {}).get("items") or [])
        if t.get("targetType") != "DAILY"
    ]

    existing = ctx.get("existingEntries") or []
    drafts = ctx.get("drafts") or []
    my_draft = None
    if force and drafts and not existing:
        ours = known_draft_ids(client.state_dir)
        for d in drafts:
            if d.get("id") in ours:
                my_draft = d
                break
        if my_draft is None:
            log("[force] 该日已有非本工具创建的草稿，不覆盖")
    used = float(ctx.get("existingHours") or 0) + sum(float(d.get("totalHours") or 0) for d in drafts)
    if (existing or drafts) and not my_draft:
        return {
            "date": day.isoformat(),
            "status": "skipped_already_filled",
            "existingEntries": len(existing),
            "drafts": len(drafts),
            "hours": used,
        }

    events = calendar_events(day, cfg)
    leave = [e for e in events if e["is_leave"]]
    skip_on_leave = (cfg.get("calendar") or {}).get("skip_on_leave", True)
    if leave and skip_on_leave and any(e["all_day"] or e["hours"] >= 4 for e in leave):
        return {
            "date": day.isoformat(),
            "status": "skipped_on_leave",
            "detail": "钉钉日历显示当天请假：%s" % "、".join(e["title"] for e in leave),
        }
    meetings = [e for e in events if not e["is_leave"] and not e["all_day"] and e["hours"] > 0]
    chats = chat_activity(day, cfg)

    touched_only = []
    evidence = collect_day(cfg, day_dt, eligible_list, touched_only)
    fallback = cfg.get("fallback_target") or {}

    # 配置为 SKIP 的目录（内部工具、调研归档）不单独占工时条目，但它们的提交不能凭空消失：
    # 内部工具升级这一类也是干活，压缩成一小段并入当天的内容里。
    side_notes = skipped_notes(evidence, cfg)

    if not evidence and (chats or meetings or side_notes):
        # 一整天没有代码提交，但开了会、做了协助、或者升级了内部工具，同样是一天的活
        target = {"name": fallback.get("name") or "兜底项目",
                  "targetType": fallback.get("targetType") or "PRODUCT",
                  "targetId": fallback.get("targetId"), "fallback": True}
        brief = []
        if meetings:
            brief.append(summarize_meetings(meetings))
        if chats:
            brief.append(summarize_chat(chats, max_items=int(
                (cfg.get("chat") or {}).get("max_items", 3)), cfg=cfg))
        brief.extend(side_notes)
        note = " ".join(b for b in brief if b)
        if note:
            evidence = {target["name"]: {
                "mapping": target if target.get("targetId") else None,
                "git": [], "commits": 0,
                "files": {"files": 0, "samples": []},
                "docs": [{"topic": "", "mainline": "", "headlines": [], "points": [],
                          "content": note}],
                "dirs": [],
            }}
            log("[fallback] 当天没有代码提交，按会议/协助/工具升级写到 %s" % target["name"])
            side_notes = []
    if not evidence:
        result = {"date": day.isoformat(), "status": "skipped_no_activity"}
        if touched_only:
            result["status"] = "skipped_no_commits"
            result["touched_only"] = touched_only
            log("[skip] %s 只有文件改动、没有提交记录和手写日志，说不清做了什么，不写进工时" % "、".join(touched_only))
        return result

    # 配置为 SKIP 的目录（内部工具、调研归档）不参与工时分配；
    # 新目录里既没配映射、也没自动匹配上的，同样不占条目，但要报给用户。
    active, skipped, unmapped = {}, [], []
    for name, ev in evidence.items():
        m = ev.get("mapping")
        if not m:
            unmapped.append(name)
            continue
        if m.get("targetType") == "SKIP":
            skipped.append(name)
            continue
        active[name] = ev
    if skipped:
        log("[skip] %s 配置为不单独记工时，工时并入当天主项目" % "、".join(skipped))

    fallback_name = None
    if unmapped and not active and fallback.get("targetId"):
        # 当天只有「没匹配上项目」的目录在动：不空着，整体挂到兜底项目，邮件里点名
        fallback_name = fallback.get("name") or "兜底项目"
        active = {fallback_name: merge_evidence(
            evidence, unmapped,
            {"name": fallback_name, "targetType": fallback.get("targetType") or "PRODUCT",
             "targetId": fallback.get("targetId"), "fallback": True},
        )}
        log("[unmapped] %s 没有对应项目，整体挂到兜底项目 %s" % ("、".join(unmapped), fallback_name))
    elif unmapped:
        log("[unmapped] %s 有工作痕迹但没有对应项目，工时并入当天主项目" % "、".join(unmapped))

    if not active and fallback.get("targetId") and (meetings or chats or side_notes):
        # 只有 SKIP 目录在动（改了内部工具），外加开过会/协助过人：
        # 这也是一天的活，按兜底项目出一条，内容就是会议 + 协助 + 工具升级
        fallback_name = fallback.get("name") or "兜底项目"
        brief = []
        if meetings:
            brief.append(summarize_meetings(meetings))
        if chats:
            brief.append(summarize_chat(chats, max_items=int(
                (cfg.get("chat") or {}).get("max_items", 3)), cfg=cfg))
        brief.extend(side_notes)
        note = " ".join(b for b in brief if b)
        if note:
            active = {fallback_name: {
                "mapping": {"name": fallback_name,
                            "targetType": fallback.get("targetType") or "PRODUCT",
                            "targetId": fallback.get("targetId"), "fallback": True},
                "git": [], "commits": 0,
                "files": {"files": 0, "samples": []},
                "docs": [{"topic": "", "mainline": "", "headlines": [], "points": [],
                          "content": note}],
                "dirs": [],
            }}
            side_notes = []
            meetings = []
            chats = []
            log("[fallback] 当天只有工具升级/会议/协助，写到 %s" % fallback_name)

    if not active:
        return {
            "date": day.isoformat(),
            "status": "skipped_no_content",
            "skipped": skipped,
            "unmapped": unmapped,
        }

    hours = allocate_hours(active, cfg)
    eligible = {(t.get("targetType"), t.get("id")) for t in eligible_list}

    entries = []
    owner = {}
    dropped_hours = 0.0
    for name, ev in active.items():
        m = ev["mapping"]
        ttype, tid = m["targetType"], m["targetId"]
        if (ttype, tid) not in eligible:
            log("[warn] %s 的映射 %s/%s 不在当日可填对象里，跳过（不记日常工作）" % (name, ttype, tid))
            dropped_hours += hours.get(name) or 0
            continue
        content = summarize(name, ev, cfg)
        if not content or len(content) < 8:
            log("[skip] %s 没有足够的工作内容，跳过" % name)
            dropped_hours += hours.get(name) or 0
            continue
        entry = {
            "targetType": ttype,
            "targetId": tid,
            "hours": hours.get(name),
            "content": content,
        }
        if ttype == "PROJECT":
            entry["projectId"] = tid
        owner[name] = entry
        entries.append(entry)

    if not entries:
        return {
            "date": day.isoformat(),
            "status": "skipped_no_content",
            "skipped": skipped,
            "unmapped": unmapped,
        }

    # 被跳过的工时并到当天最重的项目上
    if dropped_hours > 0:
        biggest = max(entries, key=lambda e: e["hours"] or 0)
        biggest["hours"] = round((biggest["hours"] or 0) + dropped_hours, 2)
        log("[hours] 把 %s 小时并入 %s" % (dropped_hours, biggest["targetId"]))

    # 会议：写进某个项目的内容里，不单独占工时条目（工时合计不变）。
    # 标题能按关键词挂到项目的，就写进那个项目；挂不上的，写进当天最重的项目。
    if meetings:
        matched_notes = defaultdict(list)
        loose_notes = []
        for e in meetings:
            owner_name = match_mapping_by_title(e["title"], cfg)
            note = "%s（%s–%s，%s 小时%s）" % (
                e["title"],
                e["start"][11:16],
                e["end"][11:16],
                ("%g" % e["hours"]),
                "，%s" % e["room"] if e.get("room") else "",
            )
            if owner_name and owner_name in owner:
                matched_notes[owner_name].append(note)
            else:
                loose_notes.append(note)

        for name, notes in matched_notes.items():
            target = owner[name]
            target["content"] = ("%s 参会：%s。" % (target["content"], "；".join(notes)))[
                : int(cfg.get("max_content_len", 1800))
            ]
            log("[calendar] %s 写入 %s" % ("；".join(notes), target["targetId"]))

        if loose_notes:
            biggest = max(entries, key=lambda e: e["hours"] or 0)
            biggest["content"] = ("%s 参会：%s。" % (biggest["content"], "；".join(loose_notes)))[
                : int(cfg.get("max_content_len", 1800))
            ]
            log("[calendar] %s 写入 %s" % ("；".join(loose_notes), biggest["targetId"]))

    # 聊天：同样只写进内容、不新增条目、不动工时分配。
    # 会话标题能按关键词挂到项目的就写进那个项目，挂不上的写进当天最重的项目。
    if chats:
        notes_by_project = defaultdict(list)
        unassigned = []
        for item in chats:
            owner_name = match_mapping_by_title(item["conversation"], cfg)
            if owner_name and owner_name in owner:
                notes_by_project[owner_name].append(item["text"])
            else:
                unassigned.append(item)

        said_by_project = {}
        for name, lines in notes_by_project.items():
            # 按项目归属的那几条也交给模型，别再用 best_line 拼半截原话
            picked = [{"time": "", "text": t, "conversation": name, "project": name,
                       "single": False} for t in lines]
            said = summarize_chat(picked, cfg=cfg).replace("沟通与协助：", "").rstrip("。")
            if said:
                said_by_project[name] = said

        # 挂不上项目的聊天也要写，但只写一处：跟按项目匹配的合并成一句「沟通与协助」，
        # 否则同一条条目里会出现两段「沟通与协助」
        loose = ""
        if unassigned:
            loose = summarize_chat(unassigned, max_items=int(
                (cfg.get("chat") or {}).get("max_items", 3)), cfg=cfg)
            loose = loose.replace("沟通与协助：", "").rstrip("。")

        if said_by_project:
            for name, said in said_by_project.items():
                target = owner[name]
                text = said if not loose else "%s；%s" % (said, loose)
                target["content"] = ("%s 沟通与协助：%s。" % (target["content"], text))[
                    : int(cfg.get("max_content_len", 1800))
                ]
                log("[chat] 沟通写入 %s" % target["targetId"])
            loose = ""
        if loose:
            biggest = max(entries, key=lambda e: e["hours"] or 0)
            biggest["content"] = ("%s 沟通与协助：%s。" % (biggest["content"], loose))[
                : int(cfg.get("max_content_len", 1800))
            ]
            log("[chat] 剩余沟通写入 %s" % biggest["targetId"])

    # 内部工具等 SKIP 目录的提交：压成一小段挂在最重的那条上，不额外占条目
    if side_notes:
        biggest = max(entries, key=lambda e: e["hours"] or 0)
        biggest["content"] = ("%s %s" % (biggest["content"], " ".join(side_notes)))[
            : int(cfg.get("max_content_len", 1800))
        ]
        log("[skip] %s 写入 %s" % ("；".join(side_notes), biggest["targetId"]))

    total = round(sum(e["hours"] or 0 for e in entries), 2)
    result = {
        "date": day.isoformat(),
        "status": "dry_run" if dry_run else "draft_saved",
        "totalHours": total,
        "entries": entries,
        "unmapped": unmapped,
        "fallback": fallback_name,
    }
    if dry_run:
        return result

    payload = {"requestId": str(uuid.uuid4()), "workDate": day.isoformat(), "entries": entries}
    if my_draft:
        payload["draftId"] = my_draft.get("id")
        payload["expectedVersion"] = my_draft.get("version")
        log("[force] 覆盖已有草稿 %s（version=%s）" % (my_draft.get("id"), my_draft.get("version")))
    saved = client.call("save_worklog_draft", payload, rid=3)
    result.update(
        {
            "draftId": saved.get("draftId") or saved.get("id"),
            "version": saved.get("version"),
            "reviewUrl": saved.get("reviewUrl"),
            "issues": saved.get("issues") or [],
            "status": "draft_saved" if not saved.get("_isError") else "draft_failed",
        }
    )
    if saved.get("_isError"):
        result["detail"] = saved
    return result


def append_log(state_dir: Path, record: dict) -> None:
    path = state_dir / LOG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


STATUS_TEXT = {
    "draft_saved": "草稿已生成，待你确认",
    "draft_failed": "草稿保存失败",
    "filled": "已填好",
    "dry_run": "试算，未写草稿",
    "context_error": "读不到已有记录，本次跳过",
    "skipped_on_leave": "请假，跳过",
    "skipped_no_content": "没有可填内容，跳过",
    "skipped_no_activity": "当天没有工作痕迹，跳过",
    "skipped_no_commits": "只有文件改动、没有提交记录，跳过（请手动补）",
    "skipped_already_filled": "已有记录，跳过",
}


def _as_list(value) -> list:
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = []
    return [str(v).strip() for v in items if str(v).strip()]


def _hours_text(value) -> str:
    return "%g" % round(float(value or 0), 2)


def _normalize_body(text: str) -> str:
    """邮件正文按纯文本投递，长横线会被服务端拆成连续的减号，先统一成短横。"""
    for src in ("\u2014", "\u2013", "\u2212"):
        text = text.replace(src, "-")
    return text


def build_notification(results: list, cfg: dict):
    """把一次运行的结果拼成（标题, 正文），没有需要通知的内容时返回 None。"""
    note = cfg.get("notify") or {}
    if not note.get("enabled") or note.get("channel", "mail") != "mail":
        return None

    rows = [r for r in results if r.get("date")]
    if note.get("mode", "always") == "draft_only":
        rows = [r for r in rows if r.get("status") in ("draft_saved", "filled", "draft_failed")]
    if not rows:
        return None

    names = {}
    for item in cfg.get("mappings") or []:
        if item.get("targetId"):
            names[item["targetId"]] = item.get("name") or item["targetId"]
    fallback = cfg.get("fallback_target") or {}
    if fallback.get("targetId"):
        names.setdefault(fallback["targetId"], fallback.get("name") or "兜底项目")

    blocks = []
    drafts = 0
    total = 0.0
    for row in rows:
        status = row.get("status") or ""
        if status in ("draft_saved", "filled"):
            drafts += 1
        total += float(row.get("totalHours") or 0)

        blocks.append("%s  %s" % (row.get("date"), STATUS_TEXT.get(status, status or "未知")))
        for entry in row.get("entries") or []:
            name = names.get(entry.get("targetId")) or entry.get("targetId") or ""
            line = "%s  %s 小时" % (name, _hours_text(entry.get("hours")))
            brief = " ".join(str(entry.get("content") or "").split())
            if brief:
                line += "  %s" % (brief[:80] + "…" if len(brief) > 80 else brief)
            blocks.append(line)
        if row.get("totalHours"):
            blocks.append("合计 %s 小时" % _hours_text(row.get("totalHours")))
        if row.get("unmapped"):
            if row.get("fallback"):
                blocks.append(
                    "以下目录有工作痕迹、但没匹配到项目，工时已整体挂到「%s」，请确认归属：%s"
                    % (row["fallback"], "、".join(row["unmapped"]))
                )
            else:
                blocks.append(
                    "以下目录有工作痕迹、但没匹配到项目，工时已并入上面的主项目，请确认归属：%s"
                    % "、".join(row["unmapped"])
                )
        if row.get("touched_only"):
            blocks.append(
                "以下目录只有文件改动、没有提交记录，说不清做了什么，没写进工时；如果当天确实在忙这些，请手动补：%s"
                % "、".join(row["touched_only"])
            )
        if row.get("reviewUrl"):
            blocks.append("确认后提交：%s" % row["reviewUrl"])
        if row.get("detail"):
            blocks.append("失败详情：%s" % json.dumps(row["detail"], ensure_ascii=False)[:300])

    dates = [str(row.get("date")) for row in rows]
    label = dates[0] if len(dates) == 1 else "%s 等 %d 天" % (dates[0], len(dates))
    if drafts:
        subject = "【智管工时】%s 草稿 %s 小时 待确认" % (label, _hours_text(total))
    else:
        subject = "【智管工时】%s 未生成草稿" % label

    # 邮件正文按 markdown 渲染，单个换行会被并成空格，所以用空行分段。
    body = "\n\n".join(blocks) + "\n\n" + "（智管工时助手，每天 17:40 自动运行；草稿只有你确认后才会正式提交。）"
    return subject, _normalize_body(body)


def unique_addresses(*groups):
    """收件人去重，保持顺序；同一个地址不会既在 to 又在 cc。"""
    seen, out = set(), []
    for group in groups:
        for addr in group:
            key = str(addr or "").strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(key)
    return out


def send_mail(cfg: dict, subject: str, body: str):
    """用钉钉邮箱把摘要发给用户自己。"""
    note = cfg.get("notify") or {}
    sender = (note.get("from") or "").strip()
    to = unique_addresses(_as_list(note.get("to")))
    cc = [a for a in unique_addresses(_as_list(note.get("cc"))) if a not in set(to)]
    if not sender or not to:
        log("[notify] 未配置 notify.from / notify.to，跳过发信")
        return None

    args = ["mail", "message", "send", "--from", sender, "--to", ",".join(to)]
    if cc:
        args += ["--cc", ",".join(cc)]
    args += ["--subject", subject, "--content", body, "--format", "json"]
    sent = _run_dws(args)
    if not sent or not sent.get("success"):
        log("[notify] 发信失败：%s" % (json.dumps(sent, ensure_ascii=False)[:300] if sent else "无返回"))
        return None
    return sent


def was_notified(state_dir: Path, fingerprint: str) -> bool:
    """这个指纹的邮件是不是已经发过了。扫全量日志，避免中间夹了别的日期就漏判。"""
    path = Path(state_dir) / LOG_NAME
    if not path.exists():
        return False
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("status") == "notified" and row.get("fingerprint") == fingerprint:
            return True
    return False


def last_notified_fingerprint(state_dir: Path):
    """最近一次真正发出去的邮件指纹。"""
    path = Path(state_dir) / LOG_NAME
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("status") == "notified":
            return row.get("fingerprint")
    return None


def notified_today(state_dir: Path, day: str):
    """今天是不是已经为这个日期发过邮件了。"""
    path = Path(state_dir) / LOG_NAME
    if not path.exists():
        return None
    today = date.today().isoformat()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("status") != "notified" or row.get("date") != day:
            continue
        stamp = str(row.get("at") or "")[:10]
        if stamp == today:
            return row
    return None


def notify_mail(state_dir: Path, cfg: dict, results: list, renotify: bool = False):
    built = build_notification(results, cfg)
    if built is None:
        log("[notify] 本次没有需要通知的内容")
        return None
    subject, body = built
    day = (results[-1].get("date") if results else "") or ""
    # 一天最多一封。重跑一次就多收一封，哪怕正文措辞有变化也不是用户想要的
    if not renotify and day:
        prior = notified_today(state_dir, day)
        if prior:
            log("[notify] %s 今天已经发过（%s），不再重复发信；确实要再发加 --renotify" % (day, prior.get("at")))
            return None
    # 同一份内容只发一次：手动验证跑一次、定时任务再跑一次，不该收到两封一模一样的邮件
    fingerprint = hashlib.sha1((subject + "\n" + body).encode("utf-8")).hexdigest()
    if was_notified(state_dir, fingerprint):
        log("[notify] 这份内容已经发过，不重复发信")
        return None
    sent = send_mail(cfg, subject, body)
    if not sent:
        return None
    log("[notify] 已发送：%s" % subject)
    append_log(state_dir, {
        "at": datetime.now().isoformat(timespec="seconds"),
        "date": day or None,
        "status": "notified",
        "subject": subject,
        "to": _as_list((cfg.get("notify") or {}).get("to")),
        "internetMessageId": sent.get("internetMessageId"),
        "fingerprint": fingerprint,
    })
    return sent


def oauth_authorize(cfg: dict, state_dir: Path, redirect: str, scope: str = "") -> str:
    """生成带 PKCE 的授权链接，并把 verifier 存下来等回调。"""
    verifier = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    save_json(state_dir / "pkce.json", {"verifier": verifier, "redirect_uri": redirect,
                                        "created_at": int(time.time())})
    params = {
        "response_type": "code",
        "client_id": cfg["mcp"]["client_id"],
        "redirect_uri": redirect,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": cfg["mcp"]["resource"],
        "state": base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("="),
    }
    if scope:
        params["scope"] = scope
    return "%s/api/work-hours/mcp/oauth/authorize?%s" % (
        cfg["mcp"]["base"], urllib.parse.urlencode(params))


def oauth_exchange(cfg: dict, state_dir: Path, code: str) -> dict:
    """用授权码换 token，并落盘。"""
    saved = load_json(state_dir / "pkce.json", None)
    if not saved or not saved.get("verifier"):
        raise SystemExit("找不到 PKCE 记录，请先运行 authorize 生成授权链接")
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": cfg["mcp"]["client_id"],
        "redirect_uri": saved["redirect_uri"],
        "code_verifier": saved["verifier"],
        "resource": cfg["mcp"]["resource"],
    }
    req = urllib.request.Request(
        cfg["mcp"]["base"] + "/api/work-hours/mcp/oauth/token",
        data=urllib.parse.urlencode(form).encode(),
        method="POST",
    )
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            tok = json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        detail = (exc.read() or b"").decode("utf-8", "replace")[:400]
        raise SystemExit("换取 token 失败 HTTP %s：%s" % (exc.code, detail))
    tok["obtained_at"] = int(time.time())
    tok.setdefault("client_id", cfg["mcp"]["client_id"])
    tok.setdefault("resource", cfg["mcp"]["resource"])
    save_json(state_dir / cfg["mcp"].get("token_path", TOKEN_NAME), tok)
    try:
        (state_dir / "pkce.json").unlink()
    except OSError:
        pass
    return tok


def listen_and_exchange(cfg: dict, state_dir: Path, redirect: str, url: str) -> None:
    """在回调地址上等浏览器跳回来，拿到 code 立刻换 token。"""
    import http.server
    import threading
    import urllib.parse as up

    parsed = up.urlparse(redirect)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    want_path = parsed.path or "/"
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = up.parse_qs(up.urlparse(self.path).query)
            code = (query.get("code") or [""])[0]
            err = (query.get("error") or [""])[0]
            body = "<html><meta charset='utf-8'><body>"
            if code:
                try:
                    tok = oauth_exchange(cfg, state_dir, code)
                    result["ok"] = tok
                    body += "<h3>授权成功，可以关掉这个页面了。</h3>"
                except SystemExit as exc:
                    result["err"] = str(exc)
                    body += "<h3>换取 token 失败</h3><pre>%s</pre>" % exc
            elif err:
                result["err"] = err
                body += "<h3>授权失败：%s</h3>" % err
            else:
                body += "<h3>没有拿到 code</h3>"
            body += "</body></html>"
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # 别把访问日志刷到 cron.log 里
            return

    server = http.server.HTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("本地已就绪，请在浏览器里打开这个链接并点「同意」（等 5 分钟）：\n")
    log(url)
    log("\n等待回调 %s …" % redirect)
    deadline = time.time() + 300
    while time.time() < deadline and not result:
        time.sleep(0.5)
    server.shutdown()
    if result.get("ok"):
        log("[auth] 授权成功，scope=%s" % result["ok"].get("scope"))
        return
    raise SystemExit("授权未完成：%s" % (result.get("err") or "等待超时，请重新运行"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="把本地工作痕迹填成智管工时草稿")
    ap.add_argument("action", choices=["fill", "context", "check", "authorize"], nargs="?", default="fill")
    ap.add_argument("--date", action="append", default=None, help="YYYY-MM-DD，可重复；默认今天")
    ap.add_argument("--days-back", type=int, default=0, help="从今天往前补几天（跳过已填/周末）")
    ap.add_argument("--dry-run", action="store_true", help="只计算不写草稿")
    ap.add_argument("--force", action="store_true", help="已有草稿时覆盖重算（有已提交记录时不覆盖）")
    ap.add_argument("--no-notify", action="store_true", help="本次不发邮件通知")
    ap.add_argument("--notify-test", action="store_true", help="只发一封测试邮件后退出")
    ap.add_argument("--renotify", action="store_true", help="今天已发过邮件时强制再发一封")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--redirect", default="http://127.0.0.1:8765/callback",
                    help="authorize 用的回调地址，要与智管里登记的 client 一致")
    ap.add_argument("--code", default="", help="authorize 之后，把浏览器回调地址里的 code 贴进来")
    ap.add_argument("--listen", action="store_true",
                    help="authorize 时在本地起服务接回调，浏览器一跳回来就自动换 token")
    args = ap.parse_args(argv)

    state_dir = Path(args.state_dir) if args.state_dir else DEFAULT_STATE_DIR
    cfg = load_json(state_dir / CONFIG_NAME, None)
    if cfg is None:
        raise SystemExit("找不到配置：%s" % (state_dir / CONFIG_NAME))

    if args.action == "authorize":
        if args.code:
            tok = oauth_exchange(cfg, state_dir, args.code)
            log("[auth] 授权成功，scope=%s" % tok.get("scope"))
            return 0
        url = oauth_authorize(cfg, state_dir, args.redirect,
                              scope=" ".join(cfg["mcp"].get("scopes") or []))
        if args.listen:
            # 本地起个小服务接回调：浏览器一跳过来就直接换 token，
            # 省得手抄 code——授权码只能用一次，抄慢一点就失效了
            listen_and_exchange(cfg, state_dir, args.redirect, url)
            return 0
        log("在浏览器里打开下面这个链接，授权后把地址栏里 code= 后面的值贴回来：\n")
        log(url)
        log("\n然后运行：\n  python -m dws_dm_agent.tools.zhiguan_worklog authorize --code <code>")
        return 0

    if args.notify_test:
        note = cfg.get("notify") or {}
        built = build_notification(
            [{
                "date": "2026-11-04",
                "status": "draft_saved",
                "totalHours": 7.5,
                "entries": [
                    {"targetId": "249cc0b7-ae48-3a79-832b-d30f7d014e76", "hours": 0.5,
                     "content": "参会：项目转型宣贯（10:00–11:00，1 小时，湘湖）。"},
                    {"targetId": "a114d835-e374-3bec-9ade-d5536cd5638c", "hours": 7.0,
                     "content": "信创改造：接口联调与回归。"},
                ],
                "reviewUrl": "https://zhiguan.example.com/work-hours/drafts/00000000-0000-0000-0000-000000000000",
            }],
            cfg,
        )
        if built is None:
            raise SystemExit("通知未启用或 mode 过滤掉了这条样例，检查 notify 配置")
        subject, body = built
        subject = "[测试] " + subject
        sent = send_mail(cfg, subject, body)
        if not sent:
            raise SystemExit("测试邮件发送失败")
        print(json.dumps({"subject": subject, "to": note.get("to"), "cc": note.get("cc"),
                          "internetMessageId": sent.get("internetMessageId")},
                         ensure_ascii=False, indent=2))
        return 0

    try:
        client = McpClient(cfg, state_dir).connect()
    except AuthExpired as exc:
        # 授权过期不能再静默崩掉：定时任务里没人看得见 traceback，
        # 结果就是一停好几天。这里发一封邮件，并把当天记进日志。
        log("[auth] %s" % exc)
        append_log(state_dir, {
            "at": datetime.now().isoformat(timespec="seconds"),
            "date": date.today().isoformat(),
            "status": "auth_expired",
            "detail": str(exc).splitlines()[0],
        })
        today = date.today().isoformat()
        if not args.no_notify:
            send_mail(
                cfg,
                "【智管工时】授权已失效，需要重新授权",
                "智管工时的授权过期了，从 %s 起不会再生成草稿。\n"
                "修复：在仓库目录执行下面两条命令。\n"
                "  1) 生成授权链接：python -m dws_dm_agent.tools.zhiguan_worklog authorize\n"
                "  2) 浏览器授权后，把回调地址里的 code 贴回来：\n"
                "     python -m dws_dm_agent.tools.zhiguan_worklog authorize --code <code>\n"
                "恢复后补填漏掉的日子：\n"
                "  python -m dws_dm_agent.tools.zhiguan_worklog fill --days-back 10 --force" % today,
            )
        return 2

    if args.action == "check":
        tok = client.ensure_token()
        log("token ok, scope=%s, 剩余 %d 分钟" % (
            tok.get("scope"), int(tok.get("obtained_at", 0) + tok.get("expires_in", 0) - time.time()) // 60))
        return 0

    if args.action == "context":
        day = args.date[0] if args.date else date.today().isoformat()
        ctx = client.call("get_worklog_context", {"workDate": day, "page": 0, "size": 50})
        print(json.dumps(ctx, ensure_ascii=False, indent=2)[:6000])
        return 0

    days = []
    if args.date:
        days = [datetime.strptime(d, "%Y-%m-%d").date() for d in args.date]
    else:
        today = date.today()
        for i in range(args.days_back, -1, -1):
            days.append(today - timedelta(days=i))

    results = []
    for day in days:
        if not workday(day, state_dir):
            log("[skip] %s 不是工作日（节假日/周末）" % day)
            continue
        res = fill_day(client, cfg, day, dry_run=args.dry_run, force=args.force)
        results.append(res)
        append_log(state_dir, {"at": datetime.now().isoformat(timespec="seconds"), **res})
        log(json.dumps(res, ensure_ascii=False))

    filled = [r for r in results if r.get("status") in ("draft_saved", "filled", "dry_run")]
    log("\n== 汇总：%d 天处理，%d 天生成草稿/预览" % (len(results), len(filled)))
    if not args.dry_run and not args.no_notify:
        notify_mail(state_dir, cfg, results, renotify=args.renotify)
    return 0


if __name__ == "__main__":
    sys.exit(main())
