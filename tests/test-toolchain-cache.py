import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]


def load_module(rel_path, name):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(cwd, *args):
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


def create_mock_openwrt_repo(origin_dir, shallow_dir):
    origin_dir.mkdir(parents=True, exist_ok=True)
    git(origin_dir, "init", "-b", "main")
    (origin_dir / "tools/zstd").mkdir(parents=True)
    (origin_dir / "tools/zstd/Makefile").write_text("ifeq ($(CONFIG_USE_ZSTD),y)\nendif\n")
    (origin_dir / "toolchain/gcc").mkdir(parents=True)
    (origin_dir / "toolchain/gcc/Config.in").write_text("config GCC_USE_VERSION_14\n\tbool\n")
    (origin_dir / "toolchain/gcc/Makefile").write_text("PKG_NAME:=gcc\n")
    (origin_dir / "include").mkdir(parents=True)
    (origin_dir / "include/host-build.mk").write_text("HOST_BUILD_PARALLEL:=1\n")
    (origin_dir / "package/base-files").mkdir(parents=True)
    (origin_dir / "package/base-files/Makefile").write_text("PKG_NAME:=base-files\n")
    (origin_dir / "Makefile").write_text(
        "TOOLCHAIN_DIR_NAME ?= toolchain-aarch64_cortex-a53_gcc-14.3.0_musl\n"
        "TARGET_CROSS ?= aarch64-openwrt-linux-musl-\n"
        "GCCV ?= 14.3.0\n"
        "REAL_GNU_TARGET_NAME ?= aarch64-openwrt-linux-musl\n"
        "TARGET_CFLAGS ?= -Os -pipe\n"
        "TARGET_LDFLAGS ?= -L/tmp\n"
        "HOST_CFLAGS ?= -O2\n"
        "HOST_LDFLAGS ?=\n"
        "tools_enabled ?= y\n"
        "val.%:\n"
        "\t@printf '%s\\n' '$($*)'\n"
    )
    git(origin_dir, "add", ".")
    git(origin_dir, "commit", "-m", "initial")

    # Add a second commit touching only package/ so shallow clone HEAD has no tools/toolchain log
    (origin_dir / "package/base-files/Makefile").write_text("PKG_NAME:=base-files\nPKG_RELEASE:=2\n")
    git(origin_dir, "add", ".")
    git(origin_dir, "commit", "-m", "bump base-files")

    subprocess.run(
        ["git", "clone", "--depth", "1", f"file://{origin_dir}", str(shallow_dir)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (shallow_dir / ".config").write_text(
        'CONFIG_TARGET_BOARD="qualcommax"\n'
        'CONFIG_TARGET_SUBTARGET="ipq60xx"\n'
        'CONFIG_TARGET_ARCH_PACKAGES="aarch64_cortex-a53"\n'
        "CONFIG_GCC_USE_VERSION_14=y\n"
        "CONFIG_USE_MUSL=y\n"
        "CONFIG_USE_ZSTD=y\n"
        "CONFIG_PACKAGE_luci-app-passwall2=y\n"
    )


class ToolchainCacheKeyTests(unittest.TestCase):
    def test_shallow_clone_ignores_feeds_custom_packages_and_non_toolchain_config(self):
        mod = load_module("sh/toolchain-cache-key.py", "toolchain_cache_key")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            shallow = root / "openwrt"
            create_mock_openwrt_repo(origin, shallow)

            fp_initial = mod.compute_fingerprint(shallow)

            # Mutate feeds, custom packages, and non-toolchain package selections
            (shallow / "feeds/packages/net/xray").mkdir(parents=True)
            (shallow / "feeds/packages/net/xray/Makefile").write_text("PKG_VERSION:=99.0\n")
            (shallow / "package/custom/luci-app-easytier").mkdir(parents=True)
            (shallow / "package/custom/luci-app-easytier/version.mk").write_text("EASYTIER_VERSION=9.9.9\n")
            with (shallow / ".config").open("a") as f:
                f.write("CONFIG_PACKAGE_luci-app-easytier=y\nCONFIG_PACKAGE_dockerd=y\n")

            fp_after_pkg_churn = mod.compute_fingerprint(shallow)
            self.assertEqual(fp_initial, fp_after_pkg_churn)

    def test_invalidates_on_toolchain_tree_config_make_or_host_changes(self):
        mod = load_module("sh/toolchain-cache-key.py", "toolchain_cache_key")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin"
            shallow = root / "openwrt"
            create_mock_openwrt_repo(origin, shallow)

            base_fp = mod.compute_fingerprint(shallow)

            # 1. Changing ImageOS invalidates cache
            with mock.patch.dict(os.environ, {"ImageOS": "ubuntu24"}):
                self.assertNotEqual(base_fp, mod.compute_fingerprint(shallow))

            # 2. Changing toolchain-referenced CONFIG_* invalidates cache
            cfg = shallow / ".config"
            original_cfg = cfg.read_text()
            cfg.write_text(original_cfg.replace("CONFIG_GCC_USE_VERSION_14=y", "CONFIG_GCC_USE_VERSION_14=n"))
            self.assertNotEqual(base_fp, mod.compute_fingerprint(shallow))
            cfg.write_text(original_cfg)
            self.assertEqual(base_fp, mod.compute_fingerprint(shallow))

            # 3. Changing a file in tools/ committed to HEAD invalidates cache
            (shallow / "tools/zstd/Makefile").write_text("ifeq ($(CONFIG_USE_ZSTD),y)\n# changed\nendif\n")
            git(shallow, "add", "tools/zstd/Makefile")
            git(shallow, "commit", "-m", "update zstd tool")
            self.assertNotEqual(base_fp, mod.compute_fingerprint(shallow))


class FilogicRefreshCacheTests(unittest.TestCase):
    def test_refresh_cached_bundle_updates_contract_and_rejects_corruption(self):
        filogic = load_module("sh/filogic-build.py", "filogic_build")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "mt7987-toolchain"
            bundle.mkdir()
            archive = bundle / "staging.tar.zst"
            archive.write_bytes(b"mock-zstd-archive")
            (bundle / "sha256").write_text(hashlib.sha256(b"mock-zstd-archive").hexdigest() + "\n")
            new_contract = root / "mt7987.json"
            new_contract.write_text(json.dumps({"source": "new-commit-sha"}) + "\n")

            filogic.refresh_cached_bundle(new_contract, bundle)
            self.assertEqual((bundle / "contract.json").read_bytes(), new_contract.read_bytes())

            archive.write_bytes(b"corrupted")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                filogic.refresh_cached_bundle(new_contract, bundle)

            archive.unlink()
            with self.assertRaisesRegex(ValueError, "missing cached toolchain archive"):
                filogic.refresh_cached_bundle(new_contract, bundle)


@unittest.skipIf(yaml is None, "PyYAML not available")
class WorkflowCacheContractTests(unittest.TestCase):
    def test_reusable_workflow_uses_pure_toolchain_cache_and_mt7987_cross_run_cache(self):
        reusable = yaml.safe_load((ROOT / ".github/workflows/_openwrt-build-device.yml").read_text())
        steps = {step["name"]: step for step in reusable["jobs"]["build"]["steps"]}

        # Non-filogic cachewrtbuild step
        fp_step = steps["Fingerprint toolchain cache inputs"]
        self.assertIn("sh/toolchain-cache-key.py", fp_step["run"])
        cache_step = steps["Cache toolchain"]
        self.assertEqual(cache_step["uses"], "HiGarfield/cachewrtbuild@main")
        self.assertIs(cache_step["with"]["ccache"], False)
        self.assertNotIn("hashFiles", cache_step["with"]["mixkey"])
        self.assertNotIn("scripts-part", cache_step["with"]["mixkey"])
        self.assertIn("steps.cache-input.outputs.fingerprint", cache_step["with"]["mixkey"])

        # MT7987 producer cross-run cache steps
        mt_cache = steps["Cache MT7987 toolchain archive"]
        self.assertEqual(mt_cache["uses"], "actions/cache@v4")
        self.assertNotIn("restore-keys", mt_cache["with"])
        self.assertIn("staging.tar.zst", mt_cache["with"]["path"])
        self.assertIn("sha256", mt_cache["with"]["path"])
        self.assertIn("steps.filogic-contract.outputs.cache-key", mt_cache["with"]["key"])

        build_step = steps["Build and archive MT7987 host tools and toolchain"]
        self.assertIn("steps.filogic-toolchain-cache.outputs.cache-hit != 'true'", build_step["if"])

        refresh_step = steps["Refresh MT7987 toolchain contract from cache"]
        self.assertIn("steps.filogic-toolchain-cache.outputs.cache-hit == 'true'", refresh_step["if"])
        self.assertIn("refresh-cache", refresh_step["run"])


if __name__ == "__main__":
    unittest.main()
