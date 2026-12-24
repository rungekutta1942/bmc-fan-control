# bmc-fan-control

Temperature-based fan control for Supermicro servers with hard disks. The disk fans are regulated to hold the disks at a target temperature, and the CPU fans follow the CPU temperature.

The program uses `ipmitool` to read the CPU temperature and set the fan speeds through the BMC, and `smartctl` to read the disk temperatures. Since `ipmitool` can access the BMC over the network, the program can also run in a virtual machine with the disks passed through, such as a virtualised NAS.

It is a single Python file with no dependencies outside the standard library, and runs as a systemd service.

## Supported hardware

The motherboard must have two fan zones that the BMC controls independently. On Supermicro boards, zone 0 consists of the numbered headers (FAN1, FAN2, ...) and zone 1 of the lettered headers (FANA, FANB, ...). Connect the disk fans to one zone and the CPU fans to the other.

The program has only been tested on an X11SSM-F. Most boards of the X10 to X13 and H10 to H13 generations accept the same IPMI commands and should also work. X9, X14 and H14 boards use different commands and are not supported, nor are boards from other manufacturers.

For X9, X14 and H14 boards, or if you need fan curves or support for GPUs and NVMe drives, see [smfc](https://github.com/petersulyok/smfc).

## Failure handling

While the program is running, the BMC does not regulate the fans by temperature. The program therefore sets both zones to a fixed safe duty cycle, `safe_duty`, whenever it exits.

- The program exits if the BMC does not respond, if the CPU temperature is unavailable, or if none of the disks can be read. Systemd restarts it after 30 seconds.
- If only some of the disks cannot be read, the program logs the error and continues with the rest.
- `systemctl stop` and a normal shutdown also leave the fans at `safe_duty`.
- After a BMC reset, the program resumes control within about a minute of the BMC becoming available.

The program cannot set `safe_duty` if the BMC is unreachable, or if the machine or virtual machine it runs on crashes. In those cases the fans normally stay at their last duty cycle until the program regains control.

## Installation

The requirements are systemd, Python 3.11 or later, `ipmitool` and `smartmontools`. On Debian:

```sh
sudo apt install ipmitool smartmontools
git clone https://github.com/rungekutta1942/bmc-fan-control
cd bmc-fan-control
sudo install -m 755 bmc_fan_control.py /usr/local/sbin/bmc-fan-control
sudo install -m 644 example.toml /etc/bmc-fan-control.toml
sudo install -m 644 bmc-fan-control.service /etc/systemd/system/
```

### BMC access

When the program runs directly on the server, `ipmitool` uses the local IPMI interface and needs no further configuration.

In a virtual machine, `ipmitool` must connect to the BMC over the network, which requires an address, a user name and a password. Store the password in a file that only root can read:

```sh
sudo install -m 600 /dev/null /root/.ipmi-password
sudo nano /root/.ipmi-password
```

Then set the `ipmitool` options in `/etc/bmc-fan-control.toml`, using `-f` to specify the password file:

```toml
ipmitool = ["-I", "lanplus", "-H", "192.0.2.10", "-U", "ADMIN", "-f", "/root/.ipmi-password"]
```

Do not put the password in the configuration file with `-P`, because that file is world-readable.

### Verifying the configuration

List the BMC sensors. In a virtual machine, add the connection options shown above.

```sh
sudo ipmitool sensor
```

Identify the fans and the CPU temperature sensors in the output, and set `disk_zone`, `cpu_zone` and `cpu_sensors` in `/etc/bmc-fan-control.toml` accordingly.

Then do a dry run, which prints the temperatures and the calculated duty cycles once a minute without changing the fan speeds:

```sh
sudo bmc-fan-control --dry-run /etc/bmc-fan-control.toml
```

Only the first few lines are representative. The calculated duty cycles are not applied, so the control loop gets no feedback and the value for the disk fans drifts over time.

### Starting the service

Stop any other fan control software before starting the service.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now bmc-fan-control.service
journalctl -fu bmc-fan-control
```

## Configuration

All settings are documented in [`example.toml`](example.toml). Fan speeds are specified as PWM duty cycles in percent.

### Disk temperatures

`disk_target` is the target for the mean disk temperature. Choose a value that the fans can achieve, otherwise they will run at full speed continuously.

`disk_max` is the limit for the warmest disk, since the mean can hide a single hot disk. While any disk exceeds this limit, the fan speed keeps increasing even if the mean is on target.

The program monitors all rotational disks that Linux exposes as `/dev/sd*`, including USB disks. SSDs and disks in standby are ignored. Disks hidden behind a RAID controller are not detected.

### Disk fan control loop

Once a minute, the program adjusts the duty cycle of the disk fans by the sum of two terms:

- `disk_kp` is multiplied by the deviation from the target. With a value of 1.5, disks that are 2 °C too warm add 3 percentage points every minute.
- `disk_kd` is multiplied by the change in temperature since the previous adjustment. With a value of 15, a rise of 1 °C adds 15 percentage points and a fall of 1 °C subtracts 15.

If the fan speed oscillates, reduce `disk_kd`.

When the disks are more than 1 °C below the target, the duty cycle drops directly to `min_duty`, unless the temperature is rising quickly or a disk is within 1 °C of `disk_max`.

Disks report temperature in whole degrees, so a single disk going from 37 to 38 °C would be enough to trigger an adjustment. To suppress this quantisation noise, the program uses a five-minute moving average of the mean temperature. A deviation of 0.8 °C or more from the average is treated as a real change and takes effect immediately. As a result, averaging has no effect with a single disk.

### Minimum duty cycle

Test `min_duty` before relying on it. The BMC has a lower speed threshold for each fan, and if a fan drops below its threshold, the BMC assumes that it has failed and runs all fans at full speed. The log then contains a line such as `zone 0 runs at 100% instead of 20%`, and `ipmitool sel list` shows which fan triggered it.

If this happens, increase `min_duty` or lower the thresholds in the BMC. The following command sets the lower non-recoverable, critical and non-critical thresholds of FAN4 to 0, 100 and 200 RPM:

```sh
sudo ipmitool sensor thresh FAN4 lower 0 100 200
```

## Prometheus metrics

The program can export metrics through the textfile collector of the Prometheus [node_exporter](https://github.com/prometheus/node_exporter). Set `metrics_file` to a path ending in `.prom` in the collector's directory, which is `/var/lib/prometheus/node-exporter` on Debian. The systemd unit only permits writes to that directory, so update `ReadWritePaths` in `bmc-fan-control.service` if you use a different one.

| Metric | Description |
|---|---|
| `bmc_fan_disk_temperature_celsius{disk}` | Temperature of each disk that is not in standby |
| `bmc_fan_cpu_temperature_celsius` | CPU temperature, from the warmest sensor |
| `bmc_fan_duty_percent{zone}` | Duty cycle of each zone, as reported by the BMC |
| `bmc_fan_speed_rpm{fan}` | Speed of each fan |

The file is updated once a minute and becomes stale if the program fails. The following alert expression matches when the file is more than ten minutes old:

```
time() - node_textfile_mtime_seconds{file=~".*/bmc-fan-control.prom"} > 600
```

## Development

Run the tests with:

```sh
python3 -m unittest
```

They use mock versions of `ipmitool` and `smartctl`, and run on any Linux machine.

## Credits

The control algorithm is based on `spinpid2.sh`, a FreeNAS script by Glorious1. No code was copied from it.

## Licence

[MIT](LICENSE)
