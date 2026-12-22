"""Kumo Tea & Craft Storefront catalog and thread-safe cart store (stdlib only)."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any

from lyn.errors import RpcError


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


CATALOG: list[dict[str, Any]] = [
    {
        "sku": "green-tea",
        "name": "Uji Ceremonial Sencha",
        "category": "Tea",
        "price_cents": 2400,
        "origin": "Uji, Kyoto",
        "weight": "80 g tin",
        "steep": "75 C / 60 sec",
        "featured": True,
        "badge": "First Flush",
        "tagline": "Sweet umami liquor with crisp spring leaf notes.",
        "description": (
            "Shade-tended for fourteen days before the May harvest in Uji, then lightly steamed "
            "to lock in its emerald infusion and clean, broth-like sweetness."
        ),
        "icon": "leaf",
    },
    {
        "sku": "matcha-tin",
        "name": "First-Harvest Matcha",
        "category": "Tea",
        "price_cents": 3600,
        "origin": "Wazuka, Kyoto",
        "weight": "40 g sealed caddy",
        "steep": "80 C / whisk 2 g",
        "featured": True,
        "badge": "Ceremonial",
        "tagline": "Stone-milled jade powder with a creamy, lingering finish.",
        "description": (
            "Granite-milled tencha leaves yielding vibrant micro-foam, gentle cacao undertones, "
            "and zero bitterness when whisked in a warm chawan."
        ),
        "icon": "bowl",
    },
    {
        "sku": "black-tea",
        "name": "Assam Golden Tip",
        "category": "Tea",
        "price_cents": 1850,
        "origin": "Upper Assam, India",
        "weight": "100 g pouch",
        "steep": "95 C / 3 min",
        "featured": True,
        "badge": "Single Estate",
        "tagline": "Rich malty amber cup with warm honeyed spice.",
        "description": (
            "Second-flush whole-leaf orthodox Assam rich in golden buds. Brews a bright copper "
            "liquor with brisk structure that stands up cleanly on its own or with milk."
        ),
        "icon": "cup",
    },
    {
        "sku": "oolong-mist",
        "name": "Alishan High-Mountain Oolong",
        "category": "Tea",
        "price_cents": 2800,
        "origin": "Chiayi, Taiwan",
        "weight": "75 g tin",
        "steep": "90 C / 75 sec",
        "featured": False,
        "badge": "High Elevation",
        "tagline": "Orchid aromatics, buttery texture, and sweet stone-fruit finish.",
        "description": (
            "Hand-picked above 1,300 meters in cool alpine mist and rolled into tight emerald "
            "pearls that unfurl across five aromatic infusions."
        ),
        "icon": "leaf",
    },
    {
        "sku": "teapot",
        "name": "Nambu Tekki Cast-Iron Teapot",
        "category": "Ceramics",
        "price_cents": 8400,
        "origin": "Morioka, Iwate",
        "weight": "800 ml / iron & enamel",
        "steep": "Includes fine mesh basket",
        "featured": True,
        "badge": "Heirloom Craft",
        "tagline": "Sand-cast iron pot with hobnail texture and steady heat retention.",
        "description": (
            "Forged in Morioka by fourth-generation ironworkers. The enamel-lined interior "
            "preserves delicate tea aromatics while heavy cast walls keep infusions warm."
        ),
        "icon": "teapot",
    },
    {
        "sku": "mug",
        "name": "Bizen Stoneware Tea Mug",
        "category": "Ceramics",
        "price_cents": 3200,
        "origin": "Imbe, Okayama",
        "weight": "350 ml / wood-fired",
        "steep": "Dishwasher safe",
        "featured": True,
        "badge": "Small Batch",
        "tagline": "Hand-thrown speckled clay vessel with natural kiln-ash patina.",
        "description": (
            "Fired for nine days in a climbing wood kiln without artificial glaze, giving each "
            "350 ml mug its own warm iron-speckled surface and tactile comfort."
        ),
        "icon": "mug",
    },
    {
        "sku": "kyusu-pot",
        "name": "Tokoname Clay Kyusu",
        "category": "Ceramics",
        "price_cents": 6800,
        "origin": "Tokoname, Aichi",
        "weight": "320 ml / red clay",
        "steep": "Built-in ceramic mesh",
        "featured": False,
        "badge": "Master Wheel",
        "tagline": "Side-handle red-clay teapot that naturally softens green tea.",
        "description": (
            "Mineral-rich iron clay reacts subtly with sencha catechins to round astringency, "
            "paired with an integrated hand-pierced clay strainer and precision pour spout."
        ),
        "icon": "teapot",
    },
    {
        "sku": "chawan-bowl",
        "name": "Celadon Matcha Chawan",
        "category": "Ceramics",
        "price_cents": 4600,
        "origin": "Mino, Gifu",
        "weight": "420 ml / ash glaze",
        "steep": "Wide whisking well",
        "featured": True,
        "badge": "Studio Edition",
        "tagline": "Generously proportioned whisking bowl in pale celadon crackle glaze.",
        "description": (
            "Thrown with a stable carved foot ring and smooth interior sweep specifically shaped "
            "for bamboo chasen whisking."
        ),
        "icon": "bowl",
    },
]

CATALOG_BY_SKU: dict[str, dict[str, Any]] = {item["sku"]: item for item in CATALOG}


class SiteStore:
    _lock = threading.RLock()
    _cart: dict[str, int] = {}
    _theme: str = "light"
    _order_seq: int = 100
    _last_order: dict[str, Any] | None = None

    @classmethod
    def catalog(cls) -> list[dict[str, Any]]:
        return [dict(item) for item in CATALOG]

    @classmethod
    def featured(cls, category: str | None = None) -> list[dict[str, Any]]:
        out = [dict(item) for item in CATALOG if item["featured"]]
        if category:
            out = [item for item in out if item["category"] == category]
        return out

    @classmethod
    def get_product(cls, sku: str) -> dict[str, Any] | None:
        item = CATALOG_BY_SKU.get(str(sku).strip().lower())
        return dict(item) if item is not None else None

    @classmethod
    def related_products(cls, sku: str, limit: int = 3) -> list[dict[str, Any]]:
        current = CATALOG_BY_SKU.get(str(sku).strip().lower())
        cat = current["category"] if current else ""
        same_cat = [dict(p) for p in CATALOG if p["sku"] != sku and p["category"] == cat]
        others = [dict(p) for p in CATALOG if p["sku"] != sku and p["category"] != cat]
        return (same_cat + others)[:limit]

    @classmethod
    def get_theme(cls) -> str:
        with cls._lock:
            return cls._theme

    @classmethod
    def set_theme(cls, theme: str) -> str:
        next_theme = "dark" if str(theme).strip().lower() == "dark" else "light"
        with cls._lock:
            cls._theme = next_theme
            return cls._theme

    @classmethod
    def cart_snapshot(cls) -> dict[str, Any]:
        with cls._lock:
            lines: list[dict[str, Any]] = []
            total_items = 0
            subtotal_cents = 0
            for sku, qty in cls._cart.items():
                if qty <= 0 or sku not in CATALOG_BY_SKU:
                    continue
                prod = CATALOG_BY_SKU[sku]
                line_cents = prod["price_cents"] * qty
                total_items += qty
                subtotal_cents += line_cents
                lines.append(
                    {
                        "sku": sku,
                        "name": prod["name"],
                        "category": prod["category"],
                        "price_cents": prod["price_cents"],
                        "qty": qty,
                        "line_cents": line_cents,
                    }
                )
            return {
                "items": lines,
                "quantities": {line["sku"]: line["qty"] for line in lines},
                "total_items": total_items,
                "subtotal_cents": subtotal_cents,
                "last_order": dict(cls._last_order) if cls._last_order else None,
            }

    @classmethod
    def add_to_cart(cls, sku: str, qty: int = 1) -> dict[str, Any]:
        clean_sku = str(sku).strip().lower()
        if clean_sku not in CATALOG_BY_SKU:
            raise RpcError(f"Unknown product SKU '{clean_sku}'", 404)
        add_qty = max(1, min(20, int(qty)))
        with cls._lock:
            cls._cart[clean_sku] = min(99, cls._cart.get(clean_sku, 0) + add_qty)
            cls._last_order = None
            return cls.cart_snapshot()

    @classmethod
    def update_cart_qty(cls, sku: str, delta: int) -> dict[str, Any]:
        clean_sku = str(sku).strip().lower()
        with cls._lock:
            if clean_sku in cls._cart:
                next_qty = cls._cart[clean_sku] + int(delta)
                if next_qty <= 0:
                    cls._cart.pop(clean_sku, None)
                else:
                    cls._cart[clean_sku] = min(99, next_qty)
            return cls.cart_snapshot()

    @classmethod
    def remove_from_cart(cls, sku: str) -> dict[str, Any]:
        clean_sku = str(sku).strip().lower()
        with cls._lock:
            cls._cart.pop(clean_sku, None)
            return cls.cart_snapshot()

    @classmethod
    def checkout(cls) -> dict[str, Any]:
        with cls._lock:
            snap = cls.cart_snapshot()
            if snap["total_items"] <= 0:
                raise RpcError("Your cart is empty", 400)
            cls._order_seq += 1
            order = {
                "order_id": f"KMO-{cls._order_seq:04d}",
                "total_items": snap["total_items"],
                "subtotal_cents": snap["subtotal_cents"],
                "placed_at": _utc_now(),
            }
            cls._cart.clear()
            cls._last_order = order
            return cls.cart_snapshot()

    @classmethod
    def reset(cls) -> None:
        with cls._lock:
            cls._cart.clear()
            cls._theme = "light"
            cls._last_order = None
