from __future__ import annotations

import math
from datetime import timedelta
from typing import Optional

from utils import UNAVAIL, cancel_timer_handler, to_float_or_none

from registry import Registry

# Used when a finishByHour helper has no value at startup (same default as CarData.finishByHour).
DEFAULT_FINISH_BY_HOUR = 7
# Car data older than this is 'stale' (see Car.recentlyUpdated / Tesla_car.wakeMeUp).
STALE_DATA_MINUTES = 12
# Minutes between two data refreshes of a car that is due to charge but gives no usable charging state
# (Tesla_car.refresh_when_due, and the NoPower wake-up in the per-minute queue check).
DEFAULT_REFRESH_WHEN_DUE_MINUTES = 10
# Charge error (option `notify_charge_error`): minutes of unanswered start commands before the car is
# reported as not charging. Longer than two Tesla data fetches (~11 min each). Car key charge_error_minutes.
DEFAULT_CHARGE_ERROR_MINUTES = 30
# A pause in the start commands longer than this means the app stopped trying (no charging time, kWh cap,
# a car on NoPower): the wait starts over. Above the Easee resume back-off (10 min).
CHARGE_ERROR_START_GAP_MINUTES = 15
# The notification is only sent while the app is still trying: the latest start command is at most this old.
# A car that the app stopped starting (charging time over, kWh cap) is not reported.
CHARGE_ERROR_ACTIVE_MINUTES = 2

class Car:
    """ Car parent class
    Set variables in childclass before init:
        self.vehicle_id:str # Unik ID to separate chargers. CarName will be used if not set

    Set variables in childclass after init if needed:
        self.guestCharging:bool # Defaults to False
        self.connected_vehicle # Car to charge

    Optional YAML args, config only, not persisted:
        wake_when_stale (every car entry): bool, default true. When true, Tesla_car.wakeMeUp sends
        WAKE_UP to a car that is asleep and whose data is older than STALE_DATA_MINUTES. Set it to
        false to never wake the car from that path (waking costs battery); the force-data-update
        button press is still sent. Cars without a wake-up implementation ignore it.
        unlink_grace_minutes (`tesla` entries only, the others use 0): number, default 12. When the
        car reports a state that differs from its external charger (e.g. Easee), wait this many
        minutes before unlinking and check again, because cloud data from a sleeping car is often
        old or wrong. 0 unlinks at once.
        refresh_when_due_minutes (`tesla` entries only, the others use 0): number, default 10. A car
        that is due to charge now but reports no charging state (None / unknown / unavailable) gets a
        force data update at most once per this many minutes (Tesla_car.refresh_when_due). 0 = off.
        charge_error_minutes (every car entry): number, default 30. With the option `notify_charge_error`,
        minutes of unanswered start commands before the car is reported as not charging (charge_error_check).
    """
    def __init__(self, api,
        namespace:str,
        carName:str, # Name of car
        vehicle_id:str, # ID of car
        car_data,
        charging_scheduler,
        wake_when_stale:bool = True,
        unlink_grace_minutes:float = 0,
        refresh_when_due_minutes:float = 0,
    ):

        self.ADapi = api
        self.namespace = namespace
        self.car_data = car_data
        self.charging_scheduler = charging_scheduler
        self.wake_when_stale:bool = bool(wake_when_stale)
        self.unlink_grace_minutes:float = max(0.0, float(unlink_grace_minutes or 0))
        self._unlink_grace_handler = None
        self._completion_deferred = False   # charger completed while the car still reported an unfinished charge
        self.refresh_when_due_minutes:float = max(0.0, float(refresh_when_due_minutes or 0))
        self._last_due_refresh = None       # time of the last refresh allowed by due_refresh_allowed
        # Charge error watch (charge_error_check). Set by the main app from the car's YAML entry.
        self.charge_error_minutes:float = DEFAULT_CHARGE_ERROR_MINUTES
        self._start_first = None            # first start command of the current unanswered run
        self._start_last = None             # latest start command
        self._charge_error_sent = False     # one notification until the car charges, completes or is unplugged

        self.vehicle_id = vehicle_id
        self.carName = carName

        # Set up when car should be finished charging
        if isinstance(car_data.finishByHour, int):
            self.finish_by_hour = int(car_data.finishByHour)
        else:
            finish_by_hour = to_float_or_none(self.ADapi.get_state(car_data.finishByHour,
                namespace = self.namespace)
            )
            self.finish_by_hour = math.ceil(finish_by_hour) if finish_by_hour is not None else DEFAULT_FINISH_BY_HOUR
            self.ADapi.listen_state(self._finishByHourListen, car_data.finishByHour,
                namespace = self.namespace
            )

        # Switch to start charging now
        if isinstance(car_data.charge_now, str):
            self.charge_now_HA_switch:str = car_data.charge_now
            self.charge_now = self.ADapi.get_state(car_data.charge_now, namespace = self.namespace)  == 'on'
            self.ADapi.listen_state(self._chargeNowListen, car_data.charge_now,
                namespace = self.namespace
            )
        else:
            self.charge_now_HA_switch = None
            self.charge_now:bool = car_data.charge_now

        # Switch to charge only on solar
        if isinstance(car_data.charge_only_on_solar, str):
            self.charge_only_on_solar = self.ADapi.get_state(car_data.charge_only_on_solar, namespace = self.namespace)  == 'on'
            self.ADapi.listen_state(self._charge_only_on_solar_Listen, car_data.charge_only_on_solar,
                namespace = self.namespace
            )
        else:
            self.charge_only_on_solar:bool = car_data.charge_only_on_solar

        # Helper Variables:
        self.charging_on_solar:bool = False
        self.pct_start_charge:float = 100
        # Last SOC read while the cable has been in. Forgotten when the cable is disconnected.
        self._soc_since_connected:Optional[float] = None
        # kWh the owner answered in the notification sent when the car was linked to an Easee on its plug,
        # and that charger. Only used while the car is linked to that charger (session_kWh). Not persisted.
        self._session_kWh:Optional[float] = None
        self._session_kWh_charger = None

        # Charger objects:
        self.connected_charger: Optional[Charger] = None
        self.onboard_charger: Optional[Charger] = None
        self.charging_scheduler.registry.register_car(self)

        if self.car_data.charge_limit is not None:
            self.car_data.kWh_remain_to_charge:float = self.kWhRemaining()
            self.ADapi.listen_state(self.ChargeLimitChanged, self.car_data.charge_limit,
                namespace = self.namespace
            )
        else:
            self.car_data.kWh_remain_to_charge:float = -2

        # Set up listeners
        if self.car_data.charger_sensor is not None:
            self.ADapi.listen_state(self.car_ChargeCableDisconnected, self.car_data.charger_sensor,
                namespace = self.namespace,
                new = 'off'
            )

        """ TODO Departure / Maxrange handling: To be re-written before implementation
            Set a departure time in a HA datetime sensor for when car will be finished charging to 100%,
            to have a optimal battery when departing.
        """

        """ End initialization Car Class
        """

        # Functions on when to charge Car
    def _finishByHourListen(self, entity, attribute, old, new, kwargs) -> None:
        finish_by_hour = to_float_or_none(new)
        if finish_by_hour is None:
            return
        self.finish_by_hour = math.ceil(finish_by_hour)
        if self.kWhRemaining() > 0 and self.isConnected():
            self.findNewChargeTime()

    def _chargeNowListen(self, entity, attribute, old, new, kwargs) -> None:
        self.charge_now = new == 'on'
        if (
            new == 'on'
            and old == 'off'
            and self.connected_charger is not None
        ):
            self.startChargingCar()
        elif (
            new == 'off' and
            old == 'on' and
            self.kWhRemaining() > 0 and
            self.isConnected()
        ):
            self.findNewChargeTime()

    def request_charge_now(self) -> bool:
        """ 'Charge now' answered on a notification. Turns the car's charge_now helper on in HA when it has one
            (the helper listener then starts the charging), so HA and the app agree. Returns True when the caller
            must start the charging itself: the car has no helper, or the helper was already on. """

        self.charge_now = True
        if self.charge_now_HA_switch is None:
            return True
        already_on = self.ADapi.get_state(self.charge_now_HA_switch, namespace = self.namespace) == 'on'
        self.ADapi.call_service('input_boolean/turn_on',
            entity_id = self.charge_now_HA_switch,
            namespace = self.namespace,
        )
        return already_on

    def turnOff_Charge_now(self) -> None:
        """ Turns smart charging on again. """
        if self.charge_now_HA_switch is not None:
            self.ADapi.call_service('input_boolean/turn_off',
                entity_id = self.charge_now_HA_switch,
                namespace = self.namespace,
            )
        self.charge_now = False

    def _charge_only_on_solar_Listen(self, entity, attribute, old, new, kwargs) -> None:
        self.charge_only_on_solar = new == 'on'
        if new == 'on':
            self._handleChargeCompletion()
        elif new == 'off':
            if self.kWhRemaining() > 0 and self.isConnected():
                self.findNewChargeTime()

        # Functions for charge times
    def findNewChargeTimeAt(self, kwargs) -> None:
        """ Function to run when initialized and when new prices arrive. """
        if self.isConnected():
            self.findNewChargeTime()

    def findNewChargeTime(self) -> None:
        """ Find new chargetime for car. """
        if not self.isConnected():
            return
        now = self.ADapi.datetime(aware=True)
        if self.dontStopMeNow():
            return
        if self.charging_scheduled_with_updated_data():
            return
        startcharge = False
        charger_state = self.getCarChargerState()
        if self.connected_charger is None:
            if charger_state != 'NoPower':
                Registry.set_link(self, self.onboard_charger)
            else:
                return
        if self.connected_charger is None:
            # No onboard charger to link to: a guest whose session has just ended.
            return
        if (
            charger_state not in ('Disconnected', 'Complete') or
            self.connected_charger.getChargingState() not in ('Disconnected', 'Complete')
        ):
            if (
                not self.charging_on_solar
                and not self.charge_only_on_solar
            ):
                startcharge = self.charging_scheduler.queueForCharging(
                    vehicle_id = self.vehicle_id,
                    kWhRemaining = self.car_data.kWh_remain_to_charge,
                    maxAmps = self.getCarMaxAmps(),
                    voltPhase = self.connected_charger.charger_data.voltPhase,
                    finish_by_hour = self.finish_by_hour,
                    priority = self.car_data.priority,
                    name = self._queue_name(),
                    charge_below = self.car_data.charge_below_price,
                )
                self.charging_scheduler.schedule_info_update()

                if (
                    charger_state == 'Charging'
                    and not startcharge
                ):
                    start, stop = self.charging_scheduler.getChargingTime(vehicle_id = self.vehicle_id)
                    match start:
                        case None:
                            if (
                                not self.charging_scheduler.isChargingTime(vehicle_id = self.vehicle_id)
                                and not self.charging_scheduler.isWaitingForPrices(vehicle_id = self.vehicle_id)
                            ):
                                self.stopChargingCar()
                        case _ if start - timedelta(minutes=12) > now:
                            self.stopChargingCar()

    def _queue_name(self) -> str:
        """ The name in the charge plan text: 'Car', or 'Car (charger)' when charging on an external charger. """

        charger = self.connected_charger
        if charger is not None and charger is not self.onboard_charger:
            return f"{self.carName} ({charger.charger})"
        return self.carName

    def removeFromQueue(self) -> None:
        """ Removes car from chargequeue
        """
        self.charging_scheduler.removeFromQueue(vehicle_id = self.vehicle_id)

    def reports_unfinished_charge(self) -> bool:
        """ True when the car's own reading exists and is neither Complete nor Disconnected. A car without
            its own reading returns the charger's state here (getCarChargerState), so it is never True
            for a charger that says Complete. """

        state = self.getCarChargerState()
        return state is not None and state not in UNAVAIL and state not in ('Complete', 'Disconnected')

    def _handleChargeCompletion(self):
        self._completion_deferred = False
        self.turnOff_Charge_now()
        self.removeFromQueue()
        self.clear_session_kWh()
        self.car_data.kWh_remain_to_charge = -1

    def charging_scheduled_with_updated_data(self) -> bool:
        """ returns if car has charging scheduled
        """
        return self.charging_scheduler.charging_scheduled_with_updated_data(vehicle_id = self.vehicle_id,
                                                     kWhRemaining = self.car_data.kWh_remain_to_charge,
                                                     finish_by_hour = self.finish_by_hour)

        # Functions to react to car sensors
    def car_ChargeCableDisconnected(self, entity, attribute, old, new, kwargs) -> None:
        """ Charge cable disconnected for car.
        """
        self._soc_since_connected = None
        if self.connected_charger is not None:
            if self.connected_charger.getChargingState() == 'Disconnected':
                connected_vehicle = getattr(self.connected_charger, "connected_vehicle", None)
                if connected_vehicle is not None:
                    onboard_charger = getattr(connected_vehicle, "onboard_charger", None)
                    if onboard_charger is self.connected_charger:
                        self.connected_charger._CleanUpWhenChargingStopped()

    def isConnected(self) -> bool:
        """ Returns True if charge cable is connected.
        """
        if self.getLocation() == 'home':
            if self.car_data.charger_sensor is not None:
                if self.ADapi.get_state(self.car_data.charger_sensor, namespace = self.namespace) == 'on':
                    return True
                return self.external_charger_holds_car()
            if self.connected_charger is not None:
                return self.connected_charger.getChargingState() not in ['Disconnected']
            return True
        return False

    def external_charger_holds_car(self) -> bool:
        """ True when the car's own 'cable out' / 'Disconnected' must give way to the external charger it is
            linked to, because that charger still reads its cable in. Only cars whose own reading is known to
            be wrong in this way override it (Tesla_car); the others keep their own reading. """
        return False

    def paused_on_external_charger(self) -> bool:
        """ True when the external charger (Easee) the car is linked to has its cable in and stands paused
            or waiting. The car itself can still say 'Charging': old data, or it charges on its own charger
            while another car is on this one. A new ampere limit would lift the pause of an Easee. """

        charger = self.connected_charger
        return (
            charger is not None
            and charger is not self.onboard_charger
            and charger.cable_in_for_linked_car() is True
            and charger.getChargingState() == 'awaiting_start'
        )

    def asleep(self) -> bool:
        """ Returns True if car is sleeping.
        """
        if self.car_data.asleep_sensor and self._polling_of_data():
            return self.ADapi.get_state(self.car_data.asleep_sensor, namespace = self.namespace) == 'on'
        return False

    def wakeMeUp(self) -> None:
        """ Function to wake up connected cars.
        """
        pass

    def isOnline(self) -> bool:
        """ Returns True if car in online.
        """
        if self.car_data.online_sensor:
            return self.ADapi.get_state(self.car_data.online_sensor, namespace = self.namespace) == 'on'
        return True

    def getLocation(self) -> str:
        """ Returns location of the vehicle based on sones from Home Assistant.
        """
        if self.car_data.location_tracker:
            return self.ADapi.get_state(self.car_data.location_tracker, namespace = self.namespace)
        return 'home'

    def isAway(self) -> bool:
        """ Returns True if the car is known to be somewhere else than home. It may be fast charging
            there, so it gets no commands. An unavailable/unknown location is not 'away': the start
            loop keeps running then, because the repeated command is also what wakes the car.
        """
        location = self.getLocation()
        return location is not None and location != 'home' and location not in UNAVAIL

    def SoftwareUpdates(self) -> bool:
        """ Return True if car is updating software.
        """
        return False

    def forceAPIupdate(self) -> None:
        """ Function to force a new API pull on the vehicle.
        """
        pass

    def _polling_of_data(self) -> bool:
        """ Polling of data is a switch that disables communication with the car when switched off.
            TODO: Implement checks to not control/wake car if this is off.
        """
        if self.car_data.polling_switch:
            return self.ADapi.get_state(self.car_data.polling_switch, namespace = self.namespace) == 'on'
        return True

    def recentlyUpdated(self) -> bool:
        """ Returns True if car data is updated within the last 12 minutes (STALE_DATA_MINUTES).

            Was inverted (False for fresh data), so the only user, Tesla_car.wakeMeUp, sent WAKE_UP
            when the data was fresh and never when it was stale. Without a data_last_update_time
            sensor, or when its value can not be parsed, the data is treated as fresh (True) so no
            wake-up is sent on missing information. """
        if self.car_data.data_last_update_time:
            try:
                last_update = self.ADapi.convert_utc(self.ADapi.get_state(self.car_data.data_last_update_time,
                    namespace = self.namespace)
                )
                now = self.ADapi.datetime(aware=True)
                stale_time = now - last_update
            except (ValueError, TypeError) as ve:
                self.ADapi.log(
                    f"{self.carName} could not read {self.car_data.data_last_update_time}: {ve}. Treating data as fresh.",
                    level = 'DEBUG'
                )
                return True
            return stale_time < timedelta(minutes = STALE_DATA_MINUTES)
        return True

    def data_updated_since(self, since) -> bool:
        """ True if the car data was updated at or after `since` (aware datetime). Without a
            data_last_update_time sensor there is nothing to wait for, so it counts as updated. A
            configured sensor that can not be read is not fresh; LINK_CHECK_MAX still ends the wait. """
        if self.car_data.data_last_update_time:
            try:
                last_update = self.ADapi.convert_utc(self.ADapi.get_state(self.car_data.data_last_update_time,
                    namespace = self.namespace)
                )
                return last_update >= since
            except (ValueError, TypeError) as ve:
                self.ADapi.log(
                    f"{self.carName} could not read {self.car_data.data_last_update_time}: {ve}.",
                    level = 'DEBUG'
                )
                return False
        return True

    def refresh_for_link(self) -> None:
        """ Asks the car for new data before it is linked to or ruled out for a charger. """
        self.forceAPIupdate()

    def due_refresh_allowed(self) -> bool:
        """ Rate limit for the data refreshes of a car that is due to charge (refresh_when_due, and the
            NoPower wake-up in the per-minute queue check): True at most once per
            refresh_when_due_minutes (DEFAULT_REFRESH_WHEN_DUE_MINUTES when that is 0), and the time is
            stored. Not persisted: the first refresh after a restart is allowed. """
        minutes = self.refresh_when_due_minutes if self.refresh_when_due_minutes > 0 else DEFAULT_REFRESH_WHEN_DUE_MINUTES
        now = self.ADapi.datetime(aware = True)
        if self._last_due_refresh is not None and (now - self._last_due_refresh).total_seconds() < minutes * 60:
            return False
        self._last_due_refresh = now
        return True

    def refresh_when_due(self) -> None:
        """ Runs every minute from the car's own charger. Only a Tesla refreshes (Tesla_car). """
        pass

    def note_start_sent(self) -> None:
        """ A charger sent a start command for this car (startCharging and the start/resume loops).
            Starts the charge error wait on the first command, or again after a pause longer than
            CHARGE_ERROR_START_GAP_MINUTES (the app had stopped trying). """

        now = self.ADapi.datetime(aware = True)
        if (
            self._start_first is None
            or self._start_last is None
            or (now - self._start_last) > timedelta(minutes = CHARGE_ERROR_START_GAP_MINUTES)
        ):
            self._start_first = now
        self._start_last = now

    def _clear_charge_error_wait(self, allow_new_notification:bool) -> None:
        self._start_first = None
        self._start_last = None
        if allow_new_notification:
            self._charge_error_sent = False

    def charge_error_check(self) -> Optional[dict]:
        """ Runs every minute when the option `notify_charge_error` is on. Returns the facts for ONE
            notification when the app has sent start commands without a pause for charge_error_minutes
            and the car still does not charge, else None. The latest start command must be at most
            CHARGE_ERROR_ACTIVE_MINUTES old (the app is still trying).

            Not charging must be certain: the car is linked, home and plugged in, neither the car nor its
            charger reports Charging, Complete or Disconnected, and a car with a data_last_update_time
            sensor has sent new data after the first start command that is less than STALE_DATA_MINUTES
            old (a car without that sensor is judged on the time alone). Charging, Complete or a cable out
            ends the wait and allows a new notification later; a pause in the start commands only ends
            the wait. """

        first = self._start_first
        if first is None:
            return None
        charger = self.connected_charger
        if charger is None or self.isAway() or not self.isConnected():
            self._clear_charge_error_wait(allow_new_notification = True)
            return None
        car_state = self.getCarChargerState()
        charger_state = charger.getChargingState()
        if car_state == 'Disconnected' and self.external_charger_holds_car():
            car_state = charger_state
        if 'Charging' in (car_state, charger_state) or 'Complete' in (car_state, charger_state):
            self._clear_charge_error_wait(allow_new_notification = True)
            return None
        if 'Disconnected' in (car_state, charger_state):
            self._clear_charge_error_wait(allow_new_notification = True)
            return None
        now = self.ADapi.datetime(aware = True)
        if now - self._start_last > timedelta(minutes = CHARGE_ERROR_START_GAP_MINUTES):
            self._clear_charge_error_wait(allow_new_notification = False)
            return None
        if self._charge_error_sent:
            return None
        if now - first < timedelta(minutes = self.charge_error_minutes):
            return None
        if now - self._start_last > timedelta(minutes = CHARGE_ERROR_ACTIVE_MINUTES):
            return None
        if self.car_data.data_last_update_time and not (self.data_updated_since(first) and self.recentlyUpdated()):
            return None

        self._charge_error_sent = True
        soc = None
        if self.car_data.battery_sensor:
            soc = to_float_or_none(self.ADapi.get_state(self.car_data.battery_sensor, namespace = self.namespace))
        return {
            'car': self.carName,
            'charger': charger.charger,
            'car_state': car_state,
            'charger_state': charger_state,
            'minutes_trying': int((now - first).total_seconds() // 60),
            'battery_soc': soc,
            'kWh_to_charge': self.car_data.kWh_remain_to_charge,
            'finish_by_hour': self.finish_by_hour,
        }

    def dontStopMeNow(self) -> bool:
        """ Returns true if charger should not or can not be stopped.
        """
        if (
            self.charge_now
            or self.charging_on_solar
            or self.SoftwareUpdates()
        ):
            return True
        return False

    def need_from_sensors(self) -> bool:
        """ True when the car's own sensors give the kWh to charge (kWhRemaining): a charge limit and a
            battery (state of charge) sensor. Without them the estimate is a guess, so the Easee link
            notification asks the owner for the kWh. """
        return self.car_data.charge_limit is not None and self.car_data.battery_sensor is not None

    def session_kWh(self) -> Optional[float]:
        """ The kWh answered in the Easee link notification, while the car is still linked to that charger. """
        if self._session_kWh is not None and self.connected_charger is self._session_kWh_charger:
            return self._session_kWh
        return None

    def set_session_kWh(self, kWh:float, charger) -> None:
        """ The kWh to charge in this session on `charger`. It replaces the estimate while the car stays linked
            there; learned values (max_kWh_charged, battery size) are not changed. """
        self._session_kWh = float(kWh)
        self._session_kWh_charger = charger
        self.car_data.kWh_remain_to_charge = float(kWh)

    def clear_session_kWh(self) -> None:
        self._session_kWh = None
        self._session_kWh_charger = None

    def kWhRemaining(self) -> float:
        """ Calculates kWh remaining to charge car from battery sensor/size and charge limit.
            The kWh answered in the Easee link notification (session_kWh) wins while the car is linked there.
        """
        if self.session_kWh() is not None:
            return self.car_data.kWh_remain_to_charge
        if self.car_data.charge_limit:
            battery_pct = self.car_battery_soc()
            if battery_pct is None:
                return float(self.car_data.kWh_remain_to_charge)
            limit_pct = self.ADapi.get_state(self.car_data.charge_limit, namespace = self.namespace)
            try:
                battery_pct = float(battery_pct)
                limit_pct = float(limit_pct)
            except (ValueError, TypeError) as ve:
                return float(self.car_data.kWh_remain_to_charge)
            except Exception as e:
                return self.car_data.kWh_remain_to_charge

            if battery_pct < limit_pct:
                percentRemainToCharge = limit_pct - battery_pct
                self.car_data.kWh_remain_to_charge = (percentRemainToCharge / 100) * self.car_data.battery_size
            else:
                self.car_data.kWh_remain_to_charge = -1
            return self.car_data.kWh_remain_to_charge
        return -2

    def car_battery_soc(self) -> Optional[float]:
        """ Returns battery State of charge. None when it can not be read, none is cached since the
            cable went in and a kWh to charge is stored: kWhRemaining then keeps that stored kWh.
        """
        SOC = -1
        if self.car_data.battery_sensor:
            try:
                SOC = float(self.ADapi.get_state(self.car_data.battery_sensor, namespace = self.namespace))
            except (ValueError, TypeError) as ve:
                self.ADapi.log(
                    f"{self.carName} Not able to get SOC. Trying alternative calculations. ValueError: {ve}",
                    level = 'DEBUG'
                )
        if SOC != -1:
            if (
                SOC != self._soc_since_connected
                and self.car_data.charger_sensor is not None
                and self.isConnected()
            ):
                self._soc_since_connected = SOC
        elif self._soc_since_connected is not None:
            SOC = self._soc_since_connected
        else:
            try:
                kWhRemain = float(self.car_data.kWh_remain_to_charge)
            except Exception:
                kWhRemain = -1
            if kWhRemain > 0:
                # owner: keep the last known kWh rather than guess the battery level (after a restart).
                return None
            if kWhRemain == -1:
                SOC = 100
            else:
                SOC = 10
        return SOC

    def changeChargeLimit(self, chargeLimit:int = 100 ) -> None:
        """ Change charge limit.
        """
        if self.isAway():
            return
        if self.car_data.charge_limit is None or str(self.car_data.charge_limit).startswith('sensor.'):
            # number/set_value can not write to a read-only sensor (Audi 'target_state_of_charge' sensor).
            self.ADapi.log(
                f"{self.carName} charge_limit {self.car_data.charge_limit} is not a writable number entity. "
                f"Not changing charge limit to {chargeLimit}.",
                level = 'DEBUG'
            )
            return
        old_limit = to_float_or_none(self.ADapi.get_state(self.car_data.charge_limit, namespace = self.namespace))
        if old_limit is not None:
            self.car_data.old_charge_limit = old_limit
        self.ADapi.call_service('number/set_value',
            value = chargeLimit,
            entity_id = self.car_data.charge_limit,
            namespace = self.namespace
        )

    def ChargeLimitChanged(self, entity, attribute, old, new, kwargs) -> None:
        """ Charge limit changed.
        """
        if self.connected_charger is not None:
            new_limit = to_float_or_none(new)
            if new_limit is None:
                self.ADapi.log(f"{self.carName} new charge limit: {new} is not a number.", level = 'DEBUG')
                return
            self.car_data.current_charge_limit = int(new_limit)
            old_limit = to_float_or_none(old)
            if old_limit is not None:
                self.car_data.old_charge_limit = int(old_limit)
            try:
                battery_state = float(self.ADapi.get_state(self.car_data.battery_sensor,
                    namespace = self.namespace)
                )
            except (ValueError, TypeError) as ve:
                self.ADapi.log(
                    f"{self.carName} battery state not readable when setting new charge limit: {new}. Error: {ve}",
                    level = 'DEBUG'
                )
                return
            if battery_state > float(new):
                self.connected_charger._CleanUpWhenChargingStopped()

            elif self.kWhRemaining() > 0 and self.isConnected():
                self.findNewChargeTime()

    def isChargingAtMaxAmps(self) -> bool:
        """ Returns True if the charging speed is at maximum.
        """
        if self.car_data.car_limit_max_ampere is None:
            return self.connected_charger.getmaxChargingAmps() <= self.connected_charger.charger_data.ampereCharging
        return self.car_data.car_limit_max_ampere <= self.connected_charger.charger_data.ampereCharging

    def getCarMaxAmps(self) -> int:
        if self.car_data.car_limit_max_ampere is None:
            return self.connected_charger.getmaxChargingAmps()
        return self.car_data.car_limit_max_ampere

    def getCarChargerState(self) -> str:
        """ Returns the charging state of the car.
            Valid returns: 'Complete' / None / 'Stopped' / 'Charging' / 'Disconnected' / 'NoPower'
            ('Starting' is reported as 'Charging').

            Read order: the car's own charger_sensor 'charging_state' attribute first, then the
            connected charger's state when the car has no own reading, None at the very end.
            An unlinked car (connected_charger is None) therefore returns its OWN state; it used to
            return False, which made it impossible for findCarConnectedToCharger to ever match an
            unlinked car. The matching rules decide what to do with the state, not this read.
        """
        if self.car_data.charger_sensor is not None:
            try:
                state = self.ADapi.get_state(self.car_data.charger_sensor,
                    namespace = self.namespace,
                    attribute = 'charging_state'
                )
            except (ValueError, TypeError) as ve:
                self.ADapi.log(
                    f"{self.carName} Could not get attribute = 'charging_state' from: "
                    f"{self.ADapi.get_state(self.car_data.charger_sensor, namespace = self.namespace)} "
                    f"Error: {ve}",
                    level = 'DEBUG'
                )
            else:
                if state == 'Starting':
                    state = 'Charging'
                if state is not None:
                    return state
                # No 'charging_state' attribute (Audi plug binary_sensor, generic cars): fall back to the
                # charger below. An unavailable/unknown/missing entity still returns None as before.
                sensor_state = self.ADapi.get_state(self.car_data.charger_sensor, namespace = self.namespace)
                if sensor_state is None or sensor_state in UNAVAIL:
                    return None

        if self.connected_charger is not None:
            return self.connected_charger.getChargingState()
        return None

    def plug_state_without_own_state(self) -> Optional[bool]:
        """ The plug sensor (charger_sensor) of a car that has no 'charging_state' of its own (a car
            under `cars:`): True for 'on', False for 'off'. None when there is no plug sensor, when the
            car reports a charging state of its own, and for an unavailable, unknown or missing reading. """

        if self.car_data.charger_sensor is None:
            return None
        try:
            own_state = self.ADapi.get_state(self.car_data.charger_sensor,
                namespace = self.namespace,
                attribute = 'charging_state'
            )
            plug = self.ADapi.get_state(self.car_data.charger_sensor, namespace = self.namespace)
        except (ValueError, TypeError):
            return None
        if own_state is not None or plug not in ('on', 'off'):
            return None
        return plug == 'on'

    def startChargingCar(self) -> None:
        """ Starts controlling charger.
        """
        if (
            self.getCarChargerState() == 'Stopped'
            or self.connected_charger.getChargingState() in {'awaiting_start', 'Stopped'}
        ):
            self.connected_charger.startCharging()
        elif self.getCarChargerState() == 'Complete':
            self.connected_charger._CleanUpWhenChargingStopped()

    def stopChargingCar(self, force_stop:bool = False) -> None:
        """ Stops controlling charger.
        """
        if self.connected_charger.getChargingState() in ('Charging', 'Starting'):
            self.connected_charger.stopCharging(force_stop = force_stop)


class Tesla_car(Car):

    def __init__(self, api,
        namespace,
        carName,
        car_data,
        charging_scheduler,
        wake_when_stale:bool = True,
        unlink_grace_minutes:float = STALE_DATA_MINUTES,
        refresh_when_due_minutes:float = DEFAULT_REFRESH_WHEN_DUE_MINUTES,
    ):

        self.vehicle_id = None
        if car_data.online_sensor is not None:
            self.vehicle_id = api.get_state(car_data.online_sensor,
                namespace = namespace,
                attribute = 'id'
            )
        if self.vehicle_id is None:
            # Tesla integration not loaded yet: without this fallback two Teslas would both get None
            # and overwrite each other in the Registry.
            api.log(
                f"{carName}: no 'id' attribute on {car_data.online_sensor}. Using '{carName}' as vehicle id. "
                "Tesla API commands will fail until the app is reloaded with the integration running.",
                level = 'ERROR'
            )
            self.vehicle_id = carName

        super().__init__(
            api = api,
            namespace = namespace,
            carName = carName,
            vehicle_id = self.vehicle_id,
            car_data = car_data,
            charging_scheduler = charging_scheduler,
            wake_when_stale = wake_when_stale,
            unlink_grace_minutes = unlink_grace_minutes,
            refresh_when_due_minutes = refresh_when_due_minutes,
        )
        self.onboard_charger = None

        if car_data.charger_sensor is not None:
            self.ADapi.listen_state(self.car_charging_state_changed, car_data.charger_sensor,
                namespace = namespace,
                attribute = 'charging_state'
            )

        if self.car_data.destination_location_tracker:
           self.ADapi.listen_state(self.destination_updated, self.car_data.destination_location_tracker,
            namespace = self.namespace
        )

        """ End initialization Tesla Car Class
        """

    def car_charging_state_changed(self, entity, attribute, old, new, kwargs) -> None:
        if new is None or new in UNAVAIL:
            # Integration outage: no decision (and no unlink) on a missing value.
            return
        if self.connected_charger is None:
            self._cancel_unlink_grace()
            return

        if new == 'Starting':
            new = 'Charging'
        if new == 'Complete' and self._completion_deferred:
            # The charger completed earlier and was held back until the car agreed (_CleanUpWhenChargingStopped).
            self._completion_deferred = False
            if self.connected_charger.getChargingState() == 'Complete':
                self.connected_charger._CleanUpWhenChargingStopped()
        if self.connected_charger.compareChargingState(
            car_status = new
        ):
            # Car and charger agree again: a pending grace check is no longer needed.
            grace_was_pending = self._unlink_grace_handler is not None
            self._cancel_unlink_grace()
            if grace_was_pending:
                self._replan_if_plan_lost()
            return

        if (
            self.unlink_grace_minutes > 0
            and self.connected_charger is not self.onboard_charger
        ):
            # Cloud data from a (sleeping) car can be old or wrong while the external charger is the
            # real sensor. Give the car time to report again before unlinking.
            if self._unlink_grace_handler is None or not self.ADapi.timer_running(self._unlink_grace_handler):
                self.ADapi.log(f"State of {self.carName} is {new} not equal to charger {self.connected_charger.getChargingState()}. Waiting {self.unlink_grace_minutes:g} min before unlinking") ###
                self.ADapi.log(f"{self.carName}: car {new}, raw {self.connected_charger.charger} status {self.ADapi.get_state(self.connected_charger.charger_data.charger_sensor, namespace = self.namespace)}") ###
                self._unlink_grace_handler = self.ADapi.run_in(self._unlink_if_still_mismatched,
                    self.unlink_grace_minutes * 60,
                    charger = self.connected_charger
                )
            return

        self.ADapi.log(f"State of car is {new} not equal to charger: {self.connected_charger.getChargingState()}. Need to unlink") ###
        self._unlink_and_try_onboard()

    def check_paused_mismatch(self) -> None:
        """ Runs every minute (Tesla_charger.check_unlinked). The external charger stands paused while the car
            says 'Charging' or 'Stopped': it may be on its own charger, with another car on the external one.
            No event comes when the car reported before the charger was paused, so the grace period is started
            here. It is not shortened by old data: see fresh_since in _unlink_if_still_mismatched. """

        if self.unlink_grace_minutes <= 0 or not self.paused_on_external_charger():
            return
        if self._unlink_grace_handler is not None and self.ADapi.timer_running(self._unlink_grace_handler):
            return
        if self.getCarChargerState() not in ('Charging', 'Stopped'):
            return
        self._unlink_grace_handler = self.ADapi.run_in(self._unlink_if_still_mismatched,
            self.unlink_grace_minutes * 60,
            charger = self.connected_charger,
            fresh_since = self.ADapi.datetime(aware = True)
        )

    def _cancel_unlink_grace(self) -> None:
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._unlink_grace_handler, name = self.carName):
            self._unlink_grace_handler = None

    def _unlink_if_still_mismatched(self, kwargs) -> None:
        """ Grace period over: unlink only if the same charger is still linked and the car's current
            state still differs from it. A missing value (unavailable) is no evidence, so keep the link.
            fresh_since (check_paused_mismatch): the car must have sent data after that time, else its state
            can be from before the pause, and it is read again in a minute. """
        self._unlink_grace_handler = None
        charger = kwargs.get('charger')
        if self.connected_charger is None or self.connected_charger is not charger:
            return
        state = self.ADapi.get_state(self.car_data.charger_sensor,
            namespace = self.namespace,
            attribute = 'charging_state'
        )
        if state is None or state in UNAVAIL:
            self.ADapi.log(f"{self.carName}: grace period over, car state is {state}. Keeping link") ###
            return
        if state == 'Starting':
            state = 'Charging'
        if charger.compareChargingState(car_status = state):
            self.ADapi.log(f"{self.carName}: grace period over, car reports {state} and matches charger. Keeping link") ###
            self._replan_if_plan_lost()
            return
        fresh_since = kwargs.get('fresh_since')
        if fresh_since is not None and not self.data_updated_since(fresh_since):
            self._unlink_grace_handler = self.ADapi.run_in(self._unlink_if_still_mismatched, 60,
                charger = charger,
                fresh_since = fresh_since
            )
            return
        self.ADapi.log(f"State of car is {state} not equal to charger: {charger.getChargingState()} after grace period. Need to unlink") ###
        self._unlink_and_try_onboard()
        if state == 'Charging' and self.connected_charger is not None and self.connected_charger is self.onboard_charger:
            # It charged on its own charger while it was linked elsewhere. Linking plans it, but an unchanged
            # plan returns there without a stop. ChargingStarted stops it outside its charging time.
            self.onboard_charger.ChargingStarted(None, None, None, None, {})

    def external_charger_holds_car(self) -> bool:
        """ A Tesla whose charging is paused by an external charger (Easee) unlocks its charge port and reports
            its cable out / 'Disconnected' for a while, with the cable still in. While the external charger it
            is linked to reads its cable in, that charger decides: the plan stays, and the unlink grace period
            settles a car that really left (a wrong link). """

        charger = self.connected_charger
        return (
            charger is not None
            and charger is not self.onboard_charger
            and charger.cable_in_for_linked_car() is True
        )

    def _replan_if_plan_lost(self) -> None:
        """ Safety net after a car/charger mismatch that ended with the link kept: if the car lost its plan in
            between and still needs charge, it is planned again. Without it, nothing re-plans a car that waits
            on an external charger until the next cable event or new prices. """

        if self.charging_scheduler.isQueued(vehicle_id = self.vehicle_id):
            return
        if self.charging_on_solar or self.charge_only_on_solar:
            return
        if self.kWhRemaining() > 0 and self.isConnected():
            self.ADapi.log(f"{self.carName}: no charge plan after the car matched {getattr(self.connected_charger, 'charger', None)} again. Planning") ###
            self.findNewChargeTime()

    def _unlink_and_try_onboard(self) -> None:
        """ Unlinks the car. The onboard charger does not look for its car while the car is linked to
            an external charger, so it is asked to look now. """
        was_external = self.connected_charger is not self.onboard_charger
        charger = Registry.unlink(self)
        if was_external and self.onboard_charger is not None:
            self.onboard_charger.findCarConnectedToCharger()
        if charger is not None:
            charger.car_unlinked()

    def refresh_for_link(self) -> None:
        """ Wakes a sleeping car that is not charging (unless wake_when_stale is false) and
            presses force data update, so the charger link rests on data from now. """
        if not self._polling_of_data() or self.getLocation() != 'home':
            return
        charging_state = self.ADapi.get_state(self.car_data.charger_sensor,
            namespace = self.namespace,
            attribute = 'charging_state'
        )
        asleep = self.asleep()
        if charging_state != 'Charging' and asleep and self.wake_when_stale:
            self.ADapi.call_service('tesla_custom/api',
                namespace = self.namespace,
                command = 'WAKE_UP',
                parameters = { 'path_vars': {'vehicle_id': self.vehicle_id}, 'wake_if_asleep' : True}
            )
        self.forceAPIupdate()

    def refresh_when_due(self) -> None:
        """ A car that is due to charge now (Scheduler.isChargingTime for this car) but has no charging
            state (None / unknown / unavailable) can not be started: startChargingCar needs 'Stopped'.
            It is asked for new data with wakeMeUp at most once per refresh_when_due_minutes (0 = off):
            the force-data-update press is sent whether or not the car says it is asleep, and WAKE_UP only
            under the wakeMeUp rule (wake_when_stale, stale data and asleep). Nothing is sent to a car
            that is not home, that has polling off, or that is linked to an external charger (its state
            is then read from that charger). """
        if self.refresh_when_due_minutes <= 0 or self.car_data.charger_sensor is None:
            return
        if self.connected_charger is not None and self.connected_charger is not self.onboard_charger:
            return
        if not self._polling_of_data() or self.getLocation() != 'home':
            return
        charging_state = self.ADapi.get_state(self.car_data.charger_sensor,
            namespace = self.namespace,
            attribute = 'charging_state'
        )
        if charging_state is not None and charging_state != '' and charging_state not in UNAVAIL:
            return
        if not self.charging_scheduler.isChargingTime(vehicle_id = self.vehicle_id):
            return
        if not self.due_refresh_allowed():
            return
        self.ADapi.log(f"{self.carName}: due to charge but charging state is {charging_state}, link {getattr(self.connected_charger, 'charger', None)}. Asking the car for new data") ###
        self.wakeMeUp()

    def wakeMeUp(self) -> None:
        """ Function to wake up connected cars.
            WAKE_UP is sent only when the data is STALE (older than STALE_DATA_MINUTES), the car is
            asleep and `wake_when_stale` is true; the force-data-update press is always sent.
            A car that is not home is left alone. """
        if self._polling_of_data() and self.getLocation() == 'home':
            # The binary sensor state is on/off; the charging state lives in its 'charging_state' attribute.
            charging_state = self.ADapi.get_state(self.car_data.charger_sensor,
                namespace = self.namespace,
                attribute = 'charging_state'
            )
            if charging_state not in ('Complete', 'Disconnected'):
                if (
                    self.wake_when_stale
                    and not self.recentlyUpdated()
                    and self.asleep()
                ):
                    self.ADapi.call_service('tesla_custom/api',
                        namespace = self.namespace,
                        command = 'WAKE_UP',
                        parameters = { 'path_vars': {'vehicle_id': self.vehicle_id}, 'wake_if_asleep' : True}
                    )
                self.forceAPIupdate()

    def SoftwareUpdates(self) -> bool:
        """ Return True if car is updating software.
        """
        if self.car_data.software_update is None:
            return False
        in_progress = self.ADapi.get_state(self.car_data.software_update, namespace = self.namespace, attribute = 'in_progress')
        if in_progress in (False, None):
            return False
        return self.ADapi.get_state(self.car_data.software_update, namespace = self.namespace) not in UNAVAIL

    def forceAPIupdate(self) -> None:
        """ Function to force a new API pull on the vehicle.
        """
        if self._polling_of_data():
            self.ADapi.create_task(self._force_API_update())

    async def _force_API_update(self):
        await self.ADapi.call_service('button/press',
            namespace = self.namespace,
            entity_id = self.car_data.force_data_update
        )

    def destination_updated(self, entity, attribute, old, new, kwargs) -> None:
        """ Get arrival time if destination == 'home'
            and use estimated battery on arrival to calculate chargetime.
        """
        if new == 'home' and self.car_data.arrival_time is not None:
            energy_at_arrival = to_float_or_none(self.ADapi.get_state(self.car_data.arrival_time,
                namespace = self.namespace,
                attribute='Energy at arrival'
            ))
            if energy_at_arrival is not None and energy_at_arrival > 0:
                self.car_data.kWh_remain_to_charge = self.car_data.pref_charge_limit - energy_at_arrival
                # TODO: Verify and add to charge queue based on arrival time


# The audiconnect charge targets accept 20-100 % in steps of 5 (audiconnect number.py, _SOC_MIN/_SOC_MAX/_SOC_STEP).
AUDI_SOC_MIN = 20
AUDI_SOC_MAX = 100
AUDI_SOC_STEP = 5

class Audi_car(Car):
    """ Audi Connect (audiconnect) car. WORK IN PROGRESS, never ran on a real car.
        Same as a car under `cars:` (the plug binary_sensor has no 'charging_state' attribute) except that a
        new charge limit is rounded to what the integration accepts. The app never wakes or refreshes an Audi:
        audiconnect's refresh_vehicle_data counts against a daily API limit (its README, "Refresh Vehicle
        Data"), so forceAPIupdate and wakeMeUp stay the no-ops of Car. The location is the "Position"
        device_tracker (home / not_home / a zone, `unavailable` when the car sent no position); without that
        entity the car counts as home (Car.getLocation). """

    def changeChargeLimit(self, chargeLimit:int = 100) -> None:
        limit = to_float_or_none(chargeLimit)
        if limit is None:
            return
        rounded = int(min(AUDI_SOC_MAX, max(AUDI_SOC_MIN, AUDI_SOC_STEP * math.floor(limit / AUDI_SOC_STEP + 0.5))))
        if rounded != limit:
            self.ADapi.log(
                f"{self.carName} charge limit {chargeLimit} rounded to {rounded} (audiconnect accepts "
                f"{AUDI_SOC_MIN}-{AUDI_SOC_MAX} in steps of {AUDI_SOC_STEP}).",
                level = 'DEBUG'
            )
        super().changeChargeLimit(rounded)
