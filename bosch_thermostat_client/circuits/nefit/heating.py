import logging
from .base import NefitCircuit
from ..circuit import put_rejected
from bosch_thermostat_client.const import RESULT, VALUE, URI, ON, WRITE
from bosch_thermostat_client.const.nefit import MANUAL_OVERRIDE, MANUAL_STATUS
from bosch_thermostat_client.exceptions import DeviceException

_LOGGER = logging.getLogger(__name__)


class NefitHeatingCircuit(NefitCircuit):
    async def set_temperature(self, temperature):
        """Set temperature of Circuit.

        In manual mode the manual setpoint is written. In clock (auto) mode
        the temperature is set as an override until the next switch point.
        """
        # Where to write depends on the mode the thermostat is really in:
        # writing the manual setpoint while it runs its program has no effect.
        await self._refresh_operation_mode()
        if self._op_mode.is_off:
            _LOGGER.warning("Can't set temperature of %s: circuit is off", self.name)
            return False
        if not self.min_temp <= temperature <= self.max_temp:
            _LOGGER.warning(
                "Can't set temperature of %s to %s: out of range %s-%s",
                self.name,
                temperature,
                self.min_temp,
                self.max_temp,
            )
            return False
        # No "already set" shortcut: like the mode, the cached setpoint can be
        # stale, and writing the same value again is harmless.
        manual_override = None
        if self._op_mode.is_auto:
            target_uri = self._data[MANUAL_OVERRIDE][URI]
            manual_override = self._data[MANUAL_STATUS][URI]
        else:
            temp_setpoint = self._op_mode.temp_setpoint(setpoint_type=WRITE)
            target_uri = self._data[temp_setpoint][URI] if temp_setpoint else None
        if not target_uri:
            _LOGGER.warning(
                "Can't set temperature of %s in mode %s",
                self.name,
                self._op_mode.current_mode,
            )
            return False
        result = await self._connector.put(target_uri, temperature)
        _LOGGER.debug("Set temperature for %s with result %s", self.name, result)
        if put_rejected(result):
            _LOGGER.warning(
                "Gateway did not confirm temperature %s for %s", temperature, self.name
            )
            return False
        if manual_override:
            result = await self._connector.put(manual_override, ON)
            if put_rejected(result):
                # The override temperature is stored on the thermostat, but
                # the override is not active, so it still follows its program.
                _LOGGER.warning(
                    "Gateway accepted override temperature %s for %s but did not "
                    "confirm switching the override on; the program setpoint "
                    "stays in effect",
                    temperature,
                    self.name,
                )
                return False
        if self._temp_setpoint:
            self._data[self._temp_setpoint][RESULT][VALUE] = temperature
        return True

    @property
    def support_target_temp(self):
        return True

    async def update_temp_after_ha_mode(self, old_setpoint, new_mode, old_mode):
        """Helper to fetch new temp. attribute if operation mode was changed."""
        different_mode = new_mode != old_mode
        try:
            # Manual and clock mode read the same setpoint
            # (temperatureRoomSetpoint), but its value changes with the mode:
            # the manual setpoint in manual, the program's one in clock mode.
            if different_mode and self._temp_setpoint:
                result = await self._connector.get(self._data[self._temp_setpoint][URI])
                self.process_results(result, self._temp_setpoint)
        except DeviceException as err:
            _LOGGER.debug(f"Can't update data for mode {new_mode}. Error: {err}")
            pass
        if different_mode:
            return 1
        return 0
