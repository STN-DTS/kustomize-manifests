"""Static Kustomize manifest tests for components/redis and examples/redis/overlays/dev.

Run standalone (no container runtime required):
    python3 -m unittest tests/redis/test_manifests.py -v
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "redis"
DEV_OVERLAY_DIR = REPO_ROOT / "examples" / "redis" / "overlays" / "dev"


def kustomize_build(path: pathlib.Path) -> list[dict[str, Any]]:
    proc = subprocess.run(
        ["kubectl", "kustomize", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return [doc for doc in yaml.safe_load_all(proc.stdout) if doc]


def find_doc(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    for doc in docs:
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name:
            return doc
    raise AssertionError(f"Resource {kind}/{name} not found in rendered manifests")


def find_configmap_by_prefix(docs: list[dict[str, Any]], prefix: str) -> dict[str, Any]:
    for doc in docs:
        name = doc.get("metadata", {}).get("name", "")
        if doc.get("kind") == "ConfigMap" and name.startswith(prefix):
            return doc
    raise AssertionError(f"ConfigMap with prefix '{prefix}' not found")


def parse_memory_mi(value: str) -> float:
    """Parse Kubernetes (Mi/Gi) or Redis (mb/gb) memory strings into MiB."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([A-Za-z]+)", value.strip())
    if not match:
        raise ValueError(f"Unsupported memory value: {value!r}")
    amount = float(match.group(1))
    unit = match.group(2).lower()
    if unit in ("mi", "mb", "m"):
        return amount
    if unit in ("gi", "gb", "g"):
        return amount * 1024.0
    raise ValueError(f"Unsupported memory unit: {unit!r}")


def env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in container.get("env", [])}


class TestRedisBaseManifests(unittest.TestCase):
    docs: list[dict[str, Any]]
    kustomization: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(BASE_DIR)
        cls.kustomization = yaml.safe_load((BASE_DIR / "kustomization.yaml").read_text())

    def test_version_label_matches_container_images(self) -> None:
        version = str(self.kustomization["labels"][0]["pairs"]["app.kubernetes.io/version"])
        expected_tag = self.kustomization["images"][0]["newTag"]
        self.assertTrue(
            expected_tag.startswith(f"{version}-") or expected_tag == version,
            f"Image tag {expected_tag!r} should match app.kubernetes.io/version {version!r}",
        )
        expected_image = f"docker.io/library/redis:{expected_tag}"

        for sts_name in ("redis", "redis-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            pod_spec = sts["spec"]["template"]["spec"]
            for container in pod_spec.get("initContainers", []) + pod_spec.get("containers", []):
                self.assertEqual(
                    container["image"],
                    expected_image,
                    f"{sts_name}/{container['name']} has mismatched image",
                )

    def test_headless_services_publish_not_ready_addresses(self) -> None:
        for svc_name in ("redis-headless", "redis-sentinel-headless"):
            svc = find_doc(self.docs, "Service", svc_name)
            self.assertEqual(svc["spec"].get("clusterIP"), "None")
            self.assertTrue(
                svc["spec"].get("publishNotReadyAddresses"),
                f"Service/{svc_name} must set publishNotReadyAddresses: true",
            )

    def test_statefulsets_parallel_and_scoped_anti_affinity(self) -> None:
        for sts_name, role in (("redis", "server"), ("redis-sentinel", "sentinel")):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            self.assertEqual(sts["spec"].get("podManagementPolicy"), "Parallel")

            terms = sts["spec"]["template"]["spec"]["affinity"]["podAntiAffinity"][
                "preferredDuringSchedulingIgnoredDuringExecution"
            ]
            self.assertTrue(terms, f"{sts_name} missing podAntiAffinity")
            match_labels = terms[0]["podAffinityTerm"]["labelSelector"].get("matchLabels", {})
            self.assertEqual(match_labels.get("app.kubernetes.io/name"), "redis")
            self.assertEqual(match_labels.get("app.kubernetes.io/role"), role)

    def test_pod_disruption_budgets(self) -> None:
        for pdb_name, role in (("redis", "server"), ("redis-sentinel", "sentinel")):
            pdb = find_doc(self.docs, "PodDisruptionBudget", pdb_name)
            self.assertEqual(pdb["spec"].get("maxUnavailable"), 1)
            match_labels = pdb["spec"]["selector"]["matchLabels"]
            self.assertEqual(match_labels.get("app.kubernetes.io/name"), "redis")
            self.assertEqual(match_labels.get("app.kubernetes.io/role"), role)

    def test_pod_security_restricted_and_resources(self) -> None:
        expected_uids = {"redis": 35534, "redis-sentinel": 65534}
        for sts_name, uid in expected_uids.items():
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            pod_spec = sts["spec"]["template"]["spec"]

            self.assertIs(pod_spec.get("automountServiceAccountToken"), False)

            pod_sc = pod_spec.get("securityContext", {})
            self.assertIs(pod_sc.get("runAsNonRoot"), True)
            self.assertEqual(pod_sc.get("runAsUser"), uid)
            self.assertEqual(pod_sc.get("runAsGroup"), uid)
            self.assertEqual(pod_sc.get("fsGroup"), uid)
            self.assertEqual(pod_sc.get("fsGroupChangePolicy"), "OnRootMismatch")
            self.assertEqual(pod_sc.get("seccompProfile", {}).get("type"), "RuntimeDefault")

            for container in pod_spec.get("initContainers", []) + pod_spec.get("containers", []):
                c_sc = container.get("securityContext", {})
                self.assertIs(c_sc.get("readOnlyRootFilesystem"), True, container["name"])
                self.assertIs(c_sc.get("allowPrivilegeEscalation"), False, container["name"])
                self.assertEqual(c_sc.get("capabilities", {}).get("drop"), ["ALL"], container["name"])

                resources = container.get("resources", {})
                self.assertIn("requests", resources, f"{container['name']} missing resource requests")
                self.assertIn("limits", resources, f"{container['name']} missing resource limits")

    def test_probes_and_prestop_hooks(self) -> None:
        for sts_name in ("redis", "redis-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            main = sts["spec"]["template"]["spec"]["containers"][0]

            for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
                probe = main.get(probe_name)
                self.assertIsNotNone(probe, f"{sts_name} missing {probe_name}")
                cmd = " ".join(probe["exec"]["command"])
                self.assertIn("PONG", cmd, f"{sts_name} {probe_name} must validate PONG output")
                self.assertGreaterEqual(probe.get("timeoutSeconds", 1), 3, f"{sts_name} {probe_name} timeout too tight")

            prestop_cmd = " ".join(main["lifecycle"]["preStop"]["exec"]["command"])
            self.assertNotIn("save", prestop_cmd.lower(), f"{sts_name} preStop should not run blocking/unauth SAVE")

        redis_main = find_doc(self.docs, "StatefulSet", "redis")["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(redis_main["command"], ["redis-server", "/etc/redis/redis.conf"])

    def test_flat_configs_and_tuning(self) -> None:
        redis_cm = find_configmap_by_prefix(self.docs, "redis-config-")
        redis_conf = redis_cm["data"]["redis.conf"]
        self.assertNotRegex(redis_conf, r"(?m)^\s*include\s+", "redis.conf must not use include directives")
        self.assertRegex(redis_conf, r"(?m)^repl-diskless-sync\s+yes\b")
        self.assertRegex(redis_conf, r"(?m)^client-output-buffer-limit\s+replica\b")
        self.assertRegex(redis_conf, r"(?m)^min-replicas-to-write\s+1\b")
        self.assertRegex(redis_conf, r"(?m)^min-replicas-max-lag\s+10\b")

        sentinel_cm = find_configmap_by_prefix(self.docs, "sentinel-config-")
        sentinel_conf = sentinel_cm["data"]["sentinel.conf"]
        self.assertNotRegex(sentinel_conf, r"(?m)^\s*include\s+", "sentinel.conf must not use include directives")
        self.assertRegex(sentinel_conf, r"(?m)^dir\s+/etc/redis\b")
        self.assertRegex(sentinel_conf, r"(?m)^sentinel\s+resolve-hostnames\s+yes\b")
        self.assertRegex(sentinel_conf, r"(?m)^sentinel\s+announce-hostnames\s+yes\b")
        self.assertRegex(sentinel_conf, r"(?m)^off-cpu-tracking\s+no\b")
        failover_match = re.search(r"(?m)^sentinel\s+failover-timeout\s+mymaster\s+(\d+)", sentinel_conf)
        self.assertIsNotNone(failover_match)
        self.assertGreaterEqual(int(failover_match.group(1)), 30000)

    def test_storage_and_memory_headroom(self) -> None:
        redis_cm = find_configmap_by_prefix(self.docs, "redis-config-")
        mm_match = re.search(r"(?m)^maxmemory\s+(\S+)", redis_cm["data"]["redis.conf"])
        self.assertIsNotNone(mm_match)
        maxmemory_mi = parse_memory_mi(mm_match.group(1))

        redis_sts = find_doc(self.docs, "StatefulSet", "redis")
        pvc_storage = redis_sts["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"]
        pvc_mi = parse_memory_mi(pvc_storage)
        self.assertGreaterEqual(pvc_mi, maxmemory_mi * 4, "Base PVC should be >= 4x maxmemory")

        mem_limit = redis_sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        self.assertGreaterEqual(parse_memory_mi(mem_limit), maxmemory_mi * 2, "Memory limit should be >= 2x maxmemory")

    def test_no_dead_config_and_optional_sentinel_password(self) -> None:
        redis_sts = find_doc(self.docs, "StatefulSet", "redis")
        redis_pod = redis_sts["spec"]["template"]["spec"]
        vol_names = {v["name"] for v in redis_pod["volumes"]}
        self.assertNotIn("redis-secret", vol_names, "Unused redis-secret volume should remain removed")

        init_redis = redis_pod["initContainers"][0]
        init_redis_env = env_map(init_redis)
        self.assertTrue(init_redis_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])
        self.assertNotIn("SENTINEL_HOST", init_redis_env)
        self.assertNotIn("REDIS_HEADLESS_SERVICE", init_redis_env)
        self.assertIn("REDIS_ACL_DIR", init_redis_env)
        self.assertIn("REDIS_PEER_SCAN_COUNT", init_redis_env)

        sent_sts = find_doc(self.docs, "StatefulSet", "redis-sentinel")
        sent_pod = sent_sts["spec"]["template"]["spec"]
        init_sent = sent_pod["initContainers"][0]
        init_sent_env = env_map(init_sent)
        self.assertNotIn("REDIS_HEADLESS_SERVICE", init_sent_env)
        self.assertNotIn("SENTINEL_HEADLESS_SERVICE", init_sent_env)
        self.assertIn("SENTINEL_PEER_SCAN_COUNT", init_sent_env)
        self.assertIn("REDIS_PEER_SCAN_COUNT", init_sent_env)
        self.assertTrue(init_sent_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])

        sent_main_env = env_map(sent_pod["containers"][0])
        self.assertTrue(sent_main_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])

    def test_resources_omit_cpu_limits_and_set_requests(self) -> None:
        expected = {
            ("redis", "init-redis"): ("50m", "64Mi", "128Mi"),
            ("redis", "redis"): ("100m", "256Mi", "768Mi"),
            ("redis-sentinel", "init-sentinel"): ("50m", "64Mi", "128Mi"),
            ("redis-sentinel", "sentinel"): ("50m", "64Mi", "256Mi"),
        }
        for sts_name in ("redis", "redis-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            pod_spec = sts["spec"]["template"]["spec"]
            for container in pod_spec.get("initContainers", []) + pod_spec.get("containers", []):
                resources = container["resources"]
                req_cpu, req_mem, lim_mem = expected[(sts_name, container["name"])]
                self.assertNotIn("cpu", resources.get("limits", {}), f"{sts_name}/{container['name']} must omit CPU limit")
                self.assertEqual(resources["requests"]["cpu"], req_cpu)
                self.assertEqual(resources["requests"]["memory"], req_mem)
                self.assertEqual(resources["limits"]["memory"], lim_mem)


class TestRedisDevOverlay(unittest.TestCase):
    docs: list[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(DEV_OVERLAY_DIR)

    def test_dev_overlay_resources_and_suffixes(self) -> None:
        redis_sts = find_doc(self.docs, "StatefulSet", "redis-dev")
        sent_sts = find_doc(self.docs, "StatefulSet", "redis-sentinel-dev")
        find_doc(self.docs, "PodDisruptionBudget", "redis-dev")
        find_doc(self.docs, "PodDisruptionBudget", "redis-sentinel-dev")

        self.assertEqual(redis_sts["spec"]["replicas"], 3)
        self.assertEqual(sent_sts["spec"]["replicas"], 1)

        init_redis_env = env_map(redis_sts["spec"]["template"]["spec"]["initContainers"][0])
        self.assertNotIn("SENTINEL_HOST", init_redis_env)
        self.assertNotIn("REDIS_HEADLESS_SERVICE", init_redis_env)

        init_sent_env = env_map(sent_sts["spec"]["template"]["spec"]["initContainers"][0])
        self.assertNotIn("SENTINEL_HEADLESS_SERVICE", init_sent_env)
        self.assertEqual(init_sent_env["SENTINEL_PEER_SCAN_COUNT"]["value"], "1")

        sent_custom = find_configmap_by_prefix(self.docs, "sentinel-custom-config-dev-")
        self.assertIn("sentinel monitor mymaster redis-dev-0.redis-headless-dev 6379 1", sent_custom["data"]["sentinel-custom.conf"])

    def test_dev_overlay_memory_headroom(self) -> None:
        redis_custom = find_configmap_by_prefix(self.docs, "redis-custom-config-dev-")
        mm_match = re.search(r"(?m)^maxmemory\s+(\S+)", redis_custom["data"]["redis-custom.conf"])
        self.assertIsNotNone(mm_match)
        maxmemory_mi = parse_memory_mi(mm_match.group(1))

        redis_sts = find_doc(self.docs, "StatefulSet", "redis-dev")
        mem_limit = redis_sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        self.assertGreaterEqual(parse_memory_mi(mem_limit), maxmemory_mi * 2)


class TestRedisPrefixSuffixSupport(unittest.TestCase):
    """Verify Kustomize namePrefix/nameSuffix rendering and init script auto-derivation."""

    def _render_overlay(self, *, prefix: str = "", suffix: str = "") -> list[dict[str, Any]]:
        with tempfile.TemporaryDirectory(prefix="redis-overlay-test-") as tmpdir:
            overlay_dir = pathlib.Path(tmpdir)
            shutil.copytree(BASE_DIR, overlay_dir / "base")
            kustomization: dict[str, Any] = {
                "apiVersion": "kustomize.config.k8s.io/v1beta1",
                "kind": "Kustomization",
                "resources": ["./base"],
            }
            if prefix:
                kustomization["namePrefix"] = prefix
            if suffix:
                kustomization["nameSuffix"] = suffix
            (overlay_dir / "kustomization.yaml").write_text(yaml.safe_dump(kustomization))
            return kustomize_build(overlay_dir)

    def _run_init_script(
        self,
        script: str,
        *,
        env: dict[str, str],
        hostname_fqdn: str,
        mnt_files: dict[str, str],
    ) -> tuple[pathlib.Path, str, str, str]:
        tmpdir = pathlib.Path(tempfile.mkdtemp(prefix="redis-init-test-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(tmpdir)], check=False))

        etc_dir = tmpdir / "etc-redis"
        mnt_dir = tmpdir / "mnt"
        bin_dir = tmpdir / "bin"
        etc_dir.mkdir()
        mnt_dir.mkdir()
        bin_dir.mkdir()

        for filename, content in mnt_files.items():
            (mnt_dir / filename).write_text(content)

        hostname_stub = bin_dir / "hostname"
        hostname_stub.write_text(f"#!/bin/sh\nprintf '%s\\n' '{hostname_fqdn}'\n")
        hostname_stub.chmod(hostname_stub.stat().st_mode | stat.S_IXUSR)

        cli_log = tmpdir / "redis-cli.log"
        cli_stub = bin_dir / "redis-cli"
        cli_stub.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{cli_log}'\nexit 1\n")
        cli_stub.chmod(cli_stub.stat().st_mode | stat.S_IXUSR)

        rewritten = script.replace("/etc/redis", str(etc_dir)).replace("/mnt/", f"{mnt_dir}/")
        run_env = os.environ.copy()
        run_env["PATH"] = f"{bin_dir}:{run_env.get('PATH', '')}"
        run_env.update(env)

        proc = subprocess.run(
            ["bash", "-c", rewritten],
            env=run_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cli_calls = cli_log.read_text() if cli_log.exists() else ""
        return etc_dir, proc.stdout, proc.stderr, cli_calls

    def test_kustomize_renders_prefix_and_suffix_resources(self) -> None:
        cases = [
            ("mdlth-", ""),
            ("", "-shared-sys2-s2"),
            ("app-", "-dev"),
            ("redis-", ""),
            ("redis-", "-redis-headless"),
        ]
        for prefix, suffix in cases:
            with self.subTest(prefix=prefix, suffix=suffix):
                docs = self._render_overlay(prefix=prefix, suffix=suffix)
                redis_sts = find_doc(docs, "StatefulSet", f"{prefix}redis{suffix}")
                sent_sts = find_doc(docs, "StatefulSet", f"{prefix}redis-sentinel{suffix}")
                self.assertEqual(redis_sts["spec"]["serviceName"], f"{prefix}redis-headless{suffix}")
                self.assertEqual(sent_sts["spec"]["serviceName"], f"{prefix}redis-sentinel-headless{suffix}")
                find_doc(docs, "Service", f"{prefix}redis-headless{suffix}")
                find_doc(docs, "Service", f"{prefix}redis-sentinel{suffix}")
                find_doc(docs, "Service", f"{prefix}redis-sentinel-headless{suffix}")

                redis_ann = redis_sts["spec"]["template"]["metadata"]["annotations"]
                self.assertEqual(redis_ann["redis-sentinel-service"], f"{prefix}redis-sentinel{suffix}")
                self.assertEqual(redis_ann["redis-headless-service"], f"{prefix}redis-headless{suffix}")

                sent_ann = sent_sts["spec"]["template"]["metadata"]["annotations"]
                self.assertEqual(sent_ann["redis-headless-service"], f"{prefix}redis-headless{suffix}")
                self.assertEqual(sent_ann["redis-sentinel-headless-service"], f"{prefix}redis-sentinel-headless{suffix}")
                self.assertEqual(sent_ann["redis-statefulset"], f"{prefix}redis{suffix}")

    def test_init_scripts_derive_prefix_and_suffix(self) -> None:
        cases = [
            ("", "", True),
            ("mdlth-", "", True),
            ("", "-shared-sys2-s2", True),
            ("app-", "-dev", True),
            ("app-", "-dev", False),  # non-FQDN hostname fallback
            ("redis-", "", False),  # repeated 'redis' token with short hostname
            ("redis-", "-redis-headless", True),  # repeated tokens in both prefix and suffix
            ("redis-", "-redis-headless", False),
        ]
        for prefix, suffix, fqdn_hostname in cases:
            with self.subTest(prefix=prefix, suffix=suffix, fqdn_hostname=fqdn_hostname):
                docs = self._render_overlay(prefix=prefix, suffix=suffix)
                redis_sts = find_doc(docs, "StatefulSet", f"{prefix}redis{suffix}")
                sent_sts = find_doc(docs, "StatefulSet", f"{prefix}redis-sentinel{suffix}")

                redis_cm = find_configmap_by_prefix(docs, f"{prefix}redis-config{suffix}-")
                redis_custom_cm = find_configmap_by_prefix(docs, f"{prefix}redis-custom-config{suffix}-")
                sent_cm = find_configmap_by_prefix(docs, f"{prefix}sentinel-config{suffix}-")
                sent_custom_cm = find_configmap_by_prefix(docs, f"{prefix}sentinel-custom-config{suffix}-")

                redis_ann = redis_sts["spec"]["template"]["metadata"]["annotations"]
                sent_ann = sent_sts["spec"]["template"]["metadata"]["annotations"]

                ns = "secure-client-hub"
                expected_redis_headless = f"{prefix}redis-headless{suffix}"
                expected_sent_svc = f"{prefix}redis-sentinel{suffix}"
                expected_sent_headless = f"{prefix}redis-sentinel-headless{suffix}"
                expected_redis_0_fqdn = f"{prefix}redis{suffix}-0.{expected_redis_headless}.{ns}.svc.cluster.local"
                expected_redis_1_fqdn = f"{prefix}redis{suffix}-1.{expected_redis_headless}.{ns}.svc.cluster.local"
                expected_sent_0_fqdn = f"{prefix}redis-sentinel{suffix}-0.{expected_sent_headless}.{ns}.svc.cluster.local"

                # Test init-redis on ordinal 1 (replica), injecting Downward API annotations
                init_redis_script = redis_sts["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
                redis_pod = f"{prefix}redis{suffix}-1"
                etc_dir, _, _, cli_calls = self._run_init_script(
                    init_redis_script,
                    env={
                        "POD_NAME": redis_pod,
                        "POD_NAMESPACE": ns,
                        "POD_IP": "10.0.0.11",
                        "REDIS_PASSWORD": "test-password",
                        "KUSTOMIZE_SENTINEL_HOST": redis_ann["redis-sentinel-service"],
                        "KUSTOMIZE_REDIS_HEADLESS_SERVICE": redis_ann["redis-headless-service"],
                        "REDIS_PEER_SCAN_COUNT": "3",
                    },
                    hostname_fqdn=expected_redis_1_fqdn if fqdn_hostname else redis_pod,
                    mnt_files={
                        "redis.conf": redis_cm["data"]["redis.conf"],
                        "redis-custom.conf": redis_custom_cm["data"]["redis-custom.conf"],
                    },
                )
                rendered_redis_conf = (etc_dir / "redis.conf").read_text()
                self.assertIn(f"-h {expected_sent_svc} -p 26379", cli_calls)
                self.assertIn(f'replica-announce-ip "{expected_redis_1_fqdn}"', rendered_redis_conf)
                self.assertIn(f'replicaof "{expected_redis_0_fqdn}" 6379', rendered_redis_conf)

                # Test init-sentinel on ordinal 0 with untouched base sentinel-custom.conf
                init_sent_script = sent_sts["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
                sent_pod = f"{prefix}redis-sentinel{suffix}-0"
                etc_dir, _, _, cli_calls = self._run_init_script(
                    init_sent_script,
                    env={
                        "POD_NAME": sent_pod,
                        "POD_NAMESPACE": ns,
                        "POD_IP": "10.0.0.20",
                        "REDIS_PASSWORD": "test-password",
                        "KUSTOMIZE_SENTINEL_HEADLESS_SERVICE": sent_ann["redis-sentinel-headless-service"],
                        "KUSTOMIZE_REDIS_STATEFULSET": sent_ann["redis-statefulset"],
                        "KUSTOMIZE_REDIS_HEADLESS_SERVICE": sent_ann["redis-headless-service"],
                        "SENTINEL_PEER_SCAN_COUNT": "3",
                        "REDIS_PEER_SCAN_COUNT": "3",
                    },
                    hostname_fqdn=expected_sent_0_fqdn if fqdn_hostname else sent_pod,
                    mnt_files={
                        "sentinel.conf": sent_cm["data"]["sentinel.conf"],
                        "sentinel-custom.conf": sent_custom_cm["data"]["sentinel-custom.conf"],
                    },
                )
                rendered_sent_conf = (etc_dir / "sentinel.conf").read_text()
                self.assertIn(f"sentinel monitor mymaster {expected_redis_0_fqdn} 6379 2", rendered_sent_conf)
                self.assertIn(f'sentinel announce-ip "{expected_sent_0_fqdn}"', rendered_sent_conf)
                self.assertIn(f"-h {expected_redis_0_fqdn} -p 6379", cli_calls)

    def test_init_scripts_honor_explicit_overrides(self) -> None:
        docs = self._render_overlay(suffix="-shared-sys2-s2")
        redis_sts = find_doc(docs, "StatefulSet", "redis-shared-sys2-s2")
        sent_sts = find_doc(docs, "StatefulSet", "redis-sentinel-shared-sys2-s2")
        redis_cm = find_configmap_by_prefix(docs, "redis-config-shared-sys2-s2-")
        redis_custom_cm = find_configmap_by_prefix(docs, "redis-custom-config-shared-sys2-s2-")
        sent_cm = find_configmap_by_prefix(docs, "sentinel-config-shared-sys2-s2-")

        ns = "secure-client-hub"
        redis_ann = redis_sts["spec"]["template"]["metadata"]["annotations"]
        sent_ann = sent_sts["spec"]["template"]["metadata"]["annotations"]
        init_redis_script = redis_sts["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
        _, _, _, cli_calls = self._run_init_script(
            init_redis_script,
            env={
                "POD_NAME": "redis-shared-sys2-s2-0",
                "POD_NAMESPACE": ns,
                "POD_IP": "10.0.0.10",
                "REDIS_PASSWORD": "test-password",
                "KUSTOMIZE_SENTINEL_HOST": redis_ann["redis-sentinel-service"],
                "KUSTOMIZE_REDIS_HEADLESS_SERVICE": redis_ann["redis-headless-service"],
                "SENTINEL_HOST": "custom-sentinel-svc",
                "SENTINEL_MASTER_NAME": "custom-master",
                "REDIS_PEER_SCAN_COUNT": "1",
            },
            hostname_fqdn=f"redis-shared-sys2-s2-0.redis-headless-shared-sys2-s2.{ns}.svc.cluster.local",
            mnt_files={
                "redis.conf": redis_cm["data"]["redis.conf"],
                "redis-custom.conf": redis_custom_cm["data"]["redis-custom.conf"],
            },
        )
        self.assertIn("-h custom-sentinel-svc -p 26379 --no-auth-warning --raw sentinel get-master-addr-by-name custom-master", cli_calls)

        init_sent_script = sent_sts["spec"]["template"]["spec"]["initContainers"][0]["command"][2]
        etc_dir, _, _, _ = self._run_init_script(
            init_sent_script,
            env={
                "POD_NAME": "redis-sentinel-shared-sys2-s2-0",
                "POD_NAMESPACE": ns,
                "POD_IP": "10.0.0.20",
                "REDIS_PASSWORD": "test-password",
                "KUSTOMIZE_SENTINEL_HEADLESS_SERVICE": sent_ann["redis-sentinel-headless-service"],
                "KUSTOMIZE_REDIS_STATEFULSET": sent_ann["redis-statefulset"],
                "KUSTOMIZE_REDIS_HEADLESS_SERVICE": sent_ann["redis-headless-service"],
                "SENTINEL_PEER_SCAN_COUNT": "1",
                "REDIS_PEER_SCAN_COUNT": "1",
            },
            hostname_fqdn=f"redis-sentinel-shared-sys2-s2-0.redis-sentinel-headless-shared-sys2-s2.{ns}.svc.cluster.local",
            mnt_files={
                "sentinel.conf": sent_cm["data"]["sentinel.conf"],
                "sentinel-custom.conf": "sentinel monitor custom-master custom-redis-0.custom-headless 6379 1\n",
            },
        )
        rendered_sent_conf = (etc_dir / "sentinel.conf").read_text()
        self.assertIn(
            f"sentinel monitor custom-master custom-redis-0.custom-headless.{ns}.svc.cluster.local 6379 1",
            rendered_sent_conf,
        )


if __name__ == "__main__":
    unittest.main()
