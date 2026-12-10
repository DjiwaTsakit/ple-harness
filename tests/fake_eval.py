"""Fake evaluator for the Djiwa PLE harness (offline protocol test).

Starts the real ``serve.py`` as a subprocess (mock model, no network, no
key), connects as the evaluator over WebSocket, and answers protocol
requests against a temp workdir (``/app`` maps to the workdir root).

Cases:
  smoke  -- write /app/hello.txt, expect done + the file + final message.
  mcp    -- read data through the fake "apps" MCP server, write /app/report.md.
  cancel -- cancel mid-task (during a long bash sleep), expect a clean done.

Run:  python tests/fake_eval.py [smoke|mcp|cancel|all]
Exit code 0 only when every selected case passes.
"""

import asyncio
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import websockets  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402


def free_port():
  sock = socket.socket()
  sock.bind(("127.0.0.1", 0))
  port = sock.getsockname()[1]
  sock.close()
  return port


def mcp_reply(request):
  """Canned JSON-RPC answers for the fake 'apps' MCP server."""
  try:
    msg = json.loads(request.get("body", b"").decode())
  except ValueError:
    msg = {}
  method = msg.get("method", "")
  mid = msg.get("id")
  if method == "initialize":
    result = {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "serverInfo": {"name": "fake-apps", "version": "1"},
    }
  elif method == "tools/list":
    result = {"tools": [{
        "name": "read_sheet",
        "description": "Read a spreadsheet by name",
        "inputSchema": {
            "type": "object",
            "properties": {"sheet": {"type": "string"}},
        },
    }]}
  elif method == "tools/call":
    result = {
        "content": [{
            "type": "text",
            "text": json.dumps(
                {"rows": [["beam", "W10x30"], ["load_kN", 42]]}
            ),
        }],
        "isError": False,
    }
  else:  # notifications/initialized and anything else
    result = {}
  body = json.dumps(
      {"jsonrpc": "2.0", **({"id": mid} if mid is not None else {}),
       "result": result}
  ).encode()
  return {"status": 200, "headers": {}, "body": body, "truncated": False}


class FakeEval:
  def __init__(self, workdir, instruction, script, with_mcp=True):
    self.workdir = Path(workdir)
    self.instruction = instruction
    self.script = script
    self.with_mcp = with_mcp
    self.logs = []
    self.usage = []
    self.final = None
    self.outcome = None  # "done" | "error" | "closed"
    self.procs = []  # exec children, killed at teardown
    self.n_requests = 0

  def resolve(self, path):
    p = Path(path)
    if str(p).startswith("/app/"):
      return self.workdir / str(p)[5:]
    if p.is_absolute():
      return self.workdir / p.name
    return self.workdir / p

  async def handle(self, ws, msg):
    kind = msg.get("type")
    rid = msg.get("id")
    self.n_requests += 1
    if kind == "exec":
      # The real task container runs in /app; emulate by rewriting the
      # absolute prefix to this fake workdir before running bash.
      command = msg["command"].replace("/app/", str(self.workdir) + "/")
      proc = await asyncio.create_subprocess_exec(
          "bash", "-c", command,
          cwd=self.workdir,
          stdout=asyncio.subprocess.PIPE,
          stderr=asyncio.subprocess.STDOUT,
      )
      self.procs.append(proc)
      try:
        out, _ = await asyncio.wait_for(
            proc.communicate(), timeout=msg.get("timeout_sec", 120)
        )
        await ws.send(json.dumps({
            "type": "result", "id": rid, "ok": True,
            "exit_code": proc.returncode or 0,
            "output": out.decode("utf-8", "replace"),
            "truncated": False, "timed_out": False,
        }))
      except asyncio.TimeoutError:
        proc.kill()
        await ws.send(json.dumps({
            "type": "result", "id": rid, "ok": True, "exit_code": 124,
            "output": "", "truncated": False, "timed_out": True,
        }))
    elif kind == "read_file":
      target = self.resolve(msg["path"])
      if target.is_file():
        data = target.read_bytes()
        await ws.send(json.dumps({
            "type": "result", "id": rid, "ok": True,
            "content_b64": base64.b64encode(data).decode(),
            "size": len(data), "truncated": False,
        }))
      else:
        await ws.send(json.dumps({
            "type": "result", "id": rid, "ok": False,
            "error": f"no such file: {msg['path']}",
        }))
    elif kind == "write_file":
      target = self.resolve(msg["path"])
      target.parent.mkdir(parents=True, exist_ok=True)
      data = base64.b64decode(msg["content_b64"])
      mode = "ab" if msg.get("append") else "wb"
      with open(target, mode) as fh:
        fh.write(data)
      await ws.send(json.dumps({
          "type": "result", "id": rid, "ok": True,
          "size": target.stat().st_size,
      }))
    elif kind == "http":
      reply = mcp_reply({
          "body": base64.b64decode(msg.get("body_b64", "")),
      })
      await ws.send(json.dumps({
          "type": "result", "id": rid, "ok": True,
          "status": reply["status"], "headers": reply["headers"],
          "body_b64": base64.b64encode(reply["body"]).decode(),
          "truncated": reply["truncated"],
      }))
    else:
      await ws.send(json.dumps({
          "type": "result", "id": rid, "ok": False,
          "error": f"unknown request type {kind}",
      }))

  async def run(self, cancel_after=None):
    port = free_port()
    env = dict(os.environ)
    env.update({
        "PORT": str(port),
        "MODEL_NAME": "claude-opus-5-5",
        "PLE_MOCK_MODEL": "1",
        "PLE_MOCK_SCRIPT": str(self.script),
        "OPENAI_BASE_URL": "http://127.0.0.1:1/v1",
        "OPENAI_API_KEY": "dummy",
        "PYTHONPATH": str(ROOT),
        "PYTHONUNBUFFERED": "1",
    })
    server = subprocess.Popen(
        [sys.executable, "serve.py"], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
      deadline = time.time() + 30
      while time.time() < deadline:
        try:
          sock = socket.create_connection(("127.0.0.1", port), timeout=1)
          sock.close()
          break
        except OSError:
          await asyncio.sleep(0.2)
      task = {
          "type": "task", "protocol": 1, "session": "fake-test",
          "instruction": self.instruction, "workdir": "/app",
          "limits": {"agent_timeout_sec": 600, "exec_timeout_sec": 120,
                     "max_output_bytes": 100000,
                     "max_write_bytes": 10000000},
          "mcp_servers": (
              [{"name": "apps", "url": "http://127.0.0.1:8000/mcp/",
                "transport": "streamable-http"}]
              if self.with_mcp else []
          ),
      }
      async with connect(f"ws://127.0.0.1:{port}", max_size=16 * 1024 * 1024) as ws:
        await ws.send(json.dumps(task))
        cancelled = False
        started = time.time()
        while time.time() - started < 180:
          try:
            raw = await asyncio.wait_for(ws.recv(), timeout=5)
          except asyncio.TimeoutError:
            continue
          msg = json.loads(raw)
          mtype = msg.get("type")
          if mtype == "result":
            # The harness never sends results; ignore.
            continue
          if mtype == "log":
            self.logs.append(msg.get("text", ""))
            continue
          if mtype == "usage":
            self.usage.append(msg)
            continue
          if mtype == "done":
            self.final = msg.get("final_message", "")
            self.outcome = "done"
            break
          if mtype == "error":
            self.final = msg.get("message", "")
            self.outcome = "error"
            break
          if (
              cancel_after is not None and not cancelled
              and msg.get("type") == "exec"
              and "sleep" in msg.get("command", "")
          ):
            cancelled = True
            await asyncio.sleep(cancel_after)
            await ws.send(json.dumps(
                {"type": "cancel", "reason": "test cancel"}
            ))
            continue
          await self.handle(ws, msg)
        else:
          self.outcome = "timeout"
    finally:
      for proc in self.procs:
        try:
          proc.kill()
        except ProcessLookupError:
          pass
      server.terminate()
      try:
        server.wait(timeout=5)
      except subprocess.TimeoutExpired:
        server.kill()
    return self.outcome


def case_smoke(tmp):
  script = ROOT / "tests" / "mock_smoke.json"
  instruction = (
      "Write the file /app/hello.txt containing exactly the text 'hello ple'"
      " and then finish. The deliverable is /app/hello.txt."
  )
  ev = FakeEval(tmp, instruction, script)
  outcome = asyncio.run(ev.run())
  hello = Path(tmp) / "hello.txt"
  ok = (
      outcome == "done"
      and hello.is_file()
      and hello.read_text() == "hello ple"
      and "hello.txt" in (ev.final or "")
  )
  print(f"smoke: outcome={outcome} file={hello.exists()} "
        f"final={ev.final!r} requests={ev.n_requests} -> "
        f"{'PASS' if ok else 'FAIL'}")
  return ok


def case_mcp(tmp):
  script = ROOT / "tests" / "mock_mcp.json"
  instruction = (
      "Using the data in the spreadsheet on the apps MCP server, write a"
      " short report to /app/report.md with the beam size and load, then"
      " finish. The deliverable is /app/report.md."
  )
  ev = FakeEval(tmp, instruction, script)
  outcome = asyncio.run(ev.run())
  report = Path(tmp) / "report.md"
  ok = (
      outcome == "done"
      and report.is_file()
      and "W10x30" in report.read_text()
      and "42" in report.read_text()
      and "report.md" in (ev.final or "")
  )
  print(f"mcp: outcome={outcome} file={report.exists()} "
        f"final={ev.final!r} requests={ev.n_requests} -> "
        f"{'PASS' if ok else 'FAIL'}")
  return ok


def case_cancel(tmp):
  script = ROOT / "tests" / "mock_cancel.json"
  instruction = (
      "Run a long calculation, then write the result to /app/long.txt."
      " The deliverable is /app/long.txt."
  )
  ev = FakeEval(tmp, instruction, script)
  outcome = asyncio.run(ev.run(cancel_after=2))
  ok = outcome == "done"
  print(f"cancel: outcome={outcome} final={ev.final!r} -> "
        f"{'PASS' if ok else 'FAIL'}")
  return ok


def main():
  which = sys.argv[1] if len(sys.argv) > 1 else "all"
  results = {}
  with tempfile.TemporaryDirectory() as tmp:
    if which in ("all", "smoke"):
      results["smoke"] = case_smoke(tmp)
    if which in ("all", "mcp"):
      results["mcp"] = case_mcp(tmp)
    if which in ("all", "cancel"):
      results["cancel"] = case_cancel(tmp)
  print(f"results: {results}")
  return 0 if all(results.values()) else 1


if __name__ == "__main__":
  raise SystemExit(main())
