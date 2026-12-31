#!/usr/bin/env bash
# Run the read-only Cursor MCP check on every configured Fly login machine.
set -euo pipefail

if [[ -z "${APIS_FLY_APP:-}" || ! "$APIS_FLY_APP" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
  printf 'RESULT: mcp-declared\n'
  exit 1
fi
if [[ -n "${APIS_FLY_CURSOR_MACHINE_ID:-}" && -n "${APIS_FLY_CURSOR_MACHINE_IDS:-}" ]]; then
  printf 'RESULT: mcp-declared\n'
  exit 1
fi
machine_ids="${APIS_FLY_CURSOR_MACHINE_ID:-${APIS_FLY_CURSOR_MACHINE_IDS:-}}"
if [[ ! "$machine_ids" =~ ^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*$ ]]; then
  printf 'RESULT: mcp-declared\n'
  exit 1
fi
IFS=, read -r -a machines <<< "$machine_ids"
declare -A seen=()
for machine in "${machines[@]}"; do
  if [[ -v seen[$machine] ]]; then
    printf 'RESULT: mcp-declared\n'
    exit 1
  fi
  seen[$machine]=1
done
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
payload="$(base64 < "$script_dir/check_cursor_login_no_mcp.py" | tr -d '\n')"
remote_command="python3 -c 'import base64; exec(base64.b64decode(\"$payload\"))'"
overall=0
active_machine=""
trap 'if [[ -n "$active_machine" ]]; then fly machine stop --app "$APIS_FLY_APP" "$active_machine" >/dev/null 2>&1 || true; fi' EXIT

for machine in "${machines[@]}"; do
  if [[ ! "$machine" =~ ^[A-Za-z0-9_-]+$ ]]; then
    overall=1
    continue
  fi
  if ! fly machine start --app "$APIS_FLY_APP" "$machine" >/dev/null 2>&1; then
    overall=1
    continue
  fi
  active_machine="$machine"
  check_output=""
  check_status=0
  check_output="$(fly ssh console --app "$APIS_FLY_APP" --machine "$machine" \
    --command "$remote_command" 2>/dev/null)" || check_status=$?
  stop_status=0
  fly machine stop --app "$APIS_FLY_APP" "$machine" >/dev/null 2>&1 || stop_status=$?
  if [[ "$stop_status" -eq 0 ]]; then
    active_machine=""
  fi
  result="$(printf '%s\n' "$check_output" | tail -n 1)"
  if [[ "$result" != 'RESULT: no-mcp' && "$result" != 'RESULT: mcp-declared' ]]; then
    overall=1
    continue
  fi
  printf '%s\n' "$check_output" | awk \
    '/^Declared servers: [0-9]+$/ || /^File: root-[12]:/ { print }'
  if [[ "$check_status" -ne 0 || "$stop_status" -ne 0 || "$result" != 'RESULT: no-mcp' ]]; then
    overall=1
  fi
done

if [[ "$overall" -eq 0 ]]; then
  printf 'RESULT: no-mcp\n'
else
  printf 'RESULT: mcp-declared\n'
fi
exit "$overall"
