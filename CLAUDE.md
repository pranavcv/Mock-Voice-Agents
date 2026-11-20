# netra-voice-loadlab

Mocks and tooling to load-test the Netra voice simulation without paid providers, and to compare the three-service
architecture (`../netra-voice-subsystems`) with the single service (`../netra-voice-agent`).

**Read `docs/CONTEXT.md` first.** It covers the goal, what is built, how to run it locally against the backend
(`../combat-ai-core`), the branches, findings so far and the plan. Then: `docs/GAPS.md` (what is not covered, known
issues), `docs/JOURNEY.md` (design decisions), `docs/RUNBOOK.md` (staging campaign).

## Commands

- Checks: `uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest` (warnings are errors).
- Local stack: `scripts/local-stack.sh up | down [--all] | status | restart | logs [name]`.
- CLI: `uv run loadlab aut | providers | corpus build | drive | verify | sink | bench` (`--help` on each).
- Dashboard: edit `deploy/grafana/dashboard.py`, then run it to regenerate the JSON.

## Conventions

- Python 3.13, uv, ruff (line 110), pyright standard; same style as netra-voice-subsystems.
- Every mock event must validate against the bridge's `STANDARD_PAYLOADS` (`tests/test_contract.py`).
- The mocks must stay much cheaper than what they load: no decoding or resampling per call; watch the "Mock health"
  metrics.
- Never commit corpus audio (`corpus-data/`) or `.local-stack/` (it holds a generated env with secrets).
- Record scope cuts and findings in `docs/GAPS.md`, and decisions in `docs/JOURNEY.md` or `docs/CONTEXT.md`.
