# Midway of Madness leaderboard

The top 100 OpenDota-indexed wins in Dota 2’s Midway of Madness event, strictly
longer than 15 minutes, plus up to 100 fastest verified runs per difficulty 1–5
and Insanity. Rankings use raw recorded times; a replay verifies difficulty,
not whether a run meets a particular speedrunning ruleset.

The static page under `docs/` reads `matches.json`. The private Python service
stores match IDs, start times, duration, outcome, and hero IDs in SQLite. Only
leaderboard candidates need individual match requests for public player names.
It archives wins, losses, and short matches in resumable UTC-hour windows.
The hourly refresh always queries the latest three hours. A separate
`standings_through` cursor tracks recovery instead of hiding an outage gap;
`latest_poll_through` is not raw archive or difficulty coverage. The full
archive moves forward with a transactionally committed `(start_time,match_id)`
cursor. Late OpenDota indexing behind covered windows remains possible.

Every OpenDota attempt, including retries and failures, is debited in the
private SQLite ledger before sending. The fixed daily limits are 480 standings
(20 per UTC hour), 480 replay/metadata (paced at 20 per hour), and 1,440 raw
archive. Lanes do not borrow. The shared rolling minute admits at most 50
units, and optional work at most 30. The first UTC day runs standings only;
optional work starts after a known reset. Provider quota headers can tighten
the budget. These limits cannot protect against other clients spending the
same anonymous quota.

## Run a private test

Python 3.11+ (standard library only):

```sh
state="$HOME/.local/state/midway-leaderboard"
python3 private/midway.py seed --state "$state" --details 30
python3 private/midway.py preview --state "$state" --site docs --port 8147
```

Open `http://127.0.0.1:8147`. `seed` builds a provisional leaderboard; it does not
claim to have archived every match. Run `collect` hourly to ingest bounded pages
and save the next snapshot atomically. The production `serve` command serves only
`GET /matches.json` on loopback. The preview command additionally serves the site
files. Run the tests with `cd private && python3 -m unittest -v`.

Do not publish the archive, credentials, or an unrestricted API. Pages publishes
only the static frontend and a seed snapshot as fallback. The production page
fetches the live rankings from `https://athena.tail8f8986.ts.net:10000/matches.json`.
Athena's public HTTPS proxy forwards to the loopback API, which exposes only
`GET /matches.json`. The SQLite archive and collector remain private. No GitHub
token is needed for data updates. Visitors see an explicit fallback warning
if the live request fails; the fallback is not updated hourly.

## Leaderboard enrichment

Run `private/midway.py enrich` separately from `collect`. The first pass
examines up to 1,000 fastest indexed wins, with cached tier results retained if
new matches push them outside that candidate range. If all six lists fill,
work is limited to candidates at or ahead of the slowest 100th-place cutoff.
The timer runs once a minute except around the hourly archive handoff, and
skips the pass if collection holds the writer lock.
It checks up to 30 details, submits up to 6 parse requests, and processes up to 8
replays serially per pass. OpenDota's reported minute budget (10 units per parse
request) controls throughput; enrichment reserves 240 units of daily headroom
for collection. Both providers' retry delays are persisted. The live HTTP
endpoint only reads the last JSON
snapshot. Pause time comes from parsed OpenDota data when available. If it is
missing, `--replay-pauses` derives the same per-pause whole-second totals from a
complete replay. Neither source is evidence of shopping. `null` is unknown,
never zero. Unchecking **Include paused runs**
keeps only known zero-pause matches in the selected list. Each difficulty has
its own ranking from verified replay metadata, not a filter on the overall 100.
Missing replays and incomplete archive coverage can leave gaps even in a filled
list. The feed includes counts for the candidate range, not a completeness claim.

Existing OpenDota parse data is reused. Unavailable replays get at most three
attempts, with waits of at least two and ten minutes. Before re-requesting an
OpenDota parse, the worker checks fresh match details and verifies that the
previous known job is no longer queued. An ambiguous submission without a
trusted job ID is polled, not reposted. Provider throttling defers work without
using a retry. The worker reuses local Steam replays or downloads
only the exact Valve replay URL tied to the match from OpenDota. The worker supports bzip2 and Zstandard transport (`zstd` on `PATH` for
Zstandard Valve replays). Raw replays are temporary; only difficulty, pause total, and private attempt metadata are kept.
The SQLite archive, replay URLs, queue state, and raw replay files are not
served. The hourly collector continues independently.

Build the narrow Rust extractor with
`cargo build --release --locked --manifest-path private/replay/Cargo.toml`.
Install `private/replay/target/release/midway-replay` as
`$HOME/.local/state/midway-leaderboard/bin/midway-replay` (or use the output
under `CARGO_TARGET_DIR` if set). The timer checks the embedded replay match ID
before extracting. Without the binary, the OpenDota pause pipeline still works
but local difficulty extraction is skipped. See `private/replay/README.md`
for the replay field and normalization evidence.

Hero icon paths come
from [dotaconstants](https://github.com/odota/dotaconstants); the images are Valve assets,
not covered by the MIT license for this project's code.
