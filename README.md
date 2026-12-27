# Torn status widget

A small desktop card for Windows, macOS and Linux showing your Torn location/status, cash on hand,
energy, nerve, happy, life, chain, drug/medical/booster cooldowns, virus programming, city bank
investment, and your organized crime with any open roles and missing tools. It updates every 30 seconds,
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
`money`, `travel`, `virus`, `organizedcrime`, and Torn `items` (for tool names). A key made without the
last three still works, but the virus and organized crime rows say "Needs a new key". An existing Limited or Full access key works too, but can read far more.

The key is kept in Windows Credential Manager, macOS Keychain or the Linux Secret Service. If none
is available it goes in an owner-only file in your config folder; hover over the footer right after
connecting to see which. It is only ever sent to `api.torn.com`.

## Using it

Drag it anywhere. The ⋯ menu (or right-click) has Keep on top, Change/Forget API key, and Quit.
Ctrl+C in the terminal that started it also quits.
On Wayland, the compositor controls "keep on top" and window position, so use its own pin or rule.

## Test

    uv run test_torn_widget.py
