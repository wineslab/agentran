"""AgentRAN PRB interference agent for oCUDU.

An AgentRAN control agent (BaseAgent + SharedState, MCP tools for gNB control) that keeps UE PUSCH allocations
away from PRBs hit by UL interference:

  KPMs (E2-like shim: per-PRB UL N+I, per-UE UL SINR/BLER/MCS/throughput)
      -> Nemotron (local vLLM) decides the UL PRB blocklist for the current intent
      -> guardrails (range validity, max blocked fraction)
      -> MCP tool set_ul_prb_blocklist -> shim -> oCUDU remote command prb_blocklist_set
      -> verification after a settle time, outcome kept in the decision history

It runs in two ways:
  * continuous loop while its status is 'running' and an intent is set (closed-loop xApp-like behaviour, also
    restores PRBs once the interference disappears);
  * on demand via evaluate(), which the NOC reasoning agent calls from its apply_configuration tool.

Role in the demo
----------------
This is the "act" half of the story: the NOC agent diagnoses and decides *that* PRBs should be blanked; this agent
decides *which* ones from its own live view, applies the change to the oCUDU scheduler, and proves it worked
(SINR / BLER / MCS before vs after). It is reused AgentRAN machinery (BaseAgent lifecycle, SharedState intent
and status, MCP tool access) pointed at a new RAN. Every step is emitted (agent_thinking, agent_tool_call,
agent_decision, agent_verify) so the AgentRAN page and the message-flow view of the dashboard can replay it.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import PythonStdioTransport

AGENTRAN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AGENTRAN_ROOT))
from agents.base_agent import BaseAgent  # noqa: E402

from . import llm  # noqa: E402

HERE = Path(__file__).resolve().parent

CONFIG = {
    # how often the closed loop re-evaluates on its own (the NOC hand-over triggers an immediate evaluation)
    "decision_interval_s": float(os.environ.get("PRB_AGENT_INTERVAL", "20")),
    "state_check_interval_s": 1.0,
    "kpm_window_s": 6.0,          # short, so a stale (pre-change) window does not drive the decision
    "iot_threshold_db": 12.0,     # PRB counted as interfered when N+I rises this much over its baseline
    "settle_s": 8.0,               # wait before verifying a change
    "max_block_fraction": 0.4,     # guardrail: never block more than 40% of the UL PRBs
    "nof_prb": 106,
}

# used when no intent was set in SharedState (the dashboard / NOC hand-over can set one)
DEFAULT_INTENT = ("Protect uplink quality: keep PUSCH off PRBs with strong uplink interference, but release "
                  "PRBs as soon as the interference is gone so that capacity is not wasted.")


def _fmt_findings(findings: list) -> str:
    """The NOC's investigation as prompt text: one block per tool call, in the order the NOC made them."""
    blocks = [f"Step {f['step']} · {f['tool']}({json.dumps(f.get('arguments') or {})}):\n{f['result']}"
              for f in findings]
    return ("NOC investigation before the hand-over (the steps of its SOP, in order; PRB positions are withheld: "
            "use them for the root cause, ruled-out causes, persistence and impact, and localise the interfered "
            "PRBs from the live counters below):\n" + "\n\n".join(blocks))


def _fmt_prb_profile(prb: dict, bin_size: int = 2, key: str = "ni_dbm", scale: float = 1.0) -> str:
    """Compress a 106-entry per-PRB list into 'start-end:value' bins for the LLM prompt (IoT or PUSCH usage)."""
    vals = prb.get(key) or []
    parts = []
    for s in range(0, len(vals), bin_size):
        chunk = [v for v in vals[s:s + bin_size] if v is not None]
        parts.append(f"{s}-{min(s + bin_size, len(vals)) - 1}:"
                     f"{round(scale * sum(chunk) / len(chunk)) if chunk else 'na'}")
    return " ".join(parts)


class PRBInterferenceAgent(BaseAgent):
    """AgentRAN control agent that owns the UL PRB blocklist of the oCUDU cell.

    shared_state: AgentRAN SharedState (agent status 'running'/'stopped', intent, history).
    emit(kind, data): demo_server event bus, so every thought / tool call / decision shows up on the dashboard.
    The MCP client runs mcp_ocudu.py as a child process over stdio.
    """

    def __init__(self, shared_state, emit=None):
        super().__init__("prb_interference", shared_state)
        self.emit = emit or (lambda *a, **k: None)
        self.client = Client(PythonStdioTransport(str(HERE / "mcp_ocudu.py"), python_cmd=sys.executable))
        # fastmcp ties a connection to the task context that entered it, but evaluate() is also called from other
        # tasks (NOC hand-over, dashboard). All tool calls therefore go through one worker task inside the context.
        self._mcp_q: asyncio.Queue = asyncio.Queue()
        self.connected = asyncio.Event()
        self.lock = asyncio.Lock()
        self.last_decision_t = 0.0
        self.current_ul_block = []
        self.decisions = []
        self.mcp_tools = []

    # ------------------------------------------------------------------ loop
    async def call_tool(self, name: str, args: dict) -> str:
        """Call an MCP tool through the worker task; returns the text content.

        Safe to call from any task (closed loop, NOC hand-over, dashboard button). Tool call and result are
        emitted so the message-flow view shows AgentRAN -> MCP -> shim -> gNB.
        """
        await asyncio.wait_for(self.connected.wait(), 30)
        fut = asyncio.get_running_loop().create_future()
        self.emit("agent_tool_call", {"agent": self.agent_type, "name": name, "arguments": args})
        await self._mcp_q.put((name, args, fut))
        res = await fut
        self.emit("agent_tool_result", {"agent": self.agent_type, "name": name,
                                        "result": res if len(res) < 4000 else res[:4000] + " ..."})
        return res

    async def _mcp_worker(self):
        """Execute queued MCP tool calls one by one inside the task that owns the MCP session."""
        while True:
            name, args, fut = await self._mcp_q.get()
            try:
                res = await self.client.call_tool(name, args)
                fut.set_result(res.content[0].text)
            except Exception as e:  # noqa: BLE001
                fut.set_exception(e)

    async def work_loop(self):
        """BaseAgent entry point: open the MCP session (restarting it if it dies), sync the current blocklist from
        the gNB, then run the closed loop until the agent is stopped."""
        while self.running:
            try:
                async with self.client:
                    # (ping is not implemented by every MCP server version; listing the tools checks the link)
                    tools = await self.client.list_tools()
                    print(f"[PRB-Interference Agent] MCP connected: {[t.name for t in tools]}", flush=True)
                    self.mcp_tools = [{"name": t.name, "description": t.description, "input_schema": getattr(t, "input_schema", None)}
                                      for t in tools]
                    worker = asyncio.create_task(self._mcp_worker())
                    self.connected.set()
                    try:
                        await self._sync_blocklist()
                        await self._loop()
                    finally:
                        self.connected.clear()
                        worker.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[PRB-Interference Agent] MCP session failed: {e!r}; reconnecting in 3 s", flush=True)
                self.emit("agent_error", {"agent": self.agent_type, "error": f"MCP session failed: {e}"})
                await asyncio.sleep(3)

    async def _loop(self):
        """Closed loop: every decision_interval_s, if the agent is 'running' and the LLM is up, run evaluate().

        This is what releases the PRBs on its own once the jammer is switched off, without any NOC involvement.
        An error is reported and pushes the next attempt back one full interval.
        """
        while self.running:
            try:
                if self.state.get_status(self.agent_type) != "running":
                    await asyncio.sleep(CONFIG["state_check_interval_s"])
                    continue
                if time.time() - self.last_decision_t < CONFIG["decision_interval_s"]:
                    await asyncio.sleep(CONFIG["state_check_interval_s"])
                    continue
                if not await llm.ready():
                    await asyncio.sleep(5)
                    continue
                await self.evaluate(trigger="periodic")
            except Exception as e:  # noqa: BLE001
                print(f"[PRB-Interference Agent] error: {e}", flush=True)
                self.emit("agent_error", {"agent": self.agent_type, "error": str(e)})
                self.last_decision_t = time.time()
            await asyncio.sleep(CONFIG["state_check_interval_s"])

    async def _sync_blocklist(self):
        """Read the blocklist back from the gNB so decisions start from what is really applied
        (it may have been changed by the dashboard or a previous run)."""
        try:
            data = json.loads(await self.call_tool("get_prb_blocklist", {}))
            self.current_ul_block = data.get("ul", []) if isinstance(data, dict) else []
        except Exception as e:  # noqa: BLE001
            print(f"[PRB-Interference Agent] could not read blocklist: {e}", flush=True)

    def capabilities(self) -> dict:
        """What this controller can do, published for consumers such as the NOC agent (like an O-RAN A1 policy
        type, or the RAN function definitions an E2 node announces at setup).

        The NOC does not hardcode AgentRAN's actions: noc_live builds apply_configuration's config_type enum and
        description from this at the start of every incident, and validates requests against it. A consumer
        states *what* and *why*; the controller picks the parameters (which PRBs). `suited_for` /
        `not_suited_for` let the consumer judge whether an action fits its diagnosis, so it can take another
        branch (e.g. a field ticket) when none does.
        """
        max_pct = int(CONFIG["max_block_fraction"] * 100)
        return {
            "controller": "AgentRAN PRB interference agent",
            "scope": "gNB-OCUDU-01/Cell-1 uplink scheduler (oCUDU)",
            "actions": [{
                "config_type": "ul_prb_blanking",
                "effect": "Excludes interfered UL PRB ranges from PUSCH scheduling (common channels unaffected).",
                "requester_provides": "why the change is needed and what was observed; the controller selects "
                                      "the PRB ranges from its own live per-PRB counters",
                "constraints": [f"blocks at most {max_pct}% of the {CONFIG['nof_prb']} UL PRBs; a larger request "
                                "is refused and the configuration is kept",
                                "uplink only; no power, gain, MCS or downlink changes"],
                "suited_for": "persistent narrowband UL interference confined to a contiguous PRB range",
                "not_suited_for": "wideband UL noise rise (most of the carrier affected), RX path faults (LNA, "
                                  "TMA, feeder), downlink problems",
                "supervision": "closed loop: shrinks or releases the blocklist when the interference goes away",
            }],
        }

    async def _snapshot(self):
        """Live KPM snapshot through MCP, with this agent's short window and its own IoT threshold."""
        return json.loads(await self.call_tool("get_kpm_snapshot", {
            "window_s": CONFIG["kpm_window_s"], "threshold_db": CONFIG["iot_threshold_db"]}))

    # ------------------------------------------------------------------ decision
    def _prompt(self, snap: dict, intent: str, request: str | None, evidence: dict | None = None,
                findings: list | None = None) -> list:
        """Build the decision prompt: intent, the NOC request, evidence and investigation findings (if handed
        over), the live per-PRB IoT and PUSCH usage, UE KPIs, the current blocklist, the last decisions and the
        rules.

        Everything from the NOC arrives with PRB positions withheld (noc_live.withhold_prb_positions): the NOC
        explains *why* (root cause, ruled-out causes, persistence, impact), and AgentRAN localises the interfered
        PRBs from the live counters below. The model must end with a JSON decision (block / clear / keep).
        """
        prb = snap.get("prb_interference") or {}
        ues = snap.get("ues") or {}
        history = "\n".join(
            f"- {d['time']}: action={d['decision'].get('action')} ranges={d['applied_ranges']} "
            f"outcome={d.get('outcome', {}).get('summary', 'n/a')}" for d in self.decisions[-4:]) or "- none"
        system = (
            "You are the AgentRAN PRB interference agent controlling the uplink scheduler of an oCUDU 5G gNB "
            "(single cell, FDD band n3, 20 MHz, 106 UL PRBs numbered 0-105, 15 kHz SCS). You can exclude UL PRB "
            "ranges from PUSCH scheduling. Blocked PRBs keep being measured, so you can see when interference "
            "disappears. PUSCH allocations are contiguous, so a block in the middle of the band leaves the UE "
            "the largest free contiguous segment. Decide the UL PRB blocklist that best satisfies the intent.")
        user = f"""Intent: {intent}
{('Request from NOC: ' + request) if request else ''}
{('Evidence from the NOC counter correlation: ' + json.dumps(evidence)) if evidence else ''}
{_fmt_findings(findings) if findings else ''}

Per-PRB UL interference over thermal (IoT = N+I rise over the per-PRB clean baseline), mean over the last
{prb.get('window_s')} s, dB (PRB range:value):
{_fmt_prb_profile(prb, key='iot_db')}
PRB ranges with IoT above {prb.get('threshold_db')} dB: {json.dumps(prb.get('elevated_ranges_detail'))}
Where the UE's PUSCH is scheduled: % of UL slots each PRB carries PUSCH (PRB range:%):
{_fmt_prb_profile(prb, bin_size=4, key='pusch_use', scale=100) if prb.get('pusch_use') else 'n/a'}
PRBs carrying PUSCH per UL slot (average): {prb.get('ul_prbs_used_avg')}; share of the UE's PUSCH PRBs that sit on
PRBs with IoT above the threshold: {prb.get('ue_on_interfered_pct')}%
Noise floor (median N+I over PRBs): {prb.get('noise_floor_dbm_per_prb')} dBm/PRB, RTWP (total UL N+I): {prb.get('rtwp_dbm')} dBm

UE KPIs (last {snap.get('window_s')} s): {json.dumps(ues)}
Current UL blocklist ([start, stop) CRBs): {json.dumps(self.current_ul_block)}

Recent decisions:
{history}

Rules:
- Ranges are [start, stop) with 0 <= start < stop <= 106. Adding 1-2 guard PRBs around an interfered range is allowed.
- Never block more than {int(CONFIG['max_block_fraction'] * 100)}% of the PRBs.
- If interference is gone from blocked PRBs, release them.
- If nothing needs to change, keep the current blocklist.

Answer with reasoning in plain text, then a final JSON object:
{{"action": "block" | "clear" | "keep", "ul_block_ranges": [[start, stop], ...], "reasoning": "<one sentence>"}}
"ul_block_ranges" is the complete new UL blocklist (empty for "clear")."""
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def _guardrails(self, decision: dict) -> tuple[list, list]:
        """Turn the LLM's decision into a safe blocklist; returns (ranges to apply, notes on what was changed).

        Deterministic safety net between the LLM and the scheduler: clip to the carrier, drop malformed / empty
        ranges, merge overlaps, and reject the whole change (keep the current list) if it would block more than
        max_block_fraction of the PRBs. The notes are shown with the decision on the dashboard.
        """
        notes = []
        action = (decision or {}).get("action", "keep")
        if action == "keep":
            return self.current_ul_block, ["keep current blocklist"]
        if action == "clear":
            return [], []
        ranges = []
        for r in decision.get("ul_block_ranges") or []:
            try:
                a, b = int(r[0]), int(r[1])
            except (TypeError, ValueError, IndexError):
                notes.append(f"dropped malformed range {r}")
                continue
            a, b = max(0, a), min(CONFIG["nof_prb"], b)
            if a >= b:
                notes.append(f"dropped empty range {r}")
                continue
            ranges.append([a, b])
        ranges.sort()
        merged = []
        for a, b in ranges:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        total = sum(b - a for a, b in merged)
        limit = int(CONFIG["max_block_fraction"] * CONFIG["nof_prb"])
        if total > limit:
            notes.append(f"rejected: {total} PRBs exceeds guardrail of {limit}")
            return self.current_ul_block, notes
        return merged, notes

    async def evaluate(self, trigger: str = "periodic", request: str | None = None,
                       evidence: dict | None = None, findings: list | None = None) -> dict:
        """Run one sense -> decide -> act -> verify cycle. Returns the decision record.

        trigger: 'periodic' (closed loop), or e.g. 'noc' when called by the NOC agent's apply_configuration
        (then `request` is the NOC intent text, `evidence` its correlated counters and `findings` every step of
        its investigation, all with PRB positions withheld).
        Steps: sync blocklist + snapshot (sense) -> LLM + guardrails (decide) -> set_ul_prb_blocklist only if the
        list changes (act) -> wait settle_s and compare KPIs before/after (verify). The lock prevents a periodic
        and a NOC-triggered evaluation from interleaving. The returned record is what the NOC agent reports back.
        """
        async with self.lock:
            intent = self.state.get_intent(self.agent_type) or DEFAULT_INTENT
            await self._sync_blocklist()
            before = await self._snapshot()
            messages = self._prompt(before, intent, request, evidence, findings)
            self.emit("agent_thinking", {"agent": self.agent_type, "trigger": trigger, "request": request,
                                         "evidence": evidence, "findings": findings,
                                         "system": messages[0]["content"], "user": messages[1]["content"]})
            t0 = time.time()
            out = await llm.chat(messages, temperature=0.2, max_tokens=6000)
            decision = llm.last_json_object(out["content"]) or {"action": "keep", "reasoning": "unparseable answer"}
            ranges, notes = self._guardrails(decision)
            changed = ranges != self.current_ul_block  # only touch the gNB when the blocklist really changes
            record = {
                "time": time.strftime("%H:%M:%S"), "t": time.time(), "trigger": trigger, "request": request,
                "intent": intent, "llm_seconds": round(time.time() - t0, 1), "reasoning": out["reasoning"],
                "answer": out["content"], "decision": decision, "guardrail_notes": notes,
                "applied_ranges": ranges, "changed": changed, "tool_result": "pending" if changed else "no change",
                "before": _kpi_brief(before),
            }
            # decision first, then the action it causes (keeps the message flow in causal order)
            self.emit("agent_decision", record)
            if changed:
                record["tool_result"] = await self.call_tool("set_ul_prb_blocklist", {
                    "ranges": ranges, "reasoning": decision.get("reasoning", "")})
                self.current_ul_block = ranges
            # verify: give the scheduler and the KPM window time to reflect the change, then measure again
            if changed:
                await asyncio.sleep(CONFIG["settle_s"])
                after = await self._snapshot()
                record["after"] = _kpi_brief(after)
                record["outcome"] = _outcome(record["before"], record["after"])
                self.emit("agent_verify", {"time": record["time"], "outcome": record["outcome"],
                                           "after": record["after"]})
            self.decisions.append(record)
            self.decisions = self.decisions[-50:]
            self.state.push_history(f"{self.agent_type}:decisions", {k: record[k] for k in (
                "time", "trigger", "applied_ranges", "changed")}, maxlen=50)
            self.last_decision_t = time.time()
            return record

    async def handle_command(self, command):
        """AgentRAN command hook; adds 'clear_all_blocks' (dashboard reset) on top of the BaseAgent commands."""
        if command["type"] == "clear_all_blocks":
            await self.call_tool("clear_ul_prb_blocklist", {"reasoning": "operator request"})
            self.current_ul_block = []
        else:
            await super().handle_command(command)


def _kpi_brief(snap: dict) -> dict:
    """The few KPIs used to judge a change (UE UL SINR/BLER/MCS/throughput, RTWP, floor, interfered ranges)."""
    ues = list((snap.get("ues") or {}).values())
    ue = ues[0] if ues else {}
    prb = snap.get("prb_interference") or {}
    return {
        "ul_sinr_db": ue.get("ul_sinr_db"), "ul_bler_pct": ue.get("ul_bler_pct"), "ul_mcs": ue.get("ul_mcs"),
        "ul_brate_mbps": ue.get("ul_brate_mbps"), "rtwp_dbm": prb.get("rtwp_dbm"),
        "noise_floor_dbm": prb.get("noise_floor_dbm_per_prb"),
        "elevated_prb_ranges": prb.get("elevated_prb_ranges"),
    }


def _outcome(before: dict, after: dict) -> dict:
    """Before/after deltas and a one-line summary ('SINR 13.8->25.6, BLER 41->0, ...'): the proof of mitigation."""
    def d(k):
        a, b = before.get(k), after.get(k)
        return None if a is None or b is None else round(b - a, 2)
    summary = []
    for k, label in (("ul_sinr_db", "SINR"), ("ul_bler_pct", "BLER"), ("ul_mcs", "MCS"),
                     ("ul_brate_mbps", "UL Mbps")):
        if d(k) is not None:
            summary.append(f"{label} {before[k]}->{after[k]}")
    return {"delta": {k: d(k) for k in ("ul_sinr_db", "ul_bler_pct", "ul_mcs", "ul_brate_mbps")},
            "summary": ", ".join(summary) or "no UE KPIs"}
