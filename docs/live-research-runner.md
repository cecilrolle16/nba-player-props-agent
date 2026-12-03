# Live research runner (HOU/OKC smoke)

Research and projections only. **No bets.** `live_recommendation` stays false. Telegram is not wired yet.

## What it does

`python live_research.py` runs one points research report for a Houston player already in `config/odds-player-map.json` (default: Alperen Sengun). It uses:

- Temporary smoke thresholds in `config/research-decision.smoke.yaml` (`minimum_ev=0.01`, `minimum_probability_edge=0.01`, `edge_benchmark=raw_implied`, label `synthetic_test`, **not validated**)
- Synthetic history shaped like the offline demo (so the pipeline can calculate baseline + residual without a full live slate orchestrator)
- Safe `.env` load for `THE_ODDS_API_KEY` / `API_SPORTS_KEY` (presence only in output; values never printed)

## Run locally

From the repo root (after merging master that includes API-Sports):

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
cp .env.example .env        # if needed
# put THE_ODDS_API_KEY and API_SPORTS_KEY in .env (do not commit)
python live_research.py
```

Optional:

```bash
python live_research.py --minutes 34 --player-id player:1630578
python live_research.py --live-event <odds_api_event_id>
```

`--live-event` only probes The Odds API when `THE_ODDS_API_KEY` is present. An empty schedule directory means accepted quotes may still be zero; the probe reports state/reason without secrets.

## Constraints

- Slate scope: **HOU/OKC mapped players only** until a reviewed map expands
- API-Sports player map ships empty; injury row in the smoke is synthetic clearance
- You place any real bet yourself; this runner never stakes
