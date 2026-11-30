"""Tests for PJLinkClient against the emulator."""

import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from pjlink_advance import (
    NO_SIGNAL,
    ErrorLevel,
    InputSource,
    InputType,
    Lamp,
    MuteState,
    MuteTarget,
    PJLinkAuthError,
    PJLinkConnectionError,
    PJLinkOutOfParameter,
    PJLinkTimeoutError,
    PJLinkUnavailableTime,
    PJLinkUndefinedCommand,
    PowerState,
    Resolution,
)
from pjlink_advance.client import PJLinkClient
from pjlink_advance.emulator import PJLinkEmulator


@pytest.fixture
async def emulator() -> AsyncIterator[PJLinkEmulator]:
    async with PJLinkEmulator() as emu:
        yield emu


@pytest.fixture
async def client(emulator: PJLinkEmulator) -> AsyncIterator[PJLinkClient]:
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=1) as cli:
        yield cli


async def test_power_round_trip(client: PJLinkClient, emulator: PJLinkEmulator) -> None:
    assert await client.get_power() is PowerState.OFF
    await client.set_power(True)
    assert emulator.state.power is PowerState.ON
    assert await client.get_power() is PowerState.ON
    await client.set_power(False)
    assert await client.get_power() is PowerState.OFF


async def test_single_persistent_connection(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    for _ in range(5):
        await client.get_power()
    assert emulator.connections == 1
    assert client.connected


async def test_reconnects_after_projector_drops(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    await client.get_power()
    emulator.disconnect_all()
    await asyncio.sleep(0.01)
    assert await client.get_power() is PowerState.OFF
    assert emulator.connections == 2


async def test_reconnects_after_idle_timeout() -> None:
    async with (
        PJLinkEmulator(idle_timeout=0.05) as emulator,
        PJLinkClient("127.0.0.1", emulator.port, timeout=1) as client,
    ):
        await client.get_power()
        await asyncio.sleep(0.1)
        assert await client.get_power() is PowerState.OFF
        assert emulator.connections == 2


async def test_proactive_reconnect_when_idle() -> None:
    async with (
        PJLinkEmulator() as emulator,
        PJLinkClient("127.0.0.1", emulator.port, timeout=1, max_idle=0.01) as client,
    ):
        await client.get_power()
        await asyncio.sleep(0.03)
        await client.get_power()
        assert emulator.connections == 2


async def test_password() -> None:
    async with PJLinkEmulator(password="secret") as emulator:
        async with PJLinkClient("127.0.0.1", emulator.port, "secret") as client:
            assert await client.get_power() is PowerState.OFF
            assert await client.get_class() == 2
        async with PJLinkClient("127.0.0.1", emulator.port, "wrong") as client:
            with pytest.raises(PJLinkAuthError):
                await client.get_power()
        async with PJLinkClient("127.0.0.1", emulator.port) as client:
            with pytest.raises(PJLinkAuthError):
                await client.get_power()


async def test_command_errors(client: PJLinkClient, emulator: PJLinkEmulator) -> None:
    with pytest.raises(PJLinkUnavailableTime):
        await client.get_input()
    emulator.state.power = PowerState.ON
    with pytest.raises(PJLinkOutOfParameter):
        await client.set_input(InputSource(InputType.VIDEO, "9"))
    emulator.unsupported.add("FREZ")
    with pytest.raises(PJLinkUndefinedCommand):
        await client.get_freeze()


async def test_timeout(emulator: PJLinkEmulator) -> None:
    emulator.silent = True
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=0.1) as client:
        with pytest.raises(PJLinkConnectionError):
            await client.get_power()
        assert not client.connected


async def test_power_timeout_retries_on_new_connection(
    emulator: PJLinkEmulator,
) -> None:
    emulator.ignored_once.add("POWR")
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=0.2) as client:
        assert await client.get_power() is PowerState.OFF
        assert emulator.received == ["%1POWR ?", "%1POWR ?"]
        assert emulator.connections == 2


async def test_power_timeout_retries_only_once(emulator: PJLinkEmulator) -> None:
    emulator.ignored.add("POWR")
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=0.2) as client:
        with pytest.raises(PJLinkTimeoutError):
            await client.get_power()
        assert emulator.received == ["%1POWR ?", "%1POWR ?"]
        assert not client.connected


async def test_timeout_on_other_commands_is_not_retried(
    emulator: PJLinkEmulator,
) -> None:
    emulator.ignored_once.add("NAME")
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=0.2) as client:
        with pytest.raises(PJLinkTimeoutError):
            await client.get_name()
        assert emulator.received == ["%1NAME ?"]


async def test_greeting_timeout_is_not_retried() -> None:
    connections = 0

    async def mute(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        await reader.read()
        writer.close()

    server = await asyncio.start_server(mute, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        async with PJLinkClient("127.0.0.1", port, timeout=0.2) as client:
            with pytest.raises(PJLinkConnectionError) as info:
                await client.get_power()
    assert not isinstance(info.value, PJLinkTimeoutError)
    assert connections == 1


async def test_cancelled_command_drops_connection(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    await client.get_power()
    emulator.ignored_once.add("NAME")
    task = asyncio.create_task(client.get_name())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The reply to NAME could still arrive and answer the next command.
    assert not client.connected
    assert await client.get_power() is PowerState.OFF
    assert emulator.connections == 2


async def test_unreachable() -> None:
    async with PJLinkEmulator() as emulator:
        port = emulator.port
    async with PJLinkClient("127.0.0.1", port, timeout=0.5) as client:
        with pytest.raises(PJLinkConnectionError):
            await client.get_power()


async def test_drop_after_greeting(emulator: PJLinkEmulator) -> None:
    emulator.drop_after_greeting = True
    async with PJLinkClient("127.0.0.1", emulator.port, timeout=0.5) as client:
        with pytest.raises(PJLinkConnectionError):
            await client.get_power()


async def test_controls(client: PJLinkClient, emulator: PJLinkEmulator) -> None:
    emulator.state.power = PowerState.ON
    await client.set_input(InputSource(InputType.DIGITAL, "2"))
    assert await client.get_input() == InputSource(InputType.DIGITAL, "2")
    await client.set_av_mute(MuteTarget.VIDEO, True)
    assert await client.get_av_mute() == MuteState(video=True, audio=False)
    await client.set_av_mute(MuteTarget.AUDIO, True)
    assert await client.get_av_mute() == MuteState(video=True, audio=True)
    await client.set_av_mute(MuteTarget.BOTH, False)
    assert await client.get_av_mute() == MuteState(video=False, audio=False)
    await client.set_freeze(True)
    assert await client.get_freeze() is True
    await client.speaker_volume(up=True)
    await client.speaker_volume(up=True)
    await client.mic_volume(up=False)
    assert emulator.state.speaker_volume == 2
    assert emulator.state.mic_volume == -1
    assert await client.send_raw("INF1") == "EPSON"
    assert await client.send_raw("SNUM", pj_class=2) == "X8JK0000001"


async def test_extended_input_uses_class2(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    extended = InputSource(InputType.DIGITAL, "A")
    emulator.state.inputs.append(extended)
    emulator.state.power = PowerState.ON
    await client.set_input(extended)
    assert emulator.received[-1] == "%2INPT 3A"
    assert extended not in await client.get_inputs()
    assert extended in await client.get_inputs(pj_class=2)


async def test_fetch_static_class2(client: PJLinkClient) -> None:
    info = await client.fetch_static()
    assert info.pj_class == 2
    assert info.name == "EB-L735U"
    assert info.manufacturer == "EPSON"
    assert info.model == "EB-L735U"
    assert info.serial == "X8JK0000001"
    assert info.software_version == "1.00"
    assert info.input_names["31"] == "HDMI1"
    assert len(info.inputs) == 4
    assert info.lamp_model is None
    assert info.filter_model == "ELPAF60"
    assert info.recommended_resolution == Resolution(1920, 1200)


async def test_fetch_static_class1() -> None:
    async with (
        PJLinkEmulator(pj_class=1) as emulator,
        PJLinkClient("127.0.0.1", emulator.port) as client,
    ):
        info = await client.fetch_static()
    assert info.pj_class == 1
    assert info.serial is None
    assert info.software_version is None
    assert info.input_names == {}
    assert info.filter_model is None


async def test_fetch_state_off(client: PJLinkClient) -> None:
    state = await client.fetch_state(full=True, pj_class=2)
    assert state.power is PowerState.OFF
    assert state.input is None
    assert state.errors is not None
    assert state.lamps == [Lamp(1200, False)]
    assert state.filter_hours == 300


async def test_fetch_state_on(client: PJLinkClient, emulator: PJLinkEmulator) -> None:
    emulator.state.power = PowerState.ON
    emulator.state.input_resolution = NO_SIGNAL
    state = await client.fetch_state(full=False, pj_class=2)
    assert state.power is PowerState.ON
    assert state.input == InputSource(InputType.DIGITAL, "1")
    assert state.mute == MuteState(video=False, audio=False)
    assert state.freeze is False
    assert state.input_resolution == NO_SIGNAL
    assert state.errors is None
    assert state.lamps is None


async def test_fetch_state_tolerates_unavailable(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    emulator.state.power = PowerState.ON
    emulator.unavailable.update({"INPT", "IRES"})
    emulator.state.errors = emulator.state.errors.replace(lamp=ErrorLevel.ERROR)
    state = await client.fetch_state(full=True, pj_class=2)
    assert state.input is None
    assert state.input_resolution is None
    assert state.errors is not None
    assert state.errors.lamp is ErrorLevel.ERROR


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("ERST", ("errors", "lamps", "filter_hours")),
        ("LAMP", ("lamps", "filter_hours")),
        ("FILT", ("filter_hours",)),
    ],
)
async def test_fetch_state_keeps_power_when_telemetry_times_out(
    client: PJLinkClient,
    emulator: PJLinkEmulator,
    command: str,
    expected: tuple[str, ...],
) -> None:
    emulator.state.power = PowerState.ON
    emulator.ignored.add(command)
    client.timeout = 0.2
    state = await client.fetch_state(full=True, pj_class=2)
    assert state.power is PowerState.ON
    assert state.input == InputSource(InputType.DIGITAL, "1")
    assert state.unread == expected
    for name in expected:
        assert getattr(state, name) is None


async def test_fetch_state_stops_after_connection_failure() -> None:
    client = PJLinkClient("projector.invalid")
    client.get_power = AsyncMock(return_value=PowerState.OFF)
    client.get_errors = AsyncMock(side_effect=PJLinkConnectionError("ERST timed out"))
    client.get_lamps = AsyncMock()
    state = await client.fetch_state(full=True, pj_class=2)
    assert state.power is PowerState.OFF
    assert state.unread == ("errors", "lamps", "filter_hours")
    client.get_lamps.assert_not_called()


async def test_fetch_state_raises_when_power_fails(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    emulator.ignored.add("POWR")
    client.timeout = 0.2
    with pytest.raises(PJLinkConnectionError):
        await client.fetch_state(full=True, pj_class=2)


async def test_latin1_fallback() -> None:
    async with PJLinkEmulator(encoding="latin-1") as emulator:
        emulator.state.name = "Café Projector"
        async with PJLinkClient("127.0.0.1", emulator.port) as client:
            assert await client.get_name() == "Café Projector"


async def test_concurrent_commands_are_serialized(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    results = await asyncio.gather(*(client.get_power() for _ in range(10)))
    assert results == [PowerState.OFF] * 10
    assert emulator.connections == 1


async def test_non_persistent_closes_after_each_command(
    emulator: PJLinkEmulator,
) -> None:
    async with PJLinkClient("127.0.0.1", emulator.port, persistent=False) as client:
        assert await client.get_power() is PowerState.OFF
        assert not client.connected
        await client.get_power()
        assert emulator.connections == 2


async def test_non_persistent_closes_after_command_error(
    emulator: PJLinkEmulator,
) -> None:
    async with PJLinkClient("127.0.0.1", emulator.port, persistent=False) as client:
        with pytest.raises(PJLinkUnavailableTime):
            await client.get_input()
        assert not client.connected


async def test_non_persistent_session_shares_one_connection(
    emulator: PJLinkEmulator,
) -> None:
    async with PJLinkClient("127.0.0.1", emulator.port, persistent=False) as client:
        await client.fetch_static()
        assert not client.connected
        assert emulator.connections == 1
        await client.fetch_state(full=True, pj_class=2)
        assert emulator.connections == 2
        async with client.session():
            await client.get_power()
            await client.get_errors()
            assert client.connected
        assert not client.connected
        assert emulator.connections == 3


async def test_persistent_session_keeps_connection(
    client: PJLinkClient, emulator: PJLinkEmulator
) -> None:
    async with client.session():
        await client.get_power()
    await client.fetch_state(full=True, pj_class=2)
    assert client.connected
    assert emulator.connections == 1
