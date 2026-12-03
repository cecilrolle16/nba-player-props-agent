import json
import socket

from contracts.common import AnalysisState
from contracts.configuration import load_research_decision
from pipeline.env_load import load_dotenv, secret_presence
from pipeline.live_research import JSON_MARKER, run_smoke
from support import ROOT


def test_smoke_policy_loads_temporary_thresholds():
    status, policy = load_research_decision(ROOT / "config" / "research-decision.smoke.yaml")
    assert status.state is AnalysisState.AVAILABLE
    assert policy is not None
    assert policy.minimum_ev == 0.01
    assert policy.minimum_probability_edge == 0.01
    assert policy.edge_benchmark == "raw_implied"
    assert policy.configuration_label == "synthetic_test"
    assert policy.thresholds_validated is False
    assert policy.recommendations_enabled is False


def test_run_smoke_is_research_only_and_offline(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    monkeypatch.delenv("THE_ODDS_API_KEY", raising=False)
    monkeypatch.delenv("API_SPORTS_KEY", raising=False)
    original = socket.socket
    socket.socket = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network forbidden"))
    try:
        document = run_smoke()
    finally:
        socket.socket = original
    assert document["runner"] == "live-research-smoke"
    assert document["slate_scope"] == "HOU/OKC mapped players only"
    assert document["player_id"] == "player:1630578"
    assert document["research"]["live_recommendation"] is False
    assert document["research"]["stake"] is None
    assert document["report_live_recommendation"] is False
    assert document["betting"] == "disabled"
    assert document["telegram"] == "not_wired"
    assert document["secrets_present"]["THE_ODDS_API_KEY"] is False
    assert document["research"]["result"] in {"research_candidate", "no_bet", "unavailable"}


def test_env_load_reports_presence_without_values(tmp_path):
    path = tmp_path / ".env"
    path.write_text("THE_ODDS_API_KEY=synthetic-odds\nAPI_SPORTS_KEY=\nOTHER=1\n", encoding="utf-8")
    presence = load_dotenv(path)
    assert presence["THE_ODDS_API_KEY"] is True
    assert presence["API_SPORTS_KEY"] is False
    assert "synthetic-odds" not in json.dumps(presence)
    assert secret_presence("THE_ODDS_API_KEY")["THE_ODDS_API_KEY"] is True


def test_live_research_cli_prints_marker(capsys, monkeypatch):
    monkeypatch.chdir(ROOT)
    monkeypatch.delenv("THE_ODDS_API_KEY", raising=False)
    from pipeline.live_research import main

    assert main([]) == 0
    out = capsys.readouterr().out
    assert JSON_MARKER in out
    assert "live_recommendation=False" in out
