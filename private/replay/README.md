# Private Midway replay probe

Build this directory as a standalone Rust package (`source2-demo = 0.6.2`,
Dota schema, lockfile included). No Jota checkout or live API is required.

```sh
cargo build --release --locked
cargo test --release --locked
export MIDWAY_DEMOS="$HOME/.local/share/Steam/steamapps/common/dota 2 beta/game/dota/replays"
cargo test --release --locked -- --ignored  # local files only
./target/release/midway-replay --match-id 9129135681 "$MIDWAY_DEMOS/9129135681.dem"
./target/release/midway-replay --match-id 9129135681 --pauses "$MIDWAY_DEMOS/9129135681.dem"
```

`midway-replay [--match-id ID] [--pauses] FILE.dem` reads an uncompressed replay file.
The worker should **always** supply the expected match ID, which checks the
full 64-bit Dota footer ID rather than trusting filenames. A nonzero exit
means no result. Never accept stdout on failure. Keep file size, process
memory and time limits in the worker; do not expose this as an upload API.

The probe requires a complete `DEM_FileInfo` trailer, Dota mode 19 there and
in `CDOTAGamerulesProxy.m_pGameRules.m_iGameMode`, and a linked
`m_hGameModeEntity` matching a `CDOTA_DarkCarnival_GameMode` entity. It reads
`CDOTAGamerulesProxy.m_pGameRules.m_nCustomGameDifficulty` (signed int32;
serializer path `[0,93]` in these builds) by name. By default it stops at that
entity within the first 120 ticks, without verifying the rest of the game.

## Optional pause scan

`--pauses` continues to the end and adds `pause_seconds`. Only a verified
integer (including zero) is a result. Null or failure means **unknown**.
The parser must see every two-tick frame in sequence on both clocks, all
three pause properties, a consistent cumulative tick counter, no open pause,
and `DEM_Stop` in the disconnect state matching the footer ticks and frames.
Other broadcast cadences or incomplete captures are not supported. Version
0.6.2 raises the field-path capacity from 8,192 to 16,384; larger updates
could still fail and must not be treated as zero.

As in [OpenDota Parse.onTickStart](https://github.com/odota/parser/blob/d8f5f9c86817e10209a0db2a0ae7334270416950/src/main/java/opendota/Parse.java#L548-L616),
track `m_bGamePaused` transitions. For each resume, subtract the captured
`m_nPauseStartTick` from the current `CNETMsg_Tick`, divide by 30 and round
half up **before** summing. `m_nTotalPausedTicks` is only a cross-check:
the broadcast can see a resume one tick later than the game counter.

## Evidence (2026-12-15)

- Pause seconds agreed with archived OpenDota results: 9129135681 → 667,
  9126972001 → 787, 9129241145 → 644, 9128994846 → 397 and 9145778479 → 0.
  Rounding the final counter instead would give 643 and 398 for the third
  and fourth examples. The API had no total for 9145846597; the replay
  showed zero across all 21,074 frames. Both zero examples were Valve zstd
  streams advertised as `.dem.bz2`, decompressed before running the probe.

- Local replays 9129135681, 9129241145, 9128994846 and 9126972001: raw `3` in
  each; Cass confirmed all four client views showed difficulty 3. Each returns
  `{"difficulty":3,"insanity_level":null}`. Only this tier was verified
  against actual client replays. The ignored test checks these files and rejects
  mismatched IDs; neither the replays nor player records belong in this package.
- Installed Valve `game/dota/pak01_dir.vpk` index: `panorama/layout/play.vxml_c`
  (LaCo block) pairs buttons `CustomGameDifficulty1` through `5` with
  `DOTA_DarkCarnivalGameMode_AscensionName_0` through `_4` respectively.
  `resource/localization/dark_carnival_game_mode_english.txt` names these
  Clown, Joker, Jester, Harlequin, Puppet King. Its `beat_ascension_0` through
  `_4` achievements give those same names badge levels 1–5. The **localization
  suffix**, not the replay difficulty, is zero-based.
- The same layout has `CustomGameDifficultyInfinite` and `InsanityPickerDropdown`;
  the `beat_ascension_5` label explicitly names badge level 6 Insanity. The
  installed Linux client includes picker identifiers `InsanityLevel6` and
  `InsanityLevel%d`. For raw `6` report `"insanity"` with **null** sublevel.
  No captured Insanity replay establishes the numeric sublevel or higher raw
  encodings. Return both fields null outside 1–6; never infer `raw - 5`.
