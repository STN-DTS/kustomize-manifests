# Changelog — Redis

All notable changes to the `redis` Kustomize component are documented in this file.

Releases follow the repository tagging convention:
`redis-<product-version>.<manifest-version>`.

## [Unreleased]

## [redis-8.12.2.003] - 2026-12-23

### Added
- Automatic Kustomize `namePrefix` and `nameSuffix` support via
  `components/redis/name-reference.yaml` and Downward API annotations:
  Kustomize now propagates the exact transformed Service and StatefulSet names
  into `init-redis` and `init-sentinel` (`SENTINEL_HOST`,
  `REDIS_HEADLESS_SERVICE`, `SENTINEL_HEADLESS_SERVICE`, and the default
  `sentinel monitor` target `redis-0.redis-headless`), while still honoring
  explicit env var or monitor host overrides.

### Changed
- Removed redundant `SENTINEL_HOST`, `REDIS_HEADLESS_SERVICE`, and
  `SENTINEL_HEADLESS_SERVICE` env defaults from base StatefulSets and
  `examples/redis/overlays/dev` patches.

## [redis-8.12.2.002] - 2026-12-22

### Upgrade Notes
- Redis PVC layout (`/data` at PVC root, `/etc/redis` on `emptyDir`), Service
  names, and ConfigMap names remain unchanged — no data migration or overlay
  changes are required.
- Init containers now fail closed (exit non-zero to retry) when live
  replication topology is contradictory (conflicting `role:master` peers or
  disagreeing replica upstreams), when passwords contain CR/LF characters, or
  when workload ACL files fail to read.
- Because `/etc/redis` remains ephemeral (`emptyDir`) to preserve backward
  compatibility with existing Redis PVCs, full-cluster cold restarts without
  any surviving peers still fall back to ordinal `0` (unlike `components/valkey`,
  which persists config on a PVC `subPath`).

### Fixed
- Hardened `init-redis` and `init-sentinel` to always scan all Redis peers
  without early `break`, fail closed on conflicting primaries or disagreeing
  replica upstreams, and reconcile Sentinel answers against live peer roles and
  replica upstreams.
- Updated `init-redis` to recover a promoted non-0 primary when surviving
  replicas report it as `master_host` while Sentinel is unavailable (preventing
  a replication cycle to `redis-0`), write `/etc/redis/redis.conf` atomically,
  validate TCP ports (`1–65535`), reject CR/LF in credentials, fail on workload
  ACL `grep` read errors (`rc > 1`), and honor `SENTINEL_MASTER_NAME`.
- Updated `init-sentinel` to recover the primary from surviving replicas'
  `master_host`/`master_port` when all Sentinels restart while the promoted
  primary is down, validate TCP ports (`1–65535`), and reject CR/LF in
  credentials.
- Corrected the `replica-priority` comment in `components/redis/config/redis.conf`
  (lower non-zero values are preferred; `0` disables promotion).
- Set `SENTINEL_PEER_SCAN_COUNT: "1"` in `examples/redis/overlays/dev/sentinel-patch.yaml`
  and retried the initial `SET` in `tests/e2e/redis/chainsaw-test.yaml` to avoid
  a startup `NOREPLICAS` race.

## [redis-8.12.2.001] - 2026-12-22

### Fixed
- Disabled `off-cpu-tracking` in `components/redis/config/sentinel.conf` to stop
  benign `Event loop cycle off-CPU (blocked)` warning floods caused by
  Sentinel's synchronous DNS lookups when `sentinel resolve-hostnames yes` is
  enabled on Redis 8.12+.

## [redis-8.12.2.000] - 2026-12-15

### Changed
- Upgraded Redis image (`docker.io/library/redis`) and `app.kubernetes.io/version`
  label from `8.12.0-trixie` to `8.12.2-trixie`.
- Removed `resources.limits.cpu` from `redis`, `init-redis`, `sentinel`, and
  `init-sentinel` (and the `examples/redis/overlays/dev` patches) to avoid CFS
  throttling.
- Lowered `sentinel` `resources.requests.memory` from `128Mi` to `64Mi`
  (keeping `requests.cpu: 50m` and `limits.memory: 256Mi`) based on observed
  cluster usage (~21–27 MiB/pod); kept `redis` requests at `100m` / `256Mi` to
  match `maxmemory 256mb` and preserve CFS share.

## [redis-8.12.0.002] - 2026-12-09

### Fixed
- Normalized short `<pod>.<service>` monitor hosts in `init-sentinel` (both
  static `sentinel-custom.conf` fallbacks and peer Sentinel responses) to
  namespace-qualified FQDNs matching `replica-announce-ip`, preventing duplicate
  `sentinel known-replica` entries for `redis-0` after failover.

## [redis-8.12.0.001] - 2026-12-04

### Upgrade Notes
- `min-replicas-to-write 1` is now enabled in the base `redis.conf`. Overlays
  running a single Redis instance (0 replicas) must override
  `min-replicas-to-write 0` in `redis-custom.conf` or writes will fail with
  `NOREPLICAS`.

### Fixed
- Enabled split-brain protection (`min-replicas-to-write 1`,
  `min-replicas-max-lag 10`) in `redis.conf`.
- Updated `init-sentinel` to discover the active primary via peer Sentinels and
  Redis peer probing before falling back to static `sentinel-custom.conf`.
- Guarded `init-redis` so `redis-0` exits and retries instead of bootstrapping
  as primary when Sentinel is unreachable and a peer replica already follows
  another primary.

## [redis-8.12.0.000] - 2026-11-25

### Upgrade Notes
- Redis authentication now uses a generated `aclfile` (SHA-256 hashed default
  user with optional workload ACL directory merge) and writes `masterauth` on
  every pod.
- Base StatefulSets now use `Parallel` pod management, `PodDisruptionBudgets`,
  `1Gi` PVC / `768Mi` memory defaults, Pod Security `restricted` hardening, and
  scoped `podAntiAffinity`. Review existing overlay patches for conflicts.
- Overlays using `nameSuffix` must patch the Redis Service's
  `statefulset.kubernetes.io/pod-name` selector to match the suffixed pod name.

### Changed
- Upgraded Redis image (`docker.io/library/redis`) and `app.kubernetes.io/version`
  label from `8.10.3-trixie` to `8.12.0-trixie`.
- Rendered flat `redis.conf` and `sentinel.conf` files (no `include` directives)
  so `CONFIG REWRITE` survives in-place container restarts without duplicate
  master/user errors or stale `replicaof` reversions.
- Switched Redis authentication to a generated `aclfile` and wrote `masterauth`
  on every pod with safe escaping.
- Announced stable pod FQDNs, enabled `publishNotReadyAddresses` on headless
  services, and hardened `init-redis` primary discovery with Sentinel response
  validation and peer probing.
- Added base `PodDisruptionBudgets`, `Parallel` pod management, diskless sync,
  `1Gi` PVC / `768Mi` memory defaults, Pod Security `restricted` hardening, and
  scoped `podAntiAffinity`.

### Fixed
- Fixed readiness, startup, and liveness probes to verify `PONG`/`LOADING`
  output and removed unauthenticated `preStop` save.
- Added support for optional Sentinel authentication via `secretKeyRef`.

## [redis-8.10.3.000] - 2026-11-11

### Changed
- Upgraded Redis image (`docker.io/library/redis`) and `app.kubernetes.io/version`
  label from `8.2.5-bookworm` to `8.10.3-trixie`.

### Fixed
- Clarified the static pod selector in `redis-service.yaml` and aligned the
  `examples/redis/overlays/dev` overlay and documentation.

## [redis-8.2.5.000] - 2026-04-20

### Changed
- Upgraded Redis image (`docker.io/library/redis`) and `app.kubernetes.io/version`
  label from `7.4.7-bookworm` to `8.2.5-bookworm`.

## [redis-7.4.7.000] - 2025-11-21

### Added
- Initial Redis `7.4.7` primary/replica StatefulSet + Sentinel Kustomize
  component (`components/redis/`) and development overlay
  (`examples/redis/overlays/dev/`).

[Unreleased]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.2.003...HEAD
[redis-8.12.2.003]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.2.002...redis-8.12.2.003
[redis-8.12.2.002]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.2.001...redis-8.12.2.002
[redis-8.12.2.001]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.2.000...redis-8.12.2.001
[redis-8.12.2.000]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.0.002...redis-8.12.2.000
[redis-8.12.0.002]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.0.001...redis-8.12.0.002
[redis-8.12.0.001]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.12.0.000...redis-8.12.0.001
[redis-8.12.0.000]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.10.3.000...redis-8.12.0.000
[redis-8.10.3.000]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-8.2.5.000...redis-8.10.3.000
[redis-8.2.5.000]: https://github.com/STN-DTS/kustomize-manifests/compare/redis-7.4.7.000...redis-8.2.5.000
[redis-7.4.7.000]: https://github.com/STN-DTS/kustomize-manifests/releases/tag/redis-7.4.7.000
