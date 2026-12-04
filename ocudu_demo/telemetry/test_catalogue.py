"""Classification and lookup tests on synthetic KPM reports. Run: python -m telemetry.test_catalogue

Role in the demo: the alarm the NOC agent receives (and therefore the SOP it follows) is chosen by catalogue.yaml
rules, not by the LLM. These tests pin that behaviour without a running RAN: each test builds a synthetic shim
snapshot for one situation (clean carrier, narrowband jammer with/without impact, mitigated jammer, wideband rise,
bad UL without interference, over-wide blocklist) and asserts which alarm type and severity it must produce.
"""

from telemetry import catalogue as cat

N = 106  # PRBs of the demo's 20 MHz / 15 kHz carrier
# healthy-cell KPI baseline, as the alarm monitor would have learned it before the fault
BASE = {"ul_sinr_db": 25.3, "ul_mcs": 28, "ul_bler_pct": 0.0, "rtwp_dbm": -60.5, "noise_floor_dbm": -80.6}


def report(iot, ue=None, blocklist=None, learned=True, thr=12.0):
    """Synthetic KPM report shaped like the shim's /kpm/snapshot, built from a per-PRB IoT list.

    Derives the elevated PRB ranges the same way the shim does (IoT > thr, contiguous runs), so the rules see
    realistic input. `ue` overrides the UE KPIs, `blocklist` the current UL blocklist, `learned` whether the
    per-PRB baseline exists.
    """
    elevated = [i for i, v in enumerate(iot) if v > thr]
    ranges = []
    for i in elevated:
        if ranges and ranges[-1][1] == i:
            ranges[-1][1] = i + 1
        else:
            ranges.append([i, i + 1])
    return {
        "prb_interference": {
            "baseline": "per-PRB learned" if learned else "cell-wide median",
            "iot_db": iot, "elevated_prb_ranges": ranges, "elevated_prb_count": len(elevated),
            "elevated_ranges_detail": [{"prbs": f"{a}-{b - 1}", "start": a, "stop": b} for a, b in ranges],
            "mean_iot_db": round(sum(max(0, v) for v in iot) / len(iot), 2),
            "rtwp_dbm": -60.5 + (3 if sum(iot) / len(iot) > 3 else 0.5), "noise_floor_dbm_per_prb": -80.6,
        },
        "ues": {"1": ue or {"ul_sinr_db": 25.3, "ul_bler_pct": 0.0, "ul_mcs": 28}},
        "blocklist": {"ul": blocklist or []},
    }


def types(rep):
    """{(alarm type, severity)} that classify() raises for a report against the healthy BASE."""
    return {(a["type"], a["severity"]) for a in cat.classify(rep, BASE)}


def test_clean():
    """A clean carrier must raise nothing (no false alarms on srsUE spurs once the baseline is learned)."""
    assert types(report([0.2] * N)) == set()


def test_narrowband_with_impact():
    """Jammer on PRBs 20-35 hurting the UE -> narrowband UL interference RAN-003, MAJOR: the demo's main case."""
    iot = [0.3] * N
    iot[20:36] = [25.0] * 16
    got = types(report(iot, ue={"ul_sinr_db": 13.8, "ul_bler_pct": 41.0, "ul_mcs": 13}))
    assert got == {("RAN-003", "MAJOR")}, got


def test_narrowband_mitigated_is_minor():
    """Same jammer after AgentRAN blanked 20-35 and the KPIs recovered -> still RAN-003 but MINOR."""
    iot = [0.3] * N
    iot[20:36] = [25.0] * 16
    got = types(report(iot, ue={"ul_sinr_db": 25.8, "ul_bler_pct": 0.0, "ul_mcs": 28}, blocklist=[[20, 36]]))
    assert got == {("RAN-003", "MINOR")}, got


def test_wideband_is_rtwp_not_narrowband():
    """Uniform rise over the whole carrier -> wideband RTWP alarm RAN-004, not RAN-003 (blanking would not help)."""
    got = types(report([8.0] * N, ue={"ul_sinr_db": 17.5, "ul_bler_pct": 12.0, "ul_mcs": 18}))
    assert got == {("RAN-004", "MAJOR")}, got


def test_bad_ul_without_interference():
    """Poor UL quality with a clean spectrum -> service alarm SVC-005, so interference is correctly ruled out."""
    got = types(report([0.1] * N, ue={"ul_sinr_db": 12.0, "ul_bler_pct": 25.0, "ul_mcs": 9}))
    assert got == {("SVC-005", "MINOR")}, got


def test_wide_blocklist_flags_prb_availability_even_without_baseline():
    """Blanking too many PRBs is itself flagged (RAN-018), even before a baseline exists."""
    got = types(report([0.1] * N, blocklist=[[10, 50]], learned=False))
    assert got == {("RAN-018", "MINOR")}, got


def test_no_baseline_no_iot_alarms():
    """IoT-based alarms must stay silent until the per-PRB baseline has been learned."""
    iot = [0.3] * N
    iot[20:36] = [25.0] * 16
    assert types(report(iot, ue={"ul_sinr_db": 13.8, "ul_bler_pct": 41.0}, learned=False)) == set()


def test_evidence_names_the_matched_conditions():
    """The alarm carries readable evidence and selects the recipe SOP the NOC agent will follow."""
    iot = [0.3] * N
    iot[20:36] = [25.0] * 16
    a = cat.classify(report(iot, ue={"ul_sinr_db": 13.8, "ul_bler_pct": 41.0, "ul_mcs": 13}), BASE)[0]
    assert any(e.startswith("max_interfered_range_prbs = 16 >= 3") for e in a["evidence"]), a["evidence"]
    assert a["sop"] == "ran_interference_mitigation"


def test_catalogue_is_consistent():
    """Every counter an alarm type refers to exists, and every role name is known."""
    for tid, a in cat.CAT["alarm_types"].items():
        for role, ids in a["counters"].items():
            assert role in cat.ROLES, (tid, role)
            for cid in ids:
                assert cid in cat.CAT["counters"], (tid, cid)


def test_find_counters():
    """Lookup by alarm type and by free-text symptom returns the expected counters / types."""
    r = cat.find_counters("RAN-003")
    assert [c["id"] for c in r["counters"]["confirm"]] == ["interfered_prb_ranges", "carrier_iot", "rtwp"]
    s = cat.find_counters(symptom="uplink interference on some PRBs")
    assert "RAN-003" in s["alarm_types"] and s["counters"], s


if __name__ == "__main__":
    # minimal runner, so the tests need no pytest
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print("ok  ", t.__name__)
    print(f"{len(tests)} passed")
