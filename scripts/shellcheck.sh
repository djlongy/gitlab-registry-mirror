#!/bin/sh
# ShellCheck every script in scripts/ and write the findings as SARIF, which SonarQube imports: it has no
# shell analyser of its own. Exit 1 when ShellCheck finds anything, 2 on bad usage.
set -eu

usage() {
  cat <<'EOF'
Usage: scripts/shellcheck.sh [-h] [SARIF]

Runs shellcheck on scripts/*.sh and writes its findings to SARIF (default
shellcheck.sarif), empty when there are none. Needs shellcheck and awk.

  -h  this help
EOF
}

case "${1:-}" in
  -h) usage; exit 0 ;;
  -*) usage >&2; exit 2 ;;
esac
sarif=${1:-shellcheck.sarif}
cd "$(dirname "$0")/.."

status=0
shellcheck -x -s sh -f gcc scripts/*.sh > shellcheck.gcc || status=$?
cat shellcheck.gcc
# gcc lines: FILE:LINE:COLUMN: LEVEL: MESSAGE [SCnnnn]. SARIF levels are error, warning and note.
awk -v version="$(shellcheck --version | sed -n 's/^version: //p')" '
  # Plain string replacement: busybox awk and BSD awk treat backslashes in a gsub replacement differently.
  function swap(text, from, to,  out, at) { out = ""; while ((at = index(text, from)) > 0) { out = out substr(text, 1, at - 1) to; text = substr(text, at + 1) } return out text }
  function esc(text) { return swap(swap(swap(text, "\\", "\\\\"), "\"", "\\\""), "\t", " ") }
  BEGIN { printf "{\"version\":\"2.1.0\",\"$schema\":\"https://json.schemastore.org/sarif-2.1.0.json\",\"runs\":[{\"tool\":{\"driver\":{\"name\":\"ShellCheck\",\"version\":\"%s\",\"informationUri\":\"https://www.shellcheck.net\"}},\"results\":[", version }
  match($0, /^[^:]+:[0-9]+:[0-9]+: [a-z]+: /) {
    split(substr($0, 1, RLENGTH), at, ":")
    level = substr(at[4], 2)
    level = level == "error" ? "error" : level == "warning" ? "warning" : "note"
    message = substr($0, RLENGTH + 1)
    rule = message
    sub(/.*\[/, "", rule); sub(/\].*/, "", rule)
    sub(/ \[SC[0-9]+\]$/, "", message)
    printf "%s{\"ruleId\":\"%s\",\"level\":\"%s\",\"message\":{\"text\":\"%s\"},\"locations\":[{\"physicalLocation\":{\"artifactLocation\":{\"uri\":\"%s\"},\"region\":{\"startLine\":%d,\"startColumn\":%d}}}]}", sep, rule, level, esc(message), esc(at[1]), at[2], at[3]
    sep = ","
  }
  END { print "]}]}" }
' shellcheck.gcc > "$sarif"
rm -f shellcheck.gcc
exit "$status"
