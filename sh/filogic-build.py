"""Share native OpenWrt build tools and audit each MT7987 firmware output."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


RADIOS = {"glinet_gl-mt3600be": ("MT7993", "BE3600"), "tenda_be12-pro": ("MT7992", "BE7200")}
MT3600BE_PACKAGES = {"luci-app-ttyd", "ttyd", "luci-app-wifischedule", "wifischedule"}
MT3600BE_CUSTOM_PACKAGES = {
    "default-settings-m0eak",
    "easytier",
    "fancontrol",
    "luci-app-easytier",
    "luci-app-fancontrol",
    "luci-app-passwall2",
    "luci-app-vantage",
    "luci-app-vantage-aps",
    "luci-theme-vantage",
}
MAKE_VARS = (
    "TOOLCHAIN_DIR_NAME", "TARGET_CROSS", "GCCV", "REAL_GNU_TARGET_NAME",
    "TARGET_CFLAGS", "TARGET_LDFLAGS", "HOST_CFLAGS", "HOST_LDFLAGS", "tools_enabled",
)


def run(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def digest(path):
    with path.open("rb") as stream:
        result = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def required_packages(profile, *, include_custom=False):
    chip, _ = RADIOS[profile]
    packages = {"luci", "luci-app-mtwifi-cfg", f"kmod-{chip.lower()}"}
    if chip == "MT7993":
        packages |= MT3600BE_PACKAGES
        if include_custom:
            packages |= MT3600BE_CUSTOM_PACKAGES
    return packages


def audit_config(config, profile):
    chip, sku = RADIOS[profile]
    profiles = {
        key.split("DEVICE_")[-1] for key, value in config.items()
        if value == "y" and key.startswith((
            "TARGET_mediatek_filogic_DEVICE_", "TARGET_DEVICE_mediatek_filogic_DEVICE_",
        ))
    }
    if profiles != {profile}:
        raise ValueError(f"expected exactly the {profile} device in .config")
    required = {
        "TARGET_BOARD": '"mediatek"',
        "TARGET_SUBTARGET": '"filogic"',
        "TARGET_ARCH_PACKAGES": '"aarch64_cortex-a53"',
        "USE_APK": "y",
        "TARGET_ROOTFS_INITRAMFS": "y",
        "TARGET_ROOTFS_SQUASHFS": "y",
        "JSON_OVERVIEW_IMAGE_INFO": "y",
        f"MTK_WIFI7_CHIP_{chip}": "y",
        "MTK_WIFI7_SKU_TYPE": f'"{sku}"',
        "first_card_name": f'"{chip}"',
    } | {f"PACKAGE_{package}": "y" for package in required_packages(profile)}
    for key, value in required.items():
        if config.get(key) != value:
            raise ValueError(f"{profile} requires CONFIG_{key}={value}")
    other_chip = next(other for other, _ in RADIOS.values() if other != chip)
    for key in (
        "ALL", "ALL_KMODS", "ALL_NONSHARED", "BUILDBOT", "EXTERNAL_TOOLCHAIN",
        f"MTK_WIFI7_CHIP_{other_chip}", f"PACKAGE_kmod-{other_chip.lower()}",
    ):
        if config.get(key) in {"y", "m"}:
            raise ValueError(f"{profile} cannot use CONFIG_{key}={config[key]}")


def write_contract(source, profile, destination):
    config = dict(
        line.removeprefix("CONFIG_").split("=", 1)
        for line in (source / ".config").read_text().splitlines()
        if line.startswith("CONFIG_")
    )
    audit_config(config, profile)
    # Follow the selected source's own Kconfig declarations and build inputs.
    declarations = run("git", "grep", "-h", "-E", r"^[[:space:]]*(menu)?config[[:space:]]+",
                       "HEAD", "--", "toolchain/**Config.in", cwd=source)
    references = run("git", "grep", "-h", "-o", "-E", r"CONFIG_[[:alnum:]_-]+",
                     "HEAD", "--", "toolchain/**Makefile", "toolchain/**.mk",
                     "tools/**Makefile", "include/host-build.mk", cwd=source)
    options = {line.split()[1] for line in declarations.splitlines()}
    options.update(line.removeprefix("CONFIG_") for line in references.splitlines())
    options.update(("AUTOREMOVE", "TARGET_SUFFIX", "CPU_TYPE", "LIBC", "USE_MUSL"))
    values = run("make", "-s", "-j1", *(f"val.{name}" for name in MAKE_VARS), cwd=source)
    contract = {
        "source": run("git", "rev-parse", "HEAD", cwd=source),
        "build_root": str(source.resolve()),
        "host": [os.uname().machine, os.environ.get("ImageOS", ""),
                 os.confstr("CS_GNU_LIBC_VERSION"), run("gcc", "-dumpfullversion")],
        "options": {key: config.get(key) for key in sorted(options)},
        "make": dict(zip(MAKE_VARS, values.splitlines(), strict=True)),
    }
    destination.write_text(json.dumps(contract, indent=2, sort_keys=True) + "\n")
    return digest(destination)


def toolchain_paths(source, contract):
    name = contract["make"]["TOOLCHAIN_DIR_NAME"]
    if not re.fullmatch(r"toolchain-aarch64_cortex-a53_gcc-[\d.]+_musl", name):
        raise ValueError(f"unexpected MT7987 toolchain directory: {name}")
    return source / "staging_dir/host", source / "staging_dir" / name


def toolchain_stamps(source, contract):
    host, cross = toolchain_paths(source, contract)
    tools = host / "stamp" / (".tools_compile_" + contract["make"]["tools_enabled"].replace(" ", ""))
    toolchain = cross / "stamp/.toolchain_compile"
    return tools, toolchain


def build_tools(source, contract_file, jobs):
    contract = json.loads(contract_file.read_text())
    targets = [str(stamp) for stamp in toolchain_stamps(source, contract)]
    # This OpenWrt tree's prepare also depends on target/stamp-compile. Ask
    # Make for just the two toolchain stamps to keep device kernels separate.
    if subprocess.run(["make", f"-j{jobs}", *targets], cwd=source).returncode:
        subprocess.run(["make", "-j1", "V=s", *targets], cwd=source, check=True)


def installed_stamps(source, contract):
    host, cross = toolchain_paths(source, contract)
    tools, toolchain = toolchain_stamps(source, contract)
    gcc_stamp = cross / "stamp/.gcc_final_installed"
    for stamp in (tools, toolchain, gcc_stamp):
        if not stamp.is_file():
            raise ValueError(f"missing OpenWrt build stamp: {stamp}")
    return (tools, toolchain), sorted(
        stamp for root in (host, cross) for stamp in (root / "stamp").glob(".*_installed")
    )


def check_binaries(source, contract):
    host, cross = toolchain_paths(source, contract)
    values = contract["make"]
    compiler = cross / "bin" / (values["TARGET_CROSS"] + "gcc")
    if (run(str(compiler), "-dumpmachine") != values["REAL_GNU_TARGET_NAME"]
            or run(str(compiler), "-dumpfullversion") != values["GCCV"]):
        raise ValueError("restored compiler ABI or GCC version differs from OpenWrt configuration")
    run(str(host / "bin/zstd"), "--version")


def pack_tools(source, contract_file, bundle):
    contract = json.loads(contract_file.read_text())
    paths = toolchain_paths(source, contract)
    installed_stamps(source, contract)
    check_binaries(source, contract)
    bundle.mkdir(parents=True, exist_ok=True)
    archive = bundle / "staging.tar.zst"
    subprocess.run(
        ["tar", "-I", "zstd -T2 -3", "--exclude=staging_dir/host/.prereq-build",
         "-cf", str(archive), *(str(path.relative_to(source)) for path in paths)],
        cwd=source, check=True,
    )
    (bundle / "contract.json").write_bytes(contract_file.read_bytes())
    (bundle / "sha256").write_text(digest(archive) + "\n")


def stamp_snapshot(stamps):
    return {
        str(stamp): [stamp.stat().st_ino, stamp.stat().st_mtime_ns]
        for stamp in stamps
    }


def refresh_cached_bundle(contract_file, bundle):
    archive = bundle / "staging.tar.zst"
    checksum_file = bundle / "sha256"
    if not archive.is_file() or not archive.stat().st_size:
        raise ValueError(f"missing cached toolchain archive: {archive}")
    if not checksum_file.is_file() or not checksum_file.stat().st_size:
        raise ValueError(f"missing cached toolchain checksum: {checksum_file}")
    if digest(archive) != checksum_file.read_text().strip():
        raise ValueError("cached toolchain archive checksum mismatch")
    (bundle / "contract.json").write_bytes(contract_file.read_bytes())


def restore_tools(source, contract_file, bundle, expected_key):
    if digest(contract_file) != expected_key:
        raise ValueError("OpenWrt source, host ABI or toolchain configuration differs from producer")
    if digest(bundle / "contract.json") != expected_key:
        raise ValueError("toolchain artifact does not match the producer key")
    archive = bundle / "staging.tar.zst"
    if digest(archive) != (bundle / "sha256").read_text().strip():
        raise ValueError("toolchain archive checksum mismatch")
    subprocess.run(["tar", "--zstd", "-xf", str(archive)], cwd=source, check=True)
    contract = json.loads(contract_file.read_text())
    check_binaries(source, contract)
    completion_stamps, stamps = installed_stamps(source, contract)
    # OpenWrt's timestamp.pl compares the aggregate stamps against the fresh
    # checkout. Mark the verified same-source tools current after extraction.
    for stamp in completion_stamps:
        stamp.touch()
    (bundle / "installed.json").write_text(json.dumps(stamp_snapshot(stamps)))


def verify_reuse(source, contract_file, bundle):
    contract = json.loads(contract_file.read_text())
    _, stamps = installed_stamps(source, contract)
    producer_stamps = json.loads((bundle / "installed.json").read_text())
    if not producer_stamps:
        raise ValueError("missing producer stamp snapshot")
    current_stamps = stamp_snapshot(stamps)
    # Packages such as apk and fwtool install their own host tools while
    # building firmware. New stamps do not change what the producer supplied.
    missing = sorted(producer_stamps.keys() - current_stamps.keys())
    changed = sorted(
        stamp for stamp in producer_stamps.keys() & current_stamps.keys()
        if producer_stamps[stamp] != current_stamps[stamp]
    )
    if missing or changed:
        details = []
        for label, paths in (("missing", missing), ("changed", changed)):
            if paths:
                details.append(f"{label}: " + ", ".join(os.path.relpath(path, source) for path in paths))
        raise ValueError("producer tools or cross toolchain were not reused (" + "; ".join(details) + ")")
    print("Reused producer host tools and cross toolchain")


def verify_images(directory, profile):
    checksums_file = directory / "sha256sums"
    records = {}
    for line in checksums_file.read_text().splitlines():
        sha256, name = line.split(maxsplit=1)
        name = name.removeprefix("*")
        if Path(name).name != name or name in records:
            raise ValueError(f"invalid sha256sums entry: {name}")
        records[name] = sha256

    def verify_file(name, profile_sha256=None):
        path = directory / name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"missing or empty firmware output: {name}")
        actual = digest(path)
        if actual != records.get(name) or (profile_sha256 is not None and actual != profile_sha256):
            raise ValueError(f"checksum mismatch for {name}")
        return path

    metadata = json.loads(verify_file("profiles.json").read_text())
    if metadata["target"] != "mediatek/filogic" or metadata["arch_packages"] != "aarch64_cortex-a53":
        raise ValueError("unexpected target or architecture in profiles.json")
    if set(metadata["profiles"]) != {profile}:
        raise ValueError(f"profiles.json must describe only {profile}")
    device = metadata["profiles"][profile]
    prefix = device["image_prefix"]
    if Path(prefix).name != prefix or not prefix.endswith(f"-{profile}"):
        raise ValueError(f"invalid image prefix for {profile}: {prefix}")
    expected = {f"{prefix}-initramfs-kernel.bin", f"{prefix}-squashfs-sysupgrade.bin"}
    files = {}
    for image in device["images"]:
        name = image["name"]
        if Path(name).name != name or not name.startswith(f"{prefix}-") or not image["sha256"]:
            raise ValueError(f"invalid profile image for {profile}: {name}")
        if name in files:
            raise ValueError(f"profile declares a duplicate image: {name}")
        files[name] = verify_file(name, image["sha256"])
        expected.discard(name)
    if expected:
        raise ValueError(f"profiles.json is missing {', '.join(sorted(expected))}")

    qualified = f"{prefix}.manifest"
    generic = f"{prefix.removesuffix('-' + profile)}.manifest"
    manifests = {path.name for path in directory.glob("*.manifest")}
    if manifests not in ({qualified}, {generic}):
        raise ValueError(f"expected one manifest for {profile}, found {sorted(manifests)}")
    manifest = verify_file(manifests.pop())
    packages = {line.split()[0] for line in manifest.read_text().splitlines() if line.strip()}
    missing = required_packages(profile, include_custom=True) - packages
    if missing:
        raise ValueError(f"{profile} manifest is missing {', '.join(sorted(missing))}")
    other_chip = next(other for other, _ in RADIOS.values() if other != RADIOS[profile][0])
    if f"kmod-{other_chip.lower()}" in packages:
        raise ValueError(f"{profile} manifest includes the other device's Wi-Fi driver")
    files[qualified] = manifest
    for name in ("profiles.json", "config.buildinfo", "feeds.buildinfo", "version.buildinfo"):
        files[name] = verify_file(name)
    return files, records, packages


def sysupgrade_packages(image, profile, unsquashfs):
    # OpenWrt's target-level manifest can omit device-specific packages.
    # Read only the APK database from the root filesystem actually shipped.
    with tempfile.TemporaryDirectory(prefix="filogic-rootfs-") as tmp:
        rootfs = Path(tmp) / "root.squashfs"
        with tarfile.open(image, "r:") as archive:
            member = archive.getmember(f"sysupgrade-{profile}/root")
            if not member.isfile() or member.size == 0:
                raise ValueError(f"{profile} sysupgrade has no firmware root filesystem")
            with archive.extractfile(member) as entry, rootfs.open("wb") as output:
                shutil.copyfileobj(entry, output)
        database = subprocess.check_output(
            [unsquashfs, "-cat", rootfs, "lib/apk/db/installed"],
            encoding="utf-8", errors="replace",
        )
    packages = {}
    for record in database.strip().split("\n\n"):
        name = re.search(r"^P:(\S+)$", record, re.M)
        version = re.search(r"^V:(\S+)$", record, re.M)
        if not name or not version or name[1] in packages:
            raise ValueError(f"{profile} sysupgrade has an invalid APK database")
        packages[name[1]] = version[1]
    return packages


def check_buildinfo(config, packageinfo, packages):
    selected = set(re.findall(r"^CONFIG_PACKAGE_([\w.+-]+)=y$", config.read_text(), re.M))
    metadata = packageinfo.read_text(encoding="utf-8", errors="replace")
    names = re.split(r"^Package: ", metadata, flags=re.M)[1:]
    if not names:
        raise ValueError("missing OpenWrt package metadata")
    missing = set()
    for block in names:
        name, _, fields = block.partition("\n")
        if name not in selected or name in packages:
            continue
        abi = re.search(r"^ABI-Version: (\S+)$", fields.split("\n@@", 1)[0], re.M)
        if abi and not name.startswith("kmod-"):
            suffix = ("-" if name[-1].isdigit() else "") + abi[1]
            if name + suffix in packages:
                continue
        missing.add(name)
    if missing:
        raise ValueError("sysupgrade is missing selected packages: " + ", ".join(sorted(missing)))


def stage_images(directory, profile, firmware, package_list, *, unsquashfs, packageinfo):
    files, records, _ = verify_images(directory, profile)
    name = next(name for name in files if name.endswith(".manifest"))
    sysupgrade = files[name.removesuffix(".manifest") + "-squashfs-sysupgrade.bin"]
    packages = sysupgrade_packages(sysupgrade, profile, unsquashfs)
    other_chip = next(chip for chip, _ in RADIOS.values() if chip != RADIOS[profile][0])
    if f"kmod-{other_chip.lower()}" in packages:
        raise ValueError(f"{profile} sysupgrade includes the other device's Wi-Fi driver")
    expected = dict(line.split(" - ", 1) for line in files[name].read_text().splitlines() if line.strip())
    mismatched = sorted(pkg for pkg, version in expected.items() if packages.get(pkg) != version)
    if mismatched:
        raise ValueError(f"{profile} sysupgrade APK versions differ from its build manifest: "
                         + ", ".join(mismatched))
    check_buildinfo(files["config.buildinfo"], packageinfo, packages)

    firmware.mkdir()
    package_list.mkdir()
    staged_hashes = {}
    for name, path in sorted(files.items()):
        dest = firmware / name
        if name.endswith(".manifest"):
            dest.write_text("".join(f"{pkg} - {version}\n" for pkg, version in sorted(packages.items())))
            staged_hashes[name] = digest(dest)
        else:
            shutil.copy2(path, dest)
            staged_hashes[name] = records[path.name]
    (firmware / "sha256sums").write_text(
        "".join(f"{sha256} *{name}\n" for name, sha256 in staged_hashes.items())
    )
    for name, contents in (
        ("packages.txt", (pkg for pkg in packages if pkg.startswith("luci-app-"))),
        ("packages-full.txt", packages),
    ):
        (package_list / name).write_text("".join(f"{pkg}\n" for pkg in sorted(contents)))
    print(f"{profile}: verified {len(files)} release files and {len(packages)} packages")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    contract = commands.add_parser("contract")
    contract.add_argument("source", type=Path)
    contract.add_argument("profile", choices=RADIOS)
    contract.add_argument("contract", type=Path)
    build = commands.add_parser("build-tools")
    build.add_argument("source", type=Path)
    build.add_argument("contract", type=Path)
    build.add_argument("--jobs", type=int, required=True)
    refresh = commands.add_parser("refresh-cache")
    refresh.add_argument("contract", type=Path)
    refresh.add_argument("bundle", type=Path)
    for name in ("pack", "restore", "verify-reuse"):
        tools = commands.add_parser(name)
        tools.add_argument("source", type=Path)
        tools.add_argument("contract", type=Path)
        tools.add_argument("bundle", type=Path)
        if name == "restore":
            tools.add_argument("key")
    for name in ("verify-images", "stage-images"):
        verify = commands.add_parser(name)
        verify.add_argument("directory", type=Path)
        verify.add_argument("profile", choices=RADIOS)
        if name == "stage-images":
            verify.add_argument("firmware", type=Path)
            verify.add_argument("package_list", type=Path)
            verify.add_argument("--unsquashfs", required=True, type=Path)
            verify.add_argument("--packageinfo", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == "contract":
            print(write_contract(args.source, args.profile, args.contract))
        elif args.command == "build-tools":
            build_tools(args.source.resolve(), args.contract, args.jobs)
        elif args.command == "refresh-cache":
            refresh_cached_bundle(args.contract, args.bundle)
        elif args.command == "pack":
            pack_tools(args.source, args.contract, args.bundle)
        elif args.command == "restore":
            restore_tools(args.source, args.contract, args.bundle, args.key)
        elif args.command == "verify-reuse":
            verify_reuse(args.source, args.contract, args.bundle)
        elif args.command == "stage-images":
            stage_images(args.directory, args.profile, args.firmware, args.package_list,
                         unsquashfs=args.unsquashfs, packageinfo=args.packageinfo)
        else:
            verify_images(args.directory, args.profile)
    except (KeyError, OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        print(f"Filogic validation failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
