# Midway of Madness leaderboard

The top 100 OpenDota-indexed wins in Dota 2’s Midway of Madness event, strictly
longer than 15 minutes. These are raw recorded times, not replay-verified records.

The static page under `docs/` reads `matches.json`. The private Python service
stores match IDs, start times, duration, outcome, and hero IDs in SQLite. Only
leaderboard candidates need individual match requests for public player names.
It archives wins, losses, and short matches in resumable UTC-hour windows.
Each run is bounded and works through older windows after current ones. Very late
or missing OpenDota records are not guaranteed. A partial archive is marked as such.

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
only the static frontend and the derived top-100 snapshot. Athena sends the
snapshot out to GitHub, rather than giving GitHub access to the loopback service.
`private/publish.py` updates only `docs/matches.json` on `main`. To enable hourly
publication on Athena, install a fine-grained token restricted to this repository
with **Contents: Read and write** in `$HOME/.local/state/midway-leaderboard/github-token`
(mode `0600`). Without that file, the private collection still runs and the
publisher is skipped. The token never goes into Git, Pages, or the browser.

Hero icon paths come
from [dotaconstants](https://github.com/odota/dotaconstants); the images are Valve assets,
not covered by the MIT license for this project's code.
