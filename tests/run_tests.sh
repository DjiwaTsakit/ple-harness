#!/bin/bash
# Offline tests for the Djiwa PLE harness: fake-evaluator protocol tests
# (smoke, MCP, cancel) + submission.yaml validation is done separately via
# the kit:  uv run python -m kit validate /path/to/this/repo
set -e
cd "$(dirname "$0")/.."
if [ ! -d .venv ]; then
  uv venv .venv --python 3.12
  uv pip install --python .venv/bin/python -r requirements.txt
fi
.venv/bin/python -m py_compile harness.py serve.py taskbridge.py tests/fake_eval.py
.venv/bin/python tests/fake_eval.py all
