"""The panel is built the first time it's opened, not at shell startup.

Panel.qml is most of the plugin's memory, and the bar builds a widget per
monitor, so BarWidget.qml keeps the panel's Loader inactive until something
opens it. These checks keep it that way, keep every way in (a click, the IPC
target, the shell's summon and toggle, a tab by name) opening it on the first
try, and keep the panel free of anything that has to run while it's closed.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BAR = (ROOT / "BarWidget.qml").read_text()
PANEL = (ROOT / "Panel.qml").read_text()
PAGES = {p.name: p.read_text() for p in sorted((ROOT / "pages").glob("*.qml"))}


def _body(src: str, start: int) -> str:
    """The text between the brace at or after `start` and its match."""
    i = src.index("{", start) + 1
    depth = 1
    begin = i
    while depth:
        depth += (src[i] == "{") - (src[i] == "}")
        i += 1
    return src[begin : i - 1]


def _blocks(src: str, type_name: str):
    for match in re.finditer(rf"(?<![\w.]){type_name}\s*\{{", src):
        yield src[: match.start()].count("\n") + 1, _body(src, match.start())


def _function(src: str, name: str) -> str:
    match = re.search(rf"\bfunction {name}\(", src)
    assert match, f"no function {name}()"
    return _body(src, match.end())


def _panel_loader() -> str:
    found = [body for _, body in _blocks(BAR, "Loader") if re.search(r"\bid:\s*panelLoader\b", body)]
    assert len(found) == 1
    return found[0]


def _on_loaded() -> str:
    loader = _panel_loader()
    return _body(loader, loader.index("onLoaded:"))


def test_the_panel_loader_starts_inactive():
    loader = _panel_loader()
    assert "Panel.qml" in loader
    assert re.search(r"^\s*active:\s*false\s*$", loader, re.M)
    # No other value or binding for it, and nothing that loads it eagerly.
    assert len(re.findall(r"\bactive:", loader)) == 1
    assert "asynchronous" not in loader
    assert not re.search(r"Component\.onCompleted[^\n]*panelLoader\.active", BAR)


def test_open_and_toggle_build_the_panel_when_it_is_missing():
    for name in ("open", "togglePanel"):
        assert "requestPanel(" in _function(BAR, name), name
    request = _function(BAR, "requestPanel")
    assert "pendingOpen = wanted" in request
    assert re.search(r"if \(wanted\) panelLoader\.active = true", request)
    # Closing before it exists drops a pending open (and tab).
    close = _function(BAR, "close")
    assert "pendingOpen = false" in close
    assert 'pendingPage = ""' in close


def test_a_pending_open_is_carried_out_once_loaded():
    loaded = _on_loaded()
    inject = loaded.index("root.injectPanel()")
    consume = loaded.index("root.pendingOpen = false")
    opens = loaded.index("panel.open()")
    # Wired to the bar first, so the card has its anchor when it opens.
    assert inject < consume < opens


def test_a_tab_asked_for_before_the_panel_exists_waits_for_it():
    open_page = _function(BAR, "openPage")
    assert "root.open()" in open_page
    assert "root.showPage(name)" in open_page
    assert "root.pendingPage = name" in _function(BAR, "showPage")
    assert re.search(r"panel\.page = root\.pendingPage", _on_loaded())


def test_nothing_reaches_into_a_panel_that_may_not_exist():
    # Every line that dereferences panelLoader.item tests it first.
    unguarded = [
        line.strip()
        for line in BAR.splitlines()
        if "panelLoader.item." in line
        and line.index("panelLoader.item") == line.index("panelLoader.item.")
    ]
    assert unguarded == []


def test_the_bar_still_sees_open_and_close_before_the_panel_exists():
    # Bar.findPanelWidget skips a widget whose `opened` is undefined.
    assert re.search(r"readonly property bool opened: panelLoader\.item \?[^\n]*: false", BAR)
    assert re.search(r"readonly property bool popoutSwitchClosing: panelLoader\.item \?[^\n]*: false", BAR)


def test_the_panel_answers_no_ipc_and_holds_no_shortcuts():
    # The IPC target lives on the bar widget; anything in the panel would be
    # missing until its first open.
    assert re.search(r"^\s*manageIpc:\s*false\s*$", PANEL, re.M)
    for name, src in {"Panel.qml": PANEL, **PAGES}.items():
        for needle in ("IpcHandler", "ShellIpc", "GlobalShortcut"):
            assert needle not in src, f"{name}: {needle}"


def test_the_panel_only_runs_its_loops_while_open():
    # Kept after its first open, it still costs nothing while closed.
    loops = []
    for type_name in ("Timer", "FrameAnimation", r"\w*Animation on \w+"):
        for line, body in _blocks(PANEL, type_name):
            own = re.sub(r"\{[^{}]*\}", "", body)
            repeats = type_name == "FrameAnimation" or "repeat: true" in own or "Animation.Infinite" in own
            if repeats:
                loops.append((line, re.search(r"running:\s*([^\n]*)", own)))
    assert loops
    assert [line for line, running in loops if not running or "opened" not in running.group(1)] == []
