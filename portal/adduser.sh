#!/bin/bash
# portal/adduser.sh <user> <groups|-> [mem] [cpus]   -- add or replace a portal user (asks for the password)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
USER_NAME=${1:?usage: adduser.sh <user> <groups|-> [mem] [cpus]}; GROUPS_=${2:--}; MEM=${3:-}; CPUS=${4:-}
[[ "$USER_NAME" =~ ^[a-z][a-z0-9_.-]{0,31}$ ]] || { echo "user names: lower case letters, digits, _ . -"; exit 1; }
read -rsp "password for $USER_NAME: " PW; echo
HASH=$(python3 "$HERE/portal.py" hash-password "$PW")
touch "$HERE/users.conf"
grep -v "^$USER_NAME[[:space:]]" "$HERE/users.conf" > "$HERE/users.conf.tmp" || true
echo "$USER_NAME $HASH $GROUPS_${MEM:+ mem=$MEM}${CPUS:+ cpus=$CPUS}" >> "$HERE/users.conf.tmp"
cat "$HERE/users.conf.tmp" > "$HERE/users.conf" && rm "$HERE/users.conf.tmp"   # in place: keeps the bind mount's inode
echo "added $USER_NAME ($GROUPS_)"
