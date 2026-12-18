"""Admission for every Midway OpenDota HTTP attempt. No URLs or credentials in the ledger."""
from contextlib import contextmanager
import time

DAY=86400
HOUR=3600
LIMITS={'standings':480, 'parse':480, 'archive':1440}
DAILY=sum(LIMITS.values())
MINUTE=50
OPTIONAL_MINUTE=30
SLOT=20
# Longer than our timeout, so a request cannot normally straddle accounting days.
RESET_GUARD=60
THROTTLE_CEILING=300
SCHEMA="""
CREATE TABLE IF NOT EXISTS od_requests(
  id INTEGER PRIMARY KEY, sent_at REAL NOT NULL, day INTEGER NOT NULL,
  lane TEXT NOT NULL, kind TEXT NOT NULL, units INTEGER NOT NULL,
  status INTEGER, remaining_day INTEGER, remaining_minute INTEGER);
CREATE INDEX IF NOT EXISTS od_requests_time ON od_requests(sent_at);
CREATE INDEX IF NOT EXISTS od_requests_day ON od_requests(day);
CREATE TABLE IF NOT EXISTS od_budget(
  id INTEGER PRIMARY KEY CHECK(id=1), first_day INTEGER NOT NULL,
  last_time REAL NOT NULL, block_until REAL NOT NULL DEFAULT 0,
  block_daily INTEGER NOT NULL DEFAULT 0, provider_day INTEGER,
  provider_left INTEGER, provider_minute INTEGER, provider_minute_left INTEGER,
  optional_until REAL NOT NULL DEFAULT 0);
"""


class Quota(Exception):
    def __init__(self,message,retry_in=60,*,daily=False,local=False):
        super().__init__(message)
        self.retry_in=max(1,int(retry_in+0.999))
        self.daily=daily
        self.local=local


class Ledger:
    def __init__(self,db,clock=None):
        self.db=db
        self.clock=clock or time.time

    @contextmanager
    def write(self):
        self.db.execute('BEGIN IMMEDIATE')
        with self.db:
            yield

    def initialize(self):
        now=self.clock()
        with self.write():
            self.db.execute('INSERT OR IGNORE INTO od_budget(id,first_day,last_time) VALUES(1,?,?)',
                            (int(now)//DAY,now))
            self.db.execute('DELETE FROM od_requests WHERE day<?',(int(now)//DAY-7,))

    def debit(self,lane,kind,units):
        if lane not in LIMITS or units not in (1,10):
            raise ValueError('Unmetered OpenDota request class')
        if lane=='standings' and (kind!='explorer' or units!=10):
            raise ValueError('Only standings queries may spend standings quota')
        with self.write():
            wall_time=self.clock()
            first,last,blocked,daily,provider_day,left,provider_minute,minute_left,optional=self.db.execute(
                "SELECT first_day,last_time,block_until,block_daily,provider_day,provider_left, "
                "provider_minute,provider_minute_left,optional_until FROM od_budget WHERE id=1").fetchone()
            if wall_time<last-2:
                raise Quota('Clock moved backwards; preserving OpenDota budget',last-wall_time,local=True)
            now=max(wall_time,last)  # absorb tiny clock corrections without refilling
            day=int(now)//DAY
            reset=(day+1)*DAY
            slot=int(now)//HOUR*HOUR
            if now<blocked:
                raise Quota('Shared OpenDota backoff',blocked-now,daily=bool(daily))
            if lane!='standings' and now<optional:
                raise Quota('Provider cooldown for optional OpenDota requests',optional-now,local=True)
            if now-day*DAY<RESET_GUARD or reset-now<=RESET_GUARD:
                raise Quota('OpenDota UTC rollover guard',
                            day*DAY+RESET_GUARD-now if now-day*DAY<RESET_GUARD else reset+RESET_GUARD-now,local=True)
            if lane!='standings' and day<=first:
                raise Quota('First quota day is unaccounted; optional work waits for UTC reset',reset+RESET_GUARD-now,local=True)
            day_units,lane_units,parse_used=self.db.execute('SELECT COALESCE(SUM(units),0), '
                'COALESCE(SUM(CASE WHEN lane=? THEN units ELSE 0 END),0), '
                "COALESCE(SUM(CASE WHEN lane='parse' THEN units ELSE 0 END),0) FROM od_requests WHERE day=?",
                (lane,day)).fetchone()
            if day_units+units>DAILY or lane_units+units>LIMITS[lane]:
                raise Quota(f'{lane} OpenDota daily budget used',reset+RESET_GUARD-now,local=True)
            if lane=='parse' and lane_units+units>20*((slot-day*DAY)//HOUR+1):
                raise Quota('OpenDota parse share for this hour used',slot+HOUR-now,local=True)
            spent_slot=self.db.execute("SELECT COALESCE(SUM(units),0) FROM od_requests WHERE sent_at>=? AND lane='standings'",(slot,)).fetchone()[0]
            if lane=='standings' and spent_slot+units>SLOT:
                raise Quota('OpenDota standings slot used',slot+HOUR-now,local=True)
            recent=self.db.execute('SELECT sent_at,lane,units FROM od_requests WHERE sent_at>? ORDER BY sent_at',(now-60,)).fetchall()
            for subset,limit in ((recent,MINUTE),([r for r in recent if r[1]!='standings'],OPTIONAL_MINUTE)):
                if limit==OPTIONAL_MINUTE and lane=='standings':
                    continue
                used=sum(r[2] for r in subset)
                if used+units>limit:
                    for stamp,_,cost in subset:
                        used-=cost
                        if used+units<=limit:
                            raise Quota('Midway rolling OpenDota minute cap',stamp+60-now,local=True)
            # A provider observation only reduces today's estimate. Keep the
            # remaining hourly slots, minus what this slot already spent.
            reserve=((reset-slot)//HOUR)*SLOT-spent_slot if lane!='standings' else 0
            if lane=='archive':
                reserve+=LIMITS['parse']-parse_used
            if provider_day==day and left-units<reserve:
                raise Quota('OpenDota-reported balance reserved for higher-priority work',reset+RESET_GUARD-now,local=True)
            minute=int(now)//60
            minute_reserve=0 if lane=='standings' else SLOT
            if provider_minute==minute and minute_left-units<minute_reserve:
                raise Quota('OpenDota-reported minute balance reserved for standings',(minute+1)*60-now,local=True)
            req_id=self.db.execute('INSERT INTO od_requests(sent_at,day,lane,kind,units) VALUES(?,?,?,?,?)',
                                   (now,day,lane,kind,units)).lastrowid
            self.db.execute('UPDATE od_budget SET last_time=?,provider_left=?,provider_minute_left=? WHERE id=1',
                            (now,left-units if provider_day==day else left,
                             minute_left-units if provider_minute==minute else minute_left))
        return req_id

    def observe(self,req_id,status,day_left=None,minute_left=None,*,retry_after=0,daily=False):
        with self.write():
            now=max(self.clock(),self.db.execute('SELECT last_time FROM od_budget WHERE id=1').fetchone()[0])
            sent_at,sent_day=self.db.execute('SELECT sent_at,day FROM od_requests WHERE id=?',(req_id,)).fetchone()
            day,minute=int(now)//DAY,int(now)//60
            current_day,left,current_minute,left_minute,blocked,was_daily,optional=self.db.execute(
                'SELECT provider_day,provider_left,provider_minute,provider_minute_left,'
                'block_until,block_daily,optional_until FROM od_budget WHERE id=1').fetchone()
            self.db.execute('UPDATE od_requests SET status=?,remaining_day=?,remaining_minute=? WHERE id=?',
                            (status,day_left,minute_left,req_id))
            if sent_day==day and (day_left is not None or minute_left is not None):
                # Normal workers serialize HTTP behind the writer lock. A
                # concurrent tool can only make observations more conservative.
                later,later_minute=self.db.execute('SELECT COALESCE(SUM(units),0),'
                    'COALESCE(SUM(CASE WHEN sent_at>=? THEN units ELSE 0 END),0) '
                    'FROM od_requests WHERE day=? AND id>?',(minute*60,day,req_id)).fetchone()
                if day_left is not None:
                    observed=day_left-later
                    left=min(left,observed) if current_day==day else observed
                    current_day=day
                if minute_left is not None and int(sent_at)//60==minute:
                    observed=minute_left-later_minute
                    left_minute=min(left_minute,observed) if current_minute==minute else observed
                    current_minute=minute
            # UTC daily limits reset at UTC midnight. An implausibly long
            # Retry-After must not permanently disable scheduled standings.
            reset=(sent_day+1)*DAY+RESET_GUARD
            proposed=reset if daily else now+min(retry_after,THROTTLE_CEILING) if retry_after else 0
            if proposed>blocked:
                blocked,was_daily=proposed,int(daily)
            if retry_after:
                optional=max(optional,reset if daily else min(now+retry_after,reset))
            self.db.execute('UPDATE od_budget SET provider_day=?,provider_left=?,provider_minute=?,'
                            'provider_minute_left=?,block_until=?,block_daily=?,optional_until=? WHERE id=1',
                            (current_day,left,current_minute,left_minute,blocked,was_daily,optional))
