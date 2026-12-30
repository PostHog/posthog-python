"""MCP Tasks (``io.modelcontextprotocol/tasks``, plus the 2025-11-25
``CreateTaskResult`` shape).

A tool returning a task handle has not finished yet: it emits
``$mcp_task_created`` (without ``taskId``, which is server state) rather than
``$mcp_tool_call``.
"""

from typing import Any, Mapping


def _read_field(obj: Any, *names: str) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                return obj[name]
        return None
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _has_non_empty_content(result: Any) -> bool:
    content = _read_field(result, "content")
    if content is None:
        return False
    if isinstance(content, (list, tuple)):
        return len(content) > 0
    return True


def is_task_result(result: Any) -> bool:
    """Whether ``result`` is a task handle:
    - 2026-07-28: ``resultType`` / ``result_type`` == ``"task"``
    - 2025-11-25 ``CreateTaskResult``: ``task`` carrying a string ``taskId`` /
      ``task_id`` with no non-empty ``content``

    Never raises.
    """
    try:
        if result is None:
            return False
        result_type = _read_field(result, "resultType", "result_type")
        if result_type == "task":
            return True
        if _has_non_empty_content(result):
            return False
        task = _read_field(result, "task")
        if task is None:
            return False
        task_id = _read_field(task, "taskId", "task_id")
        return isinstance(task_id, str)
    except Exception:  # noqa: BLE001 - never break tool dispatch
        return False
