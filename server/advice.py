from collections import defaultdict


def advice_context(signal):
    return "|".join(sorted(check["code"] for check in signal["checks"] if check["code"] != "verify_reading"))


def advice_views(db, signals, sites, month, rater_id):
    visible = {site["id"] for site in sites}
    history = defaultdict(list)
    for row in db.execute(
        """SELECT a.site_id, a.resource_id, p.context, p.advice_code, a.confirmed_cause, a.action_taken,
                  COUNT(v.stars) AS votes, COALESCE(SUM(v.stars),0) AS total
           FROM advice_applications p JOIN alert_reviews a ON a.work_id=p.work_id
           JOIN works w ON w.id=p.work_id
           LEFT JOIN advice_ratings v ON v.month=a.month AND v.site_id=a.site_id AND v.resource_id=a.resource_id
             AND v.advice_code=p.advice_code AND v.feedback_month<=?
           WHERE p.applied=1 AND w.state='done' AND substr(w.finished,1,7)<=? AND a.month<?
           GROUP BY p.work_id ORDER BY a.month DESC,p.work_id DESC""", (month, month, month)
    ):
        if row["site_id"] in visible:
            history[row["resource_id"], row["context"], row["advice_code"]].append(row)

    skipped, earlier_skips = defaultdict(set), defaultdict(int)
    for row in db.execute(
        "SELECT * FROM advice_skips WHERE month<? OR (month=? AND rater_id=?)", (month, month, rater_id)
    ):
        if row["site_id"] not in visible:
            continue
        if row["month"] == month:
            skipped[row["site_id"], row["resource_id"]].add(row["advice_code"])
        else:
            earlier_skips[row["resource_id"], row["context"], row["advice_code"]] += 1

    views = {}
    for signal in signals:
        sid, rid = signal["site"]["id"], signal["resource"]["id"]
        context = advice_context(signal)
        ranked = []
        for position, rule in enumerate(signal["checks"]):
            candidate = {**rule, "source": "rules"}
            key = rid, context, rule["code"]
            examples = history[key]
            votes = sum(example["votes"] for example in examples)
            score = 3
            if votes:
                total = sum(example["total"] for example in examples)
                skip_count = earlier_skips[key]
                score = (total + 9) / (votes + 3) - 0.5 * skip_count / (skip_count + votes + 3)
                example = next(item for item in examples if item["votes"])
                candidate.update(source="history", evidence={
                    "completed_count": len(examples), "rating_count": votes, "average": round(total / votes, 2),
                    "skip_count": skip_count,
                    "example": {"confirmed_cause": example["confirmed_cause"], "action_taken": example["action_taken"]},
                })
            ranked.append((-score, position, candidate))
        ordered = [entry[2] for entry in sorted(ranked)[:3]]
        remaining = [candidate for candidate in ordered if candidate["code"] not in skipped[sid, rid]]
        views[sid, rid] = {
            "mode": "history" if any(item["source"] == "history" for _, _, item in ranked) else "rules",
            "current": remaining[0] if remaining else None,
            "has_next": len(remaining) > 1,
            "remaining": len(remaining),
        }
    return views


def feedback_candidates(db, site_id, resource_id, rater_id, through_month):
    return [
        dict(row)
        for row in db.execute(
            """SELECT a.work_id, a.site_id, a.resource_id, a.month, p.advice_code, p.title, p.detail,
                      v.stars AS mine,
                      (SELECT MAX(r.month) FROM readings r
                       WHERE r.site_id=a.site_id AND r.resource_id=a.resource_id AND r.month>a.month
                         AND r.month>=substr(w.finished,1,7) AND r.month<=?) AS feedback_month
               FROM alert_reviews a JOIN advice_applications p ON p.work_id=a.work_id
               JOIN works w ON w.id=a.work_id
               LEFT JOIN advice_ratings v ON v.site_id=a.site_id AND v.resource_id=a.resource_id
                 AND v.month=a.month AND v.advice_code=p.advice_code AND v.rater_id=?
               WHERE a.site_id=? AND a.resource_id=? AND p.applied=1 AND w.state='done'
               ORDER BY a.month DESC,a.work_id DESC""",
            (through_month, rater_id, site_id, resource_id),
        )
        if row["feedback_month"] is not None
    ]
