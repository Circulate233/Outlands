#!/usr/bin/env python3
"""Break a startup JFR recording down into the phases that produced its wall clock.

Usage:
  tools/jfr-startup.py /tmp/startup.jfr
  tools/jfr-startup.py /tmp/startup.jfr --thread main --leaf 10
  tools/jfr-startup.py /tmp/startup.jfr --classes
  tools/jfr-startup.py /tmp/startup.jfr --period 5 --timeline 0

Record with tools/startup.jfc; the exact JVM arguments are in tools/README.md. The tool reads the
text output of `jfr print`, so the `jfr` binary from the same JDK must be on PATH or under
JAVA_HOME.

Two samplers feed it and they do not overlap: jdk.ExecutionSample fires while a thread is in Java
code (and still reports the thread's state when it is not runnable), jdk.NativeMethodSample fires
while it is inside a native method. With a fixed period, `samples * period` approximates the time
spent in whatever the sample says.

The report is cut at the first main-loop sample: everything before that is startup. Time after
the main loop began is summarised on one line and not broken down, because a recording that runs
until the game is closed would otherwise be dominated by gameplay.
"""

from __future__ import annotations

import argparse
import collections
import os
import re
import shutil
import subprocess
import sys

# --- phases -------------------------------------------------------------------------------------
#
# A sample is attributed to the innermost frame matching a tier-1 rule. Tier 2 and 3 apply only
# when no tier-1 frame is on the stack, so "preInit spent time inside a transformer" stays preInit
# with the transformer share reported in its own column, instead of fragmenting the phase.
#
# Tier 1: what the launcher was doing.
TIER1 = [
    ("model/texture", (
        "ModelLoader.setupModelRegistry", "ModelBakery.", "ModelLoaderRegistry.",
        "ModelLoader$", "ModelLoader.loadModel", "ModelLoader.loadBlocks", "ModelLoader.loadItems",
        "TextureMap.loadTextureAtlas", "Stitcher$", "Stitcher.", "TextureUtil.",
        "ModelManager.", "BlockModelShapes.", "VariantLoader.", "OBJModel.",
        "MultiModel.", "ItemModelMesher",
    )),
    ("preInit", ("Loader.preinitializeMods",)),
    ("init", ("Loader.initializeMods",)),
    ("postInit", ("Loader.postInitializeMods", "Loader.loadingComplete")),
    ("construct", (
        "Loader.loadMods", "LoadController.", "FMLModContainer.constructMod",
        "Loader.initializeLoader", "ModAPIManager.", "Loader.sortModList",
        "Loader.identifyDuplicates", "Loader.setupTestHarness",
    )),
    ("discovery", (
        "ModDiscoverer", "LoadIndex", "RecordFile", "JarScan", "ParallelJarParse",
        "ASMModParser", "ASMDataTable", "JarDiscoverer", "ModCandidate", "ArchiveIndex",
        "JarFingerprint", "ModClassLoader", "LibraryManager", "ModList",
    )),
]

# Tier 2: how time was being spent when no phase frame is visible.
TIER2 = [
    ("transform", (
        "CoreModManager", "DeobfuscationTransformer", "FMLDeobfuscatingRemapper",
        "ClassPatchManager", "SideTransformer", "TransformerDelegate", "ModAccessTransformer",
        "MixinProcessor", "MixinConfig", "org.spongepowered.asm",
    )),
    ("class loading", ("ActualClassLoader", "ClassLoader.loadClass", "defineClass")),
]

# Tier 3: the coarse context, and the marker that ends the startup window.
TIER3 = [
    ("client setup", (
        "FMLClientHandler", "SplashProgress", "Minecraft.startGame", "Minecraft.init",
        "TextureManager", "ResourcePackRepository", "LanguageManager", "RenderManager",
    )),
    ("main loop", ("Minecraft.run", "Minecraft.runGameLoop", "Minecraft.updateDisplay")),
    ("server", ("FMLServerHandler", "IntegratedServer", "DedicatedServer")),
    ("network", ("NetworkDispatcher", "NetHandlerPlay", "io.netty")),
]

# A transformer on the stack is counted as a share of the phase, not as its own phase.
TRANSFORM_MARKERS = (
    "DeobfuscationTransformer", "FMLDeobfuscatingRemapper", "ClassPatchManager",
    "SideTransformer", "TransformerDelegate", "ModAccessTransformer", "CoreModManager",
)

# Leaf frames that mean "the main loop is waiting for the display", not "the game is working".
PACING_MARKERS = (
    "Display.swapBuffers", "Display.sync", "SDL_GL_SwapWindow", "nglSwapBuffers",
    "GL11C.nglSwapBuffers", "yield0", "Net.poll", "SDL_PollEvent",
)

EVENT_HEADER = re.compile(r"^(jdk\.[A-Za-z0-9]+) \{$")


# --- reading a recording ------------------------------------------------------------------------

def jfr_binary() -> str:
    found = shutil.which("jfr")
    if found:
        return found
    home = os.environ.get("JAVA_HOME")
    if home:
        candidate = os.path.join(home, "bin", "jfr")
        if os.path.exists(candidate):
            return candidate
    sys.exit("jfr not found: put the JDK's bin directory on PATH or set JAVA_HOME")


def jfr_print(path: str, events: str, depth: int) -> list[dict]:
    cmd = [jfr_binary(), "print", "--events", events, "--stack-depth", str(depth), path]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"jfr print failed: {out.stderr.strip()}")
    return parse_events(out.stdout)


def parse_events(text: str) -> list[dict]:
    events: list[dict] = []
    current: dict | None = None
    in_stack = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if in_stack:
            if line == "]":
                in_stack = False
            elif not line.startswith("..."):
                current["frames"].append(line)
            continue
        header = EVENT_HEADER.match(line)
        if header:
            current = {"type": header.group(1), "fields": {}, "frames": []}
            events.append(current)
            continue
        if line == "}":
            current = None
            continue
        if current is None:
            continue
        if line.startswith("stackTrace = ["):
            in_stack = True
            continue
        key, sep, value = line.partition(" = ")
        if sep:
            current["fields"][key] = value
    return events


def seconds(field: str) -> float:
    """'20:13:42.818 (2026-12-05)' -> seconds since midnight."""
    text = field.split(" (")[0]
    hours, minutes, rest = text.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + float(rest)


def millis(field: str) -> float:
    """'0.00378 ms' | '1.2 s' -> milliseconds."""
    number, _, unit = field.partition(" ")
    value = float(number)
    return value * 1000 if unit.startswith("s") else value


def file_bytes(field: str) -> int:
    """'1.0 kB' | '565 bytes' | '2.5 MB' -> bytes."""
    number, _, unit = field.partition(" ")
    scale = {"bytes": 1, "kB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3}.get(unit.strip(), 1)
    return int(float(number) * scale)


def thread_name(fields: dict) -> str:
    for key in ("sampledThread", "eventThread", "thread"):
        if key in fields:
            match = re.match(r'"([^"]*)"', fields[key])
            if match:
                return match.group(1)
    return "?"


def frame_name(frame: str) -> str:
    return frame.split("(")[0].strip()


def estimate_period(events: list[dict], explicit: float | None) -> float:
    """The sampler is periodic per thread, so the median gap on the busiest thread is the period.
    Reading it back beats trusting the settings file, which the recording does not echo."""
    if explicit:
        return explicit
    by_thread = collections.defaultdict(list)
    for event in events:
        by_thread[event["thread"]].append(event["time"])
    if not by_thread:
        return 10.0
    times = sorted(max(by_thread.values(), key=len))
    gaps = sorted(b - a for a, b in zip(times, times[1:]) if 0 < b - a < 1.0)
    return gaps[len(gaps) // 2] * 1000 if len(gaps) >= 10 else 10.0


# --- attribution ---------------------------------------------------------------------------------

def phase_of(frames: list[str]) -> tuple[str, bool]:
    transformed = any(marker in frame for frame in frames for marker in TRANSFORM_MARKERS)
    for tier in (TIER1, TIER2, TIER3):
        for frame in frames:  # innermost first
            for name, markers in tier:
                if any(marker in frame for marker in markers):
                    return name, transformed
    return "other", transformed


def leaf_of(frames: list[str]) -> str:
    return frame_name(frames[0]) if frames else "?"


def is_pacing(frame: str) -> bool:
    return any(marker in frame for marker in PACING_MARKERS)


def load(path: str, depth: int) -> tuple[list[dict], list[dict], float]:
    java = jfr_print(path, "jdk.ExecutionSample", depth)
    native = jfr_print(path, "jdk.NativeMethodSample", depth)
    for event, kind in [(e, "java") for e in java] + [(e, "native") for e in native]:
        event["time"] = seconds(event["fields"]["startTime"])
        event["thread"] = thread_name(event["fields"])
        event["phase"], event["transformed"] = phase_of(event["frames"])
        event["state"] = event["fields"].get("state", '"STATE_RUNNABLE"').strip('"')
        event["kind"] = kind
        event["pacing"] = bool(event["frames"]) and is_pacing(event["frames"][0])
    return java, native, estimate_period(java + native, None)


# --- report --------------------------------------------------------------------------------------

BLOCKING_EVENTS = {
    "jdk.ThreadSleep": ("sleeping", "time"),
    "jdk.ThreadPark": ("parking", "duration"),
    "jdk.JavaMonitorWait": ("waiting", "duration"),
    "jdk.JavaMonitorEnter": ("blocked", "duration"),
}


def blocking_events(path: str, thread: str) -> list[dict]:
    """The thread's off-CPU time, from the events that record it. The sampler cannot see these: it
    only ever produces samples for threads that are running."""
    out = []
    for event_name, (label, field) in BLOCKING_EVENTS.items():
        for event in jfr_print(path, event_name, 0):
            if thread_name(event["fields"]) != thread:
                continue
            out.append({
                "time": seconds(event["fields"]["startTime"]),
                "seconds": millis(event["fields"].get(field, "0 ms")) / 1000,
                "label": label,
            })
    return out


def unsampled(missing: int, total: int, period: float) -> str:
    return (f"{'unsampled':26} {missing * period / 1000:6.2f} s "
            f"{100 * missing / max(1, total):5.1f}%")


def human(value: float) -> str:
    return f"{value:6.2f} s"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("recording")
    parser.add_argument("--thread", help="thread to break down (default: the one with most samples)")
    parser.add_argument("--leaf", type=int, default=6, help="leaf frames per phase (default 6)")
    parser.add_argument("--classes", action="store_true", help="also report where classes came from")
    parser.add_argument("--depth", type=int, default=48, help="stack depth to ask jfr for (default 48)")
    parser.add_argument("--timeline", type=int, default=1, help="timeline bucket in seconds, 0 off")
    parser.add_argument("--period", type=float, help="sampling period in ms (default: measured)")
    args = parser.parse_args()

    java, native, period = load(args.recording, args.depth)
    if args.period:
        period = args.period
    if not java and not native:
        sys.exit("no samples: was the recording started with tools/startup.jfc?")

    every = java + native
    start = min(e["time"] for e in every)
    end = max(e["time"] for e in every)
    per_thread = collections.Counter(e["thread"] for e in every)
    main_thread = args.thread or per_thread.most_common(1)[0][0]
    mine = [e for e in every if e["thread"] == main_thread]

    # Startup ends at the first main-loop sample on the main thread.
    loop_start = [e["time"] for e in mine if e["phase"] == "main loop"]
    cut = min(loop_start) if loop_start else end
    window = cut - start

    def within(events: list[dict]) -> list[dict]:
        return [e for e in events if e["time"] < cut]

    mine = within(mine)

    print(f"# {args.recording}")
    print(f"# {len(java)} java + {len(native)} native samples at {period:g} ms, "
          f"{len(per_thread)} threads, {end - start:.1f} s recorded")
    print(f"# startup window: 0.0 s -> {window:.1f} s "
          f"({'first main-loop sample' if loop_start else 'end of recording, no main loop seen'})")
    print(f"# main thread: {main_thread!r} ({len(mine)} samples)")
    print()

    # --- composition, the headline ------------------------------------------------------------
    # The sampler only produces samples for threads that are running, so time off CPU has to come
    # from the events that record it: ThreadSleep, ThreadPark, JavaMonitorEnter, JavaMonitorWait.
    cpu = [e for e in mine if not e["pacing"]]
    pacing = [e for e in mine if e["pacing"]]
    blocks = [b for b in blocking_events(args.recording, main_thread) if start <= b["time"] < cut]
    blocking: dict[str, float] = collections.defaultdict(float)
    for block in blocks:
        blocking[block["label"]] += block["seconds"]

    print(f"## composition of {window:.1f} s")
    parts = [("on CPU", len(cpu) * period / 1000), ("frame pacing", len(pacing) * period / 1000)]
    parts.extend(sorted(blocking.items(), key=lambda kv: -kv[1]))
    accounted = sum(value for _, value in parts)
    parts.append(("unsampled", max(0.0, window - accounted)))
    for label, value in parts:
        share = 100 * value / max(window, 0.001)
        print(f"   {label:26} {value:6.2f} s {share:5.1f}% {'#' * int(share / 2)}")
    print(f"   ({len(mine)} samples at {period:g} ms, {len(java)} java + {len(native)} native recorded)")
    print()

    # --- CPU by phase --------------------------------------------------------------------------
    by_phase = collections.Counter(e["phase"] for e in cpu)
    print(f"## on-CPU time by phase ({len(cpu) * period / 1000:.2f} s)")
    for name, count in by_phase.most_common():
        span = [e["time"] for e in mine if e["phase"] == name]
        transformed = sum(1 for e in cpu if e["phase"] == name and e["transformed"])
        print(f"   {name:16} {count * period / 1000:6.2f} s  "
              f"{100 * count / len(cpu):5.1f}%  "
              f"window {min(span) - start:5.1f}-{max(span) - start:5.1f}s  "
              f"transform {100 * transformed / max(1, count):3.0f}%")
    print()

    # --- leaves --------------------------------------------------------------------------------
    print("## top frames per phase (java + native, main thread, startup window)")
    for name, count in collections.Counter(e["phase"] for e in mine).most_common():
        elapsed = count * period / 1000
        if elapsed < 0.05:
            continue
        leaves = collections.Counter(leaf_of(e["frames"]) for e in mine if e["phase"] == name)
        print(f"   {name}  ({elapsed:.2f} s)")
        for leaf, hits in leaves.most_common(args.leaf):
            print(f"      {hits * period / 1000:6.2f} s  {leaf}")
    print()

    # --- parallelism ---------------------------------------------------------------------------
    threads = [t for t, _ in per_thread.most_common(7)]
    phases = [n for n, _ in collections.Counter(e["phase"] for e in within(every)).most_common()]
    width = max((len(n) for n in phases), default=8)
    print("## every thread, by phase (all samples in the startup window)")
    print("   " + " " * width + "".join(f"{t[:13]:>14}" for t in threads))
    for name in phases:
        row = f"   {name:{width}}"
        for thread in threads:
            hits = sum(1 for e in within(every) if e["thread"] == thread and e["phase"] == name)
            row += f"{hits * period / 1000:13.2f}s"
        print(row)
    busy_threads = sum(1 for t in threads if t != main_thread and
                       sum(1 for e in within(every) if e["thread"] == t) * period / 1000 > 0.2)
    print(f"   {busy_threads} other thread(s) with more than 0.2 s in the window")
    print()

    # --- gc and io -----------------------------------------------------------------------------
    gc = within([dict(e, time=seconds(e["fields"]["startTime"]))
                 for e in jfr_print(args.recording, "jdk.GCPhasePause", 0)])
    if gc:
        total = sum(millis(e["fields"].get("duration", "0 ms")) for e in gc)
        print(f"## GC: {len(gc)} pauses, {total:.0f} ms total, {total / len(gc):.1f} ms average")
    for event, label in (("jdk.FileRead", "read"), ("jdk.FileWrite", "write")):
        io = within([dict(e, time=seconds(e["fields"]["startTime"]))
                     for e in jfr_print(args.recording, event, 0)])
        if io:
            total = sum(millis(e["fields"].get("duration", "0 ms")) for e in io)
            amount = sum(file_bytes(e["fields"].get("bytesRead", e["fields"].get("bytesWritten", "0 bytes")))
                         for e in io)
            print(f"## file {label}: {len(io)} events, {total / 1000:.2f} s in the call, {amount / 1e6:.1f} MB")
    print()

    # --- timeline ------------------------------------------------------------------------------
    if args.timeline:
        step = args.timeline
        print(f"## timeline, {main_thread}, one row per {step}s")
        for row in range(int(window / step) + 1):
            lo, hi = row * step, (row + 1) * step
            chunk = [e for e in mine if lo <= e["time"] - start < hi]
            if not chunk:
                continue
            dominant = collections.Counter(e["phase"] for e in chunk).most_common(1)[0][0]
            cpu_s = sum(1 for e in chunk if e["state"] == "STATE_RUNNABLE" and not e["pacing"]) * period / 1000
            pace_s = sum(1 for e in chunk if e["pacing"]) * period / 1000
            idle_s = sum(b["seconds"] for b in blocks if lo <= b["time"] - start < hi)
            print(f"   t+{lo:4d}s  {dominant:16} cpu {cpu_s:5.2f}s  pacing {pace_s:5.2f}s  idle {idle_s:5.2f}s")
        print()

    # --- classes -------------------------------------------------------------------------------
    if args.classes:
        loads = within([dict(e, time=seconds(e["fields"]["startTime"]))
                        for e in jfr_print(args.recording, "jdk.ClassLoad", args.depth)])
        if loads:
            print(f"## class loading: {len(loads)} classes defined in the window")

            def caller(frames: list[str]) -> str:
                for frame in frames:
                    name = frame_name(frame)
                    if not name.startswith(("java.", "jdk.", "sun.", "javax.")):
                        return name
                return "(jdk only) " + frame_name(frames[0]) if frames else "?"

            loaders = collections.Counter(
                e["fields"].get("loadedClass", "?").split("classLoader = ")[-1].rstrip(")")
                for e in loads)
            print("   by loader: " + ", ".join(f"{k} {v}" for k, v in loaders.most_common(4)))
            print("   by first caller outside the JDK:")
            for leaf, hits in collections.Counter(caller(e["frames"]) for e in loads if e["frames"]).most_common(10):
                print(f"      {hits:6d}  {leaf}")
            per_second = collections.Counter(int(e["time"] - start) for e in loads)
            peak, hits = per_second.most_common(1)[0]
            print(f"   peak {hits} classes/s at t+{peak}s")
            print()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
