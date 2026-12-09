"""Attribute feedback and report bounded samples by publication epoch."""
from ..errors import ServiceError
from .editions import identifier, integer

# A session whose registration window has closed without a reply counts as a
# missed attendance in the rate, but stays open for late entry until the
# backfill cutoff (twice the registration window).
OVERDUE = 'overdue'
PENDING = 'pending'
CLOSED = 'closed_without_label'


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS outcome(
        event TEXT PRIMARY KEY, receipt TEXT NOT NULL UNIQUE REFERENCES dispatch_receipt(receipt),
        label TEXT NOT NULL, at INTEGER NOT NULL, received INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS receipts_by_epoch ON dispatch_receipt(scope,epoch,at,item)')


def attribute(db, data, policy):
    receipt = identifier(data['receipt'], 'receipt')
    event = identifier(data['event'], 'event')
    label = identifier(data['label'], 'label')
    if label not in policy.LABELS:
        raise ValueError('Unrecognized feedback label')
    at, received = integer(data['at'], 'at'), integer(data['received'], 'received')
    if received < at:
        raise ValueError('received must not precede at')
    related = db.execute('SELECT receipt,epoch,item,at FROM dispatch_receipt WHERE receipt=?', (receipt,)).fetchone()
    if related is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    if related['item'] is None:
        raise ServiceError(409, 'unexposed_receipt', 'Nothing was exposed for this receipt')
    known = db.execute('SELECT * FROM outcome WHERE event=? OR receipt=?', (event, receipt)).fetchone()
    if known:
        if (event, receipt, at, label) != (known['event'], known['receipt'], known['at'], known['label']):
            raise ServiceError(409, 'outcome_clash', 'Only the first label is accepted')
        return {'recorded': False, 'item': related['item'], 'epoch': related['epoch'], 'label': label}
    elapsed = at - related['at']
    if not 0 <= elapsed < policy.WINDOW:
        raise ServiceError(409, 'window_closed', 'Outcome is outside the receipt observation window')
    # Late arrivals keep their own record and may be backfilled until the
    # cutoff (twice the registration window), even after the session settled.
    if received >= related['at'] + 2 * policy.WINDOW:
        raise ServiceError(409, 'ingest_closed', 'Feedback was received after the late arrival window')
    db.execute('INSERT INTO outcome VALUES(?,?,?,?,?)', (event, receipt, label, at, received))
    return {'recorded': True, 'item': related['item'], 'epoch': related['epoch'], 'label': label}


def state(row, at, policy):
    """Classify one exposure's label at observation time ``at``.

    States are distinct to operators and to scoring: pending while the
    registration window is open, overdue once it closes without a reply (still
    backfillable), closed_without_label once the backfill cutoff passes, and
    labeled once feedback is seen.
    """
    if row['label'] is not None:
        return 'labeled'
    if at >= row['at'] + 2 * policy.WINDOW:
        return CLOSED
    if at >= row['at'] + policy.WINDOW:
        return OVERDUE
    return PENDING


def current(db, scope, epoch, at, policy):
    rows = db.execute('''SELECT r.item,r.segment,r.at,o.label,count(*) AS visits
        FROM dispatch_receipt r LEFT JOIN outcome o ON r.receipt=o.receipt AND o.received<=?
        WHERE r.scope=? AND r.epoch=? AND r.at<=? AND r.item IS NOT NULL
        GROUP BY r.item,r.segment,r.at,o.label''', (at, scope, epoch, at))
    counts = {}
    for row in rows:
        item = counts.setdefault(row['item'], {'all': {}, 'segments': {}})
        key = row['label'] or state(row, at, policy)
        overall = item['all']
        segment = item['segments'].setdefault(row['segment'], {})
        overall[key] = overall.get(key, 0) + row['visits']
        segment[key] = segment.get(key, 0) + row['visits']
    return counts


def rate(counts, labels, prior_good, prior_bad):
    successes = counts.get(labels[0], 0)
    losses = (sum(counts.get(key, 0) for key in labels[1:])
              + counts.get(OVERDUE, 0) + counts.get(CLOSED, 0))
    return (successes + prior_good) / (successes + losses + prior_good + prior_bad)


def summary(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    at = integer(data['at'], 'at')
    epoch = integer(data['epoch'], 'epoch', 1)
    if db.execute('SELECT 1 FROM transition WHERE epoch=?', (epoch,)).fetchone() is None:
        raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
    totals = []
    for key, row in sorted(current(db, scope, epoch, at, policy).items()):
        buckets = row['all']
        labels = {label: buckets.get(label, 0) for label in policy.LABELS}
        pending = buckets.get(PENDING, 0)
        overdue = buckets.get(OVERDUE, 0)
        closed = buckets.get(CLOSED, 0)
        settled = sum(labels.values()) + overdue + closed
        attendance = labels.get(policy.LABELS[0], 0)
        attendance_rate = attendance / settled if settled else 0.0
        totals.append({'key': key, 'labeled': sum(labels.values()), 'pending': pending,
                       'overdue': overdue, 'closed': closed,
                       'backfill_open': overdue, 'counts': labels,
                       'attendance_rate': round(attendance_rate, 5), 'segments': row['segments']})
    return {'scope': scope, 'epoch': epoch, 'totals': totals}


def sample(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    epoch = integer(data['epoch'], 'epoch', 1)
    at = integer(data['at'], 'at')
    after = integer(data.get('after', 0), 'after')
    limit = integer(data.get('limit', 25), 'limit', 1, 100)
    rows = db.execute('''SELECT r.seq,r.receipt,r.item,r.segment,r.at,r.epoch,o.label,o.received
        FROM dispatch_receipt r LEFT JOIN outcome o ON r.receipt=o.receipt AND o.received<=?
        WHERE r.scope=? AND r.epoch=? AND r.at<=? AND r.seq>? AND r.item IS NOT NULL
        ORDER BY r.seq LIMIT ?''', (at, scope, epoch, at, after, limit + 1)).fetchall()
    disclosed = []
    for row in rows[:limit]:
        item = dict(row)
        item['state'] = state(row, at, policy)
        disclosed.append(item)
    return {'items': disclosed, 'next': disclosed[-1]['seq'] if len(rows) > limit else None, 'as_of': at}


def timeline(db, data):
    receipt = identifier(data['receipt'], 'receipt')
    item = db.execute('''SELECT r.receipt,r.epoch,r.segment,r.item,r.at AS exposed_at,
        o.event,o.label,o.at AS outcome_at,o.received,
        s.batch AS settled_batch,s.at AS settled_at
        FROM dispatch_receipt r LEFT JOIN outcome o ON o.receipt=r.receipt
        LEFT JOIN settlement s ON s.receipt=r.receipt WHERE r.receipt=?''', (receipt,)).fetchone()
    if item is None:
        raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
    return {'timeline': dict(item)}


def segment_rate(counts, segment, labels):
    overall = counts.get('all', {})
    selected = counts.get('segments', {}).get(segment, {})
    base = rate(overall, labels, 1, 2)
    maturity = (sum(selected.get(name, 0) for name in labels)
                + selected.get(OVERDUE, 0) + selected.get(CLOSED, 0))
    raw = selected.get(labels[0], 0)
    return (raw + 4 * base) / (maturity + 4), maturity


def unresolved(db, data, policy):
    scope = identifier(data['scope'], 'scope')
    since = integer(data.get('since', 0), 'since')
    until = integer(data['until'], 'until')
    if since > until:
        raise ValueError('since must not follow until')
    limit = integer(data.get('limit', 20), 'limit', 1, 100)
    rows = db.execute('''SELECT r.receipt,r.item,r.segment,r.epoch,r.at,
        r.at+? AS feedback_ends, r.at+? AS late_ends
        FROM dispatch_receipt r LEFT JOIN outcome o ON o.receipt=r.receipt AND o.received<=?
        WHERE r.at BETWEEN ? AND ? AND r.scope=? AND r.item IS NOT NULL AND o.event IS NULL
        ORDER BY r.at ASC, r.seq ASC LIMIT ?''', (policy.WINDOW, 2 * policy.WINDOW, until, since, until, scope, limit + 1))
    results = []
    for row in rows:
        item = dict(row)
        if until >= item['late_ends']:
            item['state'] = 'closed_without_label'
        elif until >= item['feedback_ends']:
            item['state'] = 'late_only'
        else:
            item['state'] = 'open'
        results.append(item)
    return {'cutoff': until, 'scope': scope, 'items': results[:limit], 'truncated': len(results) > limit}
