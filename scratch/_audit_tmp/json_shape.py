import json,sys
def shape(o,d=0,maxd=3,pre=""):
    if isinstance(o,dict):
        for k,v in list(o.items())[:40]:
            if isinstance(v,(dict,list)):
                print(pre+f"{k}: {type(v).__name__}[{len(v)}]")
                if d<maxd: shape(v,d+1,maxd,pre+"  ")
            else:
                print(pre+f"{k}: {str(v)[:90]}")
    elif isinstance(o,list) and o:
        print(pre+f"[0] of {len(o)}:")
        if isinstance(o[0],(dict,list)): shape(o[0],d+1,maxd,pre+"  ")
        else: print(pre+"  "+str(o[:8])[:120])
for f in sys.argv[1:]:
    print("=====",f); shape(json.load(open(f)))
