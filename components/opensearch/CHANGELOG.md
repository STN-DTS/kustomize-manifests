# Changelog — OpenSearch

All notable changes to the `opensearch` Kustomize component are documented in this file.

Releases follow the repository tagging convention:
`opensearch-<product-version>.<manifest-version>`.

## [Unreleased]

## [opensearch-3.7.0.001] - 2026-10-22

### Upgrade Notes
- If adopting the optional `components/opensearch/auditlog-retention` add-on,
  overlays must patch `spec.opensearchCluster.name` to match any `nameSuffix`,
  and may patch `minIndexAge` to customize retention.
- Every node pool defined in an overlay must set
  `DISABLE_INSTALL_DEMO_CONFIG="true"` so the demo installer cannot overwrite
  the supplied security configuration.

### Added
- Added optional `components/opensearch/auditlog-retention` add-on providing an
  `OpenSearchISMPolicy` (`security-auditlog-retention`) that deletes
  `security-auditlog-*` indices after 3 days.

### Changed
- Documented the `DISABLE_INSTALL_DEMO_CONFIG="true"` node pool requirement in
  `opensearch-cluster.yaml`.

## [opensearch-3.7.0.000] - 2026-10-20

### Added
- Initial OpenSearch `3.7.0` Kustomize component for the OpenSearch Operator
  (`opensearch-cluster.yaml` skeleton, `opensearch-role.yaml` template granting
  read/write access on `app-*` indices, and `kustomization.yaml`).

[Unreleased]: https://github.com/STN-DTS/kustomize-manifests/compare/opensearch-3.7.0.001...HEAD
[opensearch-3.7.0.001]: https://github.com/STN-DTS/kustomize-manifests/compare/opensearch-3.7.0.000...opensearch-3.7.0.001
[opensearch-3.7.0.000]: https://github.com/STN-DTS/kustomize-manifests/releases/tag/opensearch-3.7.0.000
