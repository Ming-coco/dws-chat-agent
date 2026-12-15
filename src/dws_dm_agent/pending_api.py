"""待审核消息的接口。

挂在管理面板的 HTTP 服务上，由 dashboard 转进来。

  GET  /api/pending               列表（按联系人分组）
  GET  /api/pending/<id>          单条详情
  POST /api/pending/<id>/resolve  标记已处理（在钉钉回过了）
  POST /api/pending/<id>/dismiss  标记取消（不用回 / 判断不需要回）

两个动作都只是把记录从待办里移走，**不发任何消息**。回复本身由小弈自己
在钉钉里完成——这套东西的价值是「提醒你有事、别丢」，不是替他代发。
"""

from __future__ import annotations

import logging
from typing import Any

LOG = logging.getLogger("dws-chat-agent")


class PendingGone(Exception):
    """这条已经被处理过了（或不存在）。"""


def list_pending(store: Any, status: str = "pending") -> dict[str, Any]:
    """列表：条目 + 每个会话的未处理数，左侧角标要用。

    status 传 pending 看没处理的，传 resolved/dismissed 看历史；
    传 all 就都返回，页面自己在两个分类间切换时用得上。
    """
    if status == "all":
        items = store.list_pending_all()
    else:
        items = store.list_pending(status)
    counts = store.count_pending_by_conversation()
    counts_all = {
        "pending": sum(counts.values()),
    }
    return {"items": items, "counts": counts, "summary": counts_all}


def get_pending(store: Any, pending_id: int) -> dict[str, Any] | None:
    return store.get_pending(pending_id)


def close_pending(store: Any, pending_id: int, status: str, note: str = "") -> dict[str, Any]:
    """把一条记录从待办移到终态。

    status 只接两种：resolved（回过了）、dismissed（不用回）。
    两者都不改对方的所见所闻，只是本地记账。
    """
    if status not in {"resolved", "dismissed"}:
        raise ValueError(f"不认识的状态：{status}")

    pending = store.get_pending(pending_id)
    if pending is None:
        raise PendingGone("这条待审核记录不存在")
    if pending["status"] != "pending":
        raise PendingGone("这条已经处理过了")

    store.resolve_pending(pending_id, status)
    return {"closed": True, "status": status}
