# Static OSM builder

Use Python 3.14 or newer; the pinned PMTiles writer uses its deterministic gzip
defaults. Install the two pinned build-only dependencies in a virtual environment:

```sh
python3.14 -m venv work/osm-venv
work/osm-venv/bin/pip install --require-hashes -r tools/osm_data/requirements.txt
work/osm-venv/bin/python -m unittest tools.osm_data.test_builder
```

Download Geofabrik's complete country `.osm.pbf` and its adjacent `.md5`
file. Preserve both outside the repository and deployable release directory.
The builder reads the expected MD5 and computes MD5/SHA-256 before processing
any OSM objects. It requires the PBF replication timestamp to be no more than
14 days old, checks the selected country's minimum counts and sample coverage, then writes a fresh
directory atomically:

```sh
work/osm-venv/bin/python tools/osm_data/builder.py \
  work/finland-latest.osm.pbf work/finland-release \
  --md5 work/finland-latest.osm.pbf.md5
```

An existing output directory is refused. Temporary SQLite staging and a sparse
disk-backed node-location index are created beside the output and removed after
success or failure. Keep several times the source size free for staging. No
network requests or publication happen in the builder.

The output has seven PMTiles products, `manifest.json`, `measurements.json`,
`identities.jsonl.gz` and `LICENSE.txt`. The manifest identifies the exact source and checksums every
deployable file except itself. `source.url` names Geofabrik's country export, or, when the
build was clipped here from the mirrored Europe export because Geofabrik refused the runners,
that export, with `source.clipped` naming the clipping tool (`--source-url` and
`--clipped-with`). `source.coverage` names the polygon either way (`--coverage`).
`source_kind()` accepts only these two shapes, and one release cannot mix them across countries.
The geometry's Europe export may be Geofabrik's or the mirror's byte-identical copy, whatever the countries' source. Its local
dataset URL is relative to this
immutable release directory. The publication tool gives `current.json` URLs
relative to `polku-osm/`, under `releases/<release>/`. With `OSM_SHARED_FILES`
the uploaded manifest gives each file a `url` beside its `path`,
`../../files/<sha256><suffix>`, relative to the release's folder, and its
datasets the same URLs; `current.json` names them as `files/<sha256><suffix>`.
Release IDs contain the source timestamp, source digest and a digest of every
dataset record plus coverage. Lighting-only changes can therefore be published
for an unchanged source snapshot. Timing measurements do not affect identity.

`ways.pmtiles` is PMTiles v3, unknown tile type, gzip tile compression, z14.
Each uncompressed tile is `{ "schema": 1, "elements": [...] }`. Complete
intersecting ways have Overpass-shaped `type`, `id`, `tags`, ordered `nodes`
and `geometry: [{lon, lat}, ...]`. Coordinates retain OSM's seven decimal
places. Every tag is retained. Geometry is neither clipped nor simplified;
segments crossing a tile are included even when neither endpoint lies in it.

`lit.pmtiles` uses the same complete way format at z13, without relations. It
includes every highway with an original `lit` tag, including those the ways
leave out. The app keeps the existing lit/unlit classifications; other
values remain unknown. Fixtures without any lighting omit the optional dataset;
a full country release requires it. Measurements include lighting counts, tile
sizes and sample tiles. No hosting change is needed to serve the second archive.

Route and restriction relations carry their original tags and ID. Their
`members` include only eligible ways in this tile; each member has `type`,
`ref`, its unchanged `role`, and `index`, its zero-based original position.
`member_count` is the original total including omitted members. Off-tile ways,
node members (including restriction via-nodes) and nested relations are absent.
Use the retained source PBF for complete relation lists. Relation subsets are
descriptive memberships and must not be used as complete routing restrictions.
Only relations tagged `type=route` supply route names to the existing selector.

Elements are ordered by way ID, followed by relation ID. Tile data and PMTiles
metadata are reproducible for an identical source on the supported runtime;
build time/resource measurements and the manifest's build time vary.

Empty tiles are omitted. Bounds are the extent of complete eligible source
ways, not a country polygon or a promise of coverage beyond the extract.
Full-country manifests also embed the attributed extract clipping
polygon (the CLI's checksum-recorded `--coverage country.poly`), used to decide when the global
Overpass fallback is required. The archive metadata and licence repeat this limit.

Measurements include source node/way/relation counts, eligible way counts and
node references, membership and way duplication, raw/gzip tile percentiles and
maximum tile, five named sample tiles, archive size, build duration and peak
resident memory. `source_nodes` counts all input nodes;
`eligible_node_references` counts ordered references including shared nodes.
The individual gzip JSON comparison uses the exact same tile payloads, so its
reported total is the bytes and number of files needed without PMTiles.

## Additional named products

The same stage emits trail/barrier nodes and ways at z13, winter ways at z12 (including ski tracks, ice roads, winter roads and thin ice without highways, and thin-ice multipolygons as assembled `area` rings), water hazards at z11, river barriers, locks and canoe portages at z11, overnight places at z12, and points at z12: places by kind (`POINT_KINDS`: help, water and toilets, groceries and fuel, sleep and shelter, rest stops, bike, on the water, public transport and landmarks), each `{type, id, kind, lon, lat, tags}` at one point, a way's or a relation's centre, with only the tags in `POINT_TAGS`; none with `access=private` or `no`, nor drinking water marked `drinking_water=no`. The manifest's points record lists the kinds the release keeps (`kinds`), and `measurements.json` counts each kind and the relations left out where the extract cut them. Eateries, a product of their own at z12, are places to eat and drink (`EATERY_KINDS`: `cafe`, `restaurant` with fast food, `bar` with pubs) in the same records, with only the tags in `EATERY_TAGS` and `kinds` in their manifest record; an object that is one of the points' kinds too stays in points. It also emits districts at z12 (`districts.py`): a label point for each `admin_level` 9 or 10 boundary that osmium assembles and that has no place point of its name inside it of a kind the base map draws, at the point furthest from its edges, as `{type: 'district', id, lon, lat, level, name, name:sv}`; `measurements.json` counts those `named_by_the_map`, `numbered` and `unassembled`. Predicates mirror the existing browser queries, before their slim display adapters. Features other than points retain original type/ID, all tags, way nodes/geometry and place centres. Place relation members/roles are retained, and unavailable member geometry rejects the build. Gzip tiles above 8 MiB or decoded JSON above 32 MiB reject the candidate. `measurements.json.products` reports counts and compressed/raw tile distributions.

These optional datasets are additive to schema 1; old clients continue reading ways/lighting, and new clients fall back when a product has not been published.

The trails product keeps every `highway=cycleway` (`TRAIL_HIGHWAYS` in the builder), and its dataset record says so with `"cycleways": true`, set from that same set. A client may draw cycle paths from the trails product in place of other sources only when its record has the flag; a record without it makes no such claim. The flag is additive: older clients ignore it.

The z14 inspection product adds all highways and the existing amenity/tourism/leisure/natural/barrier/ford/man_made/historic object classes. It preserves type/ID and complete way nodes/geometry; relation members stay descriptive original references. Missing generic relation members are recorded with `incomplete:true`, and dataset `nearby_complete:false` prevents falsely complete proximity queries. Missing overnight relation members still fail the build.

## NLS surface estimates

Finland only, and only when the build is given `--nls-surface` (Polku #1799). `nls_surface.py` (docs/OPERATIONS.md)
matches MTK's road lines in the NLS background map's z14 tiles to OSM's `track` and `secondary` to `service` ways that
have none of `surface`, `smoothness`, `tracktype` or `mtb:scale`, and writes the sidecar `nls-surface.tsv.gz`:

```
# polku nls-surface 1
# © Maanmittauslaitos, Maastotietokanta 11/2026, National Land Survey of Finland, CC BY 4.0; polku-mml <release>
way	nodes	surface
123456	<first 16 hex digits of the SHA-256 of the way's nodes, id:lon:lat to 7 decimals, comma-separated>	unpaved
```

The builder keeps a row only while its way is still silent and its node hash still matches, so an edited or moved way goes
back to unknown. Each such way becomes `{"type":"nls","id":<way id>,"surface":"paved"|"unpaved"}` in the `nls`
product at z12, in the tiles the way touches. The OSM way stays as OSM has it: a border way's copies in two countries
must be identical. The dataset record and the archive's metadata carry the sidecar's credit and CC BY 4.0, and
`LICENSE.txt` names them. `measurements.json` gives the sidecar's rows and the stale ones (nodes changed). A missing
or unreadable sidecar leaves the product out with a warning, and the build goes on. The value is an estimate:
clients show it as one, never as an OSM surface.

## Four-country candidate

`--country finland|sweden|norway|estonia --coverage country.poly --snapshot YYMMDD`
builds a complete country. The workflow selects one completed dated export shared
by all four countries, then requires exactly equal PBF replication timestamps.
Latest sources remain supported for individual local builds. Preserve the PBF,
MD5 and polygon together. No bounding rectangle proves complete coverage.

Run `python -m tools.osm_data.bundle OUTPUT FI_RELEASE SE_RELEASE NO_RELEASE EE_RELEASE`
on the same filesystem. It verifies every file hash and every overlapping original
object digest, retaining type/ID namespaces, ordered way geometry/nodes and original
relation references/roles. Conflicting objects, mixed epochs or missing products
reject the bundle. Archives are hard-linked, not recompressed or concatenated.
The sorted identity evidence is build-only; retained source/country artifacts
provide the original objects.

Finland keeps the original dataset keys; other records add `kind`, `country`,
`source`, `bounds` and actual `coverage`. Root Finland coverage remains conservative
for old clients. New readers select the first archive whose polygon wholly covers
the requested tile. A border tile can use the proven union of equal-epoch extract polygons; required
parts are read in parallel and original copies must agree. Real gaps use bounded
Overpass. Cross-border ways remain whole within any selected archive. A missing
archive or wrong archive zoom/type/compression is a failure, never valid empty data.

Candidate payloads use gzip level 6: five real Finland samples took roughly half
the encoding time for 1–2.5% more bytes than level 9 (measured 2026-11-02; the evidence
is in Polku's repository). Measurements include archive bytes, stage/build duration, peak
RSS and allocated staging blocks. CI separately records runner free disk in every country.
Polku's `measure_browser.py --country all` exercises the combined candidate with Overpass
forbidden before promotion. Phone measurements are Chrome emulation, not real-device evidence.

## Trail tiles

The bundle makes `trailtiles-<z>.pmtiles`, z10 to z14, from the four countries' `trails` archives (`trailtiles.py`,
Polku #1828): each way once, as Mapbox Vector Tiles with tippecanoe 2.79.0, one layer `trails`, one archive a zoom
(MVT, gzip), so `OSM_CELLS` cuts each into cells. Tracks are in from z10. Other highways are thinned by length below
z12: 300 m or more from z10, 100 m or more from z11, the rest and steps from z12. Fences, walls, hedges and tree rows
are at z14 only. z14 keeps every node; lower zooms are simplified. No way is dropped from z12 up: a tile above 2 MiB
fails the build. A zoom with no ways has no archive. Each way carries Polku's drawn properties (`class`, `subclass`,
`osm`, `mtb`, `w`, `vis`, `wf`, `cf`, flags only where true, and the tags `mtb_scale`, `surface`, `bicycle`, `foot`,
`access`, `width`; fences `osm` and `fence`), the feature ID is the way's. Its other tags stay in `trails`.

The datasets are `trailtiles-<z>`: `kind` `trailtiles`, `format` `pmtiles-mvt` (cells after the cut), `zoom`, `layer`,
Finland's `source`, the four countries' `bounds`, `coverage`, a MultiPolygon of the four coverage polygons, and `cycleways`, true when every country's `trails` has every
cycleway.
`measurements.json` has the build's ways, times and tile sizes under `trailtiles`. `health.py` needs each zoom read by
Polku's browser check.

## Marked routes

`routes.py` (Polku #2540). Each country's build keeps its route relations (hiking, foot, running, fitness_trail, bicycle,
mtb, canoe) with their ways' lines as `routes.jsonl.gz`, and the bundle joins them, so a route across a border is whole.

- `routes.pmtiles`, z10: gzipped JSON of `{type: 'route', id, kinds, m, …, lines}`. A route is whole in every tile it
  passes. One over 100 km has `part: 1`, only the strands that pass the tile, and `at`: `[x, y, …]` of all its tiles.
- `lines`: `[lowest way ID, polyline (1e-5), metres up, metres down]`, one a strand of ways joined end to end. No up and
  down where the terrain copy has none.
- `miss`: members the extracts don't have. `shut`: metres that are closed, private or gone. `boat`: metres by ferry. `of`: the routes it's part of.
- Its `coverage` is whole tiles: a tile on a border has what the four countries know there. No tile beyond them, not in `at` either: a strand that is all out there comes with each of its route's tiles.

## Lit tiles and uphill tiles

The bundle makes two more sets beside the trail tiles, each from an archive the countries already have.

- `littiles-<z>.pmtiles`, z9 to z13, from `lit` (`littiles.py`, Polku #2134): every way whose `lit` tag says lit or
  unlit, one layer `lit`, one property `lit` (1 or 0), read as Polku's `js/lit.js` reads the tag. A way with no `lit`, or
  another value, isn't in them: unknown is never unlit. None is dropped or thinned at any zoom; ways of the same state
  that meet are joined, and the lower zooms are drawn to half a pixel.
- `uptiles-<z>.pmtiles`, z12 and z13, from `trails` (`uphill.py`, Polku #1828): the trails' uphill difficulty, one layer
  `uphill`, graded as Polku's `js/uphill.js` does on the phone, but on Polku's terrain copy at its z12 (`polku-terrain`).
  A line runs uphill and carries `cls` (0-5), `grade` (percent), `wf` (the trail's width factor, where it isn't 1) and
  `osm` (true where `mtb:scale:uphill` decided). Where the terrain copy has no tile there is no line. The bundle makes
  them only with `--terrain`, the terrain copy's `current.json`.

Their datasets are like the trail tiles' (`kind` `littiles` and `uptiles`), and `measurements.json` and `health.py` treat
them the same way.

## The land's details

`landtiles-<z>.pmtiles`, z11 to z14, are the land's details in Sweden, Norway and Estonia (`landtiles.py`, Polku #1330):
one layer, `land`, whose features say what they are in `kind`. Names of the terrain, power lines and pylons, masts,
chimneys and towers, dams, breakwaters, rapids, rocks and shoals, and car parks. Each country's build picks its own from
its source into `land.jsonl.gz`, one object a line as `[type, id, features]`, which stays out of the release; the bundle
tiles them together, an object in two countries' files once. Finland has none, and what lies inside its border
(`data/finland-land.geojson`) is left out. A name to write on the map has `label`, and `size`, its area's width in metres;
the same name within 1 km is written once, where it shows from further out, or at the larger area, and not at all where
OpenFreeMap's tiles write it (`WRITTEN`: an island's, a hamlet's). An area that crosses the edge of a country's source isn't
complete there, so it has no name. Properties: `name`, `name:fi`, `name:sami`, `name:latin`, `kv`, `minor`, `height`
(metres), `access` (a car park's: `private`, `customers` or `permit`; none where anyone may park) and `grade` (rapids').
A bundle of country builds from before the product leaves it out.

## Local geometry format

`geometry.compile_geometry()` compiles a reference-complete source subset and
selected original roots into one z13 PMTiles product. This build-only API is
separate from the seven country products. Its dataset descriptor is schema 2;
the enclosing release manifest remains schema 1. Publishing and consumer
activation are separate steps; a compiler test is not evidence of live coverage.
The delivery sequence and acceptance criteria are in Polku's plan for hosted area
geometry (2026-11-04).

A tile is `{schema:2,tile:[13,x,y],elements:[...]}`. Each element retains its
original type/ID/tags/content SHA256, generic complete bounds (or `null` when
incomplete), an inspection-purpose flag and local original fragments. Way
fragments carry original ordered node IDs/coordinates, full original node count,
original starting position and original content digest. Their nested membership
path entries are `[parentRelationID, originalIndex, type, ref, role, memberCount]`.
Primitive roots have an empty path. Neither coordinates nor topology are simplified.

Area metadata has independent source completeness and full outline bounds;
label members do not enlarge those bounds. A tile-local polygon has a stable
outer-node-cycle key, inside intervals on its east edge and `[fragmentIndex,
segmentOffset, inner]` pointers to actual original segments. `containsArea()`
uses ray parity from those intervals. An interior tile can have a containing
area and no boundary fragments. Intervals are never drawn as shoreline.

Native osmium assembly is checked against original outline edges. Missing
references cannot prove full bounds or a complete negative result. Invalid rings
with fully known bounds remain local incomplete candidates. Assembly may remove
doubled spurs/shared borders only when the removed graph has no cycle; losing a
closed cycle is rejected. Original fragments still preserve those source nodes.
Unknown area bounds set `areas_complete:false`; unknown generic geometry sets
`nearby_complete:false`. These flags are distinct from a successful empty tile.

The compiler uses disk-backed primitive/tile staging and node locations. It
rejects original identity conflicts, existing outputs and tiles above the
8 MiB compressed/32 MiB decoded browser limits, and exposes the archive only on
success. Its receipt records output sizes, time, peak process RSS and allocated
staging blocks. The caller supplies actual coverage polygons and verified source
provenance; bounding rectangles limit indexing and never certify coverage.

Run `python -m unittest tools.osm_data.test_geometry -v`. The checked JSON fixture
(`tools/fixtures/osm-geometry.json`) is decoded from real compiler output and compared
byte-for-content by the Python test; Polku's reader tests and its `osmdata` browser check
read the same fixture, a copy in Polku's repository. The retained Inari/Saimaa sample
measurements (2026-11-04) are in Polku's repository.

## Shared reference completion and optional 29th archive

Each country build now exports `geometry-roots.jsonl.gz`: sorted rows
`[type,id,area,inspection,originalSHA256]`. This catalog and the existing original
identity evidence are checksummed build inputs, excluded from browser releases.
The shared job downloads those inputs, verifies their hashes and common
epoch, and completes the area roots' references from the dated Europe PBF.
The archive reports `nearby_complete:false`; the country inspection archives
continue to serve full tags and supported nearby objects. Original area tags
are retained; native reference completion uses explicit depth 10. Selected copies
must agree with every available original country identity.

```sh
python -m tools.osm_data.geometry_source osm-build/europe.osm.pbf osm-build/geometry \
  osm-build/inputs/osm-finland-geometry-inputs osm-build/inputs/osm-sweden-geometry-inputs \
  osm-build/inputs/osm-norway-geometry-inputs osm-build/inputs/osm-estonia-geometry-inputs \
  --md5 osm-build/europe.md5 --snapshot YYMMDD --remove-source
python -m tools.osm_data.bundle osm-build/release FI_RELEASE SE_RELEASE NO_RELEASE EE_RELEASE \
  --geometry osm-build/geometry
```

The optional removal flag is for the sibling temporary CI input only. Normal
local builds preserve their input. The Europe file is deleted after subsetting,
before allocating the subset location index. It is never uploaded or downloaded
by the app. The job requires the actual reference size plus 25 GiB free before
download and 25 GiB after download, and records RAM/time/allocated staging peaks.
The existing free public runner and hosting/publisher remain in use; a failed
resource or source gate leaves the current release intact.

The bundle verifies the geometry receipt against all four exact input manifests,
root/identity hashes, source epoch, coverage collection, archive header and source
provenance. It adds one shared `geometry.pmtiles` and its measurements to the
existing 28 products. Original country keys and the enclosing manifest schema
remain unchanged. New clients accept old manifests without geometry; old clients
ignore the optional product. The reader uses the existing ranges, cache pin and
whole-attempt deadline, including valid sparse schema 2 empties and explicit
completeness flags. Country coverage collections use the same exact union proof.

When geometry is published, Polku's candidate and live checks require all 29 archive URLs and
six lake/park containment locations in both browser profiles, alongside the
existing 32 consumer cases. Without it, the verified 28-archive checks remain.
The new format's whole-country measurements and live coverage must be established
by a completed run; the small retained-source measurements do not establish them.

The shared geometry CLI emits phase, object/tile progress and resource records
to stderr without changing its JSON result or archive bytes. The workflow allows
350 minutes for download and compilation, with a 185-minute download step that
goes on from where a stopped or stalled transfer stopped (docs/OPERATIONS.md).
Weekly and manual production builds add the area archive after all four country
jobs pass, then assemble the same-epoch bundle. If an earlier build's country
jobs passed, `geometry-candidate`
with the existing `release` input set to their run ID reuses the eight verified
country artifacts; it does not download country PBFs or rebuild those archives.
The separate candidate concurrency group keeps the experiment independent of
live checks and weekly country updates. The same-epoch reference, area
completeness, size and publication checks remain.

## Cells

With `OSM_CELLS` each archive is uploaded as cells (`cells.py`). A quadtree
splits the archive's tiles from the whole world down, a quadrant at a time,
until each quadrant holds at most 1 MiB (a tile stored once counts once) or is
a single tile. Each quadrant is a cell: a plain PMTiles file of its tiles,
unchanged, at the archive's zoom, type and compression. Its header bounds are
the quadrant's, and its metadata only the archive's `name`, `format`,
`schema`, `attribution` and `license`. So a cell's bytes depend only on its
tiles and its quadrant, and it keeps its name while they don't change. The
cut checks that the cells give back every tile of the archive.

The dataset's `format` is then `pmtiles-json-cells`, and its `url`, `bytes` and
`sha256` are those of its index, `<name>.cells.json`, among the shared files:

```json
{"schema": 1, "zoom": 14, "cells": [[9, 290, 140, 812345, "<sha256>"], …]}
```

Each row is a cell's quadrant `z, x, y`, its bytes and its SHA-256. The cell
lies beside the index, as `<sha256>.pmtiles`. A tile `zoom/x/y` is in the cell
whose quadrant is `z/(x >> (zoom - z))/(y >> (zoom - z))` for some `z`; a tile
in no cell is empty, as in an archive. Every other field of the dataset is as
before. `tools/fixtures/osm-geometry-cells/` is the cut of
`osm-geometry.pmtiles` at a 4 KiB target.

The index is also split into pages, listed as the dataset's `pages`:
`[[z, x, y, bytes, name], …]`. A quadtree splits the cells from the whole
world down while a quadrant holds more than 128 (`PAGE`), or 16 in the trail
tiles' indexes (`TRAIL_PAGE`). Each page is a
shared file, `<name>.json`, of its quadrant's cells. Its name is the first 16
hex digits of its SHA-256 (`PAGE_NAME`), so the list stays short: an upload
takes a page already on the host only at the same size, and every check
compares the start of its SHA-256.

```json
{"schema": 1, "zoom": 14, "cells": [[9, 290, 140, 812345, "<sha256>", "<head>"], …]}
```

`head` is the cell's header and root directory (its first 127 bytes and the
root), in base64, so a reader that has the page reads a tile with one Range
read. A page keeps its name while its cells don't change. The whole index stays
for readers without pages.

## Routing data

`routing.py` mirrors brouter.de's squares (docs/OPERATIONS.md). Each release is `polku-routing/releases/<release>/`,
which holds its `manifest.json`; the squares, as brouter.de serves them, are in `polku-routing/files/`:

```json
{"schema": 1, "release": "20261122T101500Z", "built_at": "2026-11-22T10:20:31Z",
 "source": "https://brouter.de/brouter/segments4/", "engine": "BRouter 1.7.10", "attribution": "Routing data © OpenStreetMap contributors, …",
 "squares": [{"path": "E25_N60.rd5", "bytes": 38812345, "sha256": "…", "md5": "…",
              "created": "2026-11-22T02:44:23Z", "downloaded": "2026-11-22T10:01:12Z", "version": 11,
              "url": "../../files/<sha256>.rd5",
              "change": {"path": "E25_N60.df5", "from": "<previous sha256>", "bytes": 401234, "sha256": "…",
                         "url": "../../files/<sha256>.df5"}}]}
```

`created` is brouter.de's build of the square, `downloaded` our last full download of it, and `version` BRouter's
lookup version. `url` is where the square lies, relative to its release's `manifest.json`: among the shared files,
named by its SHA-256, so a square that doesn't change keeps its URL. A release from before the shared files has no
`url`; its squares are at `releases/<release>/<path>`. `candidates/current.json` holds the candidate's manifest.

`change` is the mirror's change file for a square that changed since the previous release: applied with BRouter's
`Rd5DiffTool.recoverFromDelta` to the square whose SHA-256 is `from`, it gives this square. Like brouter.de, the mirror
has none when the new square is under 1 MiB, when the square is new, or when it didn't change.

## Turn files

`turns.py` makes them from a routing release with the encrypted engine from `tools/turns_engine` (docs/OPERATIONS.md). Each release's
manifest is `polku-turns/releases/<release>/current.json`, under the routing release's own name; the packed files are in
`polku-turns/files/`:

```json
{"schema": 1, "release": "20261209T135404Z", "built_at": "2026-12-16T18:06:04Z", "attribution": "Routing data © OpenStreetMap contributors, …",
 "engine": {"brouter": "1.7.10", "sha256": "<of tools/turns_engine>"}, "region": "19,59,33,72", "styles": ["…"],
 "compared": {"routes": 840, "compared": 800, "equal": 790, "cheaper": 10, "dearer": 0},
 "files": [{"path": "shape.bin", "bytes": 1384872, "sha256": "…",
            "packed": {"bytes": 185556, "sha256": "…", "url": "../../files/<sha256>.xz"}}]}
```

`shape.bin` and one `style-<n>.bin` for each of `styles` are the files unpacked; only the engine reads them, and each
names its release, its region and its style inside.

## Timetables

`transit.py` makes them from the publishers' GTFS packages, the `SOURCES` in it: bus and tram departures (`route_type` 0,
3, 11 and 700–999) from every stop in Finland, without a trip's last stop, `pickup_type` 1 and FlixBus. A trip that two
packages have is taken from the first of them, where one departure is one of the second's a day, the nearest in time. A release in `polku-transit/releases/<release>/`:

- `country.dat`: a page with every stop.
- `cells-1.dat`: the country cut into cells, a slot of `SLOT` (9,600) bytes for each: its page's length in two bytes
  (big-endian, 0 for an empty cell), the page, and zeros. The page has the stops in the cell and up to 60 m round it.
- `cells-2.dat` and so on: the same slots, with the days that didn't fit in the file before.
- `report.json`: the numbers, and each publisher's departures by day before the packages were joined.
- `manifest.json`: every file's size and SHA-256.

The live release is `current.json` (its manifest) and `live-1.dat` (its `cells-1.dat`).

**The cut** is `transit_cells.txt`, bits in hexadecimal: starting from the web map's whole square, 1 is a square cut in
four (north-west, north-east, south-west, south-east, each at once followed by its own bits), 0 is a cell. Cells are
numbered in that order. Another cut needs another live name (`LIVE`), as readers have the cut with the name.

**A page** is a zlib stream. Inside, `u` is a varint (7 bits at a time, the lowest first), `i` a zigzag varint, `text`
a `u` length and UTF-8; `deltas` are `i`, each the difference from the one before, the first from 0; `runs` are a `u`
count and then pairs of `u`, a value and how many times:

1. `u` × 6: format version (1), base (days from 1970-01-01, a Monday), and as days from base: the day it was made, the
   first and the last day it's whole for; then 1 if the next file goes on from there, else 0. `text`: the release.
2. Names: `u` count, `text` each.
3. Stops: `u` count, then `deltas` of latitude × 50,000, of longitude × 25,000 and of the name's number; then for each
   stop its code and its platform, `text` × 2.
4. Patterns: `u` count; for each `u` × 4: publisher, `route_type`, line, how many stops. Then for each pattern `deltas` of
   its stops, then for each `runs` of `pickup_type`, then for each `runs` of headsigns.
5. Publishers: `u` count, each `text` source, `text` agency, `i` the day its timetable is from (days from 1970-01-01).
   Lines: `u` count, `text` each. Headsigns: the same.
6. Profiles: `u` count, each a `u` count and as many `i`: minutes from one departure to the next.
7. Days: `u` count, each `runs` of weeks from base, 7 bits a week, the lowest Monday.
8. Trips: `u` count, then `deltas` of pattern, of days, of the first departure (minutes, down, from noon less 12 hours on
   the service day, so over 1,440 after midnight) and of profile.

`transit_check.py` reads the packages and the release with code of its own and compares every departure of every stop on
every day, both ways, and every cell with the country. It names the packages to doubt, for a second build where they keep
their last timetable; one difference then fails the build.

## Official routes

`official.py` makes them weekly from the registers' own services, the `SOURCES` in it: New Zealand's walks and bike tracks
(Department of Conservation), Ireland's National Trails Register (Sport Ireland) and Northern Ireland's trails (Outdoor
Recreation NI). On the host, in `polku-official-routes/`:

- `current.json`: the live release's manifest, `{"schema": 1, "release": "20270109T053700Z", "regions": {"nz": {"pages":
  [[bytes, west, south, east, north, type, type…], …]}, "ie": …}, "files": [{"path", "bytes", "sha256"}, …]}`.
  A page's offset in its region's file is the sum of the sizes before it. Its box holds its routes whole, rounded outwards
  to 0.01°, and never crosses the 180° line. Its types are the routes' types in it.
- `releases/<release>/nz.dat` and `ie.dat` (the whole island): a region's pages, one after another. Each is read with one
  Range, or the file whole.
- `releases/<release>/report.json`: the numbers, and what was left out and why. `manifest.json`: the same as `current.json`.

A route is in one page, whole. Neighbouring routes share a page of at most 8,000 bytes. A route over 67 km from end to end of
its box has its own, which can be larger, and shares it only with a route on the very same line.

**A page** (numbers are big-endian):

| Bytes | What |
|---|---|
| 4 | how many bytes of the page follow |
| 1 | the format: 1 |
| 2 | bytes of facts |
| | the facts: a zlib stream of JSON, UTF-8 |
| the rest | the lines: one range-coded stream |

The facts are `{"made": "2027-01-09", "rows": [[type, id, name, grade, time, dogs, shape, up, ground, page, notice], …]}`.
`made` is the day the services were read. Nulls at the end of a row are left out. `type` is LIPAS's number for the
kind of route, `up` whole metres, `page` the address of the keeper's page; the other facts are the register's words.
`id` is 1e10 × the register (1 DOC, 2 Sport Ireland, 3 Outdoor Recreation NI) + its number there. For DOC that is the
first 8 hexadecimal digits of the page's GUID, and 5e9 more for a bike track.

**The range coder**, as its reader sees it (32 bits, the high byte first):

- Start: `range` = 2³²−1, `code` = the first 4 bytes. A byte past the end is 0 (zeros at the end aren't written).
- After every step, while `range` < 2²⁴: `range` ×= 256, `code` = `code` × 256 + the next byte.
- **A bit with a model.** A model is two numbers of 16 bits, `a` and `b`, both 32768 at the start of a page.
  `p` = (a + b) >> 1, `bound` = (range >> 16) × p. If `code` < `bound` the bit is 0: `range` = `bound`, `a` += (65535 − a) >> 4,
  `b` += (65535 − b) >> 7. Otherwise it is 1: `code` −= `bound`, `range` −= `bound`, `a` −= a >> 4, `b` −= b >> 7.
- **One of m, without a model** (`uni`): with m < 2 it is 0 and nothing is read. Otherwise `r` = range div m,
  value = min(m − 1, code div r), `code` −= value × r, `range` = r.

**Numbers.** `num(c)` is a number from 0 in context c, which has models of its own (256 places each; 40 contexts):

1. Its length in bits, 0–31, as 5 bits, the highest first. Each bit's model is at place t, where t starts at 1 and
   becomes 2t + bit. Length 0 is the number 0.
2. After its highest bit, which is 1, the next is a bit with the model at 32 + 6 × length, the one after that at
   32 + 6 × length + 2 + the bit before it, and the others are `uni(2)`.

`signed(c)` is a `num(c)` n: n / 2 if n is even, −(n + 1) / 2 if odd.

**The lines**, in the order of the rows:

1. `num(20)`: the number of routes, the same as the rows. Then for each route `num(23)`, its parts, and for each part:
2. `num(24)`: its pieces. They follow one another: a piece starts at the point where the one before it ended, and that point
   is there once. A piece begins with a bit with the model `flag[0]`.
   - **1, a piece that came earlier in the page**: `num(25)` pieces back (1 is the last new one; only new pieces count), and
     a bit with the model `flag[1]`, 1 if its points are in the opposite order.
   - **0, a new piece**: if it is the part's first, its start is `signed(21)` and `signed(22)`, longitude and latitude in
     1e-5°, each the difference from the last start coded this way in the page (from 0, 0). Then its points, below.
3. `signed(26)`, `signed(27)`: the part's last point, longitude and latitude in 1e-5°, less the decoded one's, which is
   rounded to 1e-5° first. `signed(28)`, `signed(29)`: the same for its first point. The corrected points replace the
   decoded ones in this part only: a piece used again later is as it was decoded.
4. After the last route: `uni(65536)` = 42330, the end mark. Anything else means a damaged page. A reader also refuses
   any count (`num` 20, 23, 24 and a piece's points) over 100,000, a piece from before the page's first, and a page that needs
   over 16 bytes past its end: nonsense could otherwise go on for hours.

**A new piece's points** are steps from its start, in metres on a plane: x = (longitude − start's) × kx and
y = (latitude − start's) × 111319.49, kx = 111319.49 × cos(the start's latitude). `num(0)` is how many points follow the
start. The heading h is 0 at first, in radians from east towards north. With pn = 0 before the first point, for each point:

1. d = `num(1 + min(pn, 9))`: the step's length in 3.75 m. pn becomes d's length in bits.
2. K = max(8, round(2π × d × 0.8)) directions are possible. First which 32nd of them, S: 5 bits, the highest first, with the
   models `turn[32 × (8 × min(pn, 7) + pt) + t]`, t as in `num`. pt is 7 for the piece's first point, and otherwise comes
   from the last turn (below). Then lo = ceil(S × K / 32), hi = ceil((S + 1) × K / 32), and the direction is
   lo + `uni`(hi − lo).
3. The turn is (direction − (K >> 1)) / K × 2π, and h += turn. The point is 3.75 × d further: x += 3.75 d cos h, y += 3.75 d sin h.
4. pt for the next point: by the turn's size, 0 under 0.12, 1 under 0.5, 2 under 1.2, else 3; 3 more if it is negative and
   not under 0.12.

`round(v)` is floor(v + 0.5) everywhere. Cosine and sine only place points, never choose what is read next, so engines that
round them differently still read the same page. A line is within 7 m of the register's, and its parts' ends are exact
(to 1e-5°).

`official_check.py` reads a release with a decoder of its own and compares every route with what its layer gave: the facts, the
parts' ends to 1.5 m, and the lines to 7 m both ways. One difference fails the build.

## NLS background map

`mml.py` copies the National Land Survey's background-map vector tiles (docs/OPERATIONS.md). A release has one
PMTiles archive a zoom, `taustakartta-<z>.pmtiles` (MML's own tiles, gzipped; a 404 is an empty tile), cut into cells
as the OSM data's (Cells), with `tiles.tsv.gz` (each tile's `z x y status last_modified`) and `LICENSE.txt` among the
shared files (Shared files). Its `manifest.json`, as uploaded:

```json
{"schema": 1, "release": "20261224T040000Z", "built_at": "2026-12-24T04:00:00Z",
 "source": "https://avoin-karttakuva.maanmittauslaitos.fi/vectortiles/taustakartta/wmts/1.0.0/taustakartta/default/v21/WGS84_Pseudo-Mercator/{z}/{y}/{x}.pbf",
 "fetched_from": "2026-12-23T21:00:05Z", "fetched_to": "2026-12-24T03:20:41Z",
 "attribution": "© Maanmittauslaitos, Maastotietokanta 12/2026", "license": "CC BY 4.0",
 "zooms": [11, 14], "bounds": [19.0, 59.3, 31.6, 70.1], "tiles": {"200": 892856},
 "datasets": {"taustakartta-11": {"url": "../../files/<sha256>.json", "format": "pmtiles-json-cells", "zoom": 11, "bytes": …, "sha256": "…"},
              "taustakartta-12": {…}, "taustakartta-13": {…}, "taustakartta-14": {…}},
 "files": [{"path": "taustakartta-11.cells.json", "url": "../../files/<sha256>.json", …}, …, {"path": "tiles.tsv.gz", "url": "../../files/<sha256>.gz", …}, {"path": "LICENSE.txt", …}]}
```

Each zoom is its own dataset, `taustakartta-<z>`, whose index has that zoom, so a tile's cell is found from its
parent tiles as in the OSM data. The cells hold vector tiles (MVT in their headers), though the format keeps the OSM
data's name. Their metadata credits `© Maanmittauslaitos` without a date, so a cell changes only with its tiles; the
dated credit is the manifest's `attribution`. `tiles` counts MML's answers by status. A tile with another 4xx is left
out of the archive. `candidates/current.json` holds the candidate's manifest, and `current.json` the live release's,
its URLs relative to `polku-mml/`, as the OSM data's. The first copy (release `20261123T023208Z`) is one archive,
`taustakartta`, in its release's folder: the first upload in cells puts its pointer in that form, once, and writes its publication receipt.

## Digiroad

`digiroad.py` copies four of Digiroad's layers (docs/OPERATIONS.md), through `wfs.py`. `fetch` writes each layer's features into
`<name>.jsonl.xz`, and `build` writes the release beside them, from those files alone. Its release has the OSM data's
layout and goes up the same way, in cells among the shared files, into `polku-digiroad/` (Shared files, Cells). Its
manifest, as `build` writes it:

```json
{"schema": 1, "release": "20261123T180000Z-<hash of the file entries>", "built_at": "2026-11-23T18:00:00Z",
 "source": {"url": "https://avoinapi.vaylapilvi.fi/vaylatiedot/digiroad/ows", "timestamp": "2026-06-16T06:29:16Z"},
 "bounds": [19.523299, 59.818448, 31.438506, 69.975766],
 "attribution": "© Fintraffic / Digiroad, from Väylävirasto's open data, CC BY 4.0", "license": "CC BY 4.0",
 "datasets": {"traffic": {"format": "pmtiles-json", "schema": 1, "zoom": 11, "url": "traffic.pmtiles", "bytes": 9492972,
                          "sha256": "…", "tiles": 1904, "features": 117061, "raw": "traffic.jsonl.xz",
                          "source": {"url": "…", "layer": "digiroad:dr_liikennemaara", "filter": "arvo>=800",
                                     "timestamp": "2026-06-16T06:29:16Z"}},
              "private": {…, "raw": "private.jsonl.xz", "source": {"url": "…", "layer": "digiroad:tiekunnalliset_yksityistiet"}},
              "paved": {…}, "speed": {…}},
 "files": [{"path": "private.pmtiles", …}, {"path": "private.jsonl.xz", …}, …, {"path": "LICENSE.txt", …}]}
```

| Dataset | WFS layer | Pages ordered by | An element keeps |
| --- | --- | --- | --- |
| `private` | `tiekunnalliset_yksityistiet` | `link_id` | `restrictions`: `yes` or `no` as the road association reported it, or `unreported` |
| `traffic` | `dr_liikennemaara`, `arvo>=800` | `id` | `aadt`: vehicles a day, 800 or more |
| `paved` | `dr_paallystetty_tie` | `id` | `surface`: `asphalt`, `stone`, `unbound` (an unbound wearing course), `other` or `unknown`; `state`: a state road, which the style shows from a smaller scale |
| `speed` | `dr_nopeusrajoitus` | `id_pk` | `limit`: 20 to 120 km/h |

An element keeps only what its layer's WMS style draws (`dr_yksityistietieto`, `dr_paallystetty_tie` and the
default style of `dr_nopeusrajoitus`), and `fetch` stops at a value the style doesn't draw, on the page it came in.

The road layers have overview levels below zoom 11, each a dataset of its own, `<name>-<zoom>`, at the zooms where the
layer's style draws (`LEVELS`): `paved-8`, `paved-9` and `paved-10` hold the state roads alone, `private-10` and
`speed-10` every feature. A level's lines are simplified with Douglas–Peucker to half a pixel of its 512 px tiles, each
line keeping its ends, and its `raw` and `source` are its dataset's. Below these zooms the styles draw nothing.
Each zoom-11 tile is gzipped JSON, `{"schema": 1, "elements": [{"id": 104141443, "aadt": 10550, "lines":
[[[23.62121, 60.813286], …]]}]}`: every feature whose extent touches the tile, whole, ordered by its `id`, the feature's
ID in the WFS (a number, or for private roads the link's ID). `lines` holds its line strings in WGS84, rounded to six
decimal places, without heights.

`<name>.jsonl.xz` holds the dataset's features as the WFS served them, every property and coordinates in full with
heights, one GeoJSON feature per line in the order served. The same features give the same bytes. To build the release
again without the WFS, `digiroad.py live FOLDER` saves the live release's files from the host into a new folder,
checked by their SHA-256, and `digiroad.py build FOLDER` builds it; the workflow does both when `fetched` is `live`.

On the host each dataset's `format` is `pmtiles-json-cells`, and its `url`, `bytes` and `sha256` are those of its
index, `<name>.cells.json`, among the shared files (Cells). `files` lists the index in place of the archive, and each
entry's `url` is its place among the shared files; the `.jsonl.xz` files are shared files too. `raw` stays the file's
`path`.

A dataset's `source.timestamp` is the time of the newest single edit among its features (Digiroad's `muokkauspv`, in
Finnish time), not the data's date: most were edited earlier. The private roads have no edit times, so their `source`
has no `timestamp`. The manifest's `source.timestamp` is the newest of the datasets'.
`tools/fixtures/digiroad-<name>.jsonl.xz` are the WFS's answers around Tampere (23.70–23.80 E, 61.485–61.51 N; for
private roads, which that box has none of, 61.46–61.485 N), `digiroad-<name>.pmtiles` and
`digiroad-<name>-<zoom>.pmtiles` their archives and levels, and
`digiroad-traffic-cells/` the traffic archive's cut at a 4 KiB target.

## LIPAS

`lipas.py` copies LIPAS's routes and places of the types Polku shows (docs/OPERATIONS.md), through `wfs.py`, the fetch
and build Digiroad's copy uses: the same commands, files and manifest, into `polku-lipas/`. Each type is a dataset named
by its LIPAS type code (`"4411"`, `"301"`), from its own layer (`lipas:lipas_4411_maastopyorailyreitti`) in ETRS-TM35FIN
(EPSG:3067), ordered by `id,reitti_id` for routes and `id` for places. A feature of another type, without an `id`, a
route part without a `reitti_id` or a place with one, or with another kind of geometry (Point for places, LineString or MultiLineString for routes) stops the fetch. A feature
must come once by its row's ID in the WFS, which stays the same between answers: LIPAS serves a few places twice.

Each zoom-9 tile is gzipped JSON, `{"schema": 1, "elements": [{"properties": {"id": 615379, "reitti_id": 1, "nimi_fi":
"Multamäen MTB-lenkki", …}, "geometry": {"type": "LineString", "coordinates": [[443341.2822, 6923064.2259], …]}}]}`:
every feature whose extent touches the tile, whole, ordered by `id` and `reitti_id` (then by the element, for LIPAS's
rows twice over), with the geometry as served and
only the properties Polku reads (`id`, `reitti_id`, `nimi_fi`, `nimi_se`, `lisatieto_fi`, `www`, `kunta_nimi_fi`,
`reitin_pituus_km`, `pintamateriaali` and `yleiso_wc`) where they aren't null. A dataset's `source.timestamp` is its
newest `muokattu_viimeksi`, which LIPAS's WFS writes in Finnish time with a `Z`.
`tools/fixtures/lipas-4411.jsonl.xz` and `lipas-301.jsonl.xz` are the WFS's MTB routes and lean-tos around Multamäki
(25.85–25.97 E, 62.41–62.46 N) on 2026-11-24, `lipas-<type>.pmtiles` their archives, and `lipas-<type>-cells/` their cuts
at a 4 KiB target, which Polku's checks serve.

## Search index

`search.py` builds a place-name search index for Finland each week (docs/OPERATIONS.md): Photon's dump of OSM for
Finland (ODbL), NLS's Geographic Names Register where OSM has no place of the same name within about 5 km (CC BY
4.0, read with `MML_API_KEY`), and the names of the world's countries (from the dump) and of GeoNames' towns of
15,000 people beyond Finland (CC BY 4.0), whose records are marked `C` and `G`. A dump over
14 days old is refused. `fetch WORK` downloads the sources, `build WORK RELEASE` writes the release on the newest one
on the host (`--fresh` makes every file again), `upload RELEASE` sends what the host lacks (with
`OSM_SHARED_FILES=true`), and `candidate`, `promote` and `rollback` work as the OSM data's, in `polku-search/`.

Every file is gzipped UTF-8 and named by its SHA-256 among the shared files, `files/<sha256>.gzt`. The dataset's
`format` is `search-gzt` and its `url` is the root, `search.gzt`:

```json
{"schema": 1, "groups": [["ko", 2913, "<sha256>"], …]}
```

A key is a name's word, or a name of several words without its spaces, normalised as
`tools/fixtures/search-normalise.json` says; its group is its first two letters. A group's index:

```json
{"schema": 1, "files": [["kos", "T", 1840, "<sha256>"], ["koski", "W", 30211, "<sha256>"], ["koskia", "L", 9120, "<sha256>"], …],
 "texts": [["koskib", "L", "<record>\n<record>\n"], …], "changed": ["<record>", …], "removed": ["<id>", …]}
```

- `files` name the group's files; a file under 1 KiB gzipped is a row of `texts` instead, its text in the row, up
  to 8 KiB of them a group.
- `L`: every record with a key that starts with the prefix. A prefix with no `L` file is split by its next letter.
- `T`: a split prefix's 30 most important records.
- `W`: the records whose key is the prefix exactly; when that is too large, `A` files split it by zoom-7 tile,
  `word@x-y`.
- `changed`: each record as it is now, where it differs from the group's files, and `removed`: records the files hold
  that the group no longer has. A reader drops the files' records whose id is in either, and adds `changed`. When the
  two outgrow 24 KiB, the group's files are made again.

So a key that reaches an `L` file reads everything it matches; one that ends at a split prefix reads its `T` and `W`
(or its area's `A`) and is incomplete. A record is a tab-separated line: id (`N`, `W` or `R` and OSM's id; `S` and the
first segment's id for a street merged by name and municipality; `P` and a postcode; `L` and NLS's place id; `C` and
a country code; `G` and GeoNames' id), names separated by `|`, OSM's `key/value` (NLS's places by their type), lon,
lat, rank (Photon's importance, 0–1), municipality (a country code for `G`), and extent `west,south,east,north` or
nothing. The manifest also carries `coverage`, Finland's polygon.

On 2026-11-08 and 2026-11-15's dumps with NLS's names of 2026-11-20: 1,303,224 records in 10,974 files, 51.8 MB (13,938
before the smallest went into the group indexes); the second week sent 286 files, 1.3 MB. The build takes about 100 s
and 2 GB of memory.

## Terrain

`terrain.py` copies Mapterhorn's terrain (docs/OPERATIONS.md). A release has one PMTiles archive a zoom,
`terrain-<z>.pmtiles`, Mapterhorn's WebP tiles unchanged (no tile compression), cut into cells as the OSM data's
(Cells), with `attribution.json` and `LICENSE.txt` among the shared files. Its manifest, as `build` writes it:

```json
{"schema": 1, "release": "20261124T060000Z", "built_at": "2026-11-24T06:00:00Z",
 "source": {"url": "https://download.mapterhorn.com/planet.pmtiles", "timestamp": "2026-09-11T14:58:22Z", "etag": "\"…\""},
 "attribution": "© Mapterhorn", "license": "Each source's: attribution.json", "zooms": [0, 12],
 "bounds": [4.0, 53.8, 31.7, 71.3],
 "datasets": {"terrain-0": {"url": "terrain-0.pmtiles", "zoom": 0, "tiles": 1, "bytes": …, "sha256": "…"}, …,
              "terrain-12": {"url": "terrain-12.pmtiles", "zoom": 12, "tiles": 125829, …}},
 "files": [{"path": "terrain-0.pmtiles", …}, …, {"path": "attribution.json", …}, {"path": "LICENSE.txt", …}]}
```

Each zoom is its own dataset, `terrain-<z>`, as the NLS background map's: on the host its `format` is
`pmtiles-json-cells` and its `url` its index's, and its cells hold WebP tiles (WebP in their headers, no tile
compression). `source.timestamp` is the planet archive's `Last-Modified`. A tile the planet lacks is missing here
too. `tools/fixtures/terrain-12.pmtiles` is the extract of one zoom-12 tile at Seitseminen (12/2315/1144), and
`tools/fixtures/terrain-12-cells/` its cut at a 4 KiB target.

## Base map

`basemap.py` copies OpenFreeMap's base map (docs/OPERATIONS.md), laid out as the terrain's: `basemap-<z>.pmtiles`
for zooms 0–14, OpenFreeMap's gzipped vector tiles unchanged, in cells (MVT in their headers), with `LICENSE.txt`.
Its manifest's `source` names the build: `{"url": "https://btrfs.openfreemap.com/areas/planet/20261122_124456_pt/tiles.pmtiles",
"tilejson": "https://tiles.openfreemap.org/planet", "version": "20261122_124456_pt", "timestamp": …, "etag": …}`,
`timestamp` being the archive's `Last-Modified`. `tools/fixtures/basemap-14.pmtiles` is one zoom-14 tile at
Seitseminen (14/9260/4577), and `tools/fixtures/basemap-14-cells/` its cut at a 4 KiB target.

## Forest kind

`forest.py` builds the forest's kind (docs/OPERATIONS.md) as `forest-<z>.pmtiles` for zooms 10–12, laid out as the
terrain's, in cells (PNG in their headers, no tile compression), with `LICENSE.txt`. A tile is a 512 px PNG of bit
depth 2 and a palette of four entries: 0 no forest, 1 coniferous, 2 mixed, 3 deciduous. Its PLTE chunk follows IHDR,
at byte 33 (12 bytes of colour, then its CRC), so a reader can swap the greens without decoding; a `tRNS` chunk makes
index 0 transparent. A tile with any pixel in the four countries is there, one of no forest included; a tile wholly
outside them is missing. A pixel takes Syke's kind where Syke's raster has data (Finland), and Forest Type's within
the other countries' coverage polygons (`data/<country>-coverage.geojson`). Its manifest adds `kinds` and
`tile_size`, and its `source` has each country's: Syke's `url`, `timestamp` (`Last-Modified`) and `etag`, and
Forest Type's `collection`, `year`, `squares`, `radius` and `line`.

## Water tiles

`water.py` builds the paddling router's water (docs/OPERATIONS.md) as `water-13.pmtiles` and `water-10.pmtiles`, with
`LICENSE.txt`, in cells, no tile compression. A zoom-13 tile is 512 × 512 cells (about 5 m at 60° N); a zoom-10 tile
is its coarse level, each cell standing for 8 × 8 fine ones. A tile is:

- `PWAT`, a version byte (1), the side (u16), the coverage (u16: two bits a source, at the pair the manifest's `sources`
  names: `openfreemap` pair 0, bits 0–1, `osm` pair 1 and `kartverket` pair 2; 0 not looked at, 1 part of the tile, 2 all of
  it) and the number of planes (u8), little-endian;
- for each plane its ID (u8), bits a cell (u8) and length (u32);
- the planes, each its rows XORed with the row above, packed with the first cell in the highest bits, and zlib'd.

A plane that is empty is left out. The planes: 1 `water` (2 bits: 0 land, 1 water, 2 stream), 2 `clear` (keep
clear), 3 `fair` (4 bits, fairway class; none yet), 4 `restrict` (none yet), 5 `reeds`, 6 `rapids`, 7 `barrier`, 8
`locks`, 9 `portage`, 10 `shallow` (20 m round Kartverket's shoals under half a metre at chart datum, in Norway) and 11
`surveyed` (none yet), 1 bit unless said. The water is OpenFreeMap's
zoom-14 `water`, `waterway` and `transportation` layers drawn as Polku's hidden map draws them (`js/water.js`), by
pixel centres, except that a stream doesn't overwrite a lake and a pier mapped as an area is land throughout; the
rest are the OSM release's hazards, barriers and wetlands drawn as `js/water-search.js` draws them, a barrier
closing its river from bank to bank. The coarse level marks a cell water where any fine cell is, a costlier plane
where all its water cells have it, a cheaper one (`portage`, `surveyed`) where any has it, and the least fairway
class. The OSM data counts as looked at in the countries the release has all three products for. Its manifest adds
`planes`, `sources`, `tile_size` and `format`, and its `source` has OpenFreeMap's `version` and the OSM release's.

The whole world's release (`water.py world`, `gather` and `upload-world`) has the same two datasets, with OpenStreetMap
looked at everywhere, and `barriers-11`: zoom-11 tiles of gzipped JSON, `points` as `[lon, lat, kind, name]` and `areas` as
`{kind, name, coords}`, of dams, weirs, falls, locks and portages.

`water.py check` reads the water planes today's router drew (`tools/fixtures/water-grids/`, recorded by Polku's
`tools/water_probe.py --record`): at each place at least 99 % of the cells agree on water, and the leg's ends are
joined by water wherever today's grid joins them.
