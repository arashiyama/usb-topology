#!/usr/bin/env python3
"""USB Topology for Linux and Windows.

Reads the USB tree and serves the same page the Mac app shows (index.html) to your browser
from a small server on this computer. Standard library only; there is nothing to install.

    python3 usb_topology.py            open the page in the default browser
    python3 usb_topology.py --dump     print the data the page is drawn from, as JSON, and exit
"""
import argparse
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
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
# The local server the page talks to
# ---------------------------------------------------------------------------------------------

def state_path():
    """Where the activity log is kept so it survives closing the app."""
    if WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "USB Topology", "state.json")
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(base, "usb-topology", "state.json")


class App:
    def __init__(self, notifications=True):
        self.token = secrets.token_urlsafe(24)
        self.notifications = notifications
        self.lock = threading.Lock()
        self.host = read_host()
        self.fast = self.slow = None
        self.fast_at = self.slow_at = 0.0

    def data(self):
        """The USB tree is re-read at most every 1.5 seconds and the slower details every 10, and only while a page is asking."""
        with self.lock:
            now = time.monotonic()
            if self.fast is None or now - self.fast_at >= 1.5:
                self.fast, self.fast_at = read_fast() or self.fast, now
            if self.slow is None or now - self.slow_at >= 10:
                self.slow, self.slow_at = read_slow() or self.slow, now
            return {"fast": self.fast, "slow": self.slow, "host": self.host}

    def saved(self):
        try:
            with open(state_path(), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def store(self, text):
        json.loads(text)        # refuse anything that is not JSON
        path = state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self.lock:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(path + ".tmp", path)

    def notify(self, info):
        if not self.notifications:
            return
        title, body = str(info.get("title") or "USB Topology")[:200], str(info.get("body") or "")[:500]

        def send():
            try:
                send_notification(title, body)
            except Exception:       # a notification that cannot be shown is not worth stopping for
                pass
        threading.Thread(target=send, daemon=True).start()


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
        path, _, query = self.path.partition("?")
        if not self.local():
            return self.reply(403)
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), encoding="utf-8") as f:
                    page = f.read()
            except OSError:
                return self.reply(500, b"index.html must sit beside usb_topology.py", "text/plain")
            page = page.replace("</head>", "<script>window.USB_TOPOLOGY_TOKEN = %s;</script>\n</head>" % json.dumps(self.app.token), 1)
            return self.reply(200, page.encode("utf-8"), "text/html")
        if path == "/api/data" and self.allowed():
            data = self.app.data()
            if "saved=1" in query:
                data = dict(data, saved=self.app.saved())
            return self.reply(200, dumps(data).encode("utf-8"))
        self.reply(404)

    def do_POST(self):
        length = to_int(self.headers.get("Content-Length"))
        if not self.allowed() or not 0 < length <= 8 << 20:
            return self.reply(403)
        text = self.rfile.read(length).decode("utf-8", "replace")
        try:
            if self.path == "/api/store":
                self.app.store(text)
            elif self.path == "/api/notify":
                self.app.notify(json.loads(text))
            elif self.path != "/api/status":      # the Mac app shows this in the menu bar; nothing to do with it here
                return self.reply(404)
        except (ValueError, OSError):
            return self.reply(400)
        self.reply(204)


def main():
    parser = argparse.ArgumentParser(description="Draws the live USB topology in your browser and flags hubs and cables that misbehave.")
    parser.add_argument("--dump", action="store_true", help="print the data the page is drawn from, as JSON, and exit")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port to serve the page on (default %d)" % DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="do not open the page in a browser")
    parser.add_argument("--no-notify", action="store_true", help="do not raise desktop notifications")
    args = parser.parse_args()

    if args.dump:
        sys.stdout.reconfigure(encoding="utf-8")
        print('{"fast":%s,"slow":%s,"host":%s}' % (dumps(read_fast()), dumps(read_slow()), dumps(read_host())))
        return 0

    Handler.app = App(notifications=not args.no_notify)
    url = "http://127.0.0.1:%d/" % args.port
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError as e:
        print("Could not listen on port %d (%s). If USB Topology is already running, open %s; otherwise pick another port with --port."
              % (args.port, e.strerror or e, url), file=sys.stderr)
        return 1
    server.daemon_threads = True
    print("USB Topology is at %s  (Ctrl+C to stop)" % url)
    if not args.no_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
