"""Opt-in IPQ pilot: compile and reuse one audited, architecture-independent APK."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

PACKAGE = "ca-bundle"
RECIPE = Path("package/system/ca-certificates")
PROFILES = {"glinet_gl-axt1800", "jdcloud_re-cs-02"}
BOARD_PREFIX = "CONFIG_TARGET_qualcommax_ipq60xx_DEVICE_"
ABI_KEYS = (
    "CONFIG_TARGET_BOARD", "CONFIG_TARGET_SUBTARGET", "CONFIG_TARGET_ARCH_PACKAGES",
    "CONFIG_USE_APK", "CONFIG_USE_MUSL", "CONFIG_LIBC", "CONFIG_MUSL_VERSION",
    "CONFIG_TARGET_SUFFIX", "CONFIG_TARGET_OPTIMIZATION",
)
VERSION = re.compile(r"[0-9][A-Za-z0-9._+~:-]*")


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def contract(source):
    config = dict(
        line.split("=", 1) for line in (source / ".config").read_text().splitlines()
        if line.startswith("CONFIG_") and "=" in line
    )
    profiles = {key.removeprefix(BOARD_PREFIX) for key, value in config.items()
                if key.startswith(BOARD_PREFIX) and value == "y"}
    if (len(profiles) != 1 or not profiles <= PROFILES
            or config.get("CONFIG_TARGET_MULTI_PROFILE") == "y"
            or config.get("CONFIG_TARGET_PER_DEVICE_ROOTFS") == "y"):
        raise ValueError("the common APK pilot requires one independent IPQ60xx device build")
    required = {
        "CONFIG_TARGET_BOARD": '"qualcommax"',
        "CONFIG_TARGET_SUBTARGET": '"ipq60xx"',
        "CONFIG_TARGET_ARCH_PACKAGES": '"aarch64_cortex-a53"',
        "CONFIG_USE_MUSL": "y",
        "CONFIG_USE_APK": "y",
        "CONFIG_PACKAGE_ca-bundle": "y",
    }
    for key, value in required.items():
        if config.get(key) != value:
            raise ValueError(f"pilot requires {key}={value}")
    if config.get("CONFIG_PACKAGE_ca-certificates") in {"y", "m"}:
        raise ValueError("ca-certificates sibling selected; the pilot only exports ca-bundle")

    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=source, text=True
    ).strip()
    recipe = {}
    for path in sorted((source / RECIPE).rglob("*")):
        if path.is_symlink():
            raise ValueError(f"recipe contains an unverified symlink: {path.name}")
        if path.is_file():
            recipe[path.relative_to(source).as_posix()] = digest(path)
    if (RECIPE / "Makefile").as_posix() not in recipe:
        raise ValueError("ca-bundle recipe is missing")
    return {"source": revision, "abi": {key: config.get(key) for key in ABI_KEYS},
            "recipe": recipe}


def apk_metadata(apk, path):
    result = subprocess.check_output(
        [apk, "--allow-untrusted", "adbdump", path], text=True
    )
    info = dict(re.findall(r"^  (name|version|arch|origin): (\S+)$", result, re.M))
    version = info.get("version", "")
    deps = re.search(r"^  depends:.*\n((?:    - [^\n]+\n)*)", result, re.M)
    dependencies = deps[1].splitlines() if deps else []
    if (not result.startswith("#%SCHEMA: 676B6370\n") or info.get("name") != PACKAGE
            or info.get("arch") != "noarch" or not VERSION.fullmatch(version)
            or info.get("origin") != "feeds/base/system/ca-certificates"
            or any(dep.strip() != "- libc" for dep in dependencies)
            or path.name != f"{PACKAGE}-{version}.apk"):
        raise ValueError("APK is not the allowlisted ca-bundle from the IPQ source tree")
    return version


def package_candidates(source):
    return sorted((source / "bin").rglob(f"{PACKAGE}-*.apk"))


def export(source, bundle):
    metadata = contract(source)
    candidates = package_candidates(source)
    if len(candidates) != 1 or candidates[0].is_symlink():
        raise ValueError("expected exactly one freshly compiled ca-bundle APK")
    path = candidates[0]
    version = apk_metadata(source / "staging_dir/host/bin/apk", path)
    bundle.mkdir()
    shutil.copyfile(path, bundle / path.name)
    (bundle / "package.json").write_text(json.dumps({
        "schema": 1, "name": PACKAGE, "version": version, "arch": "noarch",
        "sha256": digest(path), "contract": metadata,
    }, sort_keys=True, indent=2) + "\n")
    print(f"Exported {path.name}")


def validated_package(bundle):
    proof = bundle / "package.json"
    if not proof.is_file() or proof.is_symlink():
        raise ValueError("missing common APK proof")
    data = json.loads(proof.read_text())
    version = data.get("version", "")
    if (data.get("schema") != 1 or data.get("name") != PACKAGE
            or data.get("arch") != "noarch" or not isinstance(version, str)
            or not VERSION.fullmatch(version)):
        raise ValueError("common APK proof is not for allowlisted ca-bundle")
    path = bundle / f"{PACKAGE}-{version}.apk"
    if {f.name for f in bundle.iterdir()} != {path.name, proof.name}:
        raise ValueError("common bundle contains unexpected files; kmods and other APKs are forbidden")
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        raise ValueError("missing or empty ca-bundle APK")
    if digest(path) != data.get("sha256"):
        raise ValueError("common APK checksum mismatch")
    return path, data


# Keep the original recipe for metadata discovery. On an opted-in device
# compile, register only the verified APK with the native APK rootfs installer.
REUSE_MAKEFILE = r"""ifneq ($(and $(IPQ_COMMON_APK_BUNDLE),$(if $(DUMP),,y)),)
include $(TOPDIR)/rules.mk

.PHONY: compile .compile download check-depends clean-build prereq
compile:
	python3 "$(IPQ_COMMON_APK_SCRIPT)" install "$(IPQ_COMMON_APK_BUNDLE)" "$(PACKAGE_DIR)" "$(PKG_INFO_DIR)"
.compile: compile
download check-depends clean-build prereq:
	@:

else
"""


def prepare(source, bundle):
    path, data = validated_package(bundle)
    if contract(source) != data.get("contract"):
        raise ValueError("ca-bundle recipe, source commit or ABI configuration differs from producer")
    makefile = source / RECIPE / "Makefile"
    original = makefile.read_text()
    makefile.write_text(REUSE_MAKEFILE + original.rstrip() + "\nendif\n")
    print(f"Enabled isolated reuse of {path.name}")


def install(bundle, package_dir, pkg_info):
    path, data = validated_package(bundle)
    package_dir.mkdir(parents=True, exist_ok=True)
    pkg_info.mkdir(parents=True, exist_ok=True)
    if any(p.name != path.name for p in package_dir.glob(f"{PACKAGE}-*.apk")):
        raise ValueError("another ca-bundle version is already present")
    shutil.copyfile(path, package_dir / path.name)
    # libwrt's package/Makefile reads these per-source install selectors.
    (pkg_info / "ca-certificates.default.install").write_text(f"{PACKAGE}\n")
    (pkg_info / "ca-certificates.ipq-common-used").write_text(data["sha256"] + "\n")
    print(f"Imported {path.name} without compiling it")


def verify(source, bundle):
    path, data = validated_package(bundle)
    markers = list((source / "staging_dir").glob(
        "target-*/pkginfo/ca-certificates.ipq-common-used"
    ))
    if len(markers) != 1 or markers[0].read_text().strip() != data["sha256"]:
        raise ValueError("device build did not use the precompiled ca-bundle install target")
    candidates = package_candidates(source)
    if len(candidates) != 1 or candidates[0].name != path.name or digest(candidates[0]) != data["sha256"]:
        raise ValueError("device build did not preserve the exact common APK")
    dest = source / "bin/targets/qualcommax/ipq60xx"
    manifests = list(dest.glob("*.manifest"))
    if len(manifests) != 1:
        raise ValueError("expected a single firmware manifest in the per-device build")
    selected = [fields for line in manifests[0].read_text().splitlines()
                if (fields := line.split()) and fields[0] == PACKAGE]
    if selected != [[PACKAGE, "-", data["version"]]]:
        raise ValueError("firmware manifest did not use the shared ca-bundle version")
    print(f"Firmware manifest and APK SHA-256 agree for {path.name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("export", "prepare", "verify"):
        p = sub.add_parser(name)
        p.add_argument("source", type=Path)
        p.add_argument("bundle", type=Path)
    sub.add_parser("preflight").add_argument("source", type=Path)
    p = sub.add_parser("install")
    p.add_argument("bundle", type=Path)
    p.add_argument("package_dir", type=Path)
    p.add_argument("pkg_info", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "install":
            install(args.bundle, args.package_dir, args.pkg_info)
        elif args.command == "preflight":
            contract(args.source)
        else:
            {"export": export, "prepare": prepare, "verify": verify}[args.command](args.source, args.bundle)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"IPQ common package: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
