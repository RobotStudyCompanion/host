# rsc-host wire protocol

The daemon speaks JSON over WebSocket. This is the source-of-truth reference
for anyone building a client, Python, TypeScript, browser JS, or otherwise.

## Endpoints

Five WebSocket paths on one port (default `8765`):

| Path | Direction | Payload | Purpose |
|---|---|---|---|
| `/` | duplex | JSON text frames | Control channel, commands, acks, events |
| `/audio/out` | client → daemon | binary frames | WAV upload for playback |
| `/audio/in` | daemon → client | binary frames | Raw PCM from the capture session |
| `/files/upload` | client → daemon | one JSON frame, binary frames, one JSON answer | A file for a chat question |
| `/files/download` | daemon → client | one JSON request, one JSON answer, binary frames | A chat's file, or the research export |

All five require authentication.

## Keepalive

The daemon pings every connection every 5 s and gives up after 5 s without a
pong, plus up to 2 s waiting for the close to complete. A peer that vanishes
without closing (Wi-Fi lost, laptop asleep) is therefore noticed within about
12 s. Browsers answer pings on their own. A script has to keep its event loop
running: one that blocks for more than about 5 s gets disconnected, and anything
it left moving stops. See [disconnecting](#disconnecting-stops-motion).

The same happens if a client gets too far ahead on the control channel. Commands
run one at a time per socket, and the daemon buffers 32 frames behind a running
command before it stops reading, at which point pongs go unread. A client stays
connected as long as `rate × (command seconds − 5)` is at most 32, which allows
10 Hz through an 8 s command. Don't stream commands at a socket that is waiting
on a long one: send them after its ack, or on a second socket. Every buffered
command runs, in order, as soon as the long one ends.

## Authentication

Bearer token via subprotocol negotiation:

```
Sec-WebSocket-Protocol: bearer, <token>
```

A failed handshake returns HTTP `401` before the upgrade completes; a
successful one echoes `bearer` as the negotiated subprotocol.

```js
new WebSocket("ws://rsc-shiny.local:8765/", ["bearer", "dev"]);
```

```python
async with websockets.connect(
    "ws://rsc-shiny.local:8765/",
    subprotocols=["bearer", "dev"],
) as ws:
    ...
```

The token is the only access control. It grants full command of the robot:
flippers at full speed, audio, ring, and, where the polkit rule is installed -
shutdown. Treat it accordingly.

## Discovery

Advertised over mDNS as `_rsc-host._tcp.local`, instance name = hostname. TXT
records: `robot_name`, `version`, `tls` (`"true"`/`"false"`), `proto`
(`"ws"`/`"wss"`).

Requires `zeroconf` on the daemon side. When it is absent, or the network was
not up at start, the service is not advertised. But `<hostname>.local` still
resolves, since that is avahi rather than us.

## Control channel

Three message types, text JSON, one per frame.

### Cmd (client → daemon)

```json
{"type": "cmd", "id": "abc123", "verb": "flipper.left",
 "args": {"speed": 0.5, "ramp_ms": 500}}
```

`id` is a client-chosen correlation string, echoed in the reply. `args` may be
omitted when empty.

### Ack (daemon → client)

```json
{"type": "ack", "id": "abc123", "ok": true,
 "result": {"id": "left", "speed": 0.5, "enabled": true}}
```

```json
{"type": "ack", "id": "abc123", "ok": false,
 "code": "INVALID_ARGS", "message": "speed must be in [-1.0, 1.0], got 2.0"}
```

### Event (daemon → client, broadcast)

```json
{"type": "event", "topic": "button.press", "source": "host",
 "data": {"pin": 23}, "seq": 42}
```

`source` is `"host"` (daemon-emitted) or `"cyd"` (ingested from the panel).
`seq` is monotonic, assigned at publish time, useful for reconnect recovery.

## Error codes

| Code | Meaning |
|---|---|
| `INVALID_MESSAGE` | Top-level message failed schema validation |
| `UNKNOWN_VERB` | Verb not registered on this daemon |
| `INVALID_ARGS` | Args failed validation |
| `PERIPHERAL_BUSY` | In use, cannot accept overlap |
| `PERIPHERAL_UNAVAILABLE` | Hardware absent, driver missing, helper down |
| `UNAUTHENTICATED` | No valid token |
| `RATE_LIMITED` | Per-verb rate limit exceeded |
| `INTERNAL_ERROR` | Unexpected exception; see host logs |
| `BAD_FILE` | `chat.send` named a file that is unknown, already sent, or named twice |

Unknown codes should be treated as `INTERNAL_ERROR` for forward compatibility.

---

## Verbs

### Baseline

| Verb | Args | Result |
|---|---|---|
| `ping` |, | `{"pong": true}` |
| `status` |, | `{"version", "verbs", "subscribers", "startup_count"}` |
| `events.history` | `{"since_seq"?, "limit"?, "topic"?}` | `{"events": [...], "latest_seq"}` |
| `peripherals.status` |, | Full snapshot; see below |

`peripherals.status` is the one to poll for a readiness display:

```json
{
  "backend": "pi",
  "flippers": {"left": {"speed": 0.0, "enabled": true}, ...},
  "servo_calibration": {"left": {"null_us": 1495, "span_us": 100, ...}, ...},
  "ring": {"available": true, "mode": "helper", "current_mode": "off", ...},
  "button_led": {"mode": "off"},
  "state": {"available": true, "directory": "/var/lib/rsc-host", "keys": ["servo"]},
  "cyd": {"available": true, "state_push": false, "reports": false,
          "state": {"mood": null, "cycle": null, "bright": null,
                    "auto_bright": null, "reports": false}},
  "audio": {"capturing": false, "playing": false, "capture": {...}},
  "pinout": {...}
}
```

`startup_count` goes up by one every time the daemon starts (kept in the state
folder, `startup_count.json`). A console that sees it change knows the daemon
restarted. It is `null` when there is no writable state folder.

`backend` distinguishes a real robot from `"fake"`. `ring.available` and
`cyd.available` tell you which peripherals are actually present.
`cyd.state` is the same object as the latest `cyd.state` event, so a console
opened later can catch up; `cyd.reports` repeats its `reports` field.
`state.available` false means settings will not survive a restart.

### Flippers

| Verb | Args | Result |
|---|---|---|
| `flipper.left` / `.right` / `.m3` | `{"speed": -1..1, "ramp_ms"?: 0..10000}` | `{"id", "speed", "enabled"}` |
| `flipper.<id>.stop` |, | `{"id", "speed": 0.0}` |
| `flipper.stop_all` |, | `{"stopped": ["left", "m3", "right"]}` |

`m3` is soft-disabled by default: commands succeed with `enabled: false` and
the backend is never touched. Its pin collides with the ring.

Speed is normalised, not pulse width. The mapping to microseconds comes from
calibration, below.

`flipper.<id>` acks as soon as the speed is applied or the ramp has started; a
ramp carries on in the background and reports through `flipper.<id>.state`.

### Disconnecting stops motion

Flippers and servo holds stop when the control connection that started them
goes away, however it ended: a clean close, a crash, or a lost network, which
takes up to about 12 s to notice ([keepalive](#keepalive)). There is no opt-out.
**A one-shot client that starts a flipper and exits stops it straight away**, so
stay connected for as long as the motion should last.

Tracked per flipper and per servo:

| Command | Effect on ownership |
|---|---|
| `flipper.<id>` with non-zero speed | This connection now owns that flipper, taking it over from any earlier owner |
| `servo.hold` | This connection now owns the hold on that servo, and also that servo's flipper if another connection owned it, because the hold has replaced its pulses |
| `flipper.<id>` with speed 0, `flipper.<id>.stop`, `flipper.stop_all`, `robot.stop_all` | Clears ownership of the flipper and any hold on that servo, whichever connection sends it |
| `servo.hold.stop`, `robot.stop_all` | Clears ownership of that hold, or of every hold when `id` is omitted (`robot.stop_all` releases every hold), whichever connection sends it |

A later speed command on a held servo ends the hold, so the hold's owner stops
answering for it.

When an owner closes, the daemon stops only what that connection still owns.
A connection that owns nothing, such as one that only watches events, changes
nothing by closing. (The connection that started the [welcome](#the-welcome)
cancels it by closing.) The stop runs as an ordinary command, so other clients see
the usual `flipper.<id>.state` event. Holds publish no event, on disconnect or
otherwise.

Stop commands may arrive on any connection, so a client can keep a second socket
for them. A command still running on the closed connection is cancelled, and
anything it had started is stopped too. A ramp to speed 0 counts as a stop: it
is not interrupted by a disconnect and runs to the end, up to `ramp_ms`.

Only motion is covered. Ring and button LED patterns, audio and the CYD keep
their state when a client leaves.

### Servo calibration

| Verb | Args | Result |
|---|---|---|
| `servo.calibration` |, | All servos' calibration |
| `servo.calibrate` | `{"id", "null_us"?: 500..2500, "span_us"?: 1..800, "invert"?, "persist"?}` | Updated values |
| `servo.hold` | `{"id", "us"?: 500..2500}` | `{"id", "holding_us", "null_us", "offset_us"}` |
| `servo.hold.stop` | `{"id"?}` | `{"released": [...]}` |
| `servo.calibration.store` |, | `{"stored", "path", "calibration"}` |
| `servo.calibration.reset` |, | `{"reset", "overlay_removed", "calibration"}` |

`null_us` is where the servo is genuinely still. `span_us` is the deflection
meaning full speed, and is where a speed mismatch between two physical servos
gets corrected. **Different quantities**: changing one does not imply the
other.

`servo.hold` exists because a stopped servo is not pulsed at all: at speed zero
the backend holds neutral for 120 ms then ceases, since pulsing at neutral adds
roughly 17 dB above 8 kHz to the microphone. Finding a null needs continuous
pulsing at a candidate width, which is what hold provides. Any movement command
or `flipper.stop_all` drops the hold.

Changes are in-memory until stored. Stored calibration is written as a **diff
from the shipped values**, so an untouched field keeps tracking the default
when a later release improves it.

### Ring

| Verb | Args | Result |
|---|---|---|
| `ring.mode` | `{"mode", "params"?}` | `{"mode", "params"}` |
| `ring.off` |, | `{"mode": "off"}` |
| `ring.modes` |, | `{"modes": [...]}` |
| `ring.status` |, | Availability, socket, pixel count, brightness, `current_mode`, `current_params` |

Modes: `off`, `solid`, `pulse`, `spin`, `sweep`, `rainbow` (all the colours around
the ring, turning; it takes no colour).

| Param | Limits | If omitted |
|---|---|---|
| `r`, `g`, `b` | Each a number, 0–255 | The mode's default colour |
| `rgb` | A list of exactly three numbers, each 0–255. Wins over `r`, `g`, `b` | As above |
| `period_ms` | A number, 50–60000 | `pulse` 1500, `spin` and `sweep` 1000, `rainbow` 2500 (one turn) |

Giving only some of `r`, `g`, `b` uses the default colour, but whichever are
given must still be valid. See [param validation](#param-validation).

Returns `PERIPHERAL_UNAVAILABLE` when the root helper is not running.

`ring.status` reports the running mode as `current_mode` and its params, as
they were given to `ring.mode`, as `current_params` (`{"r": 255, "g": 200,
"b": 0}`), so a console that connects later can show the colour too.
`current_params` is `{}` when the ring is off.

### Arcade button LED

| Verb | Args | Result |
|---|---|---|
| `button_led` | `{"mode", "params"?: {"duty"?, "period_ms"?}}` | `{"mode"}` |

Modes: `off`, `on`, `pulse`, `breathe`.

| Param | Limits | If omitted |
|---|---|---|
| `duty` | A number, 0.0–1.0. Used by `on` | 1.0 |
| `period_ms` | A number, 50–60000. Used by `pulse` and `breathe` | `pulse` 2000, `breathe` 3000 |

### Param validation

Ring and button LED params are checked before anything changes. An unknown mode
or a bad value gets `INVALID_ARGS`, and the pattern already running carries on
with its mode, params and events untouched.

Strings (including numeric ones such as `"800"`), booleans, `null`, NaN and
infinity are rejected. A field is checked whenever it is present, even in a mode
that doesn't use it, so `{"mode": "solid", "params": {"period_ms": 0}}` is an
error. Fields not listed here are ignored.

### CYD front panel

| Verb | Args | Result |
|---|---|---|
| `cyd.mood` / `theme` / `bright` / `eye_colour` / `bg_colour` / `led` / `blink` / `splash` / `face` / `look` / `mood_cycle` | `{"value"?: string}` | `{"verb", "value"}` |
| `cyd.raw` | `{"line": string}` | `{"line"}` |

`cyd.raw` is the escape hatch, sent verbatim over UART. It is not tracked in
`cyd.state`.

Checked before anything goes to the screen; anything else is `INVALID_ARGS`
and nothing is written:

| Verb | Accepts | Sent as |
|---|---|---|
| `cyd.mood` | `NEUTRAL`, `HAPPY`, `ANGRY`, `SAD`, `EXCITED`, `ANNOYED`, `QUESTIONING`, `IDLE1`, `IDLE2`, `IDLE3`, any case | upper case |
| `cyd.mood_cycle` | `on`, `off`, any case | lower case |
| `cyd.bright` | whole number 1..100 | `bright:NN` |

The result's `value` is what was sent, so `"happy"` comes back as `"HAPPY"`.
The other curated verbs pass their value through, and the firmware answers
`ERR` for a bad one.

Sending `mood`, `mood_cycle`, `bright` or `face` records the value in
`cyd.state` at once, so every console agrees even with firmware that never
reports. `bright` also records `auto_bright: false`, as the firmware turns it
off. `face` records the mood as `CUSTOM`. A report line from the screen
overrides any of these.

The host itself also sends `show:<FACE>` and `show:off` (a face for a while, not
saved; the screen goes back by itself). Only the [waiting routine](#the-waiting-routine)
and the [welcome](#the-welcome) use them; no verb does. `show:off` is also sent at start-up. The face `THINKING`
exists only this way: `cyd.mood` refuses it.

All return `PERIPHERAL_UNAVAILABLE` without `pyserial-asyncio` or a panel.

### Audio, playback and capture

| Verb | Args | Result |
|---|---|---|
| `audio.play_url` | `{"url", "preempt"?}` | `{"bytes"}` |
| `audio.stop_play` |, | `{}` |
| `audio.capture.stop` |, | `{}` |
| `audio.devices` |, | Card list and PCM names |
| `audio.selftest` | `{"seconds"?: 0.5..30, "playback"?, "path"?, "normalise"?, "target_dbfs"?: -40..0, "settle_ms"?: 0..2000}` | See below |

`audio.selftest` records, measures, writes a WAV, and optionally plays it back.
`path` must be a `.wav` file directly inside `/tmp` (default
`/tmp/rsc_selftest.wav`); anything else is `INVALID_ARGS`. A symlink at the
path is not followed.

```json
{"path": "/tmp/rsc_selftest.wav", "bytes": 287040, "seconds": 2.99,
 "settle_ms_discarded": 250, "format": {...}, "played": true,
 "playback_gain_db": 10.9, "peak_dbfs": -13.9, "rms_dbfs": -30.3,
 "crest_db": 16.4, "clipped_samples": 0}
```

Two details that matter for interpreting it. The first `settle_ms` is discarded
before measuring, because the ADC emits a settling transient that otherwise sets
`peak_dbfs` and reads as clipping. And playback is normalised while the file on
disk stays raw, so `playback_gain_db` tells you how much louder you heard it
than it was recorded.

Healthy speech: RMS near −30 dBFS, crest 12–18 dB, `clipped_samples` zero.

**While the robot listens, transcribes or speaks** (`robot.state`), the speaker
and the microphone belong to the voice turn. `audio.selftest`,
`audio.play_url`, `/audio/out` and `/audio/in` are refused as busy (the verbs
with `PERIPHERAL_BUSY` and `The robot is answering`, the connections with a
`1013` close and that message), and `audio.stop_play` and `audio.capture.stop` act as
`chat.stop`, with their usual `{}` result. While the robot is `thinking` they
work as always, except `audio.selftest`, which is refused for the whole answer. A sound or recording that was already going when listening, or
the robot's speech, begins is stopped. While the robot listens it records at
48 kHz (the earlier rate comes back afterwards), and `audio.capture.tune` is
refused as busy. See [voice](#voice).

**In the state `welcome`** the same requests are refused, with `The robot is
welcoming a new user`. `audio.stop_play` silences only the line being spoken: its
text stays, and the [welcome](#the-welcome) goes on with the next line.
`audio.capture.stop` has nothing to stop: the microphone is closed.

### Audio, capture chain

| Verb | Args | Result |
|---|---|---|
| `audio.capture.config` |, | Current chain settings |
| `audio.capture.tune` | `{"channel_mode"?, "dc_block"?, "stream_rate"?: 8000..48000, "hpf_hz"?: 0..1000, "hpf_mode"?, "gain_db"?: -40..40, "aec"?, "aec_tail_ms"?, "aec_delay_ms"?}` | New config |
| `audio.capture.stats` |, | Frame counts, over/underruns |
| `audio.capture.stats.reset` |, | `{}` |

`channel_mode`: `left`, `right`, `mono`. `hpf_mode`: `movavg`, `butter`, `off`.
`aec`: `off`, `speex`, `webrtc`: scaffolded, not implemented.

The device always runs at 48 kHz stereo; `stream_rate` is reached by integer
decimation, and non-dividing rates are rejected with the list of valid ones.
Device rate, channel count and frame length are deliberately absent: they need
the ALSA device reopened, so they live in the unit file.

### Audio, mixer

| Verb | Args | Result |
|---|---|---|
| `audio.mixer.get` | `{"names"?: [...]}` | `{"card", "controls": {...}}` |
| `audio.mixer.set` | `{"name", "value"}` | `{"control", "value", "pending", "stored", "hint"}` |
| `audio.mixer.preset` |, | Per-control ok/skip |
| `audio.mixer.store` |, | `{"stored", "path", "controls"}` |
| `audio.mixer.reset` |, | `{"reset", "overlay_removed", "preset_controls"}` |

Changes are live but forgotten on restart until stored. `store` writes only the
controls changed this session, as a diff from the shipped preset. `reset`
deletes the overlay and reapplies the preset.

Gain belongs in the analogue boost ahead of the ADC rather than the digital
`Capture` behind it: boost lifts signal relative to the noise floor, `Capture`
lifts both equally.

### Audio, volume and mute

| Verb | Args | Result |
|---|---|---|
| `audio.volume` | `{"percent": 0..100, "persist"?, "unmute"?: bool}` | `{"volume", "index", "muted", "controls", "persisted"}` |
| `audio.volume.get` |, | `{"volume", "muted", "index"}` |
| `audio.mute` | `{"muted": bool}` | `{"muted", "volume"}` |
| `audio.mic_mute` | `{"muted": bool}` | `{"mic_muted", "controls"}` |

Volume attenuates the analogue output (`Speaker`, `Headphone`), leaving the DAC
at full scale, so 100% maps to 0 dB rather than the amplifier's ceiling.

Mic mute is **hardware**: it switches off the input boost mixers, so it is not
something a software fault can bypass.

Volume persists on request; **mute never does.** A robot that booted silent
with no visible cause looks broken to anyone without a shell.

`audio.volume` unmutes by default (`unmute` defaults to `true`), because
someone turning the volume up expects sound. With `unmute: false` the volume is
set, and persisted if asked, while mute stays as it is: a client saving its
settings uses this so it doesn't unmute the speaker. While muted the output
stays silent and the new volume applies on unmute. The result and the
`audio.volume` event are as before; `muted` says which way it went.

### Stop all

| Verb | Args | Result |
|---|---|---|
| `robot.stop_all` |, | `{"stopped": [...]}` |

Stops everything that moves, lights, plays, records or answers, each part
through its usual stop path, so each publishes its usual event:

| Name in `stopped` | What stops | Same as | Event |
|---|---|---|---|
| `routine` | The [waiting routine](#the-waiting-routine) or the [welcome](#the-welcome). It is stopped first | none | `routine.done` with `outcome: "stopped"` (the welcome: `"cancelled"`), reason `stopped_by_user` |
| `flippers` | Every flipper, ramps included | `flipper.stop_all` | `flipper.<id>.state` |
| `holds` | Every servo hold | `servo.hold.stop` without `id` | none (holds publish no event) |
| `chat` | A running answer | `chat.stop` | `chat.done` with `outcome: "stopped"`, reason `stopped_by_user` |
| `playback` | Sound playing (`audio.play_url`, `/audio/out`) | `audio.stop_play` | `audio.play.done` or `audio.stream.done` |
| `capture` | A microphone recording | `audio.capture.stop` | `audio.capture.stopped` |
| `ring` | The light ring | `ring.mode` with mode `off` | `ring.mode` `{"mode": "off", "params": {}}` |
| `button_led` | The button light | `button_led` with mode `off` | `button_led.state` |

`stopped` lists only the parts that were running, in the order above
(`["flippers", "ring", "chat"]` is never sent; `["flippers", "chat", "ring"]`
is). With nothing running it is `[]`. Motion ownership is cleared as for the
stop verbs ([Disconnecting stops motion](#disconnecting-stops-motion)).

It never fails: a part that can't be stopped (the ring helper gone, say) is
logged on the robot, left out of `stopped`, and the other parts still stop.
Volume, mute, mic mute, the face and the screen are not touched. The answer is
cut as `chat.stop` cuts it, so `chat.done` may arrive just after the result.
On a robot whose chat didn't start, there is no answer to stop.

### The waiting routine

With the research switch `waiting` on, the robot shows that it is thinking: from
the moment a typed question is accepted (`chat.turn`) or a spoken one has been
recorded (`robot.state` `transcribing`), until the answer starts.

| Verb | Args | Result |
|---|---|---|
| `routine.status` |, | `{"routine": null}`, or `{"routine": {...}}` with what `routine.started` carried |

**While it runs, some commands are refused** with `PERIPHERAL_BUSY` (`The robot is
answering`), from every console. `locks` in `routine.started` lists them:

- `flipper.left`, `.right` and `.m3`, unless `speed` is 0
- `servo.hold`, `servo.calibrate`, `servo.calibration.reset`
- `ring.mode`, `ring.off`, `button_led`
- every `cyd.*` verb except `cyd.bright` (so also `cyd.raw`)

Everything else works, and every stop does. A bad argument still gets
`INVALID_ARGS`. The commands are free from `routine.done` on.

A flipper that is turning or held when the routine wants to use one is left
alone. A flipper stop from a console ends the routine's flipper movement for the
rest of that wait.

At the end the ring and the face are as they were before. The button light flashes
once (dark, then full) if an answer started. That flash publishes no
`button_led.state` and may still show just after `routine.done`.

| `outcome` | `reason` | When | Button light |
|---|---|---|---|
| `done` | `first_sound` | The robot's first sound | yes |
| `done` | `first_text` | The first text, when the answer isn't read aloud: not asked to, muted, nothing to say aloud, or speech failed before any sound | yes |
| `stopped` | `stopped_by_user` | `chat.stop`, a held button press, `robot.stop_all`, the audio stops during a voice turn | no |
| `stopped` | `deleted` | The chat was deleted | no |
| `stopped` | `restart` | Power-off, reboot, or the host stopping | no |
| `stopped` | `nothing_heard`, `listen_failed` | The spoken question became no question | no |
| `stopped` | `answer_failed` | The answer failed, or was empty | no |
| `failed` | `error` | The routine itself broke | no |
| `timeout` | none | 240 s passed | no |

The answer goes on after `failed` and `timeout`. `routine.done` always comes before
`robot.state` `idle`.

### The welcome

The robot says hello, explains itself, invites a first question, asks to be made
to smile, and finishes. A console offers it while `onboarding` in
[settings](#settings) is on. On means "not welcomed yet".

| Verb | Args | Result |
|---|---|---|
| `routine.run` | `{"routine": "onboarding"}` | `{"run_id", "conversation_id"}`, once its chat exists |
| `routine.skip` |, | `{"skipped": true}` |
| `routine.status` |, | As for the waiting routine, plus `step`, `of` and `conversation_id` while the welcome runs |

**`routine.run`** starts it, in a new chat called "Welcome", which becomes the
current chat. Refused:

| Why | Code | Message |
|---|---|---|
| The robot isn't idle | `PERIPHERAL_BUSY` | `The robot is answering` |
| The welcome is already running | `PERIPHERAL_BUSY` | `The robot is welcoming a new user` |
| A power-off or reboot is on its way | `PERIPHERAL_BUSY` | `The robot is shutting down` |
| Chat storage is missing or full | `PERIPHERAL_UNAVAILABLE` | The reason, as for `chat.send` |

**The connection that sent `routine.run` owns the welcome.** When it ends, the
welcome is cancelled. Send it over the socket that stays open, not over the one
for stops.

**`routine.skip`** ends the welcome, only from that connection; any other is
refused (`PERIPHERAL_BUSY`, `The robot is welcoming a new user`). With no welcome
running it only turns `onboarding` off, from any connection.

| Step | What happens | Ends |
|---|---|---|
| 1 | A line, the face HAPPY, a wave | After the line and the wave |
| 2 | Five lines, the ring red then green, both flippers | After the last movement |
| 3 | A line, then one question may be asked | When its answer has ended, however it ended; or 3 min without a question |
| 4 | The face SAD, a line | When a console sends `cyd.mood` `HAPPY`; or 2 min after the line |
| 5 | A line and a wave | After both |

Each step publishes `routine.step`, and each line `chat.said`. A line's text comes
just before the robot says it. The movement starts with the line's first sound.
With the speaker muted or text to speech down, the text stays for as long as it
takes to read (1 s plus 0.06 s per character), and the movement starts at once.
The lines publish no `robot_speech.*` events.

**Questions** are accepted only in the Welcome chat and only in step 3, one of
them. `chat.send` and `chat.listen` in any other chat, in a new chat, or in
another step get `PERIPHERAL_BUSY`, `The robot is welcoming a new user`. The
robot's button asks in the Welcome chat. A question that isn't saved (cancelled,
nothing heard) doesn't count: the welcome goes on waiting. If someone is speaking
when the 3 min are over, it waits for them. The waiting routine doesn't run
during this answer.

**Locked commands** are the waiting routine's, refused with `The robot is welcoming
a new user`. In step 4 `cyd.mood` and `cyd.mood_cycle` are free. `locks` in
`routine.step` is the list for that step.

Only `cyd.mood` `HAPPY` from a client counts as a smile, never a face the screen
shows by itself. That face stays. In every other case the screen shows its own
face again.

If someone turns, holds or stops a flipper, the welcome leaves the flippers alone
from then on and goes on without them.

| `outcome` | `reason` | When | `onboarding` afterwards |
|---|---|---|---|
| `done` | none | Step 5 is over | off |
| `skipped` | none | `routine.skip` | off |
| `cancelled` | `console_closed` | The connection that started it ended | as it was |
| `cancelled` | `stopped_by_user` | `robot.stop_all`, or a button press held for 1 s while the state is `welcome` | as it was |
| `cancelled` | `deleted` | The Welcome chat was deleted while the welcome ran (`chat.delete`, `chat.delete_all`) | as it was |
| `cancelled` | `restart` | Power-off, reboot, or the host stopping | as it was |
| `failed` | `error` | The welcome itself broke | as it was |
| `failed` | `timeout` | 15 min passed | as it was |

A step 3 answer that is running is stopped too, reason `stopped_by_user`, by
`routine.skip`, `robot.stop_all` and the connection ending. `chat.stop` and a held
button press stop only the answer: the welcome goes on with step 4. While the
robot listens in step 3, a held press cancels only that question.

At the end the robot is silent, the flippers are stopped, and the ring and the
face are as before. The Welcome chat stays and is an ordinary chat: deleting it
later changes nothing. `routine.done` comes before `robot.state` `idle`, except
when a step 3 answer goes on.

### System

| Verb | Args | Result |
|---|---|---|
| `system.power_status` |, | `{"can_power_off", "can_reboot", "allowed", "reason"?, "fix"?}` |
| `system.poweroff` | `{"confirm": true, "delay_s"?: 0..60}` | `{"scheduled", "action", "delay_s"}` |
| `system.reboot` | `{"confirm": true, "delay_s"?: 0..60}` | same |

`confirm` is required and has **no default**: a caller that forgets it gets
`INVALID_ARGS` rather than a powered-off robot.

The daemon asks logind first (`system.power_status`). If it may not, the
reply is `{"scheduled": false, ...}` with the `system.power_status` fields,
and nothing else happens: flippers, ring and screen are left alone and no
`system.*` event is published.

If it may, it stops the flippers (cancelling any ramp, and publishing
`flipper.<id>.state`), releases calibration holds, turns the ring
off and blanks the screen (`screen:off`; firmware that predates it gets
`pause`, `clear`, `led:off`), then publishes `{"pending": true}`. It then
answers the caller and schedules the actual call `delay_s` later (default
2 s), so the reply reaches the client before the network drops.

If logind then refuses the call itself (after the reply was sent), the robot
stays up. The daemon wakes the screen (`screen:on` and `resume`) and publishes
a second `system.poweroff` / `system.reboot` event:
`{"scheduled": false, "failed": true, "reason": "..."}`. Flippers, holds and
the ring stay stopped.

The panel's power buttons take the same path with the default delay. A
refused press publishes nothing; an allowed one publishes `{"pending": true}`
and then the scheduled result.

Requires the polkit rule. Without it, `allowed` is false and `reason` says why.

On the fake backend power is simulated and never reaches logind:
`system.power_status` says allowed, and a request logs
`fake backend: would power off` (or `reboot`) and gives the normal
`{"scheduled": true, ...}` reply, with the same flipper, ring, screen and event
side effects. Nothing happens to the machine.

A `{"pending": true}` power event also stops a running chat answer, which ends
with reason `restart` (see [chat](#chat)).

### Chat

The robot answers questions with its own model (Ollama on the robot). Chats are
saved on the robot (`<state folder>/chats.db`), so every console sees the same
chats and the same answer as it streams in, and nothing is lost on a reload.

**One answer at a time, for the whole robot.** While an answer runs, a second
`chat.send` gets `PERIPHERAL_BUSY` with the message `The robot is answering`, and
nothing is published for it. Any console may stop the running answer. An answer
that is read aloud runs until its last sound: the robot is busy until
`robot.state` is `idle`.

| Verb | Args | Result |
|---|---|---|
| `chat.send` | `{"text", "conversation_id"?, "file_ids"?: [up to 5]}` | `{"turn_id", "conversation_id", "new_chat"}`, at once |
| `chat.stop` | `{"turn_id"?}` | `{"stopped": bool}` |
| `chat.listen` | `{"conversation_id"?}` | `{"turn_id", "conversation_id"}`, at once. See [voice](#voice) |
| `chat.listen.stop` | `{"turn_id"?}` | `{"stopped": bool}` |
| `chat.status` |, | See below |
| `chat.list` |, | `{"chats": [...], "active_id"}` |
| `chat.get` | `{"id", "before"?, "limit"?: 1..200}` | `{"id", "title", "messages", "more", "streaming", "pinned"}` |
| `chat.delete` | `{"id"}` | `{"id"}` |
| `chat.delete_all` | `{"confirm": true}` | `{"deleted": <number of chats>}` |
| `chat.file.delete` | `{"id"}` (a file id) | `{"deleted": true}` |
| `llm.status` |, | `{"model", "ready", "loaded", "error"?}` |

**`chat.send`.** `text` is 1 to 2,000 characters and not only whitespace;
otherwise `INVALID_ARGS`. It is saved as sent. The ack comes at once; the answer
follows as events.

- **Without `conversation_id` it always starts a new chat** (the console's "+").
  `new_chat` is then `true` and `conversation_id` is the new chat's id.
- With `conversation_id`, the question goes to that chat however old it is. An
  unknown id is `INVALID_ARGS`.
- The chat's title is the first question, cut to 40 characters plus `…`. The
  model never writes titles.
- Refused with `PERIPHERAL_UNAVAILABLE` when the state folder's disk has less
  than 200 MB free (`storage full`), or when chat couldn't start (the reason is
  in `chat.status`). Ollama being down or the model missing does **not** refuse
  the question: it is accepted and its answer ends `failed` with reason
  `llm_unavailable` or `model_missing`.
- **`file_ids`** attaches files uploaded over [`/files/upload`](#filesupload-a-file-for-a-question)
  and not sent yet, in that order (see [files in chats](#files-in-chats)). More
  than 5 is `INVALID_ARGS`. An unknown id, an id already sent, or one named
  twice refuses the whole send with `BAD_FILE`: nothing is saved or published,
  and the files stay unsent. The question still needs its text.

**`chat.stop`.** Without `turn_id`, stops whatever is running. With one, stops
it only if it is the running turn. `stopped` is `false` when nothing was
stopped. Stopping cuts the connection to Ollama at once, also while the model is
still loading or reading the prompt, and the answer ends `stopped` with reason
`stopped_by_user`. While the robot is listening or transcribing, it cancels the
turn: no question is saved. While it is speaking, the robot goes silent at once;
the text written so far is kept.

**`chat.status`:**

```json
{"available": true, "state": "thinking",
 "turn_id": "5f0c…", "conversation_id": "a81e…", "active_id": "a81e…",
 "storage_ok": true, "free_mb": 20480,
 "llm": {"model": "qwen3:1.7b", "ready": true},
 "voice": {"stt": {"ready": true, "name": "whisper.cpp"},
           "tts": {"ready": false, "error": "tts_unavailable"}},
 "startup_count": 7,
 "pinned": {"file_ids": ["9d1c…"], "read_chars": 1500, "total_chars": 9200}}
```

| Field | Meaning |
|---|---|
| `available` | `false` when chat couldn't start, such as with no writable state folder. `reason` then says why, and every other chat verb but `chat.status` and `llm.status` is `PERIPHERAL_UNAVAILABLE` |
| `reason` | Only when `available` is `false` |
| `state` | The robot's state, as in `robot.state`: `idle`, `listening`, `transcribing`, `thinking`, `speaking` or `welcome` |
| `turn_id`, `conversation_id` | The running turn and its chat, or `null` (also in the state `welcome`) |
| `active_id` | The robot's current chat, or `null`. See below |
| `storage_ok` | `false` below 200 MB free; `chat.send` is then refused |
| `free_mb` | Whole MB free on the state folder's disk, or `null` |
| `llm` | `model`; `ready` once the model has answered a warm-up or a question; `error` after the last attempt failed, as a reason code (`llm_unavailable`, `model_missing`, `error`) |
| `voice` | The two speech services: `stt` (speech to text) and `tts` (text to speech). `ready` once the service has said what it is (Wyoming's `describe`), asked at start and again every 30 s; `name`, what it said; `error`, why it isn't ready |
| `startup_count` | As in `status` |
| `pinned` | The current chat's pinned file, as in `chat.get`, or `null` (also with no current chat) |

**The current chat** (`active_id`) is the chat the robot's own button adds
to. It moves only when a turn is added to a chat, or when the
[welcome](#the-welcome) starts its own chat. Opening a chat in
a console never moves it. It is cleared (`chat.active` with `null`) when the
current chat is deleted, by `chat.delete_all`, and when the participant code
changes (`research.set`). It is not kept across a restart: after every start it
is `null`.

**`chat.list`.** Newest first, by the id of each chat's last message (not by
wall-clock time, since the robot has no battery-backed clock), at most the 200
newest:

```json
{"chats": [{"id": "a81e…", "title": "What is photosynthesis?",
            "created_at": 1763460000.5, "last_at": 1763460042.1, "messages": 4}],
 "active_id": "a81e…"}
```

`created_at` and `last_at` are Unix seconds from the robot's clock, which can be
wrong when it has been offline. `messages` counts questions and answers.

**`chat.get`.** One page of a chat's messages, oldest first. `limit` defaults to
50 (at most 200). `before` is a message `id`: only older messages are returned,
for scrolling up. `more` is `true` when older messages exist. An unknown `id` is
`INVALID_ARGS`.

```json
{"id": "a81e…", "title": "What is photosynthesis?",
 "messages": [
   {"id": 41, "turn_id": "5f0c…", "role": "user", "text": "What is photosynthesis?",
    "status": "done", "source": "console", "created_at": 1763460000.5,
    "truncated": false, "reason": null,
    "files": [{"id": "9d1c…", "name": "notes.md", "mime": "text/markdown", "size": 9200,
               "readable": true, "read_chars": 1500, "deleted": false}]},
   {"id": 42, "turn_id": "5f0c…", "role": "assistant", "text": "Photosynthesis is how plants turn light into food. ",
    "status": "streaming", "source": "console", "created_at": 1763460003.9,
    "truncated": false, "reason": null, "files": []}],
 "more": false,
 "streaming": {"turn_id": "5f0c…", "next_index": 1},
 "pinned": {"file_ids": ["9d1c…"], "read_chars": 1500, "total_chars": 9200}}
```

| Field | Values |
|---|---|
| `role` | `user` or `assistant` |
| `status` | `done`, `streaming` (the answer being written now), `stopped`, `failed` |
| `source` | `console`, `voice` for a spoken question and its answer, or `routine` for a line of the [welcome](#the-welcome) (an `assistant` message with no question; the model never reads it) |
| `truncated` | `true` when the 200-token cap ended the answer |
| `reason` | For `stopped` and `failed`, as in `chat.done`; otherwise `null` |
| `files` | The question's files, in the order they were attached; `[]` for answers. See [files in chats](#files-in-chats) |

`pinned` is the file the model is reading in this chat, or `null`: `file_ids`
(one question's files), `read_chars` (how many characters of them it reads) and
`total_chars` (how many they have). For the line "The robot is reading notes.md
(first 1,500 of 9,200 characters)".

`streaming` is set while this chat's answer is being written, else `null`. The
streaming answer's `text` is everything sent so far as `chat.delta`, and
`next_index` is the `index` of the next delta. A console catching up shows that
text and then applies the deltas from `next_index` on, ignoring lower ones.

An answer that failed or was stopped before its first word is saved too, with
`text: ""`, so a console opened later can show what happened to the question.

**`chat.delete`** removes the chat and all its messages; **`chat.delete_all`**
removes every chat, and requires `confirm: true` with no default, like the power
verbs. If the answer being written belongs to what is deleted, it is stopped
first (reason `deleted`). Deleted text is overwritten on disk
(`secure_delete`), and `chat.delete_all` also compacts the database file. This is
the privacy button.

#### Files in chats

A file is uploaded first ([`/files/upload`](#filesupload-a-file-for-a-question)),
then attached by naming it in `chat.send`'s `file_ids`. Every file is stored
and shown in its chat; at most 20 MB each, and an upload is refused when the
robot would have less than 200 MB free after it. Files are fetched over
[`/files/download`](#filesdownload-a-file-or-the-export). A file never sent is
deleted after 1 hour, and at every start.

| Field | Meaning |
|---|---|
| `id` | The file's id (a UUID) |
| `name`, `mime`, `size` | As uploaded; `size` in bytes. Kept after a delete |
| `readable` | `true` when the model can read it: the name ends in `.txt` or `.md` (any case) and the content is valid UTF-8. Anything else is "not read by the robot" |
| `read_chars` | How many characters the model reads, 0 when not readable. One question's files share **1,500 characters**, in the order attached: each takes what it has until they run out |
| `deleted` | `true` after `chat.file.delete` |

**What the model reads (the pin).** The readable files of the chat's newest
question that has any are *pinned*: they are one `user` message right under the
system prompt in every later turn of that chat, so follow-up questions see them:

```text
The student shared notes.md (first 1,500 of 9,200 characters):
<the first 1,500 characters>
```

(`The student shared notes.md:` when it is read whole; a blank line between
files). While a file is pinned the history room is 800 tokens minus this
message, so the prompt is never longer than without files. The system prompt
and the pin start every prompt of the chat byte for byte, so Ollama reads the
file once, when it is attached, not on every question. A later question with a
readable file replaces the pin. The pin is worked out from the saved messages,
so it is the same after a restart. The saved question is the text alone.

**`chat.file.delete`** clears a sent file's contents (overwritten on disk) and
keeps its name and size, so its message can still show "notes.md (deleted)",
then publishes `chat.file.deleted`. A deleted pinned file ends the pin: the
newest earlier question with a readable, undeleted file is pinned instead, if
there is one. On a file never sent it removes the file entirely (the event has
`conversation_id` and `message_id` `null`). Deleting an already deleted file
returns `{deleted: true}` again with no event; an unknown id is `INVALID_ARGS`.
Deleting a chat deletes its files; `chat.delete_all` deletes every sent file
(files not sent yet belong to no chat and stay until sent or expired).

**`llm.status`.** Read-only. `loaded` is whether Ollama has the model in memory
right now (`/api/ps`); `ready` and `error` are as in `chat.status`. When Ollama
can't be reached, `loaded` is `false` and `error` is `llm_unavailable`.

#### Voice

The robot listens with its own microphone, turns the question into text, and
answers it aloud, sentence by sentence. A press of its button and a console's
`chat.listen` do the same thing; the button sends no command.

**`chat.listen`** opens the microphone. One voice turn at a time, and only from
`idle`:

- The first trigger, the button or a console, fixes the chat. From a console:
  the chat in `conversation_id`, or a new chat without one. From the button: the
  current chat, or a new one after an hour without a turn or after a restart.
  During the [welcome](#the-welcome) it is the Welcome chat, and the hour starts
  again when the welcome ends.
- **A second trigger while the robot listens ends the question**, from anywhere:
  `chat.listen` again (it answers with the running turn's ids), `chat.listen.stop`,
  or the button.
- `conversation_id` in the result is `null` for a new chat, whose id is chosen
  when the question is saved. An unknown id is `INVALID_ARGS`.
- If the microphone was muted, it is unmuted, with the usual `audio.mic_mute`
  event, and stays unmuted afterwards.
- Busy (`transcribing`, `thinking`, `speaking`): `PERIPHERAL_BUSY`,
  `The robot is answering`. Speech to text not running: `PERIPHERAL_UNAVAILABLE`
  with the reason. Chat not running, or the disk full: `PERIPHERAL_UNAVAILABLE`,
  as for `chat.send`.

**The question ends** 1.0 s after the user stops talking, on a second trigger,
or after 15 s (`RSC_HOST_LISTEN_MAX_S`), whichever comes first. The first 0.3 s
of the recording is dropped. Under 0.3 s of speech, or no words in it, is
`nothing`: no turn. Recordings are never written to disk.

A voice is sound at least 9 dB louder than the room (and above -50 dBFS); it
starts with 0.1 s of such sound in a row. The room's level is the quieter half
of the 0.2 s after the dropped part, and is lowered if a quieter stretch comes.
If nobody speaks, the robot listens until the 15 s are over.

**`chat.listen.stop`** ends the question; what was said goes on to speech to
text. `stopped` is `false` when the robot isn't listening, or `turn_id` is given
and isn't the turn that listens. To throw the question away, use `chat.stop`.

**The button:**

| The robot is | Short press | Held for 1 s |
|---|---|---|
| `idle` | starts listening | the same |
| `listening` | ends the question | cancels it: no question is saved |
| `transcribing`, `thinking`, `speaking` | nothing; the button light blinks three times | stops the answer, as `chat.stop` |
| `welcome` | nothing; the button light blinks three times | cancels the [welcome](#the-welcome) |

A held press acts after 1 s, with the button still down; a short one when it is
released. Listening starts at the press itself.

The button light is on while the robot listens, and goes back to what it showed
before. Three quick blinks mean "nothing heard" or "busy". Neither is a
`button_led.state` event, and a `button_led` command meanwhile shows once the cue
is over. With speech to text not running, a press does nothing.

**What is spoken.** A spoken question is always answered aloud; a typed one only
with `speak_typed` on ([settings](#settings)). Nothing is spoken while the
speaker is muted, which is checked when the first sentence is ready. With text to
speech not running, the answer is still written
and saved, and `robot_speech.done` says `failed`. The microphone is never open
while the robot speaks.

#### The answer, as events

```text
typed:   chat.turn → robot.state {thinking} → chat.delta ×n → chat.done → robot.state {idle}

spoken:  robot.state {listening} → chat.listening → robot.state {transcribing}
         → chat.listen.done {heard} → chat.turn → robot.state {thinking} → chat.delta ×n
         → robot_speech.started → robot.state {speaking} → chat.done
         → robot_speech.done → robot.state {idle}
```

In a spoken answer the robot starts to speak while the model is still writing,
so the `chat.delta`s go on after `robot_speech.started`. `chat.done` means the
**writing** ended; it can come long before the last sound. An answer to a typed
question that is read aloud has the same end. **A console frees its composer on
`robot.state` `idle`, not on `chat.done`.**

`chat.active` (when the current chat moved) and `chat.updated` (the chat list
changed) come between, as described in [chat events](#chat-events).

- **`chat.delta`** carries one piece of the answer and its `index`, counting from
  0 per turn. A piece ends at the end of a sentence (`.`, `!` or `?` followed by
  a space or newline, or a newline) or after 1 s without one, whichever comes
  first. A missing `index` means a lost event: re-read with `chat.get`.
- **`chat.done`** always ends a turn, whatever happened, and carries the **whole
  final answer** in `text`. A console replaces what it streamed with it: it can
  differ from the joined deltas (the unfinished last sentence of a capped answer
  is dropped, and surrounding whitespace is trimmed).
- Only a last line from Ollama with `done: true` means `done`. A stream that ends
  any other way is `stopped` if a stop was asked for, otherwise `failed`.

| `outcome` | `reason` | When |
|---|---|---|
| `done` | none | Ollama finished. `truncated: true` if the 200-token cap ended it |
| `stopped` | `stopped_by_user` | `chat.stop` or `robot.stop_all` |
| `stopped` | `deleted` | `chat.delete` or `chat.delete_all` removed its chat |
| `stopped` | `restart` | The daemon is stopping, or `system.poweroff` / `system.reboot` was accepted |
| `failed` | `llm_unavailable` | Ollama couldn't be reached within 5 s, or closed the connection before answering |
| `failed` | `model_missing` | Ollama answered 404: the model isn't installed. It is never downloaded by the robot |
| `failed` | `storage_full` | The answer couldn't be saved because the disk is full |
| `failed` | `timeout` | The whole turn took more than 180 s |
| `failed` | `error` | Anything else, such as Ollama answering an error or cutting the stream |

A stopped answer keeps the text written so far.

**The model.** Every request uses the same options, so Ollama never reloads the
model between requests: `think: false`, `keep_alive: -1` (never unloaded),
`num_ctx: 2048`, `num_predict: 200`. `<think>…</think>` is removed from answers
anyway. When the daemon starts it sends an empty request so the model loads,
and retries every 30 s until that works; a question sent before then is
accepted and simply waits for the load. The model reads the system prompt
(`settings.get`), the chat's pinned file if any ([files in chats](#files-in-chats)),
at most the 4 latest earlier turns of the chat and about 800 tokens of them
(less the pinned file), and the question. When either limit is passed, the
oldest half of that history is dropped at once. Every turn is still saved in
full.

### Settings

Kept on the robot (`settings.json` in the state folder), so every console and the
robot itself use the same.

| Verb | Args | Result |
|---|---|---|
| `settings.get` |, | `{"system_prompt", "default_system_prompt", "onboarding", "speak_typed"}` |
| `settings.set` | `{"system_prompt"?, "onboarding"?: bool, "speak_typed"?: bool}` | Same as `settings.get` |

`system_prompt` is at most 2,000 characters. An empty (or only whitespace)
prompt means "use the default", and `settings.get` then returns `""` with the
default in `default_system_prompt`. A changed prompt applies from the next
question. `onboarding` (default `true`) means the [welcome](#the-welcome) should be
offered. The end of the welcome and `routine.skip` turn it off; a new participant
code turns it on. `speak_typed` (default `false`): answers to typed
questions are read aloud too. Every change publishes `settings.changed`.

### Research mode

Two switches and a participant code for studies. Changed with the custom
command in the console's Advanced panel.

| Verb | Args | Result |
|---|---|---|
| `research.set` | `{"measure"?: bool, "waiting"?: bool, "participant"?: string}` | Same as `research.status` |
| `research.status` |, | See below |

```json
{"measure": true, "waiting": false, "participant": "P07",
 "log_ok": true, "log_file": "/var/lib/rsc-host/logs/startup-0007-01.jsonl",
 "free_mb": 20480, "startup_count": 7}
```

| Field | Meaning |
|---|---|
| `measure` | Timings are written to the log. Off by default; kept across a restart |
| `waiting` | [The waiting routine](#the-waiting-routine) runs while an answer loads. A question uses the switch as it was when it started. Off by default; kept across a restart |
| `participant` | The participant code, or `null`. Letters, digits, `-` and `_`, 1 to 16 characters; anything else is `INVALID_ARGS`. `""` clears it. **Cleared at every start** |
| `log_ok` | `false` when the log can't be written; `log_error` then says why. Chat carries on |
| `log_error` | Only when `log_ok` is `false` |
| `log_file` | Full path of the log file being written, or `null` before its first line |
| `free_mb` | Whole MB free on the state folder's disk, or `null`. The log stops below 200 MB |
| `startup_count` | As in `status` |

Any change publishes `research.changed`.

- **A `participant` while the robot is answering is refused** with
  `PERIPHERAL_BUSY` (`The robot is answering`), so a new participant never cuts
  into someone's answer. This applies to any `research.set` that includes
  `participant`.
- **Changing the participant code clears the current chat** (`chat.active` with
  `null`), including clearing it with `""`, so the next person never continues
  the last one's chat. Setting the same code again changes nothing.
- A turn reads `measure` and the participant once, when it starts, and logs to
  its end even if they change meanwhile.
- **During the [welcome](#the-welcome) a `participant` is refused** with
  `PERIPHERAL_BUSY` (`Wait until the welcome has ended.`).
- **A new participant code turns `onboarding` on** ([settings](#settings)).
  Clearing the code, or setting the same one again, doesn't.
- Changing the participant code also starts the waiting routine's shuffled actions
  afresh.

The log is JSON Lines in `<state folder>/logs/`: one file per start,
`startup-<startup_count>-<part>.jsonl` (`startup-0007-01.jsonl`), with the next
part started at 10 MB. Files are never renamed or deleted by the daemon. It
holds timings and ids only, never chat text or file names. `scripts/timing_report.py` reads it.

Lines about files, while measuring: `file` `upload` `{size, readable,
read_chars}` for each upload (`read_chars` is what the model would read of that
file alone, at most 1,500), `file` `export` `{bytes, seconds}` after an export,
and `llm_request` carries `file_characters`, the characters of the pinned files
in that prompt.

Lines about voice, while measuring: `listen` `start` `{by, conversation_id,
unmuted}`, `user_speech_start`, `user_speech_end` (the user's last sound) and
`end` `{how, audio_s, voiced_s}`; `stt` `start` `{audio_s}` and `end`
`{characters, empty}`; `speak` `sentence` `{index, characters, synth_s,
waited_s}`, `robot_speech_start` and `robot_speech_end` `{outcome, sentences}`.
`turn_start` has `source: "voice"`. `turn_end` comes after the last sound and has
`spoken` (the answer was to be read aloud) and, if not, `not_spoken` (`muted` or
`not_requested`). `header` has `stt` and `tts`, each `{name, version}`.

Lines about the waiting routine, while measuring: `routine` `start` `{routine,
run_id}`, `action_start` `{action}`, `action_end` `{action, how}` (`done` or `cut`),
`action_skipped` `{action, why}` (`flipper_moving`, `flipper_stopped`,
`unavailable`, `error`), `cue` `{}` and `end` `{outcome, reason, actions}` (how many
ran). The actions are `excited`, `flippers`, `rainbow` and `wave`. An action that
breaks after `action_start` gets `action_skipped` instead of `action_end` and isn't
counted.

Lines about the welcome, while measuring (the switch is read once, when it starts):
`routine` `start` `{routine, run_id}`, `step` `{step}`, `smile` `{seconds}` (from
SAD being shown) or `{timeout: true}`, `skipped` `{step}` (0 when no welcome was
running), `cancelled` `{step, why}` and `end` `{outcome, reason}`. Its question's
`turn_start` has `onboarding: true`; `scripts/timing_report.py` leaves that turn
out and says how many it left out.

**The export.** `/files/download` with `{"export": true}` sends one zip of
everything on the robot, only while `measure` or `waiting` is on (otherwise
`not_research`). See [`/files/download`](#filesdownload-a-file-or-the-export).

---

## Event topics

`source: "host"`:

| Topic | Data |
|---|---|
| `flipper.<id>.state` | `{"speed", "enabled"}` |
| `ring.mode` | `{"mode", "params"}` |
| `button.press` / `button.release` | `{"pin"}` |
| `button_led.state` | `{"mode", "duty"}` |
| `audio.play.started` / `.done` | `{"bytes", "outcome"?}` |
| `audio.stream.started` / `.done` | `{"samplerate", "channels", "sample_width"?, "outcome"?}` |
| `audio.capture.started` | Full capture format |
| `audio.capture.stopped` | `{}` |
| `audio.volume` | `{"volume", "index", "muted", ...}` |
| `audio.mute` | `{"muted", "volume"}` |
| `audio.mic_mute` | `{"mic_muted", "controls"}` |
| `system.poweroff` / `system.reboot` | `{"pending": true}`, or `{"scheduled": false, "failed": true, "reason"}` if logind refuses after scheduling |
| `cyd.state` | `{"mood", "cycle", "bright", "auto_bright", "reports"}`; see below |
| `chat.turn` | `{"turn_id", "conversation_id", "text", "source", "new_chat", "title", "files"}` |
| `chat.delta` | `{"turn_id", "index", "text"}` |
| `chat.done` | `{"turn_id", "conversation_id", "outcome", "reason"?, "text", "truncated"}` |
| `chat.updated` | `{"conversation_id"?, "deleted"?}` |
| `chat.active` | `{"conversation_id"}`, a chat id or `null` |
| `chat.listening` | `{"turn_id", "conversation_id", "by"}` |
| `chat.listen.done` | `{"turn_id", "outcome", "reason"?}` |
| `robot_speech.started` | `{"turn_id"}` |
| `robot_speech.done` | `{"turn_id", "outcome", "reason"?}` |
| `chat.file.deleted` | `{"id", "conversation_id", "message_id"}` |
| `robot.state` | `{"state", "turn_id"?}` |
| `routine.started` | `{"run_id", "routine", "turn_id", "locks": [...]}`; `routine` is `waiting` or `onboarding`. `turn_id` is `null` for the welcome |
| `routine.step` | `{"run_id", "routine": "onboarding", "step": 1..5, "of": 5, "locks": [...]}` |
| `routine.done` | `{"run_id", "routine", "turn_id", "outcome", "reason"?}`; `turn_id` is `null` for the welcome |
| `chat.said` | `{"conversation_id", "turn_id", "text"}` |
| `settings.changed` | Same as the `settings.get` result |
| `research.changed` | Same as the `research.status` result |

`source: "cyd"`:

| Topic | Data |
|---|---|
| `host_vol` | `{"value": 0..100}` |
| `host_mute` / `host_mic` | `{}` |
| `host_reboot` / `host_poweroff` | `{}` |
| `host_ready` | `{}` |

The screen's report lines (`host_face`, `host_cycle`, `host_bright`,
`host_auto_bright`) are **not** published as events: a cycling screen sends a
face every few seconds and would fill the 256-event history. They update
`cyd.state`, which is.

### `cyd.state`

The face, cycling, brightness and auto-brightness belong to the screen; the
host records what it reports and passes it on. Published only when a value
changes.

```json
{"mood": "HAPPY", "cycle": false, "bright": 60, "auto_bright": false, "reports": true}
```

| Field | Values |
|---|---|
| `mood` | One of the ten `cyd.mood` names, `"THINKING"` during the waiting routine, `"CUSTOM"` after `face`, or `null` |
| `cycle` | `true` while the screen cycles moods, or `null` |
| `bright` | The brightness setting, 0..100, or `null`. Not auto-brightness's own changes |
| `auto_bright` | bool or `null` |
| `reports` | `false` until the firmware sends a report line or `host_ready`. While false, the other fields are only what the host last sent |

`null` means not known. The report lines behind it never make the host write
to the screen.

`host_ready` means the screen restarted. The host turns state push on (even if
the start-up probe timed out) and pushes volume, mute and mic mute again,
publishing no audio event since nothing changed on the host.

Panel actions produce **both**: the `cyd` event recording what arrived, and the
matching `host` event recording what the daemon did about it. A client tracking
state should follow the `host` topics. They are the same names the verbs
publish, whichever surface caused the change.

Ramps emit roughly five `flipper.<id>.state` events regardless of duration, so
a short ramp is still legible rather than arriving as a single jump.

### Chat events

Times are never extra fields on an event (the event shape forbids them); they
are in `chat.get`'s `created_at` and in the research log.

| Topic | When | Data |
|---|---|---|
| `chat.turn` | A question was accepted and saved. Every console shows the question when this arrives, including the one that sent it | `turn_id`, `conversation_id`, `text`, `source` (`console` or `voice`), `new_chat`, `title` (the chat's title), `files` (as in `chat.get`) |
| `chat.delta` | A piece of the answer | `turn_id`, `index` (from 0), `text` |
| `chat.done` | The turn ended, always exactly once per `chat.turn` | `turn_id`, `conversation_id`, `outcome`, `reason` (not for `done`), `text` (the whole final answer), `truncated` |
| `chat.updated` | The chat list changed | `{"conversation_id"}` when a question was saved (a new chat, or a new `last_at`) and again when its turn ended (`messages` changed); `{"conversation_id", "deleted": true}` after `chat.delete`; `{"deleted": true}` after `chat.delete_all`. Never per delta |
| `chat.active` | The current chat moved or was cleared | `{"conversation_id": "…"}` or `{"conversation_id": null}` |
| `chat.file.deleted` | `chat.file.delete` deleted a file | `{"id", "conversation_id", "message_id"}`; both `null` for a file never sent. The console marks it deleted and re-reads `pinned` |
| `chat.said` | The robot said a line of the [welcome](#the-welcome), and it was saved | `conversation_id`, `turn_id` (each line has its own), `text`. No `chat.turn` or `chat.done` belongs to it; `chat.updated` follows |
| `chat.listening` | The microphone opened | `turn_id`, `conversation_id` (`null`: a new chat), `by` (`button` or `console`) |
| `chat.listen.done` | Recording and transcription are over | `turn_id`, `outcome`: `heard` (`chat.turn` follows at once), `nothing`, `cancelled` or `failed`; `reason` for `failed`: `stt_unavailable`, `capture_failed`, or, when the heard question couldn't be saved, `storage_full` or `error` |
| `robot_speech.started` | The robot's first sound | `turn_id` |
| `robot_speech.done` | The robot's last sound | `turn_id`, `outcome`: `done`, `stopped` or `failed`; `reason` for `failed`: `tts_unavailable` or `playback_failed` |
| `robot.state` | The robot's state changed | `state`, and `turn_id` in every state but `idle` and `welcome` |

Per typed turn the order is `chat.turn`, then `chat.active` if the current chat moved,
then `chat.updated`, then `robot.state` `thinking`, then the deltas, then
`chat.done`, `robot.state` `idle` and `chat.updated`.

`robot.state` is `idle`, `listening`, `transcribing`, `thinking`, `speaking` or
`welcome` (the robot talks in its [welcome](#the-welcome), all of it but step 3's
question and answer; there is no turn, and `chat.stop` stops nothing).
`speaking` runs from the first sound to the last, also while the model is still
writing. "The robot is answering" (busy) means any state but `idle`. The turn's
id is made when listening starts, so every event of a spoken turn carries the
same `turn_id`.

A console that misses events (an `seq` that isn't the previous one plus 1, or a
skipped delta `index`) catches up with `chat.status`, `chat.list` and `chat.get`
for the open chat. `events.history` isn't the way to catch up on chat: it holds
the last 256 events of every kind, while `chat.get` returns what is saved.

---

## Binary endpoints

### `/audio/out`: upload WAV, daemon plays it

Send WAV bytes as binary frames, split however convenient, as fast as you like.
The daemon buffers until it can parse the header, extracts rate, channels and
width from `fmt `, then streams the PCM to ALSA as it arrives. It keeps reading
ahead of playback, holding up to the 20 MB cap in memory. On client close it
plays what it holds to the end, so closing as soon as the last frame is sent
doesn't cut the clip short.

Lifecycle events go to the control channel, not this socket.

RIFF/WAVE PCM (format 1), 16-bit. Non-PCM variants get a `1003` close. Cap:
20 MB per session.

### `/audio/in`: daemon streams captured PCM

Every frame is binary PCM; **nothing else is sent on this socket.** The format
is not inferable from the stream, so it travels on the control channel instead:
`audio.capture.started` carries it, and `audio.capture.config` returns it on
demand.

Defaults are 16-bit signed LE mono at `RSC_HOST_AUDIO_STREAM_RATE`, which on
current robots is 48000. Do not assume 16 kHz.

Ends when the client closes, when the daemon stops capture, or on a zero-length
frame used as an end-of-stream sentinel. A second concurrent client gets a
`1013` close, one capture session at a time.

### `/files/upload`: a file for a question

1. Send one text frame: `{"name", "mime", "size"}`.
2. Send binary frames (each under 1 MiB) until `size` bytes have gone.
3. The daemon answers with one text frame and closes:
   `{"ok": true, "file": {"id", "name", "mime", "size", "readable"}}`, or
   `{"ok": false, "error": {"code", "message"}}`.

The file is then *unsent* until `chat.send` names it (see
[files in chats](#files-in-chats)).

- `name`: 1 to 255 characters, no `/`, `\` or control characters, not `.` or
  `..`. `mime`: up to 255 characters; `""` is stored as
  `application/octet-stream`. `size`: 0 to 20 MB (20,971,520 bytes).
- `too_large`, `busy` and `storage_low` are decided from the header, so the
  answer can come before any data is sent.
- A connection that closes before `size` bytes stores nothing (there's no one
  to answer).

| Code | When |
|---|---|
| `bad_header` | The first frame isn't a JSON object with a good `name`, `mime` and `size`, or a text frame arrives inside the data |
| `too_large` | `size` is over 20 MB |
| `busy` | 2 uploads are running already (for the whole robot) |
| `storage_low` | The robot would have less than 200 MB free after this file |
| `size_mismatch` | More bytes came than `size` said |
| `timeout` | Nothing arrived for 30 s, the header included. Nothing is stored |
| `chat_unavailable` | Chat isn't running (see `chat.status`) |

### `/files/download`: a file, or the export

1. Send one text frame: `{"id"}` for a file, or `{"export": true}`.
2. The daemon answers `{"ok": true, "name", "mime", "size"}`, then sends the
   bytes as binary frames of 256 KiB (the last one shorter; none for an empty
   file), then closes. Or it answers `{"ok": false, "error": {"code", "message"}}`.

| Code | When |
|---|---|
| `bad_header` | Not `{"id": "…"}` or `{"export": true}` (both at once is refused too) |
| `not_found` | No such file, or it was deleted |
| `not_research` | An export while neither `measure` nor `waiting` is on |
| `storage_low` | No room for the export's temporary files above the 200 MB floor |
| `chat_unavailable` | Chat isn't running |

**The export** is one zip of everything on the robot (every participant, every
chat), named `rsc-export-s<startup_count>-<YYYYMMDD-HHMM>.zip`
(`rsc-export-s0007-20261121-1437.zip`; the robot's local time, which can be
wrong offline, while the start count can't):

| Path in the zip | What it is |
|---|---|
| `manifest.json` | `{"robot", "host_version", "startup_count", "made_at", "measure", "waiting"}`; `made_at` in Unix seconds |
| `timing/startup-NNNN-PP.jsonl` | Every timing log file, as is (`scripts/timing_report.py timing/` reads them) |
| `chats.db` | A consistent snapshot of the chat database (SQLite's backup API), one self-contained file |
| `chats.json` | `{"chats": [{"id", "title", "created_at", "last_at", "messages": [...]}]}`; each message's `files` have `path`, the file's place in the zip (`null` when deleted) |
| `files/<chat id>/<name>` | Every stored file; a repeated name gets ` (2)` before its extension (`notes (2).md`) |

The zip is built in a temporary file in the state folder, sent, then deleted
(one left by a crash is deleted at the next start). Files never sent aren't in
it.

---

## Reconnect and history replay

```json
{"type": "cmd", "id": "r1", "verb": "events.history",
 "args": {"since_seq": 42, "topic": "button.press"}}
```

Returns events with `seq >= 42`, oldest first, plus `latest_seq`. The buffer is
bounded (256 events), so a long disconnect loses data. Record the last-seen
`seq` before disconnecting if replay must be lossless.