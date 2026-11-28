"""Fault-management side: turns live counters into an RTWP / UL-interference alarm, like an OSS threshold alarm.

The alarm is raised at carrier level (RTWP rise + service impact), so locating the interfered PRBs is left to the
NOC agent's investigation. While the cell is healthy and unmitigated, the monitor keeps the KPI baseline that the
NOC tools compare against.
"""

import asyncio
import os
import time

import httpx

SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")

IOT_THRESHOLD_DB = 12.0   # PRB considered interfered (IoT rise over its clean baseline)
MIN_RANGE_PRBS = 3        # ignore isolated PRBs
RTWP_RISE_DB = 3.0        # carrier-level RTWP alarm threshold over baseline
MEAN_IOT_ALARM_DB = 2.0   # carrier-average IoT alarm threshold
CLEAR_AFTER_S = 20.0
RAISE_AFTER_S = 6.0        # persistence filter before an alarm is raised


class AlarmMonitor:
    def __init__(self, emit, on_alarm=None):
        self.emit = emit
        self.on_alarm = on_alarm
        self.http = httpx.AsyncClient(timeout=10)
        self.baseline_kpis = None
        self.baseline_rtwp = None
        self.alarm = None
        self.history = []
        self.counter = 0
        self.clear_since = None
        self.pending_since = None
        self.auto_noc = False
        self.last_status = {}

    def active_alarms(self):
        return [self.alarm] if self.alarm else []

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001
                self.last_status = {"error": str(e)}
            await asyncio.sleep(2)

    async def tick(self):
        snap = (await self.http.get(f"{SHIM}/kpm/snapshot",
                                    params={"window": 8, "threshold_db": IOT_THRESHOLD_DB})).json()
        prb = snap.get("prb_interference") or {}
        ues = list((snap.get("ues") or {}).values())
        ue = ues[0] if ues else {}
        try:
            blk = (await self.http.get(f"{SHIM}/control/blocklist")).json().get("ul", [])
        except Exception:  # noqa: BLE001
            blk = []
        interfered = [r for r in (prb.get("elevated_ranges_detail") or [])
                      if r["stop"] - r["start"] >= MIN_RANGE_PRBS]
        rtwp = prb.get("rtwp_dbm")
        kpi = {k: ue.get(k) for k in ("ul_sinr_db", "ul_bler_pct", "ul_mcs", "ul_brate_mbps")}
        impact = bool(ue) and ((ue.get("ul_bler_pct") or 0) > 10 or (
            self.baseline_kpis and ue.get("ul_sinr_db") is not None and
            ue["ul_sinr_db"] < (self.baseline_kpis.get("ul_sinr_db") or 0) - 5))
        mean_iot = prb.get("mean_iot_db")
        rtwp_high = (mean_iot is not None and mean_iot > MEAN_IOT_ALARM_DB) or (
            rtwp is not None and self.baseline_rtwp is not None and rtwp > self.baseline_rtwp + RTWP_RISE_DB)
        self.last_status = {"interfered": interfered, "impact": impact, "rtwp": rtwp, "mean_iot_db": mean_iot,
                            "rtwp_high": rtwp_high,
                            "blocklist": blk, "kpi": kpi}

        healthy = ue and not interfered and not impact and not blk and not self.alarm
        if healthy and (ue.get("ul_brate_mbps") or 0) > 0.5:
            self.baseline_kpis = {k: ue.get(k) for k in ("ul_sinr_db", "ul_bler_pct", "ul_mcs", "ul_brate_mbps",
                                                          "ul_bsr_bytes", "dl_cqi", "dl_brate_mbps", "dl_bler_pct")}
            self.baseline_rtwp = rtwp

        learned = prb.get("baseline") == "per-PRB learned"
        active = learned and bool(interfered) and (rtwp_high or impact)
        if active and not self.alarm:
            self.pending_since = self.pending_since or time.time()
            if time.time() - self.pending_since < RAISE_AFTER_S:
                return
        if not active:
            self.pending_since = None
        if active:
            self.clear_since = None
            sev = "MAJOR" if impact else "MINOR"
            text = (f"UL interference over thermal on carrier 1748.2 MHz: carrier-average IoT {mean_iot} dB "
                    f"(threshold {MEAN_IOT_ALARM_DB} dB), RTWP {rtwp} dBm. "
                    f"UL BLER {kpi['ul_bler_pct']}%, UL SINR {kpi['ul_sinr_db']} dB."
                    + (" Service impact detected." if impact else " No service impact (mitigated)."))
            if not self.alarm:
                self.counter += 1
                self.alarm = {"id": f"ALM-{self.counter:04d}", "name": "High RTWP / UL interference (RAN-003)",
                              "severity": sev, "raised_at": time.time(), "text": text, "kpi": kpi,
                              "baseline": dict(self.baseline_kpis or {}), "rtwp": rtwp}
                self.history.append(dict(self.alarm))
                self.emit("alarm_raised", self.alarm)
                if self.auto_noc and self.on_alarm:
                    asyncio.create_task(self.on_alarm(self.alarm))
            else:
                changed = self.alarm["severity"] != sev
                self.alarm.update(severity=sev, text=text, kpi=kpi, rtwp=rtwp)
                if changed:
                    self.emit("alarm_update", self.alarm)
        elif self.alarm:
            self.clear_since = self.clear_since or time.time()
            if time.time() - self.clear_since > CLEAR_AFTER_S:
                cleared = dict(self.alarm, cleared_at=time.time())
                self.history.append(cleared)
                self.alarm = None
                self.emit("alarm_cleared", cleared)
