# Kaggle Writeup (DRAFT) — Djiwa PLE harness

> **Status: draft, not submittable as-is.** Figure 1 (architecture) is final.
> Figures 2 (score vs cost) and 3 (dev-set failure breakdown) need a real
> dev-set run (`eval/run.py` on the 29 public tasks), which needs a Hugging
> Face token, Docker, and a model key/proxy — see `docs/SUBMIT.md`.
> No score in this draft is measured on the dev set; where a number appears,
> its source is stated. Word count of the final text must stay under 2,000.

## Headline finding

Most zero-score engineering tasks are not reasoning failures. They are
plumbing failures: the deliverable was never written, was written to the
wrong path, or the run ended before anything gradable existed on disk.
So this harness spends its complexity budget on deterministic guardrails
around the model — recon before the first call, a deliverable checklist
parsed from the instruction, a gate that checks files exist before the
verifier spends a call, and a hard cap on tool calls — and keeps the model
side to a simple three-role loop. The model does the engineering; the
harness makes sure the engineering reaches the grader.

## How it works

Figure 1 is the architecture. `serve.py` is a WebSocket server (vendored
`taskbridge.py` from the official kit, Apache-2.0) that hands each task to
`harness.solve()`. Three roles run in separate conversations on Claude
Opus 5.5 (`google-cloud/claude-opus-5-5`):

1. **Planner (read-only, first 10% of task time).** It gets the task, a
   deterministic recon summary (directory listing + file inventory, taken
   by the harness itself before any model call), and the deliverable
   checklist. It writes a plan per deliverable: exact path, format, data
   and method, and how to verify it.
2. **Worker (until 25% of time remains).** It follows the plan, computing
   with code, not by hand. It must write a first complete draft of every
   deliverable within its first 10 tool calls, then refine. It recomputes
   each key number a second way and checks units (mm vs m, kN vs N,
   kW vs W) before finalizing. It can call the task's MCP servers
   (documents, spreadsheets, CAD) — the official starters never touch
   MCP, and several dev tasks keep their source data behind it.
3. **Verifier (fresh context: task + plan + worker summary only).** It
   re-opens every deliverable, recomputes the key numbers, and replies
   `PASS` or a numbered gap list. Gaps go back to the worker for up to
   two fix rounds. The run always ends with `done` and a final message
   naming each deliverable and its key results; on cancel it ends with
   the best summary so far.

Two deterministic pieces sit outside the model. The **deliverable gate**
runs `stat` on every checklist path after the worker finishes: a missing
or empty file goes back to the worker without spending a verifier call on
discovering the gap. The **tool-call governor** caps calls per role
(planner 40, worker 150, verifier 40); past the cap the loop wraps up.
A 6-hour task with a stuck model must still end with `done` and files on
disk, because an ungraded task scores 0 and a crashed one cannot be
retried into a pass.

Model choice: Opus 5.5 is the strongest reasoning model among the eleven
sponsored models, and it is also the Stage 2 rubric judge — its reading
of a deliverable is, by construction, close to how the deliverable will
be judged. It is expensive, but prizes rank by mean score among systems
on the performance–cost Pareto frontier; a high scorer is on the frontier
unless another system beats it on both score and cost. If Opus proves
too slow on the dev set, the fallback is Gemini 3.1 Pro (preview): the
harness talks OpenAI-compatible chat completions, so the model is one
line in `submission.yaml` plus the cache-mark behaviour (Claude needs
explicit `cache_control` marks on the system prompt and newest message;
Gemini caches on its own).

## A concrete task, walked through

Take `data-hall-mep-routing` from the public dev set (mechanical,
checks-graded, 6-hour limit): clash-free MEP routing through a data
hall, deliverable a single `solution.py` under `/app/files/.../output/`.
A licensed engineer would first read the hall model and the routing
constraints, sketch the route, run a clash check, and only then write the
solution. The harness mirrors that order: recon lists the model files,
the planner names the exact output path and the clash-check method, the
worker writes a first `solution.py` early (a route that satisfies the
constraints, even if not yet optimal), then refines it against the clash
check, and the verifier re-runs the check on the final file. Where the
trajectory differs from the engineer's is instructive: the worker never
"looks" at a drawing the way an engineer does — it reads files and tool
output — so tasks whose critical information lives only in a CAD view or
a scanned callout are the ones where it must fall back to MCP or to
recomputing from the model files. That is also why the worker is told to
recompute numbers rather than trust its first pass: the model's first
answer is a draft, and the second computation is the check.

## Insight & failure analysis

What local testing actually proved (mock model, fake evaluator, no real
model calls): the full protocol loop works end to end — 3/3 offline
cases pass (smoke write, MCP read-then-write, cancel-during-a-long-command
ends in a clean `done`). Two harness-level failures surfaced and were
fixed. First, the deliverable gate reported a written file as missing:
the test evaluator mapped `/app/...` paths for reads and writes but not
for shell commands, so `stat` looked in the wrong place — a reminder
that the gate must be validated against the real container layout, where
the workdir *is* `/app`. Second, a mock-script exhaustion returned a
bare "done." as a worker summary, which the final message then carried
verbatim — test-only, but it showed why the final message must be built
from the worker's summary and the gate result, not from whatever the
last model turn happened to say.

The failure classes we expect on the real dev set, in the order the
harness is built to prevent them, are: (1) missing or wrong-path
deliverable — prevented by the checklist + gate; (2) stopping early with
no gradable file — prevented by the early-draft rule; (3) unit and
arithmetic slips — mitigated by recompute + verifier; (4) source data
never read because it sits behind MCP — prevented by giving the worker
MCP tools at all; (5) context overflow on drawing-heavy tasks —
mitigated by middle-clipping tool results and truncating the oldest
results first; (6) runaway loops — stopped by the governor. Figure 3
will be the measured breakdown across the 29 dev tasks once the run
exists; until then this list is a design claim, not a measurement.

Planned ablations on the dev set, each a one-line change: gate on/off,
MCP tools on/off, verifier rounds 0/1/2, worker call cap 60/150,
reasoning effort max/high. The question each answers is whether the
guardrail earns its cost. My prior is that the gate and the early draft
are nearly free and save whole tasks, while the second fix round is the
first thing to cut if cost dominates.

## Cross-model generalizability

Not measured yet. The plan is to run the same harness on the 29 dev
tasks with Opus 5.5 and with Gemini 3.1 Pro (preview), then report which
changes help every model (expected: checklist, gate, early draft) and
which help only one (expected: cache marks matter for Claude cost;
reasoning-effort levels differ by family). The harness is model-agnostic
by construction — one OpenAI-compatible client, no provider-specific
tools — so the comparison is a config change, not a rewrite. The
comparison table goes here once the runs exist.

## Efficiency & scaling

Figure 2 (score vs cost, pending the dev run) will plot dev-set mean
score against tokens and model calls for the ablation grid above, mark
where accuracy plateaus, and estimate remaining headroom. The design
bet is that accuracy plateaus after one fix round and that the worker
call cap binds only on the hardest tasks; if the curve is still rising
at the cap, the cap — not the model — is the bottleneck, and raising it
is cheaper than switching models. Token usage is reported to the
evaluator per call (`usage` frames), so cost is measured, not estimated.

## What this entry is, honestly

A complete, kit-validated harness (`kit validate`: ok) with a verified
protocol implementation and three guardrails aimed at the commonest
zero-score causes — but with no measured dev-set score yet, because the
dev run needs accounts and compute this build did not have. The next
step is a real run; the writeup's figures 2 and 3, and any claim about
where this entry ranks, wait for it.
