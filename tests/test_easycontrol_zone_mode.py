"""Mode changes on an EasyControl zone.

Circuit.set_operation_mode() is shared by every device type, so it is also
covered here with an EasyControl zone, including one whose userMode reports
used: "false" (its mode always reads as manual).
"""

import json
from pathlib import Path

import pytest

from bosch_thermostat_client.circuits.easycontrol.zone import EasyZoneCircuit
from bosch_thermostat_client.const import ZN
from bosch_thermostat_client.exceptions import DeviceException

DB = json.loads(
    (
        Path(__file__).parent.parent
        / "bosch_thermostat_client/db/easycontrol/050400.json"
    ).read_text()
)
ZONE = "/zones/zn1"
USERMODE = f"{ZONE}/userMode"


class FakeZoneProgram:
    preset_names = []

    async def update(self):
        pass


class FakeEasyControl:
    device_type = "EASYCONTROL"

    def __init__(self, usermode="clock", used=None):
        self.usermode = {"id": USERMODE, "value": usermode}
        if used is not None:
            self.usermode["used"] = used
        self.puts = []
        self.reject = set()
        self.put_result = True

    async def get(self, path):
        if path == USERMODE:
            return dict(self.usermode)
        raise DeviceException(f"HTTP/1.0 404 Not Found for {path}")

    async def put(self, path, value):
        self.puts.append((path, value))
        if path in self.reject:
            return None
        if path == USERMODE:
            self.usermode["value"] = value
        return self.put_result


async def make_zone(connector):
    zone = EasyZoneCircuit(
        connector, ZONE, DB, ZN, None, zone_program=FakeZoneProgram()
    )
    await zone.update()
    return zone


@pytest.mark.asyncio
async def test_zone_mode_change():
    connector = FakeEasyControl(usermode="clock")
    zone = await make_zone(connector)

    assert await zone.set_ha_mode("heat") == 1
    assert connector.puts == [(USERMODE, "manual")]
    assert zone.ha_mode == "heat"


@pytest.mark.asyncio
async def test_zone_stale_mode_does_not_skip_the_write():
    connector = FakeEasyControl(usermode="manual")
    zone = await make_zone(connector)
    connector.usermode["value"] = "clock"  # changed from the app

    assert await zone.set_ha_mode("heat") == 1
    assert connector.puts == [(USERMODE, "manual")]


@pytest.mark.asyncio
async def test_zone_rejected_mode_is_not_reported_as_set():
    connector = FakeEasyControl(usermode="clock")
    zone = await make_zone(connector)
    connector.reject.add(USERMODE)

    assert await zone.set_ha_mode("heat") == 0
    assert zone.ha_mode == "auto"


@pytest.mark.asyncio
async def test_unused_usermode_reads_as_manual_and_is_not_written():
    """With used: "false" the zone is always manual: nothing to switch."""
    connector = FakeEasyControl(usermode="clock", used="false")
    zone = await make_zone(connector)
    assert zone.ha_mode == "heat"

    assert await zone.set_ha_mode("heat") == 0
    assert connector.puts == []
    assert zone.ha_mode == "heat"


@pytest.mark.asyncio
async def test_empty_put_response_counts_as_confirmed():
    """The HTTP connector returns the body: "" for a 200 without content."""
    connector = FakeEasyControl(usermode="clock")
    zone = await make_zone(connector)
    connector.put_result = ""

    assert await zone.set_ha_mode("heat") == 1
    assert zone.ha_mode == "heat"
