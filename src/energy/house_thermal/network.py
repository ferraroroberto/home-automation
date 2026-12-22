"""Turn the room geometry into a heat network: a few nodes a room, joined by conductances.

Each room has an air node (air and furniture), a skin node (the first layer of its walls,
floor and ceiling, which warms in hours) and a mass node (the depth behind it, in days).
A ground floor room also has an earth node, which follows over weeks.
Three more nodes have a known temperature: outdoors, the ground and next door. Every
link keeps the path it stands for, so a loss can be traced to windows, walls, roof,
air leaks, ground or the neighbour, and a what-if can scale one path alone.
"""

from __future__ import annotations

from typing import Any, Optional

OUTDOOR, GROUND, NEIGHBOUR = "outdoor", "ground", "neighbour"
BOUNDARIES = (OUTDOOR, GROUND, NEIGHBOUR)
# Paths that lead outdoors, scaled together per room; the rest move heat inside the house, to the earth or next door.
LOSS_PATHS = ("window", "wall", "roof", "air")
_GLASS = {"window": "u_window", "glass_door": "u_window", "skylight": "u_skylight"}
_AIR_WH_PER_M3K = 0.335
_KJ_PER_WH = 3.6


def build_network(geometry: dict[str, Any], assumed: dict[str, float]) -> dict[str, Any]:
    """Nodes with capacities (Wh/K), links with conductances (W/K) and the sunlit surfaces."""
    rooms = {room["id"]: room for room in geometry["rooms"] if room["kind"] != "terrace"}
    unmeasured = [room_id for room_id, room in rooms.items() if room["volume_m3"] is None]
    if unmeasured:
        raise ValueError(f"No ceiling height for {', '.join(unmeasured)}; build the geometry with the scan.")
    links: list[dict[str, Any]] = []
    sunlit: list[dict[str, Any]] = []
    capacity: dict[str, float] = {}
    for room in rooms.values():
        room_links, room_sun = _outside_links(room, assumed)
        links += room_links
        sunlit += room_sun
        links += _inside_links(room, rooms, assumed)
        surface = 2 * room["area_m2"] + sum(wall["area_m2"] for wall in room["walls"])
        capacity[f"{room['id']}.air"] = room["volume_m3"] * _AIR_WH_PER_M3K * assumed["furniture"]
        capacity[f"{room['id']}.skin"] = surface * assumed["surface_mass"] / _KJ_PER_WH
        capacity[f"{room['id']}.mass"] = surface * assumed["deep_mass"] / _KJ_PER_WH
        if room["below"].get("ground"):
            capacity[f"{room['id']}.earth"] = room["area_m2"] * room["below"]["ground"] * assumed["earth_mass"] / _KJ_PER_WH
        links.append(_link(f"{room['id']}.air", f"{room['id']}.skin", surface * assumed["film"], "film", room["id"]))
        links.append(_link(f"{room['id']}.skin", f"{room['id']}.mass", surface * assumed["into_depth"], "depth", room["id"]))
    return {
        "rooms": [
            {"id": room["id"], "name": room["name"], "level": room["level"], "area_m2": room["area_m2"], "kind": room["kind"]}
            for room in rooms.values()
        ],
        "nodes": list(capacity),
        "capacity": capacity,
        "links": [link for link in links if link["ua"] > 0],
        "sunlit": sunlit,
        "gains_w": {room["id"]: 0.0 if room["kind"] == "garage" else room["area_m2"] * assumed["gains"] for room in rooms.values()},
    }


def _link(a: str, b: str, ua: float, path: str, room: Optional[str]) -> dict[str, Any]:
    return {"a": a, "b": b, "ua": ua, "path": path, "room": room}


def _outside_links(room: dict[str, Any], assumed: dict[str, float]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The room's links to outdoors, the ground and next door, and what the sun falls on."""
    air, mass = f"{room['id']}.air", f"{room['id']}.mass"
    links, sunlit = [], []

    def opaque(area: float, u_key: str, path: str, azimuth: Optional[float]) -> None:
        links.append(_link(mass, OUTDOOR, area * assumed[u_key], path, room["id"]))
        sunlit.append({"node": mass, "room": room["id"], "path": path, "azimuth_deg": azimuth,
                       "gain_m2": area * assumed[u_key] * assumed["opaque_absorbed"]})

    for opening in room["openings"]:
        if opening["kind"] in _GLASS:
            links.append(_link(air, OUTDOOR, opening["area_m2"] * assumed[_GLASS[opening["kind"]]], "window", room["id"]))
            sunlit.append({"node": f"{room['id']}.skin", "room": room["id"], "path": "window", "azimuth_deg": opening.get("azimuth_deg"),
                           "gain_m2": opening["area_m2"] * assumed["solar_share"]})
        elif opening["kind"] == "garage_door":
            links.append(_link(air, OUTDOOR, opening["area_m2"] * assumed["u_garage_door"], "window", room["id"]))
    for index, wall in enumerate(room["walls"]):
        holes = sum(o["area_m2"] for o in room["openings"] if o.get("wall") == index and o["to"] in ("outside", "terrace"))
        opaque(max(0.0, _facing(wall, ("outside", "terrace")) - holes), "u_wall", "wall", wall["azimuth_deg"])
        links.append(_link(mass, NEIGHBOUR, _facing(wall, ("neighbour",)) * assumed["u_party"], "party", room["id"]))
    skylights = sum(o["area_m2"] for o in room["openings"] if o["kind"] == "skylight")
    # A terrace on top is a roof to the room below it.
    open_above = room["above"].get("roof", 0.0) + room["above"].get("terrace", 0.0)
    opaque(max(0.0, room["area_m2"] * open_above - skylights), "u_roof", "roof", None)
    on_ground = room["area_m2"] * room["below"].get("ground", 0.0)
    if on_ground:
        links.append(_link(mass, f"{room['id']}.earth", on_ground * assumed["u_earth"], "earth", room["id"]))
        links.append(_link(f"{room['id']}.earth", GROUND, on_ground * assumed["u_ground"], "ground", room["id"]))
    changes = assumed["garage_air_changes" if room["kind"] == "garage" else "air_changes"]
    links.append(_link(air, OUTDOOR, room["volume_m3"] * _AIR_WH_PER_M3K * changes, "air", room["id"]))
    return links, sunlit


def _facing(wall: dict[str, Any], targets: tuple[str, ...]) -> float:
    total = sum(face["length_m"] for face in wall["faces"])
    return wall["area_m2"] * sum(f["length_m"] for f in wall["faces"] if f["to"] in targets) / total if total else 0.0


def _inside_links(room: dict[str, Any], rooms: dict[str, Any], assumed: dict[str, float]) -> list[dict[str, Any]]:
    """Links to other rooms. Both rooms list a shared wall or floor, so each brings half of it."""
    links = []
    mass = f"{room['id']}.mass"
    for wall in room["walls"]:
        for other in sorted({face["to"] for face in wall["faces"]} & set(rooms)):
            links.append(_link(mass, f"{other}.mass", _facing(wall, (other,)) * assumed["u_partition"] / 2, "partition", None))
    for side in ("above", "below"):
        for other, share in room[side].items():
            if other in rooms:
                links.append(_link(mass, f"{other}.mass", room["area_m2"] * share * assumed["u_floor"] / 2, "floor", None))
    for opening in room["openings"]:
        if opening["kind"] in ("door", "open") and opening["to"] in rooms:
            flow = assumed["open_flow" if opening["kind"] == "open" else "door_flow"]
            links.append(_link(f"{room['id']}.air", f"{opening['to']}.air", opening["area_m2"] * flow, opening["kind"], None))
    return links
