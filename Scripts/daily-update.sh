#!/bin/bash

export HOME="/Users/pedroamaral"
export PATH="$HOME/.local/share/mise/shims:$HOME/.cargo/bin:$HOME/.bun/bin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

echo "===== Daily Update started: $(date) ====="

mise upgrade && mise prune -y
cargo install-update -a
pi update --all
uv tool upgrade --all

outdated=$(uv pip list --system --outdated --format=json | jq -r '.[].name')
if [ -n "$outdated" ]; then
  echo "$outdated" | xargs uv pip install --system -U
fi
uv cache clean

bun update -g

HOMEBREW_NO_ASK=1 brew upgrade --greedy
brew autoremove && brew cleanup --prune=all

agy update
omp update

if cd /Users/pedroamaral/.agents/skills; then
  for d in */; do
    if [ -d "$d/.git" ]; then
      echo "=== $d ==="
      git -C "$d" pull --ff-only
    fi
  done
fi

echo "===== Update finished: $(date) ====="
