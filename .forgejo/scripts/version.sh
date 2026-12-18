#!/usr/bin/env bash
# The project version, for the release workflows: `get`, `set <version>`, `files`
# (the files `set` changes). Run from the repo root; offline, awk and sed only.
# `set` edits the version line of [project] in pyproject.toml and of the project's own
# [[package]] stanza in uv.lock, which is what `uv lock` would write.
set -euo pipefail

# The value of `<key> = "..."` in the [project] table.
project_field() {
  awk -v k="$1" '/^\[project\]/ {p=1; next} /^\[/ {p=0}
    p && index($0, k " = \"") == 1 {gsub(/^[^"]*"|"$/, ""); print; exit}' pyproject.toml
}

case "${1:-}" in
  get) project_field version ;;
  set)
    v=${2:?usage: version.sh set <version>}
    name=$(project_field name)
    sed -i "/^\[project\]/,/^\[/ s/^version = \".*\"$/version = \"$v\"/" pyproject.toml
    # In uv.lock the version line directly follows the name line of the stanza.
    awk -v n="$name" -v v="$v" '
      $0 == "name = \"" n "\"" {hit=1; print; next}
      hit && /^version = / {print "version = \"" v "\""; hit=0; next}
      {hit=0; print}' uv.lock > uv.lock.tmp
    mv uv.lock.tmp uv.lock ;;
  files) printf '%s\n' pyproject.toml uv.lock ;;
  *) echo "usage: version.sh get | set <version> | files" >&2; exit 2 ;;
esac
