# USB Topology

A small Mac app that draws everything attached to your USB and Thunderbolt ports as a live wiring diagram, and warns you when a hub or cable is misbehaving.

It reads the same information as System Information, but shows it as a tree from the Mac through each controller and hub to every device, and redraws within a couple of seconds when something is plugged in or removed.

## What it shows

- **USB wiring:** every host controller, hub and device, with links coloured by the speed they negotiated (5 Gb/s or faster, 480 Mb/s, 12 Mb/s or slower).
- **Thunderbolt:** each Thunderbolt port and the chain of devices on it, plus a table of external disks that are not on USB.
- **Storage:** each USB storage device is labelled with its disk, model, size, volume names and any Apple RAID set it belongs to.
- **Parts list:** vendor, vendor and product IDs, link speed, location ID, serial number and power draw for every hub and device.

## What it warns about

- **USB 3 hub with no USB 2.0 side.** A USB 3 hub is two hubs in one box. If the SuperSpeed half appears without its USB 2.0 half, nothing USB 2.0 plugged into that hub will be detected. If another cable and port do not fix it, the hub is faulty.
- **Possibly running slow.** USB 3 hardware linked at 480 Mb/s, usually because of a USB 2.0 cable, port or hub in the path. This is inferred from the USB version each device reports, so treat it as a prompt to check the cable.
- **Dropouts.** The app counts how often each device has disconnected in the last day and week, and marks any that keep dropping.

## Running in the background

Closing the window leaves the app in the menu bar, where it keeps recording connections, disconnections and speed changes. The menu bar icon turns into a warning triangle while there is a problem.

From the menu bar you can:

- show the window
- switch **Start at Login** on or off (it is switched on the first time the app runs)
- switch disconnection notifications on or off

Notifications are sent when a device disconnects, when a device drops out three times within an hour, and when a new hub fault or slow link appears.

The activity log is kept in `~/Library/Application Support/USB Topology/state.json`.

## Exporting

**File > Export as PDF…** (⌘E) saves the whole page as a PDF.

## Installing

1. Download `USB-Topology-<version>.zip` from the [latest release](https://github.com/arashiyama/usb-topology/releases/latest) and unzip it.
2. Move **USB Topology** to your Applications folder and open it.
3. macOS will refuse the first time, because the app is not signed with an Apple Developer ID. Open **System Settings > Privacy & Security**, scroll down to the message about USB Topology and click **Open Anyway**. You only need to do this once.

The app runs on macOS 13 or later, on Apple Silicon and Intel Macs. If you would rather not approve an unsigned download, build it yourself as described below; a locally built copy opens without the warning.

## Building

Requires macOS 13 or later and the Xcode command-line tools.

```sh
./build.sh            # builds build/USB Topology.app
./build.sh --install  # also copies it to ~/Applications
```

The build is universal: one app for both Apple Silicon and Intel Macs.

`./release.sh` builds the app and zips it as `build/USB-Topology-<version>.zip`, ready to attach to a GitHub Release. Set `SIGN_ID` to a Developer ID Application identity and `NOTARY_PROFILE` to a saved `notarytool` profile to have it signed and notarised by Apple; without them the zip is signed ad hoc.

The app is a single Swift file (`main.swift`) that hosts one web page (`index.html`) in a window. There are no dependencies.

### Command-line options

Run the binary inside the app bundle with:

| Option | What it does |
| --- | --- |
| `--dump` | Prints the data the app reads, as JSON, and exits. |
| `--export-pdf <path>` | Writes the page to a PDF without showing a window, then exits. |
| `--status` | Reports whether start at login and notifications are switched on. |

## Limits

- Unless you supply a Developer ID, the build script signs the app ad hoc. An ad hoc build runs on the Mac that built it; on another Mac, Gatekeeper blocks it until you allow it under System Settings > Privacy & Security.
- Because of that signature, macOS may refuse to let the app post its own notifications. When that happens the app posts them through the system script runner instead, and they appear under Script Editor in Notification settings.
- macOS does not report which Thunderbolt enclosure a disk sits in, so the app lists those disks without placing them.
- The log only covers the time the app is running. Changes made while it was closed are noted when it next starts, stamped with the start time because the real time is not known.

## Licence

MIT. See [LICENSE](LICENSE).

## Support

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/W5D52C410W)
