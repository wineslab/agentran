#!/usr/bin/env bash
# Start/stop the RAN side of the AgentRAN x oCUDU demo.
#   ran.sh start      core (docker) + gNB + UL interferer broker + srsUE (docker) + UL iperf3 traffic
#   ran.sh stop       stop everything started by `start`
#   ran.sh status     show what is running
#   ran.sh traffic    (re)start the UL iperf3 flow only
# No sudo needed: the UE runs in a privileged container, the gNB as the current user.
set -euo pipefail

DEMO_DIR=$(cd "$(dirname "$0")/.." && pwd)
OCUDU_DIR=${OCUDU_DIR:-$HOME/agentran_demo/ocudu}
LOGS=${DEMO_LOGS:-$HOME/agentran_demo/logs}
PY=${PY:-$HOME/.venvs/agentran-demo/bin/python}
UL_RATE=${UL_RATE:-30M}         # iperf3 UL target rate (~60% of the PRBs when clean, PRB-limited when jammed)
RUN=$LOGS/run; mkdir -p "$RUN"
COMPOSE=(docker compose -f "$DEMO_DIR/docker/docker-compose.yml")

start_bg() {  # name, command...
  local name=$1; shift
  if [[ -f $RUN/$name.pid ]] && kill -0 "$(cat "$RUN/$name.pid")" 2>/dev/null; then
    echo "  $name already running (pid $(cat "$RUN/$name.pid"))"; return
  fi
  nohup "$@" > "$LOGS/$name.out" 2>&1 &
  echo $! > "$RUN/$name.pid"
  echo "  $name started (pid $!, log $LOGS/$name.out)"
}

stop_bg() {
  local name=$1 sig=${2:-TERM}
  if [[ -f $RUN/$name.pid ]]; then
    local pid; pid=$(cat "$RUN/$name.pid")
    if kill -0 "$pid" 2>/dev/null; then
      kill -"$sig" "$pid" 2>/dev/null || true
      for _ in $(seq 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      kill -9 "$pid" 2>/dev/null || true
      echo "  $name stopped"
    fi
    rm -f "$RUN/$name.pid"
  fi
}

traffic() {
  docker exec agentran_ue pkill iperf3 2>/dev/null || true
  for _ in $(seq 60); do
    docker exec agentran_ue ip netns exec ue1 ip -4 addr show tun_srsue 2>/dev/null | grep -q inet && break
    sleep 1
  done
  docker exec agentran_ue ip netns exec ue1 ip route replace default dev tun_srsue
  docker exec -d agentran_ue sh -c "ip netns exec ue1 iperf3 -c 10.45.0.1 -p 5201 -t 86400 -b $UL_RATE -l 1200 > /logs/iperf_ul.out 2>&1"
  echo "  UL iperf3 started at $UL_RATE (log $LOGS/iperf_ul.out)"
}

case ${1:-} in
  start)
    echo "[1/5] 5G core"
    "${COMPOSE[@]}" up -d 5gc traffic-sink
    echo "[2/5] gNB (oCUDU, $OCUDU_DIR)"
    start_bg gnb stdbuf -oL -eL "$OCUDU_DIR/build/apps/gnb/gnb" -c "$DEMO_DIR/configs/gnb_zmq_fdd_n3_20mhz.yml"
    sleep 4
    echo "[3/5] UL interferer broker"
    start_bg interferer "$PY" "$DEMO_DIR/interference/zmq_interferer.py"
    sleep 1
    echo "[4/5] srsUE"
    "${COMPOSE[@]}" --profile ue up -d ue
    echo "[5/5] UL traffic"
    traffic
    ;;
  traffic) traffic ;;
  stop)
    docker exec agentran_ue pkill iperf3 2>/dev/null || true
    "${COMPOSE[@]}" --profile ue stop ue 2>/dev/null || true
    "${COMPOSE[@]}" --profile ue rm -f ue 2>/dev/null || true
    stop_bg interferer
    stop_bg gnb INT
    if [[ ${2:-} == all ]]; then "${COMPOSE[@]}" down; fi
    ;;
  status)
    for n in gnb interferer; do
      if [[ -f $RUN/$n.pid ]] && kill -0 "$(cat "$RUN/$n.pid")" 2>/dev/null; then echo "$n: running"; else echo "$n: stopped"; fi
    done
    docker ps --format '{{.Names}}: {{.Status}}' | grep agentran_ || true
    ;;
  *) echo "usage: $0 start|stop [all]|status|traffic"; exit 1 ;;
esac
