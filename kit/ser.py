import pickle
from dataclasses import replace
from opengams.lang.ad import *
import opengams.lang.ad as ad
def flat(root):
    out=[]; ix={}
    for n in root._post_order():
        k=type(n).__name__; ch=[ix[id(c)] for c in n.children()]
        at={a:getattr(n,a) for c in type(n).__mro__ for a in getattr(c,"__slots__",()) if a not in("arg","left","right","args") and hasattr(n,a)} or {k2:v for k2,v in vars(n).items() if k2 not in("arg","left","right","args")} if True else {}
        ix[id(n)]=len(out); out.append((k,ch,at))
    return out
def build(fl):
    ns=[]
    for k,ch,at in fl:
        cls=getattr(ad,k); n=cls.__new__(cls)
        for a,v in at.items(): object.__setattr__(n,a,v)
        c=[ns[i] for i in ch]
        if k in("NLUnaryOp","NLSmoothUnary"): n.arg=c[0]
        elif k in("NLBinOp","NLSmoothMin"): n.left,n.right=c
        elif c: n.args=tuple(c)
        ns.append(n)
    return ns[-1]
def dump(p,f):
    pickle.dump(replace(p,equations=[replace(e,exact=None,nl_eval=None,nl_node=None if e.nl_node is None else flat(e.nl_node)) for e in p.equations]),open(f,"wb"))
def load(f):
    p=pickle.load(open(f,"rb")); E=[]
    for e in p.equations:
        if e.nl_node is not None:
            n=build(e.nl_node); e=replace(e,nl_node=n,nl_eval=n.eval_and_grad)
        E.append(e)
    return replace(p,equations=E)
