use source2_demo::prelude::*;
use source2_demo::proto::DotaGameState;

// Midway broadcasts one frame per two 30 Hz server ticks. Decline other
// cadences rather than treating missing frames or missing rules as zero.
#[derive(Default)]
pub struct Pauses {
    tick: u32,
    server: u32,
    start: Option<u32>,
    counter: u32,
    seconds: u32,
    stop: Option<u32>,
}

impl Pauses {
    fn sample(
        &mut self,
        tick: u32,
        server: u32,
        paused: bool,
        start: u32,
        counter: u32,
    ) -> Option<()> {
        if tick != self.tick.checked_add(2)?
            || server == u32::MAX
            || (self.tick != 0 && server != self.server.checked_add(2)?)
        {
            return None;
        }
        match (self.start, paused) {
            (None, true) => {
                if self.tick == 0 || start <= self.server || start > server {
                    return None;
                }
                self.start = Some(start);
            }
            (Some(old), true) if old != start => return None,
            (Some(old), false) => {
                let elapsed = server.checked_sub(old)?;
                // A resume can land one tick before the next broadcast. The
                // cumulative counter is a cross-check, not the time source.
                let delta = counter.checked_sub(self.counter)?;
                if elapsed.checked_sub(delta)? > 1 {
                    return None;
                }
                // OpenDota Parse.onTickStart: round each completed pause,
                // using the resume CNETMsg_Tick minus m_nPauseStartTick.
                self.seconds += (elapsed + 15) / 30;
                self.start = None;
                self.counter = counter;
            }
            _ => {}
        }
        if self.counter != counter {
            return None;
        }
        self.tick = tick;
        self.server = server;
        Some(())
    }

    pub fn finish(&self, ticks: i32, frames: i32) -> Option<u32> {
        (ticks > 0
            && frames.checked_mul(2)? == ticks
            && self.tick == ticks as u32
            && self.stop == Some(self.tick)
            && self.start.is_none())
        .then_some(self.seconds)
    }
}

impl Observer for Pauses {
    fn interests(&self) -> Interests {
        Interests::ENTITY_STATE | Interests::TICK_END | Interests::REPLAY_END
    }

    // End of this frame is the state seen at the next OpenDota tick start.
    fn on_tick_end(&mut self, ctx: &Context) -> ObserverResult {
        let rules = ctx.entities().get_by_class_name("CDOTAGamerulesProxy")?;
        let paused: bool = property!(rules, "m_pGameRules.m_bGamePaused");
        let start: i32 = property!(rules, "m_pGameRules.m_nPauseStartTick");
        let counter: i32 = property!(rules, "m_pGameRules.m_nTotalPausedTicks");
        self.sample(
            ctx.tick(),
            ctx.net_tick(),
            paused,
            start.try_into()?,
            counter.try_into()?,
        )
        .ok_or_else(|| std::io::Error::other("inconsistent Midway pause stream"))?;
        Ok(())
    }

    fn on_stop(&mut self, ctx: &Context) -> ObserverResult {
        let rules = ctx.entities().get_by_class_name("CDOTAGamerulesProxy")?;
        let state: i32 = property!(rules, "m_pGameRules.m_nGameState");
        if state == DotaGameState::DotaGamerulesStateDisconnect as i32 {
            self.stop = Some(ctx.tick());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rounds_each_pause_using_network_resume_not_the_counter() {
        let mut p = Pauses::default();
        p.sample(2, 100, false, 0, 0).unwrap();
        // Two 15-tick pauses, starting between frames. The counter advances
        // 14 ticks each; summing first or using the counter gives the wrong answer.
        for n in 0..2 {
            let start = 101 + n * 16;
            for offset in (2..16).step_by(2) {
                let tick = 2 + n * 16 + offset;
                p.sample(tick, 98 + tick, true, start, n * 14).unwrap();
            }
            p.sample(18 + n * 16, start + 15, false, 0, (n + 1) * 14)
                .unwrap();
        }
        p.stop = Some(34);
        assert_eq!(p.finish(34, 17), Some(2));
    }

    #[test]
    fn zero_requires_full_frames_stop_and_no_open_pause() {
        let mut p = Pauses::default();
        assert_eq!(p.finish(0, 0), None);
        p.sample(2, 100, false, 0, 0).unwrap();
        assert_eq!(p.finish(2, 1), None);
        p.stop = Some(2);
        assert_eq!(p.finish(2, 2), None);
        assert_eq!(p.finish(4, 2), None);
        assert_eq!(p.finish(2, 1), Some(0));
        p.sample(4, 102, true, 101, 0).unwrap();
        p.stop = Some(4);
        assert_eq!(p.finish(4, 2), None);
    }

    #[test]
    fn rejects_missing_frames_and_unexplained_counter_changes() {
        let mut p = Pauses::default();
        p.sample(2, 100, false, 0, 0).unwrap();
        assert!(p.sample(6, 104, false, 0, 0).is_none());
        assert!(p.sample(4, 104, false, 0, 0).is_none());
        assert!(p.sample(4, 102, false, 0, 1).is_none());
        p.sample(4, 102, true, 101, 0).unwrap();
        assert!(p.sample(6, 104, false, 0, 0).is_none());
    }
}
