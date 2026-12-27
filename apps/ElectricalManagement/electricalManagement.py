""" ElectricalManagement.

    @Pythm / https://github.com/Pythm
"""

from __future__ import annotations
from appdaemon import adbase as ad

import math
import os
import importlib.util
import copy

import bisect
import uuid
from datetime import datetime, timedelta, time as dt_time
from typing import Any, List, Tuple, Iterable, Optional

from pydantic import ValidationError

from pydantic_models import (
    PersistenceData,
    load_persistence,
    dump_persistence,
    ChargerData,
    CarData,
    CarOptions,
    HeaterBlock,
    TempConsumption,
    WattSlot,
    Decision,
    ElectricalManagementConfig,
)
from utils import (
    cancel_timer_handler,
    get_next_runtime_aware,
    get_consumption_for_outside_temp,
    closest_value,
    closest_temp_in_dict,
    diff_ok,
    floor_even,
    to_float_or_none,
    ModeTranslations,
    UNAVAIL,
    critical_notification_data,
)
from registry import Registry
from scheduler import Scheduler
from electrical_cars import Car, Tesla_car, Audi_car, STALE_DATA_MINUTES, DEFAULT_REFRESH_WHEN_DUE_MINUTES, DEFAULT_CHARGE_ERROR_MINUTES
from electrical_chargers import Charger, Tesla_charger, Audi_charger, Easee, Onboard_charger, DEFAULT_LINK_MAX_ROUNDS
from electrical_heater import Heater, Climate, On_off_switch, ClimateCommanderHeater
from guest import DEFAULT_GUEST_REMOVE_AFTER_MINUTES, DEFAULT_GUEST_RESUME_MINUTES

__version__ = "1.1.0"

MAX_TEMP_DIFFERENCE = 5
MAX_CONSUMPTION_RATIO_DIFFERENCE = 3

translations = None

# --------------------------------------------------------------------------- #
# Startup / runner constants
# --------------------------------------------------------------------------- #
STARTUP_DELAY_SECONDS = 60                 # runners and first price fetch start 60 s after initialize
DEFAULT_SLOT_SECONDS = 3600                # heater runner period when the price app has no slots yet
CREATE_RUNNERS_RETRY_SECONDS = 60          # wait between retries while waiting for prices
MAX_CREATE_RUNNERS_RETRIES = 20            # ~20 minutes, then fall back to DEFAULT_SLOT_SECONDS
CLIMATE_RUNNER_MAX_INTERVAL = 900          # climate heaters re-evaluate at least every 15 minutes
DEFAULT_CLIMATE_POWER = 300                # W, climate without `power`
DEFAULT_SWITCH_POWER = 1000                # W, switch without `power`
CC_RETRY_SECONDS = 30                      # climate_commander entry whose app is not running yet: retry
CC_MAX_RETRIES = 20
USAGE_RUNNER_INTERVAL = 60                 # checkElectricalUsage period
USAGE_RUNNER_OFFSET_SECONDS = 5            # run at hh:mm:05 so the HA sensors have updated for the new minute
QUEUE_RUNNER_INTERVAL = 600                # checkChargingQueue period when no consumption sensors exist
NO_SENSOR_AVAILABLE_WH = 10000             # fixed "available" value when no consumption sensors are configured
PRICE_RETRY_SECONDS = 600                  # retry period while waiting for tomorrow's prices (12:30-15:30)

ACCUMULATED_STALE_AFTER = timedelta(minutes = 3)        # accumulated sensor 'last_updated' older than this -> reload
ACCUMULATED_RELOAD_COOLDOWN = timedelta(minutes = 15)   # ...but reload the integration at most this often
ACCUMULATED_UNAVAILABLE_RELOAD_AFTER = 15              # minutes of 'unavailable' before reloading the integration

# --------------------------------------------------------------------------- #
# Consumption decision thresholds (values unchanged from earlier versions)
# --------------------------------------------------------------------------- #
# _act_over_target
OVER_TARGET_WAIT_ABOVE_WH = -800           # available_Wh above this (and no heaters reduced): maybe wait a bit
OVER_TARGET_WAIT_REMAINING_MINUTES = 15    # buffer positive and more than this many minutes left -> wait
OVER_TARGET_WAIT_BUFFER_KWH = -0.5         # buffer above this ...
OVER_TARGET_WAIT_BEFORE_MINUTE = 6         # ... and minute below this -> wait
HEATER_REDUCTION_FROM_MINUTE = 3           # never reduce heaters before minute 3 (sensor still settling)
STOP_CHARGERS_BELOW_WH = -200              # consider stopping chargers / notifying below this available_Wh
STOP_CHARGERS_AFTER_MINUTE = 9             # ... and only after minute 9
STOP_CHARGERS_PROJECTED_OVER_WH = -100     # projected overshoot (W) that triggers stop/notify
# _act_under_target
UNDER_TARGET_MIN_REMAINING_MINUTES = 9
UNDER_TARGET_MIN_AVAILABLE_WH = 800
UNDER_TARGET_MIN_BUFFER_KWH = 0.1
UNDER_TARGET_HEATER_REDUCED_COOLDOWN = timedelta(minutes = 10)
UNDER_TARGET_LAST_MINUTES = 3
# charging queue
START_CHARGING_MIN_AVAILABLE_WH = 1300
START_NEXT_CHARGER_MIN_AVAILABLE_WH = 1600

# Agent gateway (`agent_gateway`, see _ask_agent): the gateway answers within its own timeout (normally 15 min);
# if it never calls back, the default decision is used after this many minutes.
AGENT_GATEWAY_SAFETY_MINUTES = 20
CHARGE_ERROR_CHOICES = ('notify_critical', 'notify_normal', 'skip')
START_CHARGING_MIN_REMAINING_MINUTES = 3
FIND_NEXT_CHARGER_EVERY_N_CHECKS = 5
# heaters
HEATER_CONSUMING_WH = 100                  # heater drawing more than this is a reduction candidate
HEATER_STILL_ON_WH = 30                    # reduced heater still drawing more than this -> re-send save state
REDUCED_ENOUGH_WH = -100                   # stop reducing once available_Wh is above this
HEATER_TURN_BACK_ON_MARGIN_WH_PER_MINUTE = 10
# high consumption hours
HIGH_CONSUMPTION_MAX_FACTOR_MINUTES = 20

# --------------------------------------------------------------------------- #
# Entity auto-discovery specs: (config key, HA domain, entity suffix)
# --------------------------------------------------------------------------- #
CAR_SPECS: List[Tuple[str, str, str]] = [
    ('charger_sensor',           'binary_sensor', '_charger'),
    ('charge_limit',             'number',        '_charge_limit'),
    ('asleep_sensor',            'binary_sensor', '_asleep'),
    ('online_sensor',            'binary_sensor', '_online'),
    ('battery_sensor',           'sensor',        '_battery'),
    ('location_tracker',         'device_tracker','_location_tracker'),
    ('destination_location_tracker', 'device_tracker','_destination_location_tracker'),
    ('arrival_time',             'sensor',        '_arrival_time'),
    ('software_update',          'update',        '_software_update'),
    ('force_data_update',        'button',        '_force_data_update'),
    ('polling_switch',           'switch',        '_polling'),
    ('data_last_update_time',    'sensor',        '_data_last_update_time'),
]

CHARGER_SPECS: List[Tuple[str, str, str]] = [
    ('charger_switch',           'switch',        '_charger'),
    ('charging_amps',            'number',        '_charging_amps'),
    ('charger_power',            'sensor',        '_charger_power'),
    ('session_energy',           'sensor',        '_energy_added'),
]

# Audi Connect (https://github.com/audiconnect/audi_connect_ha, checked against the 2.5.2 source). WORK IN
# PROGRESS, never ran on a real car. Entity ids: every audiconnect entity has `has_entity_name = True`
# (audi_entity.py:121) on a device named after the vehicle title, the nickname or model short name
# (audi_entity.py:164, audi_models.py:876-882), so Home Assistant builds `<domain>.<title slug>_<entity
# name slug>`. `car` in the audi entry is that title slug; the suffixes below are the slugs of the entity
# names in the platform files. Every one of them can be overridden in the audi entry with the same key.
AUDI_SPECS: List[Tuple[str, str, str]] = [
    ('charger_sensor',           'binary_sensor', '_plug_state'),              # "Plug state", binary_sensor.py:31-37. on =
                                                                               # plugConnectionState not invalid/disconnected
                                                                               # (audi_connect_account.py:2248-2252)
    ('charge_limit',             'number',        '_current_location_charge_target'),
                                                                               # "Current location charge target", number.py:55-71,
                                                                               # 20-100 step 5 (number.py:26-28): the profile target
                                                                               # where the car is parked, the one that stops the
                                                                               # charge. "Global charge target" does not (audiconnect
                                                                               # README, #722).
    ('battery_sensor',           'sensor',        '_state_of_charge'),         # "State of charge", %, sensor.py:337-343
    ('location_tracker',         'device_tracker','_position'),                # "Position", device_tracker.py:45; attribute 'vin'
                                                                               # (device_tracker.py:93). Only created when the car
                                                                               # reports a position (device_tracker.py:29-36).
    ('data_last_update_time',    'sensor',        '_last_update'),             # "Last Update", timestamp = newest carCapturedTimestamp
                                                                               # (sensor.py:106-112, audi_connect_account.py:916-939)
]

AUDI_CHARGER_SPECS: List[Tuple[str, str, str]] = [
    ('charger_sensor',           'sensor',        '_charging_state'),          # "Charging state", raw text (sensor.py:233-238),
                                                                               # normalised in Audi_charger
    ('charger_switch',           'binary_sensor', '_plug_state'),              # read-only plug sensor (same entity as above)
    ('charger_power',            'sensor',        '_charging_power'),          # "Charging power", kW (sensor.py:315-322)
]

# Optional charge mode sensor: "Charging mode" (sensor.py:239-243), the mode of the charge in progress.
# Found as sensor.<car>_charging_mode; config key `charge_mode`. Logged only (timer mode), see Audi_charger.
AUDI_CHARGE_MODE_SUFFIX: Tuple[str, str] = ('sensor', '_charging_mode')

# audi entry keys that only configure the Audi_charger (not persisted).
AUDI_CHARGER_ARGS: Tuple[str, ...] = ('device_id', 'verify_minutes', 'max_command_retries', 'charge_power_kW')

EASEE_SPECS: List[Tuple[str, str, str]] = [
    ('charger_sensor',          'sensor',   '_status'),
    ('reason_for_no_current',   'sensor',   '_reason_for_no_current'),
    ('charging_amps',           'sensor',   '_current'),
    ('charger_power',           'sensor',   '_power'),
    ('session_energy',          'sensor',   '_energy_added'),
    ('voltage',                 'sensor',   '_voltage'),
    ('max_charger_limit',       'sensor',   '_max_charger_limit'),
    ('idle_current',            'switch',   '_idle_current'),
]

# Config keys that override persisted values when given (config > persisted > autodiscovered)
COMMON_CAR_KEYS: Tuple[str, ...] = (
    'battery_size', 'pref_charge_limit', 'charge_below_price', 'priority',
    'finishByHour', 'charge_now', 'charge_only_on_solar',
    'departure'
)

COMMON_CHARGER_KEYS: Tuple[str, ...] = (
    'idle_current', 'guest', 'min_ampere',
    'maxChargerAmpere', 'volts', 'phases'
)

# HeaterBlock fields that are learned or runtime state: kept from the saved block at every start.
# Every other field is configuration and is built again from the YAML entry and the defaults.
HEATER_STATE_FIELDS: Tuple[str, ...] = ('ConsumptionData', 'prev_consumption', 'time_to_save', 'off_by_finish_until')
# Configuration set by the code, not read from the entry under the same name
# (heater = the entity id, cc_app = the entry's `app`, normal_power = `power`).
HEATER_CODE_FIELDS: Tuple[str, ...] = ('heater', 'cc_app', 'normal_power')

HIGH_CONSUMPTION_HOUR_MIN = 6
HIGH_CONSUMPTION_HOUR_MAX = 22


def car_defaults(cfg: dict, charger_sensor_key: str = 'charger_sensor') -> dict[str, Any]:
    """ Default CarData values for a car that is not yet in the persistence file.
        Identical for Tesla, Audi and generic cars except that Audi reads the charger
        sensor from the 'plug_state' config key (charger_sensor_key). """
    return {
        'charger_sensor':              cfg.get(charger_sensor_key, None),
        'charge_limit':                cfg.get('charge_limit', None),
        'battery_sensor':              cfg.get('battery_sensor', None),
        'asleep_sensor':               cfg.get('asleep_sensor', None),
        'online_sensor':               cfg.get('online_sensor', None),
        'location_tracker':            cfg.get('location_tracker', None),
        'destination_location_tracker':cfg.get('destination_location_tracker', None),
        'arrival_time':                cfg.get('arrival_time', None),
        'software_update':             cfg.get('software_update', None),
        'force_data_update':           cfg.get('force_data_update', None),
        'polling_switch':              cfg.get('polling_switch', None),
        'data_last_update_time':       cfg.get('data_last_update_time', None),
        'battery_size':                cfg.get('battery_size', 100),
        'pref_charge_limit':           cfg.get('pref_charge_limit', 90),
        'charge_below_price':          cfg.get('charge_below_price', 0),
        'priority':                    cfg.get('priority', 3),
        'finishByHour':                cfg.get('finishByHour', 7),
        'charge_now':                  cfg.get('charge_now', False),
        'charge_only_on_solar':        cfg.get('charge_only_on_solar', False),
        'departure':                   cfg.get('departure', None),
        'battery_reg_counter':  0,
        'car_limit_max_ampere': None,
        'max_kWh_charged':      5,
        'current_charge_limit': 100,
        'old_charge_limit':     100,
        'kWh_remain_to_charge': -2,
        'connected_charger_id': None,
    }


def charger_defaults(cfg: dict, **overrides) -> dict[str, Any]:
    """ Default ChargerData values for a charger that is not yet in the persistence file. """
    defaults = {
        'charger_sensor':        cfg.get('charger_sensor'),
        'charger_switch':        cfg.get('charger_switch'),
        'charging_amps':         cfg.get('charging_amps'),
        'charger_power':         cfg.get('charger_power'),
        'session_energy':        cfg.get('session_energy'),
        'idle_current':          False,
        'guest':                 False,
        'ampereCharging':        0.0,
        'min_ampere':            6,
        'maxChargerAmpere':      0,
        'volts':                 220,
        'phases':                1,
        'voltPhase':             220,
    }
    defaults.update(overrides)
    return defaults


def integrated_charger_defaults(cfg: dict) -> dict[str, Any]:
    """ The car-integration chargers (Tesla and Audi). """
    return charger_defaults(cfg, min_ampere = 5)


def heater_defaults(valid_consumption_sensor: bool, vacation, automate, recipients) -> dict[str, Any]:
    """ Default HeaterBlock values shared by climate, climate_commander and switch entries.
        normal_power is set afterwards by ElectricalUsage._apply_power. """
    return {
        'validConsumptionSensor':         valid_consumption_sensor,
        'max_continuous_hours':           2,
        'on_for_minimum':                 6,
        'pricedrop':                      1,
        'pricedifference_increase':       1.07,
        'vacation':                       vacation,
        'automate':                       automate,
        'recipient':                      recipients,
        'ConsumptionData':                {},
        'prev_consumption':               0,
        'time_to_save':                   [],
    }


def set_validated(ADapi, block, key: str, value) -> bool:
    """ Sets one YAML value on a saved block, checked against the block's model. A plain setattr is not
        validated, and a wrong type written to the JSON gets the whole file moved aside at the next
        start. A rejected value is logged and the saved value stays. True when the value changed. """
    try:
        value = getattr(type(block).model_validate({key: value}), key)
    except ValidationError as e:
        ADapi.log(
            f"'{key}: {value}' in the configuration is not valid and is ignored. "
            f"Keeping the saved value {getattr(block, key, None)!r}. {e.errors()[0]['msg']}",
            level = 'WARNING'
        )
        return False
    if getattr(block, key, None) == value:
        return False
    setattr(block, key, value)
    return True


def car_option(ADapi, cfg: dict, car_name: str, key: str, default):
    """ One config-only car key (`wake_when_stale`, `unlink_grace_minutes`, `refresh_when_due_minutes`,
        `charge_error_minutes`), checked against CarOptions.
        A missing or empty key gives the default. A value that is not valid gives an ERROR naming the
        key, and the default is used: bool() read the string "false" as true, and float() of a
        non-number stopped the app at startup. """
    value = cfg.get(key)
    if value is None:
        return default
    try:
        return getattr(CarOptions.model_validate({key: value}), key)
    except ValidationError as e:
        ADapi.log(
            f"{car_name}: '{key}: {value}' in the configuration is not valid ({e.errors()[0]['msg']}). "
            f"Using the default {default}.",
            level = 'ERROR'
        )
        return default


class ElectricalUsage(ad.ADBase):
    """ Main class of ElectricalManagement

        @Pythm / https://github.com/Pythm

        Namespaces: `main_namespace` (default 'default') is used for the main consumption sensors,
        notifications and events. Each car/charger/heater entry may set its own `namespace`.
    """

    def initialize(self):
        # One registry per app instance: a new one on every (re)load.
        self.registry = Registry()

        self.cfg = self._validate_config()
        self._setup_api_and_translations()
        self._init_collections()
        self._setup_notify_app()
        self._setup_electricity_price()

        self._validate_current_consumption_sensor()
        self._validate_accumulated_consumption_current_hour()
        self._setup_power_production_sensors()

        self._setup_persistence()
        self._build_scheduler()

        main_vacation_sensor = self._get_vacation_state()
        self.automate = self.cfg.automate # Default Automate switch for all heaters
        self._setup_weather_sensors()

        self._setup_vehicles()
        self._setup_heaters(main_vacation_sensor)

        self._warn_missing_power()
        self._refresh_heaters()
        for heater in self._persistence.heater.values():
            heater.sort_temperatures()

        self._schedule_startup()

    # --------------------------------------------------------------------------- #
    # Setup helpers (called from initialize in this order)
    # --------------------------------------------------------------------------- #

    def _validate_config(self) -> ElectricalManagementConfig:
        """ Validates the top-level apps.yaml keys. Unknown keys are ignored, unknown
            `options` only produce a WARNING. Every error is logged before raising. """

        self.ADapi = self.get_ad_api()
        try:
            cfg = ElectricalManagementConfig.model_validate(dict(self.args))
        except ValidationError as e:
            for err in e.errors():
                loc = '.'.join(str(part) for part in err['loc'])
                self.ADapi.log(f"Configuration error in '{loc}': {err['msg']}", level = 'ERROR')
            if any(err['loc'] == ('electricalPriceApp',) for err in e.errors()):
                self.ADapi.log(
                    "\nFrom version 1.0.0 the electrical price calculations have been moved to it's own repository.\n"
                    "This can be found here: https://github.com/Pythm/ElectricalPriceCalc \n"
                    "Please add the app and configure with 'electricalPriceApp'. Check out readme for more info.\n"
                    "Aborting Electrical Usage setup.",
                    level = 'ERROR'
                )
            raise ValueError(f"Invalid ElectricalManagement configuration: {e.error_count()} error(s), see log") from e

        for unknown in cfg.unknown_options():
            self.ADapi.log(f"Unknown option '{unknown}' in options. Ignored.", level = 'WARNING')
        return cfg

    def _setup_api_and_translations(self):
        self.ADapi = self.get_ad_api()
        self.HASS_namespace = self.cfg.main_namespace

        self.ADapi.listen_event(self._notify_event, "mobile_app_notification_action", namespace=self.HASS_namespace)

        global translations
        spec = importlib.util.find_spec('translations_lightmodes')
        if spec is not None:
            from translations_lightmodes import translations
            self.ADapi.listen_event(self.mode_event, translations.MODE_CHANGE, namespace = self.HASS_namespace)
        else:
            translations = ModeTranslations()
            self.ADapi.listen_event(self.mode_event, "MODE_CHANGE", namespace = self.HASS_namespace)

    def _init_collections(self):
        self.chargers: dict[str, Charger] = {}
        self.cars: dict[str, Car] = {}
        self.heaters: list = []

        self.heatersRedusedConsumption:list = []
        self.lastTimeHeaterWasReduced = self.ADapi.datetime(aware = True) - timedelta(minutes = 5)

        opts = self.cfg.options
        self.notify_overconsumption_when_away: bool = 'notify_overconsumption_also_when_away' in opts
        self.notify_overconsumption: bool = 'notify_overconsumption' in opts or self.notify_overconsumption_when_away
        self.pause_charging: bool = 'pause_charging' in opts
        self.notify_charge_error: bool = 'notify_charge_error' in opts

        # +0.01 epsilon: keeps "x < max - buffer" strict when sensors report exactly the limit.
        self.buffer = self.cfg.buffer + 0.01

        # Variables for different calculations
        self.accumulated_unavailable:int = 0
        self.last_accumulated_kWh:float = 0
        self.accumulated_kWh_wasUnavailable:bool = False
        self.solar_producing_change_to_zero:bool = False
        self.notify_about_overconsumption:bool = False
        self.totalWattAllHeaters:float = 0
        self.houseIsOnFire:bool = False
        self._fire_turned_off: set = set()   # heaters this app turned off for a fire alarm
        self.find_next_charger_counter:int = 0
        self._vehicle_id_missing:bool = False   # a car uses its name as id because its integration is not loaded
        self.hour_to_add_to_high_consumption_hours = -1
        # Default until the vacation sensor (if any) is read in _get_vacation_state.
        self.vacation_state: bool = False

        # Timer handles
        self.checkIdleConsumption_Handler = None
        self._create_runners_handle = None
        self._create_runners_retries: int = 0
        self._warned_prices_not_ready: bool = False
        self._core_runners_created: bool = False
        self._heater_runners_created: bool = False
        self._price_retry_handle = None
        self._last_accumulated_reload: datetime | None = None
        # (heater entity, save-period end) -> run_at handle, so each period is scheduled once.
        self._cancel_turned_back_on_handles()
        self._turned_back_on_handles: dict[Tuple[str, datetime], Any] = {}

        # Built once; predicates/actions are bound methods that read live state.
        self._decision_table: list[Decision] = self._build_decision_table()

    def _cancel_turned_back_on_handles(self) -> None:
        for handle in getattr(self, '_turned_back_on_handles', {}).values():
            cancel_timer_handler(ADapi = self.ADapi, handler = handle, name = "findConsumptionAfterTurnedBackOn")

    def _setup_notify_app(self):
        name_of_notify_app = self.cfg.notify_app
        self.recipients = self.cfg.notify_receiver
        if name_of_notify_app is not None:
            self.notify_app = self.ADapi.get_app(name_of_notify_app)
            if self.notify_app is None:
                self.ADapi.log(
                    f"notify_app '{name_of_notify_app}' was not found. Check that the app is configured with that "
                    "name and loads without errors. Notifications that use it will fail.",
                    level = 'ERROR'
                )
        else:
            self.notify_app = Notify_Mobiles(self.ADapi, self.HASS_namespace)

        # Decisions that need an agent are asked from this app (an agent gateway) when configured; see _ask_agent.
        self.agent_gateway_name = self.cfg.agent_gateway
        self._agent_requests:dict = {}

        self.home_name = self.cfg.home_name

    def _setup_electricity_price(self):
        self.electricalPriceApp = self.ADapi.get_app(self.cfg.electricalPriceApp)
        if self.electricalPriceApp is None:
            message = (
                f"\nelectricalPriceApp '{self.cfg.electricalPriceApp}' was not found. "
                "Check that the ElectricalPriceCalc app is configured with that name and loads without errors.\n"
                "This can be found here: https://github.com/Pythm/ElectricalPriceCalc \n"
                "Aborting Electrical Usage setup."
            )
            self.ADapi.log(message, level = 'ERROR')
            raise ValueError(message)

    def _validate_current_consumption_sensor(self):
        self.current_consumption_sensor = self.cfg.power_consumption # In Watt
        if self.current_consumption_sensor is not None:
            try:
                self.current_consumption = float(self.ADapi.get_state(self.current_consumption_sensor,
                    namespace = self.HASS_namespace))
            except (ValueError, TypeError) as ve:
                if self.ADapi.get_state(self.current_consumption_sensor, namespace = self.HASS_namespace) in UNAVAIL:
                    pass
                else:
                    self.ADapi.log(
                        "power_consumption sensor is not a number on electrical management initialization. ",
                        level='INFO'
                    )
                self.ADapi.log(ve, level = 'DEBUG')

    def _validate_accumulated_consumption_current_hour(self):
        self.accumulated_consumption_current_hour = self.cfg.accumulated_consumption_current_hour
        if self.accumulated_consumption_current_hour is not None:

            attr_last_updated = self.ADapi.get_state(
                entity_id = self.accumulated_consumption_current_hour,
                attribute = "last_updated",
                namespace = self.HASS_namespace
            )
            if not attr_last_updated:
                self.ADapi.log(
                    f"{self.ADapi.get_state(self.accumulated_consumption_current_hour, namespace = self.HASS_namespace)} "
                    "has no 'last_updated' attribute. Function might fail",
                    level='INFO'
                )

    def _setup_power_production_sensors(self):
        self.current_production_sensor = self.cfg.power_production  # Watt
        self.accumulated_production_current_hour = self.cfg.accumulated_production_current_hour  # kWh

    def _setup_persistence(self):
        self.json_path = self.cfg.json_path
        if self.json_path is None:
            self.json_path:str = f"{self.AD.config_dir}/persistent/electricity/"
            if not os.path.exists(self.json_path):
                os.makedirs(self.json_path)
            self.json_path += 'electricalmanagement.json'

        self._load_persistent_data()

    def _load_persistent_data(self):
        self._persistence: PersistenceData = load_persistence(
            self.json_path,
            log = lambda message, level: self.ADapi.log(message, level = level)
        )

        this_month = self.ADapi.datetime(aware = True).month
        usage = self._persistence.max_usage
        if usage.max_kwh_usage_pr_hour == 0:
            usage.max_kwh_usage_pr_hour = self.cfg.goal_for_month(this_month)
            usage.month = this_month
        elif usage.month == 0:
            usage.month = this_month    # saved before the month was stored: keep the cap
        elif usage.month != this_month:
            self._start_new_month(this_month)   # AppDaemon was stopped over a month change

    def _build_scheduler(self):
        # chargingQueue and available_watt are handed over BY REFERENCE: the scheduler and this
        # class both mutate the same list objects that live in self._persistence (see
        # calculateIdleConsumption, which refreshes available_watt with clear()/extend()).
        self.charging_scheduler = Scheduler(
            api = self.ADapi,
            stopAtPriceIncrease = self.cfg.stopAtPriceIncrease,
            startBeforePrice = self.cfg.startBeforePrice,
            infotext = self.cfg.infotext,
            namespace = self.HASS_namespace,
            electricalPriceApp = self.electricalPriceApp,
            notify_app = self.notify_app,
            recipients = self.recipients,
            chargingQueue = self._persistence.chargingQueue,
            available_watt = self._persistence.available_watt,
            registry = self.registry,
        )

    def _get_vacation_state(self) -> str:
        main_vacation_sensor = self.cfg.away_state or self.cfg.vacation
        if not main_vacation_sensor and self.ADapi.entity_exists('input_boolean.vacation', namespace = self.HASS_namespace):
            main_vacation_sensor = 'input_boolean.vacation'

        # Set up listener for state changes
        if main_vacation_sensor:
            self.ADapi.listen_state(self._awayStateListen_Main, main_vacation_sensor,
                namespace=self.HASS_namespace)
            self.vacation_state = self.ADapi.get_state(main_vacation_sensor, namespace = self.HASS_namespace)  == 'on'
        return main_vacation_sensor

    def _setup_weather_sensors(self):
        self.ADapi.listen_event(self.weather_event, 'WEATHER_CHANGE', namespace=self.HASS_namespace)

    # --------------------------------------------------------------------------- #
    # Setup cars and chargers
    # --------------------------------------------------------------------------- #

    def _merge_config_with_persistent(
        self,
        cfg: dict,
        name: str,
        specs: List[tuple[str, str, str]],
        persistent_data,
    ) -> None:
        """ Precedence: config > persisted > autodiscovered entity `<domain>.<name><suffix>`. """

        namespace = cfg.get('namespace', self.HASS_namespace)

        for key, domain, suffix in specs:
            if key in cfg and cfg[key] is not None:
                set_validated(self.ADapi, persistent_data, key, cfg[key])
                continue

            elif self.ADapi.entity_exists(f"{domain}.{name}{suffix}", namespace = namespace):
                cfg[key] = str(f"{domain}.{name}{suffix}")
                setattr(persistent_data, key, cfg[key])
            else:
                self.ADapi.log(
                    f"Could not automatically find {key}: {domain}.{name}{suffix}  when setting up {name} in "
                    f"{namespace} namespace. Please update your configuration with the missing sensor.",
                    level = 'INFO'
                )

    def _update_persistence_from_cfg(self, cfg: dict, persistent_data, common_keys) -> None:
        if persistent_data:
            for key in common_keys:
                if key in cfg and cfg[key] is not None:
                    set_validated(self.ADapi, persistent_data, key, cfg[key])

    def _setup_vehicles(self) -> None:
        self._setup_tesla()
        self._setup_audi()
        self._setup_cars()
        self._setup_easee()
        self._link_cars_to_chargers()
        self._recreate_guest_sessions()
        self._restore_plug_links()
        self._purge_orphan_guest_queue_entries()
        self._purge_orphan_queue_entries()

    def _recreate_guest_sessions(self) -> None:
        """ A guest switch that is on at startup means a guest session was running when the app
            reloaded: recreate the guest car (stable id guest_<charger_id>) so the session survives.
            Runs after the persisted links are restored so the guest link is the one that wins, and
            before the orphan purge so the guest's own queue entry is kept. """

        for charger in self.all_chargers():
            guest_manager = getattr(charger, 'guest_manager', None)
            if guest_manager is not None:
                guest_manager.recreate_at_startup()

    def _restore_plug_links(self) -> None:
        """ A car under `cars:` or an Audi whose persisted link to an Easee was restored keeps its session
            (Easee.restore_link_at_startup). After the guests, so a recreated guest that took the charger wins. """

        for charger in self.all_chargers():
            restore = getattr(charger, 'restore_link_at_startup', None)
            if restore is not None:
                restore()

    def _purge_orphan_guest_queue_entries(self) -> None:
        """ Guest cars are not persisted but their queue entries are. After a restart a 'guest_<id>' entry
            without a Registry car would block findNextChargerToStart and take price slots. Only guest
            entries are purged; other unknown ids are left alone (lists are shared by reference). """

        def orphan_guest(vehicle_id) -> bool:
            return (
                isinstance(vehicle_id, str)
                and vehicle_id.startswith('guest_')
                and self.registry.get_car(vehicle_id) is None
            )

        removed = [item.vehicle_id for item in self.charging_scheduler.chargingQueue if orphan_guest(item.vehicle_id)]
        removed += [qid for qid in self._persistence.queueChargingList if orphan_guest(qid)]
        removed += [qid for qid in self._persistence.solarChargingList if orphan_guest(qid)]
        if not removed:
            return
        self.charging_scheduler.chargingQueue[:] = [
            item for item in self.charging_scheduler.chargingQueue if not orphan_guest(item.vehicle_id)
        ]
        self._persistence.queueChargingList[:] = [
            qid for qid in self._persistence.queueChargingList if not orphan_guest(qid)
        ]
        self._persistence.solarChargingList[:] = [
            qid for qid in self._persistence.solarChargingList if not orphan_guest(qid)
        ]
        self.ADapi.log(f"Removed guest entries without a car from the charge queues: {sorted(set(removed))}", level = 'INFO')

    def _purge_orphan_queue_entries(self) -> None:
        """ A car removed from the YAML, or whose id changed, would keep its queue entries, and an entry
            can block findNextChargerToStart for the other cars. Runs when all cars are loaded. Skipped
            while a car has no real id yet (integration not loaded): its entries would look unknown. """

        def orphan(vehicle_id) -> bool:
            return not str(vehicle_id).startswith('guest_') and self.registry.get_car(vehicle_id) is None

        if self._vehicle_id_missing:
            return
        queue = self.charging_scheduler.chargingQueue
        queue_lists = (self._persistence.queueChargingList, self._persistence.solarChargingList)
        removed = {item.vehicle_id for item in queue if orphan(item.vehicle_id)}
        for queue_list in queue_lists:
            removed.update(qid for qid in queue_list if orphan(qid))
        if not removed:
            return
        queue[:] = [item for item in queue if item.vehicle_id not in removed]
        for queue_list in queue_lists:
            queue_list[:] = [qid for qid in queue_list if qid not in removed]
        self.ADapi.log(f"Removed charge queue entries for cars that are no longer configured: {sorted(map(str, removed))}", level = 'INFO')

    def _setup_tesla(self) -> None:
        for cfg in self.args.get('tesla') or []:
            namespace = cfg.get('namespace', self.HASS_namespace)

            carName = cfg.get('charger') or cfg.get('car')
            if 'charger_sensor' in cfg and not carName:
                sensor_id = cfg['charger_sensor']
                carName = sensor_id.replace('binary_sensor.', '').replace('_charger', '')
            if not carName:
                self.ADapi.log(f"Skipping tesla entry {cfg} - no car or charger_sensor given", level = 'WARNING')
                continue

            persisted_car = self._persistence.car.get(carName)
            if not persisted_car:
                defaults = car_defaults(cfg)
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.car[carName] = CarData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = carName,
                                               specs = CAR_SPECS,
                                               persistent_data = self._persistence.car[carName])

            self._update_persistence_from_cfg(cfg = cfg,
                                              persistent_data = self._persistence.car[carName],
                                              common_keys = COMMON_CAR_KEYS)

            tesla_car = Tesla_car(
                api = self.ADapi,
                namespace = namespace,
                carName = carName,
                car_data = self._persistence.car[carName],
                charging_scheduler = self.charging_scheduler,
                wake_when_stale = car_option(self.ADapi, cfg, carName, 'wake_when_stale', True), # config only, see Car docstring
                unlink_grace_minutes = car_option(self.ADapi, cfg, carName, 'unlink_grace_minutes', STALE_DATA_MINUTES),
                refresh_when_due_minutes = car_option(self.ADapi, cfg, carName, 'refresh_when_due_minutes', DEFAULT_REFRESH_WHEN_DUE_MINUTES),
            )
            tesla_car.charge_error_minutes = car_option(self.ADapi, cfg, carName, 'charge_error_minutes', DEFAULT_CHARGE_ERROR_MINUTES)
            self.cars[tesla_car.vehicle_id] = tesla_car
            if tesla_car.vehicle_id == carName:
                self._vehicle_id_missing = True

            persisted_charger = self._persistence.charger.get(carName)
            if not persisted_charger:
                defaults = integrated_charger_defaults(cfg)
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.charger[carName] = ChargerData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = carName,
                                               specs = CHARGER_SPECS,
                                               persistent_data = self._persistence.charger.get(carName))

            tesla_charger = Tesla_charger(
                api = self,
                Car = tesla_car,
                namespace = namespace,
                charger = carName,
                charger_data = self._persistence.charger[carName],
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                recipients = self.recipients,
            )
            self.chargers[tesla_charger.charger_id] = tesla_charger

    def _setup_audi(self) -> None:
        for cfg in self.args.get('audi') or []:
            namespace = cfg.get('namespace', self.HASS_namespace)

            carName = cfg.get('car')
            if 'plug_state' in cfg and not carName:
                sensor_id = cfg['plug_state']
                carName = sensor_id.replace('binary_sensor.', '').replace('_plug_state', '')
            if not carName:
                self.ADapi.log(f"Skipping audi entry {cfg} - no car or plug_state given", level = 'WARNING')
                continue
            # 'plug_state' is the Audi name for the car's charger_sensor; make it win over autodiscovery
            # on every run, not only on the first (car_defaults) run.
            if cfg.get('plug_state') is not None and cfg.get('charger_sensor') is None:
                cfg['charger_sensor'] = cfg['plug_state']

            persisted_car = self._persistence.car.get(carName)
            if not persisted_car:
                # Audi: charger_sensor comes from 'plug_state'. The other sensors are found from AUDI_SPECS.
                defaults = car_defaults(cfg, charger_sensor_key = 'plug_state')
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.car[carName] = CarData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = carName,
                                               specs = AUDI_SPECS,
                                               persistent_data = self._persistence.car[carName])

            self._update_persistence_from_cfg(cfg = cfg,
                                              persistent_data = self._persistence.car[carName],
                                              common_keys = COMMON_CAR_KEYS)

            location_tracker = self._persistence.car[carName].location_tracker
            vehicle_id = None
            if location_tracker is not None:
                vehicle_id = self.ADapi.get_state(location_tracker,
                    namespace = namespace,
                    attribute = 'vin'
                )
            if vehicle_id is None:
                self.ADapi.log(
                    f"No VIN found for {carName} (location_tracker: {location_tracker}). Using '{carName}' as vehicle id.",
                    level = 'INFO'
                )
                vehicle_id = carName
                self._vehicle_id_missing = location_tracker is not None or self._vehicle_id_missing

            audi_car = Audi_car(
                api = self.ADapi,
                namespace = namespace,
                carName = carName,
                vehicle_id = vehicle_id,
                car_data = self._persistence.car[carName],
                charging_scheduler = self.charging_scheduler,
                wake_when_stale = car_option(self.ADapi, cfg, carName, 'wake_when_stale', True), # config only, see Car docstring
            )
            audi_car.charge_error_minutes = car_option(self.ADapi, cfg, carName, 'charge_error_minutes', DEFAULT_CHARGE_ERROR_MINUTES)
            self.cars[audi_car.vehicle_id] = audi_car

            # The charger reads its own copy of the config: the car merge above wrote the plug
            # binary_sensor into cfg['charger_sensor'], which must not become the charger's state
            # sensor (that is sensor.<car>_charging_state, config key 'charging_state').
            charger_cfg = {k: v for k, v in cfg.items() if k != 'charger_sensor'}
            if cfg.get('charging_state') is not None:
                charger_cfg['charger_sensor'] = cfg['charging_state']
            if cfg.get('charging_power') is not None and charger_cfg.get('charger_power') is None:
                charger_cfg['charger_power'] = cfg['charging_power']
            if charger_cfg.get('charger_switch') is None and cfg.get('plug_state') is not None:
                charger_cfg['charger_switch'] = cfg['plug_state']

            persisted_charger = self._persistence.charger.get(carName)
            if not persisted_charger:
                # charger_sensor: _charging_state, charger_switch: _plug_state, charger_power: _charging_power
                defaults = integrated_charger_defaults(charger_cfg)
                charger_cfg.update({k: v for k, v in defaults.items() if k not in charger_cfg})
                self._persistence.charger[carName] = ChargerData(**charger_cfg)

            self._merge_config_with_persistent(cfg = charger_cfg,
                                               name = carName,
                                               specs = AUDI_CHARGER_SPECS,
                                               persistent_data = self._persistence.charger.get(carName))

            self._update_persistence_from_cfg(cfg = charger_cfg,
                                              persistent_data = self._persistence.charger[carName],
                                              common_keys = COMMON_CHARGER_KEYS)

            charger_args = {k: cfg[k] for k in AUDI_CHARGER_ARGS if cfg.get(k) is not None}
            # Optional, not persisted: the "Charging mode" sensor (config key `charge_mode`), logged only.
            charge_mode_sensor = cfg.get('charge_mode')
            if charge_mode_sensor is None:
                candidate = f"{AUDI_CHARGE_MODE_SUFFIX[0]}.{carName}{AUDI_CHARGE_MODE_SUFFIX[1]}"
                if self.ADapi.entity_exists(candidate, namespace = namespace):
                    charge_mode_sensor = candidate
            audi_charger = Audi_charger(
                api = self,
                Car = audi_car,
                namespace = namespace,
                charger = carName,
                vehicle_id = vehicle_id,
                charger_data = self._persistence.charger[carName],
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                recipients = self.recipients,
                charge_mode_sensor = charge_mode_sensor,
                **charger_args
            )
            self.chargers[audi_charger.charger_id] = audi_charger

    def _setup_cars(self) -> None:
        for cfg in self.args.get('cars') or []:
            namespace = cfg.get("namespace", self.HASS_namespace)
            if not 'carName' in cfg:
                self.ADapi.log(f"Skipping car entry {cfg} - no carName given", level='WARNING')
                continue

            persisted_car = self._persistence.car.get(cfg['carName'])
            if not persisted_car:
                defaults = car_defaults(cfg)
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.car[cfg['carName']] = CarData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = cfg['carName'],
                                               specs = CAR_SPECS,
                                               persistent_data = self._persistence.car.get(cfg['carName']))

            self._update_persistence_from_cfg(cfg = cfg,
                                              persistent_data = self._persistence.car[cfg['carName']],
                                              common_keys = COMMON_CAR_KEYS)

            car = Car(
                api = self.ADapi,
                namespace = namespace,
                carName = cfg['carName'],
                vehicle_id = cfg['carName'],
                car_data = self._persistence.car[cfg['carName']],
                charging_scheduler = self.charging_scheduler,
                wake_when_stale = car_option(self.ADapi, cfg, cfg['carName'], 'wake_when_stale', True), # config only, see Car docstring
            )
            car.charge_error_minutes = car_option(self.ADapi, cfg, cfg['carName'], 'charge_error_minutes', DEFAULT_CHARGE_ERROR_MINUTES)
            self.cars[cfg['carName']] = car

            persisted_charger = self._persistence.charger.get(cfg['carName'])
            if not persisted_charger:
                defaults = charger_defaults(cfg, maxChargerAmpere = 32)
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.charger[cfg['carName']] = ChargerData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = cfg['carName'],
                                               specs = CHARGER_SPECS,
                                               persistent_data = self._persistence.charger.get(cfg['carName']))

            self._update_persistence_from_cfg(cfg = cfg,
                                              persistent_data = self._persistence.charger[cfg['carName']],
                                              common_keys = COMMON_CHARGER_KEYS)

            charger = Onboard_charger(
                api = self,
                Car = car,
                namespace = namespace,
                charger = cfg['carName'],
                charger_id = cfg['carName'],
                charger_data = self._persistence.charger[cfg['carName']],
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                recipients = self.recipients,
            )

            self.chargers[cfg['carName']] = charger

    def _setup_easee(self) -> None:
        for cfg in self.args.get('easee') or []:
            namespace = cfg.get('namespace', self.HASS_namespace)
            charger = cfg.get('charger')
            if 'charger_status' in cfg and not charger:
                sensor_id = cfg['charger_status']
                charger = sensor_id.replace('sensor.', '').replace('_status', '')
            if not charger:
                self.ADapi.log(f"Skipping easee entry {cfg} - no charger or charger_status given", level = 'WARNING')
                continue
            if 'current' in cfg and not 'charging_amps' in cfg:
                cfg['charging_amps'] = cfg['current']
            if 'status' in cfg and not 'charger_sensor' in cfg:
                cfg['charger_sensor'] = cfg['status']
            elif 'charger_status' in cfg and not 'charger_sensor' in cfg:
                # README documents `charger_status`; accept it as an alias of `status`.
                cfg['charger_sensor'] = cfg['charger_status']

            persisted_charger = self._persistence.charger.get(charger)
            if not persisted_charger:
                defaults = charger_defaults(cfg)
                cfg.update({k: v for k, v in defaults.items() if k not in cfg})
                self._persistence.charger[charger] = ChargerData(**cfg)

            self._merge_config_with_persistent(cfg = cfg,
                                               name = charger,
                                               specs = EASEE_SPECS,
                                               persistent_data = self._persistence.charger.get(charger))

            # Config only (not persisted): minutes the Easee must be 'disconnected' before a guest
            # session is ended. Default 12 (the 720 s the app always used).
            guest_remove_after_minutes = cfg.get('guest_remove_after_minutes', DEFAULT_GUEST_REMOVE_AFTER_MINUTES)
            try:
                guest_remove_after_minutes = int(guest_remove_after_minutes)
                if guest_remove_after_minutes < 1:
                    raise ValueError("below 1")
            except (ValueError, TypeError):
                self.ADapi.log(
                    f"{charger}: guest_remove_after_minutes '{cfg.get('guest_remove_after_minutes')}' is not a whole number "
                    f"of minutes >= 1. Using {DEFAULT_GUEST_REMOVE_AFTER_MINUTES}.",
                    level = 'WARNING'
                )
                guest_remove_after_minutes = DEFAULT_GUEST_REMOVE_AFTER_MINUTES

            # Config only: minutes after `completed` in which a guest that charges again is planned again, 0 = never.
            guest_resume_minutes = cfg.get('guest_resume_minutes', DEFAULT_GUEST_RESUME_MINUTES)
            try:
                guest_resume_minutes = int(guest_resume_minutes)
                if guest_resume_minutes < 0:
                    raise ValueError("below 0")
            except (ValueError, TypeError):
                self.ADapi.log(
                    f"{charger}: guest_resume_minutes '{cfg.get('guest_resume_minutes')}' is not a whole number >= 0. "
                    f"Using {DEFAULT_GUEST_RESUME_MINUTES}.",
                    level = 'WARNING'
                )
                guest_resume_minutes = DEFAULT_GUEST_RESUME_MINUTES

            # Config only: wake-up / force-update rounds (10 min apart) per cable event, 0 = no limit.
            link_max_rounds = cfg.get('link_max_rounds', DEFAULT_LINK_MAX_ROUNDS)
            try:
                link_max_rounds = int(link_max_rounds)
                if link_max_rounds < 0:
                    raise ValueError("below 0")
            except (ValueError, TypeError):
                self.ADapi.log(
                    f"{charger}: link_max_rounds '{cfg.get('link_max_rounds')}' is not a whole number >= 0. "
                    f"Using {DEFAULT_LINK_MAX_ROUNDS}.",
                    level = 'WARNING'
                )
                link_max_rounds = DEFAULT_LINK_MAX_ROUNDS

            # all_cars() is a live dict view: cars added later (guests) are visible to the Easee.
            easee = Easee(
                api = self,
                cars = self.all_cars(),
                namespace = namespace,
                charger = charger,
                charger_data = self._persistence.charger[charger],
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                recipients = self.recipients,
                guest_remove_after_minutes = guest_remove_after_minutes,
                link_max_rounds = link_max_rounds,
                guest_resume_minutes = guest_resume_minutes,
            )
            self.chargers[easee.charger_id] = easee

    def _link_cars_to_chargers(self) -> None:
        for car in self.all_cars():
            if car.car_data.connected_charger_id:
                charger = self.registry.get_charger(car.car_data.connected_charger_id)
                if charger is not None:
                    Registry.set_link(car, charger, startup = True)
            else:
                self._connect_car_and_charger(car, startup = True)

    # --------------------------------------------------------------------------- #
    # Setup heaters and switches
    # --------------------------------------------------------------------------- #

    def _to_time(self, value) -> dt_time | None:
        """ Converts '22:00:00' from the configuration to a time object. """
        if isinstance(value, dt_time):
            return value
        try:
            return dt_time.fromisoformat(str(value))
        except ValueError:
            self.ADapi.log(f"Not able to read {value} as a time. Use the format 'HH:MM:SS'.", level = 'WARNING')
            return None

    def _build_heater_block(
        self, cfg: dict, defaults: dict, entity: str, power_default: float, skip: Tuple[str, ...] = ()
    ) -> bool:
        """ owner: the settings of a heater entry follow the YAML at every start. The configuration is built
            from the defaults (what a new block gets) with the entry's keys on top, so a key removed from
            the entry goes back to its default. Learned and runtime data (HEATER_STATE_FIELDS) is copied
            from the saved block. A wrong value in the entry is ignored with a WARNING and the saved value
            (for a new block the default) is used. `skip`: fields not read from the entry.
            Stores the block and returns True when it is new or its configuration changed. """

        saved = self._persistence.heater.get(entity)
        block = HeaterBlock(**defaults)
        for key in HeaterBlock.model_fields:
            value = cfg.get(key)
            if key in HEATER_STATE_FIELDS or key in HEATER_CODE_FIELDS or key in skip or value is None:
                continue
            if key in ('turn_off_after', 'turn_off_before'):
                # A value that can not be read as a time: no automatic turn-off (WARNING from _to_time).
                setattr(block, key, self._to_time(value))
                continue
            if saved is not None:
                setattr(block, key, getattr(saved, key))
            set_validated(self.ADapi, block, key, value)
        self._apply_power(block, cfg, power_default, entity)
        if saved is None:
            self._persistence.heater[entity] = block
            return True

        for key in HEATER_STATE_FIELDS:
            setattr(block, key, getattr(saved, key))
        if saved.vacation_keep_off != block.vacation_keep_off:
            self.ADapi.log(
                f"{entity}: vacation_keep_off is now {block.vacation_keep_off} (saved: {saved.vacation_keep_off}).",
                level = 'INFO'
            )
        state = set(HEATER_STATE_FIELDS)
        changed = saved.model_dump(exclude = state) != block.model_dump(exclude = state)
        self._persistence.heater[entity] = block
        return changed

    def _ensure_sensor(
        self, heater_name: str, namespace: str, suffixes: List[str]
    ) -> Optional[str]:
        """
        Return the first existing sensor id that matches one of the supplied suffixes.
        If no sensor exists, return ``None``. """

        for suffix in suffixes:
            candidate = f"sensor.{heater_name}{suffix}"
            if self.ADapi.entity_exists(candidate, namespace=namespace):
                return candidate

        return None

    def _add_heater_missing(self, heater_cfg: dict, heater_name: str, namespace: str) -> bool:
        """ Finds the sensors the entry does not name. True when the heater has a consumption sensor. """

        consumption_sensor = heater_cfg.get("consumptionSensor")
        if not consumption_sensor:
            sensor_id = self._ensure_sensor(
                heater_name, namespace, ["_electric_consumption_w", "_electric_consumed_w"]
            )
            heater_cfg["consumptionSensor"] = sensor_id
            valid_consumption_sensor = sensor_id is not None
        else:
            valid_consumption_sensor = True

        kwh_sensor = heater_cfg.get("kWhconsumptionSensor")
        if not kwh_sensor:
            sensor_id = self._ensure_sensor(
                heater_name, namespace, ["_electric_consumption_kwh", "_electric_consumed_kwh"]
            )
            heater_cfg["kWhconsumptionSensor"] = sensor_id

        return valid_consumption_sensor

    def _apply_power(self, block, cfg: dict, default: float, entity: str) -> None:
        """ normal_power (W) is the `power` key from the YAML. It is not learned from the consumption
            sensor any more (learning only ever went up, and an old bug stored the sum of several heaters).
            Without `power` the default is used. """

        power = cfg.get('power')
        if power is not None:
            try:
                block.normal_power = float(power)
                return
            except (TypeError, ValueError):
                self.ADapi.log(f"{entity}: 'power' must be a number of watts, got {power}.", level = 'WARNING')
        block.normal_power = default
        self._missing_power.append(f"{entity} ({round(block.normal_power)} W)")

    def _warn_missing_power(self) -> None:
        if self._missing_power:
            self.ADapi.log(
                "Set 'power' (the heater's rated watts) for: " + ", ".join(self._missing_power) +
                ". Without it the default value in brackets is used.",
                level = 'WARNING'
            )
            self._missing_power = []

    def _setup_heaters(self, main_vacation_sensor) -> None:
        self._missing_power: list = []
        self._setup_climate_heaters(main_vacation_sensor)
        self._setup_cc_heaters(main_vacation_sensor)
        self._setup_heater_switches(main_vacation_sensor)

    def _setup_climate_heaters(self, main_vacation_sensor) -> None:
        if self.args.get('climate'):
            self.ADapi.log(
                "'climate:' heaters in ElectricalManagement are deprecated. Configure the climate in a "
                "ClimateCommander app and list that app under 'climate_commander:' (see README). "
                "'climate:' still works.",
                level = 'WARNING'
            )
        for heater_cfg in self.args.get('climate') or []:
            namespace = heater_cfg.get('namespace', self.HASS_namespace)
            heater_entity: str | None = heater_cfg.get('heater')

            if not heater_entity:
                self.ADapi.log(f"Skipping heater entry {heater_cfg} no heater given", level='WARNING')
                continue
            heater_name = heater_entity.replace('climate.', '')

            heater_options = heater_cfg.get('options') or []
            validConsumptionSensor = self._add_heater_missing(heater_cfg, heater_name, namespace)
            defaults: dict[str, Any] = {
                **heater_defaults(validConsumptionSensor, main_vacation_sensor, self.automate, self.recipients),
                'heater':                         heater_entity,
                'target_indoor_temp':             23,
                'target_heater_input':            heater_cfg.get('target_indoor_input'),
                'target_heater_temp':             23,
                'windowsensors':                  [],
                'daytime_savings':                [],
                'temperatures':                   [],
                'vacation_keep_off':              'vacation_keep_off' in heater_options,
            }
            print_save_hours = self._build_heater_block(heater_cfg, defaults, heater_entity, DEFAULT_CLIMATE_POWER)

            if 'print_save_hours' in heater_options:
                print_save_hours = True

            climate = Climate(
                api = self.ADapi,
                namespace = namespace,
                heater = heater_entity,
                heater_data = self._persistence.heater[heater_entity],
                electricalPriceApp = self.electricalPriceApp,
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                print_save_hours = print_save_hours,
                persist_callback = self._save_persistence,
            )
            self.heaters.append(climate)
            climate.out_temp = self._persistence.weather.out_temp

    # --------------------------------------------------------------------------- #
    # Climates controlled by ClimateCommander apps (`climate_commander:`)
    # --------------------------------------------------------------------------- #

    def _setup_cc_heaters(self, main_vacation_sensor) -> None:
        """ Each entry names a ClimateCommander app (`app`) and holds the energy keys. `climate` is
            only needed when that app still has several devices (old list style). If the app is not
            running yet and no `climate` is given, the entry is retried every CC_RETRY_SECONDS. """

        self._cc_main_vacation_sensor = main_vacation_sensor
        self._cc_pending: list = []
        self._cc_retries: int = 0
        for cc_cfg in self.args.get('climate_commander') or []:
            if not isinstance(cc_cfg, dict) or not cc_cfg.get('app'):
                self.ADapi.log(f"Skipping climate_commander entry {cc_cfg}: 'app' (the ClimateCommander app name) is missing.", level = 'WARNING')
                continue
            if not self._try_add_cc_heater(cc_cfg):
                self._cc_pending.append(cc_cfg)
        if self._cc_pending:
            self.ADapi.run_in(self._retry_cc_heaters, CC_RETRY_SECONDS)

    def _retry_cc_heaters(self, kwargs) -> None:
        self._cc_retries += 1
        self._cc_pending = [cfg for cfg in self._cc_pending if not self._try_add_cc_heater(cfg)]
        self._warn_missing_power()
        if not self._cc_pending:
            # Every entry is known now: drop the saved blocks of removed entries (kept while waiting).
            self._refresh_heaters()
            return
        if self._cc_retries < CC_MAX_RETRIES:
            self.ADapi.run_in(self._retry_cc_heaters, CC_RETRY_SECONDS)
            return
        for cfg in self._cc_pending:
            climate = cfg.get('climate') or cfg.get('heater')
            if climate and self._cc_app_running(cfg['app']):
                # owner: the app runs without this climate: it was removed from the app, so it is removed here
                # too (its saved block is dropped by _refresh_heaters below).
                self.ADapi.log(
                    f"ClimateCommander app '{cfg['app']}' has no device {climate}. Its climate_commander entry is ignored.",
                    level = 'WARNING'
                )
                continue
            self.ADapi.log(
                f"ClimateCommander app '{cfg['app']}' was not found. Add 'climate:' with the entity id to its "
                "climate_commander entry, or check the app name.",
                level = 'WARNING'
            )
        # Entries of apps that do not run stay unknown; the rest is settled.
        self._cc_pending = [cfg for cfg in self._cc_pending if not self._cc_app_running(cfg['app'])]
        self._refresh_heaters()

    def _cc_app_running(self, name) -> bool:
        app = self.ADapi.get_app(name)
        return app is not None and hasattr(app, 'get_device')

    def _drop_heater_block(self, entity: str) -> None:
        if self._persistence.heater.pop(entity, None) is not None:
            self.ADapi.log(f"{entity} is no longer configured. Its saved data is removed.", level = 'INFO')

    def _try_add_cc_heater(self, cc_cfg: dict) -> bool:
        """ Creates the ClimateCommanderHeater. False when the entity id is not known yet, or when the app is
            running without that device (it may still be starting; _retry_cc_heaters gives up later). """

        cc_cfg = dict(cc_cfg)   # do not change self.args
        heater_entity = cc_cfg.get('climate') or cc_cfg.get('heater')
        app_running = self._cc_app_running(cc_cfg['app'])
        device = self.ADapi.get_app(cc_cfg['app']).get_device(heater_entity) if app_running else None
        if device is not None:
            heater_entity = device.heater
            namespace = device.namespace
        elif heater_entity and not app_running:
            namespace = cc_cfg.get('namespace', self.HASS_namespace)
        else:
            return False
        if any(h.heater == heater_entity for h in self.heaters):
            self.ADapi.log(f"{heater_entity} is configured twice in ElectricalManagement. The second is skipped.", level = 'WARNING')
            return True

        saved = self._persistence.heater.get(heater_entity)
        # vacation and daytime_savings come from the device. Not found yet (app not running): keep the saved ones.
        vacation = self._cc_main_vacation_sensor
        if device is not None:
            if device.vacation_entity is not None:
                vacation = device.vacation_entity
            cc_cfg['daytime_savings'] = device.daytime_savings
        elif saved is not None:
            vacation = saved.vacation
            if cc_cfg.get('daytime_savings') is None:
                cc_cfg['daytime_savings'] = saved.daytime_savings
        heater_name = heater_entity.replace('climate.', '')
        validConsumptionSensor = self._add_heater_missing(cc_cfg, heater_name, namespace)
        defaults: dict[str, Any] = {
            **heater_defaults(validConsumptionSensor, vacation, self.automate, self.recipients),
            'heater':                         heater_entity,
            'cc_app':                         cc_cfg['app'],
            'daytime_savings':                [],
            # Windows, temperatures, notifications and vacation_keep_off belong to ClimateCommander
            'windowsensors':                  None,
        }
        print_save_hours = self._build_heater_block(
            cc_cfg, defaults, heater_entity, DEFAULT_CLIMATE_POWER, skip = ('windowsensors', 'vacation_keep_off')
        )
        block = self._persistence.heater[heater_entity]

        if 'print_save_hours' in (cc_cfg.get('options') or []):
            print_save_hours = True

        heater = ClimateCommanderHeater(
            api = self.ADapi,
            namespace = namespace,
            heater = heater_entity,
            heater_data = block,
            electricalPriceApp = self.electricalPriceApp,
            charging_scheduler = self.charging_scheduler,
            notify_app = self.notify_app,
            print_save_hours = print_save_hours,
            cc_app = cc_cfg['app'],
            cc_climate = cc_cfg.get('climate') or cc_cfg.get('heater'),
            persist_callback = self._save_persistence,
        )
        heater.out_temp = self._persistence.weather.out_temp
        self.heaters.append(heater)
        self.totalWattAllHeaters = self._total_heater_watts()
        if self._heater_runners_created:
            # Added after startup: start its runner and give it save/spend periods now
            self._start_heater_runner(heater)
            if self.electricalPriceApp.elpricestoday:
                self.ADapi.run_in(heater.heater_getNewPrices, 20)
        return True

    def _setup_heater_switches(self, main_vacation_sensor) -> None:
        for switch_cfg in self.args.get('heater_switches') or []:
            namespace = switch_cfg.get('namespace', self.HASS_namespace)
            heater_entity: str | None = switch_cfg.get('switch')

            if not heater_entity:
                self.ADapi.log(f"No switch found for heater switch {switch_cfg}", level='WARNING')
                continue
            heater_name = heater_entity.replace('switch.', '')

            switch_options = switch_cfg.get('options') or []
            validConsumptionSensor = self._add_heater_missing(switch_cfg, heater_name, namespace)
            defaults: dict[str, Any] = {
                **heater_defaults(validConsumptionSensor, main_vacation_sensor, self.automate, self.recipients),
                'daytime_savings':                [],
                'turn_off_after':                 '22:00:00',
                'turn_off_before':                '07:00:00',
                'vacation_keep_off':              'vacation_keep_off' in switch_options,
            }
            print_save_hours = self._build_heater_block(switch_cfg, defaults, heater_entity, DEFAULT_SWITCH_POWER)

            if 'print_save_hours' in switch_options:
                print_save_hours = True

            switch = On_off_switch(
                api = self.ADapi,
                namespace = namespace,
                heater = heater_entity,
                heater_data = self._persistence.heater[heater_entity],
                electricalPriceApp = self.electricalPriceApp,
                charging_scheduler = self.charging_scheduler,
                notify_app = self.notify_app,
                print_save_hours = print_save_hours,
                persist_callback = self._save_persistence,
            )
            self.heaters.append(switch)
            switch.out_temp = self._persistence.weather.out_temp

    # --------------------------------------------------------------------------- #
    # Startup scheduling
    # --------------------------------------------------------------------------- #

    def _schedule_startup(self) -> None:
        self._create_runners_handle = self.ADapi.run_in(self._create_runners, STARTUP_DELAY_SECONDS)
        # Same handle slot as the 12:30-15:30 retry chain, so only one chain runs at a time.
        self._price_retry_handle = self.ADapi.run_in(self._get_new_prices, STARTUP_DELAY_SECONDS)

    def _price_slot_seconds(self) -> float | None:
        """ Length of one price slot (3600 hourly / 900 in 15-minute mode) or None when the
            price app has no slots yet (typical right after a restart). """

        prices = self.electricalPriceApp.elpricestoday
        if not prices:
            return None
        item = prices[0]
        return (item.end - item.start).total_seconds()

    def _create_runners(self, kwargs):
        """ Schedule check for charging, electricity usage and electricity price.

            The per-minute/daily runners are created once. The heater runners need the price
            slot length; while the price app has no data this method re-arms itself every
            CREATE_RUNNERS_RETRY_SECONDS (max MAX_CREATE_RUNNERS_RETRIES) and then falls back
            to DEFAULT_SLOT_SECONDS so the heaters always get their periodic runner. """

        now = self.ADapi.datetime(aware = True)

        if not self._core_runners_created:
            self._core_runners_created = True
            if self.current_consumption_sensor is not None and self.accumulated_consumption_current_hour is not None:
                runtime = get_next_runtime_aware(startTime = now, offset_seconds = USAGE_RUNNER_OFFSET_SECONDS,
                                                 delta_in_seconds = USAGE_RUNNER_INTERVAL)
                self.ADapi.run_every(self.checkElectricalUsage, runtime, USAGE_RUNNER_INTERVAL)
            else:
                self.available_Wh = NO_SENSOR_AVAILABLE_WH # Set a trick fixed value since sensors are missing.
                runtime = get_next_runtime_aware(startTime = now, offset_seconds = 0, delta_in_seconds = QUEUE_RUNNER_INTERVAL)
                self.ADapi.run_every(self.checkChargingQueue, runtime, QUEUE_RUNNER_INTERVAL)
                # Without the sensors there is no per-minute runner, and an Easee and a Tesla's own charger
                # are checked every minute (Charger.check_unlinked).
                if any(isinstance(charger, (Easee, Tesla_charger)) for charger in self.all_chargers()):
                    runtime = get_next_runtime_aware(startTime = now, offset_seconds = USAGE_RUNNER_OFFSET_SECONDS,
                                                     delta_in_seconds = USAGE_RUNNER_INTERVAL)
                    self.ADapi.run_every(self._check_unlinked_chargers, runtime, USAGE_RUNNER_INTERVAL)

            self.ADapi.run_daily(self.dump_persistence_file, "14:30:00")
            # 00:03 is intentional: the prices valid from 00:00 are yesterday's "tomorrow" prices and
            # save/spend periods were already calculated at ~13:00-15:00. _get_new_prices only
            # recalculates heaters inside its own time window, see there.
            self.ADapi.run_daily(self._get_new_prices, "00:03:00")
            self.ADapi.run_daily(self._get_new_prices, "13:01:00")

        slot_seconds = self._price_slot_seconds()
        if slot_seconds is None:
            if self._create_runners_retries < MAX_CREATE_RUNNERS_RETRIES:
                self._create_runners_retries += 1
                if not self._warned_prices_not_ready:
                    self._warned_prices_not_ready = True
                    self.ADapi.log(
                        f"Electricity prices are not ready yet. Heater runners are postponed and retried every "
                        f"{CREATE_RUNNERS_RETRY_SECONDS} s (max {MAX_CREATE_RUNNERS_RETRIES} times).",
                        level = 'WARNING'
                    )
                cancel_timer_handler(ADapi = self.ADapi, handler = self._create_runners_handle, name = "create_runners")
                self._create_runners_handle = self.ADapi.run_in(self._create_runners, CREATE_RUNNERS_RETRY_SECONDS)
                return
            self.ADapi.log(
                f"Electricity prices still not available after {MAX_CREATE_RUNNERS_RETRIES} retries. "
                f"Using a {DEFAULT_SLOT_SECONDS} s slot length for heater runners.",
                level = 'WARNING'
            )
            slot_seconds = DEFAULT_SLOT_SECONDS

        self._create_runners_handle = None
        if self._heater_runners_created:
            return
        self._heater_runners_created = True

        duration = slot_seconds
        runtime_switch = get_next_runtime_aware(startTime = now, offset_seconds = 1, delta_in_seconds = duration)
        interval = min(duration, CLIMATE_RUNNER_MAX_INTERVAL)
        runtime_climate = get_next_runtime_aware(startTime = now, offset_seconds = 1, delta_in_seconds = interval)

        self._heater_runner_times = (runtime_climate, interval, runtime_switch, duration)
        for heater in self.heaters:
            self._start_heater_runner(heater)

    def _start_heater_runner(self, heater) -> None:
        """ Periodic heater_setNewValues: climates every min(slot, 15 min), switches every slot. """

        runtime_climate, interval, runtime_switch, duration = self._heater_runner_times
        if isinstance(heater, (Climate, ClimateCommanderHeater)):
            self.ADapi.run_every(heater.heater_setNewValues, runtime_climate, interval)
        else:
            self.ADapi.run_every(heater.heater_setNewValues, runtime_switch, duration)

    # Finished initialization.

    def terminate(self) -> None:
        """ Writes charger and car data to persisten storage before terminating app """

        if hasattr(self, "_persistence"):
            dump_persistence(self.json_path, self._persistence)

    def dump_persistence_file(self, kwargs) -> None:
        """ Writes charger and car data to persisten storage daily """

        if hasattr(self, "_persistence"):
            dump_persistence(self.json_path, self._persistence)

    def _save_persistence(self) -> None:
        """ Writes the persistence file right after learned data changed (small file, cheap). """

        if hasattr(self, "_persistence"):
            dump_persistence(self.json_path, self._persistence)

    def all_cars(self) -> Iterable[Car]:
        """ Returns iterable car list """

        return self.cars.values()

    def add_car(self, car: Car) -> None:
        """Add a guest car to the system """

        self.cars[car.vehicle_id] = car

    def remove_car(self, vehicle_id: str) -> None:
        """Remove a guest car from the system """

        self.charging_scheduler.removeFromQueue(vehicle_id = vehicle_id)
        self.charging_scheduler.removeFromCharging(vehicle_id)
        self._persistence.queueChargingList[:] = [
            qid for qid in self._persistence.queueChargingList
            if qid != vehicle_id
        ]
        self._persistence.solarChargingList[:] = [
            qid for qid in self._persistence.solarChargingList
            if qid != vehicle_id
        ]

        self.cars.pop(vehicle_id, None)
        self.registry.unregister_car(vehicle_id)

    def all_cars_connected(self) -> Iterable[Car]:
        """ Yield only cars that are actually connected and have a charger """

        return (
            car
            for car in self.cars.values()
            if car.isConnected() and car.connected_charger is not None
    )

    def all_chargers(self) -> Iterable[Charger]:
        """ Returns iterable charger list """

        return self.chargers.values()

    def _connect_car_and_charger(self, car, startup:bool = False) -> None:
        """ Finds charger that car is connected to. startup: called while the app starts; it only
            selects the log line of the link (Registry._log_link). """

        if car.isConnected():
            ChargingState = car.getCarChargerState()
            if ChargingState == 'NoPower':
                for charger in self.all_chargers():
                    if (
                        charger.connected_vehicle is None
                        and charger.getChargingState() in ('Stopped', 'awaiting_start')
                    ):
                        charger.findCarConnectedToCharger()

            elif ChargingState != 'Disconnected':
                if car.onboard_charger is not None:
                    Registry.set_link(car, car.onboard_charger, startup = startup)
                else:
                    for charger in self.all_chargers():
                        if (
                            charger.connected_vehicle is None
                            and charger._guest_car == car
                        ):
                            Registry.set_link(car, charger, startup = startup)

    def _get_new_prices(self, kwargs) -> None:
        """ Fetches new prices and finds charge time.

            Runs at startup (+60 s), 00:03 and 13:01. Between 12:30 and 15:30 it re-arms itself every
            PRICE_RETRY_SECONDS until tomorrow's prices are valid; one stored handle keeps a single
            retry chain alive. Heaters only get new save/spend periods when tomorrow is valid or in
            the 00:05-12:50 window, so the 00:03 run does not recalculate what was found at ~13:00. """

        self.charging_scheduler.schedule_info_update()

        if (
            not self.electricalPriceApp.tomorrow_valid
            and self.ADapi.now_is_between('12:30:00', '15:30:00')
        ):
            cancel_timer_handler(ADapi = self.ADapi, handler = self._price_retry_handle, name = "price retry")
            self._price_retry_handle = self.ADapi.run_in(self._get_new_prices, PRICE_RETRY_SECONDS)
            return # Wait until prices tomorrow is valid

        for heater in self.heaters:
            if (
                self.electricalPriceApp.tomorrow_valid # if tomorrows prices are found
                or self.ADapi.now_is_between('00:05:00', '12:50:00') # Before tomorrow prices are expected
            ):
                self.ADapi.run_in(heater.heater_getNewPrices, delay = 20, random_start = 1, random_end = 2)

        if self.electricalPriceApp.tomorrow_valid:
            for car in self.all_cars_connected():
                self.ADapi.run_in(car.findNewChargeTimeAt, 140)

        self.ADapi.run_in(self.calculateIdleConsumption, 120)
        self.ADapi.run_in(self._run_find_consumption_after_turned_back_on, 620)

        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkIdleConsumption_Handler, name = "log"):
            self.checkIdleConsumption_Handler = None

        if (
            not self.vacation_state
            and self.ADapi.now_is_between('00:00:00', '03:30:00')
            and not self._persistence.queueChargingList
        ):
            self.checkIdleConsumption_Handler = self.ADapi.run_at(self.logIdleConsumption, "04:30:01")

    def checkChargingQueue(self, kwargs) -> None:
        """ Handels charging start and stop when no consumption sensors is configured """

        now = self.ADapi.datetime(aware = True)
        minute = now.minute

        if minute == 0:
            self._check_charging_this_hour()

        self._check_queue_charging_list(charging_list = self._persistence.queueChargingList,
                                        check_if_charging_time = True,
                                        available_Wh = self.available_Wh)

    def _check_unlinked_chargers(self, kwargs = None) -> None:
        """ Every minute: chargers that can charge with no car linked check for that, and a Tesla's own
            charger links its car back and asks it for data when it is due with no charging state.
            Then the charge error watch (option `notify_charge_error`). """

        for charger in self.all_chargers():
            # One charger that fails must not stop the other chargers or the kWh check.
            try:
                charger.check_unlinked()
            except Exception as e:
                self.ADapi.log(f"{charger.charger} could not check for a missing car link: {e}", level = 'ERROR')
        self._check_charge_errors()

    def _check_charge_errors(self) -> None:
        """ Option `notify_charge_error`: one critical notification per car that the app keeps trying to
            start but that does not charge (Car.charge_error_check). Guest cars are left out. """

        if not self.notify_charge_error:
            return
        for car in list(self.all_cars()):
            if getattr(car, 'is_guest', False):
                continue
            try:
                facts = car.charge_error_check()
            except Exception as e:
                self.ADapi.log(f"{car.carName} could not check for a charge error: {e}", level = 'ERROR')
                continue
            if facts:
                self._notify_charge_error(facts)

    def _notify_charge_error(self, facts:dict) -> None:
        """ The car does not answer the start commands. The notification is critical by default; with an
            agent gateway the agent may send it critical, as a normal notification, or skip it, and may
            give its own text. """

        state = facts['car_state'] or facts['charger_state']
        message = (
            f"{facts['car']} is not charging. Charging was started {facts['minutes_trying']} minutes ago, "
            f"but the car still reports {state}. Try to unplug the cable and plug it in again."
        )
        self.ADapi.log(message, level = 'WARNING')
        self._ask_agent(
            kind = 'charge_error',
            context = dict(facts, message = message),
            choices = list(CHARGE_ERROR_CHOICES),
            default = 'notify_critical',
            on_decision = self._charge_error_decided,
            message = message,
        )

    def _charge_error_decided(self, decision:str, extra:dict, message:str) -> None:
        if decision == 'skip':
            self.ADapi.log(f"Charge error notification skipped by the agent: {extra.get('reason') or 'no reason given'}", level = 'INFO')
            return
        text = extra.get('message') if isinstance(extra.get('message'), str) and extra.get('message') else message
        if self.notify_app is None:
            self.ADapi.log(f"No notify app: charge error notification not sent: {text}", level = 'WARNING')
            return
        critical = decision == 'notify_critical'
        self.notify_app.send_notification(
            message = text,
            message_title = "Charging error",
            message_recipient = list(self.recipients or []),
            also_if_not_home = False,
            # The payload is sent as well: a notify app that does not know `critical` still gets it.
            data = critical_notification_data() if critical else {'clickAction': 'noAction'},
            **({'critical': True} if critical else {}),
        )

    def _ask_agent(self, kind:str, context:dict, choices:list, default:str, on_decision, **kwargs) -> None:
        """ Asks the agent gateway app (`agent_gateway`) to decide between `choices`; `on_decision(decision,
            extra, **kwargs)` then runs in this app's thread. Only decisions that need an agent come here;
            normal notifications go straight to notify_app.

            Gateway API (the gateway is its own app, like notify_app):
                gateway.request(source, kind, context, choices, default, callback)
            returns at once; the gateway calls callback(decision, extra) once, with `default` when its agent
            does not answer within the gateway's timeout. A decision that is not in `choices` counts as
            `default`; `extra` is a dict (e.g. 'message' for a new text, 'reason').
            Without a gateway, when it is not running or the call raises: `default` at once. If the gateway
            never calls back, `default` is used after AGENT_GATEWAY_SAFETY_MINUTES. """

        request_id = uuid.uuid4().hex
        self._agent_requests[request_id] = dict(
            on_decision = on_decision, kwargs = kwargs, choices = list(choices), default = default,
            safety = None,
        )
        name = getattr(self, 'agent_gateway_name', None)
        gateway = self.ADapi.get_app(name) if name else None
        if name and gateway is None:
            self.ADapi.log(f"agent_gateway '{name}' is not running. Using '{default}' for {kind}.", level = 'WARNING')
        if gateway is not None:
            self._agent_requests[request_id]['safety'] = self.ADapi.run_in(
                self._agent_decision, AGENT_GATEWAY_SAFETY_MINUTES * 60,
                request_id = request_id, decision = default, extra = {'reason': 'no answer from the agent gateway'},
            )
            def callback(decision, extra = None, _rid = request_id):
                # Called from the gateway's thread: hand over to this app's thread.
                self.ADapi.run_in(self._agent_decision, 0,
                    request_id = _rid, decision = decision, extra = extra if isinstance(extra, dict) else {})
            try:
                gateway.request(
                    source = self.name,
                    kind = kind,
                    context = context,
                    choices = list(choices),
                    default = default,
                    callback = callback,
                )
                return
            except Exception as e:
                self.ADapi.log(f"agent_gateway '{name}' failed ({e}). Using '{default}' for {kind}.", level = 'WARNING')
                cancel_timer_handler(ADapi = self.ADapi, handler = self._agent_requests[request_id]['safety'], name = 'agent_gateway')
        self._agent_decision({'request_id': request_id, 'decision': default, 'extra': {}})

    def _agent_decision(self, kwargs) -> None:
        pending = self._agent_requests.pop(kwargs.get('request_id'), None)
        if pending is None:
            return      # answered already (a second callback, or the safety timer after the answer)
        if pending['safety'] is not None:
            cancel_timer_handler(ADapi = self.ADapi, handler = pending['safety'], name = 'agent_gateway')
        decision = kwargs.get('decision')
        if decision not in pending['choices']:
            decision = pending['default']
        pending['on_decision'](decision, kwargs.get('extra') or {}, **pending['kwargs'])

    def _start_new_month(self, month: int) -> None:
        """ Back to the configured max kWh goal of `month` and empty top-3 hours. """

        usage = self._persistence.max_usage
        goal = self.cfg.goal_for_month(month)
        self.ADapi.log(f"New month: max kWh usage during one hour is {goal} (was {usage.max_kwh_usage_pr_hour}).", level = 'INFO')
        usage.max_kwh_usage_pr_hour = goal
        usage.topUsage = [0, 0, 0]
        usage.month = month
        self._save_persistence()

    def checkElectricalUsage(self, kwargs) -> None:
        """ Calculate and ajust consumption to stay within kWh limit.
            Start and stops charging when time to charge """

        self._check_unlinked_chargers()

        now = self.ADapi.datetime(aware = True)
        minute = now.minute
        # Monthly reset of the learned max kWh/h and top-3 hours, on the first run of a new month.
        if self._persistence.max_usage.month != now.month:
            self._start_new_month(now.month)
            return

        self._get_current_consumption()
        self._get_accumulated_kWh()

        self.current_production = self._get_sensor_value(self.current_production_sensor)
        self.production_kWh = self._get_sensor_value(self.accumulated_production_current_hour)

        self.max_target_kWh_buffer = self._calc_max_target_kWh_buffer(now)
        self.projected_kWh_usage = self._calc_projected_kWh_usage(now)
        self.available_Wh = self._calc_available_Wh(now)

        # Substract more buffer from available Wh depending on time
        sub_wh = 0

        if now.hour in self._persistence.high_consumption.high_consumption_hours:
            calculation_factor = 60 - minute
            if calculation_factor > HIGH_CONSUMPTION_MAX_FACTOR_MINUTES:
                calculation_factor = HIGH_CONSUMPTION_MAX_FACTOR_MINUTES
            sub_wh = calculation_factor * 10 * self._persistence.max_usage.max_kwh_usage_pr_hour
            self.available_Wh -= sub_wh
            self.max_target_kWh_buffer -= (sub_wh / 10000)
        self._dispatch_decision()

    def _cond_over_target(self) -> bool:
        return (
            self.projected_kWh_usage + self.accumulated_kWh >
            self._persistence.max_usage.max_kwh_usage_pr_hour - self.buffer
            or self.max_target_kWh_buffer < 0
        )

    def _cond_heaters_reduced(self) -> bool:
        return bool(self.heatersRedusedConsumption)

    def _cond_prod_gt_cons(self) -> bool:
        return self.accumulated_kWh <= self.production_kWh and self.projected_kWh_usage < 0

    def _cond_cons_gt_prod_solar_off(self) -> bool:
        return (
            (self.accumulated_kWh > self.production_kWh or self.projected_kWh_usage > 0)
            and self.solar_producing_change_to_zero
        )

    def _cond_under_target(self) -> bool:
        return (
            self.projected_kWh_usage + self.accumulated_kWh <
            self._persistence.max_usage.max_kwh_usage_pr_hour - self.buffer
            and self.max_target_kWh_buffer > 0
            and not self.houseIsOnFire
        )

    def _dispatch_decision(self) -> None:
        for dec in self._decision_table:
            if dec.predicate():
                dec.action()
                break

    def _build_decision_table(self) -> list[Decision]:
        """ Order matters: the first true predicate wins. """
        return [
            Decision("over_target",            self._cond_over_target,            self._act_over_target),
            Decision("heaters_reduced",        self._cond_heaters_reduced,        self._act_heaters_reduced),
            Decision("prod_gt_cons",           self._cond_prod_gt_cons,           self._act_prod_gt_cons),
            Decision("cons_gt_prod_solar_off", self._cond_cons_gt_prod_solar_off, self._act_cons_gt_prod_solar_off),
            Decision("under_target",           self._cond_under_target,           self._act_under_target),
        ]

    def _accumulated_not_reset_at_hour_start(self, now) -> bool:
        """ T2: the usage runner fires at hh:00:05, so at minute 0 a sensor that has reset for the new
            hour can hold at most about one minute of consumption, i.e. max_kwh/60 kWh even when drawing
            the full hourly cap. A reading above twice that at minute 0 means the accumulated sensor still
            shows the previous hour's total, and the projected figures based on it are not plausible. """

        return (
            now.minute == 0
            and self.accumulated_kWh > 2 * self._persistence.max_usage.max_kwh_usage_pr_hour / 60
        )

    def _act_over_target(self) -> None:
        """ Current consuption is on it's way to go over max kWh usage pr hour. Redusing electricity usage """

        now = self.ADapi.datetime(aware = True)
        minute = now.minute
        remaining_minute = 60 - minute
        reduce_Wh:float = 0.0


        if self.available_Wh > OVER_TARGET_WAIT_ABOVE_WH and not self.heatersRedusedConsumption:
            if self.max_target_kWh_buffer > 0 and remaining_minute > OVER_TARGET_WAIT_REMAINING_MINUTES:
                return
            if self.max_target_kWh_buffer > OVER_TARGET_WAIT_BUFFER_KWH and minute < OVER_TARGET_WAIT_BEFORE_MINUTE:
                return

        # Charger reduction is skipped at minute 0 while the accumulated sensor has not reset yet
        # (heater reduction is already protected by the HEATER_REDUCTION_FROM_MINUTE guard below).
        skip_charger_reduction = self._accumulated_not_reset_at_hour_start(now)

        if self._update_ChargingQueue(charging_list = self._persistence.queueChargingList):
            reduce_Wh, self.available_Wh = self._get_heaters_reduced_previous_consumption(avail = self.available_Wh)

            if reduce_Wh + self.available_Wh < 0 and not skip_charger_reduction:
                reduce_Wh, self.available_Wh = self._reduce_charging_ampere(reduce_Wh = reduce_Wh,
                                                                            available_Wh = self.available_Wh,
                                                                            charging_list = self._persistence.queueChargingList)

        if reduce_Wh + self.available_Wh > 0:
            # Reduced enough
            return

        if minute < HEATER_REDUCTION_FROM_MINUTE:
            return

        if self._reduce_heating():
            return

        if self.available_Wh < STOP_CHARGERS_BELOW_WH and minute > STOP_CHARGERS_AFTER_MINUTE:
            if (
                (self._persistence.max_usage.max_kwh_usage_pr_hour
                + (self.max_target_kWh_buffer * (60 / remaining_minute)))*1000
                - self.current_consumption
                < STOP_CHARGERS_PROJECTED_OVER_WH
            ):
                if self.pause_charging:
                    if self._stop_chargers_due_to_overconsumption():
                        return

                if self.current_consumption > (self._persistence.max_usage.max_kwh_usage_pr_hour * 1000):
                    self.checkHighUsage()

                if self.notify_overconsumption:
                    self._notify_overconsumption(hour = now.hour)


    def _act_heaters_reduced(self) -> None:
        """ Reduce charging speed to turn heaters back on """

        self.notify_about_overconsumption = False

        reduce_Wh, self.available_Wh = self._get_heaters_reduced_previous_consumption(avail = self.available_Wh)

        if (
            self._update_ChargingQueue(charging_list = self._persistence.queueChargingList)
            and reduce_Wh + self.available_Wh < 0
        ):
            reduce_Wh, self.available_Wh = self._reduce_charging_ampere(reduce_Wh = reduce_Wh,
                                                                        available_Wh = self.available_Wh,
                                                                        charging_list = self._persistence.queueChargingList)

    def _act_prod_gt_cons(self) -> None:
        """ Production is higher than consumption.
            Only reached when no heaters are reduced ("heaters_reduced" is tested first). """

        # TODO: Not tested with actual data.
        self.notify_about_overconsumption = False
        self.solar_producing_change_to_zero = True

        overproduction_Wh:float = self.current_production - self.current_consumption
        for heater in self.heaters:
            if heater.isSaveState:
                heater.removeSaveState()
                overproduction_Wh -= heater.heater_data.prev_consumption
                if overproduction_Wh > -100:
                    return

        if self._persistence.queueChargingList:
            success = self._check_queue_charging_list(charging_list = self._persistence.queueChargingList,
                                            check_if_charging_time = True,
                                            available_Wh = self.available_Wh + overproduction_Wh)
            if success:
                return
        else:
            success = self._check_queue_charging_list(charging_list = self._persistence.solarChargingList,
                                            check_if_charging_time = False,
                                            available_Wh = overproduction_Wh)
            if success:
                return

        if len(self.charging_scheduler.chargingQueue) == 0:
            # Check if any car has charging limit below preferred limit
            for car in self.all_cars_connected():
                if car.car_data.pref_charge_limit > car.car_data.current_charge_limit:
                    car.changeChargeLimit(car.car_data.pref_charge_limit)
                    self._persistence.solarChargingList.append(car.vehicle_id)
                    car.charging_on_solar = True
                    return

        # Set spend in heaters
        for heater in self.heaters:
            heater.heater_data.prev_consumption, valid_consumption = heater.get_heater_consumption()
            if (
                heater.heater_data.prev_consumption < 100
                and not heater.increase_now
                and heater.heater_data.normal_power < overproduction_Wh
            ):
                heater.setIncreaseState()
                overproduction_Wh -= heater.heater_data.normal_power
            if overproduction_Wh < 100:
                return

    def _act_cons_gt_prod_solar_off(self) -> None:
        """ Consumption is higher than production """

        # TODO: Not tested with actual data.
        self.notify_about_overconsumption = False

        overproduction_Wh:float = self.current_production - self.current_consumption

        # Remove spend in heaters
        for heater in self.heaters:
            if overproduction_Wh > 0:
                return
            if heater.increase_now:
                heater.setPreviousState()
                overproduction_Wh += heater.heater_data.normal_power

        overproduction_Wh, available_Wh = self._reduce_charging_ampere(reduce_Wh = overproduction_Wh,
                                                         available_Wh = 0,
                                                         charging_list = self._persistence.solarChargingList)
        if overproduction_Wh > -300:
            # production is to low -> stop and reset.
            to_remove = set()
            for queue_id in reversed(self._persistence.solarChargingList):
                car = self.registry.get_car(queue_id)
                if car is None or car.connected_charger is None:
                    continue

                if car.connected_charger.getChargingState() == "Charging":
                    overproduction_Wh += (
                        car.connected_charger.charger_data.ampereCharging * car.connected_charger.charger_data.voltPhase
                    )
                    car.charging_on_solar = False
                    car.changeChargeLimit(car.car_data.old_charge_limit)
                    car.stopChargingCar()
                    to_remove.add(queue_id)

                if overproduction_Wh > 0:
                    break

            self._persistence.solarChargingList = [
                qid for qid in self._persistence.solarChargingList
                if qid not in to_remove
            ]

        if not self._persistence.solarChargingList:
            self.solar_producing_change_to_zero = False

    def _act_under_target(self) -> None:
        """ Consumption is below max target """
        now = self.ADapi.datetime(aware = True)
        remaining_minute = 60 - now.minute

        # Increase charging speed or add another charger if time to charge
        self.notify_about_overconsumption = False
        if remaining_minute > UNDER_TARGET_MIN_REMAINING_MINUTES:
            if (
                self.available_Wh < UNDER_TARGET_MIN_AVAILABLE_WH
                or self.max_target_kWh_buffer < UNDER_TARGET_MIN_BUFFER_KWH
                or now - self.lastTimeHeaterWasReduced < UNDER_TARGET_HEATER_REDUCED_COOLDOWN
            ):
                return
        elif remaining_minute <= UNDER_TARGET_LAST_MINUTES:
            if self.accumulated_kWh < 1:
                return
        self._check_queue_charging_list(charging_list = self._persistence.queueChargingList,
                                        check_if_charging_time = True,
                                        available_Wh = self.available_Wh)

    def _check_queue_charging_list(self, charging_list, check_if_charging_time, available_Wh) -> bool:
        """ Updates queueChargingList and increases chargingspeed """

        now = self.ADapi.datetime(aware = True)
        remaining_minute = 60 - now.minute
        next_vehicle_id = False
        to_remove = set()

        for queue_id in charging_list:
            car = self.registry.get_car(queue_id)
            if car is None:
                continue

            car_connected_to_charger = True
            ChargingState = car.getCarChargerState()
            if ChargingState == 'Disconnected' and car.external_charger_holds_car():
                # A Tesla paused by the external charger reports Disconnected with the cable still in. The
                # charger it is linked to decides here; the car's unlink grace period handles a car that left.
                ChargingState = car.connected_charger.getChargingState()
            elif ChargingState == 'Charging' and car.paused_on_external_charger():
                # The charger decides here too: it is started in charging time and else left paused.
                ChargingState = 'awaiting_start'
            if car.connected_charger is None or not ChargingState:
                # An unlinked car now reports its OWN state (getCarChargerState no longer returns
                # False without a charger). It must not enter the charger branches below, which
                # all use car.connected_charger; it goes to the free-charger search at the end,
                # exactly as it did when the state read was False. None / '' end up here too.
                car_connected_to_charger = False
            elif ChargingState in ('Complete', 'Disconnected'):
                to_remove.add(queue_id)
                self.charging_scheduler.removeFromCharging(car.vehicle_id)
                car.connected_charger._CleanUpWhenChargingStopped()
                if (
                    len(self.charging_scheduler.chargingQueue) == 0 and
                    not self.vacation_state and
                    self.ADapi.now_is_between('01:00:00', '05:00:00')
                ):
                    if self.charging_scheduler.findNextChargerToStart(check_if_charging_time = check_if_charging_time) is None:
                        if self.ADapi.now_is_between('01:00:00', '04:00:00'):
                            if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkIdleConsumption_Handler, name = "log"):
                                self.checkIdleConsumption_Handler = None
                            self.checkIdleConsumption_Handler = self.ADapi.run_at(self.logIdleConsumption, "04:30:01")
                        else:
                            self.ADapi.run_in(self.logIdleConsumption, 30)
                    elif self._should_start_next_charging(vehicle_id = car.vehicle_id):
                        next_vehicle_id = True

            elif ChargingState in ('Stopped', 'awaiting_start'):

                if (
                    self.charging_scheduler.isChargingTime(vehicle_id = car.vehicle_id) and
                    available_Wh > START_CHARGING_MIN_AVAILABLE_WH or
                    not check_if_charging_time
                ):
                    self._start_charging_from_chargeQueue(vehicle_id = car.vehicle_id,
                                                            remaining_minute = remaining_minute)

                    return True
                elif not car.dontStopMeNow():
                    to_remove.add(queue_id)
                    self.charging_scheduler.removeFromCharging(car.vehicle_id)

            elif ChargingState == 'Charging':
                if not check_if_charging_time:
                    car.charging_on_solar = True
                if (len(self.charging_scheduler.chargingQueue) > len(charging_list) and
                    self._should_start_next_charging(vehicle_id = car.vehicle_id)
                ):
                    next_vehicle_id = True
                else:
                    next_vehicle_id = False

                    if not car.isChargingAtMaxAmps():
                        self._increase_charging_ampere(car, available_Wh)
                        return True

            elif (
                car.connected_charger is not car.onboard_charger
                and ChargingState == 'NoPower'
            ):
                if car.connected_charger.getChargingState() != 'Charging':
                    self._start_charging_from_chargeQueue(vehicle_id = car.vehicle_id,
                                                            remaining_minute = remaining_minute)
                    return True

            else:
                if (
                    car.connected_charger is car.onboard_charger
                    and ChargingState == 'NoPower'
                ):
                    if (
                        not check_if_charging_time
                        or self.charging_scheduler.isChargingTime(vehicle_id = car.vehicle_id)
                    ):
                        # Only wake (data update / WAKE_UP) when it is time to charge, and at most once per
                        # refresh interval: the link to the car's own charger is kept on NoPower, so this
                        # branch can now run for as long as the car reports it.
                        if car.due_refresh_allowed():
                            car.wakeMeUp()
                    for charger in self.all_chargers():
                        if (
                            charger.connected_vehicle is None
                            and charger.getChargingState() in ('Stopped', 'awaiting_start')
                        ):
                            charger.findCarConnectedToCharger()
                else:
                    car_connected_to_charger = False

            if not car.isConnected():
                to_remove.add(queue_id)
                self.charging_scheduler.removeFromCharging(car.vehicle_id)
                car._handleChargeCompletion()

            elif not car_connected_to_charger:
                for charger in self.all_chargers():
                    if charger.connected_vehicle is None:
                        charger.findCarConnectedToCharger()

        charging_list[:] = [
            qid for qid in charging_list
            if qid not in to_remove
        ]

        self.find_next_charger_counter += 1
        if next_vehicle_id or self.find_next_charger_counter > FIND_NEXT_CHARGER_EVERY_N_CHECKS and not charging_list:
            self._update_ChargingQueue(charging_list = charging_list)
            self.find_next_charger_counter = 0
            if (
                next_vehicle_id or
                (available_Wh > START_NEXT_CHARGER_MIN_AVAILABLE_WH and
                self.charging_scheduler.isChargingTime())
            ):
                return self._find_next_charger_to_start(queue_list = charging_list,
                                                        check_if_charging_time = check_if_charging_time)
        return False


    # Functions for consumption calculation

    def _get_current_consumption(self) -> None:
        try:
            self.current_consumption = float(self.ADapi.get_state(self.current_consumption_sensor,
                namespace = self.HASS_namespace))
        except (TypeError, ValueError):
            self.current_consumption, heater_consumption = self.get_idle_and_heater_consumption()
            if self.current_consumption is None:
                self.current_consumption = 2000.0
            if heater_consumption is None:
                heater_consumption = 0.0
            self.current_consumption *= self._persistence.max_usage.calculated_difference_on_idle

            for heater in self.heaters:
                if heater.heater_data.validConsumptionSensor:
                    try:
                        self.current_consumption += float(self.ADapi.get_state(heater.heater_data.consumptionSensor,
                            namespace = heater.namespace))
                    except (TypeError, ValueError):
                        self.current_consumption += heater_consumption / len(self.heaters)
            for car in self.all_cars_connected():
                if car.getCarChargerState() == 'Charging':
                    try:
                        self.current_consumption += car.connected_charger.charger_data.ampereCharging * car.connected_charger.charger_data.voltPhase
                    except (TypeError, ValueError):
                        self.ADapi.log(
                            f"Not able to get charging info when current consumption is unavailable from {type(car.connected_charger).__name__}",
                            level = 'WARNING'
                        )

    def _get_accumulated_kWh(self) -> None:
        now = self.ADapi.datetime(aware = True)
        minute = now.minute
        try:
            self.accumulated_kWh = float(self.ADapi.get_state(self.accumulated_consumption_current_hour,
                namespace = self.HASS_namespace))
        except (TypeError, ValueError):
            if self.accumulated_unavailable > ACCUMULATED_UNAVAILABLE_RELOAD_AFTER:
                # Will try to reload Home Assistant integration if the sensor is unavailable for 15 minutes.
                self.accumulated_unavailable = 0
                self.ADapi.create_task(self._reload_accumulated_consumption_sensor())
            else:
                self.accumulated_unavailable += 1

            self.accumulated_kWh = float(self.last_accumulated_kWh + (self.current_consumption/60000))
            self.last_accumulated_kWh = self.accumulated_kWh
            self.accumulated_kWh_wasUnavailable = True
            return
        else:
            self.accumulated_unavailable = 0
            if self.accumulated_kWh_wasUnavailable:
                self.accumulated_kWh_wasUnavailable = False

                if self.last_accumulated_kWh + (self.current_consumption/60000) < self.accumulated_kWh:
                    error_ratio = self.accumulated_kWh / (self.last_accumulated_kWh + (self.current_consumption/60000))
                    if error_ratio > 2:
                        error_ratio = 2
                    else:
                        error_ratio += 0.1
                    self._persistence.max_usage.calculated_difference_on_idle *= error_ratio
                    self.ADapi.log(
                        f"Accumulated kWh was unavailable. Estimated: {round(self.last_accumulated_kWh + (self.current_consumption/60000),2)}. "
                        f"Actual: {self.accumulated_kWh}. New error ratio: {self._persistence.max_usage.calculated_difference_on_idle}",
                        level = 'DEBUG'
                    )
            elif self.accumulated_kWh < self.last_accumulated_kWh:
                # Any downward step is treated as the hourly reset (open question with owner: keep as is).
                self._reset_hourly(consumption = self.last_accumulated_kWh)
            self.last_accumulated_kWh = self.accumulated_kWh
            attr_last_updated = self.ADapi.get_state(entity_id = self.accumulated_consumption_current_hour,
                attribute = "last_updated",
                namespace = self.HASS_namespace
            )
            if attr_last_updated:
                last_update = self.ADapi.convert_utc(attr_last_updated)
                stale_time = now - last_update
                if stale_time > ACCUMULATED_STALE_AFTER:
                    # Reload the integration at most once per ACCUMULATED_RELOAD_COOLDOWN; the
                    # estimated kWh below is still added every minute the sensor is stale.
                    if (
                        self._last_accumulated_reload is None
                        or now - self._last_accumulated_reload >= ACCUMULATED_RELOAD_COOLDOWN
                    ):
                        self._last_accumulated_reload = now
                        self.ADapi.create_task(self._reload_accumulated_consumption_sensor())

                    if minute < 2:
                        self.last_accumulated_kWh = self.accumulated_kWh = 1
                    else:
                        add_consumption = round(self.current_consumption/60000 ,2)
                        self.accumulated_kWh += add_consumption
                        self.last_accumulated_kWh += add_consumption

    async def _reload_accumulated_consumption_sensor(self) -> None:
        await self.ADapi.call_service('homeassistant/reload_config_entry',
            entity_id = self.accumulated_consumption_current_hour,
            namespace = self.HASS_namespace
        )

    def _get_sensor_value(self, sensor_id: str | None) -> float:
        """ Numeric state of an optional sensor; 0.0 when not configured, unavailable or not a number. """
        if not sensor_id:
            return 0.0
        value = to_float_or_none(self.ADapi.get_state(sensor_id, namespace = self.HASS_namespace))
        return 0.0 if value is None else value

    def _calc_max_target_kWh_buffer(self, now) -> float:
        minute_ratio = now.minute / 60.0
        target = (
            self._persistence.max_usage.max_kwh_usage_pr_hour - self.buffer
        ) * minute_ratio
        return target - (self.accumulated_kWh - self.production_kWh)

    def _calc_projected_kWh_usage(self, now) -> float:
        remaining_minute = 60 - now.minute
        return  ((self.current_consumption - self.current_production) / 60000.0) * remaining_minute

    def _calc_available_Wh(self, now) -> float:
        remaining_minute = 60 - now.minute
        return (
                self._persistence.max_usage.max_kwh_usage_pr_hour
                - self.buffer
                + (self.max_target_kWh_buffer * (60 / remaining_minute))
                ) * 1000 - self.current_consumption


    # Manage charging consumption

    def _find_next_charger_to_start(self, queue_list:list, check_if_charging_time:bool) -> bool:

        next_vehicle_to_start = self.charging_scheduler.findNextChargerToStart(check_if_charging_time)

        if next_vehicle_to_start is None:
            return False

        now = self.ADapi.datetime(aware = True)
        minute = now.minute
        remaining_minute = 60 - minute

        if self._checkIfPossibleToStartCharging():
            car = self.registry.get_car(next_vehicle_to_start)
            if car is None:
                return False
            if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkIdleConsumption_Handler, name = "log"):
                self.checkIdleConsumption_Handler = None
            if car.connected_charger is not None:
                if car.vehicle_id not in queue_list:
                    queue_list.append(car.vehicle_id)
                    # Slice assignment keeps the persisted list object (shared by reference).
                    queue_list[:] = self.charging_scheduler.sort_charging_queue_by_priority(queue_list)
                    self._start_charging_from_chargeQueue(vehicle_id = car.vehicle_id,
                                                          remaining_minute = remaining_minute)
                    return True
            else:
                self._connect_car_and_charger(car)
        return False

    def _checkIfPossibleToStartCharging(self) -> bool:
        softwareUpdates = False
        for car in self.all_cars_connected():
            if car.SoftwareUpdates():
                softwareUpdates = True
        # Stop other chargers if a car is updating software. Might not be able to adjust chargespeed when updating.
        if softwareUpdates:
            for car in self.all_cars_connected():
                if (
                    not car.dontStopMeNow()
                    and car.getCarChargerState() == 'Charging'
                ):
                    car.stopChargingCar()
            return False
        return True

    def _start_charging_from_chargeQueue(self,
                                         vehicle_id:str = None,
                                         remaining_minute:int = 1) -> None:
        if remaining_minute > START_CHARGING_MIN_REMAINING_MINUTES:
            car = self.registry.get_car(vehicle_id)
            if car is not None:
                car.startChargingCar()
                self.charging_scheduler.markAsCharging(car.vehicle_id)


    def _should_start_next_charging(self, vehicle_id:str = None) -> bool:
        """ Check if next car should also start charging """

        now = self.ADapi.datetime(aware = True)
        minute = now.minute
        remaining_minute = 60 - minute

        car = self.registry.get_car(vehicle_id)
        if car is not None:
            if car.isChargingAtMaxAmps():
                return True
            if minute > 15 and remaining_minute > 12:
                amp = car.connected_charger.charger_data.ampereCharging
                threshold = max(car.getCarMaxAmps() - 12, 16)
                return amp > threshold
        return False

    def _update_ChargingQueue(self, charging_list) -> bool:
        """Add eligible cars to the charging queue and return whether the queue is non-empty """

        added = False
        for car in self.all_cars_connected():
            if car.connected_charger is None:
                for charger in self.all_chargers():
                    if charger.connected_vehicle is None:
                        charger.findCarConnectedToCharger()
            if car.connected_charger is None:
                continue
            if (
                car.vehicle_id not in charging_list and
                (car.getCarChargerState() == 'Charging' or car.connected_charger.getChargingState() == 'Charging')
            ):
                charging_list.append(car.vehicle_id)
                added = True
                self.charging_scheduler.markAsCharging(car.vehicle_id)

        if added:
            # Slice assignment keeps the persisted list object (shared by reference).
            charging_list[:] = self.charging_scheduler.sort_charging_queue_by_priority(charging_list)
        return bool(charging_list)

    def _check_charging_this_hour(self):
        for car in self.all_cars_connected():
            if (
                car.getCarChargerState() == 'Charging'
                and not self.solar_producing_change_to_zero
                and not car.dontStopMeNow()
            ):
                if not self.charging_scheduler.isChargingTime(vehicle_id = car.vehicle_id):
                    car.kWhRemaining()
                    if self.charging_scheduler.isPastChargingTime(vehicle_id = car.vehicle_id):
                        if car.car_data.priority == 1 or car.car_data.priority == 2:
                            continue # Finishing charging on priority cars.
                        car.stopChargingCar()
                        if car.car_data.kWh_remain_to_charge > 1:
                            data = {
                                'tag' : 'charging' + str(car.carName),
                                'actions' : [{ 'action' : 'find_new_chargetime'+str(car.carName), 'title' : f'Find new chargetime for {car.carName}' }]
                                }
                            self.notify_app.send_notification(
                                message = f"Was not able to finish with {round(car.car_data.kWh_remain_to_charge,2)} kWh remaining before prices increased.",
                                message_title = f"🚘Charging {car.carName}",
                                message_recipient = self.recipients,
                                also_if_not_home = False,
                                data = data
                            )
                    else:
                        car.findNewChargeTime()
        # A window that has ended leaves the info text.
        self.charging_scheduler.schedule_info_update()

    def _reduce_charging_ampere(self, reduce_Wh, available_Wh, charging_list) -> Tuple[float, float]:
        """ Reduces charging to stay within max kWh.

            Sign convention: both `reduce_Wh` (what reduced heaters need to turn back on) and
            `available_Wh` are negative when consumption must go down. The sum is the total
            deficit in Wh, which divided by volt*phases gives the (negative) ampere change. """

        for queue_id in reversed(charging_list):
            car = self.registry.get_car(queue_id)
            if car is None or car.connected_charger is None:
                continue
            if car.paused_on_external_charger():
                continue   # nothing to reduce, and a new limit would lift the pause

            ampere_charging = car.connected_charger.charger_data.ampereCharging
            if ampere_charging == 0:
                ampere_charging = car.connected_charger.update_ampere_charging_from_sensor()

            charger_min_ampere = car.connected_charger.charger_data.min_ampere
            charger_voltPhase = car.connected_charger.charger_data.voltPhase

            if ampere_charging > charger_min_ampere:
                AmpereToReduce = math.floor((reduce_Wh + available_Wh) / charger_voltPhase)
                if (ampere_charging + AmpereToReduce) < charger_min_ampere:
                    car.connected_charger.setChargingAmps(charging_amp_set = charger_min_ampere)
                    available_Wh -= (ampere_charging  - charger_min_ampere) * charger_voltPhase
                    reduce_Wh -= (ampere_charging  - charger_min_ampere) * charger_voltPhase
                else:
                    car.connected_charger.changeChargingAmps(charging_amp_change = AmpereToReduce)
                    available_Wh -= AmpereToReduce * charger_voltPhase
                    reduce_Wh -= AmpereToReduce * charger_voltPhase

            if reduce_Wh + available_Wh > 0:
                return reduce_Wh, available_Wh
        return reduce_Wh, available_Wh

    def _increase_charging_ampere(self, car, increase_Wh: float) -> None:
        """ Increase charging speed """

        AmpereToIncrease = math.floor(increase_Wh / car.connected_charger.charger_data.voltPhase)
        car.connected_charger.changeChargingAmps(charging_amp_change = AmpereToIncrease)

    def _stop_chargers_due_to_overconsumption(self) -> bool:
        for queue_id in reversed(self._persistence.queueChargingList):
            car = self.registry.get_car(queue_id)
            if car is None:
                continue
            if car.connected_charger is None:
                for charger in self.all_chargers():
                    if charger.connected_vehicle is None:
                        charger.findCarConnectedToCharger()
            if car.connected_charger is None:
                continue

            if car.connected_charger.getChargingState() == "Charging":
                # ampere * voltPhase for Tesla/Easee; the Audi returns its live charging_power sensor.
                self.available_Wh += car.connected_charger.getChargingPowerW()
                car.stopChargingCar(force_stop = True)
                if self.available_Wh > REDUCED_ENOUGH_WH:
                    return True
        return False

    # Manage heaters consumption

    def _reduce_heating(self) -> bool:
        for heater in self.heaters:
            if heater not in self.heatersRedusedConsumption:
                heater_consumption_now, valid_consumption = heater.get_heater_consumption()

                if heater_consumption_now > HEATER_CONSUMING_WH:
                    self.heatersRedusedConsumption.append(heater)
                    heater.heater_data.prev_consumption = heater_consumption_now
                    heater.setSaveState()
                    if (
                        self.ADapi.get_state(heater.heater,
                            attribute = 'hvac_action',
                            namespace = heater.namespace
                        ) == 'heating'
                        or valid_consumption
                    ):
                        self.available_Wh += heater_consumption_now
            else:
                wattconsumption, valid_consumption = heater.get_heater_consumption()
                if valid_consumption:
                    if wattconsumption > HEATER_STILL_ON_WH:
                        heater.setSaveState()
            if self.available_Wh > REDUCED_ENOUGH_WH:
                return True
        return False

    def _get_heaters_reduced_previous_consumption(self, avail:float = 0) -> Tuple[float, float]:
        """ Function that finds the value of power consumption when heating for items that are turned down
            and turns the heating back on if there is enough available watt,
            or return how many watt to reduce charing to turn heating back on """

        reduce_Wh: float = 0
        to_remove = set()
        now = self.ADapi.datetime(aware = True)
        for heater in reversed(self.heatersRedusedConsumption):
            if heater.heater_data.prev_consumption + (HEATER_TURN_BACK_ON_MARGIN_WH_PER_MINUTE * now.minute) < avail:
                heater.setPreviousState()
                avail -= heater.heater_data.prev_consumption
                to_remove.add(heater)
                self.lastTimeHeaterWasReduced = now
            else:
                reduce_Wh -= heater.heater_data.prev_consumption
        self.heatersRedusedConsumption = [
            qid for qid in self.heatersRedusedConsumption
            if qid not in to_remove
        ]
        return reduce_Wh, avail


    def get_idle_and_heater_consumption(self) -> Tuple[float | None, float | None]:
        data = self._persistence.idle_usage.ConsumptionData
        tmp  = get_consumption_for_outside_temp(data, self._persistence.weather.out_temp)
        if tmp is None:
            return None, None
        try:
            idle  = float(tmp.Consumption)
            heater= float(tmp.HeaterConsumption)
        except Exception:
            return None, None
        return idle, heater

    def _run_find_consumption_after_turned_back_on(self, kwargs):
        """ Schedules findConsumptionAfterTurnedBackOn at the end of every save period that ends
            before tomorrow 00:00. Each (heater, end) pair is scheduled once; finished or past
            entries are pruned first. """

        now = self.ADapi.datetime(aware = True)
        # parse_datetime handles DST days correctly (23/25 h), unlike now + 1 day .replace(hour=0).
        tomorrow_start = self.ADapi.parse_datetime("00:00:00", aware = True, today = True, days_offset = 1)

        for key, handle in list(self._turned_back_on_handles.items()):
            if key[1] <= now or not self.ADapi.timer_running(handle):
                del self._turned_back_on_handles[key]

        for heater in self.heaters:
            for item in heater.heater_data.time_to_save:
                if now < item.end <= tomorrow_start:
                    key = (heater.heater, item.end)
                    if key in self._turned_back_on_handles:
                        continue
                    self._turned_back_on_handles[key] = self.ADapi.run_at(
                        self.findConsumptionAfterTurnedBackOn, item.end, heater = heater, time_to_save_item = item
                    )

    def findConsumptionAfterTurnedBackOn(self, **kwargs) -> None:
        """ Functions to register consumption based on outside temperature after turned back on,
            to better be able to calculate chargingtime based on max kW pr hour usage """

        heater = kwargs['heater']
        time_to_save_item = kwargs['time_to_save_item']
        hoursOffInt = 0
        # Deliberately naive: compared with naive datetimes from parse_datetime(daytime[...]).
        now_notAware = self.ADapi.datetime()
        # The measurement starts 3 minutes after the heater is back to normal. That is the end of the
        # save period, or the end of a daytime_savings window that still keeps the heater reduced.
        measure_at = time_to_save_item.end + timedelta(minutes = 3)

        if not heater.vacation_state:
            for daytime in heater.heater_data.daytime_savings or []:
                if 'start' in daytime and 'stop' in daytime:
                    if not 'presence' in daytime:
                        start = self.ADapi.parse_datetime(daytime['start'])
                        end = self.ADapi.parse_datetime(daytime['stop'])
                        if start <= end:
                            in_window = start <= now_notAware < end
                            off_hours = end - start
                            start_aware = self.ADapi.parse_datetime(daytime['start'], aware = True)
                            end_aware = self.ADapi.parse_datetime(daytime['stop'], aware = True)
                        else:
                            # Window crosses midnight (e.g. 22:00 -> 07:00).
                            in_window = now_notAware >= start or now_notAware < end
                            off_hours = end - start + timedelta(days = 1)
                            if now_notAware >= start:
                                start_aware = self.ADapi.parse_datetime(daytime['start'], aware = True)
                                end_aware = self.ADapi.parse_datetime(daytime['stop'], aware = True, days_offset = 1)
                            else:
                                start_aware = self.ADapi.parse_datetime(daytime['start'], aware = True, days_offset = -1)
                                end_aware = self.ADapi.parse_datetime(daytime['stop'], aware = True)
                        if in_window:
                            if end_aware.date() == time_to_save_item.end.date() and end_aware > time_to_save_item.end:
                                # The heater stays reduced until the daytime window ends later today:
                                # measure after that, and count the hours off from the start of the
                                # reduction (the earlier of the daytime start and the save start).
                                # Example: save 06:00-10:00, daytime 07:30-22:00: measure at 22:03, 16 h off.
                                measure_at = end_aware + timedelta(minutes = 3)
                                off_from = min(start_aware, time_to_save_item.start)
                                hoursOffInt = int((end_aware - off_from).total_seconds() // 3600)
                            else:
                                hoursOffInt = int(off_hours.total_seconds() // 3600)
                            break
            if hoursOffInt == 0:
                try:
                    hoursOffInt = int(time_to_save_item.duration.total_seconds() // 3600)
                except (ValueError, TypeError, AttributeError):
                    return
            if hoursOffInt > 0:
                self.ADapi.run_at(heater.findConsumptionAfterTurnedOn, measure_at, hoursOffInt = hoursOffInt)


    def _reset_hourly(self, consumption) -> None:
        if consumption > self._persistence.max_usage.topUsage[0]:
            self.logHighUsage(consumption)
        self._check_charging_this_hour()
        self.find_next_charger_counter = 0

    # Functions to calculate and store consumption

    def calculateIdleConsumption(self, kwargs: dict) -> None:
        """Build the per_hour available_wh schedule """

        now = self.ADapi.datetime(aware = True)
        save_end_hour = now.replace(minute = 0, second = 0, microsecond = 0)
        duration_hours = 1

        slots: List[WattSlot] = []
        for item in self.electricalPriceApp.elpricestoday:
            duration_hours = (item.end - item.start).total_seconds() / 3600.0
            base_wh = self._persistence.max_usage.max_kwh_usage_pr_hour * 1_000 * duration_hours
            slots.append(WattSlot(start=item.start, end=item.end, available_Wh=base_wh))

        reduce_avg_heater_watt = 1.0
        reduce_avg_idle_watt   = 1.0
        idle_block = self._persistence.idle_usage
        if idle_block and idle_block.ConsumptionData:
            idle_consumption = get_consumption_for_outside_temp(idle_block.ConsumptionData, self._persistence.weather.out_temp)
            if idle_consumption:
                reduce_avg_heater_watt = float(idle_consumption.HeaterConsumption or 0)
                reduce_avg_idle_watt   = float(idle_consumption.Consumption or 0)
                idle_val = (reduce_avg_heater_watt + reduce_avg_idle_watt) * duration_hours
                for s in slots:
                    s.available_Wh = max(0.0, s.available_Wh - idle_val)

        total_power = self.totalWattAllHeaters or 1.0
        for heater_id, heater_block in self._persistence.heater.items():
            if not heater_block or not heater_block.ConsumptionData:
                continue

            matching_heater = next((h for h in self.heaters if h.heater == heater_id), None)
            if matching_heater is None:
                continue

            for item in matching_heater.heater_data.time_to_save:
                end_time: Optional[datetime] = item.end
                if end_time and end_time.date() == now.date():
                    save_end_hour = end_time

                duration: timedelta | None = item.duration
                if not duration:
                    continue

                off_minutes = int(duration.total_seconds() // 60)
                off_hours   = off_minutes // 60
                if off_hours == 0:
                    continue

                # ConsumptionData is keyed by hours off (see findConsumptionAfterTurnedBackOn)
                nested = heater_block.ConsumptionData.get(off_hours)
                if not nested:
                    available_keys = [int(k) for k in heater_block.ConsumptionData.keys()]
                    closest = closest_value(data = available_keys, target = off_hours)
                    if closest is None:
                        continue
                    nested = heater_block.ConsumptionData[closest]

                temp_consumption = get_consumption_for_outside_temp(nested, self._persistence.weather.out_temp)
                if temp_consumption is None:
                    continue

                try:
                    expected_kwh = float(temp_consumption.Consumption or 0) * 1000
                except Exception:
                    temp_keys = [int(k) for k in nested.keys()]
                    closest_temp = closest_value(data = temp_keys, target = self._persistence.weather.out_temp)
                    if closest_temp is None:
                        continue
                    expected_kwh = float(nested[closest_temp].Consumption or 0) * 1000

                heater_watt = heater_block.normal_power or 0.0
                pct = heater_watt / total_power
                heater_watt = max(0.0, heater_watt - reduce_avg_heater_watt * pct)
                heater_consumption = heater_watt * duration_hours
                if heater_consumption <= 0:
                    continue

                idx = bisect.bisect_left([s.start for s in slots], end_time)
                remaining = expected_kwh
                for s in slots[idx:]:
                    if remaining <= 0:
                        break
                    if remaining > heater_consumption:
                        if s.available_Wh < heater_consumption:
                            remaining -= s.available_Wh
                            s.available_Wh = 0.0
                        else:
                            remaining -= heater_consumption
                            s.available_Wh -= heater_consumption
                    else:
                        s.available_Wh -= remaining
                        remaining = 0.0
                        break

        self.charging_scheduler.save_endHour = save_end_hour
        # Keep the list object: the Scheduler holds a reference to this very list.
        self._persistence.available_watt.clear()
        self._persistence.available_watt.extend(slots)

    def logIdleConsumption(self, kwargs) -> None:
        """ Calculate the new idle & heater consumption values for the *current* outside temperature """

        try:
            self.current_consumption = float(self.ADapi.get_state(self.current_consumption_sensor,
                namespace = self.HASS_namespace))
        except (ValueError, TypeError):
            return

        heater_consumption: float = 0.0
        for heater in self.heaters:
            if heater.heater_data.validConsumptionSensor and heater._consumption_stops_register_usage_handler is None:
                try:
                    heater_watt = float(
                        self.ADapi.get_state(heater.heater_data.consumptionSensor, namespace = heater.namespace)
                    )
                except (ValueError, TypeError):
                    pass
                else:
                    heater_consumption += heater_watt

        idle_consumption = self.current_consumption - heater_consumption
        if idle_consumption <= 0:
            return

        out_temp_even = floor_even(self._persistence.weather.out_temp)
        consumption_dict = self._persistence.idle_usage.ConsumptionData

        if out_temp_even in consumption_dict:
            old = consumption_dict[out_temp_even]

            new_counter = old.Counter + 1
            new_consumption = round(
                ((old.Consumption or 0) * old.Counter + idle_consumption) / new_counter, 2
            )
            new_heater = round(
                ((old.HeaterConsumption or 0) * old.Counter + heater_consumption) / new_counter, 2
            )

            result_diff:bool = diff_ok(old.Consumption, idle_consumption, MAX_CONSUMPTION_RATIO_DIFFERENCE)

            if (
                result_diff and
                heater_consumption <= self.totalWattAllHeaters
                or old.Counter < 2
            ):

                if new_counter > 100:
                    new_counter = 10
                elif not result_diff:
                    new_counter = 1
                new_entry = TempConsumption(
                    Consumption = new_consumption,
                    HeaterConsumption = new_heater,
                    Counter = new_counter
                )
                consumption_dict[out_temp_even] = new_entry
            else:
                return
        else:
            nearest_key = closest_temp_in_dict(out_temp_even, consumption_dict)

            if nearest_key is None:
                new_entry = TempConsumption(
                    Consumption = idle_consumption,
                    HeaterConsumption = heater_consumption,
                    Counter = 1
                )
                consumption_dict[out_temp_even] = new_entry

            else:
                nearest = consumption_dict[nearest_key]
                temp_diff = abs(int(out_temp_even) - int(nearest_key))

                new_consumption = round(idle_consumption, 2)
                new_heater = round(heater_consumption, 2)

                if temp_diff <= MAX_TEMP_DIFFERENCE and nearest.Counter > 2:
                    if not diff_ok(nearest.Consumption, new_consumption, MAX_CONSUMPTION_RATIO_DIFFERENCE):
                        return
                new_entry = TempConsumption(
                    Consumption = new_consumption,
                    HeaterConsumption = new_heater,
                    Counter = 1
                )
                consumption_dict[out_temp_even] = new_entry

        self._save_persistence()

    def logHighUsage(self, consumption:float) -> None:
        """ Updates top three max kWh usage pr hour """

        newTotal = 0.0
        max_kwh_usage_top = self._persistence.max_usage.topUsage
        max_kwh_usage_top[0] = consumption
        self._persistence.max_usage.topUsage = sorted(max_kwh_usage_top)

        for num in self._persistence.max_usage.topUsage:
            newTotal += num
        avg_top_usage = newTotal / 3

        if avg_top_usage > self._persistence.max_usage.max_kwh_usage_pr_hour:
            self._persistence.max_usage.max_kwh_usage_pr_hour += 5
            self.ADapi.log(
                f"Avg consumption during one hour is now {round(avg_top_usage, 3)} kWh and surpassed max kWh set. "
                f"New max kWh usage during one hour set to {self._persistence.max_usage.max_kwh_usage_pr_hour}. "
                "If this is not expected try to increase buffer.",
                level = 'WARNING'
            )
            self._notify_max_kwh_raised(avg_top_usage)
        elif (
            avg_top_usage > self._persistence.max_usage.max_kwh_usage_pr_hour - self.buffer
            and consumption != 0
        ):
            self.ADapi.log(
                f"Consumption last hour: {round(consumption, 3)}. "
                f"Avg top 3 hours: {round(avg_top_usage, 3)}",
                level = 'DEBUG'
            )
        self._save_persistence()

    def _notify_max_kwh_raised(self, avg_top_usage:float) -> None:
        """ The stored max kWh for one hour was raised by 5: one notification per raise, with the new max
            and the average of the three highest hours that passed the old one. A notification that fails
            must not stop the hourly reset or the kWh check. """

        try:
            self.notify_app.send_notification(
                message = (
                    f"The average of the three highest hours at {self.home_name} is now {round(avg_top_usage, 2)} kWh "
                    f"and passed the max set. New max kWh usage during one hour is "
                    f"{self._persistence.max_usage.max_kwh_usage_pr_hour} kWh."
                ),
                message_title = "⚡Max kWh usage raised",
                message_recipient = self.recipients,
                also_if_not_home = True,
                deliver = 'daytime',
                data = {'tag': 'max_kwh_raised'}
            )
        except Exception as e:
            self.ADapi.log(f"Could not send the notification about the raised max kWh usage: {e}", level = 'DEBUG')

    def checkHighUsage(self) -> None:
        """ Updates top three max kWh usage pr hour """

        newTotal = 0.0
        max_kwh_usage_top = copy.deepcopy(self._persistence.max_usage.topUsage)
        newTopUsage:float = 0

        try:
            newTopUsage = float(self.ADapi.get_state(self.accumulated_consumption_current_hour,
                namespace = self.HASS_namespace))
        except (ValueError, TypeError) as ve:
            self.ADapi.log(
                f"Not able to check new Top Hour Usage. Accumulated consumption is "
                f"{self.ADapi.get_state(self.accumulated_consumption_current_hour, namespace = self.HASS_namespace)} "
                f"ValueError: {ve}",
                level = 'DEBUG'
            )
            return

        if newTopUsage > max_kwh_usage_top[0]:
            max_kwh_usage_top[0] = newTopUsage
            for num in max_kwh_usage_top:
                newTotal += num
            avg_top_usage = newTotal / 3

            if avg_top_usage > self._persistence.max_usage.max_kwh_usage_pr_hour:
                self._persistence.max_usage.max_kwh_usage_pr_hour += 5
                self.ADapi.log(
                    f"Avg consumption during one hour is now {round(avg_top_usage, 3)} kWh and surpassed max kWh set. "
                    f"New max kWh usage during one hour set to {self._persistence.max_usage.max_kwh_usage_pr_hour}. "
                    "If this is not expected try to increase buffer.",
                    level = 'WARNING'
                )
                self._notify_max_kwh_raised(avg_top_usage)

    # Weather sensors

    def weather_event(self, event_name, data, **kwargs) -> None:
        """ Listens for weather change from the weather app """

        temp = data.get('temp') if isinstance(data, dict) else None
        if temp is None:
            self.ADapi.log(f"WEATHER_CHANGE event without 'temp': {data}", level = 'DEBUG')
            return
        value = to_float_or_none(temp)
        if value is None:
            self.ADapi.log(f"WEATHER_CHANGE event with non-numeric 'temp': {temp!r}", level = 'DEBUG')
            return
        self._persistence.weather.out_temp = value

    def _refresh_heaters(self) -> None:
        """Remove orphan heater blocks and recompute the total wattage."""

        active_names = {h.heater for h in self.heaters}
        cc_apps = {cfg.get('app') for cfg in (self.args.get('climate_commander') or []) if isinstance(cfg, dict)}

        # While a climate_commander entry waits for its app, its entity is unknown: keep everything
        # (a heater moved from 'climate:' to 'climate_commander:' keeps its learned data)
        cc_waiting = bool(getattr(self, '_cc_pending', None))

        for heater_name, heater_block in list(self._persistence.heater.items()):
            if heater_name in active_names or cc_waiting:
                continue
            # A climate of a listed ClimateCommander app that is not running yet may still come
            if heater_block.cc_app in cc_apps and not self._cc_app_running(heater_block.cc_app):
                continue
            self._drop_heater_block(heater_name)

        self.totalWattAllHeaters = self._total_heater_watts()

    def _total_heater_watts(self) -> float:
        return sum(block.normal_power or 0.0 for block in self._persistence.heater.values())


    def mode_event(self, event_name, data, **kwargs) -> None:
        """ Listens to same mode event that I have used in Lightwand: https://github.com/Pythm/ad-Lightwand
            If mode name equals 'fire' it will turn off all charging and heating.
            To call from another app use: self.fire_event('MODE_CHANGE', mode = 'fire')
            Set back to normal with mode 'false-alarm' """

        mode = data.get('mode') if isinstance(data, dict) else None
        if mode is None:
            return

        if mode == translations.fire:
            self.houseIsOnFire = True
            for charger in self.all_chargers():
                # One charger that fails must not keep the other chargers and the heaters on.
                try:
                    charger.stop_on_fire()
                except Exception as e:
                    charger.doNotStartMe = True
                    self.ADapi.log(f"{charger.charger} could not be stopped for the fire alarm: {e}", level = 'ERROR')

            for heater in self.heaters:
                if heater.is_on():
                    heater.turn_off_heater()
                    self._fire_turned_off.add(heater.heater)
                heater.fire_off = True


        elif mode == translations.false_alarm:
            # Fire alarm stopped
            self.houseIsOnFire = False
            for heater in self.heaters:
                heater.fire_off = False
                if heater.heater in self._fire_turned_off:
                    heater.turn_on_heater()
            self._fire_turned_off = set()

            for charger in self.all_chargers():
                charger.doNotStartMe = False
                # A stop still being repeated must not hit a charge that starts after the alarm.
                if cancel_timer_handler(ADapi = self.ADapi, handler = charger.checkCharging_handler, name = charger.charger):
                    charger.checkCharging_handler = None

            for car in self.all_cars_connected():
                if car.kWhRemaining() > 0:
                    car.findNewChargeTime()

    def _notify_overconsumption(self, hour) -> None:
        if self.notify_about_overconsumption and not self.accumulated_kWh_wasUnavailable:
            self.notify_about_overconsumption = False
            if hour not in self._persistence.high_consumption.high_consumption_hours:
                self.hour_to_add_to_high_consumption_hours = hour
                # TODO: Add option to increase max kwh for this month
                data = {'tag': 'overconsumption',
                        'actions' : [{ 'action' : 'add_high_consumption_hours',
                        'title' : f'Add Hour {hour} to High Consumption'
                        }]
                    }
            else:
                data = {'tag': 'overconsumption'}
            self.notify_app.send_notification(
                message = (
                    f"Turn down consumption at {self.home_name}. It's about to go over max usage "
                    f"with {round(-self.available_Wh, 0)} Wh remaining to reduce"
                ),
                message_title = "⚡High electricity usage",
                message_recipient = self.recipients,
                also_if_not_home = self.notify_overconsumption_when_away,
                data = data
            )
        else:
            self.notify_about_overconsumption = True

    def _notify_event(self, event_name, data, **kwargs) -> None:
        action = data.get('action') if isinstance(data, dict) else None
        if action is None:
            return

        if action == 'add_high_consumption_hours':
            hour = self.hour_to_add_to_high_consumption_hours
            # HighConsumptionHour only accepts 6..22; anything else would break the next persistence load.
            if (
                isinstance(hour, int)
                and HIGH_CONSUMPTION_HOUR_MIN <= hour <= HIGH_CONSUMPTION_HOUR_MAX
                and hour not in self._persistence.high_consumption.high_consumption_hours
            ):
                self._persistence.high_consumption.high_consumption_hours.append(hour)
            else:
                self.ADapi.log(
                    f"Ignoring request to add hour {hour} to high consumption hours "
                    f"(allowed {HIGH_CONSUMPTION_HOUR_MIN}-{HIGH_CONSUMPTION_HOUR_MAX}, not already present).",
                    level = 'INFO'
                )
        for car in self.all_cars():
            if action == 'find_new_chargetime'+str(car.carName):
                car.kWhRemaining()
                car.findNewChargeTime()
                return

        for charger in self.all_chargers():
            # Replies to the notification of a car linked to an Easee on its plug name the car:
            # '<action><charger>|<vehicle_id>'. Easee.reply_for_linked_car acts only on that car while it is linked.
            reply_for_linked_car = getattr(charger, 'reply_for_linked_car', None)
            if reply_for_linked_car is not None:
                for kind in ('kWhremaining', 'chargeNow'):
                    prefix = kind + str(charger.charger) + charger.REPLY_SEPARATOR
                    if action.startswith(prefix):
                        reply_for_linked_car(kind, action[len(prefix):], data.get('reply_text'))
                        return

            # Guest notification replies act on the guest car only, never on a Tesla that is on the
            # charger. Without a guest they are ignored with an INFO log (GuestManager).
            if action == 'kWhremaining'+str(charger.charger):
                guest_manager = getattr(charger, 'guest_manager', None)
                if guest_manager is None:
                    self.ADapi.log(f"kWh remaining received for {charger.charger} but there is no guest car. Ignored.", level = 'INFO')
                    return
                guest_manager.set_kWh_from_reply(data.get('reply_text'))
                return

            if action == 'chargeNow'+str(charger.charger):
                guest_manager = getattr(charger, 'guest_manager', None)
                if guest_manager is None:
                    self.ADapi.log(f"Charge now received for {charger.charger} but there is no guest car. Ignored.", level = 'INFO')
                    return
                guest_manager.charge_now()
                return

    def _awayStateListen_Main(self, entity, attribute, old, new, kwargs) -> None:
        """ Listen for changes in vacation switch """

        self.vacation_state = new == 'on'


class Notify_Mobiles:
    """ Class to send notification with 'notify' HA integration
    """
    def __init__(self, api,
        namespace:str
    ) -> None:
        self.ADapi = api
        self.namespace = namespace


    def send_notification(self, **kwargs) -> None:
        """ Sends notification to recipients via Home Assistant notification, always at once: the keys that
            need a notify app (also_if_not_home, deliver, critical, only_when_away, ...) are ignored.
        """
        message:str = kwargs['message']
        message_title:str = kwargs.get('message_title', 'Home Assistant')
        message_recipient:list = kwargs.get('message_recipient') or []
        also_if_not_home:bool = kwargs.get('also_if_not_home', False)
        data:dict = kwargs.get('data', {'clickAction' : 'noAction'})

        for re in message_recipient:
            self.ADapi.call_service(f'notify/{re}',
                title = message_title,
                message = message,
                data = data,
                namespace = self.namespace
            )
