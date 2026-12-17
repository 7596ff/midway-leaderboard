#!/usr/bin/env python3
'''Private OpenDota archive. Only a minimal leaderboard snapshot leaves it.'''
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer, HTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

import enrich

START = int(datetime(2026, 12, 3, tzinfo=timezone.utc).timestamp())
HOUR = 3600
PAGE = 20000
API = 'https://api.opendota.com/api/'
EVENT = 'game_mode=19 AND lobby_type=12'
COLUMNS = 'match_id,start_time,duration,radiant_win,radiant_team'
ARCHIVE_FILTER = 'won=1 AND duration>900'
DIFFICULTIES = ('1','2','3','4','5','insanity')
LEADERBOARD_SIZE = 100
TIER_SCAN_LIMIT = 1000
# One 10-unit Explorer request per hourly standings refresh.
REFRESH_RESERVE = 24 * 10
ARCHIVE_DAILY_BUDGET = 1800  # Archive only; one Explorer request costs 10.
ARCHIVE_GRACE = 2 * HOUR
STANDINGS_OVERLAP = HOUR
STANDINGS_STEP = 2 * HOUR


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='seconds') if t is not None else None


def atomic(path, data):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
            f.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


class Quota(Exception):
    def __init__(self,message,retry_in=60,*,daily=False):
        super().__init__(message)
        self.retry_in=retry_in
        self.daily=daily


class ArchiveBusy(Exception):
    pass


def limit_header(value):
    return int(value) if value and re.fullmatch(r'-?[0-9]{1,10}',value) else None


class OpenDota:
    def __init__(self, *, daily_reserve=0):
        self.daily_reserve = daily_reserve
        self.remaining_day = None
        self.remaining = None
        self.minute = None
        self.opener = build_opener(enrich.NoRedirect())
        self.before_request = None

    def get(self, path, *, explorer=False, method='GET'):
        now = int(time.time()) // 60
        if now != self.minute:
            self.remaining = None
        cost=10 if explorer or method=='POST' else 1
        if self.daily_reserve and self.remaining_day is not None and self.remaining_day-cost<self.daily_reserve:
            raise Quota('Leaving OpenDota daily quota for the archive',1800)
        if self.remaining is not None and self.remaining < cost:
            if not explorer:
                raise Quota('OpenDota minute budget exhausted',61-int(time.time())%60)
            time.sleep(61 - time.time() % 60)
        self.minute = int(time.time()) // 60
        req = Request(API + path, data=b'' if method=='POST' else None, method=method,
                      headers={'Accept': 'application/json', 'User-Agent': 'midway-leaderboard/1'})
        for attempt in range(2):
            if self.before_request is not None:
                self.before_request(cost)
            try:
                with self.opener.open(req, timeout=20) as res:
                    self.remaining = limit_header(res.headers.get('X-Rate-Limit-Remaining-Minute'))
                    self.remaining_day = limit_header(res.headers.get('X-Rate-Limit-Remaining-Day'))
                    buf = res.read(8_000_001)
                break
            except HTTPError as e:
                if e.code != 429:
                    raise
                raw_delay = e.headers.get('Retry-After', '')
                daily = limit_header(e.headers.get('X-Rate-Limit-Remaining-Day'))
                e.close()
                daily_exhausted = daily is not None and daily < 0
                if daily_exhausted:
                    # OpenDota expires its anonymous daily bucket at end of UTC day.
                    reset=86400-int(time.time())%86400
                    raise Quota('OpenDota daily quota exhausted; keeping last snapshot',
                                max(reset,enrich.retry_delay(raw_delay,reset)),daily=True) from None
                delay = enrich.retry_delay(raw_delay,65)
                if attempt or not explorer or delay>120:
                    raise Quota('OpenDota quota exhausted; keeping last snapshot',delay) from None
                time.sleep(max(1, delay))
                self.minute = int(time.time()) // 60
        if len(buf) > 8_000_000:
            raise ValueError('Oversized OpenDota response')
        return json.loads(buf)

    def request_parse(self, mid):
        if type(mid) is not int or mid<=0:
            raise ValueError('Invalid parse match ID')
        data = self.get(f'request/{mid}',method='POST')
        if not isinstance(data,dict) or data.get('error') or data.get('err'):
            raise ValueError('OpenDota did not confirm parse request')
        job = data.get('job') or {}
        job_id = job.get('jobId') if isinstance(job,dict) else None
        if type(job_id) not in (int,str) or not re.fullmatch(r'[1-9][0-9]{0,18}',str(job_id)):
            raise ValueError('OpenDota did not return a job ID')
        return str(job_id)

    def parse_job_pending(self, job):
        if not isinstance(job,str) or not re.fullmatch(r'[1-9][0-9]{0,18}',job):
            raise ValueError('Invalid parse job ID')
        data=self.get(f'request/{job}')
        if data is None:
            return False
        if not isinstance(data,dict) or str(data.get('jobId'))!=job:
            raise ValueError('Unexpected OpenDota job response')
        return True

    def rows(self, sql):
        data = self.get('explorer?' + urlencode({'sql': sql}), explorer=True)
        if not isinstance(data,dict) or data.get('err') or not isinstance(data.get('rows'), list):
            raise ValueError('OpenDota Explorer query failed')
        return data['rows']

    def page(self, lo, hi, last_t, last_id):
        rows = self.rows(f'''SELECT json_agg(json_build_array({COLUMNS}) ORDER BY start_time,match_id) AS batch
          FROM (SELECT {COLUMNS} FROM public_matches
          WHERE start_time>={lo} AND start_time<{hi} AND {EVENT}
          AND (start_time,match_id)>({last_t},{last_id})
          ORDER BY start_time,match_id LIMIT {PAGE}) AS page''')
        if len(rows)!=1 or not isinstance(rows[0],dict) or 'batch' not in rows[0]:
            raise ValueError('Malformed OpenDota page envelope')
        batch=rows[0]['batch']
        if batch is None:
            return []
        if not isinstance(batch,list):
            raise ValueError('Malformed OpenDota page batch')
        return batch

    def leaders(self, lo, hi):
        return self.rows(f'''SELECT {COLUMNS} FROM public_matches
          WHERE start_time>={lo} AND start_time<{hi} AND {EVENT} AND radiant_win IS TRUE AND duration>900
          ORDER BY duration,match_id LIMIT 100''')


SCHEMA = '''
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS matches(
 id INTEGER PRIMARY KEY,start INTEGER NOT NULL,duration INTEGER,won INTEGER,heroes TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS fastest ON matches(duration,id) WHERE won=1 AND duration>900;
CREATE TABLE IF NOT EXISTS windows(
 start INTEGER PRIMARY KEY,last_t INTEGER NOT NULL,last_id INTEGER NOT NULL,done INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS roster(id INTEGER PRIMARY KEY,players TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value INTEGER NOT NULL);
'''


@contextmanager
def archive(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / 'collect.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveBusy('another archive operation is active') from None
        with closing(sqlite3.connect(state / 'archive.sqlite3', timeout=10)) as db:
            db.executescript(SCHEMA + enrich.SCHEMA)
            yield db


def save_rows(db, items):
    records = []
    for mid, start, duration, win, heroes in items:
        if type(mid) is not int or mid <= 0 or type(start) is not int or start < START:
            raise ValueError('Invalid match identity')
        if duration is not None and (type(duration) is not int or duration < 0):
            raise ValueError('Invalid duration')
        if win is not None and type(win) is not bool:
            raise ValueError('Invalid match result')
        if heroes is not None and (not isinstance(heroes, list) or len(heroes)>10 or any(type(h) is not int for h in heroes)):
            raise ValueError('Invalid hero array')
        records.append((mid,start,duration,win,json.dumps(heroes or [],separators=(',', ':'))))
    db.executemany('''INSERT INTO matches VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                   start=excluded.start,duration=excluded.duration,won=excluded.won,heroes=excluded.heroes''',records)


def page_into_window(db, api, lo):
    current = db.execute('SELECT last_t,last_id,done FROM windows WHERE start=?',(lo,)).fetchone()
    t,mid,done = current or (lo-1,0,0)
    if done:
        return 0, True
    rows = api.page(lo,lo+HOUR,t,mid)
    if len(rows)>PAGE:
        raise ValueError('OpenDota page exceeded its requested limit')
    cursor = (t,mid)
    for row in rows:
        key = (row[1],row[0])
        if not lo <= key[0] < lo+HOUR or key <= cursor:
            raise ValueError('Nonmonotonic OpenDota page')
        cursor = key
    done = len(rows) < PAGE
    with db:
        save_rows(db,rows)
        db.execute('INSERT OR REPLACE INTO windows VALUES(?,?,?,?)',(lo,*cursor,done))
    return len(rows), done


def choose_window(db, anchor, through):
    # Prefer incoming hours, then move backward from the first completed hour.
    for lo in range(anchor,through,HOUR):
        record=db.execute('SELECT done FROM windows WHERE start=?',(lo,)).fetchone()
        if not record or not record[0]:
            return lo
    for lo in range(anchor-HOUR,START-1,-HOUR):
        record=db.execute('SELECT done FROM windows WHERE start=?',(lo,)).fetchone()
        if not record or not record[0]:
            return lo
    return None


def clean_name(s):
    return s[:100] if isinstance(s,str) and s else None


def roster_for(doc, mid, duration):
    if (doc.get('match_id'), doc.get('game_mode'), doc.get('lobby_type'), doc.get('duration'), doc.get('radiant_win')) != (mid,19,12,duration,True):
        raise ValueError('Match detail differs from Explorer')
    players = sorted(doc.get('players',[]), key=lambda p:p.get('player_slot',255))
    if len(players) != 4 or any(type(p.get('hero_id')) is not int for p in players):
        raise ValueError('Not a four-player event record')
    return [(p['hero_id'],clean_name(p.get('personaname') or p.get('name'))) for p in players]


def cache_match_details(db, mid, duration, doc, now):
    pairs=roster_for(doc,mid,duration)
    with db:
        db.execute('INSERT OR REPLACE INTO roster VALUES(?,?)',(mid,json.dumps(pairs)))
    enrich.remember(db,mid,doc,now)
    return pairs


def tier_rows(db):
    # Start with the much smaller enriched table: do not scan the raw archive
    # to discover difficulty, because only the replay supplies that field.
    buckets={tier:[] for tier in DIFFICULTIES}
    for tier, mid, start, duration, heroes in db.execute("""SELECT e.difficulty,m.id,m.start,m.duration,m.heroes
           FROM enrichment e CROSS JOIN matches m ON m.id=e.id
           WHERE e.difficulty IN ('1','2','3','4','5','insanity') AND m.won=1 AND m.duration>900
           ORDER BY m.duration,m.id"""):
        if len(buckets[tier])<LEADERBOARD_SIZE:
            buckets[tier].append((mid,start,duration,heroes))
    return buckets


def scan_candidates(db, buckets, limit):
    # The existing partial index walks the speed ranking, even if the raw
    # archive contains millions of games. Keep a hard cap on the first pass.
    cutoff = None
    if all(len(rows)==LEADERBOARD_SIZE for rows in buckets.values()):
        cutoff=max((rows[-1][2],rows[-1][0]) for rows in buckets.values())
    if cutoff is None:
        return db.execute(f"""SELECT id,duration FROM matches WHERE {ARCHIVE_FILTER}
                            ORDER BY duration,id LIMIT ?""",(limit,)).fetchall()
    return db.execute(f"""SELECT id,duration FROM matches WHERE {ARCHIVE_FILTER} AND (duration,id)<= (?,?)
                         ORDER BY duration,id LIMIT ?""",(*cutoff,limit)).fetchall()


def scan_summary(db, candidates, limit):
    ids=[mid for mid,_ in candidates]
    classified=0
    # Stay below even legacy SQLite parameter limits.
    for off in range(0,len(ids),400):
        batch=ids[off:off+400]
        placeholders=','.join('?' for _ in batch)
        classified+=db.execute(f"""SELECT COUNT(*) FROM enrichment WHERE id IN ({placeholders})
            AND difficulty IN ('1','2','3','4','5','insanity')""",batch).fetchone()[0]
    return {'candidates':len(ids),'classified':classified,'limit':limit}


def make_snapshot(state, db, api, detail_budget, *, published_at=None, scan_limit=TIER_SCAN_LIMIT):
    known = json.loads((state/'heroes.json').read_text())
    top = db.execute(f'SELECT id,start,duration,heroes FROM matches WHERE {ARCHIVE_FILTER} ORDER BY duration,id LIMIT 100').fetchall()
    loaded=0
    if enrich.blocked_until(db,'opendota_daily_after')>int(time.time()):
        detail_budget=0
    cache={}

    def record(mid,start,duration,heroes,*,fetch=False):
        nonlocal loaded,detail_budget
        if mid in cache:
            return cache[mid]
        row=db.execute('SELECT players FROM roster WHERE id=?',(mid,)).fetchone()
        pairs=json.loads(row[0]) if row else None
        if fetch and pairs is None and loaded<detail_budget:
            loaded+=1
            try:
                pairs=cache_match_details(db,mid,duration,api.get(f'matches/{mid}'),int(time.time()))
            except Quota:
                detail_budget=0
            except (OSError, ValueError):
                pass  # Show hero-only fallback and retry when a detail becomes available.
        pairs = pairs if pairs is not None else [(i,None) for i in json.loads(heroes)]
        details=db.execute("""SELECT COALESCE(enrichment.pause_seconds,replay_pause.seconds),difficulty,insanity_level
            FROM enrichment LEFT JOIN replay_pause USING(id) WHERE id=?""",(mid,)).fetchone()
        cache[mid]={'match_id':mid,'duration':duration,'start_time':start,**enrich.snapshot_fields(details),'players':[
            {'hero_id':hid,'hero':known.get(str(hid),{}).get('localized_name') or f'Hero {hid}', 'player':player}
            for hid,player in pairs]}
        return cache[mid]

    records=[record(*row,fetch=True) for row in top]
    buckets=tier_rows(db)
    difficulties={tier:[record(*row) for row in rows] for tier,rows in buckets.items()}
    candidates=scan_candidates(db,buckets,scan_limit)
    windows=[r[0] for r in db.execute('SELECT start FROM windows WHERE done=1 ORDER BY start')]
    through=(windows[-1]+HOUR) if windows else None
    # Only report a continuous range, even if an operator made a separate historical probe.
    first=windows[-1] if windows else None
    for prev in reversed(windows[:-1]):
        if prev+HOUR!=first: break
        first=prev
    payload={'updated_at':published_at or iso(int(time.time())),'coverage_from':iso(first),'coverage_through':iso(through),
             'standings_through':iso(enrich.blocked_until(db,'standings_through') or None),
             'partial':first!=START or through is None or through < int(time.time())//HOUR*HOUR-HOUR,
             'matches':records,'difficulties':difficulties,'difficulty_scan':scan_summary(db,candidates,scan_limit)}
    atomic(state/'matches.json',payload)
    print(f'{len(records)} leaderboard rows; {loaded} match details attempted; archive from {payload["coverage_from"]}',flush=True)


def archive_edge(db,anchor):
    """End of the contiguous set of completed archive hours from the live anchor."""
    cursor=anchor
    for hour, in db.execute('SELECT start FROM windows WHERE start>=? AND done=1 ORDER BY start',(anchor,)):
        if hour!=cursor:
            break
        cursor+=HOUR
    return cursor


def poll_standings(db,api,anchor,now):
    # A completed raw hour covers every win in that hour. Otherwise resume
    # from the last poll we committed, not from last two hours on the clock.
    cursor=max(archive_edge(db,anchor),enrich.blocked_until(db,'standings_through'))
    if cursor>=now:
        return False
    lo=max(START,cursor-STANDINGS_OVERLAP)
    hi=min(now,cursor+STANDINGS_STEP)
    rows=api.leaders(lo,hi)
    if len(rows)>100 or any(not isinstance(row,dict) or type(row.get('start_time')) is not int
                            or not lo<=row['start_time']<hi for row in rows):
        raise ValueError('Invalid standings interval')
    # The caller owns the single archive lock; save rows and the cursor in
    # one transaction, including a genuine empty result.
    with db:
        save_rows(db,([r[k] for k in COLUMNS.split(',')] for r in rows))
        db.execute("INSERT OR REPLACE INTO settings VALUES('standings_through',?)",(hi,))
    print(f'Standings cursor through {iso(hi)} ({len(rows)} winners)',flush=True)
    return True


def charge_archive(db,units,now):
    day=now//86400
    used=enrich.blocked_until(db,'archive_units') if enrich.blocked_until(db,'archive_day')==day else 0
    if used+units>ARCHIVE_DAILY_BUDGET:
        raise Quota(f'Local archive limit of {ARCHIVE_DAILY_BUDGET} units reached')
    # Count the request before sending it; failures/restarts cannot bypass the cap.
    with db:
        db.executemany('INSERT OR REPLACE INTO settings VALUES(?,?)',
                       (('archive_day',day),('archive_units',used+units)))


def archive_through(now):
    return now//HOUR*HOUR-ARCHIVE_GRACE


def collect_recent_then_backfill(db, api, pages, now):
    through=archive_through(now)
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES('anchor',?)",(max(START,through-HOUR),))
    anchor=db.execute("SELECT value FROM settings WHERE key='anchor'").fetchone()[0]
    if enrich.blocked_until(db,'opendota_daily_after')>now:
        return False
    try:
        fresh=poll_standings(db,api,anchor,now)
    except Quota as e:
        if not e.daily:
            raise
        enrich.defer_until(db,'opendota_daily_after',int(time.time())+e.retry_in)
        print(f'{e}; waiting for the UTC reset',flush=True)
        return False
    api.daily_reserve=((86400-now%86400+HOUR-1)//HOUR)*10
    api.before_request=lambda units:charge_archive(db,units,int(time.time()))
    try:
        for _ in range(pages):
            window=choose_window(db,anchor,through)
            if window is None:
                break
            try:
                n,done=page_into_window(db,api,window)
            except (Quota,OSError,ValueError) as e:
                if isinstance(e,Quota) and e.daily:
                    enrich.defer_until(db,'opendota_daily_after',int(time.time())+e.retry_in)
                reason=str(e) if isinstance(e,Quota) else f'HTTP {e.code}' if isinstance(e,HTTPError) else type(e).__name__
                print(f'Backfill deferred ({reason}); keeping committed rows',flush=True)
                break
            print('Archived page:',iso(window),n,'complete' if done else 'more',flush=True)
    finally:
        api.before_request=None
    return fresh


def sync(state, args):
    api=OpenDota(daily_reserve=REFRESH_RESERVE if args.action=='enrich' else 0)
    with archive(state) as db:
        if not (state/'heroes.json').exists():
            atomic(state/'heroes.json',api.get('constants/heroes'))
        if args.action=='seed':
            # Fast provisional leaderboard, not evidence that the match archive is complete.
            now=int(time.time())
            for lo in range(args.seed_from or START,now,86400):
                for begin,end in ((lo,min(lo+86400,now)),):
                    try:
                        rows=api.leaders(begin,end)
                    except HTTPError as e:
                        if e.code!=400: raise
                        split=(begin+end)//2
                        rows=api.leaders(begin,split)+api.leaders(split,end)
                    with db:
                        save_rows(db,([r[k] for k in COLUMNS.split(',')] for r in rows))
                    print('Seed leaderboard:',iso(begin),len(rows),flush=True)
        elif args.action=='collect':
            if not collect_recent_then_backfill(db,api,args.pages,int(time.time())):
                return
        if args.action=='enrich':
            anchor=enrich.blocked_until(db,'anchor')
            if not anchor or archive_edge(db,anchor)<archive_through(int(time.time())):
                return  # Close forward ingestion gaps before spending quota on optional details.
            top=scan_candidates(db,tier_rows(db),args.scan_limit)
            if not enrich.enrich_top(state,db,api,top,cache_match_details,Quota,args,int(time.time())):
                return
            # Metadata refresh must not make stale match ingestion look fresh.
            try:
                published_at=json.loads((state/'matches.json').read_text())['updated_at']
            except FileNotFoundError:
                published_at=None
            make_snapshot(state,db,api,0,published_at=published_at,scan_limit=args.scan_limit)
        else:
            make_snapshot(state,db,api,args.details,scan_limit=args.scan_limit)


def handler(state, preview_site=None):
    class APIHandler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_GET(self):
            if self.path!='/matches.json':
                if preview_site is not None and re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*(?:[A-Za-z0-9_-]+\.[A-Za-z0-9]+)?',urlsplit(self.path).path):
                    # The test serves the explicitly chosen site tree, never the state directory.
                    rel=urlsplit(self.path).path.lstrip('/') or 'index.html'
                    target=(preview_site/rel).resolve()
                    if target.is_relative_to(preview_site) and target.is_file():
                        import mimetypes
                        self.respond(target.read_bytes(),mimetypes.guess_type(target)[0] or 'application/octet-stream')
                        return
                self.send_error(404);return
            try:
                data=(state/'matches.json').read_bytes()
            except FileNotFoundError:
                self.send_error(503,'Snapshot not ready');return
            self.respond(data,'application/json; charset=utf-8', snapshot=True)
        def respond(self,data,mime,*,snapshot=False):
            self.send_response(200)
            self.send_header('Content-Type',mime)
            self.send_header('Content-Length',str(len(data)))
            if snapshot and preview_site is None:
                self.send_header('Access-Control-Allow-Origin','*')
                self.send_header('Cache-Control','public, max-age=60')
            else:
                self.send_header('Cache-Control','no-cache')
            self.send_header('X-Content-Type-Options','nosniff')
            self.end_headers()
            self.wfile.write(data)
    return APIHandler


def main():
    os.umask(0o077)
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action',choices=('seed','collect','snapshot','serve','preview','enrich'))
    cli.add_argument('--state',type=Path,required=True)
    cli.add_argument('--site',type=Path)
    cli.add_argument('--port',type=int,default=8146)
    cli.add_argument('--seed-from',type=lambda d:int(datetime.strptime(d,'%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()))
    cli.add_argument('--pages',type=int,choices=range(0,25),default=8,metavar='0..24')
    cli.add_argument('--details',type=int,choices=range(0,101),default=30,metavar='0..100')
    cli.add_argument('--parse-requests',type=int,choices=range(0,9),default=0,metavar='0..8')
    cli.add_argument('--replays',type=int,choices=range(0,9),default=0,metavar='0..8')
    cli.add_argument('--extractor',type=Path)
    cli.add_argument('--replay-pauses',action='store_true')
    cli.add_argument('--local-replays',type=Path)
    cli.add_argument('--scratch',type=Path)
    cli.add_argument('--scan-limit',type=int,choices=range(100,TIER_SCAN_LIMIT+1),default=TIER_SCAN_LIMIT,metavar=f'100..{TIER_SCAN_LIMIT}')
    cli.add_argument('--pass-seconds',type=int,choices=range(1,121),default=45,metavar='1..120')
    args=cli.parse_args()
    if args.seed_from is not None and not START<=args.seed_from<=int(time.time()): cli.error('seed date is outside the event')
    if args.action in ('serve','preview'):
        if args.action=='preview' and args.site is None: cli.error('preview requires --site')
        with ThreadingHTTPServer(('127.0.0.1',args.port),handler(args.state,args.site.resolve() if args.action=='preview' else None)) as server:
            server.timeout=10
            print(f'Listening on 127.0.0.1:{args.port}',flush=True)
            server.serve_forever()
    else:
        try:
            sync(args.state,args)
        except ArchiveBusy as e:
            cli.exit(0 if args.action=='enrich' else 1,f'{e}\n')
        except Quota as e:
            cli.exit(1,f'{e}\n')


if __name__=='__main__':
    main()
