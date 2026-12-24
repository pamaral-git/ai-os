#!/bin/bash
CHROME_DEBUG_PORT=9222
MCP_PORT=8889
HOST=127.0.0.1
DIR="/Volumes/X-Drive/AI-Browser"

echo "Loading..." >&2
open -na "/Volumes/X-Drive/AI-Browser/Chrome/Chrome Testing.app" --args \
  --remote-debugging-port="$CHROME_DEBUG_PORT" --remote-debugging-address="$HOST" \
  --user-data-dir="$DIR" --no-first-run --no-default-browser-check \
  --disable-background-networking --disable-sync --disable-component-update \
  --disable-ipc-flooding-protection --disable-breakpad --disable-gpu \
  --disable-hang-monitor --metrics-recording-only --disable-infobars --disable-popup-blocking \
  --disable-features=OptimizationHints --disable-blink-features=AutomationControlled &

for i in {1..20}; do
  if curl -fs "http://$HOST:$CHROME_DEBUG_PORT/json/version" >/dev/null; then
    echo "AI-Browser UP" >&2
    exec node "/Users/pedroamaral/.agents/browser-mcp/node_modules/@browsermcp/mcp/dist/index.js" --port "$MCP_PORT" "$@"
  fi
  sleep 1
done

echo "AI-Browser Off-OUT." >&2
exit 1
