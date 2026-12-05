#!/usr/bin/env bash
set -euo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PART1="$PROJECT/sh/scripts-part1.sh"
fixture="$(mktemp -d -t mt3600be-part1.XXXXXX)"
trap 'rm -rf "$fixture"' EXIT

setup_fixture() {
    local root="$1"
    rm -rf "$root"
    mkdir -p "$root/package/base-files/files/bin" \
             "$root/target/linux/mediatek/dts" \
             "$root/feeds/packages/lang/golang/golang1.27"

    cat > "$root/package/base-files/files/bin/config_generate" <<'EOF'
#!/bin/sh
generate_network() {
    lan) ipad=${ipaddr:-"192.168.1.1"} ;;
}
EOF

    cat > "$root/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts" <<'EOF'
/dts-v1/;
/ {
	model = "GL.iNet GL-MT3600BE";
	compatible = "glinet,gl-mt3600be", "mediatek,mt7987a", "mediatek,mt7987";
};

&fan {
	fan-supply = <&fan_3p3v>;
	interrupt-parent = <&pio>;
	interrupts = <5 IRQ_TYPE_EDGE_RISING>;
	pwms = <&pwm 1 50000 0>;
	status = "okay";
};
EOF
    chmod 644 "$root/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"

    cat > "$root/feeds/packages/lang/golang/golang-values.mk" <<'EOF'
GO_DEFAULT_VERSION:=1.26
  GO_HOST_VERSION:=$(GO_DEFAULT_VERSION)
EOF

    cat > "$root/feeds/packages/lang/golang/golang1.27/Makefile" <<'EOF'
GO_VERSION_MAJOR_MINOR:=1.27
GO_VERSION_PATCH:=4
EOF
}

run_part1() {
    local root="$1"
    (
        cd "$root"
        WORKFLOW_NAME="GL-MT3600BE" TAG="" TAG2="" bash "$PART1"
    )
}

# 1) Happy path: default IP and Go 1.27 switch, leaving upstream DTS untouched.
case1="$fixture/case1"
setup_fixture "$case1"
dts="$case1/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
orig_dts_sha="$(sha256sum "$dts")"
run_part1 "$case1"

grep -Fq '192.168.9.1' "$case1/package/base-files/files/bin/config_generate"
! grep -Fq '192.168.1.1' "$case1/package/base-files/files/bin/config_generate"
test "$orig_dts_sha" = "$(sha256sum "$dts")"

values_mk="$case1/feeds/packages/lang/golang/golang-values.mk"
grep -Fxq 'GO_DEFAULT_VERSION:=1.27' "$values_mk"

# 2) Idempotency: second run leaves golang-values.mk and DTS byte-identical.
values_sha="$(sha256sum "$values_mk")"
run_part1 "$case1"
test "$orig_dts_sha" = "$(sha256sum "$dts")"
test "$values_sha" = "$(sha256sum "$values_mk")"

# 3) No DTS file dependency: succeeds even when DTS directory is absent.
case_nodts="$fixture/case_nodts"
setup_fixture "$case_nodts"
rm -rf "$case_nodts/target"
run_part1 "$case_nodts"
grep -Fq '192.168.9.1' "$case_nodts/package/base-files/files/bin/config_generate"
grep -Fxq 'GO_DEFAULT_VERSION:=1.27' "$case_nodts/feeds/packages/lang/golang/golang-values.mk"

echo "test-mt3600be-part1: OK"
