from __future__ import annotations

import math
from typing import Iterable, Optional

from electrical_cars import Car
from utils import UNAVAIL, cancel_timer_handler, cancel_listen_handler, to_float_or_none

from registry import Registry
from guest import GuestManager, DEFAULT_GUEST_REMOVE_AFTER_MINUTES, DEFAULT_GUEST_RESUME_MINUTES

# Easee: resume resends at 60 s while 'ready_to_charge' before backing off to EASEE_READY_BACKOFF_SECONDS.
# Wake-up / force-update rounds (10 min apart) per cable event while no car is linked to the Easee; 0 = no limit.
DEFAULT_LINK_MAX_ROUNDS = 6
EASEE_READY_RESENDS_AT_60S = 10
EASEE_READY_BACKOFF_SECONDS = 600
# Easee: minutes a zero `_current` sample must hold while 'charging' before ampereCharging is set to 0.
EASEE_ZERO_CURRENT_MINUTES = 3
# Easee: minimum ampere when locked to 3 phase, and the minimum to go back to when it no longer is.
EASEE_MIN_AMPERE_3_PHASE = 11
EASEE_MIN_AMPERE_DEFAULT = 6
# Easee: pause commands sent per episode of charging with no linked car, and the seconds before each is verified.
EASEE_UNLINKED_PAUSE_TRIES = 5
EASEE_UNLINKED_PAUSE_SECONDS = 60

class Charger:

    def __init__(self, api,
        namespace:str,
        charger:str,
        charger_id:str,
        charger_data,
        charging_scheduler,
        notify_app,
        recipients,
    ):

        self.manager = api
        self.ADapi = api.ADapi
        self.connected_vehicle: Optional[Car] = None
        self.namespace = namespace
        self.charger = charger
        self.charger_id = charger_id
        self.charger_data = charger_data
        self.charging_scheduler = charging_scheduler
        self.notify_app = notify_app
        self.recipients = recipients

        # Helpers
        self.checkCharging_handler = None
        self.doNotStartMe:bool = False
        self._recheck_findCarConnectedToCharger_handler = None
        self._link_check_handler = None
        self._link_cycle_start = None
        self._link_check_attempts:int = 0
        # Wake-up rounds started since the cable event, the start of the last one, and whether the
        # 'no car found' notification has been sent (see _find_car_with_fresh_data). Easee sets link_max_rounds.
        self.link_max_rounds:int = DEFAULT_LINK_MAX_ROUNDS
        self._link_rounds:int = 0
        self._link_last_round_start = None
        self._link_notified:bool = False
        self.reason_for_no_current_handler = None
        self.session_start_charge:float = 0.0

        self.charging_scheduler.registry.register_charger(self)

        # Switch to allow guest to charge: the GuestManager owns the guest car, the switch listener
        # and the create / tear-down sequence (see guest.py).
        self.guest_manager: Optional[GuestManager] = None
        if isinstance(charger_data.guest, str):
            self.guest_manager = GuestManager(api = api, charger = self)
            self.guestCharging = self.guest_manager.switch_is_on
        else:
            self.guestCharging = False

        # Switch to allow current when preheating
        if isinstance(charger_data.idle_current, str):
            self.idle_current = self.ADapi.get_state(charger_data.idle_current, namespace = namespace) == 'on'
            self.ADapi.listen_state(self.idle_currentListen, charger_data.idle_current,
                namespace = namespace
            )
        else:
            self.idle_current = False

        if self.charger_data.charging_amps is not None:
            self.ADapi.listen_state(self.updateAmpereCharging, self.charger_data.charging_amps,
                namespace = namespace
            )

        """ End initialization Charger Class """

    @property
    def _guest_car(self) -> Optional[Car]:
        """ The guest car of this charger, or None. Kept for callers that read it directly. """
        return self.guest_manager.guest if self.guest_manager is not None else None

    def findCarConnectedToCharger(self) -> bool:
        """ A check to see if a car is connected to the charger """

        if self.getChargingState() in ('Disconnected', 'Complete', 'NoPower'):
            self._cancel_link_check()
            return False

        if self._link_needs_fresh_data():
            if self._find_car_with_fresh_data():
                return True
        elif self._find_and_link():
            return True

        if self.connected_vehicle is None and not self._own_car_linked_elsewhere():
            if cancel_timer_handler(ADapi = self.ADapi, handler = self._recheck_findCarConnectedToCharger_handler, name = self.charger):
                self._recheck_findCarConnectedToCharger_handler = self.ADapi.run_in(self._recheck_findCarConnectedToCharger, 120)
        return False

    def _own_car_linked_elsewhere(self) -> bool:
        """ True for a car's own charger while that car is linked to another charger: there is no car
            to look for until that link ends (Car._unlink_and_try_onboard). """

        return any(
            car.onboard_charger is self and car.connected_charger not in (None, self)
            for car in self._cars
        )

    def _link_evidence_ok(self, car_state) -> bool:
        """ Whether a car state is evidence enough to link the car to this charger in
            findCarConnectedToCharger. An unlinked car used to read as False there and could never
            match; now it reads its own state, so this fence keeps the old reachable outcomes:
            a None state (no reading) is never evidence. Easee tightens it to 'NoPower' only. """

        return car_state is not None

    def _plug_link_evidence_ok(self, car) -> bool:
        """ Whether a car whose plug sensor has no charging state of its own (a car under `cars:`, an Audi)
            may be linked to this charger on its plug sensor. Only the Easee allows it. """

        return False

    # ---- linking: candidates and fresh data ------------------------------------------- #
    # Seconds between checks while waiting for the cars to report again after a wake-up,
    # the number of checks before the cached data is used as it is, and the minutes before a new
    # wake-up round may start for the same charger.
    LINK_CHECK_SECONDS = 30
    LINK_CHECK_MAX = 8
    LINK_CYCLE_COOLDOWN_MINUTES = 10

    def _link_needs_fresh_data(self) -> bool:
        """ True when a car may only be linked on data that is newer than the cable event, because
            more than one car could be the one that is connected. Chargers with a single possible
            car (the onboard chargers) never need it. Easee overrides this. """

        return False

    def _link_candidates(self, fresh_since = None) -> tuple:
        """ Cars that match the state of this charger, as (candidates, unverified).
            With fresh_since, a matching car whose data is older than that is returned as
            unverified instead of as a candidate.
            A car that matches on its plug sensor only (_plug_link_evidence_ok) is returned only when
            no car matches on its own state: a car that reports 'NoPower' is the stronger evidence,
            and the links of those cars stay as they were. """

        candidates:list = []
        unverified:list = []
        plug_candidates:list = []
        plug_unverified:list = []
        for car in self._cars:
            if not car._polling_of_data() or not car.isConnected():
                continue

            car_state = car.getCarChargerState()
            if (
                (car.connected_charger is None or car_state == 'NoPower')
                and self._link_evidence_ok(car_state)
                and self.compareChargingState(car_status = car_state)
            ):
                found, waiting = candidates, unverified
            elif self._plug_link_evidence_ok(car):
                found, waiting = plug_candidates, plug_unverified
            else:
                continue
            if fresh_since is not None and not car.data_updated_since(fresh_since):
                waiting.append(car)
            else:
                found.append(car)
        if not candidates and not unverified:
            return plug_candidates, plug_unverified
        return candidates, unverified

    def _link_car(self, car:Car) -> None:
        self._cancel_link_check(reset_rounds = True)
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._recheck_findCarConnectedToCharger_handler, name = self.charger):
            self._recheck_findCarConnectedToCharger_handler = None
        Registry.set_link(car, self)
        self._car_linked(car)
        self.kWhRemaining()
        self.connected_vehicle.findNewChargeTime()
        self._register_battery_soc_for_calculation()

    def _car_linked(self, car:Car) -> None:
        """ A car has just been linked by _link_car (not at startup from the persisted link). Easee overrides this. """
        pass

    def _find_and_link(self, fresh_since = None, accept_unverified:bool = False) -> bool:
        """ Links the car that matches this charger. With more than one match nothing is linked:
            the first car in the list used to win, which linked a sleeping car with old data. """

        candidates, unverified = self._link_candidates(fresh_since = fresh_since)
        if accept_unverified:
            candidates += unverified
            unverified = []
        if len(candidates) == 1 and not unverified:
            self._link_car(candidates[0])
            return True
        return False

    def _link_contenders(self) -> list:
        """ Cars that may be the one connected to this charger: at home, polled, not a guest, not
            already charging and not linked to another external charger. """

        contenders:list = []
        for car in self._cars:
            if getattr(car, 'is_guest', False) or not car._polling_of_data():
                continue
            if car.getLocation() != 'home':
                continue
            if car.connected_charger not in (None, self, car.onboard_charger):
                continue
            if car.getCarChargerState() == 'Charging':
                continue
            contenders.append(car)
        return contenders

    def _find_car_with_fresh_data(self) -> bool:
        """ More than one car can be the one on this charger, and a car that sleeps reports
            'NoPower' from old data. The cars that are not charging are woken and their data
            is refreshed once per LINK_CYCLE_COOLDOWN_MINUTES, at most link_max_rounds times per cable
            event (then one notification, and the cars are left alone). A car is linked only when it is the
            only one that still matches on data newer than that. Waiting for the data takes at
            most LINK_CHECK_MAX * LINK_CHECK_SECONDS, then the cached data is used. """

        if len([c for c in self._cars if not getattr(c, 'is_guest', False)]) < 2:
            return self._find_and_link()

        now = self.ADapi.datetime(aware = True)
        contenders = self._link_contenders()
        cooldown = self.LINK_CYCLE_COOLDOWN_MINUTES * 60
        if self._link_rounds >= self.link_max_rounds > 0:
            # All rounds are used: no more wake-ups or force updates. A car is still linked when it
            # reports 'NoPower' by itself on data newer than the last round. The notification comes
            # when the last round's slot has passed, once per cable event.
            if self._link_last_round_start is not None and (now - self._link_last_round_start).total_seconds() >= cooldown:
                if not self._link_notified:
                    self._link_notified = True
                    self._notify_no_car_found()
                return self._find_and_link(fresh_since = self._link_last_round_start)
            if self._link_cycle_start is None:
                return self._find_and_link(fresh_since = self._link_last_round_start)
        elif (
            self._link_cycle_start is None
            or (now - self._link_cycle_start).total_seconds() > cooldown
        ):
            self._link_cycle_start = now
            self._link_last_round_start = now
            self._link_rounds += 1
            self._link_check_attempts = 0
            for car in contenders:
                car.refresh_for_link()

        waiting = [
            c for c in contenders
            if not c.data_updated_since(self._link_cycle_start)
        ]
        if waiting and self._link_check_attempts < self.LINK_CHECK_MAX:
            if not self._link_check_running():
                self._link_check_handler = self.ADapi.run_in(self._link_check, self.LINK_CHECK_SECONDS)
            return False

        return self._find_and_link(
            fresh_since = self._link_cycle_start,
            accept_unverified = self._link_check_attempts >= self.LINK_CHECK_MAX
        )

    def _notify_no_car_found(self) -> None:
        """ The wake-up rounds are used up and no car was linked. Easee overrides this. """
        pass

    def _link_check_running(self) -> bool:
        return (
            self._link_check_handler is not None
            and self.ADapi.timer_running(self._link_check_handler)
        )

    def _cancel_link_check(self, reset_rounds:bool = False) -> None:
        """ reset_rounds: a car was linked or the cable is out, so the next cable event gets all its rounds. """
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._link_check_handler, name = self.charger):
            self._link_check_handler = None
        self._link_cycle_start = None
        if reset_rounds:
            self._link_rounds = 0
            self._link_last_round_start = None
            self._link_notified = False

    def _link_check(self, kwargs) -> None:
        """ Waits for the woken cars to report again, asks the ones that have not, then tries to link. """

        self._link_check_handler = None
        self._link_check_attempts += 1
        if self._link_cycle_start is None or self.connected_vehicle is not None:
            return
        for car in self._link_contenders():
            if not car.data_updated_since(self._link_cycle_start):
                self.ADapi.log(f"{self.charger}: {car.carName} has not reported since {self._link_cycle_start:%H:%M:%S} ({self._link_check_attempts})") ###
                car.forceAPIupdate()
        self.findCarConnectedToCharger()

    def _recheck_findCarConnectedToCharger(self, kwargs) -> None:
        if self.connected_vehicle is None:
            self.findCarConnectedToCharger()

    def kWhRemaining(self) -> float:
        """ Calculates kWh remaining to charge from car battery sensor/size and charge limit.
            If those are not available it uses session energy to estimate how much is needed to charge """

        chargingState = self.getChargingState()
        if chargingState in ('Complete', 'Disconnected'):
            if self.guestCharging and self.connected_vehicle is not None:
                self.connected_vehicle.car_data.kWh_remain_to_charge = -1
            return -1

        if self.connected_vehicle is not None:
            kWhRemain:float = self.connected_vehicle.kWhRemaining()
            if kWhRemain > -2:
                return kWhRemain

            if self.charger_data.session_energy:
                session = to_float_or_none(self.ADapi.get_state(self.charger_data.session_energy, namespace = self.namespace))
                if session is None:
                    # Unavailable session sensor: keep the current estimate.
                    return self.connected_vehicle.car_data.kWh_remain_to_charge

                if self.guestCharging:
                    kWh_remain = self.connected_vehicle.car_data.kWh_remain_to_charge - session
                    if kWh_remain > 2:
                        return kWh_remain
                    else:
                        return 10

                self.connected_vehicle.car_data.kWh_remain_to_charge = self.connected_vehicle.car_data.max_kWh_charged - session
                return self.connected_vehicle.car_data.kWh_remain_to_charge
        
        return -1

    def compareChargingState(self, car_status:str) -> bool:
        """ Returns True if car and charger match charging state """

        charger_status = self.getChargingState()
        return car_status == charger_status

    def getChargingState(self) -> str:
        """ Returns the charging state of the charger.
            Valid returns: 'Complete' / None / 'Stopped' / 'Charging' / 'Disconnected' / 'Starting' / 'NoPower' """

        if self.charger_data.charger_sensor is not None:
            if self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace) == 'on':
                # Connected
                if self.charger_data.charger_switch is not None:
                    if self.ADapi.get_state(self.charger_data.charger_switch, namespace = self.namespace) == 'on':
                        return 'Charging'
                    elif self.connected_vehicle is not None and self.connected_vehicle.car_data.kWh_remain_to_charge > 0:
                        return 'Stopped'
                    else:
                        return "Complete"
                return 'Stopped'
            return 'Disconnected'
        return None

    def getChargerPower(self) -> float:
        """ Returns charger power in kWh """

        pwr = self.ADapi.get_state(self.charger_data.charger_power, namespace = self.namespace)
        try:
            pwr = float(pwr)
        except (ValueError, TypeError) as ve:
            self.ADapi.log(f"{self.charger} Could not get charger_power: {pwr} Error: {ve}", level = 'DEBUG')
            pwr = 0
        return pwr

    def getChargingPowerW(self) -> float:
        """ Watt the charger is assumed to draw right now, as used by the core when it stops chargers
            for the hourly cap: ampere * voltPhase. Chargers with a live power sensor override this. """

        return self.charger_data.ampereCharging * self.charger_data.voltPhase

    def setVolts(self) -> None:
        """ Learn volts from charger sensors. Default: keep the configured/persisted value. """
        pass

    def setPhases(self) -> None:
        """ Learn phases from charger sensors. Default: keep the configured/persisted value. """
        pass

    def getmaxChargingAmps(self) -> int:
        """ Returns the maximum ampere the car/charger can get/deliver """

        if self.charger_data.maxChargerAmpere == 0:
            return 32
        
        return self.charger_data.maxChargerAmpere

    def updateAmpereCharging(self, entity, attribute, old, new, kwargs) -> None:
        """ Updates the charging ampere value in self.ampereCharging from charging_amps sensor """

        try:
            newAmp = math.floor(float(new))
        except (ValueError, TypeError) as ve:
            self.ADapi.log(
                f"{self.charger} Not able to get ampere charging. New is {new}. Error {ve}",
                level = 'DEBUG'
            )
        else:
            self.charger_data.ampereCharging = newAmp

    def update_ampere_charging_from_sensor(self) -> int:
        newAmp:int = 0
        try:
            newAmp = math.floor(float(self.ADapi.get_state(self.charger_data.charging_amps,
                                namespace = self.namespace)))
        except (ValueError, TypeError) as ve:
            self.ADapi.log(
                f"{self.charger} Not able to get ampere charging. New is {newAmp}. Error {ve}",
                level = 'DEBUG'
            )
        else:
            self.charger_data.ampereCharging = newAmp
        return newAmp

    def changeChargingAmps(self, charging_amp_change:int = 0) -> None:
        """ Function to change ampere charging +/- """

        if charging_amp_change != 0:
            new_charging_amp = self.charger_data.ampereCharging + charging_amp_change
            self.setChargingAmps(charging_amp_set = new_charging_amp)

    def setChargingAmps(self, charging_amp_set:int = 16) -> int:
        """ Function to set ampere charging to received value. Returns actual restricted within min/max ampere """

        max_available_amps = self.getmaxChargingAmps()
        if charging_amp_set < self.charger_data.min_ampere:
            charging_amp_set = self.charger_data.min_ampere
        elif charging_amp_set > max_available_amps:
            charging_amp_set = max_available_amps
            onboard_charger = getattr(self.connected_vehicle, "onboard_charger", None)
            if onboard_charger is not None:
                connected_charger = getattr(self.connected_vehicle, "connected_charger", None)
                if connected_charger is not onboard_charger:
                    onboard_charger.setChargingAmps(charging_amp_set = onboard_charger.getmaxChargingAmps())

        if not self._car_is_away():
            self._apply_charging_amps(charging_amp_set)
        return charging_amp_set

    def _apply_charging_amps(self, amps:int) -> None:
        """ Sends the ampere to the charger. Child classes override this to use their own API. """

        self.charger_data.ampereCharging = amps
        self.ADapi.call_service('number/set_value',
            value = self.charger_data.ampereCharging,
            entity_id = self.charger_data.charging_amps,
            namespace = self.namespace
        )

    def Charger_ChargeCableConnected(self, entity, attribute, old, new, kwargs) -> None:
        """ Function that reacts to charger_sensor connected or disconnected. """

        cancel_listen_handler(ADapi = self.ADapi, handler = self.noPowerDetected_handler, name = self.charger)
        self.noPowerDetected_handler = None

        if self.connected_vehicle is None:
            if not self.findCarConnectedToCharger():
                return

        if (
            self.connected_vehicle.isConnected()
            and new == 'on'
            and self.kWhRemaining() > 0
        ):
            if self.getChargingState() != 'NoPower':
                # Listen for changes made from other connected chargers
                if self.charger_data.charger_sensor is not None:
                    self.noPowerDetected_handler = self.ADapi.listen_state(self.noPowerDetected, self.charger_data.charger_sensor,
                        namespace = self.namespace,
                        attribute = 'charging_state',
                        new = 'NoPower'
                    )

                self.connected_vehicle.findNewChargeTime()

            elif self.getChargingState() == 'NoPower':
                self.setChargingAmps(charging_amp_set = self.getmaxChargingAmps())

    def noPowerDetected(self, entity, attribute, old, new, kwargs) -> None:
        """ The car reports 'NoPower' with the charge cable connected. The link to the car's own charger
            is KEPT: a Tesla can report NoPower for one poll while it stands stopped on its own connector,
            and unlinking then left it unmanaged until it reported again. A car that really was moved to a
            smart charger is taken over by that charger: an own-charger link with 'NoPower' stays a
            candidate there (_link_candidates, _link_contenders) and Registry.set_link moves it. """

        self.ADapi.log(f"{self.charger}: NoPower sample (was {old}), car {getattr(self.connected_vehicle, 'carName', None)} linked to {getattr(getattr(self.connected_vehicle, 'connected_charger', None), 'charger', None)}. Link kept. Smart chargers (name, raw status, linked car): {[(c.charger, c._raw_status(), getattr(c.connected_vehicle, 'carName', None)) for c in self.manager.all_chargers() if hasattr(c, '_raw_status')]}") ###

    def ChargingStarted(self, entity, attribute, old, new, kwargs) -> None:
        """ Charger started charging. Check if controlling car and if chargetime has been set up """

        if self.doNotStartMe:
            self.stopCharging(force_stop = True)
            return

        if self.connected_vehicle is None:
            if not self.findCarConnectedToCharger():
                return

        if self.connected_vehicle.pct_start_charge == 100:
            self._register_battery_soc_for_calculation()

        if self.connected_vehicle.isConnected():
            if not self.connected_vehicle.charging_scheduled_with_updated_data():
                self.kWhRemaining()
                self.connected_vehicle.findNewChargeTime()

            elif not self.charging_scheduler.isChargingTime(vehicle_id = self.connected_vehicle.vehicle_id):
                self.stopCharging()

            else:
                self.setVolts()
                self.setPhases()
                self.setVoltPhase(
                    volts = self.charger_data.volts,
                    phases = self.charger_data.phases
                )

    def ChargingStopped(self, entity, attribute, old, new, kwargs) -> None:
        """ Charger stopped. """

        connected_charger = getattr(self.connected_vehicle, "connected_charger", None)
        if connected_charger is self:
            self.setChargingAmps(charging_amp_set = self.charger_data.min_ampere) # Set to minimum amp for preheat.

    # Child classes that must send the stop command even when the charger does not report
    # 'Charging' or 'Starting' (Tesla, Easee, Audi) set this to True.
    SEND_STOP_WHEN_NOT_CHARGING:bool = False
    # Own states in which a fire alarm stops this charger. Easee adds 'ready_to_charge'.
    FIRE_STOP_STATES:tuple = ('Charging', 'Starting')

    def _car_is_home(self) -> bool:
        """ The commands of a car's own charger (Tesla, Audi, generic) go to the car itself. A car that
            is not home may be fast charging somewhere else and never gets a stop. Easee overrides this. """

        return self._cars[0].getLocation() == 'home'

    def _car_is_away(self) -> bool:
        """ Same reason as _car_is_home, for start, ampere and the repeats of a stop. An unavailable
            location does not count as away here, so the start loop is not filtered on it. """

        return self._cars[0].isAway()

    def stop_on_fire(self) -> None:
        """ Fire alarm: nothing may start from now on, and the charger is stopped when its OWN state
            says it is charging. The linked car does not decide: there may be none, and its cloud
            data can be many minutes late. """

        self.doNotStartMe = True
        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
            self.checkCharging_handler = None
        if self.getChargingState() not in self.FIRE_STOP_STATES:
            return
        if not self._car_is_home():
            self.ADapi.log(f"{self.charger} reports charging during a fire alarm, but the car is not home. No stop sent.", level = 'WARNING')
            return
        self.stopCharging(force_stop = True)

    def _stop_is_blocked(self, force_stop:bool) -> bool:
        """ True when a stop must not be sent. During a fire force_stop only leaves the rule that a car
            that is not home gets no command: the charger's own state decides, not the car's. """

        if not self._car_is_home():
            return True
        if force_stop and self.doNotStartMe:
            return False
        if self.connected_vehicle is not None:
            return not self.connected_vehicle.isConnected() or (self.connected_vehicle.dontStopMeNow() and not force_stop)
        return False

    def startCharging(self) -> None:
        """ Starts charger. Does the bookkeeping and sends the command with _send_start_command.
            The command is repeated by _check_that_charging_started until charging is reported.
            Child classes override _send_start_command, not this method. """

        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
            self.checkCharging_handler = None
        if self.doNotStartMe or self._car_is_away():
            return
        self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_started, 60)

        self.charging_scheduler.markAsCharging(self.connected_vehicle.vehicle_id)
        self._note_start_sent()
        self._send_start_command()

    def stopCharging(self, force_stop:bool = False) -> None:
        """ Stops charger. Does the bookkeeping and sends the command with _send_stop_command.
            Child classes override _send_stop_command, not this method. """

        if self._stop_is_blocked(force_stop = force_stop):
            return

        cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger)
        is_charging = self.getChargingState() in ('Charging', 'Starting')
        if is_charging:
            self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_stopped, 60)
        if is_charging or self.SEND_STOP_WHEN_NOT_CHARGING:
            self._send_stop_command()

    def _note_start_sent(self, car = None) -> None:
        """ Tells the car a start command goes out (charge error watch, Car.note_start_sent). """

        car = car if car is not None else self.connected_vehicle
        if car is not None:
            car.note_start_sent()

    def _send_start_command(self) -> None:
        """ Sends the command that starts charging. Override in child classes. """

        self.ADapi.call_service('switch/turn_on',
            entity_id = self.charger_data.charger_switch,
            namespace = self.namespace,
        )

    def _send_stop_command(self) -> None:
        """ Sends the command that stops charging. Override in child classes. """

        self.ADapi.call_service('switch/turn_off',
            entity_id = self.charger_data.charger_switch,
            namespace = self.namespace,
        )

    def _check_that_charging_started(self, kwargs) -> None:
        """ Repeats the start command every 60 seconds until charging is reported.
            The repeat also wakes up cars that sleep and update slowly. """

        if self.doNotStartMe or self._car_is_away():
            return
        cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger)
        state = self.getChargingState()
        # Deliberately no UNAVAIL filter here: the repeated command is also what wakes a sleeping car
        # whose integration reports 'unavailable'/'unknown'.
        if not state in ('Charging', 'Complete', 'Disconnected'):
            self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_started, 60)
            self._note_start_sent()
            self._send_start_command()

    def _check_that_charging_stopped(self, kwargs) -> None:
        """ Repeats the stop command every 60 seconds while the charger reports 'Charging'.
            During a fire it does so with or without a linked car, also for a car that must not be
            stopped otherwise. """

        if self.connected_vehicle is not None or self.doNotStartMe:
            cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger)
            if self._car_is_away():
                return
            if not self.doNotStartMe and self.connected_vehicle.dontStopMeNow():
                return
            if self.getChargingState() == 'Charging':
                self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_stopped, 60)
                self._send_stop_command()

    def _updateMaxkWhCharged(self, session: float) -> None:
        if getattr(self.connected_vehicle, 'is_guest', False):
            # A guest session says nothing about the car that normally charges here.
            return
        if self.connected_vehicle.car_data.max_kWh_charged < session:
            self.connected_vehicle.car_data.max_kWh_charged = session

    def _register_battery_soc_for_calculation(self) -> None:
        if (
            self.charger_data.session_energy is not None
            and self.connected_vehicle.car_data.battery_sensor is not None
        ):
            try:
                session = float(self.ADapi.get_state(self.charger_data.session_energy, namespace = self.namespace))
                soc = float(self.ADapi.get_state(self.connected_vehicle.car_data.battery_sensor, namespace = self.namespace))
            except (ValueError, TypeError):
                return
            if session < 4 or self.connected_vehicle.pct_start_charge == 100:
                self.connected_vehicle.pct_start_charge = soc
                self.session_start_charge = session

    def _calculateBatterySize(self, session: float) -> None:
        battery_sensor = getattr(self.connected_vehicle.car_data, 'battery_sensor', None)
        battery_reg_counter = getattr(self.connected_vehicle.car_data, 'battery_reg_counter', 0)

        if battery_sensor is not None:
            try:
                soc_now = float(self.ADapi.get_state(battery_sensor, namespace = self.namespace))
            except (ValueError, TypeError):
                return
            # Percent minus percent, and kWh minus kWh (the kWh already in the session when the
            # start SOC was registered). Mixing the two units gave a battery size that was off by
            # session_start_charge percentage points.
            pctCharged = soc_now - self.connected_vehicle.pct_start_charge
            session_kWh = session - self.session_start_charge

            if pctCharged > 35:
                self._updateBatterySize(session_kWh, pctCharged, battery_reg_counter)
            elif pctCharged > 10 and self.connected_vehicle.car_data.battery_size == 100 and battery_reg_counter == 0:
                self.connected_vehicle.car_data.battery_size = (session_kWh / pctCharged)*100

    def _updateBatterySize(self, session: float, pctCharged: float, battery_reg_counter: int) -> None:
        if battery_reg_counter == 0:
            avg = round((session / pctCharged) * 100, 2)
        else:
            avg = round(
                ((self.connected_vehicle.car_data.battery_size * battery_reg_counter) + (session / pctCharged) * 100)
                / (battery_reg_counter + 1),
                2
            )

        self.connected_vehicle.car_data.battery_reg_counter += 1

        if self.connected_vehicle.car_data.battery_reg_counter > 100:
            self.connected_vehicle.car_data.battery_reg_counter = 10

        self.connected_vehicle.car_data.battery_size = avg

    def _CleanUpWhenChargingStopped(self) -> None:
        if self.connected_vehicle is not None:
            connected_charger = getattr(self.connected_vehicle, "connected_charger", None)
            if connected_charger is self:
                state = self.getChargingState()
                if state == 'Complete' and self.connected_vehicle.reports_unfinished_charge():
                    # The charger is done, but the car's own data still says Charging / Stopped / NoPower.
                    # A Tesla reports up to ~11 min late, and removing it from the queue now makes the next
                    # re-plan (the hourly check) queue it again from the old battery value and notify again.
                    # The car decides: its Complete finishes the session (Car.car_charging_state_changed).
                    # A car with no state of its own reads the charger, so it is never held back here.
                    self.connected_vehicle._completion_deferred = True
                elif state in ('Complete', 'Disconnected'):
                    self.connected_vehicle._handleChargeCompletion()
                    if self.charger_data.session_energy and self.connected_vehicle.pct_start_charge < 90:
                        session = to_float_or_none(self.ADapi.get_state(self.charger_data.session_energy, namespace=self.namespace))
                        if session is not None:
                            self._updateMaxkWhCharged(session)
                            self._calculateBatterySize(session)

                    self.connected_vehicle.pct_start_charge = 100
                    self.session_start_charge = 0
        self.charger_data.ampereCharging = 0
        cancel_listen_handler(ADapi = self.ADapi, handler = self.reason_for_no_current_handler, name = "reason for no current")
        self.reason_for_no_current_handler = None

    def setVoltPhase(self, volts, phases) -> None:
        """ Helper for calculations on chargespeed.
            VoltPhase is a make up name and simplification to calculate chargetime based on remaining kwh to charge
            230v 1 phase,
            266v is 3 phase on 230v without neutral (supported by tesla among others)
            687v is 3 phase on 400v with neutral """

        if (
            phases > 1
            and self.charger_data.volts > 200
            and self.charger_data.volts < 250
        ):
            self.charger_data.voltPhase = 266

        elif (
            phases == 3
            and self.charger_data.volts > 300
        ):
            self.charger_data.voltPhase = 687

        elif (
            phases == 1
            and self.charger_data.volts > 200
            and self.charger_data.volts < 250
        ):
            self.charger_data.voltPhase = volts

    def idle_currentListen(self, entity, attribute, old, new, kwargs) -> None:
        if new == 'on':
            self.idle_current = True
        elif new == 'off':
            self.idle_current = False

    def notify_charge_now_or_kWhRemain(self, carName, ask_kWh:bool = True, action_suffix:str = '', message:str = "Guest Car connected. Select options."):
        """ Sends notification to ask to charge car Now or input kWh remaining.
            Guest: the defaults. A car linked to the Easee on its plug: action_suffix '|<vehicle_id>' so a reply
            reaches that car only, and ask_kWh False when its own sensors give the kWh. """

        if self.notify_app is None:
            return
        actions = [{ 'action' : 'chargeNow'+str(self.charger)+action_suffix, 'title' : f'Charge {carName} Now' }]
        if ask_kWh:
            actions.append({ 'action' : 'kWhremaining'+str(self.charger)+action_suffix,
                             'title' : 'Input expected kWh to charge',
                             "behavior": "textInput"
                             })
        data = {
            'tag' : carName,
            'actions' : actions
            }
        self.notify_app.send_notification(
                    message = message,
                    message_title = f"{self.charger}",
                    message_recipient = self.recipients,
                    also_if_not_home = True,
                    data = data
                )

    def _listen_for_car_max_ampere(self) -> None:
        """ Learns the max ampere a car without an onboard charger accepts. Easee overrides this. """
        pass

    def car_unlinked(self, pause_sent:bool = False) -> None:
        """ A car's link to this charger has ended. Easee overrides this: it can charge with no car linked. """
        pass

    def cable_in_for_linked_car(self) -> Optional[bool]:
        """ The charger's own reading of the cable for the car linked to it: True = cable in with a
            session running or waiting, False = cable out, None = no reading of its own (the car's
            sensors decide). Easee overrides this. """
        return None

    def check_unlinked(self) -> None:
        """ Runs every minute from the core. Easee and Tesla_charger override this. """
        pass

class Tesla_charger(Charger):
    """ Tesla
        Child class of Charger. Uses Tesla custom integration. https://github.com/alandtse/tesla """

    def __init__(self, api,
        Car,
        namespace:str,
        charger:str,
        charger_data,
        charging_scheduler,
        notify_app,
        recipients,
    ):

        charger_id = None
        if Car.car_data.online_sensor is not None:
            charger_id = api.ADapi.get_state(Car.car_data.online_sensor,
                namespace = Car.namespace,
                attribute = 'id'
            )
        if charger_id is None:
            # Same fallback as Tesla_car.vehicle_id so car and onboard charger stay paired and two
            # Teslas never collide on None in the Registry.
            api.ADapi.log(
                f"{charger}: no 'id' attribute on {Car.car_data.online_sensor}. Using '{charger}' as charger id.",
                level = 'ERROR'
            )
            charger_id = charger

        self._cars:list = [Car]

        super().__init__(
            api = api,
            namespace = namespace,
            charger = charger,
            charger_id = charger_id,
            charger_data = charger_data,
            charging_scheduler = charging_scheduler,
            notify_app = notify_app,
            recipients = recipients,
        )

        self.noPowerDetected_handler = None

        Registry.set_onboard_link(Car, self)

        if self.charger_data.charger_switch is not None:
            self.ADapi.listen_state(self.ChargingStarted, self.charger_data.charger_switch,
                namespace = self.namespace,
                new = 'on',
                duration = 10
            )
            self.ADapi.listen_state(self.ChargingStopped, self.charger_data.charger_switch,
                namespace = self.namespace,
                new = 'off'
            )
        if self.charger_data.charger_sensor is not None:
            self.ADapi.listen_state(self.Charger_ChargeCableConnected, self.charger_data.charger_sensor,
                namespace = self.namespace
            )

        if self.charger_data.charging_amps is not None:
            self.ADapi.listen_state(self.MaxAmpereChanged, self.charger_data.charging_amps,
                namespace = self.namespace,
                attribute = 'max',
                duration = 30
            )
        """ End initialization Tesla Charger Class """

    def getChargingState(self) -> str:
        """ Returns the charging state of the charger.
            Valid returns: 'Complete' / 'None' / 'Stopped' / 'Charging' / 'Disconnected' / 'Starting' / 'NoPower'. """

        try:
            state = self.ADapi.get_state(self.charger_data.charger_sensor,
                namespace = self.namespace,
                attribute = 'charging_state'
            )
            if state == 'Starting':
                state = 'Charging'
        except (ValueError, TypeError) as ve:
            return None
        except Exception as e:
            self.ADapi.log(
                f"{self.charger} Could not get attribute = 'charging_state' from: "
                f"{self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace)} "
                f"Exception: {e}",
                level = 'WARNING'
            )
            return None
        # Set as connected charger if restarted after cable connected.
        # _cars[0] is the car itself: never None, unlike connected_vehicle after an unlink. A car on an
        # external charger stays there; the grace logic in Tesla_car decides when that link ends.
        car = self._cars[0]
        if (
            state == 'Stopped' and
            car.connected_charger is None
        ):
            self.ADapi.log(f"{self.charger}: linking {car.carName} on Stopped, car link {car.connected_charger}, charger link {getattr(self.connected_vehicle, 'carName', None)}, state {state}") ###
            Registry.set_link(car, self)

        return state

    def check_unlinked(self) -> None:
        """ Runs every minute from the core.
            Relink net: the car of this charger is linked back to it when it has no link at all, polling
            is on, it is home with the cable in, and its own sensor reports 'Stopped', 'Charging' or
            'Complete'. Cached state only: no command is sent and the car is not woken. 'NoPower', a
            missing state and 'Disconnected' never link, and a car linked to another charger is left there.
            Then the car checks whether it is due to charge without a charging state (Tesla_car.refresh_when_due),
            and whether it is linked to a paused external charger without being on it (check_paused_mismatch). """

        car = self._cars[0]
        if (
            car.connected_charger is None
            and car._polling_of_data()
            and car.isConnected()
            and car.getCarChargerState() in ('Stopped', 'Charging', 'Complete')
        ):
            Registry.set_link(car, self)
        car.refresh_when_due()
        car.check_paused_mismatch()

    def _apply_charging_amps(self, amps:int) -> None:
        self.charger_data.ampereCharging = amps
        self.ADapi.call_service('tesla_custom/api',
            namespace = self.namespace,
            command = 'CHARGING_AMPS',
            parameters = {'path_vars': {'vehicle_id': self.charger_id}, 'charging_amps': self.charger_data.ampereCharging}
        )

    def MaxAmpereChanged(self, entity, attribute, old, new, kwargs) -> None:
        """ Detects if smart charger (Easee) increases ampere available to charge and updates internal charger to follow. """

        if new is None or new in UNAVAIL:
            return
        try:
            new_max = int(math.ceil(float(new)))
            chargingAmpere = math.ceil(float(self.ADapi.get_state(self.charger_data.charging_amps,
                namespace = self.namespace))
            )
        except (ValueError, TypeError):
            return

        # maxChargerAmpere is an int: storing the raw attribute string made the next
        # 'int > str' comparison in setChargingAmps raise TypeError.
        # Stored before the ampere is set, so the car follows the new max and not the old one.
        if new_max > self.charger_data.maxChargerAmpere:
            self.charger_data.maxChargerAmpere = new_max

        connected_charger = self._cars[0].connected_charger
        if float(new) > chargingAmpere:
            if (
                connected_charger is not self and
                connected_charger is not None
            ):
                self.setChargingAmps(charging_amp_set = self.getmaxChargingAmps())

    SEND_STOP_WHEN_NOT_CHARGING = True

    def _send_start_command(self) -> None:
        self.ADapi.create_task(self.start_Tesla_charging())

    async def start_Tesla_charging(self):
        if self.connected_vehicle is not None:
            try:
                await self.ADapi.call_service('tesla_custom/api',
                    namespace = self.namespace,
                    command = 'START_CHARGE',
                    parameters = { 'path_vars': {'vehicle_id': self.charger_id}, 'wake_if_asleep': True}
                )
                await self.connected_vehicle._force_API_update()
            except Exception as e:
                self.ADapi.log(f"{self.charger} Could not Start Charging. Exception: {e}", level = 'WARNING')

    def _send_stop_command(self) -> None:
        self.ADapi.create_task(self.stop_Tesla_charging())

    async def stop_Tesla_charging(self):
        try:
            await self.ADapi.call_service('tesla_custom/api',
                namespace = self.namespace,
                command = 'STOP_CHARGE',
                parameters = { 'path_vars': {'vehicle_id': self.charger_id}, 'wake_if_asleep': True}
            )
            if self.connected_vehicle is not None:
                await self.connected_vehicle._force_API_update()
        except Exception as e:
            self.ADapi.log(f"{self.charger} Could not Stop Charging: {e}", level = 'WARNING')

    def _check_that_charging_started(self, kwargs) -> None:
        """ 'NoPower' 60 s after a start command while the car is linked to this, its own, charger: the
            car gets no power, so repeating the command can not start it. The 60 s start loop ENDS here
            (no new timer, no more start commands) and the link is KEPT (see noPowerDetected). The queue
            check starts the car again when it reports 'Stopped'. Every other state: the normal loop. """

        connected_charger = getattr(self.connected_vehicle, "connected_charger", None)
        if (
            self.getChargingState() == 'NoPower'
            and connected_charger is self
        ):
            if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
                self.checkCharging_handler = None
            self.ADapi.log(f"{self.charger}: NoPower 60 s after start command. Start loop stopped, {getattr(self.connected_vehicle, 'carName', None)} stays linked to {self.charger}") ###
            return
        super()._check_that_charging_started(kwargs)

    def setVolts(self):
        if self.connected_vehicle.isConnected():
            try:
                volt = math.ceil(float(self.ADapi.get_state(self.charger_data.charger_power,
                namespace = self.namespace,
                attribute = 'charger_volts'))
            )
            except (ValueError, TypeError):
                pass
            else:
                if volt > 0:
                    self.charger_data.volts = volt

    def setPhases(self):
        if self.connected_vehicle.isConnected():
            try:
                phase = int(self.ADapi.get_state(self.charger_data.charger_power,
                namespace = self.namespace,
                attribute = 'charger_phases')
            )
            except (ValueError, TypeError):
                pass
            else:
                if phase > 0:
                    self.charger_data.phases = phase


class Easee(Charger):
    """ Easee
        Child class of Charger. Uses Easee EV charger component for Home Assistant. https://github.com/nordicopen/easee_hass """

    def __init__(self, api,
        cars: Iterable[Car],
        namespace:str,
        charger:str,
        charger_data,
        charging_scheduler,
        notify_app,
        recipients,
        guest_remove_after_minutes:int = DEFAULT_GUEST_REMOVE_AFTER_MINUTES,
        link_max_rounds:int = DEFAULT_LINK_MAX_ROUNDS,
        guest_resume_minutes:int = DEFAULT_GUEST_RESUME_MINUTES,
    ):

        charger_id = None
        if charger_data.charger_sensor is not None:
            charger_id = api.ADapi.get_state(charger_data.charger_sensor,
                namespace = namespace,
                attribute = 'id'
            )
        if charger_id is None:
            api.ADapi.log(
                f"{charger}: no 'id' attribute on {charger_data.charger_sensor}. Using '{charger}' as charger id. "
                "Easee commands will fail until the app is reloaded with the integration running.",
                level = 'ERROR'
            )
            charger_id = charger

        self._cars:list = cars
        # Status values already warned about (getChargingState).
        self._warned_statuses:set = set()
        # Seconds the Easee must report 'disconnected' before _check_if_still_disconnected acts
        # (guest session ended, or a Tesla relinked to its onboard charger). Config only, not persisted.
        self._disconnected_check_seconds:int = max(1, int(guest_remove_after_minutes)) * 60
        # Minutes after `completed` in which a guest that charges again is planned again (0 = never).
        self.guest_resume_minutes:int = max(0, int(guest_resume_minutes))

        super().__init__(
            api = api,
            namespace = namespace,
            charger = charger,
            charger_id = charger_id,
            charger_data = charger_data,
            charging_scheduler = charging_scheduler,
            notify_app = notify_app,
            recipients = recipients,
        )
        self.link_max_rounds = max(0, int(link_max_rounds))

        self._set_min_ampere_from_phases()

        self._check_if_still_disconnected_handler = None

        # C7: resume commands sent by _check_that_charging_started while the Easee stays in
        # 'ready_to_charge' (plugged, car not drawing). Reset on any status change.
        self._ready_resend_count:int = 0
        # C9: consecutive zero/unavailable `_current` samples while the Easee reports 'charging',
        # one minute apart. Reset on any non-zero sample. Handle for the one-minute re-sample timer.
        self._zero_current_samples:int = 0
        self._zero_current_handler = None
        # Pause commands sent in this episode of charging with no linked car, and the handle of the check after them.
        self._unlinked_pauses:int = 0
        self._unlinked_pause_handler = None
        # Car linked on its plug that the link notification was sent for (_car_linked), and the ids of the cars
        # linked here since the app started (the first link after a restart may be the session from before it).
        self._notified_car:Optional[Car] = None
        self._plug_linked_since_start:set = set()

        if self.charger_data.charger_sensor is not None:
            self.ADapi.listen_state(self.statusChange, self.charger_data.charger_sensor, namespace = namespace)

        """ End initialization Easee Charger Class """

    FIRE_STOP_STATES = ('Charging', 'Starting', 'ready_to_charge')

    def _car_is_home(self) -> bool:
        """ The Easee is a charger at home: its commands never reach a car somewhere else. """

        return True

    def _car_is_away(self) -> bool:
        return False

    def _link_evidence_ok(self, car_state) -> bool:
        """ The Easee links a car only on the evidence that was reachable before an unlinked car
            could report its own state: the car says 'NoPower' (cable in, EVSE gives nothing) and
            the Easee is 'awaiting_start', the only status that needs fresh data before a link.
            'Charging' / 'Stopped' / 'Complete' from a Tesla are not evidence for the Easee: two
            Teslas on cloud data up to 11 min late could otherwise be linked to the wrong charger.
            A car under `cars:`, which reports no state of its own, has its own rule: _plug_link_evidence_ok. """

        return (
            car_state == 'NoPower'
            and self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace) == 'awaiting_start'
        )

    @staticmethod
    def _is_generic_car(car) -> bool:
        """ A car under `cars:` (its own charger is an Onboard_charger), not a guest. Teslas and Audis
            are not: they have their own charger classes. """

        return not getattr(car, 'is_guest', False) and isinstance(car.onboard_charger, Onboard_charger)

    @classmethod
    def _links_on_plug(cls, car) -> bool:
        """ A car whose plug sensor (`charger_sensor`) has no 'charging_state' attribute: a car under `cars:`,
            or an Audi (`audi:`, its plug is the audiconnect binary_sensor "Plug state"; its charging state is
            a separate text sensor that only reads 'NoPower' for strings the app knows, see
            normalise_audi_charging_state). Not a Tesla, not a guest. """

        if cls._is_generic_car(car):
            return True
        return not getattr(car, 'is_guest', False) and isinstance(car.onboard_charger, Audi_charger)

    def _plug_link_evidence_ok(self, car) -> bool:
        """ A car under `cars:` has no 'charging_state' of its own, so it never reports 'NoPower' and
            could never be linked; an Audi reports 'NoPower' only for the charging_state strings in the
            table. Their evidence is: the Easee is 'awaiting_start' (cable in, no power
            given), the car is home with its plug sensor (`charger_sensor`) reading 'on', it is not
            charging on its own charger, and it is not linked to another external charger. As for
            'NoPower', the data must be newer than the cable event (_find_car_with_fresh_data), and
            the car is linked only when it is the one car that matches (_find_and_link). """

        if not self._links_on_plug(car):
            return False
        if car.connected_charger not in (None, car.onboard_charger):
            return False
        if self._raw_status() != 'awaiting_start':
            return False
        if car.getLocation() != 'home' or car.plug_state_without_own_state() is not True:
            return False
        return car.onboard_charger.getChargingState() != 'Charging'

    def _car_state_for_disconnect_check(self, car) -> Optional[str]:
        """ The car's own state for _check_if_still_disconnected. A car under `cars:` or an Audi linked here
            reads the Easee's state, so its plug sensor stands in: 'on' is 'Stopped' (plugged in on its own
            charger), 'off' is 'Disconnected'. Other cars, and such a car without a readable plug
            sensor, give getCarChargerState as before. """

        if self._links_on_plug(car):
            plugged = car.plug_state_without_own_state()
            if plugged is not None:
                return 'Stopped' if plugged else 'Disconnected'
        return car.getCarChargerState()

    # ---- link notification for a car linked on its plug ---------------------------------- #
    # Notification actions for such a car are 'chargeNow<charger>|<vehicle_id>' and
    # 'kWhremaining<charger>|<vehicle_id>'; the guest keeps 'chargeNow<charger>' / 'kWhremaining<charger>'.
    REPLY_SEPARATOR = '|'

    def _car_linked(self, car:Car) -> None:
        """ A car under `cars:` or an Audi (_links_on_plug) has just been linked: the owner gets the guest
            notification for it, "Charge now" and, when the car's sensors do not give the kWh
            (Car.need_from_sensors), the kWh input. Once per link. The first link of a car since the app
            started, with an entry of that car left in the charge queue, is the session from before a
            restart: the kWh is taken from that entry and the owner is not asked again (as
            GuestManager.recreate_at_startup). Teslas and guests get nothing here. """

        if not self._links_on_plug(car):
            return
        self.ADapi.log(f"{self.charger}: {car.carName} linked. {self._plug_states_text(car)}", level = 'INFO') ###
        first_since_start = car.vehicle_id not in self._plug_linked_since_start
        self._plug_linked_since_start.add(car.vehicle_id)
        self._notified_car = car
        car.clear_session_kWh()
        restored = self._queued_kWh(car) if first_since_start else None
        if restored is not None:
            self._restore_session_kWh(car, restored)
            return
        self.notify_charge_now_or_kWhRemain(
            car.carName,
            ask_kWh = not car.need_from_sensors(),
            action_suffix = self.REPLY_SEPARATOR + str(car.vehicle_id),
            message = f"{car.carName} connected. Select options.",
        )

    def restore_link_at_startup(self) -> None:
        """ Called by the core once the persisted links are restored (Registry.set_link, no notification).
            A car under `cars:` or an Audi that is still linked here keeps its session: replies to the
            notification sent before the restart still reach it, and the kWh comes from its queue entry. """

        car = self.connected_vehicle
        if car is None or not self._links_on_plug(car):
            return
        self._plug_linked_since_start.add(car.vehicle_id)
        self._notified_car = car
        restored = self._queued_kWh(car)
        if restored is not None:
            self._restore_session_kWh(car, restored)

    def _queued_kWh(self, car:Car) -> Optional[float]:
        for item in self.charging_scheduler.chargingQueue:
            if item.vehicle_id == car.vehicle_id and item.kWhRemaining is not None and item.kWhRemaining > 0:
                return float(item.kWhRemaining)
        return None

    def _restore_session_kWh(self, car:Car, kWh:float) -> None:
        if not car.need_from_sensors():
            car.set_session_kWh(kWh, self)
        self.ADapi.log(f"{self.charger}: {car.carName} linked at startup with {kWh} kWh in the charge queue. Not asking again.", level = 'INFO') ###

    def _plug_states_text(self, car:Car) -> str:
        """ The raw readings behind a plug link, so a plug sensor that always reads 'on' shows in the log. """

        plug_sensor = car.car_data.charger_sensor
        plug = self.ADapi.get_state(plug_sensor, namespace = car.namespace) if plug_sensor else None
        if isinstance(car.onboard_charger, Audi_charger):
            state_sensor = car.onboard_charger.charger_data.charger_sensor
            raw_state = car.onboard_charger._raw_charging_state()
        else:
            state_sensor = plug_sensor
            raw_state = self.ADapi.get_state(plug_sensor, namespace = car.namespace, attribute = 'charging_state') if plug_sensor else None
        return (
            f"Plug sensor {plug_sensor}: '{plug}', charging_state ({state_sensor}): '{raw_state}', "
            f"{self.charger} status: '{self._raw_status()}'."
        )

    def reply_for_linked_car(self, kind:str, vehicle_id:str, reply_text = None) -> bool:
        """ 'chargeNow<charger>|<vehicle_id>' / 'kWhremaining<charger>|<vehicle_id>' notification actions.
            They act on that car only while it is linked here and is the car the notification was sent for;
            otherwise the reply is ignored with an INFO log. The kWh is a session value (Car.set_session_kWh). """

        car = self.connected_vehicle
        what = 'Charge now' if kind == 'chargeNow' else 'kWh remaining'
        if car is None or car is not self._notified_car or str(car.vehicle_id) != vehicle_id:
            self.ADapi.log(f"{what} received for {vehicle_id} on {self.charger}, but that car is not linked to {self.charger}. Ignored.", level = 'INFO')
            return False

        if kind == 'chargeNow':
            if car.request_charge_now():
                self.startCharging()
            return True

        if car.need_from_sensors():
            self.ADapi.log(f"{what} received for {car.carName}, but its own sensors give the kWh to charge. Ignored.", level = 'INFO')
            return False
        try:
            kWh = float(str(reply_text).replace(',', '.'))
        except (ValueError, TypeError):
            kWh = None
        if kWh is None or not math.isfinite(kWh) or kWh <= 0:
            self.ADapi.log(
                f"User input {reply_text} on setting kWh remaining for {car.carName}. Not valid number. "
                f"Using {car.car_data.kWh_remain_to_charge} to calculate charge time",
                level = 'INFO'
            )
            return True
        car.set_session_kWh(kWh, self)
        car.findNewChargeTime()
        return True

    def _set_min_ampere_from_phases(self) -> None:
        """ Minimum ampere if locked to 3 phase, and back to the default when it no longer is. """

        if self.charger_data.phases == 3:
            self.charger_data.min_ampere = EASEE_MIN_AMPERE_3_PHASE
        elif self.charger_data.min_ampere == EASEE_MIN_AMPERE_3_PHASE:
            self.charger_data.min_ampere = EASEE_MIN_AMPERE_DEFAULT

    def _link_needs_fresh_data(self) -> bool:
        """ Two Teslas can both report 'NoPower' (one from old data while it sleeps), so a car is
            linked to the Easee in 'awaiting_start' only on data newer than the cable event. """

        return self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace) == 'awaiting_start'

    def compareChargingState(self, car_status:str) -> bool:
        """ Returns True if car and charger match charging state. """

        charger_status = self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace)
        if charger_status == 'charging':
            return car_status == 'Charging'
        elif charger_status == 'completed':
            return car_status == 'Complete'
        elif charger_status == 'awaiting_start':
            return car_status == 'NoPower'
        elif charger_status == 'ready_to_charge':
            # The Easee offers power and the car does not draw yet: stopped in the car app, or a car
            # that reports late. Not a reason to unlink. Linking still needs 'awaiting_start' (_link_evidence_ok,
            # _plug_link_evidence_ok).
            return car_status in ('Stopped', 'NoPower')
        elif charger_status == 'disconnected':
            return car_status == 'Disconnected'

        return False

    def getChargingState(self) -> str:
        """ Returns the charging state of the charger.
            Easee state can be: 'awaiting_start' / 'charging' / 'completed' / 'disconnected' / from charger_status
            Valid returns: 'Complete' / 'None' / 'Stopped' / 'Charging' / 'Disconnected' / 'Starting' / 'NoPower'. """

        status = self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace)
        if status == 'charging':
            return 'Charging'
        elif status == 'completed':
            return 'Complete'
        elif status == 'awaiting_start':
            return 'awaiting_start'
        elif status == 'disconnected':
            if self.connected_vehicle is not None:
                return 'awaiting_start'
            return 'Disconnected'
        elif not status == 'ready_to_charge' and status not in self._warned_statuses:
            self._warned_statuses.add(status)
            self.ADapi.log(f"Status: {status} for {self.charger} is not defined", level = 'WARNING')
        return status

    def statusChange(self, entity, attribute, old, new, kwargs) -> None:
        """ Listens to changes in state of the charger.
            Easee state can be: 'awaiting_start' / 'charging' / 'completed' / 'disconnected' / from charger_status """

        if new != 'ready_to_charge':
            # C7: the state changed (or charging started): the ready_to_charge resend counter starts over.
            self._ready_resend_count = 0

        if self.doNotStartMe and new in ('charging', 'ready_to_charge'):
            # Fire alarm: a command sent just before the alarm, or the Easee itself, started it.
            self.stopCharging(force_stop = True)
            return

        if old == 'disconnected':
            if self.guest_manager is not None and self.guest_manager.is_guest(self.connected_vehicle):
                # Guest switch was turned on before the cable: the guest is already linked, so
                # plan the charge time now from its default kWh.
                self.guest_manager.schedule_if_cable_connected()
                return
            if self.connected_vehicle is None:
                if self.findCarConnectedToCharger():
                    if self.connected_vehicle is not None:
                        self.kWhRemaining() # Update kWh remaining to charge
                        self.connected_vehicle.findNewChargeTime()
                        return
                self._ensure_not_charging_unlinked()
            return

        elif (
            new != 'disconnected'
            and old == 'completed'
        ):
            if self.connected_vehicle is not None:
                self.connected_vehicle._completion_deferred = False   # a new session: the held-back completion is void
                if self.guest_manager is not None and self.guest_manager.resume_after_complete():
                    pass   # a guest that said Finished (door opened) is planned again
                elif (
                    self.kWhRemaining() > 2
                    and not self.connected_vehicle.charging_scheduled_with_updated_data()
                ):
                    self.connected_vehicle.findNewChargeTime()

                if (
                    self.charging_scheduler.isChargingTime(vehicle_id = self.connected_vehicle.vehicle_id)
                    or self.charging_scheduler.isWaitingForPrices(vehicle_id = self.connected_vehicle.vehicle_id)
                    or self.idle_current # Preheating
                ):
                    return

            self.stopCharging()

        elif (
            new == 'charging'
            or new == 'ready_to_charge'
        ):
            if self.connected_vehicle is None:
                if not self.findCarConnectedToCharger():
                    if new == 'charging':
                        self._ensure_not_charging_unlinked()
                    else:
                        self.stopCharging()
                    return
            if self.connected_vehicle is not None:
                if not self.connected_vehicle.charging_scheduled_with_updated_data():
                    self.kWhRemaining()
                    self.connected_vehicle.findNewChargeTime()

                elif not self.charging_scheduler.isChargingTime(vehicle_id = self.connected_vehicle.vehicle_id):
                    self.stopCharging()

                else:
                    self.setVolts()
                    self.setPhases()
                    self.setVoltPhase(
                        volts = self.charger_data.volts,
                        phases = self.charger_data.phases
                    )

        elif new == 'completed':
            if self.guest_manager is not None:
                self.guest_manager.note_completed()
            if self.connected_vehicle is not None:
                self._CleanUpWhenChargingStopped()
                # A completed guest session is ended when the charger disconnects (_check_if_still_disconnected).
        elif new == 'disconnected':
            if self.guest_manager is not None:
                self.guest_manager.forget_completed()
            self._cancel_link_check(reset_rounds = True)
            if cancel_timer_handler(ADapi = self.ADapi, handler = self._check_if_still_disconnected_handler, name = self.charger):
                self._check_if_still_disconnected_handler = None
            self._check_if_still_disconnected_handler = self.ADapi.run_in(self._check_if_still_disconnected, self._disconnected_check_seconds)

        elif new == 'awaiting_start':
            if self.connected_vehicle is None:
                if not self.findCarConnectedToCharger():
                    self.stopCharging()
                    return

    def _check_if_still_disconnected(self, kwargs) -> None:
        """ Runs guest_remove_after_minutes after the Easee reported 'disconnected'. While a vehicle
            is linked the Easee reads 'awaiting_start' instead of 'Disconnected' (getChargingState),
            so this timer is what ends a guest session or relinks a Tesla to its onboard charger. """

        self._check_if_still_disconnected_handler = None
        guest = self._guest_car
        minutes = self._disconnected_check_seconds // 60
        if self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace) == 'disconnected':
            if self.connected_vehicle is not None:
                self._CleanUpWhenChargingStopped()
                if self.connected_vehicle is not guest:
                    car = self.connected_vehicle
                    self.ADapi.log(f"{self.charger}: disconnected {minutes} min, {car.carName} state {car.getCarChargerState()}, queued {car.vehicle_id in [item.vehicle_id for item in self.charging_scheduler.chargingQueue]}") ###
                    # Stopped / Charging: the car was moved to its own charger and keeps its plan.
                    if self._car_state_for_disconnect_check(car) not in ('Stopped', 'Charging'):
                        car._handleChargeCompletion()
                        self.charging_scheduler.removeFromCharging(car.vehicle_id)
                    Registry.relink_to_onboard(self)

            if guest is not None:
                self.guest_manager.end_guest(reason = f"{self.charger} disconnected for {minutes} minutes")
        elif self.connected_vehicle is not None: # Check if new car is connected.
            if self._car_state_for_disconnect_check(self.connected_vehicle) == 'Disconnected':
                self._CleanUpWhenChargingStopped()
                Registry.relink_to_onboard(self)
                self.findCarConnectedToCharger()
            if guest is not None:
                self.ADapi.log(f"{self.charger} was not disconnected {minutes} minutes later while charge guest is on") ###
                pass
        elif self.connected_vehicle is None: # New car connected.
            if guest is not None:
                self.guest_manager.end_guest(reason = f"{self.charger} has no linked vehicle {minutes} minutes after disconnect")
            self.findCarConnectedToCharger()


    def reasonChange(self, entity, attribute, old, new, kwargs) -> None:
        """ Listens to reasonChange in Easee charger.
            Easee reason can be:
            'no_current_request' / 'undefined' / 'waiting_in_queue' / 'limited_by_charger_max_limit' /
            'limited_by_local_adjustment' / 'limited_by_car' / 'car_not_charging' /  from reason_for_no_current """

        if (
            new == 'limited_by_car'
            and self.connected_vehicle is not None
            and self.connected_vehicle.onboard_charger is None
        ):
            try:
                chargingAmpere = math.ceil(float(self.ADapi.get_state(self.charger_data.charging_amps,
                    namespace = self.namespace))
                )
            except (ValueError, TypeError):
                return
            if (
                self.connected_vehicle.car_data.car_limit_max_ampere != chargingAmpere
                and chargingAmpere >= 6
            ):
                self.connected_vehicle.car_data.car_limit_max_ampere = chargingAmpere

    def setVolts(self):
        try:
            self.charger_data.volts = math.ceil(float(self.ADapi.get_state(self.charger_data.voltage,
                namespace = self.namespace))
            )
        except (ValueError, TypeError):
            return

    def setPhases(self):
        try:
            self.charger_data.phases = int(self.ADapi.get_state(self.charger_data.charger_sensor,
            namespace = self.namespace,
            attribute = 'config_phaseMode')
        )
        except (ValueError, TypeError):
            self.charger_data.phases = 1
        self._set_min_ampere_from_phases()

    def _apply_charging_amps(self, amps:int) -> None:
        if (
            self.charger_data.ampereCharging != amps
            and self.charger_data.ampereCharging != amps -1
        ):
            self.ADapi.call_service('easee/set_charger_dynamic_limit',
                namespace = self.namespace,
                current = amps,
                charger_id = self.charger_id
            )

    def findCarConnectedToCharger(self) -> bool:
        if super().findCarConnectedToCharger():
            if (
                self.connected_vehicle is not None
                and self.connected_vehicle.onboard_charger is None
            ):
                self._listen_for_car_max_ampere()
            return True
        return False

    def _listen_for_car_max_ampere(self) -> None:
        """ Learn the max ampere the car accepts for cars without an onboard charger (guests). """

        if self.charger_data.reason_for_no_current is None:
            return
        cancel_listen_handler(ADapi = self.ADapi, handler = self.reason_for_no_current_handler, name = "reason for no current")
        self.reason_for_no_current_handler = self.ADapi.listen_state(self.reasonChange,
            self.charger_data.reason_for_no_current,
            namespace = self.namespace
        )

    SEND_STOP_WHEN_NOT_CHARGING = True

    def _send_start_command(self) -> None:
        try:
            self.ADapi.call_service('easee/action_command',
                namespace = self.namespace,
                action_command = 'resume',
                charger_id = self.charger_id
            )
        except Exception as e:
            self.ADapi.log(f"{self.charger} Could not Start Charging. Exception {e}", level = 'WARNING')

    def _send_stop_command(self) -> None:
        try:
            self.ADapi.call_service('easee/action_command',
                namespace = self.namespace,
                action_command = 'pause',
                charger_id = self.charger_id
            )
        except Exception as e:
            self.ADapi.log(f"{self.charger} Could not Stop Charging. Exception: {e}", level = 'WARNING')

    # ---- C7: resume loop back-off in 'ready_to_charge' ---------------------------------- #

    def _check_that_charging_started(self, kwargs) -> None:
        """ Same 60 s resume loop as Charger._check_that_charging_started (same handle, same stop
            states), except in 'ready_to_charge': the cable is in and the Easee offers power but the
            car does not draw (asleep, or stopped in the car app). Resuming the Easee can not change
            that, so after EASEE_READY_RESENDS_AT_60S resends the loop backs off to one resume every
            EASEE_READY_BACKOFF_SECONDS and says so ONCE (WARNING + notification). The car is never
            woken from here. The counter resets when the status changes (statusChange) or when this
            check sees any other state. With no linked car nothing is resumed and the loop ends. """

        if self.doNotStartMe:
            return
        cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger)
        if self.connected_vehicle is None:
            self.checkCharging_handler = None
            self.ADapi.log(f"{self.charger}: resume loop ended, no car linked") ###
            return
        state = self.getChargingState()
        if state != 'ready_to_charge':
            self._ready_resend_count = 0
            # Deliberately no UNAVAIL filter here (see Charger._check_that_charging_started).
            if not state in ('Charging', 'Complete', 'Disconnected'):
                self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_started, 60)
                self._note_start_sent()
                self._send_start_command()
            return

        self._ready_resend_count += 1
        if self._ready_resend_count < EASEE_READY_RESENDS_AT_60S:
            delay = 60
        else:
            delay = EASEE_READY_BACKOFF_SECONDS
            if self._ready_resend_count == EASEE_READY_RESENDS_AT_60S:
                self._warn_still_ready_to_charge()
        self.checkCharging_handler = self.ADapi.run_in(self._check_that_charging_started, delay)
        self._note_start_sent()
        self._send_start_command()

    def _warn_still_ready_to_charge(self) -> None:
        car = self.connected_vehicle.carName if self.connected_vehicle is not None else 'no car'
        message = (
            f"Easee {self.charger} still ready_to_charge after {self._ready_resend_count} resume commands; "
            f"car ({car}) may be asleep or stopped in the car app. Resume is now sent every "
            f"{EASEE_READY_BACKOFF_SECONDS // 60} minutes."
        )
        self._warn_and_notify(message)

    def _notify_no_car_found(self) -> None:
        guest_text = " Turn on the guest switch to charge a car the app does not know." if self.guest_manager is not None else ""
        self._warn_and_notify(
            f"Easee {self.charger} has a cable in but no car was found after {self._link_rounds} wake-up rounds "
            f"({self._link_rounds * self.LINK_CYCLE_COOLDOWN_MINUTES} min). It will not charge.{guest_text} "
            "A known car is still linked if it reports in by itself."
        )

    def _warn_and_notify(self, message:str) -> None:
        self.ADapi.log(message, level = 'WARNING')
        try:
            self.notify_app.send_notification(
                message = message,
                message_title = f"🚘Charging {self.charger}",
                message_recipient = self.recipients,
                also_if_not_home = True,
                data = {'tag': 'charging' + str(self.charger)}
            )
        except Exception as e:
            self.ADapi.log(f"{self.charger} could not send notification: {e}", level = 'DEBUG')

    # ---- charging with no linked car ------------------------------------------------------ #

    def _raw_status(self):
        if self.charger_data.charger_sensor is None:
            return None
        return self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace)

    def cable_in_for_linked_car(self) -> Optional[bool]:
        """ Raw Easee status (getChargingState maps 'disconnected' to 'awaiting_start' while a car is
            linked, so it can not tell): awaiting_start / ready_to_charge / charging = True,
            disconnected = False, anything else (completed, unavailable) = None. """

        status = self._raw_status()
        if status in ('awaiting_start', 'ready_to_charge', 'charging'):
            return True
        if status == 'disconnected':
            return False
        return None

    def check_unlinked(self) -> None:
        """ Runs every minute: no status event follows an unlink or a restart. With a cable in and no
            link the Easee keeps looking for its car (a wake-up round still comes at most once per
            LINK_CYCLE_COOLDOWN_MINUTES, for cars at home only). """

        status = self._raw_status()
        if self.connected_vehicle is None and status in ('awaiting_start', 'ready_to_charge'):
            self.findCarConnectedToCharger()
        self._ensure_not_charging_unlinked()

    def car_unlinked(self, pause_sent:bool = False) -> None:
        """ The resume loop belonged to the car that left. pause_sent: the caller has just paused, and
            the status follows some seconds later, so this only verifies that pause in a minute. """

        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
            self.checkCharging_handler = None
        if not pause_sent:
            self._ensure_not_charging_unlinked()
        elif self.connected_vehicle is None and self._raw_status() == 'charging':
            self._arm_unlinked_pause_check()

    def _ensure_not_charging_unlinked(self) -> None:
        """ The Easee must not charge with no car linked. A car that can be linked is linked instead:
            on 'charging' _link_evidence_ok allows none, so a car on the cable is normally found after
            the pause, in 'awaiting_start' when it reports 'NoPower' (a car under `cars:` or an Audi: when its
            plug sensor is on, _plug_link_evidence_ok). A running guest session is allowed
            to charge, and an unavailable status is no reason to pause. During a fire stop_on_fire
            repeats the stop. The pause is verified and sent at most EASEE_UNLINKED_PAUSE_TRIES times. """

        status = self._raw_status()
        if self.doNotStartMe or status is None or status in UNAVAIL:
            return
        if status != 'charging' or self.connected_vehicle is not None or self._guest_car is not None:
            self._end_unlinked_episode(status)
            return
        if self._unlinked_pause_handler is not None and self.ADapi.timer_running(self._unlinked_pause_handler):
            return
        if self.findCarConnectedToCharger() or self.connected_vehicle is not None:
            self.ADapi.log(f"{self.charger}: charging with no link, found {getattr(self.connected_vehicle, 'carName', None)} instead of pausing") ###
            self._end_unlinked_episode(status)
            return

        if self._unlinked_pauses >= EASEE_UNLINKED_PAUSE_TRIES:
            if self._unlinked_pauses == EASEE_UNLINKED_PAUSE_TRIES:
                self._unlinked_pauses += 1
                self._warn_unlinked_pause_gave_up()
            return

        self._unlinked_pauses += 1
        if self._unlinked_pauses == 1:
            no_plug = [
                car.carName for car in self._cars
                if self._links_on_plug(car) and car.car_data.charger_sensor is None
            ]
            no_plug_text = (
                f" Cars under 'cars:' or 'audi:' without a plug sensor (charger_sensor) can not be linked: {', '.join(no_plug)}."
                if no_plug else ""
            )
            self.ADapi.log( ###
                f"Easee {self.charger} is charging with no car linked. Pausing it. " ###
                "In awaiting_start a car is linked when it reports NoPower, or, for a car under 'cars:' or 'audi:', " ###
                "when its plug sensor is on and no other car matches." ###
                f"{no_plug_text} Use the guest switch for a car the app does not know.", ###
                level = 'WARNING' ###
            ) ###
        if self._unlinked_pauses > 1:   # try 1 is the WARNING above
            self.ADapi.log(f"{self.charger}: pause because no car is linked, try {self._unlinked_pauses}/{EASEE_UNLINKED_PAUSE_TRIES}") ###
            pass
        self._arm_unlinked_pause_check()
        self._send_stop_command()

    def _warn_unlinked_pause_gave_up(self) -> None:
        """ All pause commands of this episode are used and the Easee still charges with no car linked:
            one WARNING and one notification per episode (_ensure_not_charging_unlinked counts). """

        guest_text = " Turn on the guest switch to charge a car the app does not know." if self.guest_manager is not None else ""
        self._warn_and_notify(
            f"Easee {self.charger} is still charging with no car linked after {EASEE_UNLINKED_PAUSE_TRIES} pause commands. "
            f"Giving up: no more pause commands are sent until its status changes or a car is linked.{guest_text}"
        )

    def _arm_unlinked_pause_check(self) -> None:
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._unlinked_pause_handler, name = self.charger):
            self._unlinked_pause_handler = None
        self._unlinked_pause_handler = self.ADapi.run_in(self._unlinked_pause_check, EASEE_UNLINKED_PAUSE_SECONDS)

    def _unlinked_pause_check(self, kwargs) -> None:
        self._unlinked_pause_handler = None
        self._ensure_not_charging_unlinked()

    def _end_unlinked_episode(self, status) -> None:
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._unlinked_pause_handler, name = self.charger):
            self._unlinked_pause_handler = None
        if self._unlinked_pauses > 0:
            self.ADapi.log(f"{self.charger}: charging with no link ended after {self._unlinked_pauses} pause commands, status {status}, linked {getattr(self.connected_vehicle, 'carName', None)}") ###
            self._unlinked_pauses = 0

    # ---- C9: hold ampereCharging over momentary zero `_current` samples ------------------ #

    def updateAmpereCharging(self, entity, attribute, old, new, kwargs) -> None:
        """ `charging_amps` is the Easee `_current` sensor: the ACTUAL draw, not a set limit. """

        self._sample_ampere(new)

    def update_ampere_charging_from_sensor(self) -> int:
        return self._sample_ampere(self.ADapi.get_state(self.charger_data.charging_amps, namespace = self.namespace))

    def _easee_reports_charging(self) -> bool:
        return self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace) == 'charging'

    def _sample_ampere(self, raw) -> int:
        """ Stores one `_current` sample in charger_data.ampereCharging and returns the value in use.

            A momentary 0 (or unavailable) while the Easee reports 'charging' used to set
            ampereCharging to 0: isChargingAtMaxAmps went false and the increase path then set the
            dynamic limit to min_ampere + a few amps, cutting a 32 A limit to 6-10 A. Now a zero
            sample while charging keeps the last non-zero value and re-samples every 60 s; the zero
            is accepted once it has held for EASEE_ZERO_CURRENT_MINUTES consecutive minutes. Any
            non-zero sample resets the counter. When the Easee is not charging a parsable sample
            is stored as before (0 included); an unparsable one keeps the old value as before. """

        try:
            newAmp = math.floor(float(raw))
            parsable = True
        except (ValueError, TypeError) as ve:
            self.ADapi.log(
                f"{self.charger} Not able to get ampere charging. New is {raw}. Error {ve}",
                level = 'DEBUG'
            )
            newAmp = 0
            parsable = False

        if newAmp > 0 or not self._easee_reports_charging():
            self._reset_zero_current_samples()
            if parsable:
                self.charger_data.ampereCharging = newAmp
            return self.charger_data.ampereCharging

        # Easee says charging, sample says 0 / unavailable.
        self._zero_current_samples += 1
        if self._zero_current_samples > EASEE_ZERO_CURRENT_MINUTES:
            self._reset_zero_current_samples()
            self.charger_data.ampereCharging = 0
            return 0

        if cancel_timer_handler(ADapi = self.ADapi, handler = self._zero_current_handler, name = self.charger):
            self._zero_current_handler = None
        self._zero_current_handler = self.ADapi.run_in(self._resample_zero_current, 60)
        return self.charger_data.ampereCharging

    def _reset_zero_current_samples(self) -> None:
        self._zero_current_samples = 0
        if cancel_timer_handler(ADapi = self.ADapi, handler = self._zero_current_handler, name = self.charger):
            self._zero_current_handler = None

    def _resample_zero_current(self, kwargs) -> None:
        self._zero_current_handler = None
        self.update_ampere_charging_from_sensor()

class Onboard_charger(Charger):
    """ Child class of Charger used for onboard for Car. """

    def __init__(self, api,
        Car,
        namespace:str,
        charger:str,
        charger_id:str,
        charger_data,
        charging_scheduler,
        notify_app,
        recipients,
    ):

        self._cars:list = [Car]

        super().__init__(
            api = api,
            namespace = namespace,
            charger = charger,
            charger_id = charger_id,
            charger_data = charger_data,
            charging_scheduler = charging_scheduler,
            notify_app = notify_app,
            recipients = recipients,
        )

        self.setVoltPhase(volts = charger_data.volts,
                          phases = charger_data.phases)

        self.noPowerDetected_handler = None
        Registry.set_onboard_link(Car, self)

        if self.charger_data.charger_switch is not None:
            self.ADapi.listen_state(self.ChargingStarted, self.charger_data.charger_switch,
                namespace = self.namespace,
                new = 'on',
                duration = 10
            )
            self.ADapi.listen_state(self.ChargingStopped, self.charger_data.charger_switch,
                namespace = self.namespace,
                new = 'off'
            )
        if self.charger_data.charger_sensor is not None:
            self.ADapi.listen_state(self.Charger_ChargeCableConnected, self.charger_data.charger_sensor,
                namespace = self.namespace
            )

# --------------------------------------------------------------------------- #
# Audi Connect charging_state normalisation. ONE table for the whole app.
#
# What the integration does (audiconnect 2.5.2 source): the "Charging state" sensor is the car's raw
# `charging.chargingStatus.value.chargingState` text, copied unchanged (audi_models.py:222-227,
# audi_connect_account.py:1875-1884, sensor.py:233-238; no options and no translations in strings.json).
# An empty value makes the sensor `unavailable` (audi_entity.py:141-148). The source does NOT list the
# possible values.
#
# Where the strings come from (THIRD-PARTY evidence, weaker than the source): the VW-group (Cariad) cloud API that the
# Audi uses, as read by VW ID / Skoda / Seat-Cupra projects. The one Audi-specific example is
# 'notReadyForCharging' (myaudi-api README). None of them is confirmed on a real Audi through this app.
#
# Comparison is case-insensitive. A value that is not in the table is reported ONCE with a WARNING and
# treated as "no transition" (previous state kept), so a wrong guess here never sends a command.
# --------------------------------------------------------------------------- #
AUDI_STATE_EXACT: dict[str, str] = {
    # third-party: a charge is running.
    'charging':                                       'Charging',
    # third-party: cable in, the car would charge (target not reached), nothing is charging now.
    'readyforcharging':                               'Stopped',
    # third-party: the target state of charge is reached, in its three spellings.
    'chargepurposereached':                           'Complete',
    'chargepurposereachedandnotconservationcharging': 'Complete',
    'chargepurposereachedandconservation':            'Complete',
    # third-party: target reached and the car tops the battery up by itself in short bursts. For the
    # app the charge is done: nothing to start or stop, not counted as charging. INFO once.
    'conservation':                                   'Complete',
    # third-party: the car reports a charging error. Not charging, cable presumably in: 'Stopped'.
    # WARNING once. The app takes no action on the error itself; a start sent to the car in this
    # state is capped by the verify loop and ends in the "sent 3 times" notification.
    'error':                                          'Stopped',
}
# third-party: the car does not report a charging state at all. No transition, WARNING once.
AUDI_STATE_NO_TRANSITION: tuple[str, ...] = ('unsupported',)
# third-party, also the Audi-specific example: the car can not charge now. Cable out ->
# 'Disconnected'; cable in -> 'NoPower' (the EVSE gives no power: the state that links a car to an
# Easee). With the plug sensor unavailable the two can not be told apart: no transition.
AUDI_STATE_PLUG_DEPENDENT: tuple[str, ...] = ('notreadyforcharging',)
# Unlisted spellings of "target reached" (older third-party data has 'chargePurposeReached_conservation').
AUDI_STATE_PREFIX: tuple[tuple[str, str], ...] = (
    ('chargepurposereached', 'Complete'),
)
# Values that are mapped AND logged once: (level, message).
AUDI_STATE_NOTES: dict[str, tuple[str, str]] = {
    'conservation': ('INFO', "charging_state is 'conservation' (target reached, the car tops the battery up itself). Treated as Complete."),
    'error':        ('WARNING', "charging_state is 'error' (the car reports a charging error). Treated as Stopped; the app takes no action on the error."),
    'unsupported':  ('WARNING', "charging_state is 'unsupported' (the car does not report a charging state). Keeping the previous state."),
}


def normalise_audi_charging_state(raw, plug_on: Optional[bool], previous: Optional[str]) -> tuple[Optional[str], Optional[tuple[str, str]]]:
    """ Maps a raw audiconnect charging_state to the app's states.

        `plug_on`: True / False for the plug binary_sensor 'on' / 'off', None when it is unavailable.
        Returns (state, note). `state` is one of 'Charging' / 'Stopped' / 'Complete' / 'Disconnected' /
        'NoPower', or `previous` when the raw value is unavailable/unknown/None, 'unsupported', not in the
        table, or 'notReadyForCharging' with the plug unavailable (no transition). `note` is None or a
        (level, message) the caller logs once. """

    if raw is None:
        return previous, None
    key = str(raw).strip().lower()
    if key in UNAVAIL or key == '':
        return previous, None
    if key in AUDI_STATE_PLUG_DEPENDENT:
        if plug_on is None:
            return previous, None
        return ('NoPower' if plug_on else 'Disconnected'), None
    if key in AUDI_STATE_NO_TRANSITION:
        return previous, AUDI_STATE_NOTES.get(key)
    if key in AUDI_STATE_EXACT:
        return AUDI_STATE_EXACT[key], AUDI_STATE_NOTES.get(key)
    for prefix, state in AUDI_STATE_PREFIX:
        if key.startswith(prefix):
            return state, None
    return previous, ('WARNING', f"Unknown charging_state '{raw}'. Add it to AUDI_STATE_EXACT in electrical_chargers.py. Keeping state '{previous}'.")


class Audi_charger(Charger):
    """ Audi Connect
        Child class of Charger. Uses Audi Connect custom integration https://github.com/audiconnect/audi_connect_ha.

        WORK IN PROGRESS, NEVER RAN ON A REAL CAR. Checked against the audiconnect 2.5.2 source (entity
        names, plug semantics, services, refresh behaviour); the charging-state strings are third-party
        evidence only (see normalise_audi_charging_state). Differences from the Tesla:
        * the integration polls the cloud every `scan_interval` minutes (minimum and default 15,
          const.py:31-32), so there is no 60 s resend loop. One command, ONE verify timer of
          `verify_minutes`, at most `max_command_retries` resends, then WARNING + notification. After a
          charger command the integration itself refreshes the cloud data `update_sleep` (5 s) later
          (audi_connect_account.py:648-650 -> audi_account.py:337-347), so a state change can show up
          within seconds when the car has already reported to the cloud, otherwise at the next poll.
        * start/stop go through the `audiconnect/execute_vehicle_action` service (actions `start_charger` /
          `stop_charger`, audi_account.py:239-244; target `device_id` only: the schema at
          audi_account.py:75-81 has no `vin`). It can block for ~15 s while the integration confirms the
          command; it is called with `callback=` so the app thread does not wait. Without `device_id` no
          command is sent (WARNING at startup). A wrong `device_id` is logged by the integration in the
          Home Assistant log ("No VIN found for device ...", __init__.py:162), not here.
        * the audiconnect README says neither start nor stop could be shown to work on a live car (a stop
          was confirmed and the charge went on); the verify cap above is what keeps that harmless.
        * no ampere control: the Audi charges at whatever the EVSE gives. `charge_power_kW` (optional)
          gives the scheduler a realistic power estimate.
        * `charge_mode_sensor` (optional, `sensor.<car>_charging_mode`, "Charging mode" in sensor.py:239-243):
          the mode of the charge in progress. 'timer' means the car charges only in its own timer windows,
          so a start from the app may not take: one INFO each time the car goes into timer mode, nothing
          else. The value strings are not in the integration source; 'timer' is the word its
          set_charge_mode service uses (audi_account.py:124). """

    SEND_STOP_WHEN_NOT_CHARGING = True
    AUDI_ACTION_SERVICE = 'audiconnect/execute_vehicle_action'

    def __init__(self, api,
        Car,
        namespace:str,
        charger:str,
        vehicle_id,
        charger_data,
        charging_scheduler,
        notify_app,
        recipients,
        device_id:Optional[str] = None,
        verify_minutes:float = 20,
        max_command_retries:int = 2,
        charge_power_kW:Optional[float] = None,
        charge_mode_sensor:Optional[str] = None,
    ):

        self._cars:list = [Car]

        super().__init__(
            api = api,
            namespace = namespace,
            charger = charger,
            charger_id = vehicle_id,
            charger_data = charger_data,
            charging_scheduler = charging_scheduler,
            notify_app = notify_app,
            recipients = recipients,
        )

        # Config only (not persisted). `device_id` (HA device id) is the only target the audiconnect
        # services take (services.yaml, schema in audi_account.py); there is no `vin` parameter.
        self.device_id:Optional[str] = device_id
        self.verify_minutes:float = verify_minutes
        self.max_command_retries:int = max_command_retries
        self.charge_power_kW:Optional[float] = charge_power_kW
        self.charge_mode_sensor:Optional[str] = charge_mode_sensor

        # Command intent: 'start' / 'stop' / None. Set when a command is sent, cleared when the
        # state sensor confirms it or when the retries are used up.
        self._command_intent:Optional[str] = None
        self._command_retries:int = 0
        self._last_state:Optional[str] = None
        self._warned_states:set = set()
        self._stop_warned:bool = False
        self._timer_mode_logged:bool = False

        self.ADapi.log(
            f"{self.charger}: Audi support is work in progress and untested on a real car. The audiconnect README "
            "says start_charger / stop_charger could not be shown to work, so the hourly kWh limit can not rely "
            "on stopping this car.",
            level = 'WARNING'
        )
        if not self.device_id:
            self.ADapi.log(
                f"{self.charger}: no 'device_id' in the audi entry. The audiconnect services only take device_id "
                "(the Home Assistant device id of the car), so no start or stop command is sent to this car.",
                level = 'WARNING'
            )
        # What the app resolved and reads now, so the entity ids and raw strings can be checked against the car.
        car_data = Car.car_data
        plug_now = self.ADapi.get_state(car_data.charger_sensor, namespace = self.namespace) if car_data.charger_sensor else None
        self.ADapi.log(
            f"{self.charger}: Audi entities: plug {car_data.charger_sensor}, charging state {self.charger_data.charger_sensor}, "
            f"charge target {car_data.charge_limit}, state of charge {car_data.battery_sensor}, "
            f"location {car_data.location_tracker}, last update {car_data.data_last_update_time}, "
            f"charging power {self.charger_data.charger_power}, charge mode {self.charge_mode_sensor}. "
            f"Now: plug '{plug_now}', charging state '{self._raw_charging_state()}' (the charging state strings "
            "are third-party evidence, not confirmed on a real Audi: see AUDI_STATE_EXACT).",
            level = 'INFO'
        )

        if self.charge_power_kW:
            # Estimate from the configured charger power: maxAmps = P / voltPhase. No ampere control,
            # so min = max = the estimate.
            self.setVoltPhase(volts = charger_data.volts, phases = charger_data.phases)
            amps = max(1, int(round(float(self.charge_power_kW) * 1000 / self.charger_data.voltPhase)))
            self.charger_data.min_ampere = amps
            self.charger_data.ampereCharging = amps
            self.charger_data.maxChargerAmpere = amps
        else:
            # Default values (old behaviour when charge_power_kW is not configured):
            self.charger_data.voltPhase = 230
            self.charger_data.min_ampere = 16
            self.charger_data.ampereCharging = 16
            self.charger_data.maxChargerAmpere = 16

        self.noPowerDetected_handler = None

        Registry.set_onboard_link(Car, self)

        # charger_sensor is the text sensor `sensor.<car>_charging_state` ("Charging state", sensor.py:233-238;
        # the id is the device name + entity name, audi_entity.py:121 has_entity_name with the vehicle title
        # as device name, audi_entity.py:164). ChargingStarted/Stopped fire on the NORMALISED state, not on
        # 'on'/'off'.
        if self.charger_data.charger_sensor is not None:
            self.ADapi.listen_state(self._charging_state_changed, self.charger_data.charger_sensor,
                namespace = self.namespace
            )
        # charger_switch is the plug binary_sensor `binary_sensor.<car>_plug_state` ("Plug state",
        # binary_sensor.py:31-37). Read-only. 'on' when the car's plugConnectionState is not 'invalid' or
        # 'disconnected' (audi_connect_account.py:2248-2252), `unavailable` when the car did not report it.
        if self.charger_data.charger_switch is not None:
            self.ADapi.listen_state(self.Charger_ChargeCableConnected, self.charger_data.charger_switch,
                namespace = self.namespace
            )
        # Timer charge mode: log once each time the car goes into it.
        if self.charge_mode_sensor is not None:
            self.ADapi.listen_state(self._charge_mode_changed, self.charge_mode_sensor,
                namespace = self.namespace
            )
            self._check_charge_mode(self.ADapi.get_state(self.charge_mode_sensor, namespace = self.namespace))

        """ End initialization Audi Charger Class """

    # ---- state -------------------------------------------------------------------------- #

    def _plug_connected(self) -> Optional[bool]:
        """ The plug binary_sensor: True for 'on', False for 'off' or no sensor, None for any other reading
            (unavailable/unknown: audiconnect marks the entity unavailable when the car did not report
            plugStatus, audi_entity.py:141-148). """

        if self.charger_data.charger_switch is None:
            return False
        plug = self.ADapi.get_state(self.charger_data.charger_switch, namespace = self.namespace)
        if plug == 'on':
            return True
        if plug == 'off':
            return False
        return None

    def _charge_mode_changed(self, entity, attribute, old, new, kwargs) -> None:
        self._check_charge_mode(new)

    def _check_charge_mode(self, raw) -> None:
        """ One INFO when the car goes into timer charge mode (value 'timer', case-insensitive), none while it
            stays there, and a new one after it has been in another mode. No action: the plan runs as usual,
            a start that does not take ends in the "sent 3 times" notification. """

        in_timer_mode = raw is not None and str(raw).strip().lower() == 'timer'
        if in_timer_mode and not self._timer_mode_logged:
            self.ADapi.log(
                f"{self.charger}: charge mode is 'timer' ({self.charge_mode_sensor}): the car charges only in its "
                "own timer windows, so a start from the app may not take. Set the car to manual charging "
                "(audiconnect set_charge_mode) if the app should control it.",
                level = 'INFO'
            )
        if raw is not None and str(raw).strip().lower() not in UNAVAIL:
            self._timer_mode_logged = in_timer_mode

    def _raw_charging_state(self):
        if self.charger_data.charger_sensor is None:
            return None
        return self.ADapi.get_state(self.charger_data.charger_sensor, namespace = self.namespace)

    def getChargingState(self) -> Optional[str]:
        """ Returns the normalised charging state of the car's onboard charger.
            Valid returns: 'Complete' / None / 'Stopped' / 'Charging' / 'Disconnected' / 'NoPower'.
            unavailable/unknown/None and unknown strings return the previous state (no transition). """

        raw = self._raw_charging_state()
        state, note = normalise_audi_charging_state(raw, self._plug_connected(), self._last_state)
        if note is not None and note[1] not in self._warned_states:
            # Once per message (per app start): an unknown string, 'error', 'unsupported' (WARNING), 'conservation' (INFO).
            self._warned_states.add(note[1])
            self.ADapi.log(f"{self.charger}: {note[1]}", level = note[0])
        if state != self._last_state:
            self.ADapi.log(f"{self.charger} charging_state '{raw}' -> {state}", level = 'DEBUG')
            self._last_state = state

        # Set as connected charger if restarted after cable connected (same rule as Tesla_charger).
        # _cars[0] is the car itself: never None, unlike connected_vehicle after an unlink.
        car = self._cars[0]
        if state == 'Stopped' and car.connected_charger is None:
            Registry.set_link(car, self)

        return state

    def _charging_state_changed(self, entity, attribute, old, new, kwargs) -> None:
        """ Listener on the charging_state sensor. Maps to the normalised state, confirms a pending
            command and fires ChargingStarted / ChargingStopped on real transitions. """

        previous = self._last_state
        state = self.getChargingState()
        if state == previous:
            return
        self._reconcile_intent(state)
        if state == 'Charging':
            self.ChargingStarted(entity, attribute, old, new, kwargs)
        elif previous == 'Charging':
            self.ChargingStopped(entity, attribute, old, new, kwargs)

    # ---- commands (capped, verified) ---------------------------------------------------- #

    def _intent_satisfied(self, intent:Optional[str], state:Optional[str]) -> bool:
        if state is None:
            return False
        if intent == 'start':
            return state in ('Charging', 'Complete', 'Disconnected')
        if intent == 'stop':
            return state != 'Charging'
        return True

    def _reconcile_intent(self, state:Optional[str]) -> None:
        """ Clears the pending command when the sensor confirms it. """

        if self._command_intent is not None and self._intent_satisfied(self._command_intent, state):
            self._clear_intent()

    def _clear_intent(self) -> None:
        self._command_intent = None
        self._command_retries = 0
        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
            self.checkCharging_handler = None

    def _command_pending(self, intent:str) -> bool:
        return (
            self._command_intent == intent
            and self.checkCharging_handler is not None
            and self.ADapi.timer_running(self.checkCharging_handler)
        )

    def _vehicle_for_commands(self):
        return self.connected_vehicle if self.connected_vehicle is not None else self._cars[0]

    def startCharging(self) -> None:
        """ Sends start_charger once and verifies after `verify_minutes`. A start that is still being
            verified is not sent again (the queue runner calls this every minute). """

        if self.doNotStartMe or self._car_is_away():
            return
        if self._command_pending('start'):
            self.ADapi.log(f"{self.charger} start already sent, waiting for the car to report", level = 'DEBUG')
            return
        self._begin_command('start')

    def stop_on_fire(self) -> None:
        if self._command_intent == 'start':
            self._clear_intent()
        super().stop_on_fire()

    def stopCharging(self, force_stop:bool = False) -> None:
        if self._stop_is_blocked(force_stop = force_stop):
            return
        if self._command_pending('stop'):
            return
        self._begin_command('stop')

    def _begin_command(self, intent:str) -> None:
        if not self.device_id:
            # Nothing can be sent (WARNING at startup): no intent, no verify timer, no "sent 3 times" notification.
            self.ADapi.log(f"{self.charger}: {intent} not sent, no device_id configured", level = 'DEBUG')
            return
        if cancel_timer_handler(ADapi = self.ADapi, handler = self.checkCharging_handler, name = self.charger):
            self.checkCharging_handler = None
        self._command_intent = intent
        self._command_retries = 0
        if intent == 'start':
            self.charging_scheduler.markAsCharging(self._vehicle_for_commands().vehicle_id)
            self._note_start_sent(self._vehicle_for_commands())
            self._send_start_command()
        else:
            self._send_stop_command()
        self.checkCharging_handler = self.ADapi.run_in(self._verify_command, int(self.verify_minutes * 60))

    def _verify_command(self, kwargs) -> None:
        """ Runs `verify_minutes` after a command. Resends at most `max_command_retries` times. """

        self.checkCharging_handler = None
        intent = self._command_intent
        if intent is None:
            return
        # A stop keeps being verified and resent during a fire alarm, a start does not.
        if self._car_is_away() or (intent == 'start' and self.doNotStartMe):
            self._clear_intent()
            return
        raw = self._raw_charging_state()
        state = self.getChargingState()
        if raw is None or str(raw).lower() in UNAVAIL or state is None:
            # Integration outage: no decision, check again after the next poll window.
            self.checkCharging_handler = self.ADapi.run_in(self._verify_command, int(self.verify_minutes * 60))
            return
        if self._intent_satisfied(intent, state):
            self._clear_intent()
            return
        if self._command_retries < self.max_command_retries:
            self._command_retries += 1
            self.ADapi.log(
                f"{self.charger} {intent} not confirmed after {self.verify_minutes} min (state {state}). "
                f"Resend {self._command_retries}/{self.max_command_retries}",
                level = 'INFO'
            )
            if intent == 'start':
                self._note_start_sent(self._vehicle_for_commands())
                self._send_start_command()
            else:
                self._send_stop_command()
            self.checkCharging_handler = self.ADapi.run_in(self._verify_command, int(self.verify_minutes * 60))
            return

        message = (
            f"{self.charger}: {intent} charging was sent {self.max_command_retries + 1} times but the car still "
            f"reports {state}. Giving up until the next scheduled attempt."
        )
        self.ADapi.log(message, level = 'WARNING')
        try:
            self.notify_app.send_notification(
                message = message,
                message_title = f"🚘Charging {self.charger}",
                message_recipient = self.recipients,
                also_if_not_home = True,
                deliver = 'morning',
                data = {'tag': 'charging' + str(self.charger)}
            )
        except Exception as e:
            self.ADapi.log(f"{self.charger} could not send notification: {e}", level = 'DEBUG')
        if intent == 'start':
            self.charging_scheduler.removeFromCharging(self._vehicle_for_commands().vehicle_id)
        self._clear_intent()

    def _call_audi_action(self, action:str) -> None:
        """ Calls the service without blocking the app thread: AppDaemon's call_service returns at once when
            a `callback` is given (adapi.call_service, AppDaemon 4.5). The service itself can take ~15 s while
            the integration confirms the command with the car. """

        try:
            self.ADapi.call_service(self.AUDI_ACTION_SERVICE,
                namespace = self.namespace,
                callback = self._audi_action_done,
                action = action,
                device_id = self.device_id
            )
        except Exception as e:
            self.ADapi.log(f"{self.charger} Could not send {action}. Exception: {e}", level = 'WARNING')

    def _audi_action_done(self, result) -> None:
        # Runs on AppDaemon's event loop (task done-callback): keep it to a log line.
        self.ADapi.log(f"{self.charger} audiconnect action result: {result}", level = 'DEBUG')

    def _send_start_command(self) -> None:
        self._call_audi_action('start_charger')

    def _send_stop_command(self) -> None:
        # Owner decision: stop is stop_charger only. Lowering the car's charge limit as a fallback was rejected on
        # purpose (the car could keep a very low limit after driving off). Do not add it.
        if not self._stop_warned:
            self._stop_warned = True
            self.ADapi.log(
                f"{self.charger}: Audi stop is not confirmed to work with audiconnect (see its README); "
                "the hourly cap and fire stop may not take effect",
                level = 'WARNING'
            )
        self._call_audi_action('stop_charger')

    # ---- capabilities ------------------------------------------------------------------- #

    def setChargingAmps(self, charging_amp_set:int = 16) -> int:
        """ The Audi has no ampere control (audiconnect exposes no current setter). Returns the
            current estimate so callers that use the return value get an int. """

        return int(self.charger_data.ampereCharging)

    def getChargingPowerW(self) -> float:
        """ Draw from the `charging_power` sensor (`sensor.<car>_charging_power`, "Charging power" in kW,
            sensor.py:315-322) when it reads above 0, else the ampere * voltPhase estimate. The sensor only
            changes at a cloud poll (every 15 min by default), so it can be up to that old. """

        if self.charger_data.charger_power is not None:
            power_kW = self.getChargerPower()
            if power_kW > 0:
                return power_kW * 1000
        return super().getChargingPowerW()
