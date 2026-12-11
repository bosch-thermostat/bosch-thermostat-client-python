"""Tests for per-path XMPP timeout backoff on responsive gateways."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from bosch_thermostat_client.connectors.nefit import NefitConnector
from bosch_thermostat_client.connectors.xmpp import (
    TIMEOUT_BACKOFF_ALIVE_WINDOW_SECONDS,
    TIMEOUT_BACKOFF_BASE_SECONDS,
    TIMEOUT_BACKOFF_MAX_SECONDS,
    TIMEOUT_BACKOFF_THRESHOLD,
)
from bosch_thermostat_client.exceptions import DeviceConnectionError, DeviceException

_PATCH_CLIENT = "bosch_thermostat_client.connectors.xmpp.BoschClientXMPP"
_OTHER_PATH = "/ecus/rrc/uiStatus"
_BAD_PATH = "/dhwCircuits/dhwA/programs"


def _make_connector():
    client = MagicMock()
    client.plugin = {}
    client.send_message = MagicMock()
    with patch(_PATCH_CLIENT, return_value=client):
        connector = NefitConnector(
            host="SERIAL",
            encryption=MagicMock(),
            access_key="ACCESSKEY",
        )
    connector._auth_success = True
    return connector, client


def _mark_other_path_healthy(connector, clock):
    """Simulate a healthy response from another endpoint on the gateway."""
    with patch(
        "bosch_thermostat_client.connectors.xmpp._monotonic",
        return_value=clock[0],
    ):
        connector._record_success(_OTHER_PATH)


@pytest.mark.asyncio
async def test_backoff_activates_after_threshold_while_gateway_responsive(caplog):
    """Repeated timeouts on one path back off without warning spam or seq bumps."""
    connector, client = _make_connector()
    clock = [100.0]

    with (
        patch("bosch_thermostat_client.connectors.xmpp.REQUEST_TIMEOUT", 0.005),
        patch(
            "bosch_thermostat_client.connectors.xmpp._monotonic",
            side_effect=lambda: clock[0],
        ),
        caplog.at_level(logging.WARNING),
    ):
        # First TIMEOUT_BACKOFF_THRESHOLD - 1 failures behave as normal timeouts.
        for _ in range(TIMEOUT_BACKOFF_THRESHOLD - 1):
            _mark_other_path_healthy(connector, clock)
            with pytest.raises(DeviceConnectionError):
                await connector.get(_BAD_PATH)
            clock[0] += 60.0

        # Threshold timeout triggers backoff and logs one warning.
        _mark_other_path_healthy(connector, clock)
        with pytest.raises(DeviceException) as exc_info:
            await connector.get(_BAD_PATH)
        assert not isinstance(exc_info.value, DeviceConnectionError)

        sends_at_threshold = client.send_message.call_count
        last_seq_at_threshold = connector._last_timeout_seq
        warnings_at_threshold = [
            r.message for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert sends_at_threshold == TIMEOUT_BACKOFF_THRESHOLD * 2
        assert len(warnings_at_threshold) == TIMEOUT_BACKOFF_THRESHOLD
        assert "backing off" in warnings_at_threshold[-1]

        # Subsequent polls inside backoff window do zero wire traffic and zero warnings.
        clock[0] += 60.0
        _mark_other_path_healthy(connector, clock)
        with pytest.raises(DeviceException) as skipped_exc:
            await connector.get(_BAD_PATH)
        assert not isinstance(skipped_exc.value, DeviceConnectionError)
        assert "skipped during timeout backoff" in str(skipped_exc.value)
        assert client.send_message.call_count == sends_at_threshold
        assert connector._last_timeout_seq == last_seq_at_threshold
        assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == len(
            warnings_at_threshold
        )


@pytest.mark.asyncio
async def test_backoff_doubles_and_caps_at_max_with_single_probe(caplog):
    """After backoff expires, a single probe runs and doubles delay up to cap."""
    connector, client = _make_connector()
    clock = [1000.0]

    with (
        patch("bosch_thermostat_client.connectors.xmpp.REQUEST_TIMEOUT", 0.005),
        patch(
            "bosch_thermostat_client.connectors.xmpp._monotonic",
            side_effect=lambda: clock[0],
        ),
        caplog.at_level(logging.WARNING),
    ):
        for _ in range(TIMEOUT_BACKOFF_THRESHOLD):
            _mark_other_path_healthy(connector, clock)
            with pytest.raises(DeviceException):
                await connector.get(_BAD_PATH)
            clock[0] += 10.0

        expected_delay = TIMEOUT_BACKOFF_BASE_SECONDS
        assert connector._path_backoff_until[_BAD_PATH] == pytest.approx(
            clock[0] - 10.0 + expected_delay
        )
        warnings_before_probes = len(
            [r for r in caplog.records if r.levelno == logging.WARNING]
        )

        # Advance past multiple backoff windows and verify exponential growth + cap.
        for step in range(1, 6):
            clock[0] = connector._path_backoff_until[_BAD_PATH] + 1.0
            _mark_other_path_healthy(connector, clock)
            sends_before = client.send_message.call_count
            with pytest.raises(DeviceException) as exc_info:
                await connector.get(_BAD_PATH)
            assert not isinstance(exc_info.value, DeviceConnectionError)
            # Single-attempt probe during backoff
            assert client.send_message.call_count == sends_before + 1
            expected_delay = min(
                TIMEOUT_BACKOFF_BASE_SECONDS * (2**step),
                TIMEOUT_BACKOFF_MAX_SECONDS,
            )
            assert connector._path_backoff_until[_BAD_PATH] == pytest.approx(
                clock[0] + expected_delay
            )

        warnings_after_probes = len(
            [r for r in caplog.records if r.levelno == logging.WARNING]
        )
        assert warnings_after_probes == warnings_before_probes


@pytest.mark.asyncio
async def test_backoff_clears_when_probe_succeeds():
    """A successful probe resets timeout counters and backoff state for that path."""
    connector, _ = _make_connector()
    clock = [500.0]

    with (
        patch("bosch_thermostat_client.connectors.xmpp.REQUEST_TIMEOUT", 0.005),
        patch(
            "bosch_thermostat_client.connectors.xmpp._monotonic",
            side_effect=lambda: clock[0],
        ),
    ):
        for _ in range(TIMEOUT_BACKOFF_THRESHOLD):
            _mark_other_path_healthy(connector, clock)
            with pytest.raises(DeviceException):
                await connector.get(_BAD_PATH)
            clock[0] += 10.0

        assert _BAD_PATH in connector._path_backoff_until

        # Move past backoff window and make _request succeed on the probe.
        clock[0] = connector._path_backoff_until[_BAD_PATH] + 1.0
        _mark_other_path_healthy(connector, clock)

        async def _ok(*_, **__):
            return {"id": _BAD_PATH, "value": "A"}

        with patch.object(connector, "_request", side_effect=_ok):
            result = await connector.get(_BAD_PATH)

        assert result == {"id": _BAD_PATH, "value": "A"}
        assert _BAD_PATH not in connector._path_timeouts
        assert _BAD_PATH not in connector._path_backoff_until


@pytest.mark.asyncio
async def test_gateway_offline_never_masked_by_backoff():
    """If no other path succeeded recently, DeviceConnectionError propagates."""
    connector, client = _make_connector()
    clock = [100.0]

    with (
        patch("bosch_thermostat_client.connectors.xmpp.REQUEST_TIMEOUT", 0.005),
        patch(
            "bosch_thermostat_client.connectors.xmpp._monotonic",
            side_effect=lambda: clock[0],
        ),
    ):
        # Put _BAD_PATH into backoff while gateway is responsive.
        for _ in range(TIMEOUT_BACKOFF_THRESHOLD):
            _mark_other_path_healthy(connector, clock)
            with pytest.raises(DeviceException):
                await connector.get(_BAD_PATH)
            clock[0] += 10.0

        assert _BAD_PATH in connector._path_backoff_until

        # Now advance past the alive window without any healthy responses:
        # backoff must NOT skip the request, and DeviceConnectionError must propagate.
        clock[0] += TIMEOUT_BACKOFF_ALIVE_WINDOW_SECONDS + 5.0
        sends_before = client.send_message.call_count
        with pytest.raises(DeviceConnectionError):
            await connector.get(_BAD_PATH)
        assert client.send_message.call_count == sends_before + 2


@pytest.mark.asyncio
async def test_session_end_clears_backoff_state():
    """Dropping the XMPP session resets per-path backoff and responsiveness state."""
    connector, _ = _make_connector()
    connector._last_success_time = 123.0
    connector._last_success_path = _OTHER_PATH
    connector._path_timeouts[_BAD_PATH] = 3
    connector._path_backoff_until[_BAD_PATH] = 999.0

    await connector.session_end()

    assert connector._last_success_time == 0.0
    assert connector._last_success_path is None
    assert connector._path_timeouts == {}
    assert connector._path_backoff_until == {}
