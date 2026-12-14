#!/usr/bin/env bash
set -euo pipefail

plan=$1
export PYTHONPATH=patch-builder/src
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
: > "$plan"

fetch() {
  echo "[$code/$region] Checking ${1##*/}" >&2
  curl -fsSL --connect-timeout 10 --max-time 60 --retry 2 --max-filesize 33554432 \
    "$1" -o "$2" -w '%{size_download}\n' >> "$tmp/bytes"
}

# The CDN index is encrypted. Only expose manifest paths, never asset URLs.
remote_version() {
  local region=$1 code=$2 base main="ss_$2.mani" n name
  base=$(python -c 'from stella_builder.cdn import REGIONS; import sys; print(REGIONS[sys.argv[1]].base_url)' "$region")
  fetch "$base/meta/$code.html" "$tmp/index"
  python - "$region" "$main" "$tmp/index" > "$tmp/files" <<'PY'
from pathlib import Path
import re, sys
from stella_builder.cdn import REGIONS, decode_cdn_index
region, main, path = sys.argv[1:]
index = decode_cdn_index(Path(path).read_bytes(), REGIONS[region].index_key)
for name, item in index.items():
    if name == main or re.fullmatch(r"p_[0-9]+_m\." + re.escape(main), name):
        print(name, item.folder, item.checksum)
PY
  download_manifest "$main"
  n=$(awk -F: '$1=="$BIN_DIFF_PATCH_VER" {print $2; exit}' "$tmp/manifest" | tr -d '[:space:]')
  [[ ${n:-0} =~ ^[0-9]{1,9}$ ]] || return 1
  name=$(awk -v max="${n:-0}" '
    /^p_/ {
      split($1, parts, "_")
      v = parts[2] + 0
      if (v <= max && v > last) { last = v; name = $1 }
    }
    END { print name }
  ' "$tmp/files")
  if [[ -n $name ]]; then download_manifest "$name"; fi
  version "$tmp/manifest"
}

download_manifest() {
  local folder md5
  read -r folder md5 < <(awk -v name="$1" '$1==name {print $2, $3}' "$tmp/files")
  fetch "$base/res/$code/$folder/$1" "$tmp/manifest"
  echo "$md5  $tmp/manifest" | md5sum --check --status
}

version() {
  local value
  value=$(awk -F: '$1=="$RES_VER" {print $2; exit}' "$1" | tr -d '[:space:]')
  [[ $value =~ ^[1-9][0-9]{0,17}$ ]] || { echo "Invalid RES_VER in $1" >&2; return 1; }
  echo "$value"
}

shopt -s inherit_errexit
for code in win and ios; do
  : > "$tmp/bytes"
  started=$SECONDS
  current=0
  file="patch/$code/ss_$code.mani"
  if [[ -f $file ]]; then current=$(version "$file"); fi
  cn=$(remote_version cn "$code")
  intl=$(remote_version intl "$code")
  bytes=$(awk '{sum+=$1} END {print sum+0}' "$tmp/bytes")
  echo "[$code] published=$current cn=$cn intl=$intl preflight_bytes=$bytes preflight_s=$((SECONDS-started))"
  if (( cn > current && intl > current )); then
    echo "$code $cn $intl $bytes" >> "$tmp/eligible"
  else
    echo "[$code] Skipping: both regions must be newer."
  fi
done
if [[ -s $tmp/eligible ]]; then cat "$tmp/eligible" > "$plan"; fi
