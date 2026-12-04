#!/usr/bin/env python3
"""AgentRAN x oCUDU x NOC-reasoning demo server.

Runs, in one asyncio process:
  * the AgentRAN PRB interference agent (BaseAgent/SharedState, MCP tools -> oCUDU),
  * the alarm monitor (RTWP / UL interference threshold alarm),
  * the NOC reasoning agent sessions (recipe prompt + SOP + tools, live tool answers, Nemotron on vLLM),
  * the dashboard (http://127.0.0.1:7870) with a server-sent event stream.

Start the RAN (scripts/ran.sh start) and the E2 shim first; scripts/demo.sh starts everything.

Role in the demo
----------------
The orchestrator: it wires the pieces into one storyline and is what the presenter (dashboard) or the unattended
scenario script drives.

    interferer on  ->  shim KPMs  ->  AlarmMonitor raises alarm  ->  start_noc() (auto or button)
        ->  NOC agent (noc_live) investigates  ->  apply_configuration  ->  AgentRAN agent blanks PRBs
        ->  verify  ->  AgentRAN closed loop releases PRBs when the interferer goes away

All components publish what they do on one in-process event Bus; the dashboard receives it as SSE
(/api/events) and polls /api/state for the live numbers. The /api/* POST endpoints are the presenter's
controls (jammer, NOC run/stop/auto, closed loop, reset, baseline).
"""

import argparse
import asyncio
import contextlib
import json
import os
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[1]))  # agentran repo root (agents/, shared/)

from shared.state import SharedState  # noqa: E402

from agentran_ocudu import alarm_monitor, interference_agent, llm, noc_live  # noqa: E402
from agentran_ocudu.alarm_monitor import AlarmMonitor  # noqa: E402
from agentran_ocudu.interference_agent import DEFAULT_INTENT, PRBInterferenceAgent  # noqa: E402
from agentran_ocudu.noc_live import LiveTools, run_noc_session  # noqa: E402

SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")          # e2/ocudu_e2_shim.py
INTERFERER = os.environ.get("INTERFERER_URL", "http://127.0.0.1:8190")


# ----------------------------------------------------------------------------------------------- event bus
class Bus:
    """In-process publish/subscribe for demo events (alarms, NOC turns and tool calls, AgentRAN decisions, ...).

    Keeps the last 3000 events so a dashboard opened mid-run can replay the whole story. Each SSE client has its
    own queue; a slow client is skipped rather than blocking the agents.
    """

    def __init__(self):
        self.subs: set[asyncio.Queue] = set()
        self.log = []

    def emit(self, typ, data=None):
        """Publish one event {type, t, data}; passed as `emit` to the monitor, both agents and the NOC tools."""
        ev = {"type": typ, "t": time.time(), "data": data or {}}
        self.log.append(ev)
        self.log = self.log[-3000:]
        for q in list(self.subs):
            if q.qsize() < 1000:
                q.put_nowait(ev)


# Process-wide singletons: one event bus, AgentRAN's SharedState, the AgentRAN agent and the NOC session slot.
bus = Bus()
shared = SharedState()
shared.set_intent("prb_interference", DEFAULT_INTENT)
shared.set_status("prb_interference", "paused")  # closed loop off until enabled (UI or NOC hand-over)
agent = PRBInterferenceAgent(shared, emit=bus.emit)
noc = {"running": False, "task": None, "stop": None, "count": 0, "last": None}


async def start_noc(alarm=None):
    """Open a NOC incident for `alarm` (default: the current top alarm) and work it in a background task.

    Called by AlarmMonitor when auto-NOC is on, or from the dashboard button. Only one NOC session runs at a time
    (returns False if one is already running). Without any alarm it still starts, from the latest KPIs, so the
    NOC agent can be shown on demand.
    """
    if noc["running"]:
        return False
    alarm = alarm or monitor.alarm or {
        "raised_at": time.time(), "kpi": monitor.last_status.get("kpi", {}), "baseline": monitor.baseline_kpis or {}}
    noc["count"] += 1
    noc["running"] = True
    noc["stop"] = asyncio.Event()
    tools = LiveTools(monitor, agent, bus.emit)

    async def runner():
        # the session's errors go to the dashboard instead of being lost in a background task
        try:
            noc["last"] = await run_noc_session(alarm, noc["count"], tools, bus.emit, stop=noc["stop"])
        except Exception as e:  # noqa: BLE001
            bus.emit("noc_error", {"error": repr(e)})
        finally:
            noc["running"] = False

    noc["task"] = asyncio.create_task(runner())
    return True


monitor = AlarmMonitor(bus.emit, on_alarm=start_noc)  # alarm -> incident: the trigger of the agent chain


@contextlib.asynccontextmanager
async def lifespan(_app):
    """Start the long-running parts with the web server: the alarm monitor's KPM subscription and the AgentRAN
    agent (MCP session + closed loop, initially paused)."""
    tasks = [asyncio.create_task(monitor.run()), asyncio.create_task(agent.start())]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="AgentRAN x oCUDU x NOC demo", lifespan=lifespan)
http = httpx.AsyncClient(timeout=15)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.get("/")
def index():
    """Dashboard single-page app (static/index.html; pages are hash routes)."""
    return FileResponse(HERE / "static/index.html")


@app.get("/api/events")
async def events(request: Request):
    """Server-sent event stream of the Bus: replays the event log, then streams live events (15 s keep-alive)."""
    q: asyncio.Queue = asyncio.Queue()
    bus.subs.add(q)

    async def gen():
        try:
            for ev in list(bus.log):
                yield f"data: {json.dumps(ev, default=str)}\n\n"
            while not await request.is_disconnected():
                try:
                    ev = await asyncio.wait_for(q.get(), 15)
                    yield f"data: {json.dumps(ev, default=str)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            bus.subs.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


async def _get(url, **params):
    """GET JSON from a backend; errors become {"error": ...} so one dead component does not break /api/state."""
    try:
        r = await http.get(url, params=params)
        return r.json()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


@app.get("/api/state")
async def state():
    """Everything the dashboard polls, in one call: shim snapshot + history + health, gNB blocklist, interferer
    settings, LLM readiness, alarms and the monitor's why/why-not status, NOC and AgentRAN agent state."""
    snap, hist, health, blk, itf = await asyncio.gather(
        _get(f"{SHIM}/kpm/snapshot", window=5, threshold_db=12), _get(f"{SHIM}/kpm/history", seconds=180),
        _get(f"{SHIM}/health"), _get(f"{SHIM}/control/blocklist"), _get(f"{INTERFERER}/status"))
    bfile = Path(os.environ.get("DEMO_STATE", Path.home() / "agentran_demo/state")) / "prb_baseline.json"
    return {
        "snapshot": snap, "history": hist, "shim": health, "blocklist": blk, "interferer": itf,
        "baseline_at": bfile.stat().st_mtime if bfile.exists() else None,
        "noc": {"running": noc["running"], "count": noc["count"]},
        "llm_ready": await llm.ready(), "model": llm.MODEL,
        "alarm": monitor.alarm, "alarms": monitor.active_alarms(), "alarm_status": monitor.last_status,
        "kpm_subscription": {"sub": monitor.subscription, "reports": monitor.reports, "last_report_t": monitor.last_report_t}, "baseline_kpis": monitor.baseline_kpis,
        "auto_noc": monitor.auto_noc, "noc_running": noc["running"],
        "agent": {"status": shared.get_status(agent.agent_type), "intent": shared.get_intent(agent.agent_type),
                  "ul_block": agent.current_ul_block, "busy": agent.lock.locked()},
    }


@app.post("/api/interferer")
async def set_interferer(body: dict):
    """Presenter control: switch / move the jammer on the UL channel emulator (the fault injection)."""
    r = await http.post(f"{INTERFERER}/interference", json=body)
    bus.emit("interferer", r.json().get("settings", {}).get("interference"))
    return r.json()


@app.post("/api/noc/run")
async def noc_run():
    """Presenter control: start a NOC incident now."""
    return {"started": await start_noc()}


@app.post("/api/noc/stop")
async def noc_stop():
    """Presenter control: ask the running NOC session to stop after its current turn."""
    if noc["stop"]:
        noc["stop"].set()
    return {"ok": True}


@app.post("/api/noc/auto")
async def noc_auto(body: dict):
    """Presenter control: let a raised alarm open a NOC incident automatically."""
    monitor.auto_noc = bool(body.get("enabled"))
    bus.emit("noc_auto", {"enabled": monitor.auto_noc})
    return {"auto_noc": monitor.auto_noc}


@app.post("/api/agent/mode")
async def agent_mode(body: dict):
    """Presenter control: AgentRAN closed loop on/off (SharedState status) and optionally a new intent."""
    shared.set_status(agent.agent_type, "running" if body.get("closed_loop") else "paused")
    if body.get("intent"):
        shared.set_intent(agent.agent_type, body["intent"])
    bus.emit("agent_mode", {"closed_loop": shared.get_status(agent.agent_type) == "running"})
    return {"status": shared.get_status(agent.agent_type)}


@app.post("/api/agent/evaluate")
async def agent_evaluate():
    """Presenter control: one AgentRAN evaluation now, without the NOC (runs in the background)."""
    asyncio.create_task(agent.evaluate(trigger="operator"))
    return {"ok": True}


@app.post("/api/agent/clear")
async def agent_clear():
    """Presenter control: remove all PRB blocks (logged as an operator decision on the AgentRAN page)."""
    await agent.handle_command({"type": "clear_all_blocks"})
    bus.emit("agent_decision", {"time": time.strftime("%H:%M:%S"), "trigger": "operator", "applied_ranges": [],
                                "changed": True, "decision": {"action": "clear", "reasoning": "operator reset"}})
    return {"ok": True}


@app.get("/api/agents/info")
async def agents_info():
    """Static description of the agents for the detail pages: prompts, tool schemas, SOP, guardrails.

    Builds the prompts from an empty sample incident / snapshot, so the pages show the real templates the agents use.
    """
    sample = noc_live.build_incident_row({"raised_at": time.time(), "kpi": {}, "baseline": {}}, 0)
    system, user = noc_live.build_prompt(sample)
    sop, sop_key, _ = noc_live.core.sop_for(sample["fault_category"])
    ar_msgs = agent._prompt({}, shared.get_intent(agent.agent_type) or DEFAULT_INTENT, None)
    return {
        "noc": {"model": llm.MODEL, "recipe": str(noc_live.RECIPE), "system": system, "user_template": user,
                "sop_key": sop_key, "sop": sop, "tools": noc_live.recipe_tools(agent.capabilities()), "fault_category": noc_live.FAULT_CATEGORY},
        "agentran": {"model": llm.MODEL, "intent": shared.get_intent(agent.agent_type), "config": interference_agent.CONFIG,
                     "system": ar_msgs[0]["content"], "user_template": ar_msgs[1]["content"], "mcp_tools": agent.mcp_tools,
                     "status": shared.get_status(agent.agent_type), "ul_block": agent.current_ul_block},
        "monitor": {"iot_threshold_db": alarm_monitor.IOT_THRESHOLD_DB, "min_range_prbs": alarm_monitor.MIN_RANGE_PRBS,
                    "rtwp_rise_db": alarm_monitor.RTWP_RISE_DB, "mean_iot_alarm_db": alarm_monitor.MEAN_IOT_ALARM_DB,
                    "raise_after_s": alarm_monitor.RAISE_AFTER_S, "clear_after_s": alarm_monitor.CLEAR_AFTER_S},
        "catalogue": alarm_monitor.catalogue.CAT,
    }


@app.get("/api/agentran/capabilities")
async def agentran_capabilities():
    """AgentRAN's published capability descriptor (what the NOC discovers before building apply_configuration)."""
    return agent.capabilities()


@app.get("/api/catalogue")
async def catalogue_view():
    """The counter / alarm catalogue used for classification (monitor) and correlation (NOC tools)."""
    return alarm_monitor.catalogue.CAT


@app.get("/api/correlate")
async def correlate_view(alarm_type: str = "", window: float = 10.0):
    """Live correlation for an alarm type (default: the active alarm), compared with the value before its onset."""
    a = monitor.alarm
    t = alarm_type or (a or {}).get("type") or "RAN-003"
    act = monitor.alarms.get(t)
    res = await alarm_monitor.catalogue.correlate(t, (act or {}).get("onset_t"), window, http)
    return {**res, "active_alarm": act and {k: act[k] for k in ("id", "severity", "raised_at", "onset_t")}}


@app.get("/api/find_counters")
async def find_counters_view(alarm_type: str = "", symptom: str = ""):
    """Catalogue lookup (counters by alarm type or by free-text symptom) for the catalogue page."""
    return alarm_monitor.catalogue.find_counters(alarm_type, symptom)


@app.post("/api/reset")
async def reset():
    """Back to a clean cell: interferer off, NOC stopped, closed loop off, blocklist cleared."""
    if noc["stop"]:
        noc["stop"].set()
    monitor.auto_noc = False
    shared.set_status(agent.agent_type, "paused")
    await http.post(f"{INTERFERER}/interference", json={"enabled": False})
    await agent.handle_command({"type": "clear_all_blocks"})
    bus.emit("reset", {})
    return {"ok": True}


@app.post("/api/baseline/capture")
async def baseline_capture():
    """Presenter control: learn the per-PRB IoT baseline on the shim (on a clean carrier, before the jammer)."""
    r = await http.post(f"{SHIM}/baseline/capture", params={"window": 15})
    return JSONResponse(r.json(), status_code=r.status_code)


def main():
    """CLI entry (started by scripts/demo.sh): serve the dashboard and API on :7870."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7870)
    a = ap.parse_args()
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
