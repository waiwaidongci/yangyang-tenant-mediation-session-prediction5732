"""Settle overdue attendance receipts once per session and expose batch readback."""
from ..codec import payload_hash
from ..errors import ServiceError
from . import dispatch, editions
from .editions import identifier, integer

# States recorded when a session is settled.  The snapshot is immutable; read
# back derives the current state so a late confirmation is still visible.
SETTLED_STATES = ('labeled', 'overdue', 'pending', 'closed_without_label')


def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS settlement(
        receipt TEXT PRIMARY KEY REFERENCES dispatch_receipt(receipt),
        batch TEXT NOT NULL, scope TEXT NOT NULL, epoch INTEGER NOT NULL,
        at INTEGER NOT NULL, state TEXT NOT NULL, label TEXT, received INTEGER,
        input_hash TEXT NOT NULL,
        recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS settlement_by_batch ON settlement(batch,scope,epoch)')
    db.execute('CREATE INDEX IF NOT EXISTS settlement_by_receipt ON settlement(receipt)')


def settled_state(row, at, policy):
    """Classify a session at settlement time without writing any receipt state."""
    if row['label'] is not None:
        return 'labeled'
    if at >= row['exposed_at'] + 2 * policy.WINDOW:
        return 'closed_without_label'
    if at >= row['exposed_at'] + policy.WINDOW:
        return 'overdue'
    return 'pending'


def current_state(row, at, policy):
    """Classify a settled session when it is read back."""
    if row['current_label'] is not None and row['current_received'] <= at:
        return 'labeled'
    if at >= row['exposed_at'] + 2 * policy.WINDOW:
        return 'closed_without_label'
    if at >= row['exposed_at'] + policy.WINDOW:
        return 'overdue'
    return 'pending'


def selected_row(db, at, receipt):
    return db.execute('''SELECT r.receipt,r.scope,r.epoch,r.item,r.at AS exposed_at,
        r.segment,o.label,o.received FROM dispatch_receipt r
        LEFT JOIN outcome o ON o.receipt=r.receipt AND o.received<=?
        WHERE r.receipt=?''', (at, receipt)).fetchone()


def window_rows(db, scope, epoch, since, at):
    return db.execute('''SELECT r.receipt,r.scope,r.epoch,r.item,r.at AS exposed_at,
        r.segment,o.label,o.received FROM dispatch_receipt r
        LEFT JOIN outcome o ON o.receipt=r.receipt AND o.received<=?
        WHERE r.scope=? AND r.epoch=? AND r.at BETWEEN ? AND ? AND r.item IS NOT NULL
        ORDER BY r.at,r.seq''', (at, scope, epoch, since, at)).fetchall()


def rate_item(row):
    counts = {label: row['counts'].get(label, 0) for label in row['counts']}
    settled = (row['labeled'] + row['overdue'] + row['closed'])
    confirmed = row['counts'].get('attendance_confirmed', 0)
    return confirmed / settled if settled else 0.0


def bucket():
    return {'labeled': 0, 'pending': 0, 'overdue': 0, 'closed': 0, 'counts': {}}


def add_state(buckets, item, state, label):
    row = buckets.setdefault(item, bucket())
    if state == 'labeled':
        row['labeled'] += 1
        if label is not None:
            row['counts'][label] = row['counts'].get(label, 0) + 1
    elif state == 'overdue':
        row['overdue'] += 1
    elif state == 'pending':
        row['pending'] += 1
    else:
        row['closed'] += 1


def next_selection(db, data, policy):
    """Rank the next session from optional operator-supplied context."""
    request = data.get('next')
    if request is None:
        return None
    if not isinstance(request, dict):
        raise ValueError('next must be an object')
    scope = identifier(request.get('scope', data.get('scope')), 'scope')
    parsed = {'receipt': 'next-session', 'scope': scope,
              'at': integer(request['at'], 'at'), 'input': policy.context(request)}
    active = editions.active(db)
    result = dispatch.evaluate(db, parsed, active, policy)
    return {'selected': result['selected'], 'epoch': result['epoch'],
            'edition': result['edition'], 'results': result['results']}


def settle(db, data, policy):
    batch = identifier(data['batch'], 'batch')
    at = integer(data['at'], 'at')
    if 'receipt' in data:
        receipt = identifier(data['receipt'], 'receipt')
        target = selected_row(db, at, receipt)
        if target is None:
            raise ServiceError(404, 'unknown_receipt', 'Receipt does not exist')
        if target['item'] is None:
            raise ServiceError(409, 'unexposed_receipt', 'Nothing was exposed for this receipt')
        if at < target['exposed_at']:
            raise ServiceError(409, 'settlement_before_exposure', 'Settlement precedes the exposure')
        targets = [target]
        identity = {'batch': batch, 'at': at, 'receipt': receipt}
    else:
        scope = identifier(data['scope'], 'scope')
        epoch = integer(data['epoch'], 'epoch', 1)
        since = integer(data.get('since', data.get('from', 0)), 'since')
        if since > at:
            raise ValueError('since must not follow at')
        if db.execute('SELECT 1 FROM transition WHERE epoch=?', (epoch,)).fetchone() is None:
            raise ServiceError(404, 'unknown_epoch', 'The requested publication epoch has not existed')
        targets = window_rows(db, scope, epoch, since, at)
        identity = {'batch': batch, 'at': at, 'scope': scope, 'epoch': epoch, 'since': since}
    signature = payload_hash(identity)
    inserted = reused = 0
    buckets = {}
    receipts = []
    for target in targets:
        known = db.execute('SELECT * FROM settlement WHERE receipt=?', (target['receipt'],)).fetchone()
        if known is not None:
            # A retry for the same session counts once; the snapshot stays as
            # first recorded, while read-back derives any later confirmation.
            if known['batch'] != batch:
                raise ServiceError(409, 'settlement_changed',
                                   'The session was already settled into another batch')
            state = known['state']
            reused += 1
        else:
            state = settled_state(target, at, policy)
            label = target['label'] if state == 'labeled' else None
            received = target['received'] if state == 'labeled' else None
            db.execute('''INSERT INTO settlement
                (receipt,batch,scope,epoch,at,state,label,received,input_hash)
                VALUES(?,?,?,?,?,?,?,?,?)''',
                       (target['receipt'], batch, target['scope'], target['epoch'], at,
                        state, label, received, signature))
            inserted += 1
        add_state(buckets, target['item'], state, target['label'])
        receipts.append({'receipt': target['receipt'], 'item': target['item'], 'state': state})
    for row in buckets.values():
        row['attendance_rate'] = round(rate_item(row), 5)
    settled = inserted + reused
    settled_units = sum(row['labeled'] + row['overdue'] + row['closed'] for row in buckets.values())
    confirmed = sum(row['counts'].get(policy.LABELS[0], 0) for row in buckets.values())
    overall_rate = confirmed / settled_units if settled_units else 0.0
    return {'batch': batch, 'at': at, 'sessions': len(targets), 'settled': settled,
            'inserted': inserted, 'reused': reused,
            'states': {name: sum(1 for item in receipts if item['state'] == name)
                       for name in SETTLED_STATES},
            'items': buckets, 'attendance_rate': round(overall_rate, 5),
            'receipts': receipts,
            'next_selection': next_selection(db, data, policy)}


def read(db, data, policy):
    batch = identifier(data['batch'], 'batch')
    since = integer(data.get('since', 0), 'since')
    if db.execute('SELECT 1 FROM settlement WHERE batch=? LIMIT 1', (batch,)).fetchone() is None:
        raise ServiceError(404, 'unknown_batch', 'No session has been settled into this batch')
    rows = db.execute('''SELECT s.receipt,s.batch,s.scope,s.epoch,s.at AS settled_at,
        s.state AS settled_state,s.label AS settled_label,s.received AS settled_received,
        r.item,r.segment,r.at AS exposed_at,o.label AS current_label,
        o.received AS current_received,o.at AS outcome_at
        FROM settlement s JOIN dispatch_receipt r ON r.receipt=s.receipt
        LEFT JOIN outcome o ON o.receipt=s.receipt
        WHERE s.batch=? AND r.at>=? ORDER BY r.at,r.seq''', (batch, since)).fetchall()
    at = integer(data.get('at', max((row['settled_at'] for row in rows), default=0)), 'at')
    buckets = {}
    settled_buckets = {}
    late = []
    settled_states = {name: 0 for name in SETTLED_STATES}
    for row in rows:
        settled_states[row['settled_state']] += 1
        state = current_state(row, at, policy)
        add_state(buckets, row['item'], state, row['current_label'])
        add_state(settled_buckets, row['item'], row['settled_state'], row['settled_label'])
        if (row['current_label'] is not None and row['current_received'] <= at
                and row['current_received'] > row['settled_at']):
            late.append({'batch': row['batch'], 'receipt': row['receipt'],
                         'item': row['item'], 'label': row['current_label'],
                         'outcome_at': row['outcome_at'], 'received': row['current_received'],
                         'settled_at': row['settled_at'], 'settled_state': row['settled_state']})
    for row in buckets.values():
        row['attendance_rate'] = round(rate_item(row), 5)
    for row in settled_buckets.values():
        row['attendance_rate'] = round(rate_item(row), 5)
    state_counts = {name: sum(1 for row in rows if current_state(row, at, policy) == name)
                    for name in SETTLED_STATES}
    return {'batch': batch, 'as_of': at, 'sessions': len(rows),
            'settled': {'states': settled_states, 'items': settled_buckets},
            'current': {'states': state_counts, 'items': buckets},
            'late_confirmations': late,
            'next_selection': next_selection(db, data, policy)}

