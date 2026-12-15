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
