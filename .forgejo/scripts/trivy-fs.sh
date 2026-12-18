#!/usr/bin/env bash
# Scan the repo's dependency lockfiles for known vulnerabilities (Trivy, SF-57). Run from the repo root.
# Prints every HIGH and CRITICAL finding, then fails only on a CRITICAL one that has a fix
# (--ignore-unfixed): there is nothing to do about the others yet, and HIGH is reported, not gating.
# The vulnerability database comes from Trivy's default (ghcr.io), or from a mirror when the repository variable
# TRIVY_DB_REPOSITORY is set (an empty value counts as unset). No mirror hostname lives in this file: the repo is public.
# No Java database: the templates have no JVM code.
set -euo pipefail

here=$(dirname "$0")
[ -n "${TRIVY_DB_REPOSITORY:-}" ] || unset TRIVY_DB_REPOSITORY
trivy() { "$here/pinned.sh" aqua:aquasecurity/trivy trivy "$@"; }
common=(fs --scanners vuln --skip-java-db-update --no-progress --skip-dirs "node_modules,.venv,target,.git,.scannerwork")

trivy "${common[@]}" --severity HIGH,CRITICAL --exit-code 0 .
trivy "${common[@]}" --severity CRITICAL --ignore-unfixed --exit-code 1 --quiet .
echo "No CRITICAL vulnerability with a fix in the dependencies."
