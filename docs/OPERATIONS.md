# Operating Polku's OSM data

This repository builds and uploads; Polku promotes. The history before 2026-11 (the first
publications, the measurements behind the time limits) is in Polku's own repository, where
this build used to live.

## Build

Python 3.14.3 with `tools/osm_data/requirements.txt`. A Linux runner or an ordinary computer
builds the data; nothing runs on the host. Keep sources and output out of Git (`osm-build/`).

```sh
python3.14 -m venv osm-build/venv
osm-build/venv/bin/pip install --require-hashes -r tools/osm_data/requirements.txt
curl --fail --location --retry 3 https://download.geofabrik.de/europe/finland-latest.osm.pbf -o osm-build/finland.osm.pbf
curl --fail --location --retry 3 https://download.geofabrik.de/europe/finland-latest.osm.pbf.md5 -o osm-build/finland.osm.pbf.md5
osm-build/venv/bin/python tools/osm_data/builder.py osm-build/finland.osm.pbf osm-build/release --md5 osm-build/finland.osm.pbf.md5
```

To see a local release in the app, use Polku's `tools/osm_data/preview.py --release DIR`
from Polku's checkout.

**Actions → Polku OSM data → build** runs the weekly build by hand. The snapshot job picks the
date and downloads all four countries itself, one after another (a 150-minute step: each PBF
transfer gets 30 minutes and retries only in its first five), and hands each to its country
job as an artifact. Geofabrik once answered the snapshot check and then refused two of the
country jobs' runners (2026-11-23), so the country jobs never ask it themselves; each has 150
minutes to build. Every Geofabrik download after the snapshot check retries any error, a
404 included, three times 30 seconds apart. Nothing gets past a refused connection:
Geofabrik refuses whole /24 networks, two of GitHub's runner networks among them, and a job
keeps its runner's address. Some it leaves unanswered: a request times out with no bytes
received. So when every failed job of a build on `main` was refused or unanswered,
**Polku OSM alerts** re-runs the failed jobs on new runners, 30 minutes after the first
attempt, then 1 hour and 2 hours after the next ones, so four attempts in all, unless a newer
build exists by then. Re-running at once looked like a burst to Geofabrik (15 attempts in 24
minutes, 2026-11-23). A re-run that succeeds goes on to upload. The checksum
comes from beside the file actually served, since Geofabrik is moving countries into folders
of their own; the clipping polygons are this repository's own copies in `data/`, so no build
waits on Geofabrik for them. The source must be at most 14 days old. Source and release
artifacts are kept 14 days.

GitHub may start the weekly schedule hours late (the 03:17 UTC schedule began at 12:42 UTC on 2026-11-23,
after a manual build of the same export). So once the snapshot step has picked its dated
export, a scheduled build stops when another build of that export is going on or has
succeeded: each build marks its export with an `osm-snapshot-<date>` artifact. The stopped
run ends without building anything, and the alerts report nothing for it. A manual build
always runs, and so does a scheduled one when GitHub's API doesn't answer.

**The second source.** When Geofabrik answers none of the snapshot step's requests (no HTTP
answer at all; a 404 means a date isn't ready, and the run fails for the alerts' re-run), the
run takes [GWDG's mirror](https://ftp5.gwdg.de/pub/misc/openstreetmap/download.geofabrik.de/)
of Geofabrik's Europe export, which carries Geofabrik's own dated file and its MD5. So does
a country download that fails, stalls or times out partway, when the mirror's MD5 file names the
same dated export (Norway's stopped at 1.01 of 1.38 GB on 2026-11-23); the countries already
downloaded are dropped, since one run never mixes the two. The
mirror holds Europe alone, so the snapshot job downloads it instead (up to 185 minutes, the same
resumable transfer as the geometry job), checks the published MD5, and clips the four
countries from it in one pass (`osmium extract --strategy complete_ways`, the polygons in
`data/`), keeping the export's replication timestamp in each country's header. The country
jobs build from those artifacts, as on Geofabrik's path, and the geometry job takes its
Europe export from the mirror too. The run's summary says which source it used, and each
manifest's `source` names the mirrored export it was clipped from, with the tool
(`clipped`) and the polygon (`coverage`), so a mirrored release is never mistaken for
Geofabrik's own: the clipped countries differ slightly from Geofabrik's at the borders. A build mixing the two sources'
countries is refused. The Europe export is the same file from either place, so when Geofabrik
doesn't answer the geometry job's runner, or its transfer stops, and the mirror's MD5 file names
the same dated export, the geometry job takes the mirror's copy, going on from where Geofabrik's
transfer stopped (the MD5 covers both parts), and its manifest names the mirror. The mirror keeps only the newest export, so a build that runs past its nightly
update (about 23:50 UTC) fails at the geometry job's epoch check rather than mixing two
dates. The polygons are copies of Geofabrik's of 2026-11-23, updated by hand when Geofabrik
changes a country's extent (a test pins each one's SHA-256); each manifest records the
polygon's path and SHA-256.

The geometry job then completes the area roots from the same dated Europe export (350
minutes, a 185-minute download step). The 35 GB export has taken from 42 minutes to over 2
hours, so a transfer that stops, or stays under 1 MB/s for 5 minutes, goes on from where it
stopped on a new connection, for up to 3 hours. Four tries in a row that add no bytes end
it, so a refused runner still fails soon and is re-run. The bundle job joins the four countries, checks
every overlapping original object, and reads every country's sample roads from the combined
release. **geometry-candidate**, with an earlier build's run ID in **release**, reuses its
verified country artifacts and builds only the geometry.

## Upload

With `OSM_UPLOAD_ENABLED=true`, a successful weekly or manual build uploads its bundle:

1. Retention runs first (below), and the 80 GiB budget must hold the incoming bytes.
2. The files go into a unique `.upload-<release>-<hex>/` folder with an ownership record
   (`_upload.json`), are read back over SFTP to check every file's SHA-256, and the folder is
   renamed to `releases/<release>/`.
3. The public manifest and bytes at each archive's start, middle and end (and 2 and 4 GiB
   offsets where they exist) are read over HTTPS, with and without browser-like
   `Accept-Encoding`: 206, `Content-Range`, length, CORS, MIME and immutable caching, and no HTTP
   compression of a Range. The manifest may come gzipped.
4. `candidates/current.json` is replaced, atomically, with the release's manifest. The live
   `current.json` is not touched, and the ownership record stays until promotion.

**Shared files.** With the repository variable `OSM_SHARED_FILES` set to `true`, every file goes in
`files/`, named by its SHA-256 and its suffix, and `releases/<release>/` holds only the manifest, whose
URLs name those files. A file `files/` already holds at its size isn't sent again; a file that is sent
is hashed in full in the staging folder before it moves to `files/`. A file that doesn't change keeps
its URL from release to release. Turn it on only once Polku's promotion is pinned to a commit that
reads this layout: older code refuses such a candidate and changes nothing.

**Cells.** With `OSM_CELLS` set to `true` (it shares the files too), the upload cuts each archive into
cells of at most 1 MiB and writes their index, `<name>.cells.json`, beside the archive. The index goes
up in the archive's place, and a cell goes to `files/` only when `files/` doesn't hold it yet: about a
quarter of the bytes in a week (measured 2–8 Nov 2026). The cells go 4 at once over the connection's
channels, or 32 at once to R2, in batches of 64. The cut takes some 15 minutes, and the first upload of cells sends every cell
once; if it runs out of time, **resume-existing** goes on. Turn it on
only once Polku's reader reads cells and its promotion is pinned to a commit that does: older readers
don't accept the format.

A connection that drops part way reconnects after 30 s, then 60 s, 120 s, 240 s and 300 s, and the
upload goes on from its staging folder: a file already moved to `files/` isn't sent again. A host that
refuses a connection is tried again the same way; a refused login isn't. A sixth drop stops the run.
The host closes a connection left idle: going on, the upload cuts each archive again and passes the cells
`files/` holds for up to an hour without sending. So an SSH keepalive goes every minute, and an SFTP
request at least as often while it cuts. A request the host hasn't answered in 5 minutes counts as a drop.

An interrupted upload is never started again from nothing. **inspect-existing**, with the
build's run ID in **release**, reports the staged files' sizes without changing the host.
**resume-existing** then reuses the release if it was already renamed, or exactly one
matching staging folder: complete files aren't sent again, partial ones are compared with
the artifact before only their missing end is sent, and every file still passes the full
SHA-256 check. **upload-existing** uploads a verified build's bundle again. All three need a
completed `main` build of this repository whose bundle passed, and its unexpired
`nordic-osm-release` artifact.

## Promotion, in Polku

Polku's `osm-promote.yml` runs weekly, in jobs that keep Polku's code and the publishing
credentials apart:

1. **check** (Polku's checkout and this repository's at a pinned commit, no credentials):
   reads `candidates/current.json` (`publish.py candidate`). A candidate built after the live
   release is checked in Polku's app in a browser, reading the candidate's own manifest where
   it lies on the host (`preview.py --manifest`): `tools/smoke.py osmdata` and
   `measure_browser.py --country all`. Without one, the live release is checked instead.
2. **promote** (only this repository's checkout at the pin, no GitHub token, Polku's
   `osm-data-production` environment limited to `main`):

   ```sh
   python tools/osm_data/publish.py promote RELEASE --sha256 SHA --directory osm-promote
   ```

   It requires the manifest bytes Polku checked (by SHA-256), still named in
   `candidates/current.json` (an upload removes a release that is neither the candidate nor
   live), every file at its size (in the release's folder or in `files/`) and nothing else in
   the folder, a release built after the live one, and that live geometry isn't dropped. It
   checks the public Range reads again, writes a pending receipt naming the true predecessor,
   renames a temporary pointer over `current.json`, reads it back (again for up to 240 s while
   the host answers as before), checks the release over HTTPS, and restores the predecessor if
   that fails. The predecessor is saved for rollback. A rerun after promotion only finishes the
   receipt.
3. **live** (Polku's checkout, no credentials): `health.py osm-health --release-dir osm-promote`
   requires the promoted release to be live and runs Polku's browser checks against `POLKU_URL`, a
   server of Polku's checkout (polkumap.com publishes the app bundled, without the modules they import).
4. **rollback**, only when the live check failed (only this repository's checkout, the
   environment): `publish.py rollback --manifest <the saved predecessor> --expected-current
   RELEASE` finds the predecessor's every file at its size over SFTP and reads its manifest and
   samples over HTTPS, then switches the pointer back, unless another release has gone live
   meanwhile. Its files were hashed in full when they went up, and a rollback must finish while
   the map is broken. The run stays failed.

Rollback by hand runs the same way, to the saved predecessor. The pin moves only through a Polku PR;
when the contract changes, the PR here comes first, and Polku's PR moves the pin together with
its reader.

## Monitoring

**check**, daily at 07:17 UTC and by hand, needs only Python's standard library: the live
source at most 14 days old, the pointer equal to its immutable manifest, `current.json`
revalidated (never immutable or fresh without revalidation), and Range reads of every
archive (of a dataset in cells: its index and its first, middle and last cells). Polku's
weekly job checks the live release in a browser: 16 places in a desktop and an emulated phone
profile, with Overpass forbidden, every archive of the manifest read, and
six lake and park cases when the release has area geometry.

`osm-data-alerts.yml` handles only this repository's scheduled and manual runs on `main`. It
opens an owner-assigned `watch` issue for a failed build, upload or check, updates it on
repeated failure, and closes it on the matching recovery. A build that didn't upload isn't a
recovery. **failure-test** and **recovery-test** prove the inbox path.

GitHub turns off a public repository's scheduled workflows after 60 days without activity in
it. Polku's weekly check fails once the live data is over 14 days old, so a stopped build
can't go unnoticed for long; re-enable the workflows here when it happens.

## Running the jobs

Learned from the first runs, 2026-11-22 to 24:

- **Schedules start late.** GitHub started this repository's scheduled runs 8 to 12 hours after
  their time. A late build stops when another build has its export (#22). A step that must be
  done by a time is dispatched by hand.
- **Re-runs are spaced:** 30 minutes, 1 hour, then 2 hours (#17). A source that refuses is asked
  again later, never at once.
- **A fallback is chosen per transfer.** A request that gets no answer, and one that answers and
  then stalls, both switch to the mirror (#18 to #21). The mirror's clip isn't Geofabrik's extract
  (#36).
- **A time limit is measured for its own job.** A limit copied from another job ran out where the
  job reads every file (Polku's routing promotion, 1,142 reads).
- **The host's cost is per file, not per byte:** about 1.5 s a file over one channel, so many small
  files, and every upload's cells, go over several channels (#38).
- **A connection can drop mid-run:** one reset after 4 hours and 6,752 cells ended a terrain upload.
  The upload now reconnects and goes on.
- **The host closes an idle connection:** a resume that passed 40 minutes of cells already sent without a
  request met it closed, again after each reconnect. A request now goes at least once a minute.
- **Retention reads the live pointer once per 256 shared files,** not before each: that took 1.5 s a file, and
  an upload with some 9,000 to remove reached its 350 minutes before it sent anything (2026-12-07).
- **One job writes to the host at a time** where it can. Downloads from it slow down and time out
  while uploads run (#40).

## Retention

Before an upload, `maintenance.py` removes only files it owns. It keeps the live release, its
saved predecessor (for rollback) and the candidate. An upload keeps the candidate it replaces
until `candidates/current.json` names the new one, then removes it. `files/` is the publisher's own: a
file there goes once nothing that stays names it, neither a release (directly, or through a cell
index), a stopped upload's staging nor the upload under way. They all stay while a release that stays
has no manifest; a corrupt manifest, a missing index, or any other name in `files/`, stops retention.
A stopped upload's staging may hold a cell on its way, named by its SHA-256; it goes with the
staging. Interrupted staging is kept 7 days.
Unmarked releases and unknown files are never deleted. Receipts live in
`maintenance/`. The whole deletion plan must validate before anything is removed; unsafe
paths, symlinks, unexpected files, a changed pointer or corrupt ownership records stop it,
and an interrupted deletion keeps its manifest until last. The 80 GiB budget counts the whole
directory, `candidates/` included. **inspect-retention** prints the plan without changing
anything.

## The host

The data is served from `https://ducksoft.fi/polku-osm/`, `https://ducksoft.fi/polku-routing/`, `https://ducksoft.fi/polku-mml/`,
`https://ducksoft.fi/polku-digiroad/`, `https://ducksoft.fi/polku-terrain/`, `https://ducksoft.fi/polku-basemap/`,
`https://ducksoft.fi/polku-lipas/`, `https://ducksoft.fi/polku-forest/` and `https://ducksoft.fi/polku-water/`.
Each folder has its own `.htaccess`: [`hosting.htaccess`](../tools/osm_data/hosting.htaccess),
installed by hand, [`routing.htaccess`](../tools/osm_data/routing.htaccess) (Routing data,
above), [`mml.htaccess`](../tools/osm_data/mml.htaccess) in `polku-mml/` (NLS background map, below) and a copy of
`hosting.htaccess` in `polku-digiroad/` (Digiroad, below), `polku-terrain/` (Terrain, below), `polku-basemap/` (Base map, below), `polku-lipas/` (LIPAS, below), `polku-forest/` (Forest kind, below) and `polku-water/` (Water tiles, below). They turn off listing and HTTP compression, set the MIME types, allow read-only CORS with
the Range headers exposed, cache releases as immutable and make `current.json` revalidate, which
also covers `candidates/current.json`.

**test-host** writes tiny files into a unique `host-test-*` folder and checks upload, readback,
renames, public Range, CORS and caching, and the retention rules, then removes the folder. It also
says how long a file asked for while missing keeps answering 404 after it is written, and how long a
removed file keeps answering (`seconds_until_public`): a pointer is read again for up to 240 s
(`publish.settle`) before it counts as wrong.
**test-r2** does the same on Cloudflare R2. The publisher writes there (`r2.py`) when `OSM_PUBLIC_URL`
is the same as `R2_PUBLIC_URL`, as it is in the jobs of the products on R2 (R2, below). It reads the variables `R2_PUBLIC_URL` and
`R2_BUCKET` and the secrets `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`. R2 needs no
`.htaccess`: each object is stored with its type and caching, and CORS, with the same exposed headers, is
the bucket's own setting.
**verify-access** checks the login, listing and the public pointer without writing.

The jobs that use the host read the `osm-data-production` environment, limited to `main`, by the
secret names in `.github/workflows/`. `OSM_PUBLIC_URL` and `OSM_UPLOAD_ENABLED` must be repository
variables, since job conditions read them; `OSM_UPLOAD_ENABLED` set to `true` makes every
successful build upload. The host's login and host key are documented in Polku's repository.

The host sees which release and roughly which area a browser reads, through its byte
ranges; keep its access logs as short as its operation allows.

### R2

**Which products are on R2:** the repository variable `R2_PRODUCTS`, a JSON list such as `["digiroad","lipas"]`, of
`osm`, `routing`, `mml`, `terrain`, `search`, `digiroad`, `lipas`, `forest` and `water`. Every step that reads or writes a
product's copy then uses `R2_PUBLIC_URL`; `nls-surface.yml` reads the NLS copy, so it follows `mml`. Without the
variable, all of them use the SFTP host. `R2_PUBLIC_URL` must be a repository variable too: jobs outside the
`osm-data-production` environment read it. A product listed while `R2_PUBLIC_URL` isn't set has no address, and its jobs
fail rather than use the other host. The base map and every **install-hosting** stay on the SFTP host, so
`OSM_PUBLIC_URL` stays set; the daily checks' conditions read it too.

**Polku copy to R2** (`r2-copy.yml`), by hand, copies a product's folder from the SFTP host to R2 (`copy_to_r2.py`):

- Start it when no run of the product is running or waiting. It shares their concurrency group, where GitHub cancels a
  waiting run when a newer one joins.
- A run lasts up to 350 minutes. One that stops or runs out of time is started again and goes on. A later run sends only
  what's new, so it's also how R2 catches up after an update.
- Each file is read whole and checked by its SHA-256 (its name, or its release's manifest) before it's sent, so a file R2
  holds at its size isn't sent again. A manifest is checked by its record in `maintenance/` and the pointer that names it.
  A damaged file stops the run before the pointers. Manifests and the records in `maintenance/` are compared by their
  bytes.
- If a promotion changes the host meanwhile, it goes round again. Each pointer is written last, and only once R2 has
  every file its release names.
- What the host no longer holds, such as a release its retention removed, is then removed from R2 too: R2 ends with the
  host's own files. Staging folders and `.htaccess` aren't copied. A run stopped while it writes a pointer can leave a
  small `current.*.tmp` behind.
- It refuses a product that `R2_PRODUCTS` lists: R2 has the newer release then.

## Routing data

`routing-data.yml` copies brouter.de's routing data (`segments4/`, 5°×5° `.rd5` squares) weekly, checks it and
publishes it at `https://ducksoft.fi/polku-routing/` with a manifest. It keeps to brouter.de's terms
([abrensch/brouter#1011](https://github.com/abrensch/brouter/issues/1011)): one initial download, then syncs by its
change files, one file at a time and at most 16 Mbit/s.

- **initial**, by hand: downloads the squares there is no copy of yet.
- **update**, Wednesdays 05:43 UTC: applies brouter.de's change file to each square with BRouter 1.7.10's own code
  (`Rd5.java`, the release jar pinned by SHA-256) and checks it. A square without one is downloaded whole at most
  every 90 days. After a failed Wednesday, run **update** by hand within two days, while the change files last.
- **check**, daily at 07:43 UTC: the candidate, and `current.json` once there is one.
- **install-hosting**, once: puts [`routing.htaccess`](../tools/osm_data/routing.htaccess) into `polku-routing/`.

A candidate goes live only when Polku promotes it: `routing.py candidate` names the candidate built after the live
release, `promote` gives `polku-routing/current.json` the manifest's same bytes once every square and change file is on
the host at its size, and `restore` puts the replaced pointer back. Its pointers hold the manifests' own bytes, so it
keeps these three commands of its own beside `publish.py`'s.

Each square that changed also gets the mirror's change file from the previous release's square: brouter.de's own, or
one made with the same jar and checked by applying it. One that fails its check is left out, so a reader fetches that
square whole, and the run's report names the square (`unmade`). Each square and change file goes in `polku-routing/files/`,
named by its SHA-256, and is read back with it before the release is named in `candidates/current.json`. A square the
folder already holds (one that didn't change) isn't sent again, and a stopped run goes on from where it stopped.
Releases other than the candidate and the live one are removed, then the files neither of them names. A failed update
or check opens a `watch` issue. The manifest is in [tools/osm_data/README.md](../tools/osm_data/README.md#routing-data).

## Turn files

`turns-data.yml` makes the files Polku's routing server finds long routes in Finland with, from each routing release, and
keeps them on R2 at `https://data.polkumap.com/polku-turns/` (R2 only). It runs after every run of `routing-data.yml`, the
daily check too, so a failed build is tried again the next day.

- **wanted**: does the routing candidate have turn files from this engine? Another engine or route style makes them again.
- **build**: downloads the region's squares and checks them, builds the files, reads them back, works out the test
  routes with BRouter 1.7.10's release jar, kept to the same region, and compares. A route dearer than BRouter's, or fewer than 9 of 10 compared,
  fails it. The files are packed with xz. The run's summary has each step's time and largest memory, the sizes and the
  disk used. Finland on 2026-12-16: an hour, 11.7 GB of memory, 10.8 GB of disk, 8.0 GB of files, 2.85 GB packed.
- **publish**: uploads each file and reads it back whole, then writes the release's `current.json`. Then it removes the
  releases other than the live routing release's and the candidate's, and the files neither names. While the live one
  has no turn files, the newest older ones stay.

A failed update leaves the files as they are and opens a `watch` issue. Pull requests run unit tests without
access to the generator. To check a single square on `main`, select `verify_only` in the manual run. It skips both
artifact upload and publication.

[`tools/turns_engine`](../tools/turns_engine) contains the encrypted generator and its inputs. Keep the licence
beside it. The build job uses a dedicated environment restricted to the `main` branch. The decrypted copy stays
in the runner's temporary folder and is removed before upload. The digest covers the checked-in folder only.
See the [manifest](../tools/osm_data/README.md#turn-files).

## Timetables

`transit-data.yml` makes Finland's bus and tram timetables every day at 06:13 UTC and keeps them on R2 in
`polku-transit/` (R2 only).

- **build**: downloads the publishers' packages (one at a time from each host, three tries, 15 minutes at most), reads and
  joins them, packs them, and compares every departure with the packages (`transit_check.py`). A publisher with a difference
  keeps its last timetable, and the release is built and compared again; one difference then stops it. So does
  a release where over 0.5 % of the departures are there from two packages: then the joining is at fault, not a publisher.
  The run's summary has the numbers. On 2026-12-26: 67,495 stops with departures, 168.5 million departures (0.22 % of them
  from two packages), 1.1 MB for the country.
- **publish**: uploads the release, reads each file back whole, and makes it live. The seven newest releases stay.

**A publisher whose package doesn't come or can't be read** keeps its last timetable, with its date, and so does an
agency left with under half of the departures it had for the next two weeks; that one is believed after seven days. A line
that another agency of the same package has now isn't kept: a new name, or a new operator. A package with no departures at
all is never believed. Once a timetable is over three days old, or a source has none, the run fails after publishing, and
opens a `watch` issue. The first build ever needs every package.

**Back to an earlier release:** run the workflow with its name in **live**, such as `20270113T061500Z`:

```sh
gh workflow run transit-data.yml -f live=20270113T061500Z
```

The next day's build goes on from there. On a pull request the whole country is built and compared, and nothing uploaded.
The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#timetables).

## Official routes

`official-routes.yml` makes the official routes of New Zealand and of the island of Ireland every Saturday at 05:37 UTC and
keeps them on R2 in `polku-official-routes/` (R2 only). They come from seven public layers of the Department of
Conservation, Sport Ireland and Outdoor Recreation NI.

- **build**: reads each layer whole, one request at a time, puts the routes in one shape, packs them, and compares every
  route with what its layer gave (`official_check.py`). On 2027-01-02: 1,658 routes and 262 kB for New Zealand, 1,873 and
  422 kB for Ireland. The run's summary has the numbers, and lists what was left out and why, the routes that are gone
  since the live release, and the notices that no longer hold.
- **publish**: uploads the release, reads each file back whole, and makes it live. The seven newest releases stay.

**What stops a release:** a layer that doesn't answer twice, five minutes apart, or has clearly fewer features than usual
(`SOURCES`); a kind of trail or a difficulty that `official.py` doesn't know; two routes with one number; over 200 routes
without a name in New Zealand, whose names come from layers that DOC no longer keeps up; or one difference in the comparison.
The live release then stays, and a `watch` issue opens.

**Back to an earlier release:** run the workflow with its name in **live**, such as `20270109T053700Z`:

```sh
gh workflow run official-routes.yml -f live=20270109T053700Z
```

The next Saturday's build goes on from there. On a pull request both regions are built and compared, and nothing uploaded.
The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#official-routes).

## Licensing

Each release carries OSM's attribution and the ODbL link in `LICENSE.txt`, the manifest and
the archives' metadata. Geofabrik is recorded as the extract provider. The routing manifest carries OSM's
attribution, BRouter's, Sonny's (CC BY 4.0, https://sonny.4lima.de) and CIAT's citation for SRTM south of 60°N;
the turn files' manifest carries the same. The timetables name each package's publisher and its operators in their pages. The official routes are under CC BY 4.0
("Crown Copyright: Department of Conservation Te Papa Atawhai" and the year; "Sport Ireland") and the Open Government Licence
("Contains Outdoor Recreation Northern Ireland data"); whoever shows them gives these credits and says that the lines are
simplified and from which day they are (`made` in each page). The `nls` product carries NLS's credit and CC BY 4.0 (NLS surface, below).

## NLS background map

`mml-data.yml`, by hand, copies the National Land Survey's (MML) background-map vector tiles (`taustakartta` v21,
zooms 11–14 over 19.0–31.6°E and 59.3–70.1°N: 892,856 tiles) into one PMTiles archive a zoom, and uploads them in
cells as a candidate to `https://ducksoft.fi/polku-mml/`. The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#nls-background-map).
By default a run is an **update** from the live release. It asks for every tile with `If-Modified-Since`, using the
date in the live `tiles.tsv.gz`, and takes the tiles MML answers 304 for from the live release's cells (or the first
copy's one archive), checked against their SHA-256. A stalled or cut-short download goes on from where it
stopped for as long as it gets further. Six tries in a row without a byte more, up to about 18 minutes with their
waits and timeouts, fail it. Since cells depend only on their tiles, the upload sends only the
cells whose tiles changed. MML's tiles change daily, a few thousand a day at zoom 14. About a quarter of the first
copy's dates are when MML drew the tile on request, not when its data changed: such a tile comes back whole and
unchanged, and its cell is sent again only if its bytes differ. MML's changed map sheets don't narrow the request:
they aren't checked with Polku's key, and a missed sheet would leave a stale tile looking current.

- **fetch** asks about 40 tiles a second over 8 keep-alive connections, with the key in the repository secret
  `MML_API_KEY`, and a User-Agent naming this repository. A 429, 5xx, timeout or answer slower than 2 s halves the
  rate, down to one a second; each 30 s without trouble raises it by one. A 404 is kept as an empty tile, and another
  4xx is recorded and not asked again. A 401 or 403, 5 minutes without a good answer, or 429s at one a second stop the
  run, and so does a hand check that doesn't find Helsinki in its tile at every zoom. It runs in up to three parts of
  5 h 20 min, each keeping its tiles in an `mml-store-<part>` artifact; a later run given the run's ID in **store**
  goes on from the newest. An update's store holds only what changed, and is tied to the live pointer's SHA-256: a
  release promoted meanwhile stops the next part and the pack, and so does the first upload in cells, which rewrites
  the first copy's pointer once. A tile the table has no date for is asked plainly, and
  a 304 to a plain request counts as trouble.
- **pack** needs an answer for every tile and reads the archive back tile for tile. `tiles.tsv.gz` keeps each tile's
  `Last-Modified`, so an update can ask again with `If-Modified-Since`.
- **upload**, only from `main`, goes through `publish.py`'s upload into `polku-mml/`, as Digiroad's: each zoom's
  archive is cut into cells, and only the cells and files `files/` lacks go up, read back with their SHA-256. The
  release is checked over HTTPS and named in `candidates/current.json`, and retention keeps the live release, its
  predecessor and the candidate. A release whose box doesn't cover the candidate's is refused. The first upload in
  cells puts the first copy's `current.json`, its manifest's own bytes, in the OSM data's form, with a receipt, so retention removes it once it is neither live nor the predecessor.
- **Promotion** is Polku's `mml-promote.yml`, run by hand, like the OSM data's. `mml.py candidate` finds a
  candidate built after the live release, over public HTTP only, and Polku's check reads it in the app. Then
  `mml.py promote` promotes it as `publish.py` does the OSM data's: every file and cell at its size, and the
  pointer it replaced saved. If the live check then fails, `mml.py restore` puts that pointer back, unless
  another release went live meanwhile.

A smaller **box** tests the whole job. A pull request that changes the job updates central Helsinki in two parts and
uploads nothing. The tiles are CC BY 4.0: "© Maanmittauslaitos, Maastotietokanta" and the month fetched, in the
manifest, the archive's metadata and `LICENSE.txt`.

## NLS surface

`nls-surface.yml`, by hand after the NLS background map's copy updates, runs `nls_surface.py` on Finland's extract
(the newest OSM build's `osm-finland-source`, or the build named in **osm**, checked against its MD5) and polku-mml's
live z14 cells, read a cell at a time and removed once read (4.7 GB). It writes the sidecar `nls-surface.tsv.gz` and
keeps it 90 days as the `nls-surface` artifact; it writes nothing to the host. Expect a few hours. The weekly build
gives Finland's builder the newest sidecar from `main`; without one it warns and the release has no `nls` product.
Run it at least every 90 days. Not before Polku's browser check reads `nls`: health requires every archive to be read, so
the first release with it couldn't be promoted. The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#nls-surface-estimates).

By hand, with polku-mml live:

```sh
OSM_PUBLIC_URL=https://ducksoft.fi/polku-osm python tools/osm_data/nls_surface.py finland.osm.pbf nls-surface.tsv.gz --work /tmp
```

The values are CC BY 4.0, credited "© Maanmittauslaitos, Maastotietokanta" and the copy's month, in the `nls`
dataset record, the archive's metadata and `LICENSE.txt`.

## Digiroad

`digiroad-data.yml`, by hand, copies four of Digiroad's layers from Väylävirasto's WFS, counted on 2026-11-23: the
roads of 800 or more vehicles a day in `dr_liikennemaara` (117,061), paved roads in `dr_paallystetty_tie`
(990,799), private roads in `tiekunnalliset_yksityistiet` (510,766) and speed limits in `dr_nopeusrajoitus`
(1,019,014). Väylävirasto's updates to them ended on 2026-09-18, when Fintraffic took Digiroad over, so the copy runs
again only when a source with newer data exists. The format is in
[tools/osm_data/README.md](../tools/osm_data/README.md#digiroad).

- **install-hosting**, once: makes `polku-digiroad/` and puts a copy of
  [`hosting.htaccess`](../tools/osm_data/hosting.htaccess) in it.
- **copy** asks the WFS for 5,000 features at a time, ordered by a unique field, with 5 s between pages, and retries a
  failed page once after 5 minutes. It fetches the private roads first, since they take longest. Each feature is
  checked as its page arrives and must come once, and each layer's count must equal the WFS's own. Each layer's
  features are written to an xz file as they arrive, as the WFS served them. The job keeps these files as an artifact
  for 7 days before it builds the tiles from them: with `fetched` set to that run's ID, a later run builds and uploads
  from them without fetching again. With `fetched` set to `live`, it saves the live release's xz files from the host,
  checked by their SHA-256, and builds from them, so the release is built again without the WFS: after a change to the
  tiles, such as the road layers' overview levels at zooms 8–10. From sample pages on 2026-11-23: about 530 pages in about 2.5 hours (a page of
  private roads takes up to 32 s to answer), about 0.4 GB of zoom-11 tiles and 0.56 GB of xz files, and at most about
  4 GB of memory for the build. The release goes up as cells through `publish.py`, as the OSM data does, with the xz
  files whole: read back with its SHA-256, checked over HTTPS and named in `candidates/current.json`. A file or cell
  the host already holds isn't sent again, and `polku-digiroad/` holds at most 5 GiB: the live release, its
  predecessor, the candidate and one being uploaded.
- **Promotion** works like the OSM data's ([Promotion, in Polku](#promotion-in-polku)), though Polku has no workflow
  for it yet: `publish.py candidate` with the folder's URL, and `promote` and `rollback` with `--folder polku-digiroad`.
  With nothing live yet, `candidate --first` names the first candidate and `promote` writes the first `current.json`. The
  predecessor it saves is then `null`, and a rollback to it, which needs `--expected-current`, removes `current.json`
  again. Uploads then skip retention until the next promotion.

The data is CC BY 4.0: "© Fintraffic / Digiroad, from Väylävirasto's open data, CC BY
4.0", in the manifest, the archives' metadata and `LICENSE.txt`, which also says what was changed.

## LIPAS

`lipas-data.yml`, weekly on Wednesdays at 04:47 UTC or by hand, copies LIPAS's routes and places of the 25
types Polku shows (its `LIPAS_TYPES`) from LIPAS's WFS, the same layers Polku reads when the copy can't answer. Counted
on 2026-11-24: 66,057 features, 56,057 of them parts of routes. Landing places (205) had none, so they aren't copied
and Polku asks LIPAS for them; a type with none stops the copy, as Digiroad's. The format is in
[tools/osm_data/README.md](../tools/osm_data/README.md#lipas).

- **install-hosting**, once: makes `polku-lipas/` and puts a copy of
  [`hosting.htaccess`](../tools/osm_data/hosting.htaccess) in it.
- **copy** asks the WFS for 5,000 features at a time with 5 s between pages, as Digiroad's copy does (`wfs.py`), and
  retries a failed page once after 5 minutes. On 2026-11-24 the fetch took 82 s for about 40 pages, the build 20 s and
  180 MB of memory: 51 MB of zoom-9 tiles and 15 MB of xz files. It goes up in cells through `publish.py`, so another
  copy sends only the cells whose tiles changed and the xz files of the types that changed, and `polku-lipas/` holds at
  most 1 GiB.
- **Promotion** is Polku's `lipas-promote.yml` (added with Polku's reader of the copy), with `publish.py candidate` on the folder's URL and `promote` and
  `rollback` with `--folder polku-lipas`, as Digiroad's.

The data is CC BY 4.0: "© LIPAS, University of Jyväskylä, CC BY 4.0", in the manifest, the archives' metadata and `LICENSE.txt`.

## Search index

`search-data.yml` builds the search index on Tuesdays at 04:17 UTC, after Photon's Finnish dump of the Sunday before.
The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#search-index).

- **install-hosting**, once: makes `polku-search/` and puts [`search.htaccess`](../tools/osm_data/search.htaccess) in
  it: `hosting.htaccess` with `.gzt` served as `application/octet-stream`, so no Content-Encoding is added.
- **update** (weekly, or by hand) downloads the newest dated dump from GraphHopper and checks its MD5, NLS's place
  names (about 80 requests of 10,000, one at a time, a second apart, with `MML_API_KEY`) and GeoNames' towns. It builds
  on the newest release on the host, the candidate or the live one, reading its files over HTTPS: a group keeps its
  files and lists what changed, so a week sends about 300 small files, 4 at once over the one SSH connection's channels
  (each costs about 1.5 s of round trips; any channel's error sends the rest one by one). The upload goes through `publish.py` with
  `OSM_SHARED_FILES=true`, as the OSM data's: read back, checked over HTTPS and named in `candidates/current.json`.
  `polku-search/` holds at most 2 GiB.
- **fresh** makes every group's files again: about 52 MB.

`search.py promote` makes a checked candidate live, as the OSM data's `publish.py promote`. The sources' terms:
ODbL for OSM's data, CC BY 4.0 for NLS's names and GeoNames' towns, all named in the manifest's `attribution` and in
`LICENSE.txt`.

## Terrain

`terrain-data.yml`, by hand about once a year, extracts Mapterhorn's terrain from its planet archive
(`https://download.mapterhorn.com/planet.pmtiles`, WebP terrarium tiles): zooms 0–12 over 4.0–31.7°E and
53.8–71.3°N, about 168,000 tiles and 7.25 GB (measured 2026-11-24). The format is in
[tools/osm_data/README.md](../tools/osm_data/README.md#terrain).

- **install-hosting**, once: makes `polku-terrain/` and puts a copy of
  [`hosting.htaccess`](../tools/osm_data/hosting.htaccess) in it.
- **copy** reads the directory leaves the box's tiles lie in, then the tiles in runs of up to 32 MiB, one request at a
  time, and retries a failed request twice after a minute (`extract.py`). The archive must keep its `Last-Modified`
  and `ETag` throughout. Each zoom is read back against what was read. The release goes up in cells through
  `publish.py`, about 16,300 of them; a cell the host holds isn't sent again, and `polku-terrain/` holds at most
  16 GiB. A run that stops before the end is dispatched again: it extracts again and sends only the cells still
  missing.
- **Promotion** is Polku's `terrain-promote.yml`, by hand: `terrain.py candidate`, then `terrain.py promote` and,
  if the live check then fails, `terrain.py restore`, as the NLS background map's.

A smaller **box** tests the whole job; a pull request that changes it extracts central Helsinki and uploads nothing.
Mapterhorn adds no licence of its own: each source's licence and credit is in `attribution.json`, Mapterhorn's own
list, copied into the release beside `LICENSE.txt`.

## Base map

`basemap-data.yml`, monthly on the 2nd at 04:43 UTC while `BASEMAP_UPLOAD_ENABLED` is `true`, or by hand, extracts
OpenFreeMap's base map from the planet archive of the build its TileJSON (`https://tiles.openfreemap.org/planet`)
names: zooms 0–14 over the terrain's box, about 2.97 million tiles and 6.23 GB, about 13,700 cells (measured
2026-11-24). The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#base-map).

- **install-hosting**, once: makes `polku-basemap/` and puts a copy of `hosting.htaccess` in it.
- **copy** extracts as the terrain's does (`extract.py`), and uploads in cells; `polku-basemap/` holds at most 20 GiB.
  OpenFreeMap's weekly builds change most of their tiles' bytes, so the copy is monthly. A run that stops before the
  end is dispatched again.
- **Promotion** is Polku's `basemap-promote.yml`: `basemap.py candidate`, `promote` and `restore`, as the terrain's.

The data is © OpenStreetMap contributors (ODbL), in OpenMapTiles' schema (CC BY 4.0), in `LICENSE.txt`.

## Forest kind

`forest-data.yml`, by hand when Syke or Copernicus publishes a new edition, builds the forest's kind for Polku #1360:
coniferous, mixed and deciduous forest at zooms 10–12: about 93,400 tiles and 0.81 GB, about 1,760 cells; the
fetches about 17 minutes at most (Norway's), the build about 23 (measured 2026-11-25). The format is in
[tools/osm_data/README.md](../tools/osm_data/README.md#forest-kind).

- **Sources:** Finland from Syke's CORINE Land Cover 2024 (20 m, anonymous download); Sweden, Norway and Estonia from
  the Copernicus Land Monitoring Service's Forest Type 2024 (10 m, 100 km squares of EPSG:3035) on the Copernicus
  Data Space's S3, with the repository secrets `CDSE_S3_ACCESS_KEY` and `CDSE_S3_SECRET_KEY`. The keys expire on the
  date set when they were made; a refused key fails the job with that said. Make new ones at
  eodata-s3keysmanager.dataspace.copernicus.eu.
- **fetch**, a job a country: the country's kinds in its source's grid, smoothed so no patch is under half a hectare.
  Forest Type has no mixed class: a pixel is mixed where neither kind has `LINE` % of the forest within `RADIUS`,
  tuned on Finland against Syke's (`forest.py tune`, printed in Finland's job).
- **build** reads the four rasters, cuts the zoom-12 tiles, makes zooms 11 and 10 from them, and measures the cells.
  **build** uploads nothing; **copy** then uploads the candidate in cells to `polku-forest/`, at most 3 GiB: a new
  edition beside the live release and its predecessor.
- **install-hosting**, once: makes `polku-forest/` and puts a copy of `hosting.htaccess` in it.
- A pull request that changes the job checks the keys and builds the border at Tornio; labelled `forest-build`, it
  runs fetch and build in full and uploads nothing.

Syke's data is CC BY 4.0; Copernicus's is free and open under the Copernicus data policy, the source named. Both are
modified, as `LICENSE.txt` says.

## Water tiles

`water-data.yml`, weekly on Friday after Thursday's promotion of the OSM data (it reads the live release), builds the paddling router's water for Polku #2005:
planes at zoom 13 (512 cells a tile, about 5 m) and a coarse level at zoom 10 over Finland, Sweden, Norway and
Estonia. The format is in [tools/osm_data/README.md](../tools/osm_data/README.md#water-tiles).

- **Sources:** OpenFreeMap's planet archive at zoom 14 (its `water`, `waterway` and `transportation` layers, read by
  Range), and the live OSM release's hazards, barriers and wetlands from `data.polkumap.com/polku-osm`; and Norway's shoals from
  Kartverket's WFS (Sjøkart - Dybdedata, CC BY 4.0). If any fails or comes short, nothing is built, and the live release
  stays.
- **build** fetches them, builds the tiles in zoom-10 blocks on every core, checks them against the grids today's
  router drew (`water.py check`, in the run's summary) and measures the cells; it uploads nothing. **copy**, and the
  weekly run, then upload the candidate in cells to `polku-water/`, at most 3 GiB: on R2 once `R2_PRODUCTS` names
  `water`, else on the SFTP host.
- **install-hosting**, once, for the SFTP host: makes `polku-water/` and puts a copy of `hosting.htaccess` in it.
- A pull request that changes the job builds and checks the recorded places; labelled `water-build`, it builds
  everything and uploads nothing.
- **The whole world**, `water-world.yml`, on the 5th of March, June, September and December and by hand: the same tiles
  for the whole world, about 8.6 GB, as the candidate in a folder of its own, `polku-water-world/`, on R2 only and at
  most 28 GiB. Its rocks, dams, rapids and reedbeds come from OpenStreetMap's weekly planet (`planet.py`), and it adds
  the zoom-11 `barriers` tiles with the names of dams, falls and locks. 20 jobs draw a part each (about 40 minutes), and
  the last one sends only the cells that changed. A build that lost a tenth of a zoom's cells or of a tag's elements
  since the live release isn't uploaded.
- When the map changes enough that a place falls under 99 %, and the tiles are right, record that place's grid again
  with Polku's `tools/water_probe.py --record` and keep only its water plane, as the fixtures do.

The data is © OpenStreetMap contributors (ODbL), with OpenFreeMap's tiles in OpenMapTiles' schema, and the `shallow`
plane is made from © Kartverket's data (CC BY 4.0), in `LICENSE.txt`.

## Lake depths

`lake-depths.yml`, by hand, builds one file of vector tiles for Polku's map: Ontario's lake depth contours (Polku #2005,
about 23 MB), its lakes in four bands of depth made from those contours (`ontario-areas`, `lake_areas.py`), Finland's lakes in four bands of depth (Polku #1293, about 13 MB), Traficom's charted contours in Finland (`finland-contours`, `charted_depths.py`, about 31 MB), or the world's sea in rough bands and
lines for zooms 0–7 (Polku #1736, `sea_depths.py`). With **upload** it goes on R2 as
`polku-lake-depths/ontario-<date>.pmtiles`, `ontario-areas-<date>.pmtiles`, `finland-<date>.pmtiles`, `traficom-<date>.pmtiles` or `world-<date>.pmtiles`. There's no pointer:
Polku's `js/config.js` names the file and its size, so taking a new one into use, or going back, is a change there.
Contains information licensed under the Open Government Licence – Ontario. Finland's lakes: © Syke, CC BY 4.0. Finland's contours: contains nautical chart data from the Finnish Transport and Communications Agency Traficom ([its licence](https://www.traficom.fi/en/transport-system/geoinformationsmaterial/use-and-licences-data)). Traficom has granted Polku permission to use its depth data for water route planning. Polku is not a substitute for an official nautical chart. The sea: GEBCO Compilation Group (2026) GEBCO 2026 Grid; EMODnet Bathymetry
Consortium (2024) EMODnet Digital Bathymetry (DTM 2024), CC BY 4.0; the shore © OpenStreetMap contributors (ODbL).
