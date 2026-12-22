# Valkey `dev` environment overlay

This overlay provides a Valkey primary/replica deployment with Sentinel for
development and testing. It uses flat config generation (`init-valkey` and
`init-sentinel` merge base and custom ConfigMaps into writable files) so
overlays can change environment-specific settings without copying the base
configuration and without `CONFIG REWRITE` include-file conflicts.
This is not Valkey Cluster mode.

## Overview

- **Valkey**: 3 pods (one initial primary and two replicas).
- **Sentinel**: 1 replica with quorum 1. It can authorize failover, but there is
  no Sentinel redundancy.
- **Authentication**: Valkey requires a password from `valkey-secret-dev`, key
  `password`. Sentinel uses the same password to authenticate to Valkey, but
  Sentinel clients do not need a password unless `sentinel-password` is added
  to `valkey-secret-dev`.
- **Resources**: Minimal CPU requests and memory requests/limits for
  development (CPU limits are omitted to avoid CFS throttling).
- **Storage**: 1Gi PVC per Valkey pod.

The overlay includes a committed example password for disposable testing only.
Replace it with a secret-management solution before using this pattern outside
an isolated development environment.

## Quick start

Run these commands from the repository root:

```bash
# Deploy to the default namespace
kubectl apply --kustomize examples/valkey/overlays/dev/

# Create a namespace before deploying to it
kubectl create namespace my-dev
kubectl apply --kustomize examples/valkey/overlays/dev/ --namespace my-dev

# Cleanup
kubectl delete --kustomize examples/valkey/overlays/dev/ --namespace my-dev
```

Without `--namespace`, Kubernetes uses the current default namespace. The
development password is not suitable for production.

## Resources

### Valkey StatefulSet: `valkey-dev`

- **Replicas**: 3.
- **Initial primary**: `valkey-dev-0`.
- **Initial replicas**: `valkey-dev-1` and `valkey-dev-2`.
- **Resources**: 50m CPU request; 128Mi memory request, 384Mi limit.
- **Valkey maxmemory**: 128mb.

### Sentinel StatefulSet: `valkey-sentinel-dev`

- **Replicas**: 1.
- **Monitor target**: `valkey-dev-0.valkey-headless-dev`, quorum 1.
- **Client authentication**: Not enabled.
- **Resources**: 25m CPU request; 64Mi memory request, 128Mi limit.

### Services

- `valkey-headless-dev`: Headless service for Valkey pod DNS.
- `valkey-sentinel-headless-dev`: Headless service for Sentinel peer discovery.
- `valkey-sentinel-dev`: ClusterIP service for Sentinel clients to discover the
  current primary dynamically.

Unlike the legacy `components/redis` base, `components/valkey` intentionally
omits a static ClusterIP Service targeting ordinal 0; use a Sentinel-aware
client pointing at `valkey-sentinel-dev:26379`.

### ConfigMaps and Secret

ConfigMaps are generated with a content hash in their names. Their names follow
these patterns and the hash changes when the content changes:

- `valkey-config-dev-<hash>`
- `valkey-custom-config-dev-<hash>`
- `valkey-sentinel-config-dev-<hash>`
- `valkey-sentinel-custom-config-dev-<hash>`

The `valkey-secret-dev` Secret contains the Valkey password under the `password`
key (and optionally `sentinel-password` to enable Sentinel authentication).

## Configuration

The base Valkey and Sentinel init containers merge the base and custom config
files into single flat configs (`/etc/valkey/valkey.conf` and
`/etc/valkey/sentinel.conf`). Overlays patch the custom ConfigMaps instead of
copying the full base configuration. To add workload ACL users without causing
`CONFIG REWRITE` duplicate-user errors, mount `*.conf` files onto the
`init-valkey` container at `/etc/valkey-acl` (or `VALKEY_ACL_DIR`) so
`init-valkey` merges them into the generated `aclfile`
(`/etc/valkey/users.acl`). Do not redefine `user default` in workload ACL files:

- `valkey-custom-patch.yaml` changes environment-specific Valkey settings.
- `sentinel-custom-patch.yaml` sets the monitor target and quorum.
- `statefulset-patch.yaml` sets development resources, storage, and Valkey
  startup-discovery service names.
- `sentinel-patch.yaml` sets Sentinel replicas, resources, and headless service
  name.

The ConfigMap patch resource names use the unsuffixed base names; Kustomize
applies `-dev` to the rendered resources.

## Testing your deployment

Set `NAMESPACE` to the namespace where the overlay is deployed:

```bash
NAMESPACE=default
```

To retrieve the Valkey password for a client:

```bash
kubectl get secret valkey-secret-dev --namespace "$NAMESPACE" \
  -o jsonpath='{.data.password}' | base64 --decode
```

The Valkey container already has the password in `VALKEY_PASSWORD`. Use
`VALKEYCLI_AUTH` for commands inside the pod so the password is not included in
the `valkey-cli` argument list:

```bash
kubectl exec --namespace "$NAMESPACE" valkey-dev-0 -- \
  sh -c 'VALKEYCLI_AUTH="$VALKEY_PASSWORD" valkey-cli ping'
# Should return: PONG
```

Sentinel client connections are not password-protected in this dev overlay:

```bash
kubectl exec --namespace "$NAMESPACE" valkey-sentinel-dev-0 -- \
  valkey-cli -p 26379 ping
# Should return: PONG
```

Check Valkey and Sentinel configuration:

```bash
kubectl exec --namespace "$NAMESPACE" valkey-dev-0 -- \
  sh -c 'VALKEYCLI_AUTH="$VALKEY_PASSWORD" valkey-cli config get maxmemory'

kubectl exec --namespace "$NAMESPACE" valkey-sentinel-dev-0 -- \
  valkey-cli -p 26379 sentinel masters
```

Test replication after the pods are ready:

```bash
kubectl exec --namespace "$NAMESPACE" valkey-dev-0 -- \
  sh -c 'VALKEYCLI_AUTH="$VALKEY_PASSWORD" valkey-cli set test-key "Hello World"'

kubectl exec --namespace "$NAMESPACE" valkey-dev-1 -- \
  sh -c 'VALKEYCLI_AUTH="$VALKEY_PASSWORD" valkey-cli get test-key'
# Should return: Hello World
```

## Limitations and production use

- The single Sentinel has no redundancy. For production, keep the base's 3
  Sentinel replicas with quorum 2.
- Replace the committed example password and development-sized resources
  before using this configuration outside disposable testing.
- Migrating from `components/redis`: Redis 8.x RDB/AOF files are not guaranteed
  to be compatible with Valkey 9.2.2. Deploy Valkey side-by-side with fresh
  PVCs (resource names do not collide with `components/redis`) and cut over
  clients to `valkey-sentinel:26379` (or `valkey-sentinel-dev:26379` for this
  dev overlay).
