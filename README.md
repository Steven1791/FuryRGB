# FuryRGB

A lightweight, security-focused desktop app, taskbar tray icon, and CLI for controlling **Kingston FURY DDR4/DDR5 RGB RAM** on **Bazzite** and Linux — with **zero third-party `pip` packages** and **no root privileges required on Bazzite**.

## Why FuryRGB?

On immutable Linux gaming distros like **Bazzite**, controlling Kingston FURY RAM lighting out of the box is surprisingly painful:
- Flatpak RGB apps are sandboxed away from `/dev/i2c-*` SMBus devices.
- Kingston FURY DDR5 RAM has no onboard non-volatile flash memory, so it resets back to blinding default rainbow on every reboot.
- Installing heavy RGB suites or layering RPMs shouldn't be necessary just to set a calm static color, match your motherboard, or turn the RAM LEDs off.

**FuryRGB** talks directly to your RAM over Linux's native `/dev/i2c-*` ioctl interface using **only the Python standard library**, uses **Bazzite's preinstalled GUI bindings** (native Qt6 + KDE System Tray on Bazzite KDE, GTK4 + Libadwaita fallback on GNOME), and installs cleanly into `~/.local` without touching the immutable OS image.

## Features

- **Taskbar Tray App + Native UI**:
  - Sits quietly in the KDE Plasma system tray with a live RAM icon reflecting your current color (or dark when off).
  - Left-click to toggle the window; right-click for instant **Match Motherboard**, **Turn Off RAM LEDs**, or **Quit**.
  - Single-instance safe and pinnable to the taskbar from your Application Launcher.
- **Static Color, Brightness & True Off**:
  - Color picker, `#RRGGBB` hex input, quick presets, RGB channel sliders, and independent **0–100% brightness** control.
  - Dedicated **Turn Off** mode (`Static #000000` @ `0%` brightness).
- **Mini 2D Light Map Editor & Spatial Animations (`XMAS`, `GTA 6`, `Rainbow`, `Rainbow H`, `Comet`, `Fire`, `Aurora`, `Ripple`)**:
  - Interactive 2D PC-case canvas (`Animations & 2D Map` tab) for mapping every Kingston FURY RAM LED (`FURY_MODE_DIRECT`, 12 LEDs/DDR5 stick) and MSI Mystic Light ARGB header LED (`Report 0x51`, 727-byte transient direct frames — zero flash wear).
  - **Pulse to Locate**: select any individual light (or step with `Prev`/`Next` or `Auto-pulse`) and pulse it gently on your physical PC hardware to see exactly where it sits.
  - **Move Up / Down / Left / Right**: nudge individual LEDs or whole channels using D-Pad buttons, Arrow keys / `WASD`, or drag-and-drop, plus one-click **Col / Row / Ring / Flip** channel helpers and per-header LED count sizing (`~/.config/furyrgb/layout.json`).
  - **8 2D Spatial Effects**: **XMAS** (holiday garland & falling snow), **GTA 6** (Vice City sunset & neon rainbow wave), **Rainbow** (diagonal 2D spectrum wave), **Rainbow H** (horizontal left-to-right rainbow wave), **Comet** (shooting stars with glowing tails), **Fire** (rising flames & embers), **Aurora** (Northern Lights ribbons), and **Ripple** (expanding concentric color waves).
- **MSI Mystic Light (`0db0:0076`, 800-Series) Sync & Flash-Safe Control**:
  - Reads your MSI Mystic Light Global color (`Report 0x50`, 290 bytes) and mirrors it to your RAM while letting you adjust RAM brightness independently.
  - **Flash-safe motherboard steering** (static color, 5 hardware brightness steps, and Off) using **Read-Modify-Write** + strict HID report descriptor verification. Defaults to **volatile preview (`byte 289 = 0x00`)** with no live RGB sliders to spare controller flash; commits to NVRAM (`0x01`) only when explicitly checked/requested.
- **Survives Reboots Automatically**:
  - Optional user-level `systemd` service (`furyrgb-restore.service`) re-applies your saved color, Off state, or live motherboard sync automatically on every login.
  - Optional XDG tray autostart (`~/.config/autostart/furyrgb-tray.desktop`) launches the taskbar icon on login.
- **Zero External Dependencies**:
  - Core SMBus driver, SPD detection, MSI HID reader, config store, and CLI: **100% Python 3.11+ standard library**.
  - Desktop UI: uses Bazzite's system-preinstalled `PySide6` (Qt6 + Tray) or `PyGObject` (`GTK4 + Libadwaita`).

## Supported Hardware

| Hardware | Support | Notes |
| --- | --- | --- |
| **Kingston FURY Beast / Renegade DDR5 RGB** | Full | Tested live on `KF560C40-16` (AMD AM5 B850 / `i2c-piix4` + `spd5118`). Excludes Limited Edition (`0x14`) and v2 (`0x20`) which use a different API. |
| **Kingston FURY Beast / Beast White DDR4 RGB** | Supported | Standard OpenRGB `0x58 + slot` SMBus protocol. |
| **MSI Mystic Light (`0db0:0076`, Report `0x50` / 290B)** | Optional sync & flash-safe Global control | Tested on MSI `PRO B850M-P WIFI` (`MS-7E71`). Older 185-byte (`0x52`) boards sharing PID `0x0076` are automatically refused for writes via HID descriptor inspection. |

## Quick Install (Bazzite / Linux — No Root Needed)

```bash
git clone https://github.com/Steven1791/FuryRGB.git
cd FuryRGB
chmod +x install.sh
./install.sh
```

This installs:
- `~/.local/bin/furyrgb` (CLI)
- `~/.local/bin/furyrgb-gui` (Desktop UI + taskbar tray)
- `~/.local/share/applications/furyrgb.desktop` & icon (immediately searchable as **FuryRGB** in your app menu)

> **Important on Bazzite**: Run `./install.sh` and `furyrgb-gui` on the **host Bazzite system** (not inside a minimal distrobox), so it uses Bazzite's built-in Qt6/GTK4 system libraries and `systemd --user`.

## Usage

### Desktop App & Taskbar Tray

Open **FuryRGB** from your application launcher (or run `furyrgb-gui` in a terminal):
1. Pick a color, click **Turn Off**, or check **Match Motherboard** (you can still adjust the **Brightness** slider independently).
2. Click **Apply & Save**.
3. Check **Restore saved color / Motherboard sync on login** so your RAM stops reverting to rainbow after reboot.
4. Optionally check **Start FuryRGB icon in taskbar tray on login**.

### CLI

```bash
# Detect Fury RAM, motherboard color, and current hardware/saved state
furyrgb status

# Set a static color and brightness (0..100)
furyrgb set '#FF6E00' --brightness 50
furyrgb set 255,210,150 -b 40

# Turn RAM LEDs completely off
furyrgb off

# Read MSI Mystic Light Global color and mirror it to RAM
furyrgb sync-mobo
furyrgb sync-mobo --brightness 35

# Steer MSI Mystic Light (0db0:0076 Report 0x50) Global RGB safely
furyrgb mobo status
furyrgb mobo set '#7E2E12' --level 4              # Volatile preview (zero flash wear)
furyrgb mobo set '#7E2E12' --level 4 --sync-ram   # Preview on motherboard + mirror to RAM
furyrgb mobo set '#7E2E12' --level 4 --save-flash # Commit permanently to motherboard NVRAM
furyrgb mobo off                                  # Volatile off (add --save-flash to persist)

# Re-apply your last saved setting (or live motherboard color in sync-mobo mode)
furyrgb restore

# Enable/disable automatic login restore (systemd --user)
furyrgb autostart enable
furyrgb autostart disable
furyrgb autostart status

# Run 2D spatial animations (uses your saved 2D layout from ~/.config/furyrgb/layout.json)
furyrgb animate xmas --speed 1.0 --brightness 80
furyrgb animate gta6 --speed 1.0 --brightness 85
furyrgb animate rainbow --speed 1.0 --brightness 85
furyrgb animate rainbow-h --speed 1.0 --brightness 85
furyrgb animate comet --speed 1.0 --brightness 85
furyrgb animate fire --speed 1.0 --brightness 85
furyrgb animate aurora --speed 1.0 --brightness 85
furyrgb animate ripple --speed 1.0 --brightness 85

# Pulse a specific light ID or channel to locate it physically
furyrgb layout
furyrgb pulse ram:0x60:0 --duration 5
furyrgb pulse mobo:jargb1:3 --duration 5

# Launch GUI (or start minimized in the taskbar tray)
furyrgb gui
furyrgb gui --tray
```

## Non-Bazzite Linux Setup (`/dev/i2c-*` Permissions)

Bazzite already ships `/usr/lib/udev/rules.d/60-openrgb.rules` (`TAG+="uaccess"`), granting your logged-in user automatic unprivileged access to `/dev/i2c-*` and `/dev/hidraw*`.

On other Linux distros, if `furyrgb status` reports permission denied on `/dev/i2c-*`:
1. Ensure `i2c-dev` and your chipset SMBus driver (`i2c-piix4` on AMD, `i2c-i801` on Intel) are loaded.
2. Add a udev rule granting local seat access (e.g. `/etc/udev/rules.d/60-furyrgb-i2c.rules`):
   ```udev
   KERNEL=="i2c-[0-9]*", TAG+="uaccess"
   ```
   Then reload with `sudo udevadm control --reload-rules && sudo udevadm trigger`.
3. On some AMD/Intel boards with ACPI resource conflicts, you may need the kernel parameter `acpi_enforce_resources=lax`.

## Security & Safety Design

Directly writing to SMBus/I2C hardware should be conservative and hardened:

- **Unprivileged**: Never invokes `sudo`, `pkexec`, or `shell=True`.
- **Strict Device Validation**: Opens `/dev/i2c-<N>` with `O_RDWR | O_NOFOLLOW | O_CLOEXEC`, verifies `S_ISCHR` with Linux I2C major number `89`, and scans **only** motherboard SMBus adapters (never GPU/monitor DDC buses).
- **Two-Stage Hardware Verification**:
  1. Read-only sysfs SPD EEPROM check verifies Kingston JEDEC manufacturer ID, DDR4/DDR5 generation, and an explicit allowlist of supported FURY RGB variants/models.
  2. SMBus `"FURY"` signature & model register check runs before any lighting write, with transfer frames always closed in `try/finally`.
- **Flash-Safe Motherboard Control (`0db0:0076` Report `0x50`)**: Parses the kernel HID report descriptor before allowing writes to verify Feature Report `0x50` has exact length 290 bytes (refusing older 185-byte boards), verifies `/dev/hidraw<N>` `major:minor` against sysfs, uses **Read-Modify-Write** (preserving all board-specific zone bytes), defaults to volatile writes (`byte 289 = 0x00`, zero flash wear), and only commits to NVRAM (`0x01`) on explicit user opt-in.
- **Process Locking**: Exclusive `fcntl.flock` prevents concurrent CLI/GUI calls from interleaving SMBus transactions.
- **Hardened Config Storage**: Atomically written to `~/.config/furyrgb/config.json` (`0700` dir, `0600` file, `O_NOFOLLOW`, 8 KiB max size, strict type/range validation).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Uninstall

```bash
chmod +x uninstall.sh
./uninstall.sh
```

## Disclaimer & Credits

Direct hardware SMBus communication is provided as-is under the [MIT License](LICENSE). Protocol register mappings are based on the open-source [OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB) `KingstonFuryDRAMController` documentation and community MSI Mystic Light `0db0:0076` Report `0x50` documentation.
