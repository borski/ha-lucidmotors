"""Regression tests for efficiency and battery power calculations."""

from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

from lucidmotors import ChargeState, GearPosition, PowerState, Vehicle

from custom_components.lucidmotors import sensor


class TestBatterySensors(TestCase):
    """Drive real sensor updates with vehicle snapshots and a controlled clock."""

    def setUp(self) -> None:
        """Start unplugged and awake."""
        self.vehicle = Vehicle()
        self.state = self.vehicle.state
        self.state.power = PowerState.POWER_STATE_DRIVE
        self.state.gear_position = GearPosition.GEAR_DRIVE
        self.state.charging.charge_state = ChargeState.CHARGE_STATE_NOT_CONNECTED
        coordinator = Mock()
        coordinator.get_vehicle.return_value = self.vehicle
        description = sensor.LucidSensorEntityDescription(key="test")
        self.driving = sensor.LucidDrivingEfficiencySinceChargeSensor(
            coordinator, self.vehicle, description
        )
        self.overall = sensor.LucidEfficiencySinceChargeSensor(
            coordinator, self.vehicle, description
        )
        self.efficiency = sensor.LucidEfficiencySensor(
            coordinator, self.vehicle, description
        )
        self.power = sensor.LucidPowerSensor(coordinator, self.vehicle, description)
        self.sensors = (self.driving, self.overall, self.efficiency, self.power)
        for entity in self.sensors:
            entity.async_write_ha_state = Mock()
        self.clock = self.enterContext(patch.object(sensor.dt_util, "utcnow"))
        self.clock.return_value = datetime(2026, 1, 1, tzinfo=UTC)

    def sample(self, km, kwh, seconds=60):
        """Deliver a new vehicle snapshot to all four sensors."""
        self.clock.return_value += timedelta(seconds=seconds)
        self.state.last_updated_ms = int(self.clock.return_value.timestamp() * 1000)
        self.state.chassis.odometer_km = km
        self.state.battery.kwhr = kwh
        for entity in self.sensors:
            entity._handle_coordinator_update()

    def test_missed_charge(self):
        """A confirmed energy rise starts a fresh driving interval."""
        self.sample(100, 40)
        self.sample(102, 39)
        self.sample(105, 90)
        self.sample(106, 89)
        self.assertEqual(self.driving.extra_restore_state_data.driving_kwh, 0)
        self.assertIsNone(self.driving.native_value)
        self.sample(108, 88)
        self.assertAlmostEqual(self.driving.native_value, 1.243, places=3)

    def test_missed_charge_below_baseline(self):
        """A charge that stops short of the old baseline still starts over."""
        self.sample(100, 80)
        self.sample(260, 40)
        self.sample(262, 60)
        self.sample(263, 59.5)
        for entity in (self.driving, self.overall):
            self.assertAlmostEqual(entity.extra_restore_state_data.kwhr, 59.5)
            self.assertIsNone(entity.native_value)
        self.sample(265, 58.5)
        for entity in (self.driving, self.overall):
            self.assertAlmostEqual(entity.native_value, 1.243, places=3)

    def test_car_moved_before_unplug_poll(self):
        """The first reading after unplugging excludes the last charging interval."""
        self.state.charging.charge_state = ChargeState.CHARGE_STATE_CHARGING
        self.sample(100, 40)
        self.sample(100, 43)
        self.assertAlmostEqual(self.power.native_value, -180)
        self.state.charging.charge_state = ChargeState.CHARGE_STATE_NOT_CONNECTED
        self.sample(101, 44, 10)
        self.assertEqual(self.driving.extra_restore_state_data.driving_kwh, 0)
        self.assertIsNone(self.power.native_value)
        self.sample(103, 43)
        self.assertAlmostEqual(self.power.native_value, 60)
        self.assertAlmostEqual(self.driving.native_value, 1.243, places=3)

    def test_mid_pack_readings(self):
        """Ordinary readings on either side of 65.535 kWh remain usable."""
        self.sample(100, 65.54)
        self.sample(102, 65.53)
        for entity in self.sensors:
            self.assertIsNotNone(entity.native_value)
        self.assertAlmostEqual(self.power.native_value, 0.6, places=2)

    def test_ambiguous_energy(self):
        """Accept 65.535 kWh only when other battery readings corroborate it."""
        self.state.battery.capacity_kwhr = 120
        self.state.battery.charge_percent = 10
        with self.assertNoLogs(sensor._LOGGER, level="WARNING"):
            self.sample(100, 65.535)
            self.sample(100, 255)
        self.assertIsNone(self.driving.extra_restore_state_data.kwhr)
        self.state.battery.charge_percent = 55
        self.sample(100, 65.535)
        self.assertAlmostEqual(self.driving.extra_restore_state_data.kwhr, 65.535, 4)

    def test_frozen_snapshot(self):
        """Brief repeats are normal, but a frozen snapshot cannot keep reporting kW."""
        self.sample(100, 80)
        self.sample(102, 79)
        self.clock.return_value += timedelta(seconds=7)
        self.power._handle_coordinator_update()
        self.assertAlmostEqual(self.power.native_value, 60)
        self.clock.return_value += timedelta(minutes=2)
        self.power._handle_coordinator_update()
        self.assertIsNone(self.power.native_value)
        self.sample(104, 78)
        self.assertIsNone(self.power.native_value)
        self.sample(106, 77)
        self.assertAlmostEqual(self.power.native_value, 60)

    def test_park_and_sleep(self):
        """Clear driving power on park, allow parked charging, and clear on sleep."""
        self.sample(100, 80)
        self.sample(102, 79)
        self.state.gear_position = GearPosition.GEAR_PARK
        self.sample(102, 79, 7)
        self.assertIsNone(self.power.native_value)
        self.state.power = PowerState.POWER_STATE_SLEEP_CHARGE
        self.state.charging.charge_state = ChargeState.CHARGE_STATE_CHARGING
        self.sample(102, 79)
        self.sample(102, 80)
        self.assertAlmostEqual(self.power.native_value, -60)
        self.state.power = PowerState.POWER_STATE_SLEEP
        self.power._handle_coordinator_update()
        self.assertIsNone(self.power.native_value)

    def test_incomplete_interval_expires(self):
        """An invalid reading or a slow car clock cannot prolong the last estimate."""
        self.sample(100, 80)
        self.sample(102, 79)
        self.sample(103, 78.5, 30)
        self.assertAlmostEqual(self.power.native_value, 60)
        self.clock.return_value += timedelta(seconds=90)
        self.power._handle_coordinator_update()
        self.assertIsNone(self.power.native_value)
        self.sample(104, 78)
        self.sample(106, 77)
        self.assertAlmostEqual(self.power.native_value, 60)
        self.sample(106, 255, 120)
        self.assertIsNone(self.power.native_value)
