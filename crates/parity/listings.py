"""Small listing jobs with predictable solutions and varied output layouts."""

from random import Random


def _display(n, rng):
    size = rng.randint(3, 10)
    pages = rng.randint(1, 4)
    places = rng.randrange(9)
    width = rng.randint(10, 23)
    rows, cols = rng.choice(((0, 0), (0, 2), (1, 0), (1, 1), (2, 1), (1, 2)))
    value = rng.choice(("eps", "inf", "-inf", "na", "0", "1.25e-10", "coloured"))
    power = rng.randint(-12, 14)
    return f"""$title Display {n}
acronym coloured;
sets i /A,b,West/, j /r1*r{pages}/, k /k1*k{size},last_column_heading/, active(i,k);
active(i,k) = yes$(mod(ord(i)+ord(k),3)<>0);
scalar x "scale" /1e{power}/, special /{value}/;
parameter tab(i,j,k) "by region";
tab(i,j,k)$active(i,k) = (ord(i)-2.5)*ord(j)*ord(k)*x;
tab('West','r1','k1')=special;
option dispwidth={width}, tab:{places}:{rows}:{cols};
display "Numbers",x,special;
display i,active,tab;
"""


def _linear(n, rng):
    size = rng.randint(2, 10)
    if n % 32 == 1:
        size = 51
    price = rng.randint(1, 12)
    limit = rng.randint(2, 7)
    return f"""$title Solve {n}
set i /v1*v{size}/;
positive variables amount(i); variable Revenue;
equations objective, ceiling(i) "capacity in units";
objective.. Revenue =e= sum(i, {price}*ord(i)*amount(i));
ceiling(i).. amount(i) =l= {limit}*ord(i);
model trade /all/;
option lp=simplex;
solve trade using lp maximizing Revenue;
display Revenue.l, amount.l, ceiling.m;
"""


def _nonlinear(n, rng):
    center = rng.randint(1, 8)
    return f"""$title Square {n}
variables x, z; equation obj; obj.. z =e= sqr(x - {center});
x.lo=0; x.up={2 * center}; x.l={center};
model m /all/; option nlp=auglag;
solve m using nlp minimizing z;
display x.l, z.l;
"""


def cases():
    """Compare the UTF-8 listing and the ordinary state on each input."""
    for n in range(256):
        rng = Random(n)
        if n % 8 == 1:
            source = _linear(n, rng)
        elif n % 8 == 2:
            source = _nonlinear(n, rng)
        elif n % 8 == 3:
            source = f"scalar x /{n}/;\ndisplay x;\nx=x/0;"
        else:
            source = _display(n, rng)
        options = {
            "allow_file_io": False,
            "filename": f"report{n}.gms",
            "listing": True,
            "gams_args": {"pw": str(rng.choice((72, 81, 132, 32767)))},
        }
        yield f"listing-{n:03}", {"source": source, "options": options}, None
