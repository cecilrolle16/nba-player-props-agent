"""HOU/OKC live-research smoke runner.

Research and projections only. live_recommendation stays false. No stakes.
Telegram is not connected here. Temporary smoke thresholds live in
config/research-decision.smoke.yaml and are not validated operational cutoffs.

Default mode builds one points research report for a mapped Houston player
using the shipped HOU/OKC odds player map identities and synthetic history
shaped like the offline demo. Optional --live-odds requires THE_ODDS_API_KEY
and an Odds API event id; failures are reported without printing secrets.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from contracts.analysis import AnalysisSubject
from contracts.common import GameStatus, Market, Side, SourceId
from contracts.configuration import (
    ResearchDecisionSettings,
    load_odds_api_settings,
    load_player_name_map,
    load_research_decision,
)
from contracts.distribution import BASELINE_VERSION
from contracts.evidence import AvailabilityEvidence, MinutesEvidence, RoleEvidence
from contracts.integer_residual import ResidualTarget, ResidualTrainingRow
from contracts.injury import InjuryReport
from contracts.common import InjuryStatus
from contracts.market import MarketQuoteInput
from contracts.pipeline import PipelineInput
from contracts.player_log import PlayerGameLog
from contracts.projection import Projection
from contracts.roster import RosterEntry
from contracts.schedule import ScheduleGame
from ingestion.adapters.odds_api_markets import OddsApiMarketAdapter, api_key_from_environment
from pipeline.env_load import load_dotenv, secret_presence
from pipeline.run import run_pipeline
from projection.residual import fit_integer_residual
from rules.catalog import load_rules

ROOT = Path(__file__).resolve().parents[2]
JSON_MARKER = "--- live-research-json ---"
SMOKE_POLICY_PATH = ROOT / "config" / "research-decision.smoke.yaml"
PLAYER_MAP_PATH = ROOT / "config" / "odds-player-map.json"
# Default smoke subject: Alperen Sengun (Houston), already in the shipped map.
DEFAULT_PLAYER_ID = "player:1630578"
DEFAULT_TEAM_ID = "team:1610612745"
DEFAULT_OPPONENT_ID = "team:1610612760"
DEFAULT_PROVIDER_NAME = "Alperen Sengun"
TARGET_GAME = "game:smoke-hou-okc-2026-11-01"
HISTORY_POINTS = 22
HISTORY_ASSISTS = 5
HISTORY_REBOUNDS = 9
HISTORY_MINUTES = 32.0
HISTORY_COUNT = 5
TRAINING_COUNT = 8
KNOWN = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
AS_OF = datetime(2026, 11, 1, 23, 0, tzinfo=timezone.utc)
TIP = datetime(2026, 11, 2, 0, 30, tzinfo=timezone.utc)
QUOTE_AT = datetime(2026, 11, 1, 22, 40, tzinfo=timezone.utc)
DISTRIBUTION_AT = datetime(2026, 11, 1, 22, 50, tzinfo=timezone.utc)

ASSUMPTIONS = (
    "Mode is a HOU/OKC smoke using the shipped odds-player-map identities only.",
    "Temporary smoke thresholds come from config/research-decision.smoke.yaml (synthetic_test label).",
    "Those minima are not validated operational cutoffs and not a claim of profit.",
    "Default path uses synthetic history and a constructed quote; it does not place a bet.",
    "live_recommendation stays false. Stake and bankroll stay null.",
    "Telegram delivery is not wired in this runner.",
    "API-Sports player map remains empty; injuries are synthetic clearance evidence only.",
)


def load_smoke_policy() -> ResearchDecisionSettings:
    status, policy = load_research_decision(SMOKE_POLICY_PATH)
    if status.state.value != "available" or policy is None:
        raise RuntimeError(status.reason or "smoke_policy_unavailable")
    if policy.recommendations_enabled is not False:
        raise RuntimeError("smoke policy must keep recommendations_enabled false")
    return policy


def _mapped_player(player_id: str = DEFAULT_PLAYER_ID):
    status, mapping = load_player_name_map(PLAYER_MAP_PATH)
    if status.state.value != "available" or mapping is None:
        raise RuntimeError(status.reason or "player_map_unavailable")
    for item in mapping.players:
        if item.canonical_player_id == player_id:
            return item
    raise RuntimeError(f"player_not_in_hou_okc_map:{player_id}")


def _subject(player_id: str, expected_minutes: float) -> AnalysisSubject:
    mapped = _mapped_player(player_id)
    if mapped.canonical_team_id != DEFAULT_TEAM_ID:
        # Keep the smoke on Houston as the home side for the constructed game.
        raise RuntimeError("default smoke expects a Houston-mapped player")
    quote = MarketQuoteInput(
        snapshot_id="snapshot:smoke-hou-okc-points-over",
        canonical_game_id=TARGET_GAME,
        canonical_player_id=player_id,
        raw_player_name=mapped.provider_name,
        market=Market.POINTS,
        side=Side.OVER,
        line=22.5,
        american_odds="-110",
        book="smoke-book",
        captured_at=QUOTE_AT,
        available_at=QUOTE_AT,
        source_ids=(SourceId(provider_id="smoke-markets", native_id="hou-okc-points-over"),),
    )
    return AnalysisSubject(
        as_of=AS_OF,
        market=Market.POINTS,
        canonical_player_id=player_id,
        canonical_game_id=TARGET_GAME,
        snapshot=quote,
        injury=InjuryReport(
            canonical_player_id=player_id,
            canonical_team_id=DEFAULT_TEAM_ID,
            status=InjuryStatus.AVAILABLE,
            detail="Smoke clearance — not a live API-Sports injury row",
            reported_at=QUOTE_AT - timedelta(minutes=30),
            available_at=QUOTE_AT - timedelta(minutes=30),
            source_ids=(SourceId(provider_id="smoke-injuries", native_id="clearance"),),
        ),
        historical_projections=(
            Projection(
                canonical_projection_id="projection:smoke-hist-1",
                canonical_player_id=player_id,
                canonical_game_id=TARGET_GAME,
                market=Market.POINTS,
                mean=22.0,
                is_historical=True,
                model_version="none",
                rules_version="2026-10-29.nba-props-angles",
                snapshot_id="snapshot:smoke-hist-1",
                projected_at=QUOTE_AT,
                available_at=QUOTE_AT,
                source_ids=(SourceId(provider_id="smoke-projections", native_id="hist-1"),),
            ),
        ),
        historical_required=True,
        availability=AvailabilityEvidence(
            snapshot_id="snapshot:smoke-availability",
            status_known=True,
            injury_news=False,
            available_at=QUOTE_AT - timedelta(minutes=30),
        ),
        minutes=MinutesEvidence(
            snapshot_id="snapshot:smoke-minutes",
            known=True,
            expected_minutes=expected_minutes,
            changed=False,
            restricted=False,
            available_at=QUOTE_AT - timedelta(minutes=30),
        ),
        role=RoleEvidence(
            snapshot_id="snapshot:smoke-role",
            changed=False,
            available_at=QUOTE_AT - timedelta(minutes=30),
        ),
        requested_adjustments=(),
    )


def _bundle(subject: AnalysisSubject, policy: ResearchDecisionSettings) -> PipelineInput:
    player_id = subject.canonical_player_id
    logs = []
    games = []
    snapshot_ids = []
    for index in range(1, HISTORY_COUNT + 1):
        game_id = f"game:smoke-hist-{index:02d}"
        snapshot_id = f"snapshot:smoke-hist-{index:02d}-log"
        tip = datetime(2026, 10, 8 + index * 3, tzinfo=timezone.utc)
        logs.append(
            PlayerGameLog(
                canonical_player_id=player_id,
                canonical_game_id=game_id,
                canonical_team_id=DEFAULT_TEAM_ID,
                points=HISTORY_POINTS,
                assists=HISTORY_ASSISTS,
                rebounds=HISTORY_REBOUNDS,
                minutes=HISTORY_MINUTES,
                available_at=KNOWN,
                source_ids=(SourceId(provider_id="smoke-logs", native_id=game_id),),
            )
        )
        games.append(
            ScheduleGame(
                canonical_game_id=game_id,
                snapshot_id=f"snapshot:smoke-hist-{index:02d}-schedule",
                season="2026-27",
                home_team_id=DEFAULT_TEAM_ID,
                away_team_id=DEFAULT_OPPONENT_ID,
                status=GameStatus.FINAL,
                tip_at=tip,
                available_at=KNOWN,
                source_ids=(SourceId(provider_id="smoke-schedule", native_id=game_id),),
            )
        )
        snapshot_ids.append(snapshot_id)
    schedule = ScheduleGame(
        canonical_game_id=TARGET_GAME,
        snapshot_id="snapshot:smoke-hou-okc-schedule",
        season="2026-27",
        home_team_id=DEFAULT_TEAM_ID,
        away_team_id=DEFAULT_OPPONENT_ID,
        status=GameStatus.SCHEDULED,
        tip_at=TIP,
        available_at=KNOWN,
        source_ids=(SourceId(provider_id="smoke-schedule", native_id="hou-okc"),),
    )
    roster = RosterEntry(
        canonical_player_id=player_id,
        canonical_team_id=DEFAULT_TEAM_ID,
        season="2026-27",
        display_name=subject.snapshot.raw_player_name,
        active=True,
        available_at=KNOWN,
        source_ids=(SourceId(provider_id="smoke-roster", native_id=player_id),),
    )
    return PipelineInput(
        subject=subject,
        schedule=schedule,
        roster=roster,
        player_logs=tuple(logs),
        log_snapshot_ids=tuple(snapshot_ids),
        history_games=tuple(games),
        research_policy=policy,
    )


def _fit_residual(bundle: PipelineInput, catalog) -> object:
    preview = run_pipeline(bundle, catalog)
    projection = preview.projection
    if projection.mean is None or projection.expected_minutes is None or projection.model_version != BASELINE_VERSION:
        raise RuntimeError(projection.missingness or "baseline_not_calculated")
    observed = int(round(projection.mean))
    target = ResidualTarget(
        canonical_player_id=bundle.subject.canonical_player_id,
        canonical_game_id=TARGET_GAME,
        market=bundle.subject.market,
        model_version=BASELINE_VERSION,
        baseline_mean=projection.mean,
        expected_minutes=projection.expected_minutes,
        decision_cutoff=bundle.subject.as_of,
        source_ids=projection.source_ids,
    )
    rows = []
    for index in range(1, TRAINING_COUNT + 1):
        decision_cutoff = datetime(2026, 10, index, 18, 0, tzinfo=timezone.utc)
        rows.append(
            ResidualTrainingRow(
                canonical_player_id=bundle.subject.canonical_player_id,
                canonical_game_id=f"game:smoke-train-{index:02d}",
                market=bundle.subject.market,
                model_version=BASELINE_VERSION,
                predicted_mean=projection.mean,
                expected_minutes=projection.expected_minutes,
                decision_cutoff=decision_cutoff,
                prediction_available_at=decision_cutoff - timedelta(hours=1),
                observed_stat=float(observed),
                outcome_available_at=decision_cutoff + timedelta(hours=1),
                played=True,
                split="train",
                source_ids=(SourceId(provider_id="smoke-training", native_id=f"train-{index:02d}"),),
            )
        )
    fit = fit_integer_residual(target, tuple(rows))
    if fit.distribution is None:
        raise RuntimeError(fit.reason or "residual_not_calculated")
    return fit.distribution


def _probe_live_odds(event_id: str) -> dict[str, object]:
    """Attempt one Odds API event fetch. Never includes secret values."""

    presence = secret_presence("THE_ODDS_API_KEY")
    if not presence["THE_ODDS_API_KEY"]:
        return {"attempted": False, "reason": "missing_api_key", "event_id": event_id}
    status, settings = load_odds_api_settings(ROOT / "config" / "odds-api.example.yaml")
    if status.state.value != "available" or settings is None:
        return {"attempted": False, "reason": status.reason or "odds_settings_unavailable", "event_id": event_id}
    adapter = OddsApiMarketAdapter.from_settings(settings, cache_dir=ROOT / "data" / "cache" / "odds-api")
    # Directory/player maps are required for normalization; without a schedule
    # directory this probe only checks auth/transport and returns the adapter reason.
    key = api_key_from_environment()
    result = adapter.fetch_event_odds(
        event_id,
        directory=__import__("ingestion.adapters.nba_api_schedule", fromlist=["GameDirectory"]).GameDirectory(
            season="2026-27",
            season_type="Regular Season",
            retrieved_at=KNOWN,
            abbreviations={"HOU": DEFAULT_TEAM_ID, "OKC": DEFAULT_OPPONENT_ID},
            games={},
            blocked={},
        ),
        players={DEFAULT_PROVIDER_NAME: DEFAULT_PLAYER_ID},
        team_names={"Houston Rockets": "1610612745", "Oklahoma City Thunder": "1610612760"},
        api_key=key,
    )
    return {
        "attempted": True,
        "event_id": event_id,
        "state": result.state.value,
        "reason": result.reason,
        "accepted_quotes": len(result.records),
        "quarantined": len(result.quarantined),
    }


def run_smoke(*, expected_minutes: float = 34.0, player_id: str = DEFAULT_PLAYER_ID, live_event_id: str | None = None) -> dict[str, object]:
    """Run one HOU/OKC research smoke and return a JSON-ready document."""

    secrets = load_dotenv(ROOT / ".env")
    policy = load_smoke_policy()
    catalog = load_rules(ROOT / "config" / "custom-rules.json")
    subject = _subject(player_id, expected_minutes)
    bundle = _bundle(subject, policy)
    distribution = _fit_residual(bundle, catalog)
    report = run_pipeline(
        bundle.model_copy(
            update={
                "residual_distribution": distribution,
                "distribution_available_at": DISTRIBUTION_AT,
                "research_policy": policy,
            }
        ),
        catalog,
    )
    if report.live_recommendation is not False or report.recommendation != "none":
        raise RuntimeError("live_recommendation_must_stay_false")
    if report.research_decision.live_recommendation is not False:
        raise RuntimeError("research_live_recommendation_must_stay_false")
    if report.research_decision.stake is not None or report.research_decision.bankroll_sizing is not None:
        raise RuntimeError("stake_and_bankroll_must_stay_null")

    live_probe = None if live_event_id is None else _probe_live_odds(live_event_id)
    research = report.research_decision
    return {
        "runner": "live-research-smoke",
        "slate_scope": "HOU/OKC mapped players only",
        "player_id": player_id,
        "provider_name": subject.snapshot.raw_player_name,
        "market": subject.market.value,
        "line": subject.snapshot.line,
            "side": subject.snapshot.side,
        "assumptions": ASSUMPTIONS,
        "secrets_present": {
            "THE_ODDS_API_KEY": secrets.get("THE_ODDS_API_KEY", False),
            "API_SPORTS_KEY": secrets.get("API_SPORTS_KEY", False),
        },
        "smoke_policy": {
            "path": str(SMOKE_POLICY_PATH.relative_to(ROOT)),
            "minimum_ev": policy.minimum_ev,
            "minimum_probability_edge": policy.minimum_probability_edge,
            "edge_benchmark": policy.edge_benchmark,
            "configuration_label": policy.configuration_label,
            "thresholds_validated": policy.thresholds_validated,
            "recommendations_enabled": policy.recommendations_enabled,
        },
        "research": {
            "result": research.result,
            "failed_gates": [
                {"gate_id": gate.gate_id, "reason": gate.reason}
                for gate in research.gates
                if gate.status == "failed"
            ],
            "live_recommendation": research.live_recommendation,
            "stake": research.stake,
            "bankroll_sizing": research.bankroll_sizing,
            "policy_version": research.policy_version,
        },
        "projection": {
            "mean": report.projection.mean,
            "expected_minutes": report.projection.expected_minutes,
            "model_version": report.projection.model_version,
            "stage_state": report.projection.stage_state.value,
        },
        "price": None
        if report.price is None
        else {
            "status": report.price.status,
            "ev_per_unit": report.price.ev_per_unit,
            "probability_edge": report.price.probability_edge,
            "live_recommendation": report.price.live_recommendation,
        },
        "inputs_eligible": report.inputs_eligible,
        "report_live_recommendation": report.live_recommendation,
        "live_odds_probe": live_probe,
        "telegram": "not_wired",
        "betting": "disabled",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HOU/OKC research-only smoke runner")
    parser.add_argument("--minutes", type=float, default=34.0, help="Expected minutes for the smoke subject")
    parser.add_argument("--player-id", default=DEFAULT_PLAYER_ID, help="Canonical player id from the HOU/OKC map")
    parser.add_argument(
        "--live-event",
        default=None,
        help="Optional Odds API event id to probe when THE_ODDS_API_KEY is present",
    )
    args = parser.parse_args(argv)
    document = run_smoke(expected_minutes=args.minutes, player_id=args.player_id, live_event_id=args.live_event)
    research = document["research"]
    print("Live research smoke (HOU/OKC map, temporary thresholds)")
    print(f"player={document['provider_name']} ({document['player_id']})")
    failed = ",".join(item["gate_id"] for item in research["failed_gates"]) or "none"
    print(f"research_result={research['result']} failed_gates={failed}")
    print(f"live_recommendation={document['report_live_recommendation']} telegram={document['telegram']}")
    print(
        "secrets: THE_ODDS_API_KEY="
        f"{'present' if document['secrets_present']['THE_ODDS_API_KEY'] else 'absent'} "
        "API_SPORTS_KEY="
        f"{'present' if document['secrets_present']['API_SPORTS_KEY'] else 'absent'}"
    )
    if document["live_odds_probe"] is not None:
        probe = document["live_odds_probe"]
        print(f"live_odds_probe attempted={probe.get('attempted')} state={probe.get('state')} reason={probe.get('reason')}")
    print(JSON_MARKER)
    print(json.dumps(document, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
