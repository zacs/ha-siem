# How scoring works

The scoring model is opinionated, and it lives in code: which rules exist,
what sets them off, how they chain, the suppressors, the house mode timings
and how labels learn. **Configure** lets you change a few numbers when the
defaults don't suit your house: each rule's points per house mode, the tier
thresholds, the half-life and the chain factors. Anything more means editing
`core/rules.py` (see [Adding a rule](development.md#adding-a-rule)). To see
why something did or didn't score, turn on **Enable debug logging** on the
integration's page. The reasoning behind each rule's points is in [Sensors,
settings and scores](sensors.md).

## What physically happened

SIEM only cares about Home Assistant users for one thing: telling what Home
Assistant did from what happened in the house. A hand on a switch, a door, a
person in a room count. Anything Home Assistant did never counts: an
automation or script on any trigger, you in the app, Alexa or Google Assistant
through Home Assistant Cloud, Apple Home through HomeKit Bridge, or an
integration such as [Presence
Simulation](https://github.com/slashback100/presence_simulation). Every one of
those reaches the house through a service call, and every state change it
causes carries the call's context. Two kinds of change carry no context of
their own, so SIEM links them back: a light that reports back slowly after
Home Assistant switched it (within 30 seconds), including a member of a light
group or a scene it switched, and an appliance whose power climbs after Home
Assistant switched something in the same room (within two minutes), like a
lamp's smart plug or a TV through its integration. Motion in a room where Home
Assistant moved the blinds or shades in the last two minutes doesn't count
either.

## What never counts

An entity coming back after a restart or a reconnect, even if it comes back
on; only a real off-to-on change counts. A sensor that is unavailable for less
than two minutes.

## The score

Each event adds `points × weight`, halving every 15 minutes. The score is the
sum, capped at 100. Verify starts at 20, deter at 50 and alarm at 80. An
incident opens with the first event that scores, collects every event within
five minutes of the last one (or while its score is still above 5, or while
it holds a tier), and closes once its tier is back to none and its score has
been below 5 for 30 minutes. The same entity scores the same rule at most once
every five minutes, so a door used to come in and to go out is one visit, and
lights count once per room, because one switch can turn on a whole group of
bulbs.

Nobody has to answer an incident: SIEM runs on its own, and an incident fades
back to normal by itself. But slowly. Its tier goes up with the score at once,
and holds for 30 minutes after the score was last at it (**Tier hold** in
**Configure**), then steps down one tier at a time, 30 minutes each. Without
the hold, a door and then someone inside would fall from alarm to deter in
about eight minutes if the intruder stood still. A resident or guest arriving,
or someone let in, brings the tier down with the score at once.

The alarm trigger turns on once an incident has held the alarm tier for a
minute, unless a resident or guest arrived or someone was let in meanwhile:
that minute is for a phone that reports home a little late. The score decays a
little in that minute (a door and then a motion sensor, at 83, is 79 a minute
later), which doesn't matter. The trigger then stays on until the score is
back below deter, not the held tier: the panel latches by itself.

The same sensor going off again soon counts for less each time: half after
once, a quarter after twice, and so on, across incidents. Each time it went
off counts half as much an hour later, so a sensor that has been quiet for a
few hours counts in full again. A chatty presence sensor going off every five
minutes (one that picks up the neighbours through a wall) is one sign
repeated: in an empty house it makes one deter, peaking around 66, then fades
to nothing while it keeps going, and the incident closes. Someone in a room
also goes by the rule rather than the sensor, so motion in three rooms (one
pet, with motion sensors not set to weak) is a deter at most. A second door, a light in
another room or a drawer is new evidence and counts in full. Someone outside
is the exception, since someone hanging around is meant to build up, slowly;
so are break glass, outages and coming back, which count once anyway.

## Rules

Points are for the house modes vacant, guest, service and family, and a fifth
column for [night](#night) with the family or guests home, when they are in
bed. With anyone trusted home and awake, SIEM stays out of the way: only lock
trouble scores. At night it watches the house again; see below. Rules marked
*exterior* score 1.5 times as much at night, whoever is home.

| Rule | Points | Fires when |
| --- | --- | --- |
| `exterior_door_opened` | 40, 0, 0, 0, 40 | An exterior door or window opens (exterior) |
| `gate_opened` | 30, 0, 0, 0, 30 | A perimeter contact with the word *gate* in its name opens (exterior) |
| `outbuilding_opened` | 30, 0, 0, 0, 30 | A contact on a shed, storage box or the like, in an outdoor room, opens (exterior) |
| `door_csi_motion` | 5, 0, 0, 0, 5 | A Wi-Fi motion sensor sees someone at a door that is closed and hasn't opened in the last 60 seconds (exterior). Only adds to an incident something else began; see [Backing up](#backing-up) |
| `exterior_occupied` | 10, 0, 0, 0, 10 | Someone is outside; see below (exterior) |
| `interior_occupied` | 50, 0, 0, 0, 50 | Someone is in a room; see below |
| `interior_door_opened` | 40, 0, 0, 0, 40 | A fridge, freezer, pantry, cabinet, cupboard, drawer or closet contact opens indoors |
| `light_physical` | 45, 0, 0, 0, 45 | A light is turned on at the switch |
| `appliance_on` | 15, 0, 0, 0, 15 | A room's power sensor rises above its threshold (default 30 W). Never one whose name reads as a fridge, freezer, heater, pump or the like. Only backs up someone inside |
| `water_flow` | 15, 0, 0, 0, 15 | Water flow rises above its threshold. Only backs up someone inside |
| `load_residual` | 10, 0, 0, 0, 0 | House power, minus loads that run on their own, steps up and stays up. Only backs up someone inside |
| `manual_unlock` | 80, 0, 0, 50, 80 | Break glass: a door unlocked with a key. Scores at least what it takes to reach alarm (vacant, night) or deter (family); see [Break glass](#break-glass) |
| `pin_not_allowed` | 30, 30, 30, 20, 20 | A code Lock Code Manager has switched off still opens a lock |
| `keypad_lockout` | 40, 40, 40, 30, 30 | A lock reports a keypad lockout after repeated bad codes; one wrong code does not count, and few locks send this |
| `sensor_offline` | 15, 0, 0, 0, 0 | A door, window, motion or Wi-Fi motion sensor, or a lock, stays unavailable for half an hour, or is newly unavailable when Home Assistant starts and stays so. One back sooner doesn't matter: a battery swap, a re-pair, an update. One sensor alone stays below verify; more in the same incident add two thirds as much again, once. The same sensor counts at most once an hour, and an outage already known before a restart isn't counted again. An entity removed from Home Assistant isn't offline: it's left out, and a repair lists it |
| `hub_offline` | 50, 0, 0, 0, 30 | A hub goes offline: 80% or more of the sensors one integration provides (a Zigbee or Z-Wave stick, a bridge, an MQTT broker), at least four of them, unavailable for five minutes. Every sensor on it is blind, which is when nothing else can score: a log source gone silent. Its sensors don't count again one by one, and it counts once until most of them are back, restarts included |
| `return_visit` | 30, 0, 0, 0, 30 | Someone probes the house (a gate, a shed, a door, the Wi-Fi motion at a door, a lock) while it's empty or at night, after other incidents in the last few days. Scores the [house suspicion](#coming-back), up to these points |

## Someone in a room

Camera person detection (an occupancy sensor with the word *person*,
*persons* or *people* in its name), occupancy, presence and Bayesian sensors
are strong, motion sensors medium (60% of the points), sound sensors weak
(30%). You can change an entity's
strength in **Configure**. A room scores once per five minutes at the level of
its strongest sensor, times 1.3 when two sensors on different devices agree
within a minute (a presence sensor's several radars are one device). A weak
sensor alone never opens an incident, and adds to one only once a door, a
light or someone seen says a person may be inside, which is what to do with
motion sensors a pet sets off. Motion in a room where Home Assistant moved the
blinds or shades in the last two minutes doesn't count: it's the blinds.

## Someone outside

In an outdoor room, motion, person detection, a light that turns itself on (a
floodlight's own sensor) and contacts such as a shed or mailbox all mean the
same thing: someone is outside. The whole outdoors counts once per ten
minutes, at its strongest source, times 1.3 when two agree. A visit to the
front door is a few points; someone hanging around builds up slowly; someone
who also opens the gate or a door is another matter. Power sensors in outdoor
rooms are not used.

## At night, with someone home

At night with the family or guests home, they are in bed, and SIEM watches the
yard, the doors and the windows the way it watches an empty house. It tells
one of you from an intruder by the order of events. Someone moving inside first and then a
door or gate is one of you going out: inside means a sensor that came on in
the last two minutes, or one that came on in the last fifteen and is still on,
but not a weak one, which may be the dog. A lock unlocked by hand just after
that keeps them up, the thumb-turn on the way out; in a quiet house it says
nothing, since a key or a picked lock from outside is reported the same way.
The doors and the yard are then
yours until fifteen minutes after your last sign out there. The same goes for
ten minutes after a resident or guest arrives home or someone is let in.
Never for more than 30 minutes from when someone went out, came home or was
let in, however much keeps happening out there: what still happens after that
counts, so an intruder can't hide behind someone who went out to the yard.
Anything else that opens a door, window or gate counts in full. Inside
(motion, lights, the fridge, water) counts only in the five minutes after an
entry that counted: the intruder moving in. Hand unlocks, outages and power
steps don't count. An empty house at night needs none of this: everything
counts, as it does by day, with the doors and the yard 1.5 times.

## Locks

Lock Code Manager reports hand and code unlocks for every lock it supports,
and SIEM also reads Z-Wave JS lock notifications directly. Matter locks report
the code but not hand unlocks. A code the lock accepts lets someone in:
whoever typed it was given it, so SIEM doesn't need to know whose it is. The
same goes for Home Assistant unlocking a lock, or opening a garage door, gate
or door cover, from the app, a voice assistant, Apple Home or an automation.
With the family away, someone let in with a code or an unlock is inside until
a door opens; see
[Someone let in is inside until they go out](#someone-let-in-is-inside-until-they-go-out).

## Chains

Some rules mean more after others, within five minutes in the same incident:
an entry (`exterior_door_opened` or `door_csi_motion`) then
`interior_occupied` scores 1.5 times; `gate_opened` then an entry 1.5 times;
`interior_occupied` then `light_physical`, `appliance_on` or
`interior_door_opened` 1.5 times; `hub_offline` then an entry or someone in a
room 1.5 times; and anything after `manual_unlock` twice.
The first rule has to come before the second first scored in the incident:
someone already in a room when the door's Wi-Fi motion fires did not come in
through that door.

## Backing up

Some signs say nothing on their own, because things do them by themselves: a
fridge's compressor, a water heater keeping its tank hot, an ice maker
filling, a Wi-Fi motion sensor fooled by the signal. `appliance_on`,
`water_flow` and `load_residual` never open an incident, and add to one only
once it holds something that says a person may be inside: an exterior door,
someone in a room, a contact on something you open, a light at the switch, a
key (break glass) or a disabled code. `door_csi_motion` likewise needs one of those,
or a gate, a shed, someone seen outside or a keypad lockout.

## Coming back

Each visit on its own may stay a verify or less: a gate at 1 a.m., the shed
the night after. Someone coming back is casing the house, which is what
traditional security monitoring watches for over days, not minutes. IT
security tools do it by keeping a risk score against each computer for a day
or a week, and counting different kinds of trouble rather than the same thing
again and again. SIEM keeps one for the house: the *house suspicion*, in
`sensor.siem_suspicion`.

Every incident in an empty house or at night adds to it when it closes, once
for each kind of sign it held, however many times that sign went off:

| Kind | Rules | Adds | At most |
| --- | --- | --- | --- |
| Perimeter | `gate_opened`, `outbuilding_opened`, `door_csi_motion` | 15 | 30 |
| Entry | `exterior_door_opened` | 20 | 40 |
| Inside | `interior_occupied`, `interior_door_opened`, `light_physical`, `appliance_on`, `water_flow`, `load_residual` | 20 | 40 |
| Lock | `manual_unlock`, `pin_not_allowed`, `keypad_lockout` | 20 | 40 |
| Outage | `sensor_offline`, `hub_offline` | 10 | 20 |
| Outside | `exterior_occupied`, only alongside another kind | 5 | 10 |

It halves every two days, and tops out at 100. Each kind has a ceiling, so the
same thing every night saturates and variety keeps adding: a gate one night,
the shed the next and a door handle the one after add up to far more than the
gate three times. Someone merely seen outside adds nothing on their own, so
the fox in the yard every night doesn't either.

What doesn't count: an incident that someone arriving home or let in
explained; one labelled *False alarm*, *That's me* or *Guest* (a label after
it closed takes back what it added); and one that was a single sensor going
off again and again, the chatty sensor below, unless other kinds of sign in
the last few days say it isn't alone.

When someone probes the house again (a gate, a shed or storage box, an
exterior door, the Wi-Fi motion at a door, a key, a disabled code or a keypad
lockout) while it's empty or at night, with the suspicion at 5 or more,
`return_visit` adds the suspicion to the incident, up to 30 points, once.
A gate at 1 a.m. is a verify (45); the next night a deter (56); the night
after a stronger one (63). After a week of casing, a door opening at night in
an empty house (60, a deter in a calm week) is an alarm. Suspicion never
raises an alert by itself: something has to happen now.

## Suppressors

A resident or tracker arriving home switches the house to family and takes off
at least 60 points, or everything scored in the ten minutes before if that is
more: a phone that reports home a little after its owner walked in explains
what they set off. A guest's tracker arriving does the same and switches the
house to guest; a phone joining your Wi-Fi usually does so a little after its
owner walks in.

Every tracker at home counts for who is home, the moment it says so. Only
the cancelling waits for a real arrival: someone who was away and walked
in. A phone that drops off the Wi-Fi and rejoins while its owner was inside
all along didn't set anything off, and at 3 a.m. it must not cancel what an
intruder did. So the points come off only when the tracker had been away for
ten minutes or more since it last left home (passing through another zone on
the way back doesn't restart the count) and isn't just back from unavailable (a router
restarting); not for a resident's phone while their person entity stayed
home (their watch kept them home); and not for a guest's phone while someone
let in with a code is inside.

Letting someone in (a code, an unlock or a garage opened from Home Assistant)
takes 40 off, switches the house to guest and records the code's name, when
Lock Code Manager knows it, as the incident's person.

## Labels

Labelling is optional. SIEM is meant to run on its own; nobody has to answer
anything, and the weights look after themselves (below). Label an incident
from the buttons on its notifications, from `select.siem_label_last_incident`,
or with the `siem.label_incident` action ([all the ways](events.md#labelling))
if you want to.

A weight belongs to a sensor, not a rule. *False alarm* lowers the weight of
the one or two sensors that added the most points to the incident by 10%,
to no less than 0.5; *Real* raises them by 10%, to no more than 1.5. The
other sensors in it are bystanders and stay as they were, and so does every
other sensor of the same kind. At the floor, a door and then someone inside
still reach deter. `sensor_offline` stays at 1.0 or below whatever the
labels: one sensor dropping out never reaches verify. *That's me* and *Guest*
are recorded and leave the weights alone: the sensors were right and presence
detection was late, and lowering the weights would only blunt the next real
break-in.

Without any labels, SIEM turns a chatty sensor down by itself. When an
incident closes unlabelled without reaching alarm, and one sensor made half
its points or more going off three times or more, that sensor's weight goes
down by 5%. Not in an empty house or at night when other kinds of sign in the
[house suspicion](#coming-back) are 10 or more: then it isn't chatty, it's
someone coming back. A door that opened once is left alone. Every weight, however it
moved, drifts back towards 1.0, halving the distance every 30 days, so a
sensor turned down last winter is trusted again once it has been quiet.

An incident counts each label once. Pressing *False alarm* on two phones, or
twice on one, lowers the weights once. The changes, and which incident and
label made them (`noise` for SIEM's own), are kept (the last 200) and counted
in the digest; `siem.reset_weights` puts every weight back to 1.0. Weights
from before 0.0.7, kept by rule, still apply as a second factor and drift
back like the rest.

## House mode

The house mode is who is home. Family while any resident or tracker is home
and for 30 minutes after. Guest while any guest's device tracker is home and
for 30 minutes after, the same grace a resident gets. Guest while someone let
in from outside is inside (below). Also guest during a `Guest:` event or
while a guest sensor is on, and after either one ends or someone was let in
some other way, until two hours have passed and the house has been quiet for
an hour. Quiet means no doors, switches, water or appliances; motion doesn't
count, so a pet can't hold guest mode open. With the family home, the guest
clock ends at the two hours: their own comings and goings say nothing about
guests. Service during a
`Service:` event or while a service sensor is on, but never inside the night
window: nobody works in the house at 2 a.m., so the house is vacant then. The
calendar and the sensors add up: either one is enough. Vacant otherwise.
`select.siem_house_mode_override` forces a mode, and the choice survives
restarts until you set it back to auto. A forced service goes by the night
window like an automatic one: vacant inside it, service again in the
morning. Every digest ends with the house mode,
and says so while a mode is forced, with the date it was set.

### Someone let in is inside until they go out

When a door lock opens for someone outside (a code typed at its keypad, or
Home Assistant unlocking it) and no resident is home, or only lingering (the
house-sitter arriving ten minutes after you drive off), SIEM watches the door
contact sensors for them coming in. Once one opens, SIEM takes it that they
are inside. It holds guest mode however quiet the house is, whatever their
phone does, through the night and across restarts: a house-sitter's phone
dropping off the Wi-Fi at 1 a.m. doesn't leave an empty house.

Coming in is the first exterior door contact sensor to open within five
minutes of the unlock. The same one opening again within a minute (the door
bouncing, or held open for the bags) is still them coming in. If no door
contact sensor opens in those five minutes, perhaps nobody came in (an unlock
from the app for a plumber who never turned up), and the guest clock runs
from the unlock instead.

Guest mode holds until an exterior door contact sensor opens again: someone
may be going out. The dog walker leaving a minute and a half after coming in
counts. Guest mode then holds for 30 more minutes, in case whoever opened the
door is only taking the bins out. If someone moves inside after the first
five minutes, not everyone left, and guest mode holds until a door opens
again. Someone moving inside is motion or presence that isn't weak, a
presence sensor that is still on, a light switched by hand, a contact on
something you open (the fridge, a closet), the water or an appliance. If
nobody does, the house is vacant 30 minutes after the door opened, unless a
guest's tracker, the calendar or a guest sensor still says guests are home.

- **Unlocking the door lock by hand isn't someone let in.** The thumb turn is
  someone already inside, and on its own it starts nothing.
- **Window and gate contact sensors don't count,** coming in or going out.
  The garage door's counts only if you said people leave the house through
  it; see [the garage door](sensors.md#the-garage-door).
- **A garage door, gate or door cover opened from Home Assistant** lets
  someone in, but doesn't say anyone came inside, so it starts the guest
  clock instead.
- **With the family home,** a code only starts the guest clock, as before;
  family mode comes first anyway.
- **A resident coming home ends it.** Often it was their own code, their
  phone a little late; either way the family is home to say who is. Once
  they leave again, only guests' trackers, the calendar or a guest sensor
  hold guest mode.
- **A pet counts as someone inside** if its motion sensors aren't set to
  weak. Set them to weak, as you would anyway, and the dog can't keep guest
  mode on after the house-sitter goes out.

## Night

Night isn't a house mode: it adjusts whichever mode the house is in, and
`binary_sensor.siem_night` shows it. Who is home decides where it comes from:

| Who is home | It is night while |
| --- | --- |
| The family | The bedtime sensor you picked is on, or the alarm panel you picked is armed night (either one counts; pending or triggered keeps the panel's). The night window stands in only when you picked neither, or for one that is unavailable. |
| Only guests | Inside the night window. Guests rarely have a bedtime sensor or arm the panel, so the clock decides; if the sensor is on or the panel is armed night, that only makes it night sooner, and nothing ends it before the window does. |
| Nobody, or a contractor | Inside the night window. Service mode never holds inside it, so the house is vacant then. |

The night window is your household's usual night hours, midnight to 5:30
unless you change it.

What night changes:

- **Outdoor rules count 1.5 times,** whoever is home.
- **With the family or guests home,** rules score their night points (the
  fifth column above) and the order of events decides what counts; see
  [At night, with someone home](#at-night-with-someone-home).
- **A weak sensor alone can't open an incident,** the same as in an empty
  house, so the dog padding about doesn't start one.

A forced mode says who is home, not that SIEM should stop watching: a forced
family or guest still has its night. A forced vacant stays exactly that, with
the night window deciding night. A forced service is vacant inside the night
window, like an automatic one, and service again in the morning.

## Recommended alarm mode

Armed away while vacant, armed night inside the night window when someone is
home, and disarmed by day and during service visits. It follows the night
window, not night: night with the family home follows the panel, and a panel
that followed a recommendation that follows the panel could get stuck in
armed night.
SIEM only publishes it, as `sensor.siem_recommended_alarm_mode`; it never arms
or disarms anything. If you want your panel to follow it, that's an automation
of your own.

## Alerts

Verify raises an alert once per incident, and again if the score doubles.
Deter and alarm raise one every time the incident climbs to them; since a tier
holds for half an hour, a score hovering around a threshold doesn't alert
again and again. Break glass
raises one when someone opens a door with a key, as it escalates the incident;
see [Break glass](#break-glass). A sensor unavailable for over an hour in an
empty house raises an outage alert, once per outage.

## Break glass

Break glass is someone opening a door with a key: a deliberate or emergency
way in, which escalates at once instead of waiting for the score to build up.

Most locks report a key from outside and the thumb-turn inside the same way,
as a hand unlock, so SIEM goes by what came before it:

- **Someone up inside just before** (a sensor that came on in the last two
  minutes, or one that came on in the last fifteen and is still on, not a weak
  one) is someone turning the thumb-turn on their way out. Nothing scores.
- **A resident or guest whose phone came home in the last ten minutes, or
  someone let in,** is using their key. Nothing scores.
- **Otherwise it's a key, and break glass.** The incident goes straight to
  alarm in an empty house or at night with everyone in bed, and to deter with
  the family home and awake. A `break_glass` alert goes out with it. Guest and
  service modes expect someone with a key, so it scores nothing there.

`manual_unlock` scores whatever it takes to reach that tier, whatever the
labels have done to its weight, and never less than its points in the table. A resident whose
phone reports home in that minute still brings the score down before the
trigger turns on. Set a mode's points to 0 to turn break glass off for it.

A keypad lockout isn't break glass: nobody got in. It scores like anything
else, which is a verify on its own.