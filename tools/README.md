# tools

## `jfr-startup.py` + `startup.jfc`

Breaks a startup down into the phases that produced its wall clock: how much time went to mod
discovery, construct / preInit / init, model loading and texture stitching, how much of each
phase was spent inside class transformers, how much of the wall clock was the loading screen
waiting for the display, and which other threads were working at the same time.

The recording is cut at the first main-loop sample, so a recording that runs until the game is
closed does not get dominated by gameplay.

```bash
# record (the settings file must be an absolute path for launchers)
-XX:StartFlightRecording=filename=/tmp/startup.jfr,settings=/home/gba/workspace/Outlands/tools/startup.jfc,dumponexit=true,maxsize=512m
-XX:+UnlockDiagnosticVMOptions -XX:+DebugNonSafepoints

# report
tools/jfr-startup.py /tmp/startup.jfr
tools/jfr-startup.py /tmp/startup.jfr --classes      # where the defined classes came from
tools/jfr-startup.py /tmp/startup.jfr --leaf 12      # more frames per phase
tools/jfr-startup.py /tmp/startup.jfr --timeline 0   # no per-second timeline
```

What the output means:

* **composition** — the window is split into `on CPU`, `frame pacing` (a leaf of
  `Display.swapBuffers` / `Display.sync` / `SDL_GL_SwapWindow` / `yield0` / `Net.poll`, i.e. the
  loading screen waiting for vsync), and the off-CPU states `sleeping` / `parking` / `waiting` /
  `blocked`, plus whatever is left as `unsampled` (mostly the gap between JVM start and the
  sampler starting). These add up to the window.

  The sampler only ever samples threads that are running, so off-CPU time is taken from
  `jdk.ThreadSleep`, `jdk.ThreadPark`, `jdk.JavaMonitorWait` and `jdk.JavaMonitorEnter`; without
  those the same time would silently appear as `unsampled`.
* **on-CPU time by phase** — CPU only, so it does not double count a phase that spent its time
  waiting. `transform` is the share of that phase's CPU that was inside a class transformer.
* **every thread, by phase** — anything besides the main thread above 0.2 s is parallel work:
  parallel jar parsing, the splash thread, the integrated server, resource reload workers.
* **GC / file read / file write** are taken from their own events, not inferred from samples.

Sampling: 5 ms for both the Java and the native method sampler. The two are complementary — a
thread in Java produces `jdk.ExecutionSample`, a thread inside a native method produces
`jdk.NativeMethodSample`, so `samples * period` per thread adds up to its lifetime. The period is
measured back out of the recording rather than assumed.

`startup.jfc` also records `jdk.ClassLoad` with stacks, which is what makes `--classes` useful
and can produce a file of tens of MB. To drop it, append `,jdk.ClassLoad#enabled=false` to the
`StartFlightRecording` options.

The class and method names come out as the runtime spells them: `func_110993_a` rather than
`uploadTextureImageSubImpl` unless the recording was made in a development run. `tools/mc-srg-lookup`
(the skill of the same name) or the `srg2mcp.tsrg` under `projects/outlands/build/mappings/`
translate them.

## `jfr-alloc.py`

Sums a JFR recording's allocation samples into three tables: what was allocated, where, and — for one class — who
asked for it. The numbers are sampled and weighted by JFR, so they compare runs of the same settings; they are not a
heap measurement.

```bash
# the three tables
tools/jfr-alloc.py /tmp/outlands.jfr

# one class, broken down by its callers (the shape used to find EnderIO and IC2 in ItemStack allocations)
tools/jfr-alloc.py /tmp/outlands.jfr --class net.minecraft.item.ItemStack

# GC instead: pause percentiles and heap configuration
tools/jfr-alloc.py /tmp/outlands.jfr --gc
```

Make the recording with:

```
-XX:StartFlightRecording=filename=/tmp/outlands.jfr,settings=profile,dumponexit=true
```

`profile` is what samples allocations; `dumponexit=true` is what makes the file appear when the game is closed
normally. The `jfr` tool from the same JDK must be on `PATH` or under `JAVA_HOME/bin`.

## `scan-state-api.py`

Scans mod jars for references to the block-state / meta / id APIs and reports how many call sites
and how many mods use each. It sizes the blast radius of changing how states are identified.

```bash
tools/scan-state-api.py                       # every Prism instance found
tools/scan-state-api.py ~/.local/share/PrismLauncher/instances/SoS-TD
```
