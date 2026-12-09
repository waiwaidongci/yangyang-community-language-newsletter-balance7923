"""Balance language coverage, deadlines and available reading space for the next issue."""
from collections import Counter

from . import feeds, operations, planning


REQUIRED = ("languages", "space", "required_topics", "previous_coverage", "issue")
OPTIONAL = ("limit",)
FIELDS = ("id", "topic", "priority", "deadline", "urgent", "editions")


def normalize(row):
    feeds.fields(row, FIELDS)
    raw = row["editions"]
    if not isinstance(raw, list) or not 1 <= len(raw) <= 5:
        raise ValueError("Message must have 1–5 written language editions")
    editions = {}
    for entry in raw:
        feeds.fields(entry, ("language", "words", "cleared", "reference"))
        language = feeds.token(entry["language"], "language").lower()
        if language in editions:
            raise ValueError("Duplicate language after case normalization")
        editions[language] = {"words": feeds.number(entry["words"], "words", 5, 700),
                             "cleared": feeds.boolean(entry["cleared"], "cleared"),
                             "reference": feeds.token(entry["reference"], "reference")}
    return {"id": feeds.token(row["id"], "id"), "topic": feeds.token(row["topic"], "topic").lower(),
            "priority": feeds.number(row["priority"], "priority", 0, 20), "urgent": feeds.boolean(row["urgent"], "urgent"),
            "deadline": feeds.timestamp(row["deadline"], "deadline"), "editions": editions}


def fact(subject, state):
    feeds.fields(state, ("verified_languages", "withdrawn"))
    languages = feeds.tags(state["verified_languages"], "verified_languages", 5) if state["verified_languages"] != [] else []
    return {"verified_languages": languages, "withdrawn": feeds.boolean(state["withdrawn"], "withdrawn")}


def query(data):
    languages = feeds.tags(data["languages"], "languages", 5)
    coverage = data["previous_coverage"]
    if not isinstance(coverage, dict) or coverage.keys() != set(languages):
        raise ValueError("Previous coverage must name every requested language")
    return {"languages": languages, "space": feeds.number(data["space"], "space", 5, 720),
            "required_topics": feeds.tags(data["required_topics"], "required_topics", 5),
            "previous_coverage": {name: feeds.number(count, name, 0, 30) for name, count in coverage.items()},
            "issue": feeds.token(data["issue"], "issue"), "limit": feeds.number(data.get("limit", 3), "limit", 1, 6)}


def editions(row, actual, request, release_at):
    if row["deadline"] < release_at:
        return [], "notice_expired_before_issue"
    if actual and actual.state["withdrawn"]:
        return [], "notice_withdrawn"
    eligible = []
    for language in request["languages"]:
        version = row["editions"].get(language)
        if version is None:
            continue
        cleared = language in actual.state["verified_languages"] if actual else version["cleared"]
        if cleared and version["words"] <= request["space"]:
            eligible.append({"id": row["id"], "language": language, "topic": row["topic"], "words": version["words"],
                             "reference": version["reference"], "priority": row["priority"], "deadline": row["deadline"],
                             "urgent": row["urgent"]})
    return eligible, None if eligible else "no_verified_edition_fits"


def packing(groups, request, release_at):
    language_bit = {item: 1 << index for index, item in enumerate(request["languages"])}
    topic_bit = {item: 1 << index for index, item in enumerate(request["required_topics"])}
    goal = (1 << len(topic_bit)) - 1
    # Each row can appear once. For identical budget and coverage only the best utility survives.
    frontier = {(0, 0, 0): (0, ())}
    for variants in groups:
        expanded = frontier.copy()
        for (cost, langs, topics), (benefit, chosen) in frontier.items():
            for choice in variants:
                word_total = cost + choice["words"]
                if word_total > request["space"]:
                    continue
                lang = choice["language"]
                mask = langs | language_bit[lang]
                topic = topics | topic_bit.get(choice["topic"], 0)
                urgent = (35 + (7 if choice["deadline"] - release_at <= 86400 else 0)) if choice["urgent"] else 0
                value = benefit + choice["priority"] * 4 + urgent
                latest = (value, chosen + (choice,))
                key = (word_total, mask, topic)
                previous = expanded.get(key)
                if previous is None or quality(latest) < quality(previous):
                    expanded[key] = latest
        frontier = expanded
    ranked = []
    for (cost, mask, topics), (value, chosen) in frontier.items():
        if topics != goal:
            continue
        coverage = {item["language"] for item in chosen}
        benefit = sum(30 - request["previous_coverage"][language] for language in coverage)
        key = -len(coverage), -(value + benefit), cost, tuple((item["id"], item["language"]) for item in chosen)
        ranked.append((key, chosen))
    return sorted(ranked, key=lambda item: item[0])[:request["limit"]]


def quality(group):
    value, chosen = group
    return -value, tuple((entry["id"], entry["language"]) for entry in chosen)


def propose(rows, request, states, start, end, booked):
    groups, omitted = [], {}
    issue_claim = planning.claim(request["issue"], start, end)
    if planning.conflicts([issue_claim], booked):
        return [], {request["issue"]: "issue_already_assigned"}
    for row in rows:
        eligible, failure = editions(row, states.get(row["id"]), request, start)
        if failure:
            omitted[row["id"]] = failure
        else:
            groups.append(eligible)
    choices = []
    for key, selected in packing(groups, request, start):
        identity = "+".join(f"{item['id']}:{item['language']}" for item in selected)
        # Use a digest for longer compound identifiers so references remain tractable.
        if len(identity) > 300:
            from ..codec import payload_hash
            identity = payload_hash([request["issue"], identity])
        counts = Counter(item["language"] for item in selected)
        ordered = sorted(selected, key=lambda item: (not item["urgent"], item["deadline"], item["id"]))
        evidence = {"issue": request["issue"], "language_counts": dict(counts), "words": key[2],
                    "editions": ordered, "unused_words": request["space"] - key[2]}
        versions = operations.referenced(states, [item["id"] for item in selected])
        choices.append(planning.option(identity, -key[1], [issue_claim], evidence, versions))
    if not choices:
        omitted[request["issue"]] = "required_topics_not_feasible"
    return choices, omitted


ACTIONS = {}


def translated_stock(db, data):
    feeds.fields(data, ("languages", "known_at", "release_at"))
    languages = feeds.tags(data["languages"], "languages", 5)
    known = feeds.timestamp(data["known_at"], "known_at")
    release = feeds.timestamp(data["release_at"], "release_at")
    active = feeds.active(db)
    states = operations.snapshot(db, known, release)
    summaries = {language: {"ready": 0, "urgent": 0} for language in languages}
    for row in feeds.rows(db, active["feed"]):
        available, _ = editions(row, states.get(row["id"]), {"languages": languages, "space": 720}, release)
        for entry in available:
            summary = summaries[entry["language"]]
            summary["ready"] += 1
            summary["urgent"] += entry["urgent"]
    return active | {"release_at": release, "translations": summaries}


ACTIONS["inspect-newsletter-translations"] = translated_stock
