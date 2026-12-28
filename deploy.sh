#!/usr/bin/env bash
# Put this code and an agent.toml on a Sprite, and (re)start it there.
#   ./deploy.sh <sprite> <agent.toml>
set -euo pipefail
sprite=$1 config=$2
cd "$(dirname "$0")"
dir=/home/sprite/nousagents

on() { fly sprites exec -s "$sprite" --no-port-forward "$@"; }

COPYFILE_DISABLE=1 tar czf - src addons pyproject.toml uv.lock README.md |
  on --stdin -- bash -c "mkdir -p $dir && cd $dir && rm -rf src addons && tar xzf -"
on --stdin -- bash -c "cat > $dir/agent.toml" < "$config"

on -- bash -lc "
  set -e
  cd $dir
  uv sync -q --no-dev
  # What senders sign with. Made here once; copy it into the app's own secret store.
  [ -s secret ] || (umask 077; openssl rand -hex 32 > secret)
  for setup in addons/*/setup.sh; do
    [ -e \"\$setup\" ] && grep -q \"\$(dirname \$setup)\" agent.toml && bash \"\$setup\"
  done
  true"

fly sprites services register "$sprite" http --port 8080 --cwd "$dir" -- "$dir/.venv/bin/nousagents"
fly sprites services restart "$sprite" http
