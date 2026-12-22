"""Static Kustomize manifest tests for components/valkey and examples/valkey/overlays/dev.

Run standalone (no container runtime required):
    python3 -m unittest tests/valkey/test_manifests.py -v
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import unittest
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "valkey"
REDIS_BASE_DIR = REPO_ROOT / "components" / "redis"
DEV_OVERLAY_DIR = REPO_ROOT / "examples" / "valkey" / "overlays" / "dev"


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
    """Parse Kubernetes (Mi/Gi) or Valkey (mb/gb) memory strings into MiB."""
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


class TestValkeyBaseManifests(unittest.TestCase):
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
        expected_image = f"docker.io/valkey/valkey:{expected_tag}"

        for sts_name in ("valkey", "valkey-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            pod_spec = sts["spec"]["template"]["spec"]
            for container in pod_spec.get("initContainers", []) + pod_spec.get("containers", []):
                self.assertEqual(
                    container["image"],
                    expected_image,
                    f"{sts_name}/{container['name']} has mismatched image",
                )

    def test_headless_services_and_no_static_ordinal_service(self) -> None:
        for svc_name in ("valkey-headless", "valkey-sentinel-headless"):
            svc = find_doc(self.docs, "Service", svc_name)
            self.assertEqual(svc["spec"].get("clusterIP"), "None")
            self.assertTrue(
                svc["spec"].get("publishNotReadyAddresses"),
                f"Service/{svc_name} must set publishNotReadyAddresses: true",
            )

        find_doc(self.docs, "Service", "valkey-sentinel")
        service_names = {
            doc["metadata"]["name"]
            for doc in self.docs
            if doc.get("kind") == "Service"
        }
        self.assertNotIn(
            "valkey",
            service_names,
            "Static ordinal-0 ClusterIP Service/valkey should not be present",
        )

    def test_statefulsets_parallel_and_scoped_anti_affinity(self) -> None:
        for sts_name, role in (("valkey", "server"), ("valkey-sentinel", "sentinel")):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            self.assertEqual(sts["spec"].get("podManagementPolicy"), "Parallel")

            terms = sts["spec"]["template"]["spec"]["affinity"]["podAntiAffinity"][
                "preferredDuringSchedulingIgnoredDuringExecution"
            ]
            self.assertTrue(terms, f"{sts_name} missing podAntiAffinity")
            match_labels = terms[0]["podAffinityTerm"]["labelSelector"].get("matchLabels", {})
            self.assertEqual(match_labels.get("app.kubernetes.io/name"), "valkey")
            self.assertEqual(match_labels.get("app.kubernetes.io/role"), role)

    def test_pod_disruption_budgets(self) -> None:
        for pdb_name, role in (("valkey", "server"), ("valkey-sentinel", "sentinel")):
            pdb = find_doc(self.docs, "PodDisruptionBudget", pdb_name)
            self.assertEqual(pdb["spec"].get("maxUnavailable"), 1)
            match_labels = pdb["spec"]["selector"]["matchLabels"]
            self.assertEqual(match_labels.get("app.kubernetes.io/name"), "valkey")
            self.assertEqual(match_labels.get("app.kubernetes.io/role"), role)

    def test_pod_security_restricted_and_resources(self) -> None:
        expected_uids = {"valkey": 35534, "valkey-sentinel": 65534}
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

    def test_probes_commands_and_prestop_hooks(self) -> None:
        for sts_name in ("valkey", "valkey-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            main = sts["spec"]["template"]["spec"]["containers"][0]

            for probe_name in ("startupProbe", "readinessProbe", "livenessProbe"):
                probe = main.get(probe_name)
                self.assertIsNotNone(probe, f"{sts_name} missing {probe_name}")
                cmd = " ".join(probe["exec"]["command"])
                self.assertIn("PONG", cmd, f"{sts_name} {probe_name} must validate PONG output")
                self.assertIn("valkey-cli", cmd, f"{sts_name} {probe_name} must use valkey-cli")
                self.assertIn("VALKEYCLI_AUTH", cmd, f"{sts_name} {probe_name} must use VALKEYCLI_AUTH")
                self.assertGreaterEqual(probe.get("timeoutSeconds", 1), 3, f"{sts_name} {probe_name} timeout too tight")

            prestop_cmd = " ".join(main["lifecycle"]["preStop"]["exec"]["command"])
            self.assertNotIn("save", prestop_cmd.lower(), f"{sts_name} preStop should not run blocking/unauth SAVE")

        valkey_main = find_doc(self.docs, "StatefulSet", "valkey")["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(valkey_main["command"], ["valkey-server", "/etc/valkey/valkey.conf"])

        sentinel_main = find_doc(self.docs, "StatefulSet", "valkey-sentinel")["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(sentinel_main["command"], ["valkey-sentinel", "/etc/valkey/sentinel.conf"])

    def test_flat_configs_and_tuning(self) -> None:
        valkey_cm = find_configmap_by_prefix(self.docs, "valkey-config-")
        valkey_conf = valkey_cm["data"]["valkey.conf"]
        self.assertNotRegex(valkey_conf, r"(?m)^\s*include\s+", "valkey.conf must not use include directives")
        self.assertRegex(valkey_conf, r"(?m)^repl-diskless-sync\s+yes\b")
        self.assertRegex(valkey_conf, r"(?m)^client-output-buffer-limit\s+replica\b")
        self.assertRegex(valkey_conf, r"(?m)^min-replicas-to-write\s+1\b")
        self.assertRegex(valkey_conf, r"(?m)^min-replicas-max-lag\s+10\b")

        sentinel_cm = find_configmap_by_prefix(self.docs, "valkey-sentinel-config-")
        sentinel_conf = sentinel_cm["data"]["sentinel.conf"]
        self.assertNotRegex(sentinel_conf, r"(?m)^\s*include\s+", "sentinel.conf must not use include directives")
        self.assertRegex(sentinel_conf, r"(?m)^dir\s+/etc/valkey\b")
        self.assertRegex(sentinel_conf, r"(?m)^sentinel\s+resolve-hostnames\s+yes\b")
        self.assertRegex(sentinel_conf, r"(?m)^sentinel\s+announce-hostnames\s+yes\b")
        self.assertNotIn("off-cpu-tracking", sentinel_conf, "Redis-specific off-cpu-tracking must not be in Valkey sentinel.conf")
        failover_match = re.search(r"(?m)^sentinel\s+failover-timeout\s+mymaster\s+(\d+)", sentinel_conf)
        self.assertIsNotNone(failover_match)
        self.assertGreaterEqual(int(failover_match.group(1)), 30000)

    def test_storage_and_memory_headroom(self) -> None:
        valkey_cm = find_configmap_by_prefix(self.docs, "valkey-config-")
        mm_match = re.search(r"(?m)^maxmemory\s+(\S+)", valkey_cm["data"]["valkey.conf"])
        self.assertIsNotNone(mm_match)
        maxmemory_mi = parse_memory_mi(mm_match.group(1))

        valkey_sts = find_doc(self.docs, "StatefulSet", "valkey")
        pvc_storage = valkey_sts["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"]
        pvc_mi = parse_memory_mi(pvc_storage)
        self.assertGreaterEqual(pvc_mi, maxmemory_mi * 4, "Base PVC should be >= 4x maxmemory")

        mem_limit = valkey_sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        self.assertGreaterEqual(parse_memory_mi(mem_limit), maxmemory_mi * 2, "Memory limit should be >= 2x maxmemory")

    def test_no_dead_config_and_optional_sentinel_password(self) -> None:
        valkey_sts = find_doc(self.docs, "StatefulSet", "valkey")
        valkey_pod = valkey_sts["spec"]["template"]["spec"]
        vol_names = {v["name"] for v in valkey_pod["volumes"]}
        self.assertNotIn("valkey-secret", vol_names, "Unused valkey-secret volume should not exist")
        self.assertNotIn("config", vol_names, "Valkey config should be backed by durable data PVC subPath, not emptyDir")

        init_mounts = {m["mountPath"]: m for m in valkey_pod["initContainers"][0]["volumeMounts"]}
        self.assertEqual(init_mounts["/etc/valkey"]["name"], "data")
        self.assertEqual(init_mounts["/etc/valkey"]["subPath"], "config")

        main_mounts = {m["mountPath"]: m for m in valkey_pod["containers"][0]["volumeMounts"]}
        self.assertEqual(main_mounts["/data"]["name"], "data")
        self.assertEqual(main_mounts["/data"]["subPath"], "data")
        self.assertEqual(main_mounts["/etc/valkey"]["name"], "data")
        self.assertEqual(main_mounts["/etc/valkey"]["subPath"], "config")

        init_valkey = valkey_pod["initContainers"][0]
        init_valkey_env = env_map(init_valkey)
        self.assertTrue(init_valkey_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])
        self.assertIn("VALKEY_ACL_DIR", init_valkey_env)
        self.assertIn("VALKEY_PEER_SCAN_COUNT", init_valkey_env)

        sent_sts = find_doc(self.docs, "StatefulSet", "valkey-sentinel")
        sent_pod = sent_sts["spec"]["template"]["spec"]
        init_sent = sent_pod["initContainers"][0]
        init_sent_env = env_map(init_sent)
        self.assertNotIn("VALKEY_HEADLESS_SERVICE", init_sent_env)
        self.assertIn("SENTINEL_HEADLESS_SERVICE", init_sent_env)
        self.assertIn("SENTINEL_PEER_SCAN_COUNT", init_sent_env)
        self.assertIn("VALKEY_PEER_SCAN_COUNT", init_sent_env)
        self.assertTrue(init_sent_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])

        sent_main_env = env_map(sent_pod["containers"][0])
        self.assertTrue(sent_main_env["SENTINEL_PASSWORD"]["valueFrom"]["secretKeyRef"]["optional"])

    def test_resources_omit_cpu_limits_and_set_requests(self) -> None:
        expected = {
            ("valkey", "init-valkey"): ("50m", "64Mi", "128Mi"),
            ("valkey", "valkey"): ("100m", "256Mi", "768Mi"),
            ("valkey-sentinel", "init-sentinel"): ("50m", "64Mi", "128Mi"),
            ("valkey-sentinel", "sentinel"): ("50m", "64Mi", "256Mi"),
        }
        for sts_name in ("valkey", "valkey-sentinel"):
            sts = find_doc(self.docs, "StatefulSet", sts_name)
            pod_spec = sts["spec"]["template"]["spec"]
            for container in pod_spec.get("initContainers", []) + pod_spec.get("containers", []):
                resources = container["resources"]
                req_cpu, req_mem, lim_mem = expected[(sts_name, container["name"])]
                self.assertNotIn("cpu", resources.get("limits", {}), f"{sts_name}/{container['name']} must omit CPU limit")
                self.assertEqual(resources["requests"]["cpu"], req_cpu)
                self.assertEqual(resources["requests"]["memory"], req_mem)
                self.assertEqual(resources["limits"]["memory"], lim_mem)

    def test_coexistence_with_redis_without_resource_collisions(self) -> None:
        redis_docs = kustomize_build(REDIS_BASE_DIR)

        def resource_keys(docs: list[dict[str, Any]]) -> set[tuple[str, str]]:
            keys = set()
            for doc in docs:
                kind = doc["kind"]
                name = doc["metadata"]["name"]
                # Strip Kustomize 10-char content-hash suffix for ConfigMap base-name comparison
                if kind == "ConfigMap":
                    name = re.sub(r"-[a-z0-9]{10}$", "", name)
                keys.add((kind, name))
            return keys

        collisions = resource_keys(self.docs) & resource_keys(redis_docs)
        self.assertEqual(collisions, set(), f"Resource collisions with components/redis: {collisions}")

        # Verify no Service or PDB selector in either component matches the other's pod labels
        def pod_label_sets(docs: list[dict[str, Any]]) -> list[tuple[str, dict[str, str]]]:
            return [
                (doc["metadata"]["name"], doc["spec"]["template"]["metadata"]["labels"])
                for doc in docs
                if doc.get("kind") == "StatefulSet"
            ]

        def selector_sets(docs: list[dict[str, Any]]) -> list[tuple[str, dict[str, str]]]:
            result = []
            for doc in docs:
                kind = doc.get("kind")
                if kind == "Service":
                    sel = doc["spec"].get("selector", {})
                elif kind == "PodDisruptionBudget":
                    sel = doc["spec"].get("selector", {}).get("matchLabels", {})
                else:
                    continue
                result.append((f"{kind}/{doc['metadata']['name']}", sel))
            return result

        for sel_name, sel in selector_sets(self.docs):
            for pod_name, labels in pod_label_sets(redis_docs):
                self.assertFalse(
                    sel and all(labels.get(k) == v for k, v in sel.items()),
                    f"Valkey {sel_name} selector {sel} matches Redis StatefulSet/{pod_name} labels {labels}",
                )
        for sel_name, sel in selector_sets(redis_docs):
            for pod_name, labels in pod_label_sets(self.docs):
                self.assertFalse(
                    sel and all(labels.get(k) == v for k, v in sel.items()),
                    f"Redis {sel_name} selector {sel} matches Valkey StatefulSet/{pod_name} labels {labels}",
                )


class TestValkeyDevOverlay(unittest.TestCase):
    docs: list[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(DEV_OVERLAY_DIR)

    def test_dev_overlay_resources_and_suffixes(self) -> None:
        valkey_sts = find_doc(self.docs, "StatefulSet", "valkey-dev")
        sent_sts = find_doc(self.docs, "StatefulSet", "valkey-sentinel-dev")
        find_doc(self.docs, "PodDisruptionBudget", "valkey-dev")
        find_doc(self.docs, "PodDisruptionBudget", "valkey-sentinel-dev")

        self.assertEqual(valkey_sts["spec"]["replicas"], 3)
        self.assertEqual(sent_sts["spec"]["replicas"], 1)

        init_valkey_env = env_map(valkey_sts["spec"]["template"]["spec"]["initContainers"][0])
        self.assertEqual(init_valkey_env["SENTINEL_HOST"]["value"], "valkey-sentinel-dev")
        self.assertEqual(init_valkey_env["VALKEY_HEADLESS_SERVICE"]["value"], "valkey-headless-dev")

        init_sent_env = env_map(sent_sts["spec"]["template"]["spec"]["initContainers"][0])
        self.assertEqual(init_sent_env["SENTINEL_HEADLESS_SERVICE"]["value"], "valkey-sentinel-headless-dev")

        sent_custom = find_configmap_by_prefix(self.docs, "valkey-sentinel-custom-config-dev-")
        self.assertIn("sentinel monitor mymaster valkey-dev-0.valkey-headless-dev 6379 1", sent_custom["data"]["sentinel-custom.conf"])

    def test_dev_overlay_memory_headroom(self) -> None:
        valkey_custom = find_configmap_by_prefix(self.docs, "valkey-custom-config-dev-")
        mm_match = re.search(r"(?m)^maxmemory\s+(\S+)", valkey_custom["data"]["valkey-custom.conf"])
        self.assertIsNotNone(mm_match)
        maxmemory_mi = parse_memory_mi(mm_match.group(1))

        valkey_sts = find_doc(self.docs, "StatefulSet", "valkey-dev")
        mem_limit = valkey_sts["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"]
        self.assertGreaterEqual(parse_memory_mi(mem_limit), maxmemory_mi * 2)


if __name__ == "__main__":
    unittest.main()
