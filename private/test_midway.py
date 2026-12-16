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
            m.make_snapshot(p,db,Fake([]),0,scan_limit=200)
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

    def test_backfill_quota_never_discards_recent_wins(self):
        from unittest.mock import patch
        now=m.START+4*m.HOUR
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            p=Path(d); m.atomic(p/'heroes.json',{})
            class QuotaBackfill:
                daily_reserve=0
                def leaders(self,*_):
                    self.assert_budget()
                    return [dict(zip(m.COLUMNS.split(','),[11,now-600,960,True,[35,36,37,38]]))]
                def assert_budget(self): assert self.daily_reserve==0
                def page(self,*_):
                    assert self.daily_reserve==m.REFRESH_RESERVE
                    raise m.Quota('Backfill reserve')
            api=QuotaBackfill()
            with patch.object(m.time,'time',return_value=now):
                assert m.collect_recent_then_backfill(db,api,8,now)
                m.make_snapshot(p,db,api,0)
            data=json.loads((p/'matches.json').read_text())
            assert data['matches'][0]['match_id']==11 and data['updated_at']==m.iso(now)
            assert db.execute('SELECT count(*) FROM windows').fetchone()==(0,)

    def test_daily_quota_waits_for_utc_reset_without_replacing_snapshot(self):
        from email.message import Message
        from types import SimpleNamespace
        from unittest.mock import Mock,patch
        now=m.START+21*m.HOUR
        headers=Message();headers['X-Rate-Limit-Remaining-Day']='-10'
        api=m.OpenDota();api.opener=Mock()
        api.opener.open.side_effect=HTTPError('https://api.opendota.com/api/explorer',429,'limited',headers,None)
        with TemporaryDirectory() as d,patch.object(m.time,'time',return_value=now),patch.object(m,'OpenDota',return_value=api):
            p=Path(d);m.atomic(p/'heroes.json',{});m.atomic(p/'matches.json',{'updated_at':'existing'})
            args=SimpleNamespace(action='collect',pages=8,details=0,scan_limit=1000)
            m.sync(p,args);m.sync(p,args)
            api.opener.open.assert_called_once()
            assert json.loads((p/'matches.json').read_text())=={'updated_at':'existing'}
            with m.archive(p) as db:
                assert m.enrich.blocked_until(db,'opendota_daily_after')==m.START+86400

    def test_snapshot_fallback_and_single_endpoint(self):
        with TemporaryDirectory() as d, m.archive(Path(d)) as db:
            p=Path(d); m.atomic(p/'heroes.json',{'35':{'localized_name':'Sniper'}})
            with db: m.save_rows(db,[[1,m.START,920,True,[35]]])
            m.make_snapshot(p,db,Fake([]),0)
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
