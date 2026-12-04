# Changelog — Reloader

All notable changes to the `reloader` Kustomize component are documented in this file.

Releases follow the repository tagging convention:
`reloader-<product-version>.<manifest-version>`.

## [Unreleased]

## [reloader-1.4.24.000] - 2026-11-11

### Changed
- Upgraded Reloader image (`ghcr.io/stakater/reloader`) and
  `app.kubernetes.io/version` label from `v1.4.10` to `v1.4.24`.

## [reloader-1.4.10.001] - 2026-08-24

### Added
- Granted `get`, `list`, and `delete` permissions (in addition to `create`) on
  `jobs` in `reloader-role.yaml`.

## [reloader-1.4.10.000] - 2025-11-21

### Added
- Initial namespace-scoped Reloader `1.4.10` Kustomize component
  (`reloader-deployment.yaml`, `reloader-service-account.yaml`,
  `reloader-role.yaml`, `reloader-role-binding.yaml`, and `kustomization.yaml`).

[Unreleased]: https://github.com/STN-DTS/kustomize-manifests/compare/reloader-1.4.24.000...HEAD
[reloader-1.4.24.000]: https://github.com/STN-DTS/kustomize-manifests/compare/reloader-1.4.10.001...reloader-1.4.24.000
[reloader-1.4.10.001]: https://github.com/STN-DTS/kustomize-manifests/compare/reloader-1.4.10.000...reloader-1.4.10.001
[reloader-1.4.10.000]: https://github.com/STN-DTS/kustomize-manifests/releases/tag/reloader-1.4.10.000
