# <img src="custom_components/siem/brand/icon.png" width="90" height="90" alt="" align="middle"> SIEM Security

[![Tests](https://github.com/zacs/ha-siem/actions/workflows/tests.yaml/badge.svg)](https://github.com/zacs/ha-siem/actions/workflows/tests.yaml)
[![Hassfest](https://github.com/zacs/ha-siem/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/zacs/ha-siem/actions/workflows/hassfest.yaml)
[![HACS](https://github.com/zacs/ha-siem/actions/workflows/hacs.yaml/badge.svg)](https://github.com/zacs/ha-siem/actions/workflows/hacs.yaml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Home Assistant is great at "if this, then that." It is not great at "huh,
that's weird." A door opening while you're out could be a friend with a key, a
delivery, or someone who shouldn't be there. If you write one automation per
sensor, you end up with alerts for everything, or alerts you learn to ignore.

SIEM borrows an idea from the teams that guard company networks (SIEM stands
for security information and event management). No single sensor raises the
alarm. Instead, everything that happens adds a few points to a score, and the
points fade away over time. One door opening while you're out is worth a look.
The back door, then someone walking through the kitchen, then the fridge
opening, all within five minutes, is worth turning on every light and the
siren.

SIEM knows who's home, whether it's day or night, and whether something really
happened in the house or Home Assistant did it (an automation turning on a
light never counts). It runs on its own. You never have to answer an alert,
and nothing needs a "maintenance mode": alerts calm down by themselves, and a
sensor that keeps going off for no reason gets quieter over time.

SIEM only watches and reports. It never turns on a light, sends a message or
arms your alarm. It tells your own automations what it thinks, and they decide
what to do. That means you can watch its alerts for a week before you let
anything act on them.

## What it does, in short

- **Three alert levels.** *Verify* means "have a look". *Deter* means
  "something's not right, scare them off" (lights on, say). *Alarm* means "this
  looks like a break-in".
- **It knows who's home.** The house is *family*, *guest*, *service* (cleaners,
  a dog walker) or *vacant*, worked out from phones, a calendar, sensors and
  door codes. On top of that, *night* means everyone is in bed. The same open
  door means something different in each.
- **It builds up slowly, and calms down slowly.** A single odd event stays
  small. Several together climb quickly. Once an alert level is reached, it
  stays there for 30 minutes after things go quiet, then steps down one level
  at a time. See [How suspicion builds](#how-suspicion-builds).
- **Repeats don't pile up.** The same sensor going off again and again counts
  for less each time, so a jumpy motion sensor or a pet walking from room to
  room can't set off the alarm on its own.
- **Break glass: a door opened with a key.** If a lock is opened by hand and
  nobody inside was up and about just before, SIEM treats it as someone using
  a key from outside. That jumps straight to *alarm* when the house is empty or
  it's night, and to *deter* when the family is home and awake. It doesn't
  count when someone just got home, or in guest and service mode.
- **It notices when sensors go quiet.** A sensor offline for a few minutes (a
  battery swap, an update) doesn't matter. One offline for more than half an
  hour while nobody's home counts a little. A whole hub going offline at once
  (say, a Zigbee stick) counts a lot when nobody's home or everyone's asleep,
  because everything on it has gone blind.
- **It gets more suspicious over days.** Someone trying the gate on Monday and
  the shed on Tuesday makes a door on Wednesday count for more, and after a
  week of it, a door at night is an alarm on its own. Casing a house over
  several days looks different from a one-off.

## What you need

- Door, window or motion sensors, assigned to areas (rooms) in Home Assistant.
- Something that knows when each person who lives there is home, usually
  their phone. That can be the Home Assistant app, or your router seeing their
  phone on the Wi-Fi.
- Automations that do something with SIEM's alerts. The
  [ready-made blueprints](#blueprints) are an easy start.

## Nice to haves

Each of these adds something. None of them is required.

| Add | What you get |
| --- | --- |
| An alarm panel, such as [Alarmo](https://github.com/nielsfaber/alarmo) | Add `binary_sensor.siem_alarm_trigger` to it and SIEM's alarm level sets off your alarm. Arming it for the night also tells SIEM everyone's in bed. SIEM only reads the panel, never changes it. |
| [Lock Code Manager](https://github.com/raman325/lock_code_manager) (LCM) | SIEM knows which code opened a lock and shows its name, and warns you if a code you switched off still works. Z-Wave JS locks report codes without it. |
| A calendar, such as [Local Calendar](https://www.home-assistant.io/integrations/local_calendar/) | Events named `Guest: ...` or `Service: ...` set the house mode. |
| A [Workday](https://www.home-assistant.io/integrations/workday/) sensor, a schedule or a helper | Guest or service mode while it's on, such as on the cleaners' day. |
| An [AI task](https://www.home-assistant.io/integrations/ai_task/) entity | A daily summary written in plain English instead of raw counts. OpenAI, Anthropic, Google and Ollama all provide one. |
| Cameras | A snapshot from the room with each alert. |
| Wi-Fi motion sensors | Notice someone standing at a door that never opened. These are small ESP32 boards running [ESP-CSI](https://github.com/espressif/esp-csi) or [ESPectre](https://github.com/francescopace/espectre) that sense movement from changes in the Wi-Fi signal. |

## Install

1. In HACS, open the three-dot menu, then **Custom repositories**. Add
   `https://github.com/zacs/ha-siem` with the type *Integration*.
2. Install **SIEM Security** and restart Home Assistant.
3. Go to **Settings > Devices & services > Add integration** and pick
   *SIEM Security*.

## Setup

Setup asks about:

- **Rooms.** Pick the areas to protect.
- **Each room.** Filled in from what Home Assistant already knows about that
  area. Check it and add anything it missed. Tick *Outdoors* for a yard, porch
  or driveway: activity there only means someone is outside.
- **The whole house.** Who lives there and their phones, guests' phones, door
  locks, water and power sensors, the calendar, your alarm panel, and what
  "night" means in your house.
- **The daily summary.** Which AI task to use, and when to send it.

You can change any of it later from the integration's **Configure** menu.
[Sensors, settings and scores](docs/sensors.md) explains each setting.

Two things live outside setup:

- **Guests and service visits.** On the calendar you picked, an event whose
  name starts with `Guest:` puts the house in guest mode, and `Service:` in
  service mode. A guest or service sensor that is on does the same. Guest mode
  ends two hours after the event, or later if the house hasn't been quiet for
  an hour by then. Service mode ends with the event. Someone you let in with a
  door code keeps guest mode on until they leave.
- **Setting off your alarm.** Add `binary_sensor.siem_alarm_trigger` to your
  alarm panel as an always-on sensor (in Alarmo, type *other*). It turns on
  after an incident has stayed at alarm for a minute. That minute gives a
  phone that's slow to say you're home the time to call it off. It stays on
  until the score is back below deter.

## Blueprints

SIEM only reports; these blueprints turn its reports into phone alerts and
lights. Import one, pick your phones or lights, and save.
[Blueprints](docs/blueprints.md) has every option, and what Mattermost needs
for its buttons to work. Prefer plain YAML you keep under source control? The
same four are in [`packages/`](packages).

| Blueprint | What it does | Import |
| --- | --- | --- |
| SIEM alerts to phones | Pushes alerts to phones with label buttons; the notification updates when someone answers | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/create-link/?redirect=blueprint_import&blueprint_url=https%3A%2F%2Fgithub.com%2Fzacs%2Fha-siem%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsiem%2Fmobile_app.yaml) |
| SIEM escalation | Tells more phones, then runs your actions, when nobody answers in time | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/create-link/?redirect=blueprint_import&blueprint_url=https%3A%2F%2Fgithub.com%2Fzacs%2Fha-siem%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsiem%2Fescalation.yaml) |
| SIEM deterrence | Lights the room at deter and the house at alarm, plus a siren or anything else you add | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/create-link/?redirect=blueprint_import&blueprint_url=https%3A%2F%2Fgithub.com%2Fzacs%2Fha-siem%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsiem%2Fdeterrence.yaml) |
| SIEM alerts to Mattermost | Posts alerts, with the timeline and snapshot, to a channel with label buttons | [![Import](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/create-link/?redirect=blueprint_import&blueprint_url=https%3A%2F%2Fgithub.com%2Fzacs%2Fha-siem%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fsiem%2Fmattermost.yaml) |

**Answering an alert is optional.** Each alert has buttons (*False alarm*,
*That's me*, *Real*, *Guest*). Tapping one marks that incident, and the
notification changes to show who answered. SIEM learns a little from your
answer, and the escalation blueprint stops. If you never tap anything, that's
fine: SIEM works the same, and alerts calm down on their own.

## Alerts and events

SIEM shows what it thinks in a few entities (listed below), and announces
everything else as two events:

- `siem_notification` for every message: verify, deter, alarm, break glass
  (a door opened with a key), sensor outages, changes to who's home, and the
  daily summary. Each has a title and a plain-text message.
- `siem_incident` when an incident opens, changes level, closes or is
  answered.

[Events](docs/events.md) lists every field, with an example automation.
Lights, speakers or anything else your automations switch on in response
never count against you: SIEM sees that Home Assistant did it.

**Upgrading from 0.0.6?** Long sensor outages now have their own *Sensor
outages* alert. If you picked the phone blueprint's *Alerts* yourself, add it,
or you'll stop hearing about them.

## How suspicion builds

No single event has to be decisive. Suspicion builds on three time scales, all
by itself:

- **Minutes: things that go together.** A door, then someone inside, then a
  light: each counts for more after the one before. This is the score below,
  and it's what reaches *alarm* during a break-in.
- **Half an hour: it doesn't let go quickly.** Once an incident reaches a
  level, it stays there for 30 minutes after things go quiet, so an intruder
  who stands still doesn't end the alarm.
- **Days: it remembers.** Every incident while the house is empty or
  everyone's asleep leaves a little suspicion behind, which halves every two
  days. Different kinds of sign add up (a gate, then a shed, then a door
  handle); the same thing again and again doesn't (the fox in the yard every
  night). The next time someone tries the house, that suspicion is added to
  the score. `sensor.siem_suspicion` shows it.

It never goes the other way on its own: a suspicious week makes the next real
event count for more, but can't raise an alert when nothing is happening.

## How scoring works

Think of it as a bucket of points that slowly drains.

- **Things that happen add points.** A door opening while nobody's home adds
  40. The same door while the family is home and awake adds nothing, but
  counts again once everyone's in bed.
- **Points drain away.** They halve every 15 minutes, so one odd event fades
  out on its own.
- **The total sets the level.** 20 points is *verify*, 50 is *deter*, 80 is
  *alarm*.
- **Some things count more together.** A door, then someone moving inside,
  scores more than either alone.
- **Some things never count.** Anything Home Assistant did itself, such as an
  automation turning on a light or moving the blinds.
- **The same sensor again counts for less.** Half the second time, a quarter
  the third, and so on. A sensor that keeps going off with nobody there is
  also turned down automatically, and recovers over a few weeks.
- **Levels hold, then step down.** Once an alert reaches a level, it stays
  there for 30 minutes after things go quiet, then drops one level at a time.
  Someone arriving home brings it down at once.

The detail is in:

- [How scoring works](docs/scoring.md): the rules and their points, chains,
  suppressors, house modes and night, in detail.
- [Sensors, settings and scores](docs/sensors.md): why each rule scores what
  it does, and what each setting is for.
- [In practice](docs/scenarios.md): about fifty end-to-end scenarios, from the
  mail carrier to a break-in at 3 a.m., and what SIEM does in each.

## Known limits

- **Everyone who lives there needs a tracker.** If someone at home has none,
  SIEM thinks the house is empty once everyone else leaves, and their
  footsteps look like an intruder's. Add their phone as an extra tracker (your
  router can do this without the Home Assistant app), or set the mode by hand.
- **At night, SIEM has to guess who opened a door.** If one of you just walked
  down the hall, a door opening right after looks like you going out, for up
  to half an hour. Anything that keeps happening after that counts again. And
  if you go out without passing a motion sensor, it looks like someone coming
  in, so put one on the way to each outside door. An alarm panel armed for the
  night is still the backstop.
- **Most locks can't tell a key from the inside knob.** SIEM guesses: a hand
  unlock with nobody up and about inside just before is treated as a key from
  outside.
- **Late phones.** If your phone says you're home only after you're already
  inside, you get the alerts your arrival set off. Your phone arriving cancels
  them, and the alarm trigger waits a minute for it, but a phone that's several
  minutes late can still set off the alarm. A bigger home zone, or a Wi-Fi
  tracker as well, helps.
- **Changes made outside Home Assistant** (a Hue or Lutron schedule, the
  vendor's app, Matter from another controller) leave no trace in Home
  Assistant and look like a hand on the switch. Make schedules in Home
  Assistant, or leave those lights out.
- **Power sensors are for appliances people switch on**: a TV, a kettle, a
  coffee maker. One named like a fridge, freezer, heater or pump is ignored,
  and even a kettle only backs up a door or someone in a room. A fridge on a
  plug called "Plug 3" still looks like someone using it, so name it or
  leave it out.
- **Pets** set off motion sensors. Set the ones they reach to weak.

## Entities and actions

| Entity | What it shows |
| --- | --- |
| `sensor.siem_risk_score` | The live score, with `top_contributors` and `incident_id` |
| `sensor.siem_tier` | `none`, `verify`, `deter` or `alarm` |
| `sensor.siem_incident` | The open incident's id, with `started`, `room`, `mode`, `night`, `person`, `entities` (every entity that has added to the score, recorded in history) and the `timeline` (not recorded) |
| `sensor.siem_house_mode` | Who is home: `vacant`, `guest`, `service` or `family` |
| `select.siem_house_mode_override` | Force a mode, or `auto` |
| `sensor.siem_recommended_alarm_mode` | `armed_away`, `armed_night`, `armed_home` or `disarmed` |
| `binary_sensor.siem_night` | On when SIEM treats it as night: from your bedtime sensor or alarm panel when the family is home, otherwise from the night window. See [Night](docs/scoring.md#night) |
| `sensor.siem_suspicion` | How suspicious the last few days have been, 0 to 100, with each kind of sign in `kinds` |
| `binary_sensor.siem_alarm_trigger` | On once an incident has stayed at alarm for a minute without anyone arriving home, until the score drops below deter |
| `select.siem_label_last_incident` | Answer the open or most recent incident (optional) |
| `event.siem_incident` | `opened`, `tier_changed`, `closed` and `labelled`, for automations built in the UI |

Actions: `siem.label_incident`, `siem.run_digest` (which can also try another
AI task, or preview without sending; see [the digest](docs/events.md#the-digest)),
`siem.reset_weights` and `siem.set_house_mode`.

## More

- [Blueprints](docs/blueprints.md): each blueprint, labelling from
  notifications, and SIEM's label webhook. [Packages](packages/README.md):
  the same automations as plain YAML.
- [Events](docs/events.md): every field of SIEM's events, labelling and the
  digest.
- [How scoring works](docs/scoring.md),
  [Sensors, settings and scores](docs/sensors.md) and
  [In practice](docs/scenarios.md).
- [Development](docs/development.md): running the tests, a dry run with a fake
  house, and adding a rule.
- [Changelog](CHANGELOG.md): what changed since the last release.

## License

MIT, see [`LICENSE`](LICENSE).
