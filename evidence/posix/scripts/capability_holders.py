"""Which processes of the container hold capabilities, and over what? capability_holders.py <out.json> [rounds]

Written after a test on ARM64 reported "it has rights over the container" for a process whose container it could not name. The state is read from
outside all the time while the browser is killed again and again. The container's user namespace is found in two independent ways: from the
container's first process, and as the one directly below the host's among the owners of the process's network. The second one decides, because while a
browser ends or starts there can be several processes, or none, whose parent is not in the container. A process has rights over the container
only if it holds capabilities in THAT namespace; capabilities in a namespace made inside it do not reach out of it."""
import collections, json, os, pathlib, platform, signal, sys, tempfile, threading, time
ROOT = pathlib.Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests/security")]
from test_sec_linux_namespaces import contained
from forge.artifacts import FileArtifactStore
from forge.contracts.config import SandboxConfig
from forge.contracts.types import SandboxRequest
from forge.sandbox import PlaywrightSandbox, _netns

rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 15
host, stop, kinds = _netns._ns(os.getpid(), "user"), threading.Event(), collections.Counter()
count, examples, seen, unnamed = collections.Counter(), {}, set(), []


def watch(sb):
    while not stop.is_set():
        first, others = contained(sb.worker_job_pids())
        count["first processes found: %d" % len(first)] += 1
        for pid, i in {**first, **others}.items():
            below_host = i["net_owners"][-2] if i["net_owners"][-1] == host and len(i["net_owners"]) > 1 else None
            users = {f["user"] for f in first.values()}
            if first and pid not in first and below_host not in users:
                count["the two ways DISAGREE"] += 1
                examples.setdefault("disagree", {"process": i, "first": sorted(users)})
            elif first and pid not in first:
                count["the two ways agree"] += 1
            if i["capabilities"]:
                where = ("HOST" if i["user"] == host else "UNKNOWN" if below_host is None else "CONTAINER" if i["user"] == below_host
                         else "a namespace inside the container")
                key = "%s, capabilities %#x over %s, first processes found: %d" % (i["type"], i["capabilities"], where, len(first))
                kinds[key] += 1
                if len(first) != 1 or below_host not in users:      # what the test met: it cannot name the container by its first process
                    unnamed.append(dict(i, first_processes=len(first), old_test_would_object=len(first) != 1))
                examples.setdefault(key, i)
            seen.add((pid, i["user"]))
        time.sleep(0.002)


req = dict(code="1", width=100, height=100, timeout_s=8)
with tempfile.TemporaryDirectory() as d, PlaywrightSandbox(SandboxConfig(), artifacts=FileArtifactStore(d)) as sb:
    sb.execute(SandboxRequest(**req))
    t = threading.Thread(target=watch, args=(sb,)); t.start()
    try:
        for n in range(rounds):
            kind = ("browser", "zygote", "renderer")[n % 3]
            def kill():
                for pid, i in contained(sb.worker_job_pids())[1].items():
                    if i["type"] == kind:
                        try: os.kill(pid, signal.SIGKILL)
                        except OSError: pass
            timer = threading.Timer(0.3, kill); timer.start()
            sb.execute(SandboxRequest(**req, settle_ms=700)); timer.join()
            sb.execute(SandboxRequest(**req, settle_ms=0))
    finally:
        alive = t.is_alive(); stop.set(); t.join()
res = {"system": platform.platform(), "rounds": rounds, "watched_to_the_end": alive, "processes_seen": len(seen), "snapshots": dict(count),
       "capability_holders": dict(kinds), "examples": examples,
       "holders_whose_container_has_no_single_first_process": unnamed}
print(json.dumps(res, indent=1))
pathlib.Path(sys.argv[1]).write_text(json.dumps(res, indent=1) + "\n", encoding="utf-8")
