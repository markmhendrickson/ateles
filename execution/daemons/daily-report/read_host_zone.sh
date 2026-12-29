#!/usr/bin/env bash
# Print the zone named by a localtime link, or explain why it is unreadable.
set -euo pipefail

link="$1"
target="$(readlink "$link" 2>/dev/null)" || target=""
resolved_target="$target"
if [[ -n "$target" && "$target" != /* ]]; then
    resolved_target="$(dirname "$link")/$target"
fi
if [[ -r "$link" && -r "$resolved_target" && "$target" == */zoneinfo/* ]]; then
    printf '%s\n' "${target##*/zoneinfo/}"
else
    printf 'unreadable (%s: %s)\n' "$link" "${target:-no zoneinfo link}"
fi
