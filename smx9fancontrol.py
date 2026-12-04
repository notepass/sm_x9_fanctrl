#!/usr/bin/env python3
"""
smx9fancontrol.py - manual fan control for Supermicro X9DRT-F (NCT7904D)

Tested on:
  Supermicro X9DRT-F/IBQF/IBFF
  BMC firmware 3.54 (SMT_X9_354)

How it works:
  The X9 BMC normally controls the fans through a Nuvoton NCT7904D.
  The NCT7904D is at 8-bit I2C address 0x5C (7-bit 0x2E).

  To take manual control:
    1. Put the BMC fan profile in "Full" mode (0x30 0x45 0x01 0x01).
    2. Write the desired duty to the NCT7904D zone 0 register:
         0x30 0x91 0x5C 0x03 0x10 <duty 0x01-0xFF>
    3. To restore automatic control, select the quiet profile:
         0x30 0x45 0x01 0x03

  Zone 0 (0x10) controls FAN1/FAN3/FAN4 on this board.

Safety:
  While in manual mode the BMC's automatic thermal fan curve is bypassed.
  Use --auto to restore it. The minimum accepted value is 1%.

Usage:
  sudo ./smx9fancontrol.py --status
  sudo ./smx9fancontrol.py --set 30
  sudo ./smx9fancontrol.py --auto
  sudo ./smx9fancontrol.py --monitor

Monitor mode uses the highest of CPU1, CPU2, PCH, System and Peripheral
temperature.  The curve is:
  <=60 C : minimum duty (1/255)
  70 C   : 40% duty
  80 C   : 100% duty
Between those points it uses a smoothstep curve.  A small hysteresis band
(59/61 C) and an EMA filter keep it from oscillating around the 60 C mark.

Monitor mode also has an optional fan-speed ceiling.  Set
MONITOR_MAX_SPEED_PERCENT in the script, or use --max-speed PERCENT on the
command line.  The default is 100% (no limit).  The 80 C emergency ramp
ignores the ceiling for safety.
"""

import argparse
import ctypes
import errno
import os
import select
import signal
import sys
import time

IPMI_DEVICE = "/dev/ipmi0"

# NCT7904D on the X9DRT-F (8-bit I2C write address).
NCT7904D_ADDR = 0x5C
NCT7904D_CMD = 0x03
ZONE0 = 0x10

# BMC fan profiles.
MODE_STANDARD = 0
MODE_FULL = 1
MODE_OPTIMAL = 2
MODE_QUIET = 3
MODE_HEAVY_IO = 4

MODE_NAMES = {
    MODE_STANDARD: "Standard (auto)",
    MODE_FULL: "Full",
    MODE_OPTIMAL: "Optimal (not accepted by this BMC)",
    MODE_QUIET: "Quiet auto (Optimal)",
    MODE_HEAVY_IO: "Heavy IO (auto)",
}

# BMC sensor numbers from the X9DRT-F SDR.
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

# Monitor mode curve.  Duty values are the raw NCT7904D values (0x01-0xFF).
MONITOR_INTERVAL = 2.0
MONITOR_MIN_DUTY = 1
MONITOR_DUTY_AT_70 = 102          # ~40% of 255
MONITOR_TEMP_FLOOR = 60.0
MONITOR_TEMP_70 = 70.0
MONITOR_TEMP_MAX = 80.0
MONITOR_ENGAGE_TEMP = 61.0        # hysteresis: start ramping above this
MONITOR_DISENGAGE_TEMP = 59.0     # hysteresis: drop back to floor below this
MONITOR_EMERGENCY_TEMP = 80.0     # bypass smoothing and go to 100%
MONITOR_TEMP_ALPHA = 0.3          # EMA smoothing factor
MONITOR_DUTY_DEADBAND = 2         # ignore tiny duty changes
MONITOR_MAX_SPEED_PERCENT = 100.0 # optional ceiling for --monitor

CC_NAMES = {
    0x00: "success",
    0x82: "I2C transaction failed (fan controller did not acknowledge)",
    0xC1: "invalid command",
    0xC7: "invalid request length",
    0xCC: "invalid data field",
}


class IPMIError(Exception):
    """Raised when the BMC returns an error or does not answer."""


class _IPMISystemInterfaceAddr(ctypes.Structure):
    _fields_ = [
        ("addr_type", ctypes.c_int),
        ("channel", ctypes.c_short),
        ("lun", ctypes.c_ubyte),
    ]


class _IPMIMsg(ctypes.Structure):
    _fields_ = [
        ("netfn", ctypes.c_ubyte),
        ("cmd", ctypes.c_ubyte),
        ("data_len", ctypes.c_ushort),
        ("data", ctypes.c_void_p),
    ]


class _IPMIReq(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_void_p),
        ("addr_len", ctypes.c_uint),
        ("msgid", ctypes.c_long),
        ("msg", _IPMIMsg),
    ]


class _IPMIRecv(ctypes.Structure):
    _fields_ = [
        ("recv_type", ctypes.c_int),
        ("addr", ctypes.c_void_p),
        ("addr_len", ctypes.c_uint),
        ("msgid", ctypes.c_long),
        ("msg", _IPMIMsg),
    ]


def _ioc(direction, type_, number, size):
    return (direction << 30) | (size << 16) | (ord(type_) << 8) | number


_IPMICTL_SEND_COMMAND = _ioc(
    2, "i", 13, ctypes.sizeof(_IPMIReq)
)
_IPMICTL_RECEIVE_MSG_TRUNC = _ioc(
    3, "i", 11, ctypes.sizeof(_IPMIRecv)
)

_libc = ctypes.CDLL(None, use_errno=True)
_libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
_libc.ioctl.restype = ctypes.c_int


class IPMI:
    """Small raw-IPMI client using the Linux IPMI device interface."""

    def __init__(self, device=IPMI_DEVICE):
        self.fd = os.open(device, os.O_RDWR | os.O_NONBLOCK)

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _ioctl(self, request, arg):
        if _libc.ioctl(self.fd, request, arg) < 0:
            err = ctypes.get_errno()
            if err == errno.EAGAIN:
                raise BlockingIOError(err, os.strerror(err))
            raise IPMIError("ioctl failed: %s" % os.strerror(err))

    def raw(self, netfn, cmd, data=b"", timeout=5.0):
        data = bytes(data)
        data_buf = ctypes.create_string_buffer(data)
        addr = _IPMISystemInterfaceAddr(0x0C, 0x0F, 0)
        msg = _IPMIMsg(netfn, cmd, len(data), ctypes.addressof(data_buf))
        request = _IPMIReq(
            ctypes.addressof(addr),
            ctypes.sizeof(addr),
            0,
            msg,
        )

        self._ioctl(_IPMICTL_SEND_COMMAND, ctypes.addressof(request))

        response_buf = ctypes.create_string_buffer(512)
        addr_buf = ctypes.create_string_buffer(64)
        recv_msg = _IPMIMsg(
            0, 0, len(response_buf), ctypes.addressof(response_buf)
        )
        response = _IPMIRecv(
            0,
            ctypes.addressof(addr_buf),
            ctypes.sizeof(addr_buf),
            0,
            recv_msg,
        )

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise IPMIError("timeout waiting for BMC response")
            readable, _, _ = select.select([self.fd], [], [], remaining)
            if not readable:
                raise IPMIError("timeout waiting for BMC response")
            try:
                self._ioctl(
                    _IPMICTL_RECEIVE_MSG_TRUNC, ctypes.addressof(response)
                )
                break
            except BlockingIOError:
                continue

        return bytes(response_buf.raw[: response.msg.data_len])

    def command(self, netfn, cmd, data=b"", timeout=5.0):
        """Return (completion_code, payload)."""
        response = self.raw(netfn, cmd, data, timeout)
        if not response:
            raise IPMIError("empty response from BMC")
        return response[0], response[1:]


def _check(cc, action):
    if cc != 0:
        name = CC_NAMES.get(cc, "unknown error")
        raise IPMIError("%s: BMC returned 0x%02x (%s)" % (action, cc, name))


def _mode_name(mode):
    return MODE_NAMES.get(mode, "Unknown")


def get_fan_mode(ipmi):
    cc, payload = ipmi.command(0x30, 0x45, b"\x00")
    _check(cc, "get fan mode")
    if not payload:
        raise IPMIError("get fan mode: empty response")
    return payload[0]


def set_fan_mode(ipmi, mode):
    cc, _ = ipmi.command(0x30, 0x45, bytes([0x01, mode]))
    _check(cc, "set fan mode 0x%02x" % mode)


def get_fan_duty(ipmi, zone=ZONE0):
    """Read the current NCT7904D zone duty, or None if unavailable."""
    cc, payload = ipmi.command(
        0x30, 0x90, bytes([NCT7904D_ADDR, NCT7904D_CMD, zone, 0x01])
    )
    if cc != 0 or not payload:
        return None
    return payload[0]


def set_fan_duty(ipmi, duty, zone=ZONE0):
    duty = max(1, min(255, int(duty)))
    cc, _ = ipmi.command(
        0x30,
        0x91,
        bytes([NCT7904D_ADDR, NCT7904D_CMD, zone, duty]),
    )
    _check(cc, "set fan duty zone 0x%02x to 0x%02x" % (zone, duty))


def read_sensor(ipmi, number):
    cc, payload = ipmi.command(0x04, 0x2D, bytes([number]))
    if cc != 0 or not payload:
        return None
    return payload[0]


def read_temperatures(ipmi):
    values = {}
    for number, label in TEMP_SENSORS:
        value = read_sensor(ipmi, number)
        if value is not None:
            values[label] = value
    return values


def read_fans(ipmi):
    return [read_sensor(ipmi, number) for number, _ in FAN_SENSORS]


def _clamp_duty(value):
    return max(1, min(255, int(round(value))))


def _percent_to_duty(percent):
    return max(1, min(255, int(round(percent * 255.0 / 100.0))))


def _smoothstep(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def monitor_curve(temp):
    """Return the target raw duty for a control temperature.

    The curve is flat at the minimum below 60 C, smoothly rises to 40% at
    70 C, and smoothly rises to 100% at 80 C.
    """
    if temp <= MONITOR_TEMP_FLOOR:
        return MONITOR_MIN_DUTY

    if temp <= MONITOR_TEMP_70:
        s = (temp - MONITOR_TEMP_FLOOR) / (
            MONITOR_TEMP_70 - MONITOR_TEMP_FLOOR
        )
        return _clamp_duty(
            MONITOR_MIN_DUTY
            + (MONITOR_DUTY_AT_70 - MONITOR_MIN_DUTY) * _smoothstep(s)
        )

    if temp <= MONITOR_TEMP_MAX:
        s = (temp - MONITOR_TEMP_70) / (
            MONITOR_TEMP_MAX - MONITOR_TEMP_70
        )
        return _clamp_duty(
            MONITOR_DUTY_AT_70
            + (255 - MONITOR_DUTY_AT_70) * _smoothstep(s)
        )

    return 255


def do_monitor(ipmi, interval, max_speed_percent):
    if max_speed_percent < 1.0 or max_speed_percent > 100.0:
        print(
            "Warning: --max-speed %.1f%% is outside 1-100%%; clamping."
            % max_speed_percent,
            file=sys.stderr,
        )
        max_speed_percent = max(1.0, min(100.0, max_speed_percent))

    max_duty = _percent_to_duty(max_speed_percent)
    running = True

    def stop(signum, frame):
        nonlocal running
        running = False

    old_int = signal.signal(signal.SIGINT, stop)
    old_term = signal.signal(signal.SIGTERM, stop)

    try:
        try:
            mode = get_fan_mode(ipmi)
        except IPMIError:
            mode = None

        if mode != MODE_FULL:
            print("Switching BMC to Full mode for manual control...")
            set_fan_mode(ipmi, MODE_FULL)
        else:
            print("BMC is already in Full mode.")

        current_duty = get_fan_duty(ipmi)

        temps = read_temperatures(ipmi)
        if not temps:
            raise IPMIError("could not read any temperature sensors")

        max_temp = max(temps.values())
        smoothed = float(max_temp)
        active = max_temp >= MONITOR_ENGAGE_TEMP

        emergency = max_temp >= MONITOR_EMERGENCY_TEMP
        if emergency:
            target = 255
        elif active:
            target = monitor_curve(smoothed)
        else:
            target = MONITOR_MIN_DUTY

        if not emergency:
            target = min(target, max_duty)

        if (
            current_duty is None
            or abs(target - current_duty) >= MONITOR_DUTY_DEADBAND
        ):
            set_fan_duty(ipmi, target)
            current_duty = target

        print(
            "Monitoring every %.1fs. Control temp = max(CPU1, CPU2, "
            "PCH, System, Peripheral)." % interval
        )
        print(
            "Curve: <=60C -> %d, 70C -> 40%%, 80C -> 100%%; "
            "hysteresis 59/61C." % MONITOR_MIN_DUTY
        )
        if max_duty < 255:
            print(
                "Ceiling: %.1f%% (max duty %d/255)."
                % (max_speed_percent, max_duty)
            )
        else:
            print("Ceiling: 100%% (no limit).")
        print("Press Ctrl-C to stop and restore automatic control.")
        print()

        errors = 0
        while running:
            deadline = time.monotonic() + interval
            while running and time.monotonic() < deadline:
                time.sleep(min(0.2, deadline - time.monotonic()))
            if not running:
                break

            temps = read_temperatures(ipmi)
            if not temps:
                errors += 1
                print("Warning: no temperature readings (%d/3)" % errors)
                if errors >= 3:
                    raise IPMIError("lost all temperature sensors")
                continue
            errors = 0

            max_temp = max(temps.values())

            emergency = max_temp >= MONITOR_EMERGENCY_TEMP
            if emergency:
                smoothed = float(max_temp)
                active = True
                target = 255
            else:
                smoothed = (
                    MONITOR_TEMP_ALPHA * max_temp
                    + (1.0 - MONITOR_TEMP_ALPHA) * smoothed
                )

                # Hysteresis around the 60 C floor.
                if not active and smoothed >= MONITOR_ENGAGE_TEMP:
                    active = True
                elif active and smoothed <= MONITOR_DISENGAGE_TEMP:
                    active = False

                if active:
                    target = monitor_curve(smoothed)
                else:
                    target = MONITOR_MIN_DUTY

                target = min(target, max_duty)

            changed = False
            if (
                current_duty is None
                or abs(target - current_duty) >= MONITOR_DUTY_DEADBAND
            ):
                set_fan_duty(ipmi, target)
                current_duty = target
                changed = True

            fans = read_fans(ipmi)
            fan_text = "/".join(
                "n/a" if value is None else str(value) for value in fans
            )

            print(
                "%s  max=%dC  smooth=%.1fC  active=%s  "
                "duty=%d/255 (%.1f%%)  fans=%s%s"
                % (
                    time.strftime("%H:%M:%S"),
                    max_temp,
                    smoothed,
                    "yes" if active else "no",
                    target,
                    target * 100.0 / 255.0,
                    fan_text,
                    "  [updated]" if changed else "",
                )
            )
            sys.stdout.flush()

    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)
        try:
            set_fan_mode(ipmi, MODE_QUIET)
            print("\nRestored automatic fan control (quiet profile 3).")
        except Exception as exc:
            print(
                "\nWarning: could not restore automatic fan control: %s" % exc,
                file=sys.stderr,
            )


def do_set(ipmi, percent):
    if percent < 0 or percent > 100:
        print(
            "Warning: %.1f%% is outside 0-100%%; clamping." % percent,
            file=sys.stderr,
        )
        percent = max(0.0, min(100.0, percent))

    if percent < 1.0:
        print(
            "Note: using the minimum safe setting of 1%.",
            file=sys.stderr,
        )
        percent = 1.0

    duty = _percent_to_duty(percent)

    # Switching from an automatic profile to Full makes the BMC briefly run
    # the fans at full speed.  If we are already in Full mode, skip the
    # profile change and just update the duty.
    try:
        current_mode = get_fan_mode(ipmi)
    except IPMIError:
        current_mode = None

    if current_mode == MODE_FULL:
        try:
            current_duty = get_fan_duty(ipmi)
        except IPMIError:
            current_duty = None

        if current_duty == duty:
            print(
                "BMC is already in Full mode at the requested duty "
                "(0x%02x, %.1f%%)." % (duty, percent)
            )
            print("Nothing to change.")
            return

        print("BMC is already in Full mode; skipping profile change.")
    else:
        set_fan_mode(ipmi, MODE_FULL)

    try:
        set_fan_duty(ipmi, duty)
    except Exception:
        # If we changed the profile, put it back.  If it was already Full,
        # leave the previous manual setting alone.
        if current_mode != MODE_FULL:
            try:
                set_fan_mode(ipmi, MODE_QUIET)
            except Exception:
                pass
        raise

    try:
        actual_mode = get_fan_mode(ipmi)
    except IPMIError:
        actual_mode = MODE_FULL

    print("Fan mode: %s (0x%02x)" % (_mode_name(actual_mode), actual_mode))
    print("Zone 0 duty: %.1f%% (0x%02x)" % (percent, duty))
    print("BMC automatic fan control is now bypassed.")
    print("Use --auto to restore the quiet automatic profile.")


def do_auto(ipmi):
    set_fan_mode(ipmi, MODE_QUIET)
    try:
        actual_mode = get_fan_mode(ipmi)
    except IPMIError:
        actual_mode = MODE_QUIET
    print("Fan mode: %s (0x%02x)" % (_mode_name(actual_mode), actual_mode))
    print("BMC automatic fan control restored.")


def do_status(ipmi):
    mode = get_fan_mode(ipmi)
    duty = get_fan_duty(ipmi)

    print("Fan mode: %s (0x%02x)" % (_mode_name(mode), mode))
    if duty is None:
        print("Zone 0 duty: unavailable")
    else:
        print(
            "Zone 0 duty: %d/255 (%.1f%%)"
            % (duty, duty * 100.0 / 255.0)
        )

    print()
    print("Fans (raw BMC readings):")
    for number, label in FAN_SENSORS:
        value = read_sensor(ipmi, number)
        print("  %-5s %s" % (label, "n/a" if value is None else value))

    print()
    print("Temperatures:")
    for number, label in TEMP_SENSORS:
        value = read_sensor(ipmi, number)
        print(
            "  %-18s %s"
            % (label, "n/a" if value is None else "%d C" % value)
        )

    if mode == MODE_FULL:
        print()
        print("Note: BMC is in Full mode; manual duty may be active.")
        print("      Use --auto to restore automatic fan control.")


def main():
    parser = argparse.ArgumentParser(
        description="Manual fan control for Supermicro X9DRT-F (NCT7904D).",
        epilog=(
            "Tested on X9DRT-F/IBQF/IBFF with BMC firmware 3.54. "
            "Run with sudo."
        ),
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--set",
        type=float,
        metavar="PERCENT",
        help=(
            "set manual fan speed (1-100%%); puts the BMC in Full mode "
            "and writes the NCT7904D duty"
        ),
    )
    group.add_argument(
        "--auto",
        action="store_true",
        help="restore automatic fan control (quiet profile 3)",
    )
    group.add_argument(
        "--status",
        action="store_true",
        help="show fan mode, duty, fan readings, and temperatures",
    )
    group.add_argument(
        "--monitor",
        action="store_true",
        help=(
            "continuously control fan speed from the highest temperature "
            "(<=60C floor, 70C = 40%%, 80C = 100%%)"
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=MONITOR_INTERVAL,
        metavar="SECONDS",
        help="monitor update interval (default: %(default)s)",
    )
    parser.add_argument(
        "--max-speed",
        "--ceil",
        type=float,
        default=MONITOR_MAX_SPEED_PERCENT,
        metavar="PERCENT",
        help=(
            "maximum fan speed for --monitor (1-100%%, default: %(default)s); "
            "the 80C emergency ramp is not capped"
        ),
    )
    args = parser.parse_args()

    if args.interval <= 0:
        parser.error("--interval must be greater than 0")

    if (
        args.set is None
        and not args.auto
        and not args.status
        and not args.monitor
    ):
        args.status = True

    try:
        ipmi = IPMI()
    except PermissionError:
        print(
            "Permission denied opening /dev/ipmi0. Run with sudo.",
            file=sys.stderr,
        )
        return 1
    except FileNotFoundError:
        print(
            "Cannot open /dev/ipmi0. Is the IPMI kernel driver loaded?",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print("Cannot open /dev/ipmi0: %s" % exc, file=sys.stderr)
        return 1

    try:
        if args.set is not None:
            do_set(ipmi, args.set)
        elif args.auto:
            do_auto(ipmi)
        elif args.monitor:
            do_monitor(ipmi, args.interval, args.max_speed)
        else:
            do_status(ipmi)
    except IPMIError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 1
    finally:
        ipmi.close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
