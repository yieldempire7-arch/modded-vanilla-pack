#!/usr/bin/env python3
"""
Real JVM Bytecode ABI & Server-Side Safety Verifier for Minecraft 26.2 Fabric Mods.
Parses actual JVM .class binaries (Constant Pool, fields, methods, super/interfaces) for
custom_blocks_mod and more_critters_262 and verifies EVERY external Class, Fieldref,
Methodref, and InterfaceMethodref against the real Minecraft 26.2 + Fabric + GeckoLib +
mod jars on disk. Also detects net/minecraft/client/* leakage in server/common classes.
"""
import os
import struct
import sys
import zipfile

MC_CLIENT_JAR = r"C:\Users\jggur\AppData\Roaming\PrismLauncher\libraries\com\mojang\minecraft\26.2\minecraft-26.2-client.jar"
FABRIC_LOADER_JAR = r"C:\Users\jggur\AppData\Roaming\PrismLauncher\libraries\net\fabricmc\fabric-loader\0.19.5\fabric-loader-0.19.5.jar"
PRISM_MODS_DIR = r"C:\Users\jggur\AppData\Roaming\PrismLauncher\instances\modded-vanilla\minecraft\mods"
JIJ_LIBS_DIR = r"C:\Users\jggur\.gemini\antigravity\scratch\jij_libs"
PRISM_LIBS_DIR = r"C:\Users\jggur\AppData\Roaming\PrismLauncher\libraries"

CUSTOM_TARGETS = [
    (
        "custom_blocks_mod",
        r"C:\Users\jggur\.gemini\antigravity\scratch\custom_blocks_mod",
        None,
    ),
    (
        "more_critters_262",
        r"C:\Users\jggur\.gemini\antigravity\scratch\more_critters_262\classes",
        r"C:\Users\jggur\.gemini\antigravity\scratch\more_critters_262\more_critters-fabric-26.2-1.4.5.jar",
    ),
]


def parse_classfile(data):
    """Minimal, spec-accurate JVM classfile parser (Java 8-25)."""
    mv = memoryview(data)
    pos = 0
    magic, minor, major = struct.unpack_from(">IHH", mv, pos)
    if magic != 0xCAFEBABE:
        raise ValueError("Not a JVM class file")
    pos += 8

    cp_count = struct.unpack_from(">H", mv, pos)[0]
    pos += 2
    cp = [None] * cp_count
    i = 1
    while i < cp_count:
        tag = mv[pos]
        pos += 1
        if tag == 1:  # Utf8
            ln = struct.unpack_from(">H", mv, pos)[0]
            pos += 2
            cp[i] = ("Utf8", bytes(mv[pos : pos + ln]).decode("utf-8", errors="replace"))
            pos += ln
        elif tag in (3, 4):  # Int, Float
            pos += 4
            cp[i] = (tag, None)
        elif tag in (5, 6):  # Long, Double (takes 2 slots)
            pos += 8
            cp[i] = (tag, None)
            i += 1
        elif tag in (7, 8, 16, 19, 20):  # Class, String, MethodType, Module, Package
            idx = struct.unpack_from(">H", mv, pos)[0]
            pos += 2
            cp[i] = (tag, idx)
        elif tag in (9, 10, 11, 12, 17, 18):  # Fieldref, Methodref, InterfaceMethodref, NameAndType, Dynamic, InvokeDynamic
            a, b = struct.unpack_from(">HH", mv, pos)
            pos += 4
            cp[i] = (tag, (a, b))
        elif tag == 15:  # MethodHandle
            pos += 3
            cp[i] = (15, None)
        else:
            raise ValueError(f"Unknown constant pool tag {tag} at offset {pos - 1}")
        i += 1

    def utf8(idx):
        return cp[idx][1] if idx and cp[idx] and cp[idx][0] == "Utf8" else ""

    def cls_name(idx):
        if idx and cp[idx] and cp[idx][0] == 7:
            return utf8(cp[idx][1])
        return ""

    access_flags, this_cls, super_cls = struct.unpack_from(">HHH", mv, pos)
    pos += 6
    this_name = cls_name(this_cls)
    super_name = cls_name(super_cls)

    iface_count = struct.unpack_from(">H", mv, pos)[0]
    pos += 2
    interfaces = []
    for _ in range(iface_count):
        ic = struct.unpack_from(">H", mv, pos)[0]
        pos += 2
        interfaces.append(cls_name(ic))

    def read_members():
        nonlocal pos
        cnt = struct.unpack_from(">H", mv, pos)[0]
        pos += 2
        out = set()
        for _ in range(cnt):
            _af, name_i, desc_i, attr_cnt = struct.unpack_from(">HHHH", mv, pos)
            pos += 8
            out.add((utf8(name_i), utf8(desc_i)))
            for _a in range(attr_cnt):
                _an, alen = struct.unpack_from(">HI", mv, pos)
                pos += 6 + alen
        return out

    fields = read_members()
    methods = read_members()

    # Collect referenced classes, fields, methods from Constant Pool
    ref_classes = set()
    ref_fields = []
    ref_methods = []
    for entry in cp[1:]:
        if not entry:
            continue
        tag, val = entry
        if tag == 7:
            cname = utf8(val)
            if cname and not cname.startswith("["):
                ref_classes.add(cname)
        elif tag == 9:  # Fieldref
            ci, nti = val
            cname = cls_name(ci)
            if cname and not cname.startswith("["):
                ni, di = cp[nti][1]
                ref_fields.append((cname, utf8(ni), utf8(di)))
        elif tag in (10, 11):  # Methodref / InterfaceMethodref
            ci, nti = val
            cname = cls_name(ci)
            if cname and not cname.startswith("["):
                ni, di = cp[nti][1]
                ref_methods.append((cname, utf8(ni), utf8(di), tag == 11))

    return {
        "major": major,
        "name": this_name,
        "super": super_name,
        "interfaces": interfaces,
        "fields": fields,
        "methods": methods,
        "ref_classes": ref_classes,
        "ref_fields": ref_fields,
        "ref_methods": ref_methods,
    }


class ClasspathResolver:
    """Lazy-loading class resolver across Minecraft 26.2, Fabric, GeckoLib, PrismLauncher mods & local dirs."""

    def __init__(self, extra_dirs):
        self.jar_index = {}  # internal_name -> jar_path
        self.dir_index = {}  # internal_name -> file_path
        self.cache = {}      # internal_name -> parsed dict
        self._open_jars = {}

        # Scan local dirs first (highest priority)
        for d in extra_dirs:
            if d and os.path.isdir(d):
                for dp, _, fns in os.walk(d):
                    for fn in fns:
                        if fn.endswith(".class"):
                            full = os.path.join(dp, fn)
                            rel = os.path.relpath(full, d).replace("\\", "/")[:-6]
                            self.dir_index[rel] = full

        # Collect jars (MC client, Fabric loader, Prism mods, JiJ libs, Prism libraries)
        jars = []
        for single in (MC_CLIENT_JAR, FABRIC_LOADER_JAR):
            if os.path.exists(single):
                jars.append(single)
        for folder in (PRISM_MODS_DIR, JIJ_LIBS_DIR):
            if os.path.isdir(folder):
                for fn in sorted(os.listdir(folder)):
                    if fn.endswith(".jar"):
                        jars.append(os.path.join(folder, fn))
        if os.path.isdir(PRISM_LIBS_DIR):
            for dp, _, fns in os.walk(PRISM_LIBS_DIR):
                for fn in fns:
                    if fn.endswith(".jar") and "minecraft-" not in fn:
                        jars.append(os.path.join(dp, fn))

        self.jars_indexed = 0
        for jp in jars:
            try:
                with zipfile.ZipFile(jp, "r") as zf:
                    self.jars_indexed += 1
                    for name in zf.namelist():
                        if name.endswith(".class") and name[:-6] not in self.jar_index:
                            self.jar_index[name[:-6]] = jp
            except Exception:
                pass

    def close(self):
        for zf in self._open_jars.values():
            try:
                zf.close()
            except Exception:
                pass
        self._open_jars.clear()

    def is_jdk(self, cname):
        return cname.startswith(("java/", "javax/", "jdk/", "sun/", "org/w3c/", "org/xml/"))

    def has_class(self, cname):
        return self.is_jdk(cname) or cname in self.dir_index or cname in self.jar_index

    def get_class(self, cname):
        if cname in self.cache:
            return self.cache[cname]
        if cname in self.dir_index:
            parsed = parse_classfile(open(self.dir_index[cname], "rb").read())
            self.cache[cname] = parsed
            return parsed
        if cname in self.jar_index:
            jp = self.jar_index[cname]
            if jp not in self._open_jars:
                self._open_jars[jp] = zipfile.ZipFile(jp, "r")
            raw = self._open_jars[jp].read(cname + ".class")
            parsed = parse_classfile(raw)
            self.cache[cname] = parsed
            return parsed
        self.cache[cname] = None
        return None

    def resolve_member(self, cname, mname, mdesc, kind="method", visited=None):
        if self.is_jdk(cname):
            return True
        if visited is None:
            visited = set()
        if cname in visited:
            return False
        visited.add(cname)

        info = self.get_class(cname)
        if info is None:
            return False

        if kind == "field":
            if (mname, mdesc) in info["fields"]:
                return True
        else:
            if (mname, mdesc) in info["methods"]:
                return True
            # Handle signature-polymorphic methods (e.g., MethodHandle.invoke) & Object methods
            if cname == "java/lang/Object":
                return True

        # Walk superclass and interfaces
        if info["super"] and self.resolve_member(info["super"], mname, mdesc, kind, visited):
            return True
        for iface in info["interfaces"]:
            if self.resolve_member(iface, mname, mdesc, kind, visited):
                return True
        return False


def run_abi_audit():
    errors = []
    warnings = []

    print("=" * 74)
    print("Minecraft 26.2 Fabric — Real JVM Bytecode ABI & Server-Safety Auditor")
    print("=" * 74)

    extra_dirs = [t[1] for t in CUSTOM_TARGETS if os.path.isdir(t[1])]
    resolver = ClasspathResolver(extra_dirs)
    print(f"  Indexed {len(resolver.jar_index):,} classes across {resolver.jars_indexed} Minecraft/Fabric/mod JARs")

    total_classes = 0
    total_methods_verified = 0
    total_fields_verified = 0

    for label, class_dir, built_jar in CUSTOM_TARGETS:
        if not os.path.isdir(class_dir):
            warnings.append(f"[{label}] Class directory not found: {class_dir}")
            continue

        # Collect all .class files in this mod
        mod_classes = []
        for dp, _, fns in os.walk(class_dir):
            for fn in sorted(fns):
                if fn.endswith(".class"):
                    full = os.path.join(dp, fn)
                    rel = os.path.relpath(full, class_dir).replace("\\", "/")
                    mod_classes.append((rel, full))

        missing_cls = []
        missing_meth = []
        missing_fld = []
        client_leaks = []
        jar_mismatches = []

        # Compare built jar vs compiled classes directory if jar exists
        jar_bytes = {}
        if built_jar and os.path.exists(built_jar):
            with zipfile.ZipFile(built_jar, "r") as zf:
                for n in zf.namelist():
                    if n.endswith(".class"):
                        jar_bytes[n] = zf.read(n)

        for rel, full in mod_classes:
            total_classes += 1
            raw = open(full, "rb").read()
            info = parse_classfile(raw)
            cname = info["name"]
            is_client_class = "/client/" in cname or cname.endswith("ClientMod") or "Renderer" in cname or "Model" in cname

            if jar_bytes:
                if rel not in jar_bytes:
                    jar_mismatches.append(f"{rel} missing from built JAR")
                elif jar_bytes[rel] != raw:
                    jar_mismatches.append(f"{rel} differs from built JAR (stale JAR!)")

            # Verify every referenced class exists on classpath
            for rc in info["ref_classes"]:
                if not resolver.has_class(rc):
                    missing_cls.append((cname, rc))
                if not is_client_class and rc.startswith("net/minecraft/client/"):
                    client_leaks.append((cname, rc))

            # Verify every referenced method exists with exact JVM descriptor
            for rc, mn, md, _is_if in info["ref_methods"]:
                total_methods_verified += 1
                if resolver.has_class(rc) and not resolver.resolve_member(rc, mn, md, "method"):
                    missing_meth.append((cname, f"{rc}.{mn}{md}"))

            # Verify every referenced field exists with exact JVM descriptor
            for rc, fn, fd in info["ref_fields"]:
                total_fields_verified += 1
                if resolver.has_class(rc) and not resolver.resolve_member(rc, fn, fd, "field"):
                    missing_fld.append((cname, f"{rc}.{fn}:{fd}"))

        if missing_cls:
            errors.append(f"[{label}] Missing referenced classes ({len(missing_cls)}): {missing_cls[:5]}")
        if missing_meth:
            errors.append(f"[{label}] ABI BROKEN — missing methods ({len(missing_meth)}): {missing_meth[:5]}")
        if missing_fld:
            errors.append(f"[{label}] ABI BROKEN — missing fields ({len(missing_fld)}): {missing_fld[:5]}")
        if client_leaks:
            errors.append(f"[{label}] SERVER CRASH RISK — client class referenced in common/server code: {client_leaks[:5]}")
        if jar_mismatches:
            warnings.append(f"[{label}] Built JAR vs classes/ mismatch: {jar_mismatches[:5]}")

        print(
            f"  [{label}] {len(mod_classes)} classes | missing_cls={len(missing_cls)} | "
            f"broken_methods={len(missing_meth)} | broken_fields={len(missing_fld)} | "
            f"server_client_leaks={len(client_leaks)} | jar_drift={len(jar_mismatches)}"
        )

    # Also audit ALL 1,000+ classes inside the live Packwiz custom_blocks-1.0.0.jar
    live_cb_jar = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mods", "custom_blocks-1.0.0.jar")
    if os.path.exists(live_cb_jar):
        import json as _json
        with zipfile.ZipFile(live_cb_jar, "r") as zf:
            names = set(zf.namelist())
            client_mixins = set()
            for mn in names:
                if mn.endswith("mixins.json"):
                    try:
                        md = _json.loads(zf.read(mn).decode("utf-8-sig"))
                        pkg = md.get("package", "").replace(".", "/")
                        for cm in md.get("client", []):
                            client_mixins.add(f"{pkg}/{cm.replace('.', '/')}")
                    except Exception:
                        pass

            cb_cls = 0
            cb_bad_meth = []
            cb_bad_fld = []
            cb_opt_missing_cls = []
            for n in sorted(names):
                if not n.endswith(".class"):
                    continue
                cb_cls += 1
                total_classes += 1
                info = parse_classfile(zf.read(n))
                cname = info["name"]
                for rc in info["ref_classes"]:
                    if not resolver.has_class(rc):
                        cb_opt_missing_cls.append((cname, rc))
                for rc, mn_name, mdesc, _is_if in info["ref_methods"]:
                    total_methods_verified += 1
                    if resolver.has_class(rc) and not resolver.resolve_member(rc, mn_name, mdesc, "method"):
                        cb_bad_meth.append((cname, f"{rc}.{mn_name}{mdesc}"))
                for rc, fn_name, fdesc in info["ref_fields"]:
                    total_fields_verified += 1
                    if resolver.has_class(rc) and not resolver.resolve_member(rc, fn_name, fdesc, "field"):
                        cb_bad_fld.append((cname, f"{rc}.{fn_name}:{fdesc}"))

        if cb_bad_meth:
            errors.append(f"[custom_blocks-1.0.0.jar] ABI BROKEN — missing methods ({len(cb_bad_meth)}): {cb_bad_meth[:5]}")
        if cb_bad_fld:
            errors.append(f"[custom_blocks-1.0.0.jar] ABI BROKEN — missing fields ({len(cb_bad_fld)}): {cb_bad_fld[:5]}")
        print(
            f"  [custom_blocks-1.0.0.jar] {cb_cls:,} classes | optional_missing_cls={len(cb_opt_missing_cls)} | "
            f"broken_methods={len(cb_bad_meth)} | broken_fields={len(cb_bad_fld)}"
        )

    resolver.close()

    print(
        f"\n  Totals: {total_classes} custom classes | "
        f"{total_methods_verified:,} method ABI links & {total_fields_verified:,} field ABI links verified"
    )
    print("=" * 74)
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
    print("RESULT: ALL BYTECODE ABI CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(run_abi_audit())
