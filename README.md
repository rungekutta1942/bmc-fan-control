# bmc-fan-control

Controls the fans of a Supermicro server that has hard disks. One fan zone holds the disks at a mean temperature you choose, by speeding up or slowing down until they stay there, and speeds up when a single disk gets too warm. The other zone follows the temperature of the CPU.

Every reading and command for the CPU and the fans goes through `ipmitool` to the BMC, the management controller on the motherboard. The program can therefore run in a virtual machine, such as a NAS with its disks passed through, where the CPU sensors of the host are out of reach. The disk temperatures come from `smartctl`.

It is one Python file that uses only the standard library. It runs as a systemd service and has been used on an X11SSM-F board. Other Supermicro boards with the same two fan zones and the same IPMI commands should work, but none has been tested. Boards of other makes use other commands and will not work. If you want fan curves, or need support for GPUs, NVMe disks or many board generations, look at [smfc](https://github.com/petersulyok/smfc).

## What happens when something fails

The BMC stops regulating the fans while this program is in charge, so the program is built to leave them at a safe speed:

- If it can't read the CPU or any of the disks, or can't reach the BMC, it stops. On the way out it sets both zones to `safe_duty`, and systemd starts it again after 30 seconds.
- `systemctl stop` and a normal shutdown also leave the fans at `safe_duty`.
- One unreadable disk is reported in the log and left out while the others are still readable.
- The fan mode and both speeds are sent again every two minutes, which restores them after the BMC has been reset.

A crash of the whole machine or virtual machine is not covered. The fans then stay at the last speed until the program is back.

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

Edit `/etc/bmc-fan-control.toml`. Start with `ipmitool`, `disk_zone`, `cpu_zone` and `cpu_sensors`. This lists the sensors, and it needs your `ipmitool` arguments too if the BMC is reached over the network:

```sh
sudo ipmitool sensor
```

A BMC that is reached over the network needs a password. Put it in a file that only root can read and point to it with `-f`, because a password on the command line is visible to every user.

Then try the program without letting it touch the fans. It prints a line every two minutes with the temperatures and the speeds it would set:

```sh
sudo bmc-fan-control --dry-run /etc/bmc-fan-control.toml
```

Stop any other program that controls the fans, and start the service:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now bmc-fan-control.service
journalctl -fu bmc-fan-control
```

## Choosing the settings

[`example.toml`](example.toml) describes every setting. A fan speed is a duty in percent, which is the share of full power.

Every rotating disk that the kernel shows as `sd*` counts towards the mean, including USB disks. SSDs don't count, and neither do disks that a RAID controller hides. Pick a `disk_target` that your disks can reach. If it is lower than your fans can manage, they end up at full speed and stay there. The mean can hide one hot disk, which is why `disk_max` sets a limit for the warmest one. When a disk is above that limit, the fans keep speeding up until it has cooled down, whatever the mean is.

The program adds to the duty, or takes from it, every two minutes. `disk_kp` decides how much it reacts to being off the target and `disk_kd` how much to a change in temperature. Lower `disk_kd` if the fans keep going up and down. When the disks are more than a degree below the target and not warming up quickly, the fans go straight to `min_duty`, unless one disk is close to `disk_max`.

Disks report whole degrees, and the fans would react every time one of them goes from 37 to 38. The mean is therefore averaged over three rounds. If it moves by half a degree or more, the program skips the averaging and reacts at once. With one or two disks there is no averaging.

Watch the fans at `min_duty` before you settle on it. If a fan turns slower than the lower threshold in the BMC, the BMC treats it as broken and runs every fan at full speed. The log then says, for example, `zone 0 runs at 100% instead of 20%`, and `ipmitool sel list` shows which fan it was. Raise `min_duty`, or lower the threshold with `ipmitool sensor thresh`.

## Monitoring with Prometheus

Set `metrics_file` to a file in the directory where your [node_exporter](https://github.com/prometheus/node_exporter) looks for `.prom` files. If that isn't `/var/lib/prometheus/node-exporter`, change `ReadWritePaths` in the service as well.

| Metric | Meaning |
|---|---|
| `bmc_fan_disk_temperature_celsius{disk}` | temperature of each disk that is not in standby |
| `bmc_fan_cpu_temperature_celsius` | temperature of the CPU |
| `bmc_fan_duty_percent{zone}` | duty that the BMC reports for each zone |
| `bmc_fan_speed_rpm{fan}` | speed of each fan |

The file is written every two minutes while all is well. Alert when `node_textfile_mtime_seconds` for it is more than ten minutes old.

## Development

```sh
python3 -m unittest
```

The tests use a fake `ipmitool` and `smartctl`, so they run on any Linux machine.

## Credits

The control method and its default settings come from `spinpid2.sh`, a script for FreeNAS by Glorious1. This is a new program and shares no code with it.

## Licence

[MIT](LICENSE)
