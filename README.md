# DCS Focus

A tiny Windows app that brings **DCS World** back to the foreground when you press a
button on your joystick or throttle — even while you are in another app (browser,
TeamSpeak, SimAppPro, briefing PDF…).

**Download:** [latest release](https://github.com/vspatrick/dcs-focus/releases/latest) —
portable exe, no Python needed.

- Works while another window is focused, in windowed, borderless and exclusive
  fullscreen DCS.
- Reads controllers with **DirectInput**, the same API DCS uses, so devices show their
  real names (`Throttle - HOTAS Warthog`, `vJoy Device`, …) and all buttons work.
- **Learn** grabs the device *and* the button from one press — no guessing which of
  your controllers is which.
- Optional **axis trigger**: moving the stick (or any other axis) also brings DCS
  forward, with an 8% deadzone and a cooldown so drift and flying don't spam it.
- Optional **any-button trigger**: any button on any connected controller brings DCS
  forward, not just the learned one.
- **Startup launcher**: a user-managed list of programs (SimShaker, OpenTrack, voice
  chat…) started in order when DCS Focus opens, with a configurable delay (2000 ms by
  default) before each one, skipping anything already running.
- **Close all & exit** button: asks the listed programs to close (WM_CLOSE), terminates
  the stragglers, then quits DCS Focus. Programs the app started are also closed when
  you simply close the window.
- Targets DCS by process name (`DCS.exe`), so it survives DCS updates and title changes.
- Restores DCS if it is minimized, and does nothing when DCS is already in front.
- **Remembers its window position** (multi-monitor aware) and reopens there next time.
- Pure Python standard library — no `pip install`, no service, no background tray app.

## Requirements

Windows 10/11. The ready-built `dist\DCS Focus.exe` needs nothing else. Running the
script directly needs Python 3.9+ with tkinter (python.org and Miniconda/Anaconda
builds include it).

## Build the exe

`build-exe.bat` produces a single-file, windowed executable with the app icon and
version info:

```
dist\DCS Focus.exe
```

Settings and the log live **next to the exe** (`dist\settings.json`,
`dist\dcs_focus.log`), so the `dist` folder is portable — copy it anywhere. The script
also works with no Python installed on the target PC; the first start takes a second
longer while it unpacks. When the exe exists, `run-dcs-focus.bat` and
`run-headless.vbs` use it automatically.

Rebuild after changing `dcs_focus.py` by running `build-exe.bat` again (it regenerates
`dist\DCS Focus.exe` and refreshes `dist\settings.json`).

## Quick start

1. Double-click **`run-dcs-focus.bat`** (starts without a console window), or run
   `python dcs_focus.py`.
2. **Learn** — click **Learn…**, then press the button you want to use. The app records
   the controller and the button number itself and starts watching.
3. **Target window** — start DCS, press *Refresh* next to *Window*, and pick the DCS
   window. It stores `DCS.exe` and clears the title filter, which is the most
   update-proof match. You can also type *Process* `DCS.exe` and leave *Title contains*
   empty.
4. Press **Start monitoring** (or leave *Start monitoring when the app opens* checked).
   Settings are saved as you go.

If you also want the stick to bring DCS back, tick **Also focus when a stick/throttle
axis moves**. It listens to every connected controller, so the stick triggers even when
the button lives on the throttle (or on a vJoy device).

**Focus when a joystick button is pressed** can be unticked to run axis-only (or to pause
the button trigger). **Also focus on any joystick button** ignores the learned number and
fires on every button of every connected controller — including controllers other than
the one the button was learned on. At least one trigger must stay enabled.

## Start programs with DCS Focus

*Programs to start when DCS Focus opens* is a launcher for companion tools:

- **Add…** picks an `.exe`, `.bat`, `.cmd` or `.lnk` and asks for optional arguments.
- **Edit…** changes the arguments, **Remove** deletes, **Up/Down** set the start order.
- **Delay** is the wait before each program (2000 ms by default; 0 starts them back to
  back). Every program waits its own delay, so entry 3 starts `3 × delay` after launch.
- **Skip programs that are already running** checks the process list by executable name
  and leaves an already-running copy alone.

The list runs once, at app start, in parallel with the joystick monitoring — starting
DCS Focus at login therefore starts your tools too. Every program it starts is recorded
by process id in `launched.json` (next to the exe), together with child processes, so
it can be shut down again later. Shortcuts (`.lnk`) are launched through the shell and
resolved to their real executable (including MSI "advertised" shortcuts), so the
running-check and the close button see the actual process name.

Programs that open a window will take the foreground as they start; background tools
(SimShaker, OpenTrack, voice chat) usually don't.

The **✕ Close all & exit** button (bottom right) shuts the programs down before
quitting: it posts `WM_CLOSE` to their windows, waits, then terminates whatever is
left — including child processes. It asks first when something is running.

Closing the window with **X** does the same for the programs DCS Focus launched,
without asking. Programs you started yourself and only listed are left alone unless
you use the button.

Now alt-tab to anything and press your button: DCS comes forward. Other apps are
unaffected — only this process listens for that button.

`settings.json` stores the controller **GUID**, its name, the button number and the
target, so replugging a device keeps working as long as it reports the same GUID.

## Start with Windows (optional)

1. Press `Win+R`, type `shell:startup`, press Enter.
2. Right-click in that folder → *New → Shortcut*, and point it at
   `run-headless.vbs` in your DCS Focus folder for a silent background monitor,
   or at `run-dcs-focus.bat` if you want the window each time.
3. If you play DCS **as administrator**, the shortcut must run elevated too:
   right-click the shortcut → *Properties* → *Advanced* → *Run as administrator*.

To remove it again, delete the shortcut.

## Command line

| Command | What it does |
| --- | --- |
| `python dcs_focus.py` | normal GUI (or `dist\DCS Focus.exe` with no Python) |
| `python dcs_focus.py --list` | list controllers (names + GUIDs) and open windows, then exit |
| `python dcs_focus.py --watch` | print timestamped presses: `vJoy Device  button 13` |
| `pythonw dcs_focus.py --headless` | monitor with the saved settings, no window |
| `pythonw dcs_focus.py --headless --verbose` | same, with debug details in the log |
| `--device "<GUID>" --button 3 --process DCS.exe` | one-off overrides for `--headless` |

Diagnostics and focus results are written to `dcs_focus.log` (rotated, max ~256 KB).

## How it works

- Controllers are polled through DirectInput every 15 ms. Input is read in the
  background, independent of which window has focus and of DCS's own bindings.
- A press only counts after it survives two consecutive polls (~15 ms), and a freshly
  acquired device gets 1.5 s to settle. That filters the phantom button edges some
  drivers (vJoy in particular) emit right after acquisition.
- With the axis option on, each axis is compared to its value at the last trigger; a
  change of more than 8% of that axis' range counts as input. Triggers are rate
  limited to one per 1.2 s, and while DCS is already focused every axis is ignored
  silently (so flying never touches the foreground).
- On the rising edge of your button (when that trigger is enabled), on any button when
  the any-button option is on, or on an axis move, the app enumerates top-level windows,
  matches them by process name (and optionally a title substring), and prefers the
  largest, non-minimized match — DCS shows a small splash window from the same process.
- Bringing a window forward is attempted in escalating steps: `SetForegroundWindow`,
  then `AttachThreadInput` + `BringWindowToTop`, then an ALT-tap unlock, then
  `SwitchToThisWindow`, with a short grace period before it reports failure.
- Its own window position is saved on close (`window_x`/`window_y` in
  `settings.json`). On start it is checked against the monitor work areas, so a
  position on a disconnected monitor falls back to the default placement.

## Troubleshooting

**The button is not detected.** Run `python dcs_focus.py --watch` and press it. If
nothing prints, try *Learn* in the GUI (it checks every connected controller). Note
that many HOTAS setups are mirrored into a virtual **vJoy** device (Joystick Gremlin,
HidHide, some vendor tools): the physical device and `vJoy Device` can both report the
press, or only the vJoy one if the physical device is hidden from other apps. Learning
picks whichever device actually reports it — both work.

**Wrong button number.** Press *Learn* instead of typing a number; devices number their
buttons differently from DCS in some cases (hats/POVs are not buttons).

**Axis movement does not trigger.** Hats/POV switches are not axes, and axes need about
8% of their travel to count. Run `--watch` and move the stick to confirm the device is
reporting. If the axis only moves a little, enable *Also focus when a stick/throttle
axis moves* and check the log (`--headless --verbose`) — `axis ignored: DCS already in
the foreground` means it is working but DCS had focus.

**DCS keeps grabbing the foreground while I type.** A noisy axis can exceed the
deadzone; uncheck the axis option, or recalibrate the stick in Windows (*Set up USB
game controllers → Properties → Settings → Calibrate*). The 1.2 s cooldown limits it.

**"DCS window not found".** DCS is not running yet, or the wrong window was picked.
Start DCS, press *Refresh* in the *Target window* box and pick it again. The title
changes with DCS versions, which is why the process filter exists; leave the title
filter empty unless you have several `DCS.exe` windows.

**"Windows refused to bring DCS forward".** If DCS runs elevated and DCS Focus does
not, Windows blocks focus changes between privilege levels — run DCS Focus as
administrator as well. It can also happen when another app grabs the foreground at
that exact moment; press the button again.

**Nothing happens in exclusive fullscreen.** Exclusive fullscreen is a DirectX mode
that cannot be backgrounded; the app still works in borderless/windowed fullscreen,
which is what most DCS players use.

**Two copies running.** Each copy polls and focuses independently, which is harmless
but unnecessary — keep just one window or one `run-headless.vbs` shortcut.

**My program list keeps disappearing.** DCS Focus writes `settings.json` when it
closes, so hand-edits made while the app is running are overwritten by the copy in
memory. Edit the file only while the app is closed, or use **Add…** in the window
(which saves immediately).

## Files

| File | Purpose |
| --- | --- |
| `dist\DCS Focus.exe` | standalone build (no Python needed) |
| `dcs_focus.py` | the app source (GUI, DirectInput code, watcher, CLI) |
| `settings.json` | saved controller GUID, button, target, window position (created automatically) |
| `launched.json` | programs this app started, with their process ids (created automatically) |
| `build-exe.bat` | rebuilds the exe (`PyInstaller`, icon + version info) |
| `icon.ico`, `version.txt` | build resources |
| `run-dcs-focus.bat` | starts the GUI (exe if built, else Python) |
| `run-headless.vbs` | silent background start, for the Startup folder |
| `dcs_focus.log` | diagnostics log |
