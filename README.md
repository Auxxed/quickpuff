# QuickPuff

[![tests](https://github.com/Auxxed/quickpuff/actions/workflows/tests.yml/badge.svg)](https://github.com/Auxxed/quickpuff/actions/workflows/tests.yml)

QuickPuff is unofficial and not affiliated with Puffco.

It is a Linux desktop and command-line companion for the Peak Pro and the Proxy. The phone app is the official way to run them, and it keeps the only Bluetooth connection. QuickPuff holds that link on your computer instead, so you can set the heat, the lights, and a history that stays on disk, without picking the phone up.

The Bluetooth protocol is reverse-engineered, so a firmware update can break a command. Use it yourself, where that is legal, and only if you are old enough to use the device where you live. The Pivot is not supported.

Website: **https://auxxed.github.io/quickpuff/**

## Contents

- [Quick start](#quick-start)
- [What it does](#what-it-does)
- [Supported devices](#supported-devices)
- [Install](#install)
  - [Without Omarchy](#without-omarchy)
- [Update](#update)
- [Remove](#remove)
- [Using it](#using-it)
  - [Showtime, sounds and the demo](#showtime-sounds-and-the-demo)
  - [Lantern colors](#lantern-colors)
  - [On the rest of the desk](#on-the-rest-of-the-desk)
  - [Flavour first](#flavour-first)
  - [Wrapped](#wrapped)
  - [Notifications and reconnecting](#notifications-and-reconnecting)
  - [Where the usage numbers come from](#where-the-usage-numbers-come-from)
- [Command line](#command-line)
- [Bluetooth adapter](#bluetooth-adapter)
- [What it touches](#what-it-touches)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)

## Quick start

About a minute, once the Peak or Proxy is awake and the phone app has let go of it. The device only keeps one Bluetooth connection.

**Omarchy**

```bash
omarchy plugin add https://github.com/Auxxed/quickpuff --enable && ~/.config/omarchy/plugins/auxxed.quickpuff/install.sh
```

Click the bar widget and choose **Connect**. If a step fails, `quickpuff doctor` names the command that fixes it.

**Any other Linux desktop** (Python 3.10 or newer, BlueZ, systemd):

```bash
git clone https://github.com/Auxxed/quickpuff.git
cd quickpuff
./install.sh
quickpuff doctor
quickpuff scan
quickpuff connect
```

Nothing nearby to connect? `quickpuff demo` plays a full heat cycle through the bar and the panel. It does not heat the device or count a dab.

Install details, the Waybar snippet, and how to remove it are further down.

## What it does

- On Arch, Ubuntu, Fedora, Hyprland, Sway, GNOME, or KDE: heat, profiles, lights, the 80% charge limit, and switching between devices, from the `quickpuff` command. `quickpuff watch --waybar` prints a line when the status changes, so Waybar does not poll.
- Temperature, stealth mode, colour cycles, the fault log, and battery preservation, with the phone app closed.
- Dab history, notes, cleaning reminders, and the slow wear trends stay in files on this computer.
- On [Omarchy](https://omarchy.org/) there is also the panel: your Peak or Proxy drawn in its colourway, the live heat curve, 14 ready shows, Showtime, and a year wrapped.

<p align="center">
  <img src="screenshots/demo.webp" width="376" alt="A heat cycle in the QuickPuff panel: preheating with the live heat curve, ready, the session countdown, and the summary of the last session"><br>
  <sub><a href="https://github.com/Auxxed/quickpuff/releases/download/v0.9.2/quickpuff-0.9.2-trailer.mp4">Watch the 60-second trailer</a>: Showtime, the panel, all 14 ready shows and Wrapped</sub>
</p>

<table>
  <tr>
    <td align="center"><img src="preview.png" width="270" alt="Control tab: your Peak drawn in its colourway, heat, boost and stop, and the heat profiles"><br><sub>Control</sub></td>
    <td align="center"><img src="screenshots/control-showtime.png" width="270" alt="Control tab, further down: vapor, boost, the ready animation, Showtime and sounds"><br><sub>Control · Ready show and Showtime</sub></td>
    <td align="center"><img src="screenshots/lights.png" width="270" alt="Lights tab: lantern, brightness, stealth and the profile's colour"><br><sub>Lights</sub></td>
  </tr>
  <tr>
    <td align="center"><img src="screenshots/lights-cycles.png" width="270" alt="Lights tab, further down: colour cycles, palettes and saved lights"><br><sub>Lights · Cycles and saved lights</sub></td>
    <td align="center"><img src="screenshots/care.png" width="270" alt="Care tab: battery, cleaning and goals"><br><sub>Care</sub></td>
    <td align="center"><img src="screenshots/device.png" width="270" alt="Device tab: name, model, battery health and firmware"><br><sub>Device</sub></td>
  </tr>
</table>

Usage stats and history are not pictured. The shots that used to be here were from a real device (dates, streak, lifetime count). They can come back as sample data: a device renamed to something like QUICKPUFF, an obvious placeholder serial, and made-up dates. `quickpuff demo` plays a heat cycle, and it does not fill in that history.

## Supported devices

- **Puffco Peak Pro**, every colorway. Heat control, profiles, battery, usage,
  the fault log and LED colours all work across Peak Pro firmware versions.
  Firmware before AF stores LED colours in an older format; QuickPuff writes
  that format the way the Puffco app does, but it has only been tested on
  newer firmware so far. The Lava and Confetti cycles need firmware AF or
  newer, and React to inhales needs AG.
- **Puffco Proxy** (experimental — written against the Lorax protocol and
  covered by unit tests, not yet verified on live hardware). Heat control,
  profiles, battery, usage, saved lights and the Proxy's five LED moods
  (fade, spin, disco, split, fill) are wired up, and the panel draws the Proxy
  and hides Peak-only controls.
- Firmware from before Puffco's current Bluetooth protocol can't connect.
  Update it once in the Puffco app.
- More than one Peak or Proxy nearby (or a friend's): QuickPuff connects to one
  at a time and remembers every device it has met, keeping history, cleaning,
  saved lights and ramps per device. Switch from the header in the panel or
  with `quickpuff devices`, `quickpuff switch [name]`, and
  `quickpuff forget <name>` (or `quickpuff scan` and
  `quickpuff connect --mac AA:BB:...`).
- Any Bluetooth adapter BlueZ supports (see [Bluetooth adapter](#bluetooth-adapter)).
- The Puffco Pivot is not supported.

## Install

```bash
omarchy plugin add https://github.com/Auxxed/quickpuff --enable && ~/.config/omarchy/plugins/auxxed.quickpuff/install.sh
```

`omarchy plugin add` installs the bar widget. `install.sh` sets up what the
widget needs, all inside your home directory with no root access:

- a Python environment in `~/.local/share/quickpuff/venv` with the Bluetooth
  libraries from PyPI: [`bleak`](https://pypi.org/project/bleak/),
  [`cbor2`](https://pypi.org/project/cbor2/) and
  [`dbus-fast`](https://pypi.org/project/dbus-fast/), at the exact versions in
  `requirements.txt`, each checked against its SHA-256 before it installs
- the `quickpuff` command in `~/.local/bin`
- the `quickpuff-daemon` systemd user service, which holds the one Bluetooth
  connection the widget and the command share

If you add the plugin without running `install.sh`, the widget shows
**Finish setup**, which runs it in a terminal.

Requirements: Python 3.10 or newer, BlueZ, and systemd — all present on a
standard Omarchy install.

Then wake the Peak, keep it near the computer, and disconnect the Puffco phone
app (the Peak accepts one connection at a time). Click the QuickPuff widget and
choose **Connect**.

If something doesn't work, run `quickpuff doctor`. It checks Bluetooth, the
background daemon, the bar widget and your Peak, and prints the command that
fixes anything it finds.

### Without Omarchy

The bar widget, the panel and the on-screen shows need Omarchy, but the daemon
and the `quickpuff` command don't: they need Python, BlueZ and systemd, the
same as above. Clone the repository anywhere and run its `install.sh`; with no
Omarchy around it sets up the daemon and the command and skips the widget.

For a [Waybar](https://github.com/Alexays/Waybar) module, `quickpuff watch
--waybar` stays connected and prints a line each time the status changes
(about every 0.7 s while the Peak heats), so Waybar never polls:

```jsonc
"custom/quickpuff": {
  "exec": "quickpuff watch --waybar",
  "return-type": "json",
  "restart-interval": 5,
  "on-click": "quickpuff heat stop",
  "on-click-middle": "quickpuff refresh"
}
```

No click starts a heat cycle, since a stray click shouldn't heat the Peak; bind
`quickpuff heat start` yourself if you want one.

The text is the chamber temperature while it heats (with the seconds left) and
the battery otherwise. The CSS class is one of `idle`, `preheat`, `ready`,
`cool`, `clean`, `resting` or `disconnected`, so you can colour them:

```css
#custom-quickpuff.preheat { color: #ff9e3b; }
#custom-quickpuff.ready   { color: #ff4f4f; }
#custom-quickpuff.disconnected,
#custom-quickpuff.resting { opacity: 0.5; }
```

Notifications go through `notify-send`, so any notification daemon shows them.
**Match my theme** reads pywal's `~/.cache/wal/colors.json` when there's no
Omarchy theme. Handoff follows the lock through logind, which GNOME and KDE
keep up to date; a bare Hyprland or Sway lock doesn't tell logind, so handoff
sees only switched-away sessions there. `quickpuff watch` without `--waybar`
prints the daemon's full status as JSON lines, for anything else you want to
build on.

## Update

```bash
omarchy plugin update auxxed.quickpuff && ~/.config/omarchy/plugins/auxxed.quickpuff/install.sh
```

Used this back when it was called OmaPuffco or Ember? Remove the old plugin with
`omarchy plugin remove auxxed.omapuffco --yes` (or `auxxed.ember`), then run the
install line above. `install.sh` stops the old daemon, carries your settings
and dab history across, and swaps the old widget out, keeping its place in the
bar.

## Remove

```bash
~/.config/omarchy/plugins/auxxed.quickpuff/uninstall.sh
```

Use this rather than `omarchy plugin remove auxxed.quickpuff` on its own, which
takes away only the plugin folder and leaves the daemon running. `uninstall.sh`:

- stops and disables the `quickpuff-daemon` user service and deletes its unit,
  `~/.config/systemd/user/quickpuff-daemon.service`
- deletes the `quickpuff` command (`~/.local/bin/quickpuff`) and the Python
  environment (`~/.local/share/quickpuff/venv`)
- removes the plugin with `omarchy plugin remove auxxed.quickpuff`

It deletes each of those only after checking it's the one `install.sh` made,
and says so when it leaves something alone. It keeps:

- your dab history, fault logs and saved lights in `~/.local/share/quickpuff`
  (`dabs.json`, `lights.json`, `cycles.json` and `devices/`)
- your settings in `~/.config/quickpuff`
- the Bluetooth pairing with your Peak, which BlueZ holds
  (`bluetoothctl remove <address>` forgets it)

Delete those two folders too for a clean removal. The daemon's socket and log
are in `$XDG_RUNTIME_DIR`, which is cleared when you log out.

Already removed the plugin with `omarchy plugin remove`? Run
`systemctl --user disable --now quickpuff-daemon.service`, then delete
`~/.config/systemd/user/quickpuff-daemon.service`, `~/.local/bin/quickpuff`
and `~/.local/share/quickpuff/venv`.

## Using it

- **Bar** — chamber temperature while it heats, otherwise the battery with a
  battery glyph (⚡ while plugged in) and a wrench when the chamber is due
  for a clean. While battery saver rests the Peak, it keeps showing the last
  battery reading. Left-click opens the panel. **Hold** right-click for about
  a second to start a heat cycle: a line fills under the label and heat
  starts when it's full, so a stray click never heats the Peak. Middle-click
  refreshes, scrolling steps through the heat profiles, and the forward side
  button boosts a cycle that's already running.
- **Panel header** — a drawing of your Peak Pro, traced from Puffco's own
  renders, in its colorway (Onyx, OG, Pearl, Opal, Desert, Flourish, Storm,
  Daybreak, Plasma, Glacier, Indiglow or Guardian; any other draws as Onyx).
  The light ring, the glow up the glass and the pool on the desk take the
  active profile's colour. It breathes while the Peak preheats, vapour curls
  in the glass at temperature, and it goes dark while the Peak is away.
  Beside it: the chamber temperature, the target profile and heat progress.
- **Control** — Heat, Boost and Stop, with a countdown ring while the Peak
  heats up and during the session. Heat is the wide button, filled with the
  profile's colour. The four heat profiles: click one to select it, click a
  value to type it, or point at a card to show its − and + steppers; vapor level;
  and boost temperature and time. Below 10% battery, unplugged, it warns that
  the Peak may refuse to heat. A heat graph draws the chamber's climb through
  the current session (or the last one), with its heat-up time, peak and time
  at temperature; the daemon records it, so opening the panel mid-session
  still shows the whole curve. **Ready animation** picks what plays over the
  desktop when the Peak reaches temperature: Rocket, Confetti, Lava Lamp,
  Aurora, Fireworks, Smoke Rings, Neon, Supernova (a star collapses and
  blooms into a nebula), Star Chart (your Peak drawn as a constellation),
  Fireflies (a swarm that gathers into your Peak), Deep Sea (glowing
  jellyfish rising past cruising whale sharks), Warp (hyperspace, then a
  turning galaxy), Plasma (a plasma globe's tendrils in your colour), Storm
  (lightning strikes READY into place), or Off.
  **Preview** plays the one you picked.
- **Lights** — LED on/off, brightness, stealth mode, the selected
  profile's LED color, previewed on the drawn Peak at the brightness you
  set (with the cycle playing, if one is on). **Color cycle** has the Peak animate a profile's light
  through up to six colors (Fade, Spin, Breathe, Disco, Split, Fill, Lava and
  Confetti, the same moods the Puffco app has) at the speed you choose, with a
  preview strip in the panel. Ready-made palettes are included, and **React to
  inhales** makes the light respond while you pull. **Surprise me** gives the
  profile you just used a new cycle (or one of My lights) after each session,
  so the next dab looks different; a light you made yourself is saved to My
  lights before it's replaced. **My lights** saves the
  light a profile is wearing and puts it back later. That includes exclusive
  moods like Puffcon, which only the Puffco app can set: set one in the app,
  reconnect QuickPuff, and save it.
- **Usage** — today, this week, this month and lifetime counts, a daily chart,
  streaks, your peak hour, average session length and temperature, and which
  heat profiles you used over the last 30 days (with each one's usual
  temperature). **History** lists every dab with its profile, temperature and
  heat-up time; tap one to add a note, and tap again any time to edit it.
- **Care** — a charge bar in the Peak's own battery colours (green, yellow
  under 60%, red under 30%), marked at 80% while Battery Preservation is on;
  Battery Preservation (charge to 80% only, the same setting as
  the Puffco app's), battery saver (30 seconds after a session
  or after 10 minutes idle, turns the lantern off and lets the Peak rest), a Q-tip reminder after each dab, and a
  chamber-clean reminder (every 10–100 dabs); under Goals, an optional daily
  limit and a weekly recap on Sunday evenings. **Wear** tracks two slow
  trends: how long the Peak takes to heat up (cold starts only, scaled to the
  temperature you use now, from the Peak's own log), and how much battery
  each dab takes. Each compares your first sessions with your latest and
  says when one is creeping up: a slower heat-up usually means the chamber
  needs a deep clean or the atomizer is wearing out, and a costlier dab
  means the pack is ageing.
- **Device** — rename the Peak; model, chamber, battery (with time until full
  while charging), battery capacity and health, firmware, serial and uptime;
  the fault log of heater, battery and pairing problems (saved per Peak, so it
  opens instantly after the first read); disconnect
  so your phone or another computer can connect; power off. **Tips** has the factory heat presets (490 / 510 / 530 / 545°F)
  and a short care list.

### Showtime, sounds and the demo

**Showtime** plays each heat cycle out over the desktop, on top of whatever
you're doing and without taking a click. **Corner** (the default) puts a card
under the bar: your Peak, the climbing temperature and a progress bar, then a
session countdown, then a summary (length, peak temperature, battery used).
**Stage** turns it into a show: the screen dims and your Peak takes the middle
of it, its light ring brightening as a big temperature counts up and the heat
curve draws; Ready lands with a flash and a shockwave from the ring, the ready
animation plays on the stage, and then it settles into the card. With Rocket
picked, the stage's own Peak is the rocket: it grows fins, the big numbers
count down 3, 2, 1 (a beep on each), and it lifts off the stage. Pick it under
Control → Showtime or with `quickpuff showtime off|corner|stage`.

**Sounds** give the moments a voice: a soft ignition when the heater starts, a
signature chime at Ready, a sound for each ready animation (countdown beeps and
a liftoff for the rocket, a cannon pop for confetti, bubbling lava, an aurora
shimmer, fireworks, smoke, a neon buzz, rain and rolling thunder for the storm,
a crackling plasma globe, a hyperdrive dropping out of warp, bubbles and a
far-off whale in the deep sea, crickets and chimes for the fireflies) and a
resolve when the session is over.
Each one is timed to its picture: a puff leaves with every smoke ring, the neon
buzz flickers with the sign, and a firework booms as its shell bursts. No two
shows are quite alike: the fireworks change their layout and colours every
time, and the busiest sounds (fireworks, confetti, smoke, liftoff) come in
several versions, picked at random.
Switch them off under Control → Showtime, or with `quickpuff sounds off`;
`quickpuff sounds on --volume 50` sets the level. They play through PipeWire's
`pw-play`.

**Watch a demo cycle** (or `quickpuff demo`) plays a whole heat cycle — preheat,
the ready show, the session and the cool-down — through the bar, the panel and
Showtime exactly as a real one would, without sending anything to the Peak or
counting a dab. `quickpuff demo --preheat 8 --session 15` sets the timing and
`quickpuff demo stop` ends it early.

**Calm motion** (Control → Motion, or `quickpuff motion calm`) keeps the panel
and the bar to the movement that tells you something: progress, readings and
state changes. The sparks, glows, slides and celebrations stay off. The ready
show and Showtime still play.

Overlays play on the monitor you're looking at. To keep them on one screen,
name it: `quickpuff overlay-screen DP-2` (`focused` goes back to following you).

### Lantern colors

The Peak's lantern can glow in your desktop's colours, separate from your heat
profiles' lights (Lights → Lantern colors):

- **Match my Omarchy theme** (`quickpuff theme-light on`): the lantern takes
  your theme's accent, plus up to two of its other colours as a slow fade, and
  follows you when you switch themes.
- **Match the album art playing** (`quickpuff music-light on`): while a media
  player is playing, the lantern takes the colours of the album art. It wins
  over the theme light until the music stops.

- **Dance to the music** (`quickpuff visualizer on`): while music plays, the
  lantern runs one of the Peak's own animations (breathe, spin or disco) at the
  song's tempo, in the album's colours or your theme's. QuickPuff finds the beat
  by listening to your desktop's sound; it lights the lantern while it plays.

Switch them all off and the lantern gets back the light it had before.

### On the rest of the desk

With other Omarchy plugins installed, the Peak can show on more than the bar
(Device → On your desk, or `quickpuff desk`):

- **Keyboard OLED** (`quickpuff desk oled on`, needs the SteelSeries OLED
  plugin): while the Peak heats, the keyboard's screen shows the chamber
  temperature and counts down, then goes back to what it was showing.
- **Room lights** (`quickpuff desk lights on`, needs the Lights plugin): when
  the Peak is ready, your OpenRGB lights flash the profile's colour three
  times and go back to how they were.
- **TV** (`quickpuff desk tv on`, needs the TV Remote plugin): when the Peak
  is ready and the TV is on, a toast on the TV says so. A TV that's off stays
  off.

Each is off until you switch it on, and one whose plugin isn't installed
doesn't show. `quickpuff demo --notify` plays all of them without heating
anything.

### Flavour first

Switch it on for a profile (Control → Flavour first) and its sessions start
40 °F under the profile's temperature, for the terpenes in the first pull, come
back up halfway, and finish 20 °F hot so nothing is left in the chamber. The
steps fit the profile's length and end before the last five seconds, when the
Peak cools whatever it's set to. Pressing heat, stop or boost stops it where it
is; temperatures stay within 400–620 °F.

The low start needs a Peak that takes a new temperature mid-session, which
`quickpuff ramp probe --yes` checks once (it heats the Peak for about a
minute, so run it when you're next to it). Until then only the hot finish
plays, through the Peak's Boost.

### Wrapped

**My month, wrapped** and **My year, wrapped** on the Usage tab (or
`quickpuff wrapped month|year|all --show`) play your sessions back over the
desktop, Spotify Wrapped style: how many and against the same stretch of the
period before, your longest streak and busiest day, your favourite profile,
your hottest session, your prime time, and a title for how you dab. It ends on
a card that's saved to `~/Pictures/Puffco Wrapped`. `quickpuff wrapped`
without `--show` prints the same in the terminal.

### Notifications and reconnecting

QuickPuff sends a desktop notification when the Peak reaches temperature, once
when the battery drops to 15% (again only after it recovers or charges), and
when the chamber is due a clean. After each session that reached temperature
it reminds you to Q-tip the chamber while it's still warm; switch that off under
Care or with `quickpuff qtip off`. If you set a daily limit, it notifies once
the day you reach it, and every Sunday evening it sends a weekly recap (how
many sessions, your most-used profile, and how that compares with the week
before); both live under Care → Goals. Turn the ready and low-battery alerts off with
`"notify_ready": false` or `"notify_low_battery": false` in
`~/.config/quickpuff/config.json`.

After a restart or reboot the daemon reconnects to the last Peak on its own.
Pressing Disconnect (or `quickpuff disconnect`) stops that until you connect
again.

Battery capacity is what the Peak's fuel gauge has learned the pack holds,
shown against the stock Peak Pro battery's rated 1700 mAh.

To go easy on the Peak's battery, QuickPuff checks it every 20 seconds while
nothing is heating and the panel is closed, every 3 seconds with the panel open,
and several times a second during a heat cycle. Battery health and the counters
are re-read once a minute while the panel is open and after each session; the
heat profiles when the panel opens.

With battery saver on, QuickPuff also lets go of the Peak when it's done.
The Peak Pro ignores a sleep command over Bluetooth — it acknowledges
`ModeCommands.SLEEP` and stays in `Idle` at an unchanged 35 mA — and an open
Bluetooth link keeps its radio busy, so 30 seconds after a session (or after
10 idle minutes) the daemon disconnects and the bar shows the last battery
reading as resting. Opening the panel or running a command reconnects in a few
seconds, and every 15 minutes it checks in to refresh the battery and count new
dabs. While it rests, a dab started with the Peak's own button gets no "ready"
notification; it's counted at the next check-in.

#### What the link actually costs

Measured on a Peak Pro (firmware AW, a 1397 mAh pack as its gauge has learned
it) by reading `/p/bat/curr`, `/p/bat/volt` and the fractional `/p/bat/soc`:

| State | Draw | Share of the pack per day |
| --- | --- | --- |
| Bluetooth link up, idle | 45 mA | 77% |
| Link down but something reaching for it (retries, scanning) | ~9.6 mA | 16% |
| Battery saver resting, with its check-ins | ~1.4 mA | 2.4% |
| Left alone entirely | 0.5–0.9 mA | ~1.2% |

Holding the link is the whole cost, and it is roughly **50x** what a rested
Peak draws. How fast QuickPuff polls over that link barely matters: idle
polling every 20 seconds measured 3.23 %/h against 2.88 %/h at the panel-open
rate of every 3 seconds, which is the same number inside run-to-run noise.
Letting go is the only thing that helps, which is what battery saver does.

For scale, one dab costs 4–9% of the pack. A dab is worth several days of a
rested Peak, so idle drain is not what empties it — an open link is.

Powering the Peak off after a dab saves nothing worth having over letting
battery saver rest it: the most it can recover is the ~1 mA a rested Peak
draws. The off state's own draw could not be measured, because the gauge stops
counting coulombs while the Peak is off and re-derives charge from cell voltage
when it wakes; a reading taken across a power cycle reflects that correction
rather than anything consumed. `/p/bat/soc` is only meaningful between two
readings taken without a power cycle in between.

### Where the usage numbers come from

The Peak keeps its own log of heat cycles. QuickPuff reads it when it connects and
after each session, and counts every cycle that reached temperature;
`quickpuff sync` does the same on demand. Until the phone app sets the Peak's clock
after a restart, the log's timestamps count from boot. QuickPuff places those using
the Peak's current clock, and skips cycles from before a later restart rather
than guessing their date. For any period the device log no longer covers, the
cycles QuickPuff saw while connected fill in.

Usage is kept per Peak, by serial number. Your Peak brings its stats to any
computer running QuickPuff, rebuilt from its own log, and a friend's Peak shows
its own stats instead of mixing into yours. The Peak's log holds roughly its
last 1,000 events (several weeks of use); older day-by-day history stays on
the computer that recorded it. The lifetime total always comes from the Peak.

## Command line

The widget runs these under the hood; they also work for scripting or outside
Omarchy.

```bash
quickpuff scan
quickpuff connect                  # or: quickpuff connect --mac AA:BB:...
quickpuff disconnect               # free the device for your phone or another PC
quickpuff devices                  # list known Peaks and Proxies
quickpuff switch [name]            # switch to another known device (no name: last other)
quickpuff forget <name>            # forget a known device and its settings
quickpuff status
quickpuff heat start|stop|boost
quickpuff profile 0 --temp-f 510 --time 75 --color '#ff6a1a'
quickpuff lantern on
quickpuff brightness 160
quickpuff profile --next           # or --prev: switch heat profile
quickpuff color '#ff6a1a' --index 0  # a profile's LED color
quickpuff cycle lava '#ff2d55' '#ff6a1a' '#ffb000' --speed 40  # animate it
quickpuff light save "Puffcon"     # keep the light a profile is wearing
quickpuff light list               # then: light apply|rename|delete NAME
quickpuff ready-anim fireworks     # rocket, confetti, lava, aurora, fireworks, smoke, neon,
                                   # supernova, constellation, fireflies, deepsea, warp,
                                   # plasma, storm or off
quickpuff surprise on              # a new light after each session
quickpuff theme-light on           # the lantern in your theme's colours (Omarchy, or pywal)
quickpuff music-light on           # the lantern in the playing album art's colours
quickpuff visualizer on            # the lantern dances to what's playing
quickpuff ramp on 1                # flavour first on profile 1 (`ramp off 1`)
quickpuff ramp                     # which profiles have it; `ramp probe --yes` checks the low start
quickpuff wrapped year --show      # your year in sessions, on screen (month, year or all)
quickpuff showtime stage           # heat cycles over the desktop: off, corner or stage
quickpuff sounds on --volume 70    # Showtime and ready-animation sounds
quickpuff motion calm              # the panel without the flourishes (or: full)
quickpuff demo                     # a simulated heat cycle (nothing reaches the Peak)
quickpuff overlay-screen DP-2      # which monitor overlays use (or: focused)
quickpuff stealth on
quickpuff battery                  # show the charge on the Peak's own lights
quickpuff preserve on              # stop charging at 80% (off: charge to 100%)
quickpuff saver on                 # rest the Peak after sessions and 10 min idle
quickpuff clean --every 30         # remind after N dabs (10–100)
quickpuff clean done               # reset the cleaning countdown
quickpuff qtip on|off              # Q-tip reminder after each dab
quickpuff desk lights on           # keyboard OLED, room lights, TV (`desk` lists them)
quickpuff sessions --limit 20      # recent dabs with their notes
quickpuff note d1473 "great flavor" # add or edit a dab's note (no text clears it)
quickpuff limit 5                  # notify after 5 dabs in a day (0 = off)
quickpuff recap                    # this week so far; `recap on|off` for Sundays
quickpuff stats                    # today / week / month / year / lifetime
quickpuff sync                     # pull usage history from the Peak's log
quickpuff faults                   # faults the Peak recorded
quickpuff doctor                   # check Bluetooth, the daemon and your Peak
quickpuff waybar                   # status JSON for the bar widget
quickpuff watch --waybar           # the same, a line per change (a Waybar module)
quickpuff off
```

## Bluetooth adapter

QuickPuff uses the first powered adapter BlueZ reports. To pin a specific one when
you have several, set it in `~/.config/quickpuff/config.json` (`bluetoothctl list`
shows what you have):

```json
{ "adapter": "hci1" }
```

## What it touches

- **Network:** nothing while it runs, unless you turn on the music light.
  Then the daemon downloads the playing track's cover art when a player gives
  only a web address for it: over HTTPS, from a short list of cover-art hosts
  (Spotify, YouTube, Apple Music, Tidal, Deezer, SoundCloud, Cover Art
  Archive), with no redirects and at most 4 MB. The image is decoded by
  `ffmpeg` into a tiny thumbnail in memory and never stored. Otherwise only
  `install.sh` downloads anything: the pinned, hash-checked packages above,
  from PyPI.
- **Desktop:** with the theme light on, the daemon reads your Omarchy theme's
  `colors.toml` (in `~/.local/state/omarchy/current/theme`), or pywal's
  `~/.cache/wal/colors.json` without one, every few seconds, the same
  bounded, no-symlink read as its own files. With the music light on
  it asks media players over MPRIS (the session bus) what's playing.
- **Audio:** with the visualiser on, the daemon records your desktop's output
  through PipeWire (`pw-record`, 8 kHz mono) to find the beat. The sound is
  analysed as it arrives and only a few seconds of loudness figures are held;
  nothing is saved or sent anywhere. Turning the visualiser off stops it.
- **Bluetooth:** the daemon holds the one connection to your Peak. While it
  connects, it's the system's pairing agent so the Peak can bond without a
  prompt. It says yes only for the Peak it's connecting to, refuses pairing
  and service requests from every other device, and steps down once the Peak
  has bonded.
- **Files:** settings in `~/.config/quickpuff/config.json`; dab history,
  fault logs and saved lights in `~/.local/share/quickpuff`. They're written
  to a fresh private temporary (0600, in a 0700 folder) and moved into place,
  and read without following a symlink and with a size limit. A state file
  that's a symlink, a pipe, someone else's or oversized is refused and left
  as it is, never overwritten.
- **The daemon's socket** is `quickpuff.sock` in `$XDG_RUNTIME_DIR`: 0600, in
  your private runtime folder, and it hangs up on any process that isn't
  running as you. With no `XDG_RUNTIME_DIR` the daemon and the command stop
  with an error rather than fall back to `/tmp`.
- **Other plugins:** with a desk switch on (On your desk), the daemon runs
  `/usr/bin/omarchy-shell -q` to call that plugin's IPC: the OLED's `peak
  on|off`, the lights' `flash`, the TV's `toast`. Nothing else, and nothing at
  all while the switches are off.
- **Notifications** go through `notify-send`. The Peak's name and profile
  names have markup and control characters stripped before they're shown.
- **The bar widget** runs the `quickpuff` CLI from the plugin folder with the
  Python environment's own interpreter: no shell, no `PATH` lookup, a cap on
  how much output it reads, and `--no-start`, so the widget never starts the
  daemon itself (the systemd service does). It never reads your files; the
  settings it needs come back from the CLI. It plays sounds with `pw-play`.
  Wrapped saves its card as a new, timestamped PNG in
  `~/Pictures/Puffco Wrapped` (the daemon makes the folder).
- **Debug commands:** `quickpuff peek` and `poke` (raw reads and writes on
  the Peak) work only when the daemon was started with
  `quickpuff daemon --debug`.

## Development

```bash
git clone https://github.com/Auxxed/quickpuff.git
cd quickpuff
./install.sh                   # links the checkout in as a development plugin
~/.local/share/quickpuff/venv/bin/pip install --require-hashes --no-deps -r requirements-dev.txt
~/.local/share/quickpuff/venv/bin/python -m pytest
```

`requirements.txt` and `requirements-dev.txt` are locks, generated with `uv`;
the exact command to regenerate each is at the top of the file.

`Panel.qml` holds the state, polling and actions, plus the header and tabs.
Each tab is a file in `pages/`, and each reusable piece is a file in
`components/`. Every extracted file takes the panel as a `panel` property
(`panel: root`) and reads state and calls actions through it; a bare
`root: root` would bind to itself. Ready animations are one file each in
`ready/`: add one there, take the overlay as its `host` property (and reach
it as `<root id>.host`, never `host: host`), register it in
`ReadyOverlay.qml`'s `animations`, then list it in `READY_ANIMATIONS` in
`src/quickpuff/constants.py` and in the `readyAnimations` of both the panel
and `BarWidget.qml` (which plays only names on its list).

QML components with logic of their own have Qt Quick tests in `tests/qml`
(hold to heat only fires on a full hold), run in CI and locally with
`QT_QPA_PLATFORM=offscreen /usr/lib/qt6/bin/qmltestrunner -input tests/qml`.

Keep virtual environments outside the checkout: `omarchy plugin` refuses
symlinks inside a plugin folder, and a venv is full of them.

The tests cover the CBOR and color codec, audit-log decoding, dab-history date
maths, config and profile limits, battery saver resting and waking, the command
queue, notifications and goals, the mood-light formulas and colour blending,
saved lights, Surprise me, the wear trends, the heat graph's recording, `quickpuff doctor`, the CLI parser, the daemon
liveness probe, and the plugin manifest. The Bluetooth layer itself needs real
hardware, so it's exercised by hand against a Peak Pro.

Protocol work builds on [Fr0st3h/PuffcoBLE](https://github.com/Fr0st3h/PuffcoBLE)
and the [OldGrowthCrypto Linux/BlueZ fork](https://github.com/OldGrowthCrypto/Puffco);
audit-log decoding follows [puff.social](https://github.com/puff-social/web).

The panel's display type is [Rajdhani](https://fonts.google.com/specimen/Rajdhani)
by the Indian Type Foundry, the face the Puffco app uses for its numbers and
headings, bundled in `fonts/` under the SIL Open Font License (`fonts/OFL.txt`).

The sounds in `sounds/` are made by `tools/make-sounds.py`: synthesised from
scratch (oscillators, filtered noise and a small reverb), with the firework,
liftoff and confetti cues built on public-domain (CC0) recordings from
Freesound, listed in `tools/sources/SOURCES.md`. `python3 tools/make-sounds.py`
rebuilds them; it needs numpy and ffmpeg.

## Contributing

Bug reports, and notes from a Peak or Proxy this project has not seen yet, are welcome. Proxy support in particular still needs a try on real hardware. See [CONTRIBUTING.md](CONTRIBUTING.md) for how to run the tests. Please leave real Bluetooth addresses, serial numbers, and usage screenshots out of issues.

## License

[MIT](LICENSE)
