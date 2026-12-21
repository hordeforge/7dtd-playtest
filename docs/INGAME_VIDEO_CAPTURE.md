# In-game video capture: motion evidence beside the still frame

## Status

Implemented (2026-08-25). `CaseDef.StagedClip` (CaseDef.cs, beside `Staged`),
`Helpers.CaptureClipFrame` (Helpers.Ui.cs, beside `CaptureFrame`), the
`clip frame`/`clip complete` log line pair, `scripts/capture_video.sh`,
and the on-demand recorder `ClipRecorder` / `Helpers.BeginClip` / `EndClip`
(recording decoupled from staging, ticked on the same gmUpdate hook) all
shipped. The structural tests in `scripts/test_scenario_provider_surface.py`
pin the public surface and the log contract; `make test` covers the rest
offline. Live runs on a b18 client and on a V3.4.0 b10 client on
2026-11-05 captured real clips from a real client (see "Live run" below):
the machine half of the acceptance is checked, the human-watch box is not.
The V3.5.0 b16 retarget on 2026-12-21 did not run the live capture: the
Steam client is still V3.4.0 b10 and was not re-extracted, so the V3.5.0
version authorizer rejects it; the offline suite is the verification for
this pin. The cross-repo
consumer of the capability, `7dtd-asset-pipeline`'s
[docs/prds/0002-video-based-asset-review.md](https://github.com/hordeforge/7dtd-asset-pipeline/blob/main/docs/prds/0002-video-based-asset-review.md),
is implemented and generates `StagedClip` cases for assets declared with a
motion kind in the mod's `.shamway.toml` (`[acceptance] motion_kinds`).
A clip run is still **one concern**: one `*_look` / motion suite per
invocation, `CaseDef.RegisterStaged` on every camera-staged instance so
consecutive holds cannot overlay. Do not comma-list a motion look with
`*_block_*`. Feeds [VIDEO_MODEL_FEEDBACK.md](VIDEO_MODEL_FEEDBACK.md)
(what a clip is reviewed for) and
[ASSET_VIDEO_FEEDBACK_LOOP.md](ASSET_VIDEO_FEEDBACK_LOOP.md) (what a clip is
used for once reviewed).

## Live run (2026-11-05): V3.4.0 b10 client, capture and mux

Re-ran the capture path after the mod was retargeted to V3.4.0 (b10), on a
V3.4.0 client copy joined to a V3.4.0 dedicated-server copy.

Environment: server built from the V3.4.0 install (buildid `26310339`,
`Assembly-CSharp.dll` sha256
`00a962dbbb5ef1bb454368322221f9eb4148dc2d548ed2b77244f9bda5ecc167`),
Navezgane, port 26990, telnet 8089, EAC off,
`ServerDisabledNetworkProtocols=SteamNetworking`, `ServerAllowCrossplay=false`,
`BuildCreate=true`. The dedicated install's `platform.cfg` carried
`crossplatform=None` and `serverplatforms=Steam,XBL,PSN,LAN,Local,`, which the
Steam-free Local client needs to pass PlatformAuth. Client: a reflink copy of
the auto-updated V3.4.0 client (client `Assembly-CSharp.dll` sha256
`cb54022ccc862aa673e0ee55dafe67d842b364c8`), launched under Proton 11.0 with
`CLIENT_PLATFORM=local`.

Runner: `playtest_run.py --provision attach --no-server --server stock
--port 26990 --admin-port 8089 --suite turntable --skip-clean --no-fixtures`.
The `turntable` suite comes from a temporary external provider (not committed;
source at `.scratch/provider/ClipDemoProvider.cs`), rebuilt against the 0.16.0
playtest assembly because an `IScenarioProvider` is discovered by exact
interface identity, so a provider built against an older version registers
nothing.

Results:

- The client mod armed `suites=turntable`, queued one case, joined, and
  emitted `clip complete turntable_boe frames=18 -> playtest-shots/clips/turntable_boe`
  then `PASS turntable/turntable_boe`; the orchestrator reported
  `SUMMARY pass=1 fail=0` and `exit=0` in 62 s.
- 15 frame files reached disk for the 18 the completion line reports, the
  same requested-count-versus-files gap the b18 run recorded. Report:
  `.scratch/logs/turntable-v340/report-1793873053.json` (sha256
  `67800873db788aa66d71db0beb75c7dd2bcc8e2f21262439b68e8b65a84a62ab`).

## Live run (2026-11-05): b18 client, capture and mux

Ran the capture path end to end on a stock V3.3.0 b18 client joined to a
stock V3.3.0 b18 dedicated server on this machine.

Environment: server built from the b18 install (buildid `25661908`,
`Assembly-CSharp.dll` sha256
`e16ff9d539b8fbf64904c0bc090d502286a62464742a9396f0455936ad0beb87`),
Navezgane, port 26970, telnet 8087, EAC off,
`ServerDisabledNetworkProtocols=SteamNetworking`, `ServerAllowCrossplay=false`.
Client: the Safehouse base b18 copy at
`7dtd-sandbox/base/game` (`V 3.3.0 (b18)` in its client log), launched under
Proton 11.0 with `CLIENT_PLATFORM=local`. The Steam client install itself was
auto-updated to `V 3.4.0 (b10)` before this run, so it cannot join a b18
server; the copy is the b18 client.

The suite came from a temporary external provider (not committed, source at
`.scratch/provider/ClipDemoProvider.cs`, sha256
`4ab1c64365b442e8af513422189689082d23dbaa4903ea046784b5b4a3da1b90`)
with two cases: `CaseDef.WalkEntity("zombieBoe")` (on-demand recorder) and a
`CaseDef.StagedClip` turntable that spawns a `zombieBoe`, frames it with
`Helpers.FrameStagedObject`, and rotates it through the hold. The host arm was:

```bash
PATH="$PWD/.local/uv-0.12.13:$PATH" PLAYTEST_PROVISION=attach \
CLIENT_PLATFORM=local GAME=/home/maci/Desktop/hordeforge/7dtd-sandbox/base/game \
./scripts/capture_video.sh --suite turntable \
  --runner .scratch/run_attach.sh --out .scratch/capture-turntable
```

The runner is `playtest_run.py --provision attach --no-server --server stock
--port 26970 --admin-port 8087 --suite <id> --skip-clean --no-fixtures`.

Results:

- The client mod armed `suites=turntable`, queued 1 case, joined the server,
  and the case emitted `scene staged turntable_boe`, then
  `clip complete turntable_boe frames=20 -> playtest-shots/clips/turntable_boe`
  and `PASS turntable/turntable_boe` (`SUMMARY pass=1 fail=0`, `DONE
  exit_hint=0`).
- Every frame in `playtest-shots/clips/turntable_boe/` is a 3840x2160 PNG
  written by the client's own `ScreenCapture`; no screenshot tool ran. 13
  frame files exist out of the 20 the completion line reported, with index
  gaps (`frame-0000`, `0001`, `0002`, `0004`, `0005`, `0007`, `0008`, `0010`,
  `0011`, `0013`, `0014`, `0016`, `0019`). Frame indices are the requested
  count, and a slow PNG write can miss one; the reported count is not a file
  count.
- `capture_video.sh` warned `expected 20 frames, found 13; muxing what
  exists`, then muxed `turntable_boe.mp4` (h264, 3840x2160, 3 frames, 0.75 s)
  from the contiguous prefix and built a contact sheet. The mp4, contact
  sheet, `client.log` and run log all sit in `.scratch/capture-turntable/`.
- A second case, `CaseDef.WalkEntity("zombieBoe")` with `superSize=1`, landed
  all 22 of its reported frames and muxed a 22-frame 5.5 s clip, but the case
  itself FAILed: its render probe reports `PhysicsCapsule=<none>` and
  `collisionReady=False` (11 solid colliders present, ground ready), so the
  case's collision gate did not accept the spawn. The clip is still valid
  material; the case result is not the clip's verdict.

Observed gaps, recorded rather than smoothed: the frame write can fall behind
the requested cadence, the completion line reports requested frames rather
than files on disk, a late frame can photograph the first-person arm after
the camera is restored, and `ffmpeg`'s `frame-%04d` sequence stops at the
first index gap, so "mux what exists" is the contiguous prefix only. Evidence
and hashes are in the acceptance notes below.

## Problem

README's "Visual confirmation" section already establishes the rule for a
single frame, and states the reason plainly: a desktop or window screen grab
is unreliable (the window may be unfocused, occluded, or not mapped, so it
shows a stale or empty frame) and, on a host running more than one client,
unsound (it photographs whatever is in front, which has repeatedly meant
another session's client). `CaseDef.Staged` (CaseDef.cs:189) solves this for
one frame: it calls `Helpers.CaptureFrame` (Helpers.Ui.cs), which uses
Unity's own `ScreenCapture.CaptureScreenshot`, this client process's own
framebuffer, from inside the game.

That fix does not extend to motion. `scripts/capture_frames.sh` is the
existing answer for "more than one frame over a hold" (turntables, a garment
seen from more than one side), and it takes those frames with `spectacle`, a
desktop screenshot tool, cropped afterward with ImageMagick to the client
window's geometry. That is exactly the pattern the same README warns against
one section earlier, for exactly the reason the warning gives: a multi-client
host has more than one window on screen, and a desktop grab shows whichever
one is in front. The script's own comment even acknowledges the adjacent
concern ("whole-desktop shots also catch whatever else is on screen") without
addressing the more serious one (wrong session's window entirely). This has
not caused a documented incident yet only because nothing has said so; the
"another session's client" failure mode named in README's rationale is a
description of what `spectacle -b -n -f` (active/focused window) is exposed
to on this exact host shape.

The gap, concretely: the in-game path proves one moment. The desktop-grab
path proves several moments but is exposed to the same unsoundness the
in-game path exists to avoid. Nothing today gives a turntable, a walk-cycle,
or a timed VFX the same "this is this process's own rendering" guarantee a
single staged frame already has.

## Non-goals

- **No desktop, window, or compositor capture of any kind.** Not `spectacle`,
  not `ffmpeg -f x11grab`/`-f pipewiresrc`, not a capture card, not OBS. Every
  frame in a clip is written by the client process's own `ScreenCapture` call,
  the same primitive the single-shot path already uses.
- **No machine-learning upscaling.** "Super resolution" here means exactly
  what `Helpers.CaptureFrame`'s `superSize` already means: Unity's built-in
  supersampled capture (render at N times the pixels, `superSize=2` is four
  times the pixels), not a trained upscaler. A clip capturing at
  `superSize=2` produces the same kind of frame the existing screenshot
  tooling already produces, just many of them.
- **No real-time-rate video.** A clip is a sampled sequence at a chosen
  cadence (see budget below), not a 30-60fps recording. It answers "does the
  motion look right", not "does it feel smooth at native frame rate";
  smoothness judgements belong to a person playing the build, not a review
  artefact.
- **No unattended recording.** A clip is taken during a `CaseDef.Staged`-style
  hold, the same fixture-not-proof boundary the existing single-shot path
  already draws, or between an explicit `Helpers.BeginClip` / `EndClip` pair.
  Nothing samples frames on its own during an ordinary `Live` case or
  unattended play.
- **No replacement of `capture_frames.sh` for its current single-frame use.**
  That script and `Helpers.CaptureFrame`'s single in-game shot both still
  work for a case that only needs one photograph. This plan gives the
  multi-frame case an in-game path; whether `capture_frames.sh`'s spectacle
  loop is then retired is a decision for whoever owns that migration, not
  this document.

## Design

### Reuse, not a new capture backend

`Helpers.CaptureFrame(name, superSize)` already does the one thing that
matters: it is this process's own rendering, written by Unity, named and
logged in a fixed, greppable shape. A clip is that same call, made
repeatedly on a timer, into a per-clip subdirectory instead of the flat
`playtest-shots/` folder, so frame files never collide with an ordinary
single-shot capture running elsewhere. This needs one small addition to
`Helpers`, not a new capture API:

```csharp
// Helpers.Ui.cs, beside CaptureFrame
public static string CaptureClipFrame(string clipId, int frameIndex, int superSize = 2)
{
    // Same profile/dir resolution as CaptureFrame, under
    // playtest-shots/clips/<clipId>/frame-XXXX.png instead of the flat folder.
}
```

`CaptureFrame` itself is untouched; every existing single-shot caller is
unaffected.

### `CaseDef.StagedClip`

A new factory beside `CaseDef.Staged` (CaseDef.cs:189), built the same way
`Staged` is built: on top of `Live`, with the same `Report.Staged` marker
emitted the instant staging succeeds (never at result time, for the same
reason the doc comment on `Staged` already gives: a screenshot loop keyed on
the case's result photographs the disconnect dialog, not the scene) and the
same "assert only establishes there was something to photograph" boundary.

```csharp
public static CaseDef StagedClip(
    string suite,
    string id,
    string[] tags,
    Func<CaseCtx, bool> stage,
    float holdSeconds = 10f,
    float clipFps = 4f,
    int captureSuperSize = 2,
    string fail = null,
    float pause = 0.5f,
    Action<CaseCtx, float> onHold = null)
```

The sketch below shows the shape of the callback; the shipped `StagedClip`
(`CaseDef.cs:297`) is the authority for its exact timing.

Internally this is `Staged`'s `wait` callback with one change: instead of a
single `if (ctx.IntA == 1 && ctx.IntB == 0 && elapsed >=
Mathf.Min(1f, holdSeconds * 0.25f))` check that fires once (the clamp caps a
short hold's first frame at one second), the clip variant tracks a frame counter in `ctx.IntB`
and fires whenever `elapsed >= nextFrameTime`:

```csharp
wait: ctx =>
{
    float elapsed = Time.unscaledTime - ctx.FloatA;
    if (onHold != null) { /* same turn-the-subject hook as Staged */ }
    if (ctx.IntA == 1)
    {
        float interval = 1f / clipFps;
        int due = Mathf.FloorToInt(elapsed / interval);
        while (ctx.IntB < due)
        {
            Helpers.CaptureClipFrame(id, ctx.IntB, captureSuperSize);
            ctx.IntB++;
        }
    }
    bool done = elapsed >= holdSeconds;
    if (done && ctx.IntC == 0)
    {
        ctx.IntC = 1;
        // AssetName, not the raw id: the collector reads the directory from
        // this line, so the two names have to be one.
        Log.Out("[7dtd-playtest] clip complete " + Helpers.AssetName(id) + " frames=" + ctx.IntB
            + " -> playtest-shots/clips/" + Helpers.AssetName(id));
    }
    return done;
},
```

`onHold`'s existing contract (called every tick with the hold fraction,
throwing does not fail the case, used today to turn a subject into a
turntable) is unchanged and is exactly the mechanism a clip needs to be more
than a static hold with repeated photographs of the same angle: pass an
`onHold` that rotates the subject (or advances a walk/idle animation) across
`holdSeconds`, and the resulting frame sequence is a turntable or a
walk-cycle, taken from inside the game.

`Report.Staged` fires once, at stage time, exactly as it does today; a new
log line marks the frame count only once the hold ends, so a waiting host
process has a single, well-defined completion signal instead of one per
frame (a per-frame log line would be as chatty as the frame count and buys
nothing a completion count doesn't already give).

### Cadence and resolution budget

`ScreenCapture.CaptureScreenshot` encodes and writes at the end of the frame
it was requested on; calling it faster than the game can encode and flush
stalls the render thread, which skews `Time.unscaledTime` and, transitively,
`holdSeconds`. That skew is harmless for correctness (the loop is
wall-clock-driven, so a hitch just means fewer frames land in the same real
time, not a wrong result) but it bounds how aggressive `clipFps` and
`captureSuperSize` can be before a clip stops looking like the thing it is
meant to prove.

| `clipFps` | `superSize` | frames in a 10s hold | per-frame @ crop 1286x992 | clip disk budget |
|---|---|---|---|---|
| 4 (default) | 2 (default) | 40 | ~1-3 MB PNG | ~40-120 MB |
| 8 | 2 | 80 | ~1-3 MB PNG | ~80-240 MB |
| 4 | 1 | 40 | ~0.3-1 MB PNG | ~12-40 MB |
| 12 | 1 | 120 | ~0.3-1 MB PNG | ~36-120 MB |

Default to `clipFps=4, superSize=2`: enough samples over a 10s hold to show
whether a garment clips on a turn or a VFX fires on cue, without asking the
render thread to encode and flush a full-resolution PNG faster than a few
times a second. A case that needs to resolve a fast, specific motion (a
single swing, a short cue) should raise `clipFps` and lower `superSize`
rather than raising both; the table exists so that trade is made
deliberately, not discovered by a disk-full run.

### On-demand recording: `ClipRecorder` / `Helpers.BeginClip` / `EndClip`

`StagedClip` ties a clip to a staged hold. Not every moment worth recording
can be staged: a worn garment needs the player actually walking, a VFX fires
in the world, an item-use animation is the game's own. `ClipRecorder` is the
same frame-sequence guarantee decoupled from staging:

- `Helpers.BeginClip(id, superSize = 2, fps = 4f)` starts a clip; the
  recorder ticks on the same `GameManager.gmUpdate` hook as the scenario
  runner (`Patch_GameManager_PlayTest.Postfix` in Runner.cs, the same hook
`Runner.Tick()` runs on), so it captures
  between case callbacks and from any case, `Live` included.
- `Helpers.EndClip(id)` stops it and emits the same
  `clip complete <id> frames=N` line, so `capture_video.sh` muxes the result
  unchanged.
- Frames land in the same `playtest-shots/clips/<id>/frame-XXXX.png` shape
  via `Helpers.CaptureClipFrame`, at the same super-resolution independence
  from the desktop.

Abandonment is explicit: a clip a failed or timed-out case left active is
abandoned when the runner finishes (`clip abandoned <id> frames=N`), and a
hard cap (300 s) abandons a clip nobody stopped. `clip abandoned` is
deliberately not the completion marker, so a collector never muxes a partial
clip as if it were complete.

## Host-side: `scripts/capture_video.sh`

Modeled directly on `scripts/capture_frames.sh`: same suite-run-in-background
shape, same "refuse to start on top of a live run" guard, same "keep the
client log with the run" self-containment, same `--runner` contract. The
guard is `scripts/playtest_lock.py live` (exit 1 = something is up, exit 2 =
the probe itself failed, and the script refuses on both), which is what
`capture_frames.sh` uses too: the probe inspects each process's executable
rather than matching a command line, so a `tail -f` or a wait loop watching
the run cannot be mistaken for the game. It differs only in what it waits for
and what it does once the wait ends:

1. Wait for `clip complete <id>` in the client log (written after this run
   started, same anti-stale-log guard `capture_frames.sh` already uses for
   `scene staged`), rather than sampling on an external timer.
2. Because the write is asynchronous, poll (up to 30 s) for the last expected
   frame file (`frame-<frames-1>.png`) to actually exist on disk before
   treating the clip as complete; the log line names the count, so the last
   index is known without guessing.
3. Mux `playtest-shots/clips/<id>/frame-%04d.png` into
   `<out>/<id>.mp4` with `ffmpeg -framerate <clipFps> -i ... -pix_fmt yuv420p`.
   `ffmpeg` here only ever reads files this process already wrote to disk; it
   never touches a display, a compositor, or a capture device. `ffmpeg` is
   checked before the suite starts and is required: a clip output directory
   with no mp4 in it is not the artefact this script promises, so the run
   does not begin at all (same "prefer missing over fakes" posture AGENTS.md
   already states for this repo).
4. Build a contact sheet from the same frames with `montage`, the same call
   `capture_frames.sh` makes, so a reviewer who wants a single image still
   gets one. Unlike `ffmpeg`, `montage` is optional: without it the mp4 and
   the RESULT block still name the source frames.

```bash
./scripts/capture_video.sh --suite <id>
./scripts/capture_video.sh --suite <id> --out ./clips --runner ./my-wrapper.sh
```

`CAPTURE_CLIP_ID` (default: the first `clip complete` seen in the log) and
`CAPTURE_FPS` are video-only; `capture_frames.sh` has no clip id and tunes with
its own `CAPTURE_FRAMES` / `CAPTURE_INTERVAL` / `CAPTURE_CROP`.
`CAPTURE_CROP` has no counterpart here: it crops a desktop grab to the
client window, and every frame in a clip is already the client window at
`captureSuperSize`.

## Failure modes

| Condition | Behaviour |
|---|---|
| `stage` never returns true | Same as `Staged` today: case fails, no frames were worth taking |
| `onHold` throws | Logged, hold continues (frames already being taken are not discarded) |
| render thread cannot keep up with `clipFps` | Fewer frames land in `holdSeconds`; `clip complete` reports the real count, never a padded one |
| last frame file missing after the poll window | `capture_video.sh` exits non-zero naming the missing `frame-XXXX.png` and the directory holding the frames that did land, rather than muxing a gap as if it were continuous motion. Seen live 2026-11-05 on a `superSize=2` walk run: `frames=6` reported, `frame-0005.png` never appeared |
| a frame write lands after the camera is restored | The late frame can photograph the first-person arm; the completion count still includes it. Seen live 2026-11-05 in the turntable contact sheet |
| reported and actual frame counts disagree | Warn, then mux what exists; the RESULT block prints both counts. Observed live 2026-11-05: 13 of 20 files, with index gaps, so the `frame-%04d` mux is the contiguous prefix (3 frames); the warning names the real file count |
| two staged clips reuse the same `id` in one run | `StagedClip` clears that clip's frame directory before each take, so the later take replaces the earlier evidence rather than mixing stale frames into it; name clip ids for what they show, same as any other case id |

## Implementation

1. `Helpers.CaptureClipFrame` in `Source/PlayTestMod/Helpers.Ui.cs`, beside
   `CaptureFrame`, with the same profile-resolution and `AssetName` reuse.
2. `CaseDef.StagedClip` in `Source/PlayTestMod/CaseDef.cs`, beside `Staged`,
   sharing `Live` the same way `Staged` does.
3. `scripts/capture_video.sh`, copied in shape from `scripts/capture_frames.sh`
   and adapted per Design above.
4. Structural test mirroring `scripts/test_scenario_provider_surface.py`'s
   existing catalog/README/SCENARIOS drift checks: a `StagedClip` case id
   documented in SCENARIOS.md, `clip complete` added to the stable log
   contract table in README.md.
5. One real clip, on a real staged case with an `onHold` turntable, muxed and
   watched by a person, before this is called done. A script that produces a
   technically valid mp4 of the wrong thing is not evidence.

## Acceptance criteria

- [x] A `StagedClip` case produces N frames written entirely by
  `ScreenCapture.CaptureScreenshot`; no external screenshot tool runs. Live
  2026-11-05: `PASS turntable/turntable_boe` reported 20 frames, 13 PNG files
  of 3840x2160 landed (index gaps), each written by the client process.
- [x] `capture_video.sh` waits on the `clip complete` marker in a log written
  after its own run started (same anti-stale guard as `capture_frames.sh`).
  The marker parse is pinned by `scripts/test_capture_video_surface.py`,
  which runs the script's own parse fragment, so the log contract cannot
  drift from the collector.
- [x] `capture_video.sh` refuses to start over a live client, same guard, same
  reason (`playtest_lock.py live`, refusing on both "something is up" and
  "the probe could not tell"). A dedicated or zdtd server does not block it.
- [x] The muxed clip survives in `.local/capture/` alongside the run's
  `client.log` and run log, self-contained the same way a
  `capture_frames.sh` run already is. Live 2026-11-05 used `--out
  .scratch/capture-turntable/` (the same layout): `turntable_boe.mp4`, its
  contact sheet, `client.log` and the run log are all there. Caveat: the mp4
  is 3 contiguous frames (0.75 s) because the source frames had index gaps
  and `ffmpeg`'s `frame-%04d` sequence stops at the first gap. The source
  frames deliberately stay in the client's `playtest-shots/clips/<id>/`; the
  RESULT block names that directory. That folder is the clip's only copy: one
  local disk, gitignored, no off-host copy, and a re-run is a different
  frame, so move it somewhere else before signing off on it (README "State,
  backups, and recovery").
- [x] README's stable log contract table lists `clip complete`.
- [ ] A person watches a real turntable clip of a real staged subject and
  confirms it shows what the case claims it stages. The machine half ran: a
  real `zombieBoe` was staged and rotated, the case passed, and a clip plus
  contact sheet exist. The contact sheet shows the subject small and off
  centre in several frames, and one late frame photographs the first-person
  arm, so the clip is not yet fit to sign off; a person still has to watch it.

### Live evidence (2026-11-05)

Under git-ignored `.scratch/`:

| File | sha256 |
|---|---|
| `.scratch/capture-turntable/turntable_boe.mp4` | `9543c3dda2f8a39b026f485fb08fea270000c59ad7e7014a83b0aaaec6e118a5` |
| `.scratch/capture-turntable/turntable_boe-contact-sheet.png` | `ec54323e4b8e714032c9957affc9db032121dfef3d1263173842ce729539d398` |
| `.scratch/capture-turntable/run.log` | `12ac7c0722768ce24291de91fd72a60cb3dff868a96e416ec3b099413f322b1a` |
| `.scratch/capture-turntable/client.log` | `e87f74788fdc9714b012d80cac81ce337be67ad1b773654edf8b9a490fd9f33e` |
| `.scratch/capture/walk_creature.mp4` | `1189a0219799219945382bb8d4513a8811467e52187ab57dfa66b7c656f149f5` |
| `.scratch/capture/walk_creature-contact-sheet.png` | `3d42fbb6162bcf9d8dc4dc1b115d5c0f62dfa308e5d482db15a5a9e3348c9a5a` |
| `.scratch/capture/run.log` | `7b25cb0ad6d439abecccc7123454b77b20933a34d9a1c41b0ce9433e2b2d1002` |
| `.scratch/capture/client.log` | `8bbcf5e6279a523a219eb1d73a28db0d8e731ca5c1c0c1e9d84ce19ac8be68fe` |
| `.scratch/provider/ClipDemoProvider.cs` | `4ab1c64365b442e8af513422189689082d23dbaa4903ea046784b5b4a3da1b90` |
| `.scratch/provider/ClipDemoProvider.dll` | `7b77103056db536c8245dc8353f7cd6fe937fed9ca95d2e3838edf1823e3460f` |

The walk run reported `clip complete walk_creature frames=22` with all 22
files present, and the case FAILed on `collisionReady=False`; the turntable
run PASSed with 13 of 20 files present. Both muxes exist, and neither is a
human verdict.

## Open questions

- Should `capture_frames.sh`'s spectacle-based multi-frame loop be retired
  once `StagedClip` covers its use case, or kept as a fallback for a subject
  that genuinely cannot be staged (a full-screen effect, a loading transition)?
- Does a clip ever need audio muxed in (reusing `capture_audio.sh`'s
  recording for the same hold window), or does
  [VIDEO_MODEL_FEEDBACK.md](VIDEO_MODEL_FEEDBACK.md) treat sight and sound as
  separate reviews, matching the repo's existing separate frame/audio capture
  scripts?
