import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

try:
    import yaml
except ImportError:
    yaml = None


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "sh/ipq-common-packages.py"
spec = importlib.util.spec_from_file_location("common_packages", SCRIPT)
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)


class CommonAPKTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.source = Path(directory.name)
        recipe = self.source / common.RECIPE
        recipe.mkdir(parents=True)
        (recipe / "Makefile").write_text("compile:\n\ttouch compile-ran\n")
        self.config = self.source / ".config"
        self.config.write_text(
            "CONFIG_TARGET_qualcommax_ipq60xx_DEVICE_glinet_gl-axt1800=y\n"
            'CONFIG_TARGET_BOARD="qualcommax"\nCONFIG_TARGET_SUBTARGET="ipq60xx"\n'
            'CONFIG_TARGET_ARCH_PACKAGES="aarch64_cortex-a53"\nCONFIG_USE_APK=y\n'
            "CONFIG_USE_MUSL=y\nCONFIG_PACKAGE_ca-bundle=y\n"
        )
        subprocess.run(["git", "init", "-q"], cwd=self.source, check=True)
        subprocess.run([
            "git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "fixture",
        ], cwd=self.source, check=True)
        self.bundle = self.source / "artifact"
        self.bundle.mkdir()
        self.apk = self.bundle / "ca-bundle-20260816-r1.apk"
        self.apk.write_bytes(b"ca-bundle fixture")
        self.digest = hashlib.sha256(self.apk.read_bytes()).hexdigest()
        self.proof = self.bundle / "package.json"
        self.data = {"schema": 1, "name": "ca-bundle", "version": "20260816-r1", "arch": "noarch",
                     "sha256": self.digest, "contract": common.contract(self.source)}
        self.proof.write_text(json.dumps(self.data))

    def test_device_make_target_imports_exact_apk_and_registers_install(self):
        self.config.write_text(self.config.read_text().replace(
            "glinet_gl-axt1800", "jdcloud_re-cs-02"
        ))
        common.prepare(self.source, self.bundle)
        (self.source / "rules.mk").write_text(
            "PACKAGE_DIR := $(TOPDIR)/bin/targets/qualcommax/ipq60xx/packages\n"
            "PKG_INFO_DIR := $(TOPDIR)/staging_dir/target-test/pkginfo\n"
        )
        recipe = self.source / common.RECIPE
        flags = ["make", "-s", "-C", recipe, "compile", f"TOPDIR={self.source}",
                 f"IPQ_COMMON_APK_BUNDLE={self.bundle}", f"IPQ_COMMON_APK_SCRIPT={SCRIPT}"]
        subprocess.run(flags, check=True)
        self.assertFalse((recipe / "compile-ran").exists())
        info = self.source / "staging_dir/target-test/pkginfo"
        self.assertEqual((info / "ca-certificates.default.install").read_text(), "ca-bundle\n")
        output = self.source / "bin/targets/qualcommax/ipq60xx"
        manifest = output / "libwrt-qualcommax-ipq60xx.manifest"
        manifest.write_text("ca-bundle - 20260816-r1\nkmod-mt-example - 1\n")
        common.verify(self.source, self.bundle)
        manifest.write_text("ca-bundle - 20260817-r1\n")
        with self.assertRaisesRegex(ValueError, "manifest"):
            common.verify(self.source, self.bundle)
        subprocess.run(flags + ["DUMP=1"], check=True)
        self.assertTrue((recipe / "compile-ran").exists())

    def test_kmods_mismatch_and_tampering_are_rejected(self):
        for name in ("kmod-example-1.apk", "other-1.apk", "private-key.pem"):
            with self.subTest(name=name):
                extra = self.bundle / name
                extra.touch()
                with self.assertRaisesRegex(ValueError, "unexpected files"):
                    common.validated_package(self.bundle)
                extra.unlink()

        self.proof.write_text(json.dumps(self.data | {"name": "kmod-example"}))
        with self.assertRaisesRegex(ValueError, "allowlisted"):
            common.validated_package(self.bundle)
        self.proof.write_text(json.dumps(self.data))
        self.apk.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "checksum"):
            common.validated_package(self.bundle)

    def test_independent_device_same_source_and_abi_required(self):
        original = self.config.read_text()
        for suffix in ("CONFIG_TARGET_MULTI_PROFILE=y", "CONFIG_TARGET_PER_DEVICE_ROOTFS=y",
                       "CONFIG_PACKAGE_ca-certificates=m", "CONFIG_TARGET_OPTIMIZATION=\"test\""):
            with self.subTest(suffix=suffix):
                self.config.write_text(original + suffix + "\n")
                with self.assertRaises(ValueError):
                    common.prepare(self.source, self.bundle)
        self.config.write_text(original)
        (self.source / common.RECIPE / "Makefile").write_text("# changed recipe")
        with self.assertRaisesRegex(ValueError, "recipe"):
            common.prepare(self.source, self.bundle)


@unittest.skipIf(yaml is None, "PyYAML unavailable")
class WorkflowTests(unittest.TestCase):
    def test_only_ca_bundle_artifact_is_downloaded_by_independent_device_builds(self):
        workflows = ROOT / ".github/workflows"
        pilot = yaml.safe_load((workflows / "Validate IPQ Common Packages.yml").read_text())
        self.assertEqual(set(pilot[True]), {"workflow_call"})
        self.assertEqual(set(pilot["jobs"]), {"packages", "images"})
        producer, images = (pilot["jobs"][name] for name in ("packages", "images"))
        self.assertTrue(producer["with"]["ipq_common_producer"])
        self.assertTrue(images["with"]["ipq_common_consumer"])
        for job in (producer, images):
            self.assertFalse(job["with"].get("shared_build", False))
            self.assertFalse(job["with"].get("producer_validation", False))
        self.assertEqual(images["needs"], "packages")
        workflow = yaml.safe_load((workflows / "_openwrt-build-device.yml").read_text())
        steps = {s["name"]: s for s in workflow["jobs"]["build"]["steps"]}
        self.assertIn("package/system/ca-certificates/compile",
                      steps["Compile the allowlisted IPQ common APK"]["run"])
        upload = steps["Upload IPQ common APK"]["with"]
        download = steps["Download IPQ common APK"]["with"]
        self.assertEqual(upload["name"], download["name"])
        self.assertIn("!inputs.ipq_common_consumer", steps["Cache toolchain"]["if"])


if __name__ == "__main__":
    unittest.main()
