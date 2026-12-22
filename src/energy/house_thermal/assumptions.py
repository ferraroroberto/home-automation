"""What the model assumes about the building, each value with the reason for it.

The defaults describe a Spanish house built under the 1979 thermal code, with
insulated cavity walls and double glazing. A private settings file overrides any of them.
"""

from __future__ import annotations

from typing import Any

# key: (value, unit, what it is and where the value comes from)
DEFAULTS: dict[str, tuple[float, str, str]] = {
    "u_window": (3.3, "W/m²K", "Windows and glazed doors: double glazing in aluminium frames without a thermal break"),
    "u_skylight": (3.5, "W/m²K", "Skylights: double glazing, tilted, so slightly worse than a window"),
    "u_wall": (0.8, "W/m²K", "Outside walls: two brick leaves with 3 to 4 cm of insulation in the cavity"),
    "u_roof": (0.8, "W/m²K", "Roof: tiles on a slab with about 4 cm of insulation"),
    "u_ground": (0.7, "W/m²K", "From the earth under the ground floor to the soil around the house"),
    "earth_mass": (2000.0, "kJ/m²K", "Heat stored in the metre of earth under the ground floor"),
    "u_earth": (3.5, "W/m²K", "Heat passing between the ground floor slab and that earth"),
    "u_party": (1.2, "W/m²K", "Wall shared with the neighbour: two brick leaves, no insulation"),
    "u_partition": (2.1, "W/m²K", "Walls between rooms: one plastered hollow-brick leaf"),
    "u_floor": (1.6, "W/m²K", "Floors between storeys: concrete joists and hollow blocks"),
    "u_garage_door": (5.5, "W/m²K", "Garage door: a single metal sheet"),
    "air_changes": (0.6, "per hour", "Outdoor air leaking in: sliding aluminium windows and shutter boxes"),
    "garage_air_changes": (1.5, "per hour", "Outdoor air leaking into the garage around its door"),
    "open_flow": (120.0, "W/K per m²", "Air moving through a doorless opening between rooms"),
    "door_flow": (25.0, "W/K per m²", "Air moving through an inside door, open part of the day"),
    "solar_share": (0.34, "of the sun on the glass", "Glass (0.75) times frame (0.75) times shutters, blinds and shade (0.6)"),
    "opaque_absorbed": (0.024, "K per W/m²", "Sun warming the outside of walls and roof: absorptance 0.6 over a film of 25 W/m²K"),
    "surface_mass": (40.0, "kJ/m²K", "Heat stored in the first 3 cm of plaster and brick, per m² of inside surface"),
    "deep_mass": (160.0, "kJ/m²K", "Heat stored in the brick and concrete behind it, which follows over days"),
    "into_depth": (10.0, "W/m²K", "Heat passing from the first layer into the depth: 5 cm of brick"),
    "furniture": (5.0, "times the air", "Heat stored in the air and furniture"),
    "film": (6.0, "W/m²K", "Heat passing between the room air and its walls"),
    "gains": (6.0, "W/m²", "People, lights and appliances"),
    "neighbour_c": (19.0, "°C", "Temperature next door in winter; the outdoor week's mean when that is warmer"),
    "cop_at_7c": (3.4, "heat per unit of electricity", "AC efficiency at 7 °C outdoors"),
    "cop_per_c": (0.08, "per °C", "Change in AC efficiency per degree outdoors, held between 2 and 5"),
}


def values(overrides: dict[str, Any]) -> dict[str, float]:
    """The assumed values with the private file's own in place of the defaults."""
    unknown = sorted(set(overrides) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"Unknown assumption: {', '.join(unknown)}")
    return {key: float(overrides.get(key, default[0])) for key, default in DEFAULTS.items()}


def described(assumed: dict[str, float]) -> list[dict[str, Any]]:
    """The assumptions as rows for the results page."""
    return [
        {"key": key, "value": assumed[key], "unit": unit, "basis": basis if assumed[key] == value else "Set in the settings file"}
        for key, (value, unit, basis) in DEFAULTS.items()
    ]
