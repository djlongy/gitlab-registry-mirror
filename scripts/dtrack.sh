#!/bin/sh
# Uploads each scanned image's SBOM to Dependency-Track, nested under a parent project for its registry
# organization. The report job runs it; it runs the same way from a checkout after scripts/sbom.sh.
set -eu
# shellcheck source=scripts/common.sh
. "$(dirname "$0")/common.sh"

usage() {
  cat <<'EOF'
Usage: scripts/dtrack.sh [-h] [-n] [LIST]

Uploads sbom/<digest>.cdx.json for each line of LIST (default scan.txt) to
Dependency-Track as project REPOSITORY (without the registry host), version
TAG@DIGEST, under a parent project named for its organization (REPOSITORY's
first path segment), which it creates when missing. An image without an SBOM
is skipped.

Exit 0 when every upload worked or DTRACK_URL is not set, 3 when an upload
failed (its SBOM is still kept in the package registry), 1 when DTRACK_URL is
set without DTRACK_API_KEY, 2 on bad usage.

  -h  this help
  -n  dry run: print each upload, send nothing

Environment:
  DTRACK_URL      Dependency-Track's API server, e.g. https://dtrack-api.example.com
  DTRACK_API_KEY  a key with BOM_UPLOAD, PROJECT_CREATION_UPLOAD and PORTFOLIO_MANAGEMENT

Example:
  DTRACK_URL=https://dtrack-api.example.com DTRACK_API_KEY=... scripts/dtrack.sh -n
EOF
}

options "$@"
if [ -z "${DTRACK_URL:-}" ]; then echo "DTRACK_URL is not set: nothing uploaded"; exit 0; fi
api=${DTRACK_URL%/}/api/v1
key=''
if [ "$DRY_RUN" = false ]; then
  if [ -z "${DTRACK_API_KEY:-}" ]; then echo "DTRACK_URL is set but DTRACK_API_KEY is not" >&2; exit 1; fi
  # curl reads the key from a 0600 file, so ps never shows it.
  key=$(mktemp)
  trap 'rm -f "$key"' EXIT
  chmod 600 "$key"
  printf 'X-Api-Key: %s\n' "$DTRACK_API_KEY" > "$key"
fi

parents='' nested='' failed=0
while read -r reference; do
  [ -n "$reference" ] || continue
  name=${reference%@*} digest=${reference#*@}
  file="sbom/$(echo "$digest" | tr : -).cdx.json"
  [ -e "$file" ] || continue  # a chart, or an image Syft could not read (sbom/missing.txt)
  repository=${name%:*} tag=${name##*:}
  repository=${repository#*/}  # without the registry host
  organization=${repository%%/*}
  if [ "$DRY_RUN" = true ]; then
    echo "would upload: $repository $tag@$digest under $organization"
    continue
  fi
  # The parent must exist before an upload names it, once per organization; 409 means it already does.
  case " $parents " in *" $organization "*) ;; *)
    parents="$parents $organization"
    code=$(curl --silent --output /dev/null --write-out '%{http_code}' --request PUT --header "@$key" \
      --header 'Content-Type: application/json' \
      --data "{\"name\": \"$organization\", \"classifier\": \"APPLICATION\"}" "$api/project") || true
    case $code in
      201 | 409) nested="$nested $organization" ;;
      *) echo "Dependency-Track parent $organization: HTTP $code, uploading without it" ;;
    esac ;;
  esac
  case " $nested " in *" $organization "*) set -- --form-string "parentName=$organization" ;; *) set -- ;; esac
  if curl "$@" --fail-with-body --silent --show-error --output /dev/null --request POST --header "@$key" \
      --form-string autoCreate=true --form-string "projectName=$repository" \
      --form-string "projectVersion=$tag@$digest" --form "bom=@$file" "$api/bom"; then
    echo "Dependency-Track: $repository $tag"
  else
    echo "Dependency-Track upload failed for $reference; its SBOM is kept in the package registry"
    failed=1
  fi
done < "$LIST"
if [ "$failed" = 1 ]; then exit 3; fi
