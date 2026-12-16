# app_launcher.py

App lifecycle management

Its flags and its one-line entry are in [SKILL.md](../SKILL.md); this file is the
detail: what each mode does, what it prints, and how it fails.

- Launch apps by package name. `--launch` **waits for Android's launch report**
  (`am start -W`) and fails unless it exits 0 with `Status: ok`. `Status: ok`
  means Android accepted the launch, not that the app is on screen or still
  running: an activity that throws in `onCreate` reports it too, with no
  `TotalTime`. A caller that needs the app's screen in front checks for it
  separately. The message names the activity Android reported and its
  `TotalTime`, or says there was none.
- `--install` passes `-r` and reports adb's own reason when the package manager
  refuses the APK (`INSTALL_FAILED_...`), from stderr's last line. It never
  downgrades (`-d`) or uninstalls first.
- Terminate apps
- Install/uninstall APKs
- Deep link navigation. `--open-url` waits the same way `--launch` does and
  fails when the intent resolves to nothing, rather than reporting a URL it
  merely handed to the system.
- `--restart PKG` terminates then launches; `--activity NAME` picks the activity for
  `--launch`/`--restart`; `--args KEY=VALUE` (repeatable) passes an intent string extra
  (`am start --es KEY VALUE`)
- List installed packages (`--filter TEXT` narrows `--list`)
- Check app state
