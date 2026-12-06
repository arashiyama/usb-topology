import Cocoa
import WebKit

// Runs a command and returns its stdout.
func run(_ path: String, _ args: [String]) -> Data? {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    let out = Pipe()
    p.standardOutput = out
    p.standardError = FileHandle.nullDevice
    do { try p.run() } catch { return nil }
    let data = out.fileHandleForReading.readDataToEndOfFile()
    p.waitUntilExit()
    return data
}

// Keeps only the fields the page draws, so the result is always valid JSON.
let fields = [
    "IORegistryEntryName": "entry", "IOObjectClass": "ioclass",
    "USB Product Name": "product", "USB Vendor Name": "vendor",
    "idVendor": "vid", "idProduct": "pid", "bDeviceClass": "cls",
    "UsbLinkSpeed": "speed", "locationID": "loc",
    "USB Serial Number": "serial", "UsbPowerSinkAllocation": "ma",
]

func slim(_ d: [String: Any]) -> [String: Any] {
    var n: [String: Any] = [:]
    for (key, name) in fields {
        if let v = d[key], v is String || v is NSNumber { n[name] = v }
    }
    n["kids"] = (d["IORegistryEntryChildren"] as? [[String: Any]] ?? []).map(slim)
    return n
}

// The USB plane of the I/O Registry: controllers, hubs and devices as a tree.
func usbJSON() -> String? {
    guard let data = run("/usr/sbin/ioreg", ["-p", "IOUSB", "-l", "-w", "0", "-a"]),
          let plist = try? PropertyListSerialization.propertyList(from: data, format: nil),
          let root = plist as? [String: Any],
          let json = try? JSONSerialization.data(withJSONObject: slim(root), options: [.sortedKeys])
    else { return nil }
    return String(data: json, encoding: .utf8)
}

func hostJSON(full: Bool) -> String {
    var info: [String: String] = [:]
    var size = 0
    sysctlbyname("hw.model", nil, &size, nil, 0)
    if size > 0 {
        var buf = [CChar](repeating: 0, count: size)
        sysctlbyname("hw.model", &buf, &size, nil, 0)
        info["model"] = String(cString: buf)
    }
    if full, let data = run("/usr/sbin/system_profiler", ["SPHardwareDataType", "-json"]),
       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
       let hw = (obj["SPHardwareDataType"] as? [[String: Any]])?.first {
        info["name"] = hw["machine_name"] as? String
        info["chip"] = (hw["chip_type"] as? String) ?? (hw["cpu_type"] as? String)
    }
    let json = (try? JSONSerialization.data(withJSONObject: info)) ?? Data("{}".utf8)
    return String(data: json, encoding: .utf8) ?? "{}"
}

if CommandLine.arguments.contains("--dump") {
    print("{\"usb\":\(usbJSON() ?? "null"),\"host\":\(hostJSON(full: true))}")
    exit(0)
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var lastUSB = ""
    var host = hostJSON(full: false)
    var polling = false

    func applicationDidFinishLaunching(_ note: Notification) {
        web = WKWebView(frame: .zero)
        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 900),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "USB Topology"
        window.center()
        window.setFrameAutosaveName("USBTopologyMain")
        window.contentView = web
        window.makeKeyAndOrderFront(nil)
        buildMenu()
        NSApp.activate(ignoringOtherApps: true)

        let page = Bundle.main.url(forResource: "index", withExtension: "html")!
        web.loadFileURL(page, allowingReadAccessTo: page.deletingLastPathComponent())
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        poll()
        Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.poll() }
        DispatchQueue.global().async {
            let full = hostJSON(full: true)
            DispatchQueue.main.async { self.host = full; self.lastUSB = ""; self.poll() }
        }
    }

    // Reads the USB tree off the main thread and redraws only when it changed.
    func poll() {
        if polling { return }
        polling = true
        DispatchQueue.global().async {
            let usb = usbJSON()
            DispatchQueue.main.async {
                self.polling = false
                guard let usb = usb, usb != self.lastUSB else { return }
                self.lastUSB = usb
                self.web.evaluateJavaScript("render(\(usb), \(self.host))", completionHandler: nil)
            }
        }
    }

    @objc func refresh(_ sender: Any?) { lastUSB = ""; poll() }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func buildMenu() {
        let main = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let item = NSMenuItem(), menu = NSMenu(title: title)
            items.forEach(menu.addItem)
            item.submenu = menu
            main.addItem(item)
        }
        let refreshItem = NSMenuItem(title: "Refresh", action: #selector(refresh(_:)), keyEquivalent: "r")
        refreshItem.target = self
        add("USB Topology", [
            NSMenuItem(title: "About USB Topology", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: ""),
            .separator(),
            NSMenuItem(title: "Hide USB Topology", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"),
            NSMenuItem(title: "Quit USB Topology", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"),
        ])
        add("Edit", [
            NSMenuItem(title: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c"),
            NSMenuItem(title: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a"),
        ])
        add("View", [refreshItem])
        add("Window", [
            NSMenuItem(title: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m"),
            NSMenuItem(title: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w"),
        ])
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
