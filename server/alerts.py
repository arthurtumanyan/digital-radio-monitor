"""Alert rules: which calls raise an alert, by talkgroup, radio ID, talkgroup tag or category, the radio's
emergency flag, encryption and words in the transcript. Pure logic; the server stores rules in settings
(`alert_rules`) and fires them when a call is archived and when it is transcribed."""

TONES = ("none", "beep", "double", "triple", "siren")
LIST_FIELDS = ("talkgroups", "sources", "tags", "keywords")


class RuleError(ValueError):
    pass


def _ids(values):
    out = []
    for v in values or []:
        text = str(v).strip()
        if text:
            out.append(int(text) if text.isdigit() else text)
    return out


def clean_rule(raw):
    """A stored rule from user input. Raises RuleError for a rule that could never be told apart from 'everything'."""
    if not isinstance(raw, dict):
        raise RuleError("a rule must be an object")
    rule = {
        "name": str(raw.get("name") or "").strip()[:80],
        "talkgroups": _ids(raw.get("talkgroups")),
        "sources": _ids(raw.get("sources")),
        "tags": [str(t).strip() for t in raw.get("tags") or [] if str(t).strip()],
        "keywords": [str(k).strip() for k in raw.get("keywords") or [] if str(k).strip()],
        "emergency": bool(raw.get("emergency")),
        "encrypted": bool(raw.get("encrypted")),
        "tone": raw.get("tone") if raw.get("tone") in TONES else "beep",
        "webhook": raw.get("webhook", True) is not False,
        "enabled": raw.get("enabled", True) is not False,
    }
    if not any(rule[f] for f in LIST_FIELDS) and not rule["emergency"] and not rule["encrypted"]:
        raise RuleError(f"rule {rule['name'] or '(unnamed)'} has no condition")
    if not rule["name"]:
        rule["name"] = describe(rule)
    return rule


def describe(rule):
    parts = []
    if rule["talkgroups"]:
        parts.append("TG " + ", ".join(map(str, rule["talkgroups"])))
    if rule["sources"]:
        parts.append("radio " + ", ".join(map(str, rule["sources"])))
    if rule["tags"]:
        parts.append(", ".join(rule["tags"]))
    if rule["emergency"]:
        parts.append("radio emergency")
    if rule["encrypted"]:
        parts.append("encrypted")
    if rule["keywords"]:
        parts.append("words: " + ", ".join(rule["keywords"]))
    return "; ".join(parts)


def call_conditions_met(rule, call):
    """Everything a rule asks of the call itself (not of its transcript). A rule about calls never matches a
    recording without call metadata."""
    if not rule["enabled"]:
        return False
    wants_call = rule["talkgroups"] or rule["sources"] or rule["tags"] or rule["emergency"] or rule["encrypted"]
    if not call:
        return not wants_call
    if rule["talkgroups"] and call.get("talkgroup") not in rule["talkgroups"]:
        return False
    if rule["sources"] and call.get("source") not in rule["sources"]:
        return False
    if rule["tags"]:
        have = {str(call.get(k) or "").strip().lower() for k in ("talkgroup_tag", "talkgroup_category")} - {""}
        if not have & {t.lower() for t in rule["tags"]}:
            return False
    if rule["emergency"] and not call.get("emergency"):
        return False
    if rule["encrypted"] and not call.get("encrypted"):
        return False
    return True


def rules_for_call(rules, call):
    """Rules without words that a finished call meets: they fire as soon as the call is archived."""
    return [r for r in rules if not r["keywords"] and call_conditions_met(r, call)]


def rules_for_transcript(rules, call, text):
    """[(rule, words found)] for rules with words whose words are in the transcript and whose call conditions hold."""
    lower = (text or "").lower()
    out = []
    for r in rules:
        if not r["keywords"] or not call_conditions_met(r, call):
            continue
        found = [k for k in r["keywords"] if k.lower() in lower]
        if found:
            out.append((r, found))
    return out
