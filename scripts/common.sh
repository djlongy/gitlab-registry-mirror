# shellcheck shell=sh
# Shared by the scan scripts: sourced, never run. POSIX sh, because the Syft and Grype images carry only
# busybox sh.

# Every script takes the same options. Its settings are environment variables, the same names CI sets.
#   -h  print the script's usage and exit
#   -n  dry run: print what would be scanned, start no scanner
# Exit codes: 0 done, 1 failed (a setting, the database, a tool), 2 bad usage, 3 partial (images held).
# shellcheck disable=SC2034  # DRY_RUN and LIST are read by the script that sources this file
options() {  # "$@" of the script; sets DRY_RUN and LIST
  DRY_RUN=false
  while getopts hn option; do
    case $option in
      h) usage; exit 0 ;;
      n) DRY_RUN=true ;;
      *) usage >&2; exit 2 ;;
    esac
  done
  shift $((OPTIND - 1))
  if [ "$#" -gt 1 ]; then usage >&2; exit 2; fi
  LIST=${1:-scan.txt}
  if [ ! -r "$LIST" ]; then echo "no list of images to scan: $LIST (sync writes scan.txt)" >&2; exit 2; fi
  if ! grep -q . "$LIST"; then echo "$LIST is empty: nothing to scan" >&2; fi
}

# Checked before any scan starts, so a bad setting fails at once instead of after the first image.
check_settings() {
  case "${MIRROR_SCAN_JOBS:-4}" in
    '' | *[!0-9]* | 0*) echo "MIRROR_SCAN_JOBS must be a whole number above 0, not '$MIRROR_SCAN_JOBS'" >&2; exit 1 ;;
    *) ;;
  esac
  case "${MIRROR_PROGRESS_EVERY:-60}" in
    '' | *[!0-9]* | 0*) echo "MIRROR_PROGRESS_EVERY must be a whole number of seconds above 0, not '$MIRROR_PROGRESS_EVERY'" >&2; exit 1 ;;
    *) ;;
  esac
  case "${GRYPE_FAIL_ON:-critical}" in
    negligible | low | medium | high | critical) ;;
    *) echo "GRYPE_FAIL_ON must be negligible, low, medium, high or critical, not '$GRYPE_FAIL_ON'" >&2; exit 1 ;;
  esac
  export GRYPE_DB_CACHE_DIR="${GRYPE_DB_CACHE_DIR:-$PWD/.grype-db}"
  # Syft unpacks each image under TMPDIR, Grype its database: a disk of its own with MIRROR_STAGING_DIR.
  if [ -n "${MIRROR_STAGING_DIR:-}" ]; then
    export TMPDIR="$MIRROR_STAGING_DIR/scan-${CI_JOB_ID:-$$}"
    mkdir -p "$TMPDIR"
  fi
  # A run starts with no logs left from an earlier one: a stale .log would hold a worker slot for ever.
  rm -rf .scan-logs
  mkdir -p .scan-logs
}

# run_tool syft|grype ARGS: the tool from, in order,
#   1. SYFT_BIN or GRYPE_BIN: a path, or a name on PATH (SYFT_BIN=syft), on a runner with them installed
#   2. /syft or /grype: inside the scanner image, as a docker executor runs the job
#   3. SYFT_IMAGE or GRYPE_IMAGE through podman or docker: a shell executor, or a laptop
#   4. syft or grype on PATH, when there is no podman or docker
# Only 2 and 3 run the version .gitlab-ci.yml pins. The container gets every GRYPE_ and SYFT_ variable,
# the working directory, and for Syft only the registry login file, read-only.
run_tool() {
  tool=$1
  shift
  case $tool in
    syft) binary=${SYFT_BIN:-} image=${SYFT_IMAGE:-} ;;
    grype) binary=${GRYPE_BIN:-} image=${GRYPE_IMAGE:-} ;;
    *) echo "run_tool: no tool $tool" >&2; return 1 ;;
  esac
  if [ -z "$binary" ] && [ -x "/$tool" ]; then binary=/$tool; fi
  if [ -n "$binary" ]; then
    "$binary" "$@"
    return
  fi
  engine=$(command -v podman || command -v docker) || {
    if command -v "$tool" > /dev/null; then
      "$tool" "$@"
      return
    fi
    echo "no $(echo "$tool" | tr '[:lower:]' '[:upper:]')_BIN, /$tool, podman, docker or $tool on PATH to run $tool" >&2
    return 1
  }
  if [ -z "$image" ]; then echo "$(echo "$tool" | tr '[:lower:]' '[:upper:]')_IMAGE is not set" >&2; return 1; fi
  login="${REGISTRY_AUTH_FILE:-$HOME/.config/containers/auth.json}"
  if [ "$tool" = syft ] && [ -r "$login" ]; then
    set -- -v "$login:/run/registry-login/config.json:ro" -e DOCKER_CONFIG=/run/registry-login \
      --entrypoint "/$tool" "$image" "$@"
  else
    set -- --entrypoint "/$tool" "$image" "$@"
  fi
  # Rootless podman maps uid 0 to the caller; docker would write the files as root, so it runs as the caller.
  user=0
  case $engine in *docker) user="$(id -u):$(id -g)" ;; *) ;; esac
  # shellcheck disable=SC2046,SC2086  # one -e NAME per variable, and the staging mount or nothing
  "$engine" run --rm --user "$user" -v "$PWD:$PWD:z" ${MIRROR_STAGING_DIR:+-v "$TMPDIR:$TMPDIR:z" -e TMPDIR} \
    -w "$PWD" $(env | sed -n -e 's/^\(GRYPE_[A-Z0-9_]*\)=.*/-e \1/p' -e 's/^\(SYFT_[A-Z0-9_]*\)=.*/-e \1/p') "$@"
}

# A worker pool of MIRROR_SCAN_JOBS (default 4): a new image starts as soon as any finishes. Each image
# logs to a file of its own, printed whole once it ends, so lines from different images never mix. A file
# ending .log is an image still running and becomes .done when it ends: jobs -p cannot count them, since
# it keeps finished jobs until the shell reports them, and busybox sh has no wait -n.
# While it waits, every MIRROR_PROGRESS_EVERY seconds (default 60) it names each image still running and for
# how long, since an image's lines print only when it ends and a slow one would look like a hang.
started=0
waited=0
running() {
  waited=$((waited + 1))
  [ $((waited % ${MIRROR_PROGRESS_EVERY:-60})) -eq 0 ] || return 0
  now=$(date +%s)
  for what in .scan-logs/*.what; do
    [ -e "${what%.what}.log" ] || continue
    read -r since label < "$what"
    echo "still running: $label ($(((now - since) / 60)) min)"
  done
}
printed() {
  for log in .scan-logs/*.done; do
    [ -e "$log" ] || continue
    cat "$log"
    rm -f "$log"
  done
}
start() {  # COMMAND ARGS, run in the background
  while [ "$(find .scan-logs -name '*.log' | wc -l)" -ge "${MIRROR_SCAN_JOBS:-4}" ]; do
    sleep 1
    printed
    running
  done
  log=".scan-logs/$(printf %05d "$started")"
  : > "$log.log"
  echo "$(date +%s) $2" > "$log.what"  # when it started, and what (the image line, or its SBOM)
  # Under set -e, without the || a failed image would never become .done and would hold its slot.
  { "$@" >> "$log.log" 2>&1 < /dev/null || echo "exit $?: $*" >> "$log.log"; mv "$log.log" "$log.done"; } &
  started=$((started + 1))
}
finish() {
  while [ -n "$(find .scan-logs -name '*.log')" ]; do
    sleep 1
    printed
    running
  done
  wait
  printed
}
