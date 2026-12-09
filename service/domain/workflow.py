"""Bind the online feed, facts, planning and review operations."""
from . import feeds, handoffs, operations, planning, joint_settlement
from . import language_balance as rules


def configure(db):
    feeds.configure(db)
    operations.configure(db)
    planning.configure(db)
    handoffs.configure(db)
    joint_settlement.configure(db)


def stage(db, data):
    return feeds.stage(db, data, rules.normalize)


def submit(db, data):
    return operations.submit(db, data, rules.fact)


def recommend(db, data):
    return planning.make(db, data, rules, handoffs.occupied)


def recheck(db, data):
    return planning.compare(db, data, rules, handoffs.occupied)


def transition(db, data):
    return handoffs.transition(db, data, rules)


ACTIONS = {
    "stage-community-news": stage,
    "publish-newsletter-input": feeds.publish,
    "record-translation-clearance": submit,
    "balance-newsletter-editions": recommend,
    "open-newsletter-layout": handoffs.open_review,
    "review-newsletter-layout": transition,
    "inspect-proposal": planning.inspect,
    "recheck-proposal": recheck,
    "list-proposals": planning.review_queue,
    "inspect-handoff": handoffs.detail,
    "list-pending-handoffs": handoffs.inbox,
    "inspect-claimed-slots": handoffs.conflicts,
    "feed-publications": feeds.history,
    "fact-history": operations.timeline,
    "facts-at": operations.by_subject,
    "feed-fact-changes": operations.changes,
    "compare-live-facts": operations.reconcile,
    **rules.ACTIONS,
    **joint_settlement.ACTIONS,
}

# Payment/settlement writes honour Idempotency-Key so a 16-way retry burst with
# one key is receipt-deduplicated; the per-issue ledger gives a second layer of
# idempotency for callers that do not send a key.
REPLAY_ACTIONS = set(joint_settlement.WRITE_ACTIONS)
