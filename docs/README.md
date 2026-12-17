# Data providers and products

Choose elevation and imagery independently for your area of interest (ROI).
This guide explains the available data, access methods and practical limitations.
For installation and the workflow, see the [main README](../README.md).

**Inventory updated: 12 December 2026.** The [bundled catalog](../blender_terrain/catalog/data/)
contains **54 records: 50 selectable products and 4 research entries**.
This review checks implementation and published documentation, not fresh downloads
of every product. Local coverage and service availability still require acquisition.

- [Choosing data](#choosing-data)
- [Spain](#spain--igncnig-and-pnoa)
- [Portugal](#portugal--dgt-and-mapterhorn)
- [France](#france--ign-géoplateforme)
- [Switzerland](#switzerland--swisstopo)
- [United Kingdom](#united-kingdom)
- [Worldwide elevation and imagery](#worldwide-elevation-and-imagery)
- [Bathymetry](#bathymetry--gebco-2026)
- [Local rasters](#local-rasters)
- [Licensing and attribution](#licensing-and-attribution)

## Choosing data

| Need | Choose | What to expect |
| --- | --- | --- |
| Ground relief without buildings or vegetation | DTM | National terrain models, or a modelled global alternative such as GEDTM30. |
| Roofs, trees and surface structures | DSM | A height field of the visible surface, not separate building meshes. |
| Fine visual detail | Aerial orthophoto | Usually sharper than satellite imagery; dates and coverage vary locally. |
| Dated imagery outside local coverage | Sentinel-2 L2A | 10 m RGB with date and cloud filtering. |
| A fixed satellite backdrop | WorldCover Sentinel-2 composite | Static 2021 imagery, distinct from land-cover classification. |
| Coastal seabed | GEBCO | Coarse bathymetry with a source-type grid. |

**Resolution is grid spacing, not positional or height accuracy.** Image resolution
and elevation resolution are independent. A 10 cm orthophoto does not improve the
detail of a 2 m height model; finer output pixels or extra subdivisions cannot
recover observations absent from the source.

**Availability:** *Integrated* means implemented and selectable; *Research* means
not offered for download. Integration does not imply continuous geographic
coverage or guaranteed service availability.

## Spain — IGN/CNIG and PNOA

**Integrated.** [Catalog](../blender_terrain/catalog/data/spain.toml).
MDT products describe ground relief; MDS products include surface features.
Exact availability and capture dates depend on individual published sheets.

**Territorial scope in the add-on:** mainland Spain, the **Balearic Islands**,
**Canary Islands**, **Ceuta** and **Melilla** are included in catalog search and
planning. This is not a promise that every product covers every territory. The
third-coverage 0.5 m products remain incomplete; Canary Islands acquisition has
additional CRS restrictions described below.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| IGN / CNIG | `MDT50CM` | DTM | 0.5 m | Third coverage; incomplete. |
| IGN / CNIG | `MDT02` | DTM | 2 m | Second coverage; sheet discovery required. |
| IGN / CNIG | `MDT05` | DTM | 5 m | Second coverage; sheet discovery required. |
| IGN / CNIG | `MDT25` | DTM | 25 m | Second coverage; sheet discovery required. |
| IGN / CNIG | `MDT200` | DTM | 200 m | Second coverage; sheet discovery required. |
| IGN / CNIG | `MDS50CM` | DSM | 0.5 m | Third coverage; incomplete. |
| IGN / CNIG | `MDS02` | DSM | 2 m | Second coverage; sheet discovery required. |
| IGN / CNIG | `MDS05` | DSM | 5 m | Second coverage; sheet discovery required. |
| IGN / PNOA | `PNOA_MA` | PNOA Máxima Actualidad orthophoto | 0.25 m catalog reference | Latest published mosaic; effective resolution and flight year vary spatially. |

**Access:** elevation TIFFs use the official CNIG batch workflow directly from
Python. No Java, JDK, OpenWebStart or JAR is required. PNOA retains its separate
WMS image service. Validated sheets are cached; failures never replace a selected
2 m product with a 5 m model.

**Limits:** CNIG acquisition follows an observed official-client contract, not a
documented third-party API. Canary Islands support remains constrained by CRS
validation: inconsistent sheet metadata is rejected and PNOA does not accept
EPSG:4083 requests.

**Sources:** [CNIG Download Centre](https://centrodedescargas.cnig.es/CentroDescargas/),
[official batch-download manual](https://www.cnig.es/RSSCDD/archivos/CDD_OWS_English.pdf),
[PNOA WMS capabilities](https://www.ign.es/wms-inspire/pnoa-ma?SERVICE=WMS&REQUEST=GetCapabilities).

## Portugal — DGT and Mapterhorn

**Integrated.** [Catalog](../blender_terrain/catalog/data/portugal.toml).
Original DTM and DSM products use DGT CDD; Mapterhorn provides terrain alternatives
without an account. Orthophotos use national and regional services.

**Territorial scope in the add-on:** mainland Portugal, **Madeira** and all nine
**Azores islands**. Porto Santo and Desertas have regional orthophotos but no
integrated national elevation product; Selvagens have neither. Global models
remain separate alternatives. Actual coverage depends on published tiles.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| DGT CDD | `PT_DGT_MDT_50CM` | DTM | 0.5 m | Mainland; account required. |
| DGT CDD | `PT_DGT_MDS_50CM` | DSM | 0.5 m | Mainland; account required. |
| DGT CDD | `PT_DGT_MDT_2M` | DTM | 2 m | Mainland; account required. |
| DGT CDD | `PT_DGT_MDS_2M` | DSM | 2 m | Mainland; account required. |
| DGT CDD | `PT_DGT_ACORES_MDE_1M` | DTM | 1 m | Azores; account required. |
| DGT CDD | `PT_DGT_ACORES_MDE_5M` | DTM | 5 m | Azores; account required. |
| DGT CDD | `PT_DGT_ACORES_MDE_10M` | DTM | 10 m | Azores; account required. |
| DGT CDD | `PT_DGT_ACORES_MDS_1M` | DSM | 1 m | Azores; account required. |
| DGT CDD | `PT_DGT_ACORES_MDS_5M` | DSM | 5 m | Azores; account required. |
| DGT CDD | `PT_DGT_ACORES_MDS_10M` | DSM | 10 m | Azores; account required. |
| DGT via Mapterhorn | `PT_MAPTERHORN_MDT` | Derived DTM | 0.5 m source | Partial mainland coverage; no account. |
| IGP / Madeira via Mapterhorn | `PT_MAPTERHORN_MADEIRA_MDT` | Derived DTM | 10 m source | Madeira island; no account. |
| DGT | `PT_DGT_ORTOS_2025_WMS` | RGB orthophoto | 0.25 m | Mainland; 2025 edition. |
| DROTe / Madeira | `PT_MADEIRA_ORTOS_2023_WMS` | RGB orthophoto | 0.1 m | Madeira, Porto Santo and Desertas; 2023. |
| SRAAC / Government of the Azores | `PT_AZORES_SMG_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | São Miguel; 2024 with a 2021 Lagoa do Fogo patch. |
| SRAAC / Government of the Azores | `PT_AZORES_SMA_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Santa Maria; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_TER_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Terceira; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_GRA_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Graciosa; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_SJO_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | São Jorge; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_PIC_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Pico; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_FAI_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Faial; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_FLO_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Flores; 2024. |
| SRAAC / Government of the Azores | `PT_AZORES_COR_ORTHO_2024_WMS` | RGB orthophoto | 0.1 m | Corvo; 2024. |

**Access:** original elevation GeoTIFFs require a free [DGT CDD account](https://cdd.dgterritorio.gov.pt/).
Use **Connect Account** in BlenderTerrain preferences. **Remember account on this
computer** restores it between sessions through the system password manager;
Linux requires Secret Service and `secret-tool`. **Forget Saved Account** removes
it. Mapterhorn and orthophotos require no account; imagery is delivered as RGB
WMS windows, not the original RGB+NIR files.

**Limits:** Mapterhorn terrain is already reprojected and encoded in elevation
tiles; it does not preserve the original GeoTIFF grid and supplies no Portuguese
DSM. Its Madeira source is 10 m, distinct from the regional 5 m model, which is not
integrated. DGT survey dates and regional image coverage vary locally. CDD access
follows the official portal workflow rather than a documented automation API;
portal changes may require an adapter update.

**Sources:** [DGT relief models](https://www.dgterritorio.gov.pt/atividades/cartografia/cartografia-topografica/modelos-digitais),
[DGT orthophoto metadata](https://snig.dgterritorio.gov.pt/rndg/srv/api/records/96d83932-f957-40d6-a2ea-3a25751c4b2d),
[Mapterhorn attribution](https://mapterhorn.com/attribution/) and [data access](https://mapterhorn.com/data-access/),
[Madeira orthophoto metadata](https://snig.dgterritorio.gov.pt/rndg/srv/api/records/08c3bd64-ccd2-4bde-a8b2-b915bff64dd9).
Official Azores dataset and service links are listed per product in the catalog.

## France — IGN Géoplateforme

**Integrated.** [Catalog and WMS contracts](../blender_terrain/catalog/data/france.toml).

**Territorial scope in the add-on:** metropolitan mainland France and **Corsica**,
using Lambert-93 (EPSG:2154). **Overseas territories are not integrated** into this
French adapter: this includes Guadeloupe, Martinique, French Guiana, Réunion,
Mayotte and other overseas territories. IGN publishes some overseas datasets,
including MNS-Correl, but this implementation does not request their regional
coverage/CRS. Compatible global or local data remain separate alternatives.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| IGN France / Géoplateforme | `FR_RGE_ALTI_1M` | RGE ALTI DTM | 1 m | Ground relief; source density and accuracy vary. |
| IGN France / Géoplateforme | `FR_MNS_CORREL_50CM` | MNS-Correl DSM | 0.5 m | Buildings and vegetation from aerial-image correlation; gaps remain possible. |
| IGN France / Géoplateforme | `FR_BD_ORTHO` | BD ORTHO orthophoto | 0.2 m | Aerial texture; edition and effective detail vary spatially. |

**Access:** Géoplateforme WMS returns numeric Float32 BIL elevation windows and
PNG imagery. Elevation values are not inferred from shaded-relief pictures.
MNS-Correl is distinct from IGN's LiDAR HD DSM, which is not a separate integrated
product. Valid pixels are checked during acquisition.

**Sources:** [RGE ALTI](https://cartes.gouv.fr/rechercher-une-donnee/dataset/IGNF_RGE-ALTI),
[MNS-Correl](https://www.data.gouv.fr/datasets/mns-correl),
[BD ORTHO](https://cartes.gouv.fr/rechercher-une-donnee/dataset/IGNF_BD-ORTHO),
[Géoplateforme WMS capabilities](https://data.geopf.fr/wms-r/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities).

## Switzerland — swisstopo

**Integrated: all three products are selectable.**
[Catalog](../blender_terrain/catalog/data/switzerland.toml).
The adapter discovers dated tiles through STAC and reads intersecting GeoTIFF/COG
windows in LV95 (EPSG:2056). Elevation retains the LN02 height reference.

**Territorial scope in the add-on:** Swiss DTM and DSM search is restricted to
Switzerland. SWISSIMAGE search also includes **Liechtenstein**. Actual tile
availability and valid pixels still require acquisition; these scopes do not
extend the national products to neighbouring France, Italy, Austria or Germany.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| swisstopo | `CH_SWISSALTI3D` | swissALTI3D DTM | 0.5 m and 2 m | Ground relief; some 0.5 m cells are oversampled from sparser observations. |
| swisstopo | `CH_SWISSSURFACE3D_RASTER` | swissSURFACE3D Raster DSM | 0.5 m | Buildings, vegetation and bridges; capture years differ by tile. |
| swisstopo | `CH_SWISSIMAGE_DOP10` | SWISSIMAGE orthophoto | 0.1 m and 2 m COG variants | Switzerland and Liechtenstein search scope; effective Alpine detail is commonly 0.2–0.25 m. |

The latest compatible edition is selected per tile, so a large ROI may combine
dates. **Native** imagery requests the 0.1 m variant; coarser outputs use a suitable
source variant and reduction. The 2 m distribution is a lower-detail alternative.

**Accuracy reference:** swisstopo reports about 0.3 m for newer swissALTI3D LiDAR
observations and 1–3 m for high-altitude stereo-correlation data. Its swissSURFACE3D
specification gives 0.2 m planimetric and 0.1 m altimetric accuracy at one sigma.
These describe source quality, not guaranteed Blender output accuracy.

**Compatibility limit:** the official 2026 SWISSIMAGE specification introduces
RGBN (red, green, blue, near-infrared). The current adapter treats a fourth band
as alpha; RGBN needs a separate correction and validation. Do not assume every
new edition is supported. Some lake imagery requires an additional Planet credit.

**Sources:** [swissALTI3D](https://www.swisstopo.admin.ch/en/height-model-swissalti3d),
[swissSURFACE3D Raster](https://www.swisstopo.admin.ch/en/height-model-swisssurface3d-raster),
[SWISSIMAGE specifications](https://www.swisstopo.admin.ch/en/orthoimage-swissimage-10),
[STAC collections](https://data.geo.admin.ch/api/stac/v1/collections).

## United Kingdom

**Integrated: seven selectable elevation products.**
[Catalog and endpoints](../blender_terrain/catalog/data/united_kingdom.toml).
Choose the relevant national source; the integration does not provide one
continuous UK-wide high-resolution elevation service.

**Territorial scope in the add-on:** England, Wales, Scotland and Northern Ireland
use separate sources. Scottish coverage is limited to Phase 1 survey sites.
No dedicated products are integrated for the Crown Dependencies (Isle of Man,
Jersey and Guernsey) or British Overseas Territories. Broad UK search envelopes
can still list a candidate near a dependency; that does not establish data coverage.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| Environment Agency (England) | `GB_ENG_EA_LIDAR_COMPOSITE_1M_DTM` | DTM | 1 m | 2022 composite; about 99% of England, with local gaps. |
| Environment Agency (England) | `GB_ENG_EA_LIDAR_COMPOSITE_1M_DSM_LAST_RETURN` | Last-return DSM | 1 m | 2022 composite; includes surface features, distinct from first-return DSM. |
| DataMapWales | `GB_WLS_DMW_LIDAR_1M_32F_DTM` | DTM | 1 m | Catalogued 2020–2023 composite; NoData outside the Welsh footprint. |
| DataMapWales | `GB_WLS_DMW_LIDAR_1M_32F_DSM` | DSM | 1 m | DTM and DSM cells may originate from different campaigns. |
| Scottish Public Sector LiDAR | `GB_SCT_SRSP_PHASE1_DTM` | DTM | 1 m | Phase 1, 2011–2012; scattered survey sites, not national coverage. |
| Scottish Public Sector LiDAR | `GB_SCT_SRSP_PHASE1_DSM` | DSM | 1 m | Same Phase 1 scope; missing tiles and NoData are checked. |
| OSNI | `GB_NIR_OSNI_10M_DTM` | DTM | 10 m | Open-data sheet archive; stereo-derived terrain, not 1 m LiDAR. |

**Access:** England last-return DSM uses original 2022 composite GeoTIFFs from the
official survey portal: only intersecting 5 km tiles are downloaded, at native 1 m
spacing in EPSG:27700. ZIPs, GeoTIFFs and source URLs are cached; no alternate
product or lower resolution is substituted. England DTM retains WCS 2.0.1 subsets.
Wales uses published Float32
COGs; Scotland uses Phase 1 GeoTIFF tiles. OSNI reads TIFF members from grouped
ZIP archives with range access. Other Scottish phases are not integrated.

**Coordinates:** Welsh and Scottish inputs use British National Grid (EPSG:27700)
and bundled OSTN15 horizontal transformations. This does not transform heights
or provide epoch-aware survey positioning. British heights retain Ordnance Datum
Newlyn where specified. OSNI uses Irish Grid (EPSG:29903) and heights referenced
to Belfast Lough mean sea level; its provider reports 1 m RMSE accuracy.

**Sources:** EA [DTM](https://environment.data.gov.uk/dataset/13787b9a-26a4-4775-8523-806d13af58fc)
and [last-return DSM](https://environment.data.gov.uk/dataset/9ba4d5ac-d596-445a-9056-dae3ddec0178),
[DataMapWales viewer and COG links](https://datamap.gov.wales/maps/lidar-viewer/),
[Scottish LiDAR registry](https://registry.opendata.aws/scottish-lidar/),
[OSNI specifications](https://www.nidirect.gov.uk/articles/10m-digital-terrain-model-height-data).

## Worldwide elevation and imagery

**Integrated.** [Catalog](../blender_terrain/catalog/data/global.toml).
These are explicit alternatives to national products. Latitude limits are
the add-on's search domains, not guarantees of available tiles or clear pixels.

| Provider | Product ID | Data | Source spacing | Coverage / edition / limits |
| --- | --- | --- | --- | --- |
| OpenGeoHub | `GEDTM30_V11` | modelled DTM | 30 m | 65°S–85°N; v1.1. |
| Copernicus DEM | `COPERNICUS_GLO30_2021` | DSM | About 30 m | Public 2021 archive; omissions and no ocean tiles. |
| ESA WorldCover | `ESA_WORLDCOVER_S2_2021` | Sentinel-2 composite | 10 m | 60°S–84°N; fixed 2021 imagery. |
| Copernicus / Earth Search | `SENTINEL2_L2A` | RGB | 10 m | 56°S–84°N; dated Collection 1 L2A scenes. |

- **GEDTM30:** reads modelled elevation and uncertainty COG windows, plus a JRC
  [Global Surface Water v1.5](https://global-surface-water.appspot.com/download)
  occurrence mask (1984–2024). Useful for broad relief; uncertainty varies and it
  is not equivalent to surveyed national LiDAR.
- **Copernicus DEM:** reads public GLO-30 COG tiles. Buildings and vegetation
  remain in the model; it must not be interpreted as bare-earth terrain.
- **WorldCover composite:** converts RGB/NIR imagery to a fixed natural-colour
  texture. It is not the categorical land-cover raster and has no date selector.
- **Sentinel-2 L2A:** searches STAC, reads B04/B03/B02 and scene classification COGs,
  and masks clouds and invalid classes. Date range and scene cloud cover are
  configurable; blank dates use the preceding 365 days. Up to two acquisitions per
  grid tile can contribute to a texture, so dates may differ and gaps may remain.
  Scene cloud percentage does not guarantee a clear ROI.

**Sources:** [GEDTM30 v1.1](https://github.com/openlandmap/GEDTM30/releases/tag/v1.1),
[Copernicus DEM archive](https://registry.opendata.aws/copernicus-dem/),
[WorldCover annual composites](https://esa-worldcover.org/en/data-access),
[Sentinel-2 COG archive](https://registry.opendata.aws/sentinel-2-l2a-cogs/),
[Earth Search collection](https://earth-search.aws.element84.com/v1/collections/sentinel-2-c1-l2a).

## Bathymetry — GEBCO 2026

**Integrated.** Product `GEBCO_2026` supplies elevation and the Type Identifier
(TID) source grid at **15 arc-seconds**: about 463 m north–south, with east–west
spacing decreasing towards the poles. Many cells are interpolated; spacing does
not imply uniformly measured seabed or survey accuracy.

Acquisition first uses CEDA OPeNDAP. On service unavailability, the adapter requests
the **same 2026 elevation and TID cells** through the official GEBCO subset
application. Its fallback follows an observed web-application contract and can
be affected by service changes; it does not switch annual releases.

Composition retains valid land elevation, uses source classification to identify
water candidates, and can fill missing terrain cells with GEBCO. Resampling onto
a finer terrain grid adds no seabed detail. Heights assume mean sea level, but
shallow-water datums can differ. This is unsuitable for navigation or dependable
lake and river depths.

**Sources and citation:** [GEBCO specifications and terms](https://www.gebco.net/data-products-gridded-bathymetry-data/gebco2026-grid),
[CEDA collection](https://catalogue.ceda.ac.uk/uuid/b28510bfa05b4ce388d2315c10f5823d/),
[official subset application](https://download.gebco.net/),
[GEBCO Bathymetric Compilation Group 2026, DOI](https://doi.org/10.5285/4f68d5c7-45eb-f999-e063-7086abc036fa).

## Local rasters

**Use Local Rasters** accepts data you already hold, independently of the online
catalog. It is a separate input mode, not automatic mixing of local and online sources.

| Input | Accepted data | Requirements |
| --- | --- | --- |
| Elevation | One TIFF or a folder of TIFFs | Compatible tiled Float32 GeoTIFF layouts, projected metric CRS, aligned grids, consistent spacing and coverage of the requested area. |
| Imagery | GeoTIFF, PNG, JPEG, TIFF, BMP or WebP | Embedded GeoTIFF referencing, or a matching world file and `.prj`; square north-up pixels and a recognized projected metric EPSG CRS. |

Rotated imagery and arbitrary GDAL-supported layouts are not implied by these
format names. The [elevation](../blender_terrain/core/local_elevation.py) and
[imagery](../blender_terrain/core/local_imagery.py) validators define the supported layouts.

## Licensing and attribution

Software licensing does not replace data licensing. Retain the source, product,
acquisition year and modification notice appropriate to each render or export.

| Sources | Terms | Attribution to retain |
| --- | --- | --- |
| IGN/CNIG and PNOA | [IGN terms, compatible with CC BY 4.0](https://www.ign.es/resources/licencia/Condiciones_licenciaUso_IGN.pdf) | Product, date and IGN / contributing producers; identify derived work where applicable. |
| IGN France | [Licence Ouverte 2.0](https://www.data.gouv.fr/pages/legal/licences/etalab-2-0) | IGN, source and update date. |
| DGT Portugal | [CC BY 4.0, official orthophoto record](https://snig.dgterritorio.gov.pt/rndg/srv/api/records/96d83932-f957-40d6-a2ea-3a25751c4b2d) | `Fonte: Direção-Geral do Território (DGT)`; identify cropping/reprojection and retain the license reference. |
| Mapterhorn Portuguese terrain | [Source licenses and attribution](https://mapterhorn.com/attribution/) | DGT for mainland terrain; Instituto Geográfico Português / madeira.gov.pt for the Madeira source. Identify decoding and reprojection. |
| DROTe Madeira orthophotos | [Official SNIG record: public access and use without conditions](https://snig.dgterritorio.gov.pt/rndg/srv/api/records/08c3bd64-ccd2-4bde-a8b2-b915bff64dd9) | `Fonte: DROTe`; identify cropping and reprojection. No named CC license is assumed. |
| SRAAC / Government of the Azores orthophotos | [Official dataset record, CC BY 4.0](https://dados.gov.pt/pt/datasets/ortofotomapas-com-resolucao-10-cm-da-ilha-de-sao-miguel-2024-regiao-autonoma-dos-acores-raa/) | Name the regional government, source edition and modifications; retain the CC BY 4.0 reference. |
| UK selectable elevation products | [OGL 3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/) as recorded per dataset | Named agency and required copyright notice; this does not license unrelated UK imagery or every Scottish campaign. |
| swisstopo | [swisstopo OGD terms](https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices) | `© swisstopo`; additional Planet credit for relevant SWISSIMAGE lake areas. |
| GEDTM30 | [Project license and citation](https://github.com/openlandmap/GEDTM30), catalogued as CC BY 4.0 | OpenGeoHub Foundation and product citation; retain accompanying water-mask provenance. |
| JRC Global Surface Water, used with GEDTM30 | [JRC data terms](https://global-surface-water.appspot.com/download) | EC JRC/Google and the dataset/publication citation specified by JRC. |
| WorldCover composite | [WorldCover terms](https://esa-worldcover.org/en/data-access), catalogued as CC BY 4.0 | ESA WorldCover and the applicable Copernicus Sentinel modification notice. |
| Sentinel-2 L2A | [Sentinel legal notice](https://sentinels.copernicus.eu/documents/247904/690755/Sentinel_Data_Legal_Notice) | `Contains modified Copernicus Sentinel data [Year]` for derived imagery. |
| Copernicus DEM | [Copernicus DEM terms](https://dataspace.copernicus.eu/explore-data/data-collections/copernicus-contributing-missions/collections-description/COP-DEM) | Applicable Copernicus DEM acknowledgement, including the 2021 release used here. |
| GEBCO 2026 | [GEBCO terms](https://www.gebco.net/data-products-gridded-bathymetry-data/gebco2026-grid) | GEBCO Bathymetric Compilation Group 2026 and dataset DOI. |
