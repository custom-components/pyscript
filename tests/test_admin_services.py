"""Test that pyscript's own services can only be called by admin users."""

from datetime import datetime as dt

import pytest
from pytest_homeassistant.common import CLIENT_ID

from custom_components.pyscript.const import DOMAIN
from custom_components.pyscript.global_ctx import GlobalContextMgr
from tests.test_init import setup_script

KERNEL_CFG = {
    "ip": "127.0.0.1",
    "key": "0123456789abcdef",
    "signature_scheme": "hmac-sha256",
    # no client connects, so the kernel shuts down at once
    "no_connect_timeout": 0.0,
}


@pytest.fixture(autouse=True)
def keep_context_names(monkeypatch):
    """Restore the global context sequence number, since other tests expect the first session to be jupyter_0."""
    monkeypatch.setattr(GlobalContextMgr, "name_seq", GlobalContextMgr.name_seq)


async def access_token(hass, group_id):
    """Return an access token for a new user in the given group."""
    user = await hass.auth.async_create_user(f"user in {group_id}", group_ids=[group_id])
    refresh_token = await hass.auth.async_create_refresh_token(user, CLIENT_ID)
    return hass.auth.async_create_access_token(refresh_token)


async def ws_call(client, service, service_data, return_response=False):
    """Call a pyscript service over the websocket API, as the UI or a remote client does."""
    await client.send_json_auto_id(
        {
            "type": "call_service",
            "domain": DOMAIN,
            "service": service,
            "service_data": service_data,
            "return_response": return_response,
        }
    )
    return await client.receive_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", ["system-users", "system-read-only"])
async def test_non_admin_is_refused(hass, hass_ws_client, group_id):
    """Test a non-admin user can't start a Jupyter kernel, reload or generate stubs."""
    await setup_script(hass, None, dt(2020, 7, 1, 11, 59, 59, 999999), "")
    client = await hass_ws_client(hass, await access_token(hass, group_id))

    for service, service_data, return_response in [
        ("jupyter_kernel_start", KERNEL_CFG, True),
        ("reload", {}, False),
        ("generate_stubs", {}, True),
    ]:
        resp = await ws_call(client, service, service_data, return_response)
        assert not resp["success"], f"{service}: {resp}"
        assert resp["error"]["message"] == "Unauthorized", f"{service}: {resp}"


@pytest.mark.asyncio
async def test_admin_can_start_kernel(hass, hass_ws_client):
    """Test an admin user can start a Jupyter kernel and gets its ports."""
    await setup_script(hass, None, dt(2020, 7, 1, 11, 59, 59, 999999), "")
    client = await hass_ws_client(hass, await access_token(hass, "system-admin"))

    resp = await ws_call(client, "jupyter_kernel_start", KERNEL_CFG, return_response=True)
    assert resp["success"], resp
    assert resp["result"]["response"]["ports"]["shell_port"]


@pytest.mark.asyncio
async def test_kernel_needs_key(hass, hass_ws_client):
    """Test a Jupyter kernel isn't started without a key, even for an admin user."""
    await setup_script(hass, None, dt(2020, 7, 1, 11, 59, 59, 999999), "")
    client = await hass_ws_client(hass, await access_token(hass, "system-admin"))

    for service_data in [{**KERNEL_CFG, "key": ""}, {k: v for k, v in KERNEL_CFG.items() if k != "key"}]:
        resp = await ws_call(client, "jupyter_kernel_start", service_data, return_response=True)
        assert not resp["success"], resp
        assert resp["error"]["code"] == "invalid_format", resp
