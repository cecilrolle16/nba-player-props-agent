"""Map one API-Sports NBA teams/statistics payload into a TeamContext record.

Provider field names stay in this module. Team ids come only from an explicit
map. API-NBA teams/statistics returns season totals and does not publish pace
or defensive rating, so those fields stay null. available_at is the retrieval
time because the endpoint has no as-of parameter.
"""

from collections.abc import Callable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Protocol

from pydantic import ValidationError, field_validator

from contracts.common import (
    UTCDateTime,
    AnalysisState,
    GameId,
    SourceId,
    StrictModel,
    TeamId,
    require_utc,
)
from contracts.configuration import ApiSportsSettings
from contracts.team_context import TeamContext
from ingestion.adapters.api_sports_client import get_json, redact_sensitive
from ingestion.adapters.api_sports_injuries import QuotaReport, parse_quota
from ingestion.adapters.base import FetchResult, ProviderAdapter

PROVIDER_ID = "api-sports"
ENDPOINT = "teams/statistics"
CACHE_VERSION = 1
POINT_IN_TIME_NOTE = (
    "API-Sports NBA teams/statistics has no as-of parameter. A current extract cannot "
    "establish historical availability. available_at is the retrieval time. pace and "
    "defensive_rating stay null because this endpoint does not publish those metrics."
)
TEAM_NATIVE = re.compile(r"^\d{1,4}$")
SEASON_YEAR = re.compile(r"^\d{4}$")
RETRYABLE_ERRORS = frozenset(
    {"Timeout", "ConnectTimeout", "ReadTimeout", "TimeoutError", "ConnectionError"}
)


class QuarantinedContext(StrictModel):
    reason: str
    detail: str | None = None


class TeamContextFetch(StrictModel):
    state: AnalysisState
    reason: str | None = None
    detail: str | None = None
    retrieved_at: UTCDateTime | None = None
    point_in_time_limited: bool = True
    point_in_time_note: str = POINT_IN_TIME_NOTE
    season_year: str | None = None
    team_id: str | None = None
    quota: QuotaReport | None = None
    record: TeamContext | None = None
    quarantined: tuple[QuarantinedContext, ...] = ()

    @field_validator("point_in_time_note")
    @classmethod
    def fixed_note(cls, value: str) -> str:
        if value != POINT_IN_TIME_NOTE:
            raise ValueError("point_in_time_note is fixed for this endpoint")
        return value

    @field_validator("point_in_time_limited")
    @classmethod
    def always_limited(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("team context results are point-in-time limited")
        return value

    @field_validator("detail")
    @classmethod
    def no_key_in_detail(cls, value: str | None) -> str | None:
        if value is not None and re.search(r"(?i)x-apisports-key", value):
            raise ValueError("detail must not contain an api key header")
        return value


class TeamContextTransport(Protocol):
    def __call__(
        self,
        *,
        team_id: str,
        season_year: str,
        timeout: float,
        api_key: str,
    ) -> dict[str, object]:
        """Return status, payload, headers, and an optional reason."""


class _RequestError(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        self.reason = reason
        self.detail = detail


def api_key_from_environment(env_name: str = "API_SPORTS_KEY") -> str:
    value = os.environ.get(env_name, "")
    if not isinstance(value, str):
        return ""
    return value.strip()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        return require_utc(parsed)
    except (TypeError, ValueError):
        return None


def _positive_metric(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if number != number or number <= 0:
        return None
    return number


def _stats_row(payload: object) -> dict[str, object] | str:
    if not isinstance(payload, dict):
        return "malformed_payload"
    errors = payload.get("errors")
    if isinstance(errors, dict) and errors:
        return "provider_error"
    if isinstance(errors, list) and errors:
        return "provider_error"
    rows = payload.get("response")
    if isinstance(rows, dict):
        return rows
    if not isinstance(rows, list):
        return "malformed_payload"
    if len(rows) == 0:
        return "empty_statistics"
    if len(rows) > 1:
        return "ambiguous_statistics"
    row = rows[0]
    if not isinstance(row, dict):
        return "malformed_payload"
    return row


def normalize_team_context(
    payload: object,
    *,
    team_id: str,
    team_map: dict[str, str],
    season_year: str,
    canonical_game_id: GameId,
    opponent_team_id: TeamId,
    is_home: bool,
    retrieved_at: datetime,
) -> tuple[TeamContext | None, tuple[QuarantinedContext, ...]]:
    """Build one TeamContext for a scheduled game from season totals."""

    canonical_team = team_map.get(team_id)
    if canonical_team is None:
        return None, (QuarantinedContext(reason="unknown_team", detail=team_id),)
    subject_team = f"team:{canonical_team}"
    if subject_team == opponent_team_id:
        return None, (QuarantinedContext(reason="opponent_collision", detail=opponent_team_id),)

    row = _stats_row(payload)
    if isinstance(row, str):
        return None, (QuarantinedContext(reason=row),)

    # Prefer explicit provider metrics when present; otherwise leave null.
    pace = _positive_metric(row.get("pace"))
    defensive_rating = _positive_metric(row.get("defensiveRating"))
    if defensive_rating is None:
        defensive_rating = _positive_metric(row.get("defensive_rating"))

    games = row.get("games")
    if games is not None and _positive_metric(games) is None and not isinstance(games, (int, float)):
        return None, (QuarantinedContext(reason="malformed_statistics", detail="games"),)

    snapshot = f"snapshot:api-sports-team-stats-{team_id}-{season_year}"
    if re.fullmatch(r"^snapshot:[a-z0-9][a-z0-9-]{0,80}$", snapshot) is None:
        return None, (QuarantinedContext(reason="invalid_snapshot_id"))

    try:
        record = TeamContext(
            canonical_team_id=subject_team,
            canonical_game_id=canonical_game_id,
            opponent_team_id=opponent_team_id,
            is_home=is_home,
            pace=pace,
            defensive_rating=defensive_rating,
            snapshot_id=snapshot,
            available_at=retrieved_at,
            source_ids=(
                SourceId(provider_id=PROVIDER_ID, native_id=f"{ENDPOINT}:{team_id}:{season_year}"),
            ),
        )
    except ValidationError as exc:
        return None, (QuarantinedContext(reason="malformed_statistics", detail=str(exc)),)
    return record, ()


class ApiSportsTeamContextAdapter(ProviderAdapter):
    """Fetch season team statistics for one API-Sports team and bind them to a game."""

    def __init__(
        self,
        *,
        team_map: dict[str, str],
        timeout_seconds: float = 20,
        max_retries: int = 2,
        min_interval_seconds: float = 1.0,
        cache_dir: Path | str = Path("data/cache/api-sports"),
        api_key_env: str = "API_SPORTS_KEY",
        transport: TeamContextTransport | None = None,
        clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        api_key_loader: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(PROVIDER_ID, ("team_context",))
        if not 0 < timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be within (0, 30]")
        if not 0 <= max_retries <= 2:
            raise ValueError("max_retries must be from 0 through 2")
        if not 0 <= min_interval_seconds <= 30:
            raise ValueError("min_interval_seconds must be from 0 through 30")
        self.team_map = dict(team_map)
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.min_interval_seconds = min_interval_seconds
        self.cache_dir = Path(cache_dir)
        self.api_key_env = api_key_env
        self._transport = transport
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleeper or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._api_key_loader = api_key_loader or (lambda: api_key_from_environment(api_key_env))
        self._last_request: float | None = None

    @classmethod
    def from_settings(
        cls,
        settings: ApiSportsSettings,
        *,
        team_map: dict[str, str],
        **kwargs: object,
    ) -> "ApiSportsTeamContextAdapter":
        values: dict[str, object] = {
            "team_map": team_map,
            "timeout_seconds": settings.timeout_seconds,
            "max_retries": settings.max_retries,
            "min_interval_seconds": settings.min_interval_seconds,
            "cache_dir": settings.cache_dir,
            "api_key_env": settings.api_key_env,
        }
        values.update(kwargs)
        return cls(**values)

    def fetch(self, capability: str, market: str | None = None) -> FetchResult:
        decision = self.check(capability, market)
        if decision.state is not AnalysisState.AVAILABLE:
            return FetchResult(state=decision.state, reason=decision.reason, capability=capability)
        return FetchResult(
            state=AnalysisState.UNAVAILABLE,
            reason="team_context_query_required",
            capability=capability,
        )

    def fetch_team_context(
        self,
        *,
        team_id: str,
        season_year: str,
        canonical_game_id: GameId,
        opponent_team_id: TeamId,
        is_home: bool,
    ) -> TeamContextFetch:
        if TEAM_NATIVE.fullmatch(team_id) is None or team_id not in self.team_map:
            return TeamContextFetch(state=AnalysisState.UNAVAILABLE, reason="unknown_team", detail=team_id)
        if SEASON_YEAR.fullmatch(season_year) is None:
            return TeamContextFetch(state=AnalysisState.UNAVAILABLE, reason="invalid_query", detail=season_year)
        loaded = self._read_cache(team_id, season_year)
        quota: QuotaReport | None = None
        if loaded is None:
            try:
                payload, quota = self._request_payload(team_id, season_year)
            except _RequestError as exc:
                return TeamContextFetch(state=AnalysisState.UNAVAILABLE, reason=exc.reason, detail=exc.detail)
            retrieved_at = require_utc(self._clock())
            self._write_cache(team_id, season_year, retrieved_at, payload)
        else:
            retrieved_at, payload = loaded
        record, quarantined = normalize_team_context(
            payload,
            team_id=team_id,
            team_map=self.team_map,
            season_year=season_year,
            canonical_game_id=canonical_game_id,
            opponent_team_id=opponent_team_id,
            is_home=is_home,
            retrieved_at=retrieved_at,
        )
        if record is None:
            return TeamContextFetch(
                state=AnalysisState.UNAVAILABLE,
                reason=quarantined[0].reason if quarantined else "malformed_payload",
                detail=quarantined[0].detail if quarantined else None,
                retrieved_at=retrieved_at,
                season_year=season_year,
                team_id=team_id,
                quota=quota,
                quarantined=quarantined,
            )
        return TeamContextFetch(
            state=AnalysisState.AVAILABLE,
            retrieved_at=retrieved_at,
            season_year=season_year,
            team_id=team_id,
            quota=quota,
            record=record,
            quarantined=quarantined,
        )

    def _cache_path(self, team_id: str, season_year: str) -> Path:
        return self.cache_dir / "teams-statistics" / season_year / f"{team_id}.json"

    def _read_cache(self, team_id: str, season_year: str) -> tuple[datetime, object] | None:
        path = self._cache_path(team_id, season_year)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("version") != CACHE_VERSION or payload.get("endpoint") != ENDPOINT:
            return None
        if payload.get("team_id") != team_id or payload.get("season_year") != season_year:
            return None
        retrieved_at = _parse_time(payload.get("retrieved_at"))
        body = payload.get("payload")
        if retrieved_at is None or body is None:
            return None
        return retrieved_at, body

    def _write_cache(self, team_id: str, season_year: str, retrieved_at: datetime, payload: object) -> None:
        path = self._cache_path(team_id, season_year)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "version": CACHE_VERSION,
            "endpoint": ENDPOINT,
            "team_id": team_id,
            "season_year": season_year,
            "retrieved_at": retrieved_at.isoformat(),
            "payload": payload,
        }
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
        temporary.replace(path)

    def _pace(self) -> None:
        now = self._monotonic()
        if self._last_request is not None:
            remaining = self.min_interval_seconds - (now - self._last_request)
            if remaining > 0:
                self._sleep(remaining)
                now = self._last_request + self.min_interval_seconds
        self._last_request = now

    def _request_payload(self, team_id: str, season_year: str) -> tuple[object, QuotaReport]:
        api_key = self._api_key_loader()
        if api_key == "":
            raise _RequestError("missing_api_key", self.api_key_env)
        attempts = self.max_retries + 1
        last_name = "provider_error"
        for attempt in range(attempts):
            self._pace()
            try:
                if self._transport is None:
                    response = get_json(
                        path=f"/{ENDPOINT}",
                        query={"id": team_id, "season": season_year},
                        timeout=self.timeout_seconds,
                        api_key=api_key,
                    )
                    result = {
                        "status": response.status,
                        "payload": response.payload,
                        "headers": response.headers,
                        "reason": response.reason,
                    }
                else:
                    result = self._transport(
                        team_id=team_id,
                        season_year=season_year,
                        timeout=self.timeout_seconds,
                        api_key=api_key,
                    )
            except Exception as exc:
                last_name = type(exc).__name__
                if last_name not in RETRYABLE_ERRORS or attempt == attempts - 1:
                    reason = "provider_timeout" if last_name in RETRYABLE_ERRORS else "provider_error"
                    raise _RequestError(reason, redact_sensitive(last_name, api_key)) from exc
                continue
            reason = result.get("reason")
            if isinstance(reason, str) and reason:
                if reason in {"authentication_failed", "rate_limited"} or attempt == attempts - 1:
                    raise _RequestError(reason, redact_sensitive(reason, api_key))
                continue
            payload = result.get("payload")
            headers = result.get("headers")
            if payload is None:
                raise _RequestError("provider_error", "empty_payload")
            return payload, parse_quota(headers if isinstance(headers, dict) else {})
        raise _RequestError("provider_timeout", last_name)
