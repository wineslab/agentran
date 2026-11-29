#!/usr/bin/env python3
"""MCP server exposing oCUDU control/telemetry to AgentRAN agents (oCUDU counterpart of mcp_local_UL.py).

Talks to the E2-like shim (ocudu_demo/e2/ocudu_e2_shim.py), which forwards control to the gNB remote-control
server (`prb_blocklist_set`) and serves KPMs collected from the gNB.

Role in the demo: this is AgentRAN's hands on the RAN. The AgentRAN PRB interference agent never calls the shim
directly; it starts this server over stdio and the LLM decides which of these tools to call (read KPMs, read /
set / clear the UL PRB blocklist). That keeps the AgentRAN pattern of the OAI demo (agent -> MCP -> RAN control)
with oCUDU underneath.

NOTE: the tool docstrings below are sent to the LLM as tool descriptions; edit them as prompt text.
"""

import json
import os
import sys

import httpx
from fastmcp import FastMCP  # standalone fastmcp (mcp>=2 removed mcp.server.fastmcp)

SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")
mcp = FastMCP("ocudu-ran-control")
print(f"[MCP ocudu] shim={SHIM}", file=sys.stderr)  # stderr: stdout is the MCP stdio channel


async def _req(method: str, path: str, body: dict | None = None):
    """Call the shim REST API; HTTP errors come back as {"status": "error", "message": ...} so the LLM sees them
    as a tool result instead of the tool raising."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.request(method, f"{SHIM}{path}", json=body)
        if r.status_code >= 400:
            return {"status": "error", "message": r.text}
        return r.json()


@mcp.tool()
async def get_kpm_snapshot(window_s: float = 10.0, threshold_db: float = 10.0) -> str:
    """Return aggregated cell/UE KPMs and the per-PRB UL noise+interference summary over the last window_s seconds.

    Args:
        window_s: aggregation window in seconds
        threshold_db: IoT (rise over the per-PRB baseline) above which a PRB is reported as interfered
    """
    data = await _req("GET", f"/kpm/snapshot?window={window_s}&threshold_db={threshold_db}")
    return json.dumps(data)


@mcp.tool()
async def get_prb_blocklist(cell_index: int = 0) -> str:
    """Return the UL/DL PRB ranges currently excluded from UE scheduling on a cell.

    Args:
        cell_index: DU cell index
    """
    return json.dumps(await _req("GET", f"/control/blocklist?cell_index={cell_index}"))


# The mitigation action: tagged with source "agentran:prb_interference" so the shim's control log and the dashboard
# show that AgentRAN (not the NOC agent or a human) blanked the PRBs, with the LLM's reasoning as the reason.
@mcp.tool()
async def set_ul_prb_blocklist(ranges: list[list[int]], reasoning: str = "", cell_index: int = 0) -> str:
    """Exclude UL PRB ranges from PUSCH scheduling (replaces the current UL blocklist).

    Args:
        ranges: list of [start, stop) CRB ranges, e.g. [[58, 82]]. Empty list clears the blocklist.
        reasoning: why the change is made (logged)
        cell_index: DU cell index
    """
    body = {"direction": "ul", "ranges": ranges, "cell_index": cell_index, "source": "agentran:prb_interference",
            "reason": reasoning}
    data = await _req("POST", "/control/prb_blocklist", body)
    if isinstance(data, dict) and data.get("status") == "error":
        return f"Error: {data['message']}"
    return f"UL PRB blocklist now {data.get('ranges')} on cell {cell_index}"


# Used when the interferer is gone: give the PRBs back to the scheduler.
@mcp.tool()
async def clear_ul_prb_blocklist(reasoning: str = "", cell_index: int = 0) -> str:
    """Remove all UL PRB blocks so the scheduler can use the full carrier again.

    Args:
        reasoning: why the blocks are removed (logged)
        cell_index: DU cell index
    """
    return await set_ul_prb_blocklist([], reasoning, cell_index)


if __name__ == "__main__":
    mcp.run()
