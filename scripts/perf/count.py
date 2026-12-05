"""Requests and tmux forks per second between probe phase marks.

usage: count.py <marks> <dev.log> <tmux.log>
"""
import collections
import re
import sys

marks = [l.split(" ", 1) for l in open(sys.argv[1]).read().splitlines() if l.strip()]
marks = [(float(t), name) for t, name in marks]
access = re.compile(r'"(GET|POST|PUT|DELETE|PATCH|OPTIONS) (\S+) HTTP/[\d.]+" (\d+)')
reqs = []
for line in open(sys.argv[2], errors="replace"):
    m = access.search(line)
    if m:
        t = float(line.split(" ", 1)[0])
        path = m.group(2).split("?", 1)[0]
        reqs.append((t, m.group(1), path))
forks = []
for line in open(sys.argv[3]):
    t, _, cmd = line.strip().partition(" ")
    forks.append((float(t), cmd))


def window(start_name, end_name):
    s = next(t for t, n in marks if n.startswith(start_name))
    e = next(t for t, n in marks if n.startswith(end_name))
    return s, e


for label, a, b in (("visible", "vis-start", "vis-end"), ("never shown", "hid-start", "hid-end"), ("minimised", "min-start", "min-end")):
    try:
        s, e = window(a, b)
    except StopIteration:
        continue
    dur = e - s
    rs = [r for r in reqs if s <= r[0] < e]
    fs = [f for f in forks if s <= f[0] < e]
    print(f"== {label}: {dur:.1f} s")
    print(f"   requests {len(rs)}  = {len(rs)/dur:.2f} req/s")
    print(f"   tmux forks {len(fs)} = {len(fs)/dur:.2f} /s")
    by = collections.Counter(f"{m} {p}" for _, m, p in rs)
    for k, v in by.most_common(15):
        print(f"     {v:4d}  {k}")
    byt = collections.Counter(c for _, c in fs)
    print("   tmux by command:", dict(byt.most_common(8)))
