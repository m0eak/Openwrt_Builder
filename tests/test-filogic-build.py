import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
PROFILE = "glinet_gl-mt3600be"


def load_helper():
    path = ROOT / "sh/filogic-build.py"
    spec = importlib.util.spec_from_file_location("filogic_build", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(yaml is None, "PyYAML not available")
class WorkflowContractTests(unittest.TestCase):
    def test_source_and_toolchain_come_from_the_same_producer(self):
        workflows = ROOT / ".github/workflows"
        workflow = yaml.safe_load((workflows / "Build filogic.yml").read_text())
        reusable = yaml.safe_load((workflows / "_openwrt-build-device.yml").read_text())
        triggers = workflow[True]
        self.assertEqual(set(triggers), {"schedule", "workflow_dispatch"})
        self.assertEqual(
            triggers["workflow_dispatch"]["inputs"]["validation_only"]["default"], False
        )
        jobs = workflow["jobs"]
        self.assertTrue({"producer", "image", "mt5000", "publish_release"} <= jobs.keys())
        producer, image, mt5000 = (jobs[name] for name in ("producer", "image", "mt5000"))
        self.assertEqual(image["needs"], "producer")
        self.assertTrue(producer["with"]["filogic_toolchain_producer"])
        for output in ("source_commit", "filogic_toolchain_key"):
            self.assertIn(output, reusable[True]["workflow_call"]["outputs"])
            self.assertEqual(image["with"][output], "${{ needs.producer.outputs." + output + " }}")
            self.assertNotIn(output, mt5000["with"])
        for option in ("repo_url", "repo_branch"):
            self.assertEqual(image["with"][option], producer["with"][option])
        self.assertEqual(
            {entry["profile"] for entry in image["strategy"]["matrix"]["include"]},
            {"tenda_be12-pro", PROFILE},
        )
        self.assertEqual(producer["with"]["diy_p2_sh"], "")
        mt3600be_entry = next(
            entry for entry in image["strategy"]["matrix"]["include"]
            if entry["profile"] == PROFILE
        )
        self.assertEqual(mt3600be_entry["diy_p2_sh"], "./sh/scripts-part2.sh")
        self.assertEqual(mt5000["if"], "${{ !inputs.validation_only }}")
        self.assertEqual(jobs["publish_release"]["if"], "${{ success() && !inputs.validation_only }}")
        self.assertEqual(set(jobs["publish_release"]["needs"]), {"image", "mt5000"})
        publish_step = jobs["publish_release"]["steps"][-1]
        self.assertEqual(publish_step["uses"], "./.github/actions/openwrt-publish-release")
        self.assertEqual(publish_step["with"]["artifact-pattern"], "firmware-*")
        steps = {step["name"]: step for step in reusable["jobs"]["build"]["steps"]}
        package_upload = steps["Upload package list artifact"]["with"]
        self.assertEqual(package_upload["name"], "package-list-${{ inputs.device }}")
        self.assertIn("filogic-package-list", package_upload["path"])
        upload = steps["Upload MT7987 toolchain artifact"]["with"]
        download = steps["Download MT7987 toolchain artifact"]["with"]
        self.assertEqual(upload["path"].rstrip("/"), download["path"])
        self.assertEqual(
            upload["name"].replace("steps.filogic-contract.outputs.key", "inputs.filogic_toolchain_key"),
            download["name"],
        )
        self.assertIn("inputs.filogic_profile == ''", steps["Cache toolchain"]["if"])
        self.assertIn("build-tools", steps["Build and archive MT7987 host tools and toolchain"]["run"])
        self.assertIn("stage-images", steps["Verify MT7987 toolchain reuse and firmware"]["run"])
        contract_run = steps["Check MT7987 source and toolchain configuration"]["run"]
        self.assertNotIn("check-dts", contract_run)
        self.assertNotIn("--require-cooling-levels", contract_run)
        part2_text = (ROOT / "sh/scripts-part2.sh").read_text()
        self.assertIn('["https://github.com/JiaY-shi/fancontrol.git"]=""', part2_text)
        self.assertNotIn("github.com/m0eak/fancontrol", part2_text)
        part1_text = (ROOT / "sh/scripts-part1.sh").read_text()
        self.assertNotIn("9999-gl-axt1800-dts-change-cooling-level.patch", part1_text)
        self.assertNotIn("patch_mt3600be_fan_cooling_levels", part1_text)
        zzz_text = (ROOT / "default-settings-m0eak/files/zzz_m0eak").read_text()
        self.assertNotIn("cooling_device1/cur_state", zzz_text)
        self.assertNotIn("hysteresis_temp", zzz_text)
        self.assertNotIn("max_temp", zzz_text)
        self.assertIn("*/cooling_device*/cur_state)", zzz_text)
        self.assertIn("fancontrol.settings.fan_file='auto'", zzz_text)
        self.assertIn("fancontrol.settings.full_speed_temp", zzz_text)
        self.assertIn("fancontrol.settings.hysteresis", zzz_text)


class ConfigurationTests(unittest.TestCase):
    def test_rejects_wrong_radio_and_build_all(self):
        helper = load_helper()
        config = {
            "TARGET_BOARD": '"mediatek"',
            "TARGET_SUBTARGET": '"filogic"',
            "TARGET_ARCH_PACKAGES": '"aarch64_cortex-a53"',
            "TARGET_DEVICE_mediatek_filogic_DEVICE_glinet_gl-mt3600be": "y",
            "TARGET_ROOTFS_INITRAMFS": "y",
            "TARGET_ROOTFS_SQUASHFS": "y",
            "JSON_OVERVIEW_IMAGE_INFO": "y",
            "USE_APK": "y",
            "MTK_WIFI7_CHIP_MT7993": "y",
            "MTK_WIFI7_SKU_TYPE": '"BE3600"',
            "first_card_name": '"MT7993"',
            "PACKAGE_kmod-mt7993": "y",
        } | {"PACKAGE_" + name: "y" for name in (
            "luci", "luci-app-mtwifi-cfg", "luci-app-wifischedule", "wifischedule",
            "luci-app-ttyd", "ttyd",
        )}
        helper.audit_config(config, PROFILE)
        for option, value in (
            ("first_card_name", '"MT7992"'),
            ("PACKAGE_kmod-mt7992", "y"),
            ("USE_APK", "n"),
            ("ALL_KMODS", "y"),
            ("PACKAGE_luci-app-wifischedule", "m"),
        ):
            with self.subTest(option=option), self.assertRaises(ValueError):
                helper.audit_config(config | {option: value}, PROFILE)


class ToolchainRestoreTests(unittest.TestCase):
    def test_reuse_allows_firmware_host_packages_but_checks_producer_stamps(self):
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            bundle = source / "bundle"
            bundle.mkdir()
            contract = {"make": {
                "TOOLCHAIN_DIR_NAME": "toolchain-aarch64_cortex-a53_gcc-14.3.0_musl",
                "tools_enabled": "y",
            }}
            contract_file = source / "contract.json"
            contract_file.write_text(json.dumps(contract))
            (tools, cross) = helper.toolchain_stamps(source, contract)
            host_stamp = tools.with_name(".zstd_installed")
            gcc_stamp = cross.with_name(".gcc_final_installed")
            for stamp in (tools, cross, host_stamp, gcc_stamp):
                stamp.parent.mkdir(parents=True, exist_ok=True)
                stamp.touch()
            (bundle / "installed.json").write_text(
                json.dumps(helper.stamp_snapshot([host_stamp, gcc_stamp]))
            )
            # APK is a firmware host package, installed after the restore.
            tools.with_name(".apk_installed").touch()
            helper.verify_reuse(source, contract_file, bundle)
            host_stamp.unlink()
            with self.assertRaisesRegex(ValueError, r"missing.*\.zstd_installed"):
                helper.verify_reuse(source, contract_file, bundle)
            host_stamp.touch()
            previous = gcc_stamp.stat().st_mtime_ns
            os.utime(gcc_stamp, ns=(previous, previous + 1_000_000_000))
            with self.assertRaisesRegex(ValueError, r"changed.*\.gcc_final_installed"):
                helper.verify_reuse(source, contract_file, bundle)

    def test_rejects_mismatched_contract_and_corrupt_archive_before_extraction(self):
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            bundle = source / "bundle"
            bundle.mkdir()
            contract = source / "contract.json"
            contract.write_text('{"source": "consumer"}')
            producer = bundle / "contract.json"
            producer.write_text('{"source": "producer"}')
            key = hashlib.sha256(producer.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "configuration differs"):
                helper.restore_tools(source, contract, bundle, key)
            contract.write_bytes(producer.read_bytes())
            (bundle / "staging.tar.zst").write_bytes(b"corrupt")
            (bundle / "sha256").write_text(hashlib.sha256(b"original archive").hexdigest())
            with self.assertRaisesRegex(ValueError, "archive checksum mismatch"):
                helper.restore_tools(source, contract, bundle, key)
            self.assertFalse((source / "staging_dir").exists())


class ImageTests(unittest.TestCase):
    def make_output(self, directory, *, generic_manifest):
        target = "openwrt-mediatek-filogic"
        prefix = f"{target}-{PROFILE}"
        manifest = (target if generic_manifest else prefix) + ".manifest"
        records = {}

        def write(name, content):
            (directory / name).write_bytes(content)
            records[name] = hashlib.sha256(content).hexdigest()

        write(manifest, b"kmod-mt7993 - 1\nluci - 1\nluci-app-mtwifi-cfg - 1\n"
              b"luci-app-ttyd - 1\nttyd - 1\nluci-app-wifischedule - 1\nwifischedule - 1\n"
              b"default-settings-m0eak - 1\neasytier - 1\nfancontrol - 1\n"
              b"luci-app-easytier - 1\nluci-app-fancontrol - 1\nluci-app-passwall2 - 1\n"
              b"luci-app-vantage - 1\nluci-app-vantage-aps - 1\nluci-theme-vantage - 1\n")
        images = []
        for suffix, kind, filesystem, content in (
            ("initramfs-kernel.bin", "kernel", "initramfs", b"initramfs image"),
            ("squashfs-sysupgrade.bin", "sysupgrade", "squashfs", b"sysupgrade image"),
        ):
            name = f"{prefix}-{suffix}"
            write(name, content)
            images.append({"name": name, "sha256": records[name], "type": kind,
                           "filesystem": filesystem})
        profiles = {"target": "mediatek/filogic", "arch_packages": "aarch64_cortex-a53",
                    "profiles": {PROFILE: {"image_prefix": prefix, "images": images}}}
        write("profiles.json", json.dumps(profiles).encode())
        for name in ("config.buildinfo", "feeds.buildinfo", "version.buildinfo"):
            write(name, b"build metadata")
        write("mt7987-ram-comb-bl2.bin", b"common helper")
        (directory / "sha256sums").write_text(
            "".join(f"{digest} *{name}\n" for name, digest in records.items())
        )
        return prefix, manifest, images

    def test_single_device_manifests_validate_and_stage_with_unique_names(self):
        helper = load_helper()
        for generic in (True, False):
            with self.subTest(generic=generic), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp) / "input"
                directory.mkdir()
                prefix, original, _ = self.make_output(directory, generic_manifest=generic)
                firmware, package_list = Path(tmp) / "firmware", Path(tmp) / "package-list"
                packageinfo = Path(tmp) / "packageinfo"
                packageinfo.write_text("Package: kmod-hwmon-pwmfan\n@@\n")
                manifest = dict(line.split(" - ", 1) for line in
                                (directory / original).read_text().splitlines())
                installed = manifest | {"kmod-hwmon-pwmfan": "1"}
                with mock.patch.object(helper, "sysupgrade_packages", return_value=installed):
                    helper.stage_images(directory, PROFILE, firmware, package_list,
                                        unsquashfs="unsquashfs4", packageinfo=packageinfo)
                self.assertTrue((directory / original).is_file())
                self.assertTrue((firmware / f"{prefix}.manifest").is_file())
                self.assertFalse((firmware / "mt7987-ram-comb-bl2.bin").exists())
                summed = {
                    line.split()[1].removeprefix("*")
                    for line in (firmware / "sha256sums").read_text().splitlines()
                }
                self.assertEqual(summed, {path.name for path in firmware.iterdir()} - {"sha256sums"})
                helper.verify_images(firmware, PROFILE)
                self.assertEqual((package_list / "packages.txt").read_text().splitlines(), [
                    "luci-app-easytier", "luci-app-fancontrol", "luci-app-mtwifi-cfg",
                    "luci-app-passwall2", "luci-app-ttyd", "luci-app-vantage",
                    "luci-app-vantage-aps", "luci-app-wifischedule",
                ])
                self.assertEqual((package_list / "packages-full.txt").read_text().splitlines(),
                                 sorted(installed))
                self.assertIn("kmod-hwmon-pwmfan - 1", (firmware / f"{prefix}.manifest").read_text())
                for pkg in (
                    "default-settings-m0eak", "luci-app-passwall2", "easytier",
                    "fancontrol", "luci-app-vantage", "luci-app-vantage-aps",
                    "luci-theme-vantage",
                ):
                    with self.subTest(missing_custom=pkg):
                        bad_dir = Path(tmp) / f"missing-{pkg}"
                        bad_dir.mkdir()
                        self.make_output(bad_dir, generic_manifest=False)
                        bad_manifest = bad_dir / f"{prefix}.manifest"
                        bad_manifest.write_text(
                            "".join(
                                line for line in bad_manifest.read_text().splitlines(keepends=True)
                                if line.split()[0] != pkg
                            )
                        )
                        bad_sha = hashlib.sha256(bad_manifest.read_bytes()).hexdigest()
                        bad_sums = bad_dir / "sha256sums"
                        bad_sums.write_text(
                            "".join(
                                f"{bad_sha} *{prefix}.manifest\n"
                                if line.endswith(f"*{prefix}.manifest")
                                else line + "\n"
                                for line in bad_sums.read_text().splitlines()
                            )
                        )
                        with self.assertRaisesRegex(ValueError, pkg):
                            helper.verify_images(bad_dir, PROFILE)
                with mock.patch.object(helper, "sysupgrade_packages",
                                       return_value=installed | {"ttyd": "wrong-version"}):
                    with self.assertRaisesRegex(ValueError, "sysupgrade APK versions.*ttyd"):
                        helper.stage_images(directory, PROFILE, firmware, package_list,
                                            unsquashfs="unsquashfs4", packageinfo=packageinfo)

    def test_selected_packages_use_apk_abi_names_and_reject_missing_apps(self):
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            config, pkginfo = directory / "config", directory / "packageinfo"
            config.write_text("CONFIG_PACKAGE_libnghttp2=y\nCONFIG_PACKAGE_luci-app-ttyd=y\n"
                              "CONFIG_PACKAGE_tt_feature=y\n")
            pkginfo.write_text("Package: libnghttp2\nABI-Version: 14\n@@\n"
                               "Package: luci-app-ttyd\n@@\n")
            helper.check_buildinfo(config, pkginfo, {"libnghttp2-14", "luci-app-ttyd"})
            with self.assertRaisesRegex(ValueError, "missing selected packages: luci-app-ttyd"):
                helper.check_buildinfo(config, pkginfo, {"libnghttp2-14"})

    def test_bad_checksum_or_missing_advertised_image_fails(self):
        helper = load_helper()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            _, _, images = self.make_output(directory, generic_manifest=True)
            image = directory / images[0]["name"]
            image.write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "checksum"):
                helper.verify_images(directory, PROFILE)
            image.unlink()
            with self.assertRaisesRegex(ValueError, "missing"):
                helper.verify_images(directory, PROFILE)


if __name__ == "__main__":
    unittest.main()
