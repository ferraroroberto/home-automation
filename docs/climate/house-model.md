# House model: rooms, walls and openings from the floor plan and a phone scan

`src/energy/house_model/` turns the house's floor plan and one phone scan into a room geometry file. For each room the file gives the floor polygon, the ceiling height, every wall with its direction and what lies behind it, the windows and doors, and the AC units and radiators. The [thermal model](house-thermal-model.md) reads that file. A second file, one HTML page with a 3D view, is there to check the result by eye.

The floor plan sets every horizontal dimension. The scan supplies what a plan lacks: ceiling heights, window heights, and where the AC units and radiators are. It also gives a second reading of each room's area.

## Private data

The plan, the scan and both outputs describe a real home, so none of them is committed. They live under `_local/house_model/`, which git ignores, or outside the repo. The command refuses to write anywhere else inside the repo.

## Scan the house (iPhone, about 5 minutes)

With LiDAR (Pro and Pro Max models from the 12 Pro on):

1. Install a room-scanning app built on Apple's RoomPlan, such as Polycam, and choose its room or space mode, not photo mode.
2. Turn on every light, open the interior doors, and raise the blinds and curtains. A window behind a closed blind is missed.
3. Walk slowly along the walls with the phone at chest height, about 30 to 40 seconds a room. Point at each window, door and radiator until the app outlines it.
4. Tilt up to the ceiling in every room, and hold for two seconds on each AC unit and skylight. They sit high and are the easiest things to miss.
5. Walk through the doorways without stopping the scan, so the rooms and floors join up.
6. Export the files in the table below and copy them to the PC.

Without LiDAR, there is no point cloud, so the model gets no heights. Record a slow 4K video of each floor, pausing on each window, door, AC unit and radiator, and photograph a tape measure across one window and one door per floor. Those give sizes to type into the plan file.

Also write down what no scan shows: the glazing (single, double, triple) and frame material, the wall and roof build-up, and which rooms sit over or under unheated space.

| Export | Used for |
| --- | --- |
| Point cloud, `.ply`, binary little-endian, z up, metres | Read by the command: floor and ceiling heights |
| Room table, `.csv` with `Floor, Room, Description, Value` (Polycam's floor plan export) | Read by the command: the scan's own room areas |
| Floor plan, `.pdf` or `.png` | Read by a person: room layout and window sizes |
| Textured mesh, `.glb` or `.obj` | Read by a person: where AC units, radiators and windows are on a wall |
| `.usdz`, `.dxf`, `.svg` | Not read |

## Build the model

```powershell
& .\.venv\Scripts\python.exe -m src.energy.house_model --cloud <scan.ply> --areas <rooms.csv>
```

It reads `_local/house_model/plan.json` (`--plan` names another file), only reads the scan, and writes `house_geometry.json` and `house_view.html` beside the plan (`--out` names another folder). The exit code is 0 when no check failed, 1 when one did and 2 when an input could not be used. Without `--cloud` the model is built with every height `unknown`.

## The plan file

Someone types `plan.json` in from the floor plan. Lengths are metres, `x` runs to the plan's right and `y` up the page, and any corner can be the origin as long as both floors share it.

| Field | Meaning |
| --- | --- |
| `schema_version` | `1` |
| `page_up_azimuth_deg` | Compass bearing of the plan's upward direction, clockwise from true north |
| `scan_floor_z_m` | Height of the reference floor in the scan's own coordinates, within 0.2 m |
| `levels` | Lowest first: `id`, `name`, `elevation_m` above the reference floor, and `wall_slice_m`, the band above the floor where walls show best |
| `rooms` | `id`, `name`, `level`, `polygon` (inside corners), `plan_dimensions_m`, and the optional fields below |
| `party_walls` | Boxes `[x0, y0, x1, y1]` covering what lies behind a wall shared with a neighbour |
| `openings` | `id`, `kind`, `room`, `to`, `start`, `end`, `bottom_m`, `height_m`, `source`; `shape: "round"` where it applies. Kinds: `window`, `glass_door`, `door`, `garage_door`, `open`, `skylight` (with `rect` instead of the wall fields) |
| `heat_sources` | The same wall fields with kind `ac_indoor` or `radiator`, plus `unit_name` or `elements`. `position` is `seen` unless it says otherwise |
| `expected_counts` | How many of each kind the owner counts, for the completeness check |
| `open_points` | Sentences the page lists as not settled |

A room's `plan_dimensions_m` are the width and depth pairs printed on the plan, a negative width for a cut-out. They are typed separately from the polygon, so a mistyped corner shows up as an area that does not match. Optional room fields: `kind` (`garage`, `terrace`), `floor_offset_m` for a sunken floor, `ceiling_search_m` (the lowest and highest a ceiling can be above the floor; without it the height is not measured), `also_on` (other levels a double-height room reaches) and `scan_rooms` (the scan's names for the same room).

## How heights are measured

1. For each floor, the points in `wall_slice_m` give a map of where walls are. The plan's outline is turned and moved until it covers those walls best. If under half of it lands on a wall, the build stops, because the heights would come from the wrong place.
2. In each room the densest level near the expected height is the floor.
3. The highest point in each 20 cm square, between the two `ceiling_search_m` limits, is the ceiling. Squares touching a wall are left out.
4. A room whose squares agree within 25 cm has a flat ceiling at their median. Otherwise the ceiling is sloped, and each wall gets its own heights every half metre or less.

## The geometry file

Each room in `house_geometry.json` carries:

- `floor_polygon`, `area_m2`, `plan_area_m2`, `scan_area_m2`, `ceiling` (`flat`, `sloped` or `unknown`, with mean, low and high) and `volume_m3`
- `walls`: length, `azimuth_deg` the wall faces, heights along it, area, and `faces`, which splits its length by what is behind it on each level (`outside`, `neighbour` or a room id)
- `above` and `below`: the share of the floor area under or over each other room, `roof`, `sky` or `ground`
- `openings` with width, height, area, direction and `glazing` (`unknown` until someone fills it in), and `heat_sources`
- `source` on every opening and heat source: where its size and position come from

A wall's `area_m2` includes its openings.

## Checks

| Check | Fails or is unknown when |
| --- | --- |
| Room areas within 5% of the plan | fails when a polygon and its printed dimensions differ by more |
| Ceiling height measured in every room | unknown when a room has no measured height |
| Every window, AC unit and radiator listed | fails when a count differs from `expected_counts`; unknown without them |
| Every heat source seen where it is drawn | unknown when a `position` is anything but `seen` |

The scan's own area is shown beside the plan's and never decides a check: fitted wardrobes make a scanned room smaller, and the app joins or splits open-plan rooms as it likes.
