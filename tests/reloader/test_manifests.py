"""Static Kustomize manifest tests for components/reloader.

Run standalone (no cluster required):
    python3 -m unittest tests/reloader/test_manifests.py -v
"""

from __future__ import annotations

import pathlib
import subprocess
import unittest
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "reloader"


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


def env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in container.get("env", [])}


class TestReloaderBaseManifests(unittest.TestCase):
    docs: list[dict[str, Any]]
    kustomization: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(BASE_DIR)
        cls.kustomization = yaml.safe_load((BASE_DIR / "kustomization.yaml").read_text())

    def test_expected_resources_rendered(self) -> None:
        kinds_and_names = {
            (doc["kind"], doc["metadata"]["name"]) for doc in self.docs
        }
        self.assertEqual(
            kinds_and_names,
            {
                ("Deployment", "reloader"),
                ("Role", "reloader-role"),
                ("RoleBinding", "reloader-role-binding"),
                ("ServiceAccount", "reloader"),
            },
        )

    def test_version_label_matches_container_image(self) -> None:
        version = str(self.kustomization["labels"][0]["pairs"]["app.kubernetes.io/version"])
        deployment = find_doc(self.docs, "Deployment", "reloader")
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertTrue(
            image.endswith(f":v{version}") or image.endswith(f":{version}"),
            f"Image {image!r} should match app.kubernetes.io/version {version!r}",
        )

    def test_rbac_is_namespace_scoped_and_wired(self) -> None:
        deployment = find_doc(self.docs, "Deployment", "reloader")
        sa = find_doc(self.docs, "ServiceAccount", "reloader")
        role = find_doc(self.docs, "Role", "reloader-role")
        binding = find_doc(self.docs, "RoleBinding", "reloader-role-binding")

        self.assertEqual(
            deployment["spec"]["template"]["spec"]["serviceAccountName"],
            sa["metadata"]["name"],
        )
        self.assertEqual(binding["roleRef"]["kind"], "Role")
        self.assertEqual(binding["roleRef"]["name"], role["metadata"]["name"])
        self.assertIn(
            {"kind": "ServiceAccount", "name": sa["metadata"]["name"]},
            binding["subjects"],
        )

        # Verify least-privilege namespace-scoped env var is set via Downward API
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = env_map(container)
        self.assertEqual(
            env["KUBERNETES_NAMESPACE"]["valueFrom"]["fieldRef"]["fieldPath"],
            "metadata.namespace",
        )

    def test_security_context_and_probes(self) -> None:
        deployment = find_doc(self.docs, "Deployment", "reloader")
        pod_spec = deployment["spec"]["template"]["spec"]
        pod_sc = pod_spec.get("securityContext", {})
        self.assertTrue(pod_sc.get("runAsNonRoot"))
        self.assertEqual(pod_sc.get("seccompProfile", {}).get("type"), "RuntimeDefault")

        container = pod_spec["containers"][0]
        container_sc = container.get("securityContext", {})
        self.assertTrue(container_sc.get("readOnlyRootFilesystem"))
        self.assertIs(container_sc.get("allowPrivilegeEscalation"), False)
        self.assertIn("ALL", container_sc.get("capabilities", {}).get("drop", []))
        self.assertEqual(container["livenessProbe"]["httpGet"]["path"], "/live")
        self.assertEqual(container["readinessProbe"]["httpGet"]["path"], "/metrics")

    def test_resources_omit_cpu_limit_and_set_requests(self) -> None:
        deployment = find_doc(self.docs, "Deployment", "reloader")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        resources = container["resources"]
        self.assertNotIn("cpu", resources.get("limits", {}))
        self.assertEqual(resources["limits"]["memory"], "512Mi")
        self.assertEqual(resources["requests"]["cpu"], "10m")
        self.assertEqual(resources["requests"]["memory"], "128Mi")
        self.assertNotIn("GOMAXPROCS", env_map(container))


if __name__ == "__main__":
    unittest.main()
