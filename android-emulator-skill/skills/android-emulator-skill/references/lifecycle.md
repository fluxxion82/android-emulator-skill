# lifecycle.py

What an app shows after Android kills its process in the background

Its flags and its one-line entry are in [SKILL.md](../SKILL.md); this file is the
detail: what each mode does, what it prints, and how it fails.

## `--process-death PACKAGE`

Takes the app in front, sends it home, kills its process as the system kills
a background app, brings it back, and reports what changed. Run it with the
screen you want to check open and filled in.

- **Before anything is changed** it checks that `PACKAGE` (compared exactly,
  never as a prefix) has the focused activity, with that activity's own
  window focused for the same user; that
  the activity record is the one the focus names (component, task, user),
  `RESUMED`, in its default-named process (the one named exactly as the
  package, by both `processName=` and its `ProcessRecord`) and that `pidof`
  lists that process's pid; that the task's base intent can be sent again and
  names one of `PACKAGE`'s own activities; and that the screen can be
  captured, with the focus reading the same before and after the dump. Any
  of these failing is a refusal at stage `precondition`, exit 1,
  with nothing sent.
- **HOME**, then the activity record is polled until it is `STOPPED` (about
  10 s; each read bounded by what is left, and by at least 1 s). The focus leaves the app while it
  is only `PAUSED`, and `am kill` does nothing to a paused app. Not stopped in
  time, its record unreadable, or stopped with its record no longer as it was
  in front (component, task, user, process, pid): stage `stop`, exit 1, not
  killed; the app is left in the background.
- **`am kill --user U PACKAGE`**, U the user in front, then `pidof` until it
  no longer lists the activity's pid (about 10 s). `am kill` prints nothing
  and exits 0 whether it killed or not, so the pid is the evidence
  (`process.watched`). It removes the package's background processes for
  that user, as Android scopes it, not only the one watched. Whatever `pidof`
  still lists (another user's process of the same name, say) is
  `listed_after_kill`. Still running, or an answer it cannot read: stage
  `kill`, exit 1, no return and no difference.
- **The return** sends the task's base intent again (`am start -W --user U -n
  <component> -a MAIN [-c CATEGORY ...]`), read from `dumpsys activity
  recents` by the task's id: the action, categories and component the task
  was started with. Intent matching ignores the flags a launcher adds, so
  they are not sent. A different intent stacks a new activity on the task
  instead of bringing it back, so a base intent with any other field, or a
  `cmp=` or `cat=` in a shape it does not read, or an action other than
  `MAIN`, is refused before HOME, by the field's name, never its value: a
  deep link's data can carry a token. A field is named only as one of the
  names Android prints (`act`, `dat`, `typ`, `pkg`, ...); any other part is
  said as a part that names no field. Not
  accepted: stage `return`, exit 1, with what Android said. No answer in
  time is the same refusal, said as not knowing whether it was accepted;
  so is exit 255 with no `Status:` or `Error:` line, which is how adb ends
  a shell whose device went away. A `Status: ok` from a call that did not
  end 0 is the same refusal, said as Android accepting the return.
- **Back**: the focus is polled until the activity's own window has it,
  for the same user (right after a launch the window line can read `null`;
  an overlay is waited out), the pid is read once, and the screen is captured
  and compared. The dump counts only when the focus reads the same before
  and after it: when it moved (an app can hand the activity that came back
  on to another, a login, say) the wait, the pid read and the capture are
  made again, up to three captures (each with the screen reader's own
  retries), and an activity handed on to is the answer below. Still moving
  after the third: stage `capture`, exit 1, with `came_back` null. The
  focus is compared by record, task, user and window, the window's own id
  included. A different activity coming back is the answer, exit 0,
  without a difference (`came_back: "different_activity"`); so is the same
  activity in another task or for another user (`different_instance`).
  Another window still in front after the wait, a capture that fails, or a
  dump that holds no node of `PACKAGE`: stage `capture`, exit 1. A pid read
  that fails here is said (`after_answer: "unknown"`), not refused. The text
  says "back as pid N" only when `pidof` lists that one pid and it did not
  outlive the kill; otherwise it says what `pidof` listed.
- The device going away is exit 3 when adb says so; from HOME on, the
  answer carries what was done so far. So does an adb failure of HOME, the
  kill, the start or a capture (exit 1), with its stage; a read that fails
  while waiting is an unknown answer, said as such. A command the device
  goes away under can be said as that command's failure (exit 1;
  known-gaps.md).

It never force-stops, uninstalls, clears data or a log, or changes a setting.

## The difference

Only `PACKAGE`'s nodes are compared, and of those only the controls: a node
with text, a description, a checkbox's state, or a resource id of the app's
own. The window's frame (`android:id/...`) is not one.

- Matched by resource id where the app gave one. An id naming several
  controls is matched in order, said as `resource-id, N before and M after`,
  and marked uncertain. Without an id, by class and position in the tree
  (`structure`), always uncertain. An id is never matched with a position.
- Compared: the text, `checked` and `selected`. A password field's text and
  description are withheld (`withheld: true`, `text` and `description`
  null); only whether the text changed is said. A password field is a
  control even when empty. One on either screen withholds, on both, every
  control sharing its class (an `EditText`'s: every field) or its id as
  dumped (an `android:id/...` one too, though it is not matched by): which
  control is which is a guess, and an id, a class or a place can change
  between the two.
- Every control of both screens is matched. Each list lists up to 400 in
  screen order; when it is cut, the changed ones are picked first and the
  rest are counted under `truncated`.

It is what the dump shows, not a verdict on the app's state: what the dump
does not hold and state no control shows are not compared, and "unchanged"
means the dump shows the same.

## Output

Text, three or four lines: the pids before and after; the route and what
came back; the controls that changed (`state_field text 'typed' -> ''`, the
first six); then the counts of controls added and removed, matched by
structure, matched by an id several controls share, and past the bound. A
different activity or task coming back is the third line instead.
`--verbose` adds every listed matched control.

`--json`: `success`, `package`, `serial`, `stage`, `focus.before` / `focus.after`
(`component`, `record`, `task`, `user`, `window`, `window_user`), `process`
(`watched`, `before`, `disappeared`, `seconds`, `listed_after_kill`, `after`,
`after_answer`),
`stopped` (`state`, `seconds`), `route` (`task`, `intent` -- only one it
would send, one it can send again of `PACKAGE`'s own, else null -- `sent`, `status`,
`reported`, `brought_to_front` -- true for Android's task-to-front warning whatever followed it, else null when Android's answer is not known),
`came_back` (`same_record`, `same_activity`, `different_activity`,
`different_instance`), `difference` (`matched` -- each
listed control with `before`, `after`, `match`, `uncertain`, `changed` --
`added`, `removed`, the totals `changed`, `uncertain` and `counts`, and
`truncated`), `difference_unavailable`, `sent` (every command sent that can
change something, in order, whether or not it took effect) and `limits`. A
refusal carries the same keys after `error` and `remedy`, except an adb
failure before HOME (the device gone included), which is the plain refusal.

## Device

Without `--serial`, the one ready emulator; a phone only by its exact serial,
as `build_and_test.py --run`. Every call goes by the transport `adb devices
-l` listed the device on when it was chosen (`adb -t N`), so a device that
leaves adb and is listed again, rebooted or replaced on its serial, answers
none of them (exit 3), with `--run`'s limits: a network device adb
reconnects by itself, and an adb server restarted during the run. Its boot id is read before anything else and again right before
HOME, the kill and the return: a device in another boot is exit 3, and the
command is not sent.
