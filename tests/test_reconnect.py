"""Reconnecting must not depend on a dismissible dialog or a still-valid link."""

import asyncio
import time
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

from custom_components.wattr.api import DeviceFlowError, WattrApi
from custom_components.wattr.config_flow import WattrConfigFlow


def device(code="TEST1234"):
    return {
        "device_code": "test-device-" + code,
        "user_code": code,
        "verification_uri_complete": "https://wattr.dk/portal/home-assistant?code="
        + code,
        "expires_in": 600,
        "interval": 5,
    }


def add_entry(hass, tokens):
    entry = ConfigEntry(
        domain="wattr",
        data=tokens,
        title="Wattr",
        source="user",
        unique_id="test-account",
        version=1,
        minor_version=1,
        options={},
        discovery_keys=MappingProxyType({}),
        subentries_data=[],
        state=ConfigEntryState.SETUP_ERROR,
    )
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


async def finish(hass, result):
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    for _ in range(3):
        if result["type"] not in (
            FlowResultType.SHOW_PROGRESS,
            FlowResultType.SHOW_PROGRESS_DONE,
        ):
            return result
        if not any(
            p["flow_id"] == result["flow_id"]
            for p in hass.config_entries.flow.async_progress()
        ):
            return {"type": FlowResultType.ABORT, "reason": "finished"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


async def test_reconfigure_is_always_available_and_renews_tokens(
    hass, tokens, token_response
):
    entry = add_entry(hass, tokens)
    with (
        patch(
            "custom_components.wattr.config_flow.WattrApi.start_device_flow",
            AsyncMock(return_value=device()),
        ),
        patch(
            "custom_components.wattr.config_flow.WattrApi.device_token",
            AsyncMock(return_value=WattrApi.parse_tokens(token_response)),
        ),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        result = await hass.config_entries.flow.async_init(
            "wattr", context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        assert result["step_id"] == "approve"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await finish(hass, result)
    assert entry.data["refresh_token"] == "rotated-refresh"
    assert len(hass.config_entries.async_entries("wattr")) == 1


async def test_link_opened_too_late_is_replaced_not_polled(hass):
    flow = WattrConfigFlow()
    flow.hass = hass
    flow.flow_id = "test"
    flow.handler = "wattr"
    flow._device = device("OLD11111")
    flow._deadline = time.monotonic() - 1
    flow._api = AsyncMock()
    flow._api.start_device_flow.return_value = device("NEW22222")
    result = await flow.async_step_approve({})
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "code_expired"}
    assert result["description_placeholders"]["code"] == "NEW22222"
    flow._api.device_token.assert_not_called()


async def test_expiry_while_waiting_offers_a_new_link(hass):
    flow = WattrConfigFlow()
    flow.hass = hass
    flow.flow_id = "test"
    flow.handler = "wattr"
    flow._api = AsyncMock()
    flow._api.start_device_flow.return_value = device("NEW33333")
    flow._task = asyncio.create_task(
        AsyncMock(side_effect=DeviceFlowError("expired_token"))()
    )
    await asyncio.sleep(0)
    result = await flow.async_step_finish()
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "approve"
    assert result["description_placeholders"]["code"] == "NEW33333"


async def test_lost_connection_raises_persistent_repair_until_recovered(
    hass, tokens, snapshot
):
    from homeassistant.exceptions import ConfigEntryAuthFailed
    from homeassistant.helpers import issue_registry as ir

    from custom_components.wattr.api import WattrAuthError
    from custom_components.wattr.coordinator import WattrCoordinator

    await ir.async_load(hass)
    entry = add_entry(hass, tokens)
    api = AsyncMock()
    coordinator = WattrCoordinator(hass, entry, api)
    issue_id = f"reconnect_{entry.entry_id}"
    api.snapshot.side_effect = WattrAuthError("Connection revoked")
    try:
        await coordinator._async_update_data()
    except ConfigEntryAuthFailed:
        pass
    issue = ir.async_get(hass).async_get_issue("wattr", issue_id)
    assert issue is not None and issue.translation_key == "reconnect"
    api.snapshot.side_effect = None
    api.snapshot.return_value = snapshot
    assert await coordinator._async_update_data() == snapshot
    assert ir.async_get(hass).async_get_issue("wattr", issue_id) is None


async def test_replaced_connection_is_revoked_only_after_reload(hass, tokens):
    from types import SimpleNamespace

    flow = WattrConfigFlow()
    flow.hass = hass
    entry = add_entry(hass, tokens)
    previous = dict(tokens)
    with (
        patch.object(flow, "_revoke_unused", AsyncMock()) as revoke,
        patch("custom_components.wattr.config_flow.asyncio.sleep", AsyncMock()),
    ):
        # Still loading with the old tokens: nothing is revoked.
        await flow._revoke_replaced(entry, previous, wait_seconds=3)
        revoke.assert_not_awaited()
        entry._async_set_state(hass, ConfigEntryState.LOADED, None)
        entry.runtime_data = SimpleNamespace(
            api=SimpleNamespace(tokens={"refresh_token": "rotated-refresh"})
        )
        await flow._revoke_replaced(entry, previous, wait_seconds=3)
        revoke.assert_awaited_once_with(previous)
