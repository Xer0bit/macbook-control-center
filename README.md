# MacBook Control Center for Fedora

A native control center for **Intel MacBooks with a T2 chip running Fedora Linux**: live temperatures, fan control, battery care and one-click performance modes, in a GNOME-style app.

![Overview](docs/overview.png)

> Not affiliated with or endorsed by Apple. "Mac" and "MacBook" are trademarks of Apple Inc., used here only to describe the hardware this runs on.

## What it does

- **Live dashboard** for CPU, GPU, memory, fans, system power and battery, with two minutes of history for each.
- **Quick modes**: Silent, Balanced, Performance and Max cooling. One click sets the fan curve, the power mode and Turbo Boost together.
- **Fan cooling** with a live curve chart. Choose a profile or set the start temperature, full-speed temperature and curve for each fan.
- **Battery**: charge limit (stop at 80% to slow wear), health, cycle count, time remaining.
- **Display and keyboard backlight** sliders, **power mode** and **Turbo Boost** switch.
- **Activity**: the apps using the most CPU, with a Quit button (system processes are protected).
- **System**: dark style, Night Light, trackpad and idle dimming.
- **All sensors**: every temperature and power reading the T2 SMC exposes.
- **Automatic updates** from GitHub Releases, checksum-verified.

![Cooling](docs/cooling.png)

## Requirements

- An Intel MacBook with a **T2 chip** (2018 to 2020 models), running **Fedora Workstation** with GNOME.
- The [t2linux](https://wiki.t2linux.org/) kernel and its `t2fanrd` fan service.
- GTK 4 and libadwaita for Python: `sudo dnf install python3-gobject gtk4 libadwaita`

Developed and tested on a MacBookPro15,1 with Fedora 44 and the t2linux 7.3 kernel. Other T2 models should work because the app reads the standard sensor interfaces, but I haven't tested them. Reports are welcome.

## Install

```bash
git clone https://github.com/Xer0bit/macbook-control-center.git
cd macbook-control-center
./install.sh --with-helper
```

Then open **MacBook Control Center** from your app menu.

Without `--with-helper` the app installs for your user only and everything read-only works (sensors, brightness, power mode). Fan curves, the charge limit and Turbo Boost change root-owned settings, so they need the helper, which asks for `sudo` once.

## Updating

The app checks GitHub for a new release when it opens (at most twice a day) and shows a banner. Click **Update**, then **Restart now**. Turn this off under **System > About and updates**.

How an update is verified:
1. It is downloaded over HTTPS from this repository's Releases only.
2. The download must match the `SHA256SUMS` file published with the release.
3. The archive is unpacked safely (no links, no paths that escape), and the new code must compile.
4. The previous version is kept as `macbook-control-center.old` for rollback.

Updates only replace files in your home folder. If a release changes the root helper, the app shows a banner asking you to rerun `./install.sh --with-helper`. It never gains root by itself.

## How it works

| Feature | Interface | Needs root |
|---|---|---|
| Temperatures, fans, power | `macsmc_hwmon` in sysfs | No |
| Battery | `macsmc-battery` power supply | Reading: no. Charge limit: yes |
| Screen brightness | sysfs backlight, set through `logind` | No |
| Keyboard backlight | UPower | No |
| Power mode | `net.hadess.PowerProfiles` (D-Bus) | No |
| Fan curves | `/etc/t2fand.conf`, then restart `t2fanrd` | Yes |
| Turbo Boost | `intel_pstate/no_turbo` | Yes |

The root part is a single small script, [`helper/macbook-cc-helper`](helper/macbook-cc-helper), run through `pkexec` with a polkit rule. It accepts only four commands (`fans`, `charge-limit`, `turbo`, `restore`), validates every value against a strict range, and never runs anything it is given. The tests in [`tests/`](tests) check this.

Your original fan config is saved once as `/etc/t2fand.conf.bak`.

## Uninstall

```bash
./uninstall.sh --with-helper
```

## Development

```bash
python3 -m unittest discover -s tests -v   # tests
./install.sh                               # install your working copy
```

A copy installed from a git checkout never updates itself, so your work isn't overwritten.

**Releasing:** bump `VERSION`, add a section to `CHANGELOG.md`, commit, then `git tag vX.Y.Z && git push --tags`. The release workflow builds the tarball and checksums and publishes them, and installed copies pick it up.

## Licence

[MIT](LICENSE)
