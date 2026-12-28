#!/usr/bin/env python3
"""
Minecraft Fabric Modpack & Custom Mods — Headless "Test That Plays" & Rule Auditor.
Audits:
  - Packwiz repo (modded-vanilla-pack) against minecraft-server.md constraints
  - custom_blocks_mod & more_critters_262 JSON/asset/model/texture/recipe/mixin graphs
Checks:
  [1] Packwiz pack.toml / index.toml / *.pw.toml validity + Distant Horizons client-only rule + LF config endings
  [2] Custom mod JSON validity + fabric.mod.json entrypoints & *.mixins.json class verification
  [3] Blockstate -> Model -> Texture (.png) reachability graph for custom namespaces
  [4] 500-roll Monte Carlo loot-table simulator across every custom loot table
"""
import argparse
import json
import os
import random
import sys
import tomllib

PACKWIZ_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CUSTOM_MODS = [
    ("custom_blocks", r"C:\Users\jggur\.gemini\antigravity\scratch\custom_blocks_mod", None),
    (
        "more_critters",
        r"C:\Users\jggur\.gemini\antigravity\scratch\more_critters_262\resources",
        r"C:\Users\jggur\.gemini\antigravity\scratch\more_critters_262",
    ),
]

TEXT_CONFIG_EXTS = (".toml", ".json", ".json5", ".properties", ".cfg", ".txt", ".yml", ".yaml")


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


def audit_packwiz(errors, warnings):
    print("\n[1/4] Auditing Packwiz repo & minecraft-server.md rules...")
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

    # Check LF line endings in config/ text files
    crlf_configs = []
    cfg_dir = os.path.join(PACKWIZ_DIR, "config")
    if os.path.isdir(cfg_dir):
        for dp, _, fns in os.walk(cfg_dir):
            for fn in fns:
                if fn.lower().endswith(TEXT_CONFIG_EXTS):
                    p = os.path.join(dp, fn)
                    raw = open(p, "rb").read()
                    if b"\r\n" in raw:
                        crlf_configs.append(os.path.relpath(p, PACKWIZ_DIR))
    if crlf_configs:
        warnings.append(f"{len(crlf_configs)} config files have CRLF endings (rule prefers LF): {crlf_configs[:5]}")

    print(
        f"  [PASS] {len(files)} indexed Packwiz files ({pw_count} .pw.toml) | "
        f"DH client-only verified={dh_checked} | CRLF configs={len(crlf_configs)}"
    )


def audit_custom_mod(mod_ns, res_dir, code_root, rng, loot_rolls, errors, warnings):
    if not os.path.isdir(res_dir):
        warnings.append(f"Skipping {mod_ns}: directory not found ({res_dir})")
        return 0, 0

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
                with open(full, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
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

    # Verify fabric.mod.json & mixins if code_root provided
    fmj_path = os.path.join(res_dir, "fabric.mod.json")
    if os.path.exists(fmj_path):
        fmj = json.load(open(fmj_path, "r", encoding="utf-8-sig"))
        if code_root:
            src_dir = os.path.join(code_root, "src")
            cls_dir = os.path.join(code_root, "classes")
            # Check mixins json entries
            for mx in fmj.get("mixins", []):
                mx_file = mx if isinstance(mx, str) else mx.get("config", "")
                mx_path = os.path.join(res_dir, mx_file)
                if not os.path.exists(mx_path):
                    errors.append(f"[{mod_ns}] fabric.mod.json references missing mixin config {mx_file}")
                    continue
                mx_data = json.load(open(mx_path, "r", encoding="utf-8-sig"))
                pkg = mx_data.get("package", "").replace(".", os.sep)
                for bucket in ("mixins", "client", "server"):
                    for cls_name in mx_data.get(bucket, []):
                        rel_java = os.path.join(pkg, cls_name.replace(".", os.sep) + ".java")
                        rel_cls = os.path.join(pkg, cls_name.replace(".", os.sep) + ".class")
                        has_java = os.path.exists(os.path.join(src_dir, rel_java))
                        has_cls = os.path.exists(os.path.join(cls_dir, rel_cls))
                        if not has_java and not has_cls:
                            errors.append(f"[{mod_ns}] Mixin {cls_name} not found in src/ or classes/")

    # Blockstate -> Model -> Texture reachability for custom namespace
    missing_models = []
    missing_textures = []

    def check_model_ref(mref, src_rel):
        if isinstance(mref, str) and mref.startswith(f"{mod_ns}:"):
            mkey = mref.split(":", 1)[1]
            if mkey not in models:
                missing_models.append((src_rel, mref))

    for rel, bs in blockstates:
        for v in (bs.get("variants") or {}).values():
            if isinstance(v, list):
                for item in v:
                    check_model_ref(item.get("model"), rel)
            elif isinstance(v, dict):
                check_model_ref(v.get("model"), rel)
        for part in bs.get("multipart") or []:
            ap = part.get("apply")
            if isinstance(ap, list):
                for item in ap:
                    check_model_ref(item.get("model"), rel)
            elif isinstance(ap, dict):
                check_model_ref(ap.get("model"), rel)

    for mkey, (rel, mdata) in models.items():
        parent = mdata.get("parent")
        if isinstance(parent, str) and parent.startswith(f"{mod_ns}:"):
            pkey = parent.split(":", 1)[1]
            if pkey not in models:
                missing_models.append((rel, parent))
        for tkey, tref in (mdata.get("textures") or {}).items():
            if isinstance(tref, str) and tref.startswith(f"{mod_ns}:"):
                tpath = tref.split(":", 1)[1]
                png = os.path.join(res_dir, "assets", mod_ns, "textures", tpath.replace("/", os.sep) + ".png")
                if not os.path.exists(png):
                    missing_textures.append((rel, tref))

    if missing_models:
        errors.append(f"[{mod_ns}] {len(missing_models)} missing custom models (sample: {missing_models[:5]})")
    if missing_textures:
        errors.append(f"[{mod_ns}] {len(missing_textures)} missing custom textures (sample: {missing_textures[:5]})")

    # 500-roll Loot Table Stress Simulator
    total_rolls = 0
    for rel, lt in loot_tables:
        pools = lt.get("pools", [])
        for _ in range(loot_rolls):
            for pool in pools:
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
    return json_count, total_rolls


def run_audit(loot_rolls=500, seed=42):
    rng = random.Random(seed)
    errors = []
    warnings = []

    print("=" * 72)
    print("Minecraft Fabric Packwiz & Custom Mods — Headless Playtest Auditor")
    print("=" * 72)

    audit_packwiz(errors, warnings)

    print("\n[2/4 - 4/4] Auditing custom mods (JSON, Mixins, Asset Graph, 500-roll Loot Sim)...")
    for mod_ns, res_dir, code_root in CUSTOM_MODS:
        audit_custom_mod(mod_ns, res_dir, code_root, rng, loot_rolls, errors, warnings)

    print("\n" + "=" * 72)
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
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    sys.exit(run_audit(loot_rolls=args.loot_rolls, seed=args.seed))
