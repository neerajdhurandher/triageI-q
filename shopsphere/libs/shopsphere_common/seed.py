"""Deterministic synthetic data shared by catalog, inventory and users. Nothing here is real."""

from __future__ import annotations

import random

CATEGORIES = [
    ("cat_home", "Home & Living"),
    ("cat_kitchen", "Kitchen"),
    ("cat_outdoor", "Outdoor"),
    ("cat_office", "Office"),
    ("cat_wellness", "Wellness"),
    ("cat_pets", "Pets"),
    ("cat_toys", "Toys & Games"),
    ("cat_travel", "Travel"),
]

_ADJECTIVES = ["Aurora", "Basalt", "Cobalt", "Dune", "Ember", "Fjord", "Grove", "Harbor", "Indigo", "Juniper", "Kelp", "Lumen", "Meadow", "Nimbus", "Onyx", "Pebble"]
_MATERIALS = ["Oak", "Linen", "Steel", "Ceramic", "Wool", "Bamboo", "Glass", "Copper", "Cork", "Canvas"]
_NOUNS = {
    "cat_home": ["Lamp", "Cushion", "Throw", "Shelf", "Vase", "Rug"],
    "cat_kitchen": ["Skillet", "Kettle", "Cutting Board", "Mixing Bowl", "Teapot", "Grater"],
    "cat_outdoor": ["Lantern", "Daypack", "Hammock", "Cooler", "Trowel", "Tarp"],
    "cat_office": ["Desk Mat", "Notebook", "Pen Tray", "Monitor Stand", "Planner", "Organizer"],
    "cat_wellness": ["Yoga Mat", "Diffuser", "Foam Roller", "Water Bottle", "Eye Mask", "Towel"],
    "cat_pets": ["Pet Bed", "Leash", "Feeding Bowl", "Chew Toy", "Brush", "Carrier"],
    "cat_toys": ["Puzzle", "Building Set", "Card Game", "Kite", "Marble Run", "Board Game"],
    "cat_travel": ["Duffel", "Packing Cubes", "Passport Sleeve", "Neck Pillow", "Luggage Tag", "Toiletry Bag"],
}
_FIRST = ["Marlo", "Teska", "Orin", "Velda", "Quill", "Brava", "Ixen", "Lorra", "Dovik", "Nimue", "Sorel", "Zanta"]
_LAST = ["Vensky", "Harrowe", "Mirelle", "Tavish", "Oloran", "Pellam", "Draycott", "Ferrow", "Kestrin", "Landry", "Wexholm", "Yarrow"]


def products(seed: int = 42, count: int = 200) -> list[dict]:
    rng = random.Random(seed)
    items = []
    for i in range(1, count + 1):
        category = CATEGORIES[(i - 1) % len(CATEGORIES)][0]
        noun = rng.choice(_NOUNS[category])
        name = f"{rng.choice(_ADJECTIVES)} {rng.choice(_MATERIALS)} {noun}"
        items.append(
            {
                "id": f"prd_{i:04d}",
                "sku": f"SKU-{i:05d}",
                "name": name,
                "category_id": category,
                "description": f"{name}. A synthetic ShopSphere demo product.",
                "price_cents": rng.randrange(5, 190) * 100 - 1,
                "on_hand": rng.choice([0, 3, 8, 25, 60, 120, 200]) if rng.random() < 0.1 else rng.randrange(40, 300),
            }
        )
    return items


def users(seed: int = 42, count: int = 500) -> list[dict]:
    rng = random.Random(seed + 1)
    result = []
    for i in range(1, count + 1):
        first, last = rng.choice(_FIRST), rng.choice(_LAST)
        result.append(
            {
                "id": f"usr_{i:04d}",
                "username": f"shopper{i:04d}",
                "display_name": f"{first} {last}",
                "email": f"shopper{i:04d}@example.invalid",
                "tier": rng.choice(["standard", "standard", "standard", "plus"]),
            }
        )
    return result
