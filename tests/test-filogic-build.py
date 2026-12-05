import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tarfile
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
        self.assertIn("check-dts", contract_run)
        self.assertIn("--require-cooling-levels", contract_run)


def fdt_u32(*values):
    return struct.pack(f">{len(values)}I", *values)


def fdt_strs(*items):
    return b"".join(item.encode("utf-8") + b"\x00" for item in items)


def build_fdt(root):
    strings = bytearray()
    string_offsets = {}
    struct_buf = bytearray()

    def add_string(name):
        if name not in string_offsets:
            string_offsets[name] = len(strings)
            strings.extend(name.encode("utf-8") + b"\x00")
        return string_offsets[name]

    def pad4(buf):
        rem = len(buf) % 4
        if rem:
            buf.extend(b"\x00" * (4 - rem))

    def emit_node(node):
        struct_buf.extend(struct.pack(">I", 1))
        struct_buf.extend(node["name"].encode("utf-8") + b"\x00")
        pad4(struct_buf)
        for key, value in node.get("props", {}).items():
            struct_buf.extend(struct.pack(">3I", 3, len(value), add_string(key)))
            struct_buf.extend(value)
            pad4(struct_buf)
        for child in node.get("children", []):
            emit_node(child)
        struct_buf.extend(struct.pack(">I", 2))

    emit_node(root)
    struct_buf.extend(struct.pack(">I", 9))
    off_struct = 56
    off_strings = off_struct + len(struct_buf)
    totalsize = off_strings + len(strings)
    header = struct.pack(
        ">10I",
        0xD00DFEED, totalsize, off_struct, off_strings, 40,
        17, 16, 0, len(strings), len(struct_buf),
    )
    return header + (b"\x00" * 16) + bytes(struct_buf) + bytes(strings)


def make_mt3600be_dtb(helper, *, levels=None, fan_status="okay",
                      compat=("glinet,gl-mt3600be", "mediatek,mt7987a"),
                      partitions=None, ubi_compat="linux,ubi"):
    levels = helper.MT3600BE_COOLING_LEVELS if levels is None else levels
    partitions = helper.MT3600BE_PARTITIONS if partitions is None else partitions
    part_children = []
    for label, (offset, size) in partitions.items():
        props = {"label": fdt_strs(label), "reg": fdt_u32(offset, size)}
        if label == "ubi" and ubi_compat:
            props["compatible"] = fdt_strs(ubi_compat)
        part_children.append({"name": f"partition@{offset:x}", "props": props, "children": []})
    root = {
        "name": "",
        "props": {"compatible": fdt_strs(*compat)},
        "children": [
            {
                "name": "pwm-fan",
                "props": {
                    "compatible": fdt_strs("pwm-fan"),
                    "status": fdt_strs(fan_status),
                    "cooling-levels": fdt_u32(*levels),
                },
                "children": [],
            },
            {
                "name": "spi@11009000",
                "props": {},
                "children": [
                    {
                        "name": "flash@0",
                        "props": {"compatible": fdt_strs("spi-nand")},
                        "children": [
                            {
                                "name": "partitions",
                                "props": {"compatible": fdt_strs("fixed-partitions")},
                                "children": part_children,
                            }
                        ],
                    }
                ],
            },
        ],
    }
    return build_fdt(root)


def make_fit_image(dtb_blob, *, compression="none", include_fdt=True):
    images = [
        {"name": "kernel-1", "props": {"type": fdt_strs("kernel"), "data": b"kernel"}, "children": []},
    ]
    if include_fdt:
        images.append({
            "name": "fdt-1",
            "props": {
                "type": fdt_strs("flat_dt"),
                "compression": fdt_strs(compression),
                "data": dtb_blob,
            },
            "children": [],
        })
    return build_fdt({
        "name": "",
        "props": {"description": fdt_strs("test FIT")},
        "children": [{"name": "images", "props": {}, "children": images}],
    })


def make_sysupgrade_tar(kernel_blob, profile=PROFILE):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:") as archive:
        info = tarfile.TarInfo(f"sysupgrade-{profile}/kernel")
        info.size = len(kernel_blob)
        archive.addfile(info, io.BytesIO(kernel_blob))
    return buf.getvalue()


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
              b"luci-app-vantage - 1\nluci-theme-vantage - 1\n")
        helper = load_helper()
        fit_blob = make_fit_image(make_mt3600be_dtb(helper))
        sysupgrade_blob = make_sysupgrade_tar(fit_blob)
        images = []
        for suffix, kind, filesystem, content in (
            ("initramfs-kernel.bin", "kernel", "initramfs", fit_blob),
            ("squashfs-sysupgrade.bin", "sysupgrade", "squashfs", sysupgrade_blob),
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
                    "luci-app-wifischedule",
                ])
                self.assertEqual((package_list / "packages-full.txt").read_text().splitlines(),
                                 sorted(installed))
                self.assertIn("kmod-hwmon-pwmfan - 1", (firmware / f"{prefix}.manifest").read_text())
                for pkg in (
                    "default-settings-m0eak", "luci-app-passwall2", "easytier",
                    "fancontrol", "luci-app-vantage", "luci-theme-vantage",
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


class DeviceTreeContractTests(unittest.TestCase):
    def make_dts_source(self, root, *, dts_dir="../dts", cooling_levels=None,
                        ubi_offset=0x800000, ubi_size=0x1D800000, extra_patch=None):
        mediatek = root / "target/linux/mediatek"
        (mediatek / "image").mkdir(parents=True, exist_ok=True)
        (mediatek / "dts").mkdir(parents=True, exist_ok=True)
        (mediatek / "patches-6.12").mkdir(parents=True, exist_ok=True)
        (mediatek / "image/filogic.mk").write_text(
            "define Device/glinet_gl-mt3600be\n"
            "  DEVICE_DTS := mt7987a-glinet-gl-mt3600be\n"
            f"  DEVICE_DTS_DIR := {dts_dir}\n"
            "endef\n"
        )
        cooling_line = f"\tcooling-levels = <{cooling_levels}>;\n" if cooling_levels is not None else ""
        (mediatek / "dts/mt7987a-glinet-gl-mt3600be.dts").write_text(
            '/dts-v1/;\n/ {\n'
            '\tmodel = "GL.iNet GL-MT3600BE";\n'
            '\tcompatible = "glinet,gl-mt3600be", "mediatek,mt7987a", "mediatek,mt7987";\n'
            '};\n\n'
            '&fan {\n'
            '\tfan-supply = <&fan_3p3v>;\n'
            '\tpwms = <&pwm 1 50000 0>;\n'
            '\tstatus = "okay";\n'
            f'{cooling_line}'
            '};\n\n'
            '&spi2 {\n'
            '\tflash@0 {\n'
            '\t\tcompatible = "spi-nand";\n'
            '\t\tpartitions {\n'
            '\t\t\tcompatible = "fixed-partitions";\n'
            '\t\t\tpartition@0 { label = "BL2"; reg = <0x0 0x100000>; };\n'
            '\t\t\tpartition@100000 { label = "u-boot-env"; reg = <0x100000 0x80000>; };\n'
            '\t\t\tpartition@180000 { label = "Factory"; reg = <0x180000 0x400000>; };\n'
            '\t\t\tpartition@580000 { label = "FIP"; reg = <0x580000 0x200000>; };\n'
            '\t\t\tpartition@780000 { label = "log"; reg = <0x780000 0x40000>; };\n'
            '\t\t\tpartition@7c0000 { label = "CFG"; reg = <0x7c0000 0x40000>; };\n'
            f'\t\t\tpartition@800000 {{ label = "ubi"; reg = <0x{ubi_offset:x} 0x{ubi_size:x}>; compatible = "linux,ubi"; }};\n'
            '\t\t};\n'
            '\t};\n'
            '};\n'
        )
        if extra_patch is not None:
            (mediatek / "patches-6.12/999-mt7987-test.patch").write_text(extra_patch)

    def test_dts_contract_accepts_valid_upstream_and_patched_trees_and_rejects_drift(self):
        helper = load_helper()
        patched_levels = " ".join(map(str, helper.MT3600BE_COOLING_LEVELS))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_dts_source(root)
            helper.check_dts(root, PROFILE, require_cooling_levels=False)
            with self.assertRaisesRegex(ValueError, "256-level cooling-levels"):
                helper.check_dts(root, PROFILE, require_cooling_levels=True)

            self.make_dts_source(root, cooling_levels=patched_levels)
            helper.check_dts(root, PROFILE, require_cooling_levels=True)

            # Removed cooling-device line in a patch must not false-positive.
            self.make_dts_source(
                root,
                cooling_levels=patched_levels,
                extra_patch="-cooling-device = <&fan 0 1>;\n+cooling-device = <&cpu0 0 1>;\n",
            )
            helper.check_dts(root, PROFILE, require_cooling_levels=True)

            for label, kwargs, pattern in (
                ("dts_dir", {"dts_dir": "dts"}, "DEVICE_DTS_DIR drifted"),
                ("ubi_offset", {"ubi_offset": 0x900000}, "partitions drifted"),
                ("ubi_size", {"ubi_size": 0x10000000}, "partitions drifted"),
                ("old_levels", {"cooling_levels": "0 128 255", "require": True}, "256-level cooling-levels"),
                ("fan_thermal", {"extra_patch": "+cooling-device = <&fan 1 1>;\n"}, "conflicting &fan"),
            ):
                with self.subTest(case=label):
                    sub = root / label
                    clean_kwargs = {k: v for k, v in kwargs.items() if k != "require"}
                    self.make_dts_source(sub, **clean_kwargs)
                    with self.assertRaisesRegex(ValueError, pattern):
                        helper.check_dts(sub, PROFILE, require_cooling_levels=kwargs.get("require", False))

        real_source = Path("/home/m0eak/lobehub-work-dir/be12pro-mt798x-rebase")
        if (real_source / "target/linux/mediatek/dts/mt7987a-glinet-gl-mt3600be.dts").is_file():
            helper.check_dts(real_source, PROFILE, require_cooling_levels=False)

    def test_fit_and_dtb_readback_validates_firmware_and_rejects_bad_blobs(self):
        helper = load_helper()
        good_dtb = make_mt3600be_dtb(helper)
        helper.verify_mt3600be_dtb(helper.extract_fit_dtb(make_fit_image(good_dtb)), label="inline")

        # External FIT variants: data-position and data-offset.
        for prop_name in ("data-position", "data-offset"):
            with self.subTest(fit_layout=prop_name):
                base_fit = build_fdt({
                    "name": "",
                    "props": {},
                    "children": [{
                        "name": "images",
                        "props": {},
                        "children": [{
                            "name": "fdt-1",
                            "props": {
                                "type": fdt_strs("flat_dt"),
                                prop_name: fdt_u32(0),
                                "data-size": fdt_u32(len(good_dtb)),
                            },
                            "children": [],
                        }],
                    }],
                })
                padded = base_fit + (b"\x00" * ((4 - len(base_fit) % 4) % 4))
                payload_pos = len(padded)
                payload_val = payload_pos if prop_name == "data-position" else 0
                header_fit = build_fdt({
                    "name": "",
                    "props": {},
                    "children": [{
                        "name": "images",
                        "props": {},
                        "children": [{
                            "name": "fdt-1",
                            "props": {
                                "type": fdt_strs("flat_dt"),
                                prop_name: fdt_u32(payload_val),
                                "data-size": fdt_u32(len(good_dtb)),
                            },
                            "children": [],
                        }],
                    }],
                })
                assert len(header_fit) == len(base_fit)
                ext_fit = header_fit + (b"\x00" * ((4 - len(header_fit) % 4) % 4)) + good_dtb
                self.assertEqual(helper.extract_fit_dtb(ext_fit), good_dtb)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            prefix = f"openwrt-mediatek-filogic-{PROFILE}"
            manifest = tmp_dir / f"{prefix}.manifest"
            manifest.write_text("dummy")
            initramfs = tmp_dir / f"{prefix}-initramfs-kernel.bin"
            sysupgrade = tmp_dir / f"{prefix}-squashfs-sysupgrade.bin"
            good_fit = make_fit_image(good_dtb)
            initramfs.write_bytes(good_fit)
            sysupgrade.write_bytes(make_sysupgrade_tar(good_fit))
            files = {
                f"{prefix}.manifest": manifest,
                initramfs.name: initramfs,
                sysupgrade.name: sysupgrade,
            }
            helper.verify_firmware_dtb(files, PROFILE)
            # Non-MT3600BE profiles (e.g. tenda_be12-pro) must not be parsed as MT3600BE FIT.
            helper.verify_firmware_dtb(files, "tenda_be12-pro")

            for label, dtb_fn, pattern in (
                ("wrong_levels", lambda: make_mt3600be_dtb(helper, levels=(0, 128, 255)), "cooling-levels mismatch"),
                ("disabled_fan", lambda: make_mt3600be_dtb(helper, fan_status="disabled"), "status is not okay"),
                ("wrong_compat", lambda: make_mt3600be_dtb(helper, compat=("other,board",)), "compatible missing"),
                ("shifted_factory", lambda: make_mt3600be_dtb(
                    helper, partitions=helper.MT3600BE_PARTITIONS | {"Factory": (0x200000, 0x400000)}
                ), "partitions mismatch"),
                ("shifted_ubi", lambda: make_mt3600be_dtb(
                    helper, partitions=helper.MT3600BE_PARTITIONS | {"ubi": (0x900000, 0x1D800000)}
                ), "partitions mismatch"),
            ):
                with self.subTest(bad_dtb=label):
                    sysupgrade.write_bytes(make_sysupgrade_tar(make_fit_image(dtb_fn())))
                    with self.assertRaisesRegex(ValueError, pattern):
                        helper.verify_firmware_dtb(files, PROFILE)

            sysupgrade.write_bytes(make_sysupgrade_tar(make_fit_image(good_dtb, include_fdt=False)))
            with self.assertRaisesRegex(ValueError, "flat_dt"):
                helper.verify_firmware_dtb(files, PROFILE)

    @unittest.skipIf(shutil.which("dtc") is None, "dtc not available")
    def test_real_dtc_compiled_fit_and_dtb_pass_readback(self):
        helper = load_helper()
        levels = " ".join(map(str, helper.MT3600BE_COOLING_LEVELS))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dts = root / "mt3600be.dts"
            dtb = root / "mt3600be.dtb"
            its = root / "fit.its"
            itb = root / "fit.itb"
            dts.write_text(
                '/dts-v1/;\n/ {\n'
                '\tcompatible = "glinet,gl-mt3600be", "mediatek,mt7987a";\n'
                '\tpwm-fan {\n'
                '\t\tcompatible = "pwm-fan";\n'
                '\t\tstatus = "okay";\n'
                f'\t\tcooling-levels = <{levels}>;\n'
                '\t};\n'
                '\tspi@11009000 {\n'
                '\t\tflash@0 {\n'
                '\t\t\tcompatible = "spi-nand";\n'
                '\t\t\tpartitions {\n'
                '\t\t\t\tcompatible = "fixed-partitions";\n'
                '\t\t\t\tpartition@0 { label = "BL2"; reg = <0x0 0x100000>; read-only; };\n'
                '\t\t\t\tpartition@100000 { label = "u-boot-env"; reg = <0x100000 0x80000>; };\n'
                '\t\t\t\tpartition@180000 { label = "Factory"; reg = <0x180000 0x400000>; read-only; };\n'
                '\t\t\t\tpartition@580000 { label = "FIP"; reg = <0x580000 0x200000>; read-only; };\n'
                '\t\t\t\tpartition@780000 { label = "log"; reg = <0x780000 0x40000>; read-only; };\n'
                '\t\t\t\tpartition@7c0000 { label = "CFG"; reg = <0x7c0000 0x40000>; read-only; };\n'
                '\t\t\t\tpartition@800000 { label = "ubi"; reg = <0x800000 0x1d800000>; compatible = "linux,ubi"; };\n'
                '\t\t\t};\n'
                '\t\t};\n'
                '\t};\n'
                '};\n'
            )
            subprocess.run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(dtb), str(dts)], check=True)
            its.write_text(
                '/dts-v1/;\n/ {\n'
                '\timages {\n'
                '\t\tfdt-1 {\n'
                '\t\t\tdescription = "MT3600BE DTB";\n'
                f'\t\t\tdata = /incbin/("{dtb}");\n'
                '\t\t\ttype = "flat_dt";\n'
                '\t\t\tcompression = "none";\n'
                '\t\t};\n'
                '\t};\n'
                '};\n'
            )
            subprocess.run(["dtc", "-I", "dts", "-O", "dtb", "-o", str(itb), str(its)], check=True)
            helper.verify_mt3600be_dtb(helper.extract_fit_dtb(itb.read_bytes()), label="real-dtc")


if __name__ == "__main__":
    unittest.main()
