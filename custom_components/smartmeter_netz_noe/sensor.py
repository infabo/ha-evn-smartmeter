"""Sensor platform for Smart Meter Netz NÖ integration.

Imports consumption data from the Netz NÖ Smart Meter portal as
external statistics, following the pattern used by the official elvia
integration (homeassistant/components/elvia/importer.py).
"""

import asyncio
import logging
import random
from datetime import date, datetime, time as dt_time, timedelta
from typing import cast

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import SmartmeterRuntimeData
from .const import (
    DOMAIN,
    CONF_FETCH_HOUR_START,
    CONF_FETCH_HOUR_END,
    CONF_STATISTIC_ID,
    DEFAULT_FETCH_HOUR_START,
    DEFAULT_FETCH_HOUR_END,
)
from .errors import SmartmeterConnectionError, SmartmeterLoginError
from .smartmeter import Smartmeter

_LOGGER = logging.getLogger(__name__)

_EPOCH = dt_util.utc_from_timestamp(0)


def _local_day_start_utc(day: date) -> datetime:
    """Return local midnight of `day` (HA time zone) as a UTC datetime."""
    return dt_util.as_utc(dt_util.start_of_local_day(day))


def _device_info(entry) -> DeviceInfo:
    """Service device grouping both entities of one account."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Netz Niederösterreich",
        name=f"Smart Meter Netz NÖ ({entry.data[CONF_USERNAME]})",
        configuration_url="https://smartmeter.netz-noe.at/",
    )


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up Smart Meter Netz NÖ sensors from a config entry."""
    consumption_sensor = SmartmeterSensor(hass, entry)
    monthly_sensor = SmartmeterMonthlySensor(entry)

    # Shared with the reset service and the import sensor
    entry.runtime_data = SmartmeterRuntimeData(
        import_sensor=consumption_sensor, monthly_sensor=monthly_sensor
    )

    async_add_entities([consumption_sensor, monthly_sensor])


_MAX_RETRIES = 2
_RETRY_DELAY_MINUTES = 30

# First import: stop walking back after this many consecutive months without
# any data. A single empty month (portal outage, meter swap, or the current
# month not yet published) must not end the history search.
_EMPTY_MONTHS_TO_STOP = 3
# Hard upper bound for the first import, in months.
_MAX_HISTORY_MONTHS = 60

# Widening windows used to find the cumulative sum before an import window.
# None means "all history". Each entry is queried with period="hour".
_SUM_LOOKBACKS = (
    timedelta(days=2),
    timedelta(days=35),
    timedelta(days=400),
    None,
)


class SmartmeterSensor(SensorEntity):
    """Import sensor: fetches portal data and saves to HA external statistics."""

    _attr_should_poll = False

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.entry_id = entry.entry_id
        self._username = entry.data[CONF_USERNAME]
        self._password = entry.data[CONF_PASSWORD]
        self._statistic_id = entry.data[CONF_STATISTIC_ID]
        self._attr_name = "Smart Meter Netz NÖ Import"
        self._attr_unique_id = f"{entry.entry_id}_import"
        self._attr_device_info = _device_info(entry)
        self._attr_native_value = None
        # Serialises runs started by the timer, the retry chain, the startup
        # fetch and the reset service so they never share a client or write
        # overlapping statistics with different baselines.
        self._lock = asyncio.Lock()
        # Exactly one pending timer at a time (daily fetch or retry)
        self._unsub_timer: CALLBACK_TYPE | None = None
        # Set once the entity is removed; stops any further scheduling
        self._removed = False
        # Set by async_request_reimport(); consumed by the run that rebuilds
        self.force_reimport = False

    async def async_added_to_hass(self) -> None:
        """Start the first import once the entity is registered."""
        await super().async_added_to_hass()
        self.async_on_remove(self._handle_removal)
        # Schedule the daily fetch, then import immediately on startup / reload
        self._schedule_next_fetch()
        self._start_run(self._async_startup_fetch())

    @callback
    def _handle_removal(self) -> None:
        """Stop scheduling once the entity is gone.

        Every import path goes through _start_run(), so a run in flight is a
        background task of the config entry and is cancelled by Home
        Assistant when the entry unloads. This flag makes sure such a run
        cannot register a new timer on its way out,
        which would otherwise keep a stale instance alive across a reload
        and let two instances write to the same statistic.
        """
        self._removed = True
        self._cancel_timer()

    @callback
    def _start_run(self, coro) -> None:
        """Run an import as a background task tied to the config entry.

        async_create_task() would only be awaited for ten seconds on unload,
        not cancelled; background tasks are cancelled.
        """
        self.entry.async_create_background_task(
            self.hass, coro, name=f"{DOMAIN} import {self.entry_id}"
        )

    async def _async_startup_fetch(self) -> None:
        """Run the import once at startup and retry it if it failed."""
        if not await self.async_update():
            self._schedule_retry(attempt=1)

    @callback
    def async_request_reimport(self) -> None:
        """Drop the stored statistic and reimport the full history.

        Used by the reset_statistics service. The import runs as a
        background task of the config entry rather than in the service
        call, so an unload cancels it and the service returns at once
        instead of blocking for the length of a full history import.

        A transient failure is handed to the retry chain, which repeats the
        full reimport because the request is only consumed by a run that
        actually wrote the rebuild.
        """
        self.force_reimport = True
        self._start_run(self._async_reimport_run())

    async def _async_reimport_run(self) -> None:
        """Run the requested reimport and retry it if it failed."""
        if not await self.async_update():
            self._schedule_retry(attempt=1)

    @callback
    def _cancel_timer(self) -> None:
        """Cancel the pending timer, if any."""
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _schedule_at(self, when: datetime, attempt: int) -> None:
        """Replace the pending timer with a run at `when`.

        Keeping a single slot means a retry cannot run alongside the daily
        timer, and no unsubscribe callbacks pile up over time. Nothing is
        scheduled once the entity has been removed.
        """
        self._cancel_timer()
        if self._removed:
            return

        @callback
        def _fire(_now) -> None:
            self._unsub_timer = None
            self._start_run(self._async_timed_run(attempt))

        self._unsub_timer = async_track_point_in_time(self.hass, _fire, when)
        _LOGGER.debug("Next run scheduled at %s", when.isoformat())

    async def _async_timed_run(self, attempt: int) -> None:
        """Run a scheduled import and queue the follow-up."""
        if await self.async_update():
            self._schedule_next_fetch()
        else:
            self._schedule_retry(attempt + 1)

    @callback
    def _schedule_next_fetch(self) -> None:
        """Schedule the daily fetch at a random time within the configured window."""
        options = self.entry.options
        hour_start = int(
            options.get(CONF_FETCH_HOUR_START, DEFAULT_FETCH_HOUR_START)
        )
        hour_end = int(options.get(CONF_FETCH_HOUR_END, DEFAULT_FETCH_HOUR_END))

        if hour_end > hour_start:
            offset_minutes = random.randint(0, (hour_end - hour_start) * 60 - 1)
        else:
            offset_minutes = 0

        now = dt_util.now()
        fetch_time = dt_time(
            hour=hour_start + offset_minutes // 60, minute=offset_minutes % 60
        )
        fetch_dt = dt_util.as_local(datetime.combine(now.date(), fetch_time))
        if fetch_dt <= now:
            fetch_dt = dt_util.as_local(
                datetime.combine(now.date() + timedelta(days=1), fetch_time)
            )

        self._schedule_at(fetch_dt, attempt=0)

    @callback
    def _schedule_retry(self, attempt: int) -> None:
        """Retry a failed fetch up to _MAX_RETRIES times, _RETRY_DELAY_MINUTES apart."""
        if attempt > _MAX_RETRIES:
            _LOGGER.warning(
                "Fetch failed after %d retries; giving up until next scheduled run",
                _MAX_RETRIES,
            )
            self._schedule_next_fetch()
            return

        retry_at = dt_util.now() + timedelta(minutes=_RETRY_DELAY_MINUTES)
        _LOGGER.warning(
            "Fetch failed; scheduling retry %d/%d at %s",
            attempt,
            _MAX_RETRIES,
            retry_at.strftime("%H:%M"),
        )
        self._schedule_at(retry_at, attempt=attempt)

    def _set_status(self, status: str) -> None:
        """Update the import status and publish it to Home Assistant."""
        self._attr_native_value = status
        self.async_write_ha_state()

    async def _fetch_days(self, api: Smartmeter, start, end):
        """Fetch consumption data for a date range (day by day).

        Days without any values are skipped. Connection and login errors
        propagate to the caller so the run is marked as failed and retried
        instead of being mistaken for missing data.
        """
        data = {}
        current = start
        while current <= end:
            values = await api.get_consumption_per_day(current)
            non_null = [v for v in values if v is not None] if values else []
            if non_null:
                data[current] = values
                _LOGGER.debug(
                    "Day %s: %d non-null values, sum=%.3f kWh",
                    current.isoformat(),
                    len(non_null),
                    sum(non_null),
                )
            else:
                _LOGGER.debug("No data for %s", current.isoformat())
            current += timedelta(days=1)
        return data

    async def async_update(self) -> bool:
        """Fetch portal data and save to HA statistics.

        Returns True when the run completed (success or permanent error that
        should not be retried), False on transient connection errors.

        First import: walks backwards month by month until several
        consecutive months are empty. Subsequent imports: re-fetch from the
        day of the last known statistic up to yesterday.
        """
        async with self._lock:
            return await self._async_run_import()

    async def _async_run_import(self) -> bool:
        """Run one import. Caller must hold self._lock."""
        # Consume the reimport request here, under the lock. Reading it later
        # would let this run clear a request that arrived while it was in
        # flight; restoring it below keeps a request that this run did not
        # act on pending for the next one.
        force_reimport = self.force_reimport
        self.force_reimport = False
        rebuilt = False

        api = Smartmeter(self.hass, self._username, self._password)
        try:
            await api.authenticate()
            await api.get_meter_details()

            # Determine fetch range (elvia pattern)
            statistic_id = self._statistic_id
            recorder = get_instance(self.hass)

            if force_reimport:
                last_stats = None
                _LOGGER.warning("Force reimport — ignoring existing stats")
            else:
                last_stats = await recorder.async_add_executor_job(
                    get_last_statistics, self.hass, 1, statistic_id, True, {"sum"},
                )

            today = dt_util.now().date()
            yesterday = today - timedelta(days=1)

            if not last_stats:
                # First import: go back month by month. The search ends after
                # _EMPTY_MONTHS_TO_STOP consecutive months without data or at
                # _MAX_HISTORY_MONTHS, so a single empty month (e.g. the
                # current month before the portal publishes it) does not cut
                # off the history.
                _LOGGER.info("First import: fetching all available history")
                all_day_data = {}
                month_start = yesterday.replace(day=1)
                empty_months = 0

                for _ in range(_MAX_HISTORY_MONTHS):
                    month_last = (
                        (month_start.replace(day=28) + timedelta(days=4))
                        .replace(day=1)
                        - timedelta(days=1)
                    )
                    month_end = min(month_last, yesterday)
                    month_data = await self._fetch_days(api, month_start, month_end)

                    if month_data:
                        empty_months = 0
                        all_day_data.update(month_data)
                        _LOGGER.info(
                            "Fetched %d days for %s",
                            len(month_data),
                            month_start.strftime("%Y-%m"),
                        )
                    else:
                        empty_months += 1
                        _LOGGER.info(
                            "No data for %s (%d/%d empty months)",
                            month_start.strftime("%Y-%m"),
                            empty_months,
                            _EMPTY_MONTHS_TO_STOP,
                        )
                        if empty_months >= _EMPTY_MONTHS_TO_STOP:
                            _LOGGER.info("History complete")
                            break

                    # Previous month
                    month_start = (
                        month_start - timedelta(days=1)
                    ).replace(day=1)
                else:
                    _LOGGER.info(
                        "Reached history limit of %d months", _MAX_HISTORY_MONTHS
                    )
            else:
                # Incremental: re-fetch the local day of the last known stat
                # (its values may still have been partial) up to yesterday
                last_start_ts = last_stats[statistic_id][0]["start"]
                start_date = dt_util.as_local(
                    dt_util.utc_from_timestamp(last_start_ts)
                ).date()
                _LOGGER.info(
                    "Incremental import: %d new days from %s",
                    (today - start_date).days,
                    start_date.isoformat(),
                )
                all_day_data = await self._fetch_days(api, start_date, yesterday)

            if all_day_data:
                await self.save_to_home_assistant(
                    all_day_data, last_stats, clear_existing=force_reimport
                )
                rebuilt = True
                self._set_status("Imported")
                _LOGGER.info(
                    "Import complete: %d days imported", len(all_day_data)
                )
            else:
                _LOGGER.info("No consumption data found")
                self._set_status("No data")

            # Always refresh the monthly value from stored statistics so it
            # is correct after restarts and on runs without new data.
            await self._async_update_monthly()

            # The portal usually publishes yesterday's values during the
            # morning. If they are still missing, ask for a retry instead of
            # waiting a full day. A first import that found no history at all
            # is excluded: retrying would rescan every month for nothing.
            if yesterday not in all_day_data and (last_stats or all_day_data):
                _LOGGER.info(
                    "No data for %s yet; requesting a retry",
                    yesterday.isoformat(),
                )
                return False

            return True

        except SmartmeterLoginError:
            _LOGGER.error("Login failed, check credentials")
            self._set_status("Login error")
            # Ask the user for new credentials instead of failing silently
            # every day; retrying the same rejected password is pointless.
            self.entry.async_start_reauth(self.hass)
            return True  # permanent error — do not retry
        except SmartmeterConnectionError as err:
            _LOGGER.warning("Connection error: %s", err)
            self._set_status("Connection error")
            return False  # transient — caller may retry
        except Exception as err:
            _LOGGER.exception("Failed to update portal data: %s", err)
            self._set_status("Error")
            return True  # unknown — do not retry
        finally:
            if force_reimport and not rebuilt:
                # Nothing was written, so the request is still outstanding.
                # A newer request may already have set the flag again.
                self.force_reimport = True
            await api.close()

    async def _get_sum_before(self, statistic_id: str, before: datetime) -> float:
        """Return the cumulative sum of the last statistic strictly before `before`.

        The window widens until a value is found, so a gap of any length
        between the last stored hour and the import window cannot reset the
        sum to 0. The common case stays a two-day query.

        Only period="hour" is used. statistics_during_period() aligns the
        query bounds to the period for "day", "week" and "month": a "month"
        query moves the end to the end of that month, which would return a
        sum from *after* `before` and corrupt the running total.
        """
        recorder = get_instance(self.hass)
        for lookback in _SUM_LOOKBACKS:
            start = _EPOCH if lookback is None else max(before - lookback, _EPOCH)
            if start >= before:
                continue
            stats = await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                start,
                before,
                {statistic_id},
                "hour",
                None,
                {"sum"},
            )
            rows = stats.get(statistic_id) if stats else None
            if rows and rows[-1].get("sum") is not None:
                return cast(float, rows[-1]["sum"])
        return 0.0

    async def save_to_home_assistant(
        self, all_data_by_date, last_stats, clear_existing: bool = False
    ):
        """Save consumption data as external statistics (elvia pattern).

        1. Determine the cumulative sum baseline from the last statistic
           before the import window (or 0 on a fresh import)
        2. Aggregate 15-min portal intervals into hourly buckets
        3. Build one list of StatisticData, call async_add_external_statistics once

        With clear_existing=True the stored statistic is dropped first so a
        forced reimport cannot leave stale rows with a higher sum behind.
        """
        statistic_id = self._statistic_id
        recorder = get_instance(self.hass)

        earliest_day = min(all_data_by_date.keys())
        window_start = _local_day_start_utc(earliest_day)

        if clear_existing:
            _LOGGER.warning("Clearing existing statistics for %s", statistic_id)
            recorder.async_clear_statistics([statistic_id])

        if not last_stats:
            _sum = 0.0
            _LOGGER.debug("First import, starting sum at 0.0")
        else:
            _sum = await self._get_sum_before(statistic_id, window_start)
            _LOGGER.debug("Resuming sum from %.3f kWh", _sum)

        # Build all statistics in one list
        statistics: list[StatisticData] = []
        for day_date, values in sorted(all_data_by_date.items()):
            # The portal provides 15-min intervals; HA requires hourly timestamps.
            # Bucket by elapsed hours since local midnight and add them to
            # the UTC day start. On DST days the portal delivers 92 or 100
            # intervals; counting elapsed time keeps every hour unique and
            # avoids the non-existent / ambiguous local wall-clock hours.
            day_start = _local_day_start_utc(day_date)
            hourly_sums: dict[int, float] = {}
            for idx, value in enumerate(values):
                if value is not None:
                    hour = idx // 4
                    hourly_sums[hour] = hourly_sums.get(hour, 0.0) + value

            for hour in sorted(hourly_sums):
                _sum += hourly_sums[hour]
                ts = day_start + timedelta(hours=hour)
                statistics.append(StatisticData(start=ts, sum=_sum))

        if statistics:
            try:
                async_add_external_statistics(
                    self.hass,
                    StatisticMetaData(
                        mean_type=StatisticMeanType.NONE,
                        has_sum=True,
                        name=f"Smart Meter Netz NÖ Consumption ({self._username})",
                        source=DOMAIN,
                        statistic_id=statistic_id,
                        unit_class="energy",
                        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                    ),
                    statistics,
                )
                _LOGGER.info(
                    "Imported %d hourly statistics (sum=%.3f kWh)",
                    len(statistics),
                    _sum,
                )
            except HomeAssistantError as err:
                _LOGGER.exception("Failed to save statistics: %s", err)
                raise

    async def _async_update_monthly(self) -> None:
        """Recompute the monthly consumption sensor from stored statistics.

        month total = last stored cumulative sum - sum before local month
        start. Reading from the recorder instead of the last fetch makes the
        value independent of how many days the run imported.
        """
        monthly_sensor = self.entry.runtime_data.monthly_sensor

        try:
            statistic_id = self._statistic_id
            recorder = get_instance(self.hass)
            # Statistics queued by this run must be committed before reading.
            await recorder.async_block_till_done()

            last_stats = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"sum"},
            )
            month_start = _local_day_start_utc(dt_util.now().date().replace(day=1))

            total_kwh = 0.0
            rows = last_stats.get(statistic_id) if last_stats else None
            if rows and rows[0].get("sum") is not None:
                last_row = rows[0]
                if last_row["start"] >= month_start.timestamp():
                    sum_before_month = await self._get_sum_before(
                        statistic_id, month_start
                    )
                    total_kwh = cast(float, last_row["sum"]) - sum_before_month

            monthly_sensor.set_total(total_kwh)
            _LOGGER.info("Updated monthly sensor to %.3f kWh", total_kwh)
        except Exception as err:
            _LOGGER.warning("Failed to update monthly sensor: %s", err)


class SmartmeterMonthlySensor(SensorEntity):
    """Monthly cumulative total sensor."""

    def __init__(self, entry):
        # Pre-setting entity_id makes the platform pass this object id to the
        # entity registry as a suggestion, so installations that predate the
        # registry entry keep their id and further accounts get a suffix.
        # Entity._attr_suggested_object_id does not exist, do not use it.
        self.entity_id = "sensor.smartmeter_netz_noe_monthly_consumption"
        self._attr_unique_id = f"{entry.entry_id}_monthly"
        self._attr_name = "Smart Meter Netz NÖ Monthly Consumption"
        self._attr_device_info = _device_info(entry)
        self._attr_device_class = SensorDeviceClass.ENERGY
        # The value restarts at 0 each month; total_increasing tells the
        # statistics engine to treat that drop as a cycle reset.
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_native_value = 0.0
        self._attr_extra_state_attributes = {"source": DOMAIN}

    @callback
    def set_total(self, new_total: float) -> None:
        """Publish the month-to-date total in kWh."""
        self._attr_native_value = round(new_total, 3)
        self.async_write_ha_state()

