mod pauses;

use source2_demo::prelude::*;
use source2_demo::proto::{prost::decode_length_delimiter, EDemoCommands};
use std::{
    env,
    error::Error,
    fmt,
    fs::File,
    io::{Read, Seek, SeekFrom},
    path::Path,
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

// source2-demo's seekable reader can zero-fill a short read. Require a full
// DEM_FileInfo at the advertised offset, including its last byte.
fn check_footer(file: &mut File) -> Result<()> {
    let mut header = [0; 16];
    file.read_exact(&mut header)?;
    let offset = u32::from_le_bytes(header[8..12].try_into()?) as u64;
    if &header[..8] != b"PBDEMS2\0" || offset < 16 {
        return Err("invalid demo header".into());
    }
    file.seek(SeekFrom::Start(offset))?;
    let mut buf = [0; 15]; // three varint32s
    file.read_exact(&mut buf)?;
    let mut prefix = buf.as_slice();
    let command = decode_length_delimiter(&mut prefix)?;
    let tick = decode_length_delimiter(&mut prefix)?;
    let size = decode_length_delimiter(&mut prefix)?;
    if command & !(EDemoCommands::DemIsCompressed as usize) != EDemoCommands::DemFileInfo as usize
        || tick == 0
        || size > 1024 * 1024
        || offset + (buf.len() - prefix.len() + size) as u64 != file.metadata()?.len()
    {
        return Err("invalid or incomplete demo footer".into());
    }
    file.rewind()?;
    Ok(())
}

// An observer error is the parser's early exit. Only this typed signal means
// success on the fast, difficulty-only path.
#[derive(Debug)]
struct Found(i32);
impl fmt::Display for Found {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("found Midway difficulty")
    }
}
impl Error for Found {}

struct Midway {
    scan_pauses: bool,
    raw: Option<i32>,
}
impl Observer for Midway {
    fn interests(&self) -> Interests {
        Interests::ENTITY_STATE | Interests::ENTITY_EVENTS
    }
    fn on_entity(&mut self, ctx: &Context, event: EntityEvents, entity: &Entity) -> ObserverResult {
        if ctx.tick() <= 120
            && event == EntityEvents::Created
            && entity.class().name() == "CDOTA_DarkCarnival_GameMode"
        {
            let rules = ctx.entities().get_by_class_name("CDOTAGamerulesProxy")?;
            let mode: i32 = property!(rules, "m_pGameRules.m_iGameMode");
            let handle: u32 = property!(rules, "m_pGameRules.m_hGameModeEntity");
            if mode == 19 && handle == entity.handle() {
                let raw: i32 = property!(rules, "m_pGameRules.m_nCustomGameDifficulty");
                if !self.scan_pauses {
                    return Err(Found(raw).into());
                }
                self.raw = Some(raw);
            }
        }
        Ok(())
    }
}

fn extract(path: &Path, expected: Option<u64>, scan_pauses: bool) -> Result<(i32, Option<u32>)> {
    let mut file = File::open(path)?;
    check_footer(&mut file)?;
    let mut parser = Parser::from_reader(file)?;
    let dota = parser
        .replay_info()
        .game_info
        .as_ref()
        .and_then(|i| i.dota.as_ref())
        .ok_or("not a Dota demo")?;
    if dota.game_mode() != 19 || dota.match_id() == 0 {
        return Err("not a Midway match".into());
    }
    if expected.is_some_and(|id| id != dota.match_id()) {
        return Err("unexpected match id".into());
    }
    let midway = parser.add_observer(Midway {
        scan_pauses,
        raw: None,
    });
    if scan_pauses {
        let pauses = parser.register_observer::<pauses::Pauses>();
        parser.run_to_end()?;
        let raw = midway.borrow().raw.ok_or("Midway game rules not found")?;
        let info = parser.replay_info();
        let seconds = pauses
            .borrow()
            .finish(info.playback_ticks(), info.playback_frames());
        return Ok((raw, seconds));
    }
    match parser.run_to_tick(120) {
        Err(ParserError::ObserverError(e)) => Ok((e.downcast::<Found>()?.0, None)),
        Err(e) => Err(e.into()),
        Ok(()) => Err("Midway game rules not found".into()),
    }
}

// The Play panel uses one-based custom difficulty IDs. There is no
// independently verified mapping from higher values to Insanity sublevels.
fn difficulty_json(raw: i32) -> String {
    match raw {
        1..=5 => raw.to_string(),
        6 => r#""insanity""#.into(),
        _ => "null".into(),
    }
}

fn main() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let (args, expected) = match args.as_slice() {
        [flag, id, rest @ ..] if flag == "--match-id" => {
            (rest, Some(id.to_str().ok_or("invalid match id")?.parse()?))
        }
        args => (args, None),
    };
    let (path, scan_pauses) = match args {
        [path] => (path, false),
        [flag, path] if flag == "--pauses" => (path, true),
        _ => return Err("usage: midway-replay [--match-id ID] [--pauses] FILE.dem".into()),
    };
    let (raw, seconds) = extract(Path::new(path), expected, scan_pauses)?;
    let difficulty = difficulty_json(raw);
    let extra = if scan_pauses {
        let value = seconds.map_or_else(|| "null".to_owned(), |n| n.to_string());
        format!(r#","pause_seconds":{value}"#)
    } else {
        String::new()
    };
    println!(r#"{{"difficulty":{difficulty},"insanity_level":null{extra}}}"#);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn known_levels_only() {
        for level in 1..=5 {
            assert_eq!(difficulty_json(level), level.to_string());
        }
        assert_eq!(difficulty_json(6), "\"insanity\"");
        for unknown in [-1, 0, 7, i32::MAX] {
            assert_eq!(difficulty_json(unknown), "null");
        }
    }

    #[test]
    #[ignore = "requires the four client-confirmed replay files in MIDWAY_DEMOS"]
    fn client_confirmed() {
        let dir = env::var_os("MIDWAY_DEMOS").expect("set MIDWAY_DEMOS");
        for (id, seconds) in [
            (9129135681, 667),
            (9129241145, 644),
            (9128994846, 397),
            (9126972001, 787),
        ] {
            let path = Path::new(&dir).join(format!("{id}.dem"));
            assert_eq!(extract(&path, Some(id), false).unwrap(), (3, None));
            assert_eq!(extract(&path, Some(id), true).unwrap(), (3, Some(seconds)));
            assert_eq!(
                extract(&path, Some(id + 1), true).unwrap_err().to_string(),
                "unexpected match id"
            );
        }
    }
}
