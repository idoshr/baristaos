# BaristaOS

**Every shot, on the record.**

[![Python Version](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-BSD--3--Clause-green.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-beta-yellow.svg)](https://github.com/idoshr/baristaos)

<!-- markdownlint-disable-next-line MD013 MD033 -->
<p align="center"><img src="docs/img/hero-default-captioned.png" width="320" alt="The dashboard on a phone, running a shot at 26 seconds with its pressure curve drawing live. Demo data, not a real machine."></p>

BaristaOS is the home for your espresso. Today it runs on a Raspberry Pi 4
that monitors your machine and saves every shot, with the pressure curve,
flow, shot time and volume on your phone, over your own network. It never
controls the machine.

- **Every shot is saved.** Each one keeps its pressure and flow curves,
  time and volume. The history survives a reboot and keeps every shot.
- **Watch the shot as it runs.** The pressure curve draws live next to a
  shot timer and the 25 to 30 s window. Head and boiler pressure and flow
  update as you brew, and it knows when the machine is warming up, ready
  or steaming.
- **Set it up for your machine.** Pick your model in Settings for its tank
  size and pressure target, or enter your own tank size.
- **Your machine in Home Assistant.** Each sensor shows up as its own
  entity, ready for your automations.

The sensors sit on the plumbing, and the machine's own controls stay as
they are. If you want pressure
profiling, a control mod such as Gaggiuino or GaggiMate is the better fit.

No Pi yet? [Run the dashboard on simulated sensors](#simulator) first.

Built for your home network. Beta, and still a work in progress.

<!-- markdownlint-disable-next-line MD013 -->
[Try it](#simulator) · [Hardware](#hardware) · [Install](#installation) · [Dashboard](#web-dashboard) · [Home Assistant](#generating-home-assistant-api-token)

## Features

- Real-time pressure monitoring (boiler & brew head)
- Water flow / shot-volume metering (hall-effect pulse sensor)
- Temperature & humidity monitoring (DHT22 / AM2302)
- Dual ADC support: MCP3008 (10-bit SPI) or ADS1115 (16-bit I2C)
- OLED display (SH1106 128x64)
- Machine state classification (off / heating / ready / brewing / steaming / over pressure)
- Shot history with head-pressure and flow curves, kept across reboots
<!-- markdownlint-disable-next-line MD013 -->
- Water tank counter with refill reset, sized to your machine's tank, so you know before it runs dry
- Web dashboard for phone and desktop: live pressure curve and shot timer,
  pressure meters, machine state, recent shots, water tank and room readings
- Machine profiles: pick your model for its tank size and pressure target,
  or enter your own tank size
- Home Assistant integration, over REST or MQTT with discovery
- Optional alerts through Home Assistant: machine ready, and tank low
- Optional Bluetooth scale: live cup weight, and the yield on saved shots
- Extensible sensor architecture

## Hardware

| Qty | Component | Link | Notes |
|-----|-----------|------|-------|
| 1 | Raspberry Pi 4 Model B (2GB+) | | Main controller |
| 1 | MCP3008 ADC **or** ADS1115 ADC | [MCP3008](https://a.aliexpress.com/_olcJc4g) / [ADS1115](https://a.aliexpress.com/_c3c7goPp) | ADS1115 default |
| 2 | Pressure Sensors (0-0.5MPa, 0-2MPa) | [AliExpress](https://a.aliexpress.com/_omToNFi) | ⚠️ Get 3.3V version (G1/8) |
| 1 | Mini Water Flow Sensor (DC3-24V, pulse output) | [AliExpress](https://a.aliexpress.com/_c4MPGp0X) | Optional — shot volume / flow rate |
| 1 | DHT22 / AM2302 Temp & Humidity Sensor | | Optional |
| 1 | SH1106 OLED Display (1.3", I2C) | [AliExpress](https://a.aliexpress.com/_oEzEfpA) | Optional |
| 2 | Brass Pipe Fittings (F-F-M 1/8") | [AliExpress](https://a.aliexpress.com/_okOIGjW) | For sensor mounting |
| 1 | Project Enclosure Box | [AliExpress](https://a.aliexpress.com/_c3qopgP1) | Houses the Raspberry Pi & electronics |

**Tools**: Soldering iron, multimeter, ratchet wrench, Teflon tape

> **Note on purchase links:** AliExpress listings expire over time. All links
> are kept in a single source of truth, [`docs/hardware.yml`](docs/hardware.yml),
> and checked automatically every week by the
> [Hardware Link Check](.github/workflows/link-check.yml) workflow. If a link
> above is dead, please update `docs/hardware.yml` and this table, or
> [open an issue](https://github.com/idoshr/baristaos/issues). Run the
> checker locally with `python scripts/check_links.py`.

## Wiring

### OLED Display (I2C)

![Display Wiring](docs/img/display.png)

| Pi Pin | → | Display |
|--------|---|---------|
| 1 (3.3V) | → | VCC |
| 3 (SDA) | → | SDA |
| 5 (SCL) | → | SCL |
| 6 (GND) | → | GND |

### MCP3008 (SPI)

![MCP3008 Wiring](docs/img/analog.png)

| Pi Pin | → | MCP3008 |
|--------|---|---------|
| 1 (3.3V) | → | VDD (16), VREF (15) |
| 6 (GND) | → | AGND (14), DGND (9) |
| 19 (MOSI) | → | DIN (11) |
| 21 (MISO) | → | DOUT (12) |
| 23 (SCLK) | → | CLK (13) |
| 24 (CE0) | → | CS (10) |

Connect sensors: VCC→3.3V, GND→GND, OUT→CH0/CH1

### ADS1115 (I2C)

| Pi Pin | → | ADS1115 |
|--------|---|---------|
| 1 (3.3V) | → | VDD |
| 3 (SDA) | → | SDA |
| 5 (SCL) | → | SCL |
| 6 (GND) | → | GND |

Connect the sensors (VCC→3.3V, GND→GND, signal → analog input):
Head pressure → A0, Boiler pressure → A1, water flow (hall-effect pulse
output) → A2. See the usage example below.

> The water flow meter emits a pulse train; wiring its output to the ADS1115
> A2 channel lets the software recover the pulses by sampling the channel
> voltage. Sampling rate limits accuracy at very high flow, so for high-flow
> use a GPIO edge-interrupt wiring is more precise — but ADC sampling is
> sufficient for espresso shot metering.

## Installation

On Raspberry Pi OS (Bullseye or Bookworm) one command installs BaristaOS
or updates an install that is already there. It puts a Python 3.13
virtualenv at `/opt/baristaos/.venv` (uv), writes a systemd unit that
starts on boot, and is safe to run again.

Run it as the account the service should use. The script asks for sudo
for `/opt/baristaos`, uv, and the unit. The service itself does not run
as root. Set `BARISTAOS_USER` when that account is not the one that
invoked sudo. Nothing in the script is pinned to a username.

```bash
curl -fsSL https://raw.githubusercontent.com/idoshr/baristaos/main/install.sh | sudo bash
```

From a checkout of this repository:

```bash
sudo ./install.sh
sudo BARISTAOS_USER=keily ./install.sh
```

`keily` in that example is one Pi's account, not a default. A second
run updates the checkout and the venv in place. It never deletes, moves
or rewrites `~/.baristaos/flow.json`, or any other file already in
`~/.baristaos`. That includes the shot database `baristaos.db` with its
`-wal` and `-shm` files, and the JSON files it replaced:
`shot_history.json`, `reference_shots.json` and `beans.json`, and their
`.bak` copies. A missing `flow.json` is created with `pulses_per_liter`
5880, for the home directory of the service user. The installer never
creates the database. The service creates it when it starts on SQLite,
the default backend.

Root is required to install uv, copy the checkout to `/opt/baristaos`,
build the venv, and write `/etc/systemd/system/baristaos.service`.
If you start `./install.sh` without root, it runs itself again under
sudo and keeps `BARISTAOS_USER`. A piped script cannot do that. Use
`sudo bash`, as in the command above.

On 32-bit Raspberry Pi OS (`armv7l`) the script exports
`CBOR2_BUILD_C_EXTENSION=0` before installing dependencies. The `[pi]`
extra still pins `cbor2<6`, which ships a pure-Python wheel. The flag
matters when that package is built from source.

The script adds the service user to the `i2c`, `spi`, and `gpio` groups
when those groups exist. Enable the interfaces once with
`sudo raspi-config` if they are still off.

What a successful run leaves behind:

- `/opt/baristaos` and `/opt/baristaos/.venv`
- `/etc/systemd/system/baristaos.service` with `User=` set
- `/etc/baristaos.env` only when that file is missing (mode `0600`)
- `~/.baristaos/flow.json` only when that file is missing

### Install by hand

baristaos is not published on PyPI yet. `pip install baristaos` fails.
A machine that only serves the dashboard can install the core package.
The `dht` extra is `adafruit-circuitpython-dht` (Blinka, and libgpiod
on the Pi) and is imported only when a DHT22 is constructed.

```bash
sudo raspi-config  # Enable I2C and/or SPI

git clone https://github.com/idoshr/baristaos.git
cd baristaos

# Pi and DHT drivers. On armv7l, export the cbor2 flag first.
CBOR2_BUILD_C_EXTENSION=0 pip3 install -e ".[pi,dht]"

# Web stack only
pip3 install -e .
```

A Bluetooth scale needs the `scale` extra too. See
[Bluetooth scale](#bluetooth-scale).

## Running on boot

`install.sh` writes `/etc/systemd/system/baristaos.service` and enables
it. `deploy/baristaos.service` is the same unit without a `User=` line,
for a hand install. `Restart=always` and `RestartSec=2` bring the
monitor back if it exits. `Type=notify` and `WatchdogSec=30` expect a
ready ping and a watchdog ping from the render loop about every 10 s.
`After=time-sync.target` and `Wants=time-sync.target` order startup
after the time-sync service, because the Pi has no battery-backed clock.

For a hand install, copy the unit and set `User=` to the Pi account.
Point `WorkingDirectory`, and both the interpreter and the `main.py`
path in `ExecStart`, at that checkout. Put secrets such as `HA_TOKEN`
in `/etc/baristaos.env` (mode `0600`). Then:

```bash
sudo systemctl enable --now baristaos.service
```

SIGINT and SIGTERM flush the tank, close an open shot, and stop the flow
sampler and DHT threads before the process exits. `WEB_ENABLE=false` still
tracks machine state, the tank and shot history; only the HTTP server is
absent.

## Release notes

### The database gets a yield column

Saved shots can now hold the cup's weight from a
[Bluetooth scale](#bluetooth-scale). The first start adds an empty
`yield_g` column to `baristaos.db` (schema 2), in one transaction. Every
shot, reference and bean bag is kept as it is.

The previous release refuses a schema 2 database and leaves it alone. To go
back to it, first run the export with this release, as in
[Rolling back to the JSON files](#rolling-back-to-the-json-files). Then
install the previous release and start it with `STORAGE_BACKEND=json`. The
export keeps `yield_g` on each shot. The previous release loads those shots
but ignores `yield_g`, and leaves it out when it next writes the file. The
database still has it.

### Shots, reference shots and bean bags move to SQLite

BaristaOS now keeps shots, reference shots and bean bags in one SQLite
database, `~/.baristaos/baristaos.db`, and keeps every shot instead of the
last 200. Nothing is imported from the files the previous release wrote.

- After the upgrade, history starts empty.
- The pre-upgrade shots, references and bean bags are still in the
  untouched JSON files in `~/.baristaos`: `shot_history.json`,
  `reference_shots.json` and `beans.json`, and their `.bak` copies.
  While SQLite is the backend, BaristaOS doesn't write, rename or delete
  them.
- To see them again, switch back to the JSON backend with the backend env
  var: add `STORAGE_BACKEND=json` to `/etc/baristaos.env` and run
  `sudo systemctl restart baristaos`. BaristaOS returns to the old data,
  and shots saved in SQLite won't show there. Or reinstall the previous
  release.
- To take the shots, reference shots and bean bags saved in SQLite back
  with you, export them to JSON first. See
  [Rolling back to the JSON files](#rolling-back-to-the-json-files).

Until the first shot is saved, the dashboard's shot history says the same.
The JSON backend is kept for one release as a fallback, and it still keeps
the last 200 shots. `visualizer.json` and `mqtt.json` stay their own files. See
[Storage](#storage).

#### Rolling back to the JSON files

The JSON files stop at the upgrade: shots, reference shots and bean bags
saved since then are only in the database. `main.py export-json` writes
them as the JSON files the previous release loads, for a rollback to that
release or to `STORAGE_BACKEND=json`. It only reads the database.

1. Stop the service. The export refuses to run while BaristaOS, or any
   other program, has the database open, and says so. Nothing is written
   then.

   ```bash
   sudo systemctl stop baristaos
   ```

2. Run the export as the service account, the `User=` of the unit
   (`systemctl show -p User --value baristaos`; empty means root, as with
   a hand-copied unit), from `/opt/baristaos`, the unit's working folder,
   so a relative path names the same file as for the service. Use the
   same `SHOT_HISTORY_STATE`, `REFERENCE_SHOTS_STATE`, `BEAN_BAGS_STATE`,
   `MACHINE_PROFILE_STATE`, `WATER_TANK_STATE`, `VISUALIZER_STATE`, `MQTT_STATE`,
   `SCALE_STATE`, `FLOW_CALIBRATION_PATH`, `PRESSURE_OFFSET_DIR`, `ADC_TYPE` and
   `SHOT_HISTORY_MAX` as `/etc/baristaos.env`, if it sets any, as
   `NAME=value` after `-H`. The machine profile, water tank, Visualizer,
   MQTT, scale and calibration settings only keep `--out` off those files. With `pi`
   as the account:

   ```bash
   cd /opt/baristaos
   sudo -u pi -H /opt/baristaos/.venv/bin/python /opt/baristaos/main.py export-json
   ```

   A hand-copied unit runs `/usr/bin/python3` as root, so there it is
   `cd /opt/baristaos && sudo /usr/bin/python3 /opt/baristaos/main.py export-json`.
   Python 3.11, such as `/usr/bin/python3` on bookworm, refuses a database
   whose service did not stop cleanly, and says so. Start the service and
   stop it again, then run the export again.

   It writes `shot_history.json`, `reference_shots.json` and `beans.json`
   to a new folder beside the database, `~/.baristaos/json-export-<date>-<time>`,
   and prints the full path where each file goes, spelled as its setting
   gives it. `--out FOLDER` names another new folder instead; it must not
   exist yet, must not take the name of a file the service keeps (the
   three JSON files, the machine profile, the water tank,
   `visualizer.json`, `mqtt.json`, `scale.json` and the calibration files,
   or a `.bak` of one) or of
   the database's files, or put one of its own files at such a name, must
   not be in an empty `~/.baristaos` while the service would still move
   `~/.smart_espresso` there, and should be in a folder only you can
   change, as the default is. `--sim` (or `ADC_TYPE=SIM`) exports the
   simulator's `sim_baristaos.db` as `sim_shot_history.json`,
   `sim_reference_shots.json` and `sim_beans.json`. With a custom path,
   each file takes the name its setting gives. When two have the same name
   in different folders, the second gets its setting in front, such as
   `BEAN_BAGS_STATE-beans.json`.

   The export never replaces a file. The JSON files already in
   `~/.baristaos`, their `.bak` copies and the database are left as they
   were. `visualizer.json` is not part of the export: it stays its own
   `0600` file, where it is.

3. With the service still stopped, keep the old JSON files and put the
   exported ones in place, as the service account (`sudo -u pi -i`).
   This is for the default paths, where all three go to one folder,
   `/home/pi/.baristaos`. Set `EXPORT` to the full path of the folder the
   export printed, and `STATE` to the folder of the destinations it
   printed. On an install whose saved state was not moved yet, those are
   in `/home/pi/.smart_espresso`: use that folder.

   ```bash
   EXPORT=/home/pi/.baristaos/json-export-20261217-183000
   STATE=/home/pi/.baristaos
   (
     set -e
     cd "$STATE"
     backup="before-rollback-$(date +%Y%m%d-%H%M%S)"
     mkdir "$backup"
     for name in shot_history.json reference_shots.json beans.json; do
       for file in "$name" "$name.bak"; do
         if [ -e "$file" ] || [ -L "$file" ]; then cp -a "$file" "$backup/"; fi
       done
     done
     for name in shot_history.json reference_shots.json beans.json; do
       new=$(mktemp "$name.rollback.XXXXXX")
       cp -p "$EXPORT/$name" "$new"
       mv "$new" "$name"
     done
     echo "Done. The old JSON files are in $STATE/$backup"
   )
   ```

   It stops at the first step that fails, and copies no exported file
   until every old one is in the backup folder. Each file is copied to a
   new name beside its place, made fresh by `mktemp`, and then renamed
   over it. No other file is written, and a `.bak` that is a link to the
   old file keeps the old contents. A file that is a symlink is backed up
   as the link, not the file it leads to, so copying it back restores the
   link. If it stops, fix what it says and run
   it again: it makes a new backup folder, and the first one keeps the
   files from before.

   The simulator's files start with `sim_`. With a custom
   `SHOT_HISTORY_STATE`, `REFERENCE_SHOTS_STATE` or `BEAN_BAGS_STATE`,
   the export printed where each file goes: back up that file and its
   `.bak` first, then put the exported file there the same way.

4. Go back to JSON: reinstall the previous release, or add
   `STORAGE_BACKEND=json` to `/etc/baristaos.env`. Then start the service
   with `sudo systemctl start baristaos`.

Don't delete `baristaos.db`. It still holds every shot, and the export can
be run again from it later. The previous release keeps the last 200 shots
by default, or `SHOT_HISTORY_MAX` when `/etc/baristaos.env` sets it. The
export writes every shot, so when the shot log holds more, the previous
release keeps the newest ones as it loads it, and the export says so. The
doses of the older shots count in their bags' tally, so the amount left in
each bag stays right, and a reference shot that is one of them is cleared.
Those shots are no longer in the JSON log after the rollback, but they are
still in the database: export again if a later release needs them.

## Upgrading from Smart Espresso

Prefer `sudo ./install.sh` for a new install and for later updates.
It stops `smart-espresso` before moving saved state, when that unit
is installed, so a shot saved during the move is not left behind. The
two services do not share the port and the sensors. It does not delete
`~/.baristaos` or an old checkout.

Saved state is moved before `flow.json` is created. When the service
account's `~/.baristaos` is missing or empty, `~/.smart_espresso` in
that home is renamed to `~/.baristaos`. If the old service ran as
root, `/root/.baristaos` is moved there (or `/root/.smart_espresso`
when that is the folder that still holds the state) and given to the
account. A `~/.baristaos` that already holds files is left as it is,
including its `flow.json`. When `/etc/baristaos.env` is missing,
`/etc/smart-espresso.env` is copied over (mode `0600`) and the old
file is left in place.

The steps below are the hand move, if you are not using the script.
An existing Pi install runs `smart-espresso.service` from
`/opt/smart-espresso` and may read `/etc/smart-espresso.env`.
`deploy/baristaos.service` runs `/usr/bin/python3 /opt/baristaos/main.py`
with working directory `/opt/baristaos`. The env file is optional
(`EnvironmentFile=-/etc/baristaos.env`). Stop the old service before
moving the checkout. Do not run both: they share the port and the sensors.
Do not reboot until the old unit is disabled.

```bash
sudo systemctl stop smart-espresso
OLD=$(sudo git -C /opt/smart-espresso rev-parse HEAD)
echo "$OLD"
sudo mv /opt/smart-espresso /opt/baristaos
if [ -f /etc/smart-espresso.env ]; then
  sudo mv /etc/smart-espresso.env /etc/baristaos.env
fi
sudo git -C /opt/baristaos pull
sudo pip3 install -e "/opt/baristaos[pi,dht]"
sudo cp /opt/baristaos/deploy/baristaos.service /etc/systemd/system/baristaos.service
sudo systemctl daemon-reload
sudo systemctl enable --now baristaos
systemctl status baristaos
```

If any step fails before `/opt/smart-espresso` has been moved, run
`sudo systemctl start smart-espresso`.

Keep this terminal open, or note the commit that `echo "$OLD"` prints;
the rollback needs it. The hand-copied unit uses `/usr/bin/python3`, not the uv
venv. `install.sh` points `ExecStart` at
`/opt/baristaos/.venv/bin/python` and sets `User=` to the Pi account,
so shot history stays in that account's home. The hand-copied unit does
not set `User=`, so systemd runs it as root and shot history moves from
`/root/.smart_espresso` to `/root/.baristaos` on first start.

When `systemctl status baristaos` shows it running, retire the old unit:

```bash
sudo systemctl disable smart-espresso
sudo rm -f /etc/systemd/system/smart-espresso.service
sudo systemctl daemon-reload
```

### Only if something went wrong

Do not run this after a successful upgrade. Stop BaristaOS and put the
old checkout back before starting the old service.
`systemctl start smart-espresso` alone is not enough once the folder
has moved and the package is renamed. In a new shell, paste the noted
commit in place of `$OLD`.

```bash
sudo systemctl disable --now baristaos
sudo rm -f /etc/systemd/system/baristaos.service
sudo systemctl daemon-reload
sudo git -C /opt/baristaos checkout "$OLD"
sudo mv /opt/baristaos /opt/smart-espresso
if [ -f /etc/baristaos.env ]; then
  sudo mv /etc/baristaos.env /etc/smart-espresso.env
fi
if sudo test -d /root/.baristaos && ! sudo test -e /root/.smart_espresso; then
  sudo mv /root/.baristaos /root/.smart_espresso
fi
sudo pip3 install -e "/opt/smart-espresso[pi,dht]"
sudo systemctl start smart-espresso
```

## Configuration

Set via environment variables:

```bash
export ADC_TYPE="ADS1115"          # or "MCP3008" or "SIM"
export HA_ENABLE="True"            # Optional
export HA_URL="http://192.168.1.100:8123"
export HA_TOKEN="your_token_here"

export WEB_ENABLE="True"           # Web dashboard, on by default
export WEB_HOST="0.0.0.0"          # 0.0.0.0 exposes it on the LAN
export WEB_PORT="8080"

export WATER_TANK_ML="2000"        # Pre-profile tank size, migrated once
export WATER_TANK_STATE="~/.baristaos/water_tank.json"

export MACHINE_PROFILE=""          # Unset until a model is chosen
export MACHINE_PROFILE_STATE="~/.baristaos/machine_profile.json"

export STORAGE_BACKEND="sqlite"    # or "json", the previous release's files
export SHOT_HISTORY_STATE="~/.baristaos/shot_history.json"  # Its folder holds baristaos.db
export SHOT_HISTORY_MAX="200"      # JSON only: completed shots kept on disk
export REFERENCE_SHOTS_STATE="~/.baristaos/reference_shots.json"  # JSON only
export BEAN_BAGS_STATE="~/.baristaos/beans.json"                  # JSON only
export VISUALIZER_STATE="~/.baristaos/visualizer.json"  # Mode 0600
export MQTT_STATE="~/.baristaos/mqtt.json"              # Mode 0600
export SCALE_STATE="~/.baristaos/scale.json"            # Mode 0600

export DHT_ENABLE="True"          # Ambient DHT22/AM2302 sensor (GPIO)
export DHT_PIN="4"                # BCM pin number for the DHT22

export FLOW_SAMPLE_INTERVAL="0.005"  # Flow pulse sampling period, seconds
# Pulses per litre. Unset uses ~/.baristaos/flow.json, then 5880.
# A set value overrides the file for this process and does not replace it.
export FLOW_PULSES_PER_LITER=""
# Optional path. Unset is ~/.baristaos/flow.json for the service user.
export FLOW_CALIBRATION_PATH=""

# Pressure transducer output at 0 pressure and at full scale.
# Defaults match a 5 V, 0.5–4.5 V sensor.
# Measure the real voltages with a multimeter: machine off for zero,
# and the voltage at a known pressure from a reference gauge to work out full scale.
export HEAD_V_MIN="0.5"
export HEAD_V_MAX="4.5"
export BOILER_V_MIN="0.5"
export BOILER_V_MAX="4.5"
# Used for a sensor only when that sensor's own V_MIN or V_MAX is unset.
export PRESSURE_V_MIN="0.5"
export PRESSURE_V_MAX="4.5"

# Minutes from the machine coming on to "Heat-soaked". 0 turns it off.
# See "Heat-soak timer" under Web Dashboard.
export HEAT_SOAK_MINUTES="25"

# What a saved shot is compared with. See "Dial-in hints" under Web Dashboard.
export SHOT_TIME_LOW_S="25"   # The shot time window, in seconds
export SHOT_TIME_HIGH_S="30"
export SHOT_TARGET_ML=""      # Target volume in ml. Unset or 0 uses time only
# The target marked on the head pressure meter, in bar.
export HEAD_TARGET_LOW_BAR="8"
export HEAD_TARGET_HIGH_BAR="10"
# Dose the shot form starts with until you save one. Unset or 0 is none.
export DEFAULT_DOSE_G=""

# How the readings become a machine state. See "Machine state thresholds".
export THRESHOLD_READY_MIN_BAR="0.8"   # Boiler pressure that reads as ready
export THRESHOLD_READY_MAX_BAR="1.6"   # Above this it reads as too high

# Maintenance reminders: how much until one is due. 0 or unset is off.
# See "Maintenance reminders" under Web Dashboard.
export BACKFLUSH_AFTER_SHOTS="0"   # Whole shots
export BACKFLUSH_AFTER_LITERS="0"
export DESCALE_AFTER_SHOTS="0"
export DESCALE_AFTER_LITERS="0"

# Alerts through Home Assistant, off by default. See "Alerts".
export ALERT_READY="False"      # The machine became ready
export ALERT_TANK_LOW="False"   # The tank dropped to its low level

# Possible channeling. See "Possible channeling" under Shot history.
export CHANNELING_BREW_BAR="6"         # Extraction starts at this head pressure
export CHANNELING_SETTLE_SECONDS="2"   # ...this long after it is first reached
export CHANNELING_TAIL_SECONDS="3"     # and ends this long before the shot ends
export CHANNELING_WINDOW_SECONDS="1.5" # A change counts within this many seconds
export CHANNELING_DROP_BAR="1.5"       # Head pressure falls by at least this
export CHANNELING_FLOW_RISE_MLS="1"    # or flow rises by this, pressure flat or falling
```

### Machine state thresholds

These set how sensor readings are classified, for a machine that runs
different pressures. They do not control the machine. Unset or blank is the
default. See [Machine State](#machine-state) for how they work together.

| Setting | Default | What it changes |
| --- | --- | --- |
| `THRESHOLD_OFF_BAR` | `0.15` | Boiler pressure below which the machine is off |
| `THRESHOLD_ON_HEAD_BAR` | `0.5` | Head pressure that reads as on (heating) while the boiler is still cold |
| `THRESHOLD_READY_MIN_BAR` | `0.8` | Bottom of the ready band. Below it is heating, and no shot can start |
| `THRESHOLD_READY_MAX_BAR` | `1.6` | Top of the ready band. Above it is `overpressure` |
| `THRESHOLD_STEAM_DROP_BAR_PER_S` | `0.02` | How fast the boiler pressure falls, in bar per second, while steaming |
| `THRESHOLD_DWELL_SECONDS` | `0.8` | How long a new state must hold before it shows, up to 10. A shot shows at once |
| `THRESHOLD_BREW_HEAD_BAR` | `2` | Head pressure a shot needs, to start and to be saved |
| `THRESHOLD_BREW_FLOW_MLS` | `0.3` | Flow, in ml/s, that counts as water moving |
| `THRESHOLD_BREW_FLOW_SECONDS` | `1` | How long that flow must last to start a shot, when no flow meter passes its pulses |
| `THRESHOLD_BREW_PULSES` | `2` | Flow meter pulses that count as water moving. A whole number |
| `THRESHOLD_BREW_PULSE_SECONDS` | `1` | The time those pulses must arrive within, up to 10. The shot also shows as running for about this long after the water stops |
| `THRESHOLD_FLOW_GAP_SECONDS` | `1` | A longer gap between pulses is left out of the shot time |
| `THRESHOLD_MIN_SHOT_ML` | `5` | Volume a shot needs to be saved |
| `THRESHOLD_SHOT_VENT_BAR` | `0.5` | Head pressure at or below which the group has vented, so the next flow is a new shot |
| `THRESHOLD_SHOT_MERGE_SECONDS` | `10` | How long a pause can last and still be the same shot, up to 60 |

- A value that is not a number, or is out of range, is logged once at startup
  and that setting's default is used.
- `THRESHOLD_OFF_BAR` must be below `THRESHOLD_READY_MIN_BAR`, which must be
  below `THRESHOLD_READY_MAX_BAR`. `THRESHOLD_SHOT_VENT_BAR` must be below
  `THRESHOLD_BREW_HEAD_BAR`. If not, it is logged once and that whole group
  goes back to its defaults. An unset setting counts with its default, so a
  ready band under 0.8 bar needs both ends set.
- Keep `THRESHOLD_OFF_BAR` close to zero. The boiler sensor learns its zero
  while the machine reads as off, so a high value can teach it a wrong zero.
  That can shift the boiler reading by up to 3% of the sensor's range, about
  0.15 bar on the 5 bar sensor, and it is kept across restarts.

### Storage

`STORAGE_BACKEND` picks where shots, reference shots and bean bags are
kept:

- `sqlite` (the default, also when unset or empty): one database,
  `baristaos.db`, in the folder of `SHOT_HISTORY_STATE`
  (`~/.baristaos` by default). The simulator uses `sim_baristaos.db` in
  the same folder. Every shot is kept, and `SHOT_HISTORY_MAX` is not
  used. `SHOT_HISTORY_STATE`, `REFERENCE_SHOTS_STATE` and
  `BEAN_BAGS_STATE` still name the previous release's JSON files: SQLite
  never reads or writes them, but keeps them as they are for going back.
  `main.py export-json` writes what SQLite holds in their format (see
  [Rolling back to the JSON files](#rolling-back-to-the-json-files)).
  Startup refuses settings that would let another file overwrite them,
  and the empty history's note points to them. Two installs whose
  `SHOT_HISTORY_STATE` files are in one folder share one database, so
  give each install its own folder.
- `json`: the previous release's files, `SHOT_HISTORY_STATE`,
  `REFERENCE_SHOTS_STATE` and `BEAN_BAGS_STATE`. The shot log still keeps
  the last 200 shots (`SHOT_HISTORY_MAX`). This fallback is kept for one
  release. Startup refuses a profile, tank, JSON store, Visualizer or
  calibration file that would be the database SQLite uses, or its `-wal`
  or `-shm`, counting each file's `.bak`, with the dashboard on or off.
  SQLite is the default, and a JSON write there would replace the shots
  kept in it. With the dashboard off, `BEAN_BAGS_STATE` is still opened
  for the bag in use, so it can't be the profile, tank, shot log or
  reference shots file, or a `.bak` of one, either.

Any other value stops BaristaOS at startup with an error that names
`STORAGE_BACKEND`. The two backends don't share data: SQLite starts empty,
and it never reads, writes, renames or deletes the JSON files.

Both backends sit behind one storage interface, `Stores` in
`baristaos/storage.py`. The dashboard reaches shots, reference shots and
bean bags only through it, and the API answers the same on either
backend. A reference whose shot is gone is cleared only when the shot log
loaded. After a JSON log that failed to load, such a reference is kept,
its file is not rewritten, and new shots take ids above every id the
references name. A machine running without the dashboard follows the
same rules, and only reads the references and bags.

The database runs in WAL mode (`synchronous=NORMAL`, a busy timeout), so
the dashboard can read while a shot is written. It and its `-wal` and
`-shm` files are mode `0600`. A shot is written once, as one transaction,
when it is saved. Each commit is followed by a checkpoint that syncs it to
the card, and a shot is reported saved only once that has worked, so a
saved shot survives a power cut, as it does with the JSON files. If the
checkpoint fails, the shot is kept, the checkpoint alone is tried again
(after half a second, then less often, up to every 30 seconds), and the
shot counts as saved once a checkpoint works. Opening the database runs
a checkpoint too: shots that a run stopped after a failed checkpoint left
only in the WAL count as saved once it, or a later try, works. A reference
shot or bean bag change answers once its commit is in, as the JSON files
answer once written; if its checkpoint fails, that checkpoint is tried
again the same way. A checkpoint that works, after any store's commit,
counts for every shot committed before it. A profile, tank, calibration
or Visualizer file that would be the database, or its `-wal` or `-shm`, is
refused at startup, and so is a Visualizer file that would be one of the
JSON files kept for going back.
So is a `SHOT_HISTORY_STATE`, `REFERENCE_SHOTS_STATE` or `BEAN_BAGS_STATE`
file that would be the database, its `-wal` or `-shm`, or a profile, tank
or calibration file, counting each file's `.bak`: those files are kept as
they are for going back to JSON. Nor can the database be the Visualizer
file of another dashboard open in the same process. While a SQLite
dashboard is open, another dashboard in the same process can't use one of
the JSON files it keeps, or its `.bak`, as a store file, database or
Visualizer file. Nor can it keep, as one of its own JSON files, a file an
open dashboard writes or uses as its Visualizer file. Two SQLite dashboards
may keep the same JSON files: neither writes them.
BaristaOS marks its database with its own SQLite `application_id`. An
unmarked database counts as BaristaOS's only when its tables and indexes
are exactly BaristaOS's, as a test build of this release left them, and it
is marked then. Before opening the file, BaristaOS reads its header as
plain bytes. A marked file is opened when its schema version isn't newer
and its `-wal` holds no copy of the header with another mark or version.
Any other file is checked in a temporary copy of it and its `-wal`, so the
file, its `-wal` and its `-shm` are not opened for that check. A file at
the database's path that is another program's database (one with tables,
or marked by another program even with no tables yet) or from a newer
release stops BaristaOS at startup and is left as it was, `-wal` and
`-shm` included. An empty file is set up as a new database. So is an
unmarked SQLite file with no tables and no schema version: a first start
cut off by a power cut leaves that, since switching a new file to WAL
mode writes its header before the tables are made. `visualizer.json` is
never stored in the database. The scale settings file (`SCALE_STATE`)
follows the same rules as the Visualizer file, and the two can't be one
file.

`MACHINE_PROFILE` chooses the machine. Leave it unset on a fresh
install and the state is Machine not set: tank capacity is null and
shots-left is not computed. An install that already had a tank size
(`WATER_TANK_ML`, or `capacity_ml` in the tank file) is migrated once
onto the Custom profile using that size, so shots-left keeps working.
The API then reports `prompt_pick_model: true`. Dismiss it with
`POST /api/machine-profile/prompt/dismiss` (header
`X-Espresso-Dashboard: 1`). The flag stays false. Migration does not
run again, and it does not overwrite a capacity the user set later.

`GET /api/machine-profiles` lists models and the global shot settings
(25 to 30 s unless [set otherwise](#dial-in-hints), 36 ml per cup, and
`shot_target_ml` when a target volume is set). They are not on a profile,
and switching models does not change them. `GET /api/machine-profile`
is the live one. A profile has a tank capacity and one pressure
target, 9 bar when the profile does not set another.
`POST /api/machine-profile` switches without a restart. Used water
stays. The tank status becomes `refill_needed`, `refill_required` is
true, and shots-left is hidden. Shots are not blocked. Confirm with
`POST /api/machine-profile/refilled` (same dashboard header): used
water goes to 0 and the flag clears. Shot history is left as it is.
A switch during an open shot stays `pending` until that shot is saved,
and the refill flag is set then. The upgrade migration is not a
switch, so it does not ask for a refill. Built-in models carry a tank
size only with a maker spec URL. A model with no spec URL has no
capacity until the user enters one. Theme data is an accent colour id,
not a logo.

`HEAD_V_MIN` / `HEAD_V_MAX` and `BOILER_V_MIN` / `BOILER_V_MAX` are the
voltages that map to zero pressure and to the sensor's rated full scale.
`V_MAX` is the voltage at that rated full-scale pressure, worked out
linearly from a known-pressure reading. Leave them unset to keep 0.5 V
and 4.5 V. The real pair comes from a multimeter calibration, not from
the datasheet alone: a 3.3 V ratiometric transducer cannot reach 4.5 V.
Min must be below max, and both must sit inside the ADC supply (0 V up
to the ADC full-scale, or 5 V when the ADC does not publish one). A bad
value is refused the same way a bad flow threshold is: that sensor is
disabled at startup and a warning is logged, and the other channels still
run. `PRESSURE_V_MIN` and `PRESSURE_V_MAX`
fill in whichever side a sensor did not set for itself.

The flow sensor's pulse polarity is detected automatically: sensors that
idle low (pulses rise) and open-collector sensors that idle high (pulses
drop) are both counted. The default `FLOW_SAMPLE_INTERVAL` is 5 ms
(200 Hz) on a background thread. Do not wrap that channel in a median
filter: a 3-sample median deletes pulses that are only one sample wide,
and the shot volume under-reads. The render loop's 10 Hz alone would
undersample an espresso shot. `/api/status` reports the measured
`sample_hz`.

### Flow calibration

The brew meter is the mini DC3-24V pulse sensor in the parts table.
Its listing does not publish a pulses-per-litre figure. The code and
the example below use 5880, which is one pulse per 0.170 ml. The
dashboard flow rate uses a 1 second window, so the trace steps by
0.17 ml/s. `hardware.yml` does not list this meter. Counts come from
sampling ADS1115 channel A2 on a background thread. A pulse is one
crossing of 2.5 V and 1.0 V. Further samples in the same high or low
phase are not extra pulses.

Home Assistant publishes run on a background thread with a 2 s connect
timeout and a 3 s read timeout. A slow or unreachable server backs off
and cannot freeze the shot timer, the display, or the state classifier.
The published entities are each live sensor, the machine state, the shot
timer and the water tank.

### Generating Home Assistant API Token

To integrate with Home Assistant, you need a long-lived access token:

1. Open your Home Assistant web interface
2. Click on your profile (bottom left corner)
3. Scroll down to "Long-Lived Access Tokens" section
4. Click "Create Token"
5. Give it a descriptive name (e.g., "BaristaOS")
6. Copy the generated token and use it as `HA_TOKEN`

**Important**: Save the token immediately. It is not shown again.
See the [authentication docs][ha-auth].

### MQTT with Home Assistant discovery

BaristaOS can also publish to an MQTT broker, and Home Assistant's MQTT
integration then creates the entities by itself. It is off until you set
it up. The REST publisher above stays as it is, and both can run.

1. Install the `mqtt` extra (`paho-mqtt`) and restart. With `install.sh`,
   name every extra the Pi needs, on this and each later update:

   ```bash
   sudo BARISTAOS_EXTRAS=pi,dht,mqtt ./install.sh
   ```

   By hand: `pip3 install -e ".[pi,dht,mqtt]"`.

2. Save the broker's settings, on the Pi. Only `host` is required. `port`
   is 1883 by default, or 8883 with `"tls": true`, which checks the
   broker's certificate against the system's authorities. `topic_prefix`
   is `baristaos` by default. This asks for the password without showing
   it or leaving it in the shell history:

   ```bash
   IFS= read -rsp "MQTT password: " MQTT_PASSWORD && echo
   printf '%s' "$MQTT_PASSWORD" | python3 -c 'import json, sys
   print(json.dumps({"host": "192.168.1.100", "username": "baristaos",
                     "password": sys.stdin.read()}))' |
     curl -sS -H 'X-Espresso-Dashboard: 1' -H 'Content-Type: application/json' \
       -d @- http://localhost:8080/api/mqtt
   unset MQTT_PASSWORD
   ```

   The publisher takes up the change at once. `GET /api/mqtt` answers the
   settings without the password, and `DELETE /api/mqtt` (with the same
   header) turns MQTT off. A save replaces every setting, so send the
   password again each time. A password is taken only over HTTPS or from
   the Pi itself, as for [Visualizer](#share-to-visualizer).

A **BaristaOS** device appears in Home Assistant with these sensors:

| Sensor | Value | Attributes |
| --- | --- | --- |
| Machine state | `ready`, `brewing`, ... | label, severity |
| Shot timer | s | ml, active, volume_suspect |
| Water tank | mL left | used_ml, suspect_adjusted |
| Water tank level | % | |
| Shots today | count | |
| Last shot | s | ml, bean, rating, started_at, volume_suspect, and possible_channeling when flagged |

The tank sensors are unknown until the tank has a size. State topics are
`<prefix>/<sensor>/state` and `<prefix>/<sensor>/attributes`, and
`<prefix>/availability` is `online` or `offline`. All are retained, sent
only when they change, and sent again after a reconnect. Discovery is
under `homeassistant/sensor/baristaos/`, so one BaristaOS per Home
Assistant: a simulator on the same broker would take over the entities.
Stopping BaristaOS or turning MQTT off leaves the entities in place, shown
as unavailable. Delete the device in Home Assistant to remove them.

The settings are in `MQTT_STATE` (default `~/.baristaos/mqtt.json`,
`~/.baristaos/sim_mqtt.json` for the simulator), mode 0600. It can't be
another state file. You can also write it by hand, with the same fields,
and restart. A file that can't be read is logged and left as it is, and
MQTT stays off: fix or remove it on the Pi. A broker that is down or
refuses the login is tried again, from every second up to every minute.
Neither that nor a missing `paho-mqtt` stops BaristaOS or the dashboard,
and the log never holds the password.

### Alerts

BaristaOS can tell Home Assistant when the machine becomes ready and when
the water tank runs low, with no dashboard open. Both alerts are off by
default. Turn on the ones you want in `/etc/baristaos.env` and restart:

```bash
ALERT_READY=true
ALERT_TANK_LOW=true
```

They go out over whichever Home Assistant publisher is set up, REST, MQTT
or both. With neither, nothing is sent.

| Alert | Sent when | Sent again |
| --- | --- | --- |
| `machine_ready` | The machine state changes to `ready` | After it has left `ready` and is ready again |
| `tank_low` | The tank drops to 15% or less | After a refill, when it runs low again |

A shot leaves `ready` too, so the ready alert also comes after each shot.
`previous_state` is the state before `ready`. Check for `heating` to hear
about the warm-up and not after most shots. A shot that leaves the boiler
below its ready pressure goes through `heating` too, so that alert still
comes.

While the boiler sensor can't be read, the ready alert waits until it is
back. If the head or flow sensor fails during a shot, the alert waits until
that sensor is back or the machine has gone through `heating` or `off`. A
machine that is already ready, or a tank that is already low, when
BaristaOS starts is not a change and sends nothing.

Home Assistant doesn't show an alert by itself. An automation decides what
to do with it, such as sending it to your phone. Use your own phone's
`notify` action here.

Over REST, each alert is a `baristaos_alert` event:

```yaml
triggers:
  - trigger: event
    event_type: baristaos_alert
    event_data:
      alert: machine_ready
      previous_state: heating   # Leave out to hear after every shot
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: "{{ trigger.event.data.title }}"
      message: "{{ trigger.event.data.message }}"
```

Over MQTT, each alert is a message on `<prefix>/alert`. It is not retained.
Discovery also adds an **Alert** event entity to the BaristaOS device.

```yaml
triggers:
  - trigger: mqtt
    topic: baristaos/alert
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: "{{ trigger.payload_json.title }}"
      message: "{{ trigger.payload_json.message }}"
```

If Home Assistant or the broker can't be reached, that is logged and the
alert is tried again for 5 minutes, then dropped. Turning the alerts off
again leaves the **Alert** entity in Home Assistant.

## Simulator

No Pi is required. `ADC_TYPE=SIM` builds fake head, boiler, flow, DHT and
OLED drivers. The status server, dashboard, `/api/status` health and
Home Assistant path are the same code as on the machine. `--sim` and
`ADC_TYPE=SIM` are the same mode.

On a laptop, clone the repo and install the core package. `requirements.txt`
and the `[pi]` and `[dht]` extras are for the Pi only: RPi.GPIO and spidev
do not build on a laptop. Both `pip install .` and `pip install -e .` work.

```bash
git clone https://github.com/idoshr/baristaos.git
cd baristaos
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
python main.py --sim
```

Open <http://localhost:8080>. `ADC_TYPE=SIM python main.py` starts the same
simulator.

```bash
python main.py --sim --seed 59
python main.py --sim --record /tmp/session.csv
python main.py --replay baristaos/test/replay/session.csv
python scripts/hil_checklist.py --sim
```

`SIM_SEED` (default 59) only shifts the flow square wave. The demo cycle
heats, runs a shot, flushes, steams, faults the head for two seconds,
and repeats. Simulator shots, reference shots and bean bags default to
`~/.baristaos/sim_baristaos.db`, its Visualizer account to
`~/.baristaos/sim_visualizer.json`, and its MQTT settings to
`~/.baristaos/sim_mqtt.json`. With `STORAGE_BACKEND=json`, they go
to `~/.baristaos/sim_shot_history.json`,
`~/.baristaos/sim_reference_shots.json` and `~/.baristaos/sim_beans.json`.

`--record` writes `t,ch,volts` (channel 0 head, 1 boiler, 2 flow).
CI replays `baristaos/test/replay/session.csv`: three shots and one
flush. Those traces come from this simulator with seed 59. They are not
a bench capture.

`scripts/hil_checklist.py` without `--sim` is the Pi checklist. If the
flow `sample_hz` is well below 200 Hz, set
`dtparam=i2c_arm_baudrate=400000` in `/boot/config.txt` and reboot.
A simulator run prints:

```text
channel     sample_hz   i2c_errors   zero_V
Head             10.0            0    0.500
Boiler           10.0            0    0.540
Brew            210.0            0    0.000
i2c_error_rate 0.0000
```

Head and boiler are the render loop (10 Hz). Brew counts every virtual
5 ms sample, including the extra read on each render, so it prints 210.

## Usage

See [main.py](main.py) for complete example.

```python
from baristaos.analog_sensor.ads1115_analog_sensor import ADS1115ADC
from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.app import BaristaOS
from baristaos.web.status_server import StatusServer

# Create sensors. The water flow meter's pulse output is wired to the
# ADS1115 A2 channel; the sensor counts pulses by sampling that channel.
analog_devices = [
    PressureAnalogSensor(adc=ADS1115ADC(pin=0, gain=2/3), name="Head", max_pressure_mpa=2.0),
    PressureAnalogSensor(adc=ADS1115ADC(pin=1, gain=2/3), name="Boiler", max_pressure_mpa=0.5),
    WaterFlowAnalogSensor(
        adc=ADS1115ADC(pin=2, gain=1),
        name="Brew",
        pulses_per_liter=5880,
        sample_interval=0.005,
    ),
]

# Run, serving the mobile dashboard on http://<pi-ip>:8080
se = BaristaOS(
    analog_devices=analog_devices,
    client_ha=None,
    display=None,
    web_server=StatusServer(port=8080),
)
se.run()
```

**With MCP3008**: Replace `ADS1115ADC(pin=0, gain=2/3)` with
`MCP3008ADC(pin=0)`. Keep the `max_pressure_mpa` parameter.

## Web Dashboard

A small mobile-first status page runs alongside the render loop. Open
`http://<raspberry-pi-ip>:8080` from your phone (add it to the home screen for
a full-screen view).

It shows:

- **Machine state** (see below) as a full-width block you can read from
  across the kitchen: a 44 px label on a solid colour, with one secondary
  line (how long it has been ready, or boiler pressure against 0.8 bar
  while it warms, plus a thin progress bar). While a shot runs, a
  live timer shows the yield; if you scroll away, a compact timer
  pins to the top edge. Entering the 25–30 s window buzzes once and
  flashes the card (the flash is skipped when the system asks for less
  motion). Holding **Keep screen on** — or long-pressing the state
  card — switches to glance mode: only that state, the heat-soak line
  and, during a shot, the timer.
- **Heat-soak timer**: "Warming up (12 min left)", then "Heat-soaked"
  (see [Heat-soak timer](#heat-soak-timer))
- **Today's shots** in the header, so a glance answers how many shots the
  machine has seen today (restored from the shot log after a restart, and
  reset at local midnight)
- **Head pressure** and **Boiler pressure** on linear meters, in bar. A
  bracket above each meter marks its band, and only the part of a reading
  above the band turns red. The head's is the 8 to 10 bar target, the
  boiler's is its ready band, and both come from the configuration
  (see [Sensor layout](#sensor-layout))
- **Recent shots** as a strip. A filled dot is on target, an open left
  chevron is short, and a filled right chevron is long — the legend under
  the strip uses the same shapes. A tap selects the nearest shot, even
  when the marks sit on top of each other
- **A dial-in hint** under the last shot, such as "Ran fast, try a finer
  grind" (see [Dial-in hints](#dial-in-hints))
- **The bean bag in use**, under the last shot: its name, days since
  roasting, and about how many shots are left, with a notice when it runs
  low (see Bean bags below)
- **Shot history**: the shots saved on the Pi, each with the time of day,
  the duration, the volume, and the verdict in words (short, on target,
  long). Tap one to open it full screen (see [Shot sheet](#shot-sheet))
- **Shot stats**, in Settings: shots per day and per week, total water used,
  the average shot time and volume, and a CSV download of the shot history
- **Water tank level**: how much of the 2 L tank is left, roughly how many
  shots that is, and an _I refilled the tank_ button to reset the count after a refill
- **Alert banners** above the state card, for pressure that is too high, an
  empty or low tank, and maintenance that is due (see
  [Alert banners](#alert-banners))
- **Maintenance reminders**, once you set a limit: "Time to backflush" or
  "Time to descale", with a **Done** button
  (see [Maintenance reminders](#maintenance-reminders))
- **Water used in the last 2 minutes**, in millilitres, with a bar chart
  scaled from 0 to the highest 3-second flow rate in ml/s. A shot's bars
  are filled; a flush or other water is hollow
- **Room** temperature and humidity, with a DHT22 fitted
- **A card for each missing sensor**, with what to check

The page is styled as a quiet pastel bar readout on a near-white ground:
crema for the group, a matcha green for the boiler, pale blue for water,
with a dark scheme that follows the system setting. Text clears
4.5:1 and the small marks (dots, ticks, graph lines) clear 3:1 on
both schemes. Labels are at least 11 px, and anything carrying a
number is at least 12 px. A stronger theme follows
`prefers-contrast: more`. The outline of an empty meter clears 3:1 too,
and a reading inside the target never shows a warning colour. Before the first
`/api/status` response the header and the state card read
**Connecting…** (no green lamp), skeleton placeholders stand in for the
meters and the flow and tank cards, and the footer says **never
connected**. No number is shown until a payload arrives.

If three polls in a row fail, a banner says the machine can't be
reached, how old the last reading is, and offers **Retry now**. Retry
polls immediately and starts the backoff over; it does not pretend the
outage is over. Readings already on screen stay at full contrast with a
**Last seen** tag that names the age of that reading, and the shot
timer does not keep counting. **I refilled the tank** cannot reset the count
while the machine is unreachable, and a
failed reset explains why in a toast. To add your own badge,
drop `logo.svg` into `baristaos/web/static/` and put an
`<img src="/logo.svg">` in the header of
[`index.html`](baristaos/web/static/index.html).

### Sensor layout

The meters follow the sensors that are fitted. One meter is wide with its
numbers beside it, two sit side by side (stacked on a wide screen), and three
share one compact row. A sensor with a temperature and no humidity gets a
meter too, in °C.

- **No signal**: a sensor with an error or no recent reading has a dashed
  outline and a dash for its value.
- **Sensor missing** or **no data**: a card names an expected sensor that
  could not be started, or that has given no reading 30 seconds after
  BaristaOS started, with its input and the setting to check. The head,
  boiler and flow sensors are expected, and the DHT22 unless `DHT_ENABLE` is
  `False`.
- **No sensor readings**: the steps to take when no sensor answers, or when
  all of them have been without a signal for 30 seconds.
  BaristaOS keeps running without any sensor while the dashboard is on, so
  restart it once the wiring is fixed.

The guides come from the configuration, and a restart applies a change:

| Guide | Setting |
| --- | --- |
| Head pressure target | `HEAD_TARGET_LOW_BAR`, `HEAD_TARGET_HIGH_BAR` |
| Boiler ready band | `THRESHOLD_READY_MIN_BAR`, `THRESHOLD_READY_MAX_BAR` |
| Shot timer, verdicts and hints | `SHOT_TIME_LOW_S`, `SHOT_TIME_HIGH_S` |
| Dose in the shot form, until you save one | `DEFAULT_DOSE_G` |

A bad value is logged once at startup and the default is used. If either end
of the head target or the shot time window is bad, or the low end is not below
the high end, both ends go back to their defaults. For the boiler's band, see
[Machine state thresholds](#machine-state-thresholds). The head target only
marks the meter: it does not change what counts as a shot.

### Alert banners

What needs you is shown under the header, above the state card, so you see it
without scrolling. At most two banners show at once, in this order:

1. **Pressure high**: the machine state is `overpressure`. It has no buttons
   and cannot be snoozed.
2. **Water tank probably empty**: less than one shot is left. It cannot be
   snoozed; confirm the refill to clear it.
3. **Water tank low**: 15% or less is left, the same `low` flag as on the
   tank card.
4. **Time to backflush** or **Time to descale**, once the limit you set is
   reached.

**I refilled it** and **Done** do the same as the buttons on the cards, and
ask for the same second tap. **Snooze** hides a banner for 8 hours in that
browser, also after a reload, and lets the next one show. A snooze ends early
once the tank is refilled or the maintenance is done. The cards further down
still show a snoozed reminder.

While the machine cannot be reached, the banners show the last reading, and
the pressure banner says **Pressure was high**.

### Shot sheet

A tap on a shot, in **Recent shots** or in the full list, opens it full
screen. The list underneath does not move, and **✕** or Escape goes back to
the same row. If newer shots have since pushed that shot out of **Recent
shots**, the keyboard focus goes to its row in the full list, or to **All
shots** when that list is closed. **‹** is the previous (older) shot and
**›** the next one, among the 12 newest shots, which are the ones in the
list.

From top to bottom:

- the duration, the verdict, the yield and the ratio
- dose, yield, ratio and peak head pressure. With a
  [Bluetooth scale](#bluetooth-scale) the yield is the cup's weight and the
  ratio is by weight, such as 1:2.1. Without one they use the measured
  volume, such as 18 g : 36 ml
- one chart: pressure in bar on the left axis, flow in ml/s on the right,
  and the target window (25–30 s by default) shaded. The boiler is a dotted
  line on the pressure axis, when that sensor is fitted. Press and drag to
  read the time, pressure and flow at any moment. With a keyboard, focus the
  chart and use the arrow keys, Page Up, Page Down, Home and End
- the [dial-in hint](#dial-in-hints) and the
  [channeling](#possible-channeling) flag
- the bean, bag, grind, rating and note

**Edit**, **Set as reference**, **Download image** and **Share to
Visualizer** stay at the bottom of the screen. Where the browser can share
files, **Download image** is **Share shot** instead. While you edit a shot, **✕**
and Escape close the form first.

### Machine State

[`machine_state.py`](baristaos/machine_state.py) classifies the machine
from the live readings, in this priority order:

| State | Condition | Meaning |
|-------|-----------|---------|
| `brewing` | Head ≥ 2 bar and the boiler at or above 0.8 bar, with flow ≥ 0.3 ml/s for 1 s, or 2 pulses within 1 s | "Shot running" |
| `steaming` | Boiler falling faster than 0.02 bar/s | "Steaming milk" |
| `off` | Boiler < 0.15 bar and the head is not already pressurized | "Off" |
| `heating` | Machine has left off and the boiler is still below 0.8 bar | "Heating" |
| `overpressure` | Boiler > 1.6 bar | "Pressure high. Check the pressurestat." |
| `ready` | Boiler in the 0.8–1.6 bar band | "Ready for a shot" |

A state must hold for 0.8 s before it is published, so one noisy ADC sample
cannot make the dashboard flicker; `brewing` is the exception and is published
as soon as flow has held for 1 s, so the shot timer starts on time. The
numbers here are the defaults. If your machine runs different pressures, set
the [`THRESHOLD_*` variables](#machine-state-thresholds).

While brewing, the classifier times the shot and measures its volume. With
a flow meter, water is moving when 2 pulses arrive within 1 s. That does
not depend on pulses per litre, so one noise pulse is not flow. Recorded
seconds run from the first of those pulses to the last, and a gap longer
than 1 s is left out. Recorded millilitres are the pulses in that span,
including the ones just before the state changed. The 1 s average is what
the flow chart and Home Assistant show. Head pressure on its own does not
publish "Shot running", including the rise while a heat exchanger warms up.
Flow before the boiler is up to pressure is the power-on fill: the tank
counts that water and no shot is saved. A saved shot also needs at least
2 s of flow, 5 ml, and a head peak at the brew threshold (2 bar). A flush or
rinse with no brew pressure, and a backflush that barely moves water, update
the tank and are not shots. A pause that stays above 0.5 bar is the same
shot when flow returns within 10 s. Once the head vents (0.5 bar or less
with the water stopped), the next one is a new shot. One low head reading
while water still flows is not a vent. The dashboard marks the 25–30 s
window on the shot timer, so you can see a shot running fast or long while
it happens. Saved rows keep that verdict in words, not only in colour. That
same shot is appended to the shot history below.

#### Dial-in hints

After each saved shot, the state card compares it with your targets and
suggests one change for the next shot. It is only a suggestion: BaristaOS
does not control the machine or the grinder.

| Time | Volume, with `SHOT_TARGET_ML` set | Hint |
| --- | --- | --- |
| Under the window | Any | Ran fast, try a finer grind |
| Over the window | Any | Ran long, try a coarser grind |
| In the window | More than 10% under | Good time, low volume, try a coarser grind |
| In the window | More than 10% over | Good time, high volume, try a finer grind |
| In the window | On target, or no target set | On target |

- The window is `SHOT_TIME_LOW_S` to `SHOT_TIME_HIGH_S`, 25 to 30 s by
  default. The shot timer, the Short and Long labels and the buzz use the
  same window. The timer's track ends at 40 s, or later when the
  window needs the room.
- `SHOT_TARGET_ML` is the flow meter's volume. Without it, or with `0`, the
  hint uses time only. When the volume is off target, the hint names both
  volumes.
- A bad value is logged once at startup and the default is used. If either
  end of the window is bad, or the low end is not below the high end, the
  whole window goes back to 25 to 30 s.
- A flush that is not saved as a shot gets no hint. Neither does a shot whose
  flow calibration looks off, since the dashboard gives it no verdict either.

#### Heat-soak timer

The group on an E61 machine keeps warming long after the boiler reads
"Ready for a shot". The dashboard counts down from when the machine came
on: "Warming up (12 min left)", then "Heat-soaked" after
`HEAT_SOAK_MINUTES` (25 by default, `0` hides it). It is an estimate from
a timer. No sensor reads the group's temperature.

- The count starts when the state leaves `off` for any on state, and clears
  when the state is `off` again. Shots, flushes and steaming do not
  restart it.
- `off` is read from the pressure, so a machine switched off and on again
  before its boiler has cooled down keeps its count.
- The reverse can happen early in the warm-up: venting the group while the
  boiler is still below 0.15 bar can read as `off`, and the count restarts.
- If BaristaOS starts while the machine is already on, the count starts
  then: it cannot know how long the machine had been on.
- It needs the boiler sensor. Without one, off cannot be told from ready,
  and the line stays hidden.

### Shot history

[`shot_history.py`](baristaos/shot_history.py) keeps every completed
shot, not just the last one. A shot is saved when it flowed for at least
2 s, reached 5 ml, and head pressure peaked at the brew threshold. A flush,
rinse, or backflush is left out. Each record stores:

- when the shot started (`started_at`, local time with its UTC offset)
- how long water was flowing (`seconds`, the same number as the live timer)
- the volume in millilitres
- headline peaks for head pressure, boiler pressure and flow
- the curves, sampled about four times a second: head pressure, boiler
  pressure when that sensor is fitted, and flow rate
- `clock_synced`: false when the wall clock was still before 2020, which
  is what a Pi with no RTC reports until the clock is set
- `bean_bag_id`: the bean bag the shot counts against: the one in use when
  the shot started, when there was one, unless the shot was moved since (see
  Bean bags)
- `yield_g`: the cup's final weight, when a [Bluetooth scale](#bluetooth-scale)
  was connected

A shot marked that way is re-stamped if the clock then steps forward by
30 seconds or more while this process is running.

`samples[].t` is elapsed time from the start of the shot, pauses included,
so the chart shows the pressure profile as it happened. The duration above
the chart does not count those pauses. Peaks are taken from every reading,
including ones that fell between two stored points.

Each shot is written once, when it is saved, as one transaction in the
`shots` table of the database (see [Storage](#storage)). The write runs
off the render thread, and samples are never written while a shot runs.
Every shot is kept. Only the shot summaries and the newest shots' curves
stay in memory; any other curve is read from the database when
`GET /api/shots/<id>` asks for it. Today's totals and bag usage are summed
in SQL. Editing a shot's details is one transaction too: one that fails
leaves the shot as it was in the database.

With `STORAGE_BACKEND=json`, the log is written to `SHOT_HISTORY_STATE`
(default `~/.baristaos/shot_history.json`) once per completed shot. The
temp file and its directory are fsynced, and the previous good file is
kept as `shot_history.json.bak`. `SHOT_HISTORY_MAX` (default 200) caps the
file; the oldest shots fall off. An idle machine does not rewrite it. A
missing file starts an empty log. An unreadable file is renamed to
`shot_history.json.corrupt-<time>` and is not overwritten; the `.bak` is
loaded when one is there.

#### Possible channeling

A shot whose curve suggests channeling shows a **Possible channeling** chip
on the shot detail and in its history row, with a tip:
"Check puck prep: distribution, tamp and dose." The chip has a mark and
words, not colour alone. On the shot detail, a dotted line marks the moment
on the chart.

It looks at extraction only. Extraction starts `CHANNELING_SETTLE_SECONDS`
after head pressure first reaches `CHANNELING_BREW_BAR`, and ends
`CHANNELING_TAIL_SECONDS` before the shot ends (the saved duration, or the
last reading if the curve is shorter). The saved duration leaves out a pause,
so any pause in the shot is added back first. Preinfusion and the fall in
pressure as a shot is stopped are outside it. A shot that channels before
head pressure reaches `CHANNELING_BREW_BAR` (6 bar by default) is not
flagged, because extraction has not started. A shot is flagged when, inside
`CHANNELING_WINDOW_SECONDS`:

- head pressure falls by at least `CHANNELING_DROP_BAR`, or
- flow rises by at least `CHANNELING_FLOW_RISE_MLS` while pressure is flat
  (up by 0.5 bar at most) or falling.

Readings arrive about three times a second. Each curve is smoothed with a
median of three readings, so a change has to last two readings to count,
and the first and last readings never count on their own. Points marked
`filled` repeat the last reading across a stall and are skipped. A shot
whose volume is suspect has unreliable flow, so only its pressure is
checked.

The defaults come from the replay shots in the repository (shots 76 to 80,
the Appartamento replay and the recorded session), none of which is
flagged. Inside extraction, those shots fall at most 0.63 bar within 2 s
and their flow rises at most 0.34 ml/s. A value that is not a number, or is
out of range, is refused at startup with a warning, and the default is used.
`CHANNELING_WINDOW_SECONDS` must be at least 0.5, or a 3 Hz curve has no two
readings to compare.

The flag is worked out when a shot is served, like `volume_suspect`, so a
shot saved before this check is flagged too, and the file is not rewritten.
Each shot in the API has `possible_channeling` (true or false), and
`channeling_at` (seconds into the shot, on the same clock as `samples[].t`)
when it is true.

`GET /api/status` includes a small `shots` block (`count`, and `recent`
newest first, without curves) so the dashboard list updates on the poll it
already does. While SQLite has no shots and the previous release's JSON
files are still there, that block also has `before_upgrade`, with the
`folders` they are in and the `setting` that switches back to them, for the
empty history (see [Release notes](#release-notes)). `GET /api/shots` is
that list on its own; `?limit=20` returns the newest 20 summaries and
`count` is still the whole log. `?offset=20&limit=20` skips the newest 20
and returns the next 20, still newest first and without curves. A missing
`offset` is 0, so with neither `limit` nor `offset` the response is every
summary, as before. A negative or non-numeric `offset` or `limit` answers
`400`.
`GET /api/shots/<id>` returns one shot with its curves. That object is what
the shareable shot card is drawn from, in the browser — start, duration,
volume, curves, bean, dose, grind, rating and the possible channeling flag.
An unknown id answers `404`. With SQLite, a shot or list the database can't
read right now answers `503` with `{"error": "shot not read"}`, and so does
a Visualizer download or upload of that shot.

```json
{
  "id": 42,
  "started_at": "2026-10-25T08:56:12-04:00",
  "seconds": 27.0,
  "ml": 36.4,
  "peak_head_bar": 9.1,
  "peak_boiler_bar": 1.2,
  "peak_flow_mls": 1.8,
  "samples": [
    {"t": 0.0, "head_bar": 2.1, "boiler_bar": 1.2, "flow_mls": 0.4},
    {"t": 0.25, "head_bar": 9.1, "boiler_bar": 1.2, "flow_mls": 1.8}
  ]
}
```

#### Stats and CSV export

Settings has a **Shot stats** section, worked out from the saved shots each
time Settings opens: how many there are, the water they used, the average
shot time and volume, and the shots per day (the last 7 days) and per week
(the last 8 weeks, from Monday). Days are local days on the Pi. A shot whose
volume isn't plausible for an espresso counts as a shot, but its volume is
left out of the water and the average volume, as in today's total. With
`STORAGE_BACKEND=json` the stats cover the shots the log still keeps.

`GET /api/shots/stats` returns the same figures:

```json
{
  "count": 42,
  "water_ml": 1533.0,
  "suspect_shots": 0,
  "average_seconds": 27.4,
  "average_ml": 36.5,
  "days": [{"date": "2026-10-25", "shots": 3}],
  "weeks": [{"start": "2026-10-19", "shots": 14}]
}
```

**Download CSV** in the same section saves every shot, oldest first, from
`GET /api/shots.csv`: a header row, then one row per shot with the fields of
`GET /api/shots` and no curves. The file is UTF-8 with a byte order mark, so
Excel reads accented and non-Latin bean names; in Python, open it with
`encoding="utf-8-sig"`. Text starting with `=`, `+`, `-` or `@` that isn't a
number gets a leading apostrophe, so a spreadsheet doesn't run it as a
formula. Without saved shots the file has only the header row.

### Reference shot

Open a saved shot and press **Set as reference** to compare other shots
with it. There is one reference per bean, matched on the shot's bean with
case and surrounding spaces ignored, and one default for shots with no
bean. A new reference for the same bean replaces the old one. **Clear
reference** on that shot removes it.

Another shot opens with the reference's pressure and flow behind its own, as
dashed lines on the same axes, with a legend, when both shots were saved
with a curve. Under the chart are the differences in yield (ml), time (s)
and peak head pressure (bar), this shot minus the reference. The yield
difference is `?` when either volume is suspect. A shot with no reference
for its bean is compared with the default reference.

While a shot runs, the Now view shows the reference for the bean bag in
use, or the default when that bean has none, behind the live pressure
curve. A switch to another bag changes it on the next status update. With
no bag in use, it is the reference for the last bean saved, or the
default. **Reference during a shot** in Settings turns that off.

References live outside the shot records, in the database's
`reference_shots` and `reference_settings` tables. With
`STORAGE_BACKEND=json` they are in `REFERENCE_SHOTS_STATE` (default
`~/.baristaos/reference_shots.json`), written the same way as the shot
log, with a `.bak`, in the shape below. The shot records and their schema
do not change. A reference whose shot is no longer stored (with JSON, one
that has left the last 200), or now has another bean, is cleared quietly
the next time the references are read. With JSON, when the shot log did
not load at start-up (its file or `.bak` was there but unreadable, or an
earlier start had kept it aside as `.corrupt-*`), a reference whose shot
is missing is kept until a start where the log loads. One whose shot is
there with another bean is still cleared. New shots meanwhile get ids
above the ones those references name, so a reference never points at a
new shot. A database that cannot be read stops BaristaOS at start-up
instead, and while its shots cannot be read later, the references are
served as they are and none is cleared. That includes a database whose
shots can be read but whose reference or bean bag tables can't: the
dashboard doesn't start without them, rather than start with them empty.
`STORAGE_BACKEND=json` runs on the JSON files meanwhile, without the shots
saved in SQLite. With SQLite, a shot whose save was refused stays in
memory for download until a restart, but it can't become a reference:
`POST /api/shots/<id>/reference` answers `404`. A shot still being saved
is waited for up to a second first. If it is still being saved after
that, the answer is `503` with `{"error": "reference not saved"}`, the
previous reference stays, and a later try can set it.

```json
{"version": 1, "beans": {"ethiopia guji": 76}, "default": 80, "live_overlay": true}
```

`GET /api/status` carries the same object as `shots.references`. The
writes need the `X-Espresso-Dashboard: 1` header:
`POST /api/shots/<id>/reference` sets it, `DELETE` on the same path clears
it, and `POST /api/reference-shots` with `{"live_overlay": false}` turns the
live overlay off. `GET /api/reference-shots` reads them.

### Bean bags

Settings has a **Beans** section. Add a bag with its name and weight in
grams, and optionally the roaster, the roast date and the date you opened
it. One bag is in use at a time: the first bag you add is, and **Use this
bag** switches to another. **Archive** puts a finished bag away (and
**Restore** brings it back). Bags are never deleted, so past shots keep
the bag they were made with.

Each new shot is linked to the bag in use through `bean_bag_id` on the
shot. When you edit that shot, its bean is filled in with the bag's name,
and its dose with the last dose you saved. The default reference shot is
the exception: it has no bean, so its bean is left empty, and saving a
note or a rating keeps it the default.

A shot made while the wrong bag was in use can be moved. Open the shot,
choose **Edit**, and pick its bag under **Bag**, or **No bag**. Archived
bags are listed too, so a shot can go back to the bag it was made with.
Its dose then counts against the bag you picked: the old bag's amount
left goes up by that dose, and the new bag's goes down. A bean the form
filled in from the old bag follows the bag you pick, and **No bag** clears
it. As with any edit, Save keeps what the form shows, so on a shot with no
dose yet, clear the dose field to leave it without one.

`POST /api/shots/<id>` with `{"bean_bag_id": 3}` moves the shot, and
`{"bean_bag_id": null}` unlinks it. Only the fields sent change: a body
with just the bag leaves the dose, bean, grind, note and rating as they
are. It needs the `X-Espresso-Dashboard: 1` header. An id that no bag has
answers `400`, and an unknown shot `404`.

How much is left is worked out from the shots every time it is shown: the
bag's weight minus the doses its shots carry now. Saving a dose later, or
changing one, moves the figure straight away. A shot without a dose
doesn't change it, and the dashboard says how many shots had no dose. If
the doses add up to more than the bag's weight, the amount shows 0 g with
a notice saying by how much, so a negative amount is never shown. SQLite
keeps every shot, so nothing falls off. The JSON log keeps the last 200
shots: when an older shot falls off, its dose is kept in a small per-bag
tally in the shot log, with the bag's last 5 doses, so neither the amount
left nor the usual dose jumps. SQLite still counts a tally like that when
one is in its `retired_bags` table, and adds none.

Shots left is the amount left divided by the usual dose, rounded down. The
usual dose is the average of the bag's last 5 doses, or, before the bag
has any, the last dose saved. Days since roasting count from the roast
date to today, both as local dates on the Pi. Without a roast date, or
while the Pi's clock isn't set, the age is left out.

The Now view shows the bag in use under the last shot, for example
`Kiambu · 12 days off roast · about 5 shots left`. When fewer shots than the
**Low-bag notice** setting are left (3 by default; Off turns it off), a
notice appears under it, separate from the tank's refill warning. Both are
hidden while a shot runs and in glance mode.

A bag needs a name (up to 40 characters) and a weight from 1 to 5000 g.
Dates are `YYYY-MM-DD`. A date that doesn't exist, a date more than a day
ahead of the Pi's date, and an open date before the roast date are refused
with a message that names the field.

Bags live in the database's `bean_bags` and `bean_settings` tables. A
change is one transaction, so a refused one leaves the bags as they were.
With `STORAGE_BACKEND=json` they are in `BEAN_BAGS_STATE` (default
`~/.baristaos/beans.json`), written the same way as the shot log, with a
`.bak`, in the shape below. A reinstall keeps them, like everything else
in `~/.baristaos`.

```json
{"version": 1, "next_id": 2, "active_id": 1, "low_shots": 3,
 "bags": [{"id": 1, "name": "Kiambu", "roaster": "Square Mile",
           "roast_date": "2026-12-03", "weight_g": 250.0,
           "open_date": "2026-12-06", "archived": false}]}
```

`GET /api/beans` lists every bag, newest first, with `used_g`,
`remaining_g`, `over_g`, `dosed_shots`, `undosed_shots`, `usual_dose_g`,
`shots_left`, `days_since_roast` and `low`. `GET /api/status` carries the
bag in use as `beans.active`, with `beans.low_shots`. The writes need the
`X-Espresso-Dashboard: 1` header and answer with every bag:
`POST /api/beans` adds one, `POST /api/beans/<id>` changes or archives one,
`POST /api/beans/active` with `{"id": 3}` (or `null`) picks the bag in
use, and `POST /api/beans/settings` with `{"low_shots": 3}` sets the
notice. A refused field answers `400` with `error` and `field`.

### Bluetooth scale

A Bluetooth scale under the cup shows the cup's weight and the flow in g/s
while a shot runs, and saves the yield with the shot. It is optional and
off until you set one up: until then nothing uses Bluetooth.

| Scale | Protocol from |
|-------|---------------|
| Decent Scale | the maker's API page |
| Bookoo | the maker's protocol page |
| Acaia | the open source `pyacaia`; the maker publishes none |
| Felicita | the open source Beanconqueror; the maker publishes none |

None of these has been tried with a real scale yet, only with example
messages.

1. Install the `scale` extra on the Pi, with the same installer, and use
   the same line for later upgrades. The extra is wheels only, so nothing in
   it is compiled:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/idoshr/baristaos/main/install.sh \
     | sudo BARISTAOS_EXTRAS=pi,dht,scale bash
   ```

   If Settings says it can't reach the scale and access was denied, add the
   service account to the `bluetooth` group
   (`sudo usermod -aG bluetooth <user>`) and restart BaristaOS.
2. Turn the scale on and find its address with
   `bluetoothctl --timeout 15 scan on`. Close the scale's phone app first: a
   scale talks to one device at a time.
3. In Settings, under **Scale**, pick the kind, enter the address and save.

Put the empty cup on the scale and tare it before the shot, on the scale or
with **Tare** in Settings. BaristaOS never tares on its own. Without a tare
the yield counts the cup too.

`yield_g` is the last steady weight, up to 5 s after the water stops, so
lifting the cup early, or putting another one down, doesn't change it. When
the head vents at once, the shot is saved then, and the last drops are not in
it. A shot has no
`yield_g` when the scale wasn't sending as the water stopped. With a dose on
the shot, the API also gives `brew_ratio`, `yield_g` divided by the dose. It
is worked out each time, so it follows an edit of the dose.

A scale that drops is tried again, after 2 s and then less often, up to once
a minute. Shots are timed and saved the same without it. The choice is kept
in `SCALE_STATE` (default `~/.baristaos/scale.json`,
`~/.baristaos/sim_scale.json` in the simulator) with mode 0600, and is read
at startup.

`GET /api/scale` answers with the saved scale and whether it is connected.
`POST /api/scale` with `{"protocol", "address"}` saves one, `DELETE` removes
it, and `POST /api/scale/tare` zeroes it. The writes need the
`X-Espresso-Dashboard: 1` header. While a shot runs with a scale set up,
`GET /api/status` has a `scale` block: `connected`, `weight_g` and
`flow_gs`.

### Share to Visualizer

An open shot has a **Share to Visualizer** button next to **Download
image**, the shot card button.
It uploads the shot to [Visualizer](https://visualizer.coffee), and once
that works it links to the shot there. The Pi does the upload, not the
phone. A Flask worker waits for Visualizer for up to 5 s to connect and
15 s for the answer, so the render loop and the machine state keep
running.

**Download Visualizer file** gives the same file to upload yourself, on
Visualizer's upload page. It works with or without an account saved.

Settings has a **Visualizer** section. Save your Visualizer email and
password, or paste a token instead (it needs the `upload` or `write`
scope, and a Visualizer token lasts a week). **Remove** deletes the
account from the Pi.

The Pi takes the account only over a link nobody else on the Wi-Fi can
read: HTTPS, or from the Pi itself. The dashboard is plain HTTP, so a
phone or laptop that opens it at the Pi's address sees how to do that
instead of the form. From a computer, open an SSH tunnel to the Pi:

```bash
ssh -L 8080:localhost:8080 <user>@raspberrypi.local
```

Then open <http://localhost:8080> on that computer and save the account
there. A browser on the Pi itself works too. Settings on a phone shows
the same tunnel line: save the account from a computer that way, and the
phone can share shots with it.

A reverse proxy on the Pi must terminate TLS, or set `X-Forwarded-Proto`
(or `Forwarded` with `proto=`) to the scheme the browser used. The safe
way is to set the header on every request it forwards, HTTPS or not; in
nginx that is `proxy_set_header X-Forwarded-Proto $scheme;`. A request
whose header says it came over plain HTTP is refused. The proxy connects
from the Pi itself, so a proxy that forwards plain HTTP without that
header is taken for a private link by mistake, and a password saved
through it crosses the Wi-Fi in clear. Those headers can only refuse a
request, so another device can't get in by sending one.

The header does not make plain HTTP safe: it makes the Pi refuse the save,
but the password has already crossed the Wi-Fi by then. To save the
account through a proxy, the proxy must serve HTTPS. Behind a plain-HTTP
proxy, tunnel to the dashboard's own port (`WEB_PORT`, 8080 by default),
not the proxy's: the proxy marks a tunnelled request as plain HTTP too,
and the save is refused. Settings says so under the tunnel line, on any
port: a proxy can listen on 8080 when `WEB_PORT` moved the dashboard. The
tunnel and the proxy both reach the dashboard on the Pi's loopback, so
`WEB_HOST` must be the default `0.0.0.0` or `127.0.0.1`, and the proxy's
upstream `127.0.0.1`. Bound to one LAN address, the dashboard is not on
`localhost`, and a connection to that address comes from the Pi's LAN
address, not from the Pi itself, so the save is refused. Only saving sends
a secret, so **Remove**, uploading and the file work from any device.

The account lives in `VISUALIZER_STATE` (default
`~/.baristaos/visualizer.json`, `~/.baristaos/sim_visualizer.json` for
the simulator). It can't be a state file or a flow or pressure
calibration file, since **Remove** deletes it. The file is written with
mode 0600, and a file that
other users can read is set back to 0600 when it is read. No API returns
the account: `GET /api/visualizer` answers only `{"configured": true}` or
`false`. The email, password and token are never logged, and text that
Visualizer sends back has them taken out before it is shown.

A simulated shot is not uploaded. A shot whose volume is suspect asks
first, and its notes say the flow line may be wrong. A shot is uploaded
only once it is saved in the shot file on the Pi, so Visualizer never
keeps a shot the Pi could lose in a restart. A shot that has just
finished waits up to 10 s for that write, which usually takes well under
a second. If the write fails, the shot stays off Visualizer until the
next shot or note is saved, and the file is still there to download. Visualizer's own
limits come back as messages: a wrong password (401), an account that
can't upload (403), a file it refused or the 30 shots a day limit (422),
too many uploads (429), a timeout and no network. Visualizer matches an
upload to an earlier one from the same account by its curves, so uploading
the same shot again updates that shot rather than adding a new one. That
holds once the earlier upload has been saved. Trying again while
Visualizer is still saving it can add the shot twice, so after a timeout,
check Visualizer before you try again.

#### The file

Visualizer works out what made a file from what is in it, and reads any
JSON with a top-level `samples` key as a GaggiMate shot. A BaristaOS shot
has one, so it is never sent as it is. It is written in the shape that
Visualizer's Decent JSON parser reads, and has no `samples` key:

```json
{"timestamp": 1762586882,
 "elapsed": [0.0, 0.3, 0.6],
 "pressure": {"pressure": [0.4, 2.1, 6.8]},
 "flow": {"flow": [0.0, 0.3, 1.1]},
 "app": {"data": {"settings": {"bean_type": "Kiambu", "bean_weight": "18.0",
                               "grinder_setting": "2.5",
                               "espresso_notes": "Syrupy"}}}}
```

`timestamp` is `started_at`, `elapsed` is `samples[].t` (Visualizer's
`timeframe`), and the two curves are head pressure and flow
(`espresso_pressure` and `espresso_flow`). The bean, dose (in grams),
grind and note go to `bean_type`, `bean_weight`, `grinder_setting` and
`espresso_notes`. Visualizer serves a shot as `timeframe` and `data`, but
its parser does not read that shape back: such a file has no curve, and
Visualizer refuses it.

The curve is the one the dashboard draws, cut at the shot's duration.
Points marked `filled` only repeat the last reading across a stall, and
Visualizer can't mark a point as not measured, so they are left out and
Visualizer draws a straight line between the real readings either side.
A point missing its head pressure or its flow reading is left out too,
with its `elapsed` time, so the file never holds `null` and the three
arrays stay the same length. A file needs at least 2 points: a shot with
fewer left is refused (`no_curve`), for the download and the upload alike.
Boiler pressure, the volume in ml and the rating stay on BaristaOS.

`GET /api/shots/<id>/visualizer` downloads the file.
`POST /api/shots/<id>/visualizer` uploads it and answers `{"id", "url"}`;
send `{"confirm_suspect": true}` for a suspect shot. The dashboard also
sends the shot's `started_at`, in the body and as `?started_at=` on the
file link: a shot can be lost in a restart before it reaches the disk,
and its id then goes to the next shot, so a different `started_at` is
refused (`shot_changed`) instead of sending or giving that one. What
happened, **Try again** and the file link stay with the shot that was
shared. A refusal before the upload answers `409` (`not_saved` and
`save_failed` when the shot isn't in the shot file yet), a failed upload
`502` (or `504` for a timeout), each with `error` and `reason`. Each upload uses
the account saved when it arrives, so a confirmation or **Try again**
after a change uses the new one. `POST /api/visualizer` with
`{"email", "password"}` or `{"token"}` saves the account, and `DELETE` on
the same path removes it. The writes need the `X-Espresso-Dashboard: 1`
header, and a save that isn't over HTTPS or from the Pi itself answers
`403`.

### Water Tank

[`water_tank.py`](baristaos/water_tank.py) subtracts the flow sensor's
lifetime volume from a baseline, so _used_ is the water used since the tank
was last filled. Pressing **I refilled the tank** (a two-tap confirm, so a stray tap
cannot wipe the count) calls `POST /api/tank/reset`, which moves the baseline
to the current total.

The count is written to `WATER_TANK_STATE` (atomically and fsynced, at most
every 15 s to spare the SD card) and restored on boot — otherwise every
restart would claim a full tank. A bad file is kept as
`water_tank.json.corrupt-<time>` and the last good `.bak` is used when one
exists. The dashboard warns below 15% remaining.

### Maintenance reminders

[`maintenance.py`](baristaos/maintenance.py) counts saved shots and the
water through the flow meter since the last backflush, and separately since
the last descale. Set a limit and the dashboard shows a reminder once it is
reached:

- `BACKFLUSH_AFTER_SHOTS` and `BACKFLUSH_AFTER_LITERS`
- `DESCALE_AFTER_SHOTS` and `DESCALE_AFTER_LITERS`

With both limits set for one care, the first one reached shows the reminder.
All four are off by default, and `0` turns one off. A value that is not a
number, is negative, or is not a whole number of shots prints a warning and
counts as off. BaristaOS picks no numbers for you: your machine's manual and
your water decide them.

Press **Done** after the care, and again to confirm. That counter starts
again from zero; the other one is kept. BaristaOS only reminds: it cannot
tell that you backflushed, and it never controls the machine.

- A flush that is not saved as a shot adds its water, not a shot.
- The water of a shot whose volume is suspect is left out, as in the tank.
- Counting runs with the limits off too, so a limit set later already knows
  what was used since this release was installed. Older shots are not counted.
- Steam and hot water that bypass the flow meter are not counted.

The counters and the time of each reset are kept beside the tank's file and
named after it, `~/.baristaos/water_tank_maintenance.json` by default, and
survive a reboot and a reinstall.

The page polls `GET /api/status` once per second:

```json
{
  "pressure": [{"name": "Head", "bar": 9.1, "max_bar": 20.0}],
  "flow": [{"name": "Brew", "recent_ml": 36.0, "total_ml": 128.4,
            "flow_rate_lpm": 0.108, "flow_rate_mls": 1.8, "sample_hz": 200.0,
            "window_seconds": 120.0, "chart": [0.0, 1.2],
            "chart_shot_ml": [0.0, 1.2]}],
  "machine": {"state": "heating", "label": "Heating", "severity": "warn",
              "since_seconds": 12.4, "boiler_rate": 0.0,
              "shot": null,
              "last_shot": {"seconds": 27.0, "ml": 38.4},
              "history": [{"seconds": 27.0, "ml": 38.4}],
              "today": {"shots": 5, "ml": 183.4}},
  "heat_soak": {"target_minutes": 25.0, "elapsed_seconds": 612.4,
                "remaining_seconds": 887.6, "ready": false},
  "shots": {"count": 42, "recent": [
    {"id": 42, "started_at": "2026-10-25T08:56:12-04:00",
     "seconds": 27.0, "ml": 36.4, "peak_head_bar": 9.1,
     "peak_flow_mls": 1.8}]},
  "maintenance": {"backflush": {"shots": 101, "ml": 5120.4,
                                "limit_shots": 100, "limit_ml": null,
                                "last_reset": "2026-10-02T09:14:00-04:00",
                                "due": true}},
  "tank": {"capacity_ml": 2000.0, "used_ml": 420.0, "remaining_ml": 1580.0,
           "percent": 79.0, "low": false, "empty": false, "shots_left": 43,
           "refills": 3},
  "other": [],
  "window_seconds": 120.0,
  "uptime": 412.3
}
```

`chart` is the millilitres in each 3 seconds of the last 2 minutes, oldest
first, and `chart_shot_ml` is how much of each a shot used. The rest is a
flush or other water. It includes the first water, before the group is up to
pressure, so it can add up to a little more than the saved shot's `ml`.

`heat_soak` is left out when the timer is off, or while the machine is
`off` or `unknown`. `maintenance` lists only the kinds with a limit, and is
left out when none has one.

`POST /api/maintenance/backflush/reset` and
`POST /api/maintenance/descale/reset` are the **Done** buttons. They need the
same header as the tank reset below, and answer `503` with the counter
unchanged when the reset could not be saved.

`POST /api/tank/reset` marks the tank as refilled and returns the new tank
block. It requires the header `X-Espresso-Dashboard: 1`, which the dashboard
sends: a page on some other site that your phone happens to have open cannot
set a custom header without a CORS preflight this server never grants, so it
cannot zero your tank count behind your back.

Each pressure, flow and other entry also carries `health` (`ok`,
`last_error`, `last_ok_age_s`). A failed read is `ok: false` and its
value is null, so a stale sample is not shown as a live one.

The HTTP handlers only read an in-memory snapshot taken by the render loop, so
opening the page never triggers extra I2C/SPI traffic. The recent-water figure
comes from a rolling history of cumulative volume kept by the server, so the
flow sensor itself stays a simple pulse counter.

Disable it with `WEB_ENABLE=False`. The server binds to all interfaces by
default and has no authentication — keep it on a trusted home network, or set
`WEB_HOST=127.0.0.1` and reach it through a reverse proxy or SSH tunnel.
Either way, a Visualizer account is saved only over HTTPS or from the Pi
itself. Through a proxy, save it only over HTTPS. A plain-HTTP proxy must
set `X-Forwarded-Proto` so the Pi refuses the save, but that does not
protect a password already sent: it has crossed the network in clear (see
[Share to Visualizer](#share-to-visualizer)).

## Troubleshooting

- **"Sensor missing" on the dashboard**: BaristaOS could not start that
  sensor. `journalctl -u baristaos | grep "sensor disabled"` says why. For the
  DHT22, look for `DHT22 disabled`, or set `DHT_ENABLE=False` if none is fitted
- **"No signal" or "no data"**: The sensor started but its reading fails.
  Check its power, ground and signal wires
- **No devices**: `sudo raspi-config` → Enable I2C/SPI, then `sudo i2cdetect -y 1`
- **Wrong readings**: Verify 3.3V sensors and wiring. A pressure zero is
  learned from a median only while the boiler is off, or the head stays
  under 0.5 bar with no flow, and that offset is kept across restarts.
  A reading under 0.2 V is a disconnected sensor, not a new zero
- **Display issues**: Check I2C address with `sudo i2cdetect -y 1` (usually 0x3C)
- **HA errors**: Verify URL includes `http://`, check token validity
- **No MQTT entities**: `journalctl -u baristaos | grep MQTT` says whether
  the broker is down, refused the login, or `paho-mqtt` is missing
- **Dashboard unreachable**: Check the Pi's IP (`hostname -I`), confirm
  port 8080 is not firewalled, and that `WEB_ENABLE` is not `False`
- **State stuck on `heating` or `overpressure`**: The boiler is outside
  the default 0.8-1.6 bar band. If that is normal for your machine, set
  `THRESHOLD_READY_MIN_BAR` and `THRESHOLD_READY_MAX_BAR` (see
  [Machine state thresholds](#machine-state-thresholds))
- **Tank count looks wrong**: It counts measured water only. Delete
  `WATER_TANK_STATE` to start over, and press _I refilled the tank_ at every refill
- **Shot history looks wrong**: A saved shot flowed for at least 2 s, reached
  5 ml, and peaked at 2 bar. With `STORAGE_BACKEND=json`, delete
  `SHOT_HISTORY_STATE` and its `.bak` to start the log over, and move any
  `.corrupt-*` copies of either out of the folder too, or reference shots
  are kept until a restart after the new log is saved
- **Permissions**: `sudo usermod -a -G spi,i2c,gpio pi && sudo reboot`

## Project Structure

```text
baristaos/
├── analog_sensor/
│   ├── analog_sensor.py           # Base classes (ADCInterface, AnalogSensor)
│   ├── mcp3008_analog_sensor.py   # MCP3008 ADC
│   ├── ads1115_analog_sensor.py   # ADS1115 ADC
│   ├── pressure_analog_sensor.py  # Pressure sensor
│   ├── water_flow_sensor.py       # Water flow meter (pulse) sensor
│   └── dht22_sensor.py            # DHT22 temp/humidity sensor
├── machine_state.py               # Machine state classifier + shot timer
├── machine_thresholds.py          # Classifier thresholds from the environment
├── heat_soak.py                   # Heat-soak timer target and status block
├── shot_targets.py                # Shot time window and volume target
├── maintenance.py                 # Shots and water since backflush and descale
├── shot_history.py                # Shot log and curves (JSON backend)
├── sqlite_store.py                # Shots, references and bags in SQLite
├── json_export.py                 # SQLite back to JSON, for a rollback
├── storage.py                     # Storage interface; STORAGE_BACKEND
├── shot_stats.py                  # Usage stats and the CSV export
├── channeling_guard.py            # Possible channeling, derived when served
├── reference_shots.py             # Reference shot per bean, outside the log
├── bean_bags.py                   # Bean bags: amount left, roast age
├── scale.py                       # Bluetooth scale: settings, connection
├── scale_protocols.py             # What each scale sends and expects
├── water_tank.py                  # Tank counter (persisted across reboots)
├── alerts.py                      # Machine ready and tank low alerts
├── mqtt.py                        # Optional MQTT publisher and its settings
├── web/
│   ├── status_server.py           # Flask status API + dashboard server
│   └── static/index.html          # Mobile dashboard page
├── test/                          # Unit tests
├── app.py                     # Main class
└── utils.py                       # Helpers
```

## Contributing

Pull requests welcome! Run tests with `pytest baristaos/test/`

## License

BSD 3-Clause License

## References

- [DFRobot Pressure Sensor](https://wiki.dfrobot.com/Gravity__Water_Pressure_Sensor_SKU__SEN0257)
- [Coffee4Randy's Project](https://sites.google.com/view/coffee4randy/home)
- [Raspberry Pi Pinout](https://pinout.xyz)

---

Made with ☕ by coffee enthusiasts

[ha-auth]: https://developers.home-assistant.io/docs/auth_api/#long-lived-access-token
