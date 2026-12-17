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

Checks the SBOM of each image in LIST (default scan.txt) with Grype and writes
sbom/<digest>.grype.json. An image with a finding at GRYPE_FAIL_ON or worse
(Grype exit 2), or one Grype could not check (any other exit), is listed in
sbom/blocked.txt by its lines in LIST. Every finding counts, whether or not a
fix exists: the only exception is an entry in .grype.yaml. Any other SBOM in
sbom/ is left alone.

Exit 3 when an image is blocked or had no SBOM (sbom/missing.txt): a warning,
and the gate holds only those. Exit 1 when there is no vulnerability database.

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
  while read -r line; do
    file="sbom/$(echo "${line#*@}" | tr : -).cdx.json"
    if [ -n "$line" ] && [ -s "$file" ]; then echo "would check: $file"; fi
  done < "$LIST"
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
  line=$(grep -F "@$2" "$LIST" | head -n 1)
  echo "grype: $line ($1)"
  code=0
  run_tool grype "sbom:$1" --fail-on "$GRYPE_FAIL_ON" -o "json=${1%.cdx.json}.grype.json" || code=$?
  case $code in
    0) return ;;
    2) echo "grype exit 2: a finding at $GRYPE_FAIL_ON or worse, held: $line" ;;
    *) echo "grype exit $code: the scan itself failed (not a finding), held: $line"
       echo "$line" >> .scan-logs/errors ;;
  esac
  grep -F "@$2" "$LIST" >> sbom/blocked.txt  # every tag at that digest
}
# Only the images in LIST: an SBOM left in sbom/ from another run is not this run's to judge.
seen=" "
while read -r line; do
  [ -n "$line" ] || continue
  digest="${line#*@}"
  case "$seen" in *" $digest "*) continue ;; esac
  seen="$seen$digest "
  file="sbom/$(echo "$digest" | tr : -).cdx.json"
  [ -s "$file" ] || continue  # no SBOM: in sbom/missing.txt, or a chart with no packages
  start grype_one "$file" "$digest"
done < "$LIST"
finish
# The reason for the exit code comes last, where a person reading the job log looks first.
held=$(($(sort -u sbom/blocked.txt | wc -l)))
echo "scan: $(($(echo "$seen" | wc -w))) image digest(s) in $LIST, $held image line(s) held"
if [ -s .scan-logs/errors ]; then
  echo "of those, Grype could not check these (held, not a finding; see each image's lines above):"
  sed 's/^/  /' .scan-logs/errors
fi
if [ -s sbom/missing.txt ]; then echo "no SBOM, held: $(($(wc -l < sbom/missing.txt))) image line(s), see sbom/missing.txt"; fi
if [ -s sbom/blocked.txt ] || [ -s sbom/missing.txt ]; then exit 3; fi
