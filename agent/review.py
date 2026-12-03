"""Relevance review pack, and labelling.

    python agent/review.py --since 7d [--out review.md] [--sample 15]
    python agent/review.py --label <job_key> good|bad

The pack lists everything emailed, a random sample of jobs the system rejected (pre-filter
and low LLM score) to look for misses, funnel stats, and precision from your labels.
"""
from __future__ import annotations

import argparse
import random
import re
import sys
from datetime import timedelta

import common
from common import iso, utcnow


def parse_since(s: str) -> timedelta:
    m = re.fullmatch(r"(\d+)([hd])", s)
    if not m:
        raise SystemExit("--since must look like 24h or 7d")
    n = int(m.group(1))
    return timedelta(hours=n) if m.group(2) == "h" else timedelta(days=n)


def line(r) -> str:
    sal = f" · {r['salary_text']}" if r["salary_text"] else ""
    lab = f" · **label: {r['label']}**" if r["label"] else ""
    score = f"{r['llm_score']:>3} · " if r["llm_score"] is not None else ""
    why = r["llm_reason"] or r["reason"] or ""
    return (f"- {score}**{r['title']}**, {r['company'] or '?'} ({r['location'] or '?'}{sal}) "
            f"[{r['kind'] or '-'}] `{r['job_key']}` {r['source']}{lab}\n  {why}\n  {r['url']}")


def build(conn, cfg, since: timedelta, sample: int) -> str:
    frm = iso(utcnow() - since)
    q = ("SELECT j.*, d.verdict, d.reason, d.llm_score, d.llm_reason, d.kind, d.emailed, l.label "
         "FROM jobs j JOIN decisions d USING(job_key) LEFT JOIN labels l USING(job_key) WHERE j.first_seen>=? ")
    rows = [dict(r) for r in conn.execute(q, (frm,))]
    emailed = sorted([r for r in rows if r["emailed"]], key=lambda r: -r["llm_score"])
    low = [r for r in rows if r["llm_score"] is not None and not r["emailed"]]
    dropped = [r for r in rows if r["verdict"] == "dropped"]
    pending = [r for r in rows if r["verdict"] == "sent" and r["llm_score"] is None]
    rnd = random.Random(42)
    out = [f"# Job agent review: since {frm}\n",
           f"Funnel: {len(rows)} new jobs → {len(dropped)} dropped by pre-filter → "
           f"{len(rows) - len(dropped) - len(pending)} scored by LLM → {len(emailed)} emailed "
           f"(threshold {cfg['llm']['score_threshold']}); {len(pending)} awaiting score.\n"]
    reasons = {}
    for r in dropped:
        b = (r["reason"] or "").split(":")[0]
        reasons[b] = reasons.get(b, 0) + 1
    if reasons:
        out.append("Pre-filter reasons: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])) + "\n")
    lab = [r for r in rows if r["label"]]
    if lab:
        e_l = [r for r in lab if r["emailed"]]
        ne_l = [r for r in lab if not r["emailed"]]
        p = sum(r["label"] == "good" for r in e_l) / len(e_l) if e_l else None
        miss = sum(r["label"] == "good" for r in ne_l)
        out.append(f"Labels: {len(lab)}. Precision of emailed: {p:.0%} ({len(e_l)} labelled). "
                   f"Good jobs NOT emailed: {miss} of {len(ne_l)} labelled.\n" if p is not None else
                   f"Labels: {len(lab)}; good jobs not emailed: {miss}.\n")
    out.append(f"## Emailed ({len(emailed)})\n" + ("\n".join(map(line, emailed)) or "_none_") + "\n")
    out.append(f"## Scored below threshold: sample of {min(sample, len(low))}/{len(low)}\n"
               + ("\n".join(map(line, sorted(rnd.sample(low, min(sample, len(low))), key=lambda r: -r['llm_score'])))
                  or "_none_") + "\n")
    out.append(f"## Dropped by pre-filter: sample of {min(sample, len(dropped))}/{len(dropped)}\n"
               + ("\n".join(map(line, rnd.sample(dropped, min(sample, len(dropped))))) or "_none_") + "\n")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="7d")
    ap.add_argument("--sample", type=int, default=15)
    ap.add_argument("--out")
    ap.add_argument("--label", nargs=2, metavar=("JOB_KEY", "good|bad"))
    args = ap.parse_args()
    cfg, conn = common.load_config(), common.db()
    if args.label:
        key, val = args.label
        if val not in ("good", "bad"):
            raise SystemExit("label must be good or bad")
        if not conn.execute("SELECT 1 FROM jobs WHERE job_key=?", (key,)).fetchone():
            raise SystemExit(f"unknown job_key {key}")
        conn.execute("INSERT INTO labels VALUES(?,?,?) ON CONFLICT(job_key) DO UPDATE SET label=excluded.label, "
                     "labelled_at=excluded.labelled_at", (key, val, iso(utcnow())))
        conn.commit()
        print(f"labelled {key} {val}")
        return 0
    text = build(conn, cfg, parse_since(args.since), args.sample)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {args.out}")
    else:
        sys.stdout.reconfigure(encoding="utf-8")
        print(text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except common.ConfigError as e:
        print(e, file=sys.stderr)
        sys.exit(1)
