"""Static Kustomize manifest tests for components/opensearch and its e2e test overlay.

Run standalone (no cluster required):
    python3 -m unittest tests/opensearch/test_manifests.py -v
"""

from __future__ import annotations

import pathlib
import subprocess
import unittest
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "opensearch"
AUDITLOG_DIR = BASE_DIR / "auditlog-retention"
E2E_OVERLAY_DIR = REPO_ROOT / "tests" / "e2e" / "opensearch" / "overlay"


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


class TestOpenSearchBaseManifests(unittest.TestCase):
    docs: list[dict[str, Any]]
    auditlog_docs: list[dict[str, Any]]
    kustomization: dict[str, Any]
    auditlog_kustomization: dict[str, Any]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(BASE_DIR)
        cls.auditlog_docs = kustomize_build(AUDITLOG_DIR)
        cls.kustomization = yaml.safe_load((BASE_DIR / "kustomization.yaml").read_text())
        cls.auditlog_kustomization = yaml.safe_load(
            (AUDITLOG_DIR / "kustomization.yaml").read_text()
        )

    def test_version_labels_match_cluster_version(self) -> None:
        cluster = find_doc(self.docs, "OpenSearchCluster", "opensearch")
        cluster_version = str(cluster["spec"]["general"]["version"])
        base_label = str(self.kustomization["labels"][0]["pairs"]["app.kubernetes.io/version"])
        audit_label = str(
            self.auditlog_kustomization["labels"][0]["pairs"]["app.kubernetes.io/version"]
        )
        self.assertEqual(base_label, cluster_version)
        self.assertEqual(audit_label, cluster_version)

    def test_cluster_security_and_tls_defaults(self) -> None:
        cluster = find_doc(self.docs, "OpenSearchCluster", "opensearch")
        spec = cluster["spec"]
        self.assertEqual(spec["general"]["httpPort"], 9200)
        self.assertTrue(spec["security"]["tls"]["http"]["generate"])
        self.assertTrue(spec["security"]["tls"]["transport"]["generate"])
        self.assertTrue(spec["security"]["tls"]["transport"]["perNode"])
        self.assertEqual(
            spec["general"]["additionalConfig"]["plugins.security.audit.type"],
            "internal_opensearch",
        )

    def test_role_and_auditlog_policy_reference_cluster(self) -> None:
        role = find_doc(self.docs, "OpensearchRole", "app-readwrite")
        self.assertEqual(role["spec"]["opensearchCluster"]["name"], "opensearch")
        self.assertIn("indices:data/write/bulk*", role["spec"]["clusterPermissions"])

        policy = find_doc(
            self.auditlog_docs, "OpenSearchISMPolicy", "security-auditlog-retention"
        )
        self.assertEqual(policy["spec"]["opensearchCluster"]["name"], "opensearch")
        self.assertIn("security-auditlog-*", policy["spec"]["ismTemplate"]["indexPatterns"])


class TestOpenSearchE2EOverlay(unittest.TestCase):
    docs: list[dict[str, Any]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.docs = kustomize_build(E2E_OVERLAY_DIR)

    def test_overlay_populates_required_fields_and_suffix_references(self) -> None:
        cluster = find_doc(self.docs, "OpenSearchCluster", "opensearch-test")
        general = cluster["spec"]["general"]
        self.assertTrue(general.get("image"), "Overlay must set spec.general.image")
        self.assertEqual(general["serviceName"], "opensearch-test")

        node_pools = cluster["spec"].get("nodePools", [])
        self.assertGreaterEqual(len(node_pools), 1, "Overlay must define at least one nodePool")
        for pool in node_pools:
            env = {e["name"]: e.get("value") for e in pool.get("env", [])}
            self.assertEqual(
                env.get("DISABLE_INSTALL_DEMO_CONFIG"),
                "true",
                f"nodePool {pool.get('component')!r} must set DISABLE_INSTALL_DEMO_CONFIG=true",
            )

        # Inline secret/cluster references must match the -test nameSuffix
        sec_cfg = cluster["spec"]["security"]["config"]
        self.assertEqual(sec_cfg["adminCredentialsSecret"]["name"], "opensearch-admin-credentials-test")
        self.assertEqual(sec_cfg["securityConfigSecret"]["name"], "opensearch-security-config-test")

        role = find_doc(self.docs, "OpensearchRole", "app-readwrite-test")
        self.assertEqual(role["spec"]["opensearchCluster"]["name"], "opensearch-test")

        policy = find_doc(
            self.docs, "OpenSearchISMPolicy", "security-auditlog-retention-test"
        )
        self.assertEqual(policy["spec"]["opensearchCluster"]["name"], "opensearch-test")


if __name__ == "__main__":
    unittest.main()
