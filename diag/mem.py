"""Temporary: repeat the memory-bomb case; show the traceback behind an empty 'worker failure'. argv: seconds"""
import re, subprocess, sys, time, pathlib, collections
p = pathlib.Path("src/forge/sandbox/_worker.py")
t = p.read_text(encoding="utf-8")
old = 'SandboxError("worker failure: %s: %s" % (type(exc).__name__, _trunc(exc, 300)))'
assert t.count(old) == 1
p.write_text(t.replace(old, 'SandboxError("worker failure: TRACE " + __import__("traceback").format_exc().replace("\\n", " | ")[-1500:])'), encoding="utf-8")
q = pathlib.Path("tests/security/test_sec_sandbox_corpus.py")
s = q.read_text(encoding="utf-8")
s = s.replace("(err_b, ok and ok.to_dict())", '"SHOW " + repr((err_b, ok and ok.error, ok and ok.resource_usage))')
q.write_text(s, encoding="utf-8")
end, c = time.monotonic() + float(sys.argv[1]), collections.Counter()
while time.monotonic() < end:
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=short", "tests/security/test_sec_sandbox_corpus.py",
                        "-k", "15_memory or 16_deep"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    c[r.returncode] += 1
    if r.returncode:
        for line in r.stdout.splitlines():
            if line.startswith("E   ") and ("SHOW" in line or "TRACE" in line):
                print("FAIL", line[:3000], flush=True)
print("RESULT", dict(c), flush=True)
