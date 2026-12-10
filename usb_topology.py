#!/usr/bin/env python3
"""USB Topology for Linux and Windows.

Reads the USB tree, serves the same page the Mac app shows (index.html) to your browser from a
small server on this computer, and stays in the tray recording what is plugged in and removed.
Standard library only; there is nothing to install.

    python3 usb_topology.py                 start, and open the page in the default browser
    python3 usb_topology.py --background    start in the tray without opening the page
    python3 usb_topology.py --dump          print the data the page is drawn from, as JSON, and exit
"""
import argparse
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
WINDOWS = sys.platform == "win32"
DEFAULT_PORT = 8732


def dumps(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def tidy_cpu(name):
    name = re.sub(r"\((R|TM|tm)\)|\bCPU\b|@.*$|\b\d+-Core Processor\b|\bProcessor\b", " ", name or "")
    return " ".join(name.split())


# ---------------------------------------------------------------------------------------------
# Linux: everything comes from sysfs, which any user may read.
# ---------------------------------------------------------------------------------------------

USB_DEVICE = re.compile(r"\d+-\d+(\.\d+)*$")   # 1-7, 1-7.2 and so on; interfaces have a colon
GENERIC_NAMES = {"", "system product name", "to be filled by o.e.m.", "default string", "none"}


def read(*parts):
    try:
        with open(os.path.join(*parts), errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def to_int(text, base=10):
    try:
        return int(text, base)
    except (TypeError, ValueError):
        return 0


def unescape(text):
    # udev and /proc/mounts write awkward characters as \x20 or \040.
    text = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), text)
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), text)


_usb_ids = None


def usb_ids():
    """Vendor and product names from the usb.ids list, used when a device reports none itself."""
    global _usb_ids
    if _usb_ids is None:
        _usb_ids = {}
        for path in ("/usr/share/hwdata/usb.ids", "/usr/share/misc/usb.ids", "/var/lib/usbutils/usb.ids"):
            try:
                with open(path, encoding="latin-1") as f:
                    vendor = None
                    for line in f:
                        if line.startswith("C "):       # the device lists end where the class lists begin
                            break
                        m = re.match(r"(\t?)([0-9a-f]{4})\s+(.+)", line)
                        if not m:
                            continue
                        if m.group(1):
                            if vendor:
                                _usb_ids[vendor + ":" + m.group(2)] = m.group(3).strip()
                        else:
                            vendor = m.group(2)
                            _usb_ids[vendor] = m.group(3).strip()
                break
            except OSError:
                continue
    return _usb_ids


def container_id(path):
    """The ID both halves of a USB 3 hub share, from the descriptors the kernel keeps for each device."""
    try:
        with open(os.path.join(path, "bos_descriptors"), "rb") as f:
            raw = f.read()
    except OSError:
        return ""
    i = 5                                   # the capabilities follow a five-byte header
    while i + 3 <= len(raw) and raw[i]:
        if raw[i + 1] == 0x10 and raw[i + 2] == 4 and raw[i] >= 20 and any(raw[i + 4:i + 20]):
            return raw[i + 4:i + 20].hex()
        i += raw[i]
    return ""


def linux_device(path, order):
    """One hub or device, in the shape the page expects, with everything plugged into it."""
    name = os.path.basename(path)
    vid, pid = read(path, "idVendor").lower(), read(path, "idProduct").lower()
    d = {"path": name, "loc": next(order), "vid": to_int(vid, 16), "pid": to_int(pid, 16),
         "cls": to_int(read(path, "bDeviceClass"), 16)}
    product = read(path, "product") or usb_ids().get(vid + ":" + pid, "")
    vendor = read(path, "manufacturer") or usb_ids().get(vid, "")
    serial = read(path, "serial")
    if product:
        d["product"] = product
    if vendor:
        d["vendor"] = vendor
    if serial:
        d["serial"] = serial
    m = re.match(r"(\d+)\.(\d)(\d)?", read(path, "version"))
    if m:
        d["bcd"] = (int(m.group(1)) << 8) | (int(m.group(2)) << 4) | int(m.group(3) or 0)
    try:
        d["speed"] = int(float(read(path, "speed")) * 1e6)     # sysfs gives Mb/s
    except ValueError:
        pass
    ma = to_int(read(path, "bMaxPower").replace("mA", ""))
    if ma:
        d["ma"] = ma
    pair = container_id(path) if d["cls"] == 9 else ""
    if pair:
        d["pair"] = pair
    d["kids"] = linux_children(path, order)
    return d


def linux_children(path, order):
    try:
        names = [n for n in os.listdir(path) if USB_DEVICE.match(n)]
    except OSError:
        names = []
    names.sort(key=lambda n: [int(x) for x in re.split(r"[-.]", n)])
    return [linux_device(os.path.join(path, n), order) for n in names]


def linux_usb_disks(sys_root="/sys", dev_root="/dev", mounts_path="/proc/mounts"):
    """Disks behind USB devices, keyed by the device's path (1-7.2), with their volume names."""
    labels, mounts = {}, {}
    by_label = os.path.join(dev_root, "disk", "by-label")
    try:
        for entry in os.listdir(by_label):
            labels[os.path.basename(os.path.realpath(os.path.join(by_label, entry)))] = unescape(entry)
    except OSError:
        pass
    for line in read(mounts_path).splitlines():
        fields = line.split()
        if len(fields) > 1 and fields[0].startswith("/dev/"):
            mounts.setdefault(os.path.basename(fields[0]), unescape(fields[1]))
    out = {}
    block = os.path.join(sys_root, "block")
    try:
        names = sorted(os.listdir(block))
    except OSError:
        names = []
    for blk in names:
        real = os.path.realpath(os.path.join(block, blk))
        owner = [p for p in real.split(os.sep) if USB_DEVICE.match(p)]
        size = to_int(read(real, "size")) * 512
        if not owner or not size:          # not on USB, or a card reader with no card in it
            continue
        volumes = []
        try:
            parts = sorted(p for p in os.listdir(real) if os.path.exists(os.path.join(real, p, "partition")))
        except OSError:
            parts = []
        for part in parts or [blk]:
            name = labels.get(part) or mounts.get(part)
            if name and name not in volumes:
                volumes.append(name)
        media = " ".join((read(real, "device", "vendor") + " " + read(real, "device", "model")).split())
        out.setdefault(owner[-1], []).append({"bsd": blk, "media": media, "size": size, "volumes": volumes})
    return out


def linux_fast(sys_root="/sys", dev_root="/dev", mounts_path="/proc/mounts"):
    base = os.path.join(sys_root, "bus", "usb", "devices")
    try:
        roots = sorted((n for n in os.listdir(base) if re.match(r"usb\d+$", n)), key=lambda n: int(n[3:]))
    except OSError:
        return None
    # A USB 3 controller shows up as two root hubs, one per speed family. Put both under one
    # controller, as macOS does, so the two halves of a USB 3 hub sit side by side.
    order = iter(range(1, 1 << 30))
    controllers = {}
    for root in roots:
        path = os.path.realpath(os.path.join(base, root))
        c = controllers.setdefault(os.path.dirname(path), {"nums": [], "kids": []})
        c["nums"].append(root[3:])
        c["kids"] += linux_children(path, order)
    buses = []
    for i, (ctrl, c) in enumerate(controllers.items()):
        driver = os.path.basename(os.path.realpath(os.path.join(ctrl, "driver")))
        kind = {"xhci": "xHCI", "ehci": "EHCI", "ohci": "OHCI", "uhci": "UHCI"}.get(re.split(r"[-_]", driver)[0], driver)
        buses.append({"loc": i, "name": "Bus " + " + ".join(c["nums"]),
                      "sub": " · ".join(x for x in (kind, os.path.basename(ctrl)) if x), "kids": c["kids"]})
    return {"usb": {"kids": buses}, "usbDisks": linux_usb_disks(sys_root, dev_root, mounts_path)}


def linux_thunderbolt(sys_root="/sys"):
    """Thunderbolt and USB4 devices, in the shape macOS reports them. Empty if the computer has no Thunderbolt."""
    base = os.path.join(sys_root, "bus", "thunderbolt", "devices")
    router = re.compile(r"\d+-[0-9a-f]+$")
    modes = {"1": "thunderbolt_one", "2": "thunderbolt_two", "3": "thunderbolt_three", "4": "usb_four"}

    def routers(path):
        try:
            return sorted((n for n in os.listdir(path) if router.match(n)), key=lambda n: int(n.split("-")[1], 16))
        except OSError:
            return []

    def device(path):
        name = os.path.basename(path)
        speed = read(path, "rx_speed")
        m = re.match(r"([\d.]+)\s*(.*)", speed)
        lanes = to_int(read(path, "rx_lanes"))
        if m and lanes > 1:
            speed = ("%g %s" % (float(m.group(1)) * lanes, m.group(2))).strip()
        return {"_name": read(path, "device_name") or name, "vendor_name_key": read(path, "vendor_name"),
                "switch_uid_key": read(path, "unique_id") or name, "mode_key": modes.get(read(path, "generation"), ""),
                "receptacle_upstream_ambiguous_tag": {"current_speed_key": speed},
                "_items": [device(os.path.join(path, n)) for n in routers(path)]}

    ports = []
    try:
        domains = sorted(n for n in os.listdir(base) if re.match(r"domain\d+$", n))
    except OSError:
        domains = []
    for domain in domains:
        dpath = os.path.realpath(os.path.join(base, domain))
        for host in routers(dpath):                     # the computer's own router, 0-0
            hpath = os.path.join(dpath, host)
            for n in routers(hpath):
                ports.append({"receptacle_1_tag": {"receptacle_id_key": str(int(n.split("-")[1], 16) & 0xff)},
                              "_items": [device(os.path.join(hpath, n))]})
    return ports


def linux_raid(sys_root="/sys"):
    sets = []
    block = os.path.join(sys_root, "block")
    try:
        names = sorted(n for n in os.listdir(block) if re.match(r"md\d+$", n))
    except OSError:
        names = []
    for md in names:
        try:
            members = sorted(os.listdir(os.path.join(block, md, "slaves")))
        except OSError:
            members = []
        sets.append({"name": md, "bsd": md, "level": read(block, md, "md", "level"),
                     "size": to_int(read(block, md, "size")) * 512, "members": members})
    return sets


def linux_slow():
    return {"tb": linux_thunderbolt(), "raid": linux_raid(), "ext": []}


def linux_host():
    info = {"os": "Linux"}
    name = ""
    for field in ("product_name", "board_name"):
        name = read("/sys/class/dmi/id", field)
        if name.lower() not in GENERIC_NAMES:
            break
        name = ""
    info["name"] = name or read("/sys/firmware/devicetree/base/model").strip("\0") or socket.gethostname()
    m = re.search(r"^(?:model name|Hardware|Model)\s*:\s*(.+)$", read("/proc/cpuinfo"), re.M)
    if m:
        info["chip"] = tidy_cpu(m.group(1))
    m = re.search(r'^PRETTY_NAME="?([^"\n]+)', read("/etc/os-release"), re.M)
    info["model"] = m.group(1) if m else "Linux " + platform.release()
    return info


def linux_notify(title, body):
    tool = shutil.which("notify-send")
    if tool:
        subprocess.run([tool, "-a", "USB Topology", "-i", "drive-removable-media-usb", "--", title, body],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)


# ---------------------------------------------------------------------------------------------
# Windows: the tree is read the way Microsoft's USBView reads it, by asking each hub about
# its ports. No administrator rights are needed.
# ---------------------------------------------------------------------------------------------

if WINDOWS:
    import ctypes
    import struct
    import winreg
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _cfg = ctypes.WinDLL("cfgmgr32")
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _k32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
                                           ctypes.c_void_p, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
    _k32.SetErrorMode(1)        # never show a "no disk in drive" box

    GUID_HOST_CONTROLLER = uuid.UUID("3abf6f2d-71c4-462a-8a92-1e6861e6af27").bytes_le
    GUID_DISK = uuid.UUID("53f56307-b6bf-11d0-94f2-00a0c91efb8b").bytes_le
    IOCTL_ROOT_HUB_NAME = 0x220408       # also IOCTL_USB_GET_NODE_INFORMATION when sent to a hub
    IOCTL_CONNECTION_NAME = 0x220414
    IOCTL_DESCRIPTOR = 0x220410
    IOCTL_DRIVER_KEY = 0x220420
    IOCTL_CONNECTION_INFO_EX = 0x220448
    IOCTL_CONNECTION_INFO_EX_V2 = 0x22045C
    IOCTL_PORT_CONNECTOR = 0x220458
    IOCTL_STORAGE_DEVICE_NUMBER = 0x2D1080
    IOCTL_DISK_GEOMETRY_EX = 0x0700A0
    CM_DRP_DEVICEDESC, CM_DRP_CLASS, CM_DRP_DRIVER, CM_DRP_FRIENDLYNAME = 1, 8, 10, 13
    _descriptor_cache = {}      # strings and power, read from each device once

    def win_open(path, access=0x40000000):
        h = _k32.CreateFileW(path, access, 3, None, 3, 0, None)
        return None if h in (None, wintypes.HANDLE(-1).value) else h

    def win_ioctl(handle, code, data, size):
        buf = ctypes.create_string_buffer(bytes(data), size)
        done = wintypes.DWORD()
        if not _k32.DeviceIoControl(handle, code, buf, size, buf, size, ctypes.byref(done), None):
            return None
        return buf.raw

    def wide(raw, offset=0):
        raw = raw[offset:]
        return raw[:len(raw) & ~1].decode("utf-16-le", "replace").split("\0")[0]

    def win_multi(sizer, getter, *args):
        """Calls one of the Configuration Manager functions that return a list of strings."""
        n = wintypes.ULONG()
        if sizer(ctypes.byref(n), *args) or n.value < 2:
            return []
        buf = ctypes.create_unicode_buffer(n.value)
        if getter(buf, n.value):
            return []
        return [s for s in buf[:n.value].split("\0") if s]

    def win_interfaces(guid, instance=None):
        g = ctypes.create_string_buffer(guid, 16)
        return win_multi(lambda n: _cfg.CM_Get_Device_Interface_List_SizeW(n, g, instance, 0),
                         lambda b, n: _cfg.CM_Get_Device_Interface_ListW(g, instance, b, n, 0))

    def win_locate(instance):
        node = wintypes.DWORD()
        return None if _cfg.CM_Locate_DevNodeW(ctypes.byref(node), ctypes.c_wchar_p(instance), 0) else node.value

    def win_prop(node, prop):
        buf = ctypes.create_unicode_buffer(512)
        n = wintypes.ULONG(ctypes.sizeof(buf))
        if _cfg.CM_Get_DevNode_Registry_PropertyW(node, prop, None, buf, ctypes.byref(n), 0):
            return ""
        return buf.value

    def win_reported_name(node):
        """The product name the device itself gave when it was plugged in (DEVPKEY_Device_BusReportedDeviceDesc)."""
        key = ctypes.create_string_buffer(uuid.UUID("540b947e-8b40-45bc-a8a2-6a0b894cbda2").bytes_le + struct.pack("<I", 4), 20)
        kind, buf = wintypes.ULONG(), ctypes.create_unicode_buffer(512)
        n = wintypes.ULONG(ctypes.sizeof(buf))
        if _cfg.CM_Get_DevNode_PropertyW(node, key, ctypes.byref(kind), buf, ctypes.byref(n), 0) or kind.value != 18:
            return ""
        return buf.value.strip()

    def win_instance(node):
        buf = ctypes.create_unicode_buffer(400)
        return "" if _cfg.CM_Get_Device_IDW(node, buf, 400, 0) else buf.value

    def win_kids(node):
        kid = wintypes.DWORD()
        if _cfg.CM_Get_Child(ctypes.byref(kid), node, 0):
            return
        while True:
            yield kid.value
            if _cfg.CM_Get_Sibling(ctypes.byref(kid), kid.value, 0):
                return

    def win_string(hub, port, index):
        if not index:
            return ""
        request = struct.pack("<IBBHHH", port, 0x80, 6, (3 << 8) | index, 0x0409, 255)
        raw = win_ioctl(hub, IOCTL_DESCRIPTOR, request, 12 + 255)
        if not raw or raw[13] != 3 or raw[12] < 2:
            return ""
        return raw[14:12 + raw[12]].decode("utf-16-le", "replace").strip("\0 ")

    def win_volumes():
        """Drive letters by disk number, for example {3: ["E:"]}."""
        out = {}
        mask = _k32.GetLogicalDrives()
        for i in range(26):
            letter = chr(65 + i) + ":"
            if not mask >> i & 1 or _k32.GetDriveTypeW(letter + "\\") not in (2, 3):     # removable or fixed
                continue
            h = win_open("\\\\.\\" + letter, 0)
            if not h:
                continue
            raw = win_ioctl(h, IOCTL_STORAGE_DEVICE_NUMBER, b"", 12)
            _k32.CloseHandle(h)
            if raw:
                kind, number = struct.unpack_from("<II", raw)
                if kind == 7:       # FILE_DEVICE_DISK
                    out.setdefault(number, []).append(letter)
        return out

    def win_disks(node, volumes, depth=0):
        """Disk drives below a USB device in the device tree."""
        found = []
        for kid in win_kids(node):
            if win_prop(kid, CM_DRP_CLASS).lower() != "diskdrive":
                if depth < 4:
                    found += win_disks(kid, volumes, depth + 1)
                continue
            for path in win_interfaces(GUID_DISK, win_instance(kid)):
                h = win_open(path, 0)
                if not h:
                    continue
                number = win_ioctl(h, IOCTL_STORAGE_DEVICE_NUMBER, b"", 12)
                geometry = win_ioctl(h, IOCTL_DISK_GEOMETRY_EX, b"", 64)
                _k32.CloseHandle(h)
                if not number or not geometry:      # no geometry: a card reader with no card in it
                    continue
                n = struct.unpack_from("<I", number, 4)[0]
                names = []
                for letter in volumes.get(n, []):
                    label = ctypes.create_unicode_buffer(261)
                    _k32.GetVolumeInformationW(letter + "\\", label, 261, None, None, None, None, 0)
                    names.append((letter + " " + label.value).strip())
                media = re.sub(r"\s+(USB|SCSI Disk) Device$", "", win_prop(kid, CM_DRP_FRIENDLYNAME))
                found.append({"bsd": "Disk %d" % n, "media": media,
                              "size": struct.unpack_from("<q", geometry, 24)[0], "volumes": names})
        return found

    def win_path(trail):
        return "%d-%s" % (trail[0], ".".join(map(str, trail[1:])))

    def win_hub(name, trail, drivers, volumes, order, disks, hubs):
        """Every device on a hub's ports, with the hubs and devices below them.

        Also returns the name of the hub's other half, when Windows knows it. A USB 3 hub is two
        hubs in one box, and each port can name the matching port on the other one.
        """
        hub = win_open("\\\\.\\" + name)
        if not hub:
            return [], ""
        hubs[name.lower()] = trail
        kids, other = [], ""
        try:
            info = win_ioctl(hub, IOCTL_ROOT_HUB_NAME, b"", 128)
            for port in range(1, (info[6] if info else 0) + 1):
                companion = win_ioctl(hub, IOCTL_PORT_CONNECTOR, struct.pack("<I", port), 1024)
                companion = (wide(companion, 16).lower(), struct.unpack_from("<H", companion, 14)[0]) if companion else ("", 0)
                if companion[0] and companion[0] != name.lower():
                    other = other or companion[0]
                ci = win_ioctl(hub, IOCTL_CONNECTION_INFO_EX, struct.pack("<I", port), 512)
                if not ci or struct.unpack_from("<I", ci, 31)[0] != 1:      # 1: a device is connected
                    continue
                bcd, cls, _, _, _, vid, pid, _, i_vendor, i_product, i_serial = struct.unpack_from("<HBBBBHHHBBB", ci, 6)
                is_hub = bool(ci[24])
                v2 = win_ioctl(hub, IOCTL_CONNECTION_INFO_EX_V2, struct.pack("<IIII", port, 16, 4, 0), 16)
                flags = struct.unpack_from("<I", v2, 12)[0] if v2 else 0
                speed = 10e9 if flags & 4 else 5e9 if flags & 1 or ci[23] == 3 else (1.5e6, 12e6, 480e6)[min(ci[23], 2)]
                here = trail + [port]
                where = win_path(here)
                d = {"path": where, "loc": next(order), "vid": vid, "pid": pid, "cls": 9 if is_hub else cls,
                     "bcd": bcd, "speed": int(speed)}

                key = win_ioctl(hub, IOCTL_DRIVER_KEY, struct.pack("<I", port), 1024)
                key = wide(key, 8).lower() if key else ""
                node, instance = drivers.get(key, (None, ""))
                cached = _descriptor_cache.get(key) if key else None
                if cached is None:
                    cached = {"product": win_string(hub, port, i_product), "vendor": win_string(hub, port, i_vendor), "ma": 0}
                    config = win_ioctl(hub, IOCTL_DESCRIPTOR, struct.pack("<IBBHHH", port, 0x80, 6, 2 << 8, 0, 9), 12 + 9)
                    if config and config[13] == 2:
                        cached["ma"] = config[20] * (8 if speed >= 5e9 else 2)
                    if key:
                        _descriptor_cache[key] = cached
                # A sleeping device does not answer; Windows remembers what it said when it was plugged in.
                product = cached["product"] or (node and (win_reported_name(node) or win_prop(node, CM_DRP_DEVICEDESC))) or ""
                if product:
                    d["product"] = product
                if cached["vendor"]:
                    d["vendor"] = cached["vendor"]
                if cached["ma"]:
                    d["ma"] = cached["ma"]
                # Windows uses the serial number as the last part of the device's instance ID, and
                # makes up one containing "&" when the device has none it can use.
                if i_serial and instance.count("\\") == 2 and "&" not in instance.rsplit("\\", 1)[1]:
                    d["serial"] = instance.rsplit("\\", 1)[1]

                d["kids"] = []
                if is_hub:
                    below = win_ioctl(hub, IOCTL_CONNECTION_NAME, struct.pack("<I", port), 1024)
                    mate = ""
                    if below and wide(below, 8):
                        d["kids"], mate = win_hub(wide(below, 8), here, drivers, volumes, order, disks, hubs)
                    # Failing that, the port this hub is plugged into may name the port its other half is on.
                    d["mate"] = mate or (companion if companion[0] and companion[1] else None)
                elif node:
                    found = win_disks(node, volumes)
                    if found:
                        disks[where] = found
                kids.append(d)
        finally:
            _k32.CloseHandle(hub)
        return kids, other

    def win_pair(devices, hubs):
        """Gives the two halves of each USB 3 hub the same "pair" value, made from the places they are plugged in."""
        for d in devices:
            mate = d.pop("mate", None)
            if isinstance(mate, tuple):
                mate = win_path(hubs[mate[0]] + [mate[1]]) if mate[0] in hubs else ""
            elif mate:
                mate = win_path(hubs[mate]) if mate in hubs else ""
            if mate and mate != d["path"]:
                d["pair"] = "+".join(sorted([d["path"], mate]))
            win_pair(d["kids"], hubs)

    def win_fast():
        drivers = {}
        for instance in win_multi(lambda n: _cfg.CM_Get_Device_ID_List_SizeW(n, "USB", 0x101),
                                  lambda b, n: _cfg.CM_Get_Device_ID_ListW("USB", b, n, 0x101)):
            node = win_locate(instance)
            key = win_prop(node, CM_DRP_DRIVER).lower() if node else ""
            if key:
                drivers[key] = (node, instance)
        volumes = win_volumes()
        order = iter(range(1, 1 << 30))
        buses, disks = [], {}
        for i, path in enumerate(sorted(win_interfaces(GUID_HOST_CONTROLLER))):
            # \\?\PCI#VEN_8086&DEV_7AE0...#3&11583659&0&A0#{guid} names the device PCI\VEN_8086&DEV_7AE0...\3&11583659&0&A0
            node = win_locate(path[4:].rsplit("#", 1)[0].replace("#", "\\"))
            desc = win_prop(node, CM_DRP_DEVICEDESC) if node else ""
            desc = re.sub(r"\(R\)|\(TM\)|\(Microsoft\)| - [\d.]+\s*$", "", desc)
            desc = re.sub(r"\s*(USB )?([\d.]+ )?eXtensible Host Controller", " xHCI", desc)
            bus = {"loc": i, "name": "Controller %d" % (i + 1), "sub": " ".join(desc.split()), "kids": []}
            h = win_open(path)
            if h:
                root = win_ioctl(h, IOCTL_ROOT_HUB_NAME, b"", 1024)
                _k32.CloseHandle(h)
                if root and wide(root, 4):
                    hubs = {}
                    bus["kids"], _ = win_hub(wide(root, 4), [i + 1], drivers, volumes, order, disks, hubs)
                    win_pair(bus["kids"], hubs)
            buses.append(bus)
        return {"usb": {"kids": buses}, "usbDisks": disks}

    def win_slow():
        # Windows has no general way to list Thunderbolt devices, and "tb": None tells the page so.
        return {"tb": None, "raid": [], "ext": []}

    def win_host():
        def value(key, name):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                    return str(winreg.QueryValueEx(k, name)[0]).strip()
            except OSError:
                return ""
        info = {"os": "Windows", "model": "Windows " + platform.release()}
        bios = r"HARDWARE\DESCRIPTION\System\BIOS"
        name = value(bios, "SystemProductName")
        if name.lower() in GENERIC_NAMES:
            name = value(bios, "BaseBoardProduct")
        info["name"] = name if name.lower() not in GENERIC_NAMES else socket.gethostname()
        chip = tidy_cpu(value(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString"))
        if chip:
            info["chip"] = chip
        return info

    TOAST = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName('text')
$null = $text.Item(0).AppendChild($xml.CreateTextNode($env:USB_TOPOLOGY_TITLE))
$null = $text.Item(1).AppendChild($xml.CreateTextNode($env:USB_TOPOLOGY_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""

    def win_notify(title, body):
        # Windows only lets a registered app post a toast, so borrow PowerShell's registration.
        # The text travels in the environment, never in the script.
        env = dict(os.environ, USB_TOPOLOGY_TITLE=title, USB_TOPOLOGY_BODY=body)
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", TOAST], env=env,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, creationflags=0x08000000)


if WINDOWS:
    read_fast, read_slow, read_host, send_notification = win_fast, win_slow, win_host, win_notify
else:
    read_fast, read_slow, read_host, send_notification = linux_fast, linux_slow, linux_host, linux_notify


# ---------------------------------------------------------------------------------------------
# Watching in the background. The page works these things out for itself when it draws; the
# same rules are repeated here so that changes are logged, and notifications raised, while no
# page is open. Keep examine() in step with build() in index.html.
# ---------------------------------------------------------------------------------------------

TB_MODES = {"thunderbolt_one": "Thunderbolt 1", "thunderbolt_two": "Thunderbolt 2", "thunderbolt_three": "Thunderbolt 3",
            "thunderbolt_four": "Thunderbolt 4", "usb_four": "USB4"}


def speed_label(bps):
    if not bps:
        return ""
    return "%g Gb/s" % round(bps / 1e9, 1) if bps >= 1e9 else "%g Mb/s" % round(bps / 1e6, 1)


def examine(fast):
    """Finds what is connected and what is wrong with it: (snapshot, problems, status line)."""
    disks = fast.get("usbDisks") or {}
    is_hub = lambda n: n.get("cls") == 9
    bps = lambda n: n.get("speed") or 0
    kids = lambda n: n.get("kids") or []
    name = lambda n: (n.get("product") or n.get("entry") or "Unnamed device").strip()
    place = lambda n: n.get("path") or "0x%08x" % (n.get("loc") or 0)

    def below(n):
        for k in kids(n):
            yield k
            yield from below(k)

    buses = [(b.get("name") or "Bus 0x%02x" % ((b.get("loc") or 0) >> 24 & 255), b) for b in kids(fast.get("usb") or {})]
    ss_pairs = {n["pair"] for _, b in buses for n in below(b) if n.get("pair") and is_hub(n) and bps(n) >= 5e9}
    faults, slows, paired, ss_hubs = [], [], set(), [0]

    # A USB 3 hub is two hubs in one box. Pair every SuperSpeed hub with a USB 2.0 hub beside it;
    # one left unpaired has lost its USB 2.0 side.
    def check(ss_side, hs_side, bus, upstream):
        pool = [n for n in hs_side if is_hub(n) and bps(n) < 5e9]
        for s in [n for n in ss_side if is_hub(n) and bps(n) >= 5e9]:
            ss_hubs[0] += 1
            pair = s.get("pair")
            if pair:
                free = lambda h: not h.get("pair") and (h.get("bcd") or 0) >= 0x210
            else:
                free = lambda h: not (h.get("pair") and h["pair"] in ss_pairs)
            same_maker = lambda h: free(h) and (h.get("vid") or 0) == (s.get("vid") or 0)
            tests = (lambda h: pair and h.get("pair") == pair,
                     lambda h: same_maker(h) and h.get("serial") and h.get("serial") == s.get("serial"),
                     same_maker, free)
            mate = next((h for test in tests for h in pool if test(h)), None)
            if mate is not None:
                pool = [h for h in pool if h is not mate]
                paired.add(id(mate))
            elif not upstream:
                faults.append((s, bus))
            check(kids(s), kids(mate) if mate is not None else [], bus, upstream or mate is None)

    # Links that look slower than the hardware can manage.
    def scan(n, bus, under_slow_hub):
        here = False
        if bps(n) and bps(n) < 5e9 and not under_slow_hub:
            bcd = n.get("bcd") or 0
            if is_hub(n) and bcd >= 0x210 and id(n) not in paired:
                here = True
            if here or (not is_hub(n) and (bcd >= 0x300 or (bcd >= 0x210 and disks.get(place(n))))):
                slows.append((n, bus))
        for k in kids(n):
            scan(k, bus, under_slow_hub or here)

    snapshot = {}
    for bus, b in buses:
        check(kids(b), kids(b), bus, False)
        for k in kids(b):
            scan(k, bus, False)
        for n in below(b):
            key = "%s %04x:%04x" % (place(n), n.get("vid") or 0, n.get("pid") or 0)
            snapshot[key] = {"name": name(n), "where": bus + " · " + place(n), "speed": speed_label(bps(n))}

    problems = {}
    for n, bus in faults:
        problems["fault " + place(n)] = ("USB 2.0 side missing", "%s on %s (%s). USB 2.0 devices plugged into it will not be detected." % (name(n), bus, place(n)))
    for n, bus in slows:
        problems["slow " + place(n)] = ("Possibly running slow", "%s on %s (%s) is linked slower than it looks able to run." % (name(n), bus, place(n)))
    count = len(faults) + len(slows)
    if count:
        first = "USB 2.0 side missing on " + name(faults[0][0]) if faults else name(slows[0][0]) + " possibly running slow"
        status = "%d problem%s: %s" % (count, "" if count == 1 else "s", first if len(first) <= 60 else first[:59] + "…")
    else:
        status = "Every USB 3 hub shows its USB 2.0 side" if ss_hubs[0] else "No problems found"
    return snapshot, problems, status


def thunderbolt_snapshot(ports):
    snapshot = {}

    def walk(d, port):
        up = d.get("receptacle_upstream_ambiguous_tag") or {}
        mode = d.get("mode_key") or ""
        label = d.get("_name") or d.get("device_name_key") or "Thunderbolt device"
        speed = " · ".join(x for x in (up.get("current_speed_key"), TB_MODES.get(mode, mode.replace("_", " "))) if x)
        snapshot[d.get("switch_uid_key") or d.get("_name")] = {"name": label, "where": port, "speed": speed}
        for k in d.get("_items") or []:
            walk(k, port)

    for p in ports or []:
        for d in p.get("_items") or []:
            walk(d, "Thunderbolt port " + ((p.get("receptacle_1_tag") or {}).get("receptacle_id_key") or "?"))
    return snapshot


def data_dir():
    if WINDOWS:
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "USB Topology")
    return os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "usb-topology")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else default
    except (OSError, ValueError):
        return default


def save_json(path, value):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(value, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


class App:
    """Reads the hardware every two seconds, keeps the activity log and decides what to announce."""

    def __init__(self, url="", notifications=True, folder=None):
        folder = folder or data_dir()
        self.url = url
        self.token = secrets.token_urlsafe(24)
        self.notifications = notifications
        self.state_path = os.path.join(folder, "state.json")          # the log, so it survives quitting
        self.settings_path = os.path.join(folder, "settings.json")
        saved = load_json(self.state_path, {})
        self.log = saved.get("log") if isinstance(saved.get("log"), list) else []
        self.snap = saved.get("snap") if isinstance(saved.get("snap"), dict) else {}
        self.settings = dict({"notifyDisconnects": True}, **load_json(self.settings_path, {}))
        self.lock = threading.RLock()
        self.host = read_host()
        self.fast = self.slow = None
        self.rev = 0                    # goes up whenever the log changes, so the page knows to fetch it
        self.seen = set()               # which parts have been compared since this launch
        self.known_problems = None      # problems already announced
        self.problems = 0
        self.status = "Reading USB buses…"
        self.quiet_until = 0.0
        self.stopping = threading.Event()
        self.on_change = lambda: None   # the tray icon hooks in here
        self.show_notification = None   # and here, if it can raise notifications itself

    # ----- the log -----

    def track(self, part, current, label):
        """Compares what is connected now with what was connected last time and logs the differences."""
        previous, away, t, events = self.snap.get(part), part not in self.seen, int(time.time() * 1000), []
        self.seen.add(part)
        if previous is None:
            events.append({"t": t, "type": "start", "name": "Logging started with %d %s present" % (len(current), label)})
        else:
            for k, now in current.items():
                was = previous.get(k)
                if not was:
                    events.append({"t": t, "type": "in", "k": k, "name": now["name"], "where": now["where"], "detail": now["speed"], "away": away})
                elif was.get("speed") != now["speed"]:
                    events.append({"t": t, "type": "speed", "k": k, "name": now["name"], "where": now["where"],
                                   "detail": "%s → %s" % (was.get("speed"), now["speed"]), "away": away})
            for k, was in previous.items():
                if k not in current:
                    events.append({"t": t, "type": "out", "k": k, "name": was.get("name"), "where": was.get("where"), "detail": "", "away": away})
        self.snap[part] = current
        if events:
            self.log = (self.log + events)[-1000:]
            self.rev += 1
            save_json(self.state_path, {"log": self.log, "snap": self.snap})
        return events

    def announce(self, events, what):
        """Raises notifications for disconnections seen while the app was running."""
        outs = [e for e in events if e["type"] == "out" and not e["away"]]
        if len(outs) == 1:
            self.notify("disconnect", "%s device disconnected" % what, "%s (%s)" % (outs[0]["name"], outs[0]["where"]))
        elif outs:
            self.notify("disconnect", "%d %s devices disconnected" % (len(outs), what), ", ".join(str(e["name"]) for e in outs))
        hour_ago = time.time() * 1000 - 3600e3
        for e in outs:
            n = sum(1 for x in self.log if x.get("type") == "out" and x.get("t", 0) >= hour_ago and (x.get("k") or x.get("name")) == e["k"])
            if n == 3:
                self.notify("dropout", "Device keeps dropping out", "%s has disconnected 3 times in the last hour (%s)" % (e["name"], e["where"]))

    def clear_log(self):
        with self.lock:
            self.log = []
            self.rev += 1
            save_json(self.state_path, {"log": self.log, "snap": self.snap})

    # ----- notifications and settings -----

    def notify(self, kind, title, body):
        if not self.notifications or time.time() < self.quiet_until:
            return
        if kind == "disconnect" and not self.settings.get("notifyDisconnects"):
            return

        def send():
            try:
                if not (self.show_notification and self.show_notification(title, body)):
                    send_notification(title, body)
            except Exception:       # a notification that cannot be shown is not worth stopping for
                pass
        threading.Thread(target=send, daemon=True).start()

    def toggle(self, name):
        with self.lock:
            self.settings[name] = not self.settings.get(name)
            save_json(self.settings_path, self.settings)

    def show(self):
        webbrowser.open(self.url)

    # ----- reading the hardware -----

    def update(self, fast, slow):
        with self.lock:
            if slow is not None:
                self.slow = slow
            if fast is None:
                return
            self.fast = fast
            snapshot, problems, status = examine(fast)
            self.announce(self.track("usb", snapshot, "USB devices and hubs"), "USB")
            # Notify when a problem appears, not on every pass while it persists.
            if self.known_problems is not None:
                for k, (title, body) in problems.items():
                    if k not in self.known_problems:
                        self.notify("health", title, body)
            self.known_problems = problems
            changed = (self.problems, self.status) != (len(problems), status)
            self.problems, self.status = len(problems), status
            ports = (self.slow or {}).get("tb")
            if ports or "tb" in self.snap:
                self.announce(self.track("tb", thunderbolt_snapshot(ports), "Thunderbolt devices"), "Thunderbolt")
        if changed:
            self.on_change()

    def watch(self):
        """The USB tree is read every two seconds and the slower details every ten."""
        slow_at = last = 0.0
        while not self.stopping.is_set():
            now = time.time()
            if last and now - last > 15:        # the computer slept; devices drop and return as it wakes
                self.quiet_until = now + 20
            last = now
            try:
                slow = None
                if not slow_at or time.monotonic() - slow_at >= 10:
                    slow, slow_at = read_slow(), time.monotonic()
                self.update(read_fast(), slow)
            except Exception:
                traceback.print_exc()
            self.stopping.wait(2)

    def data(self):
        with self.lock:
            return {"fast": self.fast, "slow": self.slow, "host": self.host, "rev": self.rev}


# ---------------------------------------------------------------------------------------------
# Start at login
# ---------------------------------------------------------------------------------------------

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def login_command():
    program = sys.executable
    if WINDOWS:     # pythonw runs without a console window
        windowless = os.path.join(os.path.dirname(program), "pythonw.exe")
        program = windowless if os.path.exists(windowless) else program
    return '"%s" "%s" --background' % (program, os.path.abspath(__file__))


def login_file():
    return os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "autostart", "usb-topology.desktop")


def login_enabled():
    if not WINDOWS:
        return os.path.exists(login_file())
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "USB Topology")
        return True
    except OSError:
        return False


def set_login(on):
    try:
        if WINDOWS:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                if on:
                    winreg.SetValueEx(k, "USB Topology", 0, winreg.REG_SZ, login_command())
                else:
                    winreg.DeleteValue(k, "USB Topology")
        elif on:
            os.makedirs(os.path.dirname(login_file()), exist_ok=True)
            with open(login_file(), "w", encoding="utf-8") as f:
                f.write("[Desktop Entry]\nType=Application\nName=USB Topology\nComment=Watches USB devices\nExec=%s\nTerminal=false\n" % login_command())
        else:
            os.remove(login_file())
    except OSError:
        pass


# ---------------------------------------------------------------------------------------------
# The tray icon. Its menu matches the Mac app's menu bar item.
# ---------------------------------------------------------------------------------------------

def icon_pixels(size, warn):
    """Draws the icon: a small tree of devices on blue, or an exclamation mark on red. Returns (r, g, b, a) per pixel."""
    def near(px, py, ax, ay, bx, by):       # distance from a point to a line
        dx, dy = bx - ax, by - ay
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy or 1)))
        return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5

    if warn:
        colour, strokes = (194, 54, 43), [(0.5, 0.2, 0.5, 0.56, 0.075), (0.5, 0.775, 0.5, 0.775, 0.085)]
    else:
        colour, strokes = (22, 104, 199), [(0.27, 0.5, 0.5, 0.5, 0.035), (0.5, 0.24, 0.5, 0.76, 0.035), (0.27, 0.5, 0.27, 0.5, 0.11)]
        for y in (0.24, 0.5, 0.76):
            strokes += [(0.5, y, 0.73, y, 0.035), (0.73, y, 0.73, y, 0.085)]
    pixels, n = [], 3       # each pixel is sampled three times each way, to smooth the edges
    for y in range(size):
        for x in range(size):
            card = mark = 0
            for sy in range(n):
                for sx in range(n):
                    px, py = (x + (sx + 0.5) / n) / size, (y + (sy + 0.5) / n) / size
                    if near(px, py, 0.24, min(max(py, 0.24), 0.76), 0.76, min(max(py, 0.24), 0.76)) <= 0.22:     # a rounded square
                        card += 1
                        mark += any(near(px, py, ax, ay, bx, by) <= r for ax, ay, bx, by, r in strokes)
            white = mark / card if card else 0
            pixels.append(tuple(int(c + (255 - c) * white) for c in colour) + (255 * card // (n * n),))
    return pixels


def menu_items(app):
    """(label, action, ticked): no action means a greyed line, and None is a separator."""
    return [(app.status, None, None), None,
            ("Show USB Topology", app.show, None), None,
            ("Start at Login", lambda: set_login(not login_enabled()), login_enabled()),
            ("Notify When Devices Disconnect", lambda: app.toggle("notifyDisconnects"), bool(app.settings.get("notifyDisconnects"))), None,
            ("Quit USB Topology", "quit", None)]


class NoTray:
    """Used when there is nowhere to put an icon. The app keeps watching until it is stopped."""

    def __init__(self, app):
        self.app = app

    def run(self):
        try:
            while not self.app.stopping.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass


if WINDOWS:
    class Tray:
        """A notification area icon, made with the plain Win32 calls."""
        WM_TRAY, WM_REFRESH, WM_NOTE = 0x8001, 0x8002, 0x8003

        def __init__(self, app):
            self.app, self.notes, self.hwnd = app, [], None
            u, s = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("shell32", use_last_error=True)
            H, W, L = wintypes.HANDLE, wintypes.WPARAM, wintypes.LPARAM
            self.WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, W, L)

            class WNDCLASS(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", self.WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                            ("hInstance", H), ("hIcon", H), ("hCursor", H), ("hbrBackground", H),
                            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

            class NOTIFYICONDATA(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                            ("uCallbackMessage", wintypes.UINT), ("hIcon", H), ("szTip", wintypes.WCHAR * 128),
                            ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
                            ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                            ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", H)]

            self.WNDCLASS, self.NOTIFYICONDATA = WNDCLASS, NOTIFYICONDATA
            for fn, result, args in (
                    (u.DefWindowProcW, ctypes.c_ssize_t, [wintypes.HWND, wintypes.UINT, W, L]),
                    (u.RegisterClassW, wintypes.ATOM, [ctypes.POINTER(WNDCLASS)]),
                    (u.CreateWindowExW, wintypes.HWND, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD] + [ctypes.c_int] * 4 + [wintypes.HWND, H, H, ctypes.c_void_p]),
                    (u.DestroyWindow, wintypes.BOOL, [wintypes.HWND]),
                    (u.PostMessageW, wintypes.BOOL, [wintypes.HWND, wintypes.UINT, W, L]),
                    (u.GetMessageW, wintypes.BOOL, [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]),
                    (u.TranslateMessage, wintypes.BOOL, [ctypes.POINTER(wintypes.MSG)]),
                    (u.DispatchMessageW, ctypes.c_ssize_t, [ctypes.POINTER(wintypes.MSG)]),
                    (u.PostQuitMessage, None, [ctypes.c_int]),
                    (u.SetTimer, ctypes.c_size_t, [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]),
                    (u.RegisterWindowMessageW, wintypes.UINT, [wintypes.LPCWSTR]),
                    (u.CreatePopupMenu, H, []),
                    (u.AppendMenuW, wintypes.BOOL, [H, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]),
                    (u.TrackPopupMenu, wintypes.BOOL, [H, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, ctypes.c_void_p]),
                    (u.DestroyMenu, wintypes.BOOL, [H]),
                    (u.SetForegroundWindow, wintypes.BOOL, [wintypes.HWND]),
                    (u.GetCursorPos, wintypes.BOOL, [ctypes.POINTER(wintypes.POINT)]),
                    (u.CreateIconFromResourceEx, H, [ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT]),
                    (s.Shell_NotifyIconW, wintypes.BOOL, [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATA)]),
                    (_k32.GetModuleHandleW, H, [wintypes.LPCWSTR])):
                fn.restype, fn.argtypes = result, args
            self.u, self.s = u, s
            self.icons = [self.icon(False), self.icon(True)]
            app.on_change = lambda: self.hwnd and u.PostMessageW(self.hwnd, self.WM_REFRESH, 0, 0)
            app.show_notification = self.notify

        def icon(self, warn, size=32):
            pixels = icon_pixels(size, warn)
            rows = [pixels[y * size:(y + 1) * size] for y in range(size)]
            image = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, 0, 0, 0, 0, 0)
            image += b"".join(bytes((b, g, r, a)) for row in reversed(rows) for r, g, b, a in row)     # bottom row first
            image += bytes(size * ((size + 31) // 32 * 4))                                              # the unused mask
            return self.u.CreateIconFromResourceEx(image, len(image), True, 0x00030000, size, size, 0)

        def data(self, flags):
            d = self.NOTIFYICONDATA()
            d.cbSize, d.hWnd, d.uID, d.uFlags, d.uCallbackMessage = ctypes.sizeof(d), self.hwnd, 1, flags, self.WM_TRAY
            d.hIcon = self.icons[1 if self.app.problems else 0]
            d.szTip = ("USB Topology: " + self.app.status)[:127]
            return d

        def notify(self, title, body):
            if not self.hwnd:
                return False
            self.notes.append((title, body))
            return bool(self.u.PostMessageW(self.hwnd, self.WM_NOTE, 0, 0))

        def menu(self):
            items = menu_items(self.app)
            menu = self.u.CreatePopupMenu()
            for i, item in enumerate(items):
                if item is None:
                    self.u.AppendMenuW(menu, 0x800, 0, None)                    # a separator
                else:
                    self.u.AppendMenuW(menu, (0 if item[1] else 1) | (8 if item[2] else 0), i + 1, item[0])     # 1 greyed, 8 ticked
            at = wintypes.POINT()
            self.u.GetCursorPos(ctypes.byref(at))
            self.u.SetForegroundWindow(self.hwnd)       # without this the menu does not close when you click away
            choice = self.u.TrackPopupMenu(menu, 0x0180, at.x, at.y, 0, self.hwnd, None)        # return the choice, do not send it
            self.u.DestroyMenu(menu)
            action = items[choice - 1][1] if choice else None
            if action == "quit":
                self.u.DestroyWindow(self.hwnd)
            elif action:
                action()

        def proc(self, hwnd, msg, wparam, lparam):
            try:
                if msg == self.WM_TRAY and lparam in (0x0202, 0x0405):          # a click on the icon, or on a notification
                    self.app.show()
                elif msg == self.WM_TRAY and lparam == 0x0205:                  # right button
                    self.menu()
                elif msg == self.WM_REFRESH:
                    self.s.Shell_NotifyIconW(1, ctypes.byref(self.data(0x7)))
                elif msg == self.WM_NOTE:
                    while self.notes:
                        d = self.data(0x17)                                     # message, icon, tip and a notification
                        d.szInfoTitle, d.szInfo = self.notes[0][0][:63], self.notes[0][1][:255]
                        del self.notes[0]
                        d.dwInfoFlags = 0x2 if self.app.problems else 0x1       # warning or information
                        self.s.Shell_NotifyIconW(1, ctypes.byref(d))
                elif msg == self.taskbar_created:                               # Explorer restarted
                    self.s.Shell_NotifyIconW(0, ctypes.byref(self.data(0x7)))
                elif msg == 0x0113 and self.app.stopping.is_set():              # the timer: Ctrl+C was pressed
                    self.u.DestroyWindow(hwnd)
                elif msg == 0x0002:                                             # the window is going
                    self.s.Shell_NotifyIconW(2, ctypes.byref(self.data(0)))
                    self.u.PostQuitMessage(0)
            except Exception:
                traceback.print_exc()
            return self.u.DefWindowProcW(hwnd, msg, wparam, lparam)

        def run(self):
            self.callback = self.WNDPROC(self.proc)        # kept, or Windows would call into freed memory
            cls = self.WNDCLASS()
            cls.lpfnWndProc, cls.hInstance, cls.lpszClassName = self.callback, _k32.GetModuleHandleW(None), "USBTopologyTray"
            self.taskbar_created = self.u.RegisterWindowMessageW("TaskbarCreated")
            if not self.u.RegisterClassW(ctypes.byref(cls)):
                raise OSError("no window class")
            self.hwnd = self.u.CreateWindowExW(0, cls.lpszClassName, "USB Topology", 0, 0, 0, 0, 0, None, None, cls.hInstance, None)
            if not self.hwnd or not self.s.Shell_NotifyIconW(0, ctypes.byref(self.data(0x7))):
                raise OSError("no notification area")
            # Python only notices Ctrl+C between its own instructions, so wake it twice a second.
            signal.signal(signal.SIGINT, lambda *_: self.app.stopping.set())
            self.u.SetTimer(self.hwnd, 1, 500, None)
            msg = wintypes.MSG()
            while self.u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                self.u.TranslateMessage(ctypes.byref(msg))
                self.u.DispatchMessageW(ctypes.byref(msg))
else:
    ITEM_XML = """<node><interface name="org.kde.StatusNotifierItem">
      <property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
      <property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
      <property name="IconName" type="s" access="read"/><property name="IconPixmap" type="a(iiay)" access="read"/>
      <property name="ToolTip" type="(sa(iiay)ss)" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
      <property name="Menu" type="o" access="read"/>
      <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
      <method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
      <method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
      <method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
      <signal name="NewIcon"/><signal name="NewToolTip"/><signal name="NewTitle"/><signal name="NewStatus"><arg type="s"/></signal>
    </interface></node>"""
    MENU_XML = """<node><interface name="com.canonical.dbusmenu">
      <property name="Version" type="u" access="read"/><property name="Status" type="s" access="read"/>
      <property name="TextDirection" type="s" access="read"/><property name="IconThemePath" type="as" access="read"/>
      <method name="GetLayout"><arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
        <arg type="u" direction="out"/><arg type="(ia{sv}av)" direction="out"/></method>
      <method name="GetGroupProperties"><arg type="ai" direction="in"/><arg type="as" direction="in"/><arg type="a(ia{sv})" direction="out"/></method>
      <method name="GetProperty"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="out"/></method>
      <method name="Event"><arg type="i" direction="in"/><arg type="s" direction="in"/><arg type="v" direction="in"/><arg type="u" direction="in"/></method>
      <method name="EventGroup"><arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/></method>
      <method name="AboutToShow"><arg type="i" direction="in"/><arg type="b" direction="out"/></method>
      <method name="AboutToShowGroup"><arg type="ai" direction="in"/><arg type="ai" direction="out"/><arg type="ai" direction="out"/></method>
      <signal name="LayoutUpdated"><arg type="u"/><arg type="i"/></signal>
      <signal name="ItemsPropertiesUpdated"><arg type="a(ia{sv})"/><arg type="a(ias)"/></signal>
      <signal name="ItemActivationRequested"><arg type="i"/><arg type="u"/></signal>
    </interface></node>"""

    class Tray:
        """A tray icon for KDE, GNOME (with the AppIndicator extension, as on Ubuntu), Xfce and the rest.

        It speaks the StatusNotifierItem protocol on the session bus through PyGObject, which desktops
        already have installed; the constructor raises if it is missing and the app runs without an icon.
        """
        ITEM, MENU, WATCHER = "org.kde.StatusNotifierItem", "com.canonical.dbusmenu", "org.kde.StatusNotifierWatcher"

        def __init__(self, app):
            from gi.repository import Gio, GLib
            self.app, self.Gio, self.GLib, self.revision = app, Gio, GLib, 1
            self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.loop = GLib.MainLoop()
            self.icons = [self.icon(False), self.icon(True)]
            item, menu = Gio.DBusNodeInfo.new_for_xml(ITEM_XML).interfaces[0], Gio.DBusNodeInfo.new_for_xml(MENU_XML).interfaces[0]
            self.bus.register_object("/StatusNotifierItem", item, self.item_call, self.item_property, None)
            self.bus.register_object("/MenuBar", menu, self.menu_call, self.menu_property, None)
            self.name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
            Gio.bus_own_name_on_connection(self.bus, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
            # Register with whatever draws the tray, again each time one appears.
            Gio.bus_watch_name_on_connection(self.bus, self.WATCHER, Gio.BusNameWatcherFlags.NONE, self.register, None)
            app.on_change = lambda: GLib.idle_add(self.refresh)

        def icon(self, warn, size=32):
            return (size, size, b"".join(bytes((a, r, g, b)) for r, g, b, a in icon_pixels(size, warn)))

        def register(self, *_):
            self.bus.call(self.WATCHER, "/StatusNotifierWatcher", self.WATCHER, "RegisterStatusNotifierItem",
                          self.GLib.Variant("(s)", (self.name,)), None, self.Gio.DBusCallFlags.NONE, -1, None, None, None)

        def signal(self, path, interface, name, value=None):
            self.bus.emit_signal(None, path, interface, name, value)

        def refresh(self):
            self.revision += 1
            for name in ("NewIcon", "NewToolTip"):
                self.signal("/StatusNotifierItem", self.ITEM, name)
            self.signal("/MenuBar", self.MENU, "LayoutUpdated", self.GLib.Variant("(ui)", (self.revision, 0)))
            return False

        def item_property(self, bus, sender, path, interface, name):
            V = self.GLib.Variant
            if name == "IconPixmap":
                return V("a(iiay)", [self.icons[1 if self.app.problems else 0]])
            if name == "ToolTip":
                return V("(sa(iiay)ss)", ("", [], "USB Topology", self.app.status))
            if name == "Menu":
                return V("o", "/MenuBar")
            if name == "ItemIsMenu":
                return V("b", False)
            return V("s", {"Category": "Hardware", "Id": "usb-topology", "Title": "USB Topology", "Status": "Active"}.get(name, ""))

        def item_call(self, bus, sender, path, interface, method, args, invocation):
            if method == "Activate":
                self.app.show()
            invocation.return_value(None)

        def menu_property(self, bus, sender, path, interface, name):
            V = self.GLib.Variant
            return {"Version": V("u", 3), "Status": V("s", "normal"), "TextDirection": V("s", "ltr"), "IconThemePath": V("as", [])}[name]

        def entry(self, item):
            V = self.GLib.Variant
            if item is None:
                return {"type": V("s", "separator")}
            props = {"label": V("s", item[0]), "enabled": V("b", bool(item[1]))}
            if item[2] is not None:
                props.update({"toggle-type": V("s", "checkmark"), "toggle-state": V("i", int(item[2]))})
            return props

        def menu_call(self, bus, sender, path, interface, method, args, invocation):
            V, items = self.GLib.Variant, menu_items(self.app)
            args = args.unpack()
            if method == "GetLayout":
                rows = [V("(ia{sv}av)", (i + 1, self.entry(item), [])) for i, item in enumerate(items)] if args[0] == 0 else []
                invocation.return_value(V("(u(ia{sv}av))", (self.revision, (args[0], {"children-display": V("s", "submenu")} if args[0] == 0 else {}, rows))))
            elif method == "GetGroupProperties":
                wanted = args[0] or range(1, len(items) + 1)
                invocation.return_value(V("(a(ia{sv}))", ([(i, self.entry(items[i - 1])) for i in wanted if 0 < i <= len(items)],)))
            elif method == "GetProperty":
                props = self.entry(items[args[0] - 1]) if 0 < args[0] <= len(items) else {}
                invocation.return_value(V("(v)", (props.get(args[1], V("s", "")),)))
            elif method in ("Event", "EventGroup"):
                for i, event in ([args[:2]] if method == "Event" else [e[:2] for e in args[0]]):
                    action = items[i - 1][1] if event == "clicked" and 0 < i <= len(items) and items[i - 1] else None
                    if action == "quit":
                        self.loop.quit()
                    elif action:
                        action()
                        self.refresh()
                invocation.return_value(V("(ai)", ([],)) if method == "EventGroup" else None)
            elif method == "AboutToShow":
                invocation.return_value(V("(b)", (False,)))
            else:
                invocation.return_value(V("(aiai)", ([], [])))

        def run(self):
            self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGINT, self.loop.quit)
            self.GLib.unix_signal_add(self.GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.loop.quit)
            self.loop.run()


# ---------------------------------------------------------------------------------------------
# The local server the page talks to
# ---------------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    app = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, code, body=b"", kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def local(self):
        # Only this computer's own browser may talk to the server: the Host check stops DNS
        # rebinding, and the token (which other sites cannot read) stops cross-site requests.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost")

    def allowed(self):
        return self.local() and secrets.compare_digest(self.headers.get("X-USB-Topology") or "", self.app.token)

    def do_GET(self):
        if not self.local():
            return self.reply(403)
        if self.path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                    page = f.read()
            except OSError:
                return self.reply(500, b"index.html must sit beside usb_topology.py", "text/plain")
            page = page.replace("</head>", "<script>window.USB_TOPOLOGY_TOKEN = %s;</script>\n</head>" % json.dumps(self.app.token), 1)
            return self.reply(200, page.encode("utf-8"), "text/html")
        if self.path == "/api/data" and self.allowed():
            return self.reply(200, dumps(self.app.data()).encode("utf-8"))
        if self.path == "/api/log" and self.allowed():
            with self.app.lock:
                return self.reply(200, dumps(self.app.log).encode("utf-8"))
        self.reply(404)

    def do_POST(self):
        self.rfile.read(min(to_int(self.headers.get("Content-Length")), 1 << 16))
        if not self.allowed():
            return self.reply(403)
        if self.path != "/api/clear":
            return self.reply(404)
        self.app.clear_log()
        self.reply(204)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows would otherwise let a second copy listen on the same port alongside the first.
    allow_reuse_address = not WINDOWS


def say(text):
    if sys.stdout:          # there is none under pythonw
        print(text, flush=True)


def already_running(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return b"USB_TOPOLOGY_TOKEN" in r.read()
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description="Draws the live USB topology in your browser, and keeps watching from the tray for hubs and cables that misbehave.")
    parser.add_argument("--dump", action="store_true", help="print the data the page is drawn from, as JSON, and exit")
    parser.add_argument("--status", action="store_true", help="report whether start at login and notifications are switched on, and exit")
    parser.add_argument("--background", action="store_true", help="start in the tray without opening the page (used by start at login)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port to serve the page on (default %d)" % DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="the same as --background")
    parser.add_argument("--no-tray", action="store_true", help="do not show a tray icon")
    parser.add_argument("--no-notify", action="store_true", help="do not raise desktop notifications")
    args = parser.parse_args()

    if args.dump:
        sys.stdout.reconfigure(encoding="utf-8")
        print('{"fast":%s,"slow":%s,"host":%s}' % (dumps(read_fast()), dumps(read_slow()), dumps(read_host())))
        return 0
    if args.status:
        settings = load_json(os.path.join(data_dir(), "settings.json"), {})
        print("start at login: %s" % ("enabled" if login_enabled() else "not registered"))
        print("disconnection notifications: %s" % ("on" if settings.get("notifyDisconnects", True) else "off"))
        return 0

    url = "http://127.0.0.1:%d/" % args.port
    quiet = args.background or args.no_browser
    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError as e:
        if already_running(url):            # opening the app twice shows the one that is running
            if not quiet:
                webbrowser.open(url)
            return 0
        say("Could not listen on port %d (%s). Pick another with --port." % (args.port, e.strerror or e))
        return 1
    app = Handler.app = App(url, notifications=not args.no_notify)
    tray = None
    if not args.no_tray:
        try:
            tray = Tray(app)
        except Exception as e:
            say("No tray icon (%s); still watching in the background." % (str(e).splitlines() or [type(e).__name__])[0])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=app.watch, daemon=True).start()
    say("USB Topology is at %s  (Ctrl+C to stop)" % url)
    if not quiet:
        threading.Thread(target=app.show, daemon=True).start()
    try:
        (tray or NoTray(app)).run()
    except KeyboardInterrupt:
        pass
    except OSError as e:
        say("No tray icon (%s); still watching in the background." % e)
        NoTray(app).run()
    app.stopping.set()
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
