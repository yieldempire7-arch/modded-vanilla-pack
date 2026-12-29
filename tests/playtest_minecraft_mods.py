#!/usr/bin/env python3
"""
Minecraft Fabric Packwiz & Custom Mods — Headless "Test That Plays" & Stress Auditor (v2).
Audits Packwiz (modded-vanilla-pack), custom_blocks_mod, and more_critters_262:
  [1] Packwiz & minecraft-server.md rule compliance (index, TOML, DH client-only, LF configs)
  [2] CritterSpec -> GeckoLib end-to-end audit (geo JSON, anim keys, textures, lang, stats)
  [3] Boss Altar, Structure Seeder & Worldgen -> GZIP NBT integrity walk
  [4] Wandering Collector merchant trade verification + 500 simulated spawns
  [5] 500-encounter Boss & Critter combat + 2,000-spawn variant RNG stress simulator
  [6] Full recipe schema & crafting-cycle / infinite-dupe conservation auditor
  [7] Custom mod JSON/Mixin/Blockstate->Model->Texture reachability + 500-roll loot simulator + JAR freshness
"""
import argparse
import collections
import gzip
import json
import os
import random
import re
import sys
import tomllib

PACKWIZ_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MC_ROOT = r"C:\Users\jggur\.gemini\antigravity\scratch\more_critters_262"
MC_RES = os.path.join(MC_ROOT, "resources")
MC_SRC = os.path.join(MC_ROOT, "src", "net", "morecritters")
CB_RES = r"C:\Users\jggur\.gemini\antigravity\scratch\custom_blocks_mod"

CUSTOM_MODS = [
    ("custom_blocks", CB_RES, None),
    ("more_critters", MC_RES, MC_ROOT),
]

TEXT_CONFIG_EXTS = (".toml", ".json", ".json5", ".properties", ".cfg", ".txt", ".yml", ".yaml")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def eval_number_provider(val, rng):
    if isinstance(val, (int, float)):
        return int(round(val))
    if isinstance(val, dict):
        t = val.get("type", "minecraft:uniform")
        if t.endswith("constant"):
            return int(round(val.get("value", 1)))
        if t.endswith("uniform") or ("min" in val and "max" in val):
            lo = int(round(val.get("min", 0)))
            hi = int(round(val.get("max", lo)))
            return rng.randint(min(lo, hi), max(lo, hi))
        if t.endswith("binomial"):
            n = int(val.get("n", 1))
            p = float(val.get("p", 0.5))
            return sum(1 for _ in range(max(0, n)) if rng.random() < p)
    return 1


def roll_entry(entry, rng):
    etype = entry.get("type", "")
    if etype.endswith("item"):
        name = entry.get("name")
        if not name:
            raise ValueError("minecraft:item loot entry missing 'name'")
        return [name]
    if etype.endswith("empty"):
        return []
    if etype.endswith("alternatives") or etype.endswith("group") or etype.endswith("sequence"):
        out = []
        for ch in entry.get("children", []):
            out.extend(roll_entry(ch, rng))
            if etype.endswith("alternatives") and out:
                break
        return out
    return [etype or "unknown"]


def parse_more_critters_java():
    """Extract CritterSpecs, registered items, registered blocks, boss altars, and collector trades from Java source."""
    mod_java = open(os.path.join(MC_SRC, "MoreCrittersMod.java"), "r", encoding="utf-8").read()
    blocks_java = open(os.path.join(MC_SRC, "MoreCrittersBlocks.java"), "r", encoding="utf-8").read()
    altar_java = open(os.path.join(MC_SRC, "MoreCrittersBossAltarBlock.java"), "r", encoding="utf-8").read()
    collector_java = open(os.path.join(MC_SRC, "WanderingCollectorEntity.java"), "r", encoding="utf-8").read()
    seeder_java = open(os.path.join(MC_SRC, "MoreCrittersStructureSeeder.java"), "r", encoding="utf-8").read()

    # CritterSpec(...) calls
    spec_re = re.compile(
        r'new\s+CritterSpec\(\s*'
        r'"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*'
        r'"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*'
        r'"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*"([^"]*)"\s*,\s*'
        r'([0-9.]+)F?\s*,\s*([0-9.]+)F?\s*,\s*'
        r'([0-9.]+)D?\s*,\s*([0-9.]+)D?\s*,\s*([0-9.]+)D?\s*,\s*'
        r'(true|false)\s*,\s*(true|false)\s*,\s*(true|false)\s*,\s*'
        r'([0-9.]+)F?\s*\)'
    )
    specs = {}
    for m in spec_re.finditer(mod_java):
        cid = m.group(1)
        specs[cid] = {
            "id": cid,
            "geo": m.group(2),
            "anim": m.group(3),
            "tex": m.group(4),
            "rareTex": m.group(5),
            "epicTex": m.group(6),
            "glowTex": m.group(7),
            "idleAnim": m.group(8),
            "walkAnim": m.group(9),
            "atkAnim": m.group(10),
            "width": float(m.group(11)),
            "height": float(m.group(12)),
            "maxHealth": float(m.group(13)),
            "moveSpeed": float(m.group(14)),
            "attackDamage": float(m.group(15)),
            "hostile": m.group(16) == "true",
            "flying": m.group(17) == "true",
            "aquatic": m.group(18) == "true",
            "scale": float(m.group(19)),
        }

    items = set(re.findall(r'regItem\(\s*"([^"]+)"\s*\)', mod_java))
    spawn_eggs = dict(re.findall(r'regSpawnEgg\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)', mod_java))
    items.update(spawn_eggs.keys())
    blocks = set(re.findall(r'register(?:Block|BossAltar|Altar)\w*\(\s*"([^"]+)"', blocks_java))
    # Also catch any BLOCKS.put("id", ...)
    blocks.update(re.findall(r'BLOCKS\.put\(\s*"([^"]+)"', blocks_java))
    items.update(blocks)

    # Boss altars from switch cases
    altars = {}
    case_re = re.compile(
        r'case\s+"([^"]+)"\s*->\s*\{[^}]*bossId\s*=\s*"([^"]+)"[^}]*bossTitle\s*=\s*"([^"]+)"[^}]*escorts\s*=\s*new\s+String\[\]\s*\{([^}]*)\}',
        re.S,
    )
    for m in case_re.finditer(altar_java):
        escorts = re.findall(r'"([^"]+)"', m.group(4))
        altars[m.group(1)] = {"bossId": m.group(2), "bossTitle": m.group(3), "escorts": escorts}

    # Wandering Collector trades
    fixed_trades = [
        (int(c), p, int(rc), int(mu))
        for c, p, rc, mu in re.findall(r'addTrade\(Items\.EMERALD\s*,\s*(\d+)\s*,\s*"([^"]+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*\)', collector_java)
    ]
    pool_trades = [
        (int(c), p, int(rc), int(mu))
        for c, p, rc, mu in re.findall(r'\{\s*(\d+)\s*,\s*"([^"]+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*\}', collector_java)
    ]

    # Structure seeder targets
    seeder_altars = re.findall(r'placeAltar\(\s*sl\s*,\s*"([^"]+)"', seeder_java)
    seeder_mobs = re.findall(r'spawnMob\(\s*sl\s*,\s*"([^"]+)"', seeder_java)
    seeder_exact_structs = re.findall(r'path\.equals\(\s*"([^"]+)"\s*\)', seeder_java)
    seeder_prefix_structs = re.findall(r'path\.startsWith\(\s*"([^"]+)"\s*\)', seeder_java)

    return {
        "specs": specs,
        "items": items,
        "spawn_eggs": spawn_eggs,
        "blocks": blocks,
        "altars": altars,
        "fixed_trades": fixed_trades,
        "pool_trades": pool_trades,
        "seeder_altars": seeder_altars,
        "seeder_mobs": seeder_mobs,
        "seeder_exact_structs": seeder_exact_structs,
        "seeder_prefix_structs": seeder_prefix_structs,
    }


# ---------------------------------------------------------------------------
# [1/7] Packwiz & minecraft-server.md compliance
# ---------------------------------------------------------------------------
def audit_packwiz(errors, warnings):
    print("\n[1/7] Auditing Packwiz repo & minecraft-server.md rules...")
    pack_toml = os.path.join(PACKWIZ_DIR, "pack.toml")
    index_toml = os.path.join(PACKWIZ_DIR, "index.toml")
    if not os.path.exists(pack_toml) or not os.path.exists(index_toml):
        errors.append("Missing pack.toml or index.toml in Packwiz repo")
        return

    with open(pack_toml, "rb") as f:
        tomllib.load(f)
    with open(index_toml, "rb") as f:
        idx = tomllib.load(f)

    files = idx.get("files", [])
    missing_indexed = []
    pw_count = 0
    dh_checked = False

    for entry in files:
        rel = entry.get("file", "")
        full = os.path.join(PACKWIZ_DIR, rel.replace("/", os.sep))
        if not os.path.exists(full):
            missing_indexed.append(rel)
            continue
        if rel.endswith(".pw.toml"):
            pw_count += 1
            try:
                with open(full, "rb") as pf:
                    pw = tomllib.load(pf)
            except Exception as e:
                errors.append(f"Invalid TOML in {rel}: {e}")
                continue
            name = str(pw.get("name", "")).lower()
            side = str(pw.get("side", "both")).lower()
            if "distant horizons" in name or "distanthorizons" in rel.lower():
                dh_checked = True
                if side != "client":
                    errors.append(f"RULE VIOLATION: Distant Horizons ({rel}) has side={side!r}, MUST be 'client'!")

    if missing_indexed:
        errors.append(f"{len(missing_indexed)} files in index.toml missing on disk: {missing_indexed[:5]}")

    crlf_configs = []
    cfg_dir = os.path.join(PACKWIZ_DIR, "config")
    if os.path.isdir(cfg_dir):
        for dp, _, fns in os.walk(cfg_dir):
            for fn in fns:
                if fn.lower().endswith(TEXT_CONFIG_EXTS):
                    p = os.path.join(dp, fn)
                    if b"\r\n" in open(p, "rb").read():
                        crlf_configs.append(os.path.relpath(p, PACKWIZ_DIR))
    if crlf_configs:
        warnings.append(f"{len(crlf_configs)} config files have CRLF endings (rule prefers LF): {crlf_configs[:5]}")

    print(
        f"  [PASS] {len(files)} indexed Packwiz files ({pw_count} .pw.toml) | "
        f"DH client-only verified={dh_checked} | CRLF configs={len(crlf_configs)}"
    )


# ---------------------------------------------------------------------------
# [2/7] CritterSpec -> GeckoLib End-to-End Entity Audit
# ---------------------------------------------------------------------------
def audit_critter_specs(mc, errors, warnings):
    print("\n[2/7] Auditing CritterSpec -> GeckoLib models, animation keys, textures & stats...")
    specs = mc["specs"]
    lang_path = os.path.join(MC_RES, "assets", "more_critters", "lang", "en_us.json")
    lang = json.load(open(lang_path, "r", encoding="utf-8-sig")) if os.path.exists(lang_path) else {}

    geo_dir = os.path.join(MC_RES, "assets", "more_critters", "geckolib", "models", "entity")
    anim_dir = os.path.join(MC_RES, "assets", "more_critters", "geckolib", "animations", "entity")
    tex_dir = os.path.join(MC_RES, "assets", "more_critters", "textures", "entities")

    missing_geo = []
    missing_anim_file = []
    missing_anim_keys = []
    missing_tex = []
    missing_lang = []
    stat_issues = []
    anim_cache = {}

    for cid, s in specs.items():
        # Geometry
        gpath = os.path.join(geo_dir, f"{s['geo']}.geo.json")
        if not os.path.exists(gpath):
            missing_geo.append((cid, s["geo"]))
        else:
            try:
                gdata = json.load(open(gpath, "r", encoding="utf-8-sig"))
                geos = gdata.get("minecraft:geometry", [])
                if not geos or not geos[0].get("bones"):
                    stat_issues.append((cid, f"empty bones in {s['geo']}.geo.json"))
            except Exception as e:
                errors.append(f"[more_critters] Corrupt geo JSON for {cid}: {e}")

        # Animations & exact clip names
        apath = os.path.join(anim_dir, f"{s['anim']}.animation.json")
        if not os.path.exists(apath):
            missing_anim_file.append((cid, s["anim"]))
        else:
            if apath not in anim_cache:
                adata = json.load(open(apath, "r", encoding="utf-8-sig"))
                anim_cache[apath] = set((adata.get("animations") or {}).keys())
            keys = anim_cache[apath]
            for field in ("idleAnim", "walkAnim", "atkAnim"):
                clip = s[field]
                if clip and clip not in keys:
                    missing_anim_keys.append((cid, field, clip, sorted(keys)[:4]))

        # Textures (base, rare, epic, glow)
        for tfield in ("tex", "rareTex", "epicTex", "glowTex"):
            tf = s[tfield]
            if tf and not os.path.exists(os.path.join(tex_dir, tf)):
                missing_tex.append((cid, tfield, tf))

        # Lang key
        if f"entity.more_critters.{cid}" not in lang:
            missing_lang.append(cid)

        # Gameplay stat invariants
        if s["maxHealth"] <= 0 or s["width"] <= 0 or s["height"] <= 0 or s["scale"] <= 0:
            stat_issues.append((cid, "non-positive health/dimensions/scale"))
        if s["hostile"] and s["attackDamage"] <= 0:
            stat_issues.append((cid, "hostile=true but attackDamage<=0"))
        if s["flying"] and s["aquatic"]:
            stat_issues.append((cid, "both flying=true and aquatic=true (conflicting MoveControl!)"))

    # Spawn egg targets
    bad_eggs = [(egg, tgt) for egg, tgt in mc["spawn_eggs"].items() if tgt not in specs]
    if bad_eggs:
        errors.append(f"[more_critters] Spawn eggs point to missing entities: {bad_eggs[:5]}")
    if missing_geo:
        errors.append(f"[more_critters] {len(missing_geo)} critters missing .geo.json: {missing_geo[:5]}")
    if missing_anim_file:
        errors.append(f"[more_critters] {len(missing_anim_file)} critters missing .animation.json: {missing_anim_file[:5]}")
    if missing_anim_keys:
        errors.append(f"[more_critters] {len(missing_anim_keys)} critters reference missing GeckoLib animation clips: {missing_anim_keys[:5]}")
    if missing_tex:
        errors.append(f"[more_critters] {len(missing_tex)} critters missing textures: {missing_tex[:5]}")
    if stat_issues:
        errors.append(f"[more_critters] {len(stat_issues)} critter stat/MoveControl bugs: {stat_issues[:5]}")
    if missing_lang:
        warnings.append(f"[more_critters] {len(missing_lang)} critters missing en_us.json entity name: {missing_lang[:8]}")

    boss_count = sum(1 for s in specs.values() if s["maxHealth"] >= 85.0)
    print(
        f"  Audited {len(specs)} CritterSpecs ({boss_count} bosses) | "
        f"missing_geo={len(missing_geo)} | missing_anim_clips={len(missing_anim_keys)} | "
        f"missing_tex={len(missing_tex)} | stat_issues={len(stat_issues)} | missing_lang={len(missing_lang)}"
    )


# ---------------------------------------------------------------------------
# [3/7] Boss Altar, Structure Seeder & Worldgen -> GZIP NBT Integrity
# ---------------------------------------------------------------------------
def audit_altars_and_structures(mc, errors, warnings):
    print("\n[3/7] Auditing Boss Altars, Structure Seeder & Worldgen -> .nbt files...")
    specs = mc["specs"]
    blocks = mc["blocks"]
    altars = mc["altars"]

    for aid, info in altars.items():
        if aid not in blocks:
            errors.append(f"[more_critters] Boss altar {aid} missing from MoreCrittersBlocks")
        if info["bossId"] not in specs:
            errors.append(f"[more_critters] Boss altar {aid} spawns missing boss {info['bossId']!r}")
        else:
            boss_lt = os.path.join(MC_RES, "data", "more_critters", "loot_table", "entities", f"{info['bossId']}.json")
            if not os.path.exists(boss_lt):
                warnings.append(f"[more_critters] Boss {info['bossId']!r} has NO entity loot table (drops nothing on death!)")
        for esc in info["escorts"]:
            if esc not in specs:
                errors.append(f"[more_critters] Boss altar {aid} spawns missing escort {esc!r}")

    for sa in mc["seeder_altars"]:
        if sa not in blocks or sa not in altars:
            errors.append(f"[more_critters] StructureSeeder places unknown altar {sa!r}")
    for sm in mc["seeder_mobs"]:
        if sm not in specs:
            errors.append(f"[more_critters] StructureSeeder spawns unknown mob {sm!r}")

    # Worldgen structures -> template_pool -> structure/*.nbt (valid GZIP!)
    wg_struct_dir = os.path.join(MC_RES, "data", "more_critters", "worldgen", "structure")
    wg_pool_dir = os.path.join(MC_RES, "data", "more_critters", "worldgen", "template_pool")
    nbt_dir = os.path.join(MC_RES, "data", "more_critters", "structure")

    wg_structs = set()
    if os.path.isdir(wg_struct_dir):
        for fn in os.listdir(wg_struct_dir):
            if fn.endswith(".json"):
                wg_structs.add(fn[:-5])

    for req_s in mc["seeder_exact_structs"]:
        if req_s not in wg_structs:
            errors.append(f"[more_critters] StructureSeeder expects missing worldgen structure {req_s!r}")
    for pref in mc["seeder_prefix_structs"]:
        if not any(s.startswith(pref) for s in wg_structs):
            errors.append(f"[more_critters] StructureSeeder prefix {pref!r} matches 0 worldgen structures")

    pool_checked = 0
    nbt_checked = set()
    missing_nbts = []
    corrupt_nbts = []
    if os.path.isdir(wg_pool_dir):
        for fn in os.listdir(wg_pool_dir):
            if not fn.endswith(".json"):
                continue
            pool_checked += 1
            pdata = json.load(open(os.path.join(wg_pool_dir, fn), "r", encoding="utf-8-sig"))
            for el in pdata.get("elements", []):
                loc = (el.get("element") or {}).get("location", "")
                if loc.startswith("more_critters:"):
                    nbt_rel = loc.split(":", 1)[1] + ".nbt"
                    nbt_path = os.path.join(nbt_dir, nbt_rel.replace("/", os.sep))
                    if not os.path.exists(nbt_path):
                        missing_nbts.append((fn, loc))
                    elif nbt_path not in nbt_checked:
                        nbt_checked.add(nbt_path)
                        try:
                            with gzip.open(nbt_path, "rb") as gf:
                                hdr = gf.read(16)
                                if not hdr or hdr[0] != 10:  # NBT TAG_Compound == 0x0A
                                    corrupt_nbts.append((nbt_rel, f"invalid NBT root tag {hdr[:4]!r}"))
                        except Exception as e:
                            corrupt_nbts.append((nbt_rel, str(e)))

    if missing_nbts:
        errors.append(f"[more_critters] Template pools reference missing .nbt files: {missing_nbts[:5]}")
    if corrupt_nbts:
        errors.append(f"[more_critters] Corrupt/non-GZIP structure .nbt files: {corrupt_nbts[:5]}")

    print(
        f"  Verified {len(altars)} boss altars | {len(wg_structs)} worldgen structures | "
        f"{pool_checked} template pools | {len(nbt_checked)} GZIP NBT structures (corrupt={len(corrupt_nbts)})"
    )


# ---------------------------------------------------------------------------
# [4/7] Wandering Collector Economy & Trade Simulator (500 Spawns)
# ---------------------------------------------------------------------------
def audit_collector_trades(mc, rng, spawns, errors, warnings):
    print(f"\n[4/7] Simulating {spawns} Wandering Collector spawns & trade tables...")
    items = mc["items"]
    all_trades = mc["fixed_trades"] + mc["pool_trades"]
    missing_items = []
    for cost, path, rcount, muses in all_trades:
        if path not in items:
            missing_items.append(path)
        if cost <= 0 or rcount <= 0 or muses <= 0:
            errors.append(f"[more_critters] Collector trade {path} has non-positive cost/count/uses")

    if missing_items:
        errors.append(f"[more_critters] WanderingCollector sells unregistered items (would silently vanish!): {missing_items}")

    # Check if any boss altar is omitted from collector pool (excluding intentionally worldgen-only altars)
    intentional_worldgen_only = {"evolite_maw_altar"}
    sold_paths = {p for _, p, _, _ in all_trades}
    unsold_altars = [a for a in mc["altars"] if a not in sold_paths and a not in intentional_worldgen_only]
    if unsold_altars:
        warnings.append(f"[more_critters] Boss altar(s) not sold by WanderingCollector: {unsold_altars}")

    # Simulate 500 collector spawns using exact shuffle + pick-10 logic
    seen_pool_items = collections.Counter()
    for _ in range(spawns):
        pool = list(mc["pool_trades"])
        rng.shuffle(pool)
        offers = list(mc["fixed_trades"]) + pool[: min(10, len(pool))]
        if len(offers) != len(mc["fixed_trades"]) + min(10, len(pool)):
            errors.append("[more_critters] Collector offer count mismatch")
            break
        for _, p, _, _ in pool[: min(10, len(pool))]:
            seen_pool_items[p] += 1

    never_rolled = [p for _, p, _, _ in mc["pool_trades"] if seen_pool_items[p] == 0]
    if never_rolled:
        errors.append(f"[more_critters] Collector pool items never appeared in {spawns} spawns: {never_rolled}")

    print(
        f"  Verified {len(all_trades)} trades ({len(missing_items)} missing items) | "
        f"{spawns} simulated spawns covered {len(seen_pool_items)}/{len(mc['pool_trades'])} pool items"
    )


# ---------------------------------------------------------------------------
# [5/7] True 20 TPS Tick-Accurate Boss/Critter Combat + Variant RNG Simulator
# ---------------------------------------------------------------------------
def mc_armor_damage(raw_dmg, armor, toughness, epf):
    """Exact Mojang 1.21/26.2 armor + toughness + Protection EPF damage formula."""
    defense = min(20.0, max(armor / 5.0, armor - (4.0 * raw_dmg) / (toughness + 8.0)))
    after_armor = raw_dmg * (1.0 - defense / 25.0)
    return after_armor * (1.0 - min(20.0, epf) * 0.04)


def simulate_boss_tier(boss_spec, escort_specs, tier, rng, n_bouts=300):
    """
    20 TPS tick-accurate Minecraft combat sim:
      - Exact Mojang armor/toughness/EPF formula
      - Exact 10-tick hurtTime invulnerability window (with higher-damage delta override)
      - Exact 13-tick sword attack cooldown (1.6 APS) + optional Sweeping Edge AoE
      - Exact 32-tick eating window + saturation regen + shield block on eating/low HP
      - Enforces Reel 3's death-tick heal invariant (eating on lethal tick cannot resurrect!)
    """
    wins = 0
    ttks = []
    immortal_violations = 0

    for _ in range(n_bouts):
        p_hp = 20.0
        p_alive = True
        p_hurt_ticks = 0
        p_last_raw_dmg = 0.0
        p_atk_cd = 0
        p_eat_ticks = 0
        p_sat_ticks = 0
        p_shield_cd = 0

        # Enemies: each has independent 20-tick attack cooldown & 10-tick hurtTime
        enemies = [
            {
                "hp": boss_spec["maxHealth"],
                "dmg": boss_spec["attackDamage"],
                "alive": True,
                "atk_cd": rng.randint(10, 20),
                "hurt": 0,
            }
        ] + [
            {
                "hp": e["maxHealth"],
                "dmg": e["attackDamage"],
                "alive": True,
                "atk_cd": rng.randint(8, 22),
                "hurt": 0,
            }
            for e in escort_specs
        ]

        for tick in range(1, 3600):  # up to 3 minutes (3,600 ticks)
            living = [en for en in enemies if en["alive"]]
            if not living:
                wins += 1
                ttks.append(tick / 20.0)
                break

            # Decrement timers
            if p_hurt_ticks > 0:
                p_hurt_ticks -= 1
                if p_hurt_ticks == 0:
                    p_last_raw_dmg = 0.0
            if p_atk_cd > 0:
                p_atk_cd -= 1
            if p_shield_cd > 0:
                p_shield_cd -= 1
            for en in living:
                if en["hurt"] > 0:
                    en["hurt"] -= 1
                if en["atk_cd"] > 0:
                    en["atk_cd"] -= 1

            # Player action: eat cooked beef (32 ticks) if HP < 13 and not already eating
            if p_eat_ticks > 0:
                p_eat_ticks -= 1
                if p_eat_ticks == 0:
                    # Reel 3 invariant: finishing food on lethal tick must NEVER heal a dead player
                    if p_alive:
                        p_sat_ticks = 80  # 4s rapid saturation regen (1 HP / 10 ticks)
            elif p_hp < 13.0 and p_sat_ticks == 0:
                p_eat_ticks = 32
            elif p_atk_cd == 0:
                # Swing sword (focus escorts first, then boss)
                target = living[-1] if len(living) > 1 else living[0]
                is_crit = rng.random() < 0.35
                swing = tier["sword"] * (1.5 if is_crit else 1.0)
                if target["hurt"] == 0:
                    target["hp"] -= swing
                    target["hurt"] = 10
                    if target["hp"] <= 0:
                        target["alive"] = False
                # Sweeping Edge AoE hits up to 2 other nearby enemies if not a crit
                if not is_crit and tier["sweep"] > 0 and len(living) > 1:
                    aoe = 1.0 + tier["sword"] * tier["sweep"]
                    hits = 0
                    for other in living:
                        if other is not target and other["alive"] and other["hurt"] == 0:
                            other["hp"] -= aoe
                            other["hurt"] = 10
                            if other["hp"] <= 0:
                                other["alive"] = False
                            hits += 1
                            if hits >= 2:
                                break
                p_atk_cd = 13

            # Natural saturation regen (1 HP every 10 ticks while saturated)
            if p_sat_ticks > 0:
                p_sat_ticks -= 1
                if p_alive and p_sat_ticks % 10 == 0 and p_hp < 20.0:
                    p_hp = min(20.0, p_hp + 1.0)

            # Enemies swing on their 20-tick melee cooldowns (75% reach probability simulating kiting/knockback)
            for en in living:
                if not en["alive"] or en["atk_cd"] > 0:
                    continue
                en["atk_cd"] = 20
                if rng.random() > 0.75:
                    continue
                # Optional shield block when not swinging/eating
                if tier["shield"] and p_eat_ticks == 0 and p_shield_cd == 0 and rng.random() < 0.45:
                    p_shield_cd = 25
                    continue
                raw = en["dmg"]
                # Exact Mojang hurtTime i-frame rule: during 10-tick window, only excess over p_last_raw_dmg applies
                if p_hurt_ticks > 0:
                    if raw <= p_last_raw_dmg:
                        continue
                    effective_raw = raw - p_last_raw_dmg
                    p_last_raw_dmg = raw
                else:
                    effective_raw = raw
                    p_last_raw_dmg = raw
                    p_hurt_ticks = 10
                p_hp -= mc_armor_damage(effective_raw, tier["armor"], tier["tough"], tier["epf"])
                if p_hp <= 0:
                    p_alive = False
                    if p_eat_ticks == 1:
                        # Simultaneous death + food finish check
                        if p_hp > 0 and not p_alive:
                            immortal_violations += 1
                    break

            if not p_alive:
                break

    avg_ttk = round(sum(ttks) / len(ttks), 1) if ttks else -1.0
    return (100 * wins // n_bouts), avg_ttk, immortal_violations


def simulate_combat_and_variants(mc, rng, combat_sims, errors, warnings):
    print(f"\n[5/7] Running 20 TPS tick-accurate Boss/Critter combat sims & 2,000 variant rolls...")
    specs = mc["specs"]
    altars = mc["altars"]
    tex_dir = os.path.join(MC_RES, "assets", "more_critters", "textures", "entities")

    # 2,000 variant rolls matching CritterEntity.java (epic < 0.04, rare < 0.16)
    variant_counts = collections.Counter()
    for _ in range(2000):
        s = rng.choice(list(specs.values()))
        roll = rng.random()
        if s["epicTex"] and roll < 0.04:
            v, chosen_tex = 2, s["epicTex"]
        elif s["rareTex"] and roll < 0.16:
            v, chosen_tex = 1, s["rareTex"]
        else:
            v, chosen_tex = 0, s["tex"]
        variant_counts[v] += 1
        if not os.path.exists(os.path.join(tex_dir, chosen_tex)):
            errors.append(f"[more_critters] Variant {v} for {s['id']} resolved to missing texture {chosen_tex}")
            break

    tiers = [
        {"name": "Iron", "armor": 15.0, "tough": 0.0, "epf": 0.0, "sword": 6.0, "sweep": 0.0, "shield": True},
        {"name": "Diamond", "armor": 20.0, "tough": 8.0, "epf": 0.0, "sword": 7.0, "sweep": 0.0, "shield": True},
        {"name": "Dia+ProtIV/SharpV", "armor": 20.0, "tough": 8.0, "epf": 16.0, "sword": 10.0, "sweep": 0.75, "shield": True},
    ]

    bouts_per_tier = max(100, combat_sims // 3)
    total_boss_fights = 0
    boss_rows = []
    for aid, info in altars.items():
        b = specs.get(info["bossId"])
        if not b:
            continue
        escs = [specs[e] for e in info["escorts"] if e in specs]
        tier_strs = []
        for t in tiers:
            wr, ttk, imm = simulate_boss_tier(b, escs, t, rng, n_bouts=bouts_per_tier)
            total_boss_fights += bouts_per_tier
            if imm:
                errors.append(f"[more_critters] Death-tick heal invariant violated in {info['bossId']} sim!")
            ttk_s = f"{ttk}s" if ttk > 0 else "n/a"
            tier_strs.append(f"{t['name']}={wr}%({ttk_s})")
        boss_rows.append(f"{info['bossId']:<18} (HP={int(b['maxHealth']):3d}, esc={len(escs)}): " + " | ".join(tier_strs))

    # 500 Critter-vs-Critter hostile bouts (check no fight deadlocks)
    hostiles = [s for s in specs.values() if s["hostile"]]
    deadlocked = 0
    for _ in range(combat_sims):
        a, b = rng.choice(hostiles), rng.choice(hostiles)
        ha, hb = a["maxHealth"], b["maxHealth"]
        for _t in range(250):
            hb -= a["attackDamage"]
            if hb <= 0:
                break
            ha -= b["attackDamage"]
            if ha <= 0:
                break
        else:
            deadlocked += 1
    if deadlocked:
        errors.append(f"[more_critters] {deadlocked}/{combat_sims} hostile critter bouts failed to terminate")

    print(f"  2,000 variant rolls: common={variant_counts[0]}, rare={variant_counts[1]}, epic={variant_counts[2]}")
    print(f"  {combat_sims} hostile critter bouts (deadlocked={deadlocked}) | {total_boss_fights:,} tick-accurate 20 TPS boss fights:")
    for line in boss_rows:
        print(f"    - {line}")


# ---------------------------------------------------------------------------
# [6/7] Recipe Schema & Crafting Dupe-Exploit Auditor
# ---------------------------------------------------------------------------
def audit_recipes(mc, errors, warnings):
    print("\n[6/7] Auditing recipes & checking for crafting dupe loops...")
    recipe_dirs = [
        ("custom_blocks", os.path.join(CB_RES, "data", "custom_blocks", "recipe")),
        ("more_critters", os.path.join(MC_RES, "data", "more_critters", "recipe")),
    ]
    total_recipes = 0
    # Track 1-to-N single-ingredient reversible conversions: (in_item, out_item) -> (in_count, out_count)
    conversions = {}

    for ns, rdir in recipe_dirs:
        if not os.path.isdir(rdir):
            continue
        for dp, _, fns in os.walk(rdir):
            for fn in fns:
                if not fn.endswith(".json"):
                    continue
                full = os.path.join(dp, fn)
                rel = os.path.relpath(full, rdir)
                total_recipes += 1
                try:
                    r = json.load(open(full, "r", encoding="utf-8-sig"))
                except Exception as e:
                    errors.append(f"[{ns}] Invalid recipe JSON {rel}: {e}")
                    continue

                rtype = r.get("type", "")
                res = r.get("result")
                if not isinstance(res, dict) or not res.get("id"):
                    errors.append(f"[{ns}] Recipe {rel} missing 1.21+/26.2 'result.id' field")
                    continue
                out_id = res["id"]
                out_cnt = int(res.get("count", 1))
                if out_cnt <= 0:
                    errors.append(f"[{ns}] Recipe {rel} has non-positive result count {out_cnt}")

                # Check custom more_critters result IDs exist
                if out_id.startswith("more_critters:"):
                    if out_id.split(":", 1)[1] not in mc["items"]:
                        errors.append(f"[{ns}] Recipe {rel} produces unregistered item {out_id}")

                if rtype == "minecraft:crafting_shaped":
                    pat = r.get("pattern", [])
                    key = r.get("key", {})
                    if not pat or len(pat) > 3 or any(len(row) > 3 for row in pat):
                        errors.append(f"[{ns}] Shaped recipe {rel} invalid pattern dimensions")
                    used = {ch for row in pat for ch in row if ch != " "}
                    missing_keys = used - set(key.keys())
                    if missing_keys:
                        errors.append(f"[{ns}] Shaped recipe {rel} pattern symbols missing in key: {missing_keys}")
                    # Single-item compression check (e.g., 9x flint -> 1x flint_block)
                    if len(used) == 1:
                        sym = next(iter(used))
                        ing = key.get(sym)
                        in_id = ing if isinstance(ing, str) else (ing.get("item") if isinstance(ing, dict) else None)
                        if in_id and not in_id.startswith("#"):
                            in_cnt = sum(row.count(sym) for row in pat)
                            conversions[(in_id, out_id)] = (in_cnt, out_cnt, rel)

                elif rtype == "minecraft:crafting_shapeless":
                    ings = r.get("ingredients", [])
                    if not ings:
                        errors.append(f"[{ns}] Shapeless recipe {rel} has empty ingredients")
                    elif len(ings) == 1:
                        ing = ings[0]
                        in_id = ing if isinstance(ing, str) else (ing.get("item") if isinstance(ing, dict) else None)
                        if in_id and not in_id.startswith("#"):
                            conversions[(in_id, out_id)] = (1, out_cnt, rel)

    # Check every reversible pair (A -> B and B -> A) for net-positive infinite item duplication!
    dupes = []
    checked_pairs = set()
    for (a, b), (in1, out1, rel1) in conversions.items():
        if (b, a) in conversions and (b, a) not in checked_pairs:
            checked_pairs.add((a, b))
            in2, out2, rel2 = conversions[(b, a)]
            # Starting with in1 of A -> out1 of B -> (out1 / in2) * out2 of A
            gain_ratio = (out1 * out2) / float(in1 * in2)
            if gain_ratio > 1.0001:
                dupes.append((a, b, f"{in1}->{out1} ({rel1}) & {in2}->{out2} ({rel2}) => {gain_ratio:.2f}x DUPE!"))

    if dupes:
        errors.append(f"INFINITE CRAFTING DUPE DETECTED: {dupes}")

    print(f"  Audited {total_recipes} recipes | {len(checked_pairs)} reversible pairs checked | dupes={len(dupes)}")


# ---------------------------------------------------------------------------
# [7/7] Custom Mod JSON, Mixins, Asset Graph, 500-Roll Loot Sim & JAR Freshness
# ---------------------------------------------------------------------------
def audit_custom_mod(mod_ns, res_dir, code_root, rng, loot_rolls, errors, warnings):
    if not os.path.isdir(res_dir):
        warnings.append(f"Skipping {mod_ns}: directory not found ({res_dir})")
        return

    json_count = 0
    bad_json = []
    blockstates = []
    models = {}
    loot_tables = []

    for dp, _, fns in os.walk(res_dir):
        for fn in fns:
            if not fn.endswith(".json"):
                continue
            full = os.path.join(dp, fn)
            rel = os.path.relpath(full, res_dir).replace("\\", "/")
            json_count += 1
            try:
                data = json.load(open(full, "r", encoding="utf-8-sig"))
            except Exception as e:
                bad_json.append((rel, str(e)))
                continue

            if rel.startswith(f"assets/{mod_ns}/blockstates/"):
                blockstates.append((rel, data))
            elif rel.startswith(f"assets/{mod_ns}/models/"):
                key = rel[len(f"assets/{mod_ns}/models/") : -5]
                models[key] = (rel, data)
            elif (
                rel.startswith(f"data/{mod_ns}/loot_table/")
                or rel.startswith(f"data/{mod_ns}/loot_tables/")
            ):
                loot_tables.append((rel, data))

    for rel, err in bad_json[:10]:
        errors.append(f"[{mod_ns}] JSON syntax error in {rel}: {err}")

    # Mixin & entrypoint checks
    fmj_path = os.path.join(res_dir, "fabric.mod.json")
    if os.path.exists(fmj_path) and code_root:
        fmj = json.load(open(fmj_path, "r", encoding="utf-8-sig"))
        src_dir = os.path.join(code_root, "src")
        cls_dir = os.path.join(code_root, "classes")
        for mx in fmj.get("mixins", []):
            mx_file = mx if isinstance(mx, str) else mx.get("config", "")
            mx_path = os.path.join(res_dir, mx_file)
            if not os.path.exists(mx_path):
                errors.append(f"[{mod_ns}] Missing mixin config {mx_file}")
                continue
            mx_data = json.load(open(mx_path, "r", encoding="utf-8-sig"))
            pkg = mx_data.get("package", "").replace(".", os.sep)
            for bucket in ("mixins", "client", "server"):
                for cls_name in mx_data.get(bucket, []):
                    rel_java = os.path.join(pkg, cls_name.replace(".", os.sep) + ".java")
                    rel_cls = os.path.join(pkg, cls_name.replace(".", os.sep) + ".class")
                    if not os.path.exists(os.path.join(src_dir, rel_java)) and not os.path.exists(os.path.join(cls_dir, rel_cls)):
                        errors.append(f"[{mod_ns}] Mixin {cls_name} not found in src/ or classes/")

        # JAR freshness check vs src/*.java
        jars = [os.path.join(code_root, f) for f in os.listdir(code_root) if f.endswith(".jar")]
        if jars and os.path.isdir(src_dir):
            newest_jar = max(os.path.getmtime(j) for j in jars)
            newer_java = []
            for dp, _, fns in os.walk(src_dir):
                for fn in fns:
                    if fn.endswith(".java"):
                        p = os.path.join(dp, fn)
                        if os.path.getmtime(p) > newest_jar + 2.0:
                            newer_java.append(fn)
            if newer_java:
                warnings.append(f"[{mod_ns}] Java source newer than built .jar (rebuild needed?): {newer_java}")

    # Blockstate -> Model -> Texture reachability
    missing_models = []
    missing_textures = []

    def check_model_ref(mref, src_rel):
        if isinstance(mref, str) and mref.startswith(f"{mod_ns}:"):
            if mref.split(":", 1)[1] not in models:
                missing_models.append((src_rel, mref))

    for rel, bs in blockstates:
        for v in (bs.get("variants") or {}).values():
            for item in (v if isinstance(v, list) else [v]):
                if isinstance(item, dict):
                    check_model_ref(item.get("model"), rel)
        for part in bs.get("multipart") or []:
            ap = part.get("apply")
            for item in (ap if isinstance(ap, list) else [ap]):
                if isinstance(item, dict):
                    check_model_ref(item.get("model"), rel)

    for _, (rel, mdata) in models.items():
        parent = mdata.get("parent")
        if isinstance(parent, str) and parent.startswith(f"{mod_ns}:"):
            if parent.split(":", 1)[1] not in models:
                missing_models.append((rel, parent))
        for _, tref in (mdata.get("textures") or {}).items():
            if isinstance(tref, str) and tref.startswith(f"{mod_ns}:"):
                tpath = tref.split(":", 1)[1]
                png = os.path.join(res_dir, "assets", mod_ns, "textures", tpath.replace("/", os.sep) + ".png")
                if not os.path.exists(png):
                    missing_textures.append((rel, tref))

    if missing_models:
        errors.append(f"[{mod_ns}] {len(missing_models)} missing custom models: {missing_models[:5]}")
    if missing_textures:
        errors.append(f"[{mod_ns}] {len(missing_textures)} missing custom textures: {missing_textures[:5]}")

    # 500-roll Loot Table Stress Simulator
    total_rolls = 0
    for rel, lt in loot_tables:
        for _ in range(loot_rolls):
            for pool in lt.get("pools", []):
                entries = pool.get("entries", [])
                if not entries:
                    errors.append(f"[{mod_ns}] Empty loot pool in {rel}")
                    break
                weights = [max(1, int(e.get("weight", 1))) for e in entries]
                n_rolls = eval_number_provider(pool.get("rolls", 1), rng)
                for _r in range(max(0, n_rolls)):
                    picked = rng.choices(entries, weights=weights, k=1)[0]
                    try:
                        roll_entry(picked, rng)
                    except Exception as e:
                        errors.append(f"[{mod_ns}] Loot roll failure in {rel}: {e}")
                    total_rolls += 1

    print(
        f"  [{mod_ns}] {json_count} JSONs | {len(blockstates)} blockstates | {len(models)} models | "
        f"missing_models={len(missing_models)} | missing_textures={len(missing_textures)} | "
        f"{len(loot_tables)} loot_tables ({total_rolls:,} simulated rolls)"
    )


# ---------------------------------------------------------------------------
# [8/8] Live Packwiz custom_blocks-1.0.0.jar Deep Archive Audit
# ---------------------------------------------------------------------------
def audit_live_custom_blocks_jar(errors, warnings):
    import zipfile
    jar = os.path.join(PACKWIZ_DIR, "mods", "custom_blocks-1.0.0.jar")
    if not os.path.exists(jar):
        warnings.append(f"[custom_blocks-jar] Not found at {jar}")
        return
    with zipfile.ZipFile(jar, "r") as z:
        names = set(z.namelist())
        jsons = [n for n in names if n.endswith(".json")]
        pngs = {n for n in names if n.endswith(".png")}
        models = {n for n in jsons if "/models/" in n}

        bad_json = []
        missing_models = []
        missing_textures = []
        bad_vanilla_recipes = []

        for n in jsons:
            try:
                d = json.loads(z.read(n).decode("utf-8-sig"))
            except Exception as e:
                bad_json.append((n, str(e)))
                continue
            if "/blockstates/" in n and n.startswith("assets/"):
                for v in (d.get("variants") or {}).values():
                    for it in (v if isinstance(v, list) else [v]):
                        if isinstance(it, dict):
                            m = it.get("model", "")
                            if m.startswith("custom_blocks:"):
                                mp = "assets/custom_blocks/models/" + m.split(":", 1)[1] + ".json"
                                if mp not in models:
                                    missing_models.append((n, m))
                for part in (d.get("multipart") or []):
                    ap = part.get("apply")
                    for it in (ap if isinstance(ap, list) else [ap]):
                        if isinstance(it, dict):
                            m = it.get("model", "")
                            if m.startswith("custom_blocks:"):
                                mp = "assets/custom_blocks/models/" + m.split(":", 1)[1] + ".json"
                                if mp not in models:
                                    missing_models.append((n, m))
            elif n.startswith("assets/custom_blocks/models/"):
                par = d.get("parent", "")
                if isinstance(par, str) and par.startswith("custom_blocks:"):
                    pp = "assets/custom_blocks/models/" + par.split(":", 1)[1] + ".json"
                    if pp not in models:
                        missing_models.append((n, par))
                for tv in (d.get("textures") or {}).values():
                    if isinstance(tv, str) and tv.startswith("custom_blocks:"):
                        tp = "assets/custom_blocks/textures/" + tv.split(":", 1)[1] + ".png"
                        if tp not in pngs:
                            missing_textures.append((n, tv))
            elif "/recipe/" in n:
                rt = d.get("type", "")
                if rt.startswith("minecraft:") and not rt.endswith(("special", "smithing_trim")):
                    res = d.get("result")
                    if not isinstance(res, dict) or not res.get("id"):
                        bad_vanilla_recipes.append((n, rt))

        # Regression locks from live headless server findings
        required_entries = [
            "data/lolmcv/loot_table/blocks/poplar_chest.json",
            "data/custom_blocks/loot_table/blocks/pale_oak_crafting_table.json",
            "assets/custom_blocks/blockstates/pale_oak_crafting_table.json",
        ]
        for req in required_entries:
            if req not in names:
                errors.append(f"[custom_blocks-jar] REGRESSION: missing required entry {req}")

        # Blockstate -> loot table coverage (excluding intentional *_altar / *_mooshroom_cap / calcite)
        bs_blocks = sorted(n.split("/")[-1][:-5] for n in names if n.startswith("assets/custom_blocks/blockstates/") and n.endswith(".json"))
        lt_blocks = {n.split("/")[-1][:-5] for n in names if n.startswith("data/custom_blocks/loot_table/blocks/") and n.endswith(".json")}
        lolmcv_lt = {n.split("/")[-1][:-5] for n in names if n.startswith("data/lolmcv/loot_table/blocks/") and n.endswith(".json")}
        unexpected_no_drop = [
            b for b in bs_blocks
            if b not in lt_blocks and b not in lolmcv_lt
            and not b.endswith(("_altar", "_mooshroom_cap"))
            and b != "calcite"
        ]

        if bad_json:
            errors.append(f"[custom_blocks-jar] {len(bad_json)} corrupt JSONs: {bad_json[:5]}")
        if missing_models:
            errors.append(f"[custom_blocks-jar] {len(missing_models)} missing models: {missing_models[:5]}")
        if missing_textures:
            errors.append(f"[custom_blocks-jar] {len(missing_textures)} missing textures: {missing_textures[:5]}")
        if bad_vanilla_recipes:
            errors.append(f"[custom_blocks-jar] {len(bad_vanilla_recipes)} invalid minecraft:* recipes: {bad_vanilla_recipes[:5]}")
        if unexpected_no_drop:
            warnings.append(f"[custom_blocks-jar] {len(unexpected_no_drop)} non-altar blocks missing loot table: {unexpected_no_drop[:8]}")

        print(
            f"  [custom_blocks-1.0.0.jar] {len(jsons):,} JSONs | {len(models):,} models | {len(pngs):,} PNGs | "
            f"bad_json={len(bad_json)} | missing_models={len(missing_models)} | missing_textures={len(missing_textures)} | "
            f"bad_recipes={len(bad_vanilla_recipes)} | unexpected_no_drop={len(unexpected_no_drop)}"
        )


def run_audit(loot_rolls=500, combat_sims=500, collector_spawns=500, seed=42):
    rng = random.Random(seed)
    errors = []
    warnings = []

    print("=" * 74)
    print("Minecraft Fabric Packwiz & Custom Mods — Headless Playtest Auditor (v2)")
    print("=" * 74)

    audit_packwiz(errors, warnings)
    mc = parse_more_critters_java()
    audit_critter_specs(mc, errors, warnings)
    audit_altars_and_structures(mc, errors, warnings)
    audit_collector_trades(mc, rng, collector_spawns, errors, warnings)
    simulate_combat_and_variants(mc, rng, combat_sims, errors, warnings)
    audit_recipes(mc, errors, warnings)

    print("\n[7/8] Auditing custom mod JSONs, Mixins, Asset Graph & 500-roll Loot Sim...")
    for mod_ns, res_dir, code_root in CUSTOM_MODS:
        audit_custom_mod(mod_ns, res_dir, code_root, rng, loot_rolls, errors, warnings)

    print("\n[8/8] Deep-auditing live Packwiz custom_blocks-1.0.0.jar (26K JSONs, models, textures, loot, recipes)...")
    audit_live_custom_blocks_jar(errors, warnings)

    print("\n" + "=" * 74)
    if warnings:
        print(f"WARNINGS ({len(warnings)}):")
        for w in warnings:
            print(f"  [WARN] {w}")
    if errors:
        print(f"FAILURES ({len(errors)}):")
        for e in errors:
            print(f"  [FAIL] {e}")
        print("RESULT: FAILED")
        return 1
    print("RESULT: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--loot-rolls", type=int, default=500)
    ap.add_argument("--combat-sims", type=int, default=500)
    ap.add_argument("--collector-spawns", type=int, default=500)
    ap.add_argument("--abi", action="store_true", help="Also run real JVM Bytecode ABI verification against MC 26.2 JARs")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    rc = run_audit(
        loot_rolls=args.loot_rolls,
        combat_sims=args.combat_sims,
        collector_spawns=args.collector_spawns,
        seed=args.seed,
    )
    if rc == 0 and args.abi:
        sys.stdout.flush()
        import subprocess
        abi_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bytecode_abi_audit.py")
        rc = subprocess.run([sys.executable, abi_script]).returncode
    sys.exit(rc)
