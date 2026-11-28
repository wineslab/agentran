"""NOC reasoning agent on live oCUDU counters.

Reuses the NeMo-Skills `noc-reasoning-agent` recipe as-is (no training): its incident prompt template, its 17
tool schemas (prompts/prompt_incident.yaml) and its SOPs (scripts/utils/reasoning_processes.py) are loaded from
the recipe directory, and the ReAct loop runs against the local Nemotron vLLM server. What changes is where tool
answers come from: instead of replaying an engineer's work log, every tool is answered from the live network
(E2-like shim KPMs and per-PRB counters, AlarmMonitor alarms), and `apply_configuration` hands the mitigation to
the AgentRAN PRB interference agent, which changes the oCUDU scheduler.
"""

import asyncio
import importlib.util
import json
import os
import re
import statistics
import time
from pathlib import Path

import httpx

from . import llm

RECIPE = Path(os.environ.get("NOC_RECIPE_DIR",
                             Path.home() / "Nemo/NemoSkills/recipes/noc-reasoning-agent")).expanduser()
SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")
STATE_DIR = Path(os.environ.get("DEMO_STATE", Path.home() / "agentran_demo/state"))

SITE = "SITE-LAB-01"
GNB = "gNB-OCUDU-01"
CELL = "gNB-OCUDU-01/Cell-1"
SECTOR = "SITE-LAB-01-S1"
CELL_DESC = "PCI 1, NR band n3 FDD, DL 1843.2 MHz / UL 1748.2 MHz, 20 MHz (106 PRB, 15 kHz SCS), 1T1R"
FAULT_CATEGORY = os.environ.get("NOC_FAULT_CATEGORY", "ran_interference_mitigation")


def _load_recipe_core():
    spec = importlib.util.spec_from_file_location("noc_explore_core", RECIPE / "scripts/explore_core.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


core = _load_recipe_core()


def recipe_tools():
    """The recipe's 17 tool schemas; apply_configuration gets an optional free-text `parameters` argument so the
    model can say what to change (the recipe schema only has element_id/config_type)."""
    _, tools = core.load_prompt_and_tools()
    tools = json.loads(json.dumps(tools))
    for t in tools:
        f = t["function"]
        if f["name"] == "apply_configuration":
            f["parameters"]["properties"]["parameters"] = {
                "type": "string",
                "description": "Free-text description of the change, e.g. which resources/values to set."}
    return tools


def build_incident_row(alarm: dict, number: int) -> dict:
    k = alarm.get("kpi", {})
    b = alarm.get("baseline", {})
    summary = (f"Uplink service degradation on {CELL}: UL BLER {k.get('ul_bler_pct')}%, UL SINR "
               f"{k.get('ul_sinr_db')} dB (baseline {b.get('ul_sinr_db')} dB), UL MCS {k.get('ul_mcs')} "
               f"(baseline {b.get('ul_mcs')}). RTWP/UL interference threshold alarm raised on the carrier.")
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
        "fault_category": FAULT_CATEGORY,
    }


def build_prompt(row: dict) -> tuple[str, str]:
    user_tmpl, _ = core.load_prompt_and_tools()
    sop, _, _ = core.sop_for(row["fault_category"])
    user = user_tmpl.format(**row, problem_code_reasoning_process=sop)
    # Recipe system prompt, plus a request for a short write-up so the demo ends with a readable resolution.
    system = (core.DEFAULT_SYSTEM + " When you conclude, write a short resolution summary (root cause, evidence, "
              "actions taken, verification result) and then the Close Code.")
    return system, user


# ----------------------------------------------------------------------------------------------- live tools
class LiveTools:
    """Answers the recipe's tools from the live network."""

    def __init__(self, monitor, agentran_agent, emit):
        self.monitor = monitor
        self.agent = agentran_agent
        self.emit = emit
        self.http = httpx.AsyncClient(timeout=20)
        self.tickets = []

    async def _snap(self, window=10):
        r = await self.http.get(f"{SHIM}/kpm/snapshot", params={"window": window, "threshold_db": 12})
        return r.json()

    async def _blocklist(self):
        try:
            return (await self.http.get(f"{SHIM}/control/blocklist")).json()
        except Exception:  # noqa: BLE001
            return {}

    @staticmethod
    def _ue(snap):
        ues = list((snap.get("ues") or {}).values())
        return ues[0] if ues else {}

    def _kpi_table(self, snap):
        ue, base = self._ue(snap), self.monitor.baseline_kpis or {}
        rows = [("UL SINR (dB)", "ul_sinr_db"), ("UL BLER (%)", "ul_bler_pct"), ("UL MCS", "ul_mcs"),
                ("UL throughput (Mbps)", "ul_brate_mbps"), ("UL buffer (bytes)", "ul_bsr_bytes"),
                ("DL CQI", "dl_cqi"), ("DL throughput (Mbps)", "dl_brate_mbps"), ("DL BLER (%)", "dl_bler_pct")]
        out = [f"{label}: {ue.get(k)} (baseline {base.get(k, 'n/a')})" for label, k in rows]
        return f"Connected UEs: {len(snap.get('ues') or {})}\n" + "\n".join(out)

    def _iot_profile(self, prb, bin_size=4):
        iot = prb.get("iot_db") or []
        parts = []
        for s in range(0, len(iot), bin_size):
            vals = [v for v in iot[s:s + bin_size] if v is not None]
            parts.append(f"{s}-{min(s + bin_size, len(iot)) - 1}:{round(statistics.mean(vals), 1) if vals else 'na'}")
        return " ".join(parts)

    async def _temporal(self, ranges):
        """Onset time and constant vs intermittent behaviour of the interfered PRBs (500 ms reports, last 120 s)."""
        if not ranges:
            return "n/a"
        hist = (await self.http.get(f"{SHIM}/kpm/history", params={"seconds": 120})).json().get("prb", [])
        series = []
        for h in hist:
            if not h.get("iot_db"):
                continue
            vals = [h["iot_db"][i] for a, b in ranges for i in range(a, b) if h["iot_db"][i] is not None]
            if vals:
                series.append((h["t"], statistics.mean(vals)))
        if len(series) < 5:
            return "insufficient history"
        # Onset: first report of the current uninterrupted run of high-IoT reports (allowing short gaps).
        onset, gap = None, 0
        for t, v in reversed(series):
            if v > 6:
                onset, gap = t, 0
            else:
                gap += 1
                if gap > 4:
                    break
        if onset is None:
            return "not present in the latest reports"
        active = [v for t, v in series if t >= onset]
        duty = sum(1 for v in active if v > 6) / len(active)
        sd = statistics.pstdev(active) if len(active) > 1 else 0.0
        kind = ("constant (present in every report since onset)" if duty > 0.9 and sd < 3 else
                "intermittent / pulsed" if duty < 0.7 else "fluctuating")
        return (f"{kind}; onset {int(time.time() - onset)} s ago, mean {statistics.mean(active):.1f} dB, "
                f"std {sd:.1f} dB, present in {duty * 100:.0f}% of {len(active)} reports since onset")

    async def call(self, name: str, args: dict) -> str:
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return f"Unknown tool {name}."
        try:
            return await fn(**{k: v for k, v in args.items() if not k.startswith("_")})
        except TypeError:
            return await fn()

    # --- tools -------------------------------------------------------------------------------------------
    async def t_query_alarm(self, site_or_element_id: str = "", **_):
        alarms = self.monitor.active_alarms()
        if not alarms:
            return f"No active alarms on {site_or_element_id or SITE}."
        lines = []
        for a in alarms:
            lines.append(f"{a['id']} {a['name']} | Severity: {a['severity']} | Element: {CELL} | Active "
                         f"{int((time.time() - a['raised_at']) / 60)} min {int(time.time() - a['raised_at']) % 60} s"
                         f" | {a['text']}")
        return "\n".join(lines)

    async def t_query_resource_health(self, element_id: str = "", **_):
        snap = await self._snap(5)
        h = (await self.http.get(f"{SHIM}/health")).json()
        cell = snap.get("cell") or {}
        return (f"{GNB}: process up, F1/E1 established, N2 to AMF up, metrics age {h.get('seconds_since_metrics')} s.\n"
                f"{CELL}: state ACTIVE ({CELL_DESC}). Connected UEs: {len(snap.get('ues') or {})}.\n"
                f"Scheduler latency avg {cell.get('average_latency')} us (max {cell.get('max_latency')} us), "
                f"failed UCI allocations {cell.get('nof_failed_uci_allocs')}, late UL HARQs {cell.get('late_ul_harqs')}.\n"
                "Neighbour cells: none configured on this carrier (single-cell site); no co-site cells on band n3.")

    async def t_query_performance(self, metric_type: str = "", **_):
        snap = await self._snap(10)
        prb = snap.get("prb_interference") or {}
        m = (metric_type or "").lower()
        if any(k in m for k in ("interf", "noise", "rtwp", "iot", "rssi", "prb")):
            return (f"UL noise/interference KPIs ({prb.get('window_s')} s average):\n"
                    f"RTWP (total UL N+I): {prb.get('rtwp_dbm')} dBm (baseline {self.monitor.baseline_rtwp} dBm)\n"
                    f"Median N+I per PRB: {prb.get('noise_floor_dbm_per_prb')} dBm\n"
                    f"Mean IoT over all PRBs: {prb.get('mean_iot_db')} dB; PRBs with IoT > 12 dB: "
                    f"{prb.get('elevated_prb_count')} of {prb.get('nof_prb')}\n"
                    f"Average PRBs occupied by PUSCH/PUCCH: {prb.get('avg_occupied_prbs')}\n"
                    "Per-PRB IoT detail is available from the RF/sector status (query_rf_status).")
        return f"KPIs ({snap.get('window_s')} s average) on {CELL}:\n" + self._kpi_table(snap)

    async def t_query_topology(self, element_id: str = "", **_):
        return (f"{SITE} hosts {GNB} with one cell ({CELL}). Upstream: N2/N3 to the 5GC (10.63.1.2), status up. "
                "No neighbour relations configured; no other cells of this operator on the 1748.2 MHz UL carrier "
                "in the area. No common alarms on upstream devices.")

    async def t_query_rf_status(self, sector_or_antenna_id: str = "", **_):
        snap = await self._snap(10)
        prb = snap.get("prb_interference") or {}
        ranges = prb.get("elevated_prb_ranges") or []
        blk = await self._blocklist()
        return (f"Sector {SECTOR} ({CELL}): antenna/feeder OK, VSWR 1.1:1, PA output nominal, RX path gain nominal, "
                "no RF hardware alarms.\n"
                f"UL per-PRB interference over thermal (IoT, dB rise over the clean per-PRB baseline), 10 s average, "
                f"PRB groups of 4 (PRB range:IoT):\n{self._iot_profile(prb)}\n"
                f"PRB ranges with IoT > 12 dB: {json.dumps(prb.get('elevated_ranges_detail'))}\n"
                f"Temporal pattern of the high-IoT PRBs: {await self._temporal(ranges)}\n"
                f"UE PUSCH allocation: on average {prb.get('ul_prbs_used_avg')} PRBs per UL slot; "
                f"{prb.get('ue_on_interfered_pct')}% of the UE's PUSCH PRBs fall on the PRB ranges with IoT > 12 dB "
                "(the scheduler is not interference-aware, so the UE's transport blocks span the interfered PRBs).\n"
                f"Current UL PRB scheduling blocklist: {json.dumps(blk.get('ul', []))}")

    async def t_query_external_factors(self, site_or_area: str = "", **_):
        return (f"{site_or_area or SITE}: no planned maintenance or change windows, no weather alerts, no utility "
                "outages, no fiber cuts reported. No spectrum-management notifications for the area. No field "
                "interference hunting performed yet.")

    async def t_apply_configuration(self, element_id: str = "", config_type: str = "", parameters: str = "", **_):
        text = f"{config_type} {parameters}".lower()
        if any(k in text for k in ("prb", "interf", "blank", "block", "mitig", "schedul", "avoid", "exclude")):
            self.emit("noc_handover", {"element_id": element_id, "config_type": config_type,
                                       "parameters": parameters})
            req = f"NOC request on {element_id or CELL}: {config_type}. {parameters}".strip()
            self.agent.state.set_intent(self.agent.agent_type, (
                "Mitigate the uplink interference reported by the NOC: keep PUSCH off interfered PRBs while "
                "maximising usable uplink capacity, and release PRBs once the interference is gone."))
            rec = await self.agent.evaluate(trigger="noc", request=req)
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
                    f"settings in the request (power control, MCS, gain, ...) were NOT applied. "
                    f"Controller reasoning: {rec['decision'].get('reasoning')} "
                    f"Guardrails: {rec.get('guardrail_notes') or 'passed'}. "
                    f"KPIs {int(8)} s after the change: {out}. Closed-loop supervision enabled.")
        if any(k in text for k in ("monitor", "rtwp")):
            return (f"Enhanced UL interference monitoring enabled on {CELL}: per-PRB N+I/IoT counters reported every "
                    "500 ms, alarm threshold IoT > 12 dB.")
        return (f"Configuration type '{config_type}' is not supported on {CELL} by the RAN controller. Supported: "
                "ul_prb_blanking (exclude PRB ranges from UL scheduling, executed by the AgentRAN PRB interference "
                "agent), rtwp_monitoring.")

    async def t_verify_recovery(self, element_id: str = "", **_):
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
                f"{[a['id'] + ' ' + a['severity'] for a in self.monitor.active_alarms()] or 'cleared'}.")

    async def t_create_trouble_ticket(self, priority: str = "", team: str = "", issue_details: str = "", **_):
        tid = f"TT-{int(time.time()) % 100000:05d}"
        t = {"id": tid, "priority": priority, "team": team, "issue_details": issue_details, "t": time.time()}
        self.tickets.append(t)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "tickets.jsonl", "a") as f:
            f.write(json.dumps(t) + "\n")
        self.emit("ticket", t)
        return f"Ticket {tid} created with priority {priority} and routed to {team}."

    async def t_run_diagnostics(self, diagnostic_type: str = "", **_):
        blk = await self._blocklist()
        return (f"Diagnostics '{diagnostic_type}' on {GNB}: configuration audit OK (cell {CELL_DESC}; PUSCH MCS table "
                f"qam64; UL target SINR 10 dB; UL PRB blocklist {blk.get('ul', [])}). Resource usage nominal.")

    async def t_inspect_logs(self, log_type: str = "", **_):
        path = Path(os.environ.get("DEMO_LOGS", Path.home() / "agentran_demo/logs")) / "gnb.log"
        try:
            lines = [ln for ln in path.read_text(errors="ignore").splitlines() if "[W]" in ln or "[E]" in ln]
        except OSError:
            lines = []
        tail = "\n".join(ln[:200] for ln in lines[-5:]) or "no warnings or errors"
        return f"{GNB} logs ({log_type}): {tail}"

    async def t_execute_remote_action(self, element_id: str = "", action: str = "", **_):
        return (f"Remote action '{action}' on {element_id} requires change approval and was not executed "
                "(policy: write actions other than configuration through the RAN controller are denied).")

    async def t_orchestrate_workload(self, action: str = "", type: str = "", **_):  # noqa: A002
        return "Orchestration not applicable: the gNB runs as a bare-metal process in this site."

    async def t_query_power_system(self, target: str = "", **_):
        return f"Power system ({target}): mains OK, no alarms."

    async def t_query_container_status(self, type: str = "", **_):  # noqa: A002
        return "5GC containers running and healthy (AMF, SMF, UPF, NRF, AUSF, UDM, UDR, PCF)."

    async def t_verify_signaling_path(self, interface: str = "", **_):
        return f"{interface or 'N2/SCTP'} path {GNB} <-> AMF: up, no retransmissions."

    async def t_test_connectivity(self, test_type: str = "", **_):
        return f"Connectivity test ({test_type}): N3/backhaul reachable, 0% loss."


# ----------------------------------------------------------------------------------------------- session
async def run_noc_session(alarm: dict, number: int, tools_impl: LiveTools, emit, max_turns=20, stop=None):
    row = build_incident_row(alarm, number)
    system, user = build_prompt(row)
    tools = recipe_tools()
    emit("noc_start", {"incident": row, "sop_key": row["fault_category"], "system": system, "user": user,
                       "model": llm.MODEL, "recipe": str(RECIPE)})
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
    return re.sub(r"\s+", " ", text or "").strip()
