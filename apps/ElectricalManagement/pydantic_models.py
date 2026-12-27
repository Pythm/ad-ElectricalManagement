#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations
from datetime import datetime, time, timedelta
import os
import time as time_module
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, ValidationError, conlist, conint, field_validator, model_validator

# WattSlot/Decision live in utils.py; re-exported here so existing
# `from pydantic_models import WattSlot, Decision` keeps working.
from utils import WattSlot, Decision  # noqa: F401

LogFunc = Callable[[str, str], None]   # (message, level)

# Top-level `options:` values the main app understands. Anything else is logged as a WARNING.
KNOWN_OPTIONS = frozenset({
    'notify_overconsumption_also_when_away',
    'notify_overconsumption',
    'pause_charging',
    'notify_charge_error',
})


def _none_to_list(value: Any) -> Any:
    return [] if value is None else value


# A value is either one number or one number per month (keys 1..12), like daytax/nighttax in
# ElectricalPriceCalc.
MonthValue = Union[float, Dict[int, float]]

_ALL_MONTHS = frozenset(range(1, 13))


class ElectricalManagementConfig(BaseModel):
    """ Validated view of the top-level apps.yaml arguments read by ElectricalUsage.

        Defaults are identical to the previous ``self.args.get(...)`` calls. Unknown keys
        (``module``, ``class``, ``dependencies``, ...) are ignored. The per-device lists
        (tesla/audi/cars/easee/climate/climate_commander/heater_switches) are only checked to be lists of
        dicts; their contents are still read from ``self.args`` and passed through untouched.
    """
    model_config = ConfigDict(extra='ignore')

    electricalPriceApp: str
    main_namespace: str = 'default'
    notify_app: str | None = None
    notify_receiver: List[str] = Field(default_factory=list)
    # Decisions that need an agent are asked from this app (an agent gateway, its own app like notify_app).
    agent_gateway: str | None = None
    home_name: str = 'home'
    json_path: str | None = None

    power_consumption: str | None = None
    accumulated_consumption_current_hour: str | None = None
    power_production: str | None = None
    accumulated_production_current_hour: str | None = None

    max_kwh_goal: MonthValue = 15
    buffer: float = 0.4
    options: List[str] = Field(default_factory=list)
    automate: Union[bool, str] = True
    away_state: str | None = None
    vacation: str | None = None
    infotext: str | None = None
    stopAtPriceIncrease: float = 0.3
    startBeforePrice: float = 0.01

    tesla: List[Dict[str, Any]] = Field(default_factory=list)
    audi: List[Dict[str, Any]] = Field(default_factory=list)
    cars: List[Dict[str, Any]] = Field(default_factory=list)
    easee: List[Dict[str, Any]] = Field(default_factory=list)
    climate: List[Dict[str, Any]] = Field(default_factory=list)
    climate_commander: List[Dict[str, Any]] = Field(default_factory=list)
    heater_switches: List[Dict[str, Any]] = Field(default_factory=list)

    @field_validator('notify_receiver', mode='before')
    @classmethod
    def _receiver_to_list(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return value

    @field_validator('max_kwh_goal')
    @classmethod
    def _goal_for_every_month(cls, value: MonthValue) -> MonthValue:
        if isinstance(value, dict):
            missing = sorted(_ALL_MONTHS - set(value))
            if missing:
                raise ValueError(f"missing month keys {missing}; a max_kwh_goal dict must cover months 1..12")
            bad = sorted(month for month, goal in value.items() if goal <= 0)
            if bad:
                raise ValueError(f"max_kwh_goal must be above 0, check months {bad}")
        return value

    def goal_for_month(self, month: int) -> float:
        """ The configured hourly kWh goal for a month (1..12). """
        return self.max_kwh_goal[month] if isinstance(self.max_kwh_goal, dict) else self.max_kwh_goal

    @field_validator('options', 'tesla', 'audi', 'cars', 'easee', 'climate', 'climate_commander', 'heater_switches', mode='before')
    @classmethod
    def _empty_list_when_missing(cls, value: Any) -> Any:
        return _none_to_list(value)

    def unknown_options(self) -> List[str]:
        """ Options given in the config that the app does not know. Never an error. """
        return [opt for opt in self.options if opt not in KNOWN_OPTIONS]


class MaxUsage(BaseModel):
    # float since 1.0.5 (was int); existing files with ints load fine.
    max_kwh_usage_pr_hour: float = 0
    topUsage: List[float] = Field(default_factory=lambda: [0, 0, 0])
    calculated_difference_on_idle: float = 1.1
    # Month (1..12) the stored max_kwh_usage_pr_hour and topUsage belong to; 0 = not saved yet
    # (a file from before 1.0.6, it is then taken to belong to the current month).
    month: int = 0

    @field_validator('month', mode='before')
    @classmethod
    def _no_month_when_null(cls, value: Any) -> Any:
        return 0 if value is None else value

class HighConsumptionHour(BaseModel):
    high_consumption_hours: conlist(
        conint(ge=6, le=22)
    ) = Field(default_factory=list)

class TempConsumption(BaseModel):
    Consumption: float | None = None
    HeaterConsumption: float | None = None
    Counter: int | None = None


class IdleBlock(BaseModel):
    ConsumptionData: Dict[int, TempConsumption] = Field(default_factory=dict)


class PeakHour(BaseModel):
    start: datetime
    end: datetime
    duration: timedelta

class WeatherData(BaseModel):
    out_temp: float = 10.0

class ProgramFinishedDelivery(BaseModel):
    """ `program_finished` on a heater_switches entry: when and to whom the 'program finished' notification
        is sent. The keys have the names and meaning of the `send_notification` keys of notify_mobiles. """

    deliver: Literal['now', 'morning', 'daytime'] = 'morning'
    also_if_not_home: bool = True
    only_when_away: bool = False
    wait_until_home: bool = False
    max_wait_hours: Optional[float] = Field(default = None, ge = 0, allow_inf_nan = False)   # None: the notify app's own

    @model_validator(mode='before')
    @classmethod
    def _null_means_default(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return {key: val for key, val in value.items() if val is not None}
        return value

    def send_kwargs(self) -> Dict[str, Any]:
        """ The keys for send_notification; the last three only when they are used. """
        kwargs: Dict[str, Any] = {'also_if_not_home': self.also_if_not_home, 'deliver': self.deliver}
        if self.only_when_away:
            kwargs['only_when_away'] = True
        if self.wait_until_home:
            kwargs['wait_until_home'] = True
        if self.max_wait_hours is not None:
            kwargs['max_wait_hours'] = self.max_wait_hours
        return kwargs


class HeaterBlock(BaseModel):
    heater: str | None = None
    cc_app: str | None = None   # name of the ClimateCommander app that controls this climate
    consumptionSensor: str | None = None
    validConsumptionSensor: bool | None = None
    normal_power: float = 0.0
    kWhconsumptionSensor: str | None = None
    max_continuous_hours: int | None = None
    on_for_minimum: int | None = None
    pricedrop: float | None = None
    pricedifference_increase: float | None = None
    vacation: Union[str, bool, None] = False
    automate: Union[str, bool] = False
    recipient: Optional[List[str]] = None
    indoor_sensor_temp: Optional[str] = None
    target_indoor_input: Optional[str] = None
    target_indoor_temp: Optional[float] = None
    target_heater_input: Optional[str] = None
    target_heater_temp: Optional[float] = None
    window_temp: Optional[str] = None
    window_offset: float = -3
    save_temp_offset: Optional[float] = None
    save_temp: Optional[float] = None
    vacation_temp: Optional[float] = None
    vacation_keep_off: bool = False
    rain_level: float = 3
    anemometer_speed: float = 40
    getting_cold: float = 18
    priceincrease: float = 1
    low_price_max_continuous_hours: Optional[int] = None   # None: ElectricalPriceCalc default (3)
    windowsensors: Optional[List[str]] = None
    daytime_savings: Optional[List[Dict[str, Any]]] = None
    temperatures: Optional[List[Dict[str, Any]]] = None
    turn_off_after: time | None = None
    turn_off_before: time | None = None
    notify_when_finished: bool = False
    notify_title: Optional[str] = None      # None: the switch entity id
    notify_message: Optional[str] = None    # None: 'Consumption finished'
    program_finished: ProgramFinishedDelivery = Field(default_factory=ProgramFinishedDelivery)
    start_threshold: float = 100
    stop_threshold: float = 15
    start_duration: int = 30
    stop_duration: int = 30
    turn_back_on_after: int = 60
    # Set while a finished appliance is kept off (turn_off_appliance), so a reload does not turn it on.
    # The time it is turned on again; far in the future for turn_back_on_after 0.
    off_by_finish_until: Optional[datetime] = None

    ConsumptionData: Dict[int, Dict[int, TempConsumption]] = Field(default_factory=dict)
    prev_consumption: float = 0.0
    time_to_save: List[PeakHour] = Field(default_factory=list)

    @field_validator('window_offset', 'rain_level', 'anemometer_speed', 'getting_cold', 'priceincrease', mode='before')
    @classmethod
    def _null_means_default(cls, value: Any, info) -> Any:
        """ A saved `null` (older files) gets the default instead of crashing in arithmetic later. """
        if value is None:
            return cls.model_fields[info.field_name].default
        return value

    def sort_temperatures(self) -> None:
        """Sort the `temperatures` list by the `out` key. """
        if not self.temperatures:
            return
        self.temperatures.sort(key=lambda d: d.get('out', float('-inf')))

class ChargerData(BaseModel):
    # Sensors:
    charger_sensor: str | None = None
    charger_switch: str | None = None
    charging_amps: str | None = None
    charger_power: str | None = None
    session_energy: str | None = None
    idle_current: Union[str, bool] = False
    guest: Union[str, bool] = False

    # Helpers
    ampereCharging: float = 0
    min_ampere: int = 6
    maxChargerAmpere: int = 0
    volts: int = 220
    phases: int = 1
    voltPhase: int = 220

    # Easee sensors
    max_charger_limit: Optional[str] = None
    reason_for_no_current: Optional[str] = None
    voltage: Optional[str] = None


class CarData(BaseModel):
    charger_sensor: str | None = None
    charge_limit: str | None = None
    battery_sensor: str | None = None
    asleep_sensor: str | None = None
    online_sensor: str | None = None
    location_tracker: str | None = None
    destination_location_tracker: str | None = None
    arrival_time: str | None = None
    software_update: str | None = None
    force_data_update: str | None = None
    polling_switch: str | None = None
    data_last_update_time: str | None = None
    battery_size: float = 100
    pref_charge_limit: float = 100
    charge_below_price:float = 0
    priority: int = 3
    finishByHour: Union[str, int] = 7
    charge_now: Union[str, bool] = False
    charge_only_on_solar: Union[str, bool] = False
    departure: str | None = None
    battery_reg_counter: int = 0
    car_limit_max_ampere: float | None = None
    max_kWh_charged: float = 5
    current_charge_limit: float = 100
    old_charge_limit: float = 100
    kWh_remain_to_charge: float = -2
    connected_charger_id: str | None = None

class CarOptions(BaseModel):
    """ Config-only car keys (not persisted), checked one key at a time by car_option() in
        electricalManagement.py. The defaults there depend on the car type. """
    wake_when_stale: bool = True
    unlink_grace_minutes: float = Field(default = 0, allow_inf_nan = False)
    refresh_when_due_minutes: float = Field(default = 10, allow_inf_nan = False)
    charge_error_minutes: float = Field(default = 30, gt = 0, allow_inf_nan = False)

class ChargingQueueItem(BaseModel):
    vehicle_id: str
    kWhRemaining: float
    maxAmps: int
    voltPhase: int
    finish_by_hour: int
    priority: int
    estHourCharge: float
    name: str
    charge_below: float = 0
    chargingStart: datetime | None = None
    estimateStop: datetime | None = None
    chargingStop: datetime | None = None
    price: float | None = None
    informedStart: datetime | None = None
    informedStop: datetime | None = None
    informedBelow: float | None = None

    def to_dict(self) -> dict:
        return self.model_dump(
            by_alias=False,
            exclude_none=True
        )


class PersistenceData(BaseModel):
    max_usage: MaxUsage = Field(alias="MaxUsage", default_factory=MaxUsage)
    high_consumption: HighConsumptionHour = Field(alias="HighConsumptionHour", default_factory=HighConsumptionHour)
    idle_usage: IdleBlock = Field(alias="IdleUsage", default_factory=IdleBlock)
    charger: Dict[str, ChargerData] = Field(alias="charger", default_factory=dict)
    car: Dict[str, CarData] = Field(alias="carName", default_factory=dict)
    heater: Dict[str, HeaterBlock] = Field(alias="heater", default_factory=dict)
    chargingQueue: List[ChargingQueueItem] = Field(alias="chargingQueue", default_factory=list)
    queueChargingList: List[Any] = Field(alias="queueChargingList", default_factory=list)
    solarChargingList: List[Any] = Field(alias="solarChargingList", default_factory=list)
    # WattSlot is a plain dataclass; pydantic 2 serialises it field-by-field, which is
    # the same {"start", "end", "available_Wh"} shape the old json_encoders lambda produced.
    available_watt: List[WattSlot] = Field(alias="available_watt", default_factory=list)
    weather: WeatherData = Field(default_factory=WeatherData)

    model_config = {
        "arbitrary_types_allowed": True,
        "populate_by_name": False,
    }

    def has_initialized_consuming_objects(self) -> bool:
        """ Return  ``True`` if at least one collection is non empty. """
        return bool(self.car) or bool(self.charger) or bool(self.heater)

def _json_path(path: str) -> Path:
    return Path(path).expanduser()

def _log(log: LogFunc | None, message: str, level: str) -> None:
    if log is not None:
        log(message, level)

def load_persistence(path: str, log: LogFunc | None = None) -> PersistenceData:
    """Load a JSON file into a typed PersistenceData instance.

    Missing file: a fresh empty file is written. Unreadable/invalid file: it is moved aside
    to ``<name>.corrupt-<epoch>.json`` (so nothing is lost), the error is logged and the app
    starts with empty PersistenceData.
    """
    file_path = _json_path(path)
    try:
        raw = file_path.read_text()
    except FileNotFoundError:
        persistence = PersistenceData()
        dump_persistence(path, persistence)
        return persistence

    try:
        # ValidationError and json.JSONDecodeError are both ValueError subclasses.
        return PersistenceData.model_validate_json(raw)
    except (ValidationError, ValueError) as e:
        corrupt_path = file_path.with_name(f"{file_path.stem}.corrupt-{int(time_module.time())}.json")
        try:
            os.replace(file_path, corrupt_path)
        except OSError as rename_error:
            _log(log, f"Could not move corrupt persistence file {file_path} aside: {rename_error}", 'ERROR')
        _log(
            log,
            f"Persistence file {file_path} could not be read and was moved to {corrupt_path}. "
            f"Starting with empty data. Error: {e}",
            'ERROR'
        )
        persistence = PersistenceData()
        dump_persistence(path, persistence)
        return persistence

def dump_persistence(path: str, data: PersistenceData) -> None:
    """Write the PersistenceData back to JSON atomically (tmp file + os.replace)."""
    file_path = _json_path(path)
    tmp_path = file_path.with_name(file_path.name + '.tmp')
    file_path.parent.mkdir(parents=True, exist_ok=True)
    with open(tmp_path, 'w') as f:
        f.write(data.model_dump_json(exclude_none=True, by_alias=True, indent=4))
    os.replace(tmp_path, file_path)
