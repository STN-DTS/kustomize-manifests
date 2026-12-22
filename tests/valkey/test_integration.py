"""Live container integration tests for components/valkey.

Spins up temporary podman (or docker) containers using the exact image tag,
ConfigMaps, init scripts, and probe commands rendered by `kubectl kustomize`.

Run:
    python3 -m unittest tests/valkey/test_integration.py -v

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
BASE_DIR = REPO_ROOT / "components" / "valkey"

# Special-character passwords exercise shell/printf escaping and SHA-256 ACL hashing.
VALKEY_PASS = 'a"b\\c #d'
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


def run_cmd(cmd: list[str], *, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, input=input_text, capture_output=True, text=True)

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


class ValkeyClusterHarness:
    """Manages a temporary multi-container Valkey + Sentinel cluster."""

    def __init__(self, runtime: str, docs: list[dict[str, Any]], *, sentinel_pass: str = "") -> None:
        self.runtime = runtime
        self.sentinel_pass = sentinel_pass
        self.run_id = uuid.uuid4().hex[:8]
        self.network = f"valkey-kustomize-test-{self.run_id}"
        self.containers: list[str] = []
        self.volumes: set[str] = set()

        valkey_sts = find_doc(docs, "StatefulSet", "valkey")
        sent_sts = find_doc(docs, "StatefulSet", "valkey-sentinel")

        valkey_pod = valkey_sts["spec"]["template"]["spec"]
        sent_pod = sent_sts["spec"]["template"]["spec"]

        self.image: str = valkey_pod["containers"][0]["image"]
        self.valkey_uid = f"{valkey_pod['securityContext']['runAsUser']}:{valkey_pod['securityContext']['runAsGroup']}"
        self.sent_uid = f"{sent_pod['securityContext']['runAsUser']}:{sent_pod['securityContext']['runAsGroup']}"

        self.init_valkey_script: str = valkey_pod["initContainers"][0]["command"][2]
        self.init_sent_script: str = sent_pod["initContainers"][0]["command"][2]

        self.valkey_startup_cmd: str = valkey_pod["containers"][0]["startupProbe"]["exec"]["command"][2]
        self.valkey_ready_cmd: str = valkey_pod["containers"][0]["readinessProbe"]["exec"]["command"][2]
        self.valkey_live_cmd: str = valkey_pod["containers"][0]["livenessProbe"]["exec"]["command"][2]
        self.sent_ready_cmd: str = sent_pod["containers"][0]["readinessProbe"]["exec"]["command"][2]

        self.cfg_src = BASE_DIR / "config"
        self.acl_vol = f"vt-{self.run_id}-acl"

        run_cmd([self.runtime, "network", "create", self.network])
        self._create_volume(self.acl_vol, self.valkey_uid)
        acl_content = (
            "# Comment line to verify init-valkey strips comments from aclfile\n\n"
            f"user {WORKLOAD_USER} on >{WORKLOAD_PASS} ~idx:* +@read +ping\n"
        )
        run_cmd([
            self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
            "--env", f"ACL_CONTENT={acl_content}",
            "--volume", f"{self.acl_vol}:/acl",
            self.image, "sh", "-c",
            f'printf "%s" "$ACL_CONTENT" > /acl/users-dev.conf && chown {self.valkey_uid} /acl /acl/users-dev.conf && chmod 0700 /acl && chmod 0600 /acl/users-dev.conf',
        ])

    def _create_volume(self, name: str, uid_gid: str) -> None:
        if name in self.volumes:
            return
        run_cmd([self.runtime, "volume", "create", name])
        self.volumes.add(name)
        run_cmd([
            self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
            "--volume", f"{name}:/target",
            self.image, "sh", "-c", f"chown {uid_gid} /target && chmod 0700 /target",
        ])

    def _reset_volume(self, name: str, uid_gid: str) -> None:
        if name in self.volumes:
            run_cmd([
                self.runtime, "run", "--rm", "--user", "0:0", "--entrypoint", "",
                "--volume", f"{name}:/target",
                self.image, "sh", "-c", f"rm -rf /target/* /target/.[!.]* /target/..?* && chown {uid_gid} /target && chmod 0700 /target",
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
        return f"vt-{self.run_id}-{kind}-{idx}-cfg"

    def _data_vol(self, idx: int) -> str:
        return f"vt-{self.run_id}-valkey-{idx}-data"

    def _ensure_pod_vols(self, kind: str, idx: int, *, wipe_config: bool = False) -> tuple[str, str | None]:
        uid_gid = self.valkey_uid if kind == "valkey" else self.sent_uid
        cfg_vol = self._cfg_vol(kind, idx)
        if wipe_config:
            self._reset_volume(cfg_vol, uid_gid)
        else:
            self._create_volume(cfg_vol, uid_gid)

        data_vol: str | None = None
        if kind == "valkey":
            data_vol = self._data_vol(idx)
            self._create_volume(data_vol, uid_gid)

        return cfg_vol, data_vol

    def valkey_cname(self, idx: int) -> str:
        return f"vt-{self.run_id}-valkey-{idx}"

    def sent_cname(self, idx: int) -> str:
        return f"vt-{self.run_id}-sentinel-{idx}"

    def run_init_valkey(
        self,
        idx: int,
        *,
        pod_ip: str = "10.89.0.10",
        sentinel_host: str = "valkey-sentinel",
        valkey_pass: str = VALKEY_PASS,
        wipe_config: bool = False,
        check: bool = True,
    ) -> str | subprocess.CompletedProcess[str]:
        cfg_vol, _ = self._ensure_pod_vols("valkey", idx, wipe_config=wipe_config)
        fqdn = f"valkey-{idx}.valkey-headless.default.svc.cluster.local"

        proc = run_cmd([
            self.runtime, "run", "--rm", "--network", self.network,
            "--hostname", f"valkey-{idx}",
            "--read-only", "--user", self.valkey_uid, "--entrypoint", "",
            "--env", f"POD_NAME=valkey-{idx}",
            "--env", "POD_NAMESPACE=default",
            "--env", f"POD_IP={pod_ip}",
            "--env", f"VALKEY_PASSWORD={valkey_pass}",
            "--env", f"SENTINEL_HOST={sentinel_host}",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--env", "VALKEY_HEADLESS_SERVICE=valkey-headless",
            "--env", "VALKEY_ACL_DIR=/etc/valkey-acl",
            "--env", "VALKEY_PEER_SCAN_COUNT=3",
            "--volume", f"{cfg_vol}:/etc/valkey",
            "--volume", vol_opt(str(self.cfg_src / "valkey.conf"), "/mnt/valkey.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "valkey-custom.conf"), "/mnt/valkey-custom.conf", ro=True, runtime=self.runtime),
            "--volume", f"{self.acl_vol}:/etc/valkey-acl:ro",
            self.image, "bash", "-c", self.init_valkey_script,
        ], check=check)

        if not check:
            return proc

        return self._read_volume_file(cfg_vol, self.valkey_uid, "valkey.conf")

    def start_valkey(self, idx: int) -> str:
        cfg_vol, data_vol = self._ensure_pod_vols("valkey", idx)
        cname = self.valkey_cname(idx)

        if cname not in self.containers:
            self.containers.append(cname)

        fqdn = f"valkey-{idx}.valkey-headless.default.svc.cluster.local"
        short = f"valkey-{idx}.valkey-headless"

        run_cmd([
            self.runtime, "run", "--detach", "--name", cname, "--network", self.network,
            "--hostname", f"valkey-{idx}",
            "--network-alias", fqdn,
            "--network-alias", short,
            "--read-only", "--user", self.valkey_uid, "--entrypoint", "",
            "--env", f"VALKEY_PASSWORD={VALKEY_PASS}",
            "--volume", f"{cfg_vol}:/etc/valkey",
            "--volume", f"{data_vol}:/data",
            self.image, "valkey-server", "/etc/valkey/valkey.conf",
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
            "--hostname", f"valkey-sentinel-{idx}",
            "--read-only", "--user", self.sent_uid, "--entrypoint", "",
            "--env", f"POD_NAME=valkey-sentinel-{idx}",
            "--env", "POD_NAMESPACE=default",
            "--env", f"POD_IP={pod_ip}",
            "--env", f"VALKEY_PASSWORD={VALKEY_PASS}",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--env", "SENTINEL_HEADLESS_SERVICE=valkey-sentinel-headless",
            "--env", "SENTINEL_PEER_SCAN_COUNT=3",
            "--env", "VALKEY_PEER_SCAN_COUNT=3",
            "--volume", f"{cfg_vol}:/etc/valkey",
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

        fqdn = f"valkey-sentinel-{idx}.valkey-sentinel-headless.default.svc.cluster.local"
        short = f"valkey-sentinel-{idx}.valkey-sentinel-headless"

        run_cmd([
            self.runtime, "run", "--detach", "--name", cname, "--network", self.network,
            "--hostname", f"valkey-sentinel-{idx}",
            "--network-alias", fqdn,
            "--network-alias", short,
            "--network-alias", "valkey-sentinel",
            "--read-only", "--user", self.sent_uid, "--entrypoint", "",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--volume", f"{cfg_vol}:/etc/valkey",
            self.image, "valkey-sentinel", "/etc/valkey/sentinel.conf",
        ])

        return cname

    def exec_valkey_cli(self, idx: int, *args: str, auth: str | None = VALKEY_PASS, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.runtime, "exec"]

        if auth is not None:
            cmd += ["--env", f"VALKEYCLI_AUTH={auth}"]

        cmd += [self.valkey_cname(idx), "valkey-cli", "--no-auth-warning", *args]

        return run_cmd(cmd, check=check)

    def exec_sentinel_cli(self, idx: int, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.runtime, "exec"]

        if self.sentinel_pass:
            cmd += ["--env", f"VALKEYCLI_AUTH={self.sentinel_pass}"]

        cmd += [self.sent_cname(idx), "valkey-cli", "-p", "26379", "--no-auth-warning", *args]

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


class TestValkeyHAIntegration(unittest.TestCase):
    runtime: str
    docs: list[dict[str, Any]]
    cluster: ValkeyClusterHarness

    @classmethod
    def setUpClass(cls) -> None:
        cls.runtime = detect_runtime()
        cls.docs = kustomize_build(BASE_DIR)
        cls.cluster = ValkeyClusterHarness(cls.runtime, cls.docs)

        try:
            # Bootstrap valkey-0 first, then valkey-1 & valkey-2 (also exercises peer-probe bootstrap)
            cls.cluster.run_init_valkey(0, pod_ip="10.89.10.10")
            cls.cluster.start_valkey(0)
            cls.cluster.wait_until(
                lambda: cls.cluster.exec_valkey_cli(0, "ping", check=False).stdout.strip() == "PONG",
                desc="valkey-0 ready",
            )

            for i in (1, 2):
                cls.cluster.run_init_valkey(i, pod_ip=f"10.89.10.{10 + i}")
                cls.cluster.start_valkey(i)

            for i in (1, 2):
                cls.cluster.wait_until(
                    lambda idx=i: "master_link_status:up" in cls.cluster.exec_valkey_cli(idx, "info", "replication", check=False).stdout,
                    desc=f"valkey-{i} replicating from valkey-0",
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
        self.assertEqual(self.cluster.exec_valkey_cli(0, "set", "idx:hello", "world").stdout.strip(), "OK")

        for replica in (1, 2):
            val = self.cluster.wait_until(
                lambda idx=replica: self.cluster.exec_valkey_cli(idx, "get", "idx:hello", check=False).stdout.strip() == "world",
                desc=f"replication to valkey-{replica}",
            )

            self.assertTrue(val)

        # Workload ACL user can read idx:* and PING, but cannot write
        acl_get = run_cmd([
            self.runtime, "exec", self.cluster.valkey_cname(0),
            "valkey-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "get", "idx:hello",
        ])

        self.assertEqual(acl_get.stdout.strip(), "world")

        acl_set = run_cmd([
            self.runtime, "exec", self.cluster.valkey_cname(0),
            "valkey-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "set", "idx:denied", "1",
        ])

        self.assertIn("NOPERM", acl_set.stdout + acl_set.stderr)

    def test_02_probes_validate_pong_and_reject_bad_auth(self) -> None:
        run_cmd([self.runtime, "exec", self.cluster.valkey_cname(0), "sh", "-c", self.cluster.valkey_startup_cmd])
        run_cmd([self.runtime, "exec", self.cluster.valkey_cname(0), "sh", "-c", self.cluster.valkey_ready_cmd])
        run_cmd([self.runtime, "exec", self.cluster.valkey_cname(0), "sh", "-c", self.cluster.valkey_live_cmd])
        run_cmd([self.runtime, "exec", self.cluster.sent_cname(0), "sh", "-c", self.cluster.sent_ready_cmd])

        bad_pass = run_cmd(
            [self.runtime, "exec", "--env", "VALKEY_PASSWORD=wrong", self.cluster.valkey_cname(0), "sh", "-c", self.cluster.valkey_ready_cmd],
            check=False,
        )

        self.assertNotEqual(bad_pass.returncode, 0, "readinessProbe must fail on WRONGPASS")

        no_pass = run_cmd(
            [self.runtime, "exec", "--env", "VALKEY_PASSWORD=", self.cluster.valkey_cname(0), "sh", "-c", self.cluster.valkey_ready_cmd],
            check=False,
        )

        self.assertNotEqual(no_pass.returncode, 0, "readinessProbe must fail on NOAUTH")

    def test_03_failover_masterauth_restarts_and_pod_recreation(self) -> None:
        # 1. Trigger failover away from valkey-0
        self.cluster.exec_sentinel_cli(0, "sentinel", "failover", "mymaster")

        def get_promoted_master() -> str | None:
            lines = self.cluster.exec_sentinel_cli(
                0, "--raw", "sentinel", "get-master-addr-by-name", "mymaster", check=False
            ).stdout.strip().splitlines()

            if lines and not lines[0].startswith("valkey-0."):
                return lines[0]

            return None

        new_master_host = self.cluster.wait_until(get_promoted_master, timeout=30.0, desc="failover promotion")
        new_idx = int(new_master_host.split(".")[0].split("-")[1])

        # 2. Verify demoted valkey-0 replicates from the new primary (verifies unconditional masterauth)
        self.cluster.wait_until(
            lambda: (
                "role:slave" in (info := self.cluster.exec_valkey_cli(0, "info", "replication", check=False).stdout)
                and "master_link_status:up" in info
            ),
            timeout=25.0,
            desc="demoted valkey-0 replicating with master_link_status:up",
        )

        # Verify Sentinel tracks exactly 2 replicas (no duplicate short-name + FQDN entry for valkey-0)
        def two_fqdn_replicas() -> bool:
            raw = self.cluster.exec_sentinel_cli(0, "--raw", "sentinel", "replicas", "mymaster", check=False).stdout.splitlines()
            ips = [raw[i + 1] for i in range(len(raw) - 1) if raw[i] == "ip"]
            return len(ips) == 2 and all(ip.endswith(".valkey-headless.default.svc.cluster.local") for ip in ips)

        self.cluster.wait_until(two_fqdn_replicas, timeout=15.0, desc="exactly 2 FQDN replicas in Sentinel")

        # Write through promoted primary and verify it replicates back to demoted valkey-0
        self.assertEqual(self.cluster.exec_valkey_cli(new_idx, "set", "idx:after-failover", "yes").stdout.strip(), "OK")

        self.cluster.wait_until(
            lambda: self.cluster.exec_valkey_cli(0, "get", "idx:after-failover", check=False).stdout.strip() == "yes",
            desc="replication from promoted primary to demoted valkey-0",
        )

        # 3. In-place container restarts (no initContainer re-run; preserves /etc/valkey emptyDir)
        run_cmd([self.runtime, "restart", self.cluster.sent_cname(0)])
        run_cmd([self.runtime, "restart", self.cluster.valkey_cname(new_idx)])

        self.cluster.wait_until(
            lambda: self.cluster.exec_sentinel_cli(0, "ping", check=False).stdout.strip() == "PONG",
            desc="sentinel-0 healthy after in-place restart (no Duplicate master name)",
        )

        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_valkey_cli(new_idx, "info", "replication", check=False).stdout,
            desc=f"promoted valkey-{new_idx} stays role:master after in-place restart",
        )

        acl_ping = run_cmd([
            self.runtime, "exec", self.cluster.valkey_cname(new_idx),
            "valkey-cli", "--user", WORKLOAD_USER, "--pass", WORKLOAD_PASS, "--no-auth-warning", "ping",
        ])

        self.assertEqual(acl_ping.stdout.strip(), "PONG", "Workload ACL user must work after CONFIG REWRITE + restart")

        # 4. Pod recreation of promoted non-0 primary (fresh /etc/valkey, new IP -> FQDN self-check)
        # Use force_rm (instant kill + rm) so Sentinel still reports new_idx as primary during init-valkey.
        self.cluster.force_rm(self.cluster.valkey_cname(new_idx))
        conf_text = self.cluster.run_init_valkey(new_idx, pod_ip="10.89.10.99", wipe_config=True)
        self.assertNotIn("replicaof ", conf_text, "Recreated promoted primary must not get replicaof")
        self.cluster.start_valkey(new_idx)

        self.cluster.wait_until(
            lambda: self.cluster.exec_valkey_cli(new_idx, "ping", check=False).stdout.strip() == "PONG",
            desc=f"recreated valkey-{new_idx} ready",
        )

        # Determine whichever non-0 pod Sentinel currently considers a healthy primary (no s_down/o_down).
        def get_healthy_non_zero_master() -> int | None:
            lines = self.cluster.exec_sentinel_cli(
                0, "--raw", "sentinel", "master", "mymaster", check=False
            ).stdout.splitlines()
            info = dict(zip(lines[0::2], lines[1::2]))
            ip = info.get("ip", "")
            flags = info.get("flags", "")
            if flags == "master" and ip and not ip.startswith("valkey-0."):
                return int(ip.split(".")[0].split("-")[1])
            return None

        active_idx = self.cluster.wait_until(get_healthy_non_zero_master, timeout=25.0, desc="healthy non-0 primary")
        other_non_zero = 3 - active_idx
        self.cluster.wait_until(
            lambda: (
                "role:master" in self.cluster.exec_valkey_cli(active_idx, "info", "replication", check=False).stdout
                and "role:slave" in self.cluster.exec_valkey_cli(other_non_zero, "info", "replication", check=False).stdout
            ),
            timeout=25.0,
            desc=f"only valkey-{active_idx} is role:master before valkey-0 peer probe",
        )

        # 5. Pod recreation of demoted valkey-0 with unreachable Sentinel -> peer probe must prevent split-brain
        #    (retry like Kubernetes initContainer backoff in case Sentinel is mid-failover between valkey-1 and valkey-2)
        self.cluster.force_rm(self.cluster.valkey_cname(0))

        def init_v0_peer_probe() -> str | None:
            proc = self.cluster.run_init_valkey(
                0, pod_ip="10.89.10.97", sentinel_host="unreachable-sentinel", wipe_config=True, check=False
            )
            if proc.returncode == 0:
                return self.cluster._read_volume_file(self.cluster._cfg_vol("valkey", 0), self.cluster.valkey_uid, "valkey.conf")
            return None

        v0_text = self.cluster.wait_until(init_v0_peer_probe, timeout=25.0, desc="valkey-0 peer-probe init")
        self.assertTrue(
            any(f'replicaof "valkey-{i}.valkey-headless.default.svc.cluster.local" 6379' in v0_text for i in (1, 2)),
            f"valkey-0 peer probe must find an active non-0 primary, got:\n{v0_text}",
        )
        self.cluster.start_valkey(0)
        self.cluster.wait_until(
            lambda: "master_link_status:up" in self.cluster.exec_valkey_cli(0, "info", "replication", check=False).stdout,
            desc="recreated valkey-0 replicating via peer-probe discovery",
        )

        # 6. Sentinel pod recreation with new IP -> discovers active non-0 primary from peer Sentinel
        #    and num-other-sentinels remains 2 (no stale voters)
        active_idx = self.cluster.wait_until(get_healthy_non_zero_master, timeout=25.0, desc="current non-0 primary before sentinel recreation")
        other_non_zero = 3 - active_idx
        self.cluster.force_rm(self.cluster.sent_cname(2))
        s2_text = self.cluster.run_init_sentinel(2, pod_ip="10.89.10.98", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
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
        #    via Valkey peer probe rather than resetting to valkey-0
        for s_idx in range(3):
            self.cluster.force_rm(self.cluster.sent_cname(s_idx))

        for s_idx in range(3):
            s_text = self.cluster.run_init_sentinel(s_idx, pod_ip=f"10.89.10.{30 + s_idx}", wipe_config=True)
            self.assertIn(
                f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
                s_text,
                f"Recreated sentinel-{s_idx} must discover active primary valkey-{active_idx} via Valkey probe",
            )
            self.cluster.start_sentinel(s_idx)

        self.cluster.wait_until(
            lambda: self.cluster.exec_sentinel_cli(0, "sentinel", "ckquorum", "mymaster", check=False).stdout.strip().startswith("OK 3 usable Sentinels"),
            timeout=25.0,
            desc="3 recreated Sentinels re-form quorum",
        )

        reported = self.cluster.exec_sentinel_cli(0, "--raw", "sentinel", "get-master-addr-by-name", "mymaster").stdout.strip().splitlines()
        self.assertTrue(
            reported and reported[0].startswith(f"valkey-{active_idx}."),
            f"All-restarted Sentinels must still report valkey-{active_idx} as primary, got {reported}",
        )

        # 7b. Promoted non-0 primary recreated while Sentinel is unavailable:
        #     - init-valkey must detect that surviving replicas report it as master_host and recover as PRIMARY (no cycle to valkey-0)
        #     - init-sentinel when all Sentinels restart while promoted primary is down must also recover active_idx from replicas
        for s_idx in range(3):
            self.cluster.force_rm(self.cluster.sent_cname(s_idx))
        self.cluster.force_rm(self.cluster.valkey_cname(active_idx))

        s_from_replicas = self.cluster.run_init_sentinel(0, pod_ip="10.89.10.40", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
            s_from_replicas,
            "Sentinel recreated while promoted primary is down must recover primary from surviving replicas' master_host",
        )

        promoted_recover_text = self.cluster.run_init_valkey(
            active_idx, pod_ip="10.89.10.94", sentinel_host="unreachable-sentinel", wipe_config=True
        )
        self.assertNotIn(
            "replicaof ",
            promoted_recover_text,
            f"Promoted non-0 primary recreated without Sentinel must recover as PRIMARY from surviving replicas, got:\n{promoted_recover_text}",
        )
        self.cluster.start_valkey(active_idx)
        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_valkey_cli(active_idx, "info", "replication", check=False).stdout,
            desc=f"valkey-{active_idx} recovered as PRIMARY without Sentinel",
        )

        # 7c. Sentinel-first full-cluster restart after failover:
        #     All Valkey pods and all Sentinels are down; Sentinel starts FIRST (falling back to
        #     static ordinal 0), then all 3 Valkey pods restart with persisted /etc/valkey PVC config.
        #     Reconciliation with durable roles must prevent promoting stale valkey-0 or demoting
        #     the promoted primary, preserving post-failover writes.
        self.cluster.wait_until(
            lambda: "connected_slaves:2" in self.cluster.exec_valkey_cli(active_idx, "info", "replication", check=False).stdout,
            timeout=25.0,
            desc="both replicas reconnected before full-cluster restart",
        )
        self.cluster.wait_until(
            lambda: self.cluster.exec_valkey_cli(active_idx, "set", "idx:full-restart", "persisted", check=False).stdout.strip() == "OK",
            timeout=25.0,
            desc="primary accepting writes before full-cluster restart",
        )
        self.cluster.exec_valkey_cli(active_idx, "save")

        for v_idx in range(3):
            self.cluster.force_rm(self.cluster.valkey_cname(v_idx))

        # Start Sentinel FIRST while all Valkey pods are down -> Sentinel falls back to static valkey-0
        sent_static_text = self.cluster.run_init_sentinel(0, pod_ip="10.89.10.42", wipe_config=True)
        self.assertIn(
            "sentinel monitor mymaster valkey-0.valkey-headless.default.svc.cluster.local 6379 2",
            sent_static_text,
            "Sentinel cold-starting before Valkey pods should fall back to static valkey-0",
        )
        self.cluster.start_sentinel(0)
        self.cluster.wait_until(
            lambda: self.cluster.exec_sentinel_cli(0, "ping", check=False).stdout.strip() == "PONG",
            desc="sentinel-0 up before Valkey pods in Sentinel-first full-cluster restart",
        )

        # Recreate valkey-0 FIRST (with Sentinel live and reporting valkey-0!) -> durable replica role must win
        v0_full_restart = self.cluster.run_init_valkey(
            0, pod_ip="10.89.10.93", wipe_config=False
        )
        self.assertIn(
            f'replicaof "valkey-{active_idx}.valkey-headless.default.svc.cluster.local" 6379',
            v0_full_restart,
            f"Demoted valkey-0 must retain replicaof from persisted PVC config even when Sentinel reports valkey-0, got:\n{v0_full_restart}",
        )
        self.cluster.start_valkey(0)

        # Recreate promoted non-0 primary (Sentinel still reports valkey-0, which is a replica, not role:master)
        v_primary_restart = self.cluster.run_init_valkey(
            active_idx, pod_ip="10.89.10.92", wipe_config=False
        )
        self.assertNotIn(
            "replicaof ",
            v_primary_restart,
            f"Promoted primary must recover as PRIMARY even when Sentinel reports static valkey-0, got:\n{v_primary_restart}",
        )
        self.cluster.start_valkey(active_idx)

        # Recreate the other replica (must still follow active_idx, not static valkey-0)
        v_other_restart = self.cluster.run_init_valkey(
            other_non_zero, pod_ip="10.89.10.91", wipe_config=False
        )
        self.assertIn(
            f'replicaof "valkey-{active_idx}.valkey-headless.default.svc.cluster.local" 6379',
            v_other_restart,
            f"Other replica must keep following valkey-{active_idx} rather than uncorroborated valkey-0, got:\n{v_other_restart}",
        )
        self.cluster.start_valkey(other_non_zero)

        self.cluster.wait_until(
            lambda: self.cluster.exec_valkey_cli(active_idx, "get", "idx:full-restart", check=False).stdout.strip() == "persisted",
            timeout=25.0,
            desc="post-failover data preserved after full-cluster restart",
        )
        self.cluster.wait_until(
            lambda: "master_link_status:up" in self.cluster.exec_valkey_cli(0, "info", "replication", check=False).stdout,
            timeout=25.0,
            desc="valkey-0 replicating from promoted primary after full-cluster restart",
        )

        # With stale sentinel-0 STILL running and reporting static valkey-0 (now a read-only replica),
        # a newly initialized sentinel-1 must reject that stale peer answer and discover active_idx.
        s1_reconciled = self.cluster.run_init_sentinel(1, pod_ip="10.89.10.43", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
            s1_reconciled,
            f"init-sentinel must reject stale peer Sentinel reporting read-only valkey-0 and discover valkey-{active_idx}, got:\n{s1_reconciled}",
        )

        # Remove the stale-fallback sentinel-0 before step 7d's no-sentinel peer-conflict tests
        self.cluster.force_rm(self.cluster.sent_cname(0))

        # 7d. Conflicting-primary fail-closed checks (simulated partition where stale valkey-0
        #     still reports role:master alongside active_idx while other_non_zero follows active_idx):
        #     - init-sentinel must fail closed rather than picking lowest-ordinal valkey-0
        #     - init-valkey on recreated active_idx must fail closed rather than following stale valkey-0
        self.cluster.exec_valkey_cli(0, "replicaof", "no", "one")
        self.cluster.wait_until(
            lambda: "role:master" in self.cluster.exec_valkey_cli(0, "info", "replication", check=False).stdout,
            desc="stale valkey-0 reporting role:master",
        )
        sent_conflict = self.cluster.run_init_sentinel(0, pod_ip="10.89.10.41", wipe_config=True, check=False)
        self.assertNotEqual(
            sent_conflict.returncode,
            0,
            f"init-sentinel must fail closed when multiple Valkey peers report role:master "
            f"(stdout={sent_conflict.stdout!r}, stderr={sent_conflict.stderr!r})",
        )

        self.cluster.force_rm(self.cluster.valkey_cname(active_idx))
        valkey_conflict = self.cluster.run_init_valkey(
            active_idx,
            pod_ip="10.89.10.90",
            sentinel_host="unreachable-sentinel",
            wipe_config=False,
            check=False,
        )
        self.assertNotEqual(
            valkey_conflict.returncode,
            0,
            f"init-valkey on promoted primary must fail closed when stale valkey-0 reports role:master "
            f"while peer replica follows valkey-{active_idx} "
            f"(stdout={valkey_conflict.stdout!r}, stderr={valkey_conflict.stderr!r})",
        )

        # 8. init-valkey on valkey-0 must refuse to bootstrap as PRIMARY when Sentinel and the active
        #    primary are unreachable while a peer replica points to that non-0 primary
        self.cluster.force_rm(self.cluster.valkey_cname(0))

        refused = self.cluster.run_init_valkey(
            0,
            pod_ip="10.89.10.96",
            sentinel_host="unreachable-sentinel",
            wipe_config=True,
            check=False,
        )
        self.assertNotEqual(
            refused.returncode,
            0,
            f"valkey-0 must exit non-zero instead of booting as PRIMARY when a peer points to another primary "
            f"(stdout={refused.stdout!r}, stderr={refused.stderr!r})",
        )

        # 9. Split-brain write protection: with no replicas connected to a standalone primary,
        #    writes must fail with NOREPLICAS
        other_replica = 3 - active_idx  # the remaining non-0 replica (1 or 2)
        self.cluster.force_rm(self.cluster.valkey_cname(other_replica))
        self.cluster.run_init_valkey(0, pod_ip="10.89.10.95", sentinel_host="unreachable-sentinel", wipe_config=True)
        self.cluster.start_valkey(0)
        self.cluster.wait_until(
            lambda: self.cluster.exec_valkey_cli(0, "ping", check=False).stdout.strip() == "PONG",
            desc="isolated valkey-0 ready",
        )
        write_res = self.cluster.exec_valkey_cli(0, "set", "idx:split-brain", "denied", check=False)
        self.assertIn("NOREPLICAS", write_res.stdout + write_res.stderr, "Isolated primary must reject writes with NOREPLICAS")


class TestValkeySentinelAuthIntegration(unittest.TestCase):
    def test_optional_sentinel_password_auth(self) -> None:
        runtime = detect_runtime()
        docs = kustomize_build(BASE_DIR)
        cluster = ValkeyClusterHarness(runtime, docs, sentinel_pass=SENTINEL_PASS)

        try:
            # Cold-start init-sentinel (before any Valkey or peer Sentinel is up) must expand
            # the short static monitor host to an FQDN matching Valkey's replica-announce-ip.
            cold_sent_text = cluster.run_init_sentinel(0, pod_ip="10.89.11.20")
            self.assertIn(
                "sentinel monitor mymaster valkey-0.valkey-headless.default.svc.cluster.local 6379 2",
                cold_sent_text,
                "Cold-start init-sentinel must expand short monitor host to FQDN",
            )

            cluster.run_init_valkey(0, pod_ip="10.89.11.10")
            cluster.start_valkey(0)
            cluster.wait_until(
                lambda: cluster.exec_valkey_cli(0, "ping", check=False).stdout.strip() == "PONG",
                desc="valkey-0 ready",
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

            # init-valkey authenticates to Sentinel and discovers valkey-0
            v1_text = cluster.run_init_valkey(1, pod_ip="10.89.11.11")
            self.assertIn("replicaof ", v1_text)

            # init-valkey must reject credentials containing newlines
            bad_nl = cluster.run_init_valkey(1, pod_ip="10.89.11.12", valkey_pass="bad\npass", check=False)
            self.assertNotEqual(bad_nl.returncode, 0, "init-valkey must reject newline in VALKEY_PASSWORD")

            # Stale Sentinel self-identification guard: if Sentinel reports valkey-0 as primary
            # while valkey-1 is already running as role:master, valkey-0 must refuse to boot as PRIMARY.
            cluster.force_rm(cluster.valkey_cname(0))
            cluster.start_valkey(1)
            cluster.wait_until(
                lambda: cluster.exec_valkey_cli(1, "ping", check=False).stdout.strip() == "PONG",
                desc="valkey-1 ready",
            )
            cluster.exec_valkey_cli(1, "replicaof", "no", "one")
            cluster.wait_until(
                lambda: "role:master" in cluster.exec_valkey_cli(1, "info", "replication", check=False).stdout,
                desc="valkey-1 acting as independent primary",
            )
            stale_refused = cluster.run_init_valkey(0, pod_ip="10.89.11.14", wipe_config=True, check=False)
            self.assertNotEqual(
                stale_refused.returncode,
                0,
                f"valkey-0 must refuse stale Sentinel self-identification when peer valkey-1 is role:master "
                f"(stdout={stale_refused.stdout!r}, stderr={stale_refused.stderr!r})",
            )
        finally:
            cluster.cleanup()


if __name__ == "__main__":
    unittest.main()
