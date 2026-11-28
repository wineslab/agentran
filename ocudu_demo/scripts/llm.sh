#!/usr/bin/env bash
# Nemotron-3-Nano-30B-A3B-FP8 in vLLM (OpenAI API on :8000, served name "nemotron"), launched the same way as
# ~/MWC27/ochestrator/scripts/llm.sh: same container name (edge_llm), image and flags, so both demos share one
# server. Loads in a few minutes. Unlike the NOC recipe's serve_nemotron_vllm.sh it does NOT set
# VLLM_USE_FLASHINFER_MOE_FP8=1, which made vLLM JIT-compile FlashInfer MoE kernels for ~30 min on this GPU.
#   scripts/llm.sh up | down | status | logs [N] | wait [seconds]
set -euo pipefail
NAME=edge_llm
IMAGE=${LLM_IMAGE:-nvcr.io/nvidia/vllm:25.12.post1-py3}
MODEL=${LLM_MODEL:-nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-FP8}
HF=${LLM_HF_HOME:-$HOME/LLMModelsHW/ai_models}
PORT=${LLM_PORT:-8000}
MEM=${LLM_GPU_MEM:-0.45}     # weights 30.5 GiB of 96 GB; 0.45 leaves ~11 GiB KV cache
CTX=${LLM_MAX_LEN:-32768}    # a full NOC session is ~15k prompt tokens + 8k output

snapshot() { ls -d "$HF"/hub/models--${MODEL//\//--}/snapshots/* 2>/dev/null | head -1; }
ready() { curl -sf -m 3 "http://localhost:$PORT/v1/models" >/dev/null; }

case "${1:-status}" in
  up)
    if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then echo "$NAME already running"; exit 0; fi
    if ready; then echo "something else already serves :$PORT (e.g. the recipe's nemotron-vllm); not starting $NAME"; exit 0; fi
    snap=$(snapshot); [ -n "$snap" ] || { echo "no weights under $HF/hub" >&2; exit 1; }
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    plugin=()
    [ -f "$snap/nano_v3_reasoning_parser.py" ] && plugin=(--reasoning-parser-plugin "/models/${snap#"$HF"/}/nano_v3_reasoning_parser.py" --reasoning-parser nano_v3)
    docker run -d --name "$NAME" --gpus all --ipc=host -p "$PORT":8000 \
      -v "$HF":/models -e HF_HOME=/models -e HF_HUB_OFFLINE=1 --restart unless-stopped \
      "$IMAGE" vllm serve "$MODEL" --served-model-name nemotron --trust-remote-code \
      --gpu-memory-utilization "$MEM" --max-model-len "$CTX" --max-num-seqs 4 --enable-prefix-caching \
      --kv-cache-dtype fp8 --enable-auto-tool-choice --tool-call-parser qwen3_coder "${plugin[@]}" >/dev/null
    echo "starting $NAME (loading takes a few minutes): scripts/llm.sh status"
    ;;
  down) docker rm -f "$NAME" >/dev/null 2>&1 && echo "$NAME stopped" || echo "$NAME not running" ;;
  logs) docker logs --tail "${2:-60}" "$NAME" ;;
  wait)
    for _ in $(seq "${2:-600}"); do ready && { echo "LLM ready on :$PORT"; exit 0; }; sleep 1; done
    echo "LLM not ready after ${2:-600} s" >&2; exit 1 ;;
  status)
    if ready; then echo "LLM ready on :$PORT"
    elif docker ps --format '{{.Names}}' | grep -qx "$NAME"; then echo "$NAME loading"; else echo "$NAME down"; fi ;;
  *) echo "usage: $0 up|down|status|logs [N]|wait [s]" >&2; exit 2 ;;
esac
