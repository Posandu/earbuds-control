# earbuds-control

Barebones control for **Soundcore Liberty 4 NC (A3947)**: battery, noise canceling modes, and a live listening-level (dB) meter.

Needs the earbuds paired and connected, and `python-dbus` plus `python-gobject` (preinstalled on most desktops).

```sh
./linux/scq status                        # battery (left/right/case), firmware, current mode
./linux/scq anc noise-canceling           # or: transparency, normal
./linux/scq nc manual --level 3           # or: adaptive, transportation
./linux/scq transparency vocal            # or: full
./linux/scq envdetect off                 # or: on
./linux/scq db                            # live meter, Ctrl+C to stop
./linux/scq db --bar --interval 2         # one line per reading, for status bars
```

## Tray icon and popup

`linux/scq-tray` adds an earbuds icon to the system tray while the earbuds are connected. Left-click it for a popup with:

- battery for left, right and case, with a charging mark
- sound mode: noise canceling, transparency or normal
- noise canceling mode (adaptive, manual, transportation) and manual strength
- transparency mode (full or vocal)
- environment detection
- live listening level in dB, which turns red at 85 dB and above

Escape, a click anywhere outside the card, or another click on the icon closes it.

It was built for [end-4's Hyprland dots](https://github.com/end-4/dots-hyprland) (Quickshell "ii" bar), but any bar with a StatusNotifierItem tray works. Only the end-4 colors and the Hyprland cursor lookup are specific.

### Setup

```sh
sudo pacman -S gtk4 gtk4-layer-shell python-cairo librsvg   # plus python-dbus and python-gobject from above
./linux/scq-tray            # run it (one instance per session)
./linux/scq-tray --toggle   # open or close the popup of the running instance, e.g. from a keybind
```

Start it at login from `~/.config/hypr/custom/execs.lua`:

```lua
hl.on("hyprland.start", function ()
    hl.exec_cmd("$HOME/stuff/development/earbuds-control/linux/scq-tray")
end)
```

A popup toggle keybind, if you want one, goes in `~/.config/hypr/custom/keybinds.lua` and runs `scq-tray --toggle`.

### Surviving dots updates

Nothing here touches `~/.config/quickshell`, which the end-4 installer overwrites. The tray uses the bar's existing tray, and the only config changes live in `~/.config/hypr/custom/`, which updates leave alone. In the `ii` bar with `tray.invertPinnedItems: true` (the default), the icon sits in the bar directly. Without that setting, pin it by adding `scq-tray` to `tray.pinnedItems` in `~/.config/illogical-impulse/config.json`.

### How it behaves

- **Showing and hiding.** The process runs all session. It watches BlueZ on D-Bus for the earbuds connecting and disconnecting, and doesn't poll. While the earbuds are disconnected, the icon reports status `Passive`, and the bar hides it (`tray.filterPassive`). It costs nothing while idle.
- **Staying current.** It reads the full state when the earbuds connect, again whenever they announce a change (for example, switching modes on the buds themselves), and every 60 seconds for battery. The dB meter only polls, twice a second, while the popup is open.
- **Theme.** Colors come from the Material You palette end-4 generates from the wallpaper (`~/.local/state/quickshell/user/generated/colors.json`), and update when the wallpaper changes. The font comes from `appearance.fonts.main` in the illogical-impulse config.
- **Placement.** The popup is a layer-shell surface (`gtk4-layer-shell`). On a click, the app asks Hyprland where the cursor is (`hyprctl cursorpos`), which is on the icon, and opens the card under it on that monitor, kept inside the screen edges. A full-screen, nearly invisible layer behind the card catches clicks outside it. That layer also covers the bar, so the bar hides its hover tooltip while the popup is open.

### Sharing the connection with `scq`

The earbuds accept one control connection at a time, and `scq-tray` holds it. While the tray runs, `scq` notices it on the session bus and sends its packets through it, so every `scq` command, `db` included, keeps working. The tray serves this on the `dev.earbudscontrol.Tray` interface at `/dev/earbudscontrol/Tray`:

| Method | Signature | Meaning |
|---|---|---|
| `Request` | `(ay cmd, ay body, d timeout, i retries) → ay` | Send one packet and return the reply body |
| `Toggle` | `()` | Open or close the popup |

### Files

| File | What it is |
|---|---|
| `linux/scqlib.py` | Protocol and connection code shared by both programs |
| `linux/scq` | Command-line tool |
| `linux/scq-tray` | Tray icon and popup |
| `linux/icons/earbuds-symbolic.svg` | Tray and popup icon: an original drawing of a pair of stem earbuds |

### Troubleshooting

- **The icon doesn't appear although the earbuds are connected.** Run `scq-tray` from a terminal and read its log. `connect failed ... Connection refused` means another device holds the control connection, most often a phone running the Soundcore app or the Android app in this repo. The tray retries, waiting a little longer each time, up to 30 seconds between tries.
- **`scq: ... Device or resource busy`.** Another program holds the connection, and it isn't a running `scq-tray`.
- **`already running`.** Only one tray runs per session. Use `scq-tray --toggle` to reach it.
- **Some settings don't stick.** On firmware 08.61, the earbuds keep reporting full transparency after a switch to vocal, and keep reporting manual strength 5 after a different level is set. The popup shows what the earbuds report, so those controls snap back.

## How it works

The earbuds use Soundcore's packet protocol:

```
host → buds:  08 ee 00 00 00 [cmd 2 bytes] [total length u16 LE] [body] [checksum]
buds → host:  09 ff 00 00 01 [cmd 2 bytes] [total length u16 LE] [body] [checksum]
checksum = sum of all previous bytes, truncated to 8 bits
```

Packets are sent over RFCOMM channel 7. On firmware 08.61, while a BLE link to the earbuds is also open (BlueZ opens one automatically), the earbuds may answer as GATT notifications on service `014ef5da-…`, characteristic `00008888-…`, instead of over RFCOMM, and they switch between the two. `scq` listens on both.

| Command | Body | Meaning |
|---|---|---|
| `01 01` | none | Request full state (159-byte reply) |
| `06 81` | 7 bytes | Set sound modes: ambient, NC strength (manual << 4 \| adaptive), transparency, NC mode, wind noise, environment detection, transport |
| `20 03` | none | Request current listening level; reply is 1 byte in dB (0 when nothing is playing) |

State offsets (reply body of `01 01`): left/right battery at 2/3 (0–5), charging at 4/5, firmware at 6–15, sound modes at 126–132, case battery at 139.

Protocol details for state and sound modes come from [OpenSCQ30](https://github.com/Oppzippy/OpenSCQ30); the `20 03` listening-level request and the BLE reply path were found by capturing traffic on firmware 08.61.
