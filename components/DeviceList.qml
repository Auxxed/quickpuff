import QtQuick
import Quickshell
import qs.Ui
import qs.Commons
import qs.Commons as Commons
// The other Peaks and Proxies QuickPuff knows, one row each with that
// device's own outline and colourway. A tap connects to it; the daemon lets
// go of the one it holds first, since there is one link at a time.
Column {
  id: deviceList

  // The QuickPuff panel: palette, state and actions.
  property var panel
  // Known devices from status ("devices"), the current one left out.
  property var devices: []

  spacing: Style.spacing.controlGap

  Repeater {
    model: deviceList.devices

    ActionButton {
      id: deviceRow
      required property var modelData
      required property int index
      panel: deviceList.panel
      width: deviceList.width
      // Tall enough for the outline to read; at chip height it's a smudge.
      height: Math.max(implicitHeight, Style.space(46))
      transform: Translate { id: rowShift }
      ListEnter { target: deviceRow; shift: rowShift; index: deviceRow.index; fresh: deviceList.visible }
      label: String(modelData.name || modelData.label || "Puffco")
        + (modelData.label && modelData.label !== modelData.name ? "  \u00b7  " + String(modelData.label) : "")
      glyph: "\uf0ec"
      tint: Commons.Color.accent
      leading: true
      onActivated: deviceList.panel.switchDevice(modelData)

      PeakArt {
        panel: deviceList.panel
        anchors.right: parent.right
        anchors.rightMargin: Style.space(10)
        anchors.verticalCenter: parent.verticalCenter
        height: parent.height - Style.space(6)
        width: height / 2
        model: deviceRow.modelData.family === "proxy" ? "proxy" : "peak"
        colorway: String(deviceRow.modelData.colorway || "")
        tint: deviceList.panel.dim
        glow: 0.15
        asleep: true
      }
    }
  }
}
