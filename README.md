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

## Related files

The other scripts in this directory are for older X8 boards and use a W83795
fan controller at I2C address `0x2F`:

- `smx8fancontrol.py`
- `w83795-manual.py`
- `setFanSpeed.sh`

They do not apply to the X9DRT-F, which uses the BMC/NCT7904D path described
above.

## Disclaimer

This software writes directly to fan controller registers and bypasses the
BMC's automatic thermal management. Use it at your own risk. Test the
temperatures and fan behaviour on your own system before relying on it.
