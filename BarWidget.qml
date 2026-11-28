import QtQuick
import Quickshell
import Quickshell.Hyprland
import Quickshell.Io
import qs.Ui
import qs.Commons
import qs.Commons as Commons
import "components"
import "components/plain.js" as Plain

BarWidget {
  id: root
  moduleName: "auxxed.quickpuff"

  property bool destroying: false
  property string outputText: ""
  property string outputTooltip: ""
  property bool outputActive: false
  property bool outputOffline: true
  property string outputClass: ""
  readonly property bool heatingNow: outputClass === "preheat" || outputClass === "ready"
  property bool refreshPending: false

  function refresh() {
    if (destroying) return
    if (proc.running) {
      refreshPending = true
      return
    }
    refreshPending = false
    proc.launch(cli.argv(["waybar"]))
  }

  QuickpuffCli { id: cli }

  readonly property var readyAnimations: ["rocket", "confetti", "lava", "aurora", "fireworks", "smoke", "neon",
    "supernova", "constellation", "fireflies", "deepsea", "warp", "plasma", "storm"]
  readonly property var pages: ["control", "lights", "usage", "care", "device"]

  function injectPanel() {
    var target = panelLoader.item
    if (!target) return
    if ("bar" in target) target.bar = root.bar
    if ("settings" in target) target.settings = root.settings
    if ("anchorItem" in target) target.anchorItem = button
    if ("hostWidget" in target) target.hostWidget = root
  }

  // Bar.findPanelWidget requires open/close/opened on the bar-widget root,
  // and the popout coordinator compares against slot.activeItem — so this
  // widget, not the nested panel, is the identity the bar tracks.
  readonly property bool opened: panelLoader.item ? panelLoader.item.opened === true : false
  function open() {
    if (panelLoader.item) panelLoader.item.open()
    else root.requestPanel(true)
  }
  function close() {
    root.pendingOpen = false
    root.pendingPage = ""
    if (panelLoader.item) panelLoader.item.close()
  }
  function togglePanel() {
    if (panelLoader.item) panelLoader.item.toggle()
    else root.requestPanel(!root.pendingOpen)
  }

  readonly property bool popoutSwitchClosing: panelLoader.item ? panelLoader.item.popoutSwitchClosing === true : false
  function closeForPopoutSwitch() { if (panelLoader.item) panelLoader.item.closeForPopoutSwitch() }

  // The panel is built the first time it's opened, not at startup. Its tree
  // is most of this plugin's memory, there's a bar (so a copy) per monitor,
  // and nothing else needs it while it's closed: its polls and animations
  // wait on `opened`, and the label, the feed and the overlays live here.
  // Once built it stays, so reopening is instant and what it has fetched is
  // kept. An open, toggle or tab asked for before it exists waits here and
  // is carried out in onLoaded, so the first click opens it in one go.
  property bool pendingOpen: false
  property string pendingPage: ""

  function requestPanel(wanted) {
    root.pendingOpen = wanted
    if (wanted) panelLoader.active = true
  }

  function showPage(name) {
    if (!panelLoader.item) root.pendingPage = name
    else if ("page" in panelLoader.item) panelLoader.item.page = name
  }

  Component.onCompleted: refresh()
  Component.onDestruction: {
    destroying = true
    ipcTimer.stop()
    pollTimer.stop()
    clockTimer.stop()
    reconnectTimer.stop()
    flashTimer.stop()
  }
  onBarChanged: injectPanel()
  onSettingsChanged: injectPanel()

  Loader {
    id: panelLoader
    active: false
    source: Qt.resolvedUrl("Panel.qml")
    visible: false
    onLoaded: {
      root.injectPanel()
      Qt.callLater(function() { if (root && !root.destroying) root.injectPanel() })
      var panel = panelLoader.item
      if (root.pendingOpen) {
        root.pendingOpen = false
        panel.open()
      }
      if (root.pendingPage !== "") {
        if ("page" in panel) panel.page = root.pendingPage
        root.pendingPage = ""
      }
    }
  }

  // One widget per bar, one IPC target: the first widget answers, and opens
  // the panel on the focused monitor through the shell.
  property bool ipcOwner: false

  function viaShell(action) {
    var sh = bar ? bar.shell : null
    if (!sh || typeof sh[action] !== "function") return false
    if (action === "hide") sh.hide(moduleName)
    else sh[action](moduleName, "{}")
    return true
  }

  Timer {
    id: ipcTimer
    interval: 1500
    running: !root.destroying
    onTriggered: {
      if (!root || root.destroying) return
      var items = root.bar && typeof root.bar.moduleWidgets === "function" ? root.bar.moduleWidgets(root.moduleName) : null
      root.ipcOwner = !items || !items.length || items[0] === root
    }
  }

  IpcHandler {
    target: "auxxed.quickpuff"
    enabled: root.ipcOwner

    function refresh(): void { root.broadcast("refresh") }
    function open(): void { if (!root.viaShell("summon")) root.open() }
    function close(): void { if (!root.viaShell("hide")) root.close() }
    function show(): void { open() }
    function hide(): void { close() }
    function toggle(): void { if (!root.viaShell("toggle")) root.togglePanel() }
    // Plays the ready animation now, for trying it out.
    function celebrate(): void { root.playReady("") }
    // Plays a given ready animation (rocket, confetti, lava, ...); any other
    // name is ignored.
    function preview(name: string): void {
      if (root.readyAnimations.indexOf(name) >= 0) root.playReady(name)
    }
    // Plays Wrapped for the month, the year or all time.
    function wrapped(period: string): void {
      if (["month", "year", "all"].indexOf(period) >= 0) cli.fire(["wrapped", period, "--show"])
    }
    // Opens Showtime now (it closes itself when no heat cycle is running).
    function showtime(): void { root.openShowtime() }
    // Opens the panel on a tab: control, lights, usage, care or device.
    function openPage(name: string): void {
      if (root.pages.indexOf(name) < 0) return
      root.open()
      root.showPage(name)
    }
  }

  visible: outputText !== ""
  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  // `quickpuff waybar` waits up to 5s on the daemon RPC; past 6s the run is
  // stopped so a stalled BLE call can't wedge the widget, and the next poll
  // retries. Its answer is a few hundred bytes; 16 KiB is plenty.
  BoundedProcess {
    id: proc
    maxBytes: 16384
    timeoutMs: 6000
    onDone: function(ok, code, out) {
      if (ok) {
        root.applyWaybar(out)
        return
      }
      // Stopped for running long: a slow BLE call, not a missing install.
      if (code === -1) {
        root.refreshPending = true
        return
      }
      // No answer means `quickpuff` is missing or its daemon is down; stay
      // visible so the panel's Finish setup is reachable instead of vanishing.
      root.outputText = "QuickPuff"
      root.outputTooltip = "QuickPuff needs setup — click to finish"
      root.outputActive = false
      root.outputOffline = true
      root.outputClass = ""
    }
    onRunningChanged: if (!running && root.refreshPending) root.refresh()
  }

  function applyWaybar(out) {
    if (!out) return
    var data
    try {
      data = JSON.parse(out)
    } catch (e) {
      return
    }
    if (!data || typeof data !== "object") return
    var cls = typeof data.class === "string" && /^[a-z-]{0,24}$/.test(data.class) ? data.class : ""
    // Reached temperature: celebrate, on the overlay monitor. While
    // Showtime is up it calls the moment itself, off the live feed.
    if (root.outputClass === "preheat" && cls === "ready" && root.isOverlayScreen() && !showtimeLoader.active) root.playReady("")
    if (root.outputClass === "preheat" && cls === "ready") root.readyFlash()
    // A heat cycle began: raise the curtain (once per cycle).
    if (cls === "preheat" || cls === "ready") {
      if (!root.showtimeThisCycle && root.showtimeMode !== "off" && root.isOverlayScreen()) root.openShowtime()
      root.showtimeThisCycle = true
    } else {
      root.showtimeThisCycle = false
    }
    // `quickpuff waybar` pads its idle label with a double space, a waybar
    // convention for separating two fields. The Omarchy bar already gaps
    // its widgets, so that reads as two widgets here — collapse it.
    root.outputText = Plain.plain(data.text, 48).replace(/\s+/g, " ").trim()
    root.outputTooltip = Plain.plain(data.tooltip, 1024, true)
    root.outputClass = cls
    // Heat is the only alarm. A due clean is a reminder, not an emergency, so
    // it keeps the normal colour and shows as a wrench in the label.
    root.outputActive = cls === "preheat" || cls === "ready"
    root.outputOffline = cls === "disconnected"
    root.applyUi(data.ui)
  }

  // The overlay settings, as `quickpuff waybar` reads them from config.json
  // (the shell doesn't read that file itself). Each value is checked against
  // what it can be; anything else leaves the current one.
  function applyUi(ui) {
    if (!ui || typeof ui !== "object") return
    if (ui.ready_animation === "off" || root.readyAnimations.indexOf(ui.ready_animation) >= 0) root.readyAnimation = ui.ready_animation
    if (["off", "corner", "stage"].indexOf(ui.showtime) >= 0) root.showtimeMode = ui.showtime
    if (typeof ui.sounds === "boolean") root.soundsOn = ui.sounds
    if (ui.motion === "full" || ui.motion === "calm") root.calm = ui.motion === "calm"
    if (ui.units === "C" || ui.units === "F") root.units = ui.units
    if (typeof ui.sound_volume === "number" && ui.sound_volume >= 0 && ui.sound_volume <= 100) root.soundVolume = ui.sound_volume / 100
    if (typeof ui.overlay_screen === "string" && /^(focused|[A-Za-z0-9][A-Za-z0-9._-]{0,31})$/.test(ui.overlay_screen)) root.overlayScreen = ui.overlay_screen
  }

  // The label's poll. With the daemon's feed connected, a state change
  // refreshes it straight away and the heating label is built from the
  // feed (below), so the poll only keeps the battery and a cooling chamber
  // current. Without the feed it polls faster while preheating, so the
  // ready animation lands close to the moment the Peak gets there.
  Timer {
    id: pollTimer
    interval: live.connected
      ? (root.liveState === 9 ? 2000 : root.heatingNow ? 5000 : 30000)
      : (root.outputClass === "preheat" ? 1000 : 5000)
    running: !root.destroying
    repeat: true
    onTriggered: if (root && !root.destroying) root.refresh()
  }

  // While it heats, the label comes from the feed (pushed several times a
  // second) rather than the poll: the countdown ticks every second, the
  // temperature holds like the panel's (until it moves 3°F at temperature)
  // and the seconds keep a fixed width so the bar doesn't shuffle.
  property string units: "F"
  property string lastPower: ""
  property real liveHeldF: NaN
  property real liveEndsAt: NaN
  property real nowMs: Date.now()
  Timer {
    id: clockTimer
    interval: 250
    repeat: true
    running: !root.destroying && (root.liveState === 7 || root.liveState === 8)
    onTriggered: if (root && !root.destroying) root.nowMs = Date.now()
  }
  readonly property string liveLabel: {
    if (!live.connected || (liveState !== 7 && liveState !== 8) || !isFinite(liveHeldF)) return ""
    var t = units === "C" ? Math.round((liveHeldF - 32) * 5 / 9) + "°C" : Math.round(liveHeldF) + "°F"
    var s = t + (liveState === 7 ? " ↑" : " ●")
    if (isFinite(liveEndsAt)) {
      var left = Math.max(0, Math.ceil((liveEndsAt - nowMs) / 1000))
      s += " " + (left < 10 ? "\u2007" : "") + left + "s"
    }
    return s
  }
  function takeLabel(d, s) {
    var tot = Number(d.state_total_s), el = Number(d.state_elapsed_s)
    root.liveEndsAt = isFinite(tot) && tot > 0 && isFinite(el) ? Date.now() + Math.max(0, tot - el) * 1000 : NaN
    root.nowMs = Date.now()
    var f = Number(d.heater_temp_f)
    if (!isFinite(f)) root.liveHeldF = NaN
    else if (s !== 8 || !isFinite(root.liveHeldF) || Math.abs(f - root.liveHeldF) >= 3) root.liveHeldF = f
  }

  // The daemon also pushes every status it takes (several a second while
  // heating) over its socket. Listening means a heat cycle raises Showtime
  // and refreshes the label the moment it starts, not at the next poll.
  property int liveState: -1
  DaemonFeed {
    id: live
    connected: socketPath !== ""
    onStatus: function(d) {
      var s = d.connected === false ? -1 : Number(d.operating_state_id)
      root.takeHeat(d)
      root.takeLabel(d, s)
      // At rest the poll is slow; a plug-in or a battery step refreshes the
      // label straight away.
      var power = String(d.battery) + "|" + String(d.charge_source)
      if (power !== root.lastPower) {
        var first = root.lastPower === ""
        root.lastPower = power
        if (!first) root.refresh()
      }
      if (!isFinite(s) || s === root.liveState) return
      var was = root.liveState
      root.liveState = s
      if (was === 7 && s === 8) root.readyFlash()
      // A cycle just began (or was found running): curtain up, once.
      if ((s === 7 || s === 8) && !root.showtimeThisCycle) {
        root.showtimeThisCycle = true
        if (root.showtimeMode !== "off" && root.isOverlayScreen()) root.openShowtime()
      } else if (s !== 7 && s !== 8 && s !== 9) {
        root.showtimeThisCycle = false
      }
      if (was !== -1 || s !== -1) root.refresh()
    }
    // `quickpuff wrapped --show`: the recap plays on the overlay screen.
    onWrapped: function(d) { if (root.isOverlayScreen()) root.openWrapped(d) }
  }
  // ----------------------------------------------------------- charge line
  // While the chamber climbs, a thin line of the profile's light charges up
  // under the label with a spark at its head; at temperature it fills,
  // flashes and the label hops, then it burns low through the session.
  property real liveTemp: NaN
  property real liveTarget: NaN
  property color liveTint: root.bar ? root.bar.urgent : Commons.Color.urgent
  // The chamber's reading and the active profile's target and colour, off
  // the feed. Lists arrive as sequences: indexed, never Array.isArray'd.
  function takeHeat(d) {
    var t = Number(d.heater_temp_f)
    root.liveTemp = isFinite(t) ? t : NaN
    var list = d.profiles, cur = Number(d.current_profile)
    if (!list || typeof list !== "object" || typeof list.length !== "number") return
    for (var i = 0; i < Math.min(8, list.length); i++) {
      var p = list[i]
      if (!p || Number(p.index) !== cur) continue
      var goal = Number(p.temp_f)
      root.liveTarget = isFinite(goal) ? goal : NaN
      if (/^#[0-9a-fA-F]{6}$/.test(String(p.color || ""))) root.liveTint = String(p.color)
    }
  }
  readonly property bool charging: liveState === 7
  readonly property bool burning: liveState === 8
  readonly property real charge: charging && isFinite(liveTemp) && isFinite(liveTarget) && liveTarget > 90
    ? Math.max(0, Math.min(1, (liveTemp - 80) / (liveTarget - 80))) : (burning ? 1 : 0)
  property real shownCharge: charge
  Behavior on shownCharge { NumberAnimation { duration: Style.duration(700); easing.type: Easing.OutCubic } }
  property real flare: 0
  property real lastFlash: 0
  // Ready, seen by the poll or the feed (whichever's first; never twice).
  // Calm motion (the panel's setting) keeps the charge line, drops the hop
  // and the breathing.
  property bool calm: false
  function readyFlash() {
    if (Date.now() - lastFlash < 4000) return
    lastFlash = Date.now()
    if (root.calm) return
    readyHop.restart()
    flareAnim.restart()
  }
  NumberAnimation { id: flareAnim; target: root; property: "flare"; from: 1; to: 0; duration: Style.duration(1400); easing.type: Easing.OutCubic }

  // The daemon restarts now and then; pick the socket back up when it does.
  Timer {
    id: reconnectTimer
    interval: 5000
    running: !root.destroying && !live.connected && live.socketPath !== ""
    repeat: true
    onTriggered: if (root && !root.destroying) live.connected = true
  }

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    // A flame joins the label while the Peak is heating. The shell draws
    // both strings itself, so they're plain()ed where they're set.
    text: root.flashText !== "" ? root.flashText
      : root.heatingNow ? "\uf06d " + (root.liveLabel !== "" ? root.liveLabel : root.outputText) : root.outputText
    tooltipText: root.outputTooltip
    active: root.outputActive
    // Recede while there's no device to report on, the same way the shell's
    // own widgets dim when their subject is idle. Never while the panel is
    // open, so the label stays legible next to its own popup.
    dimmed: root.outputOffline && !root.opened
    // Matches the clock, the bar's other text-bearing widget; the label is
    // read as data, not as a compact tag like the keyboard-layout pill.
    fontSize: Style.font.body

    // Scroll down for the next heat profile, up for the previous one.
    onWheelMoved: function(delta) { root.wheelStep(delta) }

    // Right-click is the hold-to-heat area below, which sits on top of this.
    onPressed: function(b) {
      if (b === Qt.MiddleButton) root.broadcast("refresh")
      else if (b === Qt.LeftButton) root.togglePanel()
    }
  }

  // ------------------------------------------------------- hold to heat
  // Right-click starts a heat cycle only after a deliberate hold: a line
  // fills under the label and the cycle starts once it's full. A tap, or
  // letting go early, says how instead. The label sits beside the tray, and
  // a misclick shouldn't heat a 500°F chamber that may be in another room.
  HoldToFire {
    id: holdToHeat
    duration: 900
    onFired: root.holdDone()
    onCancelled: root.flash("\uf06d Hold to heat")
  }
  readonly property real holdProgress: holdToHeat.progress

  function holdStart() {
    if (root.outputOffline) {
      flash("\uf293 Not connected")
      return
    }
    if (root.heatingNow) {
      flash("\uf06d Already heating")
      return
    }
    flashTimer.stop()
    flashText = "\uf06d Keep holding"
    holdToHeat.start()
  }

  function holdEnd() {
    holdToHeat.end()
  }

  function holdDone() {
    flash("\uf06d Heating")
    cli.fire(["heat", "start"])
  }

  Item {
    anchors.horizontalCenter: button.horizontalCenter
    anchors.bottom: button.bottom
    anchors.bottomMargin: Math.max(2, Style.space(3))
    width: Math.max(Style.space(16), button.labelWidth)
    height: Math.max(2, Style.space(2))
    visible: root.holdProgress > 0
    Rectangle {
      anchors.fill: parent
      radius: height / 2
      color: Util.alpha(root.liveTint, 0.2)
    }
    Rectangle {
      width: parent.width * root.holdProgress
      height: parent.height
      radius: height / 2
      color: root.liveTint
    }
  }

  // ----------------------------------------------- scroll to switch profile
  // The label briefly shows the profile it landed on. Touchpads send many
  // small deltas, so they add up to one notch (120) per step, and a step
  // still in flight swallows the rest of that flick.
  property string flashText: ""
  property int wheelAccum: 0

  function flash(text) {
    flashText = text
    flashTimer.restart()
  }

  function wheelStep(delta) {
    if (root.outputOffline) return
    if (root.heatingNow) {
      flash("\uf06d Heating")
      return
    }
    wheelAccum += delta
    if (Math.abs(wheelAccum) < 120) return
    var direction = wheelAccum < 0 ? "--next" : "--prev"
    wheelAccum = 0
    stepProc.launch(cli.argv(["profile", direction]))
  }

  // Prints the name of the profile it landed on.
  BoundedProcess {
    id: stepProc
    maxBytes: 1024
    timeoutMs: 10000
    onDone: function(ok, code, out) {
      if (!root || root.destroying) return
      var name = ok ? Plain.plain(out, 40).trim() : ""
      if (name !== "") root.flash("\uf1de " + name)
      else if (!ok) root.flash("\uf05e Can't switch now")
      Qt.callLater(function() { if (root && !root.destroying) root.refresh() })
    }
  }

  Timer {
    id: flashTimer
    interval: 1800
    onTriggered: if (root && !root.destroying) root.flashText = ""
  }

  // ------------------------------------------------------ ready animation
  // Played over the desktop by ReadyOverlay.qml when the Peak reaches
  // temperature; which one comes from `quickpuff ready-anim`.
  property string readyAnimation: "rocket"
  // How long Showtime's stage waits after Ready, so the ready animation
  // plays out on it before the card takes over (seconds; 6.2 otherwise).
  readonly property var readyHold: ({ "off": 2.2, "rocket": 7.4, "supernova": 6.6, "constellation": 6.8,
    "fireflies": 7.0, "deepsea": 7.0, "warp": 7.0, "plasma": 6.6, "storm": 6.8 })
  // Showtime (SessionOverlay.qml): off, corner or stage.
  property string showtimeMode: "corner"
  property bool soundsOn: true
  property real soundVolume: 0.7
  // Which monitor overlays play on: "focused" or an output name.
  property string overlayScreen: "focused"
  property bool showtimeThisCycle: false

  // Watches config.json only, never reads it: a change re-polls `quickpuff
  // waybar`, which reads the file (bounded, no symlinks) and hands back the
  // settings above in its `ui` block.
  FileView {
    path: (Quickshell.env("XDG_CONFIG_HOME") || (Quickshell.env("HOME") + "/.config")) + "/quickpuff/config.json"
    preload: false
    blockAllReads: true
    watchChanges: true
    printErrors: false
    onFileChanged: if (root && !root.destroying) root.refresh()
  }

  // The monitor overlays play on: the one named in overlay_screen when it's
  // connected, otherwise whichever you're looking at.
  function isOverlayScreen() {
    var win = button.QsWindow.window
    if (root.overlayScreen !== "focused" && win && win.screen) {
      for (var i = 0; i < Quickshell.screens.length; i++)
        if (Quickshell.screens[i].name === root.overlayScreen) return win.screen.name === root.overlayScreen
    }
    return root.onFocusedScreen()
  }

  function onFocusedScreen() {
    var win = button.QsWindow.window
    var focused = Hyprland.focusedMonitor
    if (!win || !win.screen || !focused) return true
    return focused.name === win.screen.name
  }

  // `name` "" plays the configured one; the panel's Preview passes its pick.
  function playReady(name) {
    var which = name !== "" ? name : root.readyAnimation
    if (root.readyAnimations.indexOf(which) < 0) return
    readyLoader.active = false
    readyLoader.active = true
    var show = readyLoader.item
    if (!show) return
    var win = button.QsWindow.window
    if (win && win.screen) show.screen = win.screen
    var p = button.mapToItem(null, button.width / 2, 0)
    var atTop = !root.bar || root.bar.position !== "bottom"
    var screenH = win && win.screen ? win.screen.height : 0
    show.barAtTop = atTop
    show.originX = p.x
    show.barEdge = atTop ? p.y + button.height : screenH - (win ? win.height : 0) + p.y
    show.fontFamily = root.bar ? root.bar.fontFamily : Style.font.family
    if ("soundsOn" in show) show.soundsOn = root.soundsOn
    if ("soundVolume" in show) show.soundVolume = root.soundVolume
    show.animation = which
    show.armed = true
  }

  // Showtime: the heat cycle played out over the desktop.
  function openShowtime() {
    showtimeLoader.active = false
    showtimeLoader.active = true
    var show = showtimeLoader.item
    if (!show) return
    var win = button.QsWindow.window
    if (win && win.screen) show.screen = win.screen
    var p = button.mapToItem(null, button.width / 2, 0)
    var atTop = !root.bar || root.bar.position !== "bottom"
    var screenH = win && win.screen ? win.screen.height : 0
    show.barAtTop = atTop
    show.originX = p.x
    show.barEdge = atTop ? p.y + button.height : screenH - (win ? win.height : 0) + p.y
    show.mode = root.showtimeMode
    show.celsius = root.units === "C"
    show.soundsOn = root.soundsOn
    show.soundVolume = root.soundVolume
    // On the stage the rocket is the stage's own Peak lifting off.
    show.launch = root.showtimeMode === "stage" && root.readyAnimation === "rocket"
    // Hold the stage long enough for the ready animation to play on it.
    show.chimeOnReady = root.readyAnimation === "off" || show.launch
    show.holdAfterReady = root.readyHold[root.readyAnimation] || 6.2
    show.armed = true
  }

  LazyLoader {
    id: showtimeLoader
    active: false
    source: Qt.resolvedUrl("SessionOverlay.qml")
  }

  Connections {
    target: showtimeLoader.item
    function onFinished() { showtimeLoader.active = false }
    function onReadyMoment() {
      var show = showtimeLoader.item
      if (show && !show.launch) root.playReady("")
    }
  }

  // Wrapped: the recap of your month or year, played over the desktop.
  function openWrapped(data) {
    wrappedLoader.active = false
    wrappedLoader.active = true
    var show = wrappedLoader.item
    if (!show) return
    var win = button.QsWindow.window
    if (win && win.screen) show.screen = win.screen
    show.soundsOn = root.soundsOn
    show.soundVolume = root.soundVolume
    show.celsius = root.units === "C"
    show.play(data)
  }

  LazyLoader {
    id: wrappedLoader
    active: false
    source: Qt.resolvedUrl("WrappedOverlay.qml")
  }

  Connections {
    target: wrappedLoader.item
    function onFinished() { wrappedLoader.active = false }
  }

  LazyLoader {
    id: readyLoader
    active: false
    source: Qt.resolvedUrl("ReadyOverlay.qml")
  }

  Connections {
    target: readyLoader.item
    function onFinished() { readyLoader.active = false }
  }

  Item {
    id: chargeLine
    anchors.horizontalCenter: button.horizontalCenter
    anchors.bottom: button.bottom
    anchors.bottomMargin: Math.max(2, Style.space(3))
    width: Math.max(Style.space(16), button.labelWidth)
    height: Math.max(2, Style.space(2))
    opacity: root.charging || root.burning ? 1 : 0
    Behavior on opacity { NumberAnimation { duration: Style.duration(450); easing.type: Easing.OutCubic } }

    property real breath: 1
    SequentialAnimation on breath {
      running: root.burning && !root.calm && Style.duration(1600) > 0
      loops: Animation.Infinite
      alwaysRunToEnd: true
      // Slow and shallow: it's in view for the whole session.
      NumberAnimation { to: 0.8; duration: Style.duration(1600); easing.type: Easing.InOutSine }
      NumberAnimation { to: 1; duration: Style.duration(1600); easing.type: Easing.InOutSine }
    }

    Rectangle {
      anchors.fill: parent
      radius: height / 2
      color: Util.alpha(root.liveTint, 0.2)
    }
    Rectangle {
      id: chargeFill
      width: parent.width * root.shownCharge
      height: parent.height
      radius: height / 2
      color: Qt.tint(root.liveTint, Util.alpha("#ffffff", 0.6 * root.flare))
      opacity: root.burning ? 0.5 + 0.5 * chargeLine.breath : 1
    }
    // The spark at its head while it charges, and a flare of light along
    // the whole line at Ready.
    Rectangle {
      visible: root.charging && root.shownCharge > 0.02
      x: chargeFill.width - width / 2
      anchors.verticalCenter: parent.verticalCenter
      width: Style.space(6)
      height: width
      radius: width / 2
      color: Util.alpha(Qt.lighter(root.liveTint, 1.4), 0.55)
      Rectangle {
        anchors.centerIn: parent
        width: parent.width * 0.4
        height: width
        radius: width / 2
        color: Qt.tint(root.liveTint, Util.alpha("#ffffff", 0.7))
      }
    }
    Rectangle {
      anchors.centerIn: parent
      width: parent.width * (1 + 0.5 * (1 - root.flare))
      height: Style.space(8)
      radius: height / 2
      color: Util.alpha(Qt.lighter(root.liveTint, 1.3), 0.45 * root.flare)
      visible: root.flare > 0.01
    }
  }

  // Ready: the label hops, so the bar says it too.
  SequentialAnimation {
    id: readyHop
    NumberAnimation { target: button; property: "scale"; to: 1.08; duration: Style.duration(120); easing.type: Easing.OutQuad }
    NumberAnimation { target: button; property: "scale"; to: 1.0; duration: Style.duration(420); easing.type: Easing.OutBack; easing.overshoot: 1.2 }
  }

  // Breathes while the chamber climbs, so a glance at the bar says "almost".
  // Calm motion keeps it steady; the charge line still shows the climb.
  SequentialAnimation on opacity {
    running: root.outputClass === "preheat" && !root.calm && Style.duration(800) > 0
    loops: Animation.Infinite
    alwaysRunToEnd: true
    onRunningChanged: if (!running) root.opacity = 1
    // Shallow, so the temperature stays easy to read at the dip.
    NumberAnimation { to: 0.72; duration: Style.duration(800); easing.type: Easing.InOutSine }
    NumberAnimation { to: 1.0; duration: Style.duration(800); easing.type: Easing.InOutSine }
  }

  // Right-click (hold to heat) and mouse 5 (the forward side button, which
  // WidgetButton doesn't accept) are caught here. Left, middle, the wheel and
  // hover fall through to the button.
  MouseArea {
    anchors.fill: parent
    acceptedButtons: Qt.RightButton | Qt.ForwardButton
    hoverEnabled: false
    onPressed: function(mouse) {
      if (mouse.button === Qt.RightButton) {
        root.holdStart()
        return
      }
      // Boost only means something during a cycle.
      if (root.heatingNow) cli.fire(["heat", "boost"])
    }
    onReleased: function(mouse) { if (mouse.button === Qt.RightButton) root.holdEnd() }
    // Dragging off the label, or the press being taken away, cancels too.
    onExited: root.holdEnd()
    onCanceled: root.holdEnd()
  }
}
