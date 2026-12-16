#!/bin/sh
# One CycloneDX SBOM per image in the list, read from the registry with Syft. See scripts/common.sh for the
# options and exit codes every scan script shares.
set -eu
# Run from the checkout (CI) or any directory: lists, sbom/ and logs are relative to it.
# shellcheck source=scripts/common.sh
. "$(dirname "$0")/common.sh"

usage() {
  cat <<'EOF'
Usage: scripts/sbom.sh [-h] [-n] [LIST]

Writes sbom/<digest>.cdx.json for each image in LIST (default scan.txt, one
registry/repository:tag@sha256:... per line, as sync writes it). An image that
already has its SBOM, or shares a digest with one, is skipped. An image Syft
cannot read is listed in sbom/missing.txt, which the gate holds. A Helm chart has
no packages and is skipped.

  -h  this help
  -n  dry run: list what would be scanned, start no scanner

Environment:
  MIRROR_REGISTRY_USERNAME, MIRROR_REGISTRY_PASSWORD  registry login (optional)
  MIRROR_CA_BUNDLE            CA file the registry's certificate chains to
  MIRROR_REGISTRY_TLS_VERIFY  false skips TLS verification
  MIRROR_PLATFORM             platform to read (default linux/amd64)
  MIRROR_SCAN_JOBS            images at once (default 4)
  MIRROR_STAGING_DIR          disk for Syft's unpacked images (default TMPDIR)
  SYFT_BIN or SYFT_IMAGE      the Syft to run (see run_tool in scripts/common.sh)

Example, on a laptop with docker:
  printf '%s\n' docker.io/library/alpine:3.20.3@sha256:1e42bbe2508154c9126d48c2b8a75420c3544343bf86fd041fb7527e017a4b4a > scan.txt
  SYFT_IMAGE=docker.io/anchore/syft:v1.57.1-debug scripts/sbom.sh
EOF
}

options "$@"
check_settings
mkdir -p sbom

# Syft reads the registry with the account sync uses, and trusts the same CAs.
if [ -n "${MIRROR_REGISTRY_USERNAME:-}" ]; then
  export SYFT_REGISTRY_AUTH_AUTHORITY="${MIRROR_REGISTRY:-}" SYFT_REGISTRY_AUTH_USERNAME="$MIRROR_REGISTRY_USERNAME"
  export SYFT_REGISTRY_AUTH_PASSWORD="${MIRROR_REGISTRY_PASSWORD:-}"
fi
if [ -n "${MIRROR_CA_BUNDLE:-}" ]; then export SYFT_REGISTRY_CA_CERT="$MIRROR_CA_BUNDLE"; fi
if [ "${MIRROR_REGISTRY_TLS_VERIFY:-}" = false ]; then export SYFT_REGISTRY_INSECURE_SKIP_TLS_VERIFY=true; fi

# make_sbom LINE REFERENCE FILE. A rate limit (429) or dropped connection is tried again 60 s, then 120 s
# later.
make_sbom() {
  echo "sbom: $1"
  error=".scan-logs/$(basename "$3").err"
  for wait in 60 120 0; do
    # Syft creates its output at the start and exits 0 when interrupted, so only a non-empty one is kept:
    # an empty SBOM would be trusted by the next run.
    run_tool syft scan "registry:$2" --platform "${MIRROR_PLATFORM:-linux/amd64}" \
      -o "cyclonedx-json=$3.partial" 2> "$error" && [ -s "$3.partial" ] && mv "$3.partial" "$3" && return 0
    grep -qiE 'toomanyrequests|429 Too Many|TLS handshake timeout|i/o timeout|connection reset|unexpected EOF|Client.Timeout' "$error" \
      && [ "$wait" -gt 0 ] || break
    echo "rate limited or network error, trying again in ${wait} s: $1" >&2
    sleep "$wait"
  done
  rm -f "$3.partial"
  if grep -q 'application/vnd.cncf.helm' "$error"; then
    echo "chart, no packages to list: $1"
  else
    cat "$error"
    grep -F "@${1#*@}" "$LIST" >> sbom/missing.txt
  fi
}

seen=" "
while read -r line; do
  [ -n "$line" ] || continue
  name="${line%@*}"
  digest="${line#*@}"
  reference="${name%:*}@$digest"  # by digest, without the tag
  file="sbom/$(echo "$digest" | tr : -).cdx.json"
  if [ -s "$file" ]; then  # an empty one, from a run stopped before this fix, is made again
    echo "sbom: $line has $file already"
    continue
  fi
  case "$seen" in *" $digest "*) echo "sbom: $line shares its digest, one SBOM"; continue ;; esac
  seen="$seen$digest "
  if [ "$DRY_RUN" = true ]; then
    echo "would scan: $line"
  else
    start make_sbom "$line" "$reference" "$file"
  fi
done < "$LIST"
finish
