"""只读数据库查询，给 agent 用。

连的是「设置 → 项目配置」里登记的数据库。四个限制从强到弱：
  1. 语法白名单 —— 只允许 SELECT / SHOW / DESCRIBE / EXPLAIN / WITH
  2. 单语句     —— 分号后还有内容就拒绝
  3. 只读事务   —— SET TRANSACTION READ ONLY，由 MySQL 自己拦住写操作，
                   不依赖账号权限，是真正兜底的一层
  4. 强制 LIMIT —— 没写 LIMIT 的自动补，避免一次拉几十万行

密码来自项目配置，不进命令行也不进提示词。

stdin  一行 JSON：{"tool": "db_query", "args": {...}}
stdout 一行 JSON：{"ok": true, ...} 或 {"ok": false, "error": "..."}
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

STATE_DIR = Path(
    os.environ.get("DWS_STATE_DIR")
    or (Path(__file__).resolve().parents[3] / "state")
)
PROJECTS = STATE_DIR / "projects"

# 允许的语句开头
_ALLOWED_START = re.compile(r"^\s*(SELECT|SHOW|DESCRIBE|DESC|EXPLAIN|WITH)\b", re.I)

# 出现就拒绝。正常读查询用不到这些词。
_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|"
    r"GRANT|REVOKE|RENAME|LOCK|UNLOCK|CALL|EXEC|EXECUTE|LOAD|"
    r"INTO\s+OUTFILE|INTO\s+DUMPFILE|SET\s+GLOBAL|SET\s+PASSWORD|"
    r"FLUSH|PURGE|KILL|SHUTDOWN)\b",
    re.I,
)

DEFAULT_LIMIT = 200
MAX_LIMIT = 2000


class QueryError(Exception):
    """可转述的失败原因。"""


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.buffer.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def _load_projects() -> dict[str, dict[str, Any]]:
    projects: dict[str, dict[str, Any]] = {}
    if not PROJECTS.is_dir():
        return projects
    for path in PROJECTS.glob("*.json"):
        try:
            projects[path.stem] = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
    return projects


def _pick_database(project: str, database: str) -> tuple[str, dict[str, Any]]:
    """找到要连的库，返回 (项目名, 库配置)。"""
    projects = _load_projects()
    if not projects:
        raise QueryError("还没有配置过项目，先在「设置 → 项目配置」里登记数据库")

    if not project:
        # 只有一处配置了库时直接用它，省得每次都要说项目名
        candidates = [
            (name, db)
            for name, cfg in projects.items()
            for db in (cfg.get("databases") or [])
            if db.get("host")
        ]
        if len(candidates) == 1:
            return candidates[0][0], candidates[0][1]
        names = sorted({name for name, _ in candidates})
        if not names:
            raise QueryError("配置里还没有任何数据库连接信息")
        raise QueryError(
            f"有多个项目配了数据库，请指定项目：{', '.join(names)}"
        )

    config = projects.get(project)
    if config is None:
        raise QueryError(
            f"没有项目 {project}。已配置的有：{', '.join(sorted(projects))}"
        )
    dbs = [db for db in (config.get("databases") or []) if db.get("host")]
    if not dbs:
        raise QueryError(f"项目 {project} 没有配置数据库连接")
    if not database:
        return project, dbs[0]
    for db in dbs:
        if str(db.get("name") or "") == database or str(db.get("schema") or "") == database:
            return project, db
    available = [str(db.get("name") or db.get("schema")) for db in dbs]
    raise QueryError(f"项目 {project} 没有名为 {database} 的库，可选：{', '.join(available)}")


def _validate(sql: str) -> str:
    """语法层面挡一道，返回清理后的语句。"""
    text = (sql or "").strip()
    if not text:
        raise QueryError("SQL 为空")

    # 去掉注释，避免注释里藏东西
    cleaned = re.sub(r"--[^\n]*", " ", text)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.S)

    if not _ALLOWED_START.match(cleaned):
        head = cleaned[:40]
        raise QueryError(
            f"只允许 SELECT / SHOW / DESCRIBE / EXPLAIN / WITH 开头的查询，收到：{head}"
        )

    hit = _FORBIDDEN.search(cleaned)
    if hit:
        raise QueryError(f"语句里有禁止的关键字：{hit.group(0)}")

    # 堆叠语句：去掉结尾分号后还有分号就拒绝
    trimmed = cleaned.rstrip().rstrip(";")
    if ";" in trimmed:
        raise QueryError("检测到多条语句，一次只能执行一条查询")

    return trimmed


def _ensure_limit(sql: str, limit: int) -> str:
    if re.search(r"\bLIMIT\s+\d+", sql, re.I):
        return sql
    if not re.match(r"^\s*SELECT\b", sql, re.I):
        return sql
    return f"{sql} LIMIT {limit}"


def query(args: dict[str, Any]) -> dict[str, Any]:
    sql = str(args.get("sql") or "")
    project = str(args.get("project") or "").strip()
    database = str(args.get("database") or "").strip()
    raw_limit = args.get("limit")
    limit = DEFAULT_LIMIT
    if isinstance(raw_limit, (int, float)) and raw_limit > 0:
        limit = min(int(raw_limit), MAX_LIMIT)

    cleaned = _validate(sql)
    final_sql = _ensure_limit(cleaned, limit)

    project_name, db_config = _pick_database(project, database)
    host = str(db_config.get("host") or "")
    port = int(db_config.get("port") or 3306)
    user = str(db_config.get("user") or "")
    password = db_config.get("password") or ""
    schema = str(db_config.get("schema") or "")
    db_type = str(db_config.get("type") or "mysql").lower()

    if db_type != "mysql":
        raise QueryError(f"只支持 mysql，当前配置是 {db_type}")
    if not user:
        raise QueryError(f"项目 {project_name} 的数据库没有配置用户名")

    try:
        import pymysql
    except ImportError as error:
        raise QueryError("缺少 pymysql 驱动") from error

    connection = None
    try:
        connection = pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=schema or None,
            charset="utf8mb4",
            autocommit=False,
            connect_timeout=10,
            read_timeout=60,
        )
        cursor = connection.cursor()
        # 最关键的一层：事务级只读，由 MySQL 强制执行。
        # 前面两道语法检查漏掉的写操作，到这里一定会被拒。
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute(final_sql)
        columns = [item[0] for item in cursor.description] if cursor.description else []
        rows = cursor.fetchmany(limit)
        connection.rollback()
    except QueryError:
        raise
    except Exception as error:  # noqa: BLE001
        raise QueryError(f"查询失败：{type(error).__name__}: {error}") from error
    finally:
        if connection is not None:
            connection.close()

    # 结果转成可读文本，模型直接看，不用自己拼表
    lines = [f"项目 {project_name} · {host}:{port}/{schema}", f"SQL: {final_sql}", ""]
    if columns:
        lines.append(" | ".join(columns))
        lines.append("-" * min(80, len(" | ".join(columns))))
        for row in rows:
            lines.append(" | ".join("" if cell is None else str(cell) for cell in row))
        lines.append("")
        lines.append(f"返回 {len(rows)} 行" + ("（已截断）" if len(rows) >= limit else ""))
    else:
        lines.append("（没有结果集）")

    return {
        "ok": True,
        "text": "\n".join(lines),
        "project": project_name,
        "rowCount": len(rows),
        "columns": columns,
    }


def handle(request: dict[str, Any]) -> dict[str, Any]:
    tool = str(request.get("tool") or "")
    args = request.get("args") or {}
    try:
        if tool == "db_query":
            return query(args)
        return {"ok": False, "error": f"未知工具：{tool}"}
    except QueryError as error:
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
