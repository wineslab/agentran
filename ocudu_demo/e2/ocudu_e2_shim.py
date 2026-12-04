#!/usr/bin/env python3
"""E2-like shim between oCUDU and the AgentRAN / NOC agents.

Role in the demo
----------------
This process is the single "southbound" door to the gNB. Nothing else in the demo talks to oCUDU directly:

  * the alarm monitor subscribes to its KPM push (`/kpm/subscribe`) and classifies each report into alarms;
  * the NOC agent's live tools and the AgentRAN agent read snapshots / per-PRB history from its REST API;
  * the AgentRAN agent's MCP server (mcp_ocudu.py) sends the PRB blocklist through `/control/prb_blocklist`;
  * the dashboard draws its charts and waterfall from `/kpm/history`.

It turns two raw gNB feeds into "standard-looking" counters:
  1. per-UE scheduler KPMs (SINR, MCS, BLER, throughput, BSR, PHR, TA) aggregated over a window, and
  2. a per-PRB Interference-over-Thermal (IoT) view: N+I per PRB minus a learned per-PRB baseline, the list of
     elevated PRB ranges (what the NOC agent localises and AgentRAN blanks) and how much of the UE's PUSCH sits
     on them (why SINR/MCS drop).

Plays the role that InfluxDB + dl_metrics_forwarder.py + UL_control_termination.py play for the OAI fork:

  telemetry (gNB -> agents)
    * oCUDU JSON metrics (remote-control websocket, `metrics_subscribe`): per-UE scheduler KPMs
      (UL SINR, MCS, BLER, bitrate, BSR, ...) and cell metrics.
    * prb_interference_tap PHY plugin (UDP JSON): per-PRB UL noise+interference (N+I) power, the per-PRB
      equivalent of the RTWP / "UL interference power per PRB" counters.
  control (agents -> gNB)
    * POST /control/prb_blocklist  -> `prb_blocklist_set` remote command (UE scheduler PRB blanking).

REST API (default http://127.0.0.1:8180):
  GET  /health
  GET  /kpm/snapshot?window=10      aggregated cell + per-UE KPIs and PRB interference summary
  GET  /kpm/history?seconds=180     time series for dashboards
  GET  /prb_ni/latest               latest per-PRB report
  GET  /prb_ni/history?seconds=60   per-PRB reports (waterfall)
  GET  /control/blocklist           current UL/DL blocklist read back from the gNB
  POST /control/prb_blocklist       {"direction": "ul", "ranges": [[60, 80]], "source": "...", "reason": "..."}
  GET  /control/log                 control actions issued through the shim
  WS   /kpm/subscribe               push subscription, like an E2SM-KPM REPORT subscription: send
                                    {"report_period_s": 1, "window_s": 8, "threshold_db": 12}, then receive a
                                    "kpm_report" (snapshot + current UL/DL blocklist) every period
"""

import argparse
import asyncio
import collections
import contextlib
import json
import os
import socket
import statistics
import time
from typing import Any

import uvicorn
import websockets
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

HIST_SECONDS = 900  # how much raw history (KPM records and PRB reports) is kept in memory


class State:
    """All in-memory telemetry of the shim plus the analytics that turn it into demo counters.

    Two time-stamped ring buffers (`kpm` for gNB scheduler metrics, `prb` for PHY-tap reports) are filled by the
    ingestion callbacks; the summary methods aggregate a sliding window of them on demand for every REST call or
    KPM push. A single module-level instance (`state`) is shared by all endpoints and background tasks.
    """

    def __init__(self, gnb_ws: str, cal_dbm: float):
        self.gnb_ws = gnb_ws
        self.cal_dbm = cal_dbm  # added to the tap's dB values to express them in dBm
        self.kpm = collections.deque()  # (ts, record)
        self.prb = collections.deque()  # (ts, report)
        self.control_log = []
        self.ws_connected = False
        self.last_metrics_ts = 0.0
        self.last_prb_ts = 0.0
        self.raw_last = {}
        # Per-PRB reference N+I ("thermal" baseline incl. static spurs) used to express Interference over Thermal (IoT).
        self.baseline = None
        self.baseline_meta = {}
        self.baseline_file = None
        # Last blocklist known from the gNB (refreshed on every set and every few seconds), pushed in KPM reports.
        self.blocklist = {"ul": [], "dl": []}
        self.subscribers = 0

    def _trim(self, dq):
        """Drop entries older than HIST_SECONDS from a (ts, item) deque so memory stays bounded."""
        cutoff = time.time() - HIST_SECONDS
        while dq and dq[0][0] < cutoff:
            dq.popleft()

    # ------------------------------------------------------------------ ingestion
    def on_metrics(self, msg: dict):
        """Ingest one oCUDU JSON metrics message from the remote-control websocket.

        Cell messages are flattened to {"cell": cell_metrics, "ues": [ue, ...]} and appended to the KPM buffer;
        these are the per-UE counters (SINR, MCS, BLER, ...) the agents use to measure the interference *impact*.
        Other message kinds (e.g. app/RLC metrics) are only kept as the latest raw copy for /kpm/raw.
        """
        now = time.time()
        if "cells" in msg:
            self.raw_last["cells"] = msg
            for cell in msg.get("cells", []):
                ues = []
                for entry in cell.get("ue_list", []) or []:
                    ue = entry.get("ue_container", entry)
                    ues.append(ue)
                rec = {"cell": cell.get("cell_metrics", {}), "ues": ues, "gnb_ts": msg.get("timestamp")}
                self.kpm.append((now, rec))
            self.last_metrics_ts = now
            self._trim(self.kpm)
        else:
            self.raw_last.setdefault("other", {})
            for k in msg:
                if k != "timestamp":
                    self.raw_last["other"][k] = msg[k]

    def on_prb(self, rep: dict):
        """Ingest one per-PRB report from the prb_interference_tap PHY plugin (every ~500 ms).

        The tap reports relative dB values; adding the calibration offset turns `ni_db`/`ni_max_db`/`rssi_db`
        into `*_dbm` so everything downstream (IoT, RTWP, the dashboard waterfall) is in dBm per PRB.
        """
        now = time.time()
        off = self.cal_dbm
        conv = lambda arr: [None if v is None else round(v + off, 2) for v in arr]  # noqa: E731
        rep = dict(rep)
        for k in ("ni_db", "ni_max_db", "rssi_db"):
            if k in rep:
                rep[k.replace("_db", "_dbm")] = conv(rep.pop(k))
        self.prb.append((now, rep))
        self.last_prb_ts = now
        self._trim(self.prb)

    # ------------------------------------------------------------------ analytics
    def capture_baseline(self, window: float = 15.0) -> dict:
        """Learn the per-PRB "thermal" reference: median N+I of each PRB over the last `window` seconds.

        Called (via POST /baseline/capture) while no jammer is on. srsUE has static spurs on a few PRBs, so a
        per-PRB reference is needed: IoT = N+I - baseline is then ~0 dB on a clean carrier and only real
        interference stands out. The baseline is persisted so it survives a shim restart.
        """
        cutoff = time.time() - window
        reps = [r for t, r in self.prb if t >= cutoff]
        if not reps:
            raise ValueError("no PRB reports in the capture window")
        n = reps[-1]["nof_prb"]
        base = []
        for i in range(n):
            vals = [r["ni_dbm"][i] for r in reps if r["ni_dbm"][i] is not None]
            base.append(round(statistics.median(vals), 2) if vals else None)
        self.baseline = base
        self.baseline_meta = {"captured_at": time.time(), "window_s": window, "reports": len(reps)}
        if self.baseline_file:
            with open(self.baseline_file, "w") as f:
                json.dump({"baseline_dbm": base, **self.baseline_meta}, f)
        return {"baseline_dbm": base, **self.baseline_meta}

    def load_baseline(self, path):
        """Load a previously captured per-PRB baseline (if the file exists) and remember where to save new ones."""
        self.baseline_file = path
        try:
            with open(path) as f:
                d = json.load(f)
            self.baseline = d["baseline_dbm"]
            self.baseline_meta = {k: v for k, v in d.items() if k != "baseline_dbm"}
            print(f"[e2-shim] loaded PRB baseline from {path}", flush=True)
        except (OSError, ValueError, KeyError):
            pass

    def prb_summary(self, window: float, threshold_db: float = 6.0) -> dict | None:
        """Build the UL-interference counters of the demo from the PRB reports of the last `window` seconds.

        This is the core evidence for the whole interference story:
          * per-PRB N+I (linear average over the window) and IoT against the learned baseline;
          * `elevated_prb_ranges`: contiguous [start, stop) PRB runs with IoT > threshold_db. The alarm monitor
            raises on them, the NOC agent localises with them and AgentRAN turns them into the blocklist;
          * carrier-level indicators an OSS alarm would use: RTWP, noise floor, mean IoT;
          * the PUSCH usage map and `ue_on_interfered_pct`: how much of the UE's traffic sits on the interfered
            PRBs, which explains the SINR/MCS drop and shows the effect of blanking (it falls to ~0 after).
        Returns None when no PRB report arrived in the window.
        """
        cutoff = time.time() - window
        reps = [r for t, r in self.prb if t >= cutoff]
        if not reps:
            return None
        n = reps[-1]["nof_prb"]
        # Average N+I per PRB over the window (in linear domain).
        avg = []
        for i in range(n):
            vals = [r["ni_dbm"][i] for r in reps if r["ni_dbm"][i] is not None]
            avg.append(round(10 * __import__("math").log10(sum(10 ** (v / 10) for v in vals) / len(vals)), 2)
                       if vals else None)
        valid = [v for v in avg if v is not None]
        if not valid:
            return {"nof_prb": n, "ni_dbm": avg, "samples": 0}
        floor = statistics.median(valid)
        # IoT per PRB: rise of N+I over the learned per-PRB baseline (falls back to the cell-wide floor).
        base = self.baseline if self.baseline and len(self.baseline) == n else [floor] * n
        iot = [None if v is None or b is None else round(v - b, 1) for v, b in zip(avg, base)]
        elevated = [i for i, v in enumerate(iot) if v is not None and v > threshold_db]
        ranges = []
        for i in elevated:
            if ranges and ranges[-1][1] == i:
                ranges[-1][1] = i + 1
            else:
                ranges.append([i, i + 1])
        # UL PRB usage map from the tap: fraction of UL slots each PRB carried PUSCH (where the UE is scheduled).
        uses = [r["pusch_use"] for r in reps if r.get("pusch_use")]
        use = [round(statistics.mean(u[i] for u in uses), 3) for i in range(n)] if uses else None
        use_tot = sum(use) if use else 0
        on_elev = sum(use[i] for i in elevated) if use else 0
        lin = [10 ** (v / 10) for v in valid]
        rtwp = 10 * __import__("math").log10(sum(lin) * n / len(lin))
        return {
            "nof_prb": n,
            "window_s": window,
            "reports": len(reps),
            "noise_floor_dbm_per_prb": round(floor, 2),
            "rtwp_dbm": round(rtwp, 2),  # total wideband N+I (sum over PRBs)
            "max_ni_dbm": round(max(valid), 2),
            "threshold_db": threshold_db,
            "elevated_prb_ranges": ranges,  # [start, stop)
            "elevated_prb_count": len(elevated),
            "elevated_ranges_detail": [
                {"prbs": f"{a}-{b - 1}", "start": a, "stop": b,
                 "mean_ni_dbm": round(statistics.mean(avg[a:b]), 1),
                 "mean_iot_db": round(statistics.mean(iot[a:b]), 1),
                 "max_iot_db": round(max(iot[a:b]), 1)} for a, b in ranges
            ],
            "baseline": "per-PRB learned" if self.baseline else "cell-wide median",
            # carrier-average rise; PRBs below their baseline (UE spurs absent this time) count as 0 dB
            "mean_iot_db": round(statistics.mean(max(0.0, v) for v in iot if v is not None), 2),
            "pusch_use": use,
            "ul_prbs_used_avg": round(use_tot, 1),  # average PRBs per UL slot carrying PUSCH
            # share of the UE's PUSCH PRBs that sit on interfered PRBs (what drags its SINR / MCS down)
            "ue_on_interfered_pct": round(100 * on_elev / use_tot, 1) if use_tot else None,
            "ni_dbm": avg,
            "iot_db": iot,
            "avg_occupied_prbs": round(statistics.mean(r.get("avg_occupied_prbs", 0) for r in reps), 1),
        }

    def ue_summary(self, window: float) -> dict:
        """Aggregate the per-UE scheduler KPMs of the last `window` seconds, keyed by RNTI.

        Gauges (SINR, MCS, bitrate, CQI, BSR, TA, PHR) are averaged; BLER is computed from the summed HARQ ok/nok
        counts. These are the "impact" counters: the jammer lowers UL SINR -> MCS -> throughput, and a successful
        mitigation brings them back. TA / PHR / DL CQI are the "rule out" counters (not a coverage/UE problem).
        """
        cutoff = time.time() - window
        recs = [r for t, r in self.kpm if t >= cutoff]
        per_ue: dict[Any, list] = collections.defaultdict(list)
        for r in recs:
            for ue in r["ues"]:
                per_ue[ue.get("rnti", ue.get("ue", "?"))].append(ue)
        out = {}
        for rnti, rows in per_ue.items():
            def avg(key, rows=rows):
                # mean of a numeric gauge over this UE's records (None if the gNB never reported it)
                vals = [x[key] for x in rows if isinstance(x.get(key), (int, float))]
                return round(statistics.mean(vals), 2) if vals else None

            def tot(key, rows=rows):
                # sum of a per-period counter (e.g. HARQ ok/nok) over this UE's records
                return sum(x.get(key, 0) or 0 for x in rows if isinstance(x.get(key, 0), (int, float)))

            ul_ok, ul_nok = tot("ul_nof_ok"), tot("ul_nof_nok")
            dl_ok, dl_nok = tot("dl_nof_ok"), tot("dl_nof_nok")
            out[str(rnti)] = {
                "pci": rows[-1].get("pci"),
                "ul_sinr_db": avg("pusch_snr_db"),
                "ul_mcs": avg("ul_mcs"),
                "ul_brate_mbps": round((avg("ul_brate") or 0) / 1e6, 2),
                "ul_bler_pct": round(100 * ul_nok / (ul_ok + ul_nok), 1) if ul_ok + ul_nok else None,
                "ul_nof_ok": ul_ok, "ul_nof_nok": ul_nok,
                "ul_bsr_bytes": avg("bsr"),
                "dl_cqi": avg("cqi"),
                "dl_mcs": avg("dl_mcs"),
                "dl_brate_mbps": round((avg("dl_brate") or 0) / 1e6, 2),
                "dl_bler_pct": round(100 * dl_nok / (dl_ok + dl_nok), 1) if dl_ok + dl_nok else None,
                "ta_ns": avg("ta_ns"),
                "phr": avg("last_phr"),
                "samples": len(rows),
            }
        return out

    def cell_summary(self, window: float) -> dict:
        """Latest cell-level scheduler health counters (PDCCH/UCI failures, late HARQs, latency, PRACH).

        Used as "rule out" evidence: if these are clean, the KPI drop is not a scheduler/resource problem.
        """
        cutoff = time.time() - window
        recs = [r["cell"] for t, r in self.kpm if t >= cutoff]
        if not recs:
            return {}
        keep = ("pci", "average_latency", "max_latency", "nof_failed_uci_allocs", "failed_ul_pdcch",
                "failed_dl_pdcch", "late_ul_harqs", "late_dl_harqs", "pucch_tot_rb_usage_avg",
                "total_prach_preambles", "error_indication_count")
        last = recs[-1]
        return {k: last.get(k) for k in keep if k in last}

    def history(self, seconds: float) -> dict:
        """Un-aggregated time series for the dashboard: one row per gNB metrics record (first UE only, the demo
        has one UE) and one row per PRB report (N+I, IoT, PUSCH usage, RTWP) for the waterfall and KPI charts.
        """
        cutoff = time.time() - seconds
        kpm = []
        for t, r in self.kpm:
            if t < cutoff:
                continue
            ues = r["ues"]
            ue = ues[0] if ues else {}
            ok, nok = ue.get("ul_nof_ok", 0) or 0, ue.get("ul_nof_nok", 0) or 0
            kpm.append({
                "t": round(t, 2),
                "nof_ues": len(ues),
                "ul_sinr_db": ue.get("pusch_snr_db"),
                "ul_mcs": ue.get("ul_mcs"),
                "ul_brate_mbps": round((ue.get("ul_brate") or 0) / 1e6, 3),
                "ul_bler_pct": round(100 * nok / (ok + nok), 1) if ok + nok else None,
                "dl_brate_mbps": round((ue.get("dl_brate") or 0) / 1e6, 3),
                "dl_cqi": ue.get("cqi"),
                "dl_bler_pct": (round(100 * (ue.get("dl_nof_nok") or 0) / ((ue.get("dl_nof_ok") or 0) + (ue.get("dl_nof_nok") or 0)), 1)
                                if (ue.get("dl_nof_ok") or 0) + (ue.get("dl_nof_nok") or 0) else None),
                "ul_bsr_bytes": ue.get("bsr"),
                "phr": ue.get("last_phr"),
                "ta_ns": ue.get("ta_ns"),
            })
        prb = []
        for t, r in self.prb:
            if t < cutoff:
                continue
            vals = [v for v in r["ni_dbm"] if v is not None]
            base = state.baseline if state.baseline and len(state.baseline) == len(r["ni_dbm"]) else None
            prb.append({"t": round(t, 2), "ni_dbm": r["ni_dbm"],
                        "iot_db": [None if v is None or b is None else round(v - b, 1)
                                   for v, b in zip(r["ni_dbm"], base)] if base else None,
                        "pusch_use": r.get("pusch_use"),
                        "rtwp_dbm": round(10 * __import__("math").log10(
                            sum(10 ** (v / 10) for v in vals) * r["nof_prb"] / len(vals)), 2) if vals else None})
        return {"kpm": kpm, "prb": prb}


state: State  # the one shared instance, created in main()


async def ws_command(cmd: dict, timeout: float = 5.0) -> dict:
    """Send one remote-control command to the gNB over a fresh websocket and return its matching reply.

    This is the only control path into oCUDU: `prb_blocklist_set` / `prb_blocklist_get` (the demo's patch)
    travel here. Unrelated messages on the socket (e.g. metrics) are skipped until the reply with the same
    "cmd" arrives.
    """
    async with websockets.connect(state.gnb_ws, max_size=None, open_timeout=timeout) as ws:
        await ws.send(json.dumps(cmd))
        while True:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            if msg.get("cmd") == cmd["cmd"]:
                return msg


async def metrics_task():
    """Background task: stay subscribed to the gNB metrics stream and feed every message to State.on_metrics.

    Reconnects every 2 s when the gNB is down or restarts, so the shim can be started before the RAN.
    """
    while True:
        try:
            async with websockets.connect(state.gnb_ws, max_size=None, open_timeout=5) as ws:
                await ws.send(json.dumps({"cmd": "metrics_subscribe"}))
                state.ws_connected = True
                print(f"[e2-shim] subscribed to {state.gnb_ws}", flush=True)
                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if "cmd" in msg:
                        continue
                    state.on_metrics(msg)
        except Exception as e:  # noqa: BLE001
            if state.ws_connected:
                print(f"[e2-shim] metrics websocket lost: {e}", flush=True)
            state.ws_connected = False
            await asyncio.sleep(2)


async def blocklist_refresh_task():
    """Keep the cached blocklist in sync with the gNB (it can also be changed outside the shim)."""
    while True:
        try:
            res = (await ws_command({"cmd": "prb_blocklist_get", "cell_index": 0})).get("result") or {}
            state.blocklist = {"ul": res.get("ul", []), "dl": res.get("dl", [])}
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(5)


class UdpProto(asyncio.DatagramProtocol):
    """Receiver for the PHY tap's UDP JSON datagrams (per-PRB N+I reports)."""

    def datagram_received(self, data, addr):
        """Parse one datagram and hand `prb_ni` reports to State.on_prb; anything else is ignored."""
        try:
            rep = json.loads(data)
        except json.JSONDecodeError:
            return
        if rep.get("type") == "prb_ni":
            state.on_prb(rep)


@contextlib.asynccontextmanager
async def lifespan(_app):
    """FastAPI lifespan hook: start the background ingestion (see startup()) when the server comes up."""
    await startup()
    yield


app = FastAPI(title="oCUDU E2-like shim for AgentRAN", lifespan=lifespan)


class BlocklistReq(BaseModel):
    """Body of POST /control/prb_blocklist. `ranges` are [start, stop) CRBs; [] clears the blocklist.
    `source` / `reason` are only logged, so the control log shows which agent blanked what and why."""

    direction: str = "ul"
    ranges: list[list[int]] = []
    cell_index: int = 0
    source: str = "unknown"
    reason: str = ""


@app.get("/health")
async def health():
    """Liveness of both gNB feeds (metrics websocket, PHY tap) and the number of KPM subscribers.
    demo.sh and the dashboard use it to tell whether the RAN telemetry is actually flowing."""
    now = time.time()
    return {
        "gnb_ws": state.gnb_ws,
        "metrics_ws_connected": state.ws_connected,
        "seconds_since_metrics": round(now - state.last_metrics_ts, 1) if state.last_metrics_ts else None,
        "seconds_since_prb_report": round(now - state.last_prb_ts, 1) if state.last_prb_ts else None,
        "kpm_records": len(state.kpm),
        "prb_reports": len(state.prb),
        "kpm_subscribers": state.subscribers,
    }


def make_snapshot(window: float, threshold_db: float) -> dict:
    """One KPM snapshot = cell health + per-UE KPIs + per-PRB interference summary over the same window.
    This dict is the common data contract read by the alarm monitor, the NOC tools and the AgentRAN agent."""
    return {
        "ts": time.time(),
        "window_s": window,
        "cell": state.cell_summary(window),
        "ues": state.ue_summary(window),
        "prb_interference": state.prb_summary(window, threshold_db),
    }


@app.get("/kpm/snapshot")
async def snapshot(window: float = 10.0, threshold_db: float = 6.0):
    """Pull variant of the KPM report (used by the agents' tools on demand)."""
    return make_snapshot(window, threshold_db)


@app.websocket("/kpm/subscribe")
async def kpm_subscribe(ws: WebSocket):
    """Push subscription (E2SM-KPM REPORT style): the subscriber sets the report period and aggregation
    window once, then the shim sends a report every period until the subscriber disconnects."""
    await ws.accept()
    try:
        req = await asyncio.wait_for(ws.receive_json(), 10)
    except Exception:  # noqa: BLE001
        await ws.close(code=1002)
        return
    period = max(0.2, float(req.get("report_period_s", 1.0)))
    window = float(req.get("window_s", 8.0))
    thr = float(req.get("threshold_db", 6.0))
    state.subscribers += 1
    sub_id = f"sub-{int(time.time() * 1000) % 1000000}"
    print(f"[e2-shim] KPM subscription {sub_id}: period {period} s, window {window} s, threshold {thr} dB", flush=True)
    await ws.send_json({"type": "subscription_ok", "id": sub_id, "report_period_s": period, "window_s": window,
                        "threshold_db": thr})
    seq = 0
    try:
        while True:
            seq += 1
            await ws.send_json({"type": "kpm_report", "id": sub_id, "seq": seq, "report_period_s": period,
                                **make_snapshot(window, thr), "blocklist": state.blocklist})
            await asyncio.sleep(period)
    except (WebSocketDisconnect, RuntimeError, OSError):
        pass
    finally:
        state.subscribers -= 1
        print(f"[e2-shim] KPM subscription {sub_id} ended after {seq} reports", flush=True)


@app.get("/kpm/history")
async def history(seconds: float = 180.0):
    """Time series for the dashboard charts and PRB waterfall."""
    return state.history(seconds)


@app.post("/baseline/capture")
async def baseline_capture(window: float = 15.0):
    """Learn the per-PRB IoT baseline now (call on a clean carrier, before the jammer is switched on)."""
    try:
        return state.capture_baseline(window)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


@app.get("/baseline")
def baseline_get():
    """Current per-PRB baseline and when/how it was captured."""
    return {"baseline_dbm": state.baseline, **state.baseline_meta}


@app.get("/kpm/raw")
async def raw():
    """Last raw gNB metrics messages, for debugging the field names oCUDU emits."""
    return state.raw_last


@app.get("/prb_ni/latest")
async def prb_latest():
    """Most recent raw PHY-tap report (dBm per PRB, PUSCH usage)."""
    if not state.prb:
        raise HTTPException(404, "no PRB report yet")
    return state.prb[-1][1]


@app.get("/prb_ni/history")
async def prb_history(seconds: float = 60.0):
    """Raw PHY-tap reports of the last `seconds`; the NOC tools use it for the temporal pattern of the jammer."""
    cutoff = time.time() - seconds
    return [{"t": t, **r} for t, r in state.prb if t >= cutoff]


@app.get("/control/blocklist")
async def get_blocklist(cell_index: int = 0):
    """Read the blocklist back from the gNB itself (ground truth of what the scheduler is blanking)."""
    try:
        res = (await ws_command({"cmd": "prb_blocklist_get", "cell_index": cell_index})).get("result")
        if cell_index == 0 and isinstance(res, dict):
            state.blocklist = {"ul": res.get("ul", []), "dl": res.get("dl", [])}
        return res
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"gNB remote control unreachable: {e}") from e


@app.post("/control/prb_blocklist")
async def set_blocklist(req: BlocklistReq):
    """The mitigation action of the demo: push a UL/DL PRB blocklist to the oCUDU scheduler at runtime.

    Translates the request into the patched `prb_blocklist_set` remote command, records who asked and why in the
    control log (shown on the dashboard), updates the cached blocklist that goes out in KPM reports, and maps a
    gNB-side rejection to HTTP 400 so the calling agent sees it as a failed action.
    """
    cmd ={"cmd": "prb_blocklist_set", "cell_index": req.cell_index, "direction": req.direction,
           "ranges": req.ranges}
    try:
        resp = await ws_command(cmd)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"gNB remote control unreachable: {e}") from e
    entry = {"t": time.time(), "source": req.source, "reason": req.reason, "command": cmd, "response": resp}
    state.control_log.append(entry)
    state.control_log = state.control_log[-200:]
    print(f"[e2-shim] {req.source}: prb_blocklist_set {req.direction} {req.ranges} -> "
          f"{'ok' if 'result' in resp else resp.get('error')}", flush=True)
    if "error" in resp:
        raise HTTPException(400, resp["error"])
    if req.cell_index == 0:
        state.blocklist[req.direction] = resp["result"].get("ranges", req.ranges)
    return resp["result"]


@app.get("/control/log")
def control_log():
    """Audit trail of control actions issued through the shim (last 200)."""
    return state.control_log


async def startup():
    """Start the two gNB feeds: the metrics websocket task, the blocklist refresher, and the UDP listener for the
    PHY tap (with a 1 MiB receive buffer so bursts of per-PRB reports are not dropped)."""
    loop =asyncio.get_running_loop()
    asyncio.create_task(metrics_task())
    asyncio.create_task(blocklist_refresh_task())
    host, port = app.state.udp.rsplit(":", 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sock.bind((host, int(port)))
    await loop.create_datagram_endpoint(UdpProto, sock=sock)
    print(f"[e2-shim] listening for PRB reports on udp://{app.state.udp}", flush=True)


def main():
    """CLI entry (started by scripts/demo.sh): build the shared State, load the saved baseline, serve the API."""
    global state
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gnb-ws", default="ws://127.0.0.1:8101")
    ap.add_argument("--udp", default="127.0.0.1:55555")
    ap.add_argument("--cal-dbm", type=float, default=-60.0,
                    help="offset added to the tap's dB values to express N+I in dBm per PRB")
    ap.add_argument("--baseline-file", default=os.path.expanduser("~/agentran_demo/state/prb_baseline.json"))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8180)
    args = ap.parse_args()
    state = State(args.gnb_ws, args.cal_dbm)
    state.load_baseline(args.baseline_file)
    app.state.udp = args.udp
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
