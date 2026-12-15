"""把待审核的接口逻辑接到管理面板上。

dashboard 只认「一个可调用的 handler」，具体怎么查、怎么关都由这里组装。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from . import pending_api

LOG = logging.getLogger("dws-chat-agent")


class PendingHTTPError(Exception):
    """带状态码和载荷的失败，供 HTTP 层直接回给前端。"""

    def __init__(self, message: str, *, status: int = 400) -> None:
        super().__init__(message)
        self.status = status
        self.payload = {"error": message}


def make_handler(*, database: Any) -> Callable[..., dict[str, Any]]:
    """返回 dashboard 用的 handler。

    database 是 audit.sqlite3 的路径。这里不共用主服务的 AuditStore：
    它的连接建在主线程，而 HTTP 请求在各自线程里处理，直接拿来用会报
    「SQLite objects created in a thread can only be used in that same thread」。
    待审核读写量很小，每次开一个新连接最省事。
    """

    def handler(action: str, pending_id: int = 0, body: dict[str, Any] | None = None):
        payload = body or {}
        store = None
        try:
            from .core import AuditStore

            store = AuditStore(Path(database))
            if action == "list":
                return pending_api.list_pending(store, str(payload.get("status") or "pending"))
            if action == "detail":
                item = pending_api.get_pending(store, pending_id)
                if item is None:
                    raise PendingHTTPError("这条待审核记录不存在", status=404)
                return {"item": item}
            if action in {"resolve", "dismiss"}:
                status = "resolved" if action == "resolve" else "dismissed"
                return pending_api.close_pending(
                    store, pending_id, status, str(payload.get("note") or "")
                )
            raise PendingHTTPError(f"不认识的操作：{action}", status=400)
        except pending_api.PendingGone as error:
            raise PendingHTTPError(str(error), status=409) from error
        except ValueError as error:
            raise PendingHTTPError(str(error), status=400) from error
        except PendingHTTPError:
            raise
        except Exception as error:  # noqa: BLE001
            LOG.exception("pending action failed: %s", action)
            raise PendingHTTPError(f"{type(error).__name__}: {error}", status=500) from error
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass

    return handler
