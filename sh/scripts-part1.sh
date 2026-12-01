#!/bin/bash
#
# Copyright (c) 2019-2020 P3TERX <https://p3terx.com>
#
# This is free software, licensed under the MIT License.
# See /LICENSE for more information.
#
# https://github.com/P3TERX/Actions-OpenWrt
# File name: diy-part1.sh
# Description: OpenWrt DIY script part 1 (Before Update feeds)
#

# --- 调试信息：打印所有可能用到的环境变量 ---
echo "--- 脚本开始执行，正在检查环境变量 ---"
echo "WORKFLOW_NAME: $WORKFLOW_NAME" # 这是最重要的判断依据！
echo "TAG (from libwrt): $TAG"
echo "TAG2 (from immortalwrt): $TAG2"
echo "------------------------------------------"

set_default_ip() {
    local ip="$1"
    local label="$2"

    sed -i "s/192.168.1.1/$ip/g" package/base-files/files/bin/config_generate
    echo "$label IP 修改为 $ip"
}

set_board_aware_lan_ip() {
    local cfg=package/base-files/files/bin/config_generate
    python3 - "$cfg" <<'PY'
import os
import stat
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
anchor = 'lan) ipad=${ipaddr:-"192.168.1.1"} ;;'
replacement = 'lan) ipad=${ipaddr:-"$(ipq60xx_board_lan_ip)"} ;;'
function_anchor = "generate_network() {\n"
helper = '''ipq60xx_board_lan_ip() {
	case "$(cat /tmp/sysinfo/board_name 2>/dev/null)" in
		glinet,gl-axt1800) echo "192.168.8.1";;
		jdcloud,re-cs-02) echo "192.168.100.1";;
		*) echo "192.168.1.1";;
	esac
}

'''
try:
    text = path.read_text()
    if "ipq60xx_board_lan_ip" in text:
        if text.count(helper) != 1 or text.count(replacement) != 1 or anchor in text:
            raise ValueError("已有 board-aware 补丁不完整或发生漂移")
    else:
        if text.count(anchor) != 1 or text.count(function_anchor) != 1:
            raise ValueError("config_generate 默认 IP 或函数锚点缺失/漂移")
        updated = text.replace(function_anchor, helper + function_anchor).replace(anchor, replacement)
        fd, temporary = tempfile.mkstemp(prefix=".config_generate.", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as output:
                os.fchmod(output.fileno(), stat.S_IMODE(path.stat().st_mode))
                output.write(updated)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
except (OSError, ValueError) as exc:
    print(f"错误: board-aware 默认 IP 修改失败: {exc}", file=sys.stderr)
    sys.exit(1)
PY
    [ "$?" -eq 0 ] || return 1
    echo "已启用 AXT-1800/JDC-AX6600 board-aware 默认 IP (config_generate)"
}

validate_golang_min_version() {
    local makefile="$1"
    local min_major="${2:-1}"
    local min_minor="${3:-27}"
    local go_major_minor go_patch go_major go_minor

    if [[ ! -f "$makefile" ]]; then
        echo "错误: 找不到 golang Makefile: $makefile" >&2
        return 1
    fi

    go_major_minor=$(sed -n 's/^[[:space:]]*GO_VERSION_MAJOR_MINOR[[:space:]]*:=[[:space:]]*\([0-9]\+\.[0-9]\+\).*/\1/p' "$makefile" | head -n 1)
    go_patch=$(sed -n 's/^[[:space:]]*GO_VERSION_PATCH[[:space:]]*:=[[:space:]]*\([0-9]\+\).*/\1/p' "$makefile" | head -n 1)

    if [[ -z "$go_major_minor" ]]; then
        echo "错误: 无法从 $makefile 提取 GO_VERSION_MAJOR_MINOR" >&2
        return 1
    fi

    go_major=${go_major_minor%.*}
    go_minor=${go_major_minor#*.}
    go_patch=${go_patch:-0}

    if (( go_major > min_major )) || (( go_major == min_major && go_minor >= min_minor )); then
        echo "golang feed 版本校验通过: ${go_major}.${go_minor}.${go_patch} (>= ${min_major}.${min_minor}) [Makefile: $makefile]"
        return 0
    fi

    echo "错误: golang feed 版本 ${go_major}.${go_minor}.${go_patch} 低于要求 ${min_major}.${min_minor} (xray-core 需要 go >= ${min_major}.${min_minor})" >&2
    return 1
}

install_sbwml_golang_27_feed() {
    local golang_feed_repo="https://github.com/sbwml/packages_lang_golang"
    local golang_feed_branch="27.x"
    local golang_feed_dir="feeds/packages/lang/golang"
    local golang_makefile=""
    local candidate

    rm -rf "$golang_feed_dir" || { echo "错误: 删除 $golang_feed_dir 失败" >&2; return 1; }
    echo "删除golang"

    git clone --depth 1 -b "$golang_feed_branch" "$golang_feed_repo" "$golang_feed_dir" \
        || { echo "错误: 克隆 golang feed 失败 (repo=$golang_feed_repo branch=$golang_feed_branch)" >&2; return 1; }
    echo "golang feed 克隆完成: $golang_feed_branch"

    # 校验 feed 声明的 Go 版本：Makefile 可能位于 golang/Makefile（sbwml 27.x 实际布局），
    # 也可能直接位于 feed 根目录，两种布局都兼容。
    for candidate in "$golang_feed_dir/golang/Makefile" "$golang_feed_dir/Makefile"; do
        if [[ -f "$candidate" ]]; then
            golang_makefile="$candidate"
            break
        fi
    done
    if [[ -z "$golang_makefile" ]]; then
        echo "错误: 在 $golang_feed_dir 中找不到 golang Makefile (已检查 golang/Makefile 与 Makefile)" >&2
        ls -l "$golang_feed_dir" 2>/dev/null
        return 1
    fi

    validate_golang_min_version "$golang_makefile" 1 27
}

patch_mt3600be_fan_cooling_levels() {
    local dts="target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts"
    python3 - "$dts" <<'PY'
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
levels = [0] + [36] * 36 + list(range(37, 256))
assert len(levels) == 256
line = f"\tcooling-levels = <{' '.join(map(str, levels))}>;"

try:
    if not path.is_file():
        raise ValueError(f"目标 DTS 文件不存在: {path}")
    text = path.read_text()
    if "GL-MT3600BE" not in text:
        raise ValueError(f"目标 DTS 文件不包含 GL-MT3600BE 标识: {path}")

    blocks = list(re.finditer(r"(&fan\s*\{)(.*?)(\n\};)", text, re.S))
    if len(blocks) != 1:
        raise ValueError(f"DTS 中 &fan 节点数量异常 ({len(blocks)}): {path}")

    block = blocks[0]
    prefix, body, suffix = block.group(1), block.group(2), block.group(3)
    if re.search(r"^[ \t]*cooling-levels\b", body, re.M):
        if body.count(line) == 1:
            sys.exit(0)
        new_body, replacements = re.subn(
            r"^[ \t]*cooling-levels\s*=\s*<[^>]*>;",
            line,
            body,
            flags=re.M,
        )
        if replacements != 1:
            raise ValueError(f"&fan 节点中 cooling-levels 数量异常 ({replacements})")
    else:
        status_anchor = '\tstatus = "okay";'
        if body.count(status_anchor) != 1:
            raise ValueError('&fan 节点中 status = "okay"; 锚点缺失或重复')
        new_body = body.replace(status_anchor, f"{status_anchor}\n{line}")

    updated = text[:block.start()] + prefix + new_body + suffix + text[block.end():]
    if updated.count(line) != 1:
        raise ValueError("更新后 DTS cooling-levels 校验失败")

    fd, temporary = tempfile.mkstemp(prefix=".mt3600be_dts.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            os.fchmod(output.fileno(), stat.S_IMODE(path.stat().st_mode))
            output.write(updated)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

    verify_text = path.read_text()
    if verify_text.count(line) != 1:
        raise ValueError("落盘后 DTS cooling-levels 校验失败")
except (OSError, ValueError) as exc:
    print(f"错误: MT3600BE DTS cooling-levels 修改失败: {exc}", file=sys.stderr)
    sys.exit(1)
PY
    [ "$?" -eq 0 ] || return 1
    echo "已为 MT3600BE DTS (&fan) 配置 256 级 cooling-levels"
}

ensure_mt3600be_golang_127() {
    local golang_dir="feeds/packages/lang/golang"
    local values_mk="$golang_dir/golang-values.mk"
    local go127_mk="$golang_dir/golang1.27/Makefile"
    local default_ver default_major default_minor

    if [[ -f "$values_mk" ]]; then
        default_ver=$(sed -n 's/^[[:space:]]*GO_DEFAULT_VERSION[[:space:]]*:=[[:space:]]*\([0-9]\+\.[0-9]\+\).*/\1/p' "$values_mk" | head -n 1)
        if [[ -z "$default_ver" ]]; then
            echo "错误: 无法从 $values_mk 提取 GO_DEFAULT_VERSION" >&2
            return 1
        fi
        default_major=${default_ver%.*}
        default_minor=${default_ver#*.}

        if (( default_major > 1 )) || (( default_major == 1 && default_minor >= 27 )); then
            local active_mk="$golang_dir/golang${default_ver}/Makefile"
            validate_golang_min_version "$active_mk" 1 27 || return 1
            echo "MT3600BE 默认 Go 版本已满足要求: $default_ver ($active_mk)"
            return 0
        fi

        if [[ -f "$go127_mk" ]]; then
            validate_golang_min_version "$go127_mk" 1 27 || return 1
            python3 - "$values_mk" <<'PY'
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
try:
    text = path.read_text()
    updated, count = re.subn(
        r"^([ \t]*GO_DEFAULT_VERSION[ \t]*:=)[ \t]*[0-9]+\.[0-9]+([ \t]*)$",
        r"\g<1>1.27\g<2>",
        text,
        flags=re.M,
    )
    if count != 1:
        raise ValueError(f"golang-values.mk 中 GO_DEFAULT_VERSION 匹配次数异常 ({count})")
    fd, temporary = tempfile.mkstemp(prefix=".golang_values.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            os.fchmod(output.fileno(), stat.S_IMODE(path.stat().st_mode))
            output.write(updated)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    if not re.search(r"^[ \t]*GO_DEFAULT_VERSION[ \t]*:=[ \t]*1\.27[ \t]*$", path.read_text(), re.M):
        raise ValueError("落盘后 GO_DEFAULT_VERSION:=1.27 校验失败")
except (OSError, ValueError) as exc:
    print(f"错误: 更新 golang-values.mk 失败: {exc}", file=sys.stderr)
    sys.exit(1)
PY
            [ "$?" -eq 0 ] || return 1
            if [[ -f "$golang_dir/golang/Makefile" ]]; then
                touch "$golang_dir/golang/Makefile" || return 1
            fi
            echo "MT3600BE 默认 Go 版本切换为 1.27 ($go127_mk)"
            return 0
        fi
    fi

    echo "未检测到带 golang1.27 的 golang-values.mk 布局，回退克隆 sbwml golang 27.x feed..."
    install_sbwml_golang_27_feed || return 1
}

# --- 根据 WORKFLOW_NAME 执行不同的逻辑 ---

# --- 逻辑块 1: 处理 AXT-1800 和 JDC-AX6600 ---
if [[ "$WORKFLOW_NAME" == "AXT-1800" || "$WORKFLOW_NAME" == "JDC-AX6600" || "$WORKFLOW_NAME" == "IPQ60xx-Shared" ]]; then
    echo ">>> 检测到设备: $WORKFLOW_NAME。开始执行 libwrt 的特定修改"

    # 修改默认IP；共享模式用 board-aware config_generate 默认值，不无条件覆盖
    # 已有网络配置，也不在启动时重置 IP。
    if [[ "$WORKFLOW_NAME" == "AXT-1800" ]]; then
        set_default_ip "192.168.8.1" "AXT-1800"
    elif [[ "$WORKFLOW_NAME" == "JDC-AX6600" ]]; then
        set_default_ip "192.168.100.1" "JDC-AX6600"
    elif [[ "$WORKFLOW_NAME" == "IPQ60xx-Shared" ]]; then
        set_board_aware_lan_ip || exit 1
    fi

    # 更新Golang版本：libwrt 25.12.5 自带 go 1.26.4，而 xray-core v26.9.x 的 go.mod
    # 要求 go >= 1.27（GOTOOLCHAIN=local 不允许自动下载工具链），启用 sbwml golang
    # feed 替换，27.x 分支 = Go 1.27.1（openwrt master 同代版本）
    install_sbwml_golang_27_feed || exit 1

    wget https://raw.githubusercontent.com/m0eak/openwrt_patch/refs/heads/main/gl-axt1800/9999-gl-axt1800-dts-change-cooling-level.patch && echo "下载成功" || echo "下载失败"
    mv 9999-gl-axt1800-dts-change-cooling-level.patch ./target/linux/qualcommax/patches-6.12/9999-gl-axt1800-dts-change-cooling-level.patch && echo "移动成功" || echo "移动失败"
    rm -f package/kernel/mac80211/patches/nss/ath11k/999-902-ath11k-fix-WDS-by-disabling-nwds.patch && echo "删除patch1成功"
    rm -f package/kernel/mac80211/patches/nss/subsys/999-775-wifi-mac80211-Changes-for-WDS-MLD.patch && echo "删除patch2成功"

# --- 逻辑块 2: 处理 x86 immortalwrt ---
elif [[ "$WORKFLOW_NAME" == "x86_immortalwrt" ]]; then
    echo ">>> 检测到: $WORKFLOW_NAME。开始执行 x86 immortalwrt 的特定修改"
    
    # immortalwrt 工作流定义了 TAG2，所以 VERSION2 现在是有效的！
    VERSION2=${TAG2#v}
    echo "immortalwrt 当前版本 (VERSION2): $VERSION2"

    # 更新Golang版本（当前已停用，保留注释便于回滚）
    # rm -rf feeds/packages/lang/golang && echo "删除golang"
    # git clone https://github.com/sbwml/packages_lang_golang -b 25.x feeds/packages/lang/golang
    # cat feeds/packages/lang/golang/golang/Makefile

    # 修改默认IP
    set_default_ip "192.168.100.1" "x86"

    # 修改版本号
    if [ -n "$VERSION2" ]; then
        sed -i "s/replace/$VERSION2/g" $GITHUB_WORKSPACE/files/etc/uci-defaults/zzz_m0eak && echo "VERSION替换成功"
    else
        echo "警告: VERSION2 为空，跳过版本号替换。"
    fi

# --- 逻辑块 3: 处理 TR-3000 ---
elif [[ "$WORKFLOW_NAME" == "TR-3000" ]]; then
    echo ">>> 检测到设备: $WORKFLOW_NAME。开始执行 TR-3000 的特定修改"
    #sed -i 's/192.168.6.1/192.168.100.209/g' package/base-files/files/bin/config_generate
    #echo "TR-3000 IP 修改为 192.168.100.209"

# --- 逻辑块 4: 处理 GL-MT3600BE ---
elif [[ "$WORKFLOW_NAME" == "GL-MT3600BE" ]]; then
    echo ">>> 检测到设备: $WORKFLOW_NAME。开始执行 MT3600BE 的特定修改"

    set_default_ip "192.168.9.1" "mt3600be"
    patch_mt3600be_fan_cooling_levels || exit 1
    ensure_mt3600be_golang_127 || exit 1

# --- 逻辑块 5: 处理 GL-MT5000 ---
elif [[ "$WORKFLOW_NAME" == "GL-MT5000" ]]; then
    echo ">>> 检测到设备: $WORKFLOW_NAME。开始执行 MT5000 的特定修改"
    # 源码: GLiNet-Tech/openwrt @ mt5000 (OpenWrt main 6.18, RTL8366UB DSA 驱动已内置内核)
    set_default_ip "192.168.100.1" "mt5000"

else
    echo ">>> 未匹配到任何已知的 WORKFLOW_NAME ('$WORKFLOW_NAME')。跳过所有设备特定的修改"
fi

echo "--- DIY Part 1 脚本执行完毕 ---"
