#!/bin/sh
# Grype checks each SBOM sbom.sh wrote and lists the images to hold. See scripts/common.sh for the options
# and exit codes every scan script shares.
set -eu
# Run from the checkout (CI) or any directory: lists, sbom/ and logs are relative to it.
# shellcheck source=scripts/common.sh
. "$(dirname "$0")/common.sh"

usage() {
  cat <<'EOF'
Usage: scripts/scan.sh [-h] [-n] [LIST]

Checks every sbom/*.cdx.json with Grype and writes sbom/<digest>.grype.json.
Each image with a finding at GRYPE_FAIL_ON or worse is listed in
sbom/blocked.txt, by its line in LIST (default scan.txt). Every finding counts,
whether or not a fix exists: the only exception is an entry in .grype.yaml.

Exit 3 when an image is blocked or had no SBOM (sbom/missing.txt): a warning,
and the gate holds only those. Exit 1 when there is no vulnerability database
or a blocked SBOM has no line in LIST.

  -h  this help
  -n  dry run: list the SBOMs that would be checked, download nothing

Environment:
  GRYPE_FAIL_ON          negligible, low, medium, high or critical (default critical)
  GRYPE_DB_UPDATE_URL    where the database comes from (default Anchore's)
  MIRROR_SCAN_JOBS       SBOMs at once (default 4)
  GRYPE_BIN or GRYPE_IMAGE  the Grype to run (see run_tool in scripts/common.sh)

Example, after scripts/sbom.sh:
  GRYPE_IMAGE=docker.io/anchore/grype:v0.121.3-debug scripts/scan.sh
EOF
}

options "$@"
check_settings
export GRYPE_FAIL_ON="${GRYPE_FAIL_ON:-critical}"

# Grype reads these from the environment, and each drops findings from the gate, so a pipeline variable
# cannot weaken it.
for name in GRYPE_ONLY_FIXED GRYPE_ONLY_NOTFIXED GRYPE_IGNORE_WONTFIX GRYPE_CONFIG GRYPE_EXCLUDE GRYPE_VEX_DOCUMENTS; do
  if env | grep -q "^$name="; then
    echo "$name is ignored: every finding counts, see docs/scanning.md"
    unset "$name"
  fi
done

if [ "$DRY_RUN" = true ]; then
  for file in sbom/*.cdx.json; do
    [ -e "$file" ] && echo "would check: $file"
  done
  exit 0
fi

# One database download for every SBOM, and a clear stop when it cannot be had.
if ! run_tool grype db update; then
  echo "no vulnerability database from ${GRYPE_DB_UPDATE_URL:-https://grype.anchore.io/databases}:" \
    "allow it through the proxy or host a copy, see docs/scanning.md"
  exit 1
fi
run_tool grype db status
export GRYPE_DB_AUTO_UPDATE=false

mkdir -p sbom
: > sbom/blocked.txt
grype_one() {  # FILE DIGEST
  echo "grype: $(grep -F "@$2" "$LIST" | head -n 1) ($1)"
  run_tool grype "sbom:$1" --fail-on "$GRYPE_FAIL_ON" -o "json=${1%.cdx.json}.grype.json" && return
  # The gate holds by digest, so a blocked SBOM with no line in LIST must stop everything.
  grep -F "@$2" "$LIST" >> sbom/blocked.txt || {
    echo "no line in $LIST for $1"
    echo "$1" >> .scan-logs/unmapped
  }
}
for file in sbom/*.cdx.json; do
  [ -e "$file" ] || continue
  start grype_one "$file" "$(basename "$file" .cdx.json | sed 's/-/:/')"
done
finish
if [ -e .scan-logs/unmapped ]; then exit 1; fi
if [ -s sbom/blocked.txt ] || [ -s sbom/missing.txt ]; then exit 3; fi
