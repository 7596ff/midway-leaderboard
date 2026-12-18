import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import midway as m


class Fake:
    def __init__(self,pages): self.pages=iter(pages)
    def page(self,*args): return next(self.pages)


class MidwayTest(unittest.TestCase):
    def test_resume_and_archive_results(self):
        lo=m.START; old=m.PAGE; m.PAGE=2; self.addCleanup(setattr,m,'PAGE',old)
        with TemporaryDirectory() as d, m.archive(Path(d)) as db:
            a=[[11,lo,0,False,[]],[12,lo,901,True,[35]],[13,lo+1,800,True,[113]]]
            assert m.page_into_window(db,Fake([a[:2]]),lo)==(2,False)
            assert db.execute('SELECT last_t,last_id,done FROM windows').fetchone()==(lo,12,0)
            with self.assertRaises(ValueError): m.page_into_window(db,Fake([a[:1]]),lo)
            assert m.page_into_window(db,Fake([a[2:]]),lo)==(1,True)
            assert db.execute(f'SELECT id FROM matches WHERE {m.ARCHIVE_FILTER}').fetchall()==[(12,)]
            assert m.page_into_window(db,Fake([]),lo)==(0,True)

    def test_tier_rankings_extend_beyond_overall_and_do_not_publish_unknowns(self):
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            p=Path(d);m.atomic(p/'heroes.json',{})
            with db:
                m.save_rows(db,[[mid,m.START,1000+(mid//2),True,[35,36,37,38]] for mid in range(1,205)]
                            +[[205,m.START,920,False,[35,36,37,38]], [206,m.START,901,True,[35,36,37,38]]])
                db.executemany('INSERT INTO enrichment(id,difficulty,pause_seconds) VALUES(?,?,?)',
                    [(mid,'1' if mid<=100 else '4',0) for mid in range(1,204)] + [(205,'4',0),(206,None,None)])
            m.make_snapshot(p,db,scan_limit=200)
            payload=json.loads((p/'matches.json').read_text())
            assert len(payload['matches'])==100 and payload['matches'][0]['match_id']==206
            assert [r['match_id'] for r in payload['difficulties']['4']]==list(range(101,201))
            assert len(payload['difficulties']['1'])==100 and payload['difficulties']['insanity']==[]
            assert payload['difficulty_scan']=={'candidates':200,'classified':199,'limit':200}
            assert all(set(r)=={'match_id','duration','start_time','players','pause_seconds','difficulty','insanity_level'}
                       for rows in payload['difficulties'].values() for r in rows)

    def test_scan_stops_at_the_slowest_filled_tier_without_skipping_faster_unknowns(self):
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with db:m.save_rows(db,[[mid,m.START,1000+mid,True,[]] for mid in range(1,20)])
            buckets={tier:[(13,m.START,1013,'[]')]*100 for tier in m.DIFFICULTIES}
            assert [mid for mid,_ in m.scan_candidates(db,buckets,100)]==list(range(1,14))
            buckets['insanity'].pop()
            assert [mid for mid,_ in m.scan_candidates(db,buckets,8)]==list(range(1,9))

    def test_open_gap_does_not_hold_current_standings_back(self):
        t=m.START;now=t+15*m.HOUR
        class Provider:
            calls=[]
            fail=False
            def leaders(self,lo,hi):
                self.calls.append((lo,hi))
                if self.fail:raise m.Quota('test quota')
                return [dict(zip(m.COLUMNS.split(','),[len(self.calls),hi-1,950,True,[35,36,37,38]]))]
        api=Provider()
        with TemporaryDirectory() as d:
            p=Path(d)
            with m.archive(p) as db:
                with db:db.executemany('INSERT INTO windows VALUES(?,?,0,1)',[(t,t),(t+2*m.HOUR,t+2*m.HOUR)])
                assert m.archive_edge(db,t)==t+m.HOUR
                assert m.choose_window(db,t+2*m.HOUR,t+3*m.HOUR) is None
                assert m.poll_standings(db,api,t,now)
                assert m.enrich.blocked_until(db,'latest_poll_through')==now
                assert not m.enrich.blocked_until(db,'standings_through')
                api.fail=True
                with self.assertRaises(m.Quota):m.poll_gap(db,api,t,now)
            with m.archive(p) as db:
                assert m.enrich.blocked_until(db,'latest_poll_through')==now
                assert not m.enrich.blocked_until(db,'standings_through')
                api.fail=False
                assert not m.poll_standings(db,api,t,now)
                assert m.poll_gap(db,api,t,now)
                assert m.enrich.blocked_until(db,'standings_through')==t+3*m.HOUR
                assert api.calls==[(t+12*m.HOUR,now),(t,t+3*m.HOUR),(t,t+3*m.HOUR)]
                assert db.execute('SELECT count(*) FROM matches').fetchone()==(2,)

    def test_successfully_polled_gap_connects_to_recent_window(self):
        t=m.START;now=t+5*m.HOUR
        class Provider:
            def leaders(self,lo,hi):return []
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with db:db.execute('INSERT INTO windows VALUES(?,?,0,1)',(t,t))
            assert m.poll_standings(db,Provider(),t,now)
            assert m.poll_gap(db,Provider(),t,now)
            assert m.enrich.blocked_until(db,'standings_through')==now

    def test_malformed_recent_result_moves_neither_cursor(self):
        from unittest.mock import Mock
        t=m.START;api=Mock();api.leaders.return_value=[{'start_time':t+5*m.HOUR}]
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with self.assertRaises(ValueError):m.poll_standings(db,api,t,t+5*m.HOUR)
            assert not m.enrich.blocked_until(db,'latest_poll_through')
            assert not m.enrich.blocked_until(db,'standings_through')

    def test_failed_poll_leaves_existing_snapshot_and_checkpoints_intact(self):
        from types import SimpleNamespace
        from unittest.mock import Mock,patch
        t=m.START+5*m.HOUR+120
        api=Mock();api.leaders.side_effect=m.Quota('provider hurts')
        with TemporaryDirectory() as d:
            p=Path(d);m.atomic(p/'matches.json',{'updated_at':'existing'})
            with patch.object(m.time,'time',return_value=t),patch.object(m,'OpenDota',return_value=api):
                m.sync(p,SimpleNamespace(action='collect',scan_limit=1000))
            assert json.loads((p/'matches.json').read_text())=={'updated_at':'existing'}
            with m.archive(p) as db:
                assert not m.enrich.blocked_until(db,'latest_poll_through')
                assert not m.enrich.blocked_until(db,'standings_through')

    def test_enrichment_is_not_blocked_by_raw_backlog(self):
        from types import SimpleNamespace
        from unittest.mock import Mock,patch
        t=m.START+5*m.HOUR+120
        api=Mock()
        with TemporaryDirectory() as d:
            p=Path(d);m.atomic(p/'heroes.json',{})
            with m.archive(p) as db:
                with db:db.execute("INSERT INTO settings VALUES('anchor',?)",(m.START,))
                assert m.archive_edge(db,m.START)<m.archive_through(t)
            with patch.object(m.time,'time',return_value=t),patch.object(m,'OpenDota',return_value=api) as transport,patch.object(m.enrich,'enrich_top',return_value=False) as enrich:
                m.sync(p,SimpleNamespace(action='enrich',scan_limit=1000))
            assert transport.call_args.args[1]=='parse'
            enrich.assert_called_once()

    def test_committed_poll_is_published_even_if_the_next_poll_fails(self):
        from types import SimpleNamespace
        from unittest.mock import Mock,patch
        t=m.START+5*m.HOUR+120
        api=Mock();api.leaders.side_effect=m.Quota('upstream unavailable')
        with TemporaryDirectory() as d:
            p=Path(d);m.atomic(p/'matches.json',{'updated_at':m.iso(t-2*m.HOUR)})
            with m.archive(p) as db:
                with db:
                    m.save_rows(db,[[42,t-m.HOUR,950,True,[35]]])
                    db.execute("INSERT INTO settings VALUES('latest_poll_through',?)",(t-m.HOUR,))
            with patch.object(m.time,'time',return_value=t),patch.object(m,'OpenDota',return_value=api):
                m.sync(p,SimpleNamespace(action='collect',scan_limit=1000))
            payload=json.loads((p/'matches.json').read_text())
            assert payload['updated_at']==m.iso(t-m.HOUR)
            assert payload['matches'][0]['match_id']==42

    def test_only_waiting_writer_recovers_a_busy_handoff(self):
        from threading import Event
        with TemporaryDirectory() as d:
            p=Path(d);entered=Event();released=Event()
            def optional_worker():
                with m.archive(p):
                    entered.set();released.wait(timeout=2)
            t=Thread(target=optional_worker);t.start()
            assert entered.wait(timeout=2)
            try:
                with self.assertRaises(m.ArchiveBusy),m.archive(p):pass
                from threading import Timer
                Timer(0.05,released.set).start()
                with m.archive(p,wait=1) as db:assert db.execute('SELECT 1').fetchone()==(1,)
            finally:
                released.set();t.join(timeout=2)

    def test_invalid_page_envelope_is_not_an_empty_hour(self):
        from unittest.mock import Mock
        api=m.OpenDota();api.rows=Mock(return_value=[{'batch':False}])
        with self.assertRaises(ValueError):api.page(m.START,m.START+m.HOUR,m.START-1,0)
        api.rows.return_value=[{'batch':None}]
        assert api.page(m.START,m.START+m.HOUR,m.START-1,0)==[]

    def test_snapshot_fallback_and_single_endpoint(self):
        with TemporaryDirectory() as d, m.archive(Path(d)) as db:
            p=Path(d); m.atomic(p/'heroes.json',{'35':{'localized_name':'Sniper'}})
            with db: m.save_rows(db,[[1,m.START,920,True,[35]]])
            m.make_snapshot(p,db)
            with m.HTTPServer(('127.0.0.1',0),m.handler(p)) as server:
                t=Thread(target=server.serve_forever);t.start()
                try:
                    base=f'http://127.0.0.1:{server.server_port}'
                    with urlopen(Request(base+'/matches.json',headers={'Origin':'https://7596ff.github.io'})) as response:
                        self.assertEqual(response.headers['Access-Control-Allow-Origin'],'*')
                        self.assertEqual(response.headers['Cache-Control'],'public, max-age=60')
                        self.assertIsNone(response.headers.get('Set-Cookie'))
                        result=json.load(response)
                    assert result['partial'] and result['coverage_through'] is None
                    assert result['matches'][0]['players'][0]['hero']=='Sniper'
                    for forbidden in ('/archive.sqlite3','/','/matches.json?anything','/../matches.json'):
                        with self.assertRaises(HTTPError) as e: urlopen(base+forbidden)
                        assert e.exception.code==404
                        e.exception.close()
                finally: server.shutdown();t.join()


if __name__=='__main__': unittest.main()
