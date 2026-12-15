"""待审核消息的读写。

agent 判断某条回复需要人拍板时，不发给对方，而是存进这里，等人在
管理中心看过之后自己去钉钉回，再把记录划掉。

和 AuditStore 其余方法一样，跟着那个类走，表在 _migrate 里建好。
"""

import sqlite3
from datetime import datetime
from typing import Any


class PendingMixin:
    """把待审核相关的读写挂在 AuditStore 上。

    source_type 目前只有 agent_uncertain 一种；留着它是为了以后有别的
    挂起来源（定时任务、被拦截的回复）时，页面和发送出口都不用改。
    """

    connection: sqlite3.Connection

    def add_pending(
        self,
        *,
        conversation_id: str,
        contact_label: str,
        draft: str,
        reason: str = "",
        original_text: str = "",
        source_type: str = "agent_uncertain",
        source_ref: str = "",
        created_at: datetime | None = None,
    ) -> int:
        """存一条待审核，返回 id。"""
        now = (created_at or datetime.now()).isoformat()
        cursor = self.connection.execute(
            """
            INSERT INTO pending_messages
              (conversation_id, contact_label, source_type, source_ref,
               original_text, draft, reason, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                conversation_id,
                contact_label,
                source_type,
                source_ref,
                original_text,
                draft,
                reason,
                now,
            ),
        )
        self.connection.commit()
        return int(cursor.lastrowid or 0)

    def list_pending(self, status: str = "pending") -> list[dict[str, Any]]:
        """按时间倒序列出。status 传 all 返回全部（含已处理的历史）。"""
        if status == "all":
            rows = self.connection.execute(
                """
                SELECT id, conversation_id, contact_label, source_type, source_ref,
                       original_text, draft, reason, status, created_at, resolved_at
                FROM pending_messages
                ORDER BY created_at DESC
                """
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT id, conversation_id, contact_label, source_type, source_ref,
                       original_text, draft, reason, status, created_at, resolved_at
                FROM pending_messages
                WHERE status = ?
                ORDER BY created_at DESC
                """,
                (status,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_pending(self, pending_id: int) -> dict[str, Any] | None:
        row = self.connection.execute(
            """
            SELECT id, conversation_id, contact_label, source_type, source_ref,
                   original_text, draft, reason, status, created_at, resolved_at
            FROM pending_messages WHERE id = ?
            """,
            (pending_id,),
        ).fetchone()
        return dict(row) if row else None

    def update_pending_draft(self, pending_id: int, draft: str) -> None:
        """跟模型聊完之后，把定稿写回去，列表上看到的就是最新的。"""
        self.connection.execute(
            "UPDATE pending_messages SET draft = ? WHERE id = ? AND status = 'pending'",
            (draft, pending_id),
        )
        self.connection.commit()

    def resolve_pending(self, pending_id: int, status: str) -> None:
        """标记已处理：sent（已发出）或 dismissed（线下处理）。"""
        self.connection.execute(
            "UPDATE pending_messages SET status = ?, resolved_at = ? WHERE id = ?",
            (status, datetime.now().isoformat(), pending_id),
        )
        self.connection.commit()

    def count_pending_by_conversation(self) -> dict[str, int]:
        """左侧列表的角标：每个会话还有几条没处理。"""
        rows = self.connection.execute(
            """
            SELECT conversation_id, COUNT(*) AS n FROM pending_messages
            WHERE status = 'pending' GROUP BY conversation_id
            """
        ).fetchall()
        return {row["conversation_id"]: int(row["n"]) for row in rows}
