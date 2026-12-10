"""Mode and temperature changes on a NEFIT heating circuit (CT100).

The cached operation mode is only as fresh as the last successful poll. These
tests cover a cache that disagrees with the thermostat (a failed poll, or a
change made from the manufacturer's app) and writes the gateway rejects.
"""

import json
from pathlib import Path

import pytest

from bosch_thermostat_client.circuits.nefit import NefitHeatingCircuit
from bosch_thermostat_client.const import HC
from bosch_thermostat_client.exceptions import DeviceException

DB = json.loads(
    (
        Path(__file__).parent.parent
        / "bosch_thermostat_client/db/nefit/022200.json"
    ).read_text()
)
HC1 = "/heatingCircuits/hc1"
USERMODE = f"{HC1}/usermode"
MANUAL_SETPOINT = f"{HC1}/temperatureRoomManual"
OVERRIDE_TEMP = f"{HC1}/manualTempOverride/temperature"
OVERRIDE_STATUS = f"{HC1}/manualTempOverride/status"
SETPOINT = f"{HC1}/temperatureRoomSetpoint"
PROGRAM_SETPOINT = 22.0


class FakeNefit:
    """Answers like the CT100 gateway does."""

    device_type = "NEFIT"

    def __init__(self, usermode="clock"):
        self.values = {
            USERMODE: usermode,
            MANUAL_SETPOINT: 22.0,
            SETPOINT: PROGRAM_SETPOINT,
            OVERRIDE_TEMP: 23.0,
            OVERRIDE_STATUS: "off",
            f"{HC1}/roomtemperature": "21.50",
            f"{HC1}/control": "room",
        }
        self.puts = []
        self.reject = set()

    async def get(self, path):
        if path not in self.values:
            raise DeviceException(f"HTTP/1.0 404 Not Found for {path}")
        value = self.values[path]
        result = {"id": path, "value": value}
        if isinstance(value, float):
            result.update(minValue=5.0, maxValue=30.0)
        return result

    async def put(self, path, value):
        self.puts.append((path, value))
        if path in self.reject:
            return None
        self.values[path] = value
        # The setpoint the thermostat reports follows the mode.
        if self.values[USERMODE] == "manual":
            self.values[SETPOINT] = self.values[MANUAL_SETPOINT]
        elif path == USERMODE:
            self.values[SETPOINT] = PROGRAM_SETPOINT
        return True


async def make_circuit(connector):
    circuit = NefitHeatingCircuit(connector, HC1, DB, HC, None, None)
    await circuit.update()
    return circuit


@pytest.mark.asyncio
async def test_stale_mode_does_not_skip_the_write():
    """The cache says manual, the thermostat is back in clock: still send it."""
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)
    connector.values[USERMODE] = "clock"  # changed from the app

    assert await circuit.set_ha_mode("heat") == 1
    assert connector.puts == [(USERMODE, "manual")]
    assert circuit.ha_mode == "heat"


@pytest.mark.asyncio
async def test_mode_already_set_is_not_written_again():
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)

    assert await circuit.set_ha_mode("heat") == 0
    assert connector.puts == []
    assert circuit.ha_mode == "heat"


@pytest.mark.asyncio
async def test_rejected_mode_is_not_reported_as_set():
    connector = FakeNefit(usermode="clock")
    circuit = await make_circuit(connector)
    connector.reject.add(USERMODE)

    assert await circuit.set_ha_mode("heat") == 0
    assert circuit.ha_mode == "auto"


@pytest.mark.asyncio
async def test_temperature_uses_the_real_mode():
    """The cache says manual, the thermostat runs its program: override it."""
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)
    connector.values[USERMODE] = "clock"

    assert await circuit.set_temperature(17.0) is True
    assert connector.puts == [(OVERRIDE_TEMP, 17.0), (OVERRIDE_STATUS, "on")]


@pytest.mark.asyncio
async def test_temperature_in_manual_mode():
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)

    assert await circuit.set_temperature(21.5) is True
    assert connector.puts == [(MANUAL_SETPOINT, 21.5)]


@pytest.mark.asyncio
async def test_same_temperature_is_written_again():
    """The cached setpoint can be stale too, so equal values are not skipped."""
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)

    assert await circuit.set_temperature(22.0) is True
    assert connector.puts == [(MANUAL_SETPOINT, 22.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("temperature", [5.0, 30.0])
async def test_range_limits_are_allowed(temperature):
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)

    assert await circuit.set_temperature(temperature) is True


@pytest.mark.asyncio
async def test_out_of_range_is_not_sent(caplog):
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)

    assert await circuit.set_temperature(31.0) is False
    assert connector.puts == []
    assert "out of range" in caplog.text


@pytest.mark.asyncio
async def test_rejected_override_status_fails(caplog):
    connector = FakeNefit(usermode="clock")
    circuit = await make_circuit(connector)
    connector.reject.add(OVERRIDE_STATUS)

    assert await circuit.set_temperature(17.0) is False
    assert connector.puts == [(OVERRIDE_TEMP, 17.0), (OVERRIDE_STATUS, "on")]
    assert "did not confirm switching the override on" in caplog.text


@pytest.mark.asyncio
async def test_rejected_temperature_does_not_enable_override():
    connector = FakeNefit(usermode="clock")
    circuit = await make_circuit(connector)
    connector.reject.add(OVERRIDE_TEMP)

    assert await circuit.set_temperature(17.0) is False
    assert connector.puts == [(OVERRIDE_TEMP, 17.0)]


@pytest.mark.asyncio
async def test_setpoint_is_read_again_after_a_mode_change():
    """Both modes read temperatureRoomSetpoint, but its value depends on the mode."""
    connector = FakeNefit(usermode="manual")
    circuit = await make_circuit(connector)
    await circuit.set_temperature(21.5)
    assert circuit.target_temperature == 21.5

    assert await circuit.set_ha_mode("auto") == 1
    assert circuit.target_temperature == PROGRAM_SETPOINT

    assert await circuit.set_ha_mode("heat") == 1
    assert circuit.target_temperature == 21.5
