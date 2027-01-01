"""Economic equilibrium models of the usual kind, with a known solution.

Every program calibrates a small open economy from generated base data and
solves it three times so that the base stays the solution: with mobile factors,
with capital fixed by sector, and again from other starting levels with new
bounds on the exchange rate. CPI stays the numeraire in all of them: the
comment "another numeraire" in the programs is wrong, and stays because a
test keeps their text. A last solve follows a change of taxes. Some goods and factors do not exist, and
holdfixed = 1 drops their prices from the model. The first solve starts near
the base. A check of solutions has to confirm these points, and a wrong one
shows as a confirmed point away from the base.

The generator comes from the review of the dropped variables in 0.7.0. All
data are random. Nothing is taken from a real model.
"""

import random
from collections import Counter

# size and solver: number of programs
SETS = {
    ("small", "mcp"): 400,
    ("small", "ipopt"): 120,
    ("large", "mcp"): 8,
    ("large", "ipopt"): 12,
}
SCALES = ("1e-8", "1e-6", "1e-3", "1", "1", "100", "1e5", "1e8")
KNOWN = 3  # solves whose solution is the base
CONFIRMED = {(1, 1), (16, 1)}
FACTORS = ("lab", "cap", "lnd")

DATA = """option seed={seed}; Scalar SZ /{scale}/, sig /{sigma}/, EXR0, CPI0, YH0, mps, ty /0.1/, GS0, FS0, adj; Parameters X0(i),E0(i),M0(i),D0(i),Q0(i),FD0(f,i),WF0(f),WD0(f,i),PX0(i),PVA0(i),PD0(i),PM0(i),PE0(i),PQ0(i),pwm(i),pwe(i),
ica(i,j),tx(i),tm(i),al(f,i),ad(i),dl(i),aq(i),bt(i),QF(i),QG0(i),QI0(i),QH0(i),FS(f),cw(i),de(i),rho;
rho=(sig-1)/sig; EXR0=1; WF0(f)={price}; WD0(f,i)=1; PD0(i)={price}; PE0(i)$ex(i)=PD0(i)*1.05; PM0(i)$im(i)=PD0(i)*0.95; tx(i)=0.05; tm(i)$im(i)=0.1;
pwe(i)$ex(i)=PE0(i)/EXR0; pwm(i)$im(i)=PM0(i)/(1+tm(i))/EXR0; D0(i)$act(i)=SZ*uniform(2,5); E0(i)$ex(i)=SZ*uniform(0.3,1); M0(i)$im(i)=SZ*uniform(0.3,1); X0(i)=D0(i)+E0(i);
ica(i,j)$(act(i) and act(j) and uniform(0,1)<{density})=uniform(0.02,0.4)/{inputs}*0.6;
Q0(i)$act(i)=D0(i)+M0(i); PQ0(i)$act(i)=(PD0(i)*D0(i)+PM0(i)*M0(i))/Q0(i);
PX0(i)$act(i)=(PD0(i)*D0(i)+PE0(i)*E0(i))/X0(i); PVA0(i)$act(i)=PX0(i)*(1-tx(i))-sum(j,ica(j,i)*PQ0(j)); abort$(smin(act,PVA0(act))<=0.05) 'pva';
FD0(f,i)$fc(f,i)=uniform(0.3,1); FD0(f,i)$fc(f,i)=FD0(f,i)/sum(fz$fc(fz,i),FD0(fz,i)); FD0(f,i)$fc(f,i)=FD0(f,i)*PVA0(i)*X0(i)/WF0(f);
QF(i)=Q0(i)-sum(j,ica(i,j)*X0(j)); abort$(smin(act,QF(act))<=0) 'qf'; QG0(i)=0.2*QF(i); QH0(i)=0.6*QF(i); QI0(i)=QF(i)-QG0(i)-QH0(i);
YH0=sum((f,i),WF0(f)*FD0(f,i)); mps=1-sum(i,PQ0(i)*QH0(i))/(YH0*(1-ty)); bt(i)=PQ0(i)*QH0(i)/sum(j,PQ0(j)*QH0(j)); FS(f)=sum(i,FD0(f,i)); cw(i)=QH0(i)/sum(j,QH0(j)); CPI0=sum(i,cw(i)*PQ0(i));
FS0=sum(i,pwm(i)*M0(i)-pwe(i)*E0(i)); GS0=ty*YH0+sum(i,tx(i)*PX0(i)*X0(i)+tm(i)*pwm(i)*EXR0*M0(i))-sum(i,PQ0(i)*QG0(i));"""
TRADE = "dl(i)$im(i)=PM0(i)*M0(i)**(1/sig)/(PM0(i)*M0(i)**(1/sig)+PD0(i)*D0(i)**(1/sig)); aq(i)$act(i)=Q0(i)/((dl(i)*M0(i)**rho)$im(i)+(1-dl(i))*D0(i)**rho)**(1/rho); de(i)$ex(i)=E0(i)/D0(i)/(PE0(i)/PD0(i))**2;"
VARIABLES = "X(i),E(i),M(i),D(i),Q(i),FD(f,i),WF(f),WD(f,i),PX(i),PVA(i),PD(i),PM(i),PE(i),PQ(i),QH(i),QI(i),QG(i),EXR,YH,IADJ,CPI,PREM(i),TFP(i); Variables WALRAS,FSAV,GSAV;"
# production: shares, output and first order condition
CES = (
    "al(f,i)$fc(f,i)=WF0(f)*FD0(f,i)**(1-rho)/sum(fz$fc(fz,i),WF0(fz)*FD0(fz,i)**(1-rho)); ad(i)$act(i)=X0(i)/sum(f$fc(f,i),al(f,i)*FD0(f,i)**rho)**(1/rho);",
    "ad(i)*TFP(i)*sum(f$fc(f,i),al(f,i)*FD(f,i)**rho)**(1/rho)",
    "WF(f)*WD(f,i) =e= PVA(i)*X(i)*al(f,i)*FD(f,i)**(rho-1)/sum(fz$fc(fz,i),al(fz,i)*FD(fz,i)**rho)",
)
SHARES = "al(f,i)$fc(f,i)=WF0(f)*FD0(f,i)/(PVA0(i)*X0(i)); ad(i)$act(i)=X0(i)/prod(f$fc(f,i),FD0(f,i)**al(f,i));"
SHARE_RULE = "WF(f)*WD(f,i)*FD(f,i) =e= al(f,i)*PVA(i)*X(i)"
PRODUCT = (SHARES, "ad(i)*TFP(i)*prod(f$fc(f,i),FD(f,i)**al(f,i))", SHARE_RULE)
LOGS = (SHARES, "ad(i)*TFP(i)*exp(sum(f$fc(f,i),al(f,i)*log(FD(f,i))))", SHARE_RULE)
# equation, condition, variable of the complementarity model and row
EQUATIONS = [
    ("q_X(i)", "act(i)", "PVA", "X(i) =e= {output}"),
    ("q_FD(f,i)", "fc(f,i)", "FD", "{demand}"),
    ("q_PX(i)", "act(i)", "X", "PX(i)*(1-tx(i)) =e= PVA(i)+sum(j,ica(j,i)*PQ(j))"),
    (
        "q_Q(i)",
        "act(i)",
        "D",
        "{supply} =e= aq(i)*((dl(i)*M(i)**rho)$im(i)+(1-dl(i))*D(i)**rho)**(1/rho)",
    ),
    ("q_M(i)", "im(i)", "M", "M(i) =e= D(i)*(PD(i)/PM(i)*dl(i)/(1-dl(i)))**sig"),
    ("q_E(i)", "ex(i)", "E", "E(i) =e= de(i)*D(i)*sqr(PE(i)/PD(i))"),
    ("q_XD(i)", "act(i)", "PD", "X(i) =e= D(i)+E(i)"),
    ("q_PM(i)", "im(i)", "PM", "PM(i) =e= pwm(i)*(1+tm(i)+PREM(i))*EXR"),
    ("q_PE(i)", "ex(i)", "PE", "PE(i) =e= pwe(i)*EXR"),
    ("q_PXD(i)", "act(i)", "PX", "PX(i)*X(i) =e= PD(i)*D(i)+PE(i)*E(i)"),
    ("q_PQ(i)", "act(i)", "Q", "PQ(i)*Q(i) =e= PD(i)*D(i)+PM(i)*M(i)"),
    ("q_YH", "", "YH", "YH =e= sum((f,i),{income})"),
    ("q_QH(i)", "act(i)", "QH", "PQ(i)*QH(i) =e= bt(i)*(1-mps)*(1-ty)*YH"),
    ("q_QI(i)", "act(i)", "QI", "QI(i) =e= IADJ*QI0(i)"),
    ("q_MK(i)", "act(i)", "PQ", "Q(i) =e= sum(j,ica(i,j)*X(j))+QH(i)+QI(i)+QG(i)"),
    (
        "q_GS",
        "",
        "GSAV",
        "GSAV =e= ty*YH+sum(i,tx(i)*PX(i)*X(i)+tm(i)*pwm(i)*EXR*M(i)-PQ(i)*QG(i))",
    ),
    (
        "q_CA",
        "",
        "EXR",
        "sum(i,pwm(i)*(1+PREM(i))*M(i)) =e= sum(i,pwe(i)*E(i)) + FSAV",
    ),
    ("q_CPI", "", "IADJ", "CPI =e= sum(i,cw(i)*PQ(i))"),
    (
        "q_SI",
        "",
        "WALRAS",
        "mps*(1-ty)*YH+GSAV+EXR*FSAV =e= sum(i,PQ(i)*QI(i)) + WALRAS",
    ),
    ("q_F(f)", "ff(f)", "WF", "sum(i,FD(f,i)) =e= FS(f)"),
]
# These rows are undefined for a good that does not exist.
CONDITIONAL = {"q_X(i)", "q_FD(f,i)", "q_Q(i)", "q_M(i)", "q_E(i)", "q_PX(i)", "q_F(f)"}
# variables with a base level, and where they exist
LEVELS = {
    **dict.fromkeys(("X", "D", "Q", "PX", "PVA", "PD", "PQ", "QH", "QI"), "act(i)"),
    **dict.fromkeys(("E", "PE"), "ex(i)"),
    **dict.fromkeys(("M", "PM"), "im(i)"),
    "FD": "fc(f,i)",
}
ORDER = "X E M D Q FD PX PVA PD PM PE PQ QH QI".split()
LOWER = "X D Q M FD PD PQ PVA PX PM PE".split()


def index(name):
    return "f,i" if name == "FD" else "i"


def structure(r, n, large):
    """The sets: which goods exist, are traded and use which factor."""
    active = [1] * n
    for j in r.sample(range(n), max(1, n // 5)):
        active[j] = 0
    if sum(active) < 2:
        active = [1, 1] + active[2:]
    first = active.index(1)
    traded = [[a and r.random() < 0.6 for a in active] for _ in range(2)]
    for goods in traded:
        if not any(goods):
            goods[first] = 1
    uses = [[a and (f == 0 or r.random() < 0.75) for f in range(3)] for a in active]
    uses[first] = [1, 1, 1]

    def members(goods):
        return ",".join(f"s{j + 1}" for j, there in enumerate(goods) if there)

    imports, exports = map(members, traded)
    head = f"$onEmpty\nSets i /s1*s{n}/, f /lab,cap,lnd/, act(i) /{members(active)}/, im(i) /{imports}/, ex(i) /{exports}/, fc(f,i); Alias(i,j); Alias(f,fz); Set ff(f); ff(f)=yes;"
    if large:
        return head, "fc(f,i)=act(i); fc('lnd',i)$(mod(ord(i),3)=0)=no;"
    cells = []
    for k, factor in enumerate(FACTORS):
        goods = [f"sameas(i,'s{j + 1}')" for j in range(n) if uses[j][k]]
        cells.append(f"fc('{factor}',i)$({' or '.join(goods)})=yes;")
    return head, "fc(f,i)=no; " + " ".join(cells)


def closures(r, kind, solver, hold, conditional, large, limits):
    """Fixed variables, the four solves and their distance from the base."""
    lines = []
    fixed = " ".join(
        f"{v}.fx(i)$(not {LEVELS[v]})=0;" for v in ("X", "D", "Q", "QH", "QI", "M", "E")
    )
    fixed += " FD.fx(f,i)$(not fc(f,i))=0;"
    if r.random() < 0.7:
        lower = " ".join(
            f"{v}.lo({index(v)})${LEVELS[v]}={v}0({index(v)})*1e-3;" for v in LOWER
        )
        lines.append(lower + " WF.lo(f)=WF0(f)*1e-3; EXR.lo=0.001;")
    prices = "PM.fx(i)$(not im(i))=0; PE.fx(i)$(not ex(i))=1; "
    lines.append(
        fixed
        + " QG.fx(i)=QG0(i); FSAV.fx=FS0; PREM.fx(i)=0; TFP.fx(i)=1; CPI.fx=CPI0; "
        + (prices if r.random() < 0.4 or not hold else "")
    )
    if not hold or not conditional:
        # Without holdfixed the prices of what does not exist are fixed too.
        lines.append(
            prices
            + " ".join(f"{v}.fx(i)$(not act(i))=1;" for v in ("PX", "PD", "PQ", "PVA"))
        )
    error = "+".join(
        f"sum(({index(v)})${LEVELS[v]},abs({v}.l({index(v)})-{v}0({index(v)}))/abs({v}0({index(v)})))"
        for v in ORDER
    )
    lines.append("Scalars err1,err2,err3,err4;")
    solve = f"mod1.holdfixed={hold}; option {kind}={solver}, {limits}; Solve mod1 using {kind};"
    lines.append(f"* mobile factors\nWD.fx(f,i)=1; {solve} err1={error};")
    lines.append(
        "* capital fixed in each sector, WF fixed\n"
        "WD.lo('cap',i)$fc('cap',i)=1e-4; WD.up('cap',i)$fc('cap',i)=inf; "
        + (
            "WD.lo('cap',i)=1e-4; WD.up('cap',i)=inf; " if hold and conditional else ""
        )
        + "FD.fx('cap',i)=FD0('cap',i); WF.fx('cap')=WF0('cap');"
    )
    if kind == "cns":
        lines.append(
            "* the row q_F('cap') keeps only fixed variables"
            if hold
            else "ff('cap')=no;"
        )
    lines.append(f"{solve} err2={error};")
    lines.append(
        "* another numeraire, and a quota rent closed at 0\n"
        "CPI.lo=-inf;CPI.up=inf; CPI.l=CPI0; EXR.fx=EXR0; FSAV.lo=-inf;FSAV.up=inf; "
        "FSAV.fx=FS0; EXR.lo=0.001;EXR.up=inf; CPI.fx=CPI0; IADJ.l=1.1; "
        f"{solve} err3={error};"
    )
    lines.append(
        f"* policy: tariff off and a sector tax up\ntm(i)=0; tx(i)$act(i)=0.08; {solve} err4=0;"
    )
    return lines


def model(r, n, kind, solver, hold, scale, large, limits):
    conditional = kind == "cns" or r.random() < 0.6
    ces = r.random() < 0.6
    logs = r.random() < 0.35
    shares, output, demand = CES if ces else LOGS if logs else PRODUCT
    sigma = r.choice((0.5, 0.7, 1.5, 2.0))
    lines = list(structure(r, n, large))
    price = "1" if r.random() < 0.5 else "round(uniform(0.6,1.7),3)"
    lines.append(
        DATA.format(
            seed=r.randint(1, 9999),
            scale=scale,
            sigma=sigma,
            price=price,
            density="0.05" if large else "0.6",
            inputs="(0.05*card(i))" if large else "card(i)",
        )
    )
    lines += [shares, TRADE]
    positive = kind == "mcp" and r.random() < 0.6
    lines.append(("Positive Variables " if positive else "Variables ") + VARIABLES)
    rows = {
        "output": output,
        "demand": demand,
        "supply": "Q(i)" if r.random() < 0.5 else "Q(i)*1.0",
        "income": "FD(f,i)*WF(f)*WD(f,i)"
        if hold and conditional
        else "WF(f)*WD(f,i)*FD(f,i)",
    }
    lines.append("Equations " + ",".join(name for name, *_ in EQUATIONS) + ";")
    lines.append(
        "\n".join(
            f"{name}{'$' + where if where and (conditional or name in CONDITIONAL) else ''}.. {row.format(**rows)};"
            for name, where, _, row in EQUATIONS
        )
    )
    names = [(name.split("(")[0], variable) for name, _, variable, _ in EQUATIONS]
    # Either the use of a factor or its price is free, never both.
    pairs = [
        name if kind == "cns" else f"{name}.{v}" if v != "FD" else f"{name}:(FD|WD)"
        for name, v in names
    ]
    lines.append(f"Model mod1 /{','.join(pairs)}/;")
    start = r.choice(("1", "1.05", "uniform(0.95,1.05)"))
    lines.append(
        "".join(f"{v}.l({index(v)})={v}0({index(v)})*{start}; " for v in ORDER)
        + f"WF.l(f)=WF0(f)*{start}; WD.l(f,i)=1; EXR.l=EXR0*{start}; YH.l=YH0*{start}; IADJ.l=1; GSAV.l=GS0; WALRAS.l=0;"
    )
    lines += closures(r, kind, solver, hold, conditional, large, limits)
    return "\n".join(lines)


def source(size, solver, k):
    r = random.Random(9000 + k)
    kind = ("cns", "mcp")[k % 2]
    hold = 0 if k % 5 == 4 else 1
    scale = r.choice(SCALES)
    large = size == "large"
    if not large:
        n = r.randint(3, 8)
    else:
        n = r.choice((30, 60, 100) if solver == "ipopt" else (15, 25))
    limits = f"reslim={60 if large else 12}"
    if solver == "ipopt":
        # A time limit alone gives other statuses from run to run.
        limits = "reslim=120, iterlim=250"
    return model(r, n, kind, solver, hold, scale, large, limits)


def cases():
    for (size, solver), count in SETS.items():
        for k in range(count):
            job = {"source": source(size, solver, k)}
            yield f"{size}.{solver}.{k}", job, None


def outcome(run):
    """Confirmed solves, and how many known ones are at the base or elsewhere."""
    found = Counter()
    params = run.get("state", {}).get("params", {})
    for i, solve in enumerate(run.get("solves", []), 1):
        if (solve["model_status"], solve["solve_status"]) not in CONFIRMED:
            continue
        found["confirmed"] += 1
        if i <= KNOWN:
            records = params.get(f"err{i}", {}).get("records")
            error = float(records[0][1]) if records else 0.0
            found["base" if error < 1e-3 else "elsewhere"] += 1
    return dict(found)


def note(data):
    total = {engine: Counter() for engine in ("python", "rust")}
    for record in data:
        for engine, found in (record.get("known") or {}).items():
            total[engine].update(found)
    lines = "".join(
        f"{name} confirms {t['confirmed']} solves, {t['base']} of them at the known base and {t['elsewhere']} elsewhere.\n"
        for name, t in (("Python", total["python"]), ("Rust", total["rust"]))
    )
    return (
        "The cge group holds calibrated equilibrium models, mostly with holdfixed = 1.\n"
        "The base solves the first three of four solves: mobile factors, capital fixed\n"
        "by sector, and the second again from another start with other bounds on the\n"
        "exchange rate. The numeraire (CPI) is the same in all of them. " + lines
    )
