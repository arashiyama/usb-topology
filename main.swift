import Cocoa
import WebKit
import UniformTypeIdentifiers
import UserNotifications
import ServiceManagement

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

func plist(_ path: String, _ args: [String]) -> Any? {
    guard let data = run(path, args), !data.isEmpty else { return nil }
    return try? PropertyListSerialization.propertyList(from: data, format: nil)
}

func jsonString(_ obj: Any) -> String? {
    guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]) else { return nil }
    return String(data: data, encoding: .utf8)
}

// MARK: USB tree

// Keeps only the fields the page draws, so the result is always valid JSON.
let fields = [
    "IORegistryEntryName": "entry", "IOObjectClass": "ioclass",
    "USB Product Name": "product", "USB Vendor Name": "vendor",
    "idVendor": "vid", "idProduct": "pid", "bDeviceClass": "cls", "bcdUSB": "bcd",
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

// MARK: Disks behind USB devices

let hiddenVolumes: Set<String> = ["EFI System Partition", "Boot OS X", "Recovery HD", "Preboot", "Recovery", "VM", "Update", "Booter"]
let hiddenContent: Set<String> = [
    "EFI", "Apple_Boot", "Apple_RAID", "Apple_APFS",
    "C12A7328-F81F-11D2-BA4B-00A0C93EC93B", "426F6F74-0000-11AA-AA11-00306543ECAC",
    "52414944-0000-11AA-AA11-00306543ECAC", "7C3457EF-0000-11AA-AA11-00306543ECAC",
]

// Walks the I/O Registry below each USB device and collects the disks and volume names found there.
func collectDisks(_ n: [String: Any], loc: Int?, disk: Int?, into out: inout [String: [[String: Any]]]) {
    let cls = n["IOObjectClass"] as? String ?? ""
    var loc = loc, disk = disk
    if cls == "IOUSBHostDevice", let l = n["locationID"] as? Int { loc = l; disk = nil }
    if let l = loc, let whole = n["Whole"] as? Bool {
        let key = String(l)
        let name = n["IORegistryEntryName"] as? String ?? ""
        if whole && disk == nil {
            var d: [String: Any] = ["volumes": [String]()]
            if let bsd = n["BSD Name"] as? String { d["bsd"] = bsd }
            if let size = n["Size"] as? NSNumber { d["size"] = size }
            d["media"] = name.hasSuffix(" Media") ? String(name.dropLast(6)) : name
            out[key, default: []].append(d)
            disk = out[key]!.count - 1
        } else if !whole, let i = disk, !name.isEmpty,
                  !hiddenVolumes.contains(name), !hiddenContent.contains(n["Content"] as? String ?? "") {
            var volumes = out[key]![i]["volumes"] as? [String] ?? []
            if !volumes.contains(name) { volumes.append(name) }
            out[key]![i]["volumes"] = volumes
        }
    }
    for child in n["IORegistryEntryChildren"] as? [[String: Any]] ?? [] {
        collectDisks(child, loc: loc, disk: disk, into: &out)
    }
}

// Read every two seconds: the USB tree and the disks behind it. Both come from ioreg, which is quick.
func fastJSON() -> String? {
    guard let root = plist("/usr/sbin/ioreg", ["-p", "IOUSB", "-l", "-w", "0", "-a"]) as? [String: Any] else { return nil }
    var disks: [String: [[String: Any]]] = [:]
    let service = plist("/usr/sbin/ioreg", ["-r", "-c", "IOUSBHostDevice", "-l", "-w", "0", "-a"])
    let roots = (service as? [[String: Any]]) ?? ((service as? [String: Any]).map { [$0] } ?? [])
    for r in roots { collectDisks(r, loc: nil, disk: nil, into: &disks) }
    return jsonString(["usb": slim(root), "usbDisks": disks])
}

// Read every ten seconds: Thunderbolt, RAID sets and the list of external disks. These are slower to ask for.
func slowJSON() -> String? {
    guard let tbData = run("/usr/sbin/system_profiler", ["SPThunderboltDataType", "-json"]),
          let tbObj = try? JSONSerialization.jsonObject(with: tbData) as? [String: Any],
          let tb = tbObj["SPThunderboltDataType"] as? [Any] else { return nil }

    var raid: [[String: Any]] = []
    if let r = plist("/usr/sbin/diskutil", ["appleRAID", "list", "-plist"]) as? [String: Any] {
        for set in r["AppleRAIDSets"] as? [[String: Any]] ?? [] {
            var s: [String: Any] = ["members": (set["Members"] as? [[String: Any]] ?? []).compactMap { $0["BSD Name"] as? String }]
            if let v = set["Name"] as? String { s["name"] = v }
            if let v = set["Level"] as? String { s["level"] = v }
            if let v = set["BSD Name"] as? String { s["bsd"] = v }
            if let v = set["Size"] as? NSNumber { s["size"] = v }
            raid.append(s)
        }
    }

    var ext: [[String: Any]] = []
    if let l = plist("/usr/sbin/diskutil", ["list", "-plist", "external", "physical"]) as? [String: Any] {
        for bsd in l["WholeDisks"] as? [String] ?? [] {
            var d: [String: Any] = ["bsd": bsd]
            if let info = plist("/usr/sbin/diskutil", ["info", "-plist", bsd]) as? [String: Any] {
                if let v = info["MediaName"] as? String { d["media"] = v }
                if let v = info["BusProtocol"] as? String { d["bus"] = v }
                if let v = (info["TotalSize"] ?? info["Size"]) as? NSNumber { d["size"] = v }
            }
            ext.append(d)
        }
    }
    return jsonString(["tb": tb, "raid": raid, "ext": ext])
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
    return jsonString(info) ?? "{}"
}

// MARK: Command-line modes

let args = CommandLine.arguments
if args.contains("--dump") {
    print("{\"fast\":\(fastJSON() ?? "null"),\"slow\":\(slowJSON() ?? "null"),\"host\":\(hostJSON(full: true))}")
    exit(0)
}
// --status reports whether start at login and notifications are switched on.
if args.contains("--status") {
    let login = ["not registered", "enabled", "requires approval in System Settings", "not found"]
    let raw = SMAppService.mainApp.status.rawValue
    print("start at login: \(raw < login.count ? login[raw] : String(raw))")
    UNUserNotificationCenter.current().getNotificationSettings { settings in
        let names = [UNAuthorizationStatus.notDetermined: "not decided yet", .denied: "denied", .authorized: "allowed", .provisional: "provisional"]
        print("notifications: \(names[settings.authorizationStatus] ?? "unknown")")
        if settings.authorizationStatus == .authorized { exit(0) }
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { allowed, error in
            print("asking again: \(allowed ? "allowed" : "refused")\(error.map { " (\($0.localizedDescription))" } ?? "")")
            exit(0)
        }
    }
    RunLoop.main.run(until: Date().addingTimeInterval(5))
    exit(1)
}
// --export-pdf <path> writes the page as a PDF without showing a window, then quits.
var exportPath: String? = nil
if let i = args.firstIndex(of: "--export-pdf"), i + 1 < args.count { exportPath = args[i + 1] }

// MARK: App

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate,
                         WKNavigationDelegate, WKScriptMessageHandler, UNUserNotificationCenterDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var statusItem: NSStatusItem?
    var statusText = "Reading USB buses…"
    var problems = 0
    var fast = ""
    var slow = "null"
    var drawn = ""
    var host = hostJSON(full: false)
    var fastBusy = false
    var slowBusy = false
    var slowTick = 0
    var quietUntil = Date.distantPast
    var activity: NSObjectProtocol?
    let headless = exportPath != nil
    let defaults = UserDefaults.standard

    // The activity log lives here so it survives quitting the app.
    let stateURL: URL = {
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("USB Topology", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir.appendingPathComponent("state.json")
    }()

    func applicationDidFinishLaunching(_ note: Notification) {
        let config = WKWebViewConfiguration()
        for name in ["store", "notify", "status"] { config.userContentController.add(self, name: name) }
        web = WKWebView(frame: NSRect(x: 0, y: 0, width: 1320, height: 900), configuration: config)
        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 900),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "USB Topology"
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.contentView = web

        if !headless {
            defaults.register(defaults: ["notifyDisconnects": true])
            window.center()
            window.setFrameAutosaveName("USBTopologyMain")
            buildMenu()
            buildStatusItem()

            // Keep watching at full rate while there is no window on screen.
            activity = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep],
                                                             reason: "Watching USB devices")
            // Devices drop and return as the Mac wakes; do not raise notifications about that.
            NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
                self?.quietUntil = Date().addingTimeInterval(20)
            }

            let center = UNUserNotificationCenter.current()
            center.delegate = self
            center.requestAuthorization(options: [.alert, .sound]) { allowed, error in
                NSLog("USBTopology notifications allowed: %d %@", allowed ? 1 : 0, error?.localizedDescription ?? "")
            }

            // Start at login is switched on once, the first time this version runs; the menu bar item turns it off.
            if !defaults.bool(forKey: "didSetUpLoginItem") {
                defaults.set(true, forKey: "didSetUpLoginItem")
                do { try SMAppService.mainApp.register() } catch { NSLog("USBTopology login item failed: %@", error.localizedDescription) }
            }
            NSLog("USBTopology login item status: %d", SMAppService.mainApp.status.rawValue)

            // Opened by macOS at login: stay in the menu bar. Opened by hand: show the window.
            let event = NSAppleEventManager.shared().currentAppleEvent
            let atLogin = event?.eventID == kAEOpenApplication
                && event?.paramDescriptor(forKeyword: keyAEPropData)?.enumCodeValue == keyAELaunchedAsLogInItem
            if atLogin { NSApp.setActivationPolicy(.accessory) } else { showWindow(nil) }
        }
        let page = Bundle.main.url(forResource: "index", withExtension: "html")!
        web.loadFileURL(page, allowingReadAccessTo: page.deletingLastPathComponent())
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if let data = try? Data(contentsOf: stateURL), (try? JSONSerialization.jsonObject(with: data)) != nil,
           let saved = String(data: data, encoding: .utf8) {
            web.evaluateJavaScript("boot(\(saved))", completionHandler: nil)
        }
        pollFast()
        pollSlow(force: true)
        Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.pollFast() }
        Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.pollSlow(force: false) }
        DispatchQueue.global().async {
            let full = hostJSON(full: true)
            DispatchQueue.main.async { self.host = full; self.draw() }
        }
    }

    // MARK: Messages from the page

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard !headless, let text = message.body as? String else { return }
        if message.name == "store" {
            try? Data(text.utf8).write(to: stateURL, options: .atomic)
            return
        }
        guard let info = (try? JSONSerialization.jsonObject(with: Data(text.utf8))) as? [String: Any] else { return }
        if message.name == "notify" {
            notify(kind: info["kind"] as? String ?? "", title: info["title"] as? String ?? "USB Topology", body: info["body"] as? String ?? "")
        } else if message.name == "status" {
            problems = (info["problems"] as? NSNumber)?.intValue ?? 0
            statusText = info["text"] as? String ?? ""
            updateStatusItem()
        }
    }

    func notify(kind: String, title: String, body: String) {
        if Date() < quietUntil { return }
        if kind == "disconnect" && !defaults.bool(forKey: "notifyDisconnects") { return }
        let content = UNMutableNotificationContent()
        content.title = title
        content.body = body
        content.sound = .default
        let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        let center = UNUserNotificationCenter.current()
        center.getNotificationSettings { settings in
            if settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional {
                center.add(request, withCompletionHandler: nil)
            } else {
                // macOS will not let this app post its own notifications, so hand the message to the
                // system script runner instead. It appears under Script Editor in Notification settings.
                _ = run("/usr/bin/osascript", ["-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv) subtitle \"USB Topology\"", "-e", "end run", title, body])
            }
        }
    }

    // Show notifications even while the app is frontmost.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound])
    }

    // Clicking a notification opens the window.
    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        DispatchQueue.main.async { self.showWindow(nil) }
        completionHandler()
    }

    // MARK: Reading the hardware

    func pollFast() {
        if fastBusy { return }
        fastBusy = true
        DispatchQueue.global().async {
            let json = fastJSON()
            DispatchQueue.main.async {
                self.fastBusy = false
                if let json = json { self.fast = json; self.draw() }
            }
        }
    }

    // Thunderbolt and disk details cost more to read, so they are read less often while the window is closed.
    func pollSlow(force: Bool) {
        slowTick += 1
        if slowBusy || (!force && !window.isVisible && slowTick % 3 != 0) { return }
        slowBusy = true
        DispatchQueue.global().async {
            let json = slowJSON()
            DispatchQueue.main.async {
                self.slowBusy = false
                if let json = json { self.slow = json; self.draw() }
            }
        }
    }

    // Redraws only when something actually changed.
    func draw() {
        guard !fast.isEmpty else { return }
        let call = "render(\(fast), \(slow), \(host))"
        if call == drawn { return }
        drawn = call
        web.evaluateJavaScript(call) { _, _ in
            if let path = exportPath, self.slow != "null" {
                exportPath = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                    self.makePDF { data in
                        let ok = data != nil && (try? data!.write(to: URL(fileURLWithPath: path))) != nil
                        exit(ok ? 0 : 1)
                    }
                }
            }
        }
    }

    @objc func refresh(_ sender: Any?) { drawn = ""; pollFast(); pollSlow(force: true) }

    // MARK: Window and menu bar

    @objc func showWindow(_ sender: Any?) {
        NSApp.setActivationPolicy(.regular)
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    // Closing the window leaves the app watching from the menu bar, without a Dock icon.
    func windowWillClose(_ notification: Notification) {
        if !headless { NSApp.setActivationPolicy(.accessory) }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow(nil)
        return true
    }

    func buildStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        let menu = NSMenu()
        menu.delegate = self
        item.menu = menu
        statusItem = item
        updateStatusItem()
    }

    func updateStatusItem() {
        guard let button = statusItem?.button else { return }
        let symbol = problems > 0 ? "exclamationmark.triangle.fill" : "cable.connector"
        if let image = NSImage(systemSymbolName: symbol, accessibilityDescription: "USB Topology") {
            image.isTemplate = true
            button.image = image
            button.title = ""
        } else {
            button.title = problems > 0 ? "USB !" : "USB"
        }
        button.toolTip = statusText
    }

    func item(_ title: String, _ action: Selector, _ key: String = "") -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        return item
    }

    // The menu bar menu is rebuilt each time it opens so its ticks and status line are current.
    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let head = NSMenuItem(title: statusText, action: nil, keyEquivalent: "")
        head.isEnabled = false
        let login = item("Start at Login", #selector(toggleLogin(_:)))
        login.state = SMAppService.mainApp.status == .enabled ? .on : .off
        let disconnects = item("Notify When Devices Disconnect", #selector(toggleDisconnects(_:)))
        disconnects.state = defaults.bool(forKey: "notifyDisconnects") ? .on : .off
        [head, .separator(), item("Show USB Topology", #selector(showWindow(_:))), .separator(), login, disconnects, .separator(),
         NSMenuItem(title: "Quit USB Topology", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")].forEach(menu.addItem)
    }

    @objc func toggleLogin(_ sender: Any?) {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() } else { try SMAppService.mainApp.register() }
        } catch {
            fail("Start at Login could not be changed", "\(error.localizedDescription) You can also add or remove the app under System Settings > General > Login Items.")
        }
    }

    @objc func toggleDisconnects(_ sender: Any?) {
        defaults.set(!defaults.bool(forKey: "notifyDisconnects"), forKey: "notifyDisconnects")
    }

    // MARK: PDF export

    func makePDF(_ done: @escaping (Data?) -> Void) {
        web.evaluateJavaScript("[document.documentElement.scrollWidth, document.documentElement.scrollHeight]") { value, _ in
            let config = WKPDFConfiguration()
            if let size = value as? [NSNumber], size.count == 2 {
                config.rect = CGRect(x: 0, y: 0, width: size[0].doubleValue, height: size[1].doubleValue)
            }
            self.web.createPDF(configuration: config) { result in
                if case .success(let data) = result { done(data) } else { done(nil) }
            }
        }
    }

    @objc func exportPDF(_ sender: Any?) {
        makePDF { data in
            guard let data = data else { return self.fail("Export failed", "The page could not be turned into a PDF.") }
            let stamp = DateFormatter()
            stamp.dateFormat = "yyyy-MM-dd HH.mm"
            let panel = NSSavePanel()
            panel.allowedContentTypes = [.pdf]
            panel.nameFieldStringValue = "USB Topology \(stamp.string(from: Date())).pdf"
            panel.beginSheetModal(for: self.window) { response in
                guard response == .OK, let url = panel.url else { return }
                do { try data.write(to: url) } catch { self.fail("Export failed", "The PDF could not be saved: \(error.localizedDescription)") }
            }
        }
    }

    func fail(_ title: String, _ text: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        if window.isVisible {
            alert.beginSheetModal(for: window, completionHandler: nil)
        } else {
            NSApp.activate(ignoringOtherApps: true)
            alert.runModal()
        }
    }

    func buildMenu() {
        let main = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let entry = NSMenuItem(), menu = NSMenu(title: title)
            items.forEach(menu.addItem)
            entry.submenu = menu
            main.addItem(entry)
        }
        add("USB Topology", [
            NSMenuItem(title: "About USB Topology", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: ""),
            .separator(),
            NSMenuItem(title: "Hide USB Topology", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"),
            NSMenuItem(title: "Quit USB Topology", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"),
        ])
        add("File", [
            item("Export as PDF…", #selector(exportPDF(_:)), "e"),
            .separator(),
            NSMenuItem(title: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w"),
        ])
        add("Edit", [
            NSMenuItem(title: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c"),
            NSMenuItem(title: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a"),
        ])
        add("View", [item("Refresh", #selector(refresh(_:)), "r")])
        add("Window", [
            NSMenuItem(title: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m"),
        ])
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(exportPath == nil ? .regular : .prohibited)
app.run()
