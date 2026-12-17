# BlenderTerrain

BlenderTerrain integrates the download, preparation and import of open raster data
into Blender. It combines national elevation models and orthophotos at the finest
source resolutions available through the supported products with global terrain
and satellite imagery sources.

National datasets include elevation grids down to **0.5 m** and orthophoto grids
down to **0.1 m** where available. Global elevation models are also included:
GEDTM30 provides modelled terrain and Copernicus GLO-30 provides surface elevation,
both at approximately **30 m** spacing. The extension locates the required tiles,
prepares the rasters and aligns elevation and imagery to create editable,
georeferenced terrain at real-world scale.

Compatible local surveys and georeferenced imagery can also be imported through
the same terrain workflow. Raster preparation, material creation and spatial
alignment are integrated into Blender without requiring a separate GIS application.

The resulting terrain provides a geographic base for geospatial visualization,
architecture and landscape design, reconstruction of real locations, masterplanning
and audiovisual production.

> **Demo video / GIF placeholder**
>
> A short demonstration of choosing an area, preparing data and creating terrain.

[Data coverage by country and product](docs/README.md) ·
[Installation](#installation) ·
[Terrain creation](#terrain-creation)


## Coverage at a glance

Finest source grid spacing available in supported areas. Coverage and effective
detail vary by survey; grid spacing is not a guarantee of positional or height accuracy.

| Area | Elevation | Imagery |
| --- | --- | --- |
| Spain | IGN/CNIG terrain and surface models down to **0.5 m** where surveyed | PNOA orthophotos, **0.25 m** catalog reference, varying by flight |
| Mainland Portugal | Original DGT terrain and surface models, **0.5 m / 2 m** with a free DGT account; anonymous derived terrain via Mapterhorn | DGT 2025 RGB orthophotos through WMS, **0.25 m** |
| Portugal: Madeira region | Madeira island terrain via Mapterhorn, **10 m**; global models elsewhere | Regional orthophotos, **0.1 m**, for Madeira, Porto Santo and Desertas |
| Portugal: Azores | Original DGT CDD terrain and surface models, **1 m / 5 m / 10 m** with a free account, where published | Regional orthophotos, **0.1 m**, for all nine islands; source editions detailed in the coverage guide |
| Metropolitan France and Corsica | RGE ALTI terrain **1 m**, MNS-Correl surface **0.5 m** | BD ORTHO **0.2 m** |
| Switzerland | swisstopo terrain and surface models down to **0.5 m** | SWISSIMAGE **0.1 m** grid, typically **0.2–0.25 m** effective detail in Alpine areas |
| United Kingdom | **1 m** in England, Wales and selected Scottish survey areas. Northern Ireland terrain **10 m** | Global satellite imagery or a local orthophoto |
| Worldwide | GEDTM30 modelled terrain and Copernicus GLO-30 surface at **~30 m** | Sentinel-2 RGB imagery and the WorldCover Sentinel-2 composite at **10 m** |

For territorial coverage, survey dates, format limitations, licenses and GEBCO
seabed coverage, see the [data coverage guide](docs/README.md).

## Installation

**Requires Blender 4.5 or later.** The extension targets Windows x64, Linux x64 and
macOS on Intel or Apple Silicon.

1. Obtain the installable ZIP through **one of these two options**:

   - **Packaged extension:** download the BlenderTerrain extension ZIP attached to
     [GitHub Releases](https://github.com/EnriqueFuster/blenderterrain/releases),
     when available. Keep it compressed and continue to step 2; no build is required.
   - **Build from source:** download and extract the
     [develop source archive](https://github.com/EnriqueFuster/blenderterrain/archive/refs/heads/develop.zip).
     From the folder containing `blender_manifest.toml`, run
     `blender --factory-startup --command extension build`.
     Continue to step 2 with the generated ZIP. The automatically generated
     **Source code (zip)** archive also requires this build step.
     If `blender` is not on PATH, use the full path to the Blender executable.

2. In Blender, open **Edit → Preferences → Get Extensions**, choose **Install from
   Disk** from the menu and select the packaged ZIP.
3. Set **Cache Directory** in the add-on preferences. Enable **Allow Online Access**
   to download data. Open the **Terrain** tab in the 3D Viewport sidebar
   (press **N** if the sidebar is hidden).

## Terrain creation

1. Under **Data Acquisition**, select **Download Official Data**. Define the area
   through coordinates, a polygon file or **Open Map Selector**, which opens a
   browser map for drawing the boundary.
2. Click **Refresh Availability**. Choose an elevation source and, optionally, an
   imagery source. **Native**, the default, preserves source spacing. **Auto** can
   use a coarser output grid for larger areas.
3. Click **Download and Prepare**. Once preparation finishes, open **Terrain Creation**
   and click **Create Terrain**.
4. Adjust displacement and subdivision under **Imported Terrain**. The resulting
   collection contains aligned terrain tiles at one metre per Blender unit, with
   source and attribution metadata. Export the prepared rasters as GeoTIFFs through
   **Export Prepared Rasters**.

The initial mesh is light: increase viewport or render subdivision to reveal more
of the prepared heightmap. Pack imagery into the `.blend` for portable scenes, or
use **Bake and Merge Terrain** to replace the editable tiles with one evaluated mesh.

Small initial areas make it easier to assess detail and processing requirements
before preparing a larger scene.

**Local raster workflow:** Under **Data Acquisition**, select **Use Local Rasters**.
Select a compatible tiled Float32 elevation GeoTIFF or a folder of aligned tiles.
Optionally add an orthophoto in the same projected coordinate system covering the
elevation area. Click **Refresh Local Sources**, **Prepare Local Data**, then
**Create Terrain**.
[Supported local formats and georeferencing](docs/README.md#local-rasters).

## License and attribution

BlenderTerrain is distributed under GPL-3.0-or-later. Each geographic dataset
retains its own terms and attribution requirements. Published scenes, renders and
exported datasets must include the credits required by the sources used.
[Provider licenses and credits](docs/README.md#licensing-and-attribution).

<details>
<summary>Development and tests</summary>

From the repository root, install the development dependencies in a Python virtual
environment and run:

```sh
python -m pip install -e ".[dev]"
python -m pytest
python -m ruff check blender_terrain tests scripts
python -m mypy blender_terrain
```

Portable geospatial modules remain independent of Blender. Blender integration
checks are provided in [scripts/smoke_test_blender.py](scripts/smoke_test_blender.py)
and [scripts/smoke_test_installed_extension.py](scripts/smoke_test_installed_extension.py).
They run inside Blender with the required dependencies available. Online provider
diagnostics are opt-in and separate from the default test suite.

</details>

## Gallery

> **Render example 1 placeholder** — high-resolution national terrain and orthophotography.

> **Render example 2 placeholder** — coastal terrain with composed bathymetry.

> **Render example 3 placeholder** — worldwide terrain with satellite imagery.
