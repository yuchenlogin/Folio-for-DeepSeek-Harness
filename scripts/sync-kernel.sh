#!/usr/bin/env bash
# Sync the vendored Folio Python kernel into vendor/folio_harness_pkg.
#
# Usage:
#   npm run sync:kernel                              export from submodule HEAD
#   npm run sync:kernel -- --commit <sha|main>       update submodule pin and export
#   npm run sync:kernel -- --local ../NoNameAgentHarness   export directly from a local checkout
#   npm run sync:kernel -- --dry-run                 preview diff without writing
#   npm run check:kernel                             verify snapshot matches version claim & submodule
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUBMODULE="vendor/noname-harness"
SNAPSHOT="vendor/folio_harness_pkg"
PKG_DIR="$SNAPSHOT/folio_harness"
VERSION_FILE="$SNAPSHOT/KERNEL_VERSION.txt"
KERNEL_URL="$(git -C "$REPO_ROOT" config -f .gitmodules submodule."$SUBMODULE".url || echo 'https://github.com/yuchenlogin/NoNameAgentHarness.git')"
KERNEL_REMOTE="${FOLIO_KERNEL_REPO:-$KERNEL_URL}"

MODE_COMMIT=""
MODE_LOCAL=""
MODE_DRY_RUN=0
MODE_CHECK=0

while [ $# -gt 0 ]; do
  case "$1" in
    --commit) MODE_COMMIT="${2:?--commit needs a value}"; shift 2 ;;
    --commit=*) MODE_COMMIT="${1#*=}"; shift ;;
    --local) MODE_LOCAL="${2:?--local needs a directory}"; shift 2 ;;
    --local=*) MODE_LOCAL="${1#*=}"; shift ;;
    --dry-run) MODE_DRY_RUN=1; shift ;;
    --check) MODE_CHECK=1; shift ;;
    -h|--help)
      sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) echo "sync:kernel: unknown argument: $1" >&2; exit 2 ;;
  esac
done

say() { printf '%s\n' "$*"; }
fail() { printf 'sync:kernel: %s\n' "$*" >&2; exit 1; }

snapshot_claim() {
  sed -n '1s/^Folio @ //p' "$REPO_ROOT/$VERSION_FILE" 2>/dev/null || true
}

# --- local checkout sync (instant dev sync) ----------------------------------
if [ -n "$MODE_LOCAL" ]; then
  src_dir="$(cd "$MODE_LOCAL" && pwd)"
  [ -f "$src_dir/folio_harness/__init__.py" ] || fail "no folio_harness/__init__.py in $src_dir"
  commit_id="$(git -C "$src_dir" rev-parse HEAD 2>/dev/null || echo 'local-working-tree')"
  dirty=""
  if git -C "$src_dir" status --porcelain -- folio_harness 2>/dev/null | grep -q .; then
    dirty="+local"
  fi
  if [ "$MODE_DRY_RUN" -eq 1 ]; then
    say "would vendor local folio_harness from $src_dir ($commit_id$dirty) into $SNAPSHOT"
    exit 0
  fi
  mkdir -p "$REPO_ROOT/$SNAPSHOT"
  rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' "$src_dir/folio_harness/" "$REPO_ROOT/$PKG_DIR/"
  printf 'Folio @ %s%s\n%s\n' "$commit_id" "$dirty" "${KERNEL_URL%.git}" > "$REPO_ROOT/$VERSION_FILE"
  say "vendored local folio_harness @ $commit_id$dirty"
  exit 0
fi

# --- check mode --------------------------------------------------------------
if [ "$MODE_CHECK" -eq 1 ]; then
  [ -f "$REPO_ROOT/$PKG_DIR/__init__.py" ] || fail "STALE missing $PKG_DIR/__init__.py"
  claim="$(snapshot_claim)"
  [ -n "$claim" ] || fail "STALE missing or malformed $VERSION_FILE"

  # Local dev snapshots (+local) are allowed locally, but MUST fail in CI!
  if [[ "$claim" == *"+local" ]]; then
    if [ "${CI:-}" = "true" ]; then
      fail "STALE local dev snapshot ($claim) is not allowed in CI; run npm run sync:kernel -- --commit <sha>"
    fi
    say "OK     local development snapshot present ($claim)"
    exit 0
  fi

  if [ -f "$REPO_ROOT/$SUBMODULE/.git" ] || [ -d "$REPO_ROOT/$SUBMODULE/.git" ]; then
    sub_head="$(git -C "$REPO_ROOT/$SUBMODULE" rev-parse HEAD)"
    if [ "$claim" != "$sub_head" ]; then
      fail "STALE snapshot claims $claim, submodule is at $sub_head; run npm run sync:kernel"
    fi
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    git -C "$REPO_ROOT/$SUBMODULE" archive --format=tar "$sub_head" folio_harness | tar -x -C "$tmp"
    if ! diff -r --exclude=__pycache__ -q "$tmp/folio_harness" "$REPO_ROOT/$PKG_DIR" >/dev/null 2>&1; then
      fail "STALE snapshot content differs from submodule $sub_head; run npm run sync:kernel"
    fi
  fi
  say "OK     snapshot verified ($claim)"
  exit 0
fi

# --- submodule / commit sync -------------------------------------------------
if [ -n "$MODE_COMMIT" ]; then
  [ -f "$REPO_ROOT/$SUBMODULE/.git" ] || [ -d "$REPO_ROOT/$SUBMODULE/.git" ] || \
    git -C "$REPO_ROOT" -c "submodule.$SUBMODULE.url=$KERNEL_REMOTE" submodule update --init "$SUBMODULE"
  git -C "$REPO_ROOT/$SUBMODULE" fetch --quiet "$KERNEL_REMOTE" "$MODE_COMMIT" \
    || fail "cannot fetch $MODE_COMMIT from $KERNEL_REMOTE"
  git -C "$REPO_ROOT/$SUBMODULE" checkout --quiet --detach FETCH_HEAD
  target_commit="$(git -C "$REPO_ROOT/$SUBMODULE" rev-parse HEAD)"
elif [ -f "$REPO_ROOT/$SUBMODULE/.git" ] || [ -d "$REPO_ROOT/$SUBMODULE/.git" ]; then
  target_commit="$(git -C "$REPO_ROOT/$SUBMODULE" rev-parse HEAD)"
else
  fail "submodule $SUBMODULE not initialized; pass --commit <sha> or --local <path>"
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git -C "$REPO_ROOT/$SUBMODULE" archive --format=tar "$target_commit" folio_harness | tar -x -C "$tmp"

if [ "$MODE_DRY_RUN" -eq 1 ]; then
  say "would vendor folio_harness @ $target_commit into $SNAPSHOT"
  exit 0
fi

mkdir -p "$REPO_ROOT/$SNAPSHOT"
rsync -a --delete --exclude='__pycache__' --exclude='*.pyc' "$tmp/folio_harness/" "$REPO_ROOT/$PKG_DIR/"
printf 'Folio @ %s\n%s/tree/%s\n' "$target_commit" "${KERNEL_URL%.git}" "$target_commit" > "$REPO_ROOT/$VERSION_FILE"
say "vendored folio_harness @ $target_commit"
