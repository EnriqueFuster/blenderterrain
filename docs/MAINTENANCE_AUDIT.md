# Workflow and packaging audit

Baseline: `develop` at `3669c23`. Implementation branch:
`fix/workflow-consistency-and-packaging`. No provider endpoints, product identities,
dependency requirements, supported versions or serialized job schemas are changed.

## Findings and corrections

| Finding | Evidence | Action | Verification |
| --- | --- | --- | --- |
| No imagery with Native spacing | Both UI paths looked up the catalog before checking `NONE` | Resolve presence and spacing together; retain explicit No Imagery during initial discovery | Portable option tests and Blender validation/persisted-plan regression |
| Truncated worker result leaves the scene busy | JSON read failure returned before process termination was checked | Keep polling live processes; release completed jobs with a diagnostic and preserve evidence | Blender cases for truncated/non-object/invalid-state results, missing results, and valid results |
| Shared partial downloads interfere | Interleaved same-destination transfers reproduced failure | Give each writer its own partial; atomically publish and reuse a validated winning cache entry | Deterministic interleaving and threaded cancellation tests |
| Immutable job JSON could be replaced | Existence check followed by `os.replace` was not exclusive | Publish without replacement; preserve the first complete result | Interleaved result-publication regression |
| Window writer cleanup could delete another writer's output | Cleanup removed the final array regardless of ownership | Track publication ownership and use unique array/metadata temporaries | Interleaved elevation-window regression |
| EPSG:4087 classified as geographic | The writer classified EPSGs by number range | Use PyProj CRS metadata; reject unsupported/non-2D CRSs | Rasterio and tifffile checks for 4087, 4326, 25830, Area/Point and NoData |
| Installed smoke assumes a default ROI | Baseline installed ZIP fails with `Define an area of interest first` | Assert the empty initial state, then explicitly set Valencia | Real ZIP installation and smoke in clean Blender profiles |
| Development instructions enter the ZIP | Baseline ZIP included `AGENTS.md` and `.agents/` | Exclude both from the manifest | ZIP content and CRC inspection; runtime assets retained |
| NumPy 1.26 typing differs | Baseline mypy reports two errors under Python 3.12 / NumPy 1.26.4 | Preserve the validated Float32/UInt8 union and explicit UInt8 return dtype | mypy 2.4.1 with NumPy 1.26.4 and the existing Python 3.13 environment |

## Shared policy and compatibility

- `catalog_grid_options` shares native-resolution and CRS defaults between preview
  and confirmed execution. The existing planner still owns grids, tiling and limits;
  the provider registry still owns provider-specific work areas.
- `resolve_imagery_options` distinguishes absent imagery, Native, Auto and explicit
  spacing. Local imagery uses inspected metadata rather than WMS estimates.
- Balanced remains the hidden default for new scenes. Explicitly saved Conservative
  or Large profiles are honored consistently in preview and both persisted job paths.
  Large scenes receive a memory warning. No new UI control or migration is introduced.
- Partial files are owned by their writer. Abandoned files are left for explicit cache
  cleanup rather than deleting an unowned `.part` that may be active elsewhere.
- Cached HTTP TIFFs may reuse a validated concurrent winner. Job results and other
  immutable outputs still reject overwrites. No cross-process lock service is added.

## Removed code and evidence

- `_sample_grid`: `git grep -n '_sample_grid' 3669c23` found only its definition.
  The live nearest and bilinear coordinate samplers remain unchanged.
- `terrain_controls._collection`: identical lookup to the existing public
  `terrain_builder.collection_for_import`; all callers now use that function.
  Persistent collection identifiers and operator names remain unchanged.
- Sentinel-2 and WorldCover `_report`: identical bodies replaced by the shared
  `report_imagery_file` transfer helper. Existing acquisition tests cover their callers.
- `_write_json_atomic(overwrite=...)`: all three callers passed `False`; the unused
  overwrite branch is removed and the immutable contract is enforced atomically.
- Standalone BigTIFF imports exposed an existing `io -> core.__init__ -> io` cycle
  when tests were run independently. The CRS normalization import is deferred until
  parsing; algorithms and public interfaces remain unchanged.

## Validation boundaries

Commands run from the repository root include `python -m pytest -q`,
`ruff check blender_terrain tests scripts`, `mypy blender_terrain`, the source and
installed-extension smoke scripts, the manifest ZIP build and the Setuptools wheel
build. Exact environment-specific logs are retained under `.artifacts/audit-runtime/`.
OSTN15 oracle tests use a temporary verified grid copy named
`uk_os_OSTN15_NTv2_OSGBtoETRS.tif`, selected through `OSTN15_TEST_GRID`.

Blender runtime checks use Windows Blender 4.5.3 LTS and 5.2.0 LTS. The installed ZIP
is exercised in isolated user profiles, and the wheel is imported outside the checkout.
Python 3.12 checks use the locally available 3.12.10, not the diagnostic's 3.12.16.
No live provider downloads or interactive visual evaluation are claimed by this audit;
network/provider behavior is exercised through the existing offline fixtures.
