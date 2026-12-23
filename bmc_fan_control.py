#!/usr/bin/python3
"""Controls the two fan zones of a Supermicro server through its BMC.

One zone holds the mean temperature of the hard disks at a target. The other
zone follows the temperature of the CPU.

Any failure ends the program, and it sets both zones to a safe speed on the way
out. The service manager then starts it again.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from statistics import mean

DISK_INTERVAL = 120
CPU_INTERVAL = 5
COMMAND_TIMEOUT = 20

# The BMC changes the fan speeds by itself in every mode but this one.
FULL_MODE = 1

# The exit status that smartctl is told to use for a disk in standby. Its
# default, 2, also means that the disk could not be opened.
STANDBY = 3


@dataclass(frozen=True)
class Config:
    ipmitool: list[str]
    disk_zone: int
    disk_target: float
    disk_kp: float
    disk_kd: float
    cpu_zone: int
    cpu_base: float
    cpu_slope: float
    min_duty: int
    safe_duty: int
    cpu_sensors: tuple[str, ...] = ("CPU Temp",)
    metrics_file: str = ""

    def __post_init__(self):
        if self.disk_zone == self.cpu_zone:
            raise ValueError("disk_zone and cpu_zone are the same")
        if not 0 < self.min_duty <= self.safe_duty <= 100:
            raise ValueError("needs 0 < min_duty <= safe_duty <= 100")

    def limit(self, duty):
        return round(min(max(duty, self.min_duty), 100))

    def cpu_duty(self, temperature):
        return self.limit(self.min_duty + self.cpu_slope * (temperature - self.cpu_base))


class DiskControl:
    """A PD loop that adds its result to the duty, so the duty stays put while
    the disks are at the target."""

    def __init__(self, config, duty):
        self.config = config
        self.duty = duty
        self.error = None

    def update(self, temperatures):
        if not temperatures:
            self.duty, self.error = self.config.min_duty, None
            return
        error = mean(temperatures) - self.config.disk_target
        change = 0 if self.error is None else error - self.error
        self.error = error
        # Rounding gives a dead band, so that the fans do not follow every
        # small change.
        step = round(self.config.disk_kp * error
                     + self.config.disk_kd * change / (DISK_INTERVAL / 60))
        if error < -1 and step < 0:
            # The disks are cool enough to skip the slow way down.
            self.duty = self.config.min_duty
        else:
            self.duty = self.config.limit(self.duty + step)


class Bmc:
    def __init__(self, config, dry_run):
        self.command = ["ipmitool", *config.ipmitool]
        self.cpu_sensors = config.cpu_sensors
        self.dry_run = dry_run

    def read(self, *arguments):
        return subprocess.run([*self.command, *arguments], stdout=subprocess.PIPE,
                              text=True, check=True, timeout=COMMAND_TIMEOUT).stdout

    def write(self, *arguments):
        if not self.dry_run:
            self.read(*arguments)

    def cpu_temperature(self):
        """The warmest of the CPU sensors."""
        lines = self.read("-c", "sensor", "reading", *self.cpu_sensors).splitlines()
        # The BMC leaves out a sensor that has no reading.
        if len(lines) != len(self.cpu_sensors):
            raise RuntimeError("the BMC has no reading for the CPU temperature")
        return max(float(line.split(",")[1]) for line in lines)

    def fan_speeds(self):
        """RPM by fan name, without the headers that have no fan."""
        rows = [line.split(",") for line in self.read("-c", "sdr", "type", "Fan").splitlines()]
        return {name: int(rpm) for name, rpm, unit, *_ in rows if unit == "RPM"}

    def duty(self, zone):
        return int(self.read("raw", "0x30", "0x70", "0x66", "0", str(zone)), 16)

    def set_duty(self, zone, duty):
        self.write("raw", "0x30", "0x70", "0x66", "1", str(zone), str(duty))

    def take_control(self):
        # Setting the mode runs the fans at full speed for a moment, so only do
        # it when the mode is another one.
        if int(self.read("raw", "0x30", "0x45", "0"), 16) != FULL_MODE:
            print("taking over the fans from the BMC")
            self.write("raw", "0x30", "0x45", "1", str(FULL_MODE))


def disk_temperature(name):
    """Degrees Celsius, or None for a disk in standby."""
    result = subprocess.run(["smartctl", "-j", "-A", "-n", f"standby,{STANDBY}", f"/dev/{name}"],
                            stdout=subprocess.PIPE, timeout=COMMAND_TIMEOUT)
    if result.returncode == STANDBY:
        return None
    try:
        return json.loads(result.stdout)["temperature"]["current"]
    except (KeyError, ValueError):
        raise RuntimeError(f"smartctl gives no temperature for {name}") from None


def disk_temperatures():
    """Temperature by name of every hard disk that is not in standby. One bad
    disk is left out, because the others still need cooling."""
    disks = [path.parts[3] for path in sorted(Path("/sys/block").glob("sd*/queue/rotational"))
             if path.read_text().strip() == "1"]
    if not disks:
        raise RuntimeError("found no hard disks")
    readings = {}
    for name in disks:
        try:
            readings[name] = disk_temperature(name)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            print(error)
    if not readings:
        raise RuntimeError("no hard disk can be read")
    return {name: reading for name, reading in readings.items() if reading is not None}


def write_metrics(path, disks, cpu, duties, fans):
    lines = [f'bmc_fan_disk_temperature_celsius{{disk="{name}"}} {value}' for name, value in disks.items()]
    lines += [f"bmc_fan_cpu_temperature_celsius {cpu:g}"]
    lines += [f'bmc_fan_duty_percent{{zone="{zone}"}} {duty}' for zone, duty in duties.items()]
    lines += [f'bmc_fan_speed_rpm{{fan="{name}"}} {rpm}' for name, rpm in fans.items()]
    temporary = f"{path}.tmp"
    Path(temporary).write_text("\n".join(lines) + "\n")
    os.replace(temporary, path)


def control(config, bmc):
    disk_control = DiskControl(config, bmc.duty(config.disk_zone))
    while True:
        disks = disk_temperatures()
        disk_control.update(disks.values())

        # Repeating the mode and both duties in every round restores them after
        # a reset of the BMC.
        bmc.take_control()
        bmc.set_duty(config.disk_zone, disk_control.duty)
        cpu_duty = None
        for _ in range(DISK_INTERVAL // CPU_INTERVAL):
            cpu = bmc.cpu_temperature()
            if config.cpu_duty(cpu) != cpu_duty:
                cpu_duty = config.cpu_duty(cpu)
                bmc.set_duty(config.cpu_zone, cpu_duty)
            time.sleep(CPU_INTERVAL)

        # The BMC runs all fans at full speed when one of them seems to stall.
        duties = {config.disk_zone: disk_control.duty, config.cpu_zone: cpu_duty}
        actual = {zone: bmc.duty(zone) for zone in duties}
        for zone, duty in duties.items():
            if actual[zone] != duty:
                print(f"zone {zone} runs at {actual[zone]}% instead of {duty}%")

        fans = bmc.fan_speeds()
        print("disks", *disks.values(), f"°C, duty {disk_control.duty}%;",
              f"CPU {cpu:g} °C, duty {cpu_duty}%;",
              *(f"{name} {rpm}" for name, rpm in fans.items()), "RPM")
        if config.metrics_file and not bmc.dry_run:
            write_metrics(config.metrics_file, disks, cpu, actual, fans)


def main():
    parser = argparse.ArgumentParser(description="Controls the fans of a Supermicro server.")
    parser.add_argument("config", type=Path, help="configuration file")
    parser.add_argument("--dry-run", action="store_true", help="only print what it would do")
    options = parser.parse_args()

    # The journal gets each line at once.
    sys.stdout.reconfigure(line_buffering=True)
    # Turns a stop of the service into an exception, so that "finally" runs.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())

    try:
        config = Config(**tomllib.loads(options.config.read_text()))
        bmc = Bmc(config, options.dry_run)
        try:
            control(config, bmc)
        finally:
            for zone in (config.disk_zone, config.cpu_zone):
                bmc.set_duty(zone, config.safe_duty)
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
