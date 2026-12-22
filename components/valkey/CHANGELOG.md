# Changelog — Valkey

All notable changes to the `valkey` Kustomize component are documented in this file.

Releases follow the repository tagging convention:
`valkey-<product-version>.<manifest-version>`.

## [Unreleased]

## [valkey-9.2.2.000] - 2026-12-22

### Added
- Initial Valkey `9.2.2` (`docker.io/valkey/valkey:9.2.2-trixie`) primary/replica
  StatefulSet + Sentinel Kustomize component (`components/valkey/`) and
  development overlay (`examples/valkey/overlays/dev/`) with feature parity to
  `components/redis/`:
  - 3-replica Valkey StatefulSet + 3-replica Sentinel StatefulSet (`Parallel`
    pod management, scoped pod anti-affinity, `PodDisruptionBudgets`).
  - Flat `/etc/valkey/valkey.conf` (persisted on the `data` PVC via
    `subPath: config`) and `/etc/valkey/sentinel.conf` (ephemeral `emptyDir`,
    regenerated from live Valkey/peer discovery on pod recreation), both
    without `include` directives so `CONFIG REWRITE` survives in-place
    restarts and post-failover Valkey roles survive full-cluster recreation.
  - Generated SHA-256 `aclfile` (`/etc/valkey/users.acl`) with optional
    workload ACL directory merge (`VALKEY_ACL_DIR`), unconditional `masterauth`,
    and optional Sentinel authentication via `valkey-secret` (`sentinel-password`).
  - Sentinel-first + peer-probe primary discovery, ordinal-0 split-brain guard,
    short-hostname FQDN normalization, and `min-replicas-to-write 1`.
  - Pod Security `restricted` hardening, `1Gi` PVC / `768Mi` memory limit /
    `256mb` `maxmemory`, omitted CPU limits, and exact-output probes using
    `valkey-cli` and `VALKEYCLI_AUTH`.
  - Prefixed Sentinel ConfigMaps (`valkey-sentinel-config`,
    `valkey-sentinel-custom-config`) for safe same-namespace coexistence with
    `components/redis/`, and omitted the deprecated static ordinal-0 ClusterIP
    Service (clients discover the active primary via `valkey-sentinel:26379`).

[Unreleased]: https://github.com/STN-DTS/kustomize-manifests/compare/valkey-9.2.2.000...HEAD
[valkey-9.2.2.000]: https://github.com/STN-DTS/kustomize-manifests/releases/tag/valkey-9.2.2.000
