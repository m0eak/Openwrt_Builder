"""Compute a shallow-clone-safe fingerprint for OpenWrt host tools and toolchain caches."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


MAKE_VARS = (
    "TOOLCHAIN_DIR_NAME",
    "TARGET_CROSS",
    "GCCV",
    "REAL_GNU_TARGET_NAME",
    "TARGET_CFLAGS",
    "TARGET_LDFLAGS",
    "HOST_CFLAGS",
    "HOST_LDFLAGS",
    "tools_enabled",
)

REQUIRED_GIT_PATHS = (
    "tools",
    "toolchain",
)

OPTIONAL_GIT_PATHS = (
    "include/host-build.mk",
    "include/toolchain-build.mk",
    "rules.mk",
)

CORE_CONFIG_SYMBOLS = (
    "AUTOREMOVE",
    "CCACHE",
    "CPU_TYPE",
    "LIBC",
    "TARGET_ARCH_PACKAGES",
    "TARGET_BOARD",
    "TARGET_SUBTARGET",
    "TARGET_SUFFIX",
    "USE_APK",
    "USE_MUSL",
)


def run(*args, cwd=None):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()


def run_git_grep(source, pattern, pathspecs, *, only_matching=False):
    cmd = ["git", "grep", "-h"]
    if only_matching:
        cmd.append("-o")
    cmd.extend(["-E", pattern, "HEAD", "--", *pathspecs])
    result = subprocess.run(cmd, cwd=source, text=True, capture_output=True)
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 1:
        return ""
    raise subprocess.CalledProcessError(
        result.returncode, cmd, output=result.stdout, stderr=result.stderr
    )


def git_object_hash(source, git_path, *, required=False):
    result = subprocess.run(
        ["git", "rev-parse", "--verify", f"HEAD:{git_path}"],
        cwd=source,
        text=True,
        capture_output=True,
    )
    if result.returncode == 0:
        return result.stdout.strip()
    if required:
        raise ValueError(f"missing required git path in OpenWrt source: {git_path}")
    return None


def read_config(source):
    config_path = source / ".config"
    if not config_path.is_file():
        raise ValueError(f"missing OpenWrt .config: {config_path}")
    config = {}
    for line in config_path.read_text().splitlines():
        if line.startswith("CONFIG_") and "=" in line:
            key, value = line.removeprefix("CONFIG_").split("=", 1)
            config[key] = value
    return config


def query_make_vars(source):
    raw = subprocess.check_output(
        ["make", "-s", "-j1", *(f"val.{name}" for name in MAKE_VARS)],
        cwd=source,
        text=True,
    )
    lines = raw.removesuffix("\n").split("\n") if raw else []
    if len(lines) != len(MAKE_VARS):
        raise ValueError(
            f"expected {len(MAKE_VARS)} make values, got {len(lines)}: {lines!r}"
        )
    return dict(zip(MAKE_VARS, lines, strict=True))


def build_payload(source):
    source = Path(source).resolve()
    config = read_config(source)

    trees = {
        path: git_object_hash(source, path, required=True)
        for path in REQUIRED_GIT_PATHS
    }
    for path in OPTIONAL_GIT_PATHS:
        trees[path] = git_object_hash(source, path, required=False)

    declarations = run_git_grep(
        source,
        r"^[[:space:]]*(menu)?config[[:space:]]+",
        ("toolchain/**Config.in", "tools/**Config.in"),
    )
    references = run_git_grep(
        source,
        r"CONFIG_[[:alnum:]_-]+",
        (
            "toolchain/**Makefile",
            "toolchain/**.mk",
            "tools/**Makefile",
            "tools/**.mk",
            "include/host-build.mk",
            "include/toolchain-build.mk",
        ),
        only_matching=True,
    )
    options = {line.split()[1] for line in declarations.splitlines() if len(line.split()) >= 2}
    options.update(line.removeprefix("CONFIG_") for line in references.splitlines() if line)
    options.update(CORE_CONFIG_SYMBOLS)

    payload = {
        "build_root": str(source),
        "host": {
            "automake_117": shutil.which("automake-1.17") is not None,
            "gcc": run("gcc", "-dumpfullversion"),
            "glibc": os.confstr("CS_GNU_LIBC_VERSION"),
            "image_os": os.environ.get("ImageOS", ""),
            "machine": os.uname().machine,
        },
        "make": query_make_vars(source),
        "options": {key: config.get(key) for key in sorted(options)},
        "trees": trees,
    }
    return payload


def compute_fingerprint(source, *, write_json=None):
    payload = build_payload(source)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if write_json is not None:
        Path(write_json).write_text(serialized)
    return hashlib.sha256(serialized.encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="OpenWrt source root directory")
    parser.add_argument(
        "--write-json",
        type=Path,
        default=None,
        help="Optional path to write the canonical fingerprint payload JSON",
    )
    args = parser.parse_args()
    try:
        print(compute_fingerprint(args.source, write_json=args.write_json))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Toolchain cache fingerprint failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
