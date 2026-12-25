#!/usr/bin/env bash
#
# Regression tests for sh/scripts-part2.sh custom package preparation.
#
# Derives the repo root from this script's location, so it can be copied to
# another checkout, and runs every production stage/function inside a freshly
# created temporary OpenWrt-like buildroot. It never mutates the caller's CWD,
# the real worktree, or any external evidence directory.
#
set -u

FAILED=0
fail() {
    echo "FAILED: $*" >&2
    FAILED=1
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="${PROJECT:-$(cd "$SCRIPT_DIR/.." && pwd)}"
PART2="$PROJECT/sh/scripts-part2.sh"
[ -f "$PART2" ] || { echo "script missing: $PART2" >&2; exit 2; }
tmp_dirs=()
cleanup() {
    local d
    for d in "${tmp_dirs[@]}"; do
        [ -d "$d" ] && rm -rf -- "$d"
    done
}
trap cleanup EXIT

# Print a stable hash of every file (and existing file list) under the given
# directory, ignoring .git, so tests can assert nothing was changed there.
snapshot_hash() {
    local root="$1"
    find "$root" -path "$root/.git" -prune -o -type f -print 2>/dev/null | sort | xargs -r sha256sum 2>/dev/null | sha256sum | awk '{print $1}'
}

PROJECT_BEFORE="$(snapshot_hash "$PROJECT")"

# Start every test in a disposable buildroot. Production stages that touch
# ./feeds or ./package run only inside this sandbox. Sourcing the production
# script defines TARGET_DIR, REPOS, all helper functions, and the main guard.
# It must not run main automatically because ${BASH_SOURCE[0]} is not "$0".
fixture_buildroot() {
    local build
    build="$(mktemp -d -t custom-pkg-build.XXXXXX)"
    tmp_dirs+=("$build")
    mkdir -p "$build/feeds/packages/lang/rust" "$build/package" "$build/config"
    : > "$build/feeds/packages/lang/rust/Makefile"
    TARGET_DIR="$build/package/custom"
    mkdir -p "$TARGET_DIR"
    cd "$build" || exit 2
}

save_smartdns_happy() {
    mkdir -p "$TARGET_DIR/luci-app-smartdns" "$TARGET_DIR/openwrt-passwall-packages/smartdns"
    : > "$TARGET_DIR/luci-app-smartdns/Makefile"
    : > "$TARGET_DIR/openwrt-passwall-packages/smartdns/Makefile"
}

save_smartdns_duplicate() {
    save_smartdns_happy
    mkdir -p "$TARGET_DIR/smartdns/package/openwrt"
    : > "$TARGET_DIR/smartdns/package/openwrt/Makefile"
}

save_smartdns_missing_passwall() {
    mkdir -p "$TARGET_DIR/luci-app-smartdns"
    : > "$TARGET_DIR/luci-app-smartdns/Makefile"
}

save_nikki() {
    mkdir -p "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha" "$TARGET_DIR/OpenWrt-nikki/mihomo-meta"
    {
        echo 'PKG_NAME:=mihomo-alpha'
        echo 'PROVIDES:=mihomo'
        echo 'VARIANT:=alpha'
    } > "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile"
    {
        echo 'PKG_NAME:=mihomo-meta'
        echo 'PROVIDES:=mihomo'
        echo 'VARIANT:=meta'
        echo 'DEFAULT_VARIANT:=1'
        echo 'CONFLICTS:=mihomo-alpha'
    } > "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile"
}

save_nikki_fail_fixture() {
    # alpha has a valid reverse CONFLICTS, meta only has a commented
    # CONFLICTS. deconflict must fail without modifying either file.
    local dir="$1"
    mkdir -p "$dir/OpenWrt-nikki/mihomo-alpha" "$dir/OpenWrt-nikki/mihomo-meta"
    {
        echo 'PKG_NAME:=mihomo-alpha'
        echo 'PROVIDES:=mihomo'
        echo 'VARIANT:=alpha'
        echo 'CONFLICTS:=mihomo-meta'
    } > "$dir/OpenWrt-nikki/mihomo-alpha/Makefile"
    {
        echo 'PKG_NAME:=mihomo-meta'
        echo 'PROVIDES:=mihomo'
        echo 'VARIANT:=meta'
        echo 'DEFAULT_VARIANT:=1'
        echo '# CONFLICTS:=mihomo-alpha'
    } > "$dir/OpenWrt-nikki/mihomo-meta/Makefile"
}

sha256_file() {
    sha256sum "$1" | awk '{print $1}'
}

# Source the real production script once, after the first fixture buildroot is
# created. All later fixtures change TARGET_DIR with the function below.
fixture_buildroot
source "$PART2"

# Honk replaces the archived daed integration and is sourced from the
# daeuniverse OpenWrt package repository.
[[ -n "${REPOS["https://github.com/daeuniverse/openwrt-packages"]+present}" ]] || fail "Honk OpenWrt package repository must be cloned"
[[ -z "${REPOS["https://github.com/QiuSimons/luci-app-daed"]+present}" ]] || fail "archived luci-app-daed repository must be removed"
if [[ " ${CONFLICTING_MAKEFILE_KEYWORDS[*]} " == *" daed "* ]]; then
    fail "daed must be removed from conflicting Makefile keywords"
fi

fixture() {
    local next
    next="$(mktemp -d -t custom-pkg-custom.XXXXXX)"
    tmp_dirs+=("$next")
    TARGET_DIR="$next/custom"
    mkdir -p "$TARGET_DIR" "$next/feeds/packages/lang/rust"
    : > "$next/feeds/packages/lang/rust/Makefile"
}

# 0a) Honk repository is optional in fixtures that do not clone it.
fixture
if ! prepare_honk_packages; then
    fail "missing Honk source repository should be a no-op"
fi

# 0b) A valid upstream checkout is flattened to the four supported packages.
fixture
honk_src="$TARGET_DIR/openwrt-packages"
mkdir -p "$honk_src/honk/files" "$honk_src/luci-app-honk" \
    "$honk_src/luci-lib-daeuniverse" "$honk_src/vmlinux-btf-builtin" \
    "$honk_src/dae" "$honk_src/luci-app-dae" "$honk_src/vmlinux-btf" \
    "$TARGET_DIR/honk"
for f in honk/files/honk.init honk/files/honk.config \
    honk/files/honk.uci-defaults honk/files/config.dae \
    luci-app-honk/Makefile luci-lib-daeuniverse/Makefile \
    vmlinux-btf-builtin/Makefile; do
    : > "$honk_src/$f"
done
: > "$honk_src/honk/Makefile"
: > "$honk_src/honk/build.sh"
: > "$TARGET_DIR/honk/stale"
if ! prepare_honk_packages; then
    fail "valid Honk source repository should be prepared"
fi
for package in honk luci-app-honk luci-lib-daeuniverse vmlinux-btf-builtin; do
    [ -d "$TARGET_DIR/$package" ] || fail "Honk package should be flattened: $package"
done
cmp -s "$SCRIPT_DIR/../sh/honk-prebuilt.Makefile" "$TARGET_DIR/honk/Makefile" || fail "prebuilt Honk Makefile should replace upstream Makefile"
[ ! -e "$TARGET_DIR/honk/build.sh" ] || fail "upstream Honk build.sh should be removed"
[ ! -e "$TARGET_DIR/honk/stale" ] || fail "stale Honk destination should be replaced"
for dropped in dae luci-app-dae vmlinux-btf openwrt-packages; do
    [ ! -e "$TARGET_DIR/$dropped" ] || fail "unsupported Honk source should be dropped: $dropped"
done

# 0c) An incomplete upstream checkout fails before moving any package.
fixture
honk_src="$TARGET_DIR/openwrt-packages"
mkdir -p "$honk_src/honk/files"
if prepare_honk_packages; then
    fail "incomplete Honk source repository should fail"
fi
[ -d "$honk_src" ] || fail "invalid Honk source should remain available for diagnosis"
[ ! -e "$TARGET_DIR/luci-app-honk" ] || fail "invalid Honk source must not partially move packages"

# 1) SmartDNS happy path (normal, then repeated/idempotent).
fixture
save_smartdns_happy
save_nikki
if ! verify_single_source_state; then
    fail "SmartDNS normal state should pass"
fi
if ! verify_single_source_state; then
    fail "SmartDNS repeat (idempotent) should pass"
fi

# 2) SmartDNS missing core must fail.
fixture
save_smartdns_missing_passwall
save_nikki
if verify_single_source_state; then
    fail "SmartDNS missing passwall definition should fail"
fi

# 3) SmartDNS duplicate independent pymumu definition must fail.
fixture
save_smartdns_duplicate
save_nikki
if verify_single_source_state; then
    fail "SmartDNS duplicate independent definition should fail"
fi

# 4) Nikki bidirectional conflicts is fixed to unidirectional meta->alpha,
# and repeated runs stay idempotent with exact necessary metadata.
fixture
save_nikki
sed '/PKG_NAME:=mihomo-alpha/a CONFLICTS:=mihomo-meta' "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile" > "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile.new"
mv "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile.new" "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile"
if ! deconflict_nikki_cores; then
    fail "Nikki bidirectional conflicts should be fixable"
fi
if ! deconflict_nikki_cores; then
    fail "Nikki idempotent repeat should pass"
fi
grep -q '^[[:space:]]*CONFLICTS:=mihomo-meta' "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile" && fail "Nikki alpha reverse conflicts should be removed"
grep -q '^[[:space:]]*CONFLICTS:=mihomo-alpha' "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile" || fail "Nikki meta conflicts protection must remain"
grep -q '^[[:space:]]*PROVIDES:=mihomo' "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile" || fail "Nikki alpha Provides must remain"
grep -q '^[[:space:]]*PROVIDES:=mihomo' "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile" || fail "Nikki meta Provides must remain"

# 5) Nikki missing makefiles must fail, not silently succeed.
fixture
mkdir -p "$TARGET_DIR/OpenWrt-nikki"
if deconflict_nikki_cores; then
    fail "Nikki missing mihomo makefiles should fail"
fi

# 6) Commented conflict rejection must leave both files byte-identical.
fixture
save_nikki_fail_fixture "$TARGET_DIR"
alpha_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")"
meta_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")"
if deconflict_nikki_cores; then
    fail "Nikki commented conflicts should be rejected"
fi
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")" = "$alpha_before" ] || fail "Nikki alpha must be unchanged on failure"
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")" = "$meta_before" ] || fail "Nikki meta must be unchanged on failure"

# 7) Nikki drift/unknown layout must fail without modifying files.
fixture
save_nikki
sed -i '/^CONFLICTS:=mihomo-alpha/d' "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile"
alpha_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")"
meta_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")"
if deconflict_nikki_cores; then
    fail "Nikki missing meta conflicts should fail"
fi
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")" = "$alpha_before" ] || fail "Nikki alpha must be unchanged on failure"
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")" = "$meta_before" ] || fail "Nikki meta must be unchanged on failure"

# 8) Nikki throws an active but malformed conflicts assignment must fail
# without modifying files.
fixture
save_nikki
sed -i '/^CONFLICTS:=mihomo-alpha/d' "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile"
echo 'CONFLICTS+=mihomo-alpha' >> "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile"
alpha_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")"
meta_before="$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")"
if deconflict_nikki_cores; then
    fail "Nikki malformed active conflicts assignment should fail"
fi
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-alpha/Makefile")" = "$alpha_before" ] || fail "Nikki alpha must be unchanged on failure"
[ "$(sha256_file "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile")" = "$meta_before" ] || fail "Nikki meta must be unchanged on failure"

# 9) PROVIDES matching must be token-exact: notmihomo must not satisfy it.
fixture
save_nikki
sed -i 's/^[[:space:]]*PROVIDES:=mihomo/PROVIDES:=notmihomo/' "$TARGET_DIR/OpenWrt-nikki/mihomo-meta/Makefile"
if deconflict_nikki_cores; then
    fail "Nikki PROVIDES notmihomo must not be accepted"
fi

# 10a/10b/11/12 run in fresh bash subprocesses so mocked functions do not
# leak into later fixtures.
bash_case() {
    local name="$1"
    local build="$2"
    local setup="$3"
    local call="$4"
    local expected_rc="${5:-1}"
    local out
    out="$(mktemp /tmp/${name}.XXXXXX)"
    LAST_CASE_OUT="$out"
    tmp_dirs+=("$out")
    if ! PART2="$PART2" BUILD="$build" bash -c '
        set -u
        source "$PART2"
        cd "$BUILD" || exit 2
        '"$setup"'
        set +e
        '"$call"'
        rc=$?
        echo "rc=$rc"
    ' > "$out" 2>&1; then
        fail "$name subprocess failed"
        cat "$out" >&2
        return 1
    fi
    grep -q "^rc=$expected_rc$" "$out" && return 0
    fail "$name should return rc=$expected_rc"
    cat "$out" >&2
    return 1
}

# 10a) main error propagation with a mocked clone that fails; later stages do
# not run, project files are unchanged.
build="$(mktemp -d -t custom-pkg-main.XXXXXX)"
tmp_dirs+=("$build")
mkdir -p "$build/feeds/packages/lang/rust" "$build/package/custom"
: > "$build/feeds/packages/lang/rust/Makefile"
project_after="$(snapshot_hash "$PROJECT")"
bash_case main-clone-failure "$build" '
clone_custom_repos() { echo mock-clone-fail >&2; return 1; }
verify_turboacc_makefile() { echo LATER >&2; return 0; }
verify_single_source_state() { echo LATER >&2; return 0; }
' 'main'
if grep -q 'LATER' "$LAST_CASE_OUT"; then
    fail "stages after clone failure must not run"
fi
[ "$(snapshot_hash "$PROJECT")" = "$project_after" ] || fail "main failure must not mutate project"

# 10b) verify_single_source_state failure propagates from main as non-zero;
# earlier stages are mocked to succeed, then the real final stage fails.
build="$(mktemp -d -t custom-pkg-main.XXXXXX)"
tmp_dirs+=("$build")
mkdir -p "$build/package/custom/openwrt-passwall-packages/smartdns" \
         "$build/package/custom/luci-app-smartdns" \
         "$build/package/custom/smartdns/package/openwrt"
: > "$build/package/custom/openwrt-passwall-packages/smartdns/Makefile"
: > "$build/package/custom/luci-app-smartdns/Makefile"
: > "$build/package/custom/smartdns/package/openwrt/Makefile"
bash_case main-single-source-failure "$build" '
patch_rust_makefile() { return 0; }
reset_custom_package_dir() { return 0; }
remove_conflicting_makefiles() { return 0; }
clone_custom_repos() { return 0; }
flatten_feed_layout_repos() { return 0; }
verify_turboacc_makefile() { return 0; }
' 'main'
[ "$(snapshot_hash "$PROJECT")" = "$project_after" ] || fail "main failure must not mutate project"

# 11) Dangerous reset works only for a valid TARGET_DIR; a bad path must be
# rejected without touching the real worktree.
build5="$(mktemp -d -t custom-pkg-reset.XXXXXX)"; tmp_dirs+=("$build5")
bash_case reset-empty-reject "$build5" 'TARGET_DIR=""' 'reset_custom_package_dir'
build6="$(mktemp -d -t custom-pkg-reset.XXXXXX)"; tmp_dirs+=("$build6")
bash_case reset-root-reject "$build6" 'TARGET_DIR="/"' 'reset_custom_package_dir'

# 12) reset/find/mkdir failures inside production stages must propagate.
# Run each in a fresh bash process so mocked shell builtins/functions do not
# leak into later fixtures.
build2="$(mktemp -d -t custom-pkg-probe.XXXXXX)"; tmp_dirs+=("$build2")
bash_case reset-rm-failure "$build2" 'TARGET_DIR="$(mktemp -d)"; rm() { return 1; }' 'reset_custom_package_dir'
build3="$(mktemp -d -t custom-pkg-probe.XXXXXX)"; tmp_dirs+=("$build3")
bash_case reset-mkdir-failure "$build3" 'TARGET_DIR="$(mktemp -d)"; mkdir() { return 1; }' 'reset_custom_package_dir'
build4="$(mktemp -d -t custom-pkg-probe.XXXXXX)"; tmp_dirs+=("$build4")
bash_case remove-find-failure "$build4" 'find() { return 3; }' 'remove_conflicting_makefiles'

# 13) patch_luci_upnp_nft_counter: missing file is a no-op, legacy upstream
# regex is patched idempotently (matching openwrt/luci#9269), and an upstream
# rewrite without the legacy regex is left untouched.
fixture_buildroot
if ! patch_luci_upnp_nft_counter; then
    fail "missing luci.upnp should be a no-op"
fi

upnp_dir="feeds/luci/applications/luci-app-upnp/root/usr/share/rpcd/ucode"
upnp_file="$upnp_dir/luci.upnp"
mkdir -p "$upnp_dir"
cat > "$upnp_file" <<'UPNP_EOF'
			if (nft) {
				for (let line = nft.read('line'), num = 1; length(line); line = nft.read('line')) {
					let m = match(line, /^\t\tiif ".+" @nh,72,8 (0x6|0x11) th dport ([0-9]+) dnat ip to ([0-9.]+):([0-9]+)/);
				}
			}
UPNP_EOF

if ! patch_luci_upnp_nft_counter; then
    fail "patch_luci_upnp_nft_counter should patch legacy luci.upnp"
fi
expected_upnp_line=$'\t\t\t\t\tlet m = match(line, /^\\t\\tiif ".+" @nh,72,8 (0x6|0x11) th dport ([0-9]+) .*dnat ip to ([0-9.]+):([0-9]+)/);'
if ! grep -Fqx "$expected_upnp_line" "$upnp_file"; then
    fail "patched luci.upnp did not match expected openwrt/luci#9269 regex"
fi
patched_hash="$(sha256_file "$upnp_file")"
if ! patch_luci_upnp_nft_counter; then
    fail "patch_luci_upnp_nft_counter should be idempotent on already-patched luci.upnp"
fi
[ "$(sha256_file "$upnp_file")" = "$patched_hash" ] || fail "second patch_luci_upnp_nft_counter run must not modify file"

# Verify the patched POSIX ERE matches both counter-bearing (miniupnpd 2.3.11)
# and legacy counter-free nftables upnp_prerouting lines.
upnp_ere='^\t\tiif ".+" @nh,72,8 (0x6|0x11) th dport ([0-9]+) .*dnat ip to ([0-9.]+):([0-9]+)'
printf '\t\tiif "pppoe-wan" @nh,72,8 0x11 th dport 8567 counter packets 0 bytes 0 dnat ip to 192.168.100.216:8567\n' | \
    grep -Eq "$(printf '%b' "$upnp_ere")" || fail "patched regex must match miniupnpd 2.3.11 counter line"
printf '\t\tiif "pppoe-wan" @nh,72,8 0x6 th dport 443 dnat ip to 192.168.100.216:443\n' | \
    grep -Eq "$(printf '%b' "$upnp_ere")" || fail "patched regex must match legacy counter-free line"

cat > "$upnp_file" <<'UPNP_EOF'
			const nft = popen('nft -j list chain inet fw4 upnp_prerouting 2>/dev/null');
UPNP_EOF
upstream_hash="$(sha256_file "$upnp_file")"
if ! patch_luci_upnp_nft_counter; then
    fail "patch_luci_upnp_nft_counter should be a no-op after upstream rewrite"
fi
[ "$(sha256_file "$upnp_file")" = "$upstream_hash" ] || fail "patch_luci_upnp_nft_counter must not modify upstream-rewritten luci.upnp"

# 14) flatten_vantage_repo flattens theme, dashboard, aps, and sibling add-ons
# while dropping non-package repo directories.
fixture
vantage_src="$TARGET_DIR/luci-theme-vantage"
mkdir -p "$vantage_src/luci-theme-vantage" \
    "$vantage_src/luci-app-vantage" \
    "$vantage_src/luci-app-vantage-aps" \
    "$vantage_src/luci-app-vantage-traffic" \
    "$vantage_src/dev" \
    "$TARGET_DIR/luci-app-vantage-aps"
for pkg in luci-theme-vantage luci-app-vantage luci-app-vantage-aps luci-app-vantage-traffic; do
    : > "$vantage_src/$pkg/Makefile"
done
: > "$TARGET_DIR/luci-app-vantage-aps/stale"
if ! flatten_vantage_repo; then
    fail "flatten_vantage_repo should flatten multi-package Vantage repository"
fi
for pkg in luci-theme-vantage luci-app-vantage luci-app-vantage-aps luci-app-vantage-traffic; do
    [ -f "$TARGET_DIR/$pkg/Makefile" ] || fail "Vantage package should be flattened: $pkg"
done
[ ! -e "$TARGET_DIR/luci-app-vantage-aps/stale" ] || fail "stale Vantage add-on directory should be replaced"
[ ! -e "$TARGET_DIR/luci-theme-vantage/dev" ] || fail "non-package Vantage repo files should be removed"

# 15) pin_easytier_version pins version.mk to EASYTIER_PIN_VERSION idempotently
# and rejects missing or malformed version.mk files.
fixture
mkdir -p "$TARGET_DIR/luci-app-easytier"
et_ver="$TARGET_DIR/luci-app-easytier/version.mk"
cat > "$et_ver" <<'ET_EOF'
# EasyTier Version Configuration
EASYTIER_VERSION=2.7.0
ET_EOF
if ! pin_easytier_version; then
    fail "pin_easytier_version should pin version.mk to ${EASYTIER_PIN_VERSION}"
fi
grep -Fqx "EASYTIER_VERSION=${EASYTIER_PIN_VERSION}" "$et_ver" || fail "version.mk was not updated to EASYTIER_VERSION=${EASYTIER_PIN_VERSION}"
et_hash="$(sha256_file "$et_ver")"
if ! pin_easytier_version; then
    fail "pin_easytier_version should be idempotent"
fi
[ "$(sha256_file "$et_ver")" = "$et_hash" ] || fail "second pin_easytier_version run must not modify file"

printf '# missing key\n' > "$et_ver"
if pin_easytier_version; then
    fail "pin_easytier_version should reject version.mk without EASYTIER_VERSION"
fi
rm -f "$et_ver"
if pin_easytier_version; then
    fail "pin_easytier_version should reject missing version.mk"
fi

if [ "$FAILED" != "0" ]; then
    echo "test-custom-package-preparation: FAILURE" >&2
    exit 1
fi
echo "test-custom-package-preparation: OK"
exit 0
