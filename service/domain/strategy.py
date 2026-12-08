"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from . import events
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('attendance_confirmed', 'not_confirmed', 'capacity_rejected')
WINDOW = 3600
SHADOW = False
ACTIONS = dict(stage='stage-mediation-language-offers', publish='publish-mediation-language-offers', bind='bind-support-provider',
               observe='ingest-provider-roster', decide='rank-language-support', feedback='record-attendance-confirmation')


def option(data):
    start, end = window(data)
    return {**key_and_label(data), 'languages': identifiers(data['languages'], 'languages'), 'mode': identifier(data['mode'], 'mode'),
            'from': start, 'until': end, 'capacity': integer_field(data, 'capacity', 40, 1),
            'window_buffer': integer_field(data, 'window_buffer', 1200), 'private': switch(data['private'], 'private')}


def observation(schema, data):
    if schema == 1:
        return {'available': integer_field(data, 'confirmed_slots', 100), 'delay': 0,
                'pending': 0, 'offline': switch(data['offline'], 'offline')}
    if schema != 2:
        raise ValueError('Unsupported roster feed version')
    return {'available': integer_field(data, 'seats', 100), 'delay': integer_field(data, 'minutes_delayed', 120) * 60,
            'pending': integer_field(data,'unconfirmed',100), 'offline': switch(data['closed'], 'closed')}


def context(data):
    start, end = window(data)
    return {'segment': identifier(data['language'], 'language'), 'modes': identifiers(data['modes'], 'modes'),
            'from': start, 'until': end, 'people': integer_field(data, 'people', 30, 1),
            'privacy': switch(data['privacy'], 'privacy')}


def fit(item, live, request):
    if (live['state'] != 'fresh' or live['values']['offline'] or request['segment'] not in item['languages'] or
            item['mode'] not in request['modes'] or request['privacy'] and not item['private']):
        return None
    actual = live['values']
    opens = item['from'] + actual['delay'] + item['window_buffer']
    closes = item['until'] - item['window_buffer']
    if not opens <= request['from'] < request['until'] <= closes:
        return None
    available = max(0, min(item['capacity'], actual['available']) - actual['pending'])
    return available if available >= request['people'] else None


def contribution(counts, language, mode_order, capacity, attendees):
    rate, samples = events.segment_rate(counts, language, LABELS)
    preferred = 12 / (1 + mode_order)
    capacity_credit = min(3, capacity - attendees)
    return rate, samples, 85 * rate + preferred + capacity_credit


def select(cfg, ask, sources, evidence, bucket):
    ranked = []
    for key, item in cfg['entries'].items():
        capacity = fit(item, sources[key], ask)
        if capacity is None:
            continue
        observed = evidence.get(key, {})
        rate, n, score = contribution(observed, ask['segment'], ask['modes'].index(item['mode']),
                                      capacity, ask['people'])
        ranked.append(choice(key, score, 'confirmed_roster', rate=round(rate, 5), evidence=n,
                             available=capacity, mode=item['mode']))
    return score_order(ranked)
