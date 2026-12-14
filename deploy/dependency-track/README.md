# Dependency-Track for the mirror

Dependency-Track 5.2.0 on OpenShift or plain Kubernetes, for the SBOMs the mirror pipeline's `report`
job uploads. It keeps every mirrored image's components and re-checks them against new advisories
daily, after the pipeline's own Grype gate has passed them. Kustomize, applied by hand.

## Deploy

1. **Mirror the four images.** Add them to `images.txt` (Renovate pins the digests) and let `sync`
   copy them, or copy them once by hand:

   ```text
   docker.io/dependencytrack/apiserver:5.2.0@sha256:7411c390182e6e42156ccf2ab033aa9120a1f37b7ce59e8c2da0d77ec23c0a5f mirror/dependencytrack--apiserver
   docker.io/dependencytrack/frontend:5.2.0@sha256:7e68cc134284d6206e813212cf2a20c72f438d76f2094c0f05fd5d5e14602dda mirror/dependencytrack--frontend
   docker.io/library/postgres:17-alpine@sha256:69bacad2d537e24ac7f3e54cf875c3f0c2e8a985a40db3f63d27ab777748cd67 mirror/library--postgres
   docker.io/library/python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 mirror/library--python
   ```

2. **Edit the overlay** (`overlays/openshift` or `overlays/kubernetes`): `namespace`, the `images:`
   registry, and the two hosts in `routes.yaml` or `ingress.yaml` and in `api-base-url.yaml`.
3. **Create the namespace and the Secret.** Generate both passwords; keep them in your secret store.

   ```sh
   oc new-project dependency-track        # or: kubectl create namespace dependency-track
   kubectl -n dependency-track create secret generic dependency-track \
     --from-literal=db_url='jdbc:postgresql://dependency-track-postgres:5432/dtrack?reWriteBatchedInserts=true' \
     --from-literal=db_username=dtrack \
     --from-literal=db_password="$DB_PASSWORD" \
     --from-literal=admin_password="$ADMIN_PASSWORD"
   ```

   Optional keys: `github_advisories_token` (a GitHub token with no scopes; adds GitHub Advisories)
   and `ossindex_token` (adds the OSS Index analyser).
4. **Behind a proxy**, before the first start:

   ```sh
   kubectl -n dependency-track create configmap dependency-track-proxy \
     --from-literal=DT_HTTP_PROXY_HOST=proxy.example.com \
     --from-literal=DT_HTTP_PROXY_PORT=3128 \
     --from-literal=DT_HTTP_PROXY_EXCLUSIONS=localhost,127.0.0.1,.svc,.cluster.local
   ```

5. **Apply:** `kubectl apply -k overlays/openshift`. The API server restarts once or twice while
   PostgreSQL starts, then creates its schema. The `dependency-track-configure` job waits for it.
6. **Check:** `kubectl -n dependency-track logs job/dependency-track-configure` ends with
   `Dependency-Track configured.` Log in to the UI as `admin` with `admin_password`.
7. **Connect the pipeline.** In the UI, open Administration > Access Management > Teams > Mirror CI,
   add an API key, and set it in the mirror's GitLab project as `DTRACK_API_KEY` (masked). Set
   `DTRACK_URL` to the API host, for example `https://dependency-track-api.apps.example.com`. The next
   pipeline with `MIRROR_SCAN=true` uploads each image as project `<repository>`, version
   `<tag>@<digest>`.

## Prerequisites nothing here checks

- A default StorageClass with ReadWriteOnce volumes (15 GiB: 10 for PostgreSQL, 5 for the API server).
- About 3 GiB of memory requests; the API server alone may use 5 GiB.
- Outbound HTTPS from the API server, directly or through the proxy: `nvd.nist.gov` (NVD),
  `epss.empiricalsecurity.com` (EPSS), both seen in its log; OSV's public bucket on
  `storage.googleapis.com`; and `api.github.com` when a GitHub token is set. Without them the server
  runs and reports no findings. Watch the API server log on first start for any host your proxy refuses.
- OpenShift: the default `restricted-v2` SCC is enough. Every image keeps what it writes group-0
  writable, so the random user OpenShift assigns works.

## What each part holds

| Path | What |
|---|---|
| `base/` | API server, UI, their Services and the configure job. No database |
| `components/postgres/` | One PostgreSQL 17 with a 10 GiB volume. Leave it out and point `db_url` at your own database |
| `overlays/openshift/` | Routes with edge TLS; no `runAsUser`, so restricted-v2 assigns one |
| `overlays/kubernetes/` | Ingresses; each pod runs as its image's own user (1000, 101, 70, 65534) |

## Not automated

- **Single sign-on.** Users are local until you set `DT_OIDC_*` on the API server and `OIDC_*` on the
  UI; see the Dependency-Track documentation.
- **Backups.** Back up the PostgreSQL volume, or the database you point `db_url` at.
- **The API key.** The configure job creates the team but not its key, so no key sits in a pod log.
- **Upgrades.** v5 runs its schema migrations at start. Back up first, change the two tags and digests,
  apply.

Re-run the configure job after changing a token: `kubectl -n dependency-track delete job
dependency-track-configure`, then apply again. It is safe to run any number of times.

## Tested

2026/12/14 on kind (Kubernetes 1.37) with the namespace at Pod Security `restricted`: `overlays/kubernetes`, and the
base plus PostgreSQL with every pod at a random user and group 0 as OpenShift assigns. An SBOM uploaded
with a Mirror CI key in the same `curl` call as the `report` job became a project with 98 components and
4 findings. Not yet run on OpenShift itself.
