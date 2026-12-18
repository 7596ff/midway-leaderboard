from io import BytesIO
import bz2
import json
import sys
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import enrich as e
import midway as m

NOW=m.START+1200


def details(mid,parsed,pauses):
    return {'match_id':mid,'game_mode':19,'lobby_type':12,'duration':950,'radiant_win':True,
            'od_data':{'has_parsed':parsed},'pauses':pauses,
            'players':[{'hero_id':i,'player_slot':i} for i in (23,24,25,26)],
            'replay_url':f'http://replay123.valve.net/570/{mid}_1489.dem.bz2'}


def settings(**kw):
    return SimpleNamespace(**({'details':10,'parse_requests':4,'replays':0,'extractor':None,
                              'local_replays':None,'scratch':None}|kw))


class Fake:
    def __init__(self): self.posts=[];self.reads=[]
    def get(self,path):
        self.reads.append(path)
        mid=int(path.split('/')[-1]);return details(mid,mid==1,[])
    def request_parse(self,mid):
        self.posts.append(mid);return 'test-job'


class TestEnrich(unittest.TestCase):
    def test_pause_absence_is_distinct_from_zero(self):
        assert e.pause_seconds(details(1,False,[])) is None
        assert e.pause_seconds(details(1,True,None)) is None
        assert e.pause_seconds(details(1,True,[]))==0
        assert e.pause_seconds(details(1,True,[{'time':10,'duration':15},{'time':20,'duration':35}]))==50
        assert e.pause_seconds(details(1,True,[{'duration':-1}])) is None
        assert e.pause_seconds(details(1,True,[{'duration':True}])) is None

    def test_replay_origin_and_size(self):
        url=details(11,True,[])['replay_url']
        assert e.valve_url(url,11)==url
        for invalid in (url.replace('valve.net','localhost'),url+'?another=1',
                        url.replace('http:','file:'),url.replace('.valve.net/','.valve.net:80/'),
                        url.replace('11_','12_')):
            self.assertIsNone(e.valve_url(invalid,11))
        out=BytesIO();e.copy_limited(BytesIO(b'abc'),out,3);assert out.getvalue()==b'abc'
        with self.assertRaises(ValueError):e.copy_limited(BytesIO(b'abcd'),out,3)
        with self.assertRaises(ValueError):e.copy_limited(BytesIO(),out,3)

    def test_replay_compression_detection(self):
        with TemporaryDirectory() as d:
            p=Path(d);source=p/'download.bz2'
            replay=b'PBDEMS2\0fake replay'
            source.write_bytes(bz2.compress(replay));out=p/'bz.dem'
            e.unpack_replay(source,out);assert out.read_bytes()==replay
            zstd=shutil.which('zstd')
            if zstd:
                source.write_bytes(subprocess.run([zstd,'-q','-c'],input=replay,capture_output=True,check=True).stdout)
                out=p/'zs.dem';e.unpack_replay(source,out);assert out.read_bytes()==replay
            source.write_bytes(b'invalid')
            with self.assertRaises(ValueError):e.unpack_replay(source,p/'invalid.dem')

    def test_difficulty_result_validation(self):
        assert e.difficulty_result(b'{"difficulty":3}')==('3',None)
        assert e.difficulty_result(b'{"difficulty":"insanity","insanity_level":6}')==('insanity',6)
        for raw in (b'{"difficulty":true}',b'{"difficulty":6}',b'{"difficulty":1,"insanity_level":3}'):
            with self.assertRaises(ValueError):e.difficulty_result(raw)

    def test_budget_then_resume_without_submitting_twice(self):
        fake=Fake()
        with TemporaryDirectory() as d, m.archive(Path(d)) as db:
            top=[(1,950),(2,950),(3,950)]
            def enrich(now,args=settings()):
                e.enrich_top(Path(d),db,fake,top,m.cache_match_details,m.Quota,args,now)
            enrich(NOW,settings(details=2,parse_requests=1));assert fake.posts==[2]
            enrich(NOW+10);assert fake.posts==[2,3]
            enrich(NOW+4000);assert fake.posts==[2,3]
            rows=db.execute('SELECT id,pause_seconds,parse_state,parse_job FROM enrichment ORDER BY id').fetchall()
            assert rows==[(1,0,None,None),(2,None,'submitted','test-job'),(3,None,'submitted','test-job')]
            with db:m.save_rows(db,[[1,m.START,950,True,[23,24,25,26]]])
            m.atomic(Path(d)/'heroes.json',{})
            m.make_snapshot(Path(d),db,published_at='unchanged')
            snap=json.loads((Path(d)/'matches.json').read_text())
            assert snap['updated_at']=='unchanged' and snap['matches'][0]['pause_seconds']==0
            assert 'replay_url' not in snap['matches'][0] and 'parse_job' not in snap['matches'][0]

    def test_extractor_checks_requested_match_id(self):
        with TemporaryDirectory() as d:
            p=Path(d); replay=p/'45.dem';replay.write_bytes(b'fixture')
            executable=p/'extractor'
            executable.write_text(f"#!{sys.executable}\n" + 'import sys\nassert sys.argv[1:3] == ["--match-id", "45"]\nassert sys.argv[3].endswith("/45.dem")\nprint(\'{"difficulty":3,"insanity_level":null}\')\n')
            executable.chmod(0o700)
            assert e.run_extractor(executable,45,replay,p)==('3',None)

    def test_replay_fills_missing_pause_without_touching_known_difficulty(self):
        from unittest.mock import patch
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            p=Path(d); executable=p/'extractor';executable.touch(mode=0o700)
            for mid in (1,2):
                (p/f'{mid}.dem').write_bytes(b'fixture')
                m.cache_match_details(db,mid,950,details(mid,True,[] if mid==2 else None),NOW)
            with db:
                db.execute("UPDATE enrichment SET difficulty='3',extract_key='prior'")
                m.save_rows(db,[[mid,m.START,950,True,[23,24,25,26]] for mid in (1,2)])
            args=settings(details=0,replays=2,extractor=executable,local_replays=p,replay_pauses=True)
            with patch.object(e,'run_extractor',return_value=('1',None,6)) as extract:
                for now in (NOW,NOW+60):
                    e.enrich_top(p,db,Fake(),[(1,950),(2,950)],m.cache_match_details,m.Quota,args,now)
                extract.assert_called_once()
                assert extract.call_args.args[1]==1 and extract.call_args.kwargs=={'pauses':True}
            assert db.execute('SELECT id,seconds FROM replay_pause').fetchall()==[(1,6)]
            m.atomic(p/'heroes.json',{})
            m.make_snapshot(p,db)
            rows=json.loads((p/'matches.json').read_text())['matches']
            assert [(r['difficulty'],r['pause_seconds']) for r in rows]==[(3,6),(3,0)]
            m.cache_match_details(db,1,950,details(1,True,[]),NOW+120)
            m.make_snapshot(p,db)
            rows=json.loads((p/'matches.json').read_text())['matches']
            assert [r['pause_seconds'] for r in rows]==[0,0]
            assert e.replay_pause_result(b'{"pause_seconds":0}')==0
            assert e.replay_pause_result(b'{"pause_seconds":null}') is None
            with self.assertRaises(ValueError):e.replay_pause_result(b'{"pause_seconds":true}')

    def test_quota_defers_a_rejected_submission(self):
        class Limited(Fake):
            def request_parse(self,mid):
                self.posts.append(mid);raise m.Quota('test throttle')
        fake=Limited()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            for t in (NOW,NOW+30,NOW+70):
                e.enrich_top(Path(d),db,fake,[(2,950)],m.cache_match_details,m.Quota,settings(),t)
            assert fake.posts==[2,2]
            assert db.execute('SELECT parse_state,request_after FROM enrichment').fetchone()==(None,0)
            assert db.execute('SELECT attempts,next_at FROM parse_retry').fetchone()==(0,NOW+130)

    def test_queue_pending_never_duplicates_and_expired_is_retried_only_three_times(self):
        class Delayed(Fake):
            def __init__(self):
                super().__init__(); self.pending=False; self.status=[]
            def get(self,path):
                self.reads.append(path); return details(2,False,None)|{'replay_url':None}
            def request_parse(self,mid):
                self.posts.append(mid); return str(len(self.posts))
            def parse_job_pending(self,job):
                self.status.append(job); return self.pending
        fake=Delayed()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            def check(t):e.enrich_top(Path(d),db,fake,[(2,950)],m.cache_match_details,m.Quota,settings(),NOW+t)
            check(0);check(60)
            assert fake.posts==[2] and not fake.status
            fake.pending=True;check(121)
            assert fake.posts==[2] and fake.status==['1']
            fake.pending=False;check(200);check(241);check(800);check(841);check(5000)
            assert fake.posts==[2,2,2] and fake.status==['1','1','2']
            assert db.execute('SELECT attempts FROM parse_retry').fetchone()==(3,)

    def test_completed_match_is_consumed_before_any_queue_retry(self):
        class Completed(Fake):
            def get(self,path):
                return details(2,bool(self.posts),[] if self.posts else None)|{'replay_url':None}
        fake=Completed()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            for t in (NOW,NOW+120,NOW+240):
                e.enrich_top(Path(d),db,fake,[(2,950)],m.cache_match_details,m.Quota,settings(),t)
            assert fake.posts==[2]
            assert db.execute('SELECT pause_seconds FROM enrichment WHERE id=2').fetchone()==(0,)

    def test_missing_replay_backs_off_and_stops_at_three_attempts(self):
        from unittest.mock import patch
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            p=Path(d); executable=p/'extractor';executable.touch(mode=0o700)
            m.cache_match_details(db,2,950,details(2,True,[]),NOW)
            args=settings(details=0,parse_requests=0,replays=1,extractor=executable)
            with patch.object(e,'download',side_effect=FileNotFoundError) as download:
                for t,count in [(0,1),(60,1),(120,2),(600,2),(720,3),(86401,3)]:
                    e.enrich_top(p,db,Fake(),[(2,950)],m.cache_match_details,m.Quota,args,NOW+t)
                    assert download.call_count==count
            with patch.object(e,'download',side_effect=FileNotFoundError) as download:
                m.cache_match_details(db,2,950,details(2,True,[])|{'replay_url':'http://replay123.valve.net/570/2_1618.dem.bz2'},NOW+86401)
                e.enrich_top(p,db,Fake(),[(2,950)],m.cache_match_details,m.Quota,args,NOW+86401)
                download.assert_called_once()
                assert db.execute('SELECT attempts FROM replay_retry').fetchone()==(1,)

    def test_rejected_and_parsed_without_replay_do_not_spend_detail_quota(self):
        fake=Fake()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with db:
                db.executemany('INSERT INTO enrichment(id,od_parsed,parse_state) VALUES(?,?,?)',
                               [(1,0,'rejected'),(2,1,None)])
            e.enrich_top(Path(d),db,fake,[(1,950),(2,951)],m.cache_match_details,m.Quota,settings(),NOW)
            assert fake.reads==[] and fake.posts==[]

    def test_unvisited_candidates_get_budget_ahead_of_due_repolls(self):
        fake=Fake()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with db:
                db.executemany('INSERT INTO enrichment(id,od_parsed,lookup_after) VALUES(?,0,?)',
                               [(mid,NOW-1) for mid in range(1,20)])
            args=settings(details=2,parse_requests=0)
            e.enrich_top(Path(d),db,fake,[(mid,950) for mid in range(1,25)],m.cache_match_details,m.Quota,args,NOW)
            assert fake.reads==['matches/20','matches/21']
            assert db.execute('SELECT lookup_after FROM enrichment WHERE id=20').fetchone()==(NOW+e.DAY,)

    def test_due_active_receipts_get_a_slice_without_starving_new_candidates(self):
        fake=Fake()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            with db:
                db.executemany("INSERT INTO enrichment(id,od_parsed,lookup_after,parse_state,request_after) VALUES(?,0,?,'submitted',?)",
                               [(mid,NOW-1,NOW-300) for mid in (1,2,3)])
            e.enrich_top(Path(d),db,fake,[(mid,950) for mid in range(1,9)],m.cache_match_details,m.Quota,
                         settings(details=3,parse_requests=0),NOW)
            assert fake.reads==['matches/1','matches/2','matches/4']
            assert db.execute('SELECT od_parsed FROM enrichment WHERE id=1').fetchone()==(1,)

    def test_missing_and_invalid_details_do_not_poll_every_half_hour(self):
        from email.message import Message
        from urllib.error import HTTPError
        class Broken(Fake):
            def get(self,path):
                self.reads.append(path)
                if path.endswith('/1'):raise HTTPError('https://api.opendota.com',404,'missing',Message(),None)
                if path.endswith('/2'):return {}
                raise TimeoutError()
        fake=Broken()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            top=[(mid,950) for mid in (1,2,3)]
            for t in (NOW,NOW+1801):
                e.enrich_top(Path(d),db,fake,top,m.cache_match_details,m.Quota,settings(parse_requests=0),t)
            assert fake.reads==['matches/1','matches/2','matches/3','matches/3']
            assert db.execute('SELECT lookup_after FROM enrichment WHERE id=1').fetchone()==(NOW+e.DAY,)

    def test_archive_lock_is_nonblocking(self):
        with TemporaryDirectory() as d,m.archive(Path(d)):
            with self.assertRaises(m.ArchiveBusy),m.archive(Path(d)):
                self.fail('second writer got the archive lock')

    def test_ambiguous_delivery_never_reposts(self):
        class Ambiguous(Fake):
            def request_parse(self,mid):
                self.posts.append(mid);raise TimeoutError
        fake=Ambiguous()
        with TemporaryDirectory() as d,m.archive(Path(d)) as db:
            for t in (NOW,NOW+4000):
                e.enrich_top(Path(d),db,fake,[(2,950)],m.cache_match_details,m.Quota,settings(),t)
            assert fake.posts==[2]
            assert db.execute('SELECT parse_state FROM enrichment').fetchone()==('attempted',)


if __name__=='__main__': unittest.main()
