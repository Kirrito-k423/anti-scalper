#!/bin/zsh
set -eu
cd -- "${0:A:h}"
if [[ -x .venv/bin/python ]]; then
  .venv/bin/python install_local.py
elif command -v python3.12 >/dev/null; then
  python3.12 install_local.py
elif command -v uv >/dev/null; then
  uv run --no-project --python 3.12 install_local.py
else
  python3 install_local.py
fi
exec /usr/bin/caffeinate -i .venv/bin/python run_local.py
