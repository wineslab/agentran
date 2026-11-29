"""NOC reasoning agent on live oCUDU counters.

Reuses the NeMo-Skills `noc-reasoning-agent` recipe as-is (no training): its incident prompt template, its 17
tool schemas (prompts/prompt_incident.yaml) and its SOPs (scripts/utils/reasoning_processes.py) are loaded from
the recipe directory, and the ReAct loop runs against the local Nemotron vLLM server. What changes is where tool
answers come from: instead of replaying an engineer's work log, every tool is answered from the live network
(E2-like shim KPMs and per-PRB counters, AlarmMonitor alarms), and `apply_configuration` hands the mitigation to
the AgentRAN PRB interference agent, which changes the oCUDU scheduler.

Which counters each tool returns is not decided here: the alarm's type selects them from the counter catalogue
(telemetry/catalogue.yaml), grouped by role (confirm, localise, impact, rule out, mitigation), and
telemetry.catalogue.correlate() fetches them and marks which ones deviate from their value before the onset.
The alarm type also selects the SOP (fault_category).

Role in the demo
----------------
This is the "diagnose and decide" half: an alarm from AlarmMonitor becomes a recipe-style incident, the NOC
agent investigates it with the recipe's tools (answered live, below in LiveTools), follows the SOP, and when it
decides to mitigate, its apply_configuration call is the hand-over to AgentRAN. It closes the incident with a
resolution summary and a close code. Every turn, tool call and result is emitted for the NOC page of the
dashboard, and the full transcript is saved under ~/agentran_demo/state/noc_runs/.

Layout: recipe loading (prompt, tools, SOP) -> LiveTools (one t_<tool> method per recipe tool) -> run_noc_session
(the ReAct loop).

Note: the tool *schemas* come from the recipe; the t_* docstrings below are developer notes only (never sent to
the LLM). The strings the t_* methods return are what the LLM reads as tool results.
"""

import asyncio
import importlib.util
import json
import os
import re
import time
from pathlib import Path

import sys

import httpx

from . import llm

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from telemetry import catalogue  # noqa: E402

# Read-only location of the NeMo-Skills recipe (prompt, tool schemas, SOPs, parsing helpers).
RECIPE = Path(os.environ.get("NOC_RECIPE_DIR",
                             Path.home() / "Nemo/NemoSkills/recipes/noc-reasoning-agent")).expanduser()
SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")
STATE_DIR = Path(os.environ.get("DEMO_STATE", Path.home() / "agentran_demo/state"))

# Inventory names of the lab network as the NOC agent sees them (used in incident fields and tool answers).
SITE = "SITE-LAB-01"
GNB = "gNB-OCUDU-01"
CELL = "gNB-OCUDU-01/Cell-1"
SECTOR = "SITE-LAB-01-S1"
CELL_DESC = "PCI 1, NR band n3 FDD, DL 1843.2 MHz / UL 1748.2 MHz, 20 MHz (106 PRB, 15 kHz SCS), 1T1R"
# SOP used only if an alarm carries none (normally the alarm type from the catalogue selects it).
FAULT_CATEGORY = os.environ.get("NOC_FAULT_CATEGORY", "ran_interference_mitigation")


def _load_recipe_core():
    """Import the recipe's scripts/explore_core.py by path (the recipe is not an installed package).
    It provides the prompt/tool loader, the SOP texts and the tool-call / close-code parsers."""
    spec = importlib.util.spec_from_file_location("noc_explore_core", RECIPE / "scripts/explore_core.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


core = _load_recipe_core()  # loaded once at import; fails early if NOC_RECIPE_DIR is wrong


def capability_text(caps: dict) -> str:
    """One readable line per action of a RAN controller's capability descriptor (interference_agent.capabilities),
    used in the apply_configuration description and in its "not supported" answer."""
    return " ".join(
        f"'{a['config_type']}': {a['effect']} Requester provides: {a['requester_provides']}. Constraints: "
        f"{'; '.join(a['constraints'])}. Suited for: {a['suited_for']}. Not suited for: {a['not_suited_for']}. "
        f"Supervision: {a['supervision']}."
        for a in caps.get("actions", []))


_WITHHELD = "<withheld>"


def withhold_prb_positions(text: str) -> str:
    """Remove PRB positions from text the NOC hands to AgentRAN, keeping everything else.

    The NOC decides *that* UL PRB blanking is needed; AgentRAN decides *which* PRBs from its own, fresher per-PRB
    counters. So PRB numbers must not reach AgentRAN from the NOC side, neither from the NOC LLM's free text
    ("block PRB ranges 44-47") nor from the tool answers it collected (profiles, range lists, blocklists).
    Levels, widths, patterns and KPIs stay, so the NOC's study is still usable.
    """
    out = []
    for line in (text or "").splitlines():
        # per-PRB profile lines "0-3:-7.2 4-7:-6.0 ..." -> dropped entirely
        if len(re.findall(r"\b\d+-\d+:-?\d", line)) >= 3:
            out.append(f"  (per-PRB profile {_WITHHELD}: read the live per-PRB counters)")
            continue
        line = re.sub(r"\[\s*\{.*?\}\s*\]", f"[{_WITHHELD}]", line)                  # [{"prbs": "20-35", ...}]
        line = re.sub(r"\[\s*\[[\d,\s\[\]]*\]\s*\]", f"[{_WITHHELD}]", line)        # [[20, 36], [40, 44]]
        line = re.sub(r"(?i)\b(PRBs?|PRB ranges?|range|ranges)(\s+|\s*[:=]\s*)\d+(\s*[-–‑]\s*\d+)?"
                      r"(\s*(,|and)\s*\d+(\s*[-–‑]\s*\d+)?)*", rf"\1 {_WITHHELD}", line)  # PRBs 20-35, range 20-35
        out.append(line)
    return "\n".join(out)


def recipe_tools(capabilities: dict | None = None):
    """The recipe's 17 tool schemas, with apply_configuration narrowed to what the RAN controller publishes.

    The recipe leaves config_type as free text, which let the model invent changes nothing can execute (e.g.
    "UL power offset -3 dB"). Here `capabilities` is the controller's descriptor, discovered at the start of each
    incident (LiveTools.capabilities): its actions become the config_type enum and the tool description, so the
    NOC's options are whatever the controller exposes, not a list written to match it. An optional free-text
    `parameters` argument carries the NOC's justification. The exact PRBs are deliberately not a parameter:
    AgentRAN decides them from its own live view (see t_apply_configuration)."""
    _, tools = core.load_prompt_and_tools()
    tools = json.loads(json.dumps(tools))
    for t in tools:
        f = t["function"]
        if f["name"] == "apply_configuration":
            caps = capabilities or {"controller": "unknown", "actions": []}
            f["description"] = (
                f"Requests a configuration change from the RAN controller ({caps['controller']}), which validates "
                "and executes it and reports what was applied and the KPIs after the change. Only the config "
                "types below exist; anything else cannot be configured through this controller. "
                "Supported config types: " + capability_text(caps))
            props = f["parameters"]["properties"]
            props["config_type"] = {"type": "string", "enum": [a["config_type"] for a in caps["actions"]],
                                    "description": "The type of configuration to apply."}
            props["parameters"] = {
                "type": "string",
                "description": "Why the change is needed and what you observed (e.g. interfered PRB ranges, "
                               "temporal pattern, impact). The RAN controller decides the exact values."}
            f["parameters"]["required"] = ["element_id", "config_type"]
    return tools


def build_incident_row(alarm: dict, number: int) -> dict:
    """Turn a live alarm into an incident record with the exact fields the recipe's prompt template expects.

    In the recipe these rows come from a historical ticket dataset; here they are filled from the alarm (its KPIs
    vs the healthy baseline go into the summary, its SOP into fault_category).
    """
    k = alarm.get("kpi", {})
    b = alarm.get("baseline", {})
    summary = (f"{alarm.get('name', 'RTWP/UL interference threshold alarm')} on {CELL}: UL BLER "
               f"{k.get('ul_bler_pct')}%, UL SINR {k.get('ul_sinr_db')} dB (baseline {b.get('ul_sinr_db')} dB), UL MCS "
               f"{k.get('ul_mcs')} (baseline {b.get('ul_mcs')}).")
    return {
        "incident_identifier": f"INC-LIVE-{number:05d}",
        "geographical_territory": "Lab",
        "incident_classification": "RAN",
        "incident_subtype": "Uplink Quality",
        "service_domain": "5G SA",
        "equipment_provider": "OCUDU",
        "operational_zone": "Lab-Zone-A",
        "urgency_level": "2 - High",
        "affected_site": f"{SITE} ({GNB})",
        "incident_summary": summary,
        "detection_timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(alarm.get("raised_at", time.time()))),
        "responsible_team": "NOC Tier-2 RAN",
        "fault_category": alarm.get("sop") or FAULT_CATEGORY,
    }


def build_prompt(row: dict) -> tuple[str, str]:
    """Render (system, user) prompts: the recipe's incident template with the incident fields and the SOP text
    (problem_code_reasoning_process) for the alarm's fault category."""
    user_tmpl, _ = core.load_prompt_and_tools()
    sop, _, _ = core.sop_for(row["fault_category"])
    user = user_tmpl.format(**row, problem_code_reasoning_process=sop)
    # Recipe system prompt, plus a request for a short write-up so the demo ends with a readable resolution.
    system = (core.DEFAULT_SYSTEM + " When you conclude, write a short resolution summary (root cause, evidence, "
              "actions taken, verification result) and then the Close Code.")
    return system, user


# ----------------------------------------------------------------------------------------------- live tools
class LiveTools:
    """Answers the recipe's 17 tools from the live network.

    How a tool call gets here: recipe_tools() loads the 17 schemas from the recipe's prompt_incident.yaml,
    run_noc_session() sends them to Nemotron, and every tool call the model makes goes to call(name, args), which
    dispatches to the coroutine `t_<name>` below. demo_server.py creates one LiveTools with the alarm monitor, the
    AgentRAN agent and the dashboard event bus. No tool answer is generated by an LLM; only apply_configuration
    triggers LLM reasoning, and that is the AgentRAN agent's, not the NOC agent's.

    The tools fall into four groups (each method's docstring starts with its group):

      [live+agent] live data and the reasoning of another agent (1)
          apply_configuration      hand-over to AgentRAN: intent + request + evidence + findings -> agent.evaluate()
                                   (Nemotron decides the blocklist, guardrails, MCP -> gNB), before/after KPIs
      [live] answered from live data by plain code (5)
          query_alarm              AlarmMonitor active alarms: problem code, probable causes, rule evidence
          query_performance        catalogue correlation, role "impact" (+ "confirm" for interference questions)
          verify_recovery          new shim snapshot vs healthy baseline, blocklist, alarm state, verdict
          inspect_logs             last [W]/[E] lines of the real gnb.log
          create_trouble_ticket    real side effect: state/tickets.jsonl + dashboard event
      [mixed] fixed text plus live counters (3)
          query_rf_status          fixed RF-chain health + roles confirm/localise/mitigation (the PRB localisation)
          query_resource_health    fixed neighbour/interface text + live scheduler health + role "rule_out"
          run_diagnostics          fixed configuration audit + live UL blocklist read back from the gNB
      [fixed] hardcoded answers, there so the agent can rule causes out as the SOP asks (8)
          query_external_factors   no maintenance / weather / outages (points towards an external interferer)
          query_topology           single cell, no neighbours on the carrier
          query_power_system       mains OK
          query_container_status   5GC containers healthy (not actually checked)
          verify_signaling_path    N2/SCTP up
          test_connectivity        backhaul reachable
          orchestrate_workload     not applicable (bare-metal gNB)
          execute_remote_action    always denied: the only write path is apply_configuration -> AgentRAN

    Live sources: the E2-like shim (/kpm/snapshot, /health, /control/blocklist), catalogue.correlate() (counters
    mapped to the alarm type by role, compared with the 35 s before the onset) and the AlarmMonitor (alarms,
    baseline). Note that the fixed answers are always "healthy": they can rule causes out but never point the
    agent elsewhere, and query_external_factors / query_topology steer the conclusion towards an external
    interferer.
    """

    def __init__(self, monitor, agentran_agent, emit):
        self.monitor = monitor
        self.agent = agentran_agent
        self.emit = emit
        self.http = httpx.AsyncClient(timeout=20)
        self.tickets = []
        # Every tool call of the current NOC session, in order: {"tool", "arguments", "result"}. Reset by
        # run_noc_session; apply_configuration hands it to AgentRAN as the NOC's findings.
        self.steps = []

    async def _snap(self, window=10):
        """KPM snapshot from the shim (same 12 dB IoT threshold as the alarm monitor)."""
        r = await self.http.get(f"{SHIM}/kpm/snapshot", params={"window": window, "threshold_db": 12})
        return r.json()

    async def _blocklist(self):
        """Current UL/DL blocklist read back from the gNB ({} if the gNB is unreachable)."""
        try:
            return (await self.http.get(f"{SHIM}/control/blocklist")).json()
        except Exception:  # noqa: BLE001
            return {}

    def _alarm_type(self):
        """(type, onset time) of the incident's alarm; RAN-003 if it has already cleared, so tools still work."""
        a = self.monitor.alarm
        return (a or {}).get("type") or "RAN-003", (a or {}).get("onset_t")

    async def _corr(self, roles, window=10):
        """Catalogue correlation for the active alarm type; returns (structured result, text for the given roles).
        This is how each tool decides which counters to show, instead of a hand-picked list."""
        t, onset = self._alarm_type()
        res = await catalogue.correlate(t, onset, window, self.http)
        return res, catalogue.correlation_txt(res, roles)

    @staticmethod
    def _ue(snap):
        """First (only) UE of a snapshot."""
        ues = list((snap.get("ues") or {}).values())
        return ues[0] if ues else {}

    def _kpi_table(self, snap):
        """UE KPIs next to their healthy-baseline values, as text for verify_recovery."""
        ue, base = self._ue(snap), self.monitor.baseline_kpis or {}
        rows = [("UL SINR (dB)", "ul_sinr_db"), ("UL BLER (%)", "ul_bler_pct"), ("UL MCS", "ul_mcs"),
                ("UL throughput (Mbps)", "ul_brate_mbps"), ("UL buffer (bytes)", "ul_bsr_bytes"),
                ("DL CQI", "dl_cqi"), ("DL throughput (Mbps)", "dl_brate_mbps"), ("DL BLER (%)", "dl_bler_pct")]
        out = [f"{label}: {ue.get(k)} (baseline {base.get(k, 'n/a')})" for label, k in rows]
        return f"Connected UEs: {len(snap.get('ues') or {})}\n" + "\n".join(out)

    async def call(self, name: str, args: dict) -> str:
        """Dispatch a tool call from the LLM to t_<name>: the connector between the model and this code.

        vLLM never executes anything: its tool-call parser (qwen3_coder) only turns the model's
        <tool_call><function=NAME>... text into {"name", "arguments"} in the HTTP response, and run_noc_session
        hands that name here. The only link between the recipe's tool schema (what the model sees) and the
        Python method (what runs) is this naming convention: tool "query_alarm" -> self.t_query_alarm. Agent
        frameworks keep a {name: function} registry for the same job. A name with no t_ method answers
        "Unknown tool". Unexpected arguments are tolerated (the model sometimes invents argument names), so a
        sloppy call still gets an answer instead of a crash. Every call is logged in self.steps (findings)."""
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return f"Unknown tool {name}."
        try:
            result = await fn(**{k: v for k, v in args.items() if not k.startswith("_")})
        except TypeError:
            result = await fn()
        self.steps.append({"tool": name, "arguments": args, "result": result})
        return result

    def capabilities(self) -> dict:
        """Discover what the RAN controller can do (its published descriptor), instead of hardcoding it here.
        AgentRAN runs in the same process, so this is a direct call; demo_server also serves it at
        /api/agentran/capabilities."""
        return self.agent.capabilities()

    def _findings(self, max_chars=1500):
        """The NOC's investigation so far, for the hand-over: every tool call before this apply_configuration
        (SOP order as the agent actually followed it), answers with PRB positions withheld and each capped at
        max_chars. Earlier apply_configuration attempts are left out (rejected types, previous hand-overs)."""
        return [{"step": i + 1, "tool": s["tool"],
                 "arguments": {k: withhold_prb_positions(str(v)) for k, v in (s["arguments"] or {}).items()},
                 "result": withhold_prb_positions(s["result"])[:max_chars]}
                for i, s in enumerate(x for x in self.steps if x["tool"] != "apply_configuration")]

    # --- tools -------------------------------------------------------------------------------------------
    async def t_query_alarm(self, site_or_element_id: str = "", **_):
        """[live] Active alarms with severity, problem code, probable causes and the detection-rule evidence.
        Usually the first call: it tells the agent what was classified and why."""
        alarms = self.monitor.active_alarms()
        if not alarms:
            return f"No active alarms on {site_or_element_id or SITE}."
        lines = []
        for a in alarms:
            age = int(time.time() - a["raised_at"])
            lines.append(f"{a['id']} {a['name']} | Severity: {a['severity']} | Element: {CELL} | Active "
                         f"{age // 60} min {age % 60} s | {a['text']}\n"
                         f"  Problem code: {a.get('problem_code')} | Probable causes: "
                         f"{'; '.join(a.get('probable_causes') or [])}\n"
                         f"  Detection rule matched on: {'; '.join(a.get('evidence') or [])}")
        return "\n".join(lines)

    async def t_query_resource_health(self, element_id: str = "", **_):
        """[mixed] gNB / cell health plus the "rule out" counters (DL quality, PHR, TA, scheduler health),
        so the agent can exclude hardware, coverage and scheduler causes."""
        snap = await self._snap(5)
        h = (await self.http.get(f"{SHIM}/health")).json()
        cell = snap.get("cell") or {}
        return (f"{GNB}: process up, F1/E1 established, N2 to AMF up, metrics age {h.get('seconds_since_metrics')} s.\n"
                f"{CELL}: state ACTIVE ({CELL_DESC}). Connected UEs: {len(snap.get('ues') or {})}.\n"
                f"Scheduler latency avg {cell.get('average_latency')} us (max {cell.get('max_latency')} us), "
                f"failed UCI allocations {cell.get('nof_failed_uci_allocs')}, late UL HARQs {cell.get('late_ul_harqs')}.\n"
                "Neighbour cells: none configured on this carrier (single-cell site); no co-site cells on band n3.\n"
                + (await self._corr(("rule_out",)))[1])

    async def t_query_performance(self, metric_type: str = "", **_):
        """[live] The "impact" counters (SINR, MCS, BLER, throughput) vs before the onset; the "confirm"
        counters too when the agent asks about interference / noise / PRBs."""
        m = (metric_type or "").lower()
        roles = ("confirm", "impact") if any(k in m for k in ("interf", "noise", "rtwp", "iot", "rssi", "prb")) \
            else ("impact",)
        res, txt = await self._corr(roles)
        return (f"Counters for alarm type {res.get('alarm_type')} ({res.get('name')}), {res.get('window_s')} s "
                f"average, compared with the 35 s before the alarm onset:\n{txt}")

    async def t_query_topology(self, element_id: str = "", **_):
        """[fixed] Fixed topology answer: single cell, no neighbours on the carrier (rules out co-channel neighbours)."""
        return (f"{SITE} hosts {GNB} with one cell ({CELL}). Upstream: N2/N3 to the 5GC (10.63.1.2), status up. "
                "No neighbour relations configured; no other cells of this operator on the 1748.2 MHz UL carrier "
                "in the area. No common alarms on upstream devices.")

    async def t_query_rf_status(self, sector_or_antenna_id: str = "", **_):
        """[mixed] Key investigation tool: RF chain is healthy (fixed) plus the "confirm", "localise" and
        "mitigation" counters: interfered PRB ranges, IoT profile, temporal pattern, where the UE is scheduled,
        current blocklist. This is where the agent localises the interference to PRBs."""
        res, txt = await self._corr(("confirm", "localise", "mitigation"))
        return (f"Sector {SECTOR} ({CELL}): antenna/feeder OK, VSWR 1.1:1, PA output nominal, RX path gain nominal, "
                "no RF hardware alarms.\n"
                f"Counters selected for alarm type {res.get('alarm_type')} ({res.get('name')}), "
                f"{res.get('window_s')} s average (IoT = rise of N+I over the clean per-PRB baseline; "
                f"PRB profiles as range:value):\n{txt}")

    async def t_query_external_factors(self, site_or_area: str = "", **_):
        """[fixed] Fixed answer: no maintenance, weather or outages (points towards an external interferer)."""
        return (f"{site_or_area or SITE}: no planned maintenance or change windows, no weather alerts, no utility "
                "outages, no fiber cuts reported. No spectrum-management notifications for the area. No field "
                "interference hunting performed yet.")

    async def t_apply_configuration(self, element_id: str = "", config_type: str = "", parameters: str = "", **_):
        """[live+agent] The hand-over from the NOC agent to AgentRAN (the key integration point of the demo).

        Dispatch is on `config_type`, which the schema restricts to the actions the controller publishes
        (self.capabilities()). vLLM does not enforce the enum, so any other value is rejected here with the
        controller's capability list and "Nothing was applied"; the model can then take another SOP branch.

        ul_prb_blanking: set an intent for the AgentRAN agent, attach the NOC's own evidence (interfered ranges,
        temporal pattern, UE share on them, verdict), run AgentRAN's evaluate() synchronously, switch AgentRAN to
        closed loop (so it releases PRBs later), and report back exactly what was executed and the before/after
        KPIs.

        Who decides the PRBs: the NOC decides *that* UL PRB blanking is the mitigation and *why*; AgentRAN decides
        *which* PRBs. AgentRAN has the fresher per-PRB view (its own snapshot at decision time), the guardrails
        (max blocked fraction, contiguity for PUSCH), and it owns the closed loop that later shrinks or releases
        the blocklist, so a range fixed by the NOC would go stale. The NOC's ranges still arrive as evidence.

        The message NOC -> AgentRAN has four parts, all placed in AgentRAN's decision prompt
        (interference_agent._prompt), all with PRB positions withheld (withhold_prb_positions):
          1. intent   (SharedState, fixed text): "Mitigate the uplink interference reported by the NOC: keep PUSCH
                       off interfered PRBs while maximising usable uplink capacity, and release PRBs once the
                       interference is gone."
          2. request  (the NOC LLM's own words): "NOC request on <element_id>: <config_type>. <parameters>",
                       e.g. "NOC request on gNB-OCUDU-01/Cell-1: ul_prb_blanking. Constant narrowband UL
                       interference on PRBs <withheld>, no neighbour or external cause found"
          3. evidence (computed here, not by the LLM, from catalogue.correlate):
                       {alarm, alarm_type, temporal_pattern, ue_on_interfered_pct, verdict}
          4. findings (the NOC's investigation, so it is not wasted): every tool call of this session before the
                       hand-over, in order, with its arguments and answer, e.g. RF chain healthy, no neighbours,
                       no external factors, impact counters, alarm evidence (see _findings).
        AgentRAN uses these for the *why* (root cause, ruled-out causes, persistence, impact) and localises the
        interference itself from its live counters, so it decides which PRBs to blank (or keeps the
        configuration). The tool result returned to the NOC is the executed blocklist, AgentRAN's reasoning, the
        guardrail notes and the KPIs 8 s after the change."""
        ctype = (config_type or "").strip().lower().replace("-", "_").replace(" ", "_")
        caps = self.capabilities()
        if ctype not in {a["config_type"] for a in caps["actions"]}:
            return (f"Configuration type '{config_type}' is not supported on {CELL}: the RAN controller "
                    f"({caps['controller']}) cannot execute it. Nothing was applied. "
                    f"Supported config types: {capability_text(caps)}")
        if ctype == "ul_prb_blanking":
            # PRB positions are withheld from everything below: AgentRAN localises from its own counters.
            req = withhold_prb_positions(
                f"NOC request on {element_id or CELL}: {ctype}. {parameters}".strip())
            findings = self._findings()
            self.agent.state.set_intent(self.agent.agent_type, (
                "Mitigate the uplink interference reported by the NOC: keep PUSCH off interfered PRBs while "
                "maximising usable uplink capacity, and release PRBs once the interference is gone."))
            res, _ = await self._corr(("confirm", "localise"))
            loc = res.get("roles", {}).get("localise", {}) | res.get("roles", {}).get("confirm", {})
            ev = {"alarm": (self.monitor.alarm or {}).get("id"), "alarm_type": res.get("alarm_type"),
                  "temporal_pattern": withhold_prb_positions(str(loc.get("interference_temporal", {}).get("value"))),
                  "ue_on_interfered_pct": loc.get("ue_on_interfered_prbs", {}).get("value"),
                  "verdict": res.get("verdict")}
            self.emit("noc_handover", {"element_id": element_id, "config_type": ctype, "parameters": parameters,
                                       "request": req, "evidence": ev, "findings": findings})
            rec = await self.agent.evaluate(trigger="noc", request=req, evidence=ev, findings=findings)
            # Keep watching in closed loop so PRBs are released when the interference disappears.
            self.agent.state.set_status(self.agent.agent_type, "running")
            self.emit("agent_mode", {"closed_loop": True, "source": "noc"})
            out = rec.get("outcome", {}).get("summary", "no KPI change measured yet")
            if not rec.get("changed"):
                return (f"AgentRAN RAN controller evaluated the request and kept the current configuration "
                        f"(UL PRB blocklist {rec['applied_ranges']}). Reason: {rec['decision'].get('reasoning')}")
            return (f"Configuration applied on {CELL} by the AgentRAN RAN controller (PRB interference agent). "
                    f"Executed change: UL PRB blocklist set to {rec['applied_ranges']} ([start, stop) PRBs excluded "
                    f"from PUSCH scheduling). Only UL PRB blanking is executed by this controller; any other "
                    f"settings mentioned in the request (power control, MCS, gain, ...) were NOT applied. "
                    f"Controller reasoning: {rec['decision'].get('reasoning')} "
                    f"Guardrails: {rec.get('guardrail_notes') or 'passed'}. "
                    f"KPIs {int(8)} s after the change: {out}. Closed-loop supervision enabled.")
        return f"Configuration type '{ctype}' is published but has no executor on {CELL}. Nothing was applied."

    async def t_verify_recovery(self, element_id: str = "", **_):
        """[live] Re-measure after mitigation: SERVICE RESTORED if UL BLER < 10 % and SINR is within 4 dB of the
        healthy baseline; also shows remaining interfered PRBs, the blocklist and the alarm state."""
        await asyncio.sleep(3)
        snap = await self._snap(8)
        ue, base = self._ue(snap), self.monitor.baseline_kpis or {}
        prb = snap.get("prb_interference") or {}
        blk = await self._blocklist()
        ok = (ue.get("ul_bler_pct") is not None and ue["ul_bler_pct"] < 10 and base.get("ul_sinr_db") is not None
              and ue.get("ul_sinr_db") is not None and ue["ul_sinr_db"] > base["ul_sinr_db"] - 4)
        verdict = "SERVICE RESTORED" if ok else "NOT RECOVERED"
        return (f"{verdict} on {CELL}.\n{self._kpi_table(snap)}\n"
                f"UL interference: PRB ranges with IoT > 12 dB {prb.get('elevated_prb_ranges')}, current UL PRB "
                f"blocklist {blk.get('ul', [])}. Alarm state: "
                f"{[a['id'] + ' ' + a['severity'] for a in self.monitor.active_alarms()] or 'cleared'}.\n"
                f"Counter correlation: {(await self._corr(('impact',)))[0].get('verdict')}")

    async def t_create_trouble_ticket(self, priority: str = "", team: str = "", issue_details: str = "", **_):
        """[live] Record a ticket (dashboard event + state/tickets.jsonl), e.g. for field interference hunting."""
        tid = f"TT-{int(time.time()) % 100000:05d}"
        t = {"id": tid, "priority": priority, "team": team, "issue_details": issue_details, "t": time.time()}
        self.tickets.append(t)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "tickets.jsonl", "a") as f:
            f.write(json.dumps(t) + "\n")
        self.emit("ticket", t)
        return f"Ticket {tid} created with priority {priority} and routed to {team}."

    async def t_run_diagnostics(self, diagnostic_type: str = "", **_):
        """[mixed] Configuration audit answer including the live UL blocklist."""
        blk = await self._blocklist()
        return (f"Diagnostics '{diagnostic_type}' on {GNB}: configuration audit OK (cell {CELL_DESC}; PUSCH MCS table "
                f"qam64; UL target SINR 10 dB; UL PRB blocklist {blk.get('ul', [])}). Resource usage nominal.")

    async def t_inspect_logs(self, log_type: str = "", **_):
        """[live] Last gNB warnings/errors from the real gnb.log."""
        path = Path(os.environ.get("DEMO_LOGS", Path.home() / "agentran_demo/logs")) / "gnb.log"
        try:
            lines = [ln for ln in path.read_text(errors="ignore").splitlines() if "[W]" in ln or "[E]" in ln]
        except OSError:
            lines = []
        tail = "\n".join(ln[:200] for ln in lines[-5:]) or "no warnings or errors"
        return f"{GNB} logs ({log_type}): {tail}"

    async def t_execute_remote_action(self, element_id: str = "", action: str = "", **_):
        """[fixed] Denied by policy: the only write path in this demo is apply_configuration -> AgentRAN."""
        return (f"Remote action '{action}' on {element_id} requires change approval and was not executed "
                "(policy: write actions other than configuration through the RAN controller are denied).")

    async def t_orchestrate_workload(self, action: str = "", type: str = "", **_):  # noqa: A002
        """[fixed] Not applicable in this lab (fixed answer)."""
        return "Orchestration not applicable: the gNB runs as a bare-metal process in this site."

    async def t_query_power_system(self, target: str = "", **_):
        """[fixed] Fixed healthy answer (rules out power problems)."""
        return f"Power system ({target}): mains OK, no alarms."

    async def t_query_container_status(self, type: str = "", **_):  # noqa: A002
        """[fixed] Fixed healthy 5GC answer (rules out core problems)."""
        return "5GC containers running and healthy (AMF, SMF, UPF, NRF, AUSF, UDM, UDR, PCF)."

    async def t_verify_signaling_path(self, interface: str = "", **_):
        """[fixed] Fixed healthy N2 answer (rules out signalling problems)."""
        return f"{interface or 'N2/SCTP'} path {GNB} <-> AMF: up, no retransmissions."

    async def t_test_connectivity(self, test_type: str = "", **_):
        """[fixed] Fixed healthy backhaul answer (rules out transport problems)."""
        return f"Connectivity test ({test_type}): N3/backhaul reachable, 0% loss."


# ----------------------------------------------------------------------------------------------- session
async def run_noc_session(alarm: dict, number: int, tools_impl: LiveTools, emit, max_turns=20, stop=None):
    """Work one incident end to end with the NOC reasoning agent (ReAct loop on the recipe prompt and tools).

    Each turn: LLM call with the 17 tool schemas -> if it called tools, run each through LiveTools and feed the
    results back; if it answered without tool calls, that is the final resolution and its Close Code is parsed.
    Tool calls written as text are recovered with the recipe's fallback parser.

    This loop is what connects the LLM to the tools: the model only *writes* a call (and stops generating), vLLM
    parses it into out["tool_calls"], and this code executes it via tools_impl.call(name, args) and appends the
    answer as a {"role": "tool"} message; the next request carries the whole conversation, so the model reads
    the answer and picks the next SOP step itself. The SOP's "Tools Used: x()" lines are prompt text that the
    model matches to the schemas by name; nothing here checks the step order (tool_choice="auto"). `stop`
    (asyncio.Event) lets the
    dashboard abort a run. Emits noc_start / noc_turn / noc_tool_call / noc_tool_result / noc_end for the UI and
    saves the full conversation to state/noc_runs/. Returns the incident record (close code, final text, transcript).
    """
    row = build_incident_row(alarm, number)
    tools_impl.steps = []  # findings handed to AgentRAN belong to this incident only
    system, user = build_prompt(row)
    caps = tools_impl.capabilities()  # discovered per incident, so the NOC's options follow the controller
    tools = recipe_tools(caps)
    emit("noc_start", {"incident": row, "sop_key": row["fault_category"], "system": system, "user": user,
                       "model": llm.MODEL, "recipe": str(RECIPE), "capabilities": caps})
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    transcript = []
    final, close_code = "", None
    for turn in range(1, max_turns + 1):
        if stop is not None and stop.is_set():
            break
        emit("noc_turn_start", {"turn": turn})
        t0 = time.time()
        out = await llm.chat(messages, tools=tools, temperature=0.6, max_tokens=8192)
        calls = out["tool_calls"] or [
            {"id": c["id"], "name": c["name"], "arguments": json.dumps(c["arguments"])}
            for c in core.fallback_tool_calls(out["content"])]
        emit("noc_turn", {"turn": turn, "reasoning": out["reasoning"], "content": out["content"],
                          "seconds": round(time.time() - t0, 1), "n_calls": len(calls)})
        amsg = {"role": "assistant", "content": out["content"]}
        if calls:
            amsg["tool_calls"] = [{"id": c["id"], "type": "function",
                                   "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                                  for c in calls]
        messages.append(amsg)
        entry = {"turn": turn, "reasoning": out["reasoning"], "content": out["content"], "calls": []}
        if not calls:
            final = out["content"]
            close_code = core.extract_close_code(final) or _close_code_fallback(final)
            transcript.append(entry)
            break
        for c in calls:
            args = core.parse_args_json(c["arguments"])
            emit("noc_tool_call", {"turn": turn, "name": c["name"], "arguments": args})
            result = await tools_impl.call(c["name"], args)
            emit("noc_tool_result", {"turn": turn, "name": c["name"], "result": result})
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            entry["calls"].append({"name": c["name"], "arguments": args, "result": result})
        transcript.append(entry)
    record = {"incident": row, "close_code": close_code, "final": final, "transcript": transcript,
              "finished_at": time.time()}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "noc_runs").mkdir(exist_ok=True)
    with open(STATE_DIR / "noc_runs" / f"{row['incident_identifier']}_{time.strftime('%Y%m%d-%H%M%S')}.json", "w") as f:
        json.dump({**record, "messages": messages}, f, indent=1, default=str)
    emit("noc_end", {"incident": row["incident_identifier"], "close_code": close_code, "final": final})
    return record


def _close_code_fallback(text):
    """The recipe's parser expects 'Close Code:** X'; also accept '**Close Code**: X' and similar markdown."""
    m = re.search(r"Close Code\W{0,6}([A-Z]{2,4}-\d{3}(?::[^\n*]*)?)", text or "", flags=re.IGNORECASE)
    return m.group(1).strip() if m else None


def strip_code(text):  # helper for UI
    """Collapse whitespace for one-line display."""
    return re.sub(r"\s+", " ", text or "").strip()
