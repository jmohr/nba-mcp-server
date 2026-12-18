"""One JSON representation by default; never cut a record or JSON string in half."""

import json
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from config import Detail, settings

Row = dict[str, Any]


def _encode(payload: Row) -> CallToolResult | None:
    text = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    # Cherry Studio joins text and structured JSON with a newline. JS counts
    # UTF-16 code units, so astral characters count twice.
    size = len(text.encode("utf-16-le")) // 2
    structured = settings.response_format == "structured"
    if (2 * size + 1 if structured else size) > settings.max_response_chars:
        return None
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=payload if structured else None,
    )


def single(payload: Row) -> CallToolResult:
    """For small, indivisible results such as a refresh status or average."""
    result = _encode(payload)
    if result is None:
        raise ToolError(
            "Result exceeds NBA_MCP_MAX_RESPONSE_CHARS. Increase the budget."
        )
    return result


def page(
    records: list[Row],
    detail: Detail,
    limit: int,
    offset: int,
    *,
    compact: str = "",
    extra: str = "",
    metadata: Row | None = None,
    page_metadata: Callable[[int], Row] | None = None,
) -> CallToolResult:
    """Project a stable table, then fit the largest complete page including metadata.

    Compact and standard use a shared header. Full retains each original object,
    including nested data, absent keys and any new fields returned by NBA.com.
    Compute count-dependent continuation data inside each budget trial so the
    cursor always matches the records actually delivered.
    """
    total = len(records)
    if offset > total:
        raise ToolError(f"Offset {offset} exceeds the result count ({total}).")
    header = {**(metadata or {}), "detail": detail, "total": total, "offset": offset}
    rows = records[offset : offset + limit]
    if detail != "full":
        available = dict.fromkeys(key for record in records for key in record)
        fields = compact.split()
        if detail == "standard":
            fields.extend(extra.split())
        # Use the entire result, not this page, to determine the columns.
        columns = [k for k in dict.fromkeys(fields) if k in available] or list(
            available
        )
        header["columns"] = columns
        rows = [[record.get(k) for k in columns] for record in rows]

    def encode(count: int) -> CallToolResult | None:
        more = offset + count < total
        return _encode(
            {
                **header,
                "rows": rows[:count],
                "returned": count,
                "has_more": more,
                "next_offset": offset + count if more else None,
                **(page_metadata(count) if page_metadata else {}),
            }
        )

    # Most pages fit immediately. For large ones, avoid serializing every prefix.
    result = encode(len(rows))
    if result is not None:
        return result
    low, high = 1, len(rows) - 1
    while low <= high:
        mid = (low + high) // 2
        candidate = encode(mid)
        if candidate is None:
            high = mid - 1
        else:
            low, result = mid + 1, candidate
    if result is None:
        raise ToolError(
            "Cannot fit one complete record and metadata. Try compact detail "
            "or increase NBA_MCP_MAX_RESPONSE_CHARS."
        )
    return result
