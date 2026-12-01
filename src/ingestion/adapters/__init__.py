"""Provider adapter interface."""

from ingestion.adapters.api_sports_injuries import ApiSportsInjuryAdapter
from ingestion.adapters.api_sports_team_context import ApiSportsTeamContextAdapter
from ingestion.adapters.base import FetchResult, ProviderAdapter
from ingestion.adapters.nba_api_logs import NbaApiPlayerLogAdapter
from ingestion.adapters.odds_api_markets import OddsApiMarketAdapter

__all__ = [
    "ApiSportsInjuryAdapter",
    "ApiSportsTeamContextAdapter",
    "FetchResult",
    "NbaApiPlayerLogAdapter",
    "OddsApiMarketAdapter",
    "ProviderAdapter",
]
