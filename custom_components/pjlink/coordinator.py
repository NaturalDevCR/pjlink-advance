"""Data update coordinator for PJLink."""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pjlink_advance import (
    DeviceInfo,
    PJLinkAuthError,
    PJLinkClient,
    PJLinkError,
    PJLinkProtocolError,
    PJLinkUnavailableTime,
    PJLinkUndefinedCommand,
    PowerState,
    ProjectorState,
    protocol,
)

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PROBED_COMMANDS,
    SLOW_INTERVAL,
    TRANSITION_INTERVAL,
)

if TYPE_CHECKING:
    from . import PJLinkConfigEntry

_LOGGER = logging.getLogger(__name__)

_TRANSITIONAL = (PowerState.WARMING, PowerState.COOLING)

# Telemetry that is only read on full polls.
_FULL_FIELDS = frozenset({"errors", "lamps", "filter_hours"})

# How long a projector may answer POWR with ERR3 (busy, e.g. while it starts
# warming up) before the coordinator reports it as unreachable.
BUSY_GRACE = 60


class PJLinkCoordinator(DataUpdateCoordinator[ProjectorState]):
    """Poll one projector and keep its static information."""

    config_entry: PJLinkConfigEntry
    device: DeviceInfo

    def __init__(
        self, hass: HomeAssistant, entry: PJLinkConfigEntry, client: PJLinkClient
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(
                seconds=entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        self.client = client
        self.unsupported: set[str] = set()
        self.push_active = False
        self._last_full = 0.0
        self._force_full = True
        self._busy_since: float | None = None
        self._refetch_inputs = False

    @property
    def pj_class(self) -> int:
        """Return the PJLink class of the projector."""
        return self.device.pj_class

    def supports(self, command: str) -> bool:
        """Return True if a Class 2 command can be used."""
        return self.pj_class >= 2 and command not in self.unsupported

    @property
    def _idle_interval(self) -> timedelta:
        if self.push_active:
            return timedelta(seconds=SLOW_INTERVAL)
        return timedelta(
            seconds=self.config_entry.options.get(
                CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
            )
        )

    async def _async_setup(self) -> None:
        """Read static information once."""
        try:
            async with self.client.session():
                self.device = await self.client.fetch_static()
                if self.device.pj_class >= 2:
                    await self._probe()
        except PJLinkAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except PJLinkError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _probe(self) -> None:
        for command in PROBED_COMMANDS:
            try:
                await self.client.send_raw(command, "?", 2)
            except PJLinkUndefinedCommand:
                self.unsupported.add(command)
            except PJLinkError:
                # ERR3 and friends mean the command exists.
                pass

    async def _async_update_data(self) -> ProjectorState:
        now = time.monotonic()
        full = self._force_full or now - self._last_full >= SLOW_INTERVAL
        try:
            # One connection per cycle; it closes afterwards when the
            # "keep connection open" option is off.
            async with self.client.session():
                state = await self.client.fetch_state(full=full, pj_class=self.pj_class)
                await self._refetch_static(state)
        except PJLinkAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except PJLinkUnavailableTime as err:
            if (busy := self._keep_while_busy(now)) is not None:
                _LOGGER.debug("%s is busy (%s); keeping last state", self.name, err)
                return busy
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        except PJLinkError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

        self._busy_since = None
        if state.unread:
            _LOGGER.debug(
                "%s: kept the last %s after a connection failure",
                self.name,
                ", ".join(state.unread),
            )
        if full and _FULL_FIELDS.isdisjoint(state.unread):
            self._last_full = now
            self._force_full = False
        elif full:
            # Read the telemetry again on the next cycle.
            self._force_full = True
        self._merge_previous(state, full)
        self._adapt_interval(state.power)
        return state

    async def _refetch_static(self, state: ProjectorState) -> None:
        """Read the inputs again for projectors that only list them once on."""
        if not state.power.is_on:
            self._refetch_inputs = False
            return
        just_turned_on = self.data is None or not self.data.power.is_on
        if self.device.inputs or not (just_turned_on or self._refetch_inputs):
            return
        try:
            self.device = await self.client.fetch_static()
        except PJLinkAuthError:
            raise
        except PJLinkError as err:
            # The power state was read; publish it and try again next cycle.
            _LOGGER.debug("%s: cannot read the inputs yet (%s)", self.name, err)
            self._refetch_inputs = True
        else:
            self._refetch_inputs = False

    def _keep_while_busy(self, now: float) -> ProjectorState | None:
        """Return the last state while a busy projector is within its grace."""
        if self._busy_since is None:
            self._busy_since = now
        if self.data is None or now - self._busy_since > BUSY_GRACE:
            return None
        # Poll quickly: a busy projector is usually changing power state.
        self.update_interval = timedelta(seconds=TRANSITION_INTERVAL)
        return self.data

    def _merge_previous(self, state: ProjectorState, full: bool) -> None:
        """Keep values the projector did not report this time."""
        previous = self.data
        if previous is None:
            return
        for name in state.unread:
            # The connection failed before this field was read.
            setattr(state, name, getattr(previous, name))
        if not full:
            state.errors = previous.errors
            state.lamps = previous.lamps
            state.filter_hours = previous.filter_hours
        if state.power.is_on and previous.power.is_on:
            # ERR3 while warming up: keep what we knew.
            if state.input is None:
                state.input = previous.input
            if state.mute is None:
                state.mute = previous.mute
            if state.freeze is None:
                state.freeze = previous.freeze
            if state.input_resolution is None:
                state.input_resolution = previous.input_resolution

    def _adapt_interval(self, power: PowerState) -> None:
        if power in _TRANSITIONAL:
            self.update_interval = timedelta(seconds=TRANSITION_INTERVAL)
        else:
            self.update_interval = self._idle_interval

    async def async_command(
        self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any
    ) -> None:
        """Run a projector command, then refresh on the same connection."""
        async with self.client.session():
            await self._async_run(func, *args, **kwargs)
            # Refresh right away (not debounced) so the UI follows each command.
            await self.async_refresh()

    async def _async_run(
        self, func: Callable[..., Awaitable[Any]], *args: Any, **kwargs: Any
    ) -> None:
        try:
            await func(*args, **kwargs)
        except PJLinkUndefinedCommand as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="not_supported",
                translation_placeholders={"command": err.command},
            ) from err
        except PJLinkError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    @callback
    def handle_notification(self, command: str, value: str) -> None:
        """Apply a Class 2 status notification."""
        if self.data is None:
            return
        _LOGGER.debug("%s notification %s=%s", self.name, command, value)
        state = dataclasses.replace(self.data)
        try:
            if command == "POWR":
                state.power = protocol.decode_power(value)
            elif command == "INPT":
                state.input = protocol.decode_input(value)
            elif command == "AVMT":
                state.mute = protocol.decode_av_mute(value)
            elif command == "ERST":
                state.errors = protocol.decode_errors(value)
                self._force_full = True
            else:
                # LKUP: projector came online; read everything.
                self._force_full = True
                self.config_entry.async_create_background_task(
                    self.hass, self.async_request_refresh(), "pjlink_lkup_refresh"
                )
                return
        except PJLinkProtocolError:
            _LOGGER.debug("Invalid notification %s=%s", command, value)
            return
        self._adapt_interval(state.power)
        self.async_set_updated_data(state)
        if command == "POWR":
            # Input, mute and resolution may have changed too.
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), "pjlink_power_refresh"
            )
