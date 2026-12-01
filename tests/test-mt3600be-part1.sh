#!/usr/bin/env bash
set -euo pipefail

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PART1="$PROJECT/sh/scripts-part1.sh"
fixture="$(mktemp -d -t mt3600be-part1.XXXXXX)"
trap 'rm -rf "$fixture"' EXIT

EXPECTED_LEVELS="$(python3 -c 'print(" ".join(map(str, [0] + [36] * 36 + list(range(37, 256)))))')"
EXPECTED_LINE=$'\tcooling-levels = <'"$EXPECTED_LEVELS"$'>;'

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

# 1) Happy path: default IP, 256-level cooling-levels, and Go 1.27 default switch.
case1="$fixture/case1"
setup_fixture "$case1"
run_part1 "$case1"

grep -Fq '192.168.9.1' "$case1/package/base-files/files/bin/config_generate"
! grep -Fq '192.168.1.1' "$case1/package/base-files/files/bin/config_generate"

dts="$case1/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
test "$(stat -c %a "$dts")" = 644
grep -Fqx "$EXPECTED_LINE" "$dts"
test "$(grep -Fc 'cooling-levels =' "$dts")" = 1

values_mk="$case1/feeds/packages/lang/golang/golang-values.mk"
grep -Fxq 'GO_DEFAULT_VERSION:=1.27' "$values_mk"

# 2) Idempotency: second run leaves DTS and golang-values.mk byte-identical.
dts_sha="$(sha256sum "$dts")"
values_sha="$(sha256sum "$values_mk")"
run_part1 "$case1"
test "$dts_sha" = "$(sha256sum "$dts")"
test "$values_sha" = "$(sha256sum "$values_mk")"

# 3) Existing cooling-levels with a different value is replaced in-place.
case2="$fixture/case2"
setup_fixture "$case2"
sed -i 's/\tstatus = "okay";/\tstatus = "okay";\n\tcooling-levels = <0 128 255>;/' \
    "$case2/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
run_part1 "$case2"
grep -Fqx "$EXPECTED_LINE" "$case2/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
test "$(grep -Fc 'cooling-levels =' "$case2/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts")" = 1

# 4) Failure cases: missing DTS or missing &fan node must fail non-zero.
case_missing="$fixture/case_missing"
setup_fixture "$case_missing"
rm -f "$case_missing/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
if run_part1 "$case_missing" >/dev/null 2>&1; then
    echo "Expected failure when DTS is missing" >&2
    exit 1
fi

case_nofan="$fixture/case_nofan"
setup_fixture "$case_nofan"
cat > "$case_nofan/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts" <<'EOF'
/dts-v1/;
/ {
	model = "GL.iNet GL-MT3600BE";
};
EOF
nofan_sha="$(sha256sum "$case_nofan/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts")"
if run_part1 "$case_nofan" >/dev/null 2>&1; then
    echo "Expected failure when &fan node is missing" >&2
    exit 1
fi
test "$nofan_sha" = "$(sha256sum "$case_nofan/target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts")"

echo "test-mt3600be-part1: OK"
