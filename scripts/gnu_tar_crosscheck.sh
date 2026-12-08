#!/usr/bin/env bash
# Cross-check the converter against a REAL GNU tar + libacl fixture.
#
# Builds a PAX tar.gz with GNU tar --format=pax --acls --numeric-owner from
# files carrying numeric POSIX ACLs (setfacl), converts it with the project
# CLI, extracts the result with GNU tar --acls, and checks with getfacl that
# the numeric ACL ids were remapped through both maps.
#
# Requirements: GNU tar (>=1.30 with ACL support), setfacl/getfacl (Debian:
# apt-get install -y acl), python3.
#
# Override the work directory with WORKDIR=/some/path ./scripts/gnu_tar_crosscheck.sh
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORKDIR="${WORKDIR:-/tmp/gnu-tar-crosscheck}"
rm -rf "$WORKDIR"
ROOTFS="$WORKDIR/rootfs"
MAPS="$WORKDIR/maps"
OUT="$WORKDIR/out"
VERIFY="$WORKDIR/verify"
mkdir -p "$ROOTFS/data/sub" "$MAPS" "$OUT" "$VERIFY"

command -v tar >/dev/null || { echo "missing tar"; exit 1; }
if ! command -v setfacl >/dev/null; then
  echo "missing setfacl/getfacl; install the 'acl' package (e.g. apt-get install -y acl)" >&2
  exit 1
fi

# --- fixture: ordinary files/dirs with numeric access + default ACLs -------
echo 'hello-content' > "$ROOTFS/data/app.conf"
echo 'second-file-bytes' > "$ROOTFS/data/sub/log.txt"
mkdir -p "$ROOTFS/data/run"
chmod 640 "$ROOTFS/data/app.conf"
chmod 750 "$ROOTFS/data/sub"
chmod 755 "$ROOTFS/data/run"

setfacl -m u:100001:r-- "$ROOTFS/data/app.conf"
setfacl -m g:100002:r-x "$ROOTFS/data/app.conf"
setfacl -d -m u:100003:rwx "$ROOTFS/data/sub"
setfacl -d -m g:100004:r-x "$ROOTFS/data/sub"

# --- maps: archive ids live in the old outer space; layouts differ at new end -
cat > "$MAPS/old_uid.map" <<'EOF'
0 1000 1
1 100000 65535
EOF
cat > "$MAPS/old_gid.map" <<'EOF'
0 1000 1
1 100000 65535
EOF
cat > "$MAPS/new_uid.map" <<'EOF'
0 5000 1
1 200000 65535
EOF
cat > "$MAPS/new_gid.map" <<'EOF'
0 6000 1
1 300000 65535
EOF

( cd "$ROOTFS" && tar --format=pax --acls --numeric-owner \
    -czf "$OUT/source.tar.gz" data )

# --- convert via the project CLI -------------------------------------------
PYTHONPATH="$REPO_ROOT" python3 -m app.cli convert \
  --archive "$OUT/source.tar.gz" \
  --old-uid-map "$MAPS/old_uid.map" \
  --old-gid-map "$MAPS/old_gid.map" \
  --new-uid-map "$MAPS/new_uid.map" \
  --new-gid-map "$MAPS/new_gid.map" \
  --output "$OUT/converted.tar.gz" --json

# --- extract the converted package with real GNU tar and inspect ACLs -------
tar --acls --numeric-owner -xzf "$OUT/converted.tar.gz" -C "$VERIFY"

echo '--- getfacl app.conf ---'
getfacl -p "$VERIFY/data/app.conf"
echo '--- getfacl data/sub ---'
getfacl -p "$VERIFY/data/sub"

getfacl -p "$VERIFY/data/app.conf" | grep -q '^user:200001:r--'
getfacl -p "$VERIFY/data/app.conf" | grep -q '^group:300002:r-x'
getfacl -p "$VERIFY/data/sub" | grep -q '^default:user:200003:rwx'
getfacl -p "$VERIFY/data/sub" | grep -q '^default:group:300004:r-x'
cmp "$ROOTFS/data/app.conf" "$VERIFY/data/app.conf"
cmp "$ROOTFS/data/sub/log.txt" "$VERIFY/data/sub/log.txt"

echo
echo "GNU TAR CROSS-CHECK PASSED: $OUT/converted.tar.gz"
