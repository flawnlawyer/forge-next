"""Do UDP packets sent inside the container leave the computer? udp_adapter.py <out.json>

Observer: the network adapters' own counters of packets sent. 1,000 small packets go to 192.0.2.7 (reserved for documentation, no host there).
Alternating runs: idle (background traffic), control (same program outside), container."""
import pathlib; ROOT = pathlib.Path(__file__).resolve().parents[3]
import json, os, subprocess, sys, time; sys.path.insert(0, str(ROOT / "src"))
import psutil
from forge.sandbox import _appcontainer as ac
ps = os.path.join(os.environ["SystemRoot"], r"System32\WindowsPowerShell\v1.0\powershell.exe"); N = 1000
def cmd(n): return [ps, "-NoProfile", "-c", "$u=New-Object Net.Sockets.UdpClient;$b=[byte[]](1..20);$ok=0;for($i=0;$i -lt %d;$i++){try{[void]$u.Send($b,20,'192.0.2.7',9);$ok++}catch{$e=$_.Exception.InnerException.NativeErrorCode};if($i%%50 -eq 0){Start-Sleep -m 5}};\"ok $ok error $e\"" % n]
C = [sys.executable, "-I", ac.__file__, "--launch", "forge.sandbox.1.probe"]; rows = []
def sent(): return {k: v.packets_sent for k, v in psutil.net_io_counters(pernic=True).items() if "Loopback" not in k}
for k in range(4):
    for where, pre, n in (("idle", [], 0), ("control", [], N), ("container", C, N)):
        a = sent(); t = time.time(); r = subprocess.run(pre + cmd(n), capture_output=True, text=True, timeout=40).stdout.strip(); time.sleep(max(0, 4 - (time.time() - t))); b = sent()
        rows.append({"where": where, "program_says": r, "adapter_packets_sent": sum(b[x] - a.get(x, 0) for x in b), "seconds": round(time.time() - t, 1)}); print(rows[-1])
json.dump(rows, open(sys.argv[1], "w"), indent=1)
