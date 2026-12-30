"""ClimatePanel integration.

Provides dynamic climate configuration and Recorder history to the ESPHome
thermostat display over the encrypted Native API response mechanism.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import get_significant_states
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

DOMAIN = "climatepanel"
_LOGGER = logging.getLogger(__name__)

SERVICE_GET_CLIMATE_HISTORY = "get_climate_history"
SERVICE_GET_DISPLAY_DATA = "get_display_data"
POINT_COUNT = 288

HISTORY_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required("entity_id"): vol.All(str, vol.Length(min=1)),
        vol.Optional("period_hours", default=24): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=24)
        ),
    }
)

DISPLAY_SERVICE_SCHEMA = vol.Schema({})


def _number(value: Any) -> float | None:
    """Convert a state or Recorder attribute to a finite float."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _temperature_celsius(value: Any, unit: Any) -> float | None:
    """Convert a temperature value to Celsius for the fixed display units."""
    temperature = _number(value)
    if temperature is None:
        return None
    try:
        source_unit = unit or UnitOfTemperature.CELSIUS
        return TemperatureConverter.convert(
            temperature, source_unit, UnitOfTemperature.CELSIUS
        )
    except (HomeAssistantError, ValueError):
        return None


def _state_attributes(state: Any) -> dict[str, Any]:
    """Return state attributes as a plain dictionary."""
    attributes = getattr(state, "attributes", None)
    return dict(attributes) if attributes is not None else {}


def _entry_settings(entry: ConfigEntry) -> dict[str, Any]:
    """Return the latest editable settings, falling back to initial setup data."""
    return dict(entry.options or entry.data)


async def _daily_energy_totals(
    hass: HomeAssistant, entity_id: str | None
) -> tuple[float | None, float | None]:
    """Read today's and yesterday's kWh from Recorder history.

    Supports both a daily-resetting energy sensor and a monotonically
    increasing lifetime energy counter.
    """
    if not entity_id:
        return None, None

    state = hass.states.get(entity_id)
    if state is None:
        return None, None
    attrs = _state_attributes(state)
    unit = str(attrs.get("unit_of_measurement", "")).lower()
    if unit not in {"kwh", "kw·h", "kilowatt-hour", "kilowatt hours"}:
        return None, None

    now = dt_util.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    query = partial(
        get_significant_states,
        hass,
        yesterday_start,
        now,
        entity_ids=[entity_id],
        include_start_time_state=True,
        significant_changes_only=False,
        minimal_response=False,
        no_attributes=False,
        compressed_state_format=False,
    )
    recorder = get_instance(hass)
    states_by_entity = await recorder.async_add_executor_job(query)
    history = list(states_by_entity.get(entity_id, []))
    history.sort(key=lambda item: item.last_updated)

    def value_at(moment: datetime) -> float | None:
        selected = None
        for item in history:
            if item.last_updated <= moment:
                selected = _number(item.state)
            else:
                break
        return selected

    current_value = _number(state.state)
    yesterday_end = value_at(today_start - timedelta(seconds=1))
    yesterday_start_value = value_at(yesterday_start)
    today_start_value = value_at(today_start)

    state_class = str(attrs.get("state_class", "")).lower()
    if state_class == "total_increasing" or state_class == "total":
        today = (
            max(0.0, current_value - today_start_value)
            if current_value is not None and today_start_value is not None
            else None
        )
        yesterday = (
            max(0.0, yesterday_end - yesterday_start_value)
            if yesterday_end is not None and yesterday_start_value is not None
            else None
        )
    else:
        # Daily-resetting energy sensors report the daily total directly.
        today = current_value
        yesterday = yesterday_end

    return today, yesterday


def _climate_payload(hass: HomeAssistant, room: dict[str, Any]) -> dict[str, Any]:
    """Build the current display payload for one configured room."""
    entity_id = str(room["climate_entity"])
    climate_state = hass.states.get(entity_id)
    attributes = _state_attributes(climate_state)

    humidity_value = None
    humidity_entity = room.get("humidity_entity")
    if humidity_entity:
        humidity_state = hass.states.get(str(humidity_entity))
        if humidity_state is not None:
            humidity_value = _number(humidity_state.state)

    supported_modes = attributes.get("hvac_modes", [])
    if not isinstance(supported_modes, (list, tuple)):
        supported_modes = []

    return {
        "entity_id": entity_id,
        "entity_available": climate_state is not None and climate_state.state not in {"unknown", "unavailable"},
        "name": attributes.get("friendly_name") or entity_id.split(".", 1)[-1],
        "page_title": str(room.get("page_title") or "").strip(),
        "icon": str(room.get("icon") or "home"),
        "current_temperature": _number(attributes.get("current_temperature")),
        "target_temperature": _number(attributes.get("temperature")),
        "target_temp_low": _number(attributes.get("target_temp_low")),
        "target_temp_high": _number(attributes.get("target_temp_high")),
        "humidity": humidity_value,
        "supported_modes": [str(mode) for mode in supported_modes],
        "hvac_mode": str(climate_state.state) if climate_state is not None else "",
        "hvac_action": str(attributes.get("hvac_action", "")),
    }


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the ClimatePanel services for one config entry."""
    _LOGGER.info("Setting up ClimatePanel")

    async def async_get_display_data(_call: ServiceCall) -> dict[str, Any]:
        """Return the current configured rooms and live entity states."""
        settings = _entry_settings(entry)
        room_count = int(settings.get("room_count", 3))
        configured_rooms = settings.get("rooms", [])

        if room_count < 2 or room_count > 4 or len(configured_rooms) < room_count:
            raise HomeAssistantError(
                "ClimatePanel room configuration is incomplete"
            )

        rooms: list[dict[str, Any]] = []
        for room in configured_rooms[:room_count]:
            climate_entity = room.get("climate_entity")
            if not climate_entity:
                raise HomeAssistantError(
                    "Every enabled room must have a climate entity selected"
                )
            rooms.append(_climate_payload(hass, room))

        outside_temperature = None
        outside_entity = settings.get("outside_temperature_entity")
        if outside_entity:
            outside_state = hass.states.get(str(outside_entity))
            if outside_state is not None:
                outside_attributes = _state_attributes(outside_state)
                if str(outside_entity).startswith("weather."):
                    # Weather entities expose current outdoor temperature as
                    # an attribute; the entity state itself is a condition.
                    outside_temperature = _temperature_celsius(
                        outside_attributes.get("temperature"),
                        outside_attributes.get("temperature_unit")
                        or hass.config.units.temperature_unit,
                    )
                else:
                    # Backwards compatibility for existing sensor.* selections.
                    outside_temperature = _temperature_celsius(
                        outside_state.state,
                        outside_attributes.get("unit_of_measurement")
                        or hass.config.units.temperature_unit,
                    )

        master = rooms[0]
        sync_status = "in_sync"
        for room in rooms[1:]:
            if not room["entity_available"] or not master["entity_available"]:
                if sync_status != "out_of_sync":
                    sync_status = "unknown"
                continue
            if room["hvac_mode"] != master["hvac_mode"]:
                sync_status = "out_of_sync"
                break
            room_low, room_high = room["target_temp_low"], room["target_temp_high"]
            master_low, master_high = master["target_temp_low"], master["target_temp_high"]
            if any(value is not None for value in (room_low, room_high, master_low, master_high)):
                values_match = (
                    room_low is not None and master_low is not None
                    and room_high is not None and master_high is not None
                    and abs(room_low - master_low) <= 0.1
                    and abs(room_high - master_high) <= 0.1
                )
            else:
                room_target, master_target = room["target_temperature"], master["target_temperature"]
                if room_target is None or master_target is None:
                    if sync_status != "out_of_sync":
                        sync_status = "unknown"
                    continue
                values_match = abs(room_target - master_target) <= 0.1
            if not values_match:
                sync_status = "out_of_sync"
                break

        power_w = None
        power_entity = settings.get("power_entity")
        if power_entity:
            power_state = hass.states.get(str(power_entity))
            if power_state is not None:
                power_w = _number(power_state.state)
                unit = str(_state_attributes(power_state).get("unit_of_measurement", "")).lower()
                if power_w is not None and unit in {"kw", "kilowatt", "kilowatts"}:
                    power_w *= 1000.0
                elif unit not in {"w", "watt", "watts", "kw", "kilowatt", "kilowatts"}:
                    power_w = None

        energy_today_kwh, energy_yesterday_kwh = await _daily_energy_totals(
            hass, settings.get("energy_entity")
        )

        return {
            "room_count": room_count,
            "rooms": rooms,
            "outside_temperature": outside_temperature,
            "power_w": power_w,
            "energy_today_kwh": energy_today_kwh,
            "energy_yesterday_kwh": energy_yesterday_kwh,
            "power_page_title": str(settings.get("power_page_title") or "House power").strip(),
            "power_pill_icon": str(settings.get("power_pill_icon") or "bolt"),
            "master_sync_status": sync_status,
        }

    async def async_get_climate_history(call: ServiceCall) -> dict[str, Any]:
        """Return evenly sampled climate history from Recorder."""
        entity_id = call.data["entity_id"]
        _LOGGER.debug("History request received for %s", entity_id)
        if not entity_id.startswith("climate."):
            raise HomeAssistantError("entity_id must refer to a climate entity")

        period_hours = int(call.data.get("period_hours", 24))
        if period_hours < 1 or period_hours > 24:
            raise HomeAssistantError("period_hours must be between 1 and 24")

        end_time = dt_util.utcnow()
        start_time = end_time - timedelta(hours=period_hours)

        # Recorder queries must use Recorder's dedicated database executor.
        query = partial(
            get_significant_states,
            hass,
            start_time,
            end_time,
            entity_ids=[entity_id],
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=False,
            compressed_state_format=False,
        )
        recorder = get_instance(hass)
        states_by_entity = await recorder.async_add_executor_job(query)
        states = list(states_by_entity.get(entity_id, []))
        states.sort(key=lambda item: item.last_updated)

        interval_seconds = period_hours * 3600.0 / POINT_COUNT
        temperatures: list[float] = []
        targets: list[float] = []
        activities: list[int] = []
        valid_count = 0
        state_index = 0
        current_state = None

        for point in range(POINT_COUNT):
            sample_time = start_time + timedelta(seconds=interval_seconds * point)
            while (
                state_index < len(states)
                and states[state_index].last_updated <= sample_time
            ):
                current_state = states[state_index]
                state_index += 1

            if current_state is None:
                temperatures.append(-100.0)
                targets.append(-100.0)
                activities.append(0)
                continue

            attributes = _state_attributes(current_state)
            room_temperature = _number(attributes.get("current_temperature"))

            target_temperature = _number(attributes.get("temperature"))
            if target_temperature is None:
                low = _number(attributes.get("target_temp_low"))
                high = _number(attributes.get("target_temp_high"))
                if low is not None and high is not None:
                    target_temperature = (low + high) / 2.0

            if room_temperature is None:
                temperatures.append(-100.0)
            else:
                temperatures.append(room_temperature)
                valid_count += 1

            targets.append(
                target_temperature if target_temperature is not None else -100.0
            )

            hvac_action = str(attributes.get("hvac_action", "")).lower()
            climate_state = str(getattr(current_state, "state", "")).lower()
            if climate_state == "off":
                activity = 0
            elif hvac_action == "heating":
                activity = 1
            elif hvac_action == "cooling":
                activity = 2
            elif hvac_action in ("fan", "drying"):
                activity = 3
            else:
                activity = 0
            activities.append(activity)

        if valid_count:
            status_text = (
                f"Home Assistant Recorder | last {period_hours}h | "
                f"{valid_count}/{POINT_COUNT} temperature points"
            )
        else:
            status_text = "No recorded temperature history found for this climate"

        return {
            "temperatures": temperatures,
            "targets": targets,
            "activities": activities,
            "period_hours": period_hours,
            "valid_count": valid_count,
            "status_text": status_text,
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DISPLAY_DATA,
        async_get_display_data,
        schema=DISPLAY_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CLIMATE_HISTORY,
        async_get_climate_history,
        schema=HISTORY_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    _LOGGER.info(
        "Registered actions %s.%s and %s.%s",
        DOMAIN,
        SERVICE_GET_DISPLAY_DATA,
        DOMAIN,
        SERVICE_GET_CLIMATE_HISTORY,
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the integration services."""
    hass.services.async_remove(DOMAIN, SERVICE_GET_DISPLAY_DATA)
    hass.services.async_remove(DOMAIN, SERVICE_GET_CLIMATE_HISTORY)
    return True
