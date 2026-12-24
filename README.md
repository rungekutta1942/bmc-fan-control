# bmc-fan-control

Controls the fans of a Supermicro server that has hard disks. It speeds the disk fans up or down until the disks stay at a temperature you choose, and it sets the CPU fans from the temperature of the CPU.

The program reads the CPU temperature and sets the fan speeds through the BMC, the management controller on the motherboard, with the command `ipmitool`. The disk temperatures come from `smartctl`. Because the BMC can be reached over the network, the program also works in a virtual machine that has the disks passed through to it, such as a NAS.

It is one Python file that uses only the standard library, and it runs as a systemd service.

## Which servers it works on

The motherboard must have two groups of fans that the BMC controls separately. Supermicro calls them zones. The fans on the headers FAN1, FAN2 and so on are zone 0, and those on FANA, FANB and so on are zone 1. Connect the fans that cool the disks to one zone and those that cool the CPU to the other.

The program has only been used on an X11SSM-F. Most boards from the X10 to X13 and H10 to H13 generations take the same commands and should work too. X9, X14 and H14 boards take other commands and will not work, and neither will boards of other makes.

If you have an X9, X14 or H14 board, or want fan curves or support for GPUs and NVMe disks, look at [smfc](https://github.com/petersulyok/smfc).

## What happens when something fails

The BMC does not regulate the fans while this program is in charge. The program therefore sets both zones to a fixed safe speed before it stops. You choose that speed with the setting `safe_duty`.

- The program stops when the BMC doesn't answer, when the CPU temperature is missing, or when it can't read any disk at all. Systemd starts it again after 30 seconds.
- If only some of the disks can't be read, it writes that to the log and carries on with the others.
- `systemctl stop` and a normal shutdown also leave the fans at the safe speed.
- After a reset of the BMC, the program takes control of the fans again, within about a minute from when the BMC answers.

There are two cases where it can't set the safe speed. One is when the BMC doesn't answer. The other is when the machine or virtual machine that runs the program crashes. The fans then normally stay at their last speed until the program is back in control.

## Installing

You need systemd, Python 3.11 or later, `ipmitool` and `smartmontools`. On Debian:

```sh
sudo apt install ipmitool smartmontools
git clone https://github.com/rungekutta1942/bmc-fan-control
cd bmc-fan-control
sudo install -m 755 bmc_fan_control.py /usr/local/sbin/bmc-fan-control
sudo install -m 644 example.toml /etc/bmc-fan-control.toml
sudo install -m 644 bmc-fan-control.service /etc/systemd/system/
```

### Reaching the BMC

If the program runs on the server itself, `ipmitool` finds the BMC without any options, and you can go on to the next step.

In a virtual machine, `ipmitool` has to log in to the BMC over the network, so it needs the address, the user name and the password. Save the password in a file that only root can read:

```sh
sudo install -m 600 /dev/null /root/.ipmi-password
sudo nano /root/.ipmi-password
```

Then put the options for `ipmitool` in `/etc/bmc-fan-control.toml`. The option `-f` gives it the name of the password file:

```toml
ipmitool = ["-I", "lanplus", "-H", "192.0.2.10", "-U", "ADMIN", "-f", "/root/.ipmi-password"]
```

Don't write the password itself in that file with `-P`, because every user on the machine can read the configuration.

### Checking the settings

List the sensors of the BMC. In a virtual machine, add the same options as above after `ipmitool`:

```sh
sudo ipmitool sensor
```

Find the names of the fans and of the CPU temperature in the list, and set `disk_zone`, `cpu_zone` and `cpu_sensors` in `/etc/bmc-fan-control.toml` to match.

Then do a dry run, which leaves the fans alone. It prints a line every minute with the temperatures and the speeds that it would set. Look at the first few lines only. The fans don't follow the program in a dry run, so its speed for the disk fans drifts away over time.

```sh
sudo bmc-fan-control --dry-run /etc/bmc-fan-control.toml
```

### Starting the service

Stop any other program that controls the fans first.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now bmc-fan-control.service
journalctl -fu bmc-fan-control
```

## Choosing the settings

[`example.toml`](example.toml) describes every setting. Fan speeds are given as a duty, which is a percentage of full power.

### Disk temperatures

`disk_target` is the mean temperature that the program aims for. Choose one that your fans can reach, because they run at full speed all the time if they can't.

`disk_max` is a limit for the warmest disk, since a mean can hide one hot disk. While any disk is above the limit, the fans keep speeding up, even if the mean is on target.

The program looks at every hard disk that Linux shows as `sd` and a letter, including USB disks. It leaves out SSDs and disks in standby, and it can't see disks that a RAID controller hides.

### How the disk fans react

Once a minute, the program raises or lowers the duty of the disk fans by a few percentage points. Two settings decide by how much:

- `disk_kp` is for the distance from the target. With 1.5, disks that are 2 degrees too warm add 3 points every minute.
- `disk_kd` is for changes in temperature. With 15, disks that warm up by 1 degree add 15 points, and disks that cool down by 1 degree take 15 away.

Lower `disk_kd` if the fans keep going up and down.

When the disks are more than a degree below the target, the fans go straight to `min_duty`. They don't if the disks are warming up fast or one of them is close to `disk_max`.

Disks report whole degrees, and without averaging the fans would react every time one disk goes from 37 to 38. The program therefore uses the average of the last five minutes. If the mean moves by half a degree or more, it skips the averaging and reacts at once. With only one or two disks it never averages.

### The lowest speed

Try `min_duty` before you settle on it. The BMC has a lowest allowed speed for each fan. If a fan turns slower than that, the BMC takes it for broken and runs every fan at full speed. The log then has a line such as `zone 0 runs at 100% instead of 20%`, and `ipmitool sel list` shows which fan it was.

Raise `min_duty` if that happens, or lower the limits in the BMC. This sets the three lower limits of FAN4 to 0, 100 and 200 RPM:

```sh
sudo ipmitool sensor thresh FAN4 lower 0 100 200
```

## Monitoring with Prometheus

The program can write its readings to a file that the Prometheus [node_exporter](https://github.com/prometheus/node_exporter) picks up. Set `metrics_file` to a name that ends in `.prom`, in the directory that node_exporter reads with its textfile collector. On Debian that is `/var/lib/prometheus/node-exporter`. The service is only allowed to write there, so change `ReadWritePaths` in `bmc-fan-control.service` if you use another directory.

| Metric | Meaning |
|---|---|
| `bmc_fan_disk_temperature_celsius{disk}` | temperature of each disk that is not in standby |
| `bmc_fan_cpu_temperature_celsius` | temperature of the CPU |
| `bmc_fan_duty_percent{zone}` | duty of each zone in percent, as the BMC reports it |
| `bmc_fan_speed_rpm{fan}` | speed of each fan in RPM |

The file is written every minute, and no longer when the program fails. This expression for an alert finds a file that is more than ten minutes old:

```
time() - node_textfile_mtime_seconds{file=~".*/bmc-fan-control.prom"} > 600
```

## Development

```sh
python3 -m unittest
```

The tests use a fake `ipmitool` and `smartctl`, so they run on any Linux machine.

## Credits

The control method is based on `spinpid2.sh`, a script for FreeNAS by Glorious1. No code was taken from it.

## Licence

[MIT](LICENSE)
