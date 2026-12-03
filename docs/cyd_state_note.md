# Two surfaces, one truth: CYD and console state

A scenario-driven analysis of front-panel state synchronisation, and the
serial contract that came out of it. **Specified:** the serial lines below were
agreed with the firmware and the console on 8 Nov 2026 (step 2, sync). The
host side is built on branch `sync`; the firmware side is built against this
note.

---

## The problem, precisely

Volume, mute and microphone mute are controllable from two places: the CYD
front panel and the web console. Each keeps its own idea of the current state,
and the two drift.

From `MenuCallbacks.cpp`:

```cpp
static bool _muted = false;
static bool _micMuted = false;
static int16_t _volumeLevel = 50;
...
case E_ELEM_IMAGEBTN_VOLUME:
    _muted = !_muted;
    Serial.println("host_mute");
    refreshVolumeIcon();
```

The panel flips its own flag and tells the host to toggle. It never learns what
the host actually did, and the host never learns the panel's flag exists. Note
this contradicts the README, which states the CYD does not track mute state -
it does, in two static booleans.

Three ways that goes wrong:

1. Mute from the console. The panel's `_muted` does not move, so its icon still
   shows unmuted. Press the panel icon and it flips to muted while sending
   `host_mute`, which the host reads as "toggle" and *unmutes*. Icon says
   muted, robot is loud.
2. `_volumeLevel` starts at 50 regardless of the slider's real position, so the
   loud/low icon can be wrong before anyone touches anything.
3. The host restores a persisted volume at boot. The panel knows nothing of it.

---

## Personas and reach

| Persona | Reach | Can they detect a disagreement? |
|---|---|---|
| **Researcher** | Panel, console | Only by ear. No way to tell which surface is lying |
| **Developer** | Both, plus SSH and `amixer` | Yes, `amixer sget Speaker` settles it |
| **Maintainer** | All of the above, plus firmware | Yes |

The uniform-column test does not fire here: the developer and maintainer can
diagnose it, the researcher cannot. That asymmetry is the finding. A developer
testing this would notice the icon is wrong, shrug, and move on, because they
have a way to check. The researcher has two confident displays and no
tiebreaker, which is worse than having one display.

---

## Options

**Scenario.** A researcher mutes at the panel to take a call. A colleague at
the console, seeing the robot is silent, presses unmute. What does each surface
show, and what does the robot do?

| Option | Panel shows | Console shows | Robot |
|---|---|---|---|
| 1. Leave as is | Muted (wrong) | Unmuted | Unmuted |
| 2. Panel authoritative, host follows | Muted | Unmuted, then corrected | Muted |
| 3. Host authoritative, panel follows | Corrected to unmuted | Unmuted | Unmuted |
| 4. Disable console audio controls | Muted | No controls | Muted |
| 5. Last writer wins, both push | Unmuted | Unmuted | Unmuted |

Options 3 and 5 converge in practice: the host owns the mixer, so it is the
only place state genuinely lives, and "last writer wins with the host as
authority" is option 3 with the panel allowed to write first.

**Option 4 deserves more than dismissal.** One surface is better than two
disagreeing ones, and it needs no firmware change. It fails because the console
is the *only* surface for a remote researcher, and because the console is where
tuning happens, removing its audio controls to fix an icon would be the tail
wagging the dog.

**Option 2 is wrong** for a reason worth recording: the panel cannot be
authoritative about a mixer it cannot read. It would be asserting a state it
has no way to verify.

**Chosen: option 3.** The host owns the mixer, so the host owns the truth, and
it pushes after every change from either surface.

One consequence to accept honestly: the panel can change under someone's hand.
A researcher watching the icon flip because a colleague acted remotely will
find that surprising. The alternative is an icon that is quietly wrong, which
is worse, surprise is recoverable, silent inconsistency is not.

---

## Who owns what

| State | Owner | Why |
|---|---|---|
| Volume, mute, mic mute | **Host** | The mixer is on the Pi. The screen only shows it. |
| Face shown, cycling, brightness, auto-brightness | **Screen** | Saved on the screen, and while cycling the screen picks the face itself. The host records what the screen reports and passes it on. |

**Loop rule.** The screen never sends a `host_*` line in reply to a host
command about volume, mute or mic. The host never sends a command in reply to
a report line. Request lines (`host_vol`, `host_mute`, `host_mic`,
`host_reboot`, `host_poweroff`) make the host act. Report lines only update
what the host records.

---

## Serial contract (agreed)

The firmware's grammar is unchanged: `key:value` sets, `key?` gets, plain `key`
runs an action. Replies are `OK`, `ERR: …`, or `key:   value` (padded). The
host ignores every line that doesn't start with `host_`, apart from the `vol?`
probe reply.

**Host → screen, new or changed**

| Line | Screen does | Reply |
|---|---|---|
| `vol:NN` (0–100) | Moves the slider and the icon. Sends no `host_vol`. Not saved. | `OK` / `ERR: 0-100` |
| `vol?` | | `vol:   NN`. The host's probe; it means the firmware can show host state. |
| `mute:on\|off`, `mute?` | Sets the speaker icon. Not saved. | `OK` / `mute:   on` |
| `mic_mute:on\|off`, `mic_mute?` | Sets the mic icon; `on` = muted. Not saved. Called `mic:` in earlier drafts; renamed because `mic:on` meaning "muted" invites a bug. | `OK` / `mic_mute:   on` |
| `screen:off\|on`, `screen?` | `off`: backlight fully off (PWM 0, saved brightness kept), face paused, auto-brightness held off, touch ignored, menu closed. `on`: back to saved brightness, face resumes. Not saved; the screen always boots on. | `OK` / `screen:   on` |
| `report` | Sends the four report lines below. | report lines, then `OK` |
| `blink` | Blinks at once. | `OK` |
| `mood:X`, `mood_cycle:on\|off`, `bright:NN`, `auto_bright:on\|off`, `face:…`, `face_l:…`, `face_r:…` | Unchanged, but each now also sends its report line. | as before |

**Screen → host, new**

| Line | Sent when |
|---|---|
| `host_ready` | At the end of the screen's `setup()`, followed by a full report. The host then knows the screen restarted. |
| `host_face:MOOD` | Every time the face shown changes: the `mood:` command, cycling, the idle animation, and in every report. One of the 10 mood names (`NEUTRAL`, `HAPPY`, `ANGRY`, `SAD`, `EXCITED`, `ANNOYED`, `QUESTIONING`, `IDLE1`–`IDLE3`), or `CUSTOM` after `face`/`face_l`/`face_r`. |
| `host_cycle:on\|off` | When cycling is switched, and in every report. |
| `host_bright:NN` | When the brightness *setting* changes (command or slider; the slider is throttled and always sends its last value), and in every report. Not for auto-brightness's continuous changes. Replaces the slider's `bright:NN` echo. |
| `host_auto_bright:on\|off` | When it changes (command, the menu icon, or `bright:` turning it off), and in every report. |

`host_vol` is unchanged, except that the slider's last value is now always
sent. `host_mute`, `host_mic`, `host_reboot` and `host_poweroff` are unchanged.
A press on the panel still flips its own icon at once, and the host's push
corrects it.

**Host start-up sequence** (probe and wake revised in step 2b, 17 Nov)

1. An empty line. Any half-received bytes in the screen's buffer are then
   parsed and answered on their own. The host waits 200 ms and ignores what
   comes back.
2. `vol?`. Only a reply starting `vol:` counts. On `ERR` or no reply (0.5 s),
   ask again, up to 3 attempts in all. Old firmware answers `ERR` each time.
3. If it answered `vol:`: `vol:NN`, `mute:…`, `mic_mute:…`.
4. `screen:on` **and** `resume`, every time, whatever the probe said. Old
   firmware answers `ERR` to `screen:on`; new firmware takes `resume` as
   harmless. A probe garbled three times can no longer leave the screen dark.
5. `show:off`, in case the host crashed while a routine was showing a face
   (step 7). Old firmware answers `ERR`, which is ignored.
6. `report`. Old firmware answers `ERR`, which is ignored.

A screen that was missed (unplugged, or garbled every time) still sends
`host_ready` when it boots, and the host then turns push on and pushes the
audio state.

The firmware side (step 2b): a partial line is discarded if no byte arrives
for 200 ms, and a long press while the screen is off turns it back on.

**Shutdown.** Only once logind has said yes: `screen:off`, or `pause`, `clear`,
`led:off` for old firmware. No mood is sent; it would be saved on the screen
and still showing after the reboot. If logind refuses the call afterwards, the
host wakes the screen again (`screen:on`, `resume`).

**Report lines are not published as events** (step 2b). They update the host's
record of the screen, which goes out as `cyd.state` on a change.

---

## Host side (built)

`CydBridge` has a capability probe, a push method, and a record of the
screen's state.

**The probe.** At start the bridge sends an empty line, then `vol?` (up to
three times; see the start-up sequence above). Old firmware answers
`ERR: unknown command 'vol'`; new firmware answers `vol: NN`. The bridge
enables pushing only on the latter, so the same daemon works before and after
the firmware lands with nothing to configure and nothing to remember. A panel
that does not answer at all times out and is treated as unable until it sends
`host_ready`.

**The push.** After every volume, mute or mic change, from the console *or*
from the panel, the host sends the resulting state. Pushing after a
panel-originated press is the important half: that is when the panel's own flag
may have diverged.

Push is silent when unsupported. It fires on every volume change, and a warning
per message would bury the journal under a condition already reported once at
startup and visible in `peripherals.status` as `cyd.state_push`.

**`host_ready`.** A screen plugged in after the probe timed out, or restarted
on its own, sends `host_ready`. The bridge turns push on and the host pushes
volume, mute and mic mute again.

**Screen state.** The bridge keeps `mood`, `cycle`, `bright`, `auto_bright`
(each `null` until known) and `reports` (false until a report line or
`host_ready` arrives). Sending `mood`, `mood_cycle`, `bright` or `face` records
the value at once, so old firmware still gives every console the same view; a
report line overrides it. Any change publishes `cyd.state`, and
`peripherals.status.cyd.state` carries the same object. The wire side is in
`wire-protocol.md`.

---

## CYD firmware sketches

Sketches for `vol`, `mute` and `mic_mute`, and the slider fix, in the existing
dispatch-table pattern. The contract above is what counts; `screen`, `report`
and the report lines are specified there and not sketched here.

### 1. `vol:NN`: set slider position without emitting

```cpp
static void cmdSetVol(const String &val) {
    int v = val.toInt();
    if (v < 0 || v > 100) { Serial.println("ERR: 0-100"); return; }
    _volumeLevel = v;
    // Inverted to match the 180-degree enclosure mount, same as the slider.
    gslc_ElemXSliderSetPos(&m_gui, m_pElemSlider2, 100 - v);
    refreshVolumeIcon();
    Serial.println("OK");
}
static void cmdGetVol() { Serial.printf("vol:            %d\n", _volumeLevel); }
```

**Critical:** this must not emit `host_vol`. If `gslc_ElemXSliderSetPos` fires
`CbSlidePos`, host and panel will chase each other around a loop. Either the
GUIslice call does not invoke the callback on a programmatic set, verify, do
not assume, or guard it:

```cpp
static bool _suppressVolEmit = false;
// in CbSlidePos, case E_ELEM_SLIDER2:
if (_suppressVolEmit) { _volumeLevel = v; refreshVolumeIcon(); break; }
```

The getter is what the host probes for, so it must exist even if nothing else
reads it.

### 2. `mute:on|off` and `mic_mute:on|off`: set state, not toggle

```cpp
static void cmdSetMute(const String &val) {
    bool b;
    if (!parseBool(val, b)) { Serial.println("ERR: bad bool"); return; }
    _muted = b; refreshVolumeIcon(); Serial.println("OK");
}
static void cmdGetMute() { Serial.printf("mute:           %s\n", _muted ? "on" : "off"); }

static void cmdSetMicMute(const String &val) {
    bool b;
    if (!parseBool(val, b)) { Serial.println("ERR: bad bool"); return; }
    _micMuted = b;
    applyIcon(_refMic, _micMuted ? mute_on_icon_40x40px : mic_on_icon_40x40px);
    Serial.println("OK");
}
static void cmdGetMicMute() { Serial.printf("mic_mute:       %s\n", _micMuted ? "on" : "off"); }
```

Absolute, not toggling. The host sends what it decided; the panel does not
interpret.

These need `_muted`, `_micMuted`, `_volumeLevel` and `refreshVolumeIcon()`
reachable from `Config.cpp`: currently `static` in `MenuCallbacks.cpp`. Either
move the setters into that file and declare them in its header, or drop the
`static`.

### 3. Dispatch table entries

```cpp
{"vol",   cmdSetVol,  cmdGetVol,  "0-100 host volume (display only; host owns the mixer)"},
{"mute",  cmdSetMute, cmdGetMute, "on|off host mute state"},
{"mic_mute", cmdSetMicMute, cmdGetMicMute, "on|off host mic mute state (on = muted)"},
```

Do **not** add these to NVS. They mirror host state, and restoring a stale
mirror at boot recreates the drift this is meant to fix. The panel should show
nothing definite until the host pushes, which it does at startup.

### 4. The slider drops its final position

Separate from sync, and arguably more serious:

```cpp
static uint32_t _lastVolSendMs = 0;
if (millis() - _lastVolSendMs >= 100) {
    Serial.printf("host_vol:%d\n", v);
    _lastVolSendMs = millis();
}
```

Leading-edge throttle with no trailing send. Drag from 50 to 80 and release
90 ms after the last emission, and the host never hears 80. It stays at
whatever the last throttled sample was. The slider shows 80 while the robot sits at
52, and nothing visibly went wrong.

The brightness slider has the same shape but is harmless: `setBacklight()` runs
on every update and only the serial echo is throttled. For volume the serial
message *is* the action.

Fix by remembering a suppressed value and flushing it:

```cpp
static int16_t _pendingVol = -1;
// in the slider callback, when throttled:
_pendingVol = v;
// in a periodic service function:
void serviceVolumeFlush() {
    if (_pendingVol >= 0 && millis() - _lastVolSendMs >= 100) {
        Serial.printf("host_vol:%d\n", _pendingVol);
        _lastVolSendMs = millis();
        _pendingVol = -1;
    }
}
```

Once `vol:NN` exists, the host's push after a drag also corrects it, though only but only
to the value the host received, which is the wrong one. The flush is the real
fix; the push cannot substitute for it.

---

## Verifying

Once the firmware lands, the daemon needs no change. On restart the log should
say `CYD state push enabled` and `peripherals.status` should report
`cyd.state_push: true`, then `cyd.reports: true` once the report arrives.

Then the scenario, end to end: mute at the panel, unmute at the console, and
watch the panel icon correct itself. Set a mood in one console and see it in
another. Refuse a shutdown (no polkit rule) and see nothing change.

---

## What the method surfaced

Worth noting for the design-note collection, since this was a different failure
from the mixer case.

**The asymmetry test, not the uniform-column test.** Every option was
diagnosable by a developer and opaque to a researcher. No column was uniform,
so the earlier signature never fired, but the *gap between columns* was the
whole problem. A bug that one persona can trivially check and another cannot is
a bug that will survive testing, because the people testing are the ones who
can check.

**A README can be evidence against itself.** The firmware documentation stated
the CYD does not track mute state. The code tracks it in two static booleans.
Had the analysis stopped at the documented contract, option 1 would have looked
merely incomplete rather than actively wrong, and the drift would have been
designed around instead of fixed.

**Capability probing beats a configuration flag.** A flag needs somebody to
remember to flip it after flashing. Asking the firmware what it supports means
the correct behaviour happens on its own, which matters when the person
flashing and the person configuring are not the same person, or, in the
researcher case, not a person who configures anything at all.