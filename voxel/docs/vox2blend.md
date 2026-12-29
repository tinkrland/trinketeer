# .vox → .blend, deterministic, headless, stylized edges

Backend design for turning roomtaker's `room.vox` output into Blender scenes with
the beveled voxel look, produced by a headless batch. Everything below was measured
with Blender 5.3.1 (headless, `--factory-startup`, CPU) on 10 real rooms exported
by roomtaker.

The `.blend` is the deliverable. STL and printability are a secondary use of the
same geometry and are opt-in.

---

## 1. What roomtaker emits

Read from `roomtaker.py`, confirmed against the exported files:

| property | value |
|---|---|
| version | `VOX ` 200 |
| geometry | one flattened voxel list, 1:1 scale, integer coords |
| models | 1, or N tiles when the scene exceeds 256 on any axis |
| tiling | root `nTRN`(0) → `nGRP`(1) → `nTRN`(child = `nSHP`) per tile, `_t` only |
| palette | one global `RGBA` chunk, 256 entries, index 0 unused |
| colours | up to 255 distinct RGBA, 5-bit quantized above that |
| alpha | preserved from the source palette |
| rotation | snapped to 90° |

### 1.1 The export is nested

`room.vox` is not the whole story. Each room directory holds:

```
<room>/room.vox        merged, one flattened voxel list, no identity
<room>/models/*.vox    one file per distinct model, raw local voxels
<room>/room.dat        the scene graph: transforms, tints, hierarchy
<room>/manifest.json   per-thing summary (name, model, pos, rot, scale, path)
<room>/project.dat     the project
<room>/original.zip    the untouched source
```

`btco__adventure` has 13 model files and 31 things; `btco__city` has 44 things.
Several things share one model file, so the models are a dictionary, not a list.

The merged `room.vox` throws away which voxel belongs to which thing. The nested
files keep it, and `room.dat` is the only place the per-thing **colour tint**
lives (`#000000`, `#ffcc55` and so on in `btco__clone`; all white in
`btco__adventure`). So the nested layout is the better input, and the merged file
is the fallback.

`batch.py --source things` rebuilds every thing from `models/*.vox` + `room.dat`
using roomtaker's own parser and its exact transform chain, so the per-thing
scene and `room.vox` describe the same geometry. Verified: for all 8
single-model rooms the two voxel sets are **identical**, and for the 2 tiled rooms
they are identical once the room is re-exported with the tile fix.

### 1.2 Axes: rooms is Y-up, MagicaVoxel and Blender are Z-up

From the scripting docs: a Thing's `getUpDir` is "the direction of the Thing's
local Y axis, that is, where it thinks up is. This is different from the world's Y
axis", and `takePhoto` frames along "the local +Z axis". So **rooms.xyz world space
is Y-up with +Z forward**. MagicaVoxel is Z-up (models are built on the XY plane).
Blender is Z-up.

`merge_room` correctly converts each *model* from MagicaVoxel Z-up into rooms Y-up
(`room_y = model_z`), but the merged output is then written into the `.vox` as-is.
So `room.vox` is **rooms-space, Y-up**, which is why it opens rotated 90° in
MagicaVoxel, and why a converter that treats it as Z-up puts every room on its
side in Blender.

Verified on the data rather than assumed: `Player` sits at `pos y = 0` and lands at
voxel `y` centre 0; `btco__cats` is a 1002-unit-tall tower and its `.vox` is 1016
along `y`, 237 along `z`; across all 10 rooms the `y` extent of the file tracks the
vertical extent of the things, and `z` tracks depth.

So the conversion into Blender is `(x, y, z) -> (x, -z, y)`. It is a proper
rotation (determinant +1), so face winding and outward normals survive untouched:
signed mesh volume still equals the voxel count exactly.

Three consequences for any converter:

* **Read the scene graph.** `btco__clone` and `btco__cats` are 2-model files; a
  "first SIZE/XYZI pair wins" reader loses most of the room.
* **Colours are arbitrary tints.** Rooms carry 24 to 97 distinct colours, so one
  Blender material per colour is the wrong default (§7).
* **The up axis differs at every hop.** Model (Z-up) -> room (Y-up) -> `.vox`
  (Y-up, unconverted) -> Blender (Z-up). Getting this wrong is silent: the mesh is
  still watertight and the hash still stable, it is just lying down.
* **Colour indices are 1-based.** `XYZI` stores index `i`, and the colour is
  palette entry `i-1`; index 0 is reserved. Reading `palette[i]` shifts every
  colour by one entry and silently misreads which voxels are transparent. This bit
  me: the cross-check against roomtaker's own reader went from 38,643 voxels of
  drift to 0 mismatches once fixed.
* **alpha 0 is in use.** `btco__calc` has 20 voxels at alpha 0 out of 36,337.
  Treated as opaque they become black cubes.

---

## 2. Two input problems to settle first

### 2.1 Tiled rooms are displaced (fixed, see the patch)

`write_vox()` translates each tile to `key * max_dim` but re-bases the tile's
voxels to the tile's own tight bounding box:

```python
ox, oy, oz = key[0] * max_dim, ...                 # translate
"voxels": [(x - min(txs), y - min(tys), z - min(tzs), c) for ...]
```

So a reader reconstructs `key*256 + (gx - min(tile))` while the true position is
`gx`: every tile is off by `key*256 - min(tile)`, which is zero only when a voxel
sits exactly on the tile boundary plane.

| room | extent the exporter reports | extent after re-reading | error |
|---|---|---|---|
| `btco__clone` | 639 × 69 × 116 | 612 × 69 × 100 | tile 1 shifted −27 x, −16 z |
| `btco__cats` | 134 × 1016 × 237 | 134 × 780 × 237 | tile 1 shifted −236 y |

One-line fix in `write_vox()`:

```python
tiles.append({
    "origin": (min(txs), min(tys), min(tzs)),
    "voxels": [(x - min(txs), y - min(tys), z - min(tzs), c) for ...],
})
```

Not repairable downstream: the file does not record the true minimum, so a reader
can only say "somewhere in this 256³ tile". Tiled rooms needed a re-export.
Single-model rooms were unaffected.

**Status: fixed.** `roomtaker-tile-origin.patch` is the one-hunk diff. Verified two
ways:

* synthetic round trip, sparse scene spanning 620 × 470 × 90 so no tile bbox starts
  on a 256 boundary: before, 63 voxels read back at the wrong positions (extent
  604 × 452 × 88); after, all 63 land exactly right (610 × 460 × 89);
* re-exported real rooms: `btco__cats` tile 2 moved from (0, 768, 0) to
  (31, 1004, 98), so the file now reads back at 134 × 1016 × 237, matching what the
  exporter always reported; `btco__clone` tile 2 from (512, 0, 0) to
  (539, 20, 0), reading back at 639 × 69 × 116.

Rooms exported before the fix still need re-exporting. Both re-exports convert
watertight through `batch.py`.

### 2.2 Transparent voxels

Drop `alpha == 0` (default), or give them a transparent material.

---

## 3. What "deterministic" can and cannot mean

The one result that contradicts the obvious assumption:

| artifact | byte-identical across two runs? |
|---|---|
| generated mesh (verts / faces / indices) | **yes** |
| bevel modifier's output mesh | **yes** |
| material and colour-attribute assignment | **yes** |
| `.glb` / `.obj` / `.ply` / `.stl` export | **yes** |
| **`.blend` file bytes** | **no** |

Two runs of the same room produce `.blend` files that differ in ~101,000 bytes out
of ~127,000 on a small model. The format writes runtime pointer and ID data that
has no stable value. So determinism has to be defined on content:

1. **Canonical content hash**: sha256 over rounded vertex coordinates, polygon
   vertex indices and material indices, taken from the **evaluated** (post-modifier)
   mesh. Stored in the object as `vox_content_hash` and in `room.json`.
2. **Verify by hash, not by bytes.** Two full batch runs over 10 rooms produced
   identical content hashes for all 10, and byte-identical STL.
3. **If a build system needs byte-stable artifacts**, emit STL or glTF from the
   same script. Those are reproducible to the byte.

Everything else that makes a Blender build reproducible is ordinary hygiene: pin
the Blender version, run `--factory-startup`, no add-ons, no
`Remesh`/`Subdivision`/`Boolean`/`Randomize`, fixed Cycles seed, and never let a
float epsilon decide topology.

---

## 4. Pipeline

```
read .vox ─► canonicalise ─► repair pinches ─► geometry ─► bevel ─► colour ─► .blend
```

| stage | determinism hazard | fix |
|---|---|---|
| parse | add-on version drift | own parser, ~150 lines, no add-ons |
| canonicalise | dict / set iteration order | one `sorted(vox)` drives everything downstream |
| geometry | float vertex welding | weld on **integer** corner coordinates (§5) |
| repair | order of added cells | lexicographically smallest cell, iterate to a fixed point |
| bevel | modifier internals on non-manifold input | manifold input + clamp overlap (§6) |
| colour | material index order | derived from the sorted colour list |
| emit | `.blend` bytes | hash content, sidecar manifest (§3) |

---

## 5. Geometry: weld on the lattice, not on floats

Every voxel corner is an integer triple, so the vertex table is
`dict[(int,int,int)] -> index`. Welding is then exact and order-independent: no
`merge by distance`, no epsilon, no "did these two vertices land on the same
float" question. Faces are emitted only where the neighbouring cell is empty, with
a fixed winding table per direction, iterating voxels in sorted order.

Verified on the output: 0 boundary edges, 0 wire edges, closed shell.

Cost is surface area, not volume: 7,854 voxels → 25,156 faces; 45,575 voxels →
101,028 faces (after a 0.12-voxel, 2-segment bevel).

---

## 6. The edge pass

Target look: a consistent small radius on every silhouette and feature edge, flat
voxel faces, clean normals. Options in the order I would recommend them:

**A. Angle-limited Bevel modifier on the shell** (default)
`limit_method=ANGLE`, `angle_limit=30°`, `clamp_overlap=True`, explicit sharp
miters, `harden_normals=True`, then smooth-by-angle at 32°. Coplanar voxel seams
are ignored because the angle between them is 0°, so only real silhouette and
feature edges round. Roughly 2x to 3x the triangles. Non-destructive in the
interactive path, applied in the batch.

**B. Per-voxel rounded cubes** (`--mode pervoxel`)
One cube beveled once with `bmesh.ops.bevel`, translated per voxel. Every voxel
reads individually with a crease between neighbours. No welding, so nothing can
pinch; but ~70 vertices per visible voxel, which is a small-object mode, not a
room mode (a 7,854-voxel room becomes 568,302 faces).

**C. Cycles Bevel node** (`--shader-bevel`)
Shader-only rounding, zero geometry, deterministic. Good as a thin extra on top of
A for hero shots; invisible to anything that reads the mesh.

**D. Don't.** Remesh destroys the voxel read and is slowest. Subdivision rounds the
silhouette into mush. Boolean-union of cubes is slow and fragile. None are needed.

**The one aesthetic dial** is bevel width as a fraction of a voxel:

| width | look |
|---|---|
| 0.02 | invisible at normal render size |
| 0.08 to 0.18 | the voxel-render look: soft corners, faces still flat |
| 0.25 | each voxel starts reading as a separate object |
| 0.35+ | gapped cubes, a different style |

### Making the shell manifold (the part that is easy to get wrong)

A vertex of the shell is manifold only when the surface around it is a single
disk. For a lattice corner, that means **both** the occupied and the empty cells of
its 2×2×2 cube must be face-connected. Testing only for "two voxels sharing an
edge" is not sufficient: six filled cells with the two empty ones diagonally
opposite also breaks the fan, and that configuration is common in real voxel art.

Measured on `btco__debate`: 12,015 voxels, the pairwise diagonal test left
**3 non-manifold vertices**, the full fan test leaves **0**.

Repair rule: for each lattice corner whose cube is not a disk, fill the
lexicographically smallest empty cell that already touches filled geometry, and
re-test; iterate to a fixed point. Deterministic, and it costs 0 to 675 cells
across the 10 rooms.

It changes the art (a diagonal staircase gains a corner), so it is a flag
(`--repair`, on by default in the batch, off in the single-file tool). Result:
**10/10 rooms watertight** after the bevel: 0 boundary edges, 0 non-manifold
edges, 0 non-manifold vertices.

---

## 7. Colour: one material, not 97

| mode | materials | `.blend` size (44,900-voxel room) |
|---|---|---|
| `--colors palette` | one per colour (96) | 1,793,626 B |
| `--colors attribute` (default) | 1 | 1,717,733 B |

`attribute` writes a `FLOAT_COLOR` corner attribute named `Col` and reads it with a
Vertex Color node into Base Color. One Principled BSDF for the whole room, exact
palette bytes preserved, and the bevel modifier interpolates the attribute onto
its new faces. Verified by reopening the saved files: 1 mesh object, 1 material,
`Col` present.

---

## 8. Headless batch

```bash
blender -b --factory-startup -P batch.py -- out/ --zip
```

Walks `out/`, converts every `<room>/room.vox`, writes `<room>/room.blend` plus
`<room>/room.json`, then one `rooms_blend.zip` for download. `--pattern` defaults
to `room.vox`, so the untouched `models/*.vox` files in each room folder are
skipped.

Per-room manifest (`room.json`) holds: voxel count, colours, triangles, bodies,
`watertight`, `content_hash`, `pinch_cells_repaired`, `alpha0_dropped`, settings,
Blender version, wall time.

The batch never stops on a bad room: it records the failure and continues. Exit
code is 0 unless `--strict` is passed.

Measured on 10 real rooms:

| room | voxels | triangles | bodies | time |
|---|---|---|---|---|
| `btco__adventure` | 7,873 | 50,312 | 27 | 0.9 s |
| `btco__car` | 16,031 | 81,084 | 17 | 1.1 s |
| `btco__bowl` | 38,770 | 112,232 | 22 | 2.5 s |
| `btco__clone` | 45,575 | 202,056 | 23 | 5.3 s |

Two full runs: identical content hashes for all 10 rooms, byte-identical STL,
`.blend` bytes different. That is the contract.

### 8.1 Per-thing mode (default)

`--source things` (default when `room.dat` and `models/` exist) writes a scene
instead of a blob: one mesh object per thing, named, with its own origin at the
thing's centre, linked into collections that follow the scene-graph path, all
parented to one root empty named after the room. One shared material.

Opened back from disk, `btco__adventure` gives 31 mesh objects (`Arrow`, `Cube 2`,
`Enemy`, `Enemy 2`, `Heart`, ...), collection `ROOT`, 1 material, `Col` on every
object.

| room | things | triangles | time |
|---|---|---|---|
| `btco__adventure` | 31 | 30,298 | 1.6 s |
| `btco__car` | 39 | 42,400 | 2.2 s |
| `btco__city` | 41 | 55,478 | 2.6 s |
| `btco__clone` | 31 | 103,686 | 4.3 s |

Extents after the axis fix, height on `z`: `btco__adventure` 183 x 137 x 147,
`btco__cats` 134 x 237 x 1016.

One subtlety worth keeping: the last writer must win **before** transparent voxels
are dropped, exactly as roomtaker's merge plus `collect_voxels` does. Filtering
alpha-0 per thing first made `btco__calc` disagree with `room.vox` on 46 cells.
Filtering once after the global dedupe makes it agree on all of them.

---

## 9. Printing (secondary)

`--stl` adds `room.stl` in millimetres; `--print-size 180` fits the longest axis to
180 mm; `--min-voxel-mm` flags a voxel too small for the nozzle.

The whole print side lives in `printable.py`, separate from the `.blend` path:
`mesh_stats`, `print_blockers`, `add_base_plate`, `drop_to_floor`, `export_stl`,
`export_stl_per_body`. `batch.py` imports it only when `--stl` is passed, so the
render path has no print code in it at all.

The honest result at 180 mm across the 10 rooms:

* **Voxel size**: 8 of 10 land between 0.92 mm and 2.47 mm, which prints. Two fail
  because those rooms are 1016 and 639 voxels along one axis (`btco__cats` 0.23 mm,
  `btco__clone` 0.29 mm). Fix: print larger, or downsample the lattice.
* **Bodies**: every room is 4 to 39 disconnected bodies, because a room is a
  collection of separate objects and the editor's floor is not model geometry.
  That is not a defect in the mesh, it is the shape of the data. Options:
  `--split-parts` (one STL per body, the honest answer), `--drop-to-floor`
  (lower each body onto the bed, keeping the X/Y layout), `--base-plate MM`
  (a slab under the footprint).

The mesh itself is always watertight, so a slicer will not reject it; the question
is only how the bodies sit on the bed.

---

## 10. Files

| file | role |
|---|---|
| `vox_stylize.py` | single file: parse, mesh, bevel, colour, save `.blend`, optional render |
| `batch.py` | headless batch over a directory, `.blend` + manifest + zip |
| `printable.py` | print side, imported by `batch.py` only with `--stl`: mesh health, base plate, bed layout, STL |

```bash
# one file
blender -b --factory-startup -P vox_stylize.py -- room.vox --out room.blend

# a whole export tree, downloadable bundle
blender -b --factory-startup -P batch.py -- out/ --zip

# same, plus printable STL
blender -b --factory-startup -P batch.py -- out/ --stl --print-size 180 --split-parts
```

---

## 11. Open ends

* **The tile bug (§2.1)** is the one thing worth fixing at the source before
  styling tiled rooms.
* **`MATL` chunks** carry per-voxel roughness/metal/emission. Mapping them to
  Principled inputs would preserve glass and glow, which roomtaker currently
  flattens into `manifest.json`.
* **Layers / hidden nodes.** `nTRN` carries a layer id and `_hidden`. Rooms do not
  use them; a general importer should.
* **Scale.** A 256³ room is 16.7M voxels worst case. The shell is O(surface) so it
  survives, but the Python face loop is the bottleneck; a numpy occupancy grid with
  vectorised face extraction is the next step if a room ever takes more than a few
  seconds.
* **The room shell.** Floor and walls are not model geometry, so a stylized render
  of a room is furniture floating in space. A generated floor plane at min Z would
  help both the render and the print.
