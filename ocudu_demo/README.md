# AgentRAN × oCUDU × NOC reasoning: UL interference demo

An end-to-end agentic network demo on one machine. It needs no SDR and no model training:

1. A **real 5G SA stack** (oCUDU gNB, srsUE, Open5GS) runs over ZMQ, with a UL channel emulator in between that can inject narrowband interference on any PRB range.
2. **Standard-style counters** come out of the gNB: per-UE UL SINR/MCS/BLER/throughput (oCUDU JSON metrics), plus a new per-PRB UL noise-plus-interference counter (interference over thermal, IoT) from a PHY-tap plugin.
3. A **fault-management monitor** raises an RTWP / UL-interference alarm at carrier level, as an OSS threshold alarm would. The shim pushes it a KPM report every second over a subscription (websocket `/kpm/subscribe`, in the style of an E2SM-KPM REPORT subscription), and the monitor checks the thresholds on each report.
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
| `agentran_ocudu/alarm_monitor.py` | Classifies every pushed KPM report (1 s period, 8 s window) into alarm types with the catalogue's detection rules; raise / clear lifecycle per type; KPI baseline |
| `telemetry/catalogue.yaml` | Counter and alarm catalogue: what each counter means and where it comes from; per alarm type the detection rule, problem code, probable causes, SOP and the counters to check by role |
| `telemetry/catalogue.py` | Deterministic logic over the catalogue: `classify` (counters → alarm type), `find_counters`, `get_counters`, `correlate` (alarm → counters, compared with the value before the onset) |
| `telemetry/mcp_telemetry.py` | The same functions as a read-only MCP server for any agent |
| `telemetry/test_catalogue.py` | Classification and lookup tests on synthetic reports (`python -m telemetry.test_catalogue`) |
| `agentran_ocudu/demo_server.py`, `static/` | Orchestrator + dashboard (:7870): overview, NOC-agent page, AgentRAN page, message flow |
| `scripts/ran.sh`, `scripts/demo.sh` | Start/stop the RAN, and the whole demo |
| `scripts/llm.sh` | Start/stop Nemotron in vLLM (`up/down/status/logs/wait`), launched as in the MWC27 orchestrator (container `edge_llm`); ready in about 75 s |
| `scripts/scenario_ul_interference.py` | Scripted, unattended run of the scenario |
| `docs/agentran-interference-loop.html` | Interactive explainer: components, the per-PRB interference counter, the PRB blocklist and a message-by-message replay of a verified run (open in a browser) |
| `docs/agentran-demo-code-map.html` | Code map for maintainers: what is new or reused (oCUDU, AgentRAN, NOC recipe), processes, main functions with line numbers, call paths, decision logic, data contracts and how to extend each part |

### oCUDU changes (fresh clone only)

* `include/ocudu/scheduler/sched_prb_blocklist.h`: a lock-free, per-cell UL/DL PRB blocklist (atomics).
* `lib/scheduler/ue_scheduling/intra_slice_scheduler.cpp`: blocked PRBs are marked as used when the UE PDSCH/PUSCH grants are built. Common channels (SSB, SIB, RAR, Msg3, PUCCH, fallback) are unaffected.
* `apps/units/flexible_o_du/o_du_high/du_high/commands/du_high_remote_commands.*`, `o_du_high_unit_factory.cpp`: two new remote-control commands:
  * `{"cmd":"prb_blocklist_set","cell_index":0,"direction":"ul","ranges":[[20,36]]}` (ranges are `[start, stop)` CRBs; `[]` clears)
  * `{"cmd":"prb_blocklist_get"}`
* `plugins/prb_interference_tap/`: a PHY tap (oCUDU's existing `phy_tap` plugin hook, enabled with `expert_phy.enable_phy_tap`). Every received UL slot it measures noise plus interference (N+I) per PRB, and it reports per-PRB N+I, max N+I, RSSI and the **PUSCH usage map** every 500 ms as JSON over UDP. N+I is measured in two places:
  * On PRBs without PUSCH or PUCCH: the mean RE power. A ±2 PRB guard next to a PUSCH allocation keeps the UE's own in-band emission out.
  * Inside the UE's PUSCH allocation: the empty DM-RS REs. oCUDU leaves both DM-RS CDM groups without data, so in DM-RS symbols the odd subcarriers of a single-port PUSCH carry no signal, only N+I. Interference is therefore measured even when the UE uses every PRB.
  * The PUSCH usage map (`pusch_use`) is the fraction of UL slots in which each PRB carried PUSCH. It shows where the scheduler put the UE.

## Counters and alarms: the catalogue

Knowledge about counters lives in one versioned file, `telemetry/catalogue.yaml`, and is used in two directions:

* **Counters → alarm type (classification)** happens in the fault-management layer.
  * The alarm monitor runs every alarm type's detection rule on each pushed KPM report.
  * A match must persist (6 s for RAN-003) before an alarm is raised. Each type clears on its own timer.
  * The alarm carries its problem code, probable causes, the SOP to use and the rule conditions that matched.
  * The NOC agent therefore gets a classified alarm, and the alarm type selects the SOP. It is no longer fixed by `NOC_FAULT_CATEGORY`.
* **Alarm type → counters (correlation)** is used when the NOC agent investigates.
  * The recipe tools `query_rf_status`, `query_performance` and `query_resource_health` no longer return hand-picked counters.
  * They call `catalogue.correlate()` for the active alarm type. It fetches the mapped counters and compares each with its value in the 35 s before the onset. It returns them grouped by role:

    | Role | What the counters show | Tool that returns them |
    |---|---|---|
    | confirm, localise | Interfered PRB ranges, temporal pattern, where the UE is scheduled | `query_rf_status` |
    | impact | SINR, MCS, BLER, throughput, buffer | `query_performance` |
    | rule out | DL quality, UE power headroom, TA, scheduler health | `query_resource_health` |
    | mitigation | Current blocklist | `query_rf_status` |

  * The hand-over to AgentRAN carries that evidence (interfered ranges, temporal pattern, UE share on them). AgentRAN checks it against its own live counters.

Alarm types in the catalogue today:

| Type | Detects | SOP | Can be triggered in this setup |
|---|---|---|---|
| RAN-003 | Narrowband UL interference: ≥ 3 contiguous PRBs with IoT > 12 dB, plus a carrier IoT rise or service impact | `ran_interference_mitigation` | Jammer on a PRB range |
| RAN-004 | Wideband RTWP rise: ≥ 60 % of PRBs above 3 dB IoT and carrier IoT > 3 dB, with no narrowband range | `ran_high_rtwp_resolution` | Jammer over the whole carrier at moderate INR |
| SVC-005 | UL quality degraded without any IoT rise (coverage, UE power, device) | `ran_device_issue_resolution` | Not reproducible over ZMQ (unit tests only) |
| RAN-018 | ≥ 27 UL PRBs blocked for 5 min | `ran_prb_availability_resolution` | A wide or forgotten blocklist |

To add an alarm type, add its rule, SOP and counters to the YAML and add a test case. No code change is needed unless it needs a new feature in `catalogue.features()`.

## The NOC agent's 17 tools

The tool **schemas** are the recipe's own (`prompts/prompt_incident.yaml`). The **answers** are implemented in this demo, in `LiveTools` in `agentran_ocudu/noc_live.py`, with one method `t_<tool>` per tool. A call goes this path:

1. `recipe_tools(capabilities)` loads the schemas. It builds `apply_configuration`'s `config_type` enum and description from the RAN controller's capabilities, which are discovered per incident (below). It also adds a free-text `parameters` argument.
2. `run_noc_session()` sends them to Nemotron.
3. `LiveTools.call()` dispatches each tool call to `t_<tool>`.
4. `demo_server.py` creates `LiveTools` with the alarm monitor, the AgentRAN agent and the dashboard event bus.

No tool answer is written by an LLM. Only `apply_configuration` triggers LLM reasoning, and it is AgentRAN's.

### How a tool call gets from the LLM to `noc_live.py`

The LLM never runs a tool. It only writes text naming a tool and its arguments. vLLM turns that text into a structured call and returns it in the HTTP response. Our code then runs the function. vLLM never sees `noc_live.py`, only the JSON schemas.

```
 demo_server.py (our Python process)                     vLLM (container edge_llm, :8000)
 run_noc_session()
   llm.chat(messages, tools)   ── POST /v1/chat/completions ──►  model writes
                                                                 <tool_call><function=query_alarm>...
                                                                 tool-call parser -> JSON
                               ◄── response ──────────────────  {"tool_calls":[{"name":"query_alarm",
                                                                   "arguments":"{...}"}]}
   LiveTools.call("query_alarm", args)        the connector
     getattr(self, "t_query_alarm")           name string -> Python method
     await t_query_alarm(**args)              runs here (alarm monitor, shim, catalogue)
   messages.append({"role": "tool", ...})
   llm.chat(messages, tools)   ── next request, whole conversation ──►  ...
```

1. **The model sees schemas, not code.** Every request (`llm.chat()` in `llm.py`) sends the system prompt, the user prompt with the incident and the SOP text, and `tools=[…]`, the 17 JSON schemas. Nemotron's chat template renders the schemas into the prompt. The SOP's "Tools Used: query_alarm()" lines are plain text. The model links them to the schemas **by name only**, so an SOP tool with no schema can't be called.
2. **The model writes a call and stops.** It writes a block such as `<tool_call><function=query_alarm><parameter=site_or_element_id>gNB-OCUDU-01</parameter></function></tool_call>`, then stops generating.
3. **vLLM parses it.** It runs with `--enable-auto-tool-choice --tool-call-parser qwen3_coder` (`scripts/llm.sh`) and returns `tool_calls` with `finish_reason: "tool_calls"`. The `nano_v3` reasoning parser moves the `<think>` text into its own field, which the dashboard shows as the agent's thinking. If the parser misses a call written as text, `core.fallback_tool_calls()` recovers it.
4. **Our loop runs it.** `run_noc_session()` passes each call to `LiveTools.call()`. That maps the name to a method by naming convention: tool `X` → method `t_X`. A name with no method gets "Unknown tool X." The result is appended as a `tool` message, and the next request carries the whole conversation. The model reads the answer and picks the next SOP step, or writes the final summary with a close code.

The name is the only link between the schemas and the code. Schemas come from the recipe (`recipe_tools()`), and implementations are the `t_*` methods. Changing one does not change the other.

Agent frameworks (OpenAI Agents SDK, LangChain, the Anthropic tool runner) keep a `{name: function}` registry and run this same loop for you. It is hand-written here because the schemas come from the recipe. The recipe's own evaluation maps the same names to replay mocks (`scripts/tools.py`), and `LiveTools` is a live replacement behind the same names. AgentRAN does it differently:

* **Its decision** is a JSON block that `llm.last_json_object()` extracts. It does not use native tool calls.
* **Its tools** live in a separate MCP server process (`mcp_ocudu.py`, over stdio), so the name-to-function mapping happens inside that server.

`tool_choice="auto"` lets the model choose freely between calling a tool and answering. The API can also force or restrict the tool per turn. That is the hook a step-enforcing SOP state machine would use.

| Group | Tool | Answer |
|---|---|---|
| **Live + another agent's reasoning** | `apply_configuration` | Hand-over to AgentRAN (see below). It returns the executed blocklist, AgentRAN's reasoning, guardrail notes and the KPIs 8 s after the change |
| **Live** | `query_alarm` | Alarm monitor: active alarms, problem code, probable causes, rule evidence |
| | `query_performance` | `catalogue.correlate()`, role *impact* (plus *confirm* if the question is about interference) |
| | `verify_recovery` | New shim snapshot vs the healthy baseline, blocklist, alarm state, SERVICE RESTORED / NOT RECOVERED |
| | `inspect_logs` | Last `[W]`/`[E]` lines of the real `gnb.log` |
| | `create_trouble_ticket` | Real side effect: `state/tickets.jsonl` and a dashboard event |
| **Fixed text + live counters** | `query_rf_status` | Fixed RF-chain health, plus roles *confirm*, *localise* and *mitigation*. This is where the PRBs are localised |
| | `query_resource_health` | Fixed neighbour/interface text, plus live scheduler health and role *rule out* |
| | `run_diagnostics` | Fixed config audit, plus the live UL blocklist from the gNB |
| **Fixed** | `query_external_factors` | No maintenance, weather or outages |
| | `query_topology` | Single cell, no neighbours on the carrier |
| | `query_power_system`, `query_container_status`, `verify_signaling_path`, `test_connectivity` | All healthy |
| | `orchestrate_workload` | Not applicable (bare-metal gNB) |
| | `execute_remote_action` | Always denied: the only write path is `apply_configuration` → AgentRAN |

Live sources: the E2-like shim (`/kpm/snapshot`, `/health`, `/control/blocklist`), `catalogue.correlate()` and the alarm monitor.

The fixed answers are always "healthy". They let the agent rule causes out as the SOP asks, but they can never point it to another root cause. `query_external_factors` and `query_topology` also steer it towards an external interferer.

### The hand-over message (NOC → AgentRAN)

The SOP's step 5 only says "apply interference mitigation" with `apply_configuration()`. The recipe leaves `config_type` as free text, so the model used to invent changes nothing could execute, such as "UL power offset −3 dB".

**Capability discovery.** AgentRAN publishes what it can do, and the NOC builds its options from that. This works like an O-RAN A1 policy type, or the RAN function definitions an E2 node announces at setup:

* **The descriptor.** `PRBInterferenceAgent.capabilities()` in `interference_agent.py` lists each action with:
  * its effect, and what the requester provides;
  * its constraints, such as at most 40 % of the PRBs;
  * when it is suited and when not, for example not for a wideband noise rise or an RX path fault;
  * how it is supervised afterwards.

  It is also served at `GET /api/agentran/capabilities`.
* **Per-incident discovery.** At the start of each incident, `run_noc_session()` fetches the descriptor (`LiveTools.capabilities()`). Its actions become the `config_type` enum and the tool description. The NOC page shows the descriptor.
* **Validation.** vLLM does not enforce the enum, so `t_apply_configuration` checks each request against the descriptor. Anything else is answered with "not supported … Nothing was applied" and the capability list. The model can then take another SOP branch.
* **Today's only action** is `ul_prb_blanking`. When the diagnosis does not fit it, the NOC has to recognise that and escalate. The RAN-004 SOP's "adjust receive path gain" step is such a case: the expected result is a ticket, not a blanking.
* **`parameters`** is free text for *why* and *what was observed*. There is no PRB-range argument.

**Who picks the PRBs.** The NOC decides *that* UL PRB blanking is the mitigation and *why*. AgentRAN decides *which* PRBs:

* It takes its own per-PRB snapshot at decision time, so it does not act on the NOC's older reading.
* It applies the guardrails: maximum blocked fraction, and keeping a contiguous segment free for PUSCH.
* It owns the closed loop that later shrinks or releases the blocklist. A range fixed by the NOC would go stale.

No PRB positions reach AgentRAN from the NOC side. This is the usual split between an operations layer that sets intent and a near-real-time controller that picks the parameters.

AgentRAN receives four parts, all placed in its decision prompt (`interference_agent._prompt`). All four pass through `withhold_prb_positions()` in `noc_live.py`, which replaces PRB numbers with `<withheld>` and drops per-PRB profile lines. It keeps levels, widths, temporal patterns and KPIs:

| Part | Written by | Content |
|---|---|---|
| Intent | Fixed text, set in SharedState | "Mitigate the uplink interference reported by the NOC: keep PUSCH off interfered PRBs while maximising usable uplink capacity, and release PRBs once the interference is gone." |
| Request | The NOC LLM's own words | `NOC request on <element_id>: <config_type>. <parameters>` |
| Evidence | Code, from `catalogue.correlate()` | `{alarm, alarm_type, temporal_pattern, ue_on_interfered_pct, verdict}` |
| Findings | The NOC's investigation | Every tool call of this incident before the hand-over, in order, with its arguments and answer (`LiveTools.steps`, `_findings()`). Examples: alarm evidence, RF chain healthy, no neighbours, no external factors, impact counters. Each answer is capped at 1500 characters |

The NOC's study is therefore not wasted. AgentRAN uses it for the *why*: root cause, causes ruled out, persistence and impact. It localises the interfered PRBs from its own live counters and decides which to blank, or keeps the configuration. The AgentRAN page shows the handed-over findings under *NOC investigation handed over*. Afterwards it stays in closed loop, so it releases the PRBs when the interference goes away.

Example from a recorded run made before the enum (`state/noc_runs/INC-LIVE-00002_20261128-201040.json`). The power and MCS values in it were made up by the model. With the enum, `config_type="interference_mitigation"` would now be rejected:

```
NOC calls:  apply_configuration(element_id="gNB-OCUDU-01", config_type="interference_mitigation",
              parameters="UL transmit power offset -3 dB; MCS target adjustment to 12;
                          enable PRB avoidance for interfered range 20-35")
AgentRAN:   UL PRB blocklist set to [[20, 34]]   (power and MCS settings reported as NOT applied)
```

## Running it

Prerequisites (already set up on this machine): the oCUDU build above, `~/srsRAN_4G/build` (srsUE), Docker, the venv `~/.venvs/agentran-demo`, and the Nemotron model under `~/LLMModelsHW/ai_models/hub`. No sudo is needed: srsUE runs in a privileged container.

```bash
cd ~/agentran/ocudu_demo
scripts/demo.sh start          # vLLM via scripts/llm.sh (if down, ~75 s), core, gNB, interferer, srsUE + UL iperf3, shim, dashboard
# browser: http://127.0.0.1:7870   (remote: ssh -L 7870:localhost:7870 <user>@<server>)
```

### The dashboard

The **overview** (`#/`) fits one 1920×1080 screen:

* **Left:** the scenario steps and their controls, plus a one-paragraph story of what is happening right now.
* **Centre:**
  * per-PRB IoT bars, with the UE's PUSCH usage strip underneath;
  * two 3-minute waterfalls on a fixed time axis: IoT, and where the UE is scheduled;
  * the UE's SINR, MCS, BLER and UL throughput over the last 3 minutes, with event markers.
* **Right:** the architecture view, with live state per component and animated messages. Below it is a short "what is happening" list.
* **Bottom:** KPI cards.

Click an agent in the architecture view to open its page:

* **NOC agent** (`#/noc`): the incident, the exact system and user prompts (the recipe prompt with the SOP), every reasoning turn, every tool call with its live answer and which component answered it, the hand-over to AgentRAN, the close code, the session's sequence diagram, and the 17 recipe tools with the ones used highlighted.
* **AgentRAN** (`#/agentran`): the intent, guardrails, MCP tools and system prompt. Every decision cycle is shown as sense → decide (prompt with the live counters, plus the LLM reasoning) → guardrails → act (MCP → shim → `prb_blocklist_set`) → verify (KPIs before and after). It also shows the scheduler's current PRB map and the agent's sequence diagram.
* **Counters & alarms** (`#/catalogue`): the counter catalogue at work.
  * **Classification:** every alarm type's detection rule is evaluated live on the latest pushed KPM report, with each condition's value, and shows whether it is matching, pending (persistence timer) or active.
  * **Correlation:** for the selected alarm type, the counters the NOC tools return, fetched live and grouped by role, with each one marked normal or deviating against the value before the onset.
  * **The catalogue itself:** all counters with their source and the role they play for the selected alarm type, plus a symptom search.
* The **overview** shows the alarm type in the alarm pill and the story text, and has narrowband / wideband jammer presets: the wideband preset (PRB 0-105, INR 8 dB) raises RAN-004 instead of RAN-003. The **NOC page** shows the classified alarm (type, matched rule, probable causes) and the tool answers with deviating counters highlighted. Both the NOC page and the **AgentRAN page** show the evidence handed over with the intent.
* **Message flow** (`#/flow`): one sequence diagram across operator, interferer, gNB, shim, monitor, NOC agent, LLM, AgentRAN and MCP. Click a message to see its payload. Routine closed-loop reads are hidden by default.

### The scenario

1. With the jammer **off**, wait about 20 s and press **Capture baseline**. You only need to do this once; it is stored in `~/agentran_demo/state/prb_baseline.json`. Recapture it if you change gNB or UE settings, or the UL load.
2. Press **Jammer ON** (default PRB 20-35, INR 25 dB). The scheduler is not interference-aware, so the UE's transport blocks keep spanning PRBs 20-35. As a result, UL SINR drops from 25 to 14 dB, MCS from 28 to 13, BLER rises to about 40%, and UL throughput falls from about 62 to 16 Mbps. After a 6 s persistence filter the alarm is raised.
3. Press **Run NOC agent**, or tick *auto-run on alarm*. It works through the SOP and calls `apply_configuration`, which hands the job to AgentRAN.
4. AgentRAN blocks PRBs 20-35. The UE is now scheduled on PRBs 36-105 (UL PUSCH must be contiguous, so PRBs 0-19 stay unused too), and the KPIs recover to MCS 28, BLER 0% and about 56 Mbps. The jammer is still there, so the alarm drops to MINOR.
5. Press **Jammer OFF**. AgentRAN is now in closed loop. Within about 20-40 s it sees that the blocked PRBs are clean and releases them. The alarm clears and throughput returns to about 62 Mbps.

The UL load is iperf3 at 30 Mbps (`UL_RATE` in `scripts/ran.sh`). When clean, the UE uses most PRBs at MCS 28, with headroom. When jammed, the MCS drop makes it PRB-limited, so throughput really falls. Rates in the KPIs are gNB air-time rates, about twice the wall-clock iperf rate, because ZMQ runs slower than real time.

Unattended: `scripts/scenario_ul_interference.py` (add `--start/--stop/--inr` to move the interferer).
Stop: `scripts/demo.sh stop` (core and vLLM stay up), or `scripts/demo.sh stop all`.

Ports: vLLM 8000, gNB remote control 8101, shim 8180, interferer 8190, dashboard 7870, ZMQ 4000/4001/4101, tap UDP 55555.

## Notes and limitations

* **NOC recipe reuse.** The recipe is read in place from `NOC_RECIPE_DIR`, and nothing in it is modified. Two additions on the demo side:
  * `apply_configuration` gets an optional free-text `parameters` argument.
  * The system prompt asks for a short resolution summary before the close code.

  All 17 tools are answered from live data or simple site facts. Write actions other than configuration through the RAN controller are denied.
* **The counter is computed, not from a vendor OSS.** It is the per-PRB equivalent of the RTWP / "UL interference power per PRB" counters. The values are shown in dBm with a fixed calibration offset (`--cal-dbm` in the shim). The useful quantity is IoT: the rise over the per-PRB clean baseline.
* **srsUE emits static narrowband spurs** (around PRBs 3, 5 and 69-71) and some in-band emission next to its PUSCH. The per-PRB baseline (IoT) absorbs the spurs, and the ±2 PRB guard absorbs the in-band emission.
* **Interference threshold.** A PRB counts as interfered when its IoT is above 12 dB. That threshold is used in the alarm monitor, in AgentRAN and in the NOC tools. With the DM-RS-based measurement, PRBs outside the jammer stay within a few dB, and the edge PRB next to the jammer reaches about +8 dB. The jammer itself is at about +25 dB. The old ~10 dB "secondary rise" near PRB 40-46 turned out to be UE emission next to its allocation, and it is gone with the new measurement.
* **ZMQ runs slower than real time** (about 0.35×), so "seconds" in the KPIs are wall-clock seconds, not air-interface time.
* **LLM start-up.** `scripts/llm.sh` uses the same launch as `~/MWC27/ochestrator/scripts/llm.sh`: the same container name `edge_llm`, so the two demos share one server; 45 % of GPU memory; 32k context; prefix caching. It does not use the recipe's `serve_nemotron_vllm.sh`. That script sets `VLLM_USE_FLASHINFER_MOE_FP8=1`, which on this GPU (SM90, no TRT-LLM MoE backend) spends about 30 minutes JIT-compiling FlashInfer MoE kernels before the server starts.
* **First srsUE start in a fresh state directory is slow** (several minutes of FFTW planning). The wisdom is cached in `~/agentran_demo/state/ue_home`.
* **Open5GS config is trimmed.** The fresh clone's `open5gs-5gc.yml` advertises extra TACs and S-NSSAIs, and srsUE (srsRAN_4G) cannot unpack the resulting Registration Accept. `configs/open5gs-5gc.yml` is trimmed to TAC 7 / SST 1, which matches your older working setup. The DNN is `internet`.
