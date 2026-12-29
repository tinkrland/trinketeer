"""
printable.py -- the 3D-printing side of the voxel pipeline, kept separate.

`batch.py` produces the deliverable (.blend). This module is the optional
secondary path: does the mesh survive a slicer, does it fit a bed at a sane
voxel size, and how do the disconnected bodies get onto the plate. Nothing here
is needed for a .blend, so batch.py only imports it when --stl is used.

    import printable as pr
    pr.mesh_stats(mesh)                 # manifold / volume / size report
    pr.print_blockers(stats, 0.8)       # reasons a slicer would complain
    pr.add_base_plate(vox, 2)           # slab under the footprint
    pr.drop_to_floor(vox)               # lower each body onto the bed
    pr.export_stl("room.stl", [obj])    # millimetres, binary STL

Everything is deterministic: the voxel helpers are integer set operations, the
mesh measurements are bmesh queries, and the STL writer emits triangles in
polygon order.
"""

import os

import bmesh
import bpy

NEIGHBOURS = [(1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)]


# ---------------------------------------------------------------------------
# voxel-space surgery (integer only)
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
# measurement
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


def quick_health(mesh):
    """Cheap check: count of boundary and non-manifold edges. Used per object
    when a room is split into many named things."""
    bm = bmesh.new()
    bm.from_mesh(mesh)
    bad = sum(1 for e in bm.edges if e.is_boundary or not e.is_manifold)
    bm.free()
    return bad


def mesh_stats(mesh):
    """Full report on the applied mesh: watertightness, volume, size, bodies."""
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


def print_blockers(stats, min_voxel_mm=0.8, split_parts=False):
    """Reasons a slicer or a printer would object. Empty list means printable.

    Not a gate on the .blend: printing is the secondary use of the same mesh."""
    reasons = []
    if not stats.get("watertight"):
        reasons.append("not watertight")
    if stats.get("volume_mm3", 0) <= 0:
        reasons.append("inverted normals")
    mm = stats.get("voxel_mm")
    if mm and mm < min_voxel_mm:
        reasons.append("voxel %.3fmm below %.2fmm minimum" % (mm, min_voxel_mm))
    if stats.get("bodies", 0) > 1 and not split_parts:
        reasons.append("%d separate bodies" % stats["bodies"])
    return reasons


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def _select(objects):
    bpy.ops.object.select_all(action="DESELECT")
    for o in objects:
        o.select_set(True)
    bpy.context.view_layer.objects.active = objects[0]


def export_stl(path, objects):
    """Binary STL of the given objects in scene units. With a millimetre scene
    (--print-size) the numbers in the file are millimetres, which is what
    slicers assume. Byte-identical across runs."""
    if not objects:
        return
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    _select(objects)
    bpy.ops.wm.stl_export(filepath=path, export_selected_objects=True,
                          global_scale=1.0)


def export_stl_per_body(obj, parts_dir, prefix="part"):
    """Split one mesh into its disconnected bodies and write one STL each.
    Returns the number of files written."""
    os.makedirs(parts_dir, exist_ok=True)
    _select([obj])
    bpy.ops.mesh.separate(type="LOOSE")
    parts = sorted(bpy.context.selected_objects, key=lambda o: o.name)
    for i, part in enumerate(parts):
        export_stl(os.path.join(parts_dir, "%s%02d.stl" % (prefix, i)), [part])
    return len(parts)
