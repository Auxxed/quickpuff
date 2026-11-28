import QtQuick
import QtQuick.Effects
import Quickshell
import Quickshell.Io
import qs.Ui
import qs.Commons
import qs.Commons as Commons
import "../components"

Column {
  id: lightsPage

  // The QuickPuff panel: palette, state and actions.
  property var panel
  width: parent.width
  visible: panel.onLights && panel.connected
  spacing: Style.spacing.panelGap

  // Slides in from the side of the tab it was switched to from.
  transform: Translate { id: pageShift }
  Reveal { panel: lightsPage.panel; target: lightsPage; shift: pageShift; cascade: false; slide: true }

  Section {
    panel: lightsPage.panel
    title: "LEDS"
    glyph: "\uf0eb"

    // Your Peak, showing what its lantern is doing: the profile's colour
    // (or the cycle as it plays) at the chosen brightness.
    Item {
      width: parent.width
      height: lanternArt.height + Style.space(10)

      // The lantern's light blooming round the drawing, as bright as the
      // brightness setting (and in the cycle's colour as it plays).
      Glow {
        hue: Util.alpha(lanternArt.shownTint, 0.4)
        x: lanternArt.x + lanternArt.width * 0.45 - 50
        y: lanternArt.y + lanternArt.height * 0.62 - 50
        opacity: panel.lanternOn ? 0.25 + 0.75 * panel.brightnessLevel / 255 : 0
        scale: lanternArt.width * 3.2 / 100
        Behavior on opacity { NumberAnimation { duration: 400 } }
      }

      PeakArt {
        id: lanternArt
        model: lightsPage.panel.isProxy ? "proxy" : "peak"
        panel: lightsPage.panel
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        width: Style.space(46)
        height: width * 2
        colorway: panel.statusData.product ? String(panel.statusData.product.marketing_name || "") : ""
        tint: panel.cycleOn ? panel.cycleNow : panel.profileTint
        tintGlides: !panel.cycleOn
        glow: panel.lanternOn ? 0.3 + 0.7 * panel.brightnessLevel / 255 : 0.1
        Behavior on glow { NumberAnimation { duration: 300 } }
      }

      Text {
        anchors.left: lanternArt.right
        anchors.leftMargin: Style.space(14)
        anchors.verticalCenter: lanternArt.verticalCenter
        textFormat: Text.PlainText
        text: panel.lanternOn ? "LANTERN ON" : "LANTERN OFF"
        // Neon while it's on: the light's own colour, glowing.
        color: panel.lanternOn ? Qt.tint(panel.foreground, Util.alpha(lanternArt.shownTint, 0.6)) : panel.dim
        layer.enabled: panel.lanternOn
        layer.effect: MultiEffect {
          shadowEnabled: true
          shadowHorizontalOffset: 0
          shadowVerticalOffset: 0
          blurMax: 20
          shadowBlur: 0.5
          shadowColor: Util.alpha(lanternArt.shownTint, 0.6)
        }
        font.family: panel.displayFamily
        font.pixelSize: Math.round(Style.font.caption * panel.displayScale)
        font.weight: Font.DemiBold
        font.letterSpacing: panel.hasDisplayFont ? 1.2 : 0
      }
    }

    SwitchRow {
      panel: lightsPage.panel
      width: parent.width
      label: "Lantern"
      checked: panel.lanternOn
      onToggled: panel.toggleLantern()
    }

    Column {
      width: parent.width
      spacing: Style.space(4)

      Item {
        width: parent.width
        implicitHeight: brightnessLabel.implicitHeight

        Text {
          id: brightnessLabel
          anchors.left: parent.left
          textFormat: Text.PlainText
          text: "Brightness"
          color: panel.foreground
          font.family: panel.fontFamily
          font.pixelSize: Style.font.bodySmall
        }

        Text {
          anchors.right: parent.right
          textFormat: Text.PlainText
          text: Math.round(panel.brightnessLevel / 255 * 100) + "%"
          color: panel.dim
          font.family: panel.fontFamily
          font.pixelSize: Style.font.bodySmall
        }
      }

      PanelSlider {
        width: parent.width
        bar: panel.bar
        minimum: 0
        maximum: 255
        step: 5
        integer: true
        value: panel.brightnessLevel
        onMoved: function(v) { panel.setBrightness(v) }
        onReleased: function(v) { panel.setBrightness(v) }
      }
    }

    SwitchRow {
      panel: lightsPage.panel
      width: parent.width
      label: "Stealth mode"
      checked: panel.stealthOn
      onToggled: panel.toggleStealth()
    }

    StepperRow {
      panel: lightsPage.panel
      width: parent.width
      label: "Turn off after"
      valueText: panel.formatTimeout(panel.lanternTimeoutStops[panel.lanternTimeoutStop])
      canLower: panel.lanternTimeoutStop > 0
      canRaise: panel.lanternTimeoutStop < panel.lanternTimeoutStops.length - 1
      onLower: panel.stepLanternTimeout(-1)
      onRaise: panel.stepLanternTimeout(1)
    }
  }

  Section {
    panel: lightsPage.panel
    glyph: "\uf1fc"
    title: panel.activeProfile
      ? "PROFILE LIGHT · " + String(panel.cleanName(panel.activeProfile.name) || ("Profile " + (panel.currentProfile + 1))).toUpperCase()
      : "PROFILE LIGHT"

    Text {
      width: parent.width
      textFormat: Text.PlainText
      wrapMode: Text.WordWrap
      text: "The color this profile glows with while it heats."
      color: panel.dim
      font.family: panel.fontFamily
      font.pixelSize: Style.font.caption
    }

    Grid {
      id: colorGrid
      width: parent.width
      columns: 9
      rowSpacing: Style.space(6)
      columnSpacing: Style.space(6)
      readonly property real cell: (width - columnSpacing * 8) / 9

      Repeater {
        model: panel.colorPalette

        Rectangle {
          id: swatchChip
          required property var modelData
          readonly property bool picked: panel.activeProfile
            && String(panel.profileColor(panel.currentProfile, panel.activeProfile.color)).toLowerCase() === String(modelData).toLowerCase()
          width: colorGrid.cell
          height: colorGrid.cell
          radius: width / 2
          color: String(modelData)
          border.width: picked ? 2 : 1
          border.color: picked ? panel.foreground : Util.alpha(panel.foreground, 0.35)
          scale: swatchMouse.pressed ? 0.9 : (swatchMouse.containsMouse ? 1.15 : (picked ? 1.06 : 1))

          Behavior on scale { NumberAnimation { duration: 180; easing.type: Easing.OutBack } }

          // Glow ring around the colour the profile wears.
          Rectangle {
            z: -1
            anchors.centerIn: parent
            width: parent.width + Style.space(8)
            height: width
            radius: width / 2
            color: Util.alpha(String(swatchChip.modelData), swatchChip.picked ? 0.3 : 0)

            Behavior on color { ColorAnimation { duration: 200 } }
          }

          Text {
            anchors.centerIn: parent
            visible: swatchChip.picked
            textFormat: Text.PlainText
            text: "\uf00c"
            color: panel.inkOn(swatchChip.modelData)
            font.family: panel.fontFamily
            font.pixelSize: Style.font.caption
          }

          // Picking it sends a ring of its colour out, and lights the Peak.
          Rectangle {
            id: swatchRipple
            anchors.centerIn: parent
            width: parent.width
            height: width
            radius: width / 2
            color: "transparent"
            border.width: 2
            border.color: String(swatchChip.modelData)
            opacity: 0
          }
          ParallelAnimation {
            id: swatchRippleAnim
            NumberAnimation { target: swatchRipple; property: "scale"; from: 1; to: 2.4; duration: 620; easing.type: Easing.OutCubic }
            NumberAnimation { target: swatchRipple; property: "opacity"; from: 0.9; to: 0; duration: 620; easing.type: Easing.InQuad }
          }

          MouseArea {
            id: swatchMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: {
              swatchRippleAnim.restart()
              lanternArt.pulse()
              panel.applyLightColor(String(swatchChip.modelData))
              if (panel.pickerOpen) panel.seedPicker(String(swatchChip.modelData))
            }
          }
        }
      }

      // Rainbow chip that opens the colour wheel. Wears the custom
      // colour (with a check) while the profile is on one.
      Item {
        width: colorGrid.cell
        height: colorGrid.cell
        scale: customMouse.pressed ? 0.9 : (customMouse.containsMouse ? 1.15 : (panel.pickerOpen || panel.customLight ? 1.06 : 1))

        Behavior on scale { NumberAnimation { duration: 180; easing.type: Easing.OutBack } }

        Rectangle {
          anchors.centerIn: parent
          width: parent.width + Style.space(8)
          height: width
          radius: width / 2
          color: Util.alpha(panel.customLight ? panel.activeLightHex : panel.foreground, panel.pickerOpen || panel.customLight ? 0.3 : 0)

          Behavior on color { ColorAnimation { duration: 200 } }
        }

        ConicalRing {
          panel: lightsPage.panel
          anchors.fill: parent
          rotating: customMouse.containsMouse || panel.pickerOpen
        }

        Rectangle {
          anchors.centerIn: parent
          width: parent.width * 0.56
          height: width
          radius: width / 2
          color: panel.customLight ? panel.activeLightHex : Commons.Color.background
          border.width: 1
          border.color: Util.alpha(panel.foreground, 0.35)

          Text {
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: panel.customLight ? "\uf00c" : (panel.pickerOpen ? "\uf00d" : "+")
            color: panel.customLight ? panel.inkOn(panel.activeLightHex) : panel.foreground
            font.family: panel.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
        }

        MouseArea {
          id: customMouse
          anchors.fill: parent
          hoverEnabled: true
          cursorShape: Qt.PointingHandCursor
          onClicked: panel.togglePicker()
        }
      }
    }

    // The colour wheel opens by unfolding (and folds away again), and the
    // panel glides down just far enough to show all of it.
    Item {
      id: pickerHolder
      width: parent.width
      readonly property bool wanted: panel.pickerOpen && panel.onLights
      property real openK: wanted ? 1 : 0
      Behavior on openK { NumberAnimation { duration: 340; easing.type: Easing.OutCubic } }
      height: pickerLoader.item ? pickerLoader.item.implicitHeight * openK : 0
      visible: openK > 0.002
      clip: true

      Loader {
        id: pickerLoader
        width: parent.width
        active: pickerHolder.wanted || pickerHolder.openK > 0.002
        opacity: pickerHolder.openK
        sourceComponent: ColorPicker { panel: lightsPage.panel }
        onLoaded: Qt.callLater(function() {
          if (!pickerLoader.item) return
          var view = panel.scrollView
          var bottom = pickerHolder.mapToItem(panel.contentColumn, 0, pickerLoader.item.implicitHeight).y
          var want = Math.max(view.contentY, bottom - view.height)
          if (want > view.contentY + 1) {
            pickerScroll.to = want
            pickerScroll.restart()
          }
        })
      }
    }
    NumberAnimation {
      id: pickerScroll
      target: panel.scrollView
      property: "contentY"
      duration: 420
      easing.type: Easing.OutCubic
    }

  }

  CycleSection { panel: lightsPage.panel }

  AmbientSection { panel: lightsPage.panel }

  MyLightsSection { panel: lightsPage.panel }

}
