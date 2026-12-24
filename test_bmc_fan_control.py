import os
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import bmc_fan_control as fans

HERE = Path(__file__).parent
CONFIG = fans.Config(**tomllib.loads((HERE / "example.toml").read_text()))

# Records every call, and answers like a BMC with a CPU at the temperature in
# the file "cpu".
FAKE_IPMITOOL = """#!/bin/sh
echo "$*" >> "$FAKE/calls"
case "$*" in
"raw 0x30 0x45 0") echo " 02" ;;
"raw 0x30 0x70 0x66 0 0") echo " 27" ;;
"raw 0x30 0x70 0x66 0 1") echo " 38" ;;
*"CPU Temp") cat "$FAKE/cpu" ;;
*Fan) echo "FAN1,400,RPM,ok"; echo "FAN2,,,ns" ;;
esac
"""


class DiskControlTest(unittest.TestCase):
    def duties(self, start, *means):
        control = fans.DiskControl(CONFIG, start)
        result = []
        for value in means:
            control.update([value])
            result.append(control.duty)
        return result

    def test_holds_the_duty_at_the_target(self):
        self.assertEqual(self.duties(30, 37, 37, 37), [30, 30, 30])

    def test_speeds_up_while_too_warm(self):
        self.assertEqual(self.duties(30, 39, 39), [33, 36])

    def test_reacts_to_the_change(self):
        self.assertEqual(self.duties(30, 37, 39), [30, 63])

    def test_stays_within_the_limits(self):
        self.assertEqual(self.duties(95, 45), [100])
        self.assertEqual(self.duties(21, 36.2), [20])

    def test_drops_to_the_minimum_when_cool(self):
        self.assertEqual(self.duties(60, 35), [20])

    def test_does_not_drop_while_the_disks_warm_up_fast(self):
        self.assertEqual(self.duties(20, 33, 35)[-1], 47)

    def updated(self, start, *readings):
        control = fans.DiskControl(CONFIG, start)
        for reading in readings:
            control.update(reading)
        return control.duty

    def test_averages_small_changes(self):
        # One of six disks goes up a degree.
        still, flip = [37] * 6, [37] * 5 + [38]
        self.assertEqual(self.updated(30, still, still, flip), 31)
        self.assertEqual(self.updated(30, still, flip, flip), 32)

    def test_a_real_change_counts_at_once(self):
        still, half, most = [37] * 6, [37] * 3 + [38] * 3, [37] + [38] * 5
        self.assertEqual(self.updated(30, still, still, still, half), 32)
        self.assertEqual(self.updated(30, still, still, still, most), 44)

    def test_forgets_the_readings_from_before_standby(self):
        before, after = [39] * 6, [39] * 4 + [38] * 2
        self.assertEqual(self.updated(30, before, before, before, [], after), 22)

    def test_the_warmest_disk_has_a_limit(self):
        at_limit, above = [32, 32, 46], [32, 32, 48]
        self.assertEqual(self.updated(30, at_limit, at_limit), 30)
        self.assertEqual(self.updated(30, above, above), 36)
        self.assertEqual(self.updated(30, at_limit, above), 63)

    def test_all_disks_in_standby(self):
        control = fans.DiskControl(CONFIG, 60)
        control.update([])
        self.assertEqual(control.duty, 20)
        control.update([37])
        self.assertEqual(control.duty, 20)


class ConfigTest(unittest.TestCase):
    def test_cpu_duty(self):
        self.assertEqual([CONFIG.cpu_duty(t) for t in (20, 54, 60, 90)], [20, 20, 56, 100])

    def test_refuses_bad_values(self):
        good = vars(CONFIG)
        for bad in ({"cpu_zone": 0}, {"min_duty": 0}, {"safe_duty": 10}, {"safe_duty": 101},
                    {"disk_max": 37}):
            with self.assertRaises(ValueError):
                fans.Config(**good | bad)
        with self.assertRaises(TypeError):
            fans.Config(**good | {"disk_tarket": 37})


class CpuTemperatureTest(unittest.TestCase):
    def read(self, output):
        config = fans.Config(**vars(CONFIG) | {"cpu_sensors": ["CPU1 Temp", "CPU2 Temp"]})
        with mock.patch("subprocess.run", return_value=mock.Mock(stdout=output)) as run:
            temperature = fans.Bmc(config, False).cpu_temperature()
        self.assertEqual(run.call_args.args[0][-2:], ["CPU1 Temp", "CPU2 Temp"])
        return temperature

    def test_the_warmest_counts(self):
        self.assertEqual(self.read("CPU1 Temp,48\nCPU2 Temp,61\n"), 61)

    def test_every_sensor_must_have_a_reading(self):
        with self.assertRaises(RuntimeError):
            self.read("CPU1 Temp,48\n")


class DiskTemperatureTest(unittest.TestCase):
    def read(self, output, status=0):
        result = mock.Mock(stdout=output, returncode=status)
        with mock.patch("subprocess.run", return_value=result):
            return fans.disk_temperature("sda")

    def test_readings(self):
        self.assertEqual(self.read('{"temperature": {"current": 41}}'), 41)
        # Smartctl sets the higher bits for old errors that the disk has logged.
        self.assertEqual(self.read('{"temperature": {"current": 41}}', 64), 41)
        self.assertIsNone(self.read("{}", fans.STANDBY))
        for output in ("", "{}"):
            with self.assertRaises(RuntimeError):
                self.read(output, 2)

    def test_one_bad_disk_is_left_out_but_not_all(self):
        def paths(*_):
            return [Path(f"/sys/block/{name}/queue/rotational") for name in ("sda", "sdb", "sdc")]

        with mock.patch.object(Path, "glob", paths), mock.patch.object(Path, "read_text", lambda _: "1\n"):
            readings = {"sda": 40, "sdb": RuntimeError("bad"), "sdc": None}
            with mock.patch.object(fans, "disk_temperature", side_effect=readings.values()), mock.patch("builtins.print"):
                self.assertEqual(fans.disk_temperatures(), {"sda": 40})
            with mock.patch.object(fans, "disk_temperature", side_effect=RuntimeError("bad")), mock.patch("builtins.print"):
                with self.assertRaises(RuntimeError):
                    fans.disk_temperatures()


class ProgramTest(unittest.TestCase):
    """Runs the program against a fake ipmitool and a fake smartctl."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.fake = Path(temporary.name)
        self.script("ipmitool", FAKE_IPMITOOL)
        self.script("smartctl", """#!/bin/sh\necho '{"temperature": {"current": 40}}'\n""")
        (self.fake / "cpu").write_text("CPU Temp,60\n")
        (self.fake / "calls").touch()

    def script(self, name, text):
        path = self.fake / name
        path.write_text(text)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    def start(self, *options):
        # The machine that runs the tests may have no hard disk.
        code = ("import bmc_fan_control as f; f.DISK_INTERVAL = 2; f.CPU_INTERVAL = 1; "
                "r = f.disk_temperature; f.disk_temperatures = lambda: {'sda': r('sda')}; f.main()")
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(HERE / "example.toml"), *options], cwd=HERE, text=True,
            env={**os.environ, "PATH": f"{self.fake}:{os.environ['PATH']}", "FAKE": str(self.fake)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def writes(self):
        return [call for call in (self.fake / "calls").read_text().splitlines()
                if call.startswith(("raw 0x30 0x45 1", "raw 0x30 0x70 0x66 1"))]

    SAFE = ["raw 0x30 0x70 0x66 1 0 100", "raw 0x30 0x70 0x66 1 1 100"]

    def test_controls_and_sets_the_safe_speed_on_stop(self):
        process = self.start()
        self.assertIn("taking over", process.stdout.readline())
        self.assertIn("zone 0", process.stdout.readline())
        self.assertIn("disks 40 °C, duty 43%; CPU 60 °C, duty 56%; FAN1 400 RPM", process.stdout.readline())
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(10), 0)
        self.assertEqual(self.writes()[:3], ["raw 0x30 0x45 1 1", "raw 0x30 0x70 0x66 1 0 43",
                                             "raw 0x30 0x70 0x66 1 1 56"])
        self.assertEqual(self.writes()[-2:], self.SAFE)

    def test_sets_the_safe_speed_when_a_reading_is_missing(self):
        (self.fake / "cpu").write_text("")
        process = self.start()
        _, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 1)
        self.assertIn("no reading for the CPU", error)
        self.assertEqual(self.writes()[-2:], self.SAFE)

    def test_dry_run_changes_nothing(self):
        process = self.start("--dry-run")
        process.stdout.readline()
        self.assertEqual(process.stdout.readline(), "zone 0 runs at 39% instead of 43%\n")
        self.assertIn("disks 40", process.stdout.readline())
        process.send_signal(signal.SIGTERM)
        process.wait(10)
        self.assertEqual(self.writes(), [])


class MetricsTest(unittest.TestCase):
    def test_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = f"{directory}/fans.prom"
            fans.write_metrics(path, {"sda": 40}, 48.0, {0: 20, 1: 25}, {"FAN1": 400})
            self.assertEqual(Path(path).read_text().splitlines(), [
                'bmc_fan_disk_temperature_celsius{disk="sda"} 40',
                "bmc_fan_cpu_temperature_celsius 48",
                'bmc_fan_duty_percent{zone="0"} 20',
                'bmc_fan_duty_percent{zone="1"} 25',
                'bmc_fan_speed_rpm{fan="FAN1"} 400'])
            self.assertEqual(os.listdir(directory), ["fans.prom"])


if __name__ == "__main__":
    unittest.main()
