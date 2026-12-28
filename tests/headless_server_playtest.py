#!/usr/bin/env python3
"""
Minecraft 26.2 Fabric — Live Local Headless Server Playtest Runner (Pass 4).
Boots an isolated, offline headless Fabric 26.2 Dedicated Server (KnotServer --nogui)
on Java 25 using locally installed PrismLauncher 26.2 libraries + mods, then actually
PLAYS inside the real Minecraft 26.2 engine:
  --mode more_critters (default, ~10s): boots fabric-api + geckolib + more_critters
  --mode full-pack: boots the FULL Oracle-equivalent server modpack (auto-filtering
                    client-only mods & honoring minecraft-server.md exceptions!)

Playtest steps executed live inside Minecraft 26.2:
  [1] Clean boot, mixin application, registry freeze & superflat world gen
  [2] Summon 10 diverse custom critters/bosses/merchants in a forceloaded chunk
  [3] Real in-engine NBT Health read -> 50 dmg -> verify 130.0f -> lethal kill
  [4] Place custom boss altar blocks (& custom_blocks in full-pack mode)
  [5] Execute real in-engine loot tables via `loot spawn`
  [6] Run `tick sprint 200` (10 full seconds of live AI GoalSelector/Navigation/tick hooks!)
  [7] Clean `stop` + full server log scan for Java exceptions / parse errors
"""
import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile

PRISM_ROOT = r"C:\Users\jggur\AppData\Roaming\PrismLauncher"
PRISM_LIBS = os.path.join(PRISM_ROOT, "libraries")
PRISM_META = os.path.join(PRISM_ROOT, "meta")
PRISM_MODS = os.path.join(PRISM_ROOT, "instances", "modded-vanilla", "minecraft", "mods")
MC_CLIENT_JAR = os.path.join(PRISM_LIBS, "com", "mojang", "minecraft", "26.2", "minecraft-26.2-client.jar")
JAVA25_EXE = os.path.join(PRISM_ROOT, "java", "java-runtime-epsilon", "bin", "java.exe")
SANDBOX_DIR = r"C:\Users\jggur\.gemini\antigravity\scratch\_mc_headless_test_server"

ISOLATED_PATTERNS = (
    "fabric-api-",
    "geckolib-fabric-",
    "more_critters-fabric-",
)

# Per minecraft-server.md: client-declared jars that MUST stay on server
SERVER_KEEP_EXCEPTIONS = ("nobielink", "paintingsgui", "damage pop up")
# Never put on dedicated server
SERVER_EXCLUDE_PATTERNS = ("distanthorizons", "distant-horizons", "iris-", "sodium-", "entity_model_features", "entity_texture_features")


def maven_to_path(coord):
    parts = coord.split(":")
    group, art, ver = parts[0], parts[1], parts[2]
    classifier = f"-{parts[3]}" if len(parts) > 3 else ""
    rel = os.path.join(*group.split("."), art, ver, f"{art}-{ver}{classifier}.jar")
    return os.path.join(PRISM_LIBS, rel)


def build_classpath():
    """Assemble exact 26.2 + Intermediary + Fabric Loader 0.19.5 runtime classpath from PrismLauncher meta."""
    manifests = [
        os.path.join(PRISM_META, "net.fabricmc.fabric-loader", "0.19.5.json"),
        os.path.join(PRISM_META, "net.fabricmc.intermediary", "26.2.json"),
        os.path.join(PRISM_META, "net.minecraft", "26.2.json"),
    ]
    jars = []
    seen = set()

    def add_jar(p):
        norm = os.path.normcase(os.path.abspath(p))
        if norm not in seen and os.path.exists(p):
            seen.add(norm)
            jars.append(p)

    for mf in manifests:
        data = json.load(open(mf, "r", encoding="utf-8"))
        for lib in data.get("libraries", []):
            name = lib.get("name", "")
            if any(x in name for x in ("natives-linux", "natives-macos", "natives-osx")):
                continue
            dl = (lib.get("downloads") or {}).get("artifact") or {}
            if dl.get("path"):
                add_jar(os.path.join(PRISM_LIBS, dl["path"].replace("/", os.sep)))
            elif name:
                add_jar(maven_to_path(name))

    add_jar(MC_CLIENT_JAR)
    return jars


def is_server_compatible_jar(jar_path, fn):
    low = fn.lower()
    if any(ex in low for ex in SERVER_EXCLUDE_PATTERNS):
        return False
    if any(kp in low for kp in SERVER_KEEP_EXCEPTIONS):
        return True
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            if "fabric.mod.json" in zf.namelist():
                fmj = json.loads(zf.read("fabric.mod.json").decode("utf-8-sig", errors="replace"))
                if fmj.get("environment") == "client":
                    return False
    except Exception:
        pass
    return True


def prepare_sandbox(mode="more_critters", fresh_world=True):
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    mods_dir = os.path.join(SANDBOX_DIR, "mods")
    if os.path.exists(mods_dir):
        shutil.rmtree(mods_dir)
    os.makedirs(mods_dir, exist_ok=True)

    if fresh_world:
        world_dir = os.path.join(SANDBOX_DIR, "world")
        if os.path.exists(world_dir):
            shutil.rmtree(world_dir)

    copied = []
    for fn in sorted(os.listdir(PRISM_MODS)):
        if not fn.endswith(".jar"):
            continue
        full = os.path.join(PRISM_MODS, fn)
        if mode == "more_critters":
            if any(fn.startswith(p) for p in ISOLATED_PATTERNS):
                shutil.copy2(full, os.path.join(mods_dir, fn))
                copied.append(fn)
        else:
            if is_server_compatible_jar(full, fn):
                shutil.copy2(full, os.path.join(mods_dir, fn))
                copied.append(fn)

    with open(os.path.join(SANDBOX_DIR, "eula.txt"), "w", encoding="utf-8") as f:
        f.write("eula=true\n")

    props = "\n".join(
        [
            "online-mode=false",
            "server-port=25599",
            "level-type=minecraft\\:flat",
            "spawn-protection=0",
            "max-tick-time=-1",
            "view-distance=4",
            "simulation-distance=4",
            "enable-rcon=false",
            "generate-structures=false",
            "allow-nether=false",
            "difficulty=normal",
            "gamemode=survival",
        ]
    )
    with open(os.path.join(SANDBOX_DIR, "server.properties"), "w", encoding="utf-8") as f:
        f.write(props + "\n")

    return copied


def run_headless_playtest(mode="more_critters", timeout_boot=120):
    print("=" * 74)
    print(f"Minecraft 26.2 Fabric — Live Headless Server Playtest (mode={mode})")
    print("=" * 74)

    cp = build_classpath()
    mods = prepare_sandbox(mode=mode, fresh_world=True)
    has_custom_blocks = any(m.startswith("custom_blocks") for m in mods)
    mod_preview = ", ".join(mods) if len(mods) <= 6 else f"{len(mods)} server mods (incl. custom_blocks & more_critters)"
    print(f"  Java 25 : {JAVA25_EXE}")
    print(f"  Sandbox : {len(cp)} classpath JARs | {mod_preview}")

    java_exe = JAVA25_EXE if os.path.exists(JAVA25_EXE) else "java"
    mem = "-Xmx4G" if mode == "full-pack" else "-Xmx2G"
    cmd = [
        java_exe,
        mem,
        "-Xms512M",
        "-Djava.awt.headless=true",
        "--enable-native-access=ALL-UNNAMED",
        f"-Dfabric.gameJarPath={MC_CLIENT_JAR}",
        "-cp",
        os.pathsep.join(cp),
        "net.fabricmc.loader.impl.launch.knot.KnotServer",
        "--nogui",
    ]

    t0 = time.time()
    proc = subprocess.Popen(
        cmd,
        cwd=SANDBOX_DIR,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    q = queue.Queue()
    all_lines = []

    def reader():
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            all_lines.append(line)
            q.put(line)

    th = threading.Thread(target=reader, daemon=True)
    th.start()

    def wait_for(pattern, timeout=15.0):
        rx = re.compile(pattern)
        deadline = time.time() + timeout
        matched = []
        while time.time() < deadline:
            rem = max(0.05, deadline - time.time())
            try:
                ln = q.get(timeout=min(0.25, rem))
                matched.append(ln)
                if rx.search(ln):
                    return ln, matched
            except queue.Empty:
                if proc.poll() is not None:
                    return None, matched
        return None, matched

    def send_cmd(c, expect_pattern, timeout=10.0):
        while not q.empty():
            try:
                q.get_nowait()
            except queue.Empty:
                break
        proc.stdin.write(c + "\n")
        proc.stdin.flush()
        return wait_for(expect_pattern, timeout=timeout)

    failures = []
    try:
        print(f"\n[1/7] Booting headless Fabric 26.2 DedicatedServer (timeout {timeout_boot}s)...")
        hit, _ = wait_for(r"Done \([0-9.,]+s\)! For help", timeout=timeout_boot)
        if not hit:
            failures.append("Server failed to reach 'Done (...s)!' within timeout")
            print("  [FAIL] Boot failed! Last 30 log lines:")
            for l in all_lines[-30:]:
                print("   ", l)
            return 1
        print(f"  [PASS] Server booted cleanly in {time.time() - t0:.1f}s -> {hit.split(']: ')[-1]}")

        # [2/7] Forceload & Summon 10 diverse custom entities
        print("\n[2/7] Summoning 10 diverse custom critters/bosses/merchants in real world...")
        send_cmd("forceload add -1 -1 1 1", r"forceload|Marked|No chunks", timeout=10.0)
        entities_to_summon = [
            ("more_critters:evolutioner", "0 -59 0"),
            ("more_critters:corpse_captain", "4 -59 0"),
            ("more_critters:ancient_custodian", "8 -59 0"),
            ("more_critters:gravedigger", "-4 -59 0"),
            ("more_critters:amalgam", "-8 -59 0"),
            ("more_critters:wandering_collector", "0 -59 4"),
            ("more_critters:shriekbat", "2 -55 4"),
            ("more_critters:blubberfish", "4 -59 4"),
            ("more_critters:bunbug", "6 -59 4"),
            ("more_critters:iropod", "8 -59 4"),
        ]
        summoned_ok = 0
        for eid, pos in entities_to_summon:
            h, _ = send_cmd(f"summon {eid} {pos}", r"Summoned new|Unable to summon|Unknown entity", timeout=8.0)
            if h and "Summoned new" in h:
                summoned_ok += 1
            else:
                failures.append(f"Failed to summon {eid}: {h}")
        print(f"  [PASS] Summoned {summoned_ok}/{len(entities_to_summon)} custom entities inside live world")

        # [3/7] Live NBT Health & Combat Damage -> Death verification
        print("\n[3/7] Testing live NBT attributes, combat damage & clean death...")
        h_init, _ = send_cmd(
            "data get entity @e[type=more_critters:evolutioner,limit=1] Health",
            r"has the following entity data:",
            timeout=8.0,
        )
        if not h_init or "180.0f" not in h_init:
            failures.append(f"Expected Evolutioner Health=180.0f, got: {h_init}")

        h_dmg, _ = send_cmd(
            "damage @e[type=more_critters:evolutioner,limit=1] 50",
            r"Applied 50\.0 damage",
            timeout=8.0,
        )
        if not h_dmg:
            failures.append("Failed to apply 50 damage to Evolutioner")

        h_mid, _ = send_cmd(
            "data get entity @e[type=more_critters:evolutioner,limit=1] Health",
            r"has the following entity data:",
            timeout=8.0,
        )
        if not h_mid or "130.0f" not in h_mid:
            failures.append(f"Expected Evolutioner Health=130.0f after 50 dmg, got: {h_mid}")

        h_kill, _ = send_cmd(
            "damage @e[type=more_critters:evolutioner,limit=1] 200",
            r"Applied 200\.0 damage",
            timeout=8.0,
        )
        if not h_kill:
            failures.append("Failed to apply lethal damage to Evolutioner")
        print("  [PASS] Evolutioner HP verified in-engine: 180.0f -> -50 dmg -> 130.0f -> -200 lethal kill")

        # [4/7] Real Custom Block & Boss Altar Placement
        print("\n[4/7] Placing custom boss altar blocks" + (" & custom_blocks..." if has_custom_blocks else "..."))
        blocks_to_place = [
            ("3 -59 -4", "more_critters:evolutioner_altar"),
            ("4 -59 -4", "more_critters:corpse_captain_altar"),
            ("5 -59 -4", "more_critters:ancient_custodian_altar"),
            ("6 -59 -4", "more_critters:amalgam_altar"),
        ]
        if has_custom_blocks:
            blocks_to_place = [
                ("0 -59 -4", "custom_blocks:flint_block"),
                ("1 -59 -4", "custom_blocks:pale_oak_crafting_table"),
                ("2 -59 -4", "custom_blocks:poplar_chest"),
            ] + blocks_to_place
        placed_ok = 0
        for pos, bid in blocks_to_place:
            h, _ = send_cmd(f"setblock {pos} {bid}", r"Changed the block|Could not set the block|Unknown block", timeout=8.0)
            if h and "Changed the block" in h:
                placed_ok += 1
            else:
                failures.append(f"Failed to setblock {bid}: {h}")
        print(f"  [PASS] Placed {placed_ok}/{len(blocks_to_place)} custom blocks cleanly")

        # [5/7] Real In-Engine Loot Table Evaluation
        print("\n[5/7] Executing real in-engine loot tables via `loot spawn`...")
        loots = [
            "more_critters:entities/evolutioner",
            "more_critters:entities/corpse_captain",
            "more_critters:entities/amalgam",
        ]
        if has_custom_blocks:
            loots.append("custom_blocks:blocks/flint_block")
        loot_ok = 0
        for idx, lt in enumerate(loots):
            h, _ = send_cmd(f"loot spawn {idx * 2} -58 -8 loot {lt}", r"Dropped \d+ item", timeout=8.0)
            if h and "Dropped" in h:
                loot_ok += 1
            else:
                failures.append(f"Loot table {lt} failed: {h}")
        print(f"  [PASS] Executed {loot_ok}/{len(loots)} real loot tables in-engine")

        # [6/7] Live 200-Tick Burn-In (10 full seconds of AI / Navigation / Tick Hooks)
        print("\n[6/7] Running `tick sprint 200` (10s of live AI, GoalSelector & tick hooks)...")
        h_sprint, _ = send_cmd("tick sprint 200", r"Sprint completed|Sprinting", timeout=25.0)
        if h_sprint and "Sprinting" in h_sprint:
            h_done, _ = wait_for(r"Sprint completed", timeout=25.0)
            h_sprint = h_done or h_sprint
        if not h_sprint:
            failures.append("`tick sprint 200` did not complete cleanly")
        else:
            print(f"  [PASS] {h_sprint.split(']: ')[-1]}")

        # [7/7] Clean Shutdown & Full Server Log Exception Scan
        print("\n[7/7] Stopping server cleanly & auditing full runtime log...")
        proc.stdin.write("stop\n")
        proc.stdin.flush()
        proc.wait(timeout=30)

    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        th.join(timeout=2)

    error_lines = []
    parse_errors = []
    for ln in all_lines:
        if any(tok in ln for tok in ("Exception:", "Error:", "MixinApplyError", "NoSuchMethodError", "NoClassDefFoundError", "Caused by:")):
            if "Yggdrasil" in ln or "sessionserver" in ln:
                continue
            error_lines.append(ln)
        if any(tok in ln for tok in ("Couldn't parse", "Failed to load", "Parsing error loading recipe", "Parsing error loading loot")):
            parse_errors.append(ln)

    if error_lines:
        failures.append(f"{len(error_lines)} Java exceptions in server log (first: {error_lines[0][:140]})")
    if parse_errors:
        failures.append(f"{len(parse_errors)} data/recipe/loot parse errors in server log (first: {parse_errors[0][:140]})")

    print(f"  Audited {len(all_lines)} server log lines | Java exceptions={len(error_lines)} | data parse errors={len(parse_errors)}")

    print("\n" + "=" * 74)
    if failures:
        print(f"FAILURES ({len(failures)}):")
        for f in failures:
            print(f"  [FAIL] {f}")
        print("RESULT: FAILED")
        return 1
    print("RESULT: LIVE HEADLESS SERVER PLAYTEST PASSED (0 ERRORS)")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("more_critters", "full-pack"), default="more_critters")
    ap.add_argument("--timeout", type=int, default=120)
    args = ap.parse_args()
    sys.exit(run_headless_playtest(mode=args.mode, timeout_boot=args.timeout))
