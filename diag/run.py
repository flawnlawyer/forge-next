import subprocess, sys
from forge.sandbox._session import run_in_new_session
if sys.argv[1] == "one":
    sys.exit(run_in_new_session([sys.executable, "diag/loop.py", sys.argv[2]]))
ps = [subprocess.Popen([sys.executable, "diag/run.py", "one", sys.argv[1]]) for _ in range(int(sys.argv[2]))]
print("exit codes", [p.wait() for p in ps])
