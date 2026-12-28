import json,sys,statistics as st; S=sys.argv[1]; D={}
for t in("old","new"):
    R=[json.load(open(f"{S}/overhead-{t}-{i}.json")) for i in(1,2,3)]; D[t]={k:sum((r[k] for r in R),[]) for k in R[0]}
q=lambda x,p:sorted(x)[int(p*(len(x)-1))]
for k in("cold","warm","cpu","peak"):
    for t in D: x=D[t][k]; print(k,t,"n",len(x),"median %.4g p10 %.4g p90 %.4g"%(st.median(x),q(x,.1),q(x,.9)))
print("screenshots identical old/new:",sum(a==b for a,b in zip(D["old"]["png"],D["new"]["png"])),"of",len(D["new"]["png"]),"distinct",len(set(D["new"]["png"])))
