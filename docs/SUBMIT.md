# Submit guide — exact steps for the user (Najibul)

Nothing below is done by the agent: every step needs your Kaggle /
Hugging Face / GitHub account. No payment is made by the agent at any
point; the only costs are model tokens for the local dev run (your key
or your GCP project) and your time.

## 0. What is ready

- Harness repo (local): `~/workspace/big-prize/kaggle-harness/`
  — `submission.yaml`, `serve.py`, `harness.py`, `taskbridge.py`,
  `requirements.txt`, `LICENSE` (Apache-2.0), `README.md`, `tests/`,
  `docs/` (Writeup draft + architecture figure).
- Verified: `kit validate` = ok; offline protocol tests 3/3 pass
  (smoke, MCP, cancel).
- **Not ready:** `artifacts/` (needs a real dev run) and the final
  Writeup figures 2–3 (need the dev run's numbers).

## 1. Accounts (do once)

1. Kaggle account (free): sign in at kaggle.com, open the competition
   page, click **Join Competition** and accept the rules.
   Competition: `https://www.kaggle.com/competitions/physical-engineerings-last-exam`
   Deadline: **Jan 5, 2027 23:59 UTC** (Jan 6, 2027 06:59 WIB).
2. Hugging Face account (free): open
   `https://huggingface.co/datasets/google/physical-engineerings-last-exam`,
   accept the dataset terms, then create a **read token** at
   `https://huggingface.co/settings/tokens`. Save it as `HF_TOKEN`.
3. GitHub: the repo `DjiwaTsakit/ple-harness` (or any name) must exist
   and be **public** at competition close. If it stays private during
   the competition, install the `ple-submission` GitHub App on it.

## 2. Machine for the dev run (do once)

You need a machine with **Docker** (local daemon; remote `DOCKER_HOST`
is rejected by the kit) and `uv`. A laptop with Docker Desktop works;
a cloud VM with Docker works too. This build VM has neither Docker nor
a model key, which is why the dev run was not done here.

Clone the kit and this harness side by side:

```bash
git clone https://github.com/google-research/ple ple-kit
git clone https://github.com/DjiwaTsakit/ple-harness ple-harness   # after step 4
export HF_TOKEN=<your Hugging Face read token>
uv tool install harbor==0.20.0 --with websockets
```

## 3. Model for the local dev run (pick one)

**Option A — Google-sponsored models via local proxy (recommended):**
needs a Google Cloud project (billing enabled on your GCP account;
the proxy bills your project for local runs — Stage 2 itself is free).

```bash
gcloud auth application-default login
export VERTEXAI_PROJECT=<your-gcp-project> MODEL_PROXY_KEY=$(openssl rand -hex 24)
# from the kit clone:
kit/model_proxy/start.sh &
export MODEL_PROXY_URL=http://localhost:4000
```

**Option B — your own API key (local runs only, then switch back):**
put the key in a file OUTSIDE the repo, e.g. `~/ple-keys.env`:

```
ANTHROPIC_API_KEY=sk-ant-...
```

and temporarily set `model_api: anthropic/claude-opus-5-5` (or
`openai/<model>`) in a scratch copy of `submission.yaml` for the dev
run. **Before committing, switch `model_api` back to
`google-cloud/claude-opus-5-5`** — the rules explicitly allow this
switch after generating artifacts on a local/personal model, and it
does not disqualify you. Never commit a key; a repo containing `.env`
must be private.

## 4. Push the harness to GitHub

```bash
cd ple-harness
git add -A && git commit -m "PLE harness submission"
git remote add origin https://github.com/DjiwaTsakit/ple-harness.git
git push -u origin main
git rev-parse HEAD   # <-- save this 40-char SHA, the Writeup needs it
```

## 5. Full local check

From the kit clone (`ple-kit/`):

```bash
uv run python -m kit check ../ple-harness            # build, model, listen, smoke, mcp, artifacts
uv run python -m kit check ../ple-harness --cancel-test   # also the cancel stage
```

It must finish with `ready to submit`. Fix whatever stage fails
(logs in `~/.cache/plebench/djiwa-ple-harness/`) before continuing.

## 6. Run the dev set (generates artifacts/)

```bash
uv run python eval/run.py ../ple-harness
# single task re-run: uv run python eval/run.py ../ple-harness --tasks <id>
uv run python -m kit artifacts ../ple-harness        # validate artifacts/
```

This writes `ple-harness/artifacts/` (one folder per dev task +
`manifest.json`). It runs 29 tasks; each can take up to 6 hours, but
the reference run finished far faster. If the LLM judge fails mid-run,
re-grade without re-running trials:

```bash
uv run python eval/run.py --regrade runs/<name>-<time>
```

## 7. Finish the Writeup with real numbers

Open `docs/WRITEUP.md` and replace the pending parts:

- **Figure 2 (score vs cost):** plot dev mean score vs tokens/calls
  for the ablation grid (gate on/off, MCP on/off, fix rounds 0/1/2,
  worker cap 60/150, effort max/high). Mark the plateau.
- **Figure 3 (failure breakdown):** count dev tasks by failure class
  from the run's `manifest.json` + trial logs.
- **Cross-model table:** run the same harness with
  `model_api: google-cloud/gemini-3.1-pro-preview` (one-line change +
  fresh `eval/run.py`) and compare.
- Keep the final text **under 2,000 words** (draft is ~1,360).

## 8. Commit everything together and submit on Kaggle

```bash
cd ple-harness
git add -A && git commit -m "harness and dev artifacts" && git push
git rev-parse HEAD   # <-- the SHA for the Writeup
```

Then on Kaggle: competition page → **Writeups** tab → **New Writeup**
→ paste the final Writeup text, attach the 3 figures → under
**Project Links**, put the GitHub repo URL and the 40-char commit SHA
at the top → **Submit**.

Notes: each participant has **3 scored submissions total**, one in the
queue/evaluation at a time. Evaluation takes about a day once it
starts. Stage 1 (Writeup, 100 pts) is a qualification gate; the **top
100** advance to Stage 2 (56 hidden tasks × 3 runs). Stage 2 needs a
mean score of **at least 0.138** to qualify for the prizes; final rank
is by Stage 2 mean score among Pareto-frontier systems.

## 9. If something fails

| Symptom | Fix |
|---|---|
| `kit check` build fails | Read `~/.cache/plebench/djiwa-ple-harness/build.log`; pin/check `requirements.txt`. |
| Smoke fails (never listens) | Must bind `0.0.0.0:$PORT` within 120 s — already the case in `serve.py`; check the serve log. |
| Model 401 | Key/proxy wrong — recheck `MODEL_PROXY_URL`/`MODEL_PROXY_KEY` or your key file. |
| No artifacts | Run `eval/run.py` first; never create `artifacts/` by hand. |
| Submission refused: no usable artifacts | Run `python -m kit artifacts` to see which task folders fail; rerun those with `--tasks <id>`. |
