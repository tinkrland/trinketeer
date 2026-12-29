"""
vox_stylize.py -- deterministic .vox -> .blend, with stylized (beveled) edges.

Written against roomtaker's output, but it is a general MagicaVoxel reader:
single-model files, PACK animation files and nTRN/nGRP/nSHP scene-graph files
(the tiled path roomtaker uses when a room is bigger than 256 voxels on an axis).

No add-ons. No randomness. No booleans, no remesh, no merge-by-distance.

    blender -b --factory-startup -P vox_stylize.py -- room.vox --out room.blend
    blender -b --factory-startup -P vox_stylize.py -- room.vox --mode pervoxel \\
            --bevel 0.16 --out room.blend

Determinism contract (measured, see vox_to_blend.md):
  * the generated mesh, the bevel modifier's *output* mesh and the material
    assignment are identical across runs and across machines with the same
    Blender build;
  * the .blend *bytes* are not, because the format embeds pointer/ID data.
    A canonical content hash is written to <out>.json for verification.
"""

import argparse
import hashlib
import json
import math
import os
import struct
import sys
import time

import bpy
import bmesh
from mathutils import Matrix, Vector

# ---------------------------------------------------------------------------
# .vox parsing  (spec: ephtracy/voxel-model, MagicaVoxel-file-format-vox.txt)
# ---------------------------------------------------------------------------


def _read_dict(buf, off):
    """DICT: int32 count, then count x (int32 keylen, key, int32 vallen, val)."""
    n = struct.unpack_from("<i", buf, off)[0]
    off += 4
    d = {}
    for _ in range(n):
        klen = struct.unpack_from("<i", buf, off)[0]
        off += 4
        key = buf[off:off + klen].decode("utf-8", "replace")
        off += klen
        vlen = struct.unpack_from("<i", buf, off)[0]
        off += 4
        d[key] = buf[off:off + vlen]
        off += vlen
    return d, off


def _rot_bytes(val):
    """_r is 4 raw bytes in MagicaVoxel, but some writers store "0 1 2 0" as text."""
    if len(val) == 4 and any(b > 126 or b < 32 for b in val):
        return list(val)
    try:
        nums = [int(x) for x in val.decode().split()]
        if len(nums) == 4:
            return [n & 0xFF for n in nums]
    except (ValueError, UnicodeDecodeError):
        pass
    return (list(val) + [0, 1, 2, 0])[:4]


def _decode_rotation(b):
    """4 unsigned bytes -> 3x3 signed permutation matrix (row-major).

    Row i holds its non-zero in column b[i]; bit i of b[3] is its sign."""
    m = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for row in range(3):
        m[row][b[row] % 3] = -1.0 if (b[3] >> row) & 1 else 1.0
    return m


def _parse_node(cid, c):
    nid = struct.unpack_from("<i", c, 0)[0]
    _, off = _read_dict(c, 4)
    if cid == "nTRN":
        child = struct.unpack_from("<i", c, off)[0]
        off += 12                      # child, reserved(-1), layer
        nframes = struct.unpack_from("<i", c, off)[0]
        off += 4
        frames = []
        for _ in range(nframes):
            fa, off = _read_dict(c, off)
            t = tuple(float(v) for v in fa.get("_t", b"0 0 0").decode().split())
            frames.append((t, _rot_bytes(fa.get("_r", bytes([0, 1, 2, 0])))))
        return {"kind": "TRN", "child": child, "frames": frames}
    if cid == "nGRP":
        n = struct.unpack_from("<i", c, off)[0]
        return {"kind": "GRP", "children": list(struct.unpack_from("<%di" % n, c, off + 4))}
    n = struct.unpack_from("<i", c, off)[0]
    off += 4
    mids = []
    for _ in range(n):
        mids.append(struct.unpack_from("<i", c, off)[0])
        off += 4
        _, off = _read_dict(c, off)     # per-model attributes
    return {"kind": "SHP", "models": mids}


class VoxFile:
    def __init__(self):
        self.models = []      # [(size, {(x,y,z): color_index})]
        self.palette = None   # [(r,g,b,a)] * 256, or None
        self.nodes = {}
        self.version = 0


def read_vox(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"VOX ":
        raise ValueError("not a .vox file: %s" % path)
    vf = VoxFile()
    vf.version = struct.unpack_from("<i", data, 4)[0]

    def children(off, end):
        out = []
        while off < end:
            cid = data[off:off + 4].decode("ascii", "replace")
            n, m = struct.unpack_from("<ii", data, off + 4)
            out.append((cid, data[off + 12:off + 12 + n], off + 12 + n, off + 12 + n + m))
            off += 12 + n + m
        return out

    def walk(chunks):
        for cid, content, cs, ce in chunks:
            if cid == "MAIN":
                walk(children(cs, ce))
            elif cid == "SIZE":
                vf.models.append((struct.unpack("<iii", content), {}))
            elif cid == "XYZI":
                if not vf.models:
                    raise ValueError("XYZI before SIZE")
                vox = vf.models[-1][1]
                count = struct.unpack_from("<i", content, 0)[0]
                for i in range(count):
                    x, y, z, c = struct.unpack_from("<BBBB", content, 4 + i * 4)
                    vox[(x, y, z)] = c
            elif cid == "RGBA":
                vf.palette = [tuple(content[i * 4:i * 4 + 4]) for i in range(256)]
            elif cid in ("nTRN", "nGRP", "nSHP"):
                vf.nodes[struct.unpack_from("<i", content, 0)[0]] = _parse_node(cid, content)

    walk(children(8, len(data)))
    return vf


def scene_placements(vf):
    """[(model_index, Matrix)] in a deterministic order."""
    if not vf.nodes:
        return [(i, Matrix.Identity(4)) for i in range(len(vf.models))]

    referenced = set()
    for n in vf.nodes.values():
        if n["kind"] == "TRN":
            referenced.add(n["child"])
        elif n["kind"] == "GRP":
            referenced.update(n["children"])
    roots = sorted(n for n in vf.nodes if n not in referenced)

    out = []

    def visit(nid, parent, depth=0):
        if depth > 64:                 # malformed / cyclic file: stop, don't hang
            return
        node = vf.nodes.get(nid)
        if node is None:
            return
        if node["kind"] == "TRN":
            trans, rot = node["frames"][0]
            m = Matrix.Identity(4)
            r = _decode_rotation(rot)
            for i in range(3):
                for j in range(3):
                    m[i][j] = r[i][j]
            m[0][3], m[1][3], m[2][3] = trans
            visit(node["child"], parent @ m, depth + 1)
        elif node["kind"] == "GRP":
            for k in node["children"]:
                visit(k, parent, depth + 1)
        else:
            for mid in node["models"]:
                if 0 <= mid < len(vf.models):
                    out.append((mid, parent.copy()))

    for r in roots:
        visit(r, Matrix.Identity(4))
    seen = {m for m, _ in out}
    for i in range(len(vf.models)):
        if i not in seen:
            out.append((i, Matrix.Identity(4)))
    return out


def yup_to_zup(vox):
    """rooms.xyz is Y-up with +Z forward; Blender is Z-up. (x, y, z) -> (x, -z, y)
    is a proper rotation, so face winding and normals stay valid."""
    return {(x, -z, y): c for (x, y, z), c in vox.items()}


def collect_voxels(vf, keep_alpha0=False, up="y"):
    """Merge all placed models into one world-space integer voxel dict.

    Returns {(x, y, z): (r, g, b, a)} with 8-bit sRGB values. Rotations are
    snapped to the lattice (the format has no arbitrary angles anyway)."""
    pal = vf.palette
    if pal is None:
        # spec default palette, stored 0-based: colour index 1 is white
        pal = [(0, 0, 0, 255)] * 256
        for i in range(255):
            v = 255 - i
            pal[i] = (v, v, v, 255)

    world = {}
    dropped = 0
    for mid, mat in scene_placements(vf):
        for (x, y, z) in sorted(vf.models[mid][1]):
            c = vf.models[mid][1][(x, y, z)]
            # colour indices are 1-based: index 0 is reserved, index i is
            # palette entry i-1 (MagicaVoxel-file-format-vox.txt)
            rgba = pal[c - 1] if 1 <= c <= len(pal) else (255, 0, 255, 255)
            if rgba[3] == 0 and not keep_alpha0:
                dropped += 1
                continue
            p = mat @ Vector((x, y, z))
            world[(int(round(p.x)), int(round(p.y)), int(round(p.z)))] = rgba[:3]
    if up == "y":
        world = yup_to_zup(world)
    return world, dropped


# ---------------------------------------------------------------------------
# lattice repair + geometry
# ---------------------------------------------------------------------------

FACE_DIRS = [
    ((1, 0, 0), [(1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)]),
    ((-1, 0, 0), [(0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)]),
    ((0, 1, 0), [(0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)]),
    ((0, -1, 0), [(0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)]),
    ((0, 0, 1), [(0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)]),
    ((0, 0, -1), [(0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)]),
]

EDGE_DIAGS = (
    [(a, b, 0) for a in (-1, 1) for b in (-1, 1)]
    + [(a, 0, b) for a in (-1, 1) for b in (-1, 1)]
    + [(0, a, b) for a in (-1, 1) for b in (-1, 1)]
)

CORNER_DIAGS = [(a, b, c) for a in (-1, 1) for b in (-1, 1) for c in (-1, 1)]


CUBE = [(-1, -1, -1), (-1, -1, 0), (-1, 0, -1), (-1, 0, 0),
        (0, -1, -1), (0, -1, 0), (0, 0, -1), (0, 0, 0)]


def _face_connected(cells):
    """Are these unit cells connected through shared faces?"""
    if len(cells) < 2:
        return True
    cells = set(cells)
    start = min(cells)
    seen = {start}
    stack = [start]
    while stack:
        a = stack.pop()
        for d in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
            b = (a[0] + d[0], a[1] + d[1], a[2] + d[2])
            if b in cells and b not in seen:
                seen.add(b)
                stack.append(b)
    return len(seen) == len(cells)


def _fan_ok(occ, emp):
    """The surface around a lattice corner is a single disk only when both the
    occupied and the empty cells of its 2x2x2 cube are face-connected.
    This one test covers edge pinches and corner pinches."""
    return _face_connected(occ) and _face_connected(emp)


def repair_pinches(vox, max_passes=12, verbose=False):
    """Make the shell manifold. For every lattice corner whose cube is not a
    disk, fill the lexicographically smallest sensible empty cell and re-test.

    This *changes the art* (a diagonal staircase gains a corner), so it is
    opt-in, but it is the difference between a mesh a slicer accepts and one
    it rejects."""
    total = 0
    for _ in range(max_passes):
        added = 0
        corners = set()
        for (x, y, z) in vox:
            for (a, b, c) in ((0, 0, 0), (0, 0, 1), (0, 1, 0), (0, 1, 1),
                              (1, 0, 0), (1, 0, 1), (1, 1, 0), (1, 1, 1)):
                corners.add((x + a, y + b, z + c))
        for v in sorted(corners):
            occ, emp = [], []
            for o in CUBE:
                cell = (v[0] + o[0], v[1] + o[1], v[2] + o[2])
                (occ if cell in vox else emp).append(o)
            if not emp or not occ or _fan_ok(occ, emp):
                continue
            color = vox[(v[0] + min(occ)[0], v[1] + min(occ)[1], v[2] + min(occ)[2])]
            for _ in range(8):
                # prefer an empty cell that already touches filled geometry
                touching = sorted(
                    e for e in emp
                    if any((e[0] + d[0], e[1] + d[1], e[2] + d[2]) in occ
                           for d in ((1, 0, 0), (-1, 0, 0), (0, 1, 0),
                                     (0, -1, 0), (0, 0, 1), (0, 0, -1))))
                pick = touching[0] if touching else min(emp)
                cell = (v[0] + pick[0], v[1] + pick[1], v[2] + pick[2])
                vox[cell] = color
                occ.append(pick)
                emp.remove(pick)
                added += 1
                if not emp or _fan_ok(occ, emp):
                    break
        total += added
        if verbose and added:
            print("vox: repair pass added %d cells" % added)
        if added == 0:
            break
    return total


repair_edge_pinches = repair_pinches          # older name


def build_shell(vox, scale):
    """Closed outer shell. Interior faces culled; corners welded by *integer*
    corner coordinate, so welding is exact and order-independent.

    Returns (mesh, face_colors) where face_colors is one (r,g,b) per polygon."""
    index_of = {}
    verts = []
    faces = []
    face_colors = []

    for (x, y, z) in sorted(vox):
        rgb = vox[(x, y, z)]
        for d, corners in FACE_DIRS:
            if (x + d[0], y + d[1], z + d[2]) in vox:
                continue
            idx = []
            for cx, cy, cz in corners:
                key = (x + cx, y + cy, z + cz)
                i = index_of.get(key)
                if i is None:
                    i = len(verts)
                    index_of[key] = i
                    verts.append((key[0] * scale, key[1] * scale, key[2] * scale))
                idx.append(i)
            faces.append(idx)
            face_colors.append(rgb)

    mesh = bpy.data.meshes.new("vox_shell")
    mesh.from_pydata(verts, [], faces)
    mesh.validate(verbose=False)
    return mesh, face_colors


def rounded_box_template(size, radius, segments, profile=0.5):
    """One unit cube, beveled once with bmesh.ops.bevel, reused for every voxel.
    Deterministic for fixed arguments."""
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=size)
    bmesh.ops.bevel(
        bm, geom=list(bm.verts) + list(bm.edges), offset=radius,
        offset_type="OFFSET", segments=segments, profile=profile,
        affect="EDGES", clamp_overlap=True, loop_slide=True,
    )
    bm.verts.index_update()
    verts = [v.co.copy() for v in bm.verts]
    faces = [[v.index for v in f.verts] for f in bm.faces]
    bm.free()
    return verts, faces


def build_pervoxel(vox, scale, radius, segments):
    """Every voxel becomes its own rounded cube. Fully enclosed voxels dropped.
    No welding across voxels, so nothing can pinch: this mode is always valid."""
    tmpl_v, tmpl_f = rounded_box_template(scale, radius, segments)
    vis = []
    for p in sorted(vox):
        x, y, z = p
        for d, _ in FACE_DIRS:
            if (x + d[0], y + d[1], z + d[2]) not in vox:
                vis.append(p)
                break

    half = scale * 0.5
    verts = []
    faces = []
    face_colors = []
    for (x, y, z) in vis:
        ox, oy, oz = x * scale + half, y * scale + half, z * scale + half
        base = len(verts)
        for v in tmpl_v:
            verts.append((v.x + ox, v.y + oy, v.z + oz))
        rgb = vox[(x, y, z)]
        for f in tmpl_f:
            faces.append([base + i for i in f])
            face_colors.append(rgb)

    mesh = bpy.data.meshes.new("vox_pervoxel")
    mesh.from_pydata(verts, [], faces)
    mesh.validate(verbose=False)
    return mesh, face_colors


# ---------------------------------------------------------------------------
# materials / attributes
# ---------------------------------------------------------------------------


def srgb_to_linear(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def make_material(name, rgb, bevel_shader, roughness, sheen):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Base Color"].default_value = (
        *(srgb_to_linear(c) for c in rgb), 1.0)
    bsdf.inputs["Roughness"].default_value = roughness
    if "Sheen Weight" in bsdf.inputs:
        bsdf.inputs["Sheen Weight"].default_value = sheen
        bsdf.inputs["Sheen Roughness"].default_value = 0.35
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    if bevel_shader > 0.0:
        bev = nt.nodes.new("ShaderNodeBevel")
        bev.samples = 8
        bev.inputs["Radius"].default_value = bevel_shader
        nt.links.new(bev.outputs["Normal"], bsdf.inputs["Normal"])
    return mat


def material_from_attribute(name, bevel_shader, roughness, sheen):
    """One material for the whole model, colour read from the 'Col' attribute.
    Right choice for rooms: a merged room can carry up to 255 tinted colours,
    and 255 Blender materials is pure overhead."""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Roughness"].default_value = roughness
    if "Sheen Weight" in bsdf.inputs:
        bsdf.inputs["Sheen Weight"].default_value = sheen
        bsdf.inputs["Sheen Roughness"].default_value = 0.35
    attr = nt.nodes.new("ShaderNodeVertexColor")
    attr.layer_name = "Col"
    nt.links.new(attr.outputs["Color"], bsdf.inputs["Base Color"])
    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
    if bevel_shader > 0.0:
        bev = nt.nodes.new("ShaderNodeBevel")
        bev.samples = 8
        bev.inputs["Radius"].default_value = bevel_shader
        nt.links.new(bev.outputs["Normal"], bsdf.inputs["Normal"])
    return mat


def apply_color_attribute(mesh, face_colors):
    attr = mesh.color_attributes.new(name="Col", type="FLOAT_COLOR", domain="CORNER")
    data = attr.data
    for poly, rgb in zip(mesh.polygons, face_colors):
        col = (*(srgb_to_linear(c) for c in rgb), 1.0)
        for li in poly.loop_indices:
            data[li].color = col


def apply_material_slots(mesh, face_colors, bevel_shader, roughness, sheen):
    order = {}
    for rgb in face_colors:
        if rgb not in order:
            order[rgb] = len(order)
    for rgb, _ in sorted(order.items(), key=lambda kv: kv[1]):
        mesh.materials.append(
            make_material("vox_%02x%02x%02x" % rgb, rgb, bevel_shader, roughness, sheen))
    for poly, rgb in zip(mesh.polygons, face_colors):
        poly.material_index = order[rgb]


# ---------------------------------------------------------------------------
# finishing / scene
# ---------------------------------------------------------------------------


def shade_auto_smooth(obj, angle_deg):
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    try:
        bpy.ops.object.shade_auto_smooth(angle=math.radians(angle_deg))
    except Exception:
        for p in obj.data.polygons:
            p.use_smooth = True


def add_bevel_modifier(obj, width, segments, angle_deg, harden=True):
    b = obj.modifiers.new("Bevel", "BEVEL")
    b.width = width
    b.segments = segments
    b.limit_method = "ANGLE"
    b.angle_limit = math.radians(angle_deg)
    b.use_clamp_overlap = True
    b.miter_outer = "MITER_SHARP"
    b.miter_inner = "MITER_SHARP"
    b.harden_normals = harden
    b.affect = "EDGES"
    b.profile = 0.5
    return b


def setup_scene(args, obj):
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = args.samples
    scene.cycles.use_denoising = True
    scene.cycles.seed = 0
    scene.render.resolution_x = args.res
    scene.render.resolution_y = args.res
    scene.view_settings.view_transform = "Standard" if args.standard else "AgX"
    if not args.standard:
        try:
            scene.view_settings.look = "AgX - Medium High Contrast"
        except Exception:
            pass

    world = bpy.data.worlds.new("W")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes["Background"]
    bg.inputs["Color"].default_value = (0.055, 0.06, 0.075, 1.0)
    bg.inputs["Strength"].default_value = args.world

    bb = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    center = sum(bb, Vector()) / 8.0
    radius = max((v - center).length for v in bb) or 1.0

    cam_data = bpy.data.cameras.new("Cam")
    cam_data.lens = 62
    cam = bpy.data.objects.new("Cam", cam_data)
    scene.collection.objects.link(cam)
    az, el = math.radians(args.cam_az), math.radians(args.cam_el)
    cam.location = center + Vector((
        math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)
    )) * radius * 3.1
    cam.rotation_euler = (center - cam.location).to_track_quat("-Z", "Y").to_euler()
    scene.camera = cam

    def sun(name, direction, energy, angle_deg, color=(1, 1, 1)):
        d = bpy.data.lights.new(name, "SUN")
        d.energy = energy
        d.angle = math.radians(angle_deg)
        d.color = color
        o = bpy.data.objects.new(name, d)
        scene.collection.objects.link(o)
        o.location = center + Vector(direction) * radius * 4.0
        o.rotation_euler = (-Vector(direction)).to_track_quat("-Z", "Y").to_euler()

    sun("Key", (-1.1, -1.5, 1.9), args.key, 12.0, (1.0, 0.97, 0.92))
    sun("Rim", (1.4, 1.5, 0.9), args.rim, 25.0, (0.85, 0.9, 1.0))


# ---------------------------------------------------------------------------
# content hash (the determinism contract)
# ---------------------------------------------------------------------------


def mesh_hash(mesh):
    h = hashlib.sha256()
    for v in mesh.vertices:
        h.update(struct.pack("<3f", *[round(c, 7) for c in v.co]))
    for p in mesh.polygons:
        h.update(struct.pack("<ii", p.material_index, len(p.vertices)))
        for i in p.vertices:
            h.update(struct.pack("<i", i))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def parse_args():
    argv = sys.argv
    argv = argv[argv.index("--") + 1:] if "--" in argv else []
    p = argparse.ArgumentParser(prog="vox_stylize")
    p.add_argument("vox")
    p.add_argument("--mode", choices=["shell", "pervoxel"], default="shell")
    p.add_argument("--scale", type=float, default=0.05, help="world size of one voxel")
    p.add_argument("--bevel", type=float, default=0.14,
                   help="fraction of a voxel: shell bevel width / pervoxel corner radius")
    p.add_argument("--segments", type=int, default=3)
    p.add_argument("--angle", type=float, default=30.0, help="bevel angle limit, degrees")
    p.add_argument("--shader-bevel", type=float, default=0.0,
                   help="Cycles Bevel node radius in world units (0 = off)")
    p.add_argument("--colors", choices=["attribute", "palette"], default="attribute",
                   help="attribute = 1 material + corner colours (rooms); "
                        "palette = one material per colour")
    p.add_argument("--roughness", type=float, default=0.42)
    p.add_argument("--sheen", type=float, default=0.0)
    p.add_argument("--repair", dest="repair", action="store_true", default=False,
                   help="fill edge-only touching voxels (cleaner bevel, changes art)")
    p.add_argument("--keep-alpha0", action="store_true",
                   help="keep voxels whose palette alpha is 0")
    p.add_argument("--res", type=int, default=900)
    p.add_argument("--samples", type=int, default=64)
    p.add_argument("--cam-az", type=float, default=55.0)
    p.add_argument("--cam-el", type=float, default=22.0)
    p.add_argument("--standard", action="store_true")
    p.add_argument("--key", type=float, default=3.2)
    p.add_argument("--rim", type=float, default=2.2)
    p.add_argument("--world", type=float, default=0.35)
    p.add_argument("--out", default=None, help="save .blend here")
    p.add_argument("--render", default=None, help="render a PNG here (optional)")
    p.add_argument("--export", default=None, help="export .glb here")
    p.add_argument("--apply", action="store_true", help="apply modifiers")
    return p.parse_args(argv)


def main():
    t0 = time.time()
    args = parse_args()
    bpy.ops.wm.read_factory_settings(use_empty=True)

    vf = read_vox(args.vox)
    vox, dropped = collect_voxels(vf, args.keep_alpha0)
    colors = sorted({v for v in vox.values()})
    print("vox: v%d, %d models, %d voxels, %d colours%s"
          % (vf.version, len(vf.models), len(vox), len(colors),
             (", %d alpha-0 dropped" % dropped) if dropped else ""))

    if args.repair:
        n = repair_edge_pinches(vox)
        print("vox: repaired %d edge-pinch cells" % n)

    if args.mode == "shell":
        mesh, face_colors = build_shell(vox, args.scale)
    else:
        mesh, face_colors = build_pervoxel(vox, args.scale,
                                           args.bevel * args.scale, args.segments)

    obj = bpy.data.objects.new("vox", mesh)
    bpy.context.scene.collection.objects.link(obj)
    if args.colors == "attribute":
        apply_color_attribute(mesh, face_colors)
        mesh.materials.append(material_from_attribute(
            "vox", args.shader_bevel, args.roughness, args.sheen))
    else:
        apply_material_slots(mesh, face_colors, args.shader_bevel,
                             args.roughness, args.sheen)
    shade_auto_smooth(obj, 32.0 if args.mode == "shell" else 60.0)

    if args.mode == "shell":
        add_bevel_modifier(obj, args.bevel * args.scale, args.segments, args.angle)
    bpy.context.view_layer.update()

    dg = bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(dg).to_mesh()
    final = (len(ev.vertices), len(ev.polygons))
    final_hash = mesh_hash(ev)
    obj.evaluated_get(dg).to_mesh_clear()
    print("mesh: %d verts / %d faces -> %d verts / %d faces after modifiers"
          % (len(mesh.vertices), len(mesh.polygons), final[0], final[1]))

    setup_scene(args, obj)

    if args.apply or args.export:
        bpy.context.view_layer.objects.active = obj
        for m in list(obj.modifiers):
            bpy.ops.object.modifier_apply(modifier=m.name)

    if args.out:
        obj["vox_source"] = os.path.basename(args.vox)
        obj["vox_content_hash"] = final_hash
        bpy.ops.wm.save_as_mainfile(filepath=os.path.abspath(args.out))
        manifest = {
            "source": os.path.abspath(args.vox),
            "blender": bpy.app.version_string,
            "mode": args.mode,
            "voxels": len(vox),
            "colors": len(colors),
            "models": len(vf.models),
            "verts": final[0],
            "faces": final[1],
            "content_hash": final_hash,
            "bevel": args.bevel,
            "segments": args.segments,
            "angle": args.angle,
            "scale": args.scale,
            "seconds": round(time.time() - t0, 2),
        }
        with open(os.path.abspath(args.out) + ".json", "w") as fh:
            json.dump(manifest, fh, indent=2, sort_keys=True)
        print("saved", args.out)

    if args.export:
        bpy.ops.export_scene.gltf(filepath=args.export, export_format="GLB")
        print("exported", args.export)

    if args.render:
        bpy.context.scene.render.filepath = os.path.abspath(args.render)
        bpy.context.scene.render.image_settings.file_format = "PNG"
        bpy.ops.render.render(write_still=True)
        print("rendered", args.render)

    print("done in %.2fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
