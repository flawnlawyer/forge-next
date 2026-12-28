import json,sys,collections
a,b=(json.load(open(x)) for x in sys.argv[1:3])
K=lambda l:collections.Counter((e["call"],e["result"]) for e in l if e["failed"])
i=[j for j,e in enumerate(a["log"]) if "supplied" in e["result"]]
print("refusals (C0000022/C000...) in container run after handover, absent or rarer in control:")
x=K(a["log"][(i or [0])[-1]:]); y=K(b["log"])
for k,v in x.most_common():
    if v>y.get(k,0) and k[1] in("0xC0000022","0xC0000061","0xC000000D","0xC00000A5","0xC0000005") or (k[0].startswith("NtUser") and not y.get(k)): print("  ",k,v,"control",y.get(k,0))
seen=set()
for e in a["log"][(i or [0])[-1]:]:
    if e["result"] in("0xC0000022","0xC0000061") and (e["call"],tuple(e["from"][:3])) not in seen: seen.add((e["call"],tuple(e["from"][:3]))); print("   first:",e["call"],e["result"],e["from"][:4])
