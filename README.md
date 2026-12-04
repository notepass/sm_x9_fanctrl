# Supermicro X9DRT-F fan control

`smx9fancontrol.py` provides manual and temperature-controlled fan speed
control on a Supermicro **X9DRT-F/IBQF/IBFF** using the BMC's IPMI interface.

It was developed and tested against:

- Supermicro X9DRT-F/IBQF/IBFF
- BMC firmware **3.54** (`SMT_X9_354`)
- Linux with `/dev/ipmi0`
- Python 3 (no extra Python modules required)

The script does **not** need `ipmitool`; it speaks raw IPMI directly to
`/dev/ipmi0`.

> **Note:** This is specific to the X9DRT-F and its NCT7904D fan controller.
> Other X9 boards may use a different BMC, fan controller, or I2C address.

## Contents

- [AI notice](#ai-notice)
- [Usage](#usage)
  - [`--status`](#--status)
  - [`--set PERCENT`](#--set-percent)
  - [`--auto`](#--auto)
  - [`--monitor`](#--monitor)
    - [Monitor curve](#monitor-curve)
    - [Fan-speed ceiling](#fan-speed-ceiling)
    - [Monitor interval](#monitor-interval)
- [systemd service (monitor mode)](#systemd-service-monitor-mode)
  - [Install](#install)
  - [Change monitor options](#change-monitor-options)
  - [Stop and disable](#stop-and-disable)
  - [Service behaviour notes](#service-behaviour-notes)
- [How it works](#how-it-works)
  - [IPMI commands used](#ipmi-commands-used)
  - [Fan profiles on this BMC](#fan-profiles-on-this-bmc)
  - [Fan zones](#fan-zones)
  - [Why the common X9 command fails](#why-the-common-x9-command-fails)
  - [Why Full mode is required](#why-full-mode-is-required)
- [Porting to another X9 board](#porting-to-another-x9-board)
  - [Quick decision tree](#quick-decision-tree)
  - [1. Identify the fan controller](#1-identify-the-fan-controller)
  - [2. Convert between 7-bit and 8-bit addresses](#2-convert-between-7-bit-and-8-bit-addresses)
  - [3. Find the I2C address](#3-find-the-i2c-address)
    - [A. Use an existing command for the same board](#a-use-an-existing-command-for-the-same-board)
    - [B. Read the board manual or chip datasheet](#b-read-the-board-manual-or-chip-datasheet)
    - [C. Extract the BMC firmware](#c-extract-the-bmc-firmware)
    - [D. Probe with the read command](#d-probe-with-the-read-command)
  - [4. Confirm the register and zone](#4-confirm-the-register-and-zone)
  - [5. Test a write safely](#5-test-a-write-safely)
  - [6. If manual duty is not supported](#6-if-manual-duty-is-not-supported)
  - [7. Adapt `smx9fancontrol.py`](#7-adapt-smx9fancontrolpy)
  - [8. A note on expectations](#8-a-note-on-expectations)
- [Requirements](#requirements)
- [Safety notes](#safety-notes)
- [Troubleshooting](#troubleshooting)
  - [`Permission denied opening /dev/ipmi0`](#permission-denied-opening-devipmi0)
  - [`Cannot open /dev/ipmi0`](#cannot-open-devipmi0)
  - [`BMC returned 0x82`](#bmc-returned-0x82)
  - [`BMC returned 0xCC`](#bmc-returned-0xcc)
  - [Status shows `Full`, but changing the duty has no effect](#status-shows-full-but-changing-the-duty-has-no-effect)
  - [Fans briefly go to full speed](#fans-briefly-go-to-full-speed)
- [Disclaimer](#disclaimer)

## AI notice
The contents of this repo are AI-generated. Overall, the code here reuses the classic known 
``0x30 0x91 0x5A 0x03 0x10 <duty>`` impi command, but with an updated I2C address to work
on this specific system.

## Usage

Run the script as root, because `/dev/ipmi0` is root-only:

```bash
sudo ./smx9fancontrol.py --status
sudo ./smx9fancontrol.py --set 30
sudo ./smx9fancontrol.py --auto
sudo ./smx9fancontrol.py --monitor
```

If no mode is given, `--status` is used.

### `--status`

Shows the current BMC fan profile, the current NCT7904D zone-0 duty, the three
fan readings, and the relevant temperatures.

```text
Fan mode: Quiet auto (Optimal) (0x03)
Zone 0 duty: 53/255 (20.8%)

Fans (raw BMC readings):
  FAN1  73
  FAN3  74
  FAN4  68

Temperatures:
  CPU1 Temp          44 C
  CPU2 Temp          39 C
  PCH Temp           46 C
  System Temp        28 C
  Peripheral Temp    46 C
```

Fan values are the BMC's raw sensor readings, not converted RPM.

### `--set PERCENT`

Sets a fixed manual fan speed from 1 to 100 %.

```bash
sudo ./smx9fancontrol.py --set 30
```

This:

1. Switches the BMC to the `Full` fan profile.
2. Writes the requested duty to NCT7904D zone 0.

The BMC's automatic fan curve is bypassed while manual mode is active. Use
`--auto` when you want automatic control back.

The script checks the current mode first:

- If the BMC is already in `Full` mode, it skips the profile change and only
  updates the duty. This avoids the brief full-speed blip on repeated `--set`
  calls.
- If the current duty already matches the requested value, it does nothing.

### `--auto`

Restores the quiet automatic profile:

```bash
sudo ./smx9fancontrol.py --auto
```

This selects mode 3, the quietest automatic profile on this firmware, and lets
the BMC take control of the fans again.

### `--monitor`

Continuously controls the fan speed from the highest of:

```text
CPU1, CPU2, PCH, System, Peripheral
```

```bash
sudo ./smx9fancontrol.py --monitor
sudo ./smx9fancontrol.py --monitor --interval 5
```

The script switches the BMC to `Full`, then updates the NCT7904D duty from a
smooth temperature curve.

Example output:

```text
15:07:53  max=53C  smooth=53.0C  active=no  duty=1/255 (0.4%)  fans=139/116/108
```

Press Ctrl-C or send SIGTERM to stop. The script restores the quiet automatic
profile on exit, including on IPMI errors.

#### Monitor curve

| Control temperature | Duty |
|---|---|
| ≤ 60 °C | 1/255 (~0.4 %, effectively off) |
| 65 °C | ~20 % |
| 68 °C | ~36 % |
| 70 °C | 40 % |
| 75 °C | ~70 % |
| 80 °C | 100 % |

Between 60–70 °C and 70–80 °C the curve uses a smoothstep interpolation, so
there are no abrupt steps.

Additional behaviour:

- **Hysteresis:** ramping starts at 61 °C and drops back to the floor at
  59 °C, which prevents on/off behaviour around 60 °C.
- **EMA smoothing:** the temperature used for the curve is smoothed with
  `alpha = 0.3`.
- **Duty deadband:** changes smaller than 2/255 are ignored.
- **Emergency:** a raw temperature of 80 °C or higher bypasses smoothing and
  the optional ceiling and forces 100 % duty.

#### Fan-speed ceiling

The monitor mode has an optional maximum fan speed:

```bash
sudo ./smx9fancontrol.py --monitor --max-speed 30
```

`--ceil` is an alias for `--max-speed`.

The ceiling applies to the normal temperature curve. For example, with
`--max-speed 30`, 70 °C would normally request 40 % but is capped at 30 %.
The default is 100 %, which means no limit.

The ceiling can also be changed directly in the script:

```python
MONITOR_MAX_SPEED_PERCENT = 100.0
```

The 80 °C emergency ramp is intentionally **not** capped.

#### Monitor interval

```bash
sudo ./smx9fancontrol.py --monitor --interval 2
```

Default: 2 seconds. Smaller values react faster but generate more IPMI traffic.

## systemd service (monitor mode)

A template unit is included as `smx9fancontrol-monitor.service`. It runs
`smx9fancontrol.py --monitor` and restores the BMC's automatic fan control
when the service stops.

### Install

1. Install the script:

   ```bash
   sudo install -m 755 smx9fancontrol.py /usr/local/sbin/smx9fancontrol.py
   ```

2. Install the unit:

   ```bash
   sudo install -m 644 smx9fancontrol-monitor.service \
       /etc/systemd/system/smx9fancontrol-monitor.service
   ```

3. Reload systemd and enable the service:

   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now smx9fancontrol-monitor.service
   ```

4. Check the status and logs:

   ```bash
   systemctl status smx9fancontrol-monitor.service
   journalctl -u smx9fancontrol-monitor.service -f
   ```

### Change monitor options

The shipped unit starts the monitor with defaults (2-second interval, no
ceiling). To change the interval or maximum fan speed, use a systemd override:

```bash
sudo systemctl edit smx9fancontrol-monitor.service
```

Add:

```ini
[Service]
ExecStart=
ExecStart=/usr/local/sbin/smx9fancontrol.py --monitor --interval 2 --max-speed 40
```

The empty `ExecStart=` line is required to clear the original value. Then
reload and restart:

```bash
sudo systemctl daemon-reload
sudo systemctl restart smx9fancontrol-monitor.service
```

You can also edit
`/etc/systemd/system/smx9fancontrol-monitor.service` directly instead of using
an override.

### Stop and disable

```bash
sudo systemctl stop smx9fancontrol-monitor.service
sudo systemctl disable smx9fancontrol-monitor.service
```

Stopping sends `SIGTERM`; the script restores the quiet automatic profile.
The unit also has a safety net:

```ini
ExecStopPost=-/usr/local/sbin/smx9fancontrol.py --auto
```

so automatic control is restored even if the monitor process is killed or
fails. The leading `-` tells systemd to ignore an error from that command.

### Service behaviour notes

- The service runs as `root` because `/dev/ipmi0` is root-only.
- `Restart=on-failure` retries the monitor after 5 seconds if it fails. This
  also covers the case where `/dev/ipmi0` is not ready yet at boot.
- `StartLimitIntervalSec=300` and `StartLimitBurst=3` stop the restart loop
  after three failures in five minutes. Check the journal if that happens.
- On an automatic restart, `ExecStopPost` briefly restores automatic control
  before the new monitor instance takes over. This is intentional: it keeps
  the last low manual duty from surviving a crash.
- The first start from an automatic profile causes the same brief full-speed
  blip as the first `--set` or `--monitor` from the command line.
- If you install the script somewhere other than `/usr/local/sbin`, update
  both `ExecStart` and `ExecStopPost` in the unit.
- Use `systemctl cat smx9fancontrol-monitor.service` to see the effective unit
  after any overrides.

## How it works

The X9 BMC normally controls the fans through a **Nuvoton NCT7904D**. On the
X9DRT-F, the NCT7904D is at:

- 8-bit I2C write address: **`0x5C`**
- 7-bit I2C address: **`0x2E`**

The BMC's own automatic fan control runs the NCT7904D. To take manual control,
the script first selects the BMC's `Full` profile, then writes the PWM duty
directly to the NCT7904D over the BMC's I2C bus.

### IPMI commands used

Get the current fan profile:

```text
0x30 0x45 0x00
```

Set a fan profile:

```text
0x30 0x45 0x01 <mode>
```

Write zone-0 duty (manual mode):

```text
0x30 0x91 0x5C 0x03 0x10 <duty 0x01-0xFF>
```

Read zone-0 duty:

```text
0x30 0x90 0x5C 0x03 0x10 0x01
```

Read an IPMI sensor:

```text
0x04 0x2D <sensor-number>
```

The response is `completion-code, reading, status, ...`.

### Fan profiles on this BMC

| Value | Name | Notes |
|---|---|---|
| `0x00` | Standard | Automatic, moderate |
| `0x01` | Full | Required for manual duty |
| `0x02` | Optimal | Rejected by this BMC |
| `0x03` | Quiet auto | Quietest auto profile on this firmware |
| `0x04` | Heavy IO | Automatic, louder |

The generic X9/X10 documentation lists `0x02` as Optimal and `0x04` as Heavy
IO. On this X9DRT-F firmware, mode `0x02` is rejected and mode `0x03` is the
quietest available auto profile.

### Fan zones

Only zone 0 is used on this board:

```text
zone 0 (0x10) -> FAN1, FAN3, FAN4
zone 1 (0x11) -> no effect on the X9DRT-F
```

The duty range is `0x01`–`0xFF`:

- `0xFF` = 100 %
- `0x40` ≈ 25 %
- `0x20` ≈ 12.5 %
- `0x01` = minimum tested value; fans still spin

`0x00` is intentionally not used. The monitor floor is `0x01` (~0.4 %), and
`--set` clamps its input to at least 1 %, which maps to `0x03`.

### Why the common X9 command fails

The widely posted X9 fan command is:

```text
0x30 0x91 0x5A 0x03 0x10 <duty>
```

That uses I2C address `0x5A`, which is correct for some X9 boards but not for
the X9DRT-F. On this board, `0x5A` does not acknowledge and the BMC returns
completion code `0x82` (I2C failure). The NCT7904D on the X9DRT-F answers at
`0x5C`, which is why the script uses `0x5C`.

The address was confirmed from the official `SMT_X9_354` BMC firmware:

- extracted the cramfs root filesystem
- inspected `libutility.so`
- found `NCT7904D_X9DRT_F_ProbeTable`, which contains the `0x5C` address

### Why Full mode is required

The BMC's automatic profiles actively rewrite the NCT7904D duty. If you write
a manual duty while the BMC is in Standard/Optimal/Heavy IO, the BMC
eventually overrides it. Selecting `Full` stops the BMC's active fan curve and
lets the manual duty persist.

The first transition from an automatic profile to `Full` causes a brief
full-speed moment. The script cannot avoid that; it can only avoid repeating
it when the BMC is already in `Full`.

## Porting to another X9 board

The values in this README are specific to the X9DRT-F. The IPMI command family
is generic, but the following are board-specific:

- which fan controller is used
- its I2C address
- the register/command bytes
- which zone controls which fans
- the BMC sensor numbers
- whether manual duty is supported at all

### Quick decision tree

1. If someone has already posted a working raw command for your exact board,
   start there.
2. If the fan controller is on the **host** SMBus, use the host I2C path
   (like the X8/W83795 scripts) instead of the BMC command.
3. If the fan controller is on the BMC's private bus, identify it from the
   board manual or the BMC firmware.
4. Use a read-only probe to confirm the I2C address.
5. Set the BMC to `Full`, test a moderate duty, and restore automatic control.

### 1. Identify the fan controller

Use whatever information you have:

- board manual, block diagram, or component photos
- `lspci`, `sensors`, or `i2cdetect` on the host
- strings/probe tables in the BMC firmware
- community posts for the same board

Common fan controllers on Supermicro boards:

| Controller | Bus | Typical 7-bit address | 8-bit address for IPMI | Notes |
|---|---|---|---|---|
| NCT7904D | I2C | `0x2E` | `0x5C` | Used on the X9DRT-F |
| W83795 | I2C | `0x2F` | `0x5E` | Used by the X8 scripts; may be on the host SMBus |
| NCT6776F | LPC | n/a | n/a | Not reached by the `0x30 0x91` I2C command |
| other | varies | varies | varies | Verify the register map before writing |

Do not assume the host `i2cdetect` result is complete. On many X9 boards the
BMC is the I2C master for the fan controller, so the device does not appear on
the host SMBus at all. That is the case on the X9DRT-F.

### 2. Convert between 7-bit and 8-bit addresses

Linux `i2c-dev` uses **7-bit** addresses. The Supermicro IPMI I2C command uses
**8-bit** addresses:

```text
8-bit address = 7-bit address << 1
```

Example: `0x2E << 1 = 0x5C`.

Do not put the 7-bit address directly into the IPMI command.

### 3. Find the I2C address

There are four practical ways, from easiest to most involved.

#### A. Use an existing command for the same board

If a forum post or script already has a working command for your exact board,
use its address as the starting point. Verify it with the read command below.

#### B. Read the board manual or chip datasheet

If the manual names the fan controller, the datasheet usually gives the
SMBus address or the address-selection scheme. Convert the 7-bit address to
8-bit for the IPMI command.

#### C. Extract the BMC firmware

This is the most reliable method when no one has posted the board. It is what
was done for the X9DRT-F.

1. Download the exact BMC firmware for the board from Supermicro's download
   center and verify the published hashes.
2. Extract the zip and identify the firmware image (`.bin`).
3. Find the cramfs root filesystem partition. The little-endian cramfs magic
   is `45 3d cd 28`. Tools such as `binwalk`, `7z`, `fsck.cramfs`, or a loop
   mount can help.
4. Extract the root filesystem. On the X9DRT-F firmware, `7z` could open the
   cramfs image directly.
5. Look for the platform library and fan-controller strings:

   ```bash
   strings -a lib/libutility.so | grep -iE 'NCT7904|NCT6776|W83795|Fan'
   readelf -sW lib/libutility.so | grep -iE 'NCT7904|ProbeTable'
   ```

6. Inspect the board-specific probe table. On the X9DRT-F, the relevant symbol
   was `NCT7904D_X9DRT_F_ProbeTable`, and the table contained the `0x5C`
   address. Use `readelf`/`nm` to find the symbol address and size, then dump
   the bytes with `od`, `xxd`, or `hexdump`.

This requires Linux and ELF familiarity, but it is deterministic. For an
uncommon board it is usually faster and safer than guessing addresses.

#### D. Probe with the read command

The I2C read command used by the X9DRT-F is:

```text
0x30 0x90 <addr8> 0x03 0x10 0x01
```

Try candidate 8-bit addresses such as `0x5A`, `0x5C`, and `0x5E`.

Interpret the completion code:

- `0x00` and a duty byte: the device answered and looks like an NCT7904D
- `0x82`: no ACK at that address (wrong address, or not an I2C device)
- `0xCC`: the command exists but the data/register is not accepted (different
  chip or register map)

Use reads first. Do **not** blindly write to unknown I2C addresses: you can
disturb unrelated devices on the BMC's bus.

### 4. Confirm the register and zone

For the NCT7904D on the X9DRT-F:

```text
command/register byte : 0x03
zone 0                : 0x10   -> FAN1/FAN3/FAN4
zone 1                : 0x11   -> no effect on this board
read duty             : 0x30 0x90 <addr8> 0x03 0x10 0x01
write duty            : 0x30 0x91 <addr8> 0x03 0x10 <duty>
```

Other fan controllers may use a different register map. Do not assume that
`0x03` and `0x10` apply to a W83795, NCT6776F, or an unknown chip.

### 5. Test a write safely

1. Select the BMC `Full` profile:

   ```text
   0x30 0x45 0x01 0x01
   ```

2. Write a moderate duty, for example `0x40` (~25 %):

   ```text
   0x30 0x91 <addr8> 0x03 0x10 0x40
   ```

3. Watch the fan readings and temperatures for several seconds.
4. If nothing changes, try zone 1 or another candidate address. A `0x82`
   response means no ACK; `0xCC` means the address/command was accepted but
   the data format is wrong.
5. Restore automatic control:

   ```text
   0x30 0x45 0x01 0x03
   ```

Never leave a low manual duty running unattended while you are still
experimenting.

### 6. If manual duty is not supported

Some X9 boards do not expose manual fan duty through IPMI. In that case:

- Try the fan-profile command alone:

  ```text
  0x30 0x45 0x00          # get current profile
  0x30 0x45 0x01 <mode>   # set profile
  ```

  The generic X9/X10 numbering is `0` Standard, `1` Full, `2` Optimal, `4`
  Heavy IO. Some firmware uses `3` for the quiet profile and rejects `2`, as
  the X9DRT-F does.

- If the board uses an NCT6776F (LPC Super I/O), the `0x30 0x91` I2C command
  will not reach it. Use the BMC's own profile controls, or investigate a
  host-side LPC driver.
- If the BMC firmware does not implement manual fan control, the practical
  options are BMC profile selection, a newer BMC firmware (if one exists), or
  hardware changes.

### 7. Adapt `smx9fancontrol.py`

For a board that uses the same NCT7904D register layout, change these values
near the top of the script:

```python
NCT7904D_ADDR = 0x5C
NCT7904D_CMD = 0x03
ZONE0 = 0x10
MODE_QUIET = 3
FAN_SENSORS = (
    (65, "FAN1"),
    (67, "FAN3"),
    (68, "FAN4"),
)
TEMP_SENSORS = (
    (1, "CPU1 Temp"),
    (2, "CPU2 Temp"),
    (10, "PCH Temp"),
    (17, "System Temp"),
    (18, "Peripheral Temp"),
)
```

Then verify in this order:

```bash
sudo ./smx9fancontrol.py --status
sudo ./smx9fancontrol.py --set 30
sudo ./smx9fancontrol.py --auto
sudo ./smx9fancontrol.py --monitor
```

The sensor numbers are board-specific. Use `ipmitool sdr`, an SDR dump, or a
small IPMI SDR reader to identify the fan and temperature sensor numbers for
your board.

### 8. A note on expectations

Finding the address is often the hardest part, but it is not the only
requirement. Manual control also needs:

- the fan controller to be reachable from the BMC over I2C
- the correct register/zone map
- a BMC `Full` mode that stops the automatic fan curve
- a BMC that actually implements the `0x30 0x91` OEM I2C command

If any of those are missing, the board may only support the profile-based fan
control.

## Requirements

- Linux with the IPMI kernel interface and `/dev/ipmi0`
- Root privileges
- Python 3

Check the device:

```bash
ls -l /dev/ipmi0
```

If it is missing, make sure the IPMI kernel modules are loaded:

```bash
sudo modprobe ipmi_devintf
```

## Safety notes

- While in manual or monitor mode, the BMC's automatic thermal fan curve is
  not controlling the fans.
- `--auto` restores the quiet automatic profile.
- Monitor mode restores automatic control on Ctrl-C, SIGTERM, and on IPMI
  errors.
- If the process is killed with SIGKILL or the machine loses power, the last
  manual duty remains in the BMC until you run `--auto` or reset the BMC.
- The monitor's 80 °C emergency path always requests 100 % duty, even when a
  fan-speed ceiling is configured.

## Troubleshooting

### `Permission denied opening /dev/ipmi0`

Run the script with `sudo`.

### `Cannot open /dev/ipmi0`

Check that the IPMI kernel interface is available:

```bash
ls -l /dev/ipmi0
sudo modprobe ipmi_devintf
```

### `BMC returned 0x82`

The I2C device did not acknowledge. This usually means the address or the
board is different from the X9DRT-F. The script expects the NCT7904D at
`0x5C`.

### `BMC returned 0xCC`

The BMC rejected the data field. Check that the fan profile is `Full` before
writing a manual duty, and that the script is running on the supported board.

### Status shows `Full`, but changing the duty has no effect

Try restoring automatic mode and then selecting manual mode again:

```bash
sudo ./smx9fancontrol.py --auto
sudo ./smx9fancontrol.py --set 30
```

### Fans briefly go to full speed

This is expected on the first transition from an automatic profile to `Full`.
Repeated `--set` calls in `Full` mode do not repeat the blip.

## Disclaimer

This software writes directly to fan controller registers and bypasses the
BMC's automatic thermal management. Use it at your own risk. Test the
temperatures and fan behaviour on your own system before relying on it.
