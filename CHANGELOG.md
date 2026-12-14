# Changelog

All notable changes to MacBook Control Center for Fedora.

## [1.0.0]

First public release.

- Live dashboard: CPU, GPU, memory, fans, system power and battery, with mini-graphs.
- Quick modes: Silent, Balanced, Performance and Max cooling in one click.
- Cooling page with a live fan-curve chart and per-fan curves, applied through `t2fanrd`.
- Display and keyboard backlight sliders; power mode; Turbo Boost; battery charge limit.
- Turbo Boost and charge limit are restored at startup by the root helper.
- Activity page showing the busiest apps, with a protected-process list and a quit confirmation.
- System page: dark style, Night Light, trackpad and idle dimming.
- All-sensors view of every temperature and power reading the T2 SMC exposes.
- Built-in updater that installs new GitHub releases after verifying their checksum.
