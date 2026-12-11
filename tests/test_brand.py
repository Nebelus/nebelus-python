"""The `eternity` command: the same CLI under the ETERNITY brand, isolated from `nebelus`."""

from pathlib import Path

import httpx
import pytest
import respx

from nebelus import Nebelus, _auth, cli
from nebelus._brand import ETERNITY, NEBELUS, resolve
from nebelus._transport import Transport

KSA_API = "https://api.ksa.nebelus.ai"
ETERNITY_PORTAL = "https://eternity.t2.sa"


@pytest.fixture()
def homes(tmp_path, monkeypatch):
    """Both brands' config dirs under tmp, every brand variable cleared."""
    for prefix in ("NEBELUS", "ETERNITY"):
        for name in ("API_KEY", "BASE_URL", "PORTAL_URL", "TIMEOUT"):
            monkeypatch.delenv(f"{prefix}_{name}", raising=False)
    monkeypatch.setenv("NEBELUS_CONFIG_DIR", str(tmp_path / "nebelus"))
    monkeypatch.setenv("ETERNITY_CONFIG_DIR", str(tmp_path / "eternity"))
    monkeypatch.setattr(_auth.time, "sleep", lambda s: None)
    return tmp_path


def _mock_device_flow(base: str, *, server_verify: str, token: str = "nbo_a"):
    reg = respx.post(f"{base}/oauth/register/").mock(return_value=httpx.Response(201, json={"client_id": "cid"}))
    respx.post(f"{base}/oauth/device/").mock(return_value=httpx.Response(200, json={
        "device_code": "dc", "user_code": "ABCD-EFGH",
        "verification_uri": server_verify,
        "verification_uri_complete": f"{server_verify}?user_code=ABCD-EFGH",
        "interval": 1, "expires_in": 60,
    }))
    respx.post(f"{base}/oauth/token/").mock(
        return_value=httpx.Response(200, json={"access_token": token, "refresh_token": "nbr"})
    )
    return reg


def test_console_scripts_declare_both_commands():
    tomllib = pytest.importorskip("tomllib")
    scripts = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["scripts"]
    assert scripts == {"nebelus": "nebelus.cli:main", "eternity": "nebelus.cli:eternity_main"}


def test_eternity_defaults_and_env_overrides(homes, monkeypatch):
    assert ETERNITY.base_url() == KSA_API
    assert ETERNITY.portal_url() == ETERNITY_PORTAL
    assert NEBELUS.base_url() == "https://api.nebelus.ai"
    # Hosts move by configuration (e.g. to T2's own domains), never by a release.
    monkeypatch.setenv("ETERNITY_BASE_URL", "https://api.example.sa/")
    monkeypatch.setenv("ETERNITY_PORTAL_URL", "https://portal.example.sa/")
    assert ETERNITY.base_url() == "https://api.example.sa"
    assert ETERNITY.portal_url() == "https://portal.example.sa"
    assert NEBELUS.base_url() == "https://api.nebelus.ai"  # untouched by ETERNITY_*
    assert resolve("eternity") is ETERNITY and resolve(None) is NEBELUS
    with pytest.raises(ValueError):
        resolve("acme")


@respx.mock
def test_eternity_login_uses_ksa_api_and_shows_the_eternity_activate_page(homes):
    reg = _mock_device_flow(KSA_API, server_verify=f"{KSA_API}/oauth/device/verify/")
    out: list[str] = []
    creds = _auth.device_login(open_browser=False, printer=out.append, brand="eternity")
    assert creds["base_url"] == KSA_API
    text = "\n".join(out)
    assert f"{ETERNITY_PORTAL}/activate?code=ABCD-EFGH" in text
    assert "nebelus" not in text.lower()
    # The consent page names the CLI by the client name it registered.
    assert reg.calls[0].request.content and b'"ETERNITY CLI"' in reg.calls[0].request.content
    # Stored in ETERNITY's own store, not Nebelus's.
    assert _auth.load_credentials("eternity")["access_token"] == "nbo_a"
    assert _auth.load_credentials() is None


@respx.mock
def test_nebelus_login_unchanged_uses_server_verification_uri(homes):
    reg = _mock_device_flow("https://api.nebelus.ai", server_verify="https://app.nebelus.ai/activate")
    out: list[str] = []
    _auth.device_login(open_browser=False, printer=out.append)
    assert "https://app.nebelus.ai/activate?user_code=ABCD-EFGH" in "\n".join(out)
    assert b'"Nebelus CLI"' in reg.calls[0].request.content
    assert _auth.load_credentials("eternity") is None


@respx.mock
def test_two_logins_do_not_overwrite_each_other(homes):
    _mock_device_flow("https://api.nebelus.ai", server_verify="https://app.nebelus.ai/activate", token="nbo_neb")
    _mock_device_flow(KSA_API, server_verify=f"{KSA_API}/oauth/device/verify/", token="nbo_ety")
    assert cli.main(["login", "--no-browser"]) == 0
    assert cli.eternity_main(["login", "--no-browser"]) == 0
    assert _auth.load_credentials("nebelus")["access_token"] == "nbo_neb"
    assert _auth.load_credentials("eternity")["access_token"] == "nbo_ety"
    assert cli.eternity_main(["logout"]) == 0
    assert _auth.load_credentials("eternity") is None
    assert _auth.load_credentials("nebelus")["access_token"] == "nbo_neb"


@respx.mock
def test_eternity_client_calls_the_stored_ksa_host_and_refreshes_into_its_own_store(homes):
    _auth.save_credentials(
        {"base_url": KSA_API, "client_id": "cid", "access_token": "old", "refresh_token": "r"}, "eternity"
    )
    route = respx.get(f"{KSA_API}/api/v1/construction/describe/").mock(side_effect=[
        httpx.Response(401, json={"detail": "expired"}),
        httpx.Response(200, json={"ok": True}),
    ])
    respx.post(f"{KSA_API}/oauth/token/").mock(
        return_value=httpx.Response(200, json={"access_token": "new", "refresh_token": "r2"})
    )
    with Nebelus(brand="eternity") as nb:
        assert nb.describe() == {"ok": True}
    assert route.call_count == 2
    assert _auth.load_credentials("eternity")["access_token"] == "new"
    assert _auth.load_credentials() is None


def test_eternity_ignores_nebelus_api_key(homes, monkeypatch):
    monkeypatch.setenv("NEBELUS_API_KEY", "sk-nebelus")
    with pytest.raises(ValueError, match="eternity login") as exc:
        Transport(brand="eternity")
    assert "ETERNITY_API_KEY" in str(exc.value) and "nebelus" not in str(exc.value).lower()
    monkeypatch.setenv("ETERNITY_API_KEY", "sk-ety")
    t = Transport(brand="eternity")
    assert t.api_key == "sk-ety" and t.base_url == KSA_API
    t.close()


def test_eternity_cli_text_is_branded(homes, capsys):
    with pytest.raises(SystemExit):
        cli.eternity_main(["--help"])
    help_text = capsys.readouterr().out
    assert help_text.startswith("usage: eternity") and "ETERNITY" in help_text
    assert "nebelus" not in help_text.lower()
    # Not signed in: a clean ETERNITY message, no traceback.
    assert cli.eternity_main(["list"]) == 1
    err = capsys.readouterr().err
    assert "eternity login" in err and "nebelus" not in err.lower()


@respx.mock
def test_eternity_billing_opens_the_eternity_portal(homes, capsys, monkeypatch):
    monkeypatch.setenv("ETERNITY_API_KEY", "sk-ety")
    assert cli.eternity_main(["billing", "--no-browser"]) == 0
    assert f"{ETERNITY_PORTAL}/billing-usage/billing" in capsys.readouterr().out
