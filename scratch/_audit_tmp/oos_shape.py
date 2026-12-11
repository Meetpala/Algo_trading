import json
j=json.load(open('strategy_oos_report.json'))
def shape(o,d=0,pre=""):
    if isinstance(o,dict):
        for k,v in list(o.items())[:25]:
            if isinstance(v,dict): print(pre+f"{k}: dict[{len(v)}]"); 
            elif isinstance(v,list): print(pre+f"{k}: list[{len(v)}]")
            else: print(pre+f"{k}: {str(v)[:100]}")
            if isinstance(v,(dict,list)) and d<2: shape(v,d+1,pre+"  ")
    elif isinstance(o,list) and o:
        if isinstance(o[0],(dict,list)): print(pre+"[0]:"); shape(o[0],d+1,pre+"  ")
        else: print(pre+str(o[:5])[:150])
shape(j)
