#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
sha256sum --check --status SHA256SUMS
mode=$(python3 -c 'import json; print(json.load(open("release.json")).get("postgres_schema_before", "legacy"))')
if [[ "$mode" == 137 ]]; then
  if (( $# == 0 )); then set -- apply; fi
  exec python3 -B release-schema137.py "$@"
fi
if (( $# )); then
  printf '%s\n' 'Explicit operations are only supported by daily schema 137 releases.' >&2
  exit 2
fi
if python3 -c 'import json,sys;sys.exit(json.load(open("release.json")).get("authorization_model") != "account_spaces_v1")'; then
  exec python3 deploy-user-spaces.py
fi
exec python3 deploy.py
