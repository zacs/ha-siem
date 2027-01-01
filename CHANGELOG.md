# Changelog

Changes in each release, newest first. Releases before 0.0.5 are described on
the [releases page](https://github.com/zacs/ha-siem/releases).

## Unreleased

### Added

- **House suspicion: SIEM gets more suspicious over days, not just minutes.**
  The score still works in minutes. Under it, a slow *suspicion* remembers
  the last few days the way an IT SIEM keeps risk against a host. Every
  incident in an empty house or at night adds to it as it closes, once for
  each kind of sign it held (a gate or shed, a door or window, someone
  inside, a lock, sensors offline, and someone outside alongside any of
  those), and it halves every two days. Repeats of one kind saturate; variety
  keeps adding. The next time someone probes the house, `return_visit` adds
  the suspicion, up to 30 points. A gate every night climbs from verify to a
  stronger deter each night; after a week of casing, a door opening at night
  in an empty house is an alarm on its own. It never alerts by itself:
  something has to happen now. See it in `sensor.siem_suspicion`.
- **A restart no longer resets an incident.** The open incident, its held
  tier and how used SIEM is to each sensor are saved as Home Assistant stops
  or SIEM reloads, and picked up when it starts, if it was back within half
  an hour. After longer, the incident has run its course and is closed as
  SIEM starts.

### Changed

- **`return_visit` scores the house suspicion, up to 30 points,** instead of
  a flat 20 for a visit within a day or the third in a week. The first
  suspicion comes from visits 0.0.7 remembered.
- **Chatty-sensor damping looks at the last few days.** A sensor that makes an
  incident on its own, going off again and again, is still turned down, and
  adds nothing to the suspicion. But not when other kinds of sign in the last
  few days say it isn't alone: then it's someone coming back.
- **A *False alarm*, *That's me* or *Guest* label takes back what the
  incident added to the suspicion.**
- **The escalation blueprint and package escalate alarms only by default.**
  Nobody has to answer SIEM, so the old default paged the escalation phones
  for every verify. An incident that climbs to a tier you picked is now
  escalated when it gets there, not only one that starts there.

### Fixed

- **A door and then one motion sensor now sets off the alarm trigger.** That
  scores about 83, an alarm, but the score decays about 4.5% in the minute's
  grace before the trigger, so it fell back under 80 and the trigger never
  turned on. The minute is now only for someone arriving home to explain it:
  the trigger turns on after a minute at the alarm tier unless someone
  arrived or was let in, and stays on until the score is back below deter.

## 0.0.7

### Added

- **A hub going offline is a signal.** When most of the sensors one
  integration provides (a Zigbee or Z-Wave stick, a bridge, an MQTT broker; at
  least four sensors) are unavailable for five minutes, `hub_offline` scores a
  deter in an empty house and a verify at night with everyone asleep: every
  sensor on it is blind, like a log source gone silent. Nothing while anyone
  trusted is up and about, so there is no maintenance mode to remember.
- **SIEM remembers visits for a week.** Someone probing the house (a gate, a
  shed, a door, a lock) while it's empty or at night, again within a day or for
  the third time in a week, adds `return_visit`, 20 points: a verify becomes a
  deter.
- **Chatty sensors are turned down by themselves.** An unlabelled incident that
  never reached alarm, mostly one sensor going off three times or more, lowers
  that sensor's weight by 5%. Every weight drifts back towards 1.0 over about a
  month. Nobody has to label anything.
- **Tier hold** in **Configure > Engine**: how long an incident stays at a tier
  after its score was last there (30 minutes).
- **A notification whenever who is home changes.** `siem_notification` with
  category `house_mode` fires each time the house mode changes (family,
  guest, service or vacant), saying from what to what and why: *Guest to
  vacant: nobody is home*, *Vacant to guest: someone let in with a code is
  inside*. The phone blueprint and package push it by default, quietly
  (passive on iOS, a low-importance channel on Android), since a phone
  dropping off the Wi-Fi at night changes it too; Mattermost posts it.
- **The logbook says what made SIEM change.** *What happened* on a change of
  the incident, the tier, the alarm trigger, the house mode or night names the
  sensor, person or action behind it, instead of "No cause was recorded". The
  alarm trigger names what took the incident to alarm. An automation following
  one of SIEM's sensors keeps the whole chain in its trace.

### Changed

- **An incident fades back slowly.** Its tier holds for 30 minutes after the
  score was last at it, then steps down one tier at a time. A door and then
  someone inside used to fall from alarm to deter in about eight minutes if
  the intruder stood still. Someone arriving or let in still brings it down at
  once, and the alarm trigger still follows the score, since the panel latches
  by itself. A score hovering at a threshold no longer alerts again and again.
- **The same sensor again counts for less.** A sensor going off again soon
  counts half, then a quarter, and so on, across incidents; each time counts
  half as much an hour later. A presence sensor that sees the neighbours every
  five minutes makes one deter, then fades to nothing and lets the incident
  close, instead of holding it open forever. Someone in a room also goes by the
  rule, so motion in three rooms from a pet is a deter at most. Someone outside
  still builds up in full.
- **Breaking: weights belong to sensors.** A label moves the one or two sensors
  that drove the incident, not every rule in it, so one false alarm from a
  bouncing contact no longer blunts every door. The floor rose from 0.3 to 0.5,
  where a door then someone inside still reaches deter. Weights stored by rule
  still apply, raised to the new floor, and drift back to 1.0.
- **A single sensor offline counts after half an hour, not two minutes.** A
  battery swap or an integration update doesn't matter.
- **The doors and yard are the household's for half an hour at most at night.**
  Their own signs out there no longer extend it forever, so an intruder can't
  hide behind someone who went out to the yard. Someone still out there half an
  hour later is counted again.
- **Breaking: break glass means a door opened with a key.** It used to be a
  side message for a hand unlock in an empty house, a keypad lockout or a long
  outage, and it never changed the incident's tier. Now a hand unlock with
  nobody up inside just before, and no resident or guest just come home, is a
  key, and it escalates the incident at once: to alarm in an empty house or at
  night with everyone in bed, to deter with the family home and awake. It
  holds there through the minute's grace before the alarm trigger, so a
  resident whose phone is late still calls it off. A key with someone up
  inside first is the thumb-turn and scores nothing, and guest and service
  modes expect a key. `manual_unlock` points are now 80, 0, 0, 50, 80: the
  least it scores, topped up to reach its tier.
- **Breaking: long outages have their own `outage` category.** A sensor
  unavailable for over an hour in an empty house is no longer `break_glass`.
  It's an `outage` alert with no incident, pushed normally rather than
  time-sensitive. The phone blueprint and package push it by default; if you
  set the blueprint's *Alerts* yourself, add *Sensor outages*.
- **A keypad lockout is no longer break glass.** It scores `keypad_lockout`
  like anything else, a verify on its own.
- **Appliances, water and house power only back up other signs.** A fridge's
  compressor, a water heater keeping its tank hot or an ice maker filling no
  longer opens an incident in an empty house. `appliance_on`, `water_flow`
  and `load_residual` add to an incident only once something in it says a
  person may be inside (a door, someone in a room, a light at the switch),
  and appliances and water now score 15 instead of 35 and 30.
- **Power sensors that run on their own are ignored.** One whose name, or its
  device's, reads as a fridge, freezer, heater, boiler, pump, dehumidifier
  and the like never scores, even if picked. Setup no longer suggests every
  power sensor in a room; pick the few that people switch on.
- **A Wi-Fi motion sensor at a door only adds to an incident.** One that
  fires every few minutes with nobody there no longer keeps an incident open
  all day for anything else to add to.
- **One sensor going offline stays below verify.** `sensor_offline` scores
  15; several in the same incident (a hub dying) add up to a verify, as
  before. A flaky sensor no longer sends a verify an hour.
- **Weak occupancy sources only add to an incident where someone may be
  inside,** as the docs said, not to any open incident.

### Fixed

- **"Real" labels could take one dead sensor to a verify.** Labels can lower
  `sensor_offline` but never raise it past 1.0, so a single sensor offline
  stays below verify however many incidents were labelled real.
- **A sensor dead at boot after everyone left unseen.** When the house
  emptied while Home Assistant was down, SIEM took its own start as the time
  it emptied, so a sensor already dead then was never reported. It now
  estimates the time from when the last resident or guest was home.
- **A change of who's home during a restart went unannounced.** SIEM
  remembers the last house mode it announced and, once Home Assistant has
  started, announces any difference once, saying it changed while Home
  Assistant or SIEM was restarting.
- **Outage alerts for sensors that were already dead.** A sensor that went
  unavailable while people were home no longer sets off an outage alert
  the moment the house empties; only one that goes while it's empty does.
  The digest lists every unavailable sensor and since when instead.
- **Restarts made old outages news again.** Outages are remembered across
  restarts and reloads, so a sensor that was already dead (and already told
  about) isn't counted or told about again. That includes its integration
  reloading: the entity going away for a moment and coming back unavailable
  is the same outage.
- **Entities removed from Home Assistant counted as offline.** An entity
  that's gone, disabled, or no longer provided by its integration is left
  out, and a repair lists it so you can take it out of SIEM's settings. One
  that is only Home Assistant's placeholder after a restart, though its
  integration is running, counts as offline for two hours first: it may be
  a device that couldn't be reached.
- **One presence sensor's radars corroborated each other.** The sensors of
  one device count as one source, so an mmWave sensor's still-target and
  moving-target entities no longer multiply its own points by 1.3.
- **Chains in the wrong order.** An entry now amplifies someone in a room
  only if it came first: a door's Wi-Fi motion after someone was already
  inside no longer multiplies their next minutes by 1.5.
- **Blinds set off motion sensors.** Motion in a room where Home Assistant
  moved the blinds or shades in the last two minutes doesn't count.
- **A thumb-turn at night, then the door.** A lock unlocked by hand at night,
  just after someone was up inside, keeps them up, so the door opening after
  it is them going out, not a deter. In a quiet house it no longer
  marks anyone as up, and it is break glass (see above).
- **Arrivals through another zone.** A phone that passed through a nearby
  zone on the way home is counted as away since it left home, so its arrival
  takes the points off again.
- **Light groups and scenes.** The member lights of a group or scene Home
  Assistant switched no longer look like a hand on the switch.

## 0.0.6

### Changed

- **Someone let in is inside until they go out.** With no resident home, a
  door lock opening for someone outside (a code at its keypad, or an unlock
  from Home Assistant), followed by an exterior door contact sensor opening
  for them, now holds guest mode until a door contact sensor opens again.
  Then it holds for 30 minutes more, and for good if someone moves inside
  after the first five. Guests' phones dropping off the Wi-Fi, a quiet day,
  the night and a restart no longer end it; a resident coming home does.
  Only the first door contact sensor to open is them coming in, so a visit of
  a minute and a half ends it too. An unlock with no door opening for five
  minutes, a garage door, gate or door cover opened from Home Assistant, and
  a code with the family home start the guest clock, as before: two hours,
  and an hour of quiet.
- **A phone rejoining the Wi-Fi no longer cancels an open incident.** Every
  tracker at home still counts for who is home, straight away; only taking
  the points off waits for a real arrival. That needs the tracker to have
  been away for ten minutes and not be back from unavailable, a resident's
  person entity to have left too, and, for a guest's phone, nobody let in
  with a code inside. Before, any phone rejoining took at least 60 points off
  the open incident and made the doors the household's for ten minutes, even
  at 3 a.m. while its owner slept inside.
- **Someone lingering outside builds to a verify by day too.** Outside is
  credited every ten minutes instead of fifteen, so about twenty minutes in
  the yard is a verify (about ten when a camera and a motion sensor agree).
  Before, by day it never got there. At night, half an hour of lingering now
  also sends a second verify once the score has doubled.
- **A forced service mode goes by the night window.** Inside it the house is
  vacant and watched, like an automatic service mode, and service again in
  the morning. Before, a forced service left the house unwatched all night.
- **With the family home, the guest clock ends at two hours.** Their own
  comings and goings no longer count as guests' activity, so the house no
  longer reads guest for half an hour after the family next leaves.
- **Breaking: the label webhook only answers the local network.** Chat buttons
  from Mattermost Cloud, or a server reaching Home Assistant through Nabu Casa
  or a proxy, no longer label anything.
- **`sensor_offline` counts once per incident,** however many sensors drop out
  and however spread out, and the same sensor at most once an hour. Before, a
  hub dying could take five sensors down a minute apart and reach alarm, and a
  flaky sensor scored every time.

### Added

- **Sheds, storage boxes and the mailbox.** A contact on something outside
  the house, in an outdoor room's *things you open*, is told apart by a word
  in its name. A shed or storage box opening scores the new
  `outbuilding_opened`, 30 points in an empty house. The mailbox's first opening of the day is the mail
  carrier and counts for nothing; any other is someone outside. Before, both
  only said someone was outside, and the setup form put them with the doors.
- **Every name SIEM reads is listed** in the sensor docs, under *Names SIEM
  reads*: what it looks for, and what each one changes.
- **Do people leave through the garage door?** A whole-house setting, off by
  default. When it's on, the garage door opening counts like any exterior
  door when SIEM works out whether guests have gone out. Leave it off for a
  detached garage.

### Fixed

- A code Lock Code Manager has switched off no longer lets anyone in through
  its event entity. It scored `pin_not_allowed`, but the house still went to
  guest mode.
- `sensor.siem_house_mode`, `binary_sensor.siem_night` and
  `sensor.siem_recommended_alarm_mode` stayed stale when a sensor report was
  the first thing to see the change.
- Sensors already unavailable when Home Assistant starts or SIEM reloads are
  reported as offline.
- Installs from before the first release, 0.0.1, watch the alarm panel again.
  The settings migration had moved it without telling SIEM to follow it, so
  armed night went unseen until the house step was saved again. Migration 1.10
  rebuilds the entity list, keeping strength overrides.
- A light switched through an area, device, floor or label, or with
  `entity_id: all`, that reports late no longer counts as switched by hand.
- A weak sensor that couldn't open an incident no longer uses up its room:
  the next sensor there counts in full.
- An opening worth nothing (in service mode, or the household's at night) no
  longer stops the same contact counting for five minutes.
- One out-of-order power reading, such as an EV charger reporting before the
  house meter, no longer looks like an unexplained load.
- Lockouts are read before code unlocks, so "too many unlock attempts" with a
  slot is a lockout. Z-Wave JS's *Keypad temporary disabled* counts, a slot
  sent as digits is read, and "Unlock by RF with invalid user code" no longer
  lets anyone in.
- Alerts show the latest events, not the first ten.
- An incident still open at a digest comes back in the next with how it
  ended.
- A break-glass message follows the `opened` event of the incident it
  carries, so its tier is set.
- `select.siem_label_last_incident` shows the label of the incident it would
  label, not the last label given.
- An incident open when SIEM stops or reloads fires `closed`.
- *gateway* and *tailgate* no longer read as gates, nor *personal* as a person
  detector.
- The digest's fallback says "1 incident", not "1 incidents".

## 0.0.5

### Changed

- **`snapshot` on `siem_notification` is now only set when the file exists.**
  Otherwise it is null, as it always was for a room without a camera: when
  every camera is unavailable, or the capture failed or left the file missing
  or empty. Before, an alert could name a snapshot that was never written,
  for example when the room's camera was unavailable, and an automation that
  attached it failed: `notify.mattermost` raised *File does not exist* and the
  whole alert was lost. With debug logging on, SIEM says why an alert has no
  snapshot.
- **A room can have several cameras.** SIEM skips the unavailable ones and
  tries the rest in the order picked, keeping the first picture actually
  saved. A camera picked before moves into the new list on its own.
- **Breaking: one night.** `binary_sensor.siem_night` now means night for this
  house: with the family home, the bedtime sensor or panel (the night window
  standing in); with only guests home, the night window, which a sensor or
  panel saying bed can start sooner; with nobody home, the night window.
  `binary_sensor.siem_bedtime` is removed, and incidents record `night`
  instead of `bedtime`. Scoring is unchanged with the default points.

### Fixed

- Incident ids are never all digits. Home Assistant templates turned an
  all-digit id into a number, so the escalation blueprint and package missed
  the answer for about one incident in fifty and escalated anyway.
