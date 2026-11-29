#!/usr/bin/env python3
"""Scripted run of the UL-interference scenario through the demo server API (same actions as the dashboard).

  1. capture the clean per-PRB baseline (interferer off)
  2. enable auto-NOC, switch on a narrowband interferer on UL PRBs [start, stop)
  3. alarm -> NOC reasoning agent (SOP + live tools) -> apply_configuration -> AgentRAN -> oCUDU PRB blocklist
  4. after the NOC session, switch the interferer off and wait for AgentRAN (closed loop) to release the PRBs

Prints a condensed event log. Usage: scenario_ul_interference.py [--start 20 --stop 36 --inr 25] [--skip-baseline]
"""

import argparse
import json
import sys
import threading
import time

import httpx

API = "http://127.0.0.1:7870"


def kpi_line(c):
    st = c.get(f"{API}/api/state").json()
    ue = next(iter((st["snapshot"].get("ues") or {}).values()), {})
    return (f"SINR {ue.get('ul_sinr_db')} dB, BLER {ue.get('ul_bler_pct')}%, MCS {ue.get('ul_mcs')}, "
            f"UL {ue.get('ul_brate_mbps')} Mbps, blocklist {st['blocklist'].get('ul')}, "
            f"alarm {(st['alarm'] or {}).get('severity', 'none')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=20)
    ap.add_argument("--stop", type=int, default=36)
    ap.add_argument("--inr", type=float, default=25)
    ap.add_argument("--skip-baseline", action="store_true")
    ap.add_argument("--timeout", type=float, default=900)
    a = ap.parse_args()
    c = httpx.Client(timeout=30)
    seen = {}
    done = threading.Event()

    def listen():
        with httpx.stream("GET", f"{API}/api/events", timeout=None) as r:
            for line in r.iter_lines():
                if not line.startswith("data: "):
                    continue
                ev = json.loads(line[6:])
                if ev["t"] < t_start:
                    continue
                d, typ = ev["data"], ev["type"]
                seen[typ] = seen.get(typ, 0) + 1
                ts = time.strftime("%H:%M:%S", time.localtime(ev["t"]))
                if typ == "alarm_raised":
                    print(f"{ts} ALARM   {d['id']} {d['severity']}: {d['text']}")
                elif typ == "alarm_cleared":
                    print(f"{ts} ALARM   {d['id']} cleared")
                elif typ == "noc_start":
                    print(f"{ts} NOC     {d['incident']['incident_identifier']} opened, SOP {d['sop_key']}")
                elif typ == "noc_tool_call":
                    print(f"{ts} NOC     turn {d['turn']}: {d['name']}({json.dumps(d['arguments'])[:150]})")
                elif typ == "noc_end":
                    print(f"{ts} NOC     closed: {d['close_code']}\n{'-' * 60}\n{d['final']}\n{'-' * 60}")
                    seen["noc_done"] = True
                elif typ == "agent_decision":
                    print(f"{ts} AGENTRAN [{d.get('trigger')}] {d['decision'].get('action')} -> "
                          f"{d.get('applied_ranges')} ({d.get('llm_seconds')} s): {d['decision'].get('reasoning')}")
                elif typ == "agent_verify":
                    print(f"{ts} AGENTRAN verify: {d['outcome']['summary']}")
                elif typ == "noc_error":
                    print(f"{ts} NOC ERROR {d}")
                if done.is_set():
                    return

    t_start = time.time()
    threading.Thread(target=listen, daemon=True).start()
    c.post(f"{API}/api/interferer", json={"enabled": False})
    c.post(f"{API}/api/agent/clear")
    if not a.skip_baseline:
        print("Interferer off, learning the clean baseline (20 s)...")
        time.sleep(20)
        r = c.post(f"{API}/api/baseline/capture").json()
        print(f"baseline captured from {r.get('reports')} reports")
    time.sleep(8)
    print("CLEAN   ", kpi_line(c))
    c.post(f"{API}/api/noc/auto", json={"enabled": True})
    c.post(f"{API}/api/interferer", json={"enabled": True, "prb_start": a.start, "prb_stop": a.stop,
                                         "inr_db": a.inr})
    print(f"{time.strftime('%H:%M:%S')} JAMMER  on: PRB {a.start}-{a.stop - 1}, INR {a.inr} dB")
    t0 = time.time()
    while not seen.get("noc_done") and time.time() - t0 < a.timeout:
        time.sleep(2)
    print("MITIGATED", kpi_line(c))
    c.post(f"{API}/api/interferer", json={"enabled": False})
    print(f"{time.strftime('%H:%M:%S')} JAMMER  off - waiting for AgentRAN closed loop to release PRBs")
    t1 = time.time()
    while time.time() - t1 < 180:
        time.sleep(5)
        st = c.get(f"{API}/api/state").json()
        if not st["blocklist"].get("ul") and not st["alarm"]:
            break
    print("RESTORED", kpi_line(c))
    c.post(f"{API}/api/noc/auto", json={"enabled": False})
    done.set()
    return 0 if seen.get("noc_done") else 1


if __name__ == "__main__":
    sys.exit(main())
