"""Brand profiles: one SDK/CLI, more than one product name.

`nebelus` is the Nebelus CLI. `eternity` is the same CLI under the ETERNITY brand for T2's
customers in Saudi Arabia: its own command name, its own credentials store, its own
environment variables and hosts, and user-facing text that says ETERNITY.

Every host is a DEFAULT that the profile's environment variables override, so when the
hosts move (for example to T2's own domains) no release is needed:

    <PREFIX>_BASE_URL     the API host the CLI calls (OAuth + /api/v1/construction/)
    <PREFIX>_PORTAL_URL   the portal people sign in to (device approval, billing)
    <PREFIX>_API_KEY      an API key (wins over a stored login)
    <PREFIX>_CONFIG_DIR   where the login is stored (default ~/.<key>)
    <PREFIX>_TIMEOUT      read timeout in seconds

with PREFIX = NEBELUS or ETERNITY.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Brand:
    key: str  # "nebelus" | "eternity" — config dir name
    name: str  # product name shown to people
    prog: str  # the command name
    env_prefix: str
    default_base_url: str
    default_portal_url: str
    # True: the CLI shows <portal>/activate?code=<user_code> itself. The ETERNITY portal
    # (a custom domain on the KSA stack) hosts /activate and approves through the KSA API,
    # but the API answers the device request with its own server page, which is reached
    # only from a *.nebelus.ai session. False: show the server's verification_uri as-is.
    portal_activate: bool = False
    # Who to talk to about the plan; None = the generic "your account team".
    sales_contact: str | None = None

    def env(self, name: str) -> str | None:
        value = os.environ.get(f"{self.env_prefix}_{name}")
        return value or None

    def base_url(self, override: str | None = None) -> str:
        return (override or self.env("BASE_URL") or self.default_base_url).rstrip("/")

    def portal_url(self) -> str:
        return (self.env("PORTAL_URL") or self.default_portal_url).rstrip("/")

    def config_dir(self) -> Path:
        return Path(self.env("CONFIG_DIR") or (Path.home() / f".{self.key}"))


NEBELUS = Brand(
    key="nebelus",
    name="Nebelus",
    prog="nebelus",
    env_prefix="NEBELUS",
    default_base_url="https://api.nebelus.ai",
    default_portal_url="https://app.nebelus.ai",
    sales_contact="sales@nebelus.ai",
)

# ETERNITY (T2, KSA). The API is the KSA stack's own host: eternity.t2.sa is served by the KSA
# portal, which routes only the MCP/OAuth discovery paths to the API — not /oauth/device/ and not
# /api/v1/construction/ — so API calls go to api.ksa.nebelus.ai and people approve on eternity.t2.sa.
ETERNITY = Brand(
    key="eternity",
    name="ETERNITY",
    prog="eternity",
    env_prefix="ETERNITY",
    default_base_url="https://api.ksa.nebelus.ai",
    default_portal_url="https://eternity.t2.sa",
    portal_activate=True,
)

BRANDS = {b.key: b for b in (NEBELUS, ETERNITY)}


def resolve(brand: Brand | str | None) -> Brand:
    if brand is None:
        return NEBELUS
    if isinstance(brand, Brand):
        return brand
    try:
        return BRANDS[brand.lower()]
    except KeyError:
        raise ValueError(f"unknown brand {brand!r} (known: {', '.join(BRANDS)})") from None
