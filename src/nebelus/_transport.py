"""HTTP transport: auth, errors-as-exceptions with the API's machine payload intact."""

from __future__ import annotations

import time
import warnings
from typing import Any

import httpx

from ._brand import Brand, resolve

# THE single source of the version. The User-Agent carries it, the server's
# support-window floor keys on it, and __init__ re-exports it as __version__ —
# so the advertised version and the wire version can never drift apart.
SDK_VERSION = "0.1.16"

DEFAULT_BASE_URL = "https://api.nebelus.ai"
API_PREFIX = "/api/v1/construction"
DEPRECATION_HEADER = "X-Nebelus-SDK-Deprecation"

# 429s are retried automatically when the server's Retry-After is short enough
# to wait out in-process; longer waits surface as RateLimited for the caller.
MAX_RETRY_AFTER_SECONDS = 30.0
MAX_RATE_LIMIT_RETRIES = 2

_warned_deprecations: set[str] = set()


class NebelusAPIError(Exception):
    """Any non-2xx from the API. Carries the FULL machine-readable payload:
    `detail` (human reason), and when present `envelope` ({blocked, requested,
    allowed_hint}), `blocked` (opt-in gates), etc."""

    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self.payload = payload if isinstance(payload, dict) else {"detail": str(payload)}
        super().__init__(f"[{status_code}] {self.payload.get('detail') or self.payload}")

    @property
    def detail(self) -> str:
        return str(self.payload.get("detail", ""))

    @property
    def envelope(self) -> dict | None:
        """The Build Envelope refusal payload, when the refusal came from one."""
        return self.payload.get("envelope")

    @property
    def blocked(self) -> str | None:
        return self.payload.get("blocked")


class NotFound(NebelusAPIError):
    pass


class RateLimited(NebelusAPIError):
    """429 that could not be waited out in-process. `retry_after` is the
    server's requested pause in seconds, when it sent one."""

    def __init__(self, status_code: int, payload: Any, retry_after: float | None = None):
        super().__init__(status_code, payload)
        self.retry_after = retry_after


class UpgradeRequired(NebelusAPIError):
    """426 — this SDK version is below the server's minimum supported version.
    `min_version` is the floor to upgrade past (pip install -U nebelus)."""

    @property
    def min_version(self) -> str | None:
        return self.payload.get("min_version")


# Normal ops return fast; AI-assisted ops (build, probe) run a model server-side and
# can legitimately take minutes. So the general read timeout is generous, and the
# Agent Builder gets a dedicated 10-minute budget (the edge allows up to 30 min).
# Override the general default with NEBELUS_TIMEOUT / ETERNITY_TIMEOUT (seconds); a caller-supplied
# `timeout=` still wins. Per-request overrides ride Transport.request(timeout=...).
DEFAULT_READ_TIMEOUT = 120.0
AI_BUILD_TIMEOUT = 600.0  # nebelus build — the Vibe Builder synthesises an agent


class Transport:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout | None = None,
        brand: Brand | str | None = None,
    ):
        self.brand = resolve(brand)
        b = self.brand
        self.api_key = api_key or b.env("API_KEY") or ""
        self._oauth: dict | None = None
        if self.api_key:
            # Explicit API key (or <PREFIX>_API_KEY) wins — unchanged behaviour.
            self.base_url = b.base_url(base_url)
            token = self.api_key
        else:
            # Fall back to the stored `<prog> login` (device-auth) credentials of THIS brand.
            from ._auth import load_credentials

            creds = load_credentials(b)
            if not creds or not creds.get("access_token"):
                raise ValueError(
                    f"No credentials. Run `{b.prog} login`, or pass api_key= / set {b.env_prefix}_API_KEY."
                )
            self._oauth = creds
            self.base_url = b.base_url(base_url or b.env("BASE_URL") or creds.get("base_url"))
            token = creds["access_token"]
        try:
            raw_timeout = b.env("TIMEOUT")
            env_timeout = float(raw_timeout) if raw_timeout is not None else None
        except ValueError:
            env_timeout = None
        # The Agent Builder's per-call budget: <PREFIX>_TIMEOUT if set, else 10 minutes.
        self.ai_timeout = env_timeout if env_timeout is not None else AI_BUILD_TIMEOUT
        if timeout is None:
            read = env_timeout if env_timeout is not None else DEFAULT_READ_TIMEOUT
            timeout = httpx.Timeout(read, connect=10.0)
        self._client = httpx.Client(
            base_url=f"{self.base_url}{API_PREFIX}",
            headers={"Authorization": f"Bearer {token}", "User-Agent": f"nebelus-python/{SDK_VERSION}"},
            timeout=timeout,
        )

    def _try_refresh(self) -> bool:
        """Rotate an expired OAuth token in-place. No-op for API-key transports."""
        if not self._oauth or not self._oauth.get("refresh_token"):
            return False
        from ._auth import refresh_access_token, save_credentials

        new = refresh_access_token(self.base_url, self._oauth["refresh_token"], self._oauth.get("client_id"))
        if not new or "access_token" not in new:
            return False
        self._oauth["access_token"] = new["access_token"]
        self._oauth["refresh_token"] = new.get("refresh_token", self._oauth.get("refresh_token"))
        save_credentials(self._oauth, self.brand)
        self._client.headers["Authorization"] = f"Bearer {new['access_token']}"
        return True

    def _send(self, method: str, path: str, json: Any, params: Any, timeout: Any = None) -> httpx.Response:
        extra = {} if timeout is None else {"timeout": timeout}
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            r = self._client.request(method, path, json=json, params=params, **extra)
            if r.status_code != 429:
                return r
            retry_after = _retry_after_seconds(r)
            if attempt == MAX_RATE_LIMIT_RETRIES or retry_after is None or retry_after > MAX_RETRY_AFTER_SECONDS:
                raise RateLimited(429, _body_of(r), retry_after=retry_after)
            time.sleep(retry_after)
        return r  # unreachable, but keeps the type checker happy

    def request(self, method: str, path: str, *, json: Any = None, params: Any = None, timeout: Any = None) -> Any:
        r = self._send(method, path, json, params, timeout)
        # A stored OAuth access token may have expired — rotate once and retry.
        if r.status_code == 401 and self._try_refresh():
            r = self._send(method, path, json, params, timeout)
        _maybe_warn_deprecation(r)
        body = _body_of(r)
        if r.status_code == 426:
            raise UpgradeRequired(r.status_code, body)
        if r.status_code == 404:
            raise NotFound(r.status_code, body)
        if r.status_code >= 400:
            raise NebelusAPIError(r.status_code, body)
        return body

    def close(self) -> None:
        self._client.close()


def _maybe_warn_deprecation(r: httpx.Response) -> None:
    """Surface the server's deprecation header once per distinct message."""
    msg = r.headers.get(DEPRECATION_HEADER)
    if msg and msg not in _warned_deprecations:
        _warned_deprecations.add(msg)
        warnings.warn(msg, DeprecationWarning, stacklevel=3)


def _body_of(r: httpx.Response) -> Any:
    try:
        return r.json()
    except Exception:  # noqa: BLE001
        return r.text


def _retry_after_seconds(r: httpx.Response) -> float | None:
    raw = r.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None
