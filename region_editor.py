#!/usr/bin/env python3
"""Visual HTML5 + Python Scenario Region & Country Editor for Solar Nations 2 (UE5.7.4 GVAS).

Zero external dependencies: Python stdlib + tools/gvas2.py + tools/earth_geom.json
(+ optional tools/earth_prov_grid.bin for pixel-exact real Earth coastlines & provinces).

Usage:
    python tools/region_editor.py
    python tools/region_editor.py --input scenario.sav --output scenario_edited.sav --port 8765
    python tools/region_editor.py --no-browser
"""
import argparse
import copy
import datetime
import http.server
import json
import math
import os
import re
import socketserver
import struct
import sys
import threading
import uuid
import webbrowser
import zlib
try:
    import winreg
except ImportError:
    winreg = None
from collections import defaultdict, deque
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
MOD_ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import gvas2

FIELD = re.compile(r"^(.*?)_\d+_[0-9A-F]{32}$")
EARTH_RADIUS = 5000.0
MAX_UNDO = 40

# Protected base scenario filenames that may NEVER be overwritten
PROTECTED_FILENAMES = {"scenario.sav", "modern day.sav", "scenario_default.sav"}

# Exact prop tags stripped from cloned Empire templates so new countries start clean
NEW_COUNTRY_STRIP_PROPS = {
    "Relations",
    "EmpireActions",
    "RevoltTimer",
    "Notifications",
    "FactionMissions",
    "TradePolicy",
    "ResourceDeficit",
    "GvtStockpile",
    "LastIncome",
}

FTEXT_PREFIX = struct.pack("<iB", 0, 0) + b"\x01\x00\x00\x00\x00"


# ---------------------------------------------------------------------------
# GVAS helpers
# ---------------------------------------------------------------------------

def ln(n):
    m = FIELD.match(n)
    return m.group(1) if m else n


def get_prop(sn, k):
    for p in sn.get("props", []):
        if p.get("_t") == "prop" and ln(p["name"]) == k:
            return p
    return None


def remove_prop(sn, k):
    props = sn.get("props", [])
    sn["props"] = [p for p in props if not (p.get("_t") == "prop" and ln(p["name"]) == k)]


def get_str(sn, k, default=""):
    p = get_prop(sn, k)
    if not p:
        return default
    v = p["v"]
    return v["v"] if isinstance(v, dict) and "v" in v else default


def set_str(sn, k, val):
    p = get_prop(sn, k)
    if p and isinstance(p["v"], dict):
        p["v"]["v"] = str(val)
        return True
    return False


def get_bool(sn, k, default=False):
    p = get_prop(sn, k)
    if not p:
        return default
    v = p["v"]
    return bool(v["v"]) if isinstance(v, dict) and "v" in v else bool(v)


def set_bool(sn, k, val):
    p = get_prop(sn, k)
    if p and isinstance(p["v"], dict):
        p["v"]["v"] = bool(val)
        return True
    return False


def get_f64(sn, k, default=0.0):
    p = get_prop(sn, k)
    if not p:
        return default
    v = p["v"]
    return float(v["v"]) if isinstance(v, dict) else float(v)


def set_f64(sn, k, val):
    p = get_prop(sn, k)
    if not p:
        return False
    if isinstance(p["v"], dict):
        p["v"]["v"] = float(val)
    else:
        p["v"] = float(val)
    return True


def pop_sum(reg_struct):
    p = get_prop(reg_struct, "PopAges")
    return sum(float(x["v"]) for x in p["v"]["items"]) if p else 0.0


def mp_val(reg_struct):
    return get_f64(reg_struct, "Manpower", 0.0)


def f64_map_to_dict(prop):
    if not prop or prop.get("v", {}).get("_t") != "map":
        return {}
    return {k["v"]: float(v["v"]) for k, v in prop["v"]["items"]}


def set_f64_map_from_dict(prop, data, drop_zeros=False):
    if not prop:
        return
    items = []
    for k, v in data.items():
        if drop_zeros and abs(v) <= 1e-12:
            continue
        items.append([{"_t": "str", "v": k}, {"_t": "f64", "v": float(v)}])
    prop["v"]["items"] = items


def scale_f64_map(prop, weight):
    if not prop:
        return
    for _, v in prop["v"]["items"]:
        v["v"] = float(v["v"]) * weight


def blend_normalized_map(maps_and_weights):
    acc = defaultdict(float)
    w_total = sum(w for _, w in maps_and_weights if w > 0)
    if w_total <= 1e-12:
        n = len(maps_and_weights)
        if n == 0:
            return {}
        for d, _ in maps_and_weights:
            for k, v in d.items():
                acc[k] += v / n
        return dict(acc)
    for d, w in maps_and_weights:
        if w <= 0:
            continue
        for k, v in d.items():
            acc[k] += v * (w / w_total)
    s = sum(acc.values())
    if s > 1e-12:
        return {k: v / s for k, v in acc.items() if v > 1e-9}
    return dict(acc)


def ensure_accepted_culture(emp_struct, culture_key):
    if not culture_key:
        return
    ac_p = get_prop(emp_struct, "AcceptedCulture")
    if ac_p and ac_p["v"].get("_t") == "list":
        cur_lo = {x["v"].lower() for x in ac_p["v"]["items"]}
        if culture_key.lower() not in cur_lo:
            ac_p["v"]["items"].append({"_t": "str", "v": str(culture_key)})


def centroid_location_bytes(prov_ids, geom):
    xs = ys = zs = 0.0
    n = 0
    for pid in prov_ids:
        g = geom.get(str(pid))
        if not g:
            continue
        lat = math.radians(g["lat"])
        lon = math.radians(90.0 - g["lon"])  # Verified SN2 sphere convention
        xs += math.cos(lat) * math.cos(lon)
        ys += math.cos(lat) * math.sin(lon)
        zs += math.sin(lat)
        n += 1
    if n == 0:
        return None
    mag = math.sqrt(xs * xs + ys * ys + zs * zs)
    if mag < 1e-9:
        return None
    scale = EARTH_RADIUS / mag
    return struct.pack("<3d", xs * scale, ys * scale, zs * scale)


def recalc_deposits_from_provs(reg_struct, prov_ids, prov_lookup, fallback_items=None):
    best = {}
    for pid in prov_ids:
        pv = prov_lookup.get(str(pid))
        if not pv:
            continue
        dp = get_prop(pv, "Deposits")
        if not dp:
            continue
        for dk, dv in dp["v"]["items"]:
            dname = dk["v"]
            dval = int(dv["v"])
            if dname not in best or dval > best[dname]:
                best[dname] = dval
    dep_prop = get_prop(reg_struct, "Deposits")
    if dep_prop is None:
        return
    if best:
        dep_prop["v"]["items"] = [
            [{"_t": "str", "v": dk}, {"_t": "i32", "v": int(dv)}]
            for dk, dv in sorted(best.items())
        ]
    elif fallback_items is not None:
        dep_prop["v"]["items"] = copy.deepcopy(fallback_items)


def connected_components(prov_ids, geom):
    pset = {str(p) for p in prov_ids}
    seen = set()
    comps = []
    for p in sorted(pset, key=lambda s: int(s) if s.isdigit() else s):
        if p in seen:
            continue
        stack = [p]
        comp = []
        seen.add(p)
        while stack:
            u = stack.pop()
            comp.append(u)
            for nb in geom.get(u, {}).get("adj", []):
                if nb in pset and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        comps.append(comp)
    return comps


def _prov_dist(p1, p2, geom):
    g1 = geom.get(str(p1))
    g2 = geom.get(str(p2))
    if not g1 or not g2:
        return 0.0
    lat1, lon1 = float(g1["lat"]), float(g1["lon"])
    lat2, lon2 = float(g2["lat"]), float(g2["lon"])
    dlon = lon2 - lon1
    if dlon > 180.0:
        dlon -= 360.0
    elif dlon < -180.0:
        dlon += 360.0
    cos_m = max(math.cos(math.radians(0.5 * (lat1 + lat2))), 0.2)
    return math.hypot(dlon * cos_m, lat2 - lat1)


def partition_provinces_n(prov_ids, n_pieces, geom):
    """Deterministic farthest-point seeding + smallest-first balanced multi-source BFS."""
    ordered = sorted({str(p) for p in prov_ids}, key=lambda s: int(s) if s.isdigit() else s)
    pset = set(ordered)
    if len(ordered) < n_pieces:
        raise ValueError(f"Cannot split {len(ordered)} province(s) into {n_pieces} pieces.")

    # 1. Farthest-point seeding starting from the westernmost/southernmost province
    seeds = [min(ordered, key=lambda pid: (geom.get(pid, {}).get("lat", 0.0), geom.get(pid, {}).get("lon", 0.0)))]
    while len(seeds) < n_pieces:
        best_p = max(
            (p for p in ordered if p not in seeds),
            key=lambda p: min(_prov_dist(p, s, geom) for s in seeds),
        )
        seeds.append(best_p)

    # 2. Smallest-first balanced BFS inside pset
    groups = [[s] for s in seeds]
    owner = {s: i for i, s in enumerate(seeds)}
    queues = [deque([s]) for s in seeds]
    remaining = len(ordered) - len(seeds)

    while remaining > 0:
        progressed = False
        # Always expand the smallest group that still has an unassigned neighbor
        order_idx = sorted(range(n_pieces), key=lambda i: len(groups[i]))
        for gi in order_idx:
            found = False
            while queues[gi] and not found:
                u = queues[gi][0]
                nbs = [nb for nb in geom.get(u, {}).get("adj", []) if nb in pset and nb not in owner]
                if not nbs:
                    queues[gi].popleft()
                    continue
                nbs.sort(key=lambda nb: _prov_dist(nb, seeds[gi], geom))
                pick = nbs[0]
                owner[pick] = gi
                groups[gi].append(pick)
                queues[gi].append(pick)
                remaining -= 1
                found = True
                progressed = True
            if found:
                break
        if not progressed:
            # Assign disconnected island provinces to their nearest seed
            for p in ordered:
                if p not in owner:
                    gi = min(range(n_pieces), key=lambda i: _prov_dist(p, seeds[i], geom))
                    owner[p] = gi
                    groups[gi].append(p)
                    remaining -= 1
            break

    return [sorted(g, key=lambda s: int(s) if s.isdigit() else s) for g in groups]


def fcolor_bgra_to_hex(raw_bytes):
    if isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) >= 3:
        b, g, r = raw_bytes[0], raw_bytes[1], raw_bytes[2]
        return f"#{r:02x}{g:02x}{b:02x}"
    return "#778899"


def hex_to_fcolor_bgra(hex_str):
    s = (hex_str or "#66aa55").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6:
        raise ValueError(f"Invalid hex color: {hex_str!r}")
    r = int(s[0:2], 16)
    g = int(s[2:4], 16)
    b = int(s[4:6], 16)
    return struct.pack("<4B", b, g, r, 255)


def _fstr(text):
    try:
        enc = text.encode("ascii") + b"\x00"
        return struct.pack("<i", len(enc)) + enc
    except UnicodeEncodeError:
        enc = text.encode("utf-16le") + b"\x00\x00"
        return struct.pack("<i", -(len(enc) // 2)) + enc


def make_ftext_bytes(text):
    guid = uuid.uuid4().hex.upper()
    return FTEXT_PREFIX + _fstr(guid) + _fstr(text)


def slugify_key(name, prefix="custom"):
    clean = re.sub(r"[^A-Za-z0-9]+", "", name or "")
    if not clean:
        clean = prefix
    return clean[0].lower() + clean[1:]


def unique_key(base, existing):
    if base not in existing:
        return base
    i = 2
    while f"{base}{i}" in existing:
        i += 1
    return f"{base}{i}"


def region_color_hex(region_key):
    h = 2166136261
    for ch in region_key:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    hue = (h % 360)
    sat = 0.48 + ((h >> 9) % 24) / 100.0
    lit = 0.42 + ((h >> 15) % 18) / 100.0
    return hsl_to_hex(hue, sat, lit)


def hsl_to_hex(h, s, l):
    c = (1.0 - abs(2.0 * l - 1.0)) * s
    x = c * (1.0 - abs(((h / 60.0) % 2.0) - 1.0))
    m = l - c / 2.0
    if h < 60:
        r, g, b = c, x, 0
    elif h < 120:
        r, g, b = x, c, 0
    elif h < 180:
        r, g, b = 0, c, x
    elif h < 240:
        r, g, b = 0, x, c
    elif h < 300:
        r, g, b = x, 0, c
    else:
        r, g, b = c, 0, x
    return f"#{int((r+m)*255):02x}{int((g+m)*255):02x}{int((b+m)*255):02x}"


def _is_mod_workspace():
    return os.path.isfile(os.path.join(MOD_ROOT, "scenario.sav")) or os.path.isdir(os.path.join(MOD_ROOT, "Defines"))


def _read_reg_str(root_key, subkey, value_name):
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(root_key, subkey) as k:
            val, _ = winreg.QueryValueEx(k, value_name)
            return str(val) if val else None
    except OSError:
        return None


def _parse_vdf_library_paths(vdf_path):
    paths = []
    try:
        with open(vdf_path, encoding="utf-8", errors="ignore") as f:
            text = f.read()
        for m in re.finditer(r'"path"\s+"([^"]+)"', text):
            p = m.group(1).replace("\\\\", "\\").strip()
            if p:
                paths.append(p)
    except OSError:
        pass
    return paths


def find_sn2_saved_dirs():
    """Auto-detect Solar Nations 2 Saved directories via relative mod layout, Steam registry, libraryfolders.vdf, and common paths."""
    candidates = []
    # 1. Relative mod layout (<Saved>/Mods/<mod>/tools)
    parent_of_mod = os.path.normpath(os.path.join(MOD_ROOT, ".."))
    rel_saved = os.path.normpath(os.path.join(MOD_ROOT, "..", ".."))
    if os.path.basename(parent_of_mod).lower() == "mods" or os.path.isdir(os.path.join(rel_saved, "Scenarios")):
        candidates.append(rel_saved)

    # 2. Steam roots via registry + common fallbacks
    steam_roots = []
    if winreg is not None:
        for rk, sk, vn in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            val = _read_reg_str(rk, sk, vn)
            if val:
                steam_roots.append(os.path.normpath(val))

    steam_roots.extend([
        r"C:\Games\Steam",
        r"C:\Program Files (x86)\Steam",
        r"C:\Program Files\Steam",
        r"D:\SteamLibrary",
        r"D:\Games\Steam",
        r"D:\Steam",
        r"E:\SteamLibrary",
        r"E:\Steam",
    ])

    lib_roots = []
    seen_libs = set()
    for sr in steam_roots:
        norm = os.path.normpath(sr)
        key = norm.lower()
        if key not in seen_libs:
            seen_libs.add(key)
            lib_roots.append(norm)
        vdf = os.path.join(norm, "steamapps", "libraryfolders.vdf")
        try:
            if os.path.isfile(vdf):
                for lp in _parse_vdf_library_paths(vdf):
                    lnorm = os.path.normpath(lp)
                    lkey = lnorm.lower()
                    if lkey not in seen_libs:
                        seen_libs.add(lkey)
                        lib_roots.append(lnorm)
        except OSError:
            pass

    for lib in lib_roots:
        candidates.append(os.path.join(lib, "steamapps", "common", "Solar Nations 2", "Windows", "twilightModernity", "Saved"))

    out = []
    seen = set()
    for cand in candidates:
        try:
            if not os.path.isdir(cand):
                continue
            real = os.path.realpath(cand).lower()
            if real in seen:
                continue
            seen.add(real)
            out.append(os.path.abspath(cand))
        except OSError:
            continue
    return out


def discover_scenarios():
    """Find available .sav files in current folder, tool folder, mod root (if applicable), and auto-detected SN2 Saved dirs."""
    groups = [
        ("Current Folder", os.getcwd()),
        ("Tool Folder", HERE),
    ]
    if _is_mod_workspace():
        groups.append(("Mod Folder", MOD_ROOT))
    for saved_dir in find_sn2_saved_dirs():
        groups.append(("Saved\\Scenarios", os.path.join(saved_dir, "Scenarios")))
        groups.append(("Saved\\SaveGames", os.path.join(saved_dir, "SaveGames")))

    out = []
    seen = set()
    for label, folder in groups:
        try:
            if not os.path.isdir(folder):
                continue
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for fn in names:
            if not fn.lower().endswith(".sav"):
                continue
            fp = os.path.abspath(os.path.join(folder, fn))
            try:
                if not os.path.isfile(fp):
                    continue
                real = os.path.realpath(fp).lower()
                if real in seen:
                    continue
                seen.add(real)
                sz = os.path.getsize(fp)
            except OSError:
                continue
            out.append({"group": label, "name": fn, "path": fp, "size": sz})
    return out


def pick_initial_scenario(explicit_input=None):
    """Return prioritized candidate .sav paths to try loading on startup."""
    cands = []
    seen = set()

    def _add(p):
        if not p:
            return
        try:
            ap = os.path.abspath(p)
            if not os.path.isfile(ap):
                return
            real = os.path.realpath(ap).lower()
            if real in seen:
                return
            seen.add(real)
            cands.append(ap)
        except OSError:
            pass

    if explicit_input:
        _add(explicit_input)

    if _is_mod_workspace():
        _add(os.path.join(MOD_ROOT, "scenario.sav"))
    _add(os.path.join(HERE, "scenario.sav"))
    _add(os.path.join(os.getcwd(), "scenario.sav"))

    discovered = discover_scenarios()
    for target in ("modern day.sav", "scenario_default.sav"):
        for s in discovered:
            if s["name"].lower() == target:
                _add(s["path"])
    for s in discovered:
        if not s["name"].lower().endswith("_edited.sav"):
            _add(s["path"])
    for s in discovered:
        _add(s["path"])
    return cands


def suggest_safe_output(input_path):
    if not input_path:
        return ""
    abs_in = os.path.abspath(input_path)
    stem, ext = os.path.splitext(os.path.basename(abs_in))
    if stem.lower().endswith("_edited"):
        out_name = f"{stem}{ext or '.sav'}"
    else:
        out_name = f"{stem}_edited{ext or '.sav'}"
    # Write edited copies inside MOD_ROOT (or tool folder in standalone mode) when loading from Saved/Scenarios or Saved/SaveGames
    in_dir = os.path.dirname(abs_in)
    low_dir = in_dir.lower()
    fallback_dir = MOD_ROOT if _is_mod_workspace() else HERE
    if low_dir.endswith("\\scenarios") or low_dir.endswith("\\savegames"):
        out_dir = fallback_dir
    else:
        out_dir = in_dir
    cand = os.path.abspath(os.path.join(out_dir, out_name))
    if os.path.realpath(cand).lower() == os.path.realpath(abs_in).lower() or os.path.basename(cand).lower() in PROTECTED_FILENAMES:
        cand = os.path.abspath(os.path.join(fallback_dir, f"{stem}_edited.sav"))
    return cand


# ---------------------------------------------------------------------------
# Map Geometry: Primary Raster Miller Grid + Edge-Tagged Voronoi Fallback
# ---------------------------------------------------------------------------

def load_raster_grid(grid_path):
    with open(grid_path, "rb") as f:
        blob = f.read()
    if len(blob) < 8 or blob[:4] != b"SN2M":
        raise ValueError(f"Invalid map grid header in {grid_path}")
    w, h = struct.unpack_from("<HH", blob, 4)
    raw = zlib.decompress(blob[8:])
    if len(raw) != w * h * 2:
        raise ValueError(f"Map grid size mismatch: expected {w*h*2}, got {len(raw)}")
    u16 = memoryview(raw).cast("H")
    sum_x = defaultdict(int)
    sum_y = defaultdict(int)
    cnt = defaultdict(int)
    for y in range(h):
        row_off = y * w
        for x in range(w):
            pid = u16[row_off + x]
            if pid != 0:
                sum_x[pid] += x
                sum_y[pid] += y
                cnt[pid] += 1
    centers = {
        str(pid): [round(sum_x[pid] / cnt[pid], 2), round(sum_y[pid] / cnt[pid], 2)]
        for pid in cnt
    }
    return {"mode": "raster", "width": w, "height": h, "rawBytes": raw, "centers": centers}


def _clip_halfplane_tagged(edges, nx, ny, rhs, tag):
    if not edges:
        return []
    out = []
    entry_pt = None
    exit_pt = None
    for x1, y1, x2, y2, etag in edges:
        d1 = x1 * nx + y1 * ny - rhs
        d2 = x2 * nx + y2 * ny - rhs
        in1 = d1 <= 1e-9
        in2 = d2 <= 1e-9
        if in1 and in2:
            out.append((x1, y1, x2, y2, etag))
        elif in1 and not in2:
            t = d1 / (d1 - d2) if abs(d1 - d2) > 1e-12 else 0.0
            ix = x1 + t * (x2 - x1)
            iy = y1 + t * (y2 - y1)
            out.append((x1, y1, ix, iy, etag))
            exit_pt = (ix, iy)
        elif not in1 and in2:
            t = d1 / (d1 - d2) if abs(d1 - d2) > 1e-12 else 0.0
            ix = x1 + t * (x2 - x1)
            iy = y1 + t * (y2 - y1)
            if exit_pt is not None:
                out.append((exit_pt[0], exit_pt[1], ix, iy, tag))
                exit_pt = None
            else:
                entry_pt = (ix, iy)
            out.append((ix, iy, x2, y2, etag))
    if exit_pt is not None and entry_pt is not None:
        out.append((exit_pt[0], exit_pt[1], entry_pt[0], entry_pt[1], tag))
    return out


def _unwrap_dlon(lon_nb, lon0):
    d = lon_nb - lon0
    if d > 180.0:
        d -= 360.0
    elif d < -180.0:
        d += 360.0
    return d


def build_voronoi_fallback(geom, land_prov_ids):
    land_set = {str(pid) for pid in land_prov_ids}
    polys = {}
    tagged_edges = {}
    centers = {}

    for pid in sorted(land_set, key=lambda s: int(s) if s.isdigit() else s):
        g = geom.get(pid)
        if not g:
            continue
        lat0 = float(g["lat"])
        lon0 = float(g["lon"])
        centers[pid] = [round(lon0, 3), round(lat0, 3)]
        cos_lat = max(math.cos(math.radians(lat0)), 0.22)

        nb_local = []
        dists = []
        for nb_id in g.get("adj", []):
            ng = geom.get(str(nb_id))
            if not ng:
                continue
            dx = _unwrap_dlon(float(ng["lon"]), lon0) * cos_lat
            dy = float(ng["lat"]) - lat0
            d = math.hypot(dx, dy)
            if d < 1e-6:
                continue
            nb_local.append((str(nb_id), dx, dy, d))
            dists.append(d)

        dists.sort()
        cap = min(max(dists[min(len(dists) - 1, 2)] * 1.35, 1.8), 6.0) if dists else 3.5

        edges = [
            (-cap, -cap, cap, -cap, "clip"),
            (cap, -cap, cap, cap, "clip"),
            (cap, cap, -cap, cap, "clip"),
            (-cap, cap, -cap, -cap, "clip"),
        ]
        nb_local.sort(key=lambda item: item[3])
        for nb_id, dx, dy, _ in nb_local:
            rhs = 0.5 * (dx * dx + dy * dy)
            edges = _clip_halfplane_tagged(edges, dx, dy, rhs, nb_id)
            if not edges:
                break

        if len(edges) >= 3:
            w_poly = []
            w_edges = []
            for x1, y1, x2, y2, etag in edges:
                la1 = round(max(-82.0, min(82.0, lat0 + y1)), 3)
                lo1 = round(lon0 + x1 / cos_lat, 3)
                la2 = round(max(-82.0, min(82.0, lat0 + y2)), 3)
                lo2 = round(lon0 + x2 / cos_lat, 3)
                w_poly.append([lo1, la1])
                w_edges.append([lo1, la1, lo2, la2, etag if etag in land_set else "clip"])
            polys[pid] = w_poly
            tagged_edges[pid] = w_edges
        else:
            r_lon = 0.5 / cos_lat
            r_lat = 0.5
            pts = [
                [round(lon0 - r_lon, 3), round(lat0 - r_lat, 3)],
                [round(lon0 + r_lon, 3), round(lat0 - r_lat, 3)],
                [round(lon0 + r_lon, 3), round(lat0 + r_lat, 3)],
                [round(lon0 - r_lon, 3), round(lat0 + r_lat, 3)],
            ]
            polys[pid] = pts
            tagged_edges[pid] = [
                [pts[i][0], pts[i][1], pts[(i + 1) % 4][0], pts[(i + 1) % 4][1], "clip"]
                for i in range(4)
            ]

    return {"mode": "voronoi", "polys": polys, "taggedEdges": tagged_edges, "centers": centers}


# ---------------------------------------------------------------------------
# Stateful Editor Engine
# ---------------------------------------------------------------------------

class ScenarioEditorState:
    def __init__(self, input_path=None, output_path=None, geom_path=None, map_grid_path=None):
        self.geom_path = os.path.abspath(geom_path or os.path.join(HERE, "earth_geom.json"))
        self.map_grid_path = os.path.abspath(map_grid_path) if map_grid_path else None
        with open(self.geom_path, encoding="utf-8") as f:
            self.geom = json.load(f)

        self.cached_raster = None
        if self.map_grid_path and os.path.isfile(self.map_grid_path):
            self.cached_raster = load_raster_grid(self.map_grid_path)

        self.lock = threading.RLock()
        self._init_empty_state()
        if input_path:
            self.load_scenario(input_path, output_path)

    def _init_empty_state(self):
        self.loaded = False
        self.input_path = ""
        self.output_path = ""
        self.h = self.pad = self.roots = self.tr = None
        self.top = {}
        self.initial_total_pop = 0.0
        self.initial_total_mp = 0.0
        self.initial_assigned_provs = 0
        self.preexisting_bad_caps = set()
        self.adj_map = {}
        if self.cached_raster is not None:
            self.map_data = self.cached_raster
        else:
            self.map_data = {"mode": "voronoi", "polys": {}, "taggedEdges": [], "centers": {}, "adj": {}}
        self.created_cosmetic_tags = set()
        self.undo_stack = []
        self.redo_stack = []
        self.action_log = []
        self.dirty = False
        self.last_saved = None

    def _require_loaded(self):
        if not self.loaded:
            raise ValueError("No scenario loaded yet. Pick a .sav file or enter a path in the top bar and click Load.")

    def load_scenario(self, input_path, output_path=None):
        with self.lock:
            abs_in = os.path.abspath(input_path)
            if not os.path.isfile(abs_in):
                raise ValueError(f"Scenario file not found: {abs_in}")
            new_out = output_path or suggest_safe_output(abs_in)
            checked_out = self._check_safe_output_path(new_out, input_override=abs_in)

            # Load into locals first so a failed load does not corrupt existing state
            h, pad, roots, tr = gvas2.load(abs_in)
            top = {ln(r["name"]): r for r in roots if r.get("_t") == "prop"}
            if "Regions" not in top or "Empires" not in top or "Planets" not in top:
                raise ValueError(f"'{os.path.basename(abs_in)}' is missing required Regions/Empires/Planets GVAS data.")

            self.input_path = abs_in
            self.output_path = checked_out
            self.h, self.pad, self.roots, self.tr = h, pad, roots, tr
            self._refresh_top()

            self.initial_total_pop = sum(pop_sum(rv) for _, rv in self.top["Regions"]["v"]["items"])
            self.initial_total_mp = sum(mp_val(rv) for _, rv in self.top["Regions"]["v"]["items"])
            land_ids = self._assigned_land_prov_ids()
            self.initial_assigned_provs = len(land_ids)
            reg_keys_lower = {k["v"].lower() for k, _ in self.top["Regions"]["v"]["items"]}
            self.preexisting_bad_caps = {
                k["v"]
                for k, v in self.top["Empires"]["v"]["items"]
                if get_str(v, "CapitalRegion", "None") not in ("", "None")
                and get_str(v, "CapitalRegion", "None").lower() not in reg_keys_lower
            }

            land_set = set(land_ids)
            self.adj_map = {
                pid: [nb for nb in self.geom.get(pid, {}).get("adj", []) if nb in land_set]
                for pid in land_set
            }
            if self.cached_raster is not None:
                self.map_data = self.cached_raster
            else:
                self.map_data = build_voronoi_fallback(self.geom, land_ids)

            self.created_cosmetic_tags = set()
            self.undo_stack = []
            self.redo_stack = []
            self.action_log = []
            self.dirty = False
            self.last_saved = None
            self.loaded = True
            return self.get_init_payload()

    def _check_safe_output_path(self, path, input_override=None):
        in_path = input_override or self.input_path
        if not path:
            raise ValueError("Output path is required.")
        if not os.path.isabs(path):
            base_dir = os.path.dirname(in_path) if in_path else HERE
            path = os.path.join(base_dir, path)
        abs_p = os.path.realpath(os.path.abspath(path))
        if in_path:
            abs_in = os.path.realpath(in_path)
            if abs_p.lower() == abs_in.lower():
                raise ValueError("Refusing to overwrite input file directly. Choose a different output filename (e.g. scenario_edited.sav).")
        bn = os.path.basename(abs_p).lower()
        if bn in PROTECTED_FILENAMES:
            raise ValueError(f"Refusing to overwrite protected scenario '{bn}'. Choose a separate output filename.")
        if abs_p.lower().endswith("\\scenarios\\" + bn) and os.path.isfile(abs_p):
            raise ValueError(f"Refusing to overwrite existing scenario inside Saved\\Scenarios\\ ('{bn}').")
        return os.path.abspath(path)

    def _refresh_top(self):
        self.top = {ln(r["name"]): r for r in self.roots if r.get("_t") == "prop"}

    def _earth_items(self):
        planets = {k["v"].lower(): v for k, v in self.top["Planets"]["v"]["items"]}
        earth = planets.get("earth")
        if not earth:
            raise ValueError("Earth planet entry not found in this save.")
        return get_prop(earth, "Provinces")["v"]["items"]

    def _assigned_land_prov_ids(self):
        reg_keys = {k["v"] for k, _ in self.top["Regions"]["v"]["items"]}
        out = []
        for pk, pv in self._earth_items():
            rg = get_str(pv, "Region", "None")
            if rg in reg_keys:
                out.append(str(pk["v"]))
        return out

    def _reg_index_map(self):
        return {k["v"]: i for i, (k, _) in enumerate(self.top["Regions"]["v"]["items"])}

    def _emp_index_map(self):
        return {k["v"]: i for i, (k, _) in enumerate(self.top["Empires"]["v"]["items"])}

    def _ctag_dict(self):
        return {k["v"]: v for k, v in self.top["CosmeticTags"]["v"]["items"]}

    def _prov_lookup(self):
        return {str(pk["v"]): pv for pk, pv in self._earth_items()}

    def _reg_to_provs(self):
        reg_keys = set(self._reg_index_map().keys())
        m = defaultdict(list)
        for pk, pv in self._earth_items():
            rg = get_str(pv, "Region", "None")
            if rg in reg_keys:
                m[rg].append(str(pk["v"]))
        for k in m:
            m[k].sort(key=lambda s: int(s) if s.isdigit() else s)
        return m

    def _all_cultures(self):
        s = set()
        if self.top.get("Cultures"):
            for k, _ in self.top["Cultures"]["v"]["items"]:
                if k["v"]:
                    s.add(k["v"])
        for _, ev in self.top["Empires"]["v"]["items"]:
            pc = get_str(ev, "PrimaryCulture", "")
            if pc:
                s.add(pc)
        for _, rv in self.top["Regions"]["v"]["items"]:
            cp = get_prop(rv, "Culture")
            if cp:
                for ck, _ in cp["v"]["items"]:
                    if ck["v"]:
                        s.add(ck["v"])
        return sorted(s)

    def _all_flags(self):
        s = set()
        for _, ev in self.top["Empires"]["v"]["items"]:
            fk = get_str(ev, "FlagKey", "")
            if fk:
                s.add(fk)
        for _, ctv in self.top["CosmeticTags"]["v"]["items"]:
            tp = get_prop(ctv, "Tags")
            if tp:
                for _, tv in tp["v"]["items"]:
                    fk = get_str(tv, "Flag", "")
                    if fk:
                        s.add(fk)
        flags_dir = os.path.join(MOD_ROOT, "Flags")
        if os.path.isdir(flags_dir):
            for fn in os.listdir(flags_dir):
                if fn.lower().endswith(".png"):
                    s.add(fn)
        return sorted(s)

    def _empire_color_hex(self, emp_struct, ctags):
        lt = get_str(emp_struct, "LogicTag", "")
        ct = ctags.get(lt)
        if not ct:
            return region_color_hex(lt or get_str(emp_struct, "Name", "emp"))
        tags_p = get_prop(ct, "Tags")
        if not tags_p:
            return region_color_hex(lt)
        default_entry = None
        for k, v in tags_p["v"]["items"]:
            if k["v"] == "default":
                default_entry = v
                break
        if default_entry is None and tags_p["v"]["items"]:
            default_entry = tags_p["v"]["items"][0][1]
        if default_entry:
            cp = get_prop(default_entry, "Color")
            if cp and cp["v"].get("_t") == "raw":
                return fcolor_bgra_to_hex(cp["v"]["b"])
        return region_color_hex(lt)

    def _push_undo(self):
        snap = copy.deepcopy(self.roots)
        self.undo_stack.append((snap, copy.deepcopy(self.action_log), set(self.created_cosmetic_tags)))
        if len(self.undo_stack) > MAX_UNDO:
            self.undo_stack.pop(0)
        self.redo_stack.clear()

    def _log(self, action, details):
        self.action_log.append({
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "action": action,
            "details": details,
        })
        self.dirty = True

    def _pick_replacement_capital(self, empire_key, exclude_region_keys=()):
        excl = set(exclude_region_keys)
        best_key = None
        best_pop = -1.0
        for k_node, rv in self.top["Regions"]["v"]["items"]:
            rk = k_node["v"]
            if rk in excl:
                continue
            if get_str(rv, "Overlord", "").lower() == empire_key.lower():
                p = pop_sum(rv)
                if p > best_pop:
                    best_pop = p
                    best_key = rk
        return best_key or "None"

    def _repoint_refs(self, old_key, new_key):
        old_lo = old_key.lower()
        for _, u in self.top["Units"]["v"]["items"]:
            lp = get_prop(u, "Location")
            if lp and lp["v"]["v"].lower() == old_lo:
                lp["v"]["v"] = new_key
        for _, c in self.top["Characters"]["v"]["items"]:
            lp = get_prop(c, "Location")
            if lp and lp["v"]["v"].lower() == old_lo:
                lp["v"]["v"] = new_key
        for _, ev in self.top["Empires"]["v"]["items"]:
            cp = get_prop(ev, "CapitalRegion")
            if cp and cp["v"]["v"].lower() == old_lo:
                cp["v"]["v"] = new_key

    def _clone_dedicated_ctag(self, emp_key, tpl_lt, display_name, bgra_bytes, flag_key=None):
        ct_items = self.top["CosmeticTags"]["v"]["items"]
        existing_ct = {k["v"] for k, _ in ct_items}
        base_slug = slugify_key(display_name, "customNation")
        new_ct_key = unique_key(base_slug, existing_ct)
        ct_src = next((v for k, v in ct_items if k["v"] == tpl_lt), ct_items[0][1])
        new_ct = copy.deepcopy(ct_src)
        tags_p = get_prop(new_ct, "Tags")
        default_entry = None
        for k, v in tags_p["v"]["items"]:
            if k["v"] == "default":
                default_entry = copy.deepcopy(v)
                break
        if default_entry is None:
            default_entry = copy.deepcopy(tags_p["v"]["items"][0][1])
        if flag_key and str(flag_key).strip():
            set_str(default_entry, "Flag", str(flag_key).strip())
        np = get_prop(default_entry, "Name")
        if np:
            np["v"] = {"_t": "raw", "b": make_ftext_bytes(display_name)}
        cp = get_prop(default_entry, "Color")
        if cp:
            cp["v"] = {"_t": "raw", "b": bgra_bytes}
        tags_p["v"]["items"] = [[{"_t": "str", "v": "default"}, default_entry]]
        set_str(new_ct, "Adjective", display_name)
        for list_k in ("Children", "_Formables"):
            lp = get_prop(new_ct, list_k)
            if lp:
                lp["v"]["items"] = []
        ct_items.append([{"_t": "str", "v": new_ct_key}, new_ct])
        self.created_cosmetic_tags.add(new_ct_key)
        return new_ct_key

    def _delete_country_internal(self, emp_key):
        eidx = self._emp_index_map()
        if emp_key not in eidx:
            raise ValueError(f"Unknown empire: {emp_key}")
        ek_lo = emp_key.lower()

        owned = [rk["v"] for rk, rv in self.top["Regions"]["v"]["items"]
                 if get_str(rv, "Overlord", "").lower() == ek_lo]
        if owned:
            raise ValueError(f"Cannot delete '{emp_key}': still owns {len(owned)} region(s).")

        emp_items = self.top["Empires"]["v"]["items"]
        deleted_struct = emp_items[eidx[emp_key]][1]
        logic_tag = get_str(deleted_struct, "LogicTag", "")

        self.top["Empires"]["v"]["items"] = [pair for pair in emp_items if pair[0]["v"] != emp_key]

        for _, rv in self.top["Regions"]["v"]["items"]:
            if get_str(rv, "Occupier", "").lower() == ek_lo:
                remove_prop(rv, "Occupier")
            if get_str(rv, "OccupationLeader", "").lower() == ek_lo:
                remove_prop(rv, "OccupationLeader")
            inf_p = get_prop(rv, "Influence")
            if inf_p and inf_p["v"].get("_t") == "map":
                inf_p["v"]["items"] = [it for it in inf_p["v"]["items"] if it[0]["v"].lower() != ek_lo]

        for _, ev in self.top["Empires"]["v"]["items"]:
            rel_p = get_prop(ev, "Relations")
            if rel_p and rel_p["v"].get("_t") == "map":
                rel_p["v"]["items"] = [it for it in rel_p["v"]["items"] if it[0]["v"].lower() != ek_lo]
            act_p = get_prop(ev, "EmpireActions")
            if act_p and act_p["v"].get("_t") == "list":
                act_p["v"]["items"] = [it for it in act_p["v"]["items"] if get_str(it, "A", "").lower() != ek_lo]

        org_p = self.top.get("Organization")
        if org_p and org_p["v"].get("_t") == "map":
            new_orgs = []
            for ok, ov in org_p["v"]["items"]:
                mem_p = get_prop(ov, "Members")
                if mem_p and mem_p["v"].get("_t") == "list":
                    mem_p["v"]["items"] = [m for m in mem_p["v"]["items"] if m["v"].lower() != ek_lo]
                    rem_members = [m["v"] for m in mem_p["v"]["items"]]
                else:
                    rem_members = []
                lead_p = get_prop(ov, "Leader")
                if lead_p and lead_p["v"]["v"].lower() == ek_lo:
                    if rem_members:
                        lead_p["v"]["v"] = rem_members[0]
                    else:
                        continue
                if mem_p and not rem_members:
                    continue
                new_orgs.append([ok, ov])
            org_p["v"]["items"] = new_orgs

        wars_p = self.top.get("Wars")
        if wars_p and wars_p["v"].get("_t") == "map":
            new_wars = []
            for wk, wv in wars_p["v"]["items"]:
                att_p = get_prop(wv, "Attackers")
                def_p = get_prop(wv, "Defenders")
                if att_p:
                    att_p["v"]["items"] = [a for a in att_p["v"]["items"] if a["v"].lower() != ek_lo]
                if def_p:
                    def_p["v"]["items"] = [d for d in def_p["v"]["items"] if d["v"].lower() != ek_lo]
                if (att_p and not att_p["v"]["items"]) or (def_p and not def_p["v"]["items"]):
                    continue
                new_wars.append([wk, wv])
            wars_p["v"]["items"] = new_wars

        units_p = self.top.get("Units")
        if units_p and units_p["v"].get("_t") == "map":
            units_p["v"]["items"] = [
                pair for pair in units_p["v"]["items"] if get_str(pair[1], "Empire", "").lower() != ek_lo
            ]

        chars_p = self.top.get("Characters")
        if chars_p and chars_p["v"].get("_t") == "map":
            new_chars = []
            for ck, cv in chars_p["v"]["items"]:
                if get_str(cv, "Controller", "").lower() == ek_lo:
                    continue
                jobs_p = get_prop(cv, "Jobs")
                if jobs_p and jobs_p["v"].get("_t") == "list":
                    jobs_p["v"]["items"] = [
                        j for j in jobs_p["v"]["items"] if get_str(j, "Scope", "").lower() != ek_lo
                    ]
                new_chars.append([ck, cv])
            chars_p["v"]["items"] = new_chars

        sits_p = self.top.get("Situations")
        if sits_p and sits_p["v"].get("_t") == "map":
            for _, sv in sits_p["v"]["items"]:
                se_p = get_prop(sv, "Empires")
                if se_p and se_p["v"].get("_t") == "list":
                    se_p["v"]["items"] = [e for e in se_p["v"]["items"] if e["v"].lower() != ek_lo]

        data_p = self.top.get("Data")
        if data_p and data_p["v"].get("_t") == "struct":
            dc_p = get_prop(data_p["v"], "Countries")
            if dc_p and dc_p["v"].get("_t") == "list":
                dc_p["v"]["items"] = [c for c in dc_p["v"]["items"] if get_str(c, "Tag", "").lower() != ek_lo]

        pc_p = self.top.get("PlayerCountry")
        if pc_p and pc_p["v"].get("v", "").lower() == ek_lo:
            rem_keys = [k["v"] for k, _ in self.top["Empires"]["v"]["items"]]
            pc_p["v"]["v"] = "USA" if "USA" in rem_keys else (rem_keys[0] if rem_keys else "None")

        if logic_tag and (emp_key.startswith("customEmpire_") or logic_tag in self.created_cosmetic_tags):
            still_used = any(get_str(ev, "LogicTag", "") == logic_tag for _, ev in self.top["Empires"]["v"]["items"])
            if not still_used:
                self.top["CosmeticTags"]["v"]["items"] = [
                    pair for pair in self.top["CosmeticTags"]["v"]["items"] if pair[0]["v"] != logic_tag
                ]
                self.created_cosmetic_tags.discard(logic_tag)
        return emp_key

    # --- Payloads ---

    def get_init_payload(self):
        with self.lock:
            if self.map_data["mode"] == "raster":
                geom_payload = {
                    "mode": "raster",
                    "width": self.map_data["width"],
                    "height": self.map_data["height"],
                    "centers": self.map_data["centers"],
                    "adj": self.adj_map,
                }
            else:
                geom_payload = {
                    "mode": "voronoi",
                    "polys": self.map_data["polys"],
                    "taggedEdges": self.map_data["taggedEdges"],
                    "centers": self.map_data["centers"],
                    "adj": self.adj_map,
                }
            return {"geometry": geom_payload, "state": self.get_state_payload()}

    def get_map_grid_bytes(self):
        with self.lock:
            if self.map_data["mode"] != "raster":
                return None, 0, 0
            return self.map_data["rawBytes"], self.map_data["width"], self.map_data["height"]

    def get_state_payload(self):
        with self.lock:
            if not self.loaded:
                return {
                    "loaded": False,
                    "inputPath": "",
                    "outputPath": "",
                    "dirty": False,
                    "lastSaved": None,
                    "canUndo": False,
                    "canRedo": False,
                    "actionCount": 0,
                    "empires": {},
                    "regions": {},
                    "provToReg": {},
                    "provTerrain": {},
                    "cultures": [],
                    "flags": [],
                    "validation": self.validate(),
                }
            reg_items = self.top["Regions"]["v"]["items"]
            emp_items = self.top["Empires"]["v"]["items"]
            ctags = self._ctag_dict()
            r2p = self._reg_to_provs()
            prov_lookup = self._prov_lookup()

            emp_pop = defaultdict(float)
            emp_reg_cnt = defaultdict(int)
            cap_owners = defaultdict(list)
            for ek_node, ev in emp_items:
                ek = ek_node["v"]
                cr = get_str(ev, "CapitalRegion", "None")
                if cr and cr != "None":
                    cap_owners[cr.lower()].append(ek)

            regions_out = {}
            prov_to_reg = {}
            prov_terrain = {}
            for rk_node, rv in reg_items:
                rk = rk_node["v"]
                ov = get_str(rv, "Overlord", "")
                p_list = r2p.get(rk, [])
                pop = pop_sum(rv)
                emp_pop[ov] += pop
                emp_reg_cnt[ov] += 1
                for pid in p_list:
                    prov_to_reg[pid] = rk
                    pv = prov_lookup.get(pid)
                    if pv:
                        prov_terrain[pid] = get_str(pv, "Terrain", "plains")
                deps = []
                dp = get_prop(rv, "Deposits")
                if dp:
                    deps = [[dk["v"], int(dv["v"])] for dk, dv in dp["v"]["items"]]
                cmap = f64_map_to_dict(get_prop(rv, "Culture"))
                maj_c = max(cmap.items(), key=lambda kv: kv[1])[0] if cmap else ""
                is_integrating = get_bool(rv, "Integrating", False)
                former = get_str(rv, "FormerOwner", "None")
                regions_out[rk] = {
                    "key": rk,
                    "name": get_str(rv, "Name", rk),
                    "overlord": ov,
                    "occupier": get_str(rv, "Occupier", ""),
                    "planet": get_str(rv, "Planet", "Earth"),
                    "pop": round(pop, 2),
                    "manpower": round(mp_val(rv), 2),
                    "development": round(get_f64(rv, "Development", 0.0), 4),
                    "education": round(get_f64(rv, "Education", 0.0), 4),
                    "capitalProvince": get_str(rv, "CapitalProvince", ""),
                    "isCapitalOf": cap_owners.get(rk.lower(), []),
                    "isCore": (not is_integrating) and former in ("", "None"),
                    "majorityCulture": maj_c,
                    "components": len(connected_components(p_list, self.geom)) if p_list else 0,
                    "deposits": deps,
                    "provinces": p_list,
                    "color": region_color_hex(rk),
                }

            empires_out = {}
            for ek_node, ev in emp_items:
                ek = ek_node["v"]
                empires_out[ek] = {
                    "key": ek,
                    "name": get_str(ev, "Name", ek),
                    "logicTag": get_str(ev, "LogicTag", ""),
                    "flagKey": get_str(ev, "FlagKey", ""),
                    "capitalRegion": get_str(ev, "CapitalRegion", "None"),
                    "primaryCulture": get_str(ev, "PrimaryCulture", ""),
                    "color": self._empire_color_hex(ev, ctags),
                    "pop": round(emp_pop.get(ek, 0.0), 2),
                    "regionCount": emp_reg_cnt.get(ek, 0),
                }

            return {
                "loaded": True,
                "inputPath": self.input_path,
                "outputPath": self.output_path,
                "dirty": self.dirty,
                "lastSaved": self.last_saved,
                "canUndo": len(self.undo_stack) > 0,
                "canRedo": len(self.redo_stack) > 0,
                "actionCount": len(self.action_log),
                "empires": empires_out,
                "regions": regions_out,
                "provToReg": prov_to_reg,
                "provTerrain": prov_terrain,
                "cultures": self._all_cultures(),
                "flags": self._all_flags(),
                "validation": self.validate(),
            }

    # --- Mutations ---

    def edit_region(self, region_key, name=None, pop_multiplier=None, pop_target=None,
                    scale_manpower=True, development=None, education=None):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            rv = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            self._push_undo()
            changes = {}

            if name is not None and str(name).strip():
                new_name = str(name).strip()
                set_str(rv, "Name", new_name)
                changes["name"] = new_name

            cur_pop = pop_sum(rv)
            mult = None
            if pop_target is not None:
                tgt = float(pop_target)
                if tgt < 0:
                    raise ValueError("Target population cannot be negative.")
                if cur_pop > 1e-6:
                    mult = tgt / cur_pop
                elif tgt > 0:
                    pp = get_prop(rv, "PopAges")
                    if pp and pp["v"]["items"]:
                        per_age = tgt / len(pp["v"]["items"])
                        for x in pp["v"]["items"]:
                            x["v"] = per_age
                        changes["pop_target"] = tgt
            elif pop_multiplier is not None:
                m = float(pop_multiplier)
                if m < 0:
                    raise ValueError("Population multiplier cannot be negative.")
                mult = m

            if mult is not None and abs(mult - 1.0) > 1e-9:
                pp = get_prop(rv, "PopAges")
                if pp:
                    for x in pp["v"]["items"]:
                        x["v"] = float(x["v"]) * mult
                if scale_manpower:
                    mp_p = get_prop(rv, "Manpower")
                    if mp_p:
                        set_f64(rv, "Manpower", mp_val(rv) * mult)
                scale_f64_map(get_prop(rv, "LastConsumes"), mult)
                scale_f64_map(get_prop(rv, "LastProduces"), mult)
                changes["pop_multiplier"] = round(mult, 6)

            if development is not None:
                d = max(0.0, float(development))
                set_f64(rv, "Development", d)
                changes["development"] = d
            if education is not None:
                e = max(0.0, float(education))
                set_f64(rv, "Education", e)
                changes["education"] = e

            self._log("edit_region", {"region": region_key, **changes})
            return {"ok": True, "changes": changes}

    def set_capital(self, region_key):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            eidx = self._emp_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            rv = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            ov = get_str(rv, "Overlord", "")
            if ov not in eidx:
                raise ValueError(f"Region overlord '{ov}' not found in Empires.")
            self._push_undo()
            ev = self.top["Empires"]["v"]["items"][eidx[ov]][1]
            set_str(ev, "CapitalRegion", region_key)
            rname = get_str(rv, "Name", region_key)
            set_str(ev, "Capital", slugify_key(rname, "capital"))
            self._log("set_capital", {"empire": ov, "region": region_key, "capital_name": rname})
            return {"ok": True, "empire": ov, "capital_region": region_key}

    def make_core(self, region_key):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            rv = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            ov = get_str(rv, "Overlord", "")
            self._push_undo()
            # Update whichever integration/core fields exist on this region struct
            if get_prop(rv, "Integrating"):
                set_bool(rv, "Integrating", False)
            if get_prop(rv, "IntegrationTimer"):
                set_f64(rv, "IntegrationTimer", 0.0)
            for fk in ("FormerOwner", "FormerOwnerCosmeticTag", "CivilWarIntegratedOwner"):
                if get_prop(rv, fk):
                    set_str(rv, fk, "None")
            if get_prop(rv, "OccupationProgress"):
                set_f64(rv, "OccupationProgress", 0.0)
            remove_prop(rv, "Occupier")
            remove_prop(rv, "OccupationLeader")
            inf_p = get_prop(rv, "Influence")
            if inf_p and ov:
                set_f64_map_from_dict(inf_p, {ov.lower(): 1.0})
            self._log("make_core", {"region": region_key, "overlord": ov})
            return {"ok": True, "region": region_key}

    def set_region_culture(self, region_key, culture_key, share=1.0):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            ck = (culture_key or "").strip()
            if not ck:
                raise ValueError("Culture key is required.")
            sh = float(share)
            if not (0.5 <= sh <= 1.0):
                raise ValueError("Majority culture share must be between 0.5 and 1.0.")
            rv = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            cp = get_prop(rv, "Culture")
            if not cp:
                raise ValueError("Region has no Culture map property.")
            self._push_undo()
            if sh >= 0.9999:
                new_map = {ck: 1.0}
            else:
                cur = f64_map_to_dict(cp)
                others = {k: v for k, v in cur.items() if k.lower() != ck.lower() and v > 0}
                os_sum = sum(others.values())
                if os_sum <= 1e-9:
                    new_map = {ck: 1.0}
                else:
                    rem = 1.0 - sh
                    new_map = {ck: sh}
                    for k, v in others.items():
                        new_map[k] = v / os_sum * rem
            set_f64_map_from_dict(cp, new_map)
            self._log("set_region_culture", {"region": region_key, "culture": ck, "share": round(sh, 4)})
            return {"ok": True, "region": region_key, "culture": ck, "share": round(sh, 4)}

    def edit_country(self, emp_key, name=None, color_hex=None, flag_key=None, primary_culture=None):
        with self.lock:
            self._require_loaded()
            eidx = self._emp_index_map()
            if emp_key not in eidx:
                raise ValueError(f"Unknown empire: {emp_key}")
            ev = self.top["Empires"]["v"]["items"][eidx[emp_key]][1]
            cur_name = get_str(ev, "Name", emp_key)
            cur_lt = get_str(ev, "LogicTag", "")
            new_name = str(name).strip() if name is not None and str(name).strip() else cur_name
            bgra_bytes = hex_to_fcolor_bgra(color_hex) if color_hex else None
            new_flag = str(flag_key).strip() if flag_key is not None and str(flag_key).strip() else None
            new_cult = str(primary_culture).strip() if primary_culture is not None and str(primary_culture).strip() else None

            self._push_undo()
            set_str(ev, "Name", new_name)
            if new_flag:
                set_str(ev, "FlagKey", new_flag)
            if new_cult:
                set_str(ev, "PrimaryCulture", new_cult)
                ensure_accepted_culture(ev, new_cult)

            shared = any(
                k["v"] != emp_key and get_str(other, "LogicTag", "") == cur_lt
                for k, other in self.top["Empires"]["v"]["items"]
            )
            if shared or not cur_lt or cur_lt not in self._ctag_dict():
                if bgra_bytes is None:
                    cur_hex = self._empire_color_hex(ev, self._ctag_dict())
                    bgra_bytes = hex_to_fcolor_bgra(cur_hex)
                new_lt = self._clone_dedicated_ctag(emp_key, cur_lt, new_name, bgra_bytes, new_flag)
                set_str(ev, "LogicTag", new_lt)
            else:
                ct = self._ctag_dict()[cur_lt]
                tags_p = get_prop(ct, "Tags")
                if tags_p and tags_p["v"]["items"]:
                    def_entry = next((v for k, v in tags_p["v"]["items"] if k["v"] == "default"), tags_p["v"]["items"][0][1])
                    np = get_prop(def_entry, "Name")
                    if np:
                        np["v"] = {"_t": "raw", "b": make_ftext_bytes(new_name)}
                    if bgra_bytes is not None:
                        cp = get_prop(def_entry, "Color")
                        if cp:
                            cp["v"] = {"_t": "raw", "b": bgra_bytes}
                    if new_flag:
                        set_str(def_entry, "Flag", new_flag)

            self._log("edit_country", {
                "empire": emp_key, "name": new_name, "color": color_hex,
                "flag": new_flag, "primary_culture": new_cult,
            })
            return {"ok": True, "empire_key": emp_key, "name": new_name}

    def annex_country(self, source_emp_key, target_emp_key, delete_empty_source=False):
        with self.lock:
            self._require_loaded()
            eidx = self._emp_index_map()
            if source_emp_key not in eidx:
                raise ValueError(f"Unknown source empire: {source_emp_key}")
            if target_emp_key not in eidx:
                raise ValueError(f"Unknown target empire: {target_emp_key}")
            if source_emp_key == target_emp_key:
                raise ValueError("Source and target country must be different.")

            src_lo = source_emp_key.lower()
            moved = []
            self._push_undo()
            for rk_node, rv in self.top["Regions"]["v"]["items"]:
                if get_str(rv, "Overlord", "").lower() == src_lo:
                    set_str(rv, "Overlord", target_emp_key)
                    remove_prop(rv, "Occupier")
                    inf_p = get_prop(rv, "Influence")
                    if inf_p:
                        set_f64_map_from_dict(inf_p, {target_emp_key.lower(): 1.0})
                    moved.append(rk_node["v"])

            # Update CapitalRegion pointers
            src_emp = self.top["Empires"]["v"]["items"][eidx[source_emp_key]][1]
            tgt_emp = self.top["Empires"]["v"]["items"][eidx[target_emp_key]][1]
            set_str(src_emp, "CapitalRegion", "None")
            reg_lower = {k["v"].lower() for k, _ in self.top["Regions"]["v"]["items"]}
            tgt_cap = get_str(tgt_emp, "CapitalRegion", "None")
            if (tgt_cap in ("", "None") or tgt_cap.lower() not in reg_lower) and moved:
                set_str(tgt_emp, "CapitalRegion", moved[0])

            deleted_src = False
            if delete_empty_source:
                self._delete_country_internal(source_emp_key)
                deleted_src = True

            self._log("annex_country", {
                "from": source_emp_key, "to": target_emp_key,
                "regions_moved": len(moved), "deleted_source": deleted_src,
            })
            return {"ok": True, "moved": moved, "deleted_source": deleted_src}

    def delete_country(self, emp_key):
        with self.lock:
            self._require_loaded()
            eidx = self._emp_index_map()
            if emp_key not in eidx:
                raise ValueError(f"Unknown empire: {emp_key}")
            ek_lo = emp_key.lower()
            owned = sum(1 for _, rv in self.top["Regions"]["v"]["items"] if get_str(rv, "Overlord", "").lower() == ek_lo)
            if owned > 0:
                raise ValueError(f"Cannot delete '{emp_key}': still owns {owned} region(s). Reassign or merge them first.")
            self._push_undo()
            self._delete_country_internal(emp_key)
            self._log("delete_country", {"empire_key": emp_key})
            return {"ok": True, "deleted": emp_key}

    def purge_empty_countries(self):
        with self.lock:
            self._require_loaded()
            used_lo = {get_str(rv, "Overlord", "").lower() for _, rv in self.top["Regions"]["v"]["items"]}
            empty_keys = [k["v"] for k, _ in self.top["Empires"]["v"]["items"] if k["v"].lower() not in used_lo]
            if not empty_keys:
                return {"ok": True, "deleted": []}
            self._push_undo()
            deleted = []
            for ek in empty_keys:
                self._delete_country_internal(ek)
                deleted.append(ek)
            self._log("purge_empty_countries", {"deleted": deleted, "count": len(deleted)})
            return {"ok": True, "deleted": deleted}

    def change_overlord(self, region_key, new_overlord_key):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            eidx = self._emp_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            if new_overlord_key not in eidx:
                raise ValueError(f"Unknown empire: {new_overlord_key}")
            rv = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            old_ov = get_str(rv, "Overlord", "")
            if old_ov == new_overlord_key:
                return {"ok": True, "changed": False}

            self._push_undo()
            set_str(rv, "Overlord", new_overlord_key)
            remove_prop(rv, "Occupier")
            inf_p = get_prop(rv, "Influence")
            if inf_p:
                set_f64_map_from_dict(inf_p, {new_overlord_key.lower(): 1.0})

            reassigned_cap = None
            if old_ov in eidx:
                old_emp = self.top["Empires"]["v"]["items"][eidx[old_ov]][1]
                if get_str(old_emp, "CapitalRegion", "").lower() == region_key.lower():
                    new_cap = self._pick_replacement_capital(old_ov, exclude_region_keys=[region_key])
                    set_str(old_emp, "CapitalRegion", new_cap)
                    reassigned_cap = new_cap

            new_emp = self.top["Empires"]["v"]["items"][eidx[new_overlord_key]][1]
            cur_new_cap = get_str(new_emp, "CapitalRegion", "None")
            if cur_new_cap in ("", "None") or cur_new_cap.lower() not in {k.lower() for k in ridx}:
                set_str(new_emp, "CapitalRegion", region_key)

            self._log("change_overlord", {
                "region": region_key, "from": old_ov, "to": new_overlord_key,
                "old_empire_new_capital": reassigned_cap,
            })
            return {"ok": True, "changed": True, "old_empire_new_capital": reassigned_cap}

    def split_region(self, source_region_key, province_ids, new_name, weight_pop=None, new_key=None):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            if source_region_key not in ridx:
                raise ValueError(f"Unknown source region: {source_region_key}")
            r2p = self._reg_to_provs()
            src_provs = set(r2p.get(source_region_key, []))
            move_set = {str(p) for p in province_ids}
            if not move_set:
                raise ValueError("Select at least 1 province to split off.")
            if not move_set.issubset(src_provs):
                raise ValueError("All selected provinces must belong to the source region.")
            keep_set = src_provs - move_set
            if not keep_set:
                raise ValueError("Cannot split off all provinces; leave at least 1 province in the source region.")

            clean_name = (new_name or "").strip()
            if not clean_name:
                raise ValueError("Provide a name for the new split region.")

            w_new = float(weight_pop) if weight_pop is not None else (len(move_set) / len(src_provs))
            if not (0.0 < w_new < 1.0):
                raise ValueError("Population weight must be strictly between 0 and 1.")
            w_keep = 1.0 - w_new

            existing_keys = set(ridx.keys())
            if new_key:
                child_key = unique_key(re.sub(r"[^A-Za-z0-9_]", "", new_key), existing_keys)
            else:
                ov = get_str(self.top["Regions"]["v"]["items"][ridx[source_region_key]][1], "Overlord", "reg")
                base = f"{slugify_key(ov, 'reg')}Eco{slugify_key(clean_name, 'Split')}"
                child_key = unique_key(base, existing_keys)

            self._push_undo()
            prov_lookup = self._prov_lookup()
            src_struct = self.top["Regions"]["v"]["items"][ridx[source_region_key]][1]
            fallback_deps = copy.deepcopy(get_prop(src_struct, "Deposits")["v"]["items"]) if get_prop(src_struct, "Deposits") else []

            kept = copy.deepcopy(src_struct)
            child = copy.deepcopy(src_struct)
            set_str(child, "Name", clean_name)

            for target, w in ((kept, w_keep), (child, w_new)):
                pp = get_prop(target, "PopAges")
                if pp:
                    for x in pp["v"]["items"]:
                        x["v"] = float(x["v"]) * w
                if get_prop(target, "Manpower"):
                    set_f64(target, "Manpower", mp_val(target) * w)
                scale_f64_map(get_prop(target, "LastConsumes"), w)
                scale_f64_map(get_prop(target, "LastProduces"), w)

            keep_sorted = sorted(keep_set, key=lambda s: int(s) if s.isdigit() else s)
            move_sorted = sorted(move_set, key=lambda s: int(s) if s.isdigit() else s)
            recalc_deposits_from_provs(kept, keep_sorted, prov_lookup, fallback_deps)
            recalc_deposits_from_provs(child, move_sorted, prov_lookup, fallback_deps)

            if get_str(kept, "CapitalProvince", "") not in keep_set:
                set_str(kept, "CapitalProvince", keep_sorted[0])
            set_str(child, "CapitalProvince", move_sorted[0])

            new_loc = centroid_location_bytes(move_sorted, self.geom)
            if get_prop(child, "Location") and new_loc is not None:
                get_prop(child, "Location")["v"]["b"] = new_loc
            if get_prop(child, "Projects"):
                get_prop(child, "Projects")["v"]["items"] = []

            for pid in move_sorted:
                set_str(prov_lookup[pid], "Region", child_key)

            self.top["Regions"]["v"]["items"][ridx[source_region_key]][1] = kept
            self.top["Regions"]["v"]["items"].append([{"_t": "str", "v": child_key}, child])

            self._log("split_region", {
                "source": source_region_key, "new_key": child_key,
                "new_name": clean_name, "provinces": move_sorted, "weight_pop": round(w_new, 4),
            })
            return {
                "ok": True, "new_key": child_key,
                "keep_components": len(connected_components(keep_sorted, self.geom)),
                "new_components": len(connected_components(move_sorted, self.geom)),
            }

    def auto_split_region(self, region_key, n_pieces):
        with self.lock:
            self._require_loaded()
            n = int(n_pieces)
            if not (2 <= n <= 12):
                raise ValueError("Auto-Split N must be between 2 and 12.")
            ridx = self._reg_index_map()
            if region_key not in ridx:
                raise ValueError(f"Unknown region: {region_key}")
            r2p = self._reg_to_provs()
            src_provs = r2p.get(region_key, [])
            if len(src_provs) < max(4, n):
                raise ValueError(f"Region needs at least {max(4, n)} provinces to auto-split into {n} pieces (has {len(src_provs)}).")

            groups = partition_provinces_n(src_provs, n, self.geom)
            src_total = float(len(src_provs))

            self._push_undo()
            prov_lookup = self._prov_lookup()
            src_struct = self.top["Regions"]["v"]["items"][ridx[region_key]][1]
            base_name = get_str(src_struct, "Name", region_key)
            ov = get_str(src_struct, "Overlord", "reg")
            fallback_deps = copy.deepcopy(get_prop(src_struct, "Deposits")["v"]["items"]) if get_prop(src_struct, "Deposits") else []
            existing_keys = set(ridx.keys())
            new_keys = []

            for i, g_provs in enumerate(groups):
                w = len(g_provs) / src_total
                target = copy.deepcopy(src_struct)
                pp = get_prop(target, "PopAges")
                if pp:
                    for x in pp["v"]["items"]:
                        x["v"] = float(x["v"]) * w
                if get_prop(target, "Manpower"):
                    set_f64(target, "Manpower", mp_val(target) * w)
                scale_f64_map(get_prop(target, "LastConsumes"), w)
                scale_f64_map(get_prop(target, "LastProduces"), w)

                recalc_deposits_from_provs(target, g_provs, prov_lookup, fallback_deps)
                if get_str(target, "CapitalProvince", "") not in g_provs:
                    set_str(target, "CapitalProvince", g_provs[0])
                nloc = centroid_location_bytes(g_provs, self.geom)
                if get_prop(target, "Location") and nloc is not None:
                    get_prop(target, "Location")["v"]["b"] = nloc

                if i == 0:
                    set_str(target, "Name", f"{base_name} 1")
                    for pid in g_provs:
                        set_str(prov_lookup[pid], "Region", region_key)
                    self.top["Regions"]["v"]["items"][ridx[region_key]][1] = target
                    new_keys.append(region_key)
                else:
                    child_name = f"{base_name} {i + 1}"
                    ckey = unique_key(f"{slugify_key(ov, 'reg')}Eco{slugify_key(base_name, 'Part')}{i + 1}", existing_keys)
                    existing_keys.add(ckey)
                    set_str(target, "Name", child_name)
                    if get_prop(target, "Projects"):
                        get_prop(target, "Projects")["v"]["items"] = []
                    for pid in g_provs:
                        set_str(prov_lookup[pid], "Region", ckey)
                    self.top["Regions"]["v"]["items"].append([{"_t": "str", "v": ckey}, target])
                    new_keys.append(ckey)

            self._log("auto_split_region", {"source": region_key, "pieces": n, "keys": new_keys})
            return {"ok": True, "keys": new_keys, "sizes": [len(g) for g in groups]}

    def merge_regions(self, region_keys, merged_name=None):
        with self.lock:
            self._require_loaded()
            keys = list(dict.fromkeys(region_keys))
            if len(keys) < 2:
                raise ValueError("Select at least 2 regions to merge.")
            ridx = self._reg_index_map()
            eidx = self._emp_index_map()
            for rk in keys:
                if rk not in ridx:
                    raise ValueError(f"Unknown region: {rk}")

            reg_items = self.top["Regions"]["v"]["items"]
            overlords = {get_str(reg_items[ridx[rk]][1], "Overlord", "") for rk in keys}
            if len(overlords) > 1:
                raise ValueError(f"All regions to merge must belong to the same country (got {sorted(overlords)}).")
            ov = next(iter(overlords))

            cap_rk = ""
            if ov in eidx:
                cap_rk = get_str(self.top["Empires"]["v"]["items"][eidx[ov]][1], "CapitalRegion", "").lower()
            survivor_key = next((rk for rk in keys if rk.lower() == cap_rk), None)
            if not survivor_key:
                survivor_key = max(keys, key=lambda rk: pop_sum(reg_items[ridx[rk]][1]))
            absorbed_keys = [rk for rk in keys if rk != survivor_key]

            self._push_undo()
            r2p = self._reg_to_provs()
            prov_lookup = self._prov_lookup()
            structs = [reg_items[ridx[rk]][1] for rk in keys]
            pops = [pop_sum(st) for st in structs]
            survivor = copy.deepcopy(reg_items[ridx[survivor_key]][1])

            if merged_name and str(merged_name).strip():
                set_str(survivor, "Name", str(merged_name).strip())

            pop_prop = get_prop(survivor, "PopAges")
            if pop_prop:
                n_ages = len(pop_prop["v"]["items"])
                acc_ages = [0.0] * n_ages
                for st in structs:
                    sp = get_prop(st, "PopAges")
                    if sp:
                        for i, x in enumerate(sp["v"]["items"][:n_ages]):
                            acc_ages[i] += float(x["v"])
                pop_prop["v"]["items"] = [{"_t": "f64", "v": v} for v in acc_ages]

            set_f64(survivor, "Manpower", sum(mp_val(st) for st in structs))

            for map_k in ("LastConsumes", "LastProduces"):
                acc = defaultdict(float)
                for st in structs:
                    for mk, mv in f64_map_to_dict(get_prop(st, map_k)).items():
                        acc[mk] += mv
                mp = get_prop(survivor, map_k)
                if mp:
                    set_f64_map_from_dict(mp, acc)

            w_tot = sum(pops)
            for sk in ("Development", "Education", "Corrupton"):
                if get_prop(survivor, sk):
                    if w_tot > 1e-6:
                        val = sum(get_f64(st, sk, 0.0) * p for st, p in zip(structs, pops)) / w_tot
                    else:
                        val = sum(get_f64(st, sk, 0.0) for st in structs) / len(structs)
                    set_f64(survivor, sk, val)

            for map_k in ("Industry", "Culture", "Religion", "PoliticalPower", "JobPerc"):
                mp = get_prop(survivor, map_k)
                if mp:
                    pairs = [(f64_map_to_dict(get_prop(st, map_k)), p) for st, p in zip(structs, pops)]
                    set_f64_map_from_dict(mp, blend_normalized_map(pairs))

            proj_p = get_prop(survivor, "Projects")
            if proj_p is not None:
                merged_projs = {}
                proj_order = []
                for st in structs:
                    sp = get_prop(st, "Projects")
                    if not sp:
                        continue
                    for item in sp["v"]["items"]:
                        pkey = get_str(item, "Key", "")
                        if not pkey:
                            continue
                        lp = get_prop(item, "Level")
                        lvl = int(lp["v"]["v"]) if lp else 1
                        if pkey not in merged_projs:
                            merged_projs[pkey] = copy.deepcopy(item)
                            proj_order.append(pkey)
                        else:
                            cur_lp = get_prop(merged_projs[pkey], "Level")
                            if cur_lp:
                                cur_lp["v"]["v"] = int(cur_lp["v"]["v"]) + lvl
                proj_p["v"]["items"] = [merged_projs[pk] for pk in proj_order]

            all_provs = []
            for rk in keys:
                all_provs.extend(r2p.get(rk, []))
            all_provs = sorted(set(all_provs), key=lambda s: int(s) if s.isdigit() else s)
            fallback_deps = copy.deepcopy(get_prop(survivor, "Deposits")["v"]["items"]) if get_prop(survivor, "Deposits") else []
            recalc_deposits_from_provs(survivor, all_provs, prov_lookup, fallback_deps)
            if get_str(survivor, "CapitalProvince", "") not in all_provs and all_provs:
                set_str(survivor, "CapitalProvince", all_provs[0])
            new_loc = centroid_location_bytes(all_provs, self.geom)
            if get_prop(survivor, "Location") and new_loc is not None:
                get_prop(survivor, "Location")["v"]["b"] = new_loc

            for pid in all_provs:
                set_str(prov_lookup[pid], "Region", survivor_key)
            for ak in absorbed_keys:
                self._repoint_refs(ak, survivor_key)

            reg_items[ridx[survivor_key]][1] = survivor
            absorbed_set = set(absorbed_keys)
            self.top["Regions"]["v"]["items"] = [
                pair for pair in reg_items if pair[0]["v"] not in absorbed_set
            ]

            self._log("merge_regions", {
                "survivor": survivor_key, "absorbed": absorbed_keys,
                "name": get_str(survivor, "Name", survivor_key),
            })
            return {"ok": True, "survivor": survivor_key, "absorbed": absorbed_keys}

    def move_provinces(self, province_ids, target_region_key, cross_border_confirmed=False):
        with self.lock:
            self._require_loaded()
            ridx = self._reg_index_map()
            if target_region_key not in ridx:
                raise ValueError(f"Unknown target region: {target_region_key}")
            prov_lookup = self._prov_lookup()
            r2p = self._reg_to_provs()
            reg_items = self.top["Regions"]["v"]["items"]
            tgt_struct = reg_items[ridx[target_region_key]][1]
            tgt_ov = get_str(tgt_struct, "Overlord", "")

            by_src = defaultdict(list)
            for pid_raw in province_ids:
                pid = str(pid_raw)
                if pid not in prov_lookup:
                    raise ValueError(f"Unknown Earth province: {pid}")
                cur_reg = get_str(prov_lookup[pid], "Region", "")
                if cur_reg == target_region_key:
                    continue
                if cur_reg not in ridx:
                    raise ValueError(f"Province {pid} does not belong to an active region ({cur_reg!r}).")
                by_src[cur_reg].append(pid)

            if not by_src:
                raise ValueError("All selected provinces are already in the target region.")

            cross_sources = []
            for src_rk, moved in by_src.items():
                src_total = len(r2p.get(src_rk, []))
                if len(moved) >= src_total:
                    raise ValueError(
                        f"Cannot move all {src_total} province(s) out of '{get_str(reg_items[ridx[src_rk]][1], 'Name', src_rk)}' "
                        "(would create an empty region). Use Change Overlord or Merge instead."
                    )
                if get_str(reg_items[ridx[src_rk]][1], "Overlord", "") != tgt_ov:
                    cross_sources.append(src_rk)

            if cross_sources and not cross_border_confirmed:
                raise ValueError(
                    "CROSS_BORDER_CONFIRM: Moving provinces across country borders affects "
                    f"{len(cross_sources)} foreign region(s). Confirm cross-border transfer to proceed."
                )

            self._push_undo()
            tgt_pop_before = pop_sum(tgt_struct)
            tgt_blend_pairs = {k: [(f64_map_to_dict(get_prop(tgt_struct, k)), tgt_pop_before)]
                               for k in ("Industry", "Culture", "Religion", "PoliticalPower")}
            tgt_scalar_acc = {k: get_f64(tgt_struct, k, 0.0) * tgt_pop_before
                              for k in ("Development", "Education", "Corrupton")}
            added_pop = 0.0
            added_mp = 0.0
            added_flows = {k: defaultdict(float) for k in ("LastConsumes", "LastProduces")}

            tgt_pop_prop = get_prop(tgt_struct, "PopAges")
            n_ages = len(tgt_pop_prop["v"]["items"]) if tgt_pop_prop else 0
            added_ages = [0.0] * n_ages
            tgt_fallback_deps = copy.deepcopy(get_prop(tgt_struct, "Deposits")["v"]["items"]) if get_prop(tgt_struct, "Deposits") else []

            for src_rk, moved in by_src.items():
                src_struct = reg_items[ridx[src_rk]][1]
                src_provs = r2p[src_rk]
                frac = len(moved) / len(src_provs)
                keep_frac = 1.0 - frac
                src_pop = pop_sum(src_struct)
                chunk_pop = src_pop * frac
                added_pop += chunk_pop
                added_mp += mp_val(src_struct) * frac

                spp = get_prop(src_struct, "PopAges")
                if spp:
                    for i, x in enumerate(spp["v"]["items"][:n_ages]):
                        v = float(x["v"])
                        added_ages[i] += v * frac
                        x["v"] = v * keep_frac

                set_f64(src_struct, "Manpower", mp_val(src_struct) * keep_frac)

                for fk in ("LastConsumes", "LastProduces"):
                    fp = get_prop(src_struct, fk)
                    if fp:
                        for dk, dv in fp["v"]["items"]:
                            v = float(dv["v"])
                            added_flows[fk][dk["v"]] += v * frac
                            dv["v"] = v * keep_frac

                for mk in ("Industry", "Culture", "Religion", "PoliticalPower"):
                    tgt_blend_pairs[mk].append((f64_map_to_dict(get_prop(src_struct, mk)), chunk_pop))
                for sk in ("Development", "Education", "Corrupton"):
                    tgt_scalar_acc[sk] += get_f64(src_struct, sk, 0.0) * chunk_pop

                for pid in moved:
                    set_str(prov_lookup[pid], "Region", target_region_key)

                rem_provs = sorted(set(src_provs) - set(moved), key=lambda s: int(s) if s.isdigit() else s)
                src_fb = copy.deepcopy(get_prop(src_struct, "Deposits")["v"]["items"]) if get_prop(src_struct, "Deposits") else []
                recalc_deposits_from_provs(src_struct, rem_provs, prov_lookup, src_fb)
                if get_str(src_struct, "CapitalProvince", "") not in rem_provs:
                    set_str(src_struct, "CapitalProvince", rem_provs[0])
                new_loc = centroid_location_bytes(rem_provs, self.geom)
                if get_prop(src_struct, "Location") and new_loc is not None:
                    get_prop(src_struct, "Location")["v"]["b"] = new_loc

            if tgt_pop_prop:
                for i in range(n_ages):
                    tgt_pop_prop["v"]["items"][i]["v"] = float(tgt_pop_prop["v"]["items"][i]["v"]) + added_ages[i]
            set_f64(tgt_struct, "Manpower", mp_val(tgt_struct) + added_mp)
            for fk in ("LastConsumes", "LastProduces"):
                fp = get_prop(tgt_struct, fk)
                if fp:
                    cur = f64_map_to_dict(fp)
                    for dk, dv in added_flows[fk].items():
                        cur[dk] = cur.get(dk, 0.0) + dv
                    set_f64_map_from_dict(fp, cur)
            new_tot_pop = tgt_pop_before + added_pop
            if new_tot_pop > 1e-6:
                for sk in ("Development", "Education", "Corrupton"):
                    if get_prop(tgt_struct, sk):
                        set_f64(tgt_struct, sk, tgt_scalar_acc[sk] / new_tot_pop)
            for mk in ("Industry", "Culture", "Religion", "PoliticalPower"):
                mp = get_prop(tgt_struct, mk)
                if mp:
                    set_f64_map_from_dict(mp, blend_normalized_map(tgt_blend_pairs[mk]))

            tgt_all = sorted(
                set(r2p.get(target_region_key, [])) | {str(p) for mv in by_src.values() for p in mv},
                key=lambda s: int(s) if s.isdigit() else s,
            )
            recalc_deposits_from_provs(tgt_struct, tgt_all, prov_lookup, tgt_fallback_deps)
            new_tloc = centroid_location_bytes(tgt_all, self.geom)
            if get_prop(tgt_struct, "Location") and new_tloc is not None:
                get_prop(tgt_struct, "Location")["v"]["b"] = new_tloc

            moved_flat = sorted({p for mv in by_src.values() for p in mv}, key=lambda s: int(s) if s.isdigit() else s)
            self._log("move_provinces", {
                "target": target_region_key, "provinces": moved_flat,
                "sources": list(by_src.keys()), "cross_border": bool(cross_sources),
            })
            return {"ok": True, "moved_count": len(moved_flat), "cross_border": bool(cross_sources)}

    def create_country(self, name, color_hex, template_empire_key,
                       region_keys=None, province_ids=None, split_name=None,
                       flag_key=None, primary_culture=None):
        with self.lock:
            self._require_loaded()
            clean_name = (name or "").strip()
            if not clean_name:
                raise ValueError("Country name is required.")
            bgra_bytes = hex_to_fcolor_bgra(color_hex)

            eidx = self._emp_index_map()
            if template_empire_key not in eidx:
                raise ValueError(f"Unknown template empire: {template_empire_key}")

            reg_list = list(dict.fromkeys(region_keys or []))
            prov_list = [str(p) for p in (province_ids or [])]
            if not reg_list and not prov_list:
                raise ValueError("Select at least 1 region or 1 province to assign to the new country.")

            ridx = self._reg_index_map()
            r2p = self._reg_to_provs()
            prov_lookup = self._prov_lookup()

            if reg_list:
                for rk in reg_list:
                    if rk not in ridx:
                        raise ValueError(f"Unknown region: {rk}")
                assigned_mode = "regions"
            else:
                src_regs = {get_str(prov_lookup[pid], "Region", "") for pid in prov_list if pid in prov_lookup}
                if len(src_regs) != 1:
                    raise ValueError("When creating a country from provinces, select provinces from 1 single region.")
                src_rk = next(iter(src_regs))
                if src_rk not in ridx:
                    raise ValueError(f"Invalid source region for provinces: {src_rk}")
                if set(prov_list) >= set(r2p.get(src_rk, [])):
                    reg_list = [src_rk]
                    assigned_mode = "regions"
                else:
                    assigned_mode = "split"

            self._push_undo()
            saved_log_len = len(self.action_log)

            existing_emp = set(eidx.keys())
            base_slug = slugify_key(clean_name, "customNation")
            new_emp_key = unique_key(f"customEmpire_{base_slug}", existing_emp)

            tpl_emp = self.top["Empires"]["v"]["items"][eidx[template_empire_key]][1]
            tpl_lt = get_str(tpl_emp, "LogicTag", "")
            new_ct_key = self._clone_dedicated_ctag(new_emp_key, tpl_lt, clean_name, bgra_bytes, flag_key)

            new_emp = copy.deepcopy(tpl_emp)
            for prop_name in NEW_COUNTRY_STRIP_PROPS:
                remove_prop(new_emp, prop_name)
            set_str(new_emp, "Name", clean_name)
            set_str(new_emp, "LogicTag", new_ct_key)
            if flag_key and str(flag_key).strip():
                set_str(new_emp, "FlagKey", str(flag_key).strip())
            if primary_culture and str(primary_culture).strip():
                pc = str(primary_culture).strip()
                set_str(new_emp, "PrimaryCulture", pc)
                ensure_accepted_culture(new_emp, pc)
            set_f64(new_emp, "Treasury", 0.0)
            set_f64(new_emp, "Integrity", 90.0)
            self.top["Empires"]["v"]["items"].append([{"_t": "str", "v": new_emp_key}, new_emp])

            if assigned_mode == "split":
                src_rk = next(iter({get_str(prov_lookup[pid], "Region", "") for pid in prov_list}))
                ridx2 = self._reg_index_map()
                src_struct = self.top["Regions"]["v"]["items"][ridx2[src_rk]][1]
                src_provs = set(r2p[src_rk])
                move_set = set(prov_list)
                keep_set = src_provs - move_set
                w_new = len(move_set) / len(src_provs)
                w_keep = 1.0 - w_new
                child_name = (split_name or f"{clean_name} Heartland").strip()
                child_key = unique_key(f"{slugify_key(new_emp_key, 'emp')}Eco{slugify_key(child_name, 'Cap')}", set(ridx2.keys()))

                fb = copy.deepcopy(get_prop(src_struct, "Deposits")["v"]["items"]) if get_prop(src_struct, "Deposits") else []
                kept = copy.deepcopy(src_struct)
                child = copy.deepcopy(src_struct)
                set_str(child, "Name", child_name)
                for target, w in ((kept, w_keep), (child, w_new)):
                    pp = get_prop(target, "PopAges")
                    if pp:
                        for x in pp["v"]["items"]:
                            x["v"] = float(x["v"]) * w
                    if get_prop(target, "Manpower"):
                        set_f64(target, "Manpower", mp_val(target) * w)
                    scale_f64_map(get_prop(target, "LastConsumes"), w)
                    scale_f64_map(get_prop(target, "LastProduces"), w)
                ks = sorted(keep_set, key=lambda s: int(s) if s.isdigit() else s)
                ms = sorted(move_set, key=lambda s: int(s) if s.isdigit() else s)
                recalc_deposits_from_provs(kept, ks, prov_lookup, fb)
                recalc_deposits_from_provs(child, ms, prov_lookup, fb)
                if get_str(kept, "CapitalProvince", "") not in keep_set:
                    set_str(kept, "CapitalProvince", ks[0])
                set_str(child, "CapitalProvince", ms[0])
                nloc = centroid_location_bytes(ms, self.geom)
                if get_prop(child, "Location") and nloc is not None:
                    get_prop(child, "Location")["v"]["b"] = nloc
                if get_prop(child, "Projects"):
                    get_prop(child, "Projects")["v"]["items"] = []
                set_str(child, "Overlord", new_emp_key)
                remove_prop(child, "Occupier")
                if get_prop(child, "Influence"):
                    set_f64_map_from_dict(get_prop(child, "Influence"), {new_emp_key.lower(): 1.0})
                for pid in ms:
                    set_str(prov_lookup[pid], "Region", child_key)
                self.top["Regions"]["v"]["items"][ridx2[src_rk]][1] = kept
                self.top["Regions"]["v"]["items"].append([{"_t": "str", "v": child_key}, child])
                assigned_regions = [child_key]
            else:
                eidx2 = self._emp_index_map()
                ridx2 = self._reg_index_map()
                for rk in reg_list:
                    rv = self.top["Regions"]["v"]["items"][ridx2[rk]][1]
                    old_ov = get_str(rv, "Overlord", "")
                    set_str(rv, "Overlord", new_emp_key)
                    remove_prop(rv, "Occupier")
                    if get_prop(rv, "Influence"):
                        set_f64_map_from_dict(get_prop(rv, "Influence"), {new_emp_key.lower(): 1.0})
                    if old_ov in eidx2:
                        oe = self.top["Empires"]["v"]["items"][eidx2[old_ov]][1]
                        if get_str(oe, "CapitalRegion", "").lower() == rk.lower():
                            set_str(oe, "CapitalRegion", self._pick_replacement_capital(old_ov, exclude_region_keys=reg_list))
                assigned_regions = reg_list

            ridx3 = self._reg_index_map()
            cap_rk = max(assigned_regions, key=lambda rk: pop_sum(self.top["Regions"]["v"]["items"][ridx3[rk]][1]))
            set_str(new_emp, "CapitalRegion", cap_rk)
            set_str(new_emp, "Capital", base_slug)

            del self.action_log[saved_log_len:]
            self._log("create_country", {
                "empire_key": new_emp_key, "cosmetic_tag": new_ct_key,
                "name": clean_name, "color": color_hex, "template": template_empire_key,
                "primary_culture": primary_culture, "regions": assigned_regions, "capital_region": cap_rk,
            })
            return {
                "ok": True, "empire_key": new_emp_key, "cosmetic_tag": new_ct_key,
                "capital_region": cap_rk, "regions": assigned_regions,
            }

    def undo(self):
        with self.lock:
            if not self.undo_stack:
                return {"ok": False, "error": "Nothing to undo."}
            self.redo_stack.append((copy.deepcopy(self.roots), copy.deepcopy(self.action_log), set(self.created_cosmetic_tags)))
            self.roots, self.action_log, self.created_cosmetic_tags = self.undo_stack.pop()
            self._refresh_top()
            self.dirty = len(self.undo_stack) > 0 or bool(self.action_log)
            return {"ok": True}

    def redo(self):
        with self.lock:
            if not self.redo_stack:
                return {"ok": False, "error": "Nothing to redo."}
            self.undo_stack.append((copy.deepcopy(self.roots), copy.deepcopy(self.action_log), set(self.created_cosmetic_tags)))
            self.roots, self.action_log, self.created_cosmetic_tags = self.redo_stack.pop()
            self._refresh_top()
            self.dirty = True
            return {"ok": True}

    def validate(self):
        with self.lock:
            if not self.loaded:
                return {
                    "ok": True,
                    "loaded": False,
                    "errors": [],
                    "warnings": ["No scenario loaded yet. Select a .sav file or enter a custom path in the top bar and click Load."],
                    "regionCount": 0,
                    "empireCount": 0,
                    "emptyEmpireCount": 0,
                    "assignedProvinces": 0,
                    "totalPop": 0.0,
                    "popDelta": 0.0,
                    "totalManpower": 0.0,
                    "manpowerDelta": 0.0,
                    "preexistingBadCaps": [],
                }
            errors = []
            warnings = []
            reg_items = self.top["Regions"]["v"]["items"]
            emp_items = self.top["Empires"]["v"]["items"]
            reg_map = {k["v"]: v for k, v in reg_items}
            reg_lower = {k.lower() for k in reg_map}
            emp_keys = {k["v"] for k, _ in emp_items}
            emp_lower = {k.lower() for k in emp_keys}
            r2p = self._reg_to_provs()

            empty_regs = []
            bad_cap_provs = []
            bad_overlords = []
            for rk, rv in reg_items:
                rk_s = rk["v"]
                provs = r2p.get(rk_s, [])
                if not provs:
                    empty_regs.append(rk_s)
                cap_p = get_str(rv, "CapitalProvince", "")
                if cap_p and cap_p not in provs:
                    bad_cap_provs.append((rk_s, cap_p))
                ov = get_str(rv, "Overlord", "")
                if ov not in emp_keys:
                    bad_overlords.append((rk_s, ov))
            if empty_regs:
                errors.append(f"Empty regions ({len(empty_regs)}): {empty_regs[:5]}")
            if bad_cap_provs:
                errors.append(f"Invalid CapitalProvince ({len(bad_cap_provs)}): {bad_cap_provs[:5]}")
            if bad_overlords:
                errors.append(f"Invalid region Overlord ({len(bad_overlords)}): {bad_overlords[:5]}")

            emp_reg_cnt = defaultdict(int)
            for _, rv in reg_items:
                emp_reg_cnt[get_str(rv, "Overlord", "").lower()] += 1

            new_bad_caps = []
            landless = []
            for ek_node, ev in emp_items:
                ek = ek_node["v"]
                cr = get_str(ev, "CapitalRegion", "None")
                if cr not in ("", "None") and cr.lower() not in reg_lower:
                    if ek not in self.preexisting_bad_caps:
                        new_bad_caps.append((ek, cr))
                if emp_reg_cnt.get(ek.lower(), 0) == 0:
                    landless.append(f"{get_str(ev, 'Name', ek)} ({ek})")
            if new_bad_caps:
                errors.append(f"New invalid CapitalRegion refs ({len(new_bad_caps)}): {new_bad_caps[:5]}")
            if landless:
                warnings.append(f"Empty countries ({len(landless)}): {landless[:6]}")

            bad_u = sum(
                1 for _, u in self.top["Units"]["v"]["items"]
                if "region" in get_str(u, "Location", "").lower()
                and get_str(u, "Location", "").lower() not in reg_lower
            )
            bad_c = sum(
                1 for _, c in self.top["Characters"]["v"]["items"]
                if "region" in get_str(c, "Location", "").lower()
                and get_str(c, "Location", "").lower() not in reg_lower
            )
            if bad_u:
                errors.append(f"Dangling Unit.Location region refs: {bad_u}")
            if bad_c:
                errors.append(f"Dangling Character.Location region refs: {bad_c}")

            dangling_emp = 0
            for _, ev in emp_items:
                rel_p = get_prop(ev, "Relations")
                if rel_p:
                    dangling_emp += sum(1 for k, _ in rel_p["v"]["items"] if k["v"].lower() not in emp_lower)
                act_p = get_prop(ev, "EmpireActions")
                if act_p:
                    dangling_emp += sum(1 for a in act_p["v"]["items"] if get_str(a, "A", "").lower() not in emp_lower)
            if self.top.get("Organization"):
                for _, ov in self.top["Organization"]["v"]["items"]:
                    lead = get_str(ov, "Leader", "")
                    if lead and lead.lower() not in emp_lower:
                        dangling_emp += 1
                    mem_p = get_prop(ov, "Members")
                    if mem_p:
                        dangling_emp += sum(1 for m in mem_p["v"]["items"] if m["v"].lower() not in emp_lower)
            if self.top.get("Wars"):
                for _, wv in self.top["Wars"]["v"]["items"]:
                    for side in ("Attackers", "Defenders"):
                        sp = get_prop(wv, side)
                        if sp:
                            dangling_emp += sum(1 for s in sp["v"]["items"] if s["v"].lower() not in emp_lower)
            dangling_emp += sum(1 for _, u in self.top["Units"]["v"]["items"] if get_str(u, "Empire", "").lower() not in emp_lower)
            dangling_emp += sum(1 for _, c in self.top["Characters"]["v"]["items"]
                                if get_str(c, "Controller", "") not in ("", "None")
                                and get_str(c, "Controller", "").lower() not in emp_lower)
            if self.top.get("Situations"):
                for _, sv in self.top["Situations"]["v"]["items"]:
                    se_p = get_prop(sv, "Empires")
                    if se_p:
                        dangling_emp += sum(1 for e in se_p["v"]["items"] if e["v"].lower() not in emp_lower)
            if dangling_emp:
                errors.append(f"Dangling Empire references found: {dangling_emp}")

            total_pop = sum(pop_sum(rv) for _, rv in reg_items)
            total_mp = sum(mp_val(rv) for _, rv in reg_items)
            assigned_provs = sum(len(v) for v in r2p.values())
            pop_diff = total_pop - self.initial_total_pop
            mp_diff = total_mp - self.initial_total_mp
            if assigned_provs != self.initial_assigned_provs:
                errors.append(f"Assigned Earth province count changed: {self.initial_assigned_provs} -> {assigned_provs}")

            return {
                "ok": len(errors) == 0,
                "errors": errors,
                "warnings": warnings,
                "regionCount": len(reg_items),
                "empireCount": len(emp_items),
                "emptyEmpireCount": len(landless),
                "assignedProvinces": assigned_provs,
                "totalPop": round(total_pop, 2),
                "popDelta": round(pop_diff, 2),
                "totalManpower": round(total_mp, 2),
                "manpowerDelta": round(mp_diff, 2),
                "preexistingBadCaps": sorted(self.preexisting_bad_caps),
            }

    def save_to(self, output_path=None):
        with self.lock:
            self._require_loaded()
            target = self._check_safe_output_path(output_path or self.output_path)
            val = self.validate()
            if not val["ok"]:
                raise ValueError("Cannot save while validation has errors: " + "; ".join(val["errors"]))

            out_bytes = gvas2.dumps(self.h, self.pad, self.roots, self.tr)
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            tmp_path = target + ".tmp"
            with open(tmp_path, "wb") as f:
                f.write(out_bytes)

            h2, p2, r2, t2 = gvas2.load(tmp_path)
            if gvas2.dumps(h2, p2, r2, t2) != out_bytes:
                os.remove(tmp_path)
                raise RuntimeError("GVAS reload fixpoint check failed; output file was not modified.")

            os.replace(tmp_path, target)
            self.output_path = target
            self.dirty = False
            self.last_saved = datetime.datetime.now().strftime("%H:%M:%S")
            return {"ok": True, "path": target, "bytes": len(out_bytes), "validation": val}

    def export_action_log(self):
        with self.lock:
            return {
                "input": self.input_path,
                "output": self.output_path,
                "exported_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "actions": self.action_log,
            }


# ---------------------------------------------------------------------------
# Embedded Modern Paradox-Style Web UI (Ronde 2)
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>SN2 Visual Region &amp; Country Editor</title>
<style>
  :root {
    --bg: #0b1118;
    --panel: #111a24;
    --panel2: #162230;
    --border: #25364a;
    --text: #e6eef7;
    --muted: #8ea3b8;
    --accent: #3fa2ff;
    --accent2: #22c55e;
    --warn: #f59e0b;
    --danger: #ef4444;
    --ocean: #0c1d30;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; background: var(--bg); color: var(--text); font-family: "Segoe UI", system-ui, -apple-system, sans-serif; font-size: 13px; overflow: hidden; }
  .app { display: grid; grid-template-rows: 48px 1fr; grid-template-columns: 280px 1fr 340px; height: 100vh; }
  .topbar { grid-column: 1 / 4; background: linear-gradient(180deg, #162230, #101924); border-bottom: 1px solid var(--border); display: flex; align-items: center; gap: 4px; padding: 0 8px; overflow-x: auto; }
  .brand { font-weight: 700; font-size: 13px; color: #f0f6fc; white-space: nowrap; flex-shrink: 0; }
  .brand span { color: var(--accent); }
  .sep { width: 1px; height: 22px; background: var(--border); margin: 0 2px; flex-shrink: 0; }
  button, select, input { background: var(--panel2); color: var(--text); border: 1px solid var(--border); border-radius: 5px; padding: 4px 8px; font-size: 11px; font-family: inherit; }
  button { cursor: pointer; transition: background .12s, border-color .12s; white-space: nowrap; }
  .topbar button { padding: 4px 6px; flex-shrink: 0; }
  button:hover:not(:disabled) { background: #1e2f44; border-color: #3a5473; }
  button:disabled { opacity: 0.42; cursor: not-allowed; }
  button.active { background: #1c446e; border-color: var(--accent); color: #fff; }
  button.paint-active { background: #6b4e10; border-color: #f59e0b; color: #fef3c7; }
  button.primary { background: #1b65b8; border-color: #3fa2ff; color: #fff; font-weight: 600; }
  button.primary:hover:not(:disabled) { background: #2376d4; }
  button.success { background: #156e39; border-color: #22c55e; color: #fff; font-weight: 600; }
  button.danger { background: #7f1d1d; border-color: #ef4444; color: #fee2e2; font-weight: 600; }
  button.danger:hover:not(:disabled) { background: #991b1b; }
  button.xs { padding: 2px 6px; font-size: 10px; border-radius: 4px; }
  .spacer { flex: 1 1 0; min-width: 0; }
  .badge { padding: 3px 8px; border-radius: 99px; font-size: 11px; font-weight: 600; cursor: pointer; border: 1px solid transparent; white-space: nowrap; flex-shrink: 0; }
  .badge.ok { background: rgba(34,197,94,0.16); color: #4ade80; border-color: rgba(34,197,94,0.4); }
  .badge.err { background: rgba(239,68,68,0.18); color: #f87171; border-color: rgba(239,68,68,0.5); }
  .badge.warn { background: rgba(245,158,11,0.18); color: #fbbf24; border-color: rgba(245,158,11,0.45); }
  .scen-sel { flex: 0 1 135px; min-width: 0; max-width: 155px; width: 135px; font-size: 11px; }
  .scen-path { flex: 1 1 110px; min-width: 0; max-width: 190px; font-family: Consolas, monospace; font-size: 11px; }
  .out-input { flex: 0 1 125px; min-width: 0; max-width: 165px; font-family: Consolas, monospace; font-size: 11px; }
  .empty-banner { position: absolute; inset: 0; display: none; align-items: center; justify-content: center; background: rgba(11,17,24,0.72); z-index: 25; padding: 24px; }
  .empty-card { background: var(--panel); border: 1px solid var(--accent); border-radius: 10px; padding: 20px 24px; max-width: 520px; box-shadow: 0 14px 40px rgba(0,0,0,0.55); display: flex; flex-direction: column; gap: 10px; }
  .empty-card h2 { margin: 0; font-size: 16px; color: #fff; }
  .empty-card p { margin: 0; font-size: 12px; color: var(--muted); line-height: 1.5; }
  .empty-card code { background: #0b1118; border: 1px solid var(--border); border-radius: 4px; padding: 2px 5px; font-size: 11px; color: #c7d6e6; word-break: break-all; }

  .sidebar { background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; overflow: hidden; }
  .sidebar.right { border-right: none; border-left: 1px solid var(--border); overflow-y: auto; padding: 9px; gap: 9px; }
  .tabs { display: flex; border-bottom: 1px solid var(--border); }
  .tab { flex: 1; text-align: center; padding: 8px 4px; cursor: pointer; font-weight: 600; color: var(--muted); border-bottom: 2px solid transparent; }
  .tab.active { color: #fff; border-bottom-color: var(--accent); background: rgba(63,162,255,0.08); }
  .search-wrap { padding: 7px; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: 6px; }
  .search-wrap input { width: 100%; }
  .filter-bar { display: flex; gap: 4px; flex-wrap: wrap; align-items: center; }
  .list-scroll { flex: 1; overflow-y: auto; }
  .list-item { display: flex; align-items: center; gap: 8px; padding: 6px 9px; border-bottom: 1px solid rgba(37,54,74,0.45); cursor: pointer; }
  .list-item:hover { background: rgba(63,162,255,0.1); }
  .list-item.selected { background: rgba(63,162,255,0.22); border-left: 3px solid var(--accent); padding-left: 6px; }
  .list-item.empty-emp { background: rgba(239,68,68,0.06); }
  .swatch { width: 12px; height: 12px; border-radius: 3px; border: 1px solid rgba(255,255,255,0.25); flex-shrink: 0; }
  .item-main { flex: 1; min-width: 0; }
  .item-title { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .item-sub { font-size: 10px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .dup-key { color: var(--warn); font-family: Consolas, monospace; font-size: 10px; font-weight: 400; }

  .map-wrap { position: relative; background: var(--ocean); overflow: hidden; user-select: none; }
  canvas { display: block; width: 100%; height: 100%; cursor: crosshair; }
  .paint-bar { position: absolute; top: 10px; left: 10px; background: rgba(24,18,6,0.92); border: 1px solid var(--warn); border-radius: 6px; padding: 6px 10px; font-size: 11px; display: none; gap: 8px; align-items: center; z-index: 15; }
  .legend-bar { position: absolute; right: 10px; bottom: 10px; background: rgba(11,17,24,0.88); border: 1px solid var(--border); border-radius: 6px; padding: 6px 9px; font-size: 10px; display: none; flex-wrap: wrap; gap: 6px; max-width: 340px; pointer-events: none; }
  .leg-item { display: flex; align-items: center; gap: 4px; color: var(--text); }
  .leg-sw { width: 10px; height: 10px; border-radius: 2px; border: 1px solid rgba(255,255,255,0.25); }
  .map-hud { position: absolute; left: 10px; bottom: 10px; background: rgba(11,17,24,0.86); border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; font-size: 10px; color: var(--muted); pointer-events: none; }
  .tooltip { position: absolute; pointer-events: none; background: rgba(11,17,24,0.95); border: 1px solid var(--accent); border-radius: 6px; padding: 7px 10px; font-size: 12px; z-index: 20; display: none; box-shadow: 0 6px 20px rgba(0,0,0,0.5); max-width: 280px; }
  .tooltip b { color: #fff; }
  .tooltip .meta { color: var(--muted); font-size: 11px; margin-top: 2px; }

  .card { background: var(--panel2); border: 1px solid var(--border); border-radius: 7px; padding: 9px; display: flex; flex-direction: column; gap: 6px; }
  .card h3 { margin: 0; font-size: 11px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--accent); display: flex; align-items: center; justify-content: space-between; }
  .row { display: flex; gap: 5px; align-items: center; }
  .row > label { min-width: 72px; color: var(--muted); font-size: 11px; }
  .row > input, .row > select { flex: 1; min-width: 0; }
  .kv { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); }
  .kv b { color: var(--text); }
  .pill-list { display: flex; flex-wrap: wrap; gap: 4px; }
  .pill { background: #0f1a26; border: 1px solid var(--border); border-radius: 4px; padding: 2px 6px; font-size: 10px; color: #c7d6e6; }
  .pill.cap { border-color: #f59e0b; color: #fbbf24; }
  .pill.core { border-color: #22c55e; color: #4ade80; }
  .hint { font-size: 10px; color: var(--muted); line-height: 1.35; }
  .dup-warn { font-size: 11px; color: var(--warn); display: none; }
  .toast { position: fixed; bottom: 16px; right: 356px; padding: 9px 14px; border-radius: 6px; font-weight: 600; font-size: 12px; z-index: 50; display: none; box-shadow: 0 8px 24px rgba(0,0,0,0.45); }
  .toast.ok { background: #14532d; border: 1px solid #22c55e; color: #dcfce7; }
  .toast.err { background: #7f1d1d; border: 1px solid #ef4444; color: #fee2e2; }
  .modal-bg { position: fixed; inset: 0; background: rgba(0,0,0,0.65); z-index: 60; display: none; align-items: center; justify-content: center; }
  .modal { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 16px; width: 520px; max-height: 80vh; overflow-y: auto; }
  .modal h2 { margin: 0 0 10px 0; font-size: 15px; }
</style>
</head>
<body>
<datalist id="flagList"></datalist>
<div class="app">
  <div class="topbar">
    <div class="brand">SN2 <span>Region Editor</span></div>
    <select id="scenSelect" class="scen-sel" title="Pick a scenario or save to load"></select>
    <input id="scenPathInput" class="scen-path" placeholder="or custom .sav path..." title="Optional custom .sav file path to load">
    <button id="btnLoadScen">Load</button>
    <div class="sep"></div>
    <button id="btnColorPol" class="active">Political</button>
    <button id="btnColorReg">Regions</button>
    <button id="btnColorPop">Pop</button>
    <button id="btnColorTer">Terrain</button>
    <div class="sep"></div>
    <button id="btnModeReg" class="active">Region</button>
    <button id="btnModeProv">Province</button>
    <button id="btnBoxMode">Box</button>
    <button id="btnPaintMode">Paint</button>
    <button id="btnClearSel" title="Esc">Clear</button>
    <div class="sep"></div>
    <button id="btnUndo" title="Ctrl+Z">Undo</button>
    <button id="btnRedo" title="Ctrl+Y">Redo</button>
    <div class="spacer"></div>
    <div id="valBadge" class="badge ok">Checking...</div>
    <input id="outPath" class="out-input" title="">
    <button id="btnSave" class="success">Save .sav</button>
    <button id="btnLog">Log JSON</button>
  </div>

  <div class="sidebar">
    <div class="tabs">
      <div class="tab active" id="tabEmpires">Countries</div>
      <div class="tab" id="tabRegions">Regions</div>
    </div>
    <div class="search-wrap">
      <input id="listSearch" placeholder="Search countries or regions...">
      <button id="btnPurgeEmpty" class="danger" style="display:none;width:100%;">Purge Empty (0)</button>
      <div id="regFilterBar" class="filter-bar" style="display:none;">
        <button class="xs active" data-rf="all">All</button>
        <button class="xs" data-rf="ge3">&ge;3p</button>
        <button class="xs" data-rf="disc">Disc</button>
        <button class="xs" data-rf="cap">Cap</button>
        <select id="regSort" style="margin-left:auto;padding:2px 4px;font-size:10px;">
          <option value="pop">Pop</option>
          <option value="provs">Provs</option>
          <option value="name">Name</option>
        </select>
      </div>
    </div>
    <div class="list-scroll" id="listContainer"></div>
  </div>

  <div class="map-wrap" id="mapWrap">
    <canvas id="mapCanvas"></canvas>
    <div id="emptyBanner" class="empty-banner">
      <div class="empty-card">
        <h2>No scenario (.sav) loaded yet</h2>
        <p>The editor started cleanly in standalone mode without an auto-loaded save. Pick a <code>.sav</code> file from the dropdown in the top bar, or paste a full path into the scenario path box and click <b>Load</b>.</p>
        <p>Example Solar Nations 2 path:<br><code>C:\Program Files (x86)\Steam\steamapps\common\Solar Nations 2\Windows\twilightModernity\Saved\Scenarios\Modern Day.sav</code></p>
        <p>Your source file is never overwritten — edited saves default to a separate <code>*_edited.sav</code> copy.</p>
      </div>
    </div>
    <div class="paint-bar" id="paintBar">
      <b style="color:var(--warn);">PAINT TARGET:</b>
      <select id="paintTarget" style="max-width:220px;"></select>
      <span class="hint">Click/drag provinces to transfer</span>
    </div>
    <div class="legend-bar" id="legendBar"></div>
    <div class="tooltip" id="tooltip"></div>
    <div class="map-hud" id="mapHud">
      Wheel: Zoom &nbsp;|&nbsp; Right-drag / Space+drag: Pan &nbsp;|&nbsp; F: Focus &nbsp;|&nbsp; Esc: Clear
    </div>
  </div>

  <div class="sidebar right">
    <div class="card" id="selSummary">
      <h3>Selection <span id="selCountLabel" style="color:var(--muted);font-weight:400;">none</span></h3>
      <div class="hint" id="selHint">Click a region or province on the map, or pick from the left sidebar.</div>
    </div>

    <div class="card" id="cardCountryInsp" style="display:none;">
      <h3>Country Inspector <span id="cInspKey" style="font-family:Consolas,monospace;font-size:10px;color:var(--muted);"></span></h3>
      <div class="kv"><span>Regions / Pop</span><b id="cInspStats"></b></div>
      <div class="row"><label>Name</label><input id="cInspName"></div>
      <div class="row"><label>Color / Flag</label><input id="cInspColor" type="color" style="height:24px;padding:1px 2px;flex:0.45;"><input id="cInspFlag" list="flagList" placeholder="flag.png"></div>
      <div class="row"><label>Primary Cult.</label><select id="cInspCulture"></select></div>
      <div class="row">
        <button id="btnEditCountry" class="primary" style="flex:1;">Apply Country Edit</button>
        <button id="btnDeleteCountry" class="danger" style="display:none;">Delete</button>
      </div>
      <div style="border-top:1px solid var(--border);margin-top:2px;padding-top:6px;display:flex;flex-direction:column;gap:5px;">
        <div class="row"><label>Annex into</label><select id="annexTarget"></select></div>
        <div class="row">
          <label style="min-width:0;display:flex;align-items:center;gap:4px;cursor:pointer;flex:1;"><input id="annexDelSrc" type="checkbox" style="flex:0;" checked> Delete empty source</label>
          <button id="btnAnnex" class="danger">Transfer All (Annex)</button>
        </div>
      </div>
    </div>

    <div class="card" id="cardInspector" style="display:none;">
      <h3>Region Inspector <span id="inspBadges"></span></h3>
      <div class="kv"><span>Key</span><b id="inspKey" style="font-family:Consolas,monospace;font-size:10px;"></b></div>
      <div class="kv"><span>Provs / Pop / MP</span><b id="inspStats"></b></div>
      <div class="row"><label>Name</label><input id="inspName"></div>
      <div class="row"><label>Pop x Mult</label><input id="inspPopMult" type="number" step="0.05" value="1.0"><button id="btnApplyInsp" class="primary">Apply</button></div>
      <div class="row"><label>Dev / Edu</label><input id="inspDev" type="number" step="0.01" min="0" title="Development (can exceed 1.0)"><input id="inspEdu" type="number" step="0.01" min="0" title="Education (can exceed 1.0)"></div>
      <div class="row">
        <button id="btnSetCapital" style="flex:1;">Set as Capital</button>
        <button id="btnMakeCore" style="flex:1;">Make Core</button>
      </div>
      <div class="row"><label>Culture</label><select id="inspCulture"></select><select id="inspCultShare" style="flex:0.42;"><option value="1.0">100%</option><option value="0.75">75%</option><option value="0.6">60%</option></select><button id="btnSetCulture">Set</button></div>
      <div class="row"><label>Overlord</label><select id="inspOverlord"></select></div>
      <div class="row">
        <button id="btnChangeOverlord" style="flex:1;">Change Overlord</button>
        <button id="btnFocusOverlord" title="Open overlord in Country Inspector">Country</button>
      </div>
      <div class="pill-list" id="inspDeposits"></div>
    </div>

    <div class="card" id="cardSplit">
      <h3>Split / Auto-Split <span id="splitContig" style="font-size:10px;color:var(--muted);"></span></h3>
      <div class="row"><label>New Name</label><input id="splitName" placeholder="e.g. North Bavaria"></div>
      <div class="row"><label>Pop Share</label><input id="splitWeight" type="range" min="0.05" max="0.95" step="0.01" value="0.5"><span id="splitWeightLbl" style="width:36px;text-align:right;font-size:11px;">50%</span></div>
      <button id="btnSplit" class="primary" disabled>Split Selected Provinces</button>
      <div style="border-top:1px solid var(--border);margin-top:2px;padding-top:6px;" class="row">
        <label>Auto-Split N</label>
        <input id="autoSplitN" type="number" min="2" max="12" value="2" style="max-width:60px;">
        <button id="btnAutoSplit" class="primary" style="flex:1;" disabled>Auto-Split into N</button>
      </div>
    </div>

    <div class="card" id="cardMerge">
      <h3>Merge Regions</h3>
      <div class="row"><label>Name (opt)</label><input id="mergeName" placeholder="Keep survivor name"></div>
      <button id="btnMerge" class="primary" disabled>Merge Selected Regions</button>
    </div>

    <div class="card" id="cardMove">
      <h3>Move Selected Provinces</h3>
      <div class="row"><label>Target</label><select id="moveTarget"></select></div>
      <label class="row" style="gap:6px;cursor:pointer;"><input id="moveCrossConfirm" type="checkbox" style="flex:0;"> <span style="font-size:11px;color:var(--warn);">Allow cross-border move</span></label>
      <button id="btnMove" class="primary" disabled>Move Provinces</button>
    </div>

    <div class="card" id="cardCountry">
      <h3>Create New Country</h3>
      <div class="row"><label>Name</label><input id="ccName" placeholder="e.g. Republic of Bavaria"></div>
      <div class="dup-warn" id="ccDupWarn">Warning: another country already uses this display name.</div>
      <div class="row"><label>Color / Flag</label><input id="ccColor" type="color" value="#3fa2ff" style="height:24px;padding:1px 2px;flex:0.45;"><input id="ccFlag" list="flagList" placeholder="flag.png (optional)"></div>
      <div class="row"><label>Primary Cult.</label><select id="ccCulture"></select></div>
      <div class="row" title="Template copies techs, laws &amp; government"><label>Template</label><select id="ccTemplate" title="Template copies techs, laws &amp; government"></select></div>
      <button id="btnCreateCountry" class="primary">Create Country from Selection</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>
<div class="modal-bg" id="valModal">
  <div class="modal">
    <h2>Live Save Validation</h2>
    <div id="valBody"></div>
    <div style="margin-top:12px;text-align:right;"><button onclick="document.getElementById('valModal').style.display='none'">Close</button></div>
  </div>
</div>

<script>
let GEOM = null;
let GRID = null;
let GRID_W = 0, GRID_H = 0;
let OFFSCREEN = null;
let OFFSCREEN_CTX = null;
let OFFSCREEN_IMG = null;
let PROV_BBOX = null; // Int32Array(2048 * 4): [minX, minY, maxX, maxY] per pid
let HOVER_CANVAS = null, HOVER_CTX = null, HOVER_CACHED_PID = null, HOVER_BOX = null;
const MAX_PID = 2048;
const R_LUT = new Uint8Array(MAX_PID);
const G_LUT = new Uint8Array(MAX_PID);
const B_LUT = new Uint8Array(MAX_PID);
const REG_ID_LUT = new Int32Array(MAX_PID);
const EMP_ID_LUT = new Int32Array(MAX_PID);
let RASTER_DIRTY = true;

let STATE = null;
let colorMode = 'political'; // 'political' | 'regions' | 'pop' | 'terrain'
let selMode = 'region';      // 'region' | 'province'
let boxMode = false;
let paintMode = false;
let leftTab = 'empires';
let regFilter = 'all';       // 'all' | 'ge3' | 'disc' | 'cap'
let selectedCountry = null;
let selectedRegions = new Set();
let selectedProvs = new Set();
let hoverProv = null;
let lastOutputPath = '';

let cam = { cx: 800, cy: 400, zoom: 1.0 };
let isPanning = false, spaceDown = false, panStart = null;
let isBoxing = false, boxStart = null, boxCur = null;
let isPaintingDrag = false, paintedThisDrag = new Set();

const TERRAIN_COLORS = {
  plains: '#78a65a',
  desert: '#d9b56c',
  mountain: '#807a74',
  jungle: '#2a7a42',
  hills: '#a68c59',
  arctic: '#cfe0eb',
  island: '#45b5aa',
  subsurfaceOcean: '#2e6f95',
  ocean: '#183b5c',
};

const canvas = document.getElementById('mapCanvas');
const ctx = canvas.getContext('2d');
const tooltip = document.getElementById('tooltip');

function fmtPop(v) {
  if (v >= 1e9) return (v / 1e9).toFixed(2) + 'B';
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return Math.round(v).toString();
}

function hexToRgb(hex) {
  const s = (hex || '#778899').replace('#', '');
  return [parseInt(s.slice(0,2),16)||119, parseInt(s.slice(2,4),16)||136, parseInt(s.slice(4,6),16)||153];
}

function popHeatRgb(density, maxLog) {
  const t = Math.max(0, Math.min(1, Math.log10(Math.max(1, density)) / Math.max(1, maxLog)));
  // Deep blue -> teal -> amber -> crimson
  const stops = [
    [0.0, 26, 43, 92],
    [0.45, 20, 150, 140],
    [0.75, 234, 179, 8],
    [1.0, 225, 48, 48],
  ];
  for (let i = 0; i < stops.length - 1; i++) {
    const a = stops[i], b = stops[i + 1];
    if (t >= a[0] && t <= b[0]) {
      const f = (t - a[0]) / (b[0] - a[0]);
      return [
        Math.round(a[1] + (b[1] - a[1]) * f),
        Math.round(a[2] + (b[2] - a[2]) * f),
        Math.round(a[3] + (b[3] - a[3]) * f),
      ];
    }
  }
  return [225, 48, 48];
}

function toast(msg, isErr=false) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.className = 'toast ' + (isErr ? 'err' : 'ok');
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => el.style.display = 'none', 3800);
}

async function api(path, body=null) {
  const opts = body === null ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok || data.error) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

function shortPathName(full) {
  if (!full) return '';
  const parts = full.replace(/\//g, '\\').split('\\');
  return parts[parts.length - 1] || full;
}

function resizeCanvas() {
  const wrap = document.getElementById('mapWrap');
  const dpr = window.devicePixelRatio || 1;
  canvas.width = wrap.clientWidth * dpr;
  canvas.height = wrap.clientHeight * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  draw();
}

function worldScale() {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (GRID) return Math.min(w / GRID_W, h / GRID_H) * cam.zoom;
  return Math.min(w / 360, h / 170) * cam.zoom;
}

function worldToScreen(wx, wy) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const s = worldScale();
  if (GRID) return [w / 2 + (wx - cam.cx) * s, h / 2 + (wy - cam.cy) * s];
  return [w / 2 + (wx - cam.cx) * s, h / 2 - (wy - cam.cy) * s];
}

function screenToWorld(sx, sy) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const s = worldScale();
  if (GRID) return [cam.cx + (sx - w / 2) / s, cam.cy + (sy - h / 2) / s];
  return [cam.cx + (sx - w / 2) / s, cam.cy - (sy - h / 2) / s];
}

function computeProvColor(pidStr, rk, reg, emp, maxLogPop) {
  if (colorMode === 'political') return hexToRgb(emp ? emp.color : '#667788');
  if (colorMode === 'regions') return hexToRgb(reg ? reg.color : '#667788');
  if (colorMode === 'pop') {
    const dens = (reg && reg.provinces.length) ? (reg.pop / reg.provinces.length) : 0;
    return popHeatRgb(dens, maxLogPop);
  }
  const ter = STATE.provTerrain[pidStr] || 'plains';
  return hexToRgb(TERRAIN_COLORS[ter] || '#8899aa');
}

function updateLegend() {
  const el = document.getElementById('legendBar');
  if (colorMode === 'terrain') {
    el.style.display = 'flex';
    el.innerHTML = Object.entries(TERRAIN_COLORS).slice(0, 8)
      .map(([k, col]) => `<span class="leg-item"><span class="leg-sw" style="background:${col}"></span>${k}</span>`).join('');
  } else if (colorMode === 'pop') {
    el.style.display = 'flex';
    el.innerHTML = `
      <span class="leg-item"><span class="leg-sw" style="background:#1a2b5c"></span>Low</span>
      <span class="leg-item"><span class="leg-sw" style="background:#14968c"></span>Med</span>
      <span class="leg-item"><span class="leg-sw" style="background:#eab308"></span>High</span>
      <span class="leg-item"><span class="leg-sw" style="background:#e13030"></span>Dense</span>`;
  } else {
    el.style.display = 'none';
  }
}

function computeProvBboxes() {
  if (!GRID || !GRID_W || !GRID_H) { PROV_BBOX = null; return; }
  PROV_BBOX = new Int32Array(MAX_PID * 4);
  for (let p = 0; p < MAX_PID; p++) {
    const o = p << 2;
    PROV_BBOX[o] = GRID_W;
    PROV_BBOX[o + 1] = GRID_H;
    PROV_BBOX[o + 2] = -1;
    PROV_BBOX[o + 3] = -1;
  }
  const W = GRID_W, H = GRID_H;
  for (let y = 0; y < H; y++) {
    const row = y * W;
    for (let x = 0; x < W; x++) {
      const pid = GRID[row + x];
      if (pid === 0 || pid >= MAX_PID) continue;
      const o = pid << 2;
      if (x < PROV_BBOX[o]) PROV_BBOX[o] = x;
      if (y < PROV_BBOX[o + 1]) PROV_BBOX[o + 1] = y;
      if (x > PROV_BBOX[o + 2]) PROV_BBOX[o + 2] = x;
      if (y > PROV_BBOX[o + 3]) PROV_BBOX[o + 3] = y;
    }
  }
  HOVER_CACHED_PID = null;
  HOVER_BOX = null;
}

function ensureOffscreen() {
  if (!OFFSCREEN || OFFSCREEN.width !== GRID_W || OFFSCREEN.height !== GRID_H) {
    OFFSCREEN = document.createElement('canvas');
    OFFSCREEN.width = GRID_W;
    OFFSCREEN.height = GRID_H;
    OFFSCREEN_CTX = OFFSCREEN.getContext('2d');
    OFFSCREEN_IMG = OFFSCREEN_CTX.createImageData(GRID_W, GRID_H);
  }
}

function updateRasterLUTs() {
  const p2r = STATE.provToReg;
  const regs = STATE.regions;
  const emps = STATE.empires;

  let maxDens = 1;
  for (const rk in regs) {
    const r = regs[rk];
    if (r.provinces.length) maxDens = Math.max(maxDens, r.pop / r.provinces.length);
  }
  const maxLogPop = Math.log10(maxDens + 1);

  REG_ID_LUT.fill(-1);
  EMP_ID_LUT.fill(-1);

  const regIdx = {}, empIdx = {};
  let nextR = 1, nextE = 1;
  for (const rk in regs) regIdx[rk] = nextR++;
  for (const ek in emps) empIdx[ek] = nextE++;

  for (const pidStr in p2r) {
    const pid = parseInt(pidStr, 10);
    if (!pid || pid >= MAX_PID) continue;
    const rk = p2r[pidStr];
    const reg = regs[rk];
    if (!reg) continue;
    const emp = emps[reg.overlord];
    let [r, g, b] = computeProvColor(pidStr, rk, reg, emp, maxLogPop);

    if (selectedProvs.has(pidStr)) {
      r = Math.min(255, Math.round(r * 0.55 + 255 * 0.45));
      g = Math.min(255, Math.round(g * 0.55 + 225 * 0.45));
      b = Math.min(255, Math.round(b * 0.55 + 70 * 0.45));
    } else if (selectedRegions.has(rk)) {
      r = Math.min(255, Math.round(r * 0.72 + 255 * 0.28));
      g = Math.min(255, Math.round(g * 0.72 + 255 * 0.28));
      b = Math.min(255, Math.round(b * 0.72 + 255 * 0.28));
    }
    R_LUT[pid] = r; G_LUT[pid] = g; B_LUT[pid] = b;
    REG_ID_LUT[pid] = regIdx[rk] || -1;
    EMP_ID_LUT[pid] = empIdx[reg.overlord] || -1;
  }
}

function rasterizeRect(x0, y0, x1, y1) {
  if (!GRID || !OFFSCREEN_IMG) return;
  const W = GRID_W, H = GRID_H;
  const cx0 = Math.max(0, x0), cy0 = Math.max(0, y0);
  const cx1 = Math.min(W - 1, x1), cy1 = Math.min(H - 1, y1);
  if (cx0 > cx1 || cy0 > cy1) return;

  const data = OFFSCREEN_IMG.data;
  const showProvBorders = cam.zoom >= 2.2 || colorMode === 'terrain' || paintMode;
  for (let y = cy0; y <= cy1; y++) {
    const row = y * W;
    for (let x = cx0; x <= cx1; x++) {
      const i = row + x;
      const o = i << 2;
      const pid = GRID[i];
      if (pid === 0 || pid >= MAX_PID || REG_ID_LUT[pid] < 0) {
        data[o] = 12; data[o+1] = 29; data[o+2] = 48; data[o+3] = 255;
        continue;
      }
      const rid = REG_ID_LUT[pid];
      const eid = EMP_ID_LUT[pid];
      const pR = (x + 1 < W) ? GRID[i + 1] : 0;
      const pD = (y + 1 < H) ? GRID[i + W] : 0;
      const pL = (x > 0) ? GRID[i - 1] : 0;
      const pU = (y > 0) ? GRID[i - W] : 0;

      const isCoast = (pR === 0 || pD === 0 || pL === 0 || pU === 0);
      const isCountry = !isCoast && ((pR < MAX_PID && EMP_ID_LUT[pR] !== eid) || (pD < MAX_PID && EMP_ID_LUT[pD] !== eid));
      const isRegion = !isCoast && !isCountry && ((pR < MAX_PID && REG_ID_LUT[pR] !== rid) || (pD < MAX_PID && REG_ID_LUT[pD] !== rid));
      const isProv = showProvBorders && !isCoast && !isCountry && !isRegion && (pR !== pid || pD !== pid);

      if (isCoast || isCountry) {
        data[o] = 8; data[o+1] = 12; data[o+2] = 18; data[o+3] = 255;
      } else if (isRegion) {
        data[o] = R_LUT[pid] >> 1; data[o+1] = G_LUT[pid] >> 1; data[o+2] = B_LUT[pid] >> 1; data[o+3] = 255;
      } else if (isProv) {
        data[o] = Math.round(R_LUT[pid] * 0.78);
        data[o+1] = Math.round(G_LUT[pid] * 0.78);
        data[o+2] = Math.round(B_LUT[pid] * 0.78);
        data[o+3] = 255;
      } else {
        data[o] = R_LUT[pid]; data[o+1] = G_LUT[pid]; data[o+2] = B_LUT[pid]; data[o+3] = 255;
      }
    }
  }
  OFFSCREEN_CTX.putImageData(OFFSCREEN_IMG, 0, 0, cx0, cy0, cx1 - cx0 + 1, cy1 - cy0 + 1);
}

function rebuildRaster() {
  if (!GRID || !STATE) return;
  ensureOffscreen();
  updateRasterLUTs();
  rasterizeRect(0, 0, GRID_W - 1, GRID_H - 1);
  RASTER_DIRTY = false;
}

function updateProvinceDirtyRect(pidStr) {
  if (!GRID || !PROV_BBOX || !OFFSCREEN_IMG || RASTER_DIRTY || colorMode === 'pop') {
    RASTER_DIRTY = true;
    return;
  }
  const pid = parseInt(pidStr, 10);
  if (!pid || pid >= MAX_PID) { RASTER_DIRTY = true; return; }
  const o = pid << 2;
  const x0 = PROV_BBOX[o], y0 = PROV_BBOX[o + 1], x1 = PROV_BBOX[o + 2], y1 = PROV_BBOX[o + 3];
  if (x1 < x0 || y1 < y0) return;
  updateRasterLUTs();
  rasterizeRect(x0 - 2, y0 - 2, x1 + 2, y1 + 2);
}

function drawHoverOverlay(dx, dy, s) {
  if (!hoverProv || !GRID || !PROV_BBOX) return;
  if (hoverProv !== HOVER_CACHED_PID) {
    const pid = parseInt(hoverProv, 10);
    HOVER_CACHED_PID = hoverProv;
    HOVER_BOX = null;
    if (!pid || pid >= MAX_PID) return;
    const o = pid << 2;
    const x0 = PROV_BBOX[o], y0 = PROV_BBOX[o + 1], x1 = PROV_BBOX[o + 2], y1 = PROV_BBOX[o + 3];
    if (x1 < x0 || y1 < y0) return;
    const bw = x1 - x0 + 1, bh = y1 - y0 + 1;
    if (!HOVER_CANVAS) {
      HOVER_CANVAS = document.createElement('canvas');
      HOVER_CTX = HOVER_CANVAS.getContext('2d');
    }
    if (HOVER_CANVAS.width < bw) HOVER_CANVAS.width = bw;
    if (HOVER_CANVAS.height < bh) HOVER_CANVAS.height = bh;
    const himg = HOVER_CTX.createImageData(bw, bh);
    const hd = himg.data;
    const W = GRID_W;
    for (let y = y0; y <= y1; y++) {
      const grow = y * W;
      const hrow = (y - y0) * bw;
      for (let x = x0; x <= x1; x++) {
        if (GRID[grow + x] === pid) {
          const ho = (hrow + (x - x0)) << 2;
          hd[ho] = 255; hd[ho + 1] = 255; hd[ho + 2] = 255; hd[ho + 3] = 58;
        }
      }
    }
    HOVER_CTX.clearRect(0, 0, HOVER_CANVAS.width, HOVER_CANVAS.height);
    HOVER_CTX.putImageData(himg, 0, 0);
    HOVER_BOX = [x0, y0, bw, bh];
  }
  if (HOVER_BOX && HOVER_CANVAS) {
    const [bx, by, bw, bh] = HOVER_BOX;
    ctx.drawImage(HOVER_CANVAS, 0, 0, bw, bh, dx + bx * s, dy + by * s, bw * s, bh * s);
  }
}

function drawSmartLabels(w, h) {
  const regs = STATE.regions;
  const emps = STATE.empires;
  const centers = GEOM.centers;
  const candidates = [];

  if (cam.zoom < 3.4) {
    const bestRegByEmp = {};
    for (const rk in regs) {
      const r = regs[rk];
      if (!r.provinces.length) continue;
      const cur = bestRegByEmp[r.overlord];
      if (!cur || r.pop > cur.pop) bestRegByEmp[r.overlord] = r;
    }
    for (const ek in bestRegByEmp) {
      const emp = emps[ek], reg = bestRegByEmp[ek];
      if (!emp || !reg) continue;
      let sx = 0, sy = 0, n = 0;
      for (const pid of reg.provinces) { const c = centers[pid]; if (c) { sx += c[0]; sy += c[1]; n++; } }
      if (!n) continue;
      const [x, y] = worldToScreen(sx / n, sy / n);
      if (x < -40 || x > w + 40 || y < -20 || y > h + 20) continue;
      candidates.push({ text: emp.name, x, y, weight: emp.pop, size: 11 });
    }
  } else {
    for (const rk in regs) {
      const reg = regs[rk];
      if (!reg.provinces.length) continue;
      let sx = 0, sy = 0, n = 0;
      for (const pid of reg.provinces) { const c = centers[pid]; if (c) { sx += c[0]; sy += c[1]; n++; } }
      if (!n) continue;
      const [x, y] = worldToScreen(sx / n, sy / n);
      if (x < -40 || x > w + 40 || y < -20 || y > h + 20) continue;
      candidates.push({ text: reg.name, x, y, weight: reg.pop, size: 10 });
    }
  }

  candidates.sort((a, b) => b.weight - a.weight);
  const placed = [];
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.lineJoin = 'round';
  for (const c of candidates) {
    ctx.font = `700 ${c.size}px "Segoe UI", sans-serif`;
    const tw = ctx.measureText(c.text).width + 6;
    const th = c.size + 4;
    const box = [c.x - tw/2, c.y - th/2, c.x + tw/2, c.y + th/2];
    let hit = false;
    for (const pb of placed) {
      if (!(box[2] < pb[0] || box[0] > pb[2] || box[3] < pb[1] || box[1] > pb[3])) { hit = true; break; }
    }
    if (hit) continue;
    placed.push(box);
    ctx.lineWidth = 3.2;
    ctx.strokeStyle = 'rgba(0,0,0,0.88)';
    ctx.strokeText(c.text, c.x, c.y);
    ctx.fillStyle = '#f8fbff';
    ctx.fillText(c.text, c.x, c.y);
  }
}

function draw() {
  if (!GEOM || !STATE) return;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  ctx.fillStyle = '#0c1d30';
  ctx.fillRect(0, 0, w, h);

  if (GRID) {
    if (RASTER_DIRTY) rebuildRaster();
    const s = worldScale();
    const dx = w / 2 - cam.cx * s;
    const dy = h / 2 - cam.cy * s;
    ctx.imageSmoothingEnabled = cam.zoom < 1.8;
    ctx.drawImage(OFFSCREEN, dx, dy, GRID_W * s, GRID_H * s);
    drawHoverOverlay(dx, dy, s);
  } else {
    const p2r = STATE.provToReg, regs = STATE.regions, emps = STATE.empires;
    let maxDens = 1;
    for (const rk in regs) { if (regs[rk].provinces.length) maxDens = Math.max(maxDens, regs[rk].pop / regs[rk].provinces.length); }
    const maxLogPop = Math.log10(maxDens + 1);
    for (const pid in GEOM.polys) {
      const poly = GEOM.polys[pid], rk = p2r[pid], reg = regs[rk];
      if (!reg) continue;
      const [r, g, b] = computeProvColor(pid, rk, reg, emps[reg.overlord], maxLogPop);
      const fill = `rgb(${r},${g},${b})`;
      ctx.beginPath();
      for (let i = 0; i < poly.length; i++) {
        const [sx, sy] = worldToScreen(poly[i][0], poly[i][1]);
        if (i === 0) ctx.moveTo(sx, sy); else ctx.lineTo(sx, sy);
      }
      ctx.closePath();
      ctx.fillStyle = fill; ctx.fill();
      ctx.strokeStyle = fill; ctx.lineWidth = 0.6; ctx.stroke();
      if (selectedProvs.has(pid)) { ctx.fillStyle = 'rgba(255,230,80,0.42)'; ctx.fill(); }
      else if (selectedRegions.has(rk)) { ctx.fillStyle = 'rgba(255,255,255,0.24)'; ctx.fill(); }
      else if (pid === hoverProv) { ctx.fillStyle = 'rgba(255,255,255,0.14)'; ctx.fill(); }
    }
    ctx.beginPath();
    for (const pid in GEOM.taggedEdges) {
      const r1 = p2r[pid], o1 = regs[r1]?.overlord;
      for (const [lo1, la1, lo2, la2, tag] of GEOM.taggedEdges[pid]) {
        const r2 = tag === 'clip' ? null : p2r[tag];
        const o2 = r2 ? regs[r2]?.overlord : null;
        if (tag === 'clip' || o1 !== o2) {
          const [x1, y1] = worldToScreen(lo1, la1), [x2, y2] = worldToScreen(lo2, la2);
          ctx.moveTo(x1, y1); ctx.lineTo(x2, y2);
        }
      }
    }
    ctx.strokeStyle = 'rgba(5,8,12,0.9)'; ctx.lineWidth = 1.6; ctx.stroke();
  }

  drawSmartLabels(w, h);
  updateLegend();

  if (isBoxing && boxStart && boxCur) {
    const bx = Math.min(boxStart.x, boxCur.x), by = Math.min(boxStart.y, boxCur.y);
    const bw = Math.abs(boxCur.x - boxStart.x), bh = Math.abs(boxCur.y - boxStart.y);
    ctx.fillStyle = 'rgba(63,162,255,0.18)'; ctx.strokeStyle = '#3fa2ff'; ctx.lineWidth = 1.5;
    ctx.fillRect(bx, by, bw, bh); ctx.strokeRect(bx, by, bw, bh);
  }
}

function pointInPoly(x, y, poly) {
  let inside = false;
  for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
    const xi = poly[i][0], yi = poly[i][1], xj = poly[j][0], yj = poly[j][1];
    if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / ((yj - yi) || 1e-12) + xi)) inside = !inside;
  }
  return inside;
}

function hitTestProvince(sx, sy) {
  if (!GEOM) return null;
  const [wx, wy] = screenToWorld(sx, sy);
  if (GRID) {
    const gx = Math.floor(wx), gy = Math.floor(wy);
    if (gx < 0 || gy < 0 || gx >= GRID_W || gy >= GRID_H) return null;
    const pid = GRID[gy * GRID_W + gx];
    if (!pid) return null;
    const key = String(pid);
    return STATE.provToReg[key] ? key : null;
  }
  for (const pid in GEOM.polys) {
    if (pointInPoly(wx, wy, GEOM.polys[pid])) return pid;
  }
  return null;
}

function focusPoints(provIds) {
  if (!provIds.length || !GEOM) return;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, n = 0;
  for (const pid of provIds) {
    const c = GEOM.centers[pid];
    if (!c) continue;
    minX = Math.min(minX, c[0]); maxX = Math.max(maxX, c[0]);
    minY = Math.min(minY, c[1]); maxY = Math.max(maxY, c[1]);
    n++;
  }
  if (!n) return;
  cam.cx = (minX + maxX) / 2; cam.cy = (minY + maxY) / 2;
  if (GRID) {
    const spanX = Math.max(maxX - minX, 36), spanY = Math.max(maxY - minY, 26);
    const baseS = Math.min(canvas.clientWidth / GRID_W, canvas.clientHeight / GRID_H);
    cam.zoom = Math.max(1.0, Math.min(12.0, Math.min(canvas.clientWidth / (spanX * 2.1), canvas.clientHeight / (spanY * 2.1)) / baseS));
  } else {
    const spanX = Math.max(maxX - minX, 8), spanY = Math.max(maxY - minY, 6);
    const baseS = Math.min(canvas.clientWidth / 360, canvas.clientHeight / 170);
    cam.zoom = Math.max(1.0, Math.min(14.0, Math.min(canvas.clientWidth / (spanX * 1.8), canvas.clientHeight / (spanY * 1.8)) / baseS));
  }
  RASTER_DIRTY = true; draw();
}

function focusSelection() {
  const pids = [];
  if (selectedProvs.size) pids.push(...selectedProvs);
  else if (selectedRegions.size) {
    for (const rk of selectedRegions) if (STATE.regions[rk]) pids.push(...STATE.regions[rk].provinces);
  }
  if (pids.length) focusPoints(pids);
}

function computeComponents(pids) {
  const set = new Set(pids), seen = new Set();
  let comps = 0;
  for (const p of set) {
    if (seen.has(p)) continue;
    comps++;
    const stack = [p]; seen.add(p);
    while (stack.length) {
      const u = stack.pop();
      for (const nb of (GEOM.adj[u] || [])) if (set.has(nb) && !seen.has(nb)) { seen.add(nb); stack.push(nb); }
    }
  }
  return comps;
}

function checkCreateDupWarn() {
  const nm = document.getElementById('ccName').value.trim().toLowerCase();
  const hit = nm && Object.values(STATE.empires).some(e => e.name.toLowerCase() === nm);
  document.getElementById('ccDupWarn').style.display = hit ? 'block' : 'none';
}

function populateDropdowns() {
  const sortedEmps = Object.values(STATE.empires).sort((a, b) => a.name.localeCompare(b.name));
  const empOpts = sortedEmps.map(e => `<option value="${e.key}">${e.name}</option>`).join('');
  for (const id of ['inspOverlord', 'ccTemplate', 'annexTarget']) {
    const sel = document.getElementById(id), prev = sel.value;
    sel.innerHTML = empOpts;
    if (prev && STATE.empires[prev]) sel.value = prev;
  }
  const sortedRegs = Object.values(STATE.regions).sort((a, b) => a.name.localeCompare(b.name));
  const regOpts = sortedRegs.map(r => `<option value="${r.key}">${r.name} (${STATE.empires[r.overlord]?.name || r.overlord})</option>`).join('');
  for (const id of ['moveTarget', 'paintTarget']) {
    const sel = document.getElementById(id), prev = sel.value;
    sel.innerHTML = regOpts;
    if (prev && STATE.regions[prev]) sel.value = prev;
  }
  const cultOpts = STATE.cultures.map(c => `<option value="${c}">${c}</option>`).join('');
  for (const id of ['cInspCulture', 'inspCulture']) {
    const sel = document.getElementById(id), prev = sel.value;
    sel.innerHTML = cultOpts;
    if (prev && STATE.cultures.includes(prev)) sel.value = prev;
  }
  const ccCSel = document.getElementById('ccCulture'), ccCPrev = ccCSel.value;
  ccCSel.innerHTML = `<option value="">(Same as template)</option>` + cultOpts;
  if (ccCPrev) ccCSel.value = ccCPrev;

  document.getElementById('flagList').innerHTML = STATE.flags.map(f => `<option value="${f}">`).join('');
}

async function loadScenList() {
  const data = await api('/api/scenarios');
  const sel = document.getElementById('scenSelect');
  if (!data.scenarios || !data.scenarios.length) {
    sel.innerHTML = `<option value="">(No .sav found — enter path)</option>`;
    sel.title = 'No .sav files auto-detected. Paste a .sav path in the box next to this dropdown and click Load.';
    return;
  }
  const byGrp = {};
  for (const s of data.scenarios) (byGrp[s.group] = byGrp[s.group] || []).push(s);
  sel.innerHTML = Object.entries(byGrp).map(([grp, list]) =>
    `<optgroup label="${grp}">` + list.map(s => `<option value="${s.path}" ${STATE && STATE.inputPath && s.path.toLowerCase() === STATE.inputPath.toLowerCase() ? 'selected' : ''}>${s.name}</option>`).join('') + `</optgroup>`
  ).join('');
  sel.title = sel.value || 'Pick a scenario or save to load';
}

document.getElementById('scenSelect').onchange = () => {
  const sel = document.getElementById('scenSelect');
  document.getElementById('scenPathInput').value = '';
  sel.title = sel.value || 'Pick a scenario or save to load';
};

document.getElementById('scenPathInput').addEventListener('keydown', ev => {
  if (ev.key === 'Enter') document.getElementById('btnLoadScen').click();
});

function syncUI() {
  if (!STATE) return;
  const loaded = STATE.loaded !== false;
  document.getElementById('emptyBanner').style.display = loaded ? 'none' : 'flex';
  lastOutputPath = STATE.outputPath || '';
  const outEl = document.getElementById('outPath');
  outEl.value = loaded ? shortPathName(STATE.outputPath) : '';
  outEl.placeholder = 'output_edited.sav';
  outEl.title = loaded ? STATE.outputPath : 'Load a .sav first';
  outEl.disabled = !loaded;
  document.getElementById('btnSave').disabled = !loaded;
  document.getElementById('btnUndo').disabled = !loaded || !STATE.canUndo;
  document.getElementById('btnRedo').disabled = !loaded || !STATE.canRedo;

  const v = STATE.validation;
  const vb = document.getElementById('valBadge');
  if (!loaded) { vb.className = 'badge warn'; vb.textContent = 'No .sav loaded'; }
  else if (!v.ok) { vb.className = 'badge err'; vb.textContent = v.errors.length + ' Error(s)'; }
  else if (v.emptyEmpireCount > 0) { vb.className = 'badge warn'; vb.textContent = `${v.emptyEmpireCount} Empty Country`; }
  else if (v.warnings.length) { vb.className = 'badge warn'; vb.textContent = 'OK (' + v.warnings.length + ' warn)'; }
  else { vb.className = 'badge ok'; vb.textContent = 'Valid (' + v.regionCount + 'R / ' + v.empireCount + 'C)'; }

  populateDropdowns();
  checkCreateDupWarn();
  RASTER_DIRTY = true;
  renderLeftList();
  renderRightPanel();
  draw();
}

function renderLeftList() {
  const q = document.getElementById('listSearch').value.trim().toLowerCase();
  const c = document.getElementById('listContainer');
  const purgeBtn = document.getElementById('btnPurgeEmpty');
  const filterBar = document.getElementById('regFilterBar');

  if (leftTab === 'empires') {
    filterBar.style.display = 'none';
    if (STATE && STATE.validation.emptyEmpireCount > 0) {
      purgeBtn.style.display = 'block';
      purgeBtn.textContent = `Purge Empty (${STATE.validation.emptyEmpireCount})`;
    } else purgeBtn.style.display = 'none';

    const nameCounts = {};
    for (const e of Object.values(STATE.empires)) {
      const k = e.name.toLowerCase();
      nameCounts[k] = (nameCounts[k] || 0) + 1;
    }
    const items = Object.values(STATE.empires)
      .filter(e => !q || e.name.toLowerCase().includes(q) || e.key.toLowerCase().includes(q))
      .sort((a, b) => (a.regionCount === 0 ? -1 : 0) - (b.regionCount === 0 ? -1 : 0) || b.pop - a.pop);
    c.innerHTML = items.map(e => {
      const isDup = nameCounts[e.name.toLowerCase()] > 1;
      const sel = selectedCountry === e.key ? ' selected' : '';
      const emptyCls = e.regionCount === 0 ? ' empty-emp' : '';
      const delBtn = e.regionCount === 0 ? `<button class="danger xs" data-del="${e.key}">Delete</button>` : '';
      return `
        <div class="list-item${sel}${emptyCls}" data-ek="${e.key}">
          <div class="swatch" style="background:${e.color}"></div>
          <div class="item-main">
            <div class="item-title">${e.name}${isDup ? ` <span class="dup-key">(${e.key})</span>` : ''}</div>
            <div class="item-sub">${e.regionCount} region(s) &middot; ${fmtPop(e.pop)} pop</div>
          </div>
          ${delBtn}
        </div>`;
    }).join('');
    c.querySelectorAll('[data-del]').forEach(btn => {
      btn.onclick = ev => {
        ev.stopPropagation();
        runAction('/api/delete_country', { empire_key: btn.dataset.del }, r => `Deleted '${r.result.deleted}'`);
      };
    });
    c.querySelectorAll('.list-item').forEach(el => {
      el.onclick = () => {
        const ek = el.dataset.ek;
        selectedCountry = ek; selectedProvs.clear(); selectedRegions.clear();
        const provs = [];
        for (const r of Object.values(STATE.regions)) {
          if (r.overlord === ek) { selectedRegions.add(r.key); provs.push(...r.provinces); }
        }
        RASTER_DIRTY = true; if (provs.length) focusPoints(provs);
        renderLeftList(); renderRightPanel(); draw();
      };
    });
  } else {
    purgeBtn.style.display = 'none';
    filterBar.style.display = 'flex';
    const sortBy = document.getElementById('regSort').value;
    let items = Object.values(STATE.regions)
      .filter(r => !q || r.name.toLowerCase().includes(q) || r.key.toLowerCase().includes(q) || (STATE.empires[r.overlord]?.name || '').toLowerCase().includes(q));
    if (regFilter === 'ge3') items = items.filter(r => r.provinces.length >= 3);
    else if (regFilter === 'disc') items = items.filter(r => r.components > 1);
    else if (regFilter === 'cap') items = items.filter(r => r.isCapitalOf.length > 0);
    items.sort((a, b) => sortBy === 'provs' ? b.provinces.length - a.provinces.length : (sortBy === 'name' ? a.name.localeCompare(b.name) : b.pop - a.pop));

    c.innerHTML = items.map(r => {
      const emp = STATE.empires[r.overlord];
      const sel = selectedRegions.has(r.key) ? ' selected' : '';
      const badge = r.isCapitalOf.length ? ' ★' : (r.components > 1 ? ` ⚠${r.components}` : '');
      return `
        <div class="list-item${sel}" data-rk="${r.key}">
          <div class="swatch" style="background:${emp ? emp.color : '#666'}"></div>
          <div class="item-main">
            <div class="item-title">${r.name}${badge}</div>
            <div class="item-sub">${emp ? emp.name : r.overlord} &middot; ${r.provinces.length}P &middot; ${fmtPop(r.pop)}</div>
          </div>
        </div>`;
    }).join('');
    c.querySelectorAll('.list-item').forEach(el => {
      el.onclick = ev => {
        const rk = el.dataset.rk;
        if (!ev.shiftKey) { selectedRegions.clear(); selectedProvs.clear(); }
        selectedRegions.add(rk);
        selectedCountry = STATE.regions[rk]?.overlord || null;
        RASTER_DIRTY = true; if (STATE.regions[rk]) focusPoints(STATE.regions[rk].provinces);
        renderLeftList(); renderRightPanel(); draw();
      };
    });
  }
}

function renderRightPanel() {
  const rkArr = Array.from(selectedRegions);
  const pArr = Array.from(selectedProvs);
  document.getElementById('selCountLabel').textContent =
    pArr.length ? `${pArr.length} province(s)` : (rkArr.length ? `${rkArr.length} region(s)` : (selectedCountry ? '1 country' : 'none'));

  let inspRk = null;
  if (rkArr.length === 1 && pArr.length === 0) inspRk = rkArr[0];
  else if (pArr.length > 0) {
    const parentRegs = new Set(pArr.map(pid => STATE.provToReg[pid]));
    if (parentRegs.size === 1) inspRk = Array.from(parentRegs)[0];
  }
  let cInspKey = selectedCountry;
  if (inspRk && STATE.regions[inspRk]) cInspKey = STATE.regions[inspRk].overlord;
  else if (rkArr.length > 0) {
    const ovs = new Set(rkArr.map(rk => STATE.regions[rk]?.overlord).filter(Boolean));
    if (ovs.size === 1) cInspKey = Array.from(ovs)[0];
  }

  const cCard = document.getElementById('cardCountryInsp');
  if (cInspKey && STATE.empires[cInspKey]) {
    const emp = STATE.empires[cInspKey];
    cCard.style.display = 'flex';
    document.getElementById('cInspKey').textContent = emp.key;
    document.getElementById('cInspStats').textContent = `${emp.regionCount} region(s) · ${fmtPop(emp.pop)} pop`;
    document.getElementById('cInspName').value = emp.name;
    document.getElementById('cInspColor').value = emp.color;
    document.getElementById('cInspFlag').value = emp.flagKey || '';
    document.getElementById('cInspCulture').value = emp.primaryCulture || '';
    document.getElementById('btnDeleteCountry').style.display = emp.regionCount === 0 ? 'inline-block' : 'none';
  } else cCard.style.display = 'none';

  const inspCard = document.getElementById('cardInspector');
  if (inspRk && STATE.regions[inspRk]) {
    const r = STATE.regions[inspRk];
    inspCard.style.display = 'flex';
    document.getElementById('inspKey').textContent = r.key;
    document.getElementById('inspStats').textContent = `${r.provinces.length}P · ${fmtPop(r.pop)} · ${fmtPop(r.manpower)} MP`;
    document.getElementById('inspName').value = r.name;
    document.getElementById('inspPopMult').value = '1.0';
    document.getElementById('inspDev').value = r.development.toFixed(3);
    document.getElementById('inspEdu').value = r.education.toFixed(3);
    document.getElementById('inspCulture').value = r.majorityCulture || '';
    document.getElementById('inspOverlord').value = r.overlord;
    const bHtml = (r.isCapitalOf.length ? `<span class="pill cap">CAP</span> ` : '') + (r.isCore ? `<span class="pill core">CORE</span>` : '');
    document.getElementById('inspBadges').innerHTML = bHtml;
    document.getElementById('inspDeposits').innerHTML = r.deposits.map(d => `<span class="pill">${d[0]} (${d[1]})</span>`).join('');
    document.getElementById('selHint').textContent = `${r.name} — ${STATE.empires[r.overlord]?.name || r.overlord}`;
  } else {
    inspCard.style.display = 'none';
    document.getElementById('selHint').textContent = rkArr.length > 1
      ? `${rkArr.length} regions selected.`
      : (pArr.length ? `${pArr.length} provinces selected.` : (cInspKey && STATE.empires[cInspKey] ? `${STATE.empires[cInspKey].name}` : 'Click a region or province on the map.'));
  }

  let canSplit = false, contigTxt = '';
  if (pArr.length > 0) {
    const srcSet = new Set(pArr.map(pid => STATE.provToReg[pid]).filter(Boolean));
    if (srcSet.size === 1) {
      const sr = STATE.regions[Array.from(srcSet)[0]];
      if (sr && pArr.length < sr.provinces.length) {
        canSplit = true;
        const comps = computeComponents(pArr);
        contigTxt = comps === 1 ? '● contiguous' : `▲ ${comps} islands`;
        document.getElementById('splitWeight').value = Math.max(0.05, Math.min(0.95, pArr.length / sr.provinces.length)).toFixed(2);
        document.getElementById('splitWeightLbl').textContent = Math.round(parseFloat(document.getElementById('splitWeight').value) * 100) + '%';
      }
    }
  }
  document.getElementById('btnSplit').disabled = !canSplit;
  document.getElementById('splitContig').textContent = contigTxt;

  const canAuto = Boolean(inspRk && STATE.regions[inspRk] && STATE.regions[inspRk].provinces.length >= 4);
  document.getElementById('btnAutoSplit').disabled = !canAuto;

  const mergeOv = new Set(rkArr.map(rk => STATE.regions[rk]?.overlord).filter(Boolean));
  document.getElementById('btnMerge').disabled = !(rkArr.length >= 2 && mergeOv.size === 1);
  document.getElementById('btnMove').disabled = !(pArr.length > 0);
}

async function paintProvince(pid) {
  const tgt = document.getElementById('paintTarget').value;
  if (!pid || !tgt || STATE.provToReg[pid] === tgt || paintedThisDrag.has(pid)) return;
  paintedThisDrag.add(pid);
  const srcRk = STATE.provToReg[pid];
  const cross = STATE.regions[srcRk]?.overlord !== STATE.regions[tgt]?.overlord;
  try {
    const res = await api('/api/move_provinces', {
      province_ids: [pid], target_region_key: tgt, cross_border_confirmed: cross,
    });
    STATE = res.state;
    updateProvinceDirtyRect(pid);
    renderRightPanel();
    draw();
  } catch (err) {
    toast(err.message, true);
  }
}

function setModeBtns() {
  document.getElementById('btnModeReg').classList.toggle('active', !boxMode && !paintMode && selMode === 'region');
  document.getElementById('btnModeProv').classList.toggle('active', !boxMode && !paintMode && selMode === 'province');
  document.getElementById('btnBoxMode').classList.toggle('active', boxMode);
  document.getElementById('btnPaintMode').classList.toggle('paint-active', paintMode);
  document.getElementById('paintBar').style.display = paintMode ? 'flex' : 'none';
  RASTER_DIRTY = true; draw();
}

canvas.addEventListener('contextmenu', e => e.preventDefault());
canvas.addEventListener('mousedown', e => {
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  if (e.button === 1 || e.button === 2 || spaceDown) {
    isPanning = true; panStart = { x, y, cx: cam.cx, cy: cam.cy }; return;
  }
  if (paintMode && e.button === 0) {
    isPaintingDrag = true; paintedThisDrag.clear();
    paintProvince(hitTestProvince(x, y)); return;
  }
  if (boxMode && e.button === 0) {
    isBoxing = true; boxStart = { x, y }; boxCur = { x, y }; return;
  }
  if (e.button === 0) {
    const pid = hitTestProvince(x, y);
    if (!pid) {
      if (!e.shiftKey) { selectedRegions.clear(); selectedProvs.clear(); selectedCountry = null; RASTER_DIRTY = true; renderRightPanel(); draw(); }
      return;
    }
    const rk = STATE.provToReg[pid];
    if (selMode === 'region') {
      if (!e.shiftKey) { selectedRegions.clear(); selectedProvs.clear(); }
      if (selectedRegions.has(rk) && e.shiftKey) selectedRegions.delete(rk);
      else selectedRegions.add(rk);
    } else {
      if (!e.shiftKey) { selectedProvs.clear(); selectedRegions.clear(); }
      if (selectedProvs.has(pid) && e.shiftKey) selectedProvs.delete(pid);
      else selectedProvs.add(pid);
    }
    selectedCountry = STATE.regions[rk]?.overlord || null;
    RASTER_DIRTY = true; renderLeftList(); renderRightPanel(); draw();
  }
});

window.addEventListener('mousemove', e => {
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  if (isPanning && panStart) {
    const s = worldScale();
    cam.cx = panStart.cx - (x - panStart.x) / s;
    cam.cy = GRID ? (panStart.cy - (y - panStart.y) / s) : Math.max(-80, Math.min(80, panStart.cy + (y - panStart.y) / s));
    draw(); return;
  }
  if (isPaintingDrag && paintMode) {
    paintProvince(hitTestProvince(x, y)); return;
  }
  if (isBoxing && boxStart) { boxCur = { x, y }; draw(); return; }
  if (x >= 0 && y >= 0 && x <= rect.width && y <= rect.height && STATE) {
    const pid = hitTestProvince(x, y);
    if (pid !== hoverProv) { hoverProv = pid; if (!GRID) RASTER_DIRTY = true; draw(); }
    if (pid) {
      const rk = STATE.provToReg[pid], reg = STATE.regions[rk], emp = reg ? STATE.empires[reg.overlord] : null;
      const ter = STATE.provTerrain[pid] || '';
      tooltip.style.display = 'block';
      tooltip.style.left = Math.min(rect.width - 260, x + 14) + 'px';
      tooltip.style.top = Math.min(rect.height - 80, y + 14) + 'px';
      tooltip.innerHTML = `<b>${reg ? reg.name : rk}</b><div class="meta">${emp ? emp.name : ''} &middot; Prov #${pid}${ter ? ' &middot; ' + ter : ''} &middot; ${reg ? fmtPop(reg.pop) : '?'} pop</div>`;
    } else tooltip.style.display = 'none';
  }
});

window.addEventListener('mouseup', e => {
  if (isPanning) { isPanning = false; panStart = null; }
  if (isPaintingDrag) { isPaintingDrag = false; paintedThisDrag.clear(); syncUI(); }
  if (isBoxing && boxStart && boxCur) {
    const bx1 = Math.min(boxStart.x, boxCur.x), bx2 = Math.max(boxStart.x, boxCur.x);
    const by1 = Math.min(boxStart.y, boxCur.y), by2 = Math.max(boxStart.y, boxCur.y);
    if (!e.shiftKey) { selectedProvs.clear(); selectedRegions.clear(); }
    for (const pid in GEOM.centers) {
      const [sx, sy] = worldToScreen(GEOM.centers[pid][0], GEOM.centers[pid][1]);
      if (sx >= bx1 && sx <= bx2 && sy >= by1 && sy <= by2) {
        if (selMode === 'province') selectedProvs.add(pid);
        else if (STATE.provToReg[pid]) selectedRegions.add(STATE.provToReg[pid]);
      }
    }
    isBoxing = false; boxStart = null; boxCur = null;
    RASTER_DIRTY = true; renderLeftList(); renderRightPanel(); draw();
  }
});

canvas.addEventListener('wheel', e => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const x = e.clientX - rect.left, y = e.clientY - rect.top;
  const [wxB, wyB] = screenToWorld(x, y);
  const oldProvB = cam.zoom >= 2.2;
  cam.zoom = Math.max(0.85, Math.min(18.0, cam.zoom * (e.deltaY < 0 ? 1.24 : 1 / 1.24)));
  const [wxA, wyA] = screenToWorld(x, y);
  cam.cx += (wxB - wxA); cam.cy += (wyB - wyA);
  if ((cam.zoom >= 2.2) !== oldProvB) RASTER_DIRTY = true;
  draw();
}, { passive: false });

window.addEventListener('keydown', e => {
  const inInput = ['INPUT', 'SELECT', 'TEXTAREA'].includes(e.target.tagName);
  if (e.code === 'Space' && !inInput) spaceDown = true;
  if (e.key === 'Escape') {
    boxMode = false; paintMode = false; selectedRegions.clear(); selectedProvs.clear(); selectedCountry = null;
    setModeBtns(); renderLeftList(); renderRightPanel(); draw();
  }
  if (!inInput && e.key.toLowerCase() === 'f') focusSelection();
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z' && !inInput) { e.preventDefault(); doUndo(); }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'y' && !inInput) { e.preventDefault(); doRedo(); }
});
window.addEventListener('keyup', e => { if (e.code === 'Space') spaceDown = false; });

window.addEventListener('beforeunload', e => {
  if (STATE && STATE.dirty) { e.preventDefault(); e.returnValue = ''; }
});

function setColorMode(mode) {
  colorMode = mode;
  document.getElementById('btnColorPol').classList.toggle('active', mode === 'political');
  document.getElementById('btnColorReg').classList.toggle('active', mode === 'regions');
  document.getElementById('btnColorPop').classList.toggle('active', mode === 'pop');
  document.getElementById('btnColorTer').classList.toggle('active', mode === 'terrain');
  RASTER_DIRTY = true; draw();
}
document.getElementById('btnColorPol').onclick = () => setColorMode('political');
document.getElementById('btnColorReg').onclick = () => setColorMode('regions');
document.getElementById('btnColorPop').onclick = () => setColorMode('pop');
document.getElementById('btnColorTer').onclick = () => setColorMode('terrain');

document.getElementById('btnModeReg').onclick = () => { selMode = 'region'; boxMode = false; paintMode = false; setModeBtns(); };
document.getElementById('btnModeProv').onclick = () => { selMode = 'province'; boxMode = false; paintMode = false; setModeBtns(); };
document.getElementById('btnBoxMode').onclick = () => { boxMode = !boxMode; if (boxMode) paintMode = false; setModeBtns(); };
document.getElementById('btnPaintMode').onclick = () => {
  paintMode = !paintMode;
  if (paintMode) {
    boxMode = false;
    if (selectedRegions.size === 1) document.getElementById('paintTarget').value = Array.from(selectedRegions)[0];
  }
  setModeBtns();
};
document.getElementById('btnClearSel').onclick = () => {
  selectedRegions.clear(); selectedProvs.clear(); selectedCountry = null;
  RASTER_DIRTY = true; renderLeftList(); renderRightPanel(); draw();
};

document.getElementById('tabEmpires').onclick = () => {
  leftTab = 'empires';
  document.getElementById('tabEmpires').classList.add('active');
  document.getElementById('tabRegions').classList.remove('active');
  renderLeftList();
};
document.getElementById('tabRegions').onclick = () => {
  leftTab = 'regions';
  document.getElementById('tabRegions').classList.add('active');
  document.getElementById('tabEmpires').classList.remove('active');
  renderLeftList();
};
document.getElementById('listSearch').oninput = renderLeftList;
document.getElementById('regSort').onchange = renderLeftList;
document.querySelectorAll('[data-rf]').forEach(btn => {
  btn.onclick = () => {
    regFilter = btn.dataset.rf;
    document.querySelectorAll('[data-rf]').forEach(b => b.classList.toggle('active', b === btn));
    renderLeftList();
  };
});
document.getElementById('ccName').oninput = checkCreateDupWarn;
document.getElementById('splitWeight').oninput = e => {
  document.getElementById('splitWeightLbl').textContent = Math.round(parseFloat(e.target.value) * 100) + '%';
};

async function runAction(url, body, okMsg) {
  try {
    const res = await api(url, body);
    STATE = res.state;
    if (okMsg) toast(typeof okMsg === 'function' ? okMsg(res) : okMsg);
    syncUI();
  } catch (err) { toast(err.message, true); }
}

function doUndo() { return runAction('/api/undo', {}, 'Undone'); }
function doRedo() { return runAction('/api/redo', {}, 'Redone'); }
document.getElementById('btnUndo').onclick = doUndo;
document.getElementById('btnRedo').onclick = doRedo;

document.getElementById('btnLoadScen').onclick = async () => {
  const customPath = document.getElementById('scenPathInput').value.trim();
  const path = customPath || document.getElementById('scenSelect').value;
  if (!path) return toast('Pick a scenario or enter a .sav file path first.', true);
  if (STATE && STATE.dirty && !confirm('Discard unsaved changes and load ' + shortPathName(path) + '?')) return;
  try {
    const res = await api('/api/load_scenario', { input_path: path });
    GEOM = res.geometry; STATE = res.state;
    if (GEOM.mode === 'raster' && !GRID) {
      const r = await fetch('/api/map_grid');
      if (r.ok) {
        GRID_W = parseInt(r.headers.get('X-Map-Width'), 10);
        GRID_H = parseInt(r.headers.get('X-Map-Height'), 10);
        GRID = new Uint16Array(await r.arrayBuffer());
        cam.cx = GRID_W / 2; cam.cy = GRID_H * 0.45; cam.zoom = 1.0;
      }
    }
    selectedRegions.clear(); selectedProvs.clear(); selectedCountry = null;
    toast('Loaded ' + shortPathName(path));
    syncUI();
    await loadScenList();
  } catch (err) { toast(err.message, true); }
};

document.getElementById('btnPurgeEmpty').onclick = () =>
  runAction('/api/purge_empty', {}, r => `Purged ${r.result.deleted.length} empty country(s)`);

document.getElementById('btnEditCountry').onclick = () =>
  runAction('/api/edit_country', {
    empire_key: document.getElementById('cInspKey').textContent,
    name: document.getElementById('cInspName').value,
    color_hex: document.getElementById('cInspColor').value,
    flag_key: document.getElementById('cInspFlag').value,
    primary_culture: document.getElementById('cInspCulture').value,
  }, 'Country updated');

document.getElementById('btnAnnex').onclick = () => {
  const src = document.getElementById('cInspKey').textContent;
  const tgt = document.getElementById('annexTarget').value;
  const del = document.getElementById('annexDelSrc').checked;
  runAction('/api/annex_country', { source_emp_key: src, target_emp_key: tgt, delete_empty_source: del }, r => {
    selectedRegions.clear(); selectedProvs.clear(); selectedCountry = tgt;
    return `Annexed ${r.result.moved.length} region(s) into '${tgt}'`;
  });
};

document.getElementById('btnDeleteCountry').onclick = () => {
  const ek = document.getElementById('cInspKey').textContent;
  runAction('/api/delete_country', { empire_key: ek }, r => {
    if (selectedCountry === ek) selectedCountry = null;
    return `Deleted '${r.result.deleted}'`;
  });
};

document.getElementById('btnApplyInsp').onclick = () =>
  runAction('/api/edit_region', {
    region_key: document.getElementById('inspKey').textContent,
    name: document.getElementById('inspName').value,
    pop_multiplier: parseFloat(document.getElementById('inspPopMult').value) || 1.0,
    development: parseFloat(document.getElementById('inspDev').value),
    education: parseFloat(document.getElementById('inspEdu').value),
  }, 'Region updated');

document.getElementById('btnSetCapital').onclick = () =>
  runAction('/api/set_capital', { region_key: document.getElementById('inspKey').textContent }, 'Capital updated');

document.getElementById('btnMakeCore').onclick = () =>
  runAction('/api/make_core', { region_key: document.getElementById('inspKey').textContent }, 'Region cored');

document.getElementById('btnSetCulture').onclick = () =>
  runAction('/api/set_region_culture', {
    region_key: document.getElementById('inspKey').textContent,
    culture_key: document.getElementById('inspCulture').value,
    share: parseFloat(document.getElementById('inspCultShare').value),
  }, 'Region culture updated');

document.getElementById('btnChangeOverlord').onclick = () =>
  runAction('/api/change_overlord', {
    region_key: document.getElementById('inspKey').textContent,
    new_overlord_key: document.getElementById('inspOverlord').value,
  }, 'Overlord changed');

document.getElementById('btnFocusOverlord').onclick = () => {
  const rk = document.getElementById('inspKey').textContent;
  if (STATE.regions[rk]) { selectedCountry = STATE.regions[rk].overlord; renderRightPanel(); }
};

document.getElementById('btnSplit').onclick = () => {
  const pArr = Array.from(selectedProvs);
  runAction('/api/split', {
    source_region_key: STATE.provToReg[pArr[0]], province_ids: pArr,
    new_name: document.getElementById('splitName').value,
    weight_pop: parseFloat(document.getElementById('splitWeight').value),
  }, r => {
    selectedProvs.clear(); selectedRegions.clear(); selectedRegions.add(r.result.new_key);
    return `Split off '${r.result.new_key}'`;
  });
};

document.getElementById('btnAutoSplit').onclick = () => {
  const rk = document.getElementById('inspKey').textContent;
  const n = parseInt(document.getElementById('autoSplitN').value, 10) || 2;
  runAction('/api/auto_split', { region_key: rk, n_pieces: n }, r => {
    selectedProvs.clear(); selectedRegions.clear();
    r.result.keys.forEach(k => selectedRegions.add(k));
    return `Auto-split into ${r.result.keys.length} pieces`;
  });
};

document.getElementById('btnMerge').onclick = () =>
  runAction('/api/merge', {
    region_keys: Array.from(selectedRegions), merged_name: document.getElementById('mergeName').value,
  }, r => {
    selectedRegions.clear(); selectedRegions.add(r.result.survivor);
    return `Merged into '${r.result.survivor}'`;
  });

document.getElementById('btnMove').onclick = () =>
  runAction('/api/move_provinces', {
    province_ids: Array.from(selectedProvs), target_region_key: document.getElementById('moveTarget').value,
    cross_border_confirmed: document.getElementById('moveCrossConfirm').checked,
  }, r => { selectedProvs.clear(); return `Moved ${r.result.moved_count} province(s)`; });

document.getElementById('btnCreateCountry').onclick = () =>
  runAction('/api/create_country', {
    name: document.getElementById('ccName').value,
    color_hex: document.getElementById('ccColor').value,
    template_empire_key: document.getElementById('ccTemplate').value,
    flag_key: document.getElementById('ccFlag').value,
    primary_culture: document.getElementById('ccCulture').value || null,
    region_keys: Array.from(selectedRegions), province_ids: Array.from(selectedProvs),
  }, r => {
    selectedProvs.clear(); selectedRegions.clear();
    selectedCountry = r.result.empire_key;
    r.result.regions.forEach(rk => selectedRegions.add(rk));
    return `Created country '${r.result.empire_key}'`;
  });

document.getElementById('btnSave').onclick = async () => {
  try {
    const val = document.getElementById('outPath').value.trim();
    const target = (val && val !== shortPathName(lastOutputPath)) ? val : lastOutputPath;
    const res = await api('/api/save', { output_path: target });
    STATE = res.state;
    toast(`Saved ${shortPathName(res.result.path)} (${(res.result.bytes/1e6).toFixed(2)} MB)`);
    syncUI();
  } catch (err) { toast(err.message, true); }
};

document.getElementById('btnLog').onclick = () => window.open('/api/export_log', '_blank');

document.getElementById('valBadge').onclick = () => {
  const v = STATE.validation;
  let html = `<div class="kv"><span>Regions</span><b>${v.regionCount}</b></div>
    <div class="kv"><span>Empires (${v.emptyEmpireCount} empty)</span><b>${v.empireCount}</b></div>
    <div class="kv"><span>Assigned Earth Provinces</span><b>${v.assignedProvinces}</b></div>
    <div class="kv"><span>Total Pop (Delta)</span><b>${fmtPop(v.totalPop)} (${v.popDelta >= 0 ? '+' : ''}${v.popDelta})</b></div>
    <div class="kv"><span>Total Manpower (Delta)</span><b>${fmtPop(v.totalManpower)} (${v.manpowerDelta >= 0 ? '+' : ''}${v.manpowerDelta})</b></div>`;
  if (v.errors.length) html += `<h3 style="color:var(--danger);margin-top:10px;">Errors</h3><ul>${v.errors.map(e => `<li>${e}</li>`).join('')}</ul>`;
  if (v.warnings.length) html += `<h3 style="color:var(--warn);margin-top:10px;">Warnings</h3><ul>${v.warnings.map(e => `<li>${e}</li>`).join('')}</ul>`;
  if (v.preexistingBadCaps.length) html += `<div class="hint" style="margin-top:8px;">Pre-existing vanilla bad CapitalRegion keys (ignored): ${v.preexistingBadCaps.join(', ')}</div>`;
  document.getElementById('valBody').innerHTML = html;
  document.getElementById('valModal').style.display = 'flex';
};

window.addEventListener('resize', resizeCanvas);
(async () => {
  const init = await api('/api/init');
  GEOM = init.geometry; STATE = init.state;
  if (GEOM.mode === 'raster') {
    const r = await fetch('/api/map_grid');
    GRID_W = parseInt(r.headers.get('X-Map-Width'), 10);
    GRID_H = parseInt(r.headers.get('X-Map-Height'), 10);
    GRID = new Uint16Array(await r.arrayBuffer());
    computeProvBboxes();
    cam.cx = GRID_W / 2; cam.cy = GRID_H * 0.45; cam.zoom = 1.0;
  } else {
    cam.cx = 10; cam.cy = 24; cam.zoom = 1.0;
  }
  await loadScenList();
  resizeCanvas();
  syncUI();
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------

def make_handler(editor_state):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send_json(self, obj, status=200):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self):
            ln_hdr = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(ln_hdr) if ln_hdr > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    data = INDEX_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/init":
                    self._send_json(editor_state.get_init_payload())
                elif path == "/api/scenarios":
                    self._send_json({"scenarios": discover_scenarios()})
                elif path == "/api/map_grid":
                    raw, w, h = editor_state.get_map_grid_bytes()
                    if raw is None:
                        return self._send_json({"error": "No raster map grid loaded"}, 404)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("X-Map-Width", str(w))
                    self.send_header("X-Map-Height", str(h))
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                elif path == "/api/state":
                    self._send_json(editor_state.get_state_payload())
                elif path == "/api/export_log":
                    data = json.dumps(editor_state.export_action_log(), indent=2).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Disposition", 'attachment; filename="region_editor_log.json"')
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    self._send_json({"error": "Not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path == "/api/load_scenario":
                    init_p = editor_state.load_scenario(body["input_path"], body.get("output_path"))
                    return self._send_json({"ok": True, **init_p})
                if path == "/api/edit_region":
                    res = editor_state.edit_region(
                        body["region_key"],
                        name=body.get("name"),
                        pop_multiplier=body.get("pop_multiplier"),
                        pop_target=body.get("pop_target"),
                        scale_manpower=body.get("scale_manpower", True),
                        development=body.get("development"),
                        education=body.get("education"),
                    )
                elif path == "/api/set_capital":
                    res = editor_state.set_capital(body["region_key"])
                elif path == "/api/make_core":
                    res = editor_state.make_core(body["region_key"])
                elif path == "/api/set_region_culture":
                    res = editor_state.set_region_culture(
                        body["region_key"], body["culture_key"], share=body.get("share", 1.0)
                    )
                elif path == "/api/edit_country":
                    res = editor_state.edit_country(
                        body["empire_key"],
                        name=body.get("name"),
                        color_hex=body.get("color_hex"),
                        flag_key=body.get("flag_key"),
                        primary_culture=body.get("primary_culture"),
                    )
                elif path == "/api/annex_country":
                    res = editor_state.annex_country(
                        body["source_emp_key"],
                        body["target_emp_key"],
                        delete_empty_source=bool(body.get("delete_empty_source")),
                    )
                elif path == "/api/delete_country":
                    res = editor_state.delete_country(body["empire_key"])
                elif path == "/api/purge_empty":
                    res = editor_state.purge_empty_countries()
                elif path == "/api/change_overlord":
                    res = editor_state.change_overlord(body["region_key"], body["new_overlord_key"])
                elif path == "/api/split":
                    res = editor_state.split_region(
                        body["source_region_key"], body["province_ids"], body["new_name"],
                        weight_pop=body.get("weight_pop"), new_key=body.get("new_key"),
                    )
                elif path == "/api/auto_split":
                    res = editor_state.auto_split_region(body["region_key"], body["n_pieces"])
                elif path == "/api/merge":
                    res = editor_state.merge_regions(body["region_keys"], merged_name=body.get("merged_name"))
                elif path == "/api/move_provinces":
                    res = editor_state.move_provinces(
                        body["province_ids"], body["target_region_key"],
                        cross_border_confirmed=bool(body.get("cross_border_confirmed")),
                    )
                elif path == "/api/create_country":
                    res = editor_state.create_country(
                        body["name"], body["color_hex"], body["template_empire_key"],
                        region_keys=body.get("region_keys"), province_ids=body.get("province_ids"),
                        split_name=body.get("split_name"), flag_key=body.get("flag_key"),
                        primary_culture=body.get("primary_culture"),
                    )
                elif path == "/api/undo":
                    res = editor_state.undo()
                    if not res.get("ok"):
                        return self._send_json({"error": res["error"]}, 400)
                elif path == "/api/redo":
                    res = editor_state.redo()
                    if not res.get("ok"):
                        return self._send_json({"error": res["error"]}, 400)
                elif path == "/api/save":
                    res = editor_state.save_to(body.get("output_path"))
                else:
                    return self._send_json({"error": "Not found"}, 404)
                self._send_json({"ok": True, "result": res, "state": editor_state.get_state_payload()})
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)

    return Handler


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    default_geom = os.path.join(HERE, "earth_geom.json")
    default_grid = os.path.join(HERE, "earth_prov_grid.bin")

    ap = argparse.ArgumentParser(description="SN2 Visual HTML5 + Python Scenario Region & Country Editor")
    ap.add_argument("--input", default=None, help="Source .sav file (read-only; auto-detected if omitted)")
    ap.add_argument("--output", default=None, help="Target .sav file (never overwrites base scenarios)")
    ap.add_argument("--geom", default=default_geom, help="Path to earth_geom.json")
    ap.add_argument("--map-grid", default=default_grid, help="Path to optional earth_prov_grid.bin (real Miller coastlines)")
    ap.add_argument("--port", type=int, default=8765, help="Local HTTP server port")
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open the web browser")
    args = ap.parse_args()

    if args.input and not os.path.isfile(args.input):
        print(f"Warning: --input '{args.input}' not found; searching for available .sav files...")

    state = ScenarioEditorState(None, None, args.geom, map_grid_path=args.map_grid)
    candidates = pick_initial_scenario(args.input)
    for cand in candidates:
        try:
            print(f"Loading {cand} ...")
            state.load_scenario(cand, args.output)
            break
        except (OSError, PermissionError, ValueError) as exc:
            print(f"Warning: Could not load '{cand}': {exc}")

    if not state.loaded:
        print("No .sav scenario auto-loaded. Server starting in empty mode — use the top bar to load a .sav file.")
    else:
        v = state.validate()
        if state.map_data["mode"] == "raster":
            map_desc = f"Real Earth Miller raster ({state.map_data['width']}x{state.map_data['height']}, {len(state.map_data['centers'])} prov centroids)"
        else:
            map_desc = f"Edge-tagged Voronoi fallback ({len(state.map_data['polys'])} polys)"
        print(f"Loaded: {v['empireCount']} empires ({v['emptyEmpireCount']} empty), {v['regionCount']} regions, "
              f"{v['assignedProvinces']} Earth provinces | Map: {map_desc}")
        print(f"Safe output target: {state.output_path}")

    server = ReusableThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"SN2 Visual Region Editor running at {url}  (Ctrl+C to stop)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
        server.server_close()


if __name__ == "__main__":
    main()
