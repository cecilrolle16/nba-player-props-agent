"""HTTP calls for API-Sports NBA v2.

Base host is https://v2.nba.api-sports.io. Auth is the x-apisports-key header.
Daily and per-minute limits are reported on response headers. Auth and quota
failures are returned once; this module does not retry them.
"""

from collections.abc import Mapping
import re

HOST = "https://v2.nba.api-sports.io"
RETRYABLE_ERRORS = frozenset(
    {"Timeout", "ConnectTimeout", "ReadTimeout", "TimeoutError", "ConnectionError"}
)
_NON_RETRYABLE_STATUS = frozenset({401, 403, 429})
_KEY_IN_TEXT = re.compile(r"(?i)(x-apisports-key\s*[:=]\s*)\S+")


def redact_sensitive(text: str, secret: str) -> str:
    cleaned = text.replace(secret, "REDACTED") if secret else text
    return _KEY_IN_TEXT.sub(r"\1REDACTED", cleaned)


def _header_map(headers: object) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        items = headers.items() if hasattr(headers, "items") else ()
    else:
        items = headers.items()
    return {str(key).lower(): str(value) for key, value in items}


def _status_reason(status: int) -> str:
    if status in {401, 403}:
        return "authentication_failed"
    if status == 429:
        return "rate_limited"
    return "provider_error"


class ApiSportsResponse:
    def __init__(
        self,
        *,
        status: int,
        payload: object,
        headers: dict[str, str],
        reason: str | None = None,
    ) -> None:
        self.status = status
        self.payload = payload
        self.headers = headers
        self.reason = reason


def get_json(*, path: str, query: dict[str, str], timeout: float, api_key: str) -> ApiSportsResponse:
    """GET one API-Sports NBA path. The key is not included in any returned text."""

    parse_mod = __import__("urllib.parse", fromlist=["urlencode"])
    request_mod = __import__("urllib.request", fromlist=["Request", "build_opener"])
    error_mod = __import__("urllib.error", fromlist=["HTTPError", "URLError"])
    http_error = error_mod.HTTPError
    url_error = error_mod.URLError
    url = HOST + path
    if query:
        url = url + "?" + parse_mod.urlencode(query)
    opener = request_mod.build_opener(request_mod.HTTPHandler, request_mod.HTTPSHandler)
    request = request_mod.Request(url, method="GET", headers={"x-apisports-key": api_key})
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            headers = _header_map(response.headers)
            status = int(response.status)
    except http_error as exc:
        return ApiSportsResponse(
            status=int(exc.code),
            payload=None,
            headers=_header_map(exc.headers),
            reason=_status_reason(int(exc.code)),
        )
    except url_error as exc:
        reason = "provider_timeout" if type(exc.reason).__name__ in RETRYABLE_ERRORS else "provider_error"
        if reason == "provider_timeout":
            timeout_error = TimeoutError(reason)
            raise timeout_error from None
        return ApiSportsResponse(status=0, payload=None, headers={}, reason="provider_error")
    except Exception as exc:
        if type(exc).__name__ in RETRYABLE_ERRORS:
            raise
        return ApiSportsResponse(status=0, payload=None, headers={}, reason="provider_error")
    if status in _NON_RETRYABLE_STATUS or status >= 400:
        return ApiSportsResponse(status=status, payload=None, headers=headers, reason=_status_reason(status))
    json_mod = __import__("json")
    try:
        payload = json_mod.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return ApiSportsResponse(status=status, payload=None, headers=headers, reason="malformed_payload")
    return ApiSportsResponse(status=status, payload=payload, headers=headers, reason=None)
