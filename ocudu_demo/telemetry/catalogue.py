"""Counter / alarm catalogue logic: classification (counters -> alarm type) and correlation (alarm -> counters).

Deterministic and testable; the knowledge itself lives in catalogue.yaml. Used by:
  * alarm_monitor.py   classify() on every pushed KPM report
  * noc_live.py        correlate() behind the NOC recipe tools (query_alarm, query_rf_status, query_performance, ...)
  * mcp_telemetry.py   the same functions as MCP tools for any agent
"""

from __future__ import annotations

import os
import re
import statistics
import time
from pathlib import Path

import httpx
import yaml

HERE = Path(__file__).resolve().parent
SHIM = os.environ.get("OCUDU_SHIM_URL", "http://127.0.0.1:8180")
IOT_THRESHOLD_DB = 12.0
ROLES = ("confirm", "localise", "impact", "rule_out", "mitigation")
ROLE_TITLE = {"confirm": "Confirms the alarm", "localise": "Localises the problem", "impact": "Service impact",
              "rule_out": "Rules out other causes", "mitigation": "Mitigation state"}


def load(path: str | os.PathLike | None = None) -> dict:
    with open(path or HERE / "catalogue.yaml") as f:
        return yaml.safe_load(f)


CAT = load()


# ------------------------------------------------------------------------------------------------ features
def _first_ue(snap: dict) -> dict:
    ues = list((snap.get("ues") or {}).values())
    return ues[0] if ues else {}


def features(snap: dict, baseline: dict | None = None) -> dict:
    """Numbers the detection rules are written against. baseline: healthy-cell values kept by the monitor
    ({"ul_sinr_db", "ul_mcs", ..., "rtwp_dbm", "noise_floor_dbm"})."""
    baseline = baseline or {}
    prb = snap.get("prb_interference") or {}
    ue = _first_ue(snap)
    iot = [v for v in (prb.get("iot_db") or []) if v is not None]
    ranges = prb.get("elevated_ranges_detail") or []
    blk = (snap.get("blocklist") or {}).get("ul", [])
    f = {
        "baseline_learned": prb.get("baseline") == "per-PRB learned",
        "ue_connected": bool(ue),
        "max_interfered_range_prbs": max((r["stop"] - r["start"] for r in ranges), default=0),
        "interfered_prbs": prb.get("elevated_prb_count") or 0,
        "carrier_iot_db": prb.get("mean_iot_db"),
        "elevated_3db_fraction": (sum(1 for v in iot if v > 3) / len(iot)) if iot else 0.0,
        "rtwp_dbm": prb.get("rtwp_dbm"),
        "rtwp_rise_db": None,
        "noise_floor_rise_db": None,
        "ul_sinr_db": ue.get("ul_sinr_db"),
        "ul_bler_pct": ue.get("ul_bler_pct"),
        "ul_mcs": ue.get("ul_mcs"),
        "ul_sinr_drop_db": None,
        "ue_on_interfered_pct": prb.get("ue_on_interfered_pct"),
        "ul_blocked_prbs": sum(b - a for a, b in blk),
    }
    if f["rtwp_dbm"] is not None and baseline.get("rtwp_dbm") is not None:
        f["rtwp_rise_db"] = round(f["rtwp_dbm"] - baseline["rtwp_dbm"], 2)
    if prb.get("noise_floor_dbm_per_prb") is not None and baseline.get("noise_floor_dbm") is not None:
        f["noise_floor_rise_db"] = round(prb["noise_floor_dbm_per_prb"] - baseline["noise_floor_dbm"], 2)
    if f["ul_sinr_db"] is not None and baseline.get("ul_sinr_db") is not None:
        f["ul_sinr_drop_db"] = round(baseline["ul_sinr_db"] - f["ul_sinr_db"], 2)
    f["service_impact"] = bool(ue) and ((f["ul_bler_pct"] or 0) > 10 or (f["ul_sinr_drop_db"] or 0) > 5)
    return f


# ------------------------------------------------------------------------------------------------ rules
_OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
        "==": lambda a, b: a == b, "!=": lambda a, b: a != b}


def eval_rule(rule: dict, f: dict, trace: list | None = None) -> bool:
    """all / any / leaf {feature, op, value}. A leaf on a missing feature is false. trace collects the leaves
    that decided the result, as readable strings."""
    if "all" in rule:
        sub = [eval_rule(r, f, trace) for r in rule["all"]]
        return all(sub)
    if "any" in rule:
        local = []
        ok = False
        for r in rule["any"]:
            t = []
            if eval_rule(r, f, t):
                ok = True
                local += t
        if trace is not None:
            trace += local if ok else [f"none of: {', '.join(_leaf_txt(r, f) for r in rule['any'] if 'feature' in r)}"]
        return ok
    v = f.get(rule["feature"])
    ok = v is not None and _OPS[rule["op"]](v, rule["value"])
    if trace is not None:
        trace.append(_leaf_txt(rule, f) + ("" if ok else " (not met)"))
    return ok


def _leaf_txt(r: dict, f: dict) -> str:
    v = f.get(r.get("feature"))
    v = round(v, 2) if isinstance(v, float) else v
    return f"{r.get('feature')} = {v} {r.get('op')} {r.get('value')}"


def classify(snap: dict, baseline: dict | None = None, cat: dict | None = None) -> list[dict]:
    """Every alarm type whose detection rule matches the report, with severity and the evidence that matched."""
    cat = cat or CAT
    f = features(snap, baseline)
    out = []
    for tid, a in cat["alarm_types"].items():
        if a.get("needs_baseline", True) and not f["baseline_learned"]:
            continue
        trace: list = []
        if not eval_rule(a["detect"], f, trace):
            continue
        sev = a["severity"].get("default", "MINOR")
        for name, rule in a["severity"].items():
            if name != "default" and eval_rule(rule, f):
                sev = name
                break
        out.append({"type": tid, "name": a["name"], "problem_code": a["problem_code"], "sop": a["sop"],
                    "severity": sev, "probable_causes": a.get("probable_causes", []), "evidence": trace,
                    "raise_after_s": a.get("raise_after_s", 6), "clear_after_s": a.get("clear_after_s", 20)})
    return out


# ------------------------------------------------------------------------------------------------ lookup
def find_counters(alarm_type: str = "", symptom: str = "", cat: dict | None = None) -> dict:
    """Counters to check for an alarm type (grouped by role), or the best keyword matches for a free-text symptom."""
    cat = cat or CAT
    C = cat["counters"]
    if alarm_type:
        a = cat["alarm_types"].get(alarm_type)
        if not a:
            return {"error": f"unknown alarm type {alarm_type}", "known": list(cat["alarm_types"])}
        return {"alarm_type": alarm_type, "name": a["name"], "sop": a["sop"],
                "probable_causes": a.get("probable_causes", []),
                "counters": {role: [{"id": c, **_meta(C[c])} for c in a["counters"].get(role, [])]
                             for role in ROLES if a["counters"].get(role)}}
    syn = {"uplink": "ul", "downlink": "dl", "throughput": "thp", "noise": "noise", "jammer": "interferer"}
    words = set()
    for w in re.findall(r"[a-z0-9]+", symptom.lower()):
        if len(w) > 1:
            words |= {w, syn.get(w, w)}
    scored = []
    for i, (cid, c) in enumerate(C.items()):
        text = " ".join(str(c.get(k, "")) for k in ("name", "description")).lower() + " " + cid.replace("_", " ")
        toks = set(re.findall(r"[a-z0-9]+", text))
        s = len(words & toks)
        if s:
            scored.append((-s, i, cid))
    scored.sort()
    types = []
    for i, (tid, a) in enumerate(cat["alarm_types"].items()):
        toks = set(re.findall(r"[a-z0-9]+", (a["name"] + " " + " ".join(a.get("probable_causes", []))).lower()))
        s = len(words & toks) + 2 * len(words & set(a.get("keywords", [])))
        if s:
            types.append((-s, i, tid))
    types.sort()
    return {"symptom": symptom, "alarm_types": [t for *_, t in types[:3]],
            "counters": [{"id": cid, **_meta(C[cid])} for *_, cid in scored[:8]]}


def _meta(c: dict) -> dict:
    return {k: c[k] for k in ("name", "unit", "scope", "source", "description", "related_3gpp") if k in c}


def _get(snap: dict, path: str):
    root, _, key = path.partition(".")
    base = {"ue": _first_ue(snap), "prb": snap.get("prb_interference") or {}, "cell": snap.get("cell") or {},
            "blocklist": snap.get("blocklist") or {}}.get(root, {})
    return base.get(key)


# ------------------------------------------------------------------------------------------------ live fetch
async def _fetch(http: httpx.AsyncClient, window: float, history_s: float):
    snap = (await http.get(f"{SHIM}/kpm/snapshot", params={"window": window, "threshold_db": IOT_THRESHOLD_DB})).json()
    try:
        snap["blocklist"] = (await http.get(f"{SHIM}/control/blocklist")).json()
    except Exception:  # noqa: BLE001
        snap["blocklist"] = {}
    hist = (await http.get(f"{SHIM}/kpm/history", params={"seconds": history_s})).json() if history_s else {}
    return snap, hist


def _value(cid: str, c: dict, snap: dict, hist: dict):
    comp = c.get("computed")
    if comp == "blocked_prbs":
        return sum(b - a for a, b in (snap.get("blocklist") or {}).get("ul", []))
    if comp == "temporal":
        return temporal_pattern(hist, (snap.get("prb_interference") or {}).get("elevated_prb_ranges") or [])
    return _get(snap, c["path"]) if "path" in c else None


def _before(cid: str, c: dict, hist: dict, onset: float | None):
    """Mean of the counter over [onset - 40 s, onset - 5 s] from the shim history, when the history has it."""
    if onset is None:
        return None
    lo, hi = onset - 40, onset - 5
    if c.get("history"):
        vals = [r[c["history"]] for r in hist.get("kpm", []) if lo <= r["t"] <= hi
                and isinstance(r.get(c["history"]), (int, float))]
        return round(statistics.mean(vals), 2) if vals else None
    rows = [r for r in hist.get("prb", []) if lo <= r["t"] <= hi]
    if cid == "rtwp":
        vals = [r["rtwp_dbm"] for r in rows if r.get("rtwp_dbm") is not None]
        return round(statistics.mean(vals), 2) if vals else None
    if cid == "noise_floor":
        vals = [statistics.median([v for v in r["ni_dbm"] if v is not None]) for r in rows if r.get("ni_dbm")]
        return round(statistics.mean(vals), 2) if vals else None
    return None


def _status(c: dict, now, before) -> str:
    n = c.get("normal")
    if not n or now is None or isinstance(now, str):
        return "info"
    (rule, lim), = n.items()
    if rule == "empty":
        ok = not now
    elif rule == "max_below":
        vals = [v for v in now if v is not None]
        ok = (max(vals) if vals else 0) < lim
    elif rule == "below":
        ok = now < lim
    elif rule in ("rise_db_below", "drop_db_below", "drop_below", "drop_pct_below"):
        if before is None:
            return "info"
        if rule == "rise_db_below":
            ok = now - before < lim
        elif rule == "drop_pct_below":
            ok = before <= 0 or 100 * (before - now) / before < lim
        else:
            ok = before - now < lim
    else:
        return "info"
    return "normal" if ok else "DEVIATES"


def _short(cid: str, v):
    if isinstance(v, list) and v and isinstance(v[0], (int, float, type(None))) and len(v) > 12:
        return profile_txt(v, 4 if cid == "prb_iot_profile" else 8, 100 if cid == "pusch_prb_usage" else 1)
    if isinstance(v, float):
        return round(v, 2)
    return v


def profile_txt(vals: list, bin_size: int = 4, scale: float = 1.0) -> str:
    parts = []
    for s in range(0, len(vals), bin_size):
        chunk = [v for v in vals[s:s + bin_size] if v is not None]
        parts.append(f"{s}-{min(s + bin_size, len(vals)) - 1}:{round(scale * statistics.mean(chunk), 1) if chunk else 'na'}")
    return " ".join(parts)


async def get_counters(ids: list[str], window: float = 10.0, onset: float | None = None,
                       http: httpx.AsyncClient | None = None, cat: dict | None = None) -> dict:
    cat = cat or CAT
    own = http is None
    http = http or httpx.AsyncClient(timeout=20)
    try:
        snap, hist = await _fetch(http, window, 180)
    finally:
        if own:
            await http.aclose()
    out = {}
    for cid in ids:
        c = cat["counters"].get(cid)
        if not c:
            out[cid] = {"error": "unknown counter"}
            continue
        now = _value(cid, c, snap, hist)
        before = _before(cid, c, hist, onset)
        out[cid] = {"name": c["name"], "unit": c.get("unit"), "value": _short(cid, now), "before_onset": before,
                    "status": _status(c, now, before)}
    return {"window_s": window, "onset_ts": onset, "counters": out}


async def correlate(alarm_type: str, onset: float | None = None, window: float = 10.0,
                    http: httpx.AsyncClient | None = None, cat: dict | None = None) -> dict:
    """Fetch every counter mapped to the alarm type and report, per role, which ones deviate."""
    cat = cat or CAT
    a = cat["alarm_types"].get(alarm_type)
    if not a:
        return {"error": f"unknown alarm type {alarm_type}"}
    ids = [c for role in ROLES for c in a["counters"].get(role, [])]
    got = await get_counters(ids, window, onset, http, cat)
    roles = {}
    for role in ROLES:
        cs = a["counters"].get(role, [])
        if cs:
            roles[role] = {cid: got["counters"][cid] for cid in cs}
    dev = {role: [cid for cid, v in d.items() if v["status"] == "DEVIATES"] for role, d in roles.items()}
    verdict = []
    if roles.get("confirm"):
        verdict.append(f"confirm: {len(dev['confirm'])}/{len(roles['confirm'])} deviate")
    if roles.get("impact"):
        verdict.append(f"impact: {', '.join(dev['impact']) or 'none'}")
    if roles.get("rule_out"):
        verdict.append("rule-out counters " + ("all normal" if not dev["rule_out"] else f"deviating: {', '.join(dev['rule_out'])}"))
    return {"alarm_type": alarm_type, "name": a["name"], "onset_ts": onset, "window_s": window,
            "roles": roles, "deviating": dev, "verdict": "; ".join(verdict)}


def correlation_txt(res: dict, roles=ROLES) -> str:
    """Readable form for the NOC tools."""
    if "error" in res:
        return res["error"]
    lines = []
    for role in roles:
        d = res["roles"].get(role)
        if not d:
            continue
        lines.append(f"[{ROLE_TITLE[role]}]")
        for cid, v in d.items():
            b = f" (before onset {v['before_onset']})" if v.get("before_onset") is not None else ""
            st = "" if v["status"] == "info" else f"  -> {v['status']}"
            lines.append(f"  {v['name']} [{v.get('unit')}]: {v['value']}{b}{st}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ temporal
def temporal_pattern(hist: dict, ranges: list) -> str:
    """Onset and constant vs intermittent behaviour of the interfered PRBs (500 ms reports)."""
    if not ranges:
        return "n/a (no PRB range above the threshold)"
    series = []
    for h in hist.get("prb", []):
        if not h.get("iot_db"):
            continue
        vals = [h["iot_db"][i] for a, b in ranges for i in range(a, b) if h["iot_db"][i] is not None]
        if vals:
            series.append((h["t"], statistics.mean(vals)))
    if len(series) < 5:
        return "insufficient history"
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
