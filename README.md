
# ad-Electrical Management

> 🤖 **Set up with an AI assistant:** the [LLM guide](https://github.com/Pythm/Pythm_AppdaemonApps/blob/master/LLM_GUIDE.md) helps an AI assistant find your own entity ids in Home Assistant and write the configuration.

> 🤖 **Notes for the assistant:** [LLM.md](LLM.md) has the config schema, the questions to ask and the config check for this app.

> ☕ **Free to use, not free to make.** If this app is useful to you, a small [donation](https://github.com/sponsors/Pythm) helps cover the costs and keeps me maintaining and developing it.

The purpose of this Appdaemon app is to help reduce your electricity bill by:

- Automating charging times for electric vehicles (EVs), so they charge when electricity rates are lower.
- Turning up/down heating sources and on/off hot water boilers based on electricity prices.
- Stay within hourly max kWh consumption based on grid tariffs if applicable.

---

## 🚨 Breaking Changes

### **v1.1.0** – guest car that says "Finished" and charges again; low-price charging from 06:00; notifications that wait for the morning

Nothing to do in the configuration. Things that behave differently:

- **`max_kwh_goal` can be set per month** (optional): a number as before, or a dict with all months 1-12, like `daytax` and `nighttax` in ElectricalPriceCalc. The stored cap (`max_kwh_usage_pr_hour` and the top three hours in the JSON file) now belongs to a month, which is saved in the file as `month`, and it goes back to that month's goal on the first run in a new month. Before, this happened only if the app ran at exactly 00:00 on the 1st; with AppDaemon stopped then, last month's cap stayed all month. A file from an earlier version keeps its cap and is taken to belong to the current month. A changed goal in `apps.yaml` is used from the next reset, not at once.
- **A guest car that charges again after the Easee reported `completed` is planned again.** Some cars (a BMW i3, for example) report "Finished" when a door is opened and charge again when it is closed. The Easee then goes `completed`, `charging`, and the app paused it, because completion had removed the guest from the charge queue. Now a guest that charges again within `guest_resume_minutes` (default 60, `0` = never, optional on the `easee` entry) of `completed` is planned again with the kWh answered (or the last answer) minus the session energy, but at least 10 kWh. It charges in its window or below the charge price; otherwise the Easee is paused as before, so the pre-heat block stays. Charging again later than that is taken as a full car and is not planned again. Unplugging and plugging in always plans a new session. The charge queue notification can be sent again for the new plan.
- **Without tomorrow's prices, a low price is charging time from 06:00 to 15:00** (it was 09:00 to 14:00), the same times ElectricalPriceCalc gives no window. A car plugged in at 07:00 or 14:30 with no plan used to wait for tomorrow's prices; it now charges when the price is at or below the limit found from today's prices.
- **Heater, switch and `climate_commander:` settings follow the YAML at every start.** A key in the entry wins, and a key removed from the entry goes back to its default, the same value a new entry gets: `power` goes back to 300 W (climate) or 1000 W (switch) with the startup WARNING, a consumption sensor is found again by name, and `automate`, `recipient` and `vacation` go back to the current top-level `automate`, `notify_receiver` and main `vacation` switch (a `climate_commander:` entry first takes the ClimateCommander device's vacation switch). `vacation: false` on an entry keeps that heater out of vacation mode. `daytime_savings` on a `heater_switches` entry is now read at every start (before, only when the switch was first saved). Learned and runtime data stays: the consumption learned after save periods, the current save periods, and when a finished appliance is turned on again. Before, removing a key kept the saved value, and `automate`, `recipient` and `vacation` stayed as they were when the entry was first saved.
- **`vacation_keep_off`** (`climate:` and `heater_switches`) is `vacation_keep_off: true` / `false` on the entry if given, else whether `vacation_keep_off` is in its `options`. One INFO line in the log when the saved value changes. A heater moved from `climate:` to `climate_commander:` keeps its learned data and gets `vacation_keep_off` false (ClimateCommander owns it), with one INFO line.
- **A switch turned off because its program finished stays off across an AppDaemon reload** (`notify_when_finished` with `turn_off_after` / `turn_off_before`). The time it is turned on again is saved in the JSON file (with `turn_back_on_after: 0`, never). If that time passed while AppDaemon was stopped, the switch is turned on at the start. Before, the next full hour after a reload turned it on.
- **A finished appliance is not turned on inside a save period**: when `turn_back_on_after` runs out (or has run out at a restart) during a save period, the switch stays off and is turned on when the save period ends. Before, it was turned on and then off again at the next slot.
- **A heater, switch or `climate_commander:` entry removed from the YAML has its saved data removed** at the next start, with one INFO line per entry. Before, this happened without a log line, and not at all when a `climate_commander:` app started after this app; the removed heater's `power` then still counted in the total heater watts used for the idle consumption. With an older ClimateCommander app that has several devices, a climate the running app no longer has is removed too: its `climate_commander:` entry is ignored with a WARNING once the app has been waited for (10 minutes). Nothing is removed while the app has not started.
- **Battery level unreadable after a restart**: when a car's battery level can not be read and none has been read since the cable was connected, the stored kWh to charge is kept. The app assumes 10% only when nothing is stored. Before, it assumed 10% and planned almost a full charge until the car reported again.
- **Easee `idle_current` is found automatically as `switch.<charger>_idle_current`**, the entity the Easee integration creates. Before, the app looked for a `sensor` and never found it.
- **A Tesla linked to its own charger keeps that link when it reports `NoPower`.** Before, the first `NoPower` report unlinked it, and so did `NoPower` 60 seconds after a start command. A Tesla can report `NoPower` for one fetch while it stands stopped on its own connector; it then had no charger and did not charge until something looked for it again. Now the link stays. With `NoPower` 60 seconds after a start command the repeated start commands stop, and the car is started again when it reports `Stopped`. A car that really was moved to an Easee is still moved: the Easee takes a car that reports `NoPower` on fresh data, also when that car is linked to its own charger. While such a car reports `NoPower` in its charging time, the data refresh is sent at most once per `refresh_when_due_minutes` (every 10 minutes when that is `0`); it was sent every minute.
- **A Tesla with no charger link is linked back to its own charger** by the per-minute check when it is home with the cable in and reports `Stopped`, `Charging` or `Complete`. Nothing is sent to the car. `NoPower`, a missing state and `Disconnected` do not link, and a car linked to an Easee stays there. Before, this happened only when the car was in the charging list or next to start, so it could stay unlinked for hours. The check also runs every minute in a setup with a Tesla and no consumption sensors.
- **New optional `refresh_when_due_minutes` on `tesla:` entries (default 10, `0` = off)**: a Tesla that is in its charging time but reports no charging state (`None`, `unknown` or `unavailable`) can not be started. The force data update button is now pressed at most once per `refresh_when_due_minutes` until the car answers, whether or not the car says it is asleep. `WAKE_UP` is sent only under the `wake_when_stale` rule (data older than 12 minutes and the car asleep). Nothing is sent to a car that is away, has polling off or is linked to an Easee. Before, nothing was sent and the car waited for its own next report. **Nothing to do** unless you want another value; `refresh_when_due_minutes: 0` turns it off.
- **Looking for the car on the Easee is limited**: the wake-up and force-update rounds (10 min apart) stop after `link_max_rounds` (default 6, one hour) per cable event, and one notification is sent. Before, they repeated for as long as the cable was in and no car was linked. Set `link_max_rounds: 0` for the old behaviour.
- **Two new notifications**, sent to `notify_receiver` also when nobody is home: when an Easee still charges with no car linked after the 5 pause commands (once per episode; the log line is now a WARNING), and when the stored max kWh for one hour is raised by 5 (with the new max and the average of the three highest hours).
- **A Tesla paused on the Easee keeps its charge plan when it reports its cable out.** When the Easee pauses a Tesla, the car can unlock its charge port and report `Disconnected` for a few minutes while the cable is still in. The per-minute check took that as the end of the session: the plan was removed and the car was not planned again, so it did not charge until the next cable event or new prices. Now, while the Easee it is linked to reads `awaiting_start`, `ready_to_charge` or `charging`, the Easee decides: the plan stays, the car counts as plugged in, and an Easee that is charging can be paused when the hourly kWh cap is reached. A car that really left is still found by the `unlink_grace_minutes` check and the Easee's own `disconnected` handling. Cars that are not Teslas are not changed.
- **A paused Easee is no longer started and paused again every minute.** With the linked car reporting `Charging` while the Easee stood paused (old data, or the car had moved to its own charger and another car was on the Easee), the app raised the ampere on the Easee, which also lifts its pause. Now the Easee's own state decides: it is started in charging time and otherwise stays paused. The ampere of a paused Easee is not lowered either when the hourly cap is close, for the same reason.
- **A Tesla that moved to its own charger while it was linked to the Easee is linked back to its own charger**, also when another car was plugged into the Easee right after. Before, the link could stay until the car reported something new, and the car charged without the app controlling it. When the Easee stands paused and the car reports `Charging` or `Stopped` for `unlink_grace_minutes` (default 12), with data newer than the start of that wait, the car goes to its own charger and is planned or stopped there. The Easee is then free for the other car. `unlink_grace_minutes: 0` turns this check off.
- **A Tesla that matches its Easee again after a mismatch is planned again if it lost its plan** and still needs charge (not for `charge_only_on_solar` or solar charging). This happens when the `unlink_grace_minutes` wait ends with the link kept.
- **A `climate:` without a room reading keeps the table setpoint.** Only `indoor_sensor_temp` lowers the setpoint when the room is above `target_indoor_temp`. Before, with no `indoor_sensor_temp` (or when it gave no number) the climate's own `current_temperature` was used, which on a floor-heating thermostat is the floor sensor: the setpoint flipped half a degree up and down every heating cycle and cancelled part of the table's offsets in cold weather. The climate's own reading is still used for the window notifications.
- **New option `notify_charge_error`** (off unless added under `options`): a critical notification when a car does not start charging. It is sent when the app has sent start commands for `charge_error_minutes` (default 30, optional on every car entry) and the car is still not charging, while it is home with the cable in. A car that reports when its data was last updated (Tesla `data_last_update_time`) must also have sent new data after the first start command, so old data never triggers it. One notification per failure; after the car charges, completes or is unplugged, a new failure is reported again. The retries are the same as before. See [Charge error notification](#-charge-error-notification).
- **New optional `agent_gateway`** (the name of an [ad-AgentGateway](https://github.com/Pythm/ad-AgentGateway) app, used like `notify_app`): decisions that can use an AI agent are asked from that app. For now only the charge error notification: send it critical, as a normal notification, or skip it. All other notifications go straight to `notify_app` as before. Without the key, or when the app is not running, the default is used at once.
- **Some notifications no longer come in the night** when `notify_app` is `notify_mobiles` 0.4.0 or later from [Pythm_AppdaemonApps](https://github.com/Pythm/Pythm_AppdaemonApps). A new charge plan and a finished program on a switch wait until the night ends. The raised max kWh is sent in the daytime. The program notification can be changed per switch with the new optional `program_finished`. Without `notify_app`, or with an older or your own notify app, they are sent at once as before. Your own notify app must accept keys it does not know (`**kwargs`), because `deliver` and `critical` can now be sent too. See [When a notification is sent](#when-a-notification-is-sent).
- **Log**: `Consumption last hour ...` and `Accumulated kWh was unavailable ...` are DEBUG lines now.

### **v1.0.5** – behaviour changes (action needed: add `power:` to every heater)

The only configuration change needed is `power:` on the heaters (see below). Things that behave differently:

- **Charging reduction when over the kWh goal** now uses the correct amount: previously a reduction request made the chargers drop straight to their minimum amps, now they are lowered by the amps actually needed.
- **Charging queue priority** is now actually applied to the queue order.
- **The per-minute check runs at second 5** (not second 0) and charger reduction is skipped in minute 0 if the accumulated consumption sensor has not reset yet.
- **Stale accumulated sensor**: `reload_config_entry` is called at most every 15 minutes.
- **Heater power is set with `power` (watts) and no longer learned.** Add `power:` with the rated watts to every `climate`, `heater_switches` and `climate_commander` entry. **Action needed:** a WARNING at startup lists the heaters without it. Without `power` the stored value is kept (or 300 W for a climate, 1000 W for a switch when nothing is stored); from 1.1.0 the default is always used. Why: learning only ever went up, and until 1.0.5 it stored the sum of several heaters running at the same time, so stored values can be far too high (a 2 kW water heater stored as 6.7 kW). The value is used for the charge plan after save periods, the total heater power, solar overproduction, and as consumption for heaters without a consumption sensor.
- **Json storage** is written atomically, also after learning idle consumption and high usage, and an unreadable file is renamed to `*.corrupt-<time>.json` and the app starts fresh instead of failing to start.
- **Price app not ready**: if ElectricalPriceCalc has no prices yet at startup the app uses 1 hour slots and retries (for `pricearea`, the price fetch runs in the background). If `electricalPriceApp` cannot be found the app logs an error and stops.
- **Config is validated**: unknown keys are ignored, but invalid values are logged at ERROR and the app does not start. `options` is optional; `notify_receiver` can be a single name or a list.
- `get_instance()` and the singleton are removed.
- **Battery size learning** now subtracts percent from percent and kWh from kWh (it used to mix the two), so learned `battery_size` values will move a little over the next sessions.
- **Links between cars and chargers are one-to-one**: linking a car to a charger detaches any other car from that charger. A guest car switched on while a Tesla is linked to the Easee detaches the Tesla cleanly. Leftover `guest_...` queue entries are removed at startup.
- **Cars and chargers, behaviour changes**:
  - A car without a charger link is now read from its own sensor, so a Tesla that reports `NoPower` is linked to the Easee (when the Easee is `awaiting_start`) instead of being bound to its own wall connector. A Tesla charging on its own wall connector outside the planned hours is now seen (and stopped) even if it was unlinked.
  - Easee in `ready_to_charge`: the first 10 `resume` commands are sent every minute as before, then every 10 minutes with one warning and one notification.
  - Easee current sensor reading 0 while charging no longer lowers the stored amps for the first 3 minutes.
  - `WAKE_UP` is sent to a sleeping Tesla when its data is older than 12 minutes (it used to be sent only when the data was fresh). Set `wake_when_stale: false` on a car to turn this off.
  - **`wake_when_stale` and `unlink_grace_minutes` are checked**: `wake_when_stale: "false"` (a string) used to be read as true, and an `unlink_grace_minutes` that is not a number stopped the app at startup. Now `true`/`false`, `yes`/`no`, `on`/`off` and `1`/`0` are read as booleans and a number in quotes as a number. Any other value is logged at ERROR with the key, and the default is used (`wake_when_stale` true, `unlink_grace_minutes` 12). A key with no value (`wake_when_stale:`) also gives the default; it used to give false / 0.
  - **A car under `cars:` can be linked to an Easee.** Such a car has no charging state of its own, so it never reports `NoPower` and was never linked: the Easee paused every session. Now it is linked when the Easee is `awaiting_start`, the car is home, its plug sensor (`charger_sensor`) is `on` and it is not charging on its own charger, on data newer than the cable event as for a Tesla, and only when it is the one car that matches. With two such cars plugged in, nothing is linked (the Easee is paused as before). A Tesla that reports `NoPower` still wins: the plug sensor counts only when no car matches on `NoPower`. A car under `cars:` without `charger_sensor` can not be linked; use the guest switch, and the warning of the paused Easee names that car. When the Easee has been disconnected for `guest_remove_after_minutes`, the plug sensor of such a car also decides whether it was moved to its own charger (`on`, it keeps its plan) or unplugged (`off`).
  - **A car under `cars:` that is linked to an Easee gets the guest notification**, once per link and naming the car: **Charge <car> Now**, and **Input expected kWh to charge** when the car does not have both `charge_limit` and `battery_sensor` (with both, the app works out the kWh itself and only "Charge now" is offered). The kWh answer is used for this charge only, while the car stays linked to that Easee; it does not change the learned `max_kWh_charged` or battery size. "Charge now" starts the Easee at once. A reply reaches only the car the notification was sent for, and only while it is still linked to that Easee; otherwise it is ignored with an INFO line. After a restart with the session still running (the saved link, or the car's entry in the charge queue) no new notification is sent and the kWh is taken from the charge queue. Teslas get no notification, and the guest notification is unchanged. Each such link writes one INFO line with the raw plug sensor state.
  - **Unlink grace for Tesla (new optional `unlink_grace_minutes`, default 12 for Tesla cars, 0 = old behaviour)**: when a Tesla linked to an external charger (Easee) reports a state that differs from the charger, the link is no longer dropped at once. The app waits `unlink_grace_minutes`, then reads the car again and unlinks only if it still differs (a missing/`unavailable` value keeps the link). Cloud data from a sleeping Tesla is often old or wrong, and the Easee is the real sensor; real unplugs are still caught by the Easee's own `disconnected` handling. 12 matches the 11 minute default fetch interval of the Tesla integration; raise it if you slow the integration down. **Nothing to do** unless you want another value: `unlink_grace_minutes: 0` on a car restores immediate unlinking.
  - **Which car is on the Easee is checked on fresh data (two or more cars)**: when the Easee goes to `awaiting_start`, the cars that are home and not charging are asked for new data (a sleeping Tesla is woken with `WAKE_UP`, unless `wake_when_stale: false`, and the force data update button is pressed). A car is linked only when it is the only one that still reports `NoPower` on data newer than that moment. The app checks every 30 seconds for up to 4 minutes, then uses the cached data. With two cars that both still report `NoPower` nothing is linked (before, the first car in the list won). A new round of wake-ups starts at most every 10 minutes per charger. With one car nothing changes.
  - **A finished charger no longer removes a car that still reports charging**: when the Easee says `completed` but the car's own data (a Tesla can be up to ~11 minutes late) still says Charging, Stopped or NoPower, the car stays in the charge queue until the car itself reports Complete. This stops the hourly re-plan from queuing the car again from its old battery value and sending a second "Charge below" notification. A car without a state of its own, or one that already says Complete or Disconnected, is handled as before.
  - The per-minute wake-up (`wakeMeUp`) for a Tesla linked to its own charger that reports `NoPower` now runs only when it is time to charge for that car (or for solar charging); it used to run every minute as long as the car was in the charging list.
  - **Fire alarm (`MODE_CHANGE` `fire`)**: every charger is now checked on its own state, with or without a linked car, and also when the car's cloud data is late, the car has `charge_now` on or it reports the cable out. An Easee that is charging or `ready_to_charge` is paused and a home car charging on its own charger is stopped. The stop is repeated every minute while charging goes on. Start commands that are running end at once, and a charger that starts after the alarm is stopped again.
  - **A car that is not home gets no commands**: no start, stop, ampere or charge limit commands and no wake-up, also during a fire alarm (it may be fast charging somewhere else). An Easee can always be stopped. If the location of a car is `unavailable` or `unknown`, it gets no stop and no wake-up (one WARNING during a fire alarm); the start loop still runs, because it also wakes the car.
  - **A Tesla no longer jumps from the Easee to its own charger** when it reports `Stopped`. A linked car stays linked until the `unlink_grace_minutes` check or the Easee disconnect check ends the link. The car then goes to its own charger if it is plugged in there.
  - **Easee `ready_to_charge` matches a car that reports `Stopped` or `NoPower`**, so a Tesla stopped in the car app on a live Easee stays linked. A new link to the Easee still needs `awaiting_start` and a car that reports `NoPower` (a car under `cars:`: its plug sensor, see above).
  - **A car on its own charger that reports `NoPower` keeps that link** while the app checks whether it is on a free Easee. It is moved only when the check finds it.
  - **An Easee no longer keeps charging with no car linked**: this is checked every minute and at each status change. An `unavailable` status does not count, and a guest session is a linked car. The Easee is paused, with one WARNING in the log and no notification; the pause is checked every minute and sent at most 5 times. The car is linked as usual in `awaiting_start`, which normally happens after the pause (a Tesla when it reports `NoPower`, a car under `cars:` when its plug sensor is `on`), and then charges by its plan. With a cable in and no car linked, the app looks for the car every minute (wake-ups stay at one round per 10 minutes, for cars at home). Charging an Easee from outside the app with no car linked is not supported: it is paused too. There is no option to turn this off. Use the guest switch for a car the app does not know.
  - **Unplugged from the Easee before the planned start**: after `guest_remove_after_minutes` the car is removed from the charge queue (the charge plan used to stay until its planned start). A car that already reports `Stopped` or `Charging` was moved to its own charger and keeps its plan.
  - **Battery level unreadable while the cable is in**: the last level read since the cable was connected is used. Before, the app assumed 10%, which planned almost a full charge. With no level read since the cable was connected (after a restart) it still assumed 10% until 1.1.0, which keeps the stored kWh to charge.
  - **Unreadable `data_last_update_time`** no longer counts as fresh data for the link check; the wait still ends after 4 minutes.
  - **An unreadable sensor no longer stops the app or the per-minute check**: session energy, `finishByHour` and charge limit helpers that are `unavailable` keep the last value, and a missing or `unavailable` `software_update` means no update is running. Listeners are no longer set on keys that are not configured.
  - **Wrong or missing names are logged**: a `notify_app` that is not found gives an ERROR, an Easee without an `id` attribute gives an ERROR and uses the charger name as id, and a `tesla` or `easee` entry without a name is skipped with a WARNING.
  - **Easee minimum ampere** goes back from 11 to 6 when the charger is no longer locked to 3 phases.
  - **Guest cars** now learn the highest ampere they accept from the Easee (`limited_by_car`), for that session only. An `unavailable` guest switch no longer ends the guest's kWh estimate.
- **`low_price_max_continuous_hours` works again** (climate/heaters only, optional). The README has described it for a long time, but the setting was read and never used: spend hours always used the 3 lowest hours of the day. It now replaces that fixed 3. **Nothing to do in the default case**: without the key the behaviour is as before (3). If you already have the key in your YAML, its value is used from now on, so a value other than 3 changes the number of spend hours. Needs [ElectricalPriceCalc](https://github.com/Pythm/ElectricalPriceCalc) 0.1.8 or later; without the key an older ElectricalPriceCalc still works. With the key and an older ElectricalPriceCalc, one WARNING per app asks you to update ElectricalPriceCalc to 0.1.8, and the spend hours use its default of 3 until then (before, the heater's price run failed with a TypeError every time).
- **Guest car on the Easee** is handled by one class (`guest.py`): the guest id is now stable (`guest_<charger id>`), a guest switch that is already on when AppDaemon restarts recreates the guest, the teardown (queue, solar list, links, timers, Easee pause, switch off) runs once and in a fixed order, and guest sessions no longer raise `max_kWh_charged`. A warning and notification is sent if the guest switch is turned on while a Tesla is linked to the Easee. New optional `guest_remove_after_minutes` (default 12) sets how long the Easee may stay disconnected before the guest is removed.
- **New: `climate_commander`** (optional). Climates can now be controlled by [ClimateCommander](https://github.com/Pythm/ad-ClimateCommander) 1.4.0 or later: ElectricalManagement decides save / spend / overconsumption from prices and consumption, ClimateCommander turns that into a setpoint (heaters with an outdoor-temperature table, and HVAC with a fixed indoor temperature, also in cool mode). See [Climates controlled by ClimateCommander](#️-climates-controlled-by-climatecommander-climate_commander). **Nothing to do** if you keep `climate:`.
- **`climate:` is deprecated** (a WARNING is logged at startup). It still works unchanged. Move the climate to a ClimateCommander app when convenient; the learned consumption data is kept because it is stored under the entity id.
- **`temperatures` table boundary**: an entry now applies from its `out` value and up, as documented. Before, an outdoor temperature of exactly `7.0` used the entry below `out: 7`. Only exact readings change.
- **Expected heater consumption after a save period** (used for the charge plan) now looks up the learned data by hours off. It used minutes, so it always used the longest-off data. Charge time estimates after save periods change.
- **Fire alarm**: `false-alarm` turns on only the climates and switches that ElectricalManagement turned off for the fire (before, every climate was turned on, also ones that were off). Heaters and switches now stay off until `false-alarm`; before, the periodic runner could turn a switch on again during the fire.
- **Heaters (`climate:`) and switches (`heater_switches:`), behaviour changes.** Nothing to do in the default case; the list is what a running instance will notice:
  - **`climate:` manages hvac mode `heat` only.** A climate in `cool`, `fan_only`, `dry`, `auto` or `heat_cool` gets no commands from this app at all (one WARNING per entity at the first attempt). Use a [ClimateCommander](https://github.com/Pythm/ad-ClimateCommander) app for those. `off` is handled as before.
  - **Unavailable climate or switch**: while the entity is `unavailable` or `unknown` no `set_temperature`, `turn_on` or `turn_off` is sent (one INFO line when it goes away and one when it is back). Before, the setpoint was re-sent and an unavailable switch was turned on every tick.
  - **Window temperature correction is capped at 3 degrees**, the same cap as the indoor-sensor correction, and the cap applies to the sum of the two. Example: target 23, `window_offset` -3, window sensor 35: the setpoint goes 3 down (to 20). Before, it went 15 down and ended at the vacation / minimum floor.
  - **An offline window temperature sensor** no longer lowers the setpoint: it is treated as exactly at the threshold (`target_indoor_temp + window_offset`). Before, it was compared against the heater target, which lowered the setpoint by the difference between the heater target and the indoor target.
  - **Setpoint only sent when it changes**: the new target is rounded to 0.5 before it is compared with the heater's setpoint. A target of 22.3 with the heater at 22.5 is no longer re-sent every 15 minutes. A setpoint changed by hand is still overwritten at the next run, as before.
  - **Rounding is half up, and the floors come after it**: 22.25 is sent as 22.5 and 22.75 as 23.0 (Python's `round` gave 22.0 and 23.0). The vacation temperature and the climate's `min_temp` are applied after the rounding and sent as they are: a vacation temperature of 13.2 is sent as 13.2, not 13.0.
  - **Spend periods apply at once**: when the price run at 13:01 (retried until tomorrow's prices arrive) or after a restart finds a spend period that already covers now, the +1 is sent right away instead of at the next 15 minute run.
  - **Fallback temperature when nothing is configured**: a climate without `save_temp`, `save_temp_offset`, `vacation_temp` or `save` / `vacation` in `temperatures` now uses the climate's own `min_temp` attribute (5 if the entity has none) where it used a fixed 10. The same fallback is used when the heater's setpoint cannot be read during an overconsumption reduce.
  - **Vacation end** sends `hvac_mode: heat` only to a climate that this app turned off (`vacation_keep_off` or the fire alarm). A climate you turned off by hand before leaving stays off. After an AppDaemon restart during vacation, an `off` climate with `vacation_keep_off` counts as turned off by the app.
  - **Window open while the main app reduces the heater**: closing the window no longer clears the overconsumption reduction. The heater is restored when the main app releases it (within minutes), as for any reduced heater. Without a reduction, closing the window restores the normal temperature as before.
  - **"Window open" notification without an indoor temperature** (no `indoor_sensor_temp` and the climate reports no `current_temperature`) is sent without the figure; it used to print -50.
  - **`windowsensors` on a `heater_switches` entry is ignored** (one WARNING at startup). Before, an open window turned the switch off.
  - **`turn_back_on_after` is respected by the slot runner.** After the finished-appliance turn-off the switch stays off until `turn_back_on_after` seconds have passed, or until someone turns it on. With `0` the app never turns it on again. Before, the hourly runner turned every switch on again at the next full hour.
  - **`notify_when_finished` works without a turn-off window**: the notification is sent whenever the key is on; the automatic turn-off needs both `turn_off_after` and `turn_off_before`.
  - **No false "Consumption finished"**: after a fire alarm turned the switch off, and after the consumption sensor was `unavailable` in the middle of a program (a sensor that comes back low does not count as finished).
  - **Consumption measurement after a save period that ends inside a `daytime_savings` window** (nobody home) now starts 3 minutes after the daytime window ends, with the hours off counted from the start of the reduction. Before, it started 3 minutes after the save period while the heater was still reduced, so the learned value was wrong. A window that crosses midnight and ends tomorrow is measured as before.
  - **Consumption registered once**: the 20 minute check after a save period no longer registers a second sample when the consumption listener already did.
  - **Heaters without a consumption sensor that are `off`** count as 0 W in the overconsumption logic (before: their `power`), so an off boiler is not "reduced" and its watts are not added to what can be turned back on.
  - **Saved `vacation` is no longer repaired** (replaced in 1.1.0: the YAML decides `vacation` at every start, see v1.1.0). In 1.0.5 a persisted heater with `vacation: false` or `null` and no `vacation` key in the YAML kept that value.
- **Charge plan text and notification**: `infotext` now names the cars and their times, for example `Car A, Car B 01:00-04:00; Car C 04:00-06:00`, with all cars that share a window listed together. A car on a fixed price shows as `Charge below 0.8: Car A`, a queued car with no window yet as `Car A, Car B waiting for prices`, and with no car in the queue the text is `No planned charging`. A window that starts a day or more ahead gets the weekday in front. The text follows the plan when a car finishes or a window ends. It is cut with `…` at 255 characters or at the helper's own `max`: a new `input_text` allows 100, and raising its maximum in Home Assistant gives room for more cars. **The notification to `notify_receiver` no longer needs `infotext`.** It is sent when a plan is new or changed: not when a re-plan gives the same plan, not after a restart, not when a car has finished, and not for `waiting for prices` or `No planned charging`.
- **`charge_now` helper is turned off by the app** when charging is complete or the cable is out. It stayed on before unless something else turned it off. An automation that also turns it off does no harm.
- **Charging windows are merged only for cars that really overlap.** Two cars with separate windows used to be merged, which could move the second car's window. **Charge plans may change slightly** when several cars are queued.
- **Between 06:00 and 15:00 without tomorrow's prices**: a car that has been plugged in since before 06:00 keeps its charging window, running or still ahead, also when it is planned again or when another car plugs in. Before, the window could be lost and a charging car stopped. A car with something left to charge that is already charging is no longer stopped because ElectricalPriceCalc has no window to give; it can still be stopped for other reasons, such as its own window having ended. A car plugged in during that time gets its window when tomorrow's prices arrive (normally just after 13:00), and as before it can charge on a low price until then (from 1.1.0 between 06:00 and 15:00, before between 09:00 and 14:00). 06:00 to 15:00 are the times ElectricalPriceCalc gives no window, and the two apps must agree on them.
- **A wrong value in the YAML for something already saved** is now ignored with a WARNING, and the saved value stays. Before, it could get the whole json file moved aside at the next start, losing what the app had learned. Values that can be converted are converted, so `'8'` is read as `8`.
- **`consumptionSensor` added to an existing heater** now takes effect at the next start. Before, the sensor was stored but not read.
- **Queue entries for cars that are no longer configured** are removed at startup with an INFO line. Guest entries follow their own rule. Nothing is removed while a car has no real id yet because its integration has not loaded.
- **Several instances work side by side**: each app has its own list of cars and chargers. Before, the second instance wiped the list of the first. Give each instance its own `json_path`, since they otherwise share one file.
- **`charge_below_price` with several cars**: a heater save period now gives way when any car is below its price. Before, only the first such car in the queue was looked at.
- **Smaller fixes**: `json_path` in a folder that does not exist yet is created. A switch starts with the stored outdoor temperature, as climates do, instead of 10. Scattered `unavailable` readings of `accumulated_consumption_current_hour` no longer add up to a reload; it takes more than 15 in a row. Idle consumption above the hourly cap, or a stored heater consumption above the total `power`, no longer gives a wrong charge time estimate.

---

### **v1.0.2** – “away” → “vacation”

Renamed the **away** temperature mode to **vacation**:

| Old name | New name | Reason |
|----------|----------|--------|
| `away`   | `vacation` | Keeps terminology consistent and matches the word we actually use for the same concept |

> ⚠️ **If you’re still using the old `away` or `away_temp` key it will be ignored.**  
> Update your config to avoid unexpected behaviour.

---

#### Setting a global vacation temperature

You can set a single temperature that will use the offset from out temp:

```yaml
vacation_temp: 13
temperatures:
  - out:  3
    offset: 0.5
  - out:  7
    offset: 0
  - out: 10
    offset: -1
```

Or you can define a vacation temp for each outdoor temperature to gain more control:
```yaml
      temperatures:
        - out: -4
          normal: 20
          save: 13
          vacation: 14
```


### **1.0.0** - A complete rewrite
Please update all configurations in the breaking change upgrading to version 1.0.0 or later from earlier versions.

- **Calculation of electricityprice**
As of release 1.0.0, the calculations for electricity prices are now handled by another app. Please install the [ElectricalPriceCalc](https://github.com/Pythm/ElectricalPriceCalc) version 0.1.6 or later (0.1.8 or later if you use `low_price_max_continuous_hours`). Configure the ElectricalPriceCalc app and add it to `ElectricalManagement` with `electricalPriceApp` like this:

```yaml
electricalPriceApp: electricalPriceCalc # name of the app
```

The separation is to make it easier to maintain and continue development and creates posibilities to use the price calculations in other apps as well. There are some big changes under the hood, such as support for Nordpool prices every 15 minutes, and datetime objects are now timezone aware.

- **Spelling Correction**
Changed `notify_reciever` → `notify_receiver`.

- **Json Storage**
A json file will be created in `{self.AD.config_dir}/persistent/electricity/` or your defined location using the `json_path` in configuration.
The persistent data will be updated with key data and configuration of your entities.

Please use a new location or backup and delete your old json file upgrading from pre 1.0 or a beta version.

- **Definig climate and heater switches**
Defining climate and heater_switches can now only be done with the entity, not a name. Configuration with name could potentially find wrong sensors.

- **Weather sensors**
Electrical Management app is fully relying on the [ad‑Weather](https://github.com/Pythm/ad-Weather) app for weather data. No configuration for weather sensors in app anymore.
---

## 📱 Supported Platforms

This app is designed to work with:

- [AppDaemon](https://github.com/AppDaemon/appdaemon)
- [Home Assistant](https://www.home-assistant.io/)

Home Assistant is a popular open-source home automation platform that offers a wide range of features and integrations with various smart home devices. If you're not already using Home Assistant, I recommend checking it out.

AppDaemon is a loosely coupled, multi-threaded, sandboxed Python execution environment for writing automation apps for various types of home automation software, including Home Assistant and MQTT.

---

## 📊 How Does It Work?

The app calculates the optimal charging time for your electric car based on your historical electricity consumption. It considers factors like weather conditions, current rates, and future prices.

For heating sources and hot water boilers, the app uses similar calculations to determine when to turn them on/off/up/down based on the lowest possible electricity rates, while still ensuring comfort needs are met.

The app can also continuously monitors your energy consumption and adjusts accordingly, helping you stay within grid tariffs.

---

### 🔔 Tips & Notes

> [!TIP]  
> I use sensors from Tibber Pulse connected to HAN port. Check out https://tibber.com/ If you're interested in changing your electricity provider to Tibber, you can ask me for a invite link to get a startup bonus.

> [!NOTE]  
> Max usage limit `max_kwh_goal` is developed according to the calculation that Norwegian Energy providers base their grid tariffs on. We pay extra for the average of the 3 highest peak loads in steps of 5-10 kWh, 10-15 kWh, etc. This should be adaptable to other tariffs with some modifications.

If you have solar or other electricity production, add a production sensor `power_production` (W) and an accumulated production sensor `accumulated_production_current_hour` (kWh this hour). The app will try to charge any cars with surplus production. If all cars have reached their preferred charge limit, it will try to spend extra on heating. The calculations also support one consumption sensor with negative numbers for production.

> [!NOTE]  
> I do not have solar panels installed and this feature is only tested with manual input of test data. Please consider this untested and report any unexpected behavior.

---

## 📦 Dependencies

You'll need to clone and configure:
- [ElectricalPriceCalc](https://github.com/Pythm/ElectricalPriceCalc)
- [ad‑Weather](https://github.com/Pythm/ad-Weather)

You only need the following optional components if they are configured in your setup. Currently supported directly in app:

- Tesla Custom Integration: [Tesla integration](https://github.com/alandtse/tesla)
- Easee EV charger component for Home Assistant: [Easee EV Charger integration](https://github.com/nordicopen/easee_hass)

---

## 📦 Installation and Configuration

1. `git clone` into your [AppDaemon](https://appdaemon.readthedocs.io/en/latest/) `apps` directory.
2. Add configuration to a `.yaml` or `.toml` file to enable the `ElectricalManagement` module.

Example startup configuration with suggested values:

```yaml
electricity:
  module: electricalManagement
  class: ElectricalUsage
  electricalPriceApp: electricalPriceCalc # Your ElectricalPriceCalc app
```

---

### 🗂️ Json Storage

A json file will be created in `{self.AD.config_dir}/persistent/electricity/` or your defined location using the `json_path` in configuration.
The persistent data will be updated with key data and configuration of your entities.

> [!TIP]  
> You can check the json file for automatically found sensors for cars, chargers and heaters. The json is written during shutdown, at 14.30 and after the app has learned something new (idle consumption, high usage, heater consumption). `json_path` is the full path of the file, for example `/conf/persistent/electricity/electricalmanagement.json`.
---

### 🔌 Grid tariffs

Provide a consumption sensor `power_consumption` and an accumulated consumption per hour sensor `accumulated_consumption_current_hour` to calculate and adjust electricity usage.

> [!IMPORTANT]  
> `accumulated_consumption_current_hour` is a kWh sensor that resets to zero every hour.

Set a maximum kWh limit using `max_kwh_goal` and define a `buffer`. Buffer size depends on how much of your electricity usage is controllable, and how strict you set your max kWh usage. It defaults to 0.4 as it should be a good starting point. The top three hours is stored under `topUsage` in the json file.

> [!IMPORTANT]  
> The maximum usage limit per hour, `max_kwh_goal`, is by default 15 kWh. If the average of the 3 highest consumption hours exceeds this limit, it will increase by 5 kWh. If the limit is set too low, it may reduce heating, turn off switches, and change the charge current. Please define a proper value for `max_kwh_goal` according to your normal electricity usage.

```yaml
  power_consumption: sensor.power_home
  accumulated_consumption_current_hour: sensor.accumulated_consumption_current_hour_home
  max_kwh_goal: 15
  buffer: 0.4
```

If your grid tariff steps differ through the year, give `max_kwh_goal` one value per month instead of one number. All months 1-12 are required, and the cap goes back to the goal of the new month on the first run of each month:

```yaml
  max_kwh_goal:
    1: 15
    2: 15
    3: 15
    4: 10
    5: 10
    6: 10
    7: 10
    8: 10
    9: 10
    10: 10
    11: 15
    12: 15
```

### 🏖️ Setting Vacation Mode

Set a main `vacation` switch to lower temperature when away. This can be configured/overridden individually for each climate/switch entity if you are controlling multiple apartments, etc.

```yaml
  vacation: input_boolean.vacation
```

Without `vacation`, `input_boolean.vacation` is used if it exists. `away_state` is an older name for the same key; if both are set, `away_state` wins.

---

### 📌 Defining options

#### 🔌 Reducing Consumption to Stay Below Max kWh Goal

The app checks power consumptions and reacts to prevent using more than defined with `max_kwh_goal`. It lowers the charging speed on car(s) currently charging by the amps needed, at most down to the charger's minimum, before turning down heater_switches and climate entities. If it is still going over the app can pause charging if `pause_charging` is configured under `options`.


#### 📢 Notifications and Information

Receive notifications about charge time to your devices with `notify_receiver`. It will also notify if you left a window open and it is getting cold, or if it is getting quite hot and the window is closed if you configure windows with heaters.

You can also create and configure an Home Assistant input_text with `infotext` to display currently planned charge time in Home Assistant or some external displays. The text names the cars and their times, for example `Car A, Car B 01:00-04:00`. A new input_text holds 100 characters; set its maximum to 255 if you have several cars. The notifications work with or without it.

Running multiple ElectricalManagement instances? Configure a home_name so you know where the notifications comes from, and give each instance its own `json_path`.

```yaml
  notify_receiver:
    - mobile_app_yourphone
    - mobile_app_yourotherphone
  home_name: home
  infotext: input_text.information
  options:
    - notify_overconsumption
    - pause_charging
```

> [!TIP]  
> Long press notifications for options

**With `notify_mobiles`** from [Pythm_AppdaemonApps](https://github.com/Pythm/Pythm_AppdaemonApps#notify_mobiles) you define each person once, and messages can wait for the morning. `notify_receiver` (and `recipient` on a heater) then holds the **person labels** from `recipients` in `notify_mobiles`, not phone service names:

```yaml
electricity:
  module: electricalManagement
  class: ElectricalUsage
  dependencies:
    - electricalPriceCalc
    - notify_mobiles
  electricalPriceApp: electricalPriceCalc
  notify_app: notify_mobiles
  notify_receiver:
    - Me
```

Only add `notify_mobiles` to `dependencies` when that app exists in your configuration. Otherwise this app does not start, and there may be no error in the log.

You can also configure `electricalManagement` to use your own Notification app instead with `notify_app`. You'll need to have a function in your app to receive. App sends one call with kwargs: message, message_title, message_recipient, and also_if_not_home. Data might contain tag to replace old notifications. Some notifications also have `deliver`, `critical`, `only_when_away`, `wait_until_home` or `max_wait_hours`, which your app can use or ignore. More kwargs can be added later or on request, so keep `**kwargs` in the function.

```python
def send_notification(self, **kwargs) -> None:
    """Sends notification to recipients via Home Assistant notification.
    """
    message: str = kwargs['message']
    message_title: str = kwargs.get('message_title', 'Home Assistant')
    message_recipient: list = kwargs.get('message_recipient') or []
    also_if_not_home: bool = kwargs.get('also_if_not_home', False)
    data: dict = kwargs.get('data', {})
    for re in message_recipient:
        self.ADapi.call_service(f'notify/{re}',
            title = message_title,
            message = message,
            data = data,
            namespace = self.namespace
        )
```

If you use your own app the notify_overconsumption will only notify you when home. To also receive notifications when away use `notify_overconsumption_also_when_away`

##### When a notification is sent

With `notify_app` set to `notify_mobiles` 0.4.0 or later, these notifications do not come in the night. `notify_mobiles` decides when the night ends and when the daytime starts (`daytime_start`), see [Set up: hold messages at night](https://github.com/Pythm/Pythm_AppdaemonApps#set-up-hold-messages-at-night).

| Notification | Sent |
|---|---|
| New or changed charge plan | not in the night, but when it ends |
| Program finished on a switch | not in the night, but when it ends. Can be changed with [`program_finished`](#notify-when-a-program-is-finished-dryer-washing-machine) |
| Max kWh usage raised | in the daytime |
| All others | at once |

A newer charge plan replaces the one that waits. A plan made in the night is told when the night ends, and the charging can be over by then; `infotext` always shows the current plan. The built-in notifications (no `notify_app`) are always sent at once.

#### 🚨 Charge error notification

Add `notify_charge_error` under `options` to get a **critical** notification (it makes a sound also on a muted phone, if the phone allows it) when a car that should charge does not start. The app keeps sending start commands as before; when the car has still not started after `charge_error_minutes` (default 30) of start commands, while it is home with the cable in, `notify_receiver` gets *"<car> is not charging ... Try to unplug the cable and plug it in again."* Cars that report when their data was last updated (Tesla `data_last_update_time`) must also have sent new data after the first start command. One notification per failure. With `notify_mobiles` only people who are home get it. A pause in the start commands (the charging time ended, the hourly cap is reached) sends nothing. Guest cars are left out.

```yaml
  options:
    - notify_charge_error
  tesla:
    - car: nameOfCar
      charge_error_minutes: 30   # optional, every car entry; at least two data updates of the car
```

The critical keys are added to `data` for the Home Assistant Companion app: `push` with `interruption-level: critical` and a critical sound (iOS), and `ttl: 0`, `priority: high`, `channel: alarm_stream` (Android). What each phone must allow, and how to test it: [Set up: critical notifications](https://github.com/Pythm/Pythm_AppdaemonApps#set-up-critical-notifications). With a notify group as receiver in `notify_mobiles`, set `companion_app: true` on it. Your own `notify_app` receives them in `data` and must pass `data` on to the notify service. It also gets `critical=True`.

**Agent gateway (optional).** With `agent_gateway: <app name>` the app asks that app, [ad-AgentGateway](https://github.com/Pythm/ad-AgentGateway), (used like `notify_app`) to decide, where a decision can use an AI agent. Everything else, including all other notifications, works as before without it. The app calls `request(source, kind, context, choices, default, callback)` on the gateway: for a charge error `kind` is `charge_error`, `choices` are `notify_critical`, `notify_normal` and `skip`, `default` is `notify_critical`, and `context` holds the car facts (car, charger, states, minutes trying, battery level, kWh to charge, finish-by hour) and the proposed `message`. The gateway calls `callback(decision, extra)` once; `extra` may hold a new `message` and a `reason`. This app then acts itself: it sends with its own `notify_app`, or logs the skip. A decision that was not offered counts as the default. When the named app is not running or `request` fails, the default is used at once with a WARNING; when the gateway never calls back, the default is used after 20 minutes. Put the gateway app in `dependencies`. What the agent should look at first, for example your calendar, is something you tell the agent itself.

```yaml
  agent_gateway: agent_gateway          # optional, the name of the gateway app
```

---

### 🌤️ Weather Sensors

The app is relying on the [ad‑Weather](https://github.com/Pythm/ad-Weather) app for weather data:

- It consolidates all your weather sensors into a single app.  
- It **publishes events** that other apps (like ElectricalManagement) can use.

ElectricalManagement relies on the outside temperature to log and calculate electricity usage. Climate entities set heating based on the outside temperature.

In addition you can define a rain amount `rain_level` (Defaults to 3) and wind speed `anemometer_speed` (Defaults to 40) to increase heating in the climate entities.

---

### 🧭 Namespace

A key feature of Appdaemon is the ability to define custom namespaces. Visit the [Appdaemon documentation](https://appdaemon.readthedocs.io/en/latest/CONFIGURE.html#) for more information.

If you have not configured any namespace for your HASS plugin in your `appdaemon.yaml` file, you can safely ignore namespaces.

> [!IMPORTANT]  
> As of version 0.1.5 you can set a namespace for heater/climate and charging entities with `main_namespace` if you have defined a custom HASS namespace. You can then configure the `namespace` in every charger and heater/climate that belongs to Home Assistant instances with another custom namespace if you are running multiple Home Assistant instances at home.

> :bulb: **TIP**  
> The app is designed to control electricity usage at your primary residence and will only adjust charging amps on chargers/cars that are within your home location. If you want to manage electricity consumption in other locations, I recommend setting up a separate Home Assistant and AppDaemon instance for each location.

---

### 🔄 Mode Change Events

This app listens to event `"MODE_CHANGE"` in Home Assistant. It reacts to mode `"fire"` by turning off all heaters and stopping charging, and `"false-alarm"` to revert back to normal operations.

> The use of events in Appdaemon and Home Assistant is well documented in [Appdaemon docs - Events](https://appdaemon.readthedocs.io/en/latest/APPGUIDE.html#events)

To set mode from another Appdaemon app simply use:

```python
self.fire_event("MODE_CHANGE", mode = 'your_mode_name')
```

> [!TIP]
> `ElectricalManagement` now supports the same translation on Modes as Lightwand. Check out the documentation for Lightwand in the [translation section](https://github.com/Pythm/ad-Lightwand?tab=readme-ov-file#-translating-or-changing-modes) to listen for another event than `"MODE_CHANGE"` or use your own names for the pre defined mode names and change `"fire"` and `"false-alarm"` to comply with rest of your smart home. To adopt the translation, configure the `ModeTranslation` app that comes with Lightwand 2.3.0 and add `dependencies: mode_translation` to `ElectricalManagement`, so the names are loaded before this app starts (older Lightwand versions: one Lightwand room app configured with the translation settings). Without Lightwand installed the English names are used.

---


## 🔋 Charging

The app calculates electric vehicle (EV) charging time based on the State of Charge (SOC), battery size, and outside temperature.

> [!NOTE]  
> If you have other high electricity consumption in combination with a low limit, it may reduce charging down to the minimum allowed by the charger, or even stop charging if you configure with option `pause_charging`. This could result in unfinished charging if the limit is too low or consumption is too high during the calculated charge time.

The app supports controlling Tesla vehicles directly and via Easee wall chargers. There is also a possibility to configure your car with sensors.

---

#### 🔌 Customizing strict charging

The app calculates the optimal charging price and schedule based on data from [ElectricalPriceCalc](https://github.com/Pythm/ElectricalPriceCalc), ensuring a coherent time frame from start to finish. Vehicles will charge when the price is cheaper than the calculated rate. Additionally, you can customize the charging behavior by specifying a price difference between the calculated charging period with `startBeforePrice` (default 0.01) to start earlier if prices are still low, ensuring enough time to charge even with limited data for maximum kWh usage per hour. You can also force stop charging with `stopAtPriceIncrease` (default 0.3) if the charging isn't completed within the calculated time.

```yaml
  startBeforePrice: 0.01
  stopAtPriceIncrease: 0.3
```
---

#### 🔌 Setting a fixed charge price

Instead of calculating the optimal charging time, you can set a fixed price threshold for each car. When the current electricity price is below this value the car will charge. This is useful when you have a stable rate such as “Norgespris”, enabling cheaper night‑time charging.
```yaml
  charge_below_price: 0.8
```

---

### 🛠️ Configuration for Chargers

#### Home Assistant Helpers

Create Home Assistant helpers to manage charging:

1. **Guest Function**: There is a `guest` function defined with an `input_boolean` on chargers. This allows guests to charge. You will need to set up a phone to receive nofication and long press the received notification to select either charge now, or input estimated kWh to charge. When the guest switch is turned on the expected kWh starts at the value last entered for that charger (5 kWh the first time after AppDaemon starts), and a new value from the notification replaces it. On an Easee the guest session ends by itself after the charger has been disconnected for `guest_remove_after_minutes`. On a car under `cars:` there is no such timer, so the session ends when you turn the switch off.

#### Saved charger values do not change

For a Tesla or an Easee, `guest`, `min_ampere`, `maxChargerAmpere`, `volts` and `phases` are read from the YAML only the first time the charger is saved in the json file. After that the saved values are used and a new value in the YAML has no effect. This is on purpose: the Tesla integration can report wrong values, so what the app has found must not be overwritten at a later start. It also fits identical chargers, which need no separate values.

To change one of them, stop the app, delete that charger's entry under `charger` in the json file (see `json_path`), and start the app again. The entry is then created from the YAML, and what the app had found for that charger starts over.

---

### 🚘 Easee Chargers

> [!IMPORTANT]  
> Locking Easee charger to 3-phase IT net (230V) requires a minimum of 11A to charge. The app reads the phase mode (`config_phaseMode` on the status sensor): in 3-phase mode it keeps at least 11A, otherwise it can turn charging down to 6A.

> [!NOTE]  
> Note that not all sensors are activated by default in the Easee integration. Please ensure you activate all relevant sensors to enable the full functionality of the app.

The Easee integration automatically detects wall charger information if its sensor names are in English; simply provide the name of your Easee using the `charger` option. If your sensors have names in another language, manually input the correct sensor names in the configuration. Check logs for any errors and provide missing sensors.

```yaml
  easee:
    - charger: nameOfCharger
      charger_status: sensor.nameOfCharger_status
      reason_for_no_current: sensor.nameOfCharger_arsak_til_at_det_ikke_lades
      current: sensor.nameOfCharger_strom
      charger_power: sensor.nameOfCharger_effekt
      voltage: sensor.nameOfCharger_spenning
      max_charger_limit: sensor.nameOfCharger_maks_grense_for_lader
      session_energy: sensor.nameOfCharger_energi_ladesesjon
      idle_current: switch.nameOfCharger_ventestrom
      guest: input_boolean.easee_guest  # optional
      guest_remove_after_minutes: 12  # optional; minutes disconnected before a guest / queued car is removed
      link_max_rounds: 6  # optional; wake-up rounds (10 min apart) while looking for the car on the cable, 0 = no limit
      guest_resume_minutes: 60  # optional; a guest charging again within this many minutes of 'completed' is planned again, 0 = never
```

`status` is accepted instead of `charger_status` for the status sensor (if both are given, `status` is used), and `current` is the same as `charging_amps`. `guest_remove_after_minutes` must be a whole number of minutes, 1 or more; any other value gives a WARNING and 12 is used. After that many minutes in `disconnected`, a guest session ends, and a linked car that has not moved to its own charger is removed from the charge queue and goes back to its own charger. `link_max_rounds` is a whole number of 0 or more (else WARNING and 6): with two or more cars, the Easee wakes the cars at home and presses their force-data-update button once every 10 minutes while a cable is in and no car is linked. After `link_max_rounds` rounds (6 = one hour) this stops, one notification says that no car was found (and names the guest switch when one is configured), and nothing is ever assumed to be a guest. A car that then reports `NoPower` on fresh data by itself is still linked. A new cable event (the Easee goes `disconnected`) or a link starts the count again; a restart of AppDaemon does too. `guest` is read only the first time the charger is saved (see [Saved charger values do not change](#saved-charger-values-do-not-change)).

#### Which car is on the Easee

The Easee does not know which car is plugged in, so the app links a car to it when the Easee is `awaiting_start` (cable in, no power given yet):

- **Tesla**: the car reports `NoPower`.
- **A car under `cars:`**: such a car has no charging state of its own, so its plug sensor `charger_sensor` is used. It must read `on`, the car must be home and not charging on its own charger (`charger_switch` on), and it must not be linked to another Easee.

With two or more cars the decision waits for data newer than the cable event (up to 4 minutes, see the v1.0.5 notes). A car is linked only when it is the one car that matches. A Tesla that reports `NoPower` is the stronger evidence: the plug sensor of a car under `cars:` is used only when no car matches on `NoPower`. With two cars that match the same way (two Teslas on `NoPower`, or two cars under `cars:` that are plugged in), nothing is linked, and an Easee that starts charging is paused. A car under `cars:` without `charger_sensor` is never linked; use the guest switch for it.

When a car under `cars:` is linked, the app sends the same notification as for a guest (long press it for the options), naming the car:

- **Charge <car> Now** starts the Easee at once.
- **Input expected kWh to charge** sets the kWh for this charge. It is left out when the car has both `charge_limit` and `battery_sensor`, because the app then works out the kWh itself.

The kWh answer is used only while the car stays linked to that Easee, and it does not change the learned `max_kWh_charged` or battery size. A reply reaches only the car the notification was sent for: if that car is no longer linked to the Easee (unplugged, or another car linked since), the reply is ignored with an INFO line in the log. The notification is sent once per link. After an AppDaemon restart while the car is still linked, or while it still has an entry in the charge queue, you are not asked again and the kWh in the queue is used. Teslas get no notification.

---

### 🚗 Configuration for Cars

#### Home Assistant Helpers

Create Home Assistant helpers to manage charging:

1. **Default Finish Time**: Charging is completed by default at 7:00 AM. To set a different hour for the charging to be finished, use an `input_number` sensor configured with `finishByHour`. This can also be configured with an integer directly in configuration if you do not intend to change it.
2. **Charge Now**: To bypass smart charging and charge immediately, configure `charge_now` as an `input_boolean`. Answering "Charge now" on a car's connect notification (a guest, or a `cars:` car linked to an Easee) also turns the helper on. The app turns the helper off after charging is completed or when the charger is disconnected.
3. **Charging on Solar Power**: If you generate electricity, you can choose to charge only during surplus production. Define another `input_boolean` and configure it with the `charge_only_on_solar` option.

#### Priority Settings for Cars

Multiple cars with priority levels 1–5 are supported by the app. The app queues the next car based on priority when there's enough power available. If multiple vehicles are in the queue, the next charger starts when the charging vehicle charges at its maximum amps, or, between 15 minutes past and 12 minutes before the hour, at more than its maximum amps minus 12 (at least 16A).

Priority settings for cars include:

- Priority 1–2: These cars will continue charging until complete, regardless of any price increases due to adjusting the speed based on the consumption limit.
- Priority 3–5: These cars will stop charging at the price increase that occurs after the calculated charge time ends.

#### Battery Size
The app will calculate battery size. It defaults to 100kWh to start with. If you have a car with both `battery_sensor` that gives you SOC and a `session_energy` either from onboard charger or wall charger it will calculate your size. It needs to charge over 35% to store your size.

You can configure `battery_size` for your car, but then the calculations will be reset to that value on every restart.

> [!TIP]
> Configure the battery_size once and it will be stored to persistent data (json) and remove it so calculations can overwrite the value.

---

### 🚘 Configuring Teslas

> :warning: **WARNING**  
> It is necessary to restart the Tesla integration, and in some cases, reboot the vehicle to re-establish communications with the Tesla API after any service visits and also changes/reconfiguration of the integration in Home Assistant, such as if you need to update the API key.

Input the name of your Tesla using the `car` option. Check logs for any errors and provide missing sensors. The app will automatically find all sensors listed in the cars section below.

```yaml
  tesla:
    - car: nameOfCar
      pref_charge_limit: 90
      finishByHour: input_number.charge_finished
      priority: 3
      charge_now: input_boolean.charge_now
      wake_when_stale: true  # optional; false: never send WAKE_UP for stale data
      unlink_grace_minutes: 12  # optional; minutes before a Tesla on an Easee is unlinked on a state mismatch, 0 = at once
      refresh_when_due_minutes: 10  # optional; minutes between force data updates of a Tesla that is in its charging time but reports no charging state, 0 = off
      charge_error_minutes: 30  # optional; with option notify_charge_error, minutes of start commands before a car that does not charge is reported
```

---

### 🚗 Defining Other Vehicles to Charge

Please try configure your other cars with the following sensors under `cars`:

```yaml
  cars:
    - carName: name-your-car
      charger_sensor: binary_sensor._charger
      charge_limit: number._charge_limit
      battery_sensor: sensor._battery
      asleep_sensor: binary_sensor._asleep
      online_sensor: binary_sensor._online
      location_tracker: device_tracker._location_tracker
      destination_location_tracker: device_tracker._destination_location_tracker
      arrival_time: sensor._arrival_time
      software_update: update._software_update
      force_data_update: button._force_data_update
      polling_switch: switch._polling
      data_last_update_time: sensor._data_last_update_time

      charger_switch: switch._charger
      charging_amps: number._charging_amps
      charger_power: sensor._charger_power
      session_energy: sensor._energy_added
      maxChargerAmpere: 32
      volts: 220
      phases: 3

```

In addition to the HA helpers.

`charger_sensor` is the car's plug sensor (`on` when the cable is in). It is also what links the car to an Easee: see [Which car is on the Easee](#which-car-is-on-the-easee). Without it the car can only charge on an Easee through the guest switch.

> [!WARNING]  
> The default location if no sensor for location is provided, is 'home'. This will stop charging if you are controlling your car and not a wall charger if it is not charge time. Please make sure your location sensor is functioning properly. If your car does not provide a location you can use another tracker, or make sure you have configured a `charge_now` to force charging when not home.

If the sensors does not work for your car, please open an issue.

---

## 🌡️ Climates controlled by ClimateCommander (`climate_commander`)

From version 1.0.5, a climate can be configured in [ClimateCommander](https://github.com/Pythm/ad-ClimateCommander) (1.4.0 or later) and controlled from here. The work is split:

- **ClimateCommander** owns the climate: setpoint (outdoor-temperature table or fixed indoor temperature), windows, vacation, daytime savings, notifications, screens, HVAC modes (heat/cool/fan_only).
- **ElectricalManagement** owns the electricity: save and spend periods from prices, reductions when you are over the kWh goal, solar overproduction, and the learned consumption used for the charge plan.

ElectricalManagement sends one of four power states to the ClimateCommander device. What the device does with them is configured in ClimateCommander:

| State | When | Heater with a `temperatures` table | HVAC / fixed indoor temperature |
|---|---|---|---|
| `normal` | otherwise | table setpoint | follows the indoor sensor |
| `save` | inside a save period (and `automate` is on) | `save_temp_offset`, `save_temp` or the table's `save` | setpoint + `save_temp_offset` (default −0.3, opposite sign when cooling) |
| `spend` | inside a spend period, or solar overproduction | + `spend_temp_offset` (default 1) | + `spend_temp_offset` (−1 when cooling) |
| `reduce` | over the kWh goal | the lowest of the save and vacation temperature | same as `save` |

List the ClimateCommander apps under `climate_commander`, with the energy keys for each:

```yaml
  climate_commander:
    - app: heater_bathroom            # name of the ClimateCommander app
      consumptionSensor: sensor.bathroom_floor_electric_consumption_w
      kWhconsumptionSensor: sensor.bathroom_floor_electric_consumption_kwh
      max_continuous_hours: 4
      on_for_minimum: 6
      pricedrop: 0.2
      pricedifference_increase: 1.07
      priceincrease: 0.4
      low_price_max_continuous_hours: 3
      #automate: input_boolean.automate_heater   # price savings on/off, default: the main `automate`
      power: 2000                               # rated watts of the heater (set it on every entry)
      #options:
      #  - print_save_hours
    - app: climate_living_room
      climate: climate.daikin_living_room     # only needed when that app still lists several devices
```

| Key | Default | Description |
|---|---|---|
| `app` | (required) | Name of the ClimateCommander app. |
| `climate` | (optional) | Entity id. Needed only for an older ClimateCommander app with `HVAC:`/`Heaters:` lists. Without it the entry waits (up to 10 minutes) for the app to start. |
| `heater` | (optional) | Alias of `climate`. If both are given, `climate` is used. |
| `vacation` | the ClimateCommander device's vacation switch | An entity id here overrides it. When the device has no vacation switch, the main `vacation` is used. Read at every start. |
| `namespace` | `main_namespace` | Only used when the ClimateCommander app is not found and `climate` is given; otherwise the device's own namespace is used. |
| `power` | `300` | Rated watts of the heater. Set it: it is not learned. |
| `consumptionSensor`, `kWhconsumptionSensor` | found by name | As for `climate:`. |
| `max_continuous_hours`, `on_for_minimum`, `pricedrop`, `pricedifference_increase` | `2`, `6`, `1`, `1.07` | Save periods, see [Savings Settings](#-savings-settings). |
| `priceincrease`, `low_price_max_continuous_hours` | `1`, ElectricalPriceCalc default | Spend periods, see [Spending Settings](#-spending-settings). |
| `automate` | main `automate` | `false` or an `input_boolean` that is off: no price savings. Without the key, the current main value is used at every start. |
| `recipient`, `options` | main values | `print_save_hours` logs the save hours. `recipient` follows `notify_receiver` like `automate`. |

Notes:
- The vacation switch (unless `vacation` is set in the entry) and `daytime_savings` are taken from the ClimateCommander device. Windows, temperatures and notifications are configured only there.
- The state is re-sent at least every 10 minutes. If ElectricalManagement stops, the device goes back to `normal` by itself after 45 minutes.
- A ClimateCommander app that is reloaded gets its state again within a minute.
- No `dependencies:` are needed between the apps.

---

## 🌡️ Climate

Here you configure climate entities that you want to control based on outside temperature and electricity price.

> [!WARNING]
> `climate:` is deprecated and logs a WARNING. It still works. New setups should configure the climate in ClimateCommander and list it under [`climate_commander`](#️-climates-controlled-by-climatecommander-climate_commander). ClimateCommander accepts the same keys (`heater`, `temperatures`, `target_heater_temp`, `save_temp`, `save_temp_offset`, `vacation_temp`, `window_temp`, ...); the energy keys stay here.

> For HVAC and other climate entities that are not very power consuming, you should check out [Climate Commander](https://github.com/Pythm/ad-ClimateCommander). That app is written to keep a constant inside temperature.

Only hvac mode `heat` is managed by `climate:`. A climate in any other mode (`cool`, `fan_only`, `dry`, `auto`, `heat_cool`) gets no commands from this app; one WARNING is logged per entity. Use a ClimateCommander app for anything else.

Climate entities are defined under `climate` and you configure the temperature it should heat to, based on the outside temperature. You configure it with the entity ID as `heater`, and the app will attempt to find consumption sensors based on some default zwave naming, or you can define current consumption using the `consumptionSensor` for the current consumption, and `kWhconsumptionSensor` for the total kWh that the climate has used.

Set the heater's rated `power` in watts on every climate and switch (it is not learned from the consumption sensor). The app uses it to calculate how many heaters to turn down to stay below the maximum kWh usage limit, as the consumption of heaters without a consumption sensor, and together with the kWh sensor to calculate the expected available power during charging time. Without `power` a WARNING is logged and 300 W (climate) or 1000 W (switch) is used.

> [!IMPORTANT]  
> If there is no kWh sensor for the heater, the calculation of needed power to reach normal operations after saving fails. The app still logs total consumption with your `power_consumption` sensor, but this does not take into account if the heater has been turned down for longer periods of time. This might affect calculated charging time.

---

### 🌡️ Temperatures

The climate is programmed to react to outdoor conditions configured with [Weather Sensors](#️-weather-sensors). It's also recommended to use an additional indoor temperature sensor defined with `indoor_sensor_temp`. With that you can set a indoor target, either with `target_indoor_temp` as an integer, or `target_indoor_input` as an Home Assistant input_number helper. As of version 1.0.3 you can also set a `target_heater_temp` to set the target the heater will adjust to. This is useful if you need a higher set temperature in the heater that the room measures. This can also be set with a Home Assistant helper `target_heater_input`. The setpoint comes from the `temperatures` table; the indoor sensor only lowers it when the room is above the indoor target (by the difference, capped at 3 degrees together with the window sensor). Without the sensor, or while it is unavailable, the table setpoint is used as it is: the climate's own `current_temperature` does not change the setpoint.

The `temperatures` dictionary consists of multiple temperature settings that adapt to the given `out`door temperature. An entry applies from its `out` value and up to the next entry; below the first entry the first one is used. Version 0.1.5 introduces additional ways to set climate temperatures.

Easiest way is to define `offset` ± degrees based on outside temperature. The offset also applies to `save_temp` and `vacation_temp`. Alternative to save temp you can define saving temperature with a `save_temp_offset` if you are using an input_number to set target.

On vacation the price savings never go below the vacation temperature (it is a floor), while spend hours still add 1 degree on top of it. Without any of `save_temp`, `save_temp_offset`, `vacation_temp`, `save` or `vacation` configured, the climate's own `min_temp` attribute is used as the fallback.

```yaml
      save_temp_offset: -0.5
      vacation_temp: 13
      temperatures:
        - out: 3
          offset: 0.5
        - out: 7
          offset: 0
        - out: 10
          offset: -1
```

If you like to have more control over the save and away temperatures you can build your dictionary this way. This includes a `normal` operations temperature, an `vacation` setting for vacations, and a `save` mode for when electricity prices are high.

```yaml
      temperatures:
        - out: -4
          normal: 20
          save: 13
          vacation: 14
```

> [!TIP]  
> To create a comprehensive temperature profile, start from your current indoor temperature and add a new dictionary entry for each additional degree adjustment required based on the outdoor temperature.

---

### 💡 Savings Settings

Savings are calculated based on a future drop in price, with the given `pricedrop`, calculating backward from the price drop to save electricity as long as the price is higher than the low price + `pricedrop` + `pricedifference_increase` increase per hour backward. 1 is no increase so to get 7% increase in pricedifference per hour configure with 1.07.

Configure `max_continuous_hours` for how long it can do savings. Defaults to 2 hours. Hot water boilers and heating cables in concrete are considered "magazines" and can be off for multiple hours before comfort is lost, so configure depending on the magazine for every climate/switch entity. You can also define a `on_for_minimum` that checks drop in price against low prices to ensure that it does not save for multiple hours without being able to heat up before prices go up again.

The app will log any saving hours when you change the any of the above. You can also configure with option `print_save_hours` in heater to print every day.
```yaml
      options:
        - print_save_hours
```
---

### 💸 Spending Settings

Spending hours occur before price increases and the temperature is increased to increase magazine energy. The amount per hour price increase to trigger this setting is defined with `priceincrease`. Additionally, `low_price_max_continuous_hours` (optional, default 3) sets how low the price must be: an hour only gets the spend setting when its price is among the `low_price_max_continuous_hours` lowest hours of the day. A lower number is stricter and gives fewer spend hours, a higher number gives more. If you are producing more electricity than you are consuming, the app will try to set spend settings on climate entities.

---

### 🏖️ Vacation State

Turns down temperature to `vacation` setting. Heater uses the default vacation switch if not configured for heater. This is read at every start: removing `vacation` from an entry goes back to the default, and `vacation: false` keeps that heater out of vacation mode.

You can define `vacation_keep_off` in options to keep the switch / climate off during vacation.

```yaml
      options:
        - vacation_keep_off
```

`vacation_keep_off: true` or `false` on the entry does the same and wins over `options`. It is read at every start: removing the option (or setting `vacation_keep_off: false`) turns it off again.
---

### 🪟 Window Sensors

The app will lower the climate temperature for as long as windows are open (a window must have been open for 120 seconds; closing is reacted to at once). The lowered temperature is the lowest of the save and the vacation temperature. If the main app is reducing the heater because of overconsumption at the same time, closing the window does not end that reduction; the heater is restored when the main app releases it.

Two notifications belong to the window sensors, with these exact thresholds:
- "Window open" is sent once per opening when the indoor temperature is below `getting_cold` AND the outdoor temperature is below `getting_cold`. The threshold defaults to 18 degrees. No alert in summer, and none while the room is still warm. When no indoor temperature is known (no `indoor_sensor_temp` and the climate reports none) the text is sent without a figure.
- "Window closed" ("getting hot inside") is sent once after a window was closed when the indoor temperature is at least the indoor target plus 10 degrees and the outdoor temperature is above `getting_cold`.

`windowsensors` only applies to `climate:` entries. On a `heater_switches` entry it is ignored and a WARNING is logged at startup.

Define a window temperature sensor as `window_temp` to react quicker to sunny days and turn down heating before it gets too hot, with `window_offset` as an offset from target temperature. This is default to -3. The correction from the window sensor and from the indoor sensor together is capped at 3 degrees: a window reading 35 with target 23 and offset -3 lowers the setpoint by 3, not by 15.

---

### 🌞 Daytime Savings

The `daytime_savings` has a start and stop time. The time accepts the start time before midnight and the stop time after midnight. In addition, you can define presence so that it does not apply daytime savings.

---

### 📩 Recipients

Define custom recipients per climate or use recipients defined in the main configuration. A heater entry without its own `recipient` uses the current `notify_receiver` at every start, and the same goes for `automate`.

---

### 📄 Example Configuration

Define climate entity with `heater`.

```yaml
  climate:
    - heater: climate.floor_thermostat
      power: 1200
      consumptionSensor: sensor.floor_thermostat_electric_consumed_w_2
      kWhconsumptionSensor: sensor.floor_thermostat_electric_consumed_kwh_2
      max_continuous_hours: 2
      on_for_minimum: 12
      pricedrop: 1
      pricedifference_increase: 1.07
      #vacation: Will use apps default HA input boolean if not specified.
      automate: input_boolean.automate_heater
      #recipient: Define other recipients that configured in main configuration.
      indoor_sensor_temp: sensor.indoor_air_temperature
      window_temp: sensor.window_air_temperature
      window_offset: -3
      target_indoor_input: input_number.HA_input_number
      target_indoor_temp: 24.2
      target_heater_temp: 28
      save_temp_offset: -3
      save_temp: 12
      vacation_temp: 13
      rain_level: 3
      anemometer_speed: 40
      low_price_max_continuous_hours: 3
      priceincrease: 1
      windowsensors:
        - binary_sensor.your_window_door_is_open
      getting_cold: 20
      daytime_savings:
        - start: '07:30:00'
          stop: '22:00:00'
          presence:
            - person.wife
      temperatures:
        - out: 3
          offset: 0.5
        - out: 7
          offset: 0
```

---

## 🔌 Switches

Hot-water boilers with no temperature sensors and only an on/off switch can also be controlled using the app's functionality. It will utilize ElectricityPrice functions to find optimal times for heating or turning on the heater. If a power consumption sensor is provided, it will enable more accurate calculations to avoid exceeding the maximum usage limit in ElectricalUsage.

Define switch entity with `switch`.

```yaml
  heater_switches:
    - switch: switch.hotwater
      power: 2000
      consumptionSensor: sensor.hotwater_electric_consumption_w
      kWhconsumptionSensor: sensor.hotwater_electric_consumption_kWh
      max_continuous_hours: 8
      on_for_minimum: 8
      pricedrop: 0.3
      pricedifference_increase: 1.07
      #vacation: Will use apps default HA input boolean if not specified.
      automate: input_boolean.automate_heater
      #recipient: Define other recipients that configured in main configuration.
```

### Notify when a program is finished (dryer, washing machine)

A switch with a power sensor can also tell you when the appliance has finished, for example a dryer. It needs `consumptionSensor` in W.

```yaml
  heater_switches:
    - switch: switch.dryer
      power: 1000
      consumptionSensor: sensor.dryer_electric_consumption_w
      kWhconsumptionSensor: sensor.dryer_electric_consumption_kWh
      notify_when_finished: true
      notify_title: 'Dryer'                          # optional
      notify_message: '{name} is finished'           # optional
      turn_off_after: '22:00:00'
      turn_off_before: '07:00:00'
```

The appliance counts as running when the power has been above `start_threshold` for `start_duration` seconds, and as finished when it has then been below `stop_threshold` for `stop_duration` seconds. A notification with a "Turn Off" button is sent. If the program finishes between `turn_off_after` and `turn_off_before` the switch is turned off automatically, and turned on again after `turn_back_on_after` seconds. The notification works on its own: without `turn_off_after` and `turn_off_before` (or with a value that cannot be read as a time) nothing is turned off automatically. Nothing is sent when the power fell because the app itself switched the appliance off (to save electricity, or for a fire alarm), and none while the sensor is `unavailable`. A sensor that becomes `unavailable` in the middle of a program forgets that program, so it does not count as finished when it comes back low.

`turn_back_on_after` is a power cycle, not "off for the night". The default of 60 seconds turns the switch off and on again, which silences an appliance that beeps until it is powered down. For "off until the morning" use `0` (the app never turns it on again; the next person to turn it on by hand, or in Home Assistant, ends it) or a long value in seconds. While the app has turned the appliance off this way, the hourly runner that normally keeps a switch on leaves it off. This is saved in the JSON file, so it holds across an AppDaemon reload; a turn-on time that passed while AppDaemon was stopped turns the switch on at the start. Inside a save period the switch is not turned on: it stays off until the save period ends, and then the hourly runner turns it on.

| Key | Default | Description |
|---|---|---|
| `notify_when_finished` | `false` | Turns the function on. |
| `notify_title` / `notify_message` | switch entity id / `Consumption finished` | Own notification text. `{name}` is replaced with the friendly name of the switch and `{heater}` with its entity id. An empty string (`''`) goes back to the default. |
| `program_finished` | see below | When and to whom the notification is sent. |
| `turn_off_after` / `turn_off_before` | `22:00:00` / `07:00:00` | Window for the automatic turn-off. Both are needed for the turn-off; the notification works without them. |
| `start_threshold` / `stop_threshold` | `100` / `15` | Watts. |
| `start_duration` / `stop_duration` | `30` / `30` | Seconds the power must stay above / below the threshold. Raise `stop_duration` for appliances with long low-power phases. |
| `turn_back_on_after` | `60` | Seconds until the switch is turned on again after the app turned it off (a power cycle); inside a save period, when the save period ends. `0` never turns it on again; it stays off until someone turns it on, also across an AppDaemon reload. |

`program_finished` needs `notify_app` with `notify_mobiles` 0.4.0 or later. This example also notifies in the night, and keeps the message for a person who is away until they are home:

```yaml
  heater_switches:
    - switch: switch.dryer
      power: 1000
      consumptionSensor: sensor.dryer_electric_consumption_w
      notify_when_finished: true
      program_finished:
        deliver: now
        also_if_not_home: false
        wait_until_home: true
        max_wait_hours: 24
```

| Key in `program_finished` | Default | Description |
|---|---|---|
| `deliver` | `morning` | `now` sends at once. `morning` does not send in the night, but when it ends. `daytime` sends only in the daytime. |
| `also_if_not_home` | `true` | `false` sends only to people who are home. |
| `only_when_away` | `false` | `true` sends only to people who are away. A recipient without `tracker` in `notify_mobiles` counts as home and does not get it. |
| `wait_until_home` | `false` | `true` keeps the message for a person who is away until they are home. Needs `also_if_not_home: false`. |
| `max_wait_hours` | set in `notify_mobiles` | How long a message waits for a person to come home. `0` is no limit. |

These keys follow the YAML at every start: a key you remove goes back to the default in the table, so removing `notify_when_finished` turns it off. Switches that control a hot-water boiler leave `notify_when_finished` off.

---

## 📄 Contributions

Pull request against the dev branch is much appriciated.

---

## 📄 Example App Configuration

Putting it all together in a configuration. Numbers are the defaults where a key has one, except these examples: every `power`, the climate's `save_temp_offset`, `save_temp`, `vacation_temp`, `temperatures`, `on_for_minimum: 12` and `getting_cold: 20` (defaults 6 and 18), and the switch's `max_continuous_hours: 8`, `on_for_minimum: 8` and `pricedrop: 0.3` (defaults 2, 6 and 1). `climate:` is deprecated: new setups use [`climate_commander`](#️-climates-controlled-by-climatecommander-climate_commander).

```yaml
electricity:
  module: electricalManagement
  class: ElectricalUsage
  dependencies:
    - electricalPriceCalc
  electricalPriceApp: electricalPriceCalc

  # Control maximum electricity usage
  power_consumption: sensor.power_home
  accumulated_consumption_current_hour: sensor.accumulated_consumption_current_hour_home
  max_kwh_goal: 15
  buffer: 0.4

  # Set home in vacation mode and turn down temperatures
  vacation: input_boolean.vacation

  # Notification options
  notify_receiver:
    - mobile_app_yourphone
    - mobile_app_yourotherphone
  infotext: input_text.information
  home_name: home

  # Configuration options
  options:
    - pause_charging
    - notify_overconsumption

  # Cars and Chargers
  startBeforePrice: 0.01
  stopAtPriceIncrease: 0.3

  tesla:
    - charger: yourTesla
      pref_charge_limit: 90
      finishByHour: input_number.finishChargingAt
      priority: 3
      charge_now: input_boolean.charge_Now

  easee:
    - charger: nameOfCharger
      reason_for_no_current: sensor.nameOfCharger_arsak_til_at_det_ikke_lades
      current: sensor.nameOfCharger_strom
      charger_power: sensor.nameOfCharger_effekt
      voltage: sensor.nameOfCharger_spenning
      max_charger_limit: sensor.nameOfCharger_maks_grense_for_lader
      session_energy: sensor.nameOfCharger_energi_ladesesjon
      idle_current: switch.nameOfCharger_ventestrom
      guest: input_boolean.easee_guest

  # Climate
  climate:
    - heater: climate.floor_thermostat
      power: 1200
      consumptionSensor: sensor.floor_thermostat_electric_consumed_w_2
      kWhconsumptionSensor: sensor.floor_thermostat_electric_consumed_kwh_2
      max_continuous_hours: 2
      on_for_minimum: 12
      pricedrop: 1
      pricedifference_increase: 1.07
      #vacation: Will use apps default HA input boolean if not specified.
      automate: input_boolean.automate_heater
      #recipient: Define other recipients that configured in main configuration.
      indoor_sensor_temp: sensor.indoor_air_temperature
      window_temp: sensor.window_air_temperature
      window_offset: -3
      target_indoor_input: input_number.HA_input_number
      target_indoor_temp: 23
      save_temp_offset: -3
      save_temp: 12
      vacation_temp: 13
      rain_level: 3
      anemometer_speed: 40
      low_price_max_continuous_hours: 3
      priceincrease: 1
      windowsensors:
        - binary_sensor.your_window_door_is_open
      getting_cold: 20
      daytime_savings:
        - start: '07:30:00'
          stop: '22:00:00'
          presence:
            - person.wife
      temperatures:
        - out: -4
          offset: 2
        - out: -3
          offset: 1
        - out: 2
          offset: 0
        - out: 7
          offset: -2
        - out: 11
          offset: -3
        - out: 14
          offset: -5
        - out: 17
          offset: -6

  heater_switches:
    - switch: switch.hotwater
      power: 2000
      consumptionSensor: sensor.hotwater_electric_consumption_w
      kWhconsumptionSensor: sensor.hotwater_electric_consumption_kWh
      max_continuous_hours: 8
      on_for_minimum: 8
      pricedrop: 0.3
      pricedifference_increase: 1.07
      #vacation: Will use apps default HA input boolean if not specified.
      automate: input_boolean.automate_heater
      #recipient: Define other recipients that configured in main configuration.
```

---

## 📄 Still got questions?

Let me know so I can update this readme

---