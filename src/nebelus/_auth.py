"""`nebelus login` / `eternity login` — the OAuth 2.0 device-authorization flow (RFC 8628)
+ a local token store. No browser redirect, no secrets: the CLI shows a short code, you
approve it in the browser, and the tokens land in ~/.<brand>/credentials.json (0600).

Each brand (see _brand.py) has its own store, so a Nebelus login and an ETERNITY login
never overwrite each other. The transport uses these tokens when no API key is set, and
refreshes on 401.
"""

from __future__ import annotations

import json
import os
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote

import httpx

from ._brand import NEBELUS, Brand, resolve

DEFAULT_BASE_URL = NEBELUS.default_base_url
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
_UA = {"User-Agent": "nebelus-cli"}


def config_dir(brand: Brand | str | None = None) -> Path:
    return resolve(brand).config_dir()


def creds_path(brand: Brand | str | None = None) -> Path:
    return config_dir(brand) / "credentials.json"


def load_credentials(brand: Brand | str | None = None) -> dict | None:
    try:
        return json.loads(creds_path(brand).read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt store = not logged in
        return None


def save_credentials(data: dict, brand: Brand | str | None = None) -> None:
    config_dir(brand).mkdir(parents=True, exist_ok=True, mode=0o700)
    p = creds_path(brand)
    # Tokens are secrets: the file is created owner-only (never briefly readable under the
    # umask), and an existing file is tightened too. Same model as gh / gcloud credentials.
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=2))
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def clear_credentials(brand: Brand | str | None = None) -> bool:
    try:
        creds_path(brand).unlink()
        return True
    except FileNotFoundError:
        return False


def _base(base_url: str | None, brand: Brand | str | None = None) -> str:
    return resolve(brand).base_url(base_url)


def verification_url(device: dict, brand: Brand | str | None = None) -> str:
    """The page the person opens to approve the code. A brand with its own portal
    (`portal_activate`) gets that portal's /activate page; otherwise the server's own link."""
    b = resolve(brand)
    if b.portal_activate:
        return f"{b.portal_url()}/activate?code={quote(device['user_code'])}"
    return device.get("verification_uri_complete") or device["verification_uri"]


def _register_client(base: str, brand: Brand) -> str:
    # Dynamic client registration (RFC 7591) — a public client; device flow ignores
    # redirect_uris but registration requires the field.
    r = httpx.post(
        f"{base}/oauth/register/",
        json={"client_name": f"{brand.name} CLI", "redirect_uris": ["http://localhost"]},
        headers=_UA, timeout=30,
    )
    r.raise_for_status()
    return r.json()["client_id"]


def refresh_access_token(base: str, refresh_token: str, client_id: str | None) -> dict | None:
    """Rotate the token pair. Returns the new token body, or None if refresh failed
    (revoked/expired) — the caller then prompts for a fresh `<prog> login`."""
    try:
        r = httpx.post(
            f"{base}/oauth/token/",
            json={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id or ""},
            headers=_UA, timeout=30,
        )
    except httpx.HTTPError:
        return None
    return r.json() if r.status_code == 200 else None


def device_login(
    base_url: str | None = None, *, open_browser: bool = True, printer=print, brand: Brand | str | None = None
) -> dict:
    """Run the device flow to completion; persist and return the credentials."""
    b = resolve(brand)
    base = _base(base_url, b)
    client_id = _register_client(base, b)

    dev = httpx.post(f"{base}/oauth/device/", json={"client_id": client_id}, headers=_UA, timeout=30)
    dev.raise_for_status()
    d = dev.json()
    verify = verification_url(d, b)

    printer(f"\n  Visit: {verify}")
    printer(f"  Code:  {d['user_code']}\n")
    if open_browser:
        try:
            webbrowser.open(verify)
        except Exception:  # noqa: BLE001,S110 — headless is fine; the URL is printed
            pass
    printer("Waiting for you to authorize in the browser…")

    interval = max(1, int(d.get("interval", 5)))
    deadline = time.time() + int(d.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        tok = httpx.post(
            f"{base}/oauth/token/",
            json={"grant_type": DEVICE_GRANT, "device_code": d["device_code"], "client_id": client_id},
            headers=_UA, timeout=30,
        )
        if tok.status_code == 200:
            body = tok.json()
            creds = {
                "base_url": base, "client_id": client_id,
                "access_token": body["access_token"], "refresh_token": body.get("refresh_token"),
            }
            save_credentials(creds, b)
            return creds
        err = None
        try:
            err = tok.json().get("error")
        except Exception:  # noqa: BLE001,S110 — non-JSON error body → treat as generic failure
            pass
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise RuntimeError(f"Login failed: {err or tok.status_code}")
    raise RuntimeError(f"Login timed out — run `{b.prog} login` again.")
