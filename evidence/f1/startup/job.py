import sys,subprocess,time,os; sys.path[:0]=["src",os.path.dirname(os.path.abspath(__file__))]
from forge.resources.limits import spawn_limited; from forge.contracts.types import ProcessLimits
from forge.sandbox import _isolation as I
code="import sys;sys.path.insert(0,r'%s');import netonly;netonly.run([sys.executable,'-c','import time;x=bytearray(int(sys.argv[1]) if 0 else 1);time.sleep(20)'],r'%s',20)"%(os.path.dirname(os.path.abspath(__file__)),os.path.dirname(os.path.abspath(__file__))+"/j.txt")
lp=spawn_limited([sys.executable,"-c",code],ProcessLimits(memory_bytes=300*2**20,wall_timeout_s=30.0,max_processes=32),text=True)
time.sleep(2.5); p=I._processes(); inj=lp.pids(); kid=[c for c,(pp,n) in p.items() if pp==lp.popen.pid]
print("outer",lp.popen.pid,"children by parent id",{c:p[c][1] for c in kid},"in job",{c:lp.contains(c) for c in kid},"job pids",{c:p.get(c) for c in inj})
lp.kill("cancel"); lp.close(); time.sleep(.7); q=I._processes(); print("alive after job kill",[c for c in kid if c in q])
for c in kid:
    if c in q: subprocess.run(["taskkill","/PID",str(c),"/F"],capture_output=True)
