"""Map one API-Sports NBA injuries payload into InjuryReport records.

Provider field names stay in this module. Player and team ids come only from
explicit maps. The injuries feed is current-only: a current extract cannot
establish historical availability, so available_at is the retrieval time.
reported_at is the provider date when present, otherwise the retrieval time.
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
    InjuryStatus,
    SourceId,
    StrictModel,
    require_utc,
)
from contracts.configuration import ApiSportsSettings, ApiSportsPlayerMapping
from contracts.injury import InjuryReport
from ingestion.adapters.api_sports_client import get_json, redact_sensitive
from ingestion.adapters.base import FetchResult, ProviderAdapter

PROVIDER_ID = "api-sports"
ENDPOINT = "injuries"
CACHE_VERSION = 1
POINT_IN_TIME_NOTE = (
    "API-Sports NBA injuries has no as-of parameter and keeps only current rows. "
    "A current extract cannot establish historical availability. available_at is the retrieval time."
)
TEAM_NATIVE = re.compile(r"^\d{1,4}$")
PLAYER_NATIVE = re.compile(r"^[1-9]\d{0,9}$")
RETRYABLE_ERRORS = frozenset(
    {"Timeout", "ConnectTimeout", "ReadTimeout", "TimeoutError", "ConnectionError"}
)
STATUS_ALIASES = {
    "out": InjuryStatus.OUT,
    "injured": InjuryStatus.OUT,
    "inactive": InjuryStatus.OUT,
    "ir": InjuryStatus.OUT,
    "injured reserve": InjuryStatus.OUT,
    "missing fixture": InjuryStatus.OUT,
    "doubtful": InjuryStatus.DOUBTFUL,
    "questionable": InjuryStatus.QUESTIONABLE,
    "day-to-day": InjuryStatus.QUESTIONABLE,
    "day to day": InjuryStatus.QUESTIONABLE,
    "dtd": InjuryStatus.QUESTIONABLE,
    "gtd": InjuryStatus.QUESTIONABLE,
    "game time decision": InjuryStatus.QUESTIONABLE,
    "probable": InjuryStatus.PROBABLE,
    "available": InjuryStatus.AVAILABLE,
    "active": InjuryStatus.AVAILABLE,
}


class QuotaReport(StrictModel):
    daily_limit: int | None = None
    daily_remaining: int | None = None
    minute_limit: int | None = None
    minute_remaining: int | None = None


class QuarantinedInjury(StrictModel):
    reason: str
    native_player_id: str | None = None
    detail: str | None = None


class InjuryFetch(StrictModel):
    state: AnalysisState
    reason: str | None = None
    detail: str | None = None
    retrieved_at: UTCDateTime | None = None
    point_in_time_limited: bool = True
    point_in_time_note: str = POINT_IN_TIME_NOTE
    team_id: str | None = None
    quota: QuotaReport | None = None
    records: tuple[InjuryReport, ...] = ()
    quarantined: tuple[QuarantinedInjury, ...] = ()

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
            raise ValueError("injury results are point-in-time limited")
        return value

    @field_validator("detail")
    @classmethod
    def no_key_in_detail(cls, value: str | None) -> str | None:
        if value is not None and re.search(r"(?i)x-apisports-key", value):
            raise ValueError("detail must not contain an api key header")
        return value


class InjuryTransport(Protocol):
    def __call__(
        self,
        *,
        team_id: str,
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


def parse_quota(headers: object) -> QuotaReport:
    mapped = headers if isinstance(headers, dict) else {}

    def one(*names: str) -> int | None:
        for name in names:
            raw = mapped.get(name)
            if isinstance(raw, str) and re.fullmatch(r"-?\d+", raw.strip()):
                return int(raw.strip())
        return None

    return QuotaReport(
        daily_limit=one("x-ratelimit-requests-limit"),
        daily_remaining=one("x-ratelimit-requests-remaining"),
        minute_limit=one("x-ratelimit-limit"),
        minute_remaining=one("x-ratelimit-remaining"),
    )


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


def _native_id(value: object, pattern: re.Pattern[str]) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        text = str(value)
    elif isinstance(value, str) and value.strip().isdigit():
        text = value.strip()
    else:
        return None
    if pattern.fullmatch(text) is None:
        return None
    return text


def _status_from(value: object) -> InjuryStatus | None:
    if not isinstance(value, str):
        return None
    key = " ".join(value.split()).casefold()
    return STATUS_ALIASES.get(key)


def _detail_from(row: dict[str, object]) -> str:
    for key in ("reason", "detail", "description", "comment"):
        raw = row.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return "unspecified"


def index_players(records: tuple[ApiSportsPlayerMapping, ...]) -> dict[str, ApiSportsPlayerMapping] | str:
    index: dict[str, ApiSportsPlayerMapping] = {}
    for record in records:
        if record.api_sports_player_id in index:
            return "duplicate_player_map"
        index[record.api_sports_player_id] = record
    return index


def normalize_injuries(
    payload: object,
    *,
    team_id: str,
    team_map: dict[str, str],
    players: dict[str, ApiSportsPlayerMapping],
    retrieved_at: datetime,
) -> tuple[tuple[InjuryReport, ...], tuple[QuarantinedInjury, ...]]:
    """Accept current injury rows for one API-Sports team id."""

    if not isinstance(payload, dict):
        return (), (QuarantinedInjury(reason="malformed_payload"),)
    errors = payload.get("errors")
    if isinstance(errors, dict) and errors:
        return (), (QuarantinedInjury(reason="provider_error", detail="errors"),)
    if isinstance(errors, list) and errors:
        return (), (QuarantinedInjury(reason="provider_error", detail="errors"),)
    rows = payload.get("response")
    if not isinstance(rows, list):
        return (), (QuarantinedInjury(reason="malformed_payload", detail="response"),)

    canonical_team = team_map.get(team_id)
    if canonical_team is None:
        return (), (QuarantinedInjury(reason="unknown_team", detail=team_id),)

    accepted: list[InjuryReport] = []
    quarantined: list[QuarantinedInjury] = []
    for row in rows:
        if not isinstance(row, dict):
            quarantined.append(QuarantinedInjury(reason="malformed_injury_row"))
            continue
        player = row.get("player")
        if not isinstance(player, dict):
            quarantined.append(QuarantinedInjury(reason="missing_player"))
            continue
        native_player = _native_id(player.get("id"), PLAYER_NATIVE)
        if native_player is None:
            quarantined.append(QuarantinedInjury(reason="invalid_player_id"))
            continue
        team = row.get("team")
        if isinstance(team, dict):
            native_team = _native_id(team.get("id"), TEAM_NATIVE)
            if native_team is not None and native_team != team_id:
                quarantined.append(
                    QuarantinedInjury(reason="team_mismatch", native_player_id=native_player, detail=native_team)
                )
                continue
        mapping = players.get(native_player)
        if mapping is None:
            quarantined.append(QuarantinedInjury(reason="unresolved_player", native_player_id=native_player))
            continue
        if mapping.canonical_team_id != f"team:{canonical_team}":
            quarantined.append(
                QuarantinedInjury(
                    reason="player_team_mismatch",
                    native_player_id=native_player,
                    detail=mapping.canonical_team_id,
                )
            )
            continue
        if mapping.available_at > retrieved_at:
            quarantined.append(
                QuarantinedInjury(
                    reason="identity_not_yet_available",
                    native_player_id=native_player,
                    detail=mapping.available_at.isoformat(),
                )
            )
            continue
        status = _status_from(row.get("type")) or _status_from(row.get("status"))
        if status is None:
            quarantined.append(
                QuarantinedInjury(reason="unknown_injury_status", native_player_id=native_player, detail=str(row.get("type")))
            )
            continue
        reported_at = _parse_time(row.get("date")) or retrieved_at
        if reported_at > retrieved_at:
            quarantined.append(
                QuarantinedInjury(reason="future_reported_at", native_player_id=native_player)
            )
            continue
        try:
            record = InjuryReport(
                canonical_player_id=mapping.canonical_player_id,
                canonical_team_id=mapping.canonical_team_id,
                status=status,
                detail=_detail_from(row),
                reported_at=reported_at,
                available_at=retrieved_at,
                source_ids=(
                    SourceId(provider_id=PROVIDER_ID, native_id=f"{ENDPOINT}:{team_id}:{native_player}"),
                    *mapping.source_ids,
                ),
            )
        except ValidationError:
            quarantined.append(QuarantinedInjury(reason="malformed_injury_row", native_player_id=native_player))
            continue
        accepted.append(record)

    counts: dict[str, int] = {}
    for record in accepted:
        counts[record.canonical_player_id] = counts.get(record.canonical_player_id, 0) + 1
    records: list[InjuryReport] = []
    for record in accepted:
        if counts[record.canonical_player_id] > 1:
            quarantined.append(
                QuarantinedInjury(
                    reason="duplicate_player",
                    native_player_id=record.canonical_player_id.removeprefix("player:"),
                )
            )
            continue
        records.append(record)
    records.sort(key=lambda item: item.canonical_player_id)
    return tuple(records), tuple(quarantined)


class ApiSportsInjuryAdapter(ProviderAdapter):
    """Fetch current injuries for one API-Sports team."""

    def __init__(
        self,
        *,
        team_map: dict[str, str],
        players: tuple[ApiSportsPlayerMapping, ...],
        timeout_seconds: float = 20,
        max_retries: int = 2,
        min_interval_seconds: float = 1.0,
        cache_dir: Path | str = Path("data/cache/api-sports"),
        api_key_env: str = "API_SPORTS_KEY",
        transport: InjuryTransport | None = None,
        clock: Callable[[], datetime] | None = None,
        sleeper: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
        api_key_loader: Callable[[], str] | None = None,
    ) -> None:
        super().__init__(PROVIDER_ID, ("injuries",))
        if not 0 < timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be within (0, 30]")
        if not 0 <= max_retries <= 2:
            raise ValueError("max_retries must be from 0 through 2")
        if not 0 <= min_interval_seconds <= 30:
            raise ValueError("min_interval_seconds must be from 0 through 30")
        indexed = index_players(players)
        if isinstance(indexed, str):
            raise ValueError(indexed)
        self.team_map = dict(team_map)
        self.players = indexed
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
        players: tuple[ApiSportsPlayerMapping, ...],
        **kwargs: object,
    ) -> "ApiSportsInjuryAdapter":
        values: dict[str, object] = {
            "team_map": team_map,
            "players": players,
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
            reason="injury_query_required",
            capability=capability,
        )

    def fetch_injuries(self, team_id: str) -> InjuryFetch:
        if TEAM_NATIVE.fullmatch(team_id) is None or team_id not in self.team_map:
            return InjuryFetch(state=AnalysisState.UNAVAILABLE, reason="unknown_team", detail=team_id)
        loaded = self._read_cache(team_id)
        quota: QuotaReport | None = None
        if loaded is None:
            try:
                payload, quota = self._request_payload(team_id)
            except _RequestError as exc:
                return InjuryFetch(state=AnalysisState.UNAVAILABLE, reason=exc.reason, detail=exc.detail)
            retrieved_at = require_utc(self._clock())
            self._write_cache(team_id, retrieved_at, payload)
        else:
            retrieved_at, payload = loaded
        records, quarantined = normalize_injuries(
            payload,
            team_id=team_id,
            team_map=self.team_map,
            players=self.players,
            retrieved_at=retrieved_at,
        )
        return InjuryFetch(
            state=AnalysisState.AVAILABLE,
            retrieved_at=retrieved_at,
            team_id=team_id,
            quota=quota,
            records=records,
            quarantined=quarantined,
        )

    def _cache_path(self, team_id: str) -> Path:
        return self.cache_dir / ENDPOINT / f"{team_id}.json"

    def _read_cache(self, team_id: str) -> tuple[datetime, object] | None:
        path = self._cache_path(team_id)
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
        if payload.get("team_id") != team_id:
            return None
        retrieved_at = _parse_time(payload.get("retrieved_at"))
        body = payload.get("payload")
        if retrieved_at is None or body is None:
            return None
        return retrieved_at, body

    def _write_cache(self, team_id: str, retrieved_at: datetime, payload: object) -> None:
        path = self._cache_path(team_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "version": CACHE_VERSION,
            "endpoint": ENDPOINT,
            "team_id": team_id,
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

    def _request_payload(self, team_id: str) -> tuple[object, QuotaReport]:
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
                        query={"team": team_id},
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
                    result = self._transport(team_id=team_id, timeout=self.timeout_seconds, api_key=api_key)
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
