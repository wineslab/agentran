"""Fault-management side: classifies live counters into alarm types, like an OSS threshold-crossing alarm.

The shim pushes a KPM report every REPORT_PERIOD_S over a subscription (like an E2SM-KPM REPORT subscription or
O1 PM streaming). On every report the monitor runs the catalogue's detection rules (telemetry/catalogue.yaml):
counters -> alarm type (problem code, probable causes, SOP), with a persistence filter before raising and a clear
timer per type. The alarm is carrier level; locating the interfered PRBs is left to the NOC investigation. While
the cell is healthy and unmitigated, the monitor keeps the KPI baseline the rules and the NOC tools compare against.

Role in the demo
----------------
This is the trigger of the agentic chain. Up to here there are only counters; the monitor turns them into a
classified alarm (e.g. RAN-003 narrowband UL interference, MAJOR, SOP ran_interference_mitigation) and, with
auto-NOC on, opens the incident the NOC reasoning agent works. Every raise / update / clear is emitted on the
demo_server event bus, so the dashboard and the message-flow view show the alarm lifecycle live.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from telemetry import catalogue  # noqa: E402

SHIM_WS = os.environ.get("OCUDU_SHIM_WS", "ws://127.0.0.1:8180/kpm/subscribe")

IOT_THRESHOLD_DB = catalogue.IOT_THRESHOLD_DB  # PRB considered interfered (IoT rise over its clean baseline)
_R3 = catalogue.CAT["alarm_types"]["RAN-003"]
MIN_RANGE_PRBS = 3         # documented values of the RAN-003 rule (the rule itself is in catalogue.yaml)
RTWP_RISE_DB = 3.0
MEAN_IOT_ALARM_DB = 2.0
RAISE_AFTER_S = _R3["raise_after_s"]
CLEAR_AFTER_S = _R3["clear_after_s"]
REPORT_PERIOD_S = 1.0      # KPM report period requested from the shim
REPORT_WINDOW_S = 8.0      # aggregation window of each report
SEV_RANK = {"CRITICAL": 3, "MAJOR": 2, "MINOR": 1, "WARNING": 0}  # picks the alarm an incident is opened for
CELL_TXT = "carrier 1748.2 MHz (gNB-OCUDU-01/Cell-1)"  # managed-object name used in the alarm text


class AlarmMonitor:
    """Alarm state machine over the pushed KPM reports, one instance owned by demo_server.

    emit(kind, data): publishes alarm events to the dashboard event bus.
    on_alarm(alarm): coroutine that opens a NOC incident; called on a new top alarm when `auto_noc` is set.
    """

    def __init__(self, emit, on_alarm=None):
        self.emit = emit
        self.on_alarm = on_alarm
        self.subscription = None   # {"id", "report_period_s", ...} while subscribed
        self.reports = 0
        self.last_report_t = None
        self.baseline_kpis = None
        self.baseline_rtwp = None
        self.baseline_floor = None
        self.alarms = {}           # alarm type -> active alarm
        self.pending = {}          # alarm type -> first time its rule matched (persistence filter)
        self.clear_since = {}      # alarm type -> first time its rule stopped matching
        self.history = []
        self.counter = 0
        self.auto_noc = False
        self.last_status = {}

    @property
    def alarm(self):
        """The most severe active alarm (the one an incident is opened for)."""
        if not self.alarms:
            return None
        return max(self.alarms.values(), key=lambda a: (SEV_RANK.get(a["severity"], 0), -a["raised_at"]))

    def active_alarms(self):
        """All active alarms, most severe first (for the dashboard alarm list)."""
        return sorted(self.alarms.values(), key=lambda a: -SEV_RANK.get(a["severity"], 0))

    def baseline(self):
        """Healthy-cell reference (UE KPIs + RTWP + noise floor) in the shape catalogue.features() expects."""
        b = dict(self.baseline_kpis or {})
        b["rtwp_dbm"] = self.baseline_rtwp
        b["noise_floor_dbm"] = self.baseline_floor
        return b

    async def run(self):
        """Keep a KPM subscription to the shim open and evaluate every pushed report.

        Runs for the lifetime of demo_server; reconnects every 2 s if the shim is not up yet or restarts.
        Errors are kept in `last_status` (shown on the dashboard) instead of killing the task.
        """
        while True:
            try:
                async with websockets.connect(SHIM_WS, max_size=None, open_timeout=5) as ws:
                    await ws.send(json.dumps({"report_period_s": REPORT_PERIOD_S, "window_s": REPORT_WINDOW_S,
                                              "threshold_db": IOT_THRESHOLD_DB}))
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") == "subscription_ok":
                            self.subscription = msg
                            print(f"[alarm-monitor] KPM subscription {msg['id']}: report every "
                                  f"{msg['report_period_s']} s, window {msg['window_s']} s", flush=True)
                        elif msg.get("type") == "kpm_report":
                            self.reports += 1
                            self.last_report_t = time.time()
                            try:
                                self.on_report(msg)
                            except Exception as e:  # noqa: BLE001
                                self.last_status = {"error": f"evaluating report: {e!r}"}
            except Exception as e:  # noqa: BLE001
                self.last_status = {"error": f"KPM subscription to {SHIM_WS} lost: {e}"}
            self.subscription = None
            await asyncio.sleep(2)

    def on_report(self, snap: dict):
        """Classify one KPM report and run the raise / update / clear lifecycle per alarm type.

        Steps on every report (1 s):
          1. features + classify() against the healthy baseline -> matching alarm types;
          2. while nothing is wrong and nothing is blanked, refresh the healthy baseline;
          3. a type that keeps matching for raise_after_s is raised (persistence filter against blips);
             an active one is updated (severity changes are emitted, e.g. MAJOR -> MINOR after mitigation);
          4. an active type that stops matching for clear_after_s is cleared (hysteresis).
        """
        now = time.time()
        prb = snap.get("prb_interference") or {}
        ue = catalogue._first_ue(snap)
        f = catalogue.features(snap, self.baseline())
        matches = {m["type"]: m for m in catalogue.classify(snap, self.baseline())}
        kpi = {k: ue.get(k) for k in ("ul_sinr_db", "ul_bler_pct", "ul_mcs", "ul_brate_mbps")}
        self.last_status = {"matching": {t: m["severity"] for t, m in matches.items()},
                            "pending": {t: round(now - t0, 1) for t, t0 in self.pending.items()},
                            "interfered": prb.get("elevated_ranges_detail") or [], "impact": f["service_impact"],
                            "rtwp": prb.get("rtwp_dbm"), "mean_iot_db": prb.get("mean_iot_db"),
                            "blocklist": (snap.get("blocklist") or {}).get("ul", []), "kpi": kpi,
                            "features": {k: v for k, v in f.items() if not isinstance(v, list)}}

        # 1. evaluate. last_status is the "why / why not" panel of the dashboard
        # 2. healthy and unmitigated: learn the baseline the rules and the NOC tools compare against
        healthy = (ue and not matches and not self.alarms and not f["interfered_prbs"] and not f["service_impact"]
                   and not f["ul_blocked_prbs"])
        if healthy and (ue.get("ul_brate_mbps") or 0) > 0.5:
            self.baseline_kpis = {k: ue.get(k) for k in ("ul_sinr_db", "ul_bler_pct", "ul_mcs", "ul_brate_mbps",
                                                          "ul_bsr_bytes", "dl_cqi", "dl_brate_mbps", "dl_bler_pct")}
            self.baseline_rtwp = prb.get("rtwp_dbm")
            self.baseline_floor = prb.get("noise_floor_dbm_per_prb")

        # 3. raise / update: a type that stopped matching before its raise timer expired starts again from zero
        for t in list(self.pending):
            if t not in matches:
                del self.pending[t]
        for t, m in matches.items():
            self.clear_since.pop(t, None)
            text = (f"{m['name']} on {CELL_TXT}: carrier-average IoT {prb.get('mean_iot_db')} dB, RTWP "
                    f"{prb.get('rtwp_dbm')} dBm, UL BLER {kpi['ul_bler_pct']}%, UL SINR {kpi['ul_sinr_db']} dB. "
                    + ("Service impact detected." if f["service_impact"] else "No service impact."))
            a = self.alarms.get(t)
            if a is None:
                self.pending.setdefault(t, now)
                if now - self.pending[t] < m["raise_after_s"]:
                    continue
                self.counter += 1
                a = {"id": f"ALM-{self.counter:04d}", "type": t, "name": f"{m['name']} ({m['problem_code']})",
                     "problem_code": m["problem_code"], "sop": m["sop"], "probable_causes": m["probable_causes"],
                     "severity": m["severity"], "clear_after_s": m["clear_after_s"], "raised_at": now, "onset_t": self.pending.pop(t), "text": text,
                     "evidence": m["evidence"], "kpi": kpi, "baseline": dict(self.baseline_kpis or {}),
                     "rtwp": prb.get("rtwp_dbm")}
                self.alarms[t] = a
                self.history.append(dict(a))
                self.emit("alarm_raised", dict(a))  # copy: the live alarm is updated in place later
                # only the most severe alarm opens an incident (the others are correlated symptoms)
                if self.auto_noc and self.on_alarm and a is self.alarm:
                    asyncio.create_task(self.on_alarm(a))
            else:
                changed = a["severity"] != m["severity"]
                a.update(severity=m["severity"], text=text, kpi=kpi, rtwp=prb.get("rtwp_dbm"), evidence=m["evidence"])
                if changed:
                    self.emit("alarm_update", dict(a))

        # 4. clear after the type's own quiet period
        for t in list(self.alarms):
            if t in matches:
                continue
            self.clear_since.setdefault(t, now)
            if now - self.clear_since[t] > self.alarms[t].get("clear_after_s", CLEAR_AFTER_S):
                cleared = dict(self.alarms.pop(t), cleared_at=now)
                self.clear_since.pop(t, None)
                self.history.append(cleared)
                self.emit("alarm_cleared", cleared)
