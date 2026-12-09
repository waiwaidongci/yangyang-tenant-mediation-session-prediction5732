"""Field review: onsite 1 confirmed + 3 overdue, video 2 confirmed + 1 missed."""
import time
import unittest

from service.domain import strategy
from service.errors import ServiceError
from tests.test_operator import OperatorSetup


class SettlementSetup(OperatorSetup, unittest.TestCase):
    """Issue removable sessions in batches by editing receipt rows directly.

    The domain exposes exposures only via ``rank-language-support``; for a
    repeatable batch we insert the receipt rows the settlement window reads.
    """

    def setUp(self):
        self.start()
        self.prepare()
        self.feed()
        self.scope = self.request['scope']

    def seed(self, receipt, item, at, segment='fr'):
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                db.execute('''INSERT INTO dispatch_receipt
                    (receipt,scope,segment,epoch,at,item,request_hash,result)
                    VALUES(?,?,?,?,?,?,?,?)''',
                           (receipt, self.scope, segment, 1, at, item,
                            'seed-' + receipt, '{"selected":"' + item + '"}'))


class SettlementBehaviour(SettlementSetup):
    def test_overdue_session_counts_as_missed_and_pending_stays_pending(self):
        past = 100 + strategy.WINDOW + 1
        self.seed('onsite-ok', 'onsite-pool', 100)
        self.seed('onsite-late', 'onsite-pool', 110, segment='ar')
        self.seed('onsite-late-2', 'onsite-pool', 111, segment='ar')
        self.seed('onsite-late-3', 'onsite-pool', 112, segment='ar')
        self.seed('remote-ok', 'remote-pool', 100)
        self.seed('remote-ok-2', 'remote-pool', 101)
        self.seed('remote-miss', 'remote-pool', 110)
        self.seed('remote-fresh', 'remote-pool', past + 5)

        self.invoke('feedback', {'receipt': 'onsite-ok', 'event': 'e1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})
        for index, receipt in enumerate(('remote-ok', 'remote-ok-2'), 1):
            self.invoke('feedback', {'receipt': receipt, 'event': f'r{index}', 'at': 101,
                                     'received': 102, 'label': 'attendance_confirmed'})

        # Just after every registration window closes, before the backfill cutoff.
        summary = self.invoke('read-feedback-summary',
                              {'scope': self.scope, 'epoch': 1, 'at': past + 50})
        totals = {row['key']: row for row in summary['totals']}
        self.assertEqual(totals['onsite-pool']['labeled'], 1)
        self.assertEqual(totals['onsite-pool']['overdue'], 3)
        self.assertEqual(totals['onsite-pool']['pending'], 0)
        self.assertEqual(totals['remote-pool']['labeled'], 2)
        self.assertEqual(totals['remote-pool']['overdue'], 1)
        self.assertEqual(totals['remote-pool']['pending'], 1)  # still inside window
        self.assertEqual(totals['onsite-pool']['closed'], 0)
        # Past the backfill cutoff the same three read as closed, still missed.
        closed = self.invoke('read-feedback-summary',
                             {'scope': self.scope, 'epoch': 1,
                              'at': 120 + 2 * strategy.WINDOW})
        pool = {row['key']: row for row in closed['totals']}
        self.assertEqual(pool['onsite-pool']['closed'], 3)
        self.assertEqual(pool['onsite-pool']['overdue'], 0)
        self.assertEqual(pool['onsite-pool']['attendance_rate'], 0.25)
        pool = {row['key']: row for row in closed['totals']}
        self.assertEqual(pool['onsite-pool']['closed'], 3)
        self.assertEqual(pool['onsite-pool']['overdue'], 0)
        self.assertEqual(pool['onsite-pool']['attendance_rate'], 0.25)

    def test_settlement_records_overdue_states_and_keeps_pending_out(self):
        self.seed('onsite-ok', 'onsite-pool', 100)
        for index in range(1, 4):
            self.seed(f'onsite-late-{index}', 'onsite-pool', 100 + index)
        boundary = 100 + strategy.WINDOW + 10
        self.seed('fresh', 'remote-pool', boundary - 5)
        self.invoke('feedback', {'receipt': 'onsite-ok', 'event': 'e1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})

        settled = self.invoke('settle-overdue-attendance',
                              {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1,
                               'at': boundary})
        self.assertEqual(settled['sessions'], 5)
        self.assertEqual(settled['inserted'], 5)
        self.assertEqual(settled['states']['overdue'], 3)
        self.assertEqual(settled['states']['labeled'], 1)
        self.assertEqual(settled['states']['pending'], 1)
        self.assertEqual(settled['items']['onsite-pool']['attendance_rate'], 0.25)

    def test_late_confirmations_land_in_batch_and_change_the_rate(self):
        self.seed('onsite-ok', 'onsite-pool', 100)
        for index in range(1, 4):
            self.seed(f'onsite-late-{index}', 'onsite-pool', 100 + index)
        boundary = 100 + strategy.WINDOW + 10
        self.seed('fresh', 'remote-pool', boundary - 5)
        self.invoke('feedback', {'receipt': 'onsite-ok', 'event': 'e1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})
        settled = self.invoke('settle-overdue-attendance',
                              {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1,
                               'at': boundary})
        self.assertEqual(settled['items']['onsite-pool']['attendance_rate'], 0.25)

        # Three confirmations for the same onsite batch arrive before the next
        # session starts; they must be recorded and change the current rate.
        for index in range(1, 4):
            self.invoke('feedback', {'receipt': f'onsite-late-{index}', 'event': f'late-{index}',
                                     'at': 101 + index, 'received': boundary + 100,
                                     'label': 'attendance_confirmed'})
        read = self.invoke('read-settlement-batch', {'batch': 'batch-a', 'at': boundary + 200})
        self.assertEqual(read['settled']['states']['overdue'], 3)
        self.assertEqual(read['current']['states']['labeled'], 4)
        self.assertEqual(read['current']['states']['overdue'], 0)
        self.assertEqual(len(read['late_confirmations']), 3)
        self.assertEqual({row['batch'] for row in read['late_confirmations']}, {'batch-a'})
        self.assertEqual(read['current']['items']['onsite-pool']['attendance_rate'], 1.0)

    def test_backfill_after_cutoff_stays_pending_or_closed_but_is_recorded(self):
        self.seed('late', 'onsite-pool', 100)
        self.invoke('settle-overdue-attendance',
                    {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        # Past the registration window but still before the backfill cutoff.
        read = self.invoke('read-settlement-batch', {'batch': 'batch-a', 'at': 5000})
        self.assertEqual(read['settled']['states']['overdue'], 1)
        self.assertEqual(read['current']['states']['overdue'], 1)
        with self.assertRaises(ServiceError) as raised:
            self.invoke('feedback', {'receipt': 'late', 'event': 'too-late', 'at': 101,
                                     'received': 100 + 2 * strategy.WINDOW,
                                     'label': 'attendance_confirmed'})
        self.assertEqual(raised.exception.code, 'ingest_closed')

    def test_replay_of_same_settlement_does_not_double_count(self):
        self.seed('onsite-ok', 'onsite-pool', 100)
        self.seed('onsite-late', 'onsite-pool', 101)
        self.invoke('feedback', {'receipt': 'onsite-ok', 'event': 'e1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})
        first = self.invoke('settle-overdue-attendance',
                            {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        second = self.invoke('settle-overdue-attendance',
                             {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        self.assertEqual(second['inserted'], 0)
        self.assertEqual(second['reused'], 2)
        self.assertEqual(second['items']['onsite-pool']['attendance_rate'],
                         first['items']['onsite-pool']['attendance_rate'])
        read = self.invoke('read-settlement-batch', {'batch': 'batch-a'})
        self.assertEqual(read['sessions'], 2)

    def test_settling_the_batch_against_another_batch_conflicts(self):
        self.seed('onsite-ok', 'onsite-pool', 100)
        self.invoke('settle-overdue-attendance',
                    {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        with self.assertRaises(ServiceError) as raised:
            self.invoke('settle-overdue-attendance',
                        {'batch': 'batch-b', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        self.assertEqual(raised.exception.code, 'settlement_changed')

    def test_existing_invitations_are_untouched_by_settlement(self):
        self.seed('onsite-ok', 'onsite-pool', 100)
        before = self.invoke('read-decision-receipt', {'receipt': 'onsite-ok'})
        self.invoke('settle-overdue-attendance',
                    {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1, 'at': 5000})
        after = self.invoke('read-decision-receipt', {'receipt': 'onsite-ok'})
        self.assertEqual(before, after)

    def test_operator_sees_next_choice_before_and_after_late_confirmations(self):
        window_end = 104 + strategy.WINDOW
        # French onsite: one confirmed, three past their window with no reply.
        self.seed('onsite-ok', 'onsite-pool', 100)
        for index in range(1, 4):
            self.seed(f'onsite-late-{index}', 'onsite-pool', 100 + index)
        # Video: two confirmed, one explicitly not confirmed.
        self.seed('video-ok', 'remote-pool', 100)
        self.seed('video-ok-2', 'remote-pool', 101)
        self.seed('video-miss', 'remote-pool', 102)
        self.invoke('feedback', {'receipt': 'onsite-ok', 'event': 'o1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})
        self.invoke('feedback', {'receipt': 'video-ok', 'event': 'v1', 'at': 101,
                                 'received': 102, 'label': 'attendance_confirmed'})
        self.invoke('feedback', {'receipt': 'video-ok-2', 'event': 'v2', 'at': 102,
                                 'received': 103, 'label': 'attendance_confirmed'})
        self.invoke('feedback', {'receipt': 'video-miss', 'event': 'v3', 'at': 103,
                                 'received': 104, 'label': 'not_confirmed'})
        for key, payload in ((self.base, {'confirmed_slots': 6, 'offline': False}),
                             (self.alternate, {'seats': 9, 'minutes_delayed': 2,
                                               'unconfirmed': 1, 'closed': False})):
            self.invoke('observe', {'scope': self.scope, 'key': key, 'generation': 1,
                                    'sequence': 2, 'schema': 1 if key == self.base else 2,
                                    'at': window_end - 2, 'payload': payload})
        next_session = {'scope': self.scope, 'at': window_end + 1, 'language': 'fr',
                        'modes': ['onsite', 'video'], 'from': 36000, 'until': 39600,
                        'people': 2, 'privacy': True}
        settled = self.invoke('settle-overdue-attendance',
                              {'batch': 'batch-a', 'scope': self.scope, 'epoch': 1,
                               'at': window_end, 'next': next_session})
        self.assertEqual(settled['items']['onsite-pool']['attendance_rate'], 0.25)
        self.assertEqual(settled['items']['remote-pool']['attendance_rate'], 0.66667)
        # Once overdue replies enter the rate, the onsite pool no longer leads.
        self.assertEqual(settled['next_selection']['selected'], 'remote-pool')

        # Three onsite confirmations arrive before the next session starts.
        for index in range(1, 4):
            self.invoke('feedback', {'receipt': f'onsite-late-{index}',
                                     'event': f'late-{index}', 'at': 101 + index,
                                     'received': window_end + 100,
                                     'label': 'attendance_confirmed'})
        # Refresh both rosters so the next-session preview has fresh inputs.
        for key, payload in ((self.base, {'confirmed_slots': 6, 'offline': False}),
                             (self.alternate, {'seats': 9, 'minutes_delayed': 2,
                                               'unconfirmed': 1, 'closed': False})):
            self.invoke('observe', {'scope': self.scope, 'key': key, 'generation': 1,
                                    'sequence': 3, 'schema': 1 if key == self.base else 2,
                                    'at': window_end + 250, 'payload': payload})
        later = {**next_session, 'at': window_end + 300}
        read = self.invoke('read-settlement-batch',
                           {'batch': 'batch-a', 'at': window_end + 200,
                            'next': later})
        self.assertEqual(len(read['late_confirmations']), 3)
        self.assertEqual(read['settled']['states']['overdue'], 3)
        self.assertEqual(read['current']['items']['onsite-pool']['attendance_rate'], 1.0)
        self.assertEqual(read['next_selection']['selected'], 'onsite-pool')

    def test_two_hundred_settlements_fit_the_operator_time_budget(self):
        for index in range(200):
            self.seed(f'session-{index}', 'onsite-pool' if index % 2 else 'remote-pool',
                      100 + index % 50)
        started = time.monotonic()
        settled = self.invoke('settle-overdue-attendance',
                              {'batch': 'bulk', 'scope': self.scope, 'epoch': 1,
                               'at': 5000})
        read = self.invoke('read-settlement-batch', {'batch': 'bulk', 'at': 5000})
        elapsed = time.monotonic() - started
        self.assertEqual(settled['sessions'], 200)
        self.assertEqual(read['sessions'], 200)
        self.assertLess(elapsed, 2.0)
