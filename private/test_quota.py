from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from email.message import Message
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock,patch
from urllib.error import HTTPError

import midway as m
from quota import Ledger, Quota, SCHEMA, DAY, HOUR, LIMITS


class Clock:
    now=20000*DAY+2*HOUR+120
    def __call__(self):return self.now


class Response(BytesIO):
    status=200
    def __init__(self,body=b'{}',headers=None):
        super().__init__(body)
        self.headers=headers or Message()


def denial(daily=None,retry=5):
    headers=Message();headers['Retry-After']=str(retry)
    if daily is not None:headers['X-Rate-Limit-Remaining-Day']=str(daily)
    return HTTPError('https://api.opendota.com/api/explorer',429,'limited',headers,None)


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'quota.db'
        self.clock=Clock();self.db=sqlite3.connect(self.path);self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.gate=Ledger(self.db,self.clock);self.gate.initialize()

    def next_day(self):
        self.clock.now+=DAY

    def spend(self,lane,cost=10):
        return self.gate.debit(lane,'explorer' if lane!='parse' else 'parse' if cost==10 else 'detail',cost)

    def test_migration_standings_only_then_no_rollover_burst(self):
        with self.assertRaisesRegex(Quota,'First quota day'):self.spend('archive')
        self.spend('standings')
        self.clock.now=(self.clock.now//DAY+1)*DAY-15
        with self.assertRaisesRegex(Quota,'rollover'):self.spend('standings')
        self.clock.now+=45
        with self.assertRaisesRegex(Quota,'rollover'):self.spend('standings')
        self.clock.now+=31
        self.spend('standings');self.spend('parse');self.spend('archive')

    def test_crash_never_refunds_and_rollover_uses_new_slot(self):
        self.spend('standings');self.spend('standings')
        with closing(sqlite3.connect(self.path)) as reopened:
            gate=Ledger(reopened,self.clock);gate.initialize()
            with self.assertRaisesRegex(Quota,'slot'):gate.debit('standings','explorer',10)
            assert reopened.execute('SELECT status,units FROM od_requests').fetchall()==[(None,10),(None,10)]
            self.clock.now+=HOUR
            gate.debit('standings','explorer',10)

    def test_rolling_minute_protects_standings_across_wall_clock_boundary(self):
        self.next_day();self.clock.now+=59
        for _ in range(3):self.spend('archive')
        self.clock.now+=2
        with self.assertRaisesRegex(Quota,'minute'):self.spend('parse')
        self.spend('standings');self.spend('standings')
        self.clock.now+=60
        self.spend('archive')

    def test_provider_observation_only_lowers_same_day_balance(self):
        self.next_day();first=self.spend('standings');self.gate.observe(first,200,445,50)
        second=self.spend('standings');self.gate.observe(second,200,2800,60)
        self.clock.now+=60
        self.spend('parse')  # 435 - 10 >= 420 reserved
        with self.assertRaisesRegex(Quota,'reserved'):self.spend('parse')
        self.next_day();self.spend('archive')

    def test_clock_rollback_fails_closed(self):
        self.spend('standings');self.clock.now-=3
        with self.assertRaisesRegex(Quota,'backwards'):self.spend('standings')

    def test_parallel_debits_cannot_overspend_slot(self):
        def spend(_):
            with closing(sqlite3.connect(self.path,timeout=4)) as db:
                try: Ledger(db,self.clock).debit('standings','explorer',10)
                except Quota:return False
                return True
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert sum(pool.map(spend,range(20)))==2
        assert self.db.execute('SELECT SUM(units) FROM od_requests').fetchone()==(20,)

    def test_all_lanes_maxed_still_keep_last_hourly_slot(self):
        self.next_day();self.clock.now=self.clock.now//DAY*DAY+120
        for hour in range(24):
            now=self.clock.now
            for _ in range(2):self.spend('standings')
            for i in range(6):
                self.clock.now=now+180+i*60
                self.spend('archive')
            self.spend('parse');self.spend('parse')
            self.clock.now=now+HOUR
        assert dict(self.db.execute('SELECT lane,SUM(units) FROM od_requests GROUP BY lane'))==LIMITS
        self.clock.now-=200
        for lane in LIMITS:
            with self.assertRaises(Quota):self.spend(lane)

    def test_daily_429_blocks_all_lanes_and_is_auditable(self):
        self.next_day();api=m.OpenDota(self.gate,'standings');api.opener=Mock()
        api.opener.open.side_effect=denial(-10)
        with self.assertRaisesRegex(Quota,'daily quota'):api.rows('SELECT 1')
        with self.assertRaisesRegex(Quota,'Shared'):self.spend('archive')
        assert self.db.execute('SELECT status,units,remaining_day FROM od_requests').fetchall()==[(429,10,-10)]
        self.next_day();self.spend('standings')

    def test_standings_retry_pays_twice_optional_never_retries(self):
        self.next_day();api=m.OpenDota(self.gate,'standings');api.opener=Mock()
        api.opener.open.side_effect=[denial(),Response(b'{"rows":[]}')]
        def sleep(seconds):self.clock.now+=seconds
        with patch.object(m.time,'sleep',side_effect=sleep):assert api.rows('SELECT 1')==[]
        assert self.db.execute('SELECT units,status FROM od_requests').fetchall()==[(10,429),(10,200)]
        opt=m.OpenDota(self.gate,'archive');opt.opener=Mock();opt.opener.open.side_effect=denial()
        with self.assertRaises(Quota):opt.rows('SELECT 1')
        opt.opener.open.assert_called_once()

    def test_parse_post_and_detail_charge_their_actual_cost(self):
        self.next_day();api=m.OpenDota(self.gate,'parse');api.opener=Mock()
        api.opener.open.side_effect=[Response(),Response(b'{"job":{"jobId":"43"}}')]
        assert api.get('matches/42')=={} and api.request_parse(42)=='43'
        assert self.db.execute('SELECT lane,kind,units FROM od_requests').fetchall()==[('parse','detail',1),('parse','parse',10)]
        with self.assertRaises(RuntimeError):m.OpenDota().get('matches/42')
        with self.assertRaises(ValueError):api.get('publicMatches')

    def test_bad_response_and_timeout_stay_debited(self):
        self.next_day();api=m.OpenDota(self.gate,'parse');api.opener=Mock()
        api.opener.open.side_effect=[Response(b'bad json'),TimeoutError()]
        with self.assertRaises(ValueError):api.get('matches/1')
        with self.assertRaises(TimeoutError):api.get('matches/2')
        assert self.db.execute('SELECT units,status FROM od_requests ORDER BY id').fetchall()==[(1,200),(1,None)]

    def test_provider_backoff_longer_than_minute_is_not_a_retry(self):
        self.next_day();api=m.OpenDota(self.gate,'standings');api.opener=Mock()
        api.opener.open.side_effect=denial(900,180)
        with self.assertRaisesRegex(Quota,'shared rate limit'):api.rows('SELECT 1')
        api.opener.open.assert_called_once()
        self.clock.now+=179
        with self.assertRaisesRegex(Quota,'Shared'):self.spend('standings')
        self.clock.now+=2
        self.spend('standings')

    def test_bad_retry_after_cannot_disable_standings_until_next_year(self):
        self.next_day();mid=self.spend('parse')
        self.gate.observe(mid,429,retry_after=10**9)
        self.clock.now+=301
        self.spend('standings')
        with self.assertRaisesRegex(Quota,'optional'):self.spend('archive')
        self.next_day();self.spend('archive')

    def test_provider_minute_header_cannot_refund_headroom(self):
        self.next_day();mid=self.spend('standings')
        self.gate.observe(mid,200,2990,22)
        with self.assertRaisesRegex(Quota,'minute balance'):self.spend('archive')
        mid=self.spend('standings');self.gate.observe(mid,200,2999,60)
        with self.assertRaisesRegex(Quota,'minute balance'):self.spend('archive')
        self.clock.now+=60;self.spend('archive')

    def test_tiny_clock_step_does_not_refill_or_skip_the_slot(self):
        self.spend('standings');self.clock.now-=1;self.spend('standings')
        stamps=self.db.execute('SELECT sent_at FROM od_requests ORDER BY id').fetchall()
        assert stamps[0]==stamps[1]
        with self.assertRaisesRegex(Quota,'slot'):self.spend('standings')

    def test_raw_archive_cannot_spend_scarce_provider_balance_before_parse(self):
        self.next_day();mid=self.spend('standings')
        self.gate.observe(mid,200,700,50)
        with self.assertRaisesRegex(Quota,'higher-priority'):self.spend('archive')
        self.spend('parse')
        self.spend('standings')
