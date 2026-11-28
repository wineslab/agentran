#!/usr/bin/env bash
# One-shot launcher for the AgentRAN x oCUDU x NOC-reasoning demo.
#   demo.sh start    vLLM (if not up) + RAN (ran.sh) + E2 shim + demo server (dashboard on :7870)
#   demo.sh stop     stop shim + demo server + RAN (core and vLLM keep running; `stop all` also stops them)
#   demo.sh status
set -euo pipefail

DEMO_DIR=$(cd "$(dirname "$0")/.." && pwd)
LOGS=${DEMO_LOGS:-$HOME/agentran_demo/logs}
PY=${PY:-$HOME/.venvs/agentran-demo/bin/python}
RECIPE=${NOC_RECIPE_DIR:-$HOME/Nemo/NemoSkills/recipes/noc-reasoning-agent}
RUN=$LOGS/run; mkdir -p "$RUN"
export DEMO_LOGS=$LOGS NOC_RECIPE_DIR=$RECIPE PYTHONUNBUFFERED=1

start_bg() {
  local name=$1; shift
  if [[ -f $RUN/$name.pid ]] && kill -0 "$(cat "$RUN/$name.pid")" 2>/dev/null; then echo "  $name already running"; return; fi
  nohup "$@" > "$LOGS/$name.out" 2>&1 & echo $! > "$RUN/$name.pid"; echo "  $name started (log $LOGS/$name.out)"
}
stop_bg() {
  [[ -f $RUN/$1.pid ]] || return 0
  kill "$(cat "$RUN/$1.pid")" 2>/dev/null || true; rm -f "$RUN/$1.pid"; echo "  $1 stopped"
}
wait_http() { for _ in $(seq "${2:-60}"); do curl -sf "$1" >/dev/null && return 0; sleep 1; done; return 1; }

case ${1:-} in
  start)
    if ! curl -sf localhost:8000/v1/models >/dev/null; then
      echo "[vLLM] starting Nemotron (first start can take ~25 min of kernel compilation)"
      nohup "$RECIPE/scripts/serve_nemotron_vllm.sh" > "$LOGS/vllm.log" 2>&1 &
    else echo "[vLLM] already serving"; fi
    "$DEMO_DIR/scripts/ran.sh" start
    echo "[E2 shim]"; start_bg shim "$PY" "$DEMO_DIR/e2/ocudu_e2_shim.py"
    wait_http localhost:8180/health 30 || echo "  shim not answering yet"
    echo "[demo server]"; start_bg demo "$PY" "$DEMO_DIR/agentran_ocudu/demo_server.py"
    wait_http localhost:7870/ 30 && echo "Dashboard: http://127.0.0.1:7870  (remote: ssh -L 7870:localhost:7870 <user>@<host>)"
    if [[ ! -f $HOME/agentran_demo/state/prb_baseline.json ]]; then
      echo "No PRB baseline yet: keep the interferer off ~20 s, then press 'Capture clean baseline' in the dashboard."
    fi
    ;;
  stop)
    stop_bg demo; stop_bg shim
    "$DEMO_DIR/scripts/ran.sh" stop "${2:-}"
    if [[ ${2:-} == all ]]; then docker stop nemotron-vllm 2>/dev/null || true; fi
    ;;
  status)
    "$DEMO_DIR/scripts/ran.sh" status
    for n in shim demo; do
      if [[ -f $RUN/$n.pid ]] && kill -0 "$(cat "$RUN/$n.pid")" 2>/dev/null; then echo "$n: running"; else echo "$n: stopped"; fi
    done
    curl -sf localhost:8000/v1/models >/dev/null && echo "vLLM: serving" || echo "vLLM: down"
    ;;
  *) echo "usage: $0 start|stop [all]|status"; exit 1 ;;
esac
