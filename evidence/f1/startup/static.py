import struct,re,sys,glob,os
p=glob.glob(os.environ["LOCALAPPDATA"]+"/forge/sandbox-browser/*headless*/chrome-headless-shell.exe")[0]; d=open(p,"rb").read()
pe=struct.unpack_from('<I',d,0x3c)[0]; n=struct.unpack_from('<H',d,pe+6)[0]; o=pe+24; osz=struct.unpack_from('<H',d,pe+20)[0]
secs=[struct.unpack_from('<IIII',d,o+osz+i*40+8) for i in range(n)]; f=lambda r:next(r-va+raw for vs,va,rs,raw in secs if va<=r<va+max(vs,rs))
exc,esz=struct.unpack_from('<II',d,o+112+24); rf=[struct.unpack_from('<III',d,f(exc)+i*12) for i in range(esz//12)]
def fn(r): 
    x=[t for t in rf if t[0]<=r<t[1]]; return x[0][:2] if x else None
# imports (normal and delay) iat rva -> name
imp={}
def thunks(names,iat):
    i=0
    while True:
        v=struct.unpack_from('<Q',d,f(names)+8*i)[0]
        if not v: break
        if not v>>63: a=f(v&0x7fffffff)+2; imp[iat+8*i]=d[a:d.index(b'\0',a)].decode()
        i+=1
r=struct.unpack_from('<I',d,o+112+8)[0]; i=0
while True:
    a,_,_,nm,b=struct.unpack_from('<IIIII',d,f(r)+20*i)
    if not nm: break
    thunks(a,b); i+=1
dl=struct.unpack_from('<I',d,o+112+13*8)[0]; i=0
while dl:
    at,nm,mh,ia,na=struct.unpack_from('<IIIII',d,f(dl)+32*i)
    if not nm: break
    thunks(na,ia); i+=1
def calls(a,b):
    out=[]; c=d[f(a):f(a)+b-a]
    for m in re.finditer(rb'\xff\x15|\x48\xff\x25|\xff\x25',c):
        q=m.start()+(3 if m.group()[0]==0x48 else 2); t=a+q+4+struct.unpack_from('<i',c,q)[0]
        if t in imp: out.append(imp[t])
    dc=[a+m.start()+5+struct.unpack_from('<i',c,m.start()+1)[0] for m in re.finditer(rb'\xe8',c) if m.start()+5<=len(c)]
    return out,dc
for l,x in(("calls CreateWindowStation",0x42D7E2A),("its caller",0xC25909),("caller 2",0x478E5FF),("crash",0x24BF7E8)):
    g=fn(x); 
    if not g: print(l,hex(x),"leaf"); continue
    im,dc=calls(*g); print(l,hex(x),"function",[hex(v) for v in g],"imports",im[:14]); 
    if l=="crash": print("   crash fn calls caller2 fn:",fn(0x478E5FF)[0] in dc, "caller1:",fn(0xC25909)[0] in dc, "createwinsta fn:",fn(0x42D7E2A)[0] in dc)
S=set(re.findall(rb'[\x20-\x7e]{6,80}',d)); 
print([s.decode() for s in S if re.search(rb'(?i)alternate.?(desktop|win)|^WinSbox|no-?sandbox|^disable-.*sandbox|sandbox.*(appcontainer|lpac)|RendererAppContainer|^NetworkService(Sandbox|Lpac)|^allow-sandbox|third-party-modules',s)][:60])
