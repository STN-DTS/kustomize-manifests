"""Static Kustomize manifest tests for components/keel.

Run standalone (no cluster required):
    python3 -m unittest tests/keel/test_manifests.py -v
"""

from __future__ import annotations

import pathlib
import subprocess
import unittest
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "keel"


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


class TestKeelBaseManifests(unittest.TestCase):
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
                ("Deployment", "keel"),
                ("Role", "keel"),
                ("RoleBinding", "keel"),
                ("ServiceAccount", "keel"),
            },
        )

    def test_version_label_matches_container_image(self) -> None:
        version = str(self.kustomization["labels"][0]["pairs"]["app.kubernetes.io/version"])
        deployment = find_doc(self.docs, "Deployment", "keel")
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        self.assertTrue(
            image.endswith(f":{version}") or image.endswith(f":v{version}"),
            f"Image {image!r} should match app.kubernetes.io/version {version!r}",
        )

    def test_rbac_is_namespace_scoped_and_wired(self) -> None:
        deployment = find_doc(self.docs, "Deployment", "keel")
        sa = find_doc(self.docs, "ServiceAccount", "keel")
        role = find_doc(self.docs, "Role", "keel")
        binding = find_doc(self.docs, "RoleBinding", "keel")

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

        # Verify Keel is restricted to its own namespace via Downward API
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        env = env_map(container)
        self.assertEqual(
            env["RESTRICTED_NAMESPACE"]["valueFrom"]["fieldRef"]["fieldPath"],
            "metadata.namespace",
        )

        # Verify Keel can update CronJobs
        cronjob_rules = [
            rule for rule in role["rules"] if "cronjobs" in rule.get("resources", [])
        ]
        self.assertEqual(len(cronjob_rules), 1)
        self.assertIn("update", cronjob_rules[0]["verbs"])

    def test_security_context_hardening(self) -> None:
        deployment = find_doc(self.docs, "Deployment", "keel")
        pod_spec = deployment["spec"]["template"]["spec"]
        pod_sc = pod_spec.get("securityContext", {})
        self.assertEqual(pod_sc.get("fsGroup"), 666)
        self.assertEqual(pod_sc.get("seccompProfile", {}).get("type"), "RuntimeDefault")

        container = pod_spec["containers"][0]
        container_sc = container.get("securityContext", {})
        self.assertTrue(container_sc.get("readOnlyRootFilesystem"))
        self.assertIs(container_sc.get("allowPrivilegeEscalation"), False)
        self.assertIn("ALL", container_sc.get("capabilities", {}).get("drop", []))

        mounts = {m["name"]: m["mountPath"] for m in container.get("volumeMounts", [])}
        self.assertEqual(mounts.get("data"), "/data")
        volumes = {v["name"]: v for v in pod_spec.get("volumes", [])}
        self.assertIn("emptyDir", volumes.get("data", {}))


if __name__ == "__main__":
    unittest.main()
