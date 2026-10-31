from __future__ import annotations

from dataclasses import asdict, dataclass


# Puffco's internal families: pikachu/raichu/peach are Peak Pro colorways and
# toad is the Proxy. The firmware says which one it is in the high half of
# /p/sys/fw/api (the app's "API series").
FAMILY_TYPES = {"peak": {"pikachu", "raichu", "peach"}, "proxy": {"toad"}}
FAMILY_NAMES = {"peak": "Peak Pro", "proxy": "Proxy"}
API_SERIES_FAMILIES = {0: "peak", 1: "proxy"}


def family_for_type(product_type: str) -> str:
    return "proxy" if product_type in FAMILY_TYPES["proxy"] else "peak"


@dataclass(frozen=True, slots=True)
class ProductInfo:
    type: str
    product_code: int
    model_codes: tuple[int, ...]
    marketing_name: str

    @property
    def family(self) -> str:
        return family_for_type(self.type)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["model_codes"] = list(self.model_codes)
        data["family"] = self.family
        data["label"] = f"{FAMILY_NAMES[self.family]} {self.marketing_name}"
        return data


_PRODUCT_INFOS: tuple[ProductInfo, ...] = (
    ProductInfo("pikachu", 21, (0, 21, 0xFFFFFFFF), "OG"),
    ProductInfo("pikachu", 22, (1, 22), "Opal"),
    ProductInfo("pikachu", 25, (2,), "Indiglow"),
    ProductInfo("pikachu", 26, (4,), "Guardian"),
    ProductInfo("raichu", 51, (0, 0xFFFFFFFF), "OG"),
    ProductInfo("peach", 71, (13,), "Onyx"),
    ProductInfo("peach", 72, (12,), "Pearl"),
    ProductInfo("peach", 74, (13, 15), "Desert"),
    ProductInfo("peach", 75, (17,), "Flourish"),
    ProductInfo("peach", 78, (19,), "Storm"),
    ProductInfo("peach", 79, (13,), "Onyx"),
    ProductInfo("peach", 80, (12,), "Pearl"),
    ProductInfo("peach", 81, (23,), "Daybreak"),
    ProductInfo("peach", 83, (25,), "Plasma"),
    ProductInfo("peach", 84, (26,), "Glacier"),
    # Proxy model codes reuse the Peak's small numbers, so a Proxy is looked
    # up by family and by the product code its serial starts with.
    ProductInfo("toad", 10, (0,), "Onyx"),
    ProductInfo("toad", 11, (1,), "Haze"),
    ProductInfo("toad", 14, (2,), "Pine"),
    ProductInfo("toad", 12, (0,), "Onyx Core"),
    ProductInfo("toad", 13, (2,), "Pine Core"),
)

_BY_PRODUCT_CODE = {p.product_code: p for p in _PRODUCT_INFOS}
_BY_MODEL_CODE: dict[int, ProductInfo] = {}
for _p in _PRODUCT_INFOS:
    for _mc in _p.model_codes:
        _BY_MODEL_CODE.setdefault(_mc, _p)


def get_product_info(
    *,
    product_code: int | None = None,
    model_code: int | None = None,
    family: str | None = None,
) -> ProductInfo | None:
    if family is not None:
        mine = [p for p in _PRODUCT_INFOS if p.family == family]
        if product_code is not None:
            for p in mine:
                if p.product_code == product_code:
                    return p
        if model_code is not None:
            for p in mine:
                if model_code in p.model_codes:
                    return p
        return None
    if product_code is not None:
        info = _BY_PRODUCT_CODE.get(product_code)
        if info:
            return info
    if model_code is not None:
        return _BY_MODEL_CODE.get(model_code)
    return None


def product_code_from_serial(serial: str | None) -> int | None:
    """The app reads the product code off the serial's first two digits."""
    head = (serial or "")[:2]
    return int(head) if len(head) == 2 and head.isdigit() else None


def family_of(info: dict | None) -> str:
    """"proxy" or "peak" for a product dict; anything unknown is a Peak."""
    return "proxy" if isinstance(info, dict) and info.get("family") == "proxy" else "peak"


def is_unsupported(info: ProductInfo | dict | None) -> bool:
    """The Pivot speaks another protocol; QuickPuff leaves it alone."""
    if not isinstance(info, dict):
        return False
    blob = " ".join(
        str(info.get(k) or "")
        for k in ("type", "label", "marketing_name", "device_name", "name")
    ).lower()
    return "pivot" in blob
