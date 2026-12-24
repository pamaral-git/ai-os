#!/usr/bin/env bash
# dsh.sh — Start and manage DeepSeek Harness with optional network mode and storage binding.
# 
# TIP: USE A WEBUI TO CONTROL OPENSHELL SANDBOX https://github.com/shaharia-lab/openshell-webui
#
# Workspaces:
#   --temp        (Default) Disposable in-memory tmpfs (/workspace)
#   --permanent   Bind to /Volumes/X-Drive/drivework (synchronized automatically)
#   --drivework   Alias for --permanent
# 
# Podman Machine: 192.168.127.254 standard host-gateway address
# 
# Network Modes:
#   --airgap      (Default) Zero external egress, DNS rejected, llama-swap port 8080 only
#   --web         Outbound DNS + HTTP/HTTPS allowed for web research / git clones / Libgen
#
# Commands:
#   up            Launch harness with chosen profile (default: --airgap --temp)
#   down / stop   Stop the harness containers (syncs back permanent storage if used)
#   sync          Manually sync between /Users/pedroamaral/drivework and /Volumes/X-Drive/drivework
#   link          Print active browser authentication URL
#   logs          Stream logs from core service
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_COMPOSE="$DIR/Deepseek-Harness/compose.yml"
[ -f "$BASE_COMPOSE" ] || BASE_COMPOSE="$HOME/.config/openshell/docker-compose.yml"
DRIVEWORK_OVERRIDE="$DIR/Deepseek-Harness/docker-compose.yml"
[ -f "$DRIVEWORK_OVERRIDE" ] || DRIVEWORK_OVERRIDE="$HOME/.config/openshell/docker-compose.drivework.yml"

HOST_XDRIVE="/Volumes/X-Drive/drivework"
CONTAINER_BRIDGE="/Users/pedroamaral/drivework"

ACTION="up"
NET_MODE="airgap"
STORAGE_MODE="temp"
LOG_SERVICE="core"

for arg in "$@"; do
  case "$arg" in
    up|down|stop|sync|link|logs) ACTION="$arg" ;;
    --airgap) NET_MODE="airgap" ;;
    --web)    NET_MODE="web" ;;
    --temp)   STORAGE_MODE="temp" ;;
    --permanent|--drivework) STORAGE_MODE="permanent" ;;
    core|ui)
      if [ "$ACTION" = "logs" ]; then
        LOG_SERVICE="$arg"
      else
        echo "Unknown option: $arg" >&2; exit 1
      fi
      ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

ensure_podman_docker() {
  command -v podman >/dev/null || { echo "Error: podman is not installed." >&2; exit 1; }
  command -v docker >/dev/null || { echo "Error: docker CLI is not installed." >&2; exit 1; }

  local machine_name podman_sock
  machine_name="$(podman machine list --format '{{.Name}}' 2>/dev/null | awk '/\*$/ {sub(/\*$/, ""); print; exit}' || true)"
  [ -n "$machine_name" ] || machine_name="$(podman machine list --format '{{.Name}}' 2>/dev/null | awk 'NR==1 {sub(/\*$/, ""); print}' || true)"

  if ! podman info >/dev/null 2>&1; then
    echo "Starting Podman machine${machine_name:+ ($machine_name)}..." >&2
    if [ -n "$machine_name" ]; then
      podman machine start "$machine_name" >&2
    else
      podman machine start >&2
    fi
  fi

  [ "$(podman info --format '{{.Host.Security.Rootless}}' 2>/dev/null || true)" = "true" ] || {
    echo "Error: Podman machine is not running in rootless mode." >&2
    exit 1
  }

  if [ -n "$machine_name" ]; then
    podman_sock="$(podman machine inspect "$machine_name" --format '{{.ConnectionInfo.PodmanSocket.Path}}' 2>/dev/null || true)"
  else
    podman_sock="$(podman machine inspect --format '{{.ConnectionInfo.PodmanSocket.Path}}' 2>/dev/null || true)"
  fi

  if [ -n "$podman_sock" ] && [ -S "$podman_sock" ]; then
    export DOCKER_HOST="unix://$podman_sock"
    unset DOCKER_CONTEXT
  elif docker context inspect podman >/dev/null 2>&1; then
    export DOCKER_CONTEXT="podman"
    unset DOCKER_HOST
  else
    echo "Error: Could not locate Podman API socket or 'podman' Docker context." >&2
    exit 1
  fi
}

check_llama_swap() {
  if ! curl -fsS --max-time 2 http://127.0.0.1:8080/health >/dev/null 2>&1; then
    echo "Error: llama-swap is not reachable at http://127.0.0.1:8080/health." >&2
    echo "Start it first, e.g.:" >&2
    echo "  llama-swap --config /Users/pedroamaral/models/llama-swap.yaml --listen localhost:8080" >&2
    exit 1
  fi
}

COMPOSE_CMD=(docker compose -f "$BASE_COMPOSE")
if [ "$STORAGE_MODE" = "permanent" ]; then
  COMPOSE_CMD+=(-f "$DRIVEWORK_OVERRIDE")
fi

sync_to_bridge() {
  if [ -d "$HOST_XDRIVE" ]; then
    mkdir -p "$CONTAINER_BRIDGE"
    rsync -a --exclude '.git' "$HOST_XDRIVE/" "$CONTAINER_BRIDGE/" 2>/dev/null || true
  fi
}

sync_to_xdrive() {
  if [ -d "$CONTAINER_BRIDGE" ] && [ -d "/Volumes/X-Drive" ]; then
    mkdir -p "$HOST_XDRIVE"
    rsync -a --exclude '.git' "$CONTAINER_BRIDGE/" "$HOST_XDRIVE/" 2>/dev/null || true
  fi
}

case "$ACTION" in
  up)
    ensure_podman_docker
    check_llama_swap
    export NETWORK_MODE="$NET_MODE"
    if [ "$STORAGE_MODE" = "permanent" ]; then
      sync_to_bridge
    fi

    echo "=========================================================="
    echo "Starting DeepSeek Harness:"
    echo "  - Network Profile : $NET_MODE"
    echo "  - Workspace Mode  : $STORAGE_MODE $([ "$STORAGE_MODE" = "permanent" ] && echo "(/Volumes/X-Drive/drivework)" || echo "(disposable tmpfs)")"
    echo "  - Inference Target: 192.168.127.254:8080 (Mac host llama-swap)"
    echo "=========================================================="

    # Podman rejects recreating ui while core shares its network namespace
    # (network_mode: service:ui), so tear down stale or differently-configured stacks first.
    ui_state="$(docker inspect -f '{{.State.Running}}' deepseek-harness-ui-1 2>/dev/null || true)"
    core_state="$(docker inspect -f '{{.State.Running}}' deepseek-harness-core-1 2>/dev/null || true)"
    ui_net_mode="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' deepseek-harness-ui-1 2>/dev/null | sed -n 's/^NETWORK_MODE=//p' | head -n 1 || true)"

    if [ -n "$ui_state" ] || [ -n "$core_state" ]; then
      if [ "$ui_state" != "true" ] || [ "$core_state" != "true" ] || [ "$ui_net_mode" != "$NET_MODE" ]; then
        "${COMPOSE_CMD[@]}" down --remove-orphans >/dev/null 2>&1 || true
      fi
    fi

    if ! "${COMPOSE_CMD[@]}" up -d; then
      echo "Recreating harness containers cleanly..." >&2
      "${COMPOSE_CMD[@]}" down --remove-orphans >/dev/null 2>&1 || true
      "${COMPOSE_CMD[@]}" up -d
    fi

    echo "Waiting for core service to start..."
    for i in {1..20}; do
      link="$("${COMPOSE_CMD[@]}" logs core 2>/dev/null | tr -d '\r' | grep -o 'http://127.0.0.1:8999/?token=[^ ]*' | tail -n 1 || true)"
      if [ -n "$link" ]; then
        echo ""
        echo "=========================================================="
        echo "DeepSeek Harness is Ready!"
        echo "Open this link in your Mac browser:"
        echo "$link"
        echo "=========================================================="
        exit 0
      fi
      core_status="$(docker inspect -f '{{.State.Status}}' deepseek-harness-core-1 2>/dev/null || true)"
      if [ "$core_status" = "exited" ] || [ "$core_status" = "dead" ]; then
        break
      fi
      sleep 1
    done
    "${COMPOSE_CMD[@]}" logs --tail=25
    exit 1
    ;;
  down|stop)
    ensure_podman_docker
    echo "Stopping DeepSeek Harness..."
    "${COMPOSE_CMD[@]}" down --remove-orphans
    sync_to_xdrive
    echo "Synced workspace changes back to $HOST_XDRIVE"
    ;;
  sync)
    echo "Synchronizing between container workspace and $HOST_XDRIVE..."
    sync_to_xdrive
    sync_to_bridge
    echo "Sync complete."
    ;;
  logs)
    ensure_podman_docker
    "${COMPOSE_CMD[@]}" logs -f "$LOG_SERVICE"
    ;;
  link)
    ensure_podman_docker
    link="$("${COMPOSE_CMD[@]}" logs core 2>/dev/null | tr -d '\r' | grep -o 'http://127.0.0.1:8999/?token=[^ ]*' | tail -n 1 || true)"
    if [ -n "$link" ]; then
      echo "$link"
    else
      echo "Harness not running or token not found. Run: $0 up"
    fi
    ;;
esac
