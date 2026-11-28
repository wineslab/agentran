# AgentRAN × oCUDU × NOC reasoning: UL interference demo

An end-to-end agentic network demo on one machine. It needs no SDR and no model training:

1. A **real 5G SA stack** (oCUDU gNB, srsUE, Open5GS) runs over ZMQ, with a UL channel emulator in between that can inject narrowband interference on any PRB range.
2. **Standard-style counters** come out of the gNB: per-UE UL SINR/MCS/BLER/throughput (oCUDU JSON metrics), plus a new per-PRB UL noise-plus-interference counter (interference over thermal, IoT) from a PHY-tap plugin.
3. A **fault-management monitor** raises an RTWP / UL-interference alarm at carrier level, as an OSS threshold alarm would.
4. The **NOC reasoning agent** from NeMo-Skills (`recipes/noc-reasoning-agent`) works the incident. It uses the recipe's prompt, its 17 tool schemas and its `ran_interference_mitigation` SOP, running on your local **Nemotron-3-Nano vLLM**. Its tools are answered from the **live network** instead of replayed work logs. It localises the interference to PRBs and decides to blank them.
5. Its `apply_configuration` hands the intent to the **AgentRAN PRB interference agent** (BaseAgent/SharedState, MCP tools, Nemotron). That agent picks the UL PRB blocklist under guardrails and pushes it to the **oCUDU scheduler** at runtime (`prb_blocklist_set`). It then verifies the KPIs and keeps supervising in closed loop. When the interferer goes away, it releases the PRBs.

```
 srsUE ──UL──► zmq_interferer.py ──► oCUDU gNB ──JSON metrics (ws :8101)──┐
   ▲            (noise floor +        │  PHY tap: per-PRB N+I (udp :55555)─┼─► E2-like shim :8180 ──► alarm monitor
   └────DL──────  narrowband jammer)  │                                    │        ▲    │                 │
                                      └◄── prb_blocklist_set (ws :8101) ◄──┘        │    │ KPMs            ▼ incident
                                                                                    │    ▼          NOC reasoning agent
                                                         MCP (mcp_ocudu.py) ◄── AgentRAN PRB       (recipe prompt + SOP
                                                                                interference agent ◄── + live tools)
                                                                                    ▲  apply_configuration (intent)
                                                    Nemotron-3-Nano-30B-A3B (vLLM :8000) used by both agents
```

## What is where

| Path | What |
| --- | --- |
| `~/agentran_demo/ocudu` | Fresh clone of `gitlab.com/ocudu/ocudu` (commit `ea1f0fe`) with the demo changes, built in `build/`. Your `~/ocudu202604` and `~/ocudu202608` trees are not touched. |
| `ocudu_patches/0001-…patch` | The oCUDU changes as a patch (apply on `ea1f0fe`) |
| `configs/` | gNB (ZMQ FDD n3 20 MHz), srsUE, Open5GS env and a trimmed `open5gs-5gc.yml` |
| `docker/` | Compose project `agentran-ocudu`: core (`agentran_5gc`, net `agentran_ran` 10.63.1.0/24), iperf3 sink, srsUE runtime container |
| `interference/zmq_interferer.py` | UL channel emulator / ZMQ broker with REST control (:8190) and a per-PRB spectrum view |
| `e2/ocudu_e2_shim.py` | E2-like shim: metrics websocket + PHY-tap UDP → REST KPMs, IoT baseline, control → remote commands |
| `agentran_ocudu/interference_agent.py` | AgentRAN PRB interference agent (closed loop / on demand) |
| `agentran_ocudu/mcp_ocudu.py` | MCP server with the oCUDU control tools (counterpart of `mcp_local_UL.py`) |
| `agentran_ocudu/noc_live.py` | NOC agent: recipe prompt, tools and SOP, live tool backends |
| `agentran_ocudu/alarm_monitor.py` | RTWP / UL-interference alarm, KPI baseline |
| `agentran_ocudu/demo_server.py`, `static/index.html` | Orchestrator + dashboard (:7870) |
| `scripts/ran.sh`, `scripts/demo.sh` | Start/stop the RAN, and the whole demo |
| `scripts/llm.sh` | Start/stop Nemotron in vLLM (`up/down/status/logs/wait`), launched as in the MWC27 orchestrator (container `edge_llm`); ready in about 75 s |
| `scripts/scenario_ul_interference.py` | Scripted, unattended run of the scenario |

### oCUDU changes (fresh clone only)

* `include/ocudu/scheduler/sched_prb_blocklist.h`: a lock-free, per-cell UL/DL PRB blocklist (atomics).
* `lib/scheduler/ue_scheduling/intra_slice_scheduler.cpp`: blocked PRBs are marked as used when the UE PDSCH/PUSCH grants are built. Common channels (SSB, SIB, RAR, Msg3, PUCCH, fallback) are unaffected.
* `apps/units/flexible_o_du/o_du_high/du_high/commands/du_high_remote_commands.*`, `o_du_high_unit_factory.cpp`: two new remote-control commands:
  * `{"cmd":"prb_blocklist_set","cell_index":0,"direction":"ul","ranges":[[20,36]]}` (ranges are `[start, stop)` CRBs; `[]` clears)
  * `{"cmd":"prb_blocklist_get"}`
* `plugins/prb_interference_tap/`: a PHY tap (oCUDU's existing `phy_tap` plugin hook, enabled with `expert_phy.enable_phy_tap`). Every received UL slot, it averages the RE power per PRB over the REs that carry no PUSCH/PUCCH. A ±6 PRB guard around PUSCH excludes UE in-band emission. It reports per-PRB N+I, max N+I and RSSI every 500 ms as JSON over UDP.

## Running it

Prerequisites (already set up on this machine): the oCUDU build above, `~/srsRAN_4G/build` (srsUE), Docker, the venv `~/.venvs/agentran-demo`, and the Nemotron model under `~/LLMModelsHW/ai_models/hub`. No sudo is needed: srsUE runs in a privileged container.

```bash
cd ~/agentran/ocudu_demo
scripts/demo.sh start          # vLLM via scripts/llm.sh (if down, ~75 s), core, gNB, interferer, srsUE + UL iperf3, shim, dashboard
# browser: http://127.0.0.1:7870   (remote: ssh -L 7870:localhost:7870 <user>@<server>)
```

In the dashboard:

1. With the interferer **off**, wait about 20 s and press **Capture clean baseline**. You only need to do this once; it is stored in `~/agentran_demo/state/prb_baseline.json`. Recapture it if you change gNB or UE settings.
2. Press **Interferer ON** (default PRB 20-35, INR 25 dB). UL SINR drops from about 26 to 14 dB, MCS from 28 to about 15, and BLER rises to about 45%. The IoT bars light up on PRBs 20-35, and after a 6 s persistence filter the alarm is raised.
3. Press **Run NOC agent**, or tick *auto-run on alarm*. The trace shows each turn: the model's reasoning, each tool call and its live answer, the hand-over to AgentRAN, verification, and the close code.
4. AgentRAN's decision appears on the right, with its reasoning. The blocked PRBs are shaded in the IoT chart, and the KPIs recover to SINR about 27 dB, BLER 0% and MCS 28.
5. Press **Interferer OFF**. AgentRAN is now in closed loop. Within about 20-40 s it sees that the blocked PRBs are clean, releases them, and the alarm clears.

Unattended: `scripts/scenario_ul_interference.py` (add `--start/--stop/--inr` to move the interferer).
Stop: `scripts/demo.sh stop` (core and vLLM stay up), or `scripts/demo.sh stop all`.

Ports: vLLM 8000, gNB remote control 8101, shim 8180, interferer 8190, dashboard 7870, ZMQ 4000/4001/4101, tap UDP 55555.

## Notes and limitations

* **NOC recipe reuse.** The recipe is read in place from `NOC_RECIPE_DIR`, and nothing in it is modified. Two additions on the demo side:
  * `apply_configuration` gets an optional free-text `parameters` argument.
  * The system prompt asks for a short resolution summary before the close code.

  All 17 tools are answered from live data or simple site facts. Write actions other than configuration through the RAN controller are denied.
* **The counter is computed, not from a vendor OSS.** It is the per-PRB equivalent of the RTWP / "UL interference power per PRB" counters. The values are shown in dBm with a fixed calibration offset (`--cal-dbm` in the shim). The useful quantity is IoT: the rise over the per-PRB clean baseline.
* **srsUE emits static narrowband spurs** (around PRBs 3, 5 and 69-71) and some in-band emission next to its PUSCH. The per-PRB baseline (IoT) and the tap's ±6 PRB PUSCH guard absorb this.
* **A secondary rise appears while the cell is jammed.** With the interferer on and the UE degraded (full buffer, low MCS), PRBs around 40-46 also rise by about 10-11 dB. A wider guard (10 PRBs) did not remove it, and I did not find its root cause. The "interfered PRB" threshold is therefore 12 dB, in the alarm monitor, the AgentRAN agent and the NOC tools. The real interferer sits at about +24 dB. Weaker interferers (INR below about 15 dB) may therefore not be flagged.
* **ZMQ runs slower than real time** (about 0.35×), so "seconds" in the KPIs are wall-clock seconds, not air-interface time.
* **LLM start-up.** `scripts/llm.sh` uses the same launch as `~/MWC27/ochestrator/scripts/llm.sh`: the same container name `edge_llm`, so the two demos share one server; 45 % of GPU memory; 32k context; prefix caching. It does not use the recipe's `serve_nemotron_vllm.sh`. That script sets `VLLM_USE_FLASHINFER_MOE_FP8=1`, which on this GPU (SM90, no TRT-LLM MoE backend) spends about 30 minutes JIT-compiling FlashInfer MoE kernels before the server starts.
* **First srsUE start in a fresh state directory is slow** (several minutes of FFTW planning). The wisdom is cached in `~/agentran_demo/state/ue_home`.
* **Open5GS config is trimmed.** The fresh clone's `open5gs-5gc.yml` advertises extra TACs and S-NSSAIs, and srsUE (srsRAN_4G) cannot unpack the resulting Registration Accept. `configs/open5gs-5gc.yml` is trimmed to TAC 7 / SST 1, which matches your older working setup. The DNN is `internet`.
