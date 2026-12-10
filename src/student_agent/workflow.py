from __future__ import annotations

import json
from typing import Any

from .resilience import ResilientGateway
from .trace import TraceWriter


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Checkpoint 2 probe: inspect MCP evidence for the first case before implementing agents."""
    del trace
    case_id = case["case_id"]
    referenced_orders = case.get("referenced_order_ids") or []
    order_id = referenced_orders[0] if referenced_orders else None

    if order_id is not None:
        for tool_name in ("get_order", "get_payments", "get_shipment"):
            evidence = await gateway.call(tool_name, case_id=case_id, order_id=order_id)
            print(f"[{case_id}] {tool_name}:")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))

    raise NotImplementedError(
        "Checkpoint 2 exploration complete: full solve_case pending Checkpoint 3"
    )
