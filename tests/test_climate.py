"""Regression tests for climate modes held by the vehicle."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from homeassistant.components.climate import ClimateEntityFeature, HVACAction, HVACMode
from lucidmotors import HvacPower, KeepClimateStatus, Vehicle

from custom_components.lucidmotors.climate import CLIMATE_DESCRIPTION, LucidClimate


class TestClimateHolds(IsolatedAsyncioTestCase):
    """Exercise the climate entity with a simulated vehicle."""

    def setUp(self) -> None:
        """Use a real vehicle message and mock only the coordinator and I/O."""
        self.vehicle = Vehicle()
        self.hvac = self.vehicle.state.hvac
        self.hvac.front_left_set_temperature = 22
        coordinator = Mock()
        coordinator.get_vehicle.return_value = self.vehicle
        coordinator.expect_update = AsyncMock()
        self.set_temperature = AsyncMock()
        coordinator.api.set_cabin_temperature = self.set_temperature
        self.entity = LucidClimate(coordinator, self.vehicle, CLIMATE_DESCRIPTION)
        self.entity.async_write_ha_state = Mock()

    async def test_hold_blocks_preconditioning_but_allows_off(self) -> None:
        """Turning on an already held cabin must leave the hold intact."""
        inactive = KeepClimateStatus.KEEP_CLIMATE_STATUS_INACTIVE
        for power, status in (
            (HvacPower.HVAC_KEEP_TEMP, inactive),
            (HvacPower.HVAC_HEATSTROKE_PREVENTION, inactive),
            (HvacPower.HVAC_RESIDUAL_HEATING, inactive),
            (HvacPower.HVAC_ON, KeepClimateStatus.KEEP_CLIMATE_STATUS_ENABLED),
            (HvacPower.HVAC_ON, KeepClimateStatus.KEEP_CLIMATE_STATUS_PET_MODE_ON),
            (HvacPower.HVAC_PRECONDITION, KeepClimateStatus.KEEP_CLIMATE_STATUS_ENABLED),
        ):
            with self.subTest(power=power, status=status):
                self.set_temperature.reset_mock()
                self.hvac.power = power
                self.hvac.keep_climate_status = status
                self.entity._handle_coordinator_update()
                self.assertEqual(self.entity.hvac_mode, HVACMode.HEAT_COOL)
                self.assertFalse(
                    self.entity.supported_features
                    & ClimateEntityFeature.TARGET_TEMPERATURE
                )
                await self.entity.async_turn_on()
                await self.entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
                await self.entity.async_set_temperature(temperature=21)
                self.set_temperature.assert_not_awaited()

                await self.entity.async_turn_off()
                self.set_temperature.assert_awaited_once_with(self.vehicle, None)

    def test_residual_heat_never_cools(self) -> None:
        """Residual heat can only warm the cabin, even at or above target."""
        self.hvac.power = HvacPower.HVAC_RESIDUAL_HEATING
        for current in (20, 22, 24):
            with self.subTest(current=current):
                self.vehicle.state.cabin.interior_temp = current
                self.entity._handle_coordinator_update()
                self.assertEqual(self.entity.hvac_action, HVACAction.HEATING)

    async def test_turn_on_from_off(self) -> None:
        """An off entity also has no target feature but can start preconditioning."""
        self.hvac.power = HvacPower.HVAC_OFF
        self.entity._handle_coordinator_update()
        await self.entity.async_turn_on()
        self.set_temperature.assert_awaited_once_with(self.vehicle, 22)

    async def test_pet_mode_ends(self) -> None:
        """Ending a hold restores normal cooling and target control."""
        self.hvac.power = HvacPower.HVAC_ON
        self.hvac.keep_climate_status = KeepClimateStatus.KEEP_CLIMATE_STATUS_PET_MODE_ON
        self.vehicle.state.cabin.interior_temp = 24
        self.entity._handle_coordinator_update()
        self.assertEqual(self.entity.hvac_action, HVACAction.COOLING)

        self.hvac.keep_climate_status = KeepClimateStatus.KEEP_CLIMATE_STATUS_INACTIVE
        self.entity._handle_coordinator_update()
        self.assertTrue(
            self.entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
        )
        await self.entity.async_set_temperature(temperature=21)
        self.set_temperature.assert_awaited_once_with(self.vehicle, 21)
