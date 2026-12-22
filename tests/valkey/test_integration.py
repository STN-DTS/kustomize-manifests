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
import tempfile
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


class ValkeyClusterHarness:
    """Manages a temporary multi-container Valkey + Sentinel cluster."""

    def __init__(self, runtime: str, docs: list[dict[str, Any]], *, sentinel_pass: str = "") -> None:
        self.runtime = runtime
        self.sentinel_pass = sentinel_pass
        self.run_id = uuid.uuid4().hex[:8]
        self.network = f"valkey-kustomize-test-{self.run_id}"
        self.tmpdir = pathlib.Path(tempfile.mkdtemp(prefix=f"valkey-test-{self.run_id}-"))
        self.containers: list[str] = []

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
        self.acl_dir = self.tmpdir / "acl"
        self.acl_dir.mkdir()

        acl_file = self.acl_dir / "users-dev.conf"
        acl_file.write_text(
            "# Comment line to verify init-valkey strips comments from aclfile\n\n"
            f"user {WORKLOAD_USER} on >{WORKLOAD_PASS} ~idx:* +@read +ping\n"
        )

        os.chmod(acl_file, 0o644)

        run_cmd([self.runtime, "network", "create", self.network])

    def cleanup(self) -> None:
        for cname in reversed(self.containers):
            subprocess.run([self.runtime, "kill", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run([self.runtime, "rm", "--force", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        subprocess.run([self.runtime, "network", "rm", "--force", self.network], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def force_rm(self, cname: str) -> None:
        """Immediately kill and remove a container without waiting for the default stop timeout."""
        subprocess.run([self.runtime, "kill", cname], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        run_cmd([self.runtime, "rm", "--force", cname])

    def _ensure_pod_dirs(self, kind: str, idx: int, *, wipe_config: bool = False) -> pathlib.Path:
        pod_dir = self.tmpdir / f"{kind}-{idx}"
        cfg_dir = pod_dir / "config"

        if wipe_config and cfg_dir.exists():
            shutil.rmtree(cfg_dir)

        cfg_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cfg_dir, 0o777)

        if kind == "valkey":
            data_dir = pod_dir / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(data_dir, 0o777)

        return pod_dir

    def _make_hosts(self, short_name: str, fqdn: str, ip: str) -> pathlib.Path:
        hosts_path = self.tmpdir / f"hosts-{short_name}-{uuid.uuid4().hex[:6]}"
        hosts_path.write_text(f"127.0.0.1 localhost\n{ip} {fqdn} {short_name}\n")
        os.chmod(hosts_path, 0o644)

        return hosts_path

    def _hosts_flag(self, hosts_path: pathlib.Path) -> list[str]:
        if self.runtime == "podman":
            return ["--hosts-file", str(hosts_path)]

        return ["--volume", vol_opt(str(hosts_path), "/etc/hosts", ro=True, runtime=self.runtime)]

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
    ) -> pathlib.Path | subprocess.CompletedProcess[str]:
        pod_dir = self._ensure_pod_dirs("valkey", idx, wipe_config=wipe_config)
        fqdn = f"valkey-{idx}.valkey-headless.default.svc.cluster.local"
        hosts = self._make_hosts(f"valkey-{idx}", fqdn, pod_ip)

        proc = run_cmd([
            self.runtime, "run", "--rm", "--network", self.network,
            "--hostname", f"valkey-{idx}",
            *self._hosts_flag(hosts),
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
            "--volume", vol_opt(str(pod_dir / "config"), "/etc/valkey", runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "valkey.conf"), "/mnt/valkey.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "valkey-custom.conf"), "/mnt/valkey-custom.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.acl_dir), "/etc/valkey-acl", ro=True, runtime=self.runtime),
            self.image, "bash", "-c", self.init_valkey_script,
        ], check=check)

        if not check:
            return proc

        return pod_dir / "config" / "valkey.conf"

    def start_valkey(self, idx: int) -> str:
        pod_dir = self._ensure_pod_dirs("valkey", idx)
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
            "--volume", vol_opt(str(pod_dir / "config"), "/etc/valkey", runtime=self.runtime),
            "--volume", vol_opt(str(pod_dir / "data"), "/data", runtime=self.runtime),
            self.image, "valkey-server", "/etc/valkey/valkey.conf",
        ])

        return cname

    def run_init_sentinel(self, idx: int, *, pod_ip: str = "10.89.0.20", wipe_config: bool = False) -> pathlib.Path:
        pod_dir = self._ensure_pod_dirs("sentinel", idx, wipe_config=wipe_config)
        fqdn = f"valkey-sentinel-{idx}.valkey-sentinel-headless.default.svc.cluster.local"
        hosts = self._make_hosts(f"valkey-sentinel-{idx}", fqdn, pod_ip)

        run_cmd([
            self.runtime, "run", "--rm", "--network", self.network,
            "--hostname", f"valkey-sentinel-{idx}",
            *self._hosts_flag(hosts),
            "--read-only", "--user", self.sent_uid, "--entrypoint", "",
            "--env", f"POD_NAME=valkey-sentinel-{idx}",
            "--env", "POD_NAMESPACE=default",
            "--env", f"POD_IP={pod_ip}",
            "--env", f"VALKEY_PASSWORD={VALKEY_PASS}",
            "--env", f"SENTINEL_PASSWORD={self.sentinel_pass}",
            "--env", "SENTINEL_HEADLESS_SERVICE=valkey-sentinel-headless",
            "--env", "SENTINEL_PEER_SCAN_COUNT=3",
            "--env", "VALKEY_PEER_SCAN_COUNT=3",
            "--volume", vol_opt(str(pod_dir / "config"), "/etc/valkey", runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "sentinel.conf"), "/mnt/sentinel.conf", ro=True, runtime=self.runtime),
            "--volume", vol_opt(str(self.cfg_src / "sentinel-custom.conf"), "/mnt/sentinel-custom.conf", ro=True, runtime=self.runtime),
            self.image, "bash", "-c", self.init_sent_script,
        ])

        return pod_dir / "config" / "sentinel.conf"

    def start_sentinel(self, idx: int) -> str:
        pod_dir = self._ensure_pod_dirs("sentinel", idx)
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
            "--volume", vol_opt(str(pod_dir / "config"), "/etc/valkey", runtime=self.runtime),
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
        conf_path = self.cluster.run_init_valkey(new_idx, pod_ip="10.89.10.99", wipe_config=True)
        self.assertNotIn("replicaof ", conf_path.read_text(), "Recreated promoted primary must not get replicaof")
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
        self.cluster.force_rm(self.cluster.valkey_cname(0))

        v0_conf = self.cluster.run_init_valkey(
            0, pod_ip="10.89.10.97", sentinel_host="unreachable-sentinel", wipe_config=True
        )
        v0_text = v0_conf.read_text()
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
        self.cluster.force_rm(self.cluster.sent_cname(2))
        s2_conf = self.cluster.run_init_sentinel(2, pod_ip="10.89.10.98", wipe_config=True)
        self.assertIn(
            f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
            s2_conf.read_text(),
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
            s_conf = self.cluster.run_init_sentinel(s_idx, pod_ip=f"10.89.10.{30 + s_idx}", wipe_config=True)
            self.assertIn(
                f"sentinel monitor mymaster valkey-{active_idx}.valkey-headless",
                s_conf.read_text(),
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

        # 8. init-valkey on valkey-0 must refuse to bootstrap as PRIMARY when Sentinel and the active
        #    primary are unreachable while a peer replica points to that non-0 primary
        for s_idx in range(3):
            self.cluster.force_rm(self.cluster.sent_cname(s_idx))
        self.cluster.force_rm(self.cluster.valkey_cname(0))
        self.cluster.force_rm(self.cluster.valkey_cname(active_idx))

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
            cold_sent_conf = cluster.run_init_sentinel(0, pod_ip="10.89.11.20")
            self.assertIn(
                "sentinel monitor mymaster valkey-0.valkey-headless.default.svc.cluster.local 6379 2",
                cold_sent_conf.read_text(),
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
            v1_conf = cluster.run_init_valkey(1, pod_ip="10.89.11.11")
            self.assertIn("replicaof ", v1_conf.read_text())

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
