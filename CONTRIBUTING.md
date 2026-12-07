# Contributing

Thanks for looking. QuickPuff is a small Linux project. The most useful help is a report from a device that is not already on the author's desk, especially a Proxy.

## Before you open an issue

Run `quickpuff doctor` and paste the output. Say whether you have a Peak Pro or a Proxy, the colourway, and the firmware string from the Device tab if you can get it.

Leave these out of the issue, the logs you paste, and any screenshot:

- Bluetooth MAC addresses
- serial numbers
- usage history with real dates, streaks, or lifetime counts

If a log line needs an address, `AA:BB:CC:DD:EE:FF` is enough.

There is a template for bugs and another for device reports. Use the device one when something works or fails on hardware, even if you would not call it a bug. Proxy support is written against the protocol and the unit tests. It still needs someone to try it on a real Proxy.

## Working on the code

```bash
git clone https://github.com/Auxxed/quickpuff.git
cd quickpuff
./install.sh
~/.local/share/quickpuff/venv/bin/pip install --require-hashes --no-deps -r requirements-dev.txt
~/.local/share/quickpuff/venv/bin/python -m pytest
```

`./install.sh` with no Omarchy install nearby still sets up the daemon and the `quickpuff` command. The Development section of the README has the layout: `Panel.qml` holds the state, `pages/` is the tabs, `components/` is the reusable pieces, and `ready/` is one file per ready animation.

Keep a virtual environment outside the checkout. `omarchy plugin` refuses symlinks inside a plugin folder, and a venv is full of them.

The automated tests cover the logic that does not need a radio. The Bluetooth layer needs a real Peak or Proxy, so it is not in CI. If you change a command that talks to the device, say in the pull request what you tried on hardware and what you could not.

QML tests (hold to heat only fires on a full hold):

```bash
QT_QPA_PLATFORM=offscreen /usr/lib/qt6/bin/qmltestrunner -input tests/qml
```

## License

QuickPuff is [MIT](LICENSE). By contributing, you agree your changes are under that same license.
