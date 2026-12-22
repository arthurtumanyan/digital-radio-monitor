"""Recording statistics for the Statistics page: totals, busiest talkgroups and radios, channel occupancy, calls by
hour of day and by day. Works on recording items as the API lists them (parse_filename output)."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

TOP = 20


def _seconds(item):
    call = item.get("call") or {}
    if call.get("duration") is not None:
        return float(call["duration"])
    try:
        return max(0.0, (datetime.fromisoformat(item["end"]) - datetime.fromisoformat(item["start"])).total_seconds())
    except (KeyError, TypeError, ValueError):
        return 0.0


def summarize(items, days, utc_offset_min=None):
    """items: recordings within the period; days: its length, for occupancy. utc_offset_min puts the by-hour and
    by-day counts in the viewer's time zone (minutes east of UTC); None keeps the server's."""
    totals = Counter()
    by_tg, by_src, by_chan = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    tg_alias, src_alias = {}, {}
    by_hour, by_day = [0] * 24, Counter()
    for it in items:
        secs = _seconds(it)
        call = it.get("call") or {}
        totals["recordings"] += 1
        totals["seconds"] += secs
        totals["keyword_alerts"] += 1 if it.get("emergency") else 0
        chan = call.get("system") or it.get("frequency") or "?"
        by_chan[chan]["recordings"] += 1
        by_chan[chan]["seconds"] += secs
        try:
            start = datetime.fromisoformat(it["start"])
            if utc_offset_min is not None:
                start = datetime.fromtimestamp(start.timestamp(), timezone(timedelta(minutes=utc_offset_min)))
            by_hour[start.hour] += 1
            by_day[start.date().isoformat()] += 1
        except (KeyError, TypeError, ValueError):
            pass
        if call.get("talkgroup") is not None:
            totals["calls"] += 1
            totals["encrypted"] += 1 if call.get("encrypted") else 0
            totals["radio_emergencies"] += 1 if call.get("emergency") else 0
            tg, src = call["talkgroup"], call.get("source")
            by_tg[tg]["calls"] += 1
            by_tg[tg]["seconds"] += secs
            tg_alias[tg] = call.get("talkgroup_alias") or call.get("talkgroup_name") or tg_alias.get(tg)
            if src is not None:
                by_src[src]["calls"] += 1
                by_src[src]["seconds"] += secs
                src_alias[src] = call.get("source_alias") or src_alias.get(src)

    def top(table, aliases, key):
        rows = sorted(table.items(), key=lambda kv: (-kv[1]["calls"], -kv[1]["seconds"]))[:TOP]
        return [{key: k, "alias": aliases.get(k), "calls": v["calls"], "seconds": round(v["seconds"], 1)} for k, v in rows]

    period = max(1.0, days * 86400.0)
    return {
        "days": days,
        "totals": {k: (round(v, 1) if k == "seconds" else int(v)) for k, v in totals.items()},
        "talkgroups": top(by_tg, tg_alias, "talkgroup"),
        "sources": top(by_src, src_alias, "source"),
        "channels": sorted(({"channel": k, "recordings": v["recordings"], "seconds": round(v["seconds"], 1),
                             "occupancy": round(100 * v["seconds"] / period, 2)} for k, v in by_chan.items()),
                           key=lambda r: -r["seconds"]),
        "by_hour": by_hour,
        "by_day": sorted(({"day": d, "recordings": n} for d, n in by_day.items()), key=lambda r: r["day"]),
    }
