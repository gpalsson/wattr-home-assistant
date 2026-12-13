"""Browser-approved, read-only connection; HA never asks for a Wattr password."""

import asyncio
import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import DeviceFlowError, WattrApi, WattrAuthError, WattrError
from .const import DOMAIN

MAX_RENEWALS = 3


class WattrConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self._device = None
        self._task = None
        self._deadline = 0
        self._reauth_entry = None
        self._api = None
        self._renewals = 0

    async def _new_code(self) -> bool:
        """Request a fresh approval link; False when Wattr cannot be reached."""
        self._api = self._api or WattrApi(async_get_clientsession(self.hass))
        try:
            self._device = await self._api.start_device_flow()
        except WattrError:
            return False
        self._deadline = time.monotonic() + self._device["expires_in"]
        return True

    async def async_step_user(self, user_input=None):
        if not await self._new_code():
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors={"base": "cannot_connect"},
            )
        return self._wait()

    async def async_step_reauth(self, entry_data):
        self._reauth_entry = self._get_reauth_entry()
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input=None):
        # Always available from the entry's menu, so reconnecting never depends on
        # a reauth dialog that disappears once it is dismissed.
        self._reauth_entry = self._get_reconfigure_entry()
        return await self.async_step_user()

    def _wait(self):
        # Polling starts at once and the link stays on the waiting screen: the flow
        # continues by itself after approval, with no Submit to find or press.
        self._task = self.hass.async_create_task(self._poll(), "Wattr device approval")
        return self._show_wait()

    def _show_wait(self):
        return self.async_show_progress(
            step_id="wait",
            progress_action="waiting",
            progress_task=self._task,
            description_placeholders={
                "url": self._device["verification_uri_complete"],
                "code": self._device["user_code"],
            },
        )

    async def _expired(self):
        # A link left unused past its lifetime is replaced, a few times at most, so an
        # abandoned dialog does not keep requesting codes from Wattr indefinitely.
        self._renewals += 1
        if self._renewals > MAX_RENEWALS:
            return self.async_abort(reason="expired_token")
        if not await self._new_code():
            return self.async_abort(reason="cannot_connect")
        return self._wait()

    async def _poll(self):
        interval = self._device["interval"]
        while time.monotonic() < self._deadline:
            try:
                return await self._api.device_token(self._device["device_code"])
            except DeviceFlowError as err:
                if err.code == "slow_down":
                    interval += 5
                elif err.code != "authorization_pending":
                    raise
            await asyncio.sleep(interval)
        raise DeviceFlowError("expired_token")

    async def async_step_wait(self, user_input=None):
        if not self._task.done():
            return self._show_wait()
        return self.async_show_progress_done(next_step_id="finish")

    async def async_step_finish(self, user_input=None):
        try:
            tokens = self._task.result()
        except DeviceFlowError as err:
            if err.code == "expired_token":
                return await self._expired()
            return self.async_abort(reason=err.code)
        except WattrAuthError:
            return self.async_abort(reason="access_denied")
        except WattrError:
            return self.async_abort(reason="cannot_connect")
        if self._reauth_entry:
            if tokens["account_id"] != self._reauth_entry.unique_id:
                await self._revoke_unused(tokens)
                return self.async_abort(reason="wrong_account")
            entry = self._reauth_entry
            previous = dict(entry.data)
            result = self.async_update_reload_and_abort(entry, data_updates=tokens)
            if previous.get("refresh_token") != tokens["refresh_token"]:
                # Each approval is a new Wattr connection; retire the replaced one so
                # reconnecting never piles up toward Wattr's per-account limit.
                self.hass.async_create_background_task(
                    self._revoke_replaced(entry, previous), "Wattr revoke replaced"
                )
            return result
        await self.async_set_unique_id(tokens["account_id"])
        if self._async_current_entries():
            if any(
                e.unique_id == tokens["account_id"]
                for e in self._async_current_entries()
            ):
                await self._revoke_unused(tokens)
                return self.async_abort(reason="already_configured")
        return self.async_create_entry(title="Wattr", data=tokens)

    async def _revoke_replaced(self, entry, previous, wait_seconds=60):
        # Revoke only after the reload, so the running coordinator never polls with
        # tokens that were just revoked (which would start another reauth).
        for _ in range(wait_seconds):
            api = getattr(getattr(entry, "runtime_data", None), "api", None)
            if (
                entry.state is ConfigEntryState.LOADED
                and api is not None
                and api.tokens.get("refresh_token") != previous.get("refresh_token")
            ):
                await self._revoke_unused(previous)
                return
            await asyncio.sleep(1)

    async def _revoke_unused(self, tokens):
        try:
            await WattrApi(async_get_clientsession(self.hass), tokens).revoke()
        except WattrError:
            pass
