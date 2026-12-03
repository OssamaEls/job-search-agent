"""Store the LLM's scores for a batch. Called by the Hermes agent before it writes the email.

    python agent/record_scores.py <run_id> --file <scores file> [--home <private folder>]
    (or pipe the JSON on stdin)

Input: a JSON list of {"job_key": str, "score": 0-100, "reason": str, "kind": "perm"|"contract"|"unknown"}
Prints a one-line summary; exits non-zero (and stores nothing) on invalid input.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

if "--home" in sys.argv:  # must be set before common works out its paths
    _i = sys.argv.index("--home")
    os.environ["JOB_AGENT_HOME"] = sys.argv[_i + 1]
    del sys.argv[_i:_i + 2]

import common  # noqa: E402
from common import iso, utcnow  # noqa: E402

log = common.get_logger("record")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_id")
    ap.add_argument("--file")
    args = ap.parse_args()

    if args.file:
        with open(args.file, encoding="utf-8") as f:
            raw = f.read()
    else:
        raw = sys.stdin.read()
    try:
        items = json.loads(raw)
        if isinstance(items, dict):
            items = items.get("scores", items.get("jobs", []))
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise ValueError("expected a list of objects")
    except Exception as e:
        print(f"ERROR: input is not a JSON list: {e}")
        return 2

    cfg, conn = common.load_config(), common.db()
    run = conn.execute("SELECT * FROM runs WHERE run_id=?", (args.run_id,)).fetchone()
    if not run:
        print(f"ERROR: unknown run_id {args.run_id}")
        return 2
    in_batch = {r["job_key"] for r in conn.execute(
        "SELECT job_key FROM decisions WHERE last_sent_run=?", (args.run_id,))}

    errors, rows = [], []
    for it in items:
        k = str(it.get("job_key", ""))
        try:
            score = int(round(float(it.get("score"))))
        except (TypeError, ValueError):
            errors.append(f"{k}: score not a number"); continue
        if k not in in_batch:
            errors.append(f"{k}: not in batch {args.run_id}"); continue
        if not 0 <= score <= 100:
            errors.append(f"{k}: score {score} out of range"); continue
        kind = str(it.get("kind") or "unknown").lower()
        rows.append((score, str(it.get("reason") or "")[:500], kind if kind in ("perm", "contract") else "unknown", k))
    if errors:
        print("ERROR: nothing stored. Fix these and re-run:\n  " + "\n  ".join(errors[:20]))
        return 2

    threshold = cfg["llm"]["score_threshold"]
    now = iso(utcnow())
    conn.executemany(
        "UPDATE decisions SET llm_score=?, llm_reason=?, kind=?, emailed=?, scored_at=?, scored_run=? "
        "WHERE job_key=?",
        [(s, r, kd, int(s >= threshold), now, args.run_id, k) for s, r, kd, k in rows])
    emailed = sum(1 for s, *_ in rows if s >= threshold)
    missing = sorted(in_batch - {k for *_, k in rows})
    conn.execute("UPDATE runs SET scored_at=?, emailed=? WHERE run_id=?", (now, emailed, args.run_id))
    conn.commit()
    rec = {"event": "scored", "run_id": args.run_id, "at": now, "scored": len(rows),
           "emailed": emailed, "missing": len(missing)}
    common.append_run_record(rec)
    log.info("scored %s", rec)
    msg = f"OK: stored {len(rows)} scores for {args.run_id}; {emailed} at or above {threshold}"
    if missing:
        msg += f"; {len(missing)} job(s) in the batch were not scored (will be retried): {', '.join(missing[:10])}"
    print(msg)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except common.ConfigError as e:
        print(e)
        sys.exit(1)
