"""Enrich only the current leaderboard; no network or parsing in the public handler."""
import bz2
from collections import Counter
from email.utils import parsedate_to_datetime
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

SCHEMA = """
CREATE TABLE IF NOT EXISTS enrichment (
 id INTEGER PRIMARY KEY, od_parsed INTEGER, pause_seconds INTEGER, replay_url TEXT,
 lookup_after INTEGER NOT NULL DEFAULT 0, request_after INTEGER NOT NULL DEFAULT 0,
 parse_state TEXT, parse_job TEXT, extract_after INTEGER NOT NULL DEFAULT 0,
 extract_key TEXT, difficulty TEXT, insanity_level INTEGER
);
CREATE TABLE IF NOT EXISTS replay_pause (
 id INTEGER PRIMARY KEY, seconds INTEGER, extract_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS parse_retry (
 id INTEGER PRIMARY KEY, attempts INTEGER NOT NULL, next_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS replay_retry (
 id INTEGER PRIMARY KEY, source TEXT NOT NULL, attempts INTEGER NOT NULL, next_at INTEGER NOT NULL
);
"""
DAY = 86400
MAX_ATTEMPTS = 3
RETRY_DELAYS = (120, 600)
QUEUE_POLL = 120
ACTIVE_PARSE_WINDOW = 2 * 3600


def next_attempt(now, attempts):
    return now+RETRY_DELAYS[attempts-1] if attempts<MAX_ATTEMPTS else now


def record_replay_failure(db, mid, source, attempts, now):
    attempts+=1
    with db:
        db.execute('INSERT OR REPLACE INTO replay_retry VALUES(?,?,?,?)',
                   (mid,source,attempts,next_attempt(now,attempts)))
    return attempts
MIB = 1024 * 1024
REPLAY_URL = re.compile(r'https?://replay[0-9]{1,5}\.valve\.net/570/([1-9][0-9]{0,18})_([0-9]{1,12})\.dem\.bz2')


def retry_delay(value, default):
    if value.isdecimal() and len(value)<=10:
        return max(1,int(value))
    try:
        return max(1,int(parsedate_to_datetime(value).timestamp()-time.time())+1)
    except (ValueError,TypeError,OverflowError):
        return default


def blocked_until(db,key):
    row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
    return row[0] if row else 0


def defer_until(db,key,when):
    with db:
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,when))


def valve_url(url, mid):
    # This comes from OpenDota over TLS, not from the public API or a browser.
    # Valve advertises HTTP replay URLs; those hosts do not all provide HTTPS.
    m = REPLAY_URL.fullmatch(url) if isinstance(url, str) else None
    return url if m and m[1] == str(mid) else None


def pause_seconds(doc):
    if (doc.get('od_data') or {}).get('has_parsed') is not True:
        return None
    rows = doc.get('pauses')
    if not isinstance(rows, list) or len(rows) > 1000:
        return None
    durations = [p.get('duration') if isinstance(p, dict) else None for p in rows]
    if any(type(v) is not int or not 0 <= v <= DAY for v in durations):
        return None
    return sum(durations)


def remember(db, mid, doc, now):
    parsed = (doc.get('od_data') or {}).get('has_parsed') is True
    queue = db.execute('SELECT parse_state,request_after FROM enrichment WHERE id=?',(mid,)).fetchone()
    attempts=db.execute('SELECT attempts FROM parse_retry WHERE id=?',(mid,)).fetchone()
    active=queue and queue[0] in ('attempted','submitted') and 0<=now-queue[1]<ACTIVE_PARSE_WINDOW
    if parsed or (attempts and attempts[0]>=MAX_ATTEMPTS):
        delay=DAY
    elif active:
        delay=QUEUE_POLL
    else:
        # Unparsed results are not a fresh finding every half hour. New
        # candidates and known completed jobs get the budget before rechecks.
        delay=DAY
    with db:
        db.execute("""INSERT INTO enrichment(id,od_parsed,pause_seconds,replay_url,lookup_after)
            VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
            od_parsed=MAX(COALESCE(enrichment.od_parsed,0),excluded.od_parsed),
            pause_seconds=COALESCE(excluded.pause_seconds,enrichment.pause_seconds),
            replay_url=COALESCE(excluded.replay_url,enrichment.replay_url),
            lookup_after=excluded.lookup_after""",
            (mid, parsed, pause_seconds(doc), valve_url(doc.get('replay_url'),mid), now+delay))


def snapshot_fields(row):
    if row is None:
        return {'pause_seconds':None,'difficulty':None,'insanity_level':None}
    pause, difficulty, insanity = row
    return {'pause_seconds':pause,'difficulty':int(difficulty) if difficulty in ('1','2','3','4','5') else difficulty,
            'insanity_level':insanity}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_a, **_kw):
        return None


def copy_limited(source, target, maximum):
    total = 0
    while chunk := source.read(min(MIB, maximum-total+1)):
        total += len(chunk)
        if total > maximum:
            raise ValueError('replay size limit exceeded')
        target.write(chunk)
    if not total:
        raise ValueError('empty replay')


def download(url, mid, dest):
    if not valve_url(url,mid):
        raise ValueError('not a Valve replay URL for this match')
    opener = build_opener(ProxyHandler({}), NoRedirect())
    packed = dest.with_suffix('.dem.bz2')
    with opener.open(url,timeout=12) as response, packed.open('xb') as output:
        copy_limited(response,output,128*MIB)
    unpack_replay(packed,dest)
    packed.unlink()


def unpack_replay(packed, dest):
    with packed.open('rb') as data:
        magic=data.read(4)
    with dest.open('xb') as output:
        if magic.startswith(b'BZh'):
            with bz2.open(packed,'rb') as source:
                copy_limited(source,output,512*MIB)
        elif magic==b'\x28\xb5\x2f\xfd':
            # Valve sometimes advertises .dem.bz2 for a Zstandard stream.
            zstd=shutil.which('zstd')
            if zstd is None:
                raise ValueError('zstd is required for this Valve replay')
            proc=subprocess.Popen([zstd,'-dc','--memory=128MB','--',str(packed)],
                                  stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
            try:
                with proc.stdout as source:
                    copy_limited(source,output,512*MIB)
                if proc.wait(timeout=10)!=0:
                    raise ValueError('invalid Zstandard replay')
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        else:
            raise ValueError('unknown replay compression')


def difficulty_result(raw):
    if len(raw) > 2048:
        raise ValueError('unexpected replay extractor output')
    data = json.loads(raw)
    if not isinstance(data,dict):
        raise ValueError('unexpected replay extractor output')
    difficulty = data.get('difficulty')
    level = data.get('insanity_level')
    if difficulty is not None and difficulty != 'insanity' and not (type(difficulty) is int and 1<=difficulty<=5):
        raise ValueError('unrecognized difficulty')
    if level is not None and (difficulty != 'insanity' or type(level) is not int or not 0<level<=1000):
        raise ValueError('unrecognized insanity level')
    return (str(difficulty) if difficulty is not None else None, level)


def replay_pause_result(raw):
    seconds = json.loads(raw).get('pause_seconds')
    if seconds is not None and (type(seconds) is not int or not 0<=seconds<=DAY):
        raise ValueError('unrecognized replay pause total')
    return seconds


def run_extractor(extractor, mid, replay, scratch, *, pauses=False):
    # The parser is a pinned local executable, never a command supplied by a request.
    result_path = scratch/('pause-result.json' if pauses else 'result.json')
    with result_path.open('xb') as result:
        command=[str(extractor),'--match-id',str(mid)]
        if pauses:
            command.append('--pauses')
        subprocess.run([*command,str(replay)],cwd=scratch,stdin=subprocess.DEVNULL,
                       stdout=result,stderr=subprocess.DEVNULL,timeout=60,check=True)
    with result_path.open('rb') as f:
        raw=f.read(2049)
    difficulty,level=difficulty_result(raw)
    return (difficulty,level,replay_pause_result(raw)) if pauses else (difficulty,level)


def enrich_top(state, db, api, top, remember_match, quota, args, now):
    counts = Counter()
    deadline = time.monotonic()+getattr(args,'pass_seconds',45)
    with db:
        db.executemany('INSERT OR IGNORE INTO enrichment(id) VALUES(?)',((mid,) for mid,_ in top))

    def candidate_rows():
        # Exactly one bounded lookup per leaderboard candidate; no scans of the archive.
        return [(mid,duration,*db.execute("""SELECT od_parsed,pause_seconds,replay_url,lookup_after,
                  parse_state,request_after,enrichment.extract_key,difficulty,
                  replay_pause.extract_key,replay_pause.seconds FROM enrichment LEFT JOIN replay_pause USING(id) WHERE id=?""",(mid,)).fetchone())
                for mid,duration in top]

    # Migrate legacy job receipts without issuing another POST. Older workers
    # sometimes stored no submission timestamp and waited an hour to read back.
    with db:
        for mid,_,_,_,_,_,status,submitted_at,*_ in candidate_rows():
            if status not in ('attempted','submitted','rejected'):
                continue
            recorded_at=submitted_at or now
            inserted=db.execute('INSERT OR IGNORE INTO parse_retry VALUES(?,?,?)',
                                (mid,1,next_attempt(recorded_at,1))).rowcount
            if inserted and status=='submitted':
                db.execute('UPDATE enrichment SET request_after=?,lookup_after=MIN(lookup_after,?) WHERE id=?',
                           (recorded_at,now,mid))

    # Preserve rank order among never-visited rows; then prefer the oldest due
    # observation. A small set of fast but unparseable runs cannot hog the lane.
    checked = set()
    eligible = sorted(candidate_rows(),key=lambda row:(row[2] is not None,row[5]))
    # Give a small slice to recently submitted jobs so daily throughput is
    # actual parsed results, not just a growing queue of successful POSTs.
    ready=[r for r in eligible if r[2]==0 and r[6]=='submitted' and r[5]<=now
           and 0<=now-r[7]<ACTIVE_PARSE_WINDOW][:min(2,max(0,args.details-1))]
    priority={r[0] for r in ready}
    eligible=ready+[r for r in eligible if r[0] not in priority]
    rate_limited = max(blocked_until(db,'enrich_opendota_after'),blocked_until(db,'opendota_daily_after'))>now
    for mid,duration,parsed,pause,url,due,status,_,_,difficulty,_,local_pause in eligible:
        if rate_limited or counts['details']>=args.details or time.monotonic()>=deadline:
            break
        if (status=='rejected' or (parsed and (not url or (difficulty is not None and
                (pause is not None or local_pause is not None)))) or due>now):
            continue
        counts['details'] += 1
        try:
            remember_match(db,mid,duration,api.get(f'matches/{mid}'),now)
            checked.add(mid)
        except quota as e:
            if e.local:
                counts['details']-=1
            else:
                print(f'OpenDota enrichment deferred ({e})',flush=True)
            rate_limited = True
            break
        except (OSError, ValueError) as e:
            # Repeated missing or structurally unusable provider rows are not
            # worth polling every half hour. Transient network errors still retry.
            delay=DAY if isinstance(e,ValueError) or getattr(e,'code',None) in (404,410,422) else 1800
            with db:
                db.execute('UPDATE enrichment SET lookup_after=? WHERE id=?',(now+delay,mid))

    if not rate_limited and blocked_until(db,'enrich_submit_after')<=now:
        # First submissions precede retries for matches whose old job stalled.
        for mid,duration,parsed,_,url,lookup_after,status,requested_at,*_ in sorted(candidate_rows(),key=lambda row:row[6] is not None):
            if counts['parse_requests']>=args.parse_requests or time.monotonic()>=deadline:
                break
            if parsed!=0 or status not in (None,'submitted'):
                continue
            attempts,due=db.execute('SELECT attempts,next_at FROM parse_retry WHERE id=?',(mid,)).fetchone() or (0,0)
            if attempts>=MAX_ATTEMPTS or due>now or requested_at>now:
                continue
            job,=db.execute('SELECT parse_job FROM enrichment WHERE id=?',(mid,)).fetchone()
            if status=='submitted':
                if url or not job or counts['details']>=args.details:
                    continue
                try:
                    if mid not in checked:
                        counts['details']+=1
                        doc=api.get(f'matches/{mid}')
                        remember_match(db,mid,duration,doc,now)
                        if (doc.get('od_data') or {}).get('has_parsed') is True or valve_url(doc.get('replay_url'),mid):
                            continue
                    # A missing queue receipt alone does not establish a failure;
                    # only resubmit if fresh match details also lack a usable result.
                    if counts['details']>=args.details or time.monotonic()>=deadline:
                        continue
                    counts['details']+=1
                    if api.parse_job_pending(job):
                        with db:db.execute('UPDATE parse_retry SET next_at=? WHERE id=?',
                                           (now+(QUEUE_POLL if now-requested_at<ACTIVE_PARSE_WINDOW else DAY),mid))
                        continue
                except quota as e:
                    if e.local:
                        counts['details']-=1
                    else:
                        print(f'OpenDota enrichment deferred ({e})',flush=True)
                    break
                except (OSError,ValueError):
                    with db: db.execute('UPDATE parse_retry SET next_at=? WHERE id=?',(now+QUEUE_POLL,mid))
                    continue
            if time.monotonic()>=deadline:
                break
            # Reserve before POST. A timed-out or otherwise ambiguous submission
            # has no trusted job ID, so poll the match but never blindly repeat it.
            with db:
                db.execute('INSERT OR REPLACE INTO parse_retry VALUES(?,?,?)',
                           (mid,attempts+1,next_attempt(now,attempts+1)))
                db.execute("UPDATE enrichment SET parse_state='attempted',parse_job=NULL,request_after=?,lookup_after=MIN(lookup_after,?) WHERE id=?",(now,now+90,mid))
            counts['parse_requests'] += 1
            try:
                new_job=api.request_parse(mid)
            except quota as e:
                with db:
                    db.execute('UPDATE enrichment SET parse_state=?,parse_job=?,request_after=?,lookup_after=? WHERE id=?',
                               (status,job,requested_at,lookup_after,mid))
                    db.execute('INSERT OR REPLACE INTO parse_retry VALUES(?,?,?)',(mid,attempts,now+e.retry_in))
                if e.local:
                    counts['parse_requests']-=1
                else:
                    print(f'OpenDota enrichment deferred ({e})',flush=True)
                break
            except HTTPError as e:
                code=e.code
                e.close()
                print(f'OpenDota parse request returned HTTP {code}',flush=True)
                if 400<=code<500 and code!=408:
                    with db: db.execute("UPDATE enrichment SET parse_state='rejected' WHERE id=?",(mid,))
                if code in (401,403):
                    defer_until(db,'enrich_submit_after',now+DAY)
                    print('OpenDota parse queue requires permission; stopping submissions for this pass',flush=True)
                    break
                continue
            except (OSError,ValueError):
                continue
            with db:
                db.execute("UPDATE enrichment SET parse_state='submitted',parse_job=? WHERE id=?",(new_job,mid))

    if args.replays and args.extractor and args.extractor.is_file() and os.access(args.extractor,os.X_OK):
        extractor = args.extractor.resolve()
        with extractor.open('rb') as f:
            key = file_digest(f,'sha256').hexdigest()
        def local_demo(mid):
            candidate = args.local_replays/f'{mid}.dem' if args.local_replays else None
            return candidate if candidate is not None and candidate.is_file() else None

        available = [(row,local_demo(row[0])) for row in candidate_rows()]
        for (mid,_,_,api_pause,url,_,_,_,old_key,old_difficulty,pause_key,local_pause), local in sorted(available,key=lambda item:item[1] is None):
            if counts['replays']>=args.replays or time.monotonic()>=deadline:
                break
            needs_difficulty = old_difficulty is None and old_key!=key
            needs_pause = (getattr(args,'replay_pauses',False) and api_pause is None
                           and local_pause is None and pause_key!=key)
            if not (needs_difficulty or needs_pause):
                continue
            if local is None and (not url or blocked_until(db,'enrich_valve_after')>now):
                continue
            source=f'{key}:{"local" if local is not None else url}'
            prior=db.execute('SELECT attempts,next_at FROM replay_retry WHERE id=? AND source=?',(mid,source)).fetchone()
            attempts,next_at=prior or (0,0)
            if attempts>=MAX_ATTEMPTS or next_at>now:
                continue
            counts['replays'] += 1
            pause_failed=False
            try:
                with TemporaryDirectory(dir=args.scratch or state,prefix='replay-') as tmp:
                    scratch = Path(tmp)
                    if local is None:
                        replay = scratch/f'{mid}.dem'
                        download(url,mid,replay)
                    else:
                        replay = local.resolve()
                        if not 0 < replay.stat().st_size <= 512*MIB:
                            raise ValueError('local replay size limit exceeded')
                    if needs_pause:
                        try:
                            difficulty,level,seconds = run_extractor(extractor,mid,replay,scratch,pauses=True)
                        except (ValueError,subprocess.CalledProcessError):
                            # Keep verified opening difficulty even if the full pause scan needs another attempt.
                            pause_failed=True
                            seconds = None
                            difficulty,level = run_extractor(extractor,mid,replay,scratch) if needs_difficulty else (None,None)
                    else:
                        difficulty,level = run_extractor(extractor,mid,replay,scratch)
            except HTTPError as e:
                status, delay = e.code, retry_delay(e.headers.get('Retry-After',''),120)
                e.close()
                if status in (429,503):
                    defer_until(db,'enrich_valve_after',now+delay)
                    print(f'Replay {mid}: Valve HTTP {status}; honoring provider backoff',flush=True)
                else:
                    attempt=record_replay_failure(db,mid,source,attempts,now)
                    print(f'Replay {mid}: Valve HTTP {status} (attempt {attempt}/{MAX_ATTEMPTS})',flush=True)
                continue
            except (OSError,ValueError,EOFError,subprocess.SubprocessError):
                attempt=record_replay_failure(db,mid,source,attempts,now)
                print(f'Replay {mid}: unavailable or failed to decode (attempt {attempt}/{MAX_ATTEMPTS})',flush=True)
                continue
            with db:
                if not pause_failed:
                    db.execute('DELETE FROM replay_retry WHERE id=?',(mid,))
                if needs_pause and not pause_failed:
                    db.execute('INSERT OR REPLACE INTO replay_pause VALUES(?,?,?)',(mid,seconds,key))
                if needs_difficulty:
                    db.execute('UPDATE enrichment SET extract_key=?,difficulty=?,insanity_level=?,extract_after=0 WHERE id=?',
                               (key,difficulty,level,mid))
                else:
                    db.execute('UPDATE enrichment SET extract_after=0 WHERE id=?',(mid,))
            if pause_failed:
                attempt=record_replay_failure(db,mid,source,attempts,now)
                print(f'Replay {mid}: full pause scan failed (attempt {attempt}/{MAX_ATTEMPTS})',flush=True)
            if needs_difficulty:
                counts['difficulty_known'] += difficulty is not None
            if needs_pause:
                counts['pause_known'] += seconds is not None
    completed={kind:count for kind,count in counts.items() if count}
    if completed:
        print('Enrichment pass:',completed,flush=True)
    return bool(completed)
