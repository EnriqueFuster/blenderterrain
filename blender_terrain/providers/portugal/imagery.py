"""Portuguese national and regional RGB imagery through the shared WMS adapter."""

from __future__ import annotations

from ...catalog import load_bundled_catalog
from ...io.wms_download import WMSOpener
from ..wms_imagery import PublicWmsImageryAcquirer

PRODUCT_ID = "PT_DGT_ORTOS_2025_WMS"
PROVIDER_ID = "dgt_portugal"
MADEIRA_PRODUCT_ID = "PT_MADEIRA_ORTOS_2023_WMS"


class DgtImageryAcquirer(PublicWmsImageryAcquirer):
    def __init__(self, *, opener: WMSOpener | None = None) -> None:
        super().__init__((PRODUCT_ID,), opener=opener)


class MadeiraImageryAcquirer(PublicWmsImageryAcquirer):
    def __init__(self, *, opener: WMSOpener | None = None) -> None:
        super().__init__((MADEIRA_PRODUCT_ID,), opener=opener)


class AzoresImageryAcquirer(PublicWmsImageryAcquirer):
    def __init__(self, *, opener: WMSOpener | None = None) -> None:
        products = tuple(
            product.id
            for product in load_bundled_catalog().products
            if product.provider_id == "azores_sraac"
        )
        super().__init__(products, opener=opener)

