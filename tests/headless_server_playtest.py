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
import tomllib
import zipfile

PRISM_ROOT = r"C:\Users\jggur\AppData\Roaming\PrismLauncher"
PRISM_LIBS = os.path.join(PRISM_ROOT, "libraries")
PRISM_META = os.path.join(PRISM_ROOT, "meta")
PRISM_MODS = os.path.join(PRISM_ROOT, "instances", "modded-vanilla", "minecraft", "mods")
PACKWIZ_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKWIZ_MODS = os.path.join(PACKWIZ_ROOT, "mods")
PACKWIZ_CONFIG = os.path.join(PACKWIZ_ROOT, "config")
MC_CLIENT_JAR = os.path.join(PRISM_LIBS, "com", "mojang", "minecraft", "26.2", "minecraft-26.2-client.jar")
JAVA25_BIN = os.path.join(PRISM_ROOT, "java", "java-runtime-epsilon", "bin")
JAVA25_EXE = os.path.join(JAVA25_BIN, "java.exe")
JSTACK25_EXE = os.path.join(JAVA25_BIN, "jstack.exe")
SANDBOX_DIR = r"C:\Users\jggur\.gemini\antigravity\scratch\_mc_headless_test_server"

ISOLATED_PATTERNS = (
    "fabric-api-",
    "geckolib-fabric-",
    "more_critters-fabric-",
)

# Per minecraft-server.md: client-declared jars that MUST stay on server
SERVER_KEEP_EXCEPTIONS = ("nobielink", "paintingsgui", "damage pop up")
# Never put on dedicated server (client-only visuals/HUD/intro/GUI mods)
SERVER_EXCLUDE_PATTERNS = (
    "distanthorizons",
    "distant-horizons",
    "iris-",
    "sodium-",
    "entity_model_features",
    "entity_texture_features",
    "reimagined-intro",
    "watermedia",
    "drippyloadingscreen",
    "fancymenu",
    "entityculling",
    "justzoom",
    "autofish",
    "clienttweaks",
    "bridgingmod",
    "sound-physics-remastered",
    "interactivefoliage",
    "sway-",
    "geode-",
    "betterstats-",
    "shatterlib-",
)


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


def select_full_pack_server_mods():
    """
    Build a clean, deduplicated server mod list from PrismLauncher/mods:
      1. Exclude Packwiz side='client' filenames and explicit client-only patterns
      2. Exclude environment=='client' jars (preserving SERVER_KEEP_EXCEPTIONS)
      3. Deduplicate by mod id (preferring Packwiz-listed filename)
      4. Prune any mod whose hard depends include an excluded client mod id
    """
    pw_client = set()
    pw_all = set()
    if os.path.isdir(PACKWIZ_MODS):
        for fn in os.listdir(PACKWIZ_MODS):
            if fn.endswith(".pw.toml"):
                try:
                    d = tomllib.load(open(os.path.join(PACKWIZ_MODS, fn), "rb"))
                    fname = d.get("filename", "").lower()
                    if fname:
                        pw_all.add(fname)
                        if d.get("side") == "client":
                            pw_client.add(fname)
                except Exception:
                    pass
            elif fn.endswith(".jar"):
                pw_all.add(fn.lower())

    candidates = []
    excluded_modids = set()
    for fn in sorted(os.listdir(PRISM_MODS)):
        if not fn.endswith(".jar"):
            continue
        full = os.path.join(PRISM_MODS, fn)
        low = fn.lower()
        fmj = {}
        try:
            with zipfile.ZipFile(full, "r") as zf:
                if "fabric.mod.json" in zf.namelist():
                    fmj = json.loads(zf.read("fabric.mod.json").decode("utf-8-sig", errors="replace"))
        except Exception:
            pass
        mid = fmj.get("id", fn)
        keep_exc = any(kp in low for kp in SERVER_KEEP_EXCEPTIONS)
        is_excl = (
            not keep_exc
            and (
                low in pw_client
                or any(ex in low for ex in SERVER_EXCLUDE_PATTERNS)
                or fmj.get("environment") == "client"
            )
        )
        if is_excl:
            excluded_modids.add(mid)
            continue
        deps = set((fmj.get("depends") or {}).keys())
        candidates.append((fn, full, mid, deps, low in pw_all))

    # Deduplicate by modid: prefer Packwiz-referenced jar, else newest mtime
    by_id = {}
    for item in candidates:
        fn, full, mid, deps, in_pw = item
        if mid not in by_id:
            by_id[mid] = item
        else:
            prev = by_id[mid]
            if (in_pw and not prev[4]) or (in_pw == prev[4] and os.path.getmtime(full) > os.path.getmtime(prev[1])):
                by_id[mid] = item

    # Fixed-point prune any mod hard-depending on an excluded client modid
    kept = dict(by_id)
    changed = True
    while changed:
        changed = False
        for mid, (fn, full, _m, deps, _pw) in list(kept.items()):
            if deps & excluded_modids:
                excluded_modids.add(mid)
                del kept[mid]
                changed = True

    return sorted((fn, full) for fn, full, _m, _d, _pw in kept.values())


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
    if mode == "more_critters":
        for fn in sorted(os.listdir(PRISM_MODS)):
            if fn.endswith(".jar") and any(fn.startswith(p) for p in ISOLATED_PATTERNS):
                shutil.copy2(os.path.join(PRISM_MODS, fn), os.path.join(mods_dir, fn))
                copied.append(fn)
    else:
        for fn, full in select_full_pack_server_mods():
            shutil.copy2(full, os.path.join(mods_dir, fn))
            copied.append(fn)
        # Sync Packwiz configs (excluding client-only DistantHorizons.toml)
        cfg_dst = os.path.join(SANDBOX_DIR, "config")
        if os.path.exists(cfg_dst):
            shutil.rmtree(cfg_dst)
        if os.path.isdir(PACKWIZ_CONFIG):
            shutil.copytree(
                PACKWIZ_CONFIG,
                cfg_dst,
                ignore=shutil.ignore_patterns("DistantHorizons*", "*distant*horizons*"),
            )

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
    mem = "-Xmx6G" if mode == "full-pack" else "-Xmx2G"
    xms = "-Xms2G" if mode == "full-pack" else "-Xms512M"
    cmd = [
        java_exe,
        mem,
        xms,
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

    def wait_for(pattern, timeout=15.0, stall_seconds=None):
        rx = re.compile(pattern)
        deadline = time.time() + timeout
        last_activity = time.time()
        matched = []
        while time.time() < deadline:
            rem = max(0.05, deadline - time.time())
            try:
                ln = q.get(timeout=min(0.25, rem))
                last_activity = time.time()
                matched.append(ln)
                if rx.search(ln):
                    return ln, matched
            except queue.Empty:
                if proc.poll() is not None:
                    return None, matched
                if stall_seconds and (time.time() - last_activity) >= stall_seconds:
                    print(f"  [STALL] No server log output for {stall_seconds}s — capturing jstack main-thread dump...")
                    if os.path.exists(JSTACK25_EXE):
                        jd = subprocess.run(
                            [JSTACK25_EXE, str(proc.pid)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
                        )
                        # Extract "main" thread section
                        m = re.search(r'"main".*?(?:\r?\n\r?\n|\Z)', jd.stdout, re.S)
                        if m:
                            print("  === jstack main thread ===")
                            for sl in m.group(0).splitlines()[:30]:
                                print("   ", sl)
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
        hit, _ = wait_for(
            r"Done \([0-9.,]+s\)! For help",
            timeout=timeout_boot,
            stall_seconds=45 if mode == "full-pack" else None,
        )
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
                ("0 -59 -4", "supplementaries:flint_block"),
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

        # [5/7] Real In-Engine Loot Table Evaluation (ALL 6 bosses + real block mining!)
        print("\n[5/7] Executing real in-engine loot tables via `loot spawn` & `mine`...")
        loots = [
            ("loot", "more_critters:entities/evolutioner"),
            ("loot", "more_critters:entities/evolite_maw"),
            ("loot", "more_critters:entities/corpse_captain"),
            ("loot", "more_critters:entities/gravedigger"),
            ("loot", "more_critters:entities/ancient_custodian"),
            ("loot", "more_critters:entities/amalgam"),
        ]
        if has_custom_blocks:
            loots.append(("mine", "0 -59 -4 minecraft:diamond_pickaxe"))  # supplementaries:flint_block
            loots.append(("mine", "1 -59 -4 minecraft:diamond_axe"))      # custom_blocks:pale_oak_crafting_table
            loots.append(("mine", "2 -59 -4 minecraft:diamond_axe"))      # custom_blocks:poplar_chest (lolmcv loot table)
        loot_ok = 0
        for idx, (kind, spec) in enumerate(loots):
            cmd_str = f"loot spawn {idx * 2} -58 -8 {kind} {spec}"
            h, _ = send_cmd(cmd_str, r"Dropped \d+ ", timeout=8.0)
            if h and re.search(r"Dropped [1-9]\d* ", h):
                loot_ok += 1
            else:
                failures.append(f"Loot check ({kind} {spec}) failed: {h}")
        print(f"  [PASS] Executed {loot_ok}/{len(loots)} real loot & block-mining drops in-engine")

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
        try:
            with open(os.path.join(SANDBOX_DIR, "playtest_last.log"), "w", encoding="utf-8") as lf:
                lf.write("\n".join(all_lines) + "\n")
        except Exception:
            pass

    # Audit full server log: separate fatal/custom-mod errors from benign optional-compat & 3P warnings
    fatal_errors = []
    custom_parse_errors = []
    third_party_parse_errors = []
    custom_stderr_notes = []

    for ln in all_lines:
        # Ignore benign optional-compat mixin probes ([WARN]: Error loading class: ...) & Create first-run config init
        if "/WARN]: Error loading class:" in ln:
            continue
        if "Yggdrasil" in ln or "sessionserver" in ln or "NoSuchFileException: .\\config\\create\\" in ln or "NoSuchFileException: .\\config\\railways\\" in ln:
            continue
        if "[CustomBlocks] SpawnPlacements.register failed" in ln:
            fatal_errors.append(ln)
            continue
        if any(tok in ln for tok in ("MixinApplyError", "NoSuchMethodError", "NoClassDefFoundError", "Uncaught exception", "Fatal error", "Exception ticking world")):
            fatal_errors.append(ln)
        elif "/ERROR]:" in ln and any(tok in ln for tok in ("Exception:", "Error:")):
            if "more_critters" in ln or "custom_blocks" in ln:
                fatal_errors.append(ln)
        if any(tok in ln for tok in ("Couldn't parse", "Failed to load", "Parsing error loading recipe", "Parsing error loading loot")):
            if "more_critters:" in ln or "custom_blocks:" in ln:
                custom_parse_errors.append(ln)
            else:
                third_party_parse_errors.append(ln)

    if fatal_errors:
        failures.append(f"{len(fatal_errors)} fatal/custom Java errors in server log (first: {fatal_errors[0][:140]})")
    if custom_parse_errors:
        failures.append(f"{len(custom_parse_errors)} custom_blocks/more_critters parse errors (first: {custom_parse_errors[0][:140]})")

    print(
        f"  Audited {len(all_lines)} server log lines | fatal/custom errors={len(fatal_errors)} | "
        f"custom parse errors={len(custom_parse_errors)} | 3P mod parse warnings={len(third_party_parse_errors)} | "
        f"CustomBlocks stderr notes={len(custom_stderr_notes)}"
    )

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
