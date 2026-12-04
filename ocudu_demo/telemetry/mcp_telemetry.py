"""MCP server for the counter catalogue: any agent can ask which counters matter for an alarm, fetch them, and get
them correlated with the alarm onset. Read-only; the logic is telemetry/catalogue.py, the knowledge catalogue.yaml.

Role in the demo: the NOC agent calls catalogue.py in-process, but this server shows that the same counter knowledge
is a reusable service: any other agent (or an external MCP client) gets the same classification / correlation the
demo's agents use, without knowing where the counters come from.

NOTE: the tool docstrings below are sent to the calling LLM as the tool descriptions; edit them as prompt text.

Run (stdio): python telemetry/mcp_telemetry.py
"""

import json
import sys
from pathlib import Path

from fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from telemetry import catalogue  # noqa: E402

mcp = FastMCP("ocudu-telemetry")

# Each tool is a thin JSON wrapper over the function of the same name in telemetry/catalogue.py.


@mcp.tool()
async def list_alarm_types() -> str:
    """Alarm types in the catalogue: problem code, SOP, probable causes and the detection rule."""
    return json.dumps({t: {k: a.get(k) for k in ("name", "problem_code", "sop", "probable_causes", "detect")}
                       for t, a in catalogue.CAT["alarm_types"].items()})


@mcp.tool()
async def find_counters(alarm_type: str = "", symptom: str = "") -> str:
    """Counters to check for an alarm type (grouped by role: confirm, localise, impact, rule_out, mitigation),
    or, for a free-text symptom, the best matching alarm types and counters."""
    return json.dumps(catalogue.find_counters(alarm_type, symptom))


# onset_ts = 0 means "no onset": values are returned without a before-onset comparison.
@mcp.tool()
async def get_counters(counter_ids: list[str], window_s: float = 10.0, onset_ts: float = 0.0) -> str:
    """Current values of catalogue counters (window average), with the value before onset_ts when given."""
    return json.dumps(await catalogue.get_counters(counter_ids, window_s, onset_ts or None))


# Returns the structured result plus the same readable text the NOC tools show to their LLM.
@mcp.tool()
async def correlate_alarm(alarm_type: str, onset_ts: float = 0.0, window_s: float = 10.0) -> str:
    """Fetch every counter mapped to the alarm type, compare with the value before the onset, and report per role
    which counters deviate, plus a one-line verdict."""
    res = await catalogue.correlate(alarm_type, onset_ts or None, window_s)
    return json.dumps({**res, "text": catalogue.correlation_txt(res)})


if __name__ == "__main__":
    mcp.run()
