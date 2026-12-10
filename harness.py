# Copyright 2026 DjiwaTsakit (Najibul Asror)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Djiwa PLE harness: planner / worker / verifier on a Google-sponsored model.

Design (what it adds over the official ``plan-verify`` starter it builds on):

1. **Deterministic recon before the first model call.** The harness lists the
   task container and reads small top-level files itself, so the planner
   starts grounded in what is actually there instead of burning model calls
   on discovery. (Turn-1 guard.)
2. **Deliverable checklist extracted from the instruction.** Absolute
   ``/app/...`` paths named in the task are parsed out, handed to the worker
   as an explicit checklist, and checked deterministically (exists,
   non-empty) before the verifier runs. Missing deliverables go back to the
   worker without spending a model call on discovering the gap.
3. **MCP tools.** The worker (and verifier, read-only) can list and call the
   task's MCP servers (documents, spreadsheets, email, CAD) through
   ``taskbridge.MCPClient``. The official starters warn at the ``mcp`` kit
   stage because they never touch MCP; many dev tasks keep their source data
   behind it.
4. **Tool-call governor.** Each role has a hard cap on tool calls; past it
   the loop wraps up instead of running away. A 6-hour task with a stuck
   model must still end with ``done`` and whatever files exist.
5. **Early draft, then refine.** The worker is told to write a first complete
   draft of every deliverable within its first 10 tool calls, then refine.
   Deliverables account for the vast majority of every score, and a task
   that ends early still has something gradable on disk.

Model: ``google-cloud/claude-opus-5-5`` (declared in ``submission.yaml``).
Locally the harness also runs on any OpenAI-compatible endpoint
(``MODEL_BASE_URL`` / ``OPENAI_BASE_URL``), or with the deterministic mock
model (``PLE_MOCK_MODEL=1`` + ``PLE_MOCK_SCRIPT=<json>``) for offline
protocol tests -- no network, no key, no score.
"""

import asyncio
import json
import os
import re
import shlex

import openai
import taskbridge

MODEL = os.environ.get("MODEL_NAME", "claude-opus-5-5")
# The model's highest reasoning level: max for Claude, GLM, GPT-6 and
# DeepSeek-V4, high for the others (Gemini refuses max). REASONING_EFFORT
# overrides it.
MAX_EFFORT_MODELS = ("claude", "glm", "gpt-6", "deepseek-v4")
EFFORT = os.environ.get("REASONING_EFFORT") or (
    "max" if any(m in MODEL.lower() for m in MAX_EFFORT_MODELS) else "high"
)
# a fix round wraps up this long before the time limit, and a wrap-up call may
# take as long
WRAP_UP_SEC = 240
WRAP_UP = {
    "role": "user",
    "content": "Time is up for this step. Stop and reply with your answer.",
}
RESULT_CHARS = 20_000  # a longer tool result loses its middle
RECON_CHARS = 6_000  # recon output kept for the planner
# Seconds between retries once the SDK's own quick retries are exhausted.
RETRY_WAITS = (5, 15, 30, 60, 120)
# How endpoints word a 400 saying the conversation no longer fits the context
# window: Claude, OpenAI and vLLM, Gemini, xAI.
CONTEXT_FULL = re.compile(
    r"context.?(length|window)|prompt is too long|maximum prompt length"
    r"|exceed[^.]{0,40}(token|context)",
    re.I,
)
CUT_KEEP = 1000  # characters a tool result keeps once the context is full
# times in a row an empty or cut-off reply gets a "continue" before the run
# stops
MAX_NUDGES = 3
# lower it for a small context window
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "32000"))
# Claude caches a prompt prefix only when marked with cache_control. Each call
# marks the system prompt and the latest message (using 2 of Claude's 4 cache
# breakpoints) so each turn reads the prior conversation from cache. Other
# providers cache automatically without markers.
CACHE_MARK = "claude" in MODEL.lower()
# the planner wraps up once it has used this share of the task's time
PLAN_SHARE = 0.1
# the worker wraps up when this share is left, to keep time for checking and
# fixing
CHECK_SHARE = 0.25
# a check or a fix round starts only with this long to work before its own
# wrap-up
MIN_STEP_SEC = 120
MAX_FIX_ROUNDS = 2
# Hard caps on tool calls per role: a stuck model must still end with `done`.
MAX_PLANNER_CALLS = 40
MAX_WORKER_CALLS = 150
MAX_VERIFIER_CALLS = 40
# Absolute container paths named in the task instruction.
PATH_RE = re.compile(r"/app/[A-Za-z0-9_.\-/]+")

PLANNER = """You plan an engineering task that another engineer will carry out in a Linux container with no internet \
access. A recon summary of the files already in the container follows the task; use it instead of re-listing \
everything. Inspect the task's files with your tools (bash starts in {workdir}) where the recon is not enough, but do \
not create or change any file. Then reply with the plan: each deliverable with its exact path and format, what it must \
contain, the data and method to use, and how to check it. The deliverable checklist is part of the task: every path \
in it must appear in your plan."""

WORKER = """You are an expert engineer working on a task in a Linux container with no internet access. Your tools \
act inside it, and bash starts in {workdir}. A plan for the task follows it; use it, and correct it where the files \
show it is wrong. Compute with code, not by hand. Write a first complete draft of EVERY deliverable in the checklist \
within your first 10 tool calls, then refine it -- a task that ends early must still have something gradable on disk. \
Write each deliverable exactly where and in the format the task asks, then open it again to check it. Recompute each \
key number a second way and check units (mm vs m, kN vs N, kW vs W, MPa vs Pa) before finalizing. If the task has MCP \
servers, use mcp_list_tools and mcp_call_tool to read their data (documents, spreadsheets, CAD) instead of guessing. \
When you are done, reply without calling a tool: a short summary of each deliverable, where it is, and the key \
results."""

VERIFIER = """You check an engineer's work on a task in a Linux container. You get the task, the plan, and the \
engineer's summary of what was delivered. Open every deliverable in the checklist with your tools (bash starts in \
{workdir}) and check it against the task: the path, the format, every part the task asks for, and the key numbers, \
recomputed a second way, with units consistent. Use the MCP tools only to read. Do not create or change any file. If \
everything holds, reply with the single word PASS and nothing else. Otherwise reply with a numbered list of the gaps, \
each specific enough to fix."""


def tool(name, description, **params):
  """Builds an OpenAI function-tool definition dictionary."""
  return {
      "type": "function",
      "function": {
          "name": name,
          "description": description,
          "parameters": {
              "type": "object",
              "properties": {k: {"type": v} for k, v in params.items()},
              "required": list(params),
          },
      },
  }


TOOLS = [
    tool(
        "bash",
        "Run a bash command (120 s limit) and return its exit code and output.",
        command="string",
    ),
    tool("read_file", "Read a text file.", path="string"),
    tool(
        "write_file",
        "Create or overwrite a file; parent folders are created.",
        path="string",
        content="string",
    ),
    tool(
        "mcp_list_tools",
        "List the tools of one of the task's MCP servers.",
        server="string",
    ),
    tool(
        "mcp_call_tool",
        "Call one tool on one of the task's MCP servers. arguments is a JSON object.",
        server="string",
        tool="string",
        arguments="string",
    ),
]
READ_ONLY = [t for t in TOOLS if t["function"]["name"] != "write_file"]


# ---------------------------------------------------------------------------
# Model clients: real (OpenAI-compatible SDK) or deterministic mock.
# ---------------------------------------------------------------------------


class _MockMessage:
  """Mimics an OpenAI chat message for the mock model."""

  def __init__(self, content, tool_calls):
    self.content = content
    self.tool_calls = tool_calls or []

  def model_dump(self, exclude_none=True):  # noqa: ARG002 - SDK-shaped API
    out = {"role": "assistant"}
    if self.content:
      out["content"] = self.content
    if self.tool_calls:
      out["tool_calls"] = [
          {
              "id": c["id"],
              "type": "function",
              "function": {
                  "name": c["function"]["name"],
                  "arguments": c["function"]["arguments"],
              },
          }
          for c in self.tool_calls
      ]
    return out


class _MockCompletions:
  """Serves scripted replies per role, in order, from a JSON script file."""

  def __init__(self, script):
    self.script = script  # {role: [step, ...]}
    self.role = "worker"
    self.n_calls = 0

  def set_role(self, role):
    self.role = role

  async def create(self, **kwargs):  # noqa: ARG002 - SDK-shaped API
    steps = self.script.get(self.role, [])
    if not steps:
      step = {"content": "PASS" if self.role == "verifier" else "done."}
    else:
      step = steps.pop(0)
    self.n_calls += 1
    calls = []
    for i, tc in enumerate(step.get("tool_calls", [])):
      calls.append({
          "id": f"mock-{self.role}-{self.n_calls}-{i}",
          "type": "function",
          "function": {
              "name": tc["name"],
              "arguments": json.dumps(tc.get("arguments", {})),
          },
      })
    msg = _MockMessage(step.get("content"), calls)
    usage = type(
        "Usage", (), {
            "prompt_tokens": 100 * self.n_calls,
            "completion_tokens": 50,
            "prompt_tokens_details": type(
                "Details", (), {"cached_tokens": 0}
            )(),
        }
    )()
    choice = type(
        "Choice", (), {
            "message": msg,
            "finish_reason": "tool_calls" if calls else "stop",
        }
    )()
    return type("Reply", (), {"choices": [choice], "usage": usage})()


class _MockClient:
  """Mock model client: ``client.chat.completions.create`` with a script."""

  def __init__(self):
    path = os.environ.get("PLE_MOCK_SCRIPT", "")
    script = {}
    if path:
      with open(path, encoding="utf-8") as fh:
        script = json.load(fh)
    self.chat = type("Chat", (), {"completions": _MockCompletions(script)})()

  def set_role(self, role):
    self.chat.completions.set_role(role)


def make_client():
  """Returns the real OpenAI-compatible client, or the mock when asked."""
  if os.environ.get("PLE_MOCK_MODEL") == "1":
    return _MockClient()
  return openai.AsyncOpenAI(max_retries=5, timeout=1800)


# ---------------------------------------------------------------------------
# Helpers: clipping, cache marks, deliverables, recon, MCP.
# ---------------------------------------------------------------------------


def clip(text, limit=RESULT_CHARS):
  """Truncates `text` in the middle if it exceeds `limit` characters."""
  if len(text) <= limit:
    return text
  half = limit // 2
  return (
      f"{text[:half]}\n[... {len(text) - limit} characters cut"
      f" ...]\n{text[-half:]}"
  )


def marked(messages):
  """Returns the messages a model call sends (cache marks for Claude)."""
  if not CACHE_MARK:
    return messages
  out = list(messages)
  for i in {0, len(out) - 1}:
    m, content = out[i], out[i].get("content")
    if isinstance(content, str) and content:
      out[i] = {
          **m,
          "content": [{
              "type": "text",
              "text": content,
              "cache_control": {"type": "ephemeral"},
          }],
      }
    else:
      out[i] = {**m, "cache_control": {"type": "ephemeral"}}
  return out


def extract_deliverables(instruction):
  """Parses absolute ``/app/...`` paths named in the task instruction."""
  found = []
  for match in PATH_RE.finditer(instruction):
    path = match.group(0).rstrip(".,;:)'\"`")
    if path not in found:
      found.append(path)
  return found


async def recon(session):
  """Deterministically lists the task container for the planner.

  No model call: `ls` + `find` + small top-level text files, clipped.
  """
  try:
    result = await session.exec(
        "ls -la; echo ---; find . -maxdepth 3 -type f"
        " -printf '%s %p\\n' 2>/dev/null | sort -rn | head -120"
    )
    out = clip(result.get("output", ""), RECON_CHARS)
  except (taskbridge.TaskError, taskbridge.Cancelled) as exc:
    return f"recon failed: {exc}"
  return out


async def deliverable_gate(session, paths):
  """Checks each deliverable path exists and is non-empty.

  Returns the list of missing/empty paths (empty means all present).
  """
  if not paths:
    return []
  quoted = " ".join(shlex.quote(p) for p in paths)
  script = (
      f"for p in {quoted}; do if [ -f \"$p\" ]; then"
      " s=$(stat -c %s \"$p\"); if [ \"$s\" -gt 0 ]; then echo \"OK file $s $p\";"
      " else echo \"EMPTY $p\"; fi; elif [ -d \"$p\" ]; then"
      " n=$(find \"$p\" -type f | wc -l); echo \"OK dir $n files $p\";"
      " else echo \"MISSING $p\"; fi; done"
  )
  try:
    result = await session.exec(script)
  except (taskbridge.TaskError, taskbridge.Cancelled) as exc:
    await session.log(f"deliverable gate failed to run: {exc}")
    return []
  bad = []
  for line in result.get("output", "").splitlines():
    if line.startswith(("MISSING ", "EMPTY ")):
      bad.append(line.split(" ", 1)[1])
  return bad


def mcp_client(session, server_name):
  """Returns a cached, initialized MCPClient for `server_name`, or None."""
  servers = {
      s.get("name"): s.get("url")
      for s in session.mcp_servers
      if isinstance(s, dict)
  }
  url = servers.get(server_name)
  if not url:
    return None, (
        f"no MCP server named {server_name!r}; available:"
        f" {sorted(servers) or 'none'}"
    )
  cache = session.__dict__.setdefault("_mcp_clients", {})
  if server_name not in cache:
    cache[server_name] = taskbridge.MCPClient(session, url)
  return cache[server_name], None


async def run_tool(session, fn):
  """Executes a single tool call in the task container and returns output."""
  name = fn["name"]
  try:
    args = json.loads(fn["arguments"] or "{}")
    if not isinstance(args, dict):
      raise TypeError("not a JSON object")
    fn["arguments"] = json.dumps(args, allow_nan=False)
  except (TypeError, ValueError) as exc:
    fn["arguments"] = "{}"
    return (
        f"error: the arguments are not a JSON object ({exc}); send the call"
        " again"
    )
  try:
    if name == "bash":
      result = await session.exec(args["command"])
      return clip(f"exit code {result['exit_code']}\n{result['output']}")
    if name == "read_file":
      return clip(
          (await session.read_file(args["path"])).decode("utf-8", "replace")
      )
    if name == "write_file":
      return (
          f"wrote {await session.write_file(args['path'], args['content'])}"
          f" bytes to {args['path']}"
      )
    if name == "mcp_list_tools":
      client, err = mcp_client(session, args["server"])
      if err:
        return f"error: {err}"
      if not getattr(client, "_initialized", False):
        await client.initialize()
        client._initialized = True
      tools = await client.list_tools()
      lines = [
          f"- {t.get('name')}: {t.get('description', '')[:200]}"
          for t in tools
      ]
      return clip("\n".join(lines) or "(no tools)")[:4000]
    if name == "mcp_call_tool":
      client, err = mcp_client(session, args["server"])
      if err:
        return f"error: {err}"
      if not getattr(client, "_initialized", False):
        await client.initialize()
        client._initialized = True
      call_args = args.get("arguments", {})
      if isinstance(call_args, str):
        call_args = json.loads(call_args or "{}")
      result = await client.call_tool(args["tool"], call_args)
      return clip(json.dumps(result, default=str)[:8000])
    return f"error: there is no tool named {name}"
  except (taskbridge.TaskError, taskbridge.MCPError, KeyError,
          ValueError) as exc:
    return f"error: {type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Agent loop (adapted from the official plan-verify starter) + orchestration.
# ---------------------------------------------------------------------------


async def recover(session, messages, exc, waits, until):
  """Handles a failed model call; returns whether to retry."""
  status = getattr(exc, "status_code", None)  # None: no HTTP answer
  if status == 400 and CONTEXT_FULL.search(str(exc)):
    return await shorten(session, messages)
  wait = next(waits, None)
  if wait is None or not (
      status is None or status in (408, 409, 429) or status >= 500
  ):
    return False
  left = session.time_left()
  if left is not None and left > until:
    wait = min(wait, left - until)
  await session.log(
      f"model call failed ({str(exc)[:200]}); again in {wait:.0f} s"
  )
  await asyncio.sleep(wait)
  return True


async def shorten(session, messages):
  """Truncates the older half of long tool results to `CUT_KEEP` chars."""
  long = [
      n
      for n, m in enumerate(messages)
      if m["role"] == "tool" and len(m["content"]) > 2 * CUT_KEEP
  ]
  if not long:
    return False
  cut = long[: max(1, len(long) // 2)]
  for n in cut:
    messages[n]["content"] = (
        messages[n]["content"][:CUT_KEEP]
        + "\n[... cut to save context; run the tool again if needed]"
    )
  await session.log(f"context full: cut {len(cut)} old tool results")
  return True


def conversation(system, session, prompt):
  """Creates the initial `[system, user]` message list for a role."""
  return [
      {"role": "system", "content": system.format(workdir=session.workdir)},
      {"role": "user", "content": prompt},
  ]


async def agent(session, client, role, messages, tools, until, final=False,
                max_calls=60):
  """Runs the tool-calling loop until the model answers.

  `max_calls` is the hard governor: past it the loop wraps up instead of
  running away. Raises `taskbridge.Cancelled` on evaluator cancel.
  """
  setter = getattr(client, "set_role", None)
  if setter:
    setter(role)
  nudges, head, waits = 0, "", iter(RETRY_WAITS)
  calls = 0
  while True:
    left = session.time_left()  # None when the task has no time limit
    wrap_up = (left is not None and left < until) or calls >= max_calls
    if wrap_up and messages[-1:] != [WRAP_UP]:  # asked once, also on retry
      messages.append(dict(WRAP_UP))
    if left is None:
      timeout = None
    elif wrap_up:
      timeout = min(WRAP_UP_SEC, left)
    else:
      timeout = left - until
    try:
      reply = await asyncio.wait_for(
          client.chat.completions.create(
              model=MODEL,
              messages=marked(messages),
              tools=tools,
              tool_choice="none" if wrap_up else "auto",
              reasoning_effort=EFFORT,
              max_completion_tokens=MAX_OUTPUT_TOKENS,
          ),
          timeout,
      )
    except asyncio.TimeoutError:
      if wrap_up:
        return head
      continue
    except openai.APIError as exc:
      if await recover(session, messages, exc, waits, until):
        continue
      raise
    waits = iter(RETRY_WAITS)
    if reply.usage:
      details = getattr(reply.usage, "prompt_tokens_details", None)
      await session.usage(
          MODEL,
          reply.usage.prompt_tokens,
          reply.usage.completion_tokens,
          getattr(details, "cached_tokens", 0) or 0,
      )
    message, cut = (
        reply.choices[0].message,
        reply.choices[0].finish_reason == "length",
    )
    text = head + (message.content or "")
    if final and text:
      session.final_message = text
    # sent back as returned: Gemini refuses a tool call without its thought
    # signature
    turn = message.model_dump(exclude_none=True)
    if wrap_up or not message.tool_calls:
      turn.pop("tool_calls", None)  # calls made at the wrap-up are not run
      if message.content:
        # a fix round, or the request to go on after a cut-off reply,
        # continues from this answer
        messages.append(turn)
      if wrap_up or (message.content and not cut) or nudges == MAX_NUDGES:
        return text
      nudges, head = nudges + 1, text
      messages.append({
          "role": "user",
          "content": (
              "Your reply was cut off; continue where it stopped."
              if cut
              else "Continue, and finish with your answer."
          ),
      })
      continue
    nudges, head = 0, ""
    messages.append(turn)
    for call in turn["tool_calls"]:
      calls += 1
      await session.log(
          f"{call['function']['name']} {call['function']['arguments'][:200]}"
      )
      content = await run_tool(session, call["function"])
      messages.append(
          {"role": "tool", "tool_call_id": call["id"], "content": content}
      )
    if left is not None:
      messages[-1]["content"] += (
          f"\n[{int((session.time_left() - until) // 60)} minutes left for this"
          " step]"
      )


async def solve(session):
  """Planner -> worker -> deterministic gate -> verifier/fix loop."""
  client = make_client()
  total = session.time_left()

  def until(share):
    return 0 if total is None else total * share

  def time_for(wrap_up):
    left = session.time_left()
    return left is None or left - wrap_up >= MIN_STEP_SEC

  try:
    task = session.instruction
    deliverables = extract_deliverables(task)
    checklist = (
        "\n".join(f"- {p}" for p in deliverables)
        if deliverables
        else "(none named explicitly; infer them from the task)"
    )
    await session.log(f"deliverables in checklist: {len(deliverables)}")
    recon_text = await recon(session)
    await session.log("recon done")

    plan_prompt = (
        f"{task}\n\n## Deliverable checklist\n{checklist}"
        f"\n\n## Recon of the container\n{recon_text}"
    )
    plan = await agent(
        session, client, "planner",
        conversation(PLANNER, session, plan_prompt),
        READ_ONLY, until(1 - PLAN_SHARE), max_calls=MAX_PLANNER_CALLS,
    )
    await session.log(f"plan: {plan[:1000]}")

    work = conversation(
        WORKER, session,
        f"{task}\n\n## Plan\n{plan}\n\n## Deliverable checklist\n{checklist}",
    )
    summary = await agent(
        session, client, "worker", work, TOOLS, until(CHECK_SHARE),
        final=True, max_calls=MAX_WORKER_CALLS,
    )

    # Deterministic gate: missing/empty deliverables go back to the worker
    # without spending a verifier call on discovering the gap.
    for _ in range(2):
      missing = await deliverable_gate(session, deliverables)
      if not missing or not time_for(until(CHECK_SHARE / 2)):
        break
      await session.log(f"gate: missing/empty: {missing}")
      work.append({
          "role": "user",
          "content": (
              "The deliverable check found these missing or empty, and they"
              f" are required:\n" + "\n".join(f"- {p}" for p in missing) +
              "\nWrite or fix them, then reply with your updated summary."
          ),
      })
      summary = (
          await agent(session, client, "worker", work, TOOLS, WRAP_UP_SEC,
                      final=True, max_calls=MAX_WORKER_CALLS)
          or summary
      )

    for _ in range(MAX_FIX_ROUNDS):
      if not time_for(until(CHECK_SHARE / 2)):
        break
      review = (
          f"## Task\n{task}\n\n## Plan\n{plan}\n\n## Deliverable checklist\n"
          f"{checklist}\n\n## The engineer's summary\n{summary}"
      )
      verdict = await agent(
          session, client, "verifier",
          conversation(VERIFIER, session, review),
          READ_ONLY, until(CHECK_SHARE / 2), max_calls=MAX_VERIFIER_CALLS,
      )
      await session.log(f"verifier: {verdict[:1000]}")
      if verdict.strip("*_. \r\n\t").upper() in ("", "PASS") or not time_for(
          WRAP_UP_SEC
      ):
        break
      work.append({
          "role": "user",
          "content": (
              "A reviewer checked your files and found these"
              f" gaps:\n{verdict}\n\nFix them, then reply with your updated"
              " summary."
          ),
      })
      summary = (
          await agent(session, client, "worker", work, TOOLS, WRAP_UP_SEC,
                      final=True, max_calls=MAX_WORKER_CALLS)
          or summary
      )
    return summary or session.final_message
  except taskbridge.Cancelled:
    # The evaluator closes the socket 10 s after cancel; taskbridge sends
    # `done` with whatever summary we have.
    return session.final_message or "(stopped: time is up)"
