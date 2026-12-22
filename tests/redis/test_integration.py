"""Live container integration tests for components/redis.

Spins up temporary podman (or docker) containers using the exact image tag,
ConfigMaps, init scripts, and probe commands rendered by `kubectl kustomize`.

Run:
    python3 -m unittest tests/redis/test_integration.py -v

Optional environment variables:
    CONTAINER_RUNTIME   "podman" or "docker" (auto-detected if unset)
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import time
import unittest
import uuid
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BASE_DIR = REPO_ROOT / "components" / "redis"

# Special-character passwords exercise shell/printf escaping and SHA-256 ACL hashing.
REDIS_PASS = 'a"b\\c #d'
SENTINEL_PASS = 's"p\\2 #b'
WORKLOAD_USER = "indexer"
WORKLOAD_PASS = "idx-secret-123"


def detect_runtime() -> str:
    explicit = os.environ.get("CONTAINER_RUNTIME")

    if explicit:
        return explicit

    for candidate in ("podman", "docker"):
        if shutil.which(candidate):
            return candidate

    raise RuntimeError("Neither 'podman' nor 'docker' found in PATH")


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

    raise RuntimeError(f"Resource {kind}/{name} not found")


def run_cmd(cmd: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)

    if check and proc.returncode != 0:
        raise AssertionError(
            f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

    return proc


def vol_opt(src: str, dst: str, *, ro: bool = False, runtime: str = "podman") -> str:
    opts = []

    if ro:
        opts.append("ro")

    if runtime == "podman":
        opts.append("Z")

    return f"{src}:{dst}:{','.join(opts)}" if opts else f"{src}:{dst}"


class RedisClusterHarness:
    """Manages a temporary multi-container Redis + Sentinel cluster."""

    def __init__(self, runtime: str, docs: list[dict[str, Any]], *, sentinel_pass: str = "") -> None:
        self.runtime = runtime
        self.sentinel_pass = sentinel_pass
        self.run_id = uuid.uuid4().hex[:8]
        self.network = f"redis-kustomize-test-{self.run_id}"
        self.containers: list[str] = []
        self.volumes: set[str] = set()

        redis_sts = find_doc(docs, "StatefulSet", "redis")
        sent_sts = find_doc(docs, "StatefulSet", "redis-sentinel")

        redis_pod = redis_sts["spec"]["template"]["spec"]
        sent_pod = sent_sts["spec"]["template"]["spec"]

        self.image: str = redis_pod["containers"][0]["image"]
        self.redis_uid = f"{redis_pod['securityContext']['runAsUser']}:{redis_pod['securityContext']['runAsGroup']}"
        self.sent_uid = f"{sent_pod['securityContext']['runAsUser']}:{sent_pod['securityContext']['runAsGroup']}"

        self.init_redis_script: str = redis_pod["initContainers"][0]["command"][2]
        self.init_sent_script: str = sent_pod["initContainers"][0]["command"][2]

        self.redis_startup_cmd: str = redis_pod["containers"][0]["startupProbe"]["exec"]["command"][2]
        self.redis_ready_cmd: str = redis_pod["containers"][0]["readinessProbe"]["exec"]["command"][2]
        self.redis_live_cmd: str = redis_pod["containers"][0]["livenessProbe"]["exec"]["command"][2]
        self.sent_ready_cmd: str = sent_pod["containers"][0]["readinessProbe"]["exec"]["command"][2]

        self.cfg_src = BASE_DIR / "config"
        self.acl_vol = f"rt-{self.run_id}-acl"

        run_cmd([self.runtime, "network", "create", self.network])
        self._create_volume(self.acl_vol, self.redis_uid)
        acl_content = (
            "# Comment line to verify init-redis strips comments from aclfile\n\n"
            f"user {WORKLOAD_USER} on >{WORKLOAD_PASS} ~idx:* +@read +ping\n"
        )
        run_cmd([
            self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
            "--env", f"ACL_CONTENT={acl_content}",
            "--volume", f"{self.acl_vol}:/acl",
            self.image, "sh", "-c",
            f'printf "%s" "$ACL_CONTENT" > /acl/users-dev.conf && chown {self.redis_uid} /acl /acl/users-dev.conf && chmod 0700 /acl && chmod 0600 /acl/users-dev.conf',
        ])

    def _create_volume(self, name: str, uid_gid: str) -> None:
        if name in self.volumes:
            return
        run_cmd([self.runtime, "volume", "create", name])
        self.volumes.add(name)
        run_cmd([
            self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
            "--volume", f"{name}:/target",
            self.image, "sh", "-c",
            f"touch /target/.keep && chown {uid_gid} /target /target/.keep && chmod 0700 /target && chmod 0600 /target/.keep",
        ])

    def _reset_volume(self, name: str, uid_gid: str) -> None:
        if name in self.volumes:
            run_cmd([
                self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
                "--volume", f"{name}:/target",
                self.image, "sh", "-c",
                f"rm -rf /target/* /target/.[!.]* /target/..?* && touch /target/.keep && chown {uid_gid} /target /target/.keep && chmod 0700 /target && chmod 0600 /target/.keep",
            ])
        else:
            self._create_volume(name, uid_gid)

    def _read_volume_file(self, name: str, uid_gid: str, filename: str) -> str:
        return run_cmd([
            self.runtime, "run", "--rm", "--user", uid_gid, "--entrypoint", "",
            "--volume", f"{name}:/vol:ro",
            self.image, "cat", f"/vol/{filename}",
        ]).stdout

    def cleanup(self) -> None:
        for cname in reversed(self.containers):
            subprocess.run([self.runtime, "kill", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run([self.runtime, "rm", "--force", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        for vname in sorted(self.volumes):
            subprocess.run([self.runtime, "volume", "rm", "--force", vname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        subprocess.run([self.runtime, "network", "rm", "--force", self.network], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def force_rm(self, cname: str) -> None:
        """Immediately kill and remove a container without waiting for the default stop timeout."""
        subprocess.run([self.runtime, "kill", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run_cmd([self.runtime, "rm", "--force", cname])

    def _cfg_vol(self, kind: str, idx: int) -> str:
        return f"rt-{self.run_id}-{kind}-{idx}-cfg"

    def _data_vol(self, idx: int) -> str:
        return f"rt-{self.run_id}-redis-{idx}-data"

    def _ensure_pod_vols(self, kind: str, idx: int, *, wipe_config: bool = False) -> tuple[str, str | None]:
        uid_gid = self.redis_uid if kind == "redis" else self.sent_uid
        cfg_vol = self._cfg_vol(kind, idx)
        if wipe_config:
            self._reset_volume(cfg_vol, uid_gid)
        else:
            self._create_volume(cfg_vol, uid_gid)

        data_vol: str | None = None
        if kind == "redis":
            data_vol = self._data_vol(idx)
            self._create_volume(data_vol, uid_gid)

        return cfg_vol, data_vol

    def redis_cname(self, idx: int) -> str:
        return f"rt-{self.run_id}-redis-{idx}"

    def sent_cname(self, idx: int) -> str:
        return f"rt-{self.run_id}-sentinel-{idx}"

    def run_init_redis(
        self,
        idx: int,
        *,
        pod_ip: str = "10.89.0.10",
        sentinel_host: str = "redis-sentinel",
        redis_pass: str = REDIS_PASS,
        wipe_config: bool = False,
        check: bool = True,
    ) -> str | subprocess.CompletedProcess[str]:
        cfg_vol, _ = self._ensure_pod_vols("redis", idx, wipe_config=wipe_config)

        proc = run_cmd([
            self.runtime, "run", "--rm", "--network", self.network,
            "--hostname", f"redis-{idx}",
            "--read-only", "--user", self.redis_uid, "--entrypoint", "",
            "--env", f"POD_NAME=redis-{idx}",
            "--env", "POD_NAMESPACE=default",
            "--env", f"POD_IP={pod_ip}",
            "--env", f"REDIS_PASSWORD={redis_pass}",
            "--env", f"SENTINEL_HOST={sentinel_host}",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--env", "REDIS_HEADLESS_SERVICE=redis-headless",
            "--env", "REDIS_ACL_DIR=/etc/redis-acl",
            "--env", "REDIS_PEER_SCAN_COUNT=3",
            "--volume", f"{cfg_vol}:/etc/redis",
            "--volume", vol_opt(str(self.cfg_src / "redis.conf"), "/mnt/redis.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "redis-custom.conf"), "/mnt/redis-custom.conf", ro=True, runtime=self.runtime),
            "--volume", f"{self.acl_vol}:/etc/redis-acl:ro",
            self.image, "bash", "-c", self.init_redis_script,
        ], check=check)

        if not check:
            return proc

        return self._read_volume_file(cfg_vol, self.redis_uid, "redis.conf")

    def start_redis(self, idx: int) -> str:
        cfg_vol, data_vol = self._ensure_pod_vols("redis", idx)
        cname = self.redis_cname(idx)

        if cname not in self.containers:
            self.containers.append(cname)

        fqdn = f"redis-{idx}.redis-headless.default.svc.cluster.local"
        short = f"redis-{idx}.redis-headless"

        run_cmd([
            self.runtime, "run", "--detach", "--name", cname, "--network", self.network,
            "--hostname", f"redis-{idx}",
            "--network-alias", fqdn,
            "--network-alias", short,
            "--read-only", "--user", self.redis_uid, "--entrypoint", "",
            "--env", f"REDIS_PASSWORD={REDIS_PASS}",
            "--volume", f"{cfg_vol}:/etc/redis",
            "--volume", f"{data_vol}:/data",
            self.image, "redis-server", "/etc/redis/redis.conf",
        ])

        return cname

    def run_init_sentinel(
        self,
        idx: int,
        *,
        pod_ip: str = "10.89.0.20",
        wipe_config: bool = False,
        check: bool = True,
    ) -> str | subprocess.CompletedProcess[str]:
        cfg_vol, _ = self._ensure_pod_vols("sentinel", idx, wipe_config=wipe_config)

        proc = run_cmd([
            self.runtime, "run", "--rm", "--network", self.network,
            "--hostname", f"redis-sentinel-{idx}",
            "--read-only", "--user", self.sent_uid, "--entrypoint", "",
            "--env", f"POD_NAME=redis-sentinel-{idx}",
            "--env", "POD_NAMESPACE=default",
            "--env", f"POD_IP={pod_ip}",
            "--env", f"REDIS_PASSWORD={REDIS_PASS}",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--env", "SENTINEL_HEADLESS_SERVICE=redis-sentinel-headless",
            "--env", "SENTINEL_PEER_SCAN_COUNT=3",
            "--env", "REDIS_PEER_SCAN_COUNT=3",
            "--volume", f"{cfg_vol}:/etc/redis",
            "--volume", vol_opt(str(self.cfg_src / "sentinel.conf"), "/mnt/sentinel.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "sentinel-custom.conf"), "/mnt/sentinel-custom.conf", ro=True, runtime=self.runtime),
            self.image, "bash", "-c", self.init_sent_script,
        ], check=check)

        if not check:
            return proc

        return self._read_volume_file(cfg_vol, self.sent_uid, "sentinel.conf")

    def start_sentinel(self, idx: int) -> str:
        cfg_vol, _ = self._ensure_pod_vols("sentinel", idx)
        cname = self.sent_cname(idx)

        if cname not in self.containers:
            self.containers.append(cname)

        fqdn = f"redis-sentinel-{idx}.redis-sentinel-headless.default.svc.cluster.local"
        short = f"redis-sentinel-{idx}.redis-sentinel-headless"

        run_cmd([
            self.runtime, "run", "--detach", "--name", cname, "--network", self.network,
            "--hostname", f"redis-sentinel-{idx}",
            "--network-alias", fqdn,
            "--network-alias", short,
            "--network-alias", "redis-sentinel",
            "--read-only", "--user", self.sent_uid, "--entrypoint", "",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--volume", f"{cfg_vol}:/etc/redis",
            self.image, "redis-sentinel", "/etc/redis/sentinel.conf",
        ])

        return cname

    def exec_redis_cli(self, idx: int, *args: str, auth: str | None = REDIS_PASS, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.runtime, "exec"]

        if auth is not None:
            cmd += ["--env", f"REDISCLI_AUTH={auth}"]

        cmd += [self.redis_cname(idx), "redis-cli", "--no-auth-warning", *args]

        return run_cmd(cmd, check=check)

    def exec_sentinel_cli(self, idx: int, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.runtime, "exec"]

        if self.sentinel_pass:
            cmd += ["--env", f"REDISCLI_AUTH={self.sentinel_pass}"]

        cmd += [self.sent_cname(idx), "redis-cli", "-p", "26379", "--no-auth-warning", *args]

        return run_cmd(cmd, check=check)

    def wait_until(self, predicate, *, timeout: float = 30.0, interval: float = 0.5, desc: str = "condition") -> Any:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None

        while time.monotonic() < deadline:
            try:
                result = predicate()

                if result:
                    return result
            except Exception as exc:  # noqa: BLE001
                last_err = exc

            time.sleep(interval)

        raise AssertionError(f"Timed out waiting for {desc}" + (f" (last error: {last_err})" if last_err else ""))


class TestRedisHAIntegration(unittest.TestCase):
    runtime: str
    docs: list[dict[str, Any]]
    cluster: RedisClusterHarness

    @classmethod
    def setUpClass(cls) -> None:
        cls.runtime = detect_runtime()
        cls.docs = kustomize_build(BASE_DIR)
        cls.cluster = RedisClusterHarness(cls.runtime, cls.docs)

        try:
            # Bootstrap redis-0 first, then redis-1 & redis-2 (also exercises peer-probe bootstrap)
            cls.cluster.run_init_redis(0, pod_ip="10.89.10.10")
            cls.cluster.start_redis(0)
            cls.cluster.wait_until(
                lambda: cls.cluster.exec_redis_cli(0, "ping", check=False).stdout.strip() == "PONG",
                desc="redis-0 ready",
            )

            for i in (1, 2):
                cls.cluster.run_init_redis(i, pod_ip=f"10.89.10.{10 + i}")
                cls.cluster.start_redis(i)

            for i in (1, 2):
                cls.cluster.wait_until(
                    lambda idx=i: "master_link_status:up" in cls.cluster.exec_redis_cli(idx, "info", "replication", check=False).stdout,
                    desc=f"redis-{i} replicating from redis-0",
                )

            # Bootstrap 3 Sentinels
            for i in range(3):
                cls.cluster.run_init_sentinel(i, pod_ip=f"10.89.10.{20 + i}")
                cls.cluster.start_sentinel(i)

            cls.cluster.wait_until(
                lambda: cls.cluster.exec_sentinel_cli(0, "sentinel", "ckquorum", "mymaster", check=False).stdout.strip().startswith("OK 3 usable Sentinels"),
                desc="Sentinel 3-node quorum",
            )
        except Exception:
            cls.cluster.cleanup()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cluster.cleanup()

    def test_01_basic_read_write_replication_and_workload_acl(self) -> None:
        self.assertEqual(self.cluster.exec_redis_cli(0, "set", "idx:hello", "world").stdout.strip(), "OK")

        for replica in (1, 2):
            val = self.cluster.wait_until(
                lambda idx=replica: self.cluster.exec_redis_cli(idx, "get", "idx:hello", check=False).stdout.strip() == "world",
                desc=f"replication to redis-{replica}",
            )

            self.assertTrue(val)

        # Workload ACL user can read idx:* and PING, but cannot write
        acl_get = run_cmd([
            self.runtime, "exec", self.cluster.redis_cname(0),
            "redis-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "get", "idx:hello",
        ])

        self.assertEqual(acl_get.stdout.strip(), "world")

        acl_set = run_cmd([
            self.runtime, "exec", self.cluster.redis_cname(0),
            "redis-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "set", "idx:denied", "1",
        ])

        self.assertIn("NOPERM", acl_set.stdout + acl_set.stderr)

    def test_02_probes_validate_pong_and_reject_bad_auth(self) -> None:
        run_cmd([self.runtime, "exec", self.cluster.redis_cname(0), "sh", "-c", self.cluster.redis_startup_cmd])
        run_cmd([self.runtime, "exec", self.cluster.redis_cname(0), "sh", "-c", self.cluster.redis_ready_cmd])
        run_cmd([self.runtime, "exec", self.cluster.redis_cname(0), "sh", "-c", self.cluster.redis_live_cmd])
        run_cmd([self.runtime, "exec", self.cluster.sent_cname(0), "sh", "-c", self.cluster.sent_ready_cmd])

        bad_pass = run_cmd(
            [self.runtime, "exec", "--env", "REDIS_PASSWORD=wrong", self.cluster.redis_cname(0), "sh", "-c", self.cluster.redis_ready_cmd],
            check=False,
        )

        self.assertNotEqual(bad_pass.returncode, 0, "readinessProbe must fail on WRONGPASS")

        no_pass = run_cmd(
            [self.runtime, "exec", "--env", "REDIS_PASSWORD=", self.cluster.redis_cname(0), "sh", "-c", self.cluster.redis_ready_cmd],
            check=False,
        )

        self.assertNotEqual(no_pass.returncode, 0, "readinessProbe must fail on NOAUTH")

    def test_03_failover_masterauth_restarts_and_pod_recreation(self) -> None:
        # 1. Trigger failover away from redis-0
        self.cluster.exec_sentinel_cli(0, "sentinel", "failover", "mymaster")

        def get_promoted_master() -> str | None:
            lines = self.cluster.exec_sentinel_cli(
                0, "--raw", "sentinel", "get-master-addr-by-name", "mymaster", check=False
            ).stdout.strip().splitlines()

            if lines and not lines[0].startswith("redis-0."):
                return lines[0]

            return None

        new_master_host = self.cluster.wait_until(get_promoted_master, timeout=30.0, desc="failover promotion")
        new_idx = int(new_master_host.split(".")[0].split("-")[1])

        # 2. Verify demoted redis-0 replicates from the new primary (verifies unconditional masterauth)
        self.cluster.wait_until(
            lambda: (
                "role:slave" in (info := self.cluster.exec_redis_cli(0, "info", "replication", check=False).stdout)
                and "master_link_status:up" in info
            ),
            timeout=25.0,
            desc="demoted redis-0 replicating with master_link_status:up",
        )

        # Verify Sentinel tracks exactly 2 replicas (no duplicate short-name + FQDN entry for redis-0)
        def two_fqdn_replicas() -> bool:
            raw = self.cluster.exec_sentinel_cli(0, "--raw", "sentinel", "replicas", "mymaster", check=False).stdout.splitlines()
            ips = [raw[i + 1] for i in range(len(raw) - 1) if raw[i] == "ip"]
            return len(ips) == 2 and all(ip.endswith(".redis-headless.default.svc.cluster.local") for ip in ips)

        self.cluster.wait_until(two_fqdn_replicas, timeout=15.0, desc="exactly 2 FQDN replicas in Sentinel")

        # Write through promoted primary and verify it replicates back to demoted redis-0
        self.assertEqual(self.cluster.exec_redis_cli(new_idx, "set", "idx:after-failover", "yes").stdout.strip(), "OK")

        self.cluster.wait_until(
            lambda: self.cluster.exec_redis_cli(0, "get", "idx:after-failover", check=False).stdout.strip() == "yes",
            desc="replication from promoted primary to demoted redis-0",
        )

        # 3. In-place container restarts (no initContainer re-run; preserves /etc/redis emptyDir)
        run_cmd([self.runtime, "restart", self.cluster.sent_cname(0)])
        run_cmd([self.runtime, "restart", self.cluster.redis_cname(new_idx)])

        self.cluster.wait_until(
            lambda: self.cluster.exec_sentinel_cli(0, "ping", check=False).stdout.strip() == "PONG",
            desc="sentinel-0 healthy after in-place restart (no Duplicate master name)",
        )

        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_redis_cli(new_idx, "info", "replication", check=False).stdout,
            desc=f"promoted redis-{new_idx} stays role:master after in-place restart",
        )

        acl_ping = run_cmd([
            self.runtime, "exec", self.cluster.redis_cname(new_idx),
            "redis-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "ping",
        ])

        self.assertEqual(acl_ping.stdout.strip(), "PONG", "Workload ACL user must work after CONFIG REWRITE + restart")

        # 4. Pod recreation of promoted non-0 primary (fresh /etc/redis, new IP -> FQDN self-check)
        # Use force_rm (instant kill + rm) so Sentinel still reports new_idx as primary during init-redis.
        self.cluster.force_rm(self.cluster.redis_cname(new_idx))
        conf_text = self.cluster.run_init_redis(new_idx, pod_ip="10.89.10.99", wipe_config=True)
        self.assertNotIn("replicaof ", conf_text, "Recreated promoted primary must not get replicaof")
        self.cluster.start_redis(new_idx)

        self.cluster.wait_until(
            lambda: self.cluster.exec_redis_cli(new_idx, "ping", check=False).stdout.strip() == "PONG",
            desc=f"recreated redis-{new_idx} ready",
        )

        # Determine whichever non-0 pod Sentinel currently considers a healthy primary (no s_down/o_down).
        def get_healthy_non_zero_master() -> int | None:
            lines = self.cluster.exec_sentinel_cli(
                0, "--raw", "sentinel", "master", "mymaster", check=False
            ).stdout.splitlines()
            info = dict(zip(lines[0::2], lines[1::2]))
            ip = info.get("ip", "")
            flags = info.get("flags", "")
            if flags == "master" and ip and not ip.startswith("redis-0."):
                return int(ip.split(".")[0].split("-")[1])
            return None

        active_idx = self.cluster.wait_until(get_healthy_non_zero_master, timeout=25.0, desc="healthy non-0 primary")
        other_non_zero = 3 - active_idx
        self.cluster.wait_until(
            lambda: (
                "role:master" in self.cluster.exec_redis_cli(active_idx, "info", "replication", check=False).stdout
                and "role:slave" in self.cluster.exec_redis_cli(other_non_zero, "info", "replication", check=False).stdout
            ),
            timeout=25.0,
            desc=f"only redis-{active_idx} is role:master before redis-0 peer probe",
        )

        # 5. Pod recreation of demoted redis-0 with unreachable Sentinel -> peer probe must prevent split-brain
        #    (retry like Kubernetes initContainer backoff in case Sentinel is mid-failover between redis-1 and redis-2)
        self.cluster.force_rm(self.cluster.redis_cname(0))

        def init_r0_peer_probe() -> str | None:
            proc = self.cluster.run_init_redis(
                0, pod_ip="10.89.10.97", sentinel_host="unreachable-sentinel", wipe_config=True, check=False
            )
            if proc.returncode == 0:
                return self.cluster._read_volume_file(self.cluster._cfg_vol("redis", 0), self.cluster.redis_uid, "redis.conf")
            return None

        r0_text = self.cluster.wait_until(init_r0_peer_probe, timeout=25.0, desc="redis-0 peer-probe init")
        self.assertTrue(
            any(f'replicaof "redis-{i}.redis-headless.default.svc.cluster.local" 6379' in r0_text for i in (1, 2)),
            f"redis-0 peer probe must find an active non-0 primary, got:\n{r0_text}",
        )
        self.cluster.start_redis(0)
        self.cluster.wait_until(
            lambda: "master_link_status:up" in self.cluster.exec_redis_cli(0, "info", "replication", check=False).stdout,
            desc="recreated redis-0 replicating via peer-probe discovery",
        )

        # 6. Sentinel pod recreation with new IP -> discovers active non-0 primary from peer Sentinel
        #    and num-other-sentinels remains 2 (no stale voters)
        active_idx = self.cluster.wait_until(get_healthy_non_zero_master, timeout=25.0, desc="current non-0 primary before sentinel recreation")
        other_non_zero = 3 - active_idx
        self.cluster.force_rm(self.cluster.sent_cname(2))
        s2_text = self.cluster.run_init_sentinel(2, pod_ip="10.89.10.98", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster redis-{active_idx}.redis-headless",
            s2_text,
            "Recreated sentinel must discover active primary from peer Sentinel",
        )
        self.cluster.start_sentinel(2)

        def other_sentinels_is_two() -> bool:
            lines = self.cluster.exec_sentinel_cli(0, "--raw", "sentinel", "master", "mymaster", check=False).stdout.splitlines()
            info = dict(zip(lines[0::2], lines[1::2]))
            return info.get("num-other-sentinels") == "2"

        self.cluster.wait_until(other_sentinels_is_two, timeout=20.0, desc="stable num-other-sentinels == 2")

        # 7. Simultaneous recreation of ALL 3 Sentinels after failover -> must discover active_idx
        #    via Redis peer probe rather than resetting to redis-0
        for s_idx in range(3):
            self.cluster.force_rm(self.cluster.sent_cname(s_idx))

        for s_idx in range(3):
            s_text = self.cluster.run_init_sentinel(s_idx, pod_ip=f"10.89.10.{30 + s_idx}", wipe_config=True)
            self.assertIn(
                f"sentinel monitor mymaster redis-{active_idx}.redis-headless",
                s_text,
                f"Recreated sentinel-{s_idx} must discover active primary redis-{active_idx} via Redis probe",
            )
            self.cluster.start_sentinel(s_idx)

        self.cluster.wait_until(
            lambda: self.cluster.exec_sentinel_cli(0, "sentinel", "ckquorum", "mymaster", check=False).stdout.strip().startswith("OK 3 usable Sentinels"),
            timeout=25.0,
            desc="3 recreated Sentinels re-form quorum",
        )

        reported = self.cluster.exec_sentinel_cli(0, "--raw", "sentinel", "get-master-addr-by-name", "mymaster").stdout.strip().splitlines()
        self.assertTrue(
            reported and reported[0].startswith(f"redis-{active_idx}."),
            f"All-restarted Sentinels must still report redis-{active_idx} as primary, got {reported}",
        )

        # 7b. Promoted non-0 primary recreated while Sentinel is unavailable:
        #     - init-sentinel when all Sentinels restart while promoted primary is down must recover active_idx from replicas
        #     - init-redis must detect that surviving replicas report it as master_host and recover as PRIMARY (no cycle to redis-0)
        for s_idx in range(3):
            self.cluster.force_rm(self.cluster.sent_cname(s_idx))
        self.cluster.force_rm(self.cluster.redis_cname(active_idx))

        s_from_replicas = self.cluster.run_init_sentinel(0, pod_ip="10.89.10.40", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster redis-{active_idx}.redis-headless",
            s_from_replicas,
            "Sentinel recreated while promoted primary is down must recover primary from surviving replicas' master_host",
        )

        promoted_recover_text = self.cluster.run_init_redis(
            active_idx, pod_ip="10.89.10.94", sentinel_host="unreachable-sentinel", wipe_config=True
        )
        self.assertNotIn(
            "replicaof ",
            promoted_recover_text,
            f"Promoted non-0 primary recreated without Sentinel must recover as PRIMARY from surviving replicas, got:\n{promoted_recover_text}",
        )
        self.cluster.start_redis(active_idx)
        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_redis_cli(active_idx, "info", "replication", check=False).stdout,
            desc=f"redis-{active_idx} recovered as PRIMARY without Sentinel",
        )
        self.cluster.wait_until(
            lambda: "connected_slaves:2" in self.cluster.exec_redis_cli(active_idx, "info", "replication", check=False).stdout,
            timeout=25.0,
            desc="both replicas reconnected after non-0 primary recovery",
        )

        # 7c. Conflicting-primary fail-closed checks (simulated partition where stale redis-0
        #     still reports role:master alongside active_idx while other_non_zero follows active_idx):
        #     - init-sentinel must fail closed rather than picking lowest-ordinal redis-0
        #     - init-redis on recreated active_idx must fail closed rather than following stale redis-0
        self.cluster.exec_redis_cli(0, "replicaof", "no", "one")
        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_redis_cli(0, "info", "replication", check=False).stdout,
            desc="stale redis-0 reporting role:master",
        )
        sent_conflict = self.cluster.run_init_sentinel(0, pod_ip="10.89.10.41", wipe_config=True, check=False)
        self.assertNotEqual(
            sent_conflict.returncode,
            0,
            f"init-sentinel must fail closed when multiple Redis peers report role:master "
            f"(stdout={sent_conflict.stdout!r}, stderr={sent_conflict.stderr!r})",
        )

        self.cluster.force_rm(self.cluster.redis_cname(active_idx))
        redis_conflict = self.cluster.run_init_redis(
            active_idx,
            pod_ip="10.89.10.90",
            sentinel_host="unreachable-sentinel",
            wipe_config=True,
            check=False,
        )
        self.assertNotEqual(
            redis_conflict.returncode,
            0,
            f"init-redis on promoted primary must fail closed when stale redis-0 reports role:master "
            f"while peer replica follows redis-{active_idx} "
            f"(stdout={redis_conflict.stdout!r}, stderr={redis_conflict.stderr!r})",
        )

        # 8. init-redis on redis-0 must refuse to bootstrap as PRIMARY when Sentinel and the active
        #    primary are unreachable while a peer replica points to that non-0 primary
        self.cluster.force_rm(self.cluster.redis_cname(0))

        refused = self.cluster.run_init_redis(
            0,
            pod_ip="10.89.10.96",
            sentinel_host="unreachable-sentinel",
            wipe_config=True,
            check=False,
        )
        self.assertNotEqual(
            refused.returncode,
            0,
            f"redis-0 must exit non-zero instead of booting as PRIMARY when a peer points to another primary "
            f"(stdout={refused.stdout!r}, stderr={refused.stderr!r})",
        )

        # 9. Split-brain write protection: with no replicas connected to a standalone primary,
        #    writes must fail with NOREPLICAS
        self.cluster.force_rm(self.cluster.redis_cname(other_non_zero))
        self.cluster.run_init_redis(0, pod_ip="10.89.10.95", sentinel_host="unreachable-sentinel", wipe_config=True)
        self.cluster.start_redis(0)
        self.cluster.wait_until(
            lambda: self.cluster.exec_redis_cli(0, "ping", check=False).stdout.strip() == "PONG",
            desc="isolated redis-0 ready",
        )
        write_res = self.cluster.exec_redis_cli(0, "set", "idx:split-brain", "denied", check=False)
        self.assertIn("NOREPLICAS", write_res.stdout + write_res.stderr, "Isolated primary must reject writes with NOREPLICAS")


class TestRedisSentinelAuthIntegration(unittest.TestCase):
    def test_optional_sentinel_password_auth(self) -> None:
        runtime = detect_runtime()
        docs = kustomize_build(BASE_DIR)
        cluster = RedisClusterHarness(runtime, docs, sentinel_pass=SENTINEL_PASS)

        try:
            # Cold-start init-sentinel (before any Redis or peer Sentinel is up) must expand
            # the short static monitor host to an FQDN matching Redis's replica-announce-ip.
            cold_sent_text = cluster.run_init_sentinel(0, pod_ip="10.89.11.20")
            self.assertIn(
                "sentinel monitor mymaster redis-0.redis-headless.default.svc.cluster.local 6379 2",
                cold_sent_text,
                "Cold-start init-sentinel must expand short monitor host to FQDN",
            )

            cluster.run_init_redis(0, pod_ip="10.89.11.10")
            cluster.start_redis(0)
            cluster.wait_until(
                lambda: cluster.exec_redis_cli(0, "ping", check=False).stdout.strip() == "PONG",
                desc="redis-0 ready",
            )

            cluster.start_sentinel(0)
            cluster.wait_until(
                lambda: cluster.exec_sentinel_cli(0, "ping", check=False).stdout.strip() == "PONG",
                desc="authenticated sentinel-0 ready",
            )

            # Sentinel readinessProbe passes with SENTINEL_PASSWORD and fails without it
            run_cmd([runtime, "exec", cluster.sent_cname(0), "sh", "-c", cluster.sent_ready_cmd])
            unauth = run_cmd(
                [runtime, "exec", "--env", "SENTINEL_PASSWORD=", cluster.sent_cname(0), "sh", "-c", cluster.sent_ready_cmd],
                check=False,
            )

            self.assertNotEqual(unauth.returncode, 0, "Sentinel readinessProbe must fail when auth is enabled and password omitted")

            # init-redis authenticates to Sentinel and discovers redis-0
            r1_text = cluster.run_init_redis(1, pod_ip="10.89.11.11")
            self.assertIn("replicaof ", r1_text)

            # init-redis must reject credentials containing newlines
            bad_nl = cluster.run_init_redis(1, pod_ip="10.89.11.12", redis_pass="bad\npass", check=False)
            self.assertNotEqual(bad_nl.returncode, 0, "init-redis must reject newline in REDIS_PASSWORD")

            # Stale Sentinel self-identification guard: if Sentinel reports redis-0 as primary
            # while redis-1 is already running as role:master, redis-0 must refuse to boot as PRIMARY,
            # and a new Sentinel joining while stale sentinel-0 is still up must also fail closed on conflict.
            cluster.force_rm(cluster.redis_cname(0))
            cluster.start_redis(1)
            cluster.wait_until(
                lambda: cluster.exec_redis_cli(1, "ping", check=False).stdout.strip() == "PONG",
                desc="redis-1 ready",
            )
            cluster.exec_redis_cli(1, "replicaof", "no", "one")
            cluster.wait_until(
                lambda: "role:master" in cluster.exec_redis_cli(1, "info", "replication", check=False).stdout,
                desc="redis-1 acting as independent primary",
            )
            stale_refused = cluster.run_init_redis(0, pod_ip="10.89.11.14", wipe_config=True, check=False)
            self.assertNotEqual(
                stale_refused.returncode,
                0,
                f"redis-0 must refuse stale Sentinel self-identification when peer redis-1 is role:master "
                f"(stdout={stale_refused.stdout!r}, stderr={stale_refused.stderr!r})",
            )

            # Stale peer Sentinel reconciliation: sentinel-0 still reports redis-0 while live Redis has
            # only redis-1 as role:master -> newly initialized sentinel-1 must ignore stale sentinel-0
            # and monitor redis-1.
            s1_reconciled = cluster.run_init_sentinel(1, pod_ip="10.89.11.21", wipe_config=True)
            self.assertIn(
                "sentinel monitor mymaster redis-1.redis-headless.default.svc.cluster.local 6379 2",
                s1_reconciled,
                f"init-sentinel must reconcile stale peer Sentinel against live Redis role:master, got:\n{s1_reconciled}",
            )
        finally:
            cluster.cleanup()


if __name__ == "__main__":
    unittest.main()
