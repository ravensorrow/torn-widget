# Torn status widget

A small desktop card for Windows, macOS and Linux showing your Torn location/status, cash on hand,
energy, nerve, happy, life, chain, drug/medical/booster cooldowns, virus programming, city bank
investment, your organized crime with any open roles and missing tools, and your current or latest race.
Virus, bank and race only appear when there is something to show. It updates every 30 seconds,
and countdowns tick live in between.

## Install

The widget needs [uv](https://docs.astral.sh/uv/), which fetches Python and the packages for you.

### 1. Install uv

**Windows** (PowerShell):

    winget install --id=astral-sh.uv -e

Without winget:

    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

**macOS** (Terminal), with Homebrew:

    brew install uv

Without Homebrew:

    curl -LsSf https://astral.sh/uv/install.sh | sh

**Linux**:

    curl -LsSf https://astral.sh/uv/install.sh | sh

On Arch or Omarchy, use `sudo pacman -S uv` instead.

Then open a **new** terminal and check that `uv --version` works.

If Windows says `uv` is not recognized, close every Windows Terminal window and open it again. A new
tab or PowerShell session isn't enough, because it keeps the old PATH.

### 2. Get the code

    git clone https://github.com/ravensorrow/torn-widget.git
    cd torn-widget

To update later, run `git pull` in that folder.

### 3. Run it

The same command works on all three systems:

    uv run torn_widget.py

The first run downloads the packages (about 90 MB), so it takes longer. Add `--demo` to see sample
data without a key. On Windows, this avoids keeping a console window open:

    uv run --gui-script torn_widget.py

If Linux reports that the Qt platform plugin "xcb" could not be loaded, install the missing library:
`sudo apt install libxcb-cursor0` on Debian or Ubuntu.

## API key

**Create a key** opens Torn with only the needed permissions selected: `basic`, `bars`, `cooldowns`,
`money`, `travel`, `virus`, `organizedcrime`, `races`, `racingrecords`, plus Torn `items` and Racing
`tracks` for names. A key made without the newer ones still works, but the parts it can't read say "Needs a
new key". An existing Limited or Full access key works too, but can read far more.

The key is kept in Windows Credential Manager, macOS Keychain or the Linux Secret Service. If none
is available it goes in an owner-only file in your config folder; hover over the footer right after
connecting to see which. It is only ever sent to `api.torn.com`.

## Using it

Drag it anywhere. The ⋯ menu (or right-click) has Keep on top, Start at sign-in, Change/Forget API key,
and Quit.
Ctrl+C in the terminal that started it also quits.
On Wayland, the compositor controls "keep on top" and window position, so use its own pin or rule.

**Start at sign-in** is off until you turn it on, and only affects your own account. If you move the
folder, turn it off and on again from the new place. It adds:

- Windows: a `torn-widget` value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. If you
  disable it in Task Manager, enable it again there; the menu can't see that setting.
- macOS: `~/Library/LaunchAgents/torn-widget.plist` (not tested on a Mac yet).
- Linux: `~/.config/autostart/torn-widget.desktop` (not tested at a real sign-in yet). Your desktop has to
  support XDG autostart. Plain Hyprland doesn't, but Omarchy starts it through uwsm, which should.

## Races

A finished race stays for 24 hours, until you press × or join another one. Torn's racing API doesn't report
the current lap or prizes, so the lap is an estimate (`~`) from your lap record in that car, and the pot
is the entry fees added up. Item prizes aren't shown.

## Test

    uv run test_torn_widget.py
