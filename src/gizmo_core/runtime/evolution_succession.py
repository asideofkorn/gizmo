"""A later-dated claim closes an earlier open-ended one (DR-027, step 3).

For a predicate the contract marks temporal with cardinality one, claims on the same subject form a timeline.
An earlier claim with a start date and no end date ends when the next later-dated claim starts: it is shown as
history with closed_on (the successor's start, the first day it no longer holds) and closed_by (the successor's
claim ID). The close is worked out each time the view is built and is never stored, so withdrawing the later
claim, its source going away or a repair rolling it back reopens the earlier one with no leftover end date.

What stays a cardinality_conflict: two different values with the same start date, an earlier claim whose own
end date runs past the later one's start, and an undated claim beside a dated one (it has no start to put
before or after anything). Predicates with cardinality many never conflict, so nothing closes there.
Predicates not marked temporal still reject effective dates (temporal_value).

Approval (rule 2): a later-dated claim at any level may close an earlier one, an approved one included,
because it says nothing about the earlier dates. Nothing below the user's approval may contradict what they
approved for a date: the same start date with a different value, or a start inside a range they approved
with an explicit end. Such a claim is held as provisional beside the approved one.
"""
import datetime

import evolution_approval

FIRST, LAST = '0001-01-01', '9999-12-31'
APPROVED_DATES = ("An approved claim holds a different value for these dates. For a later event, give it a later "
                  "effective_from; it then closes the approved claim. To change what the user approved for these "
                  "dates, ask them and record their answer with update_claim(approval='explicit').")


def closes(items):
    """{claim_id: (closed_on, closed_by)} for the open-ended dated claims a later-dated claim closes."""
    dated = sorted((item for item in items if item.get('effective_from')),
                   key=lambda item: (item['effective_from'], -evolution_approval.rank(item), item['claim_id']))
    result = {}
    for item in dated:
        if item.get('effective_to'):
            continue
        successor = next((later for later in dated if later['effective_from'] > item['effective_from']), None)
        if successor:
            result[item['claim_id']] = (successor['effective_from'], successor['claim_id'])
    return result


def last_day(item):
    """The last day a claim holds, inclusive, once any close is applied."""
    if item.get('closed_on'):
        return (datetime.date.fromisoformat(item['closed_on']) - datetime.timedelta(days=1)).isoformat()
    return item.get('effective_to') or LAST


def overlap(left, right):
    return ((left.get('effective_from') or FIRST) <= last_day(right)
            and (right.get('effective_from') or FIRST) <= last_day(left))


def holds_on(item, day):
    return (item.get('effective_from') or FIRST) <= day <= last_day(item)


def contradicts_approved(claim, others):
    """The approved claim a new claim without the owner's word would contradict for its own dates, if any.
    A standing rule covers later events, never a different value for dates already approved."""
    if evolution_approval.level(claim) == evolution_approval.EXPLICIT:
        return None
    timeline = [{k: v for k, v in item.items() if k not in ('closed_on', 'closed_by')} for item in [*others, claim]]
    window = closes(timeline)
    placed = [item | dict(zip(('closed_on', 'closed_by'), window[item['claim_id']])) if item['claim_id'] in window
              else item for item in timeline]
    new = placed[-1]
    return next((item for item in placed[:-1] if evolution_approval.held(item) and item['value'] != new['value']
                 and overlap(item, new)), None)


def refuse_approved_dates(engine, state, row):
    """Refuse a new claim that would contradict what the user approved for its dates (temporal predicates).

    Workers and repairs are never refused here: the view holds their claim as provisional beside the approved one.
    """
    from evolution import projected
    claim = engine._latest(row)
    contract = (engine._active(state, claim['domain']) or {}).get('contract')
    item, issue = projected(claim, contract)
    if issue:
        return
    spec = contract['predicates'][item['predicate']]
    if not spec['temporal'] or spec['cardinality'] != 'one':
        return
    matches, provisional, _ = engine._view(state, claim['domain'])
    # Two claims of equal standing hold each other back in the view; the one saved first still counts here.
    matches += [other for other in provisional if other['reason'] == 'cardinality_conflict']
    # A claim the owner approved keeps its dates while it holds a field awaiting review or rolled back: it is out of
    # matches only so that no addition changes standing, not because the owner's word lapsed.
    import evolution_additions
    matches += [other for other in provisional if other['reason'] in evolution_additions.NOT_GAPS
                and evolution_approval.held(other)]
    others = [other for other in matches if other['claim_id'] != claim['claim_id']
              and (other['subject'], other['predicate']) == (item['subject'], item['predicate'])]
    approved = contradicts_approved(item | {'approval': evolution_approval.level(claim)}, others)
    if approved:
        span = f"from {approved.get('effective_from') or 'any date'}" + (
            f" to {approved['effective_to']}" if approved.get('effective_to') else '')
        raise PermissionError(f"Claim {approved['claim_id']} holds a value the user approved {span}. " + APPROVED_DATES)
