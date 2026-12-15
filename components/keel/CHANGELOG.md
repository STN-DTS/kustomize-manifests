# Changelog — Keel

All notable changes to the `keel` Kustomize component are documented in this file.

Releases follow the repository tagging convention:
`keel-<product-version>.<manifest-version>`.

## [Unreleased]

## [keel-0.22.4.002] - 2026-12-15

### Fixed
- Mounted a writable `emptyDir` volume (`sizeLimit: 64Mi`) at `/data` with pod
  `securityContext.fsGroup: 666` so Keel can initialize and write its SQLite
  database (`/data/keel.db`) when `readOnlyRootFilesystem: true` is enabled.

## [keel-0.22.4.001] - 2026-12-15

### Changed
- Hardened the `keel` pod and container `securityContext` by setting pod
  `seccompProfile.type: RuntimeDefault` and container
  `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, and
  `capabilities.drop: [ALL]`.

## [keel-0.22.4.000] - 2026-11-11

### Changed
- Upgraded Keel image (`ghcr.io/keel-hq/keel`) and `app.kubernetes.io/version`
  label from `0.21.1` to `0.22.4`.

### Fixed
- Granted `update` permission on `batch/cronjobs` in `keel-role.yaml` so Keel
  can apply scheduled workload updates to CronJobs.

## [keel-0.21.1.000] - 2026-02-21

### Added
- Initial namespace-scoped Keel `0.21.1` Kustomize component
  (`keel-deployment.yaml`, `keel-service-account.yaml`, `keel-role.yaml`,
  `keel-role-binding.yaml`, and `kustomization.yaml`).

[Unreleased]: https://github.com/STN-DTS/kustomize-manifests/compare/keel-0.22.4.002...HEAD
[keel-0.22.4.002]: https://github.com/STN-DTS/kustomize-manifests/compare/keel-0.22.4.001...keel-0.22.4.002
[keel-0.22.4.001]: https://github.com/STN-DTS/kustomize-manifests/compare/keel-0.22.4.000...keel-0.22.4.001
[keel-0.22.4.000]: https://github.com/STN-DTS/kustomize-manifests/compare/keel-0.21.1.000...keel-0.22.4.000
[keel-0.21.1.000]: https://github.com/STN-DTS/kustomize-manifests/releases/tag/keel-0.21.1.000
