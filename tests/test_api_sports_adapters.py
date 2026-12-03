import copy
from datetime import datetime, timedelta, timezone
import json
import socket

from contracts.common import AnalysisState, InjuryStatus
from contracts.configuration import (
    ApiSportsPlayerMapping,
    load_api_sports_players,
    load_api_sports_settings,
    load_api_sports_teams,
    validate_providers,
)
from contracts.team_context import metric_state
from ingestion.adapters.api_sports_client import redact_sensitive
from ingestion.adapters.api_sports_injuries import ApiSportsInjuryAdapter, normalize_injuries
from ingestion.adapters.api_sports_team_context import (
    ApiSportsTeamContextAdapter,
    normalize_team_context,
)
from support import FIXTURES, ROOT, load_json

RETRIEVED = datetime(2026, 11, 1, 22, 0, tzinfo=timezone.utc)
SECRET = "synthetic-api-sports-key"
TEAM_MAP = {"10": "1610612745", "25": "1610612760"}


def _players() -> tuple[ApiSportsPlayerMapping, ...]:
    return (
        ApiSportsPlayerMapping.model_validate(
            {
                "api_sports_player_id": "900001",
                "display_name": "Synthetic Guard A",
                "canonical_player_id": "player:synthetic-guard-a",
                "canonical_team_id": "team:1610612745",
                "available_at": RETRIEVED - timedelta(hours=2),
                "source_ids": (
                    {"provider_id": "nba-api", "native_id": "commonteamroster:2026-27:1610612745:synthetic-a"},
                ),
            }
        ),
        ApiSportsPlayerMapping.model_validate(
            {
                "api_sports_player_id": "900002",
                "display_name": "Synthetic Forward B",
                "canonical_player_id": "player:synthetic-forward-b",
                "canonical_team_id": "team:1610612745",
                "available_at": RETRIEVED - timedelta(hours=2),
                "source_ids": (
                    {"provider_id": "nba-api", "native_id": "commonteamroster:2026-27:1610612745:synthetic-b"},
                ),
            }
        ),
    )


def test_shipped_api_sports_configuration_loads():
    status, settings = load_api_sports_settings(ROOT / "config" / "api-sports.example.yaml")
    assert status.state is AnalysisState.AVAILABLE
    assert settings is not None
    assert settings.api_key_env == "API_SPORTS_KEY"

    team_status, teams = load_api_sports_teams(ROOT / "config" / "api-sports-teams.json")
    assert team_status.state is AnalysisState.AVAILABLE
    assert teams is not None
    assert len(teams.teams) == 30

    player_status, players = load_api_sports_players(ROOT / "config" / "api-sports-players.json")
    assert player_status.state is AnalysisState.AVAILABLE
    assert players is not None
    assert players.players == ()


def test_api_sports_provider_can_be_enabled_for_injuries_and_context():
    payload = {
        "version": 1,
        "providers": [
            {
                "provider_id": "api-sports",
                "enabled": True,
                "capabilities": ["injuries", "team_context"],
                "supported_markets": [],
            }
        ],
    }
    status, parsed = validate_providers(payload)
    assert status.state is AnalysisState.AVAILABLE
    assert parsed is not None


def test_normalize_injuries_accepts_mapped_rows_and_quarantines_unknown():
    payload = load_json("api_sports_injuries.json")
    indexed = {item.api_sports_player_id: item for item in _players()}
    records, quarantined = normalize_injuries(
        payload,
        team_id="10",
        team_map=TEAM_MAP,
        players=indexed,
        retrieved_at=RETRIEVED,
    )
    assert len(records) == 2
    by_id = {item.canonical_player_id: item for item in records}
    assert by_id["player:synthetic-guard-a"].status is InjuryStatus.OUT
    assert by_id["player:synthetic-forward-b"].status is InjuryStatus.QUESTIONABLE
    assert by_id["player:synthetic-guard-a"].available_at == RETRIEVED
    assert any(item.reason == "unresolved_player" for item in quarantined)


def test_injury_adapter_uses_transport_without_opening_sockets(tmp_path):
    calls: list[dict[str, object]] = []

    def transport(*, team_id: str, timeout: float, api_key: str) -> dict[str, object]:
        calls.append({"team_id": team_id, "timeout": timeout, "api_key": api_key})
        return {
            "status": 200,
            "payload": load_json("api_sports_injuries.json"),
            "headers": {
                "x-ratelimit-requests-limit": "100",
                "x-ratelimit-requests-remaining": "99",
                "x-ratelimit-limit": "10",
                "x-ratelimit-remaining": "9",
            },
            "reason": None,
        }

    adapter = ApiSportsInjuryAdapter(
        team_map=TEAM_MAP,
        players=_players(),
        cache_dir=tmp_path,
        transport=transport,
        clock=lambda: RETRIEVED,
        api_key_loader=lambda: SECRET,
        sleeper=lambda _seconds: None,
    )
    original = socket.socket
    socket.socket = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network forbidden"))
    try:
        result = adapter.fetch_injuries("10")
    finally:
        socket.socket = original
    assert result.state is AnalysisState.AVAILABLE
    assert result.quota is not None
    assert result.quota.daily_remaining == 99
    assert len(result.records) == 2
    assert calls == [{"team_id": "10", "timeout": 20.0, "api_key": SECRET}]
    assert adapter.fetch("injuries").reason == "injury_query_required"


def test_normalize_team_context_leaves_pace_and_defense_null():
    payload = load_json("api_sports_team_statistics.json")
    record, quarantined = normalize_team_context(
        payload,
        team_id="10",
        team_map=TEAM_MAP,
        season_year="2026",
        canonical_game_id="game:0022600153",
        opponent_team_id="team:1610612760",
        is_home=True,
        retrieved_at=RETRIEVED,
    )
    assert quarantined == ()
    assert record is not None
    assert record.canonical_team_id == "team:1610612745"
    assert record.opponent_team_id == "team:1610612760"
    assert record.is_home is True
    assert record.pace is None
    assert record.defensive_rating is None
    assert metric_state(record.pace) is AnalysisState.UNAVAILABLE
    assert metric_state(record.defensive_rating) is AnalysisState.UNAVAILABLE


def test_team_context_adapter_caches_and_avoids_network(tmp_path):
    calls = {"count": 0}

    def transport(*, team_id: str, season_year: str, timeout: float, api_key: str) -> dict[str, object]:
        calls["count"] += 1
        return {
            "status": 200,
            "payload": copy.deepcopy(load_json("api_sports_team_statistics.json")),
            "headers": {"x-ratelimit-requests-remaining": "98"},
            "reason": None,
        }

    adapter = ApiSportsTeamContextAdapter(
        team_map=TEAM_MAP,
        cache_dir=tmp_path,
        transport=transport,
        clock=lambda: RETRIEVED,
        api_key_loader=lambda: SECRET,
        sleeper=lambda _seconds: None,
    )
    first = adapter.fetch_team_context(
        team_id="10",
        season_year="2026",
        canonical_game_id="game:0022600153",
        opponent_team_id="team:1610612760",
        is_home=True,
    )
    second = adapter.fetch_team_context(
        team_id="10",
        season_year="2026",
        canonical_game_id="game:0022600153",
        opponent_team_id="team:1610612760",
        is_home=True,
    )
    assert first.state is AnalysisState.AVAILABLE
    assert second.state is AnalysisState.AVAILABLE
    assert calls["count"] == 1
    assert first.record is not None
    assert first.record.snapshot_id == "snapshot:api-sports-team-stats-10-2026"
    cache_file = tmp_path / "teams-statistics" / "2026" / "10.json"
    assert cache_file.is_file()
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached["endpoint"] == "teams/statistics"
    assert adapter.fetch("team_context").reason == "team_context_query_required"


def test_redact_sensitive_strips_api_sports_key():
    text = redact_sensitive(f"x-apisports-key: {SECRET} and again {SECRET}", SECRET)
    assert SECRET not in text
    assert "REDACTED" in text


def test_injury_adapter_requires_api_key(tmp_path):
    adapter = ApiSportsInjuryAdapter(
        team_map=TEAM_MAP,
        players=_players(),
        cache_dir=tmp_path,
        transport=lambda **kwargs: {"status": 200, "payload": {}, "headers": {}, "reason": None},
        api_key_loader=lambda: "",
    )
    result = adapter.fetch_injuries("10")
    assert result.state is AnalysisState.UNAVAILABLE
    assert result.reason == "missing_api_key"
