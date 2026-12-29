"""
batch.py -- headless batch: every room.vox -> a downloadable .blend.

The .blend is the deliverable. STL and the printability report are opt-in
side outputs (`--stl`), because printing is a secondary use of the same
geometry.

    blender -b --factory-startup -P batch.py -- out/ --zip
    blender -b --factory-startup -P batch.py -- out/ --stl --print-size 180

Per input <room>/room.vox it writes <out>/<room>/:

    room.blend          the scene: colours, materials, applied bevel, ready to open
    room.json           content hash, counts, settings, mesh health
    room.stl            only with --stl
    parts/part*.stl     only with --stl --split-parts

Mesh health is always measured on the *applied* mesh:
  watertight  = 0 boundary edges, 0 non-manifold edges, 0 non-manifold vertices
The report never blocks a .blend by default; `--strict` turns failures into a
non-zero exit code for a build system.
"""

import argparse
import json
import os
import shutil
import struct
import sys
import time
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import hashlib
import math

import bmesh
import bpy
from mathutils import Vector

import vox_stylize as vs

NEIGHBOURS = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]


def extent(v):
    return (max(q[0] for q in v) - min(q[0] for q in v) + 1,
            max(q[1] for q in v) - min(q[1] for q in v) + 1,
            max(q[2] for q in v) - min(q[2] for q in v) + 1)


def clean_name(n):
    n = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in (n or "thing"))
    return n.strip()[:60] or "thing"


# ---------------------------------------------------------------------------
# voxel-space surgery (all integer, all deterministic)
# ---------------------------------------------------------------------------


def voxel_components(vox):
    """6-connected bodies, largest first, ties broken by min coordinate."""
    seen = set()
    out = []
    for start in sorted(vox):
        if start in seen:
            continue
        stack = [start]
        seen.add(start)
        cells = []
        while stack:
            p = stack.pop()
            cells.append(p)
            for d in NEIGHBOURS:
                q = (p[0] + d[0], p[1] + d[1], p[2] + d[2])
                if q in vox and q not in seen:
                    seen.add(q)
                    stack.append(q)
        out.append(sorted(cells))
    out.sort(key=lambda c: (-len(c), c[0]))
    return out


def add_base_plate(vox, thickness, pad=0):
    """Slab under the whole footprint. Gives every body that reaches the
    bottom a shared base, which is what makes a scene print as one piece."""
    xs = [p[0] for p in vox]
    ys = [p[1] for p in vox]
    z0 = min(p[2] for p in vox)
    rgb = vox[min(vox)]
    for z in range(z0 - thickness, z0):
        for x in range(min(xs) - pad, max(xs) + 1 + pad):
            for y in range(min(ys) - pad, max(ys) + 1 + pad):
                vox[(x, y, z)] = rgb
    return thickness * (max(xs) - min(xs) + 1 + 2 * pad) * (max(ys) - min(ys) + 1 + 2 * pad)


def drop_to_floor(vox):
    """Lower each body so it rests on the lowest z, keeping the X/Y layout.
    A room's furniture is exported floating (the editor's floor is not model
    geometry), so without this nothing touches the bed."""
    z0 = min(p[2] for p in vox)
    moved = 0
    for cells in voxel_components(vox):
        dz = z0 - cells[0][2]
        if dz == 0:
            continue
        moved += 1
        for (x, y, z) in cells:
            vox[(x, y, z - dz)] = vox.pop((x, y, z))
    return moved


# ---------------------------------------------------------------------------
# printability measurement
# ---------------------------------------------------------------------------


def _nonmanifold_verts(bm):
    """A vertex is manifold when the faces around it form one fan. Two voxels
    touching only at a corner break this and most slicers reject the mesh."""
    bad = 0
    for v in bm.verts:
        faces = list(v.link_faces)
        if len(faces) < 2:
            continue
        parent = {f.index: f.index for f in faces}

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for e in v.link_edges:
            lf = e.link_faces
            for i in range(1, len(lf)):
                ra, rb = find(lf[0].index), find(lf[i].index)
                if ra != rb:
                    parent[rb] = ra
        if len({find(f.index) for f in faces}) > 1:
            bad += 1
    return bad


def _islands(bm):
    seen = set()
    count = 0
    for f in bm.faces:
        if f.index in seen:
            continue
        count += 1
        stack = [f]
        seen.add(f.index)
        while stack:
            cur = stack.pop()
            for e in cur.edges:
                for nf in e.link_faces:
                    if nf.index not in seen:
                        seen.add(nf.index)
                        stack.append(nf)
    return count


def mesh_stats(mesh):
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bm.faces.ensure_lookup_table()
    boundary = sum(1 for e in bm.edges if e.is_boundary)
    nm_edges = sum(1 for e in bm.edges if not e.is_manifold)
    nm_verts = _nonmanifold_verts(bm)
    volume = bm.calc_volume(signed=True)
    islands = _islands(bm)
    tris = sum(len(f.verts) - 2 for f in bm.faces)
    co = [v.co for v in bm.verts]
    dims = (max(c.x for c in co) - min(c.x for c in co),
            max(c.y for c in co) - min(c.y for c in co),
            max(c.z for c in co) - min(c.z for c in co))
    zmin = min(c.z for c in co)
    bm.free()
    return {
        "verts": len(mesh.vertices),
        "faces": len(mesh.polygons),
        "triangles": tris,
        "boundary_edges": boundary,
        "nonmanifold_edges": nm_edges,
        "nonmanifold_verts": nm_verts,
        "bodies": islands,
        "volume_mm3": round(volume, 2),
        "size_mm": [round(d, 2) for d in dims],
        "z_min_mm": round(zmin, 3),
        "watertight": boundary == 0 and nm_edges == 0 and nm_verts == 0,
    }


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# per-thing rebuild: one named object per thing, from room.dat + models/*.vox
# ---------------------------------------------------------------------------


def _norm_proto(v):
    if (isinstance(v, list) and v and all(
            isinstance(x, tuple) and len(x) == 2 and isinstance(x[0], str) for x in v)):
        return {k: _norm_proto(val) for k, val in v}
    if isinstance(v, list):
        return [_norm_proto(x) for x in v]
    return v


def import_roomtaker():
    """roomtaker.py sits in ../roomsdotxyz in the trinketeer layout, next to this
    script when run from a roomtaker checkout, or on sys.path."""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (here,
                 os.path.join(here, "..", "roomsdotxyz"),
                 os.path.join(here, ".."),
                 os.path.join(here, "..", "..", "roomsdotxyz"),
                 os.path.join(here, "..", ".."),
                 os.getcwd()):
        if os.path.isfile(os.path.join(cand, "roomtaker.py")):
            sys.path.insert(0, os.path.abspath(cand))
            break
    try:
        import roomtaker as rt
        return rt
    except ImportError:
        return None


def has_things(room_dir):
    return (os.path.isfile(os.path.join(room_dir, "room.dat"))
            and os.path.isdir(os.path.join(room_dir, "models")))


def load_things(room_dir, rt):
    """Every thing in the room as world-space integer voxels, using roomtaker's
    own room.dat parser and the exact transform chain its merged export uses,
    so the per-thing scene and room.vox describe the same geometry."""
    models_dir = os.path.join(room_dir, "models")
    vox_files = {}
    for fn in sorted(os.listdir(models_dir)):
        if fn.endswith(".vox"):
            with open(os.path.join(models_dir, fn), "rb") as fh:
                vox_files[fn] = rt.read_vox(fh.read())
    with open(os.path.join(room_dir, "room.dat"), encoding="utf-8", errors="replace") as fh:
        doc = rt.msg_to_dict(rt.TextProtoParser(fh.read()).read_document())
    root = _norm_proto(doc.get("root")) or {}
    out = []

    def walk(node, parent_R, parent_S, parent_T, path):
        R_local = rt._rot_matrix(*rt.vec3(node.get("localRot", "0, 0, 0")))
        S_local = float(node.get("scale", 1) or 1)
        T_local = rt.vec3(node.get("localPos", "0, 0, 0"))
        R = tuple(tuple(sum(parent_R[i][t] * R_local[t][j] for t in range(3))
                        for j in range(3)) for i in range(3))
        S = parent_S * S_local
        T = tuple(parent_T[i] + rt._mat_vec(
            parent_R, tuple(c * parent_S for c in T_local))[i] for i in range(3))
        model = node.get("modelName", "")
        name = node.get("name", "") or model or "thing"
        if model and model in vox_files:
            frames = vox_files[model]["frames"]
            anim = node.get("animSpec") or {}
            try:
                fi = max(0, int(anim.get("startFrame", 0) or 0))
            except Exception:
                fi = 0
            fr = frames[fi] if fi < len(frames) else frames[0]
            (vx, vy, vz) = fr["size"]
            tint = rt.hex_tint(node.get("color"))
            vox = {}
            for (mx, my, mz, (r, g, b, a)) in fr["voxels"]:
                # MagicaVoxel is y-up; rooms is z-up, and models are
                # centre-anchored. Identical to roomtaker's merge_room.
                p = (mx + 0.5 - vx / 2.0, mz + 0.5 - vz / 2.0, my + 0.5 - vy / 2.0)
                pr = rt._mat_vec(R, tuple(c * S for c in p))
                if tint:
                    r = min(255, int(r * tint[0]))
                    g = min(255, int(g * tint[1]))
                    b = min(255, int(b * tint[2]))
                vox[(int(math.floor(T[0] + pr[0])),
                     int(math.floor(T[1] + pr[1])),
                     int(math.floor(T[2] + pr[2])))] = (r, g, b, a)
            if vox:
                out.append({"name": name, "model": model, "path": list(path),
                            "voxels": vox})
        for child in (node.get("children") or []):
            walk(child, R, S, T, path + [name])

    walk(root, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), 1.0, (0.0, 0.0, 0.0), [])
    # room.dat is Y-up; Blender is Z-up
    for t in out:
        t["voxels"] = vs.yup_to_zup(t["voxels"])
    return out


def _quick_health(mesh):
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bad = sum(1 for e in bm.edges if e.is_boundary or not e.is_manifold)
    bm.free()
    return bad


def convert_things(args, room_dir, out_dir, name, rt, room_vox):
    t0 = time.time()
    things = load_things(room_dir, rt)
    if not things:
        raise ValueError("no things parsed from room.dat")

    # last writer wins across things, then alpha-0 cells go, which is exactly
    # what roomtaker's merge plus collect_voxels does. That makes the per-thing
    # scene and room.vox comparable voxel for voxel.
    union_all = {}
    for t in things:
        union_all.update(t["voxels"])
    union = {c: rgba for c, rgba in union_all.items() if rgba[3]}
    print_size = args.print_size or (180.0 if args.stl else 0.0)
    scale = print_size / max(extent(union)) if print_size else args.scale

    bpy.ops.wm.read_factory_settings(use_empty=True)
    mat = vs.material_from_attribute("vox", 0.0, args.roughness, 0.0)
    scene_coll = bpy.context.scene.collection
    coll_cache = {}

    def get_coll(path):
        parent, cur = scene_coll, []
        for part in path:
            cur.append(part)
            k = tuple(cur)
            if k not in coll_cache:
                c = bpy.data.collections.new(clean_name(part))
                parent.children.link(c)
                coll_cache[k] = c
            parent = coll_cache[k]
        return parent

    used, objs = set(), []
    for t in things:
        vox = {c: rgba[:3] for c, rgba in t["voxels"].items() if rgba[3]}
        if not vox:
            continue
        if args.repair:
            vs.repair_pinches(vox)
        mesh, fc = vs.build_shell(vox, scale)
        lo = (min(q[0] for q in vox), min(q[1] for q in vox), min(q[2] for q in vox))
        hi = (max(q[0] for q in vox), max(q[1] for q in vox), max(q[2] for q in vox))
        ctr = Vector(((lo[0] + hi[0] + 1) / 2.0 * scale,
                      (lo[1] + hi[1] + 1) / 2.0 * scale,
                      (lo[2] + hi[2] + 1) / 2.0 * scale))
        for v in mesh.vertices:
            v.co -= ctr
        base = clean_name(t["name"])
        nm, n = base, 2
        while nm in used:
            nm = "%s_%d" % (base, n)
            n += 1
        used.add(nm)
        obj = bpy.data.objects.new(nm, mesh)
        obj.location = ctr
        obj["vox_model"] = t["model"]
        obj["vox_path"] = " / ".join(t["path"])
        get_coll(t["path"]).objects.link(obj)
        vs.apply_color_attribute(mesh, fc)
        mesh.materials.append(mat)
        vs.shade_auto_smooth(obj, 32.0)
        if args.bevel > 0:
            vs.add_bevel_modifier(obj, args.bevel * scale, args.segments, args.angle)
        objs.append(obj)

    bpy.context.view_layer.update()
    for obj in objs:
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        for m in list(obj.modifiers):
            bpy.ops.object.modifier_apply(modifier=m.name)

    tris = sum(len(o.data.polygons) for o in objs)
    leaky = [o.name for o in objs if _quick_health(o.data)]
    merged, _ = vs.collect_voxels(vs.read_vox(room_vox)) if room_vox else ({}, 0)

    def _norm0(v):
        lo = (min(q[0] for q in v), min(q[1] for q in v), min(q[2] for q in v))
        return {(q[0] - lo[0], q[1] - lo[1], q[2] - lo[2]) for q in v}
    stats = {
        "source": "things",
        "voxels": len(union),
        "things": len(objs),
        "alpha0_voxels": len(union_all) - len(union),
        "colors": len({v[:3] for v in union.values()}),
        "verts": sum(len(o.data.vertices) for o in objs),
        "faces": sum(len(o.data.polygons) for o in objs),
        "triangles": tris,
        "leaky_objects": len(leaky),
        "leaky_names": leaky[:10],
        "watertight": not leaky,
        # room.vox is normalised to min 0, per-thing keeps world coordinates
        "things_match_merged": (_norm0(union) == _norm0(merged)) if merged else None,
        "world_origin": [min(q[i] for q in union) for i in range(3)],
        "merged_voxels": len(merged),
        "bodies": len(objs),
        "collections": len(coll_cache),
        "voxel_mm": round(scale, 4) if print_size else None,
        "units_per_voxel": round(scale, 5),
        "size_mm": [round(d * scale, 2) for d in extent(union)],
        "printable": False,
        "blockers": [],
        "blender": bpy.app.version_string,
        "content_hash": hashlib.sha256(
            "|".join("%s:%s" % (o.name, vs.mesh_hash(o.data)) for o in objs)
            .encode()).hexdigest(),
        "seconds": round(time.time() - t0, 2),
    }
    if not stats["watertight"]:
        stats["blockers"].append("%d non-watertight objects" % len(leaky))
    if stats["things_match_merged"] is False:
        stats["blockers"].append(
            "per-thing voxels differ from room.vox by %d/%d cells"
            % (len(_norm0(union) ^ _norm0(merged)), len(merged)))

    room_out = os.path.join(out_dir, name)
    os.makedirs(room_out, exist_ok=True)
    # one empty owns the whole room, so it can be moved or scaled as a unit
    root = bpy.data.objects.new(name, None)
    root.empty_display_size = 2.0
    scene_coll.objects.link(root)
    for o in objs:
        o.parent = root
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(room_out, "room.blend"))

    if args.stl:
        os.makedirs(os.path.join(room_out, "parts"), exist_ok=True)
        for o in objs:
            bpy.ops.object.select_all(action="DESELECT")
            o.select_set(True)
            bpy.context.view_layer.objects.active = o
            bpy.ops.wm.stl_export(
                filepath=os.path.join(room_out, "parts",
                                      "%s.stl" % clean_name(o.name)),
                export_selected_objects=True, global_scale=1.0)
        stats["parts_exported"] = len(objs)

    with open(os.path.join(room_out, "room.json"), "w") as fh:
        json.dump(stats, fh, indent=2, sort_keys=True)
    return stats


def convert(args, vox_path, out_dir, name):
    room_dir = os.path.dirname(os.path.abspath(vox_path))
    if args.source != "merged" and has_things(room_dir):
        rt = import_roomtaker()
        if rt is None:
            print("  (roomtaker.py not found, so per-thing mode is off. It lives in "
                  "roomsdotxyz/ on the rooms branch; using the merged room.vox)")
        else:
            return convert_things(args, room_dir, out_dir, name, rt,
                                  vox_path if os.path.isfile(vox_path) else None)
    t0 = time.time()
    vf = vs.read_vox(vox_path)
    vox, dropped = vs.collect_voxels(vf, args.keep_alpha0)

    if args.repair:
        repaired = vs.repair_edge_pinches(vox)
    else:
        repaired = 0

    bodies_before = len(voxel_components(vox))
    dropped_to_floor = drop_to_floor(vox) if args.drop_to_floor else 0

    print_size = args.print_size or (180.0 if args.stl else 0.0)
    ext = extent(vox)
    scale = print_size / max(ext) if print_size else args.scale
    plate_voxels = 0
    if args.base_plate > 0:
        plate_voxels = add_base_plate(vox, max(1, int(round(args.base_plate / scale))))
        ext = extent(vox)                 # plate changes Z, so re-fit the scale
        scale = print_size / max(ext) if print_size else args.scale

    bpy.ops.wm.read_factory_settings(use_empty=True)
    mesh, face_colors = vs.build_shell(vox, scale)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    vs.apply_color_attribute(mesh, face_colors)
    mesh.materials.append(vs.material_from_attribute("vox", 0.0, args.roughness, 0.0))
    vs.shade_auto_smooth(obj, 32.0)
    if args.bevel > 0:
        vs.add_bevel_modifier(obj, args.bevel * scale, args.segments, args.angle)
    bpy.context.view_layer.update()

    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    for m in list(obj.modifiers):
        bpy.ops.object.modifier_apply(modifier=m.name)

    stats = mesh_stats(obj.data)
    stats["voxels"] = len(vox)
    stats["units_per_voxel"] = round(scale, 5)
    stats["voxel_mm"] = round(scale, 4) if print_size else None
    stats["colors"] = len({v for v in vox.values()})
    stats["bodies_in_voxels"] = bodies_before
    stats["bodies_dropped_to_floor"] = dropped_to_floor
    stats["base_plate_voxels"] = plate_voxels
    stats["alpha0_dropped"] = dropped
    stats["pinch_cells_repaired"] = repaired
    stats["source"] = os.path.basename(vox_path)
    stats["blender"] = bpy.app.version_string
    stats["content_hash"] = vs.mesh_hash(obj.data)
    stats["seconds"] = round(time.time() - t0, 2)

    reasons = []
    if not stats["watertight"]:
        reasons.append("not watertight")
    if stats["volume_mm3"] <= 0:
        reasons.append("inverted normals")
    if stats["voxel_mm"] and stats["voxel_mm"] < args.min_voxel_mm:
        reasons.append("voxel %.3fmm below %.2fmm minimum"
                       % (stats["voxel_mm"], args.min_voxel_mm))
    if stats["bodies"] > 1 and not args.split_parts:
        reasons.append("%d separate bodies" % stats["bodies"])
    stats["printable"] = not reasons
    stats["blockers"] = reasons

    room_dir = os.path.join(out_dir, name)
    os.makedirs(room_dir, exist_ok=True)

    # .blend keeps the applied scene, materials and colours, plus the hash
    obj["vox_content_hash"] = stats["content_hash"]
    obj["vox_source"] = os.path.basename(vox_path)
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(room_dir, "room.blend"))

    if args.stl and args.split_parts and stats["bodies"] > 1:
        parts_dir = os.path.join(room_dir, "parts")
        os.makedirs(parts_dir, exist_ok=True)
        bpy.ops.mesh.separate(type="LOOSE")
        for i, part in enumerate(sorted(bpy.context.selected_objects, key=lambda o: o.name)):
            bpy.ops.object.select_all(action="DESELECT")
            part.select_set(True)
            bpy.context.view_layer.objects.active = part
            bpy.ops.wm.stl_export(
                filepath=os.path.join(parts_dir, "part%02d.stl" % i),
                export_selected_objects=True, global_scale=1.0)
        stats["parts_exported"] = stats["bodies"]
    elif args.stl:
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        bpy.ops.wm.stl_export(filepath=os.path.join(room_dir, "room.stl"),
                              export_selected_objects=True, global_scale=1.0)

    with open(os.path.join(room_dir, "room.json"), "w") as fh:
        json.dump(stats, fh, indent=2, sort_keys=True)
    return stats


def main():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="batch_print")
    p.add_argument("indir", help="directory containing <room>/room.vox, or a .vox file")
    p.add_argument("--out", default="print_out")
    p.add_argument("--print-size", type=float, default=0.0,
                   help="longest axis in mm; 0 = use --scale (implies 180 with --stl)")
    p.add_argument("--scale", type=float, default=0.05)
    p.add_argument("--min-voxel-mm", type=float, default=0.8,
                   help="refuse below this voxel size (0.4mm nozzle needs ~0.8)")
    p.add_argument("--bevel", type=float, default=0.12,
                   help="fraction of a voxel; 0 disables (smallest printable chamfer)")
    p.add_argument("--segments", type=int, default=2)
    p.add_argument("--angle", type=float, default=30.0)
    p.add_argument("--roughness", type=float, default=0.42)
    p.add_argument("--repair", dest="repair", action="store_true", default=True)
    p.add_argument("--no-repair", dest="repair", action="store_false")
    p.add_argument("--keep-alpha0", action="store_true")
    p.add_argument("--drop-to-floor", action="store_true",
                   help="lower every body onto the bed, keeping the X/Y layout")
    p.add_argument("--base-plate", type=float, default=0.0,
                   help="slab thickness in mm, added under the whole footprint")
    p.add_argument("--split-parts", action="store_true",
                   help="export one STL per body instead of failing on many bodies")
    p.add_argument("--source", choices=["auto", "merged", "things"], default="auto",
                   help="things = one named object per thing from room.dat + models/*.vox "
                        "(needs roomtaker.py next to this script); merged = room.vox only")
    p.add_argument("--pattern", default="room.vox",
                   help="filename to convert under each directory (default room.vox, "
                        "so the untouched models/*.vox are skipped)")
    p.add_argument("--stl", action="store_true",
                   help="also export STL (secondary: printing)")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 if any room fails the mesh-health report")
    p.add_argument("--zip", action="store_true", help="bundle everything into one zip")
    args = p.parse_args(argv)

    vox_files = []
    if os.path.isfile(args.indir):
        vox_files = [args.indir]
    else:
        for root, _, files in os.walk(args.indir):
            for f in sorted(files):
                if f.endswith(args.pattern):
                    vox_files.append(os.path.join(root, f))
    vox_files.sort()
    if not vox_files:
        print("no .vox files under", args.indir)
        return 1

    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    if args.zip:
        for stale in ("blend", "stl", "zip"):
            for root, _, files in os.walk(out_dir):
                for f in files:
                    if f.endswith("." + stale):
                        os.remove(os.path.join(root, f))

    rows = []
    failures = 0
    used_names = set()
    for vp in vox_files:
        name = os.path.basename(os.path.dirname(vp)) or os.path.splitext(os.path.basename(vp))[0]
        base, n = name, 2
        while name in used_names:
            name = "%s_%d" % (base, n)
            n += 1
        used_names.add(name)
        try:
            s = convert(args, vp, out_dir, name)
        except Exception as exc:                      # keep the batch going
            print("FAIL %-22s %s: %s" % (name, type(exc).__name__, exc))
            failures += 1
            continue
        rows.append((name, s))
        if not s["watertight"]:
            failures += 1
        unit = ("%.2fmm/vox" % s["voxel_mm"]) if s.get("voxel_mm") else ("%.3f/vox" % s["units_per_voxel"])
        kind = ("%d things" % s["things"]) if s.get("things") else ("%d bodies" % s["bodies"])
        print("%-22s %6d vox  %8d tris  %-11s %s  %-12s %5.1fs%s"
              % (name, s["voxels"], s["triangles"], kind,
                 "watertight" if s["watertight"] else "LEAKY", unit, s["seconds"],
                 ("  | " + "; ".join(s["blockers"])) if s["blockers"] else ""))

    wt = sum(1 for _, s in rows if s["watertight"])
    ok = sum(1 for _, s in rows if s["printable"])
    print("\n%d/%d watertight, %d/%d printable (secondary)"
          % (wt, len(rows), ok, len(rows)))
    if args.zip:
        zpath = os.path.join(out_dir, "rooms_blend.zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(out_dir):
                for f in sorted(files):
                    full = os.path.join(root, f)
                    if full == zpath or f.endswith(".zip"):
                        continue
                    z.write(full, os.path.relpath(full, out_dir))
        print("zip:", zpath, "%.1f MB" % (os.path.getsize(zpath) / 1e6))
    if args.strict and (failures or len(rows) == 0):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
