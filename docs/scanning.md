# SBOM and vulnerability scan

Two settings decide what the scan does. Both are CI/CD variables, set on the project or when running a
pipeline.

| `MIRROR_SCAN` | `MIRROR_VULN_GATE` | What runs | What is sent |
|---|---|---|---|
| `false` (default) | `false` (default) | `sync`, `send` | Every synced image |
| `true` | `false` | `sync`, `send`, and beside them `sbom`, `scan`, `report` | Every synced image, without waiting for the scan. The scan only reports |
| any | `true` | `sync`, `sbom`, `scan`, `report`, then `send-gated` | Every synced image except those the scan blocked or could not read |

`MIRROR_VULN_GATE=true` always scans, so `MIRROR_SCAN=false` cannot switch a gate off by accident.

| Stage | Job | What it does |
|---|---|---|
| mirror | `sync` | Copies the catalog into `MIRROR_REGISTRY` and lists in `scan.txt` what it synced and no webhook has sent |
| scan | `sbom`, `scan` | A CycloneDX SBOM (Syft) and a vulnerability scan (Grype) of each image in `scan.txt`, read from `MIRROR_REGISTRY` |
| scan | `report` | Prints the summary table, keeps every SBOM and scan report, uploads SBOMs to Dependency-Track |
| send | `send` (gate off) | Needs only `sync`. Runs at the same time as the scan, so a slow or failed scan never delays or stops it |
| send | `send-gated` (gate on) | Needs `report`. Asks the low NiFi to carry every image that passed |

GitLab cannot change a job's `needs` from a variable, so the two send jobs share one template and their
rules make sure exactly one of them runs. With `MIRROR_SEND_APPROVAL=true` either one waits for a person
to press play.

Each image is downloaded from upstream once, by `sync`. Syft and NiFi both read the copy in
`MIRROR_REGISTRY`, which `sync` leaves alone when its digest already matches. Copies run one at a time:
`sync` and the send jobs share a `resource_group`, and parallel copies would only meet upstream rate
limits sooner.

## The gate

With `MIRROR_VULN_GATE=true`, an image with a finding at or above `GRYPE_FAIL_ON` (default `critical`;
`negligible`, `low`, `medium`, `high` or `critical`) is held: it stays in `MIRROR_REGISTRY` but
`send-gated` leaves it out and sends every other image. An image whose SBOM could not be made is held too.
An image is never held because of another one, and no other user should pull from `MIRROR_REGISTRY`,
since it holds images before their scan.

Every finding counts, whether or not a fixed version exists upstream: Grype reports only what the image
contains, so the image that carries the fix has no finding and passes. There is no switch to ignore
findings without a fix. The only way past the gate is an entry for one finding in `.grype.yaml`, with
its reason, through a merge request (see [Exceptions](#exceptions)).

| Outcome | `sync` | `scan` | `send` (gate off) | `send-gated` (gate on) |
|---|---|---|---|---|
| Every image passes | passed | passed | sends them all | sends them all |
| Some images blocked, or no SBOM could be made | passed | passed with warnings (exit 3) | sends them all | sends the rest, passed with warnings (exit 3), lists what it held |
| One image cannot be copied (after its retries) | passed with warnings (exit 3) | scans the rest | sends the rest | sends the rest |
| No vulnerability database, or another scan error | passed | failed | sends them all; the failed job shows nothing was scanned | does not run, nothing is sent |

A pipeline with a warning (exit 3) is a partial success: open the job and read which images it names. A
failed job is a setup problem (no database, a bad setting) and affects every image.

A shell runner can turn exit 3 into exit 1, so the job shows failed, not passed with warnings.
The global variable `FF_USE_NEW_BASH_EVAL_STRATEGY: 'true'` in `.gitlab-ci.yml` passes the real code
through. Keep it if you copy the pipeline.

A held image stays unsent, so every pipeline scans it again from its kept SBOM. It is sent once a new
digest, a newer database or an entry in `.grype.yaml` lets it pass. Merge request pipelines do not scan:
nothing is copied or sent before the merge.

To send held images anyway (an urgent image, or a finding that does not apply to you), run a new
pipeline from **Build > Pipelines > Run pipeline** with `MIRROR_VULN_GATE` set to `false`. Retrying the
held job does not help: it runs with the same variables and holds the same images. The new pipeline
sends every image the gate held, not only the one you need, and its report still lists each finding as
"sent, the gate would hold it". The variable and who ran the pipeline show on the pipeline page. For a
finding that will never apply, add it to `.grype.yaml` instead, so later pipelines pass it without a
person.

### Examples

```text
# Report only: scan everything, send everything, read the findings in report or Dependency-Track.
MIRROR_SCAN=true

# Gate: hold any image with a critical finding, fixed or not.
MIRROR_VULN_GATE=true

# Gate at high, and a person approves each send.
MIRROR_VULN_GATE=true  GRYPE_FAIL_ON=high  MIRROR_SEND_APPROVAL=true
```

## What a send means

The low side cannot see the high side. `send` records an image as sent once the low NiFi accepts the
webhook request (HTTP 2xx). That proves NiFi took the request, not that the image reached the high
registry, and nothing here asks the high side. A failed post only warns and records nothing, so the next
pipeline asks again. To send an image again, for example after the high side lost it, run the pipeline
with `MIRROR_RESEND_IMAGES` (one image per line) or `MIRROR_RESEND_ALL=true`. A resend is not scanned
again: `scan.txt` lists only images not yet sent.

## Approving the send

Set `MIRROR_SEND_APPROVAL=true` (a CI/CD variable, or when running the pipeline) and the send job becomes
a manual job. Open the `report` job's log: it lists each image with its findings by severity, `passed` or
`held`, and the CVEs behind each hold. Under it, **Highest risk** ranks every finding with a Grype risk
of 10 or more, or a known exploit (on CISA's list), one row per image and vulnerability, at most 30 rows. Risk weighs
severity by the chance of an exploit, so it is the order to read in; the gate still uses severity, which
gives the same answer tomorrow. To stop an image the gate let through, press play with the variable
`MIRROR_HOLD_IMAGES` set to its Image from that table (several separated by spaces, commas or lines): send leaves it (and its other tags at
that digest) out and ends with a warning. A name not in this send stops the job before anything is sent,
so a typo never lets an image through. Otherwise just press play. The same summary is the job artifact
`scan-summary.md`. With the gate off, `report` may still be running when send is ready: wait for it if
you want to read it first. A scheduled pipeline waits for the click too, so leave it `false` where nobody
watches.

## What is scanned

- **Which images:** `mirror.py pending --synced`, the images `sync` has put in `MIRROR_REGISTRY` and no
  webhook has sent at that digest. Two lines with the same digest get one SBOM and one scan.
- **From where:** `MIRROR_REGISTRY`, by digest (`registry:<MIRROR_REGISTRY>/team/app@sha256:...`), with
  the `MIRROR_REGISTRY_USERNAME` account and `MIRROR_CA_BUNDLE`. With `MIRROR_PLATFORM` that is the one
  platform image `sync` copied.
- **Charts:** a Helm chart holds no packages. It is left out, or `sbom` logs `chart, no packages to list`.
- **Failures:** `scan` scans every SBOM and names each image in the log. `sbom` tries an image again twice
  (60 s, then 120 s) when the registry answers with a rate limit (429) or the connection drops (TLS
  handshake timeout, i/o timeout, reset).
- **In parallel:** `sbom` and `scan` each keep `MIRROR_SCAN_JOBS` images running (default 4): the next
  image starts as soon as one finishes. Each image's log is printed whole when it ends, so lines from
  different images never mix. Raise it on a large runner, and lower it when Syft runs out of disk or memory.
- **Disk:** Syft unpacks each image under `TMPDIR`, and Grype its database. Set `MIRROR_STAGING_DIR` to a
  large disk when the runner's `/tmp` is small: both jobs then use `$MIRROR_STAGING_DIR/scan-<job id>`,
  removed after the job.

## Exceptions

`.grype.yaml` at the repository root lists findings the gate ignores. Grype reads it because `scan` runs
in the checkout. Each entry names one CVE on one package, says why, and says what removes it. Use it only
when no fixed image exists yet, never to skip a finding a newer image fixes. Remove the entry once the fix
ships: Renovate's bump makes it unnecessary, and an empty list is the normal state.

## Where the results are kept

| Where | What | How long |
|---|---|---|
| Job artifacts of `sbom`, `scan` and `report` | `sbom/sha256-<hex>.cdx.json`, `sbom/sha256-<hex>.grype.json`, `scan-summary.md` | 1 week |
| Job artifacts of `scan` | `sbom/blocked.txt` (images with a finding at `GRYPE_FAIL_ON`), `sbom/missing.txt` (no SBOM could be made). `send-gated` holds both | 1 week |
| Package registry, package `registry-mirror-sbom`, version `v1` | The same files, uploaded by `report`, held images included, named by digest. An SBOM `sync` downloaded is not uploaded again; each scan uploads its `.grype.json` again | While `sync` lists the image: main's `sync` deletes the files of digests no longer in `images.txt`, and any older per-digest version. Set **Settings > Packages and registries > Package registry cleanup policy > Number of duplicate assets to keep** to `1` to keep only the latest scan of each |

Find them under **Deploy > Package registry**. Nothing is uploaded when `scan` fails, because `report`
does not run. `sync` downloads the kept SBOM of each image it lists, so Syft does not make it again. The
version is the digest Syft read: with `MIRROR_PLATFORM`, the platform image's digest.

## Grype's vulnerability database

Each `scan` job downloads the database once, before it scans. The log shows where it came from and when it
was built (`grype db status`). Without a database the job stops:

```text
no vulnerability database from https://grype.anchore.io/databases: allow it through the proxy or host a copy
```

The source is Grype's own configuration, read from environment variables. Set them as CI/CD variables
(**Settings > CI/CD > Variables**) on the project, its group or the instance (**Admin > CI/CD >
Variables**). No YAML changes. A project variable overrides a group one, which overrides an instance one, so
an airgap group can point at its own copy while the rest keep the default.

| Variable | Default | Set it to |
|---|---|---|
| `GRYPE_DB_UPDATE_URL` | `https://grype.anchore.io/databases` | The listing URL. A URL ending in `.json` is used as is. Any other URL gets `/v6/latest.json` appended |
| `GRYPE_DB_CA_CERT` | system roots | A PEM bundle for a server with a private CA. Use a variable of type **File**, so GitLab writes the PEM to a file and passes its path. A PEM in the repository (`certs/ca-bundle.crt`) also works |
| `GRYPE_DB_MAX_ALLOWED_BUILT_AGE` | `120h` | How old a database may be. Raise it where the copy arrives days late, for example `336h` |
| `GRYPE_DB_VALIDATE_AGE` | `true` | Leave it on. `false` scans with a database of any age and gives no warning |

`scan` runs `grype db update` and stops when it fails, so `GRYPE_DB_REQUIRE_UPDATE_CHECK` changes nothing
here. Each network has one source, so there is no fallback list: set the URL that network can reach.

Choose one source:

1. **Anchore through the proxy (recommended).** Allow `grype.anchore.io` for the runners. The database
   stays current with nothing to maintain.
2. **A GitHub release mirror.** For networks that reach GitHub but not Anchore. A mirror that publishes
   each Anchore build as a GitHub release with a `listing.json` whose `path` names the uploaded archive
   asset, such as [grype-db-mirror](https://github.com/example-org/grype-db-mirror), needs no token when public:

   ```text
   GRYPE_DB_UPDATE_URL=https://github.com/example-org/grype-db-mirror/releases/latest/download/listing.json
   ```

   Grype resolves the archive next to the listing (`releases/latest/download/<archive>`). Use a listing
   whose `path` is the asset name: GitHub replaces `:` in asset names with `.`, so Anchore's own
   `latest.json` names a file the release does not have. A mirror that syncs hourly, as that one does,
   serves a new build at most about 1 hour after Anchore's daily publish (06:53 to 07:47 UTC).

   Behind an allowlist proxy, allow exactly these hosts on port 443 (`CONNECT`):

   | Host | Why |
   |---|---|
   | `github.com` | The listing and the archive URL. Both answer with a redirect |
   | `release-assets.githubusercontent.com` | Where GitHub redirects release downloads |
   | The registry in `SYFT_IMAGE` and `GRYPE_IMAGE` | The [scanner images](#scanner-images). Also allow its blob storage host if it redirects layer downloads there |

   `grype.anchore.io` is not needed: `.gitlab-ci.yml` turns off Anchore's release check (see
   [Closed networks: update checks](#closed-networks-update-checks)). Set `HTTPS_PROXY` on the runner.
   On a shell runner, podman passes the proxy variables into the scanner container by default.
3. **A copy inside a closed network.** Copy two files across, from Anchore or from the GitHub mirror,
   and serve them without authentication.
   1. On a machine that can reach the source, download the listing and the archive it names, and check
      the archive against the listing:

      ```sh
      base=https://github.com/example-org/grype-db-mirror/releases/latest/download
      curl -fsSL -o latest.json "$base/listing.json"
      archive=$(python3 -c 'import json; print(json.load(open("latest.json"))["path"])')
      curl -fsSLO "$base/$archive"
      python3 -c 'import json; print(json.load(open("latest.json"))["checksum"][7:] + "  '"$archive"'")' | sha256sum -c -
      ```

      From Anchore instead: `base=https://grype.anchore.io/databases/v6`, and download `latest.json`
      itself rather than `listing.json`.
   2. Serve both files from one directory named `v6/`. Upload the archive first and `latest.json` last,
      so the listing never names a missing archive:

      ```text
      https://files.example.internal/grype/databases/v6/latest.json
      https://files.example.internal/grype/databases/v6/vulnerability-db_v6.1.10_2026-11-01T00.24.34Z_1793514012.tar.zst
      ```

   3. Set `GRYPE_DB_UPDATE_URL=https://files.example.internal/grype/databases` (without `v6/`), plus
      `GRYPE_DB_CA_CERT` if the server uses a private CA.
   4. Refresh it daily. Grype refuses a database older than `GRYPE_DB_MAX_ALLOWED_BUILT_AGE` (120 hours by
      default). If the copy takes longer to arrive, raise that limit.
4. **A GitLab generic package fed across a one-way link.** A pipeline on the connected side publishes
   the GitHub mirror's release into a GitLab generic package, the bundle crosses, and a pipeline on the
   closed side publishes the same files into a generic package there. Point Grype at the closed side's
   `current` listing:

   ```text
   GRYPE_DB_UPDATE_URL=https://$GRYPE_DB_SCANNER_USERNAME:$GRYPE_DB_SCANNER_TOKEN@gitlab.example.internal/api/v4/projects/<id>/packages/generic/grype-db/current/latest.json
   ```

   A private project answers anonymous reads with 401, so the URL carries a deploy token with only
   `read_package_registry`. Keep both parts in masked CI variables. Grype prints the whole URL in
   `grype db status` (which `scan` runs) and at `-v`, and only GitLab's masking keeps the token out of
   the job log.

On a shell runner, `run_tool` (`scripts/common.sh`) passes every `GRYPE_` and `SYFT_` variable into the container.

## Run a stage on your machine

The `sbom` and `scan` jobs are `scripts/sbom.sh` and `scripts/scan.sh`. A job runs one of them and
nothing else, so a change to a script is tested on a laptop, not by pushing a pipeline. They take the
same CI/CD variables as environment variables, and the same options:

| Option | Meaning |
|---|---|
| `-h` | Usage, with every variable the script reads |
| `-n` | Dry run: list what would be scanned, start no scanner |
| `LIST` | The images, one `registry/repository:tag@sha256:...` per line (default `scan.txt`) |

Exit codes: 0 done, 3 some images held (a warning in CI), 1 failed, 2 bad usage. Both write to `sbom/`
in the current directory. Each tool comes from, in order: `SYFT_BIN` / `GRYPE_BIN`, `/syft` / `/grype`
(the scanner image), `SYFT_IMAGE` / `GRYPE_IMAGE` through `podman` or `docker`, then `syft` / `grype`
on `PATH`.

```sh
printf '%s\n' 'docker.io/library/alpine:3.20.3@sha256:1e42bbe2508154c9126d48c2b8a75420c3544343bf86fd041fb7527e017a4b4a' > scan.txt
SYFT_IMAGE=docker.io/anchore/syft:v1.57.1-debug scripts/sbom.sh
GRYPE_IMAGE=docker.io/anchore/grype:v0.121.3-debug scripts/scan.sh; echo "exit $?"
python3 mirror.py report scan.txt --sbom-dir sbom    # the table the report job prints
```

To scan what sync put in your registry instead, list it from the ledger first. `--all` takes every
synced image; leave it out for only those not sent yet:

```sh
. ./.env && export MIRROR_LEDGER=ledger.json    # MIRROR_REGISTRY and its login, and the ledger to read
./mirror.py login
./mirror.py pending --synced --all > scan.txt
SYFT_BIN=syft sh scripts/sbom.sh scan.txt
GRYPE_BIN=grype sh scripts/scan.sh scan.txt
./mirror.py report scan.txt --sbom-dir sbom
```

Each image's lines print when it ends; while the scripts wait, they print `still running: <image> (N min)`
every minute (`MIRROR_PROGRESS_EVERY` seconds). They unpack `MIRROR_SCAN_JOBS` images at once (default 4): on
a laptop, 1 or 2 is gentler on disk and memory. A stopped run leaves no SBOM, so the next run makes it again.

The scripts are POSIX `sh`, because the scanner images carry only busybox. CI calls them as
`sh scripts/...` since those images have no `/bin/sh`. `tests/test_scripts.py` runs both scripts with
stand-in Syft and Grype binaries.

## Closed networks: update checks

Syft and Grype each ask Anchore for a newer release of themselves on every run. Where Anchore is not
reachable the check fails and logs an error such as
`failed to fetch latest version ... toolbox-data.anchore.io ... no such host`. The scan carries on, but
the line hides real errors. `.gitlab-ci.yml` sets `GRYPE_CHECK_FOR_APP_UPDATE=false` and
`SYFT_CHECK_FOR_APP_UPDATE=false`, so nothing needs setting by hand.

These checks are separate from the database. `GRYPE_DB_AUTO_UPDATE` and `GRYPE_DB_UPDATE_URL` decide
where the database comes from. `scan` sets `GRYPE_DB_AUTO_UPDATE=false` itself after its one update.

## Runner tools

| Executor | What the runner needs | How `sbom` and `scan` run |
|---|---|---|
| docker | Pull access to `SYFT_IMAGE` and `GRYPE_IMAGE` (mirror them into a registry the runner may pull from) | The job runs inside the image and calls `/syft` or `/grype` directly |
| shell | `podman` (or `docker`), and pull access to the same two images | `run_tool` starts the image with `podman run`, mounting the job directory |
| shell, with the binaries | Syft and Grype installed. Set `SYFT_BIN=syft` and `GRYPE_BIN=grype` (or full paths) as CI/CD variables; with no podman or docker on the runner, `syft` and `grype` on `PATH` are used without them | `run_tool` calls them directly and skips podman. They run the version installed on the runner, not the one `.gitlab-ci.yml` pins |
| kubernetes (including OpenShift) | Pull access to the same two images, and an image pull secret if the registry needs a login | As docker: the job pod runs the image. Neither job needs root: Syft unpacks under `TMPDIR`, Grype keeps its database in the job directory |

The images are the default because one line in `.gitlab-ci.yml` pins each version for every runner, and
the runner host needs nothing installed. Installed binaries skip the image pull but are kept current per
host, and a Grype too old to read the v6 listing fails `grype db update` with
`no db candidates with correct version available`. Distribution packages often lag that far behind.
`sync` needs neither tool.

## Scanner images

`SYFT_IMAGE` and `GRYPE_IMAGE` name copies in your own mirror, pinned by tag and by the digest of the
amd64 image that `sync` copies, so CI does not pull them from Docker Hub. The defaults in
`.gitlab-ci.yml` use the placeholder registry `registry.example.com`: replace it there, or set both as
CI/CD variables on the project or group. Mirror the scanners like any other image, with `images.txt`
lines such as:

```text
docker.io/anchore/syft:v1.56.0-debug@sha256:56bca34e29df3269873c9c25ccf07731a7b6991aee7dbf0b33ad8a5bebd7951e mirror/anchore--syft
docker.io/anchore/grype:v0.121.1-debug@sha256:d5d8088d489f7ab723758e528427d8ea3c87fc6aeca27993df2ae265174da1c2 mirror/anchore--grype
```

A new scanner release takes two Renovate merge requests:

1. The `images.txt` merge request moves the `anchore/syft` or `anchore/grype` line. Its pipeline still
   scans with the previous scanner, because the new tag is not in the mirror yet.
2. After `sync` on main copies the new tag, the next Renovate run finds it in the mirror and moves
   `.gitlab-ci.yml`.

Renovate reads the mirror with a read-only login: `REGISTRY_HOST`, `REGISTRY_USERNAME` and
`REGISTRY_PASSWORD` on the Renovate runner project. Without it, Renovate cannot list the mirror's tags
and step 2 never happens. Set the scanner images as CI/CD variables instead and Renovate does not
move them: bump the variables by hand.

## Rescan every image

The gate scans each image once, at copy time. A vulnerability published later is found by a rescan:
every synced image in `MIRROR_REGISTRY`, sent or not, from its kept SBOM, against the current database.
It copies and sends nothing.

1. **Build > Pipeline schedules > New schedule**, for example nightly at 02:00, on the default branch.
2. Add the variable `MIRROR_RESCAN` = `true`.

A rescan runs `verify`, `sync` (which only lists the images), `sbom`, `scan` and `report`. `sbom` makes
an SBOM only for an image that has none kept, for example one synced before `MIRROR_SCAN` was turned on,
reading it from `MIRROR_REGISTRY`. An image with a finding, or whose SBOM cannot be made, does not stop
the others: `scan` ends with a warning, and `report` lists each one. The normal `sync` schedule is not
affected.

## Dependency-Track

Set the project CI variables `DTRACK_URL` (the API base, for example `https://dtrack-api.example.com`) and
`DTRACK_API_KEY` (masked, a key with `BOM_UPLOAD`, `PROJECT_CREATION_UPLOAD` and `PORTFOLIO_MANAGEMENT`). Whenever the scan runs,
`report` then also sends each scanned image's SBOM to Dependency-Track as project `<repository>` (the
`MIRROR_REGISTRY` path without its host), version `<tag>@<digest>`, under a parent project named for the
registry organization (the path's first part), which `report` creates when missing. That needs
`PORTFOLIO_MANAGEMENT` on the key as well; without it the uploads still go, unnested. A project uploaded
before the parent existed stays where it is. Dependency-Track keeps checking them
against new advisories. A failed upload only warns: the SBOM is still in the package registry, and nothing is held for it.
`scripts/dtrack.sh` does the upload, and runs the same way from a checkout after `scripts/sbom.sh`:
`DTRACK_URL=... DTRACK_API_KEY=... sh scripts/dtrack.sh scan.txt` (`-n` lists the uploads and sends nothing).

No Dependency-Track yet: [dependency-track-deploy](https://github.com/djlongy/dependency-track-deploy) runs one on
OpenShift or Kubernetes, behind a proxy if needed, and creates the team whose API key this upload uses.

Behind a proxy, put the Dependency-Track host in `NO_PROXY` when it is inside the network, as with
`MIRROR_REGISTRY`. Dependency-Track itself needs outbound access to its vulnerability sources (NVD, OSV,
GitHub Advisories) to find anything: give its server the same proxy, or it reports no findings.
