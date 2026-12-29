# voxel

`.vox` (MagicaVoxel / roomtaker output) to stylized Blender scenes, deterministically, headless.

Three scripts, no Blender add-ons, no randomness, no booleans or remesh. The
`.blend` path never imports the print code.

| path | what |
|---|---|
| `docs/vox2blend.md` | the design write-up: what the format holds, what "deterministic" can mean for `.blend`, the edge pass, the axis and palette traps |
| `scripts/vox_stylize.py` | one `.vox` to one `.blend`: parse, lattice mesh, bevel, colour, save |
| `scripts/batch.py` | headless batch over an export tree: `.blend` per room plus a manifest and a zip |
| `scripts/printable.py` | the print side, kept out of the render path: mesh health, base plate, bed layout, STL |
| `patches/roomtaker-tile-origin.patch` | one-hunk fix for tiled rooms in roomtaker (`write_vox` placed each tile at the 256 grid corner instead of its own bbox minimum) |

## Quick start

```bash
# one file
blender -b --factory-startup -P scripts/vox_stylize.py -- room.vox --out room.blend

# a whole export tree, one downloadable zip
blender -b --factory-startup -P scripts/batch.py -- out/ --zip

# same, plus printable STL (secondary)
blender -b --factory-startup -P scripts/batch.py -- out/ --stl --print-size 180 --split-parts
```

`batch.py` reads the nested roomtaker layout (`room.vox`, `models/*.vox`, `room.dat`,
`manifest.json`) and builds one named object per thing when `roomtaker.py` is
findable, falling back to the merged `room.vox` otherwise.

### Where roomtaker.py lives

`roomtaker.py` is in `roomsdotxyz/` on the **`rooms` branch**, not on `main`. So:

```bash
# merged room.vox only, works straight from main
blender -b --factory-startup -P voxel/scripts/batch.py -- out/ --zip

# one named object per thing: get both trees in one working copy
git checkout rooms
git checkout main -- voxel
blender -b --factory-startup -P voxel/scripts/batch.py -- out/ --zip
```

`batch.py` looks for `roomtaker.py` next to itself, in `../roomsdotxyz`, and two
levels up, so a roomtaker checkout or the `rooms` branch both work unchanged.

## Determinism

Geometry, the bevel modifier's output and the colour assignment are identical run
to run, and STL and glTF exports are byte-identical. `.blend` bytes are not, because
the format embeds pointer and ID data, so the contract is a canonical content hash:
stored in the object as `vox_content_hash` and in `room.json`.

Pin the Blender version, run `--factory-startup`, and compare hashes, not bytes.
