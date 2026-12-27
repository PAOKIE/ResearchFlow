#!/bin/zsh
set -eu
cd -- "$(dirname -- "$0")"
if [[ -x /opt/homebrew/bin/python3 ]]; then
  exec /opt/homebrew/bin/python3 workbench/server.py --open
fi
exec python3 workbench/server.py --open
