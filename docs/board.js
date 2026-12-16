import { icons } from "./icons.js";

const status = document.querySelector("#status");
const body = document.querySelector("tbody");
const eastern = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York", hourCycle: "h23",
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
});

function stamp(date) {
  const { year, month, day, hour, minute } = Object.fromEntries(
    eastern.formatToParts(date).map(({ type, value }) => [type, value])
  );
  return `${year}-${month}-${day} ${hour}:${minute}`;
}

function clock(seconds) {
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, "0")}`;
}

function heroIcon(id, hero) {
  const fallback = document.createElement("span");
  fallback.className = "initial";
  fallback.setAttribute("role", "img");
  fallback.setAttribute("aria-label", hero);
  fallback.textContent = hero.slice(0, 1);
  if (!Number.isInteger(id) || !icons[id]) return fallback;

  const img = new Image(20, 20);
  img.alt = hero;
  img.onerror = () => img.replaceWith(fallback);
  img.src = `https://cdn.steamstatic.com/apps/dota2/images/dota_react/heroes/icons/${icons[id]}.png`;
  return img;
}

function difficultyOf(match) {
  const level = match.difficulty;
  if (level === "insanity" || (Number.isInteger(level) && level >= 1 && level <= 5)) return level;
  return null;
}

function sigil(match) {
  const badge = document.createElement("span");
  const difficulty = difficultyOf(match);
  badge.className = "sigil";
  badge.setAttribute("role", "img");
  if (difficulty === "insanity") {
    const level = match.insanity_level;
    const known = Number.isSafeInteger(level) && level > 0;
    badge.classList.add("insanity");
    badge.textContent = known ? `∞${level}` : "∞";
    badge.title = known ? `Insanity level ${level}` : "Insanity";
  } else if (difficulty) {
    badge.textContent = difficulty;
    badge.title = `Difficulty ${difficulty}`;
  } else {
    badge.classList.add("unknown");
    badge.textContent = "?";
    badge.title = "Difficulty unknown";
  }
  badge.setAttribute("aria-label", badge.title);
  return badge;
}

function matchRow(match) {
  const row = document.createElement("tr");
  const link = document.createElement("a");
  link.href = `https://www.opendota.com/matches/${match.match_id}`;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.title = `OpenDota match ${match.match_id}`;
  link.textContent = clock(match.duration);
  row.insertCell().append(link, sigil(match));

  const paused = row.insertCell();
  if (Number.isSafeInteger(match.pause_seconds) && match.pause_seconds >= 0) {
    paused.textContent = clock(match.pause_seconds);
  } else {
    paused.textContent = "—";
    paused.title = "Pause time unknown";
    paused.setAttribute("aria-label", paused.title);
  }

  const roster = document.createElement("ul");
  roster.className = "heroes";
  for (const { hero_id, hero, player } of match.players) {
    const item = document.createElement("li");
    const name = document.createElement("bdi");
    name.textContent = player || "Anonymous";
    if (!player) name.className = "anonymous";
    item.title = `${hero} · ${name.textContent}`;
    item.append(heroIcon(hero_id, hero), name);
    roster.append(item);
  }
  row.insertCell().append(roster);

  const start = new Date(match.start_time * 1000);
  const time = document.createElement("time");
  time.dateTime = start.toISOString();
  time.title = start.toUTCString();
  time.textContent = stamp(start);
  row.insertCell().append(time);
  return row;
}

function render({ matches, difficulties }) {
  const filters = document.querySelector("#filters");
  const includePauses = document.querySelector("#include-pauses");
  const scope = document.querySelector("#scope");
  const overall = matches.slice(0, 100).filter(usable);

  function ranking(difficulty) {
    if (difficulty === "all") {
      scope.textContent = "";
      return overall;
    }
    const inTier = match => String(difficultyOf(match)) === difficulty;
    const tier = difficulties?.[difficulty];
    if (!Array.isArray(tier)) {
      scope.textContent = "Difficulty rankings unavailable. Showing only wins from the overall top 100.";
      return overall.filter(inTier);
    }
    const wins = tier.slice(0, 100).filter(usable).filter(inTier);
    const count = wins.length < 100 ? ` · ${wins.length} ranked` : "";
    scope.textContent = wins.length ? `Fastest verified so far${count}` : "";
    return wins;
  }

  let selected, rows;
  function applyFilters() {
    const difficulty = filters.querySelector("input[name=difficulty]:checked").value;
    if (difficulty !== selected) {
      selected = difficulty;
      rows = ranking(difficulty).map(match => ({ match, row: matchRow(match) }));
    }
    const visible = includePauses.checked ? rows : rows.filter(({ match }) => match.pause_seconds === 0);
    body.replaceChildren(...visible.map(({ row }) => row));
    status.hidden = visible.length > 0;
    status.textContent = visible.length ? "" : rows.length
      ? "No confirmed pause-free wins in this ranking." : "No qualifying wins in this ranking yet.";
  }
  filters.addEventListener("change", applyFilters);
  applyFilters();
}

function showCoverage(data, fallback) {
  const updated = new Date(data.updated_at);
  document.querySelector("#updated").textContent = `Updated ${stamp(updated)} ET`;
  const from = data.coverage_from && stamp(new Date(data.coverage_from));
  const through = data.coverage_through && stamp(new Date(data.coverage_through));
  if (from || through) {
    const range = [from && `from ${from}`, through && `through ${through}`];
    document.querySelector("#coverage").textContent = `Coverage ${range.filter(Boolean).join(" ")} ET`;
  }

  const notice = document.querySelector("#notice");
  function refreshNotice() {
    const warnings = [];
    if (fallback) warnings.push("Live data is unavailable. Showing the last published snapshot.");
    if (Date.now() - updated > 2 * 60 * 60 * 1000) {
      warnings.push("This snapshot is over two hours old. Reload to check for updates.");
    }
    notice.hidden = warnings.length === 0;
    const message = warnings.join(" ");
    if (message !== notice.textContent) notice.textContent = message;
  }
  refreshNotice();
  window.setInterval(refreshNotice, 60_000);
}

// The publisher selects wins and orders them fastest first. Never link a nonnumeric ID.
function usable(match) {
  return /^[1-9][0-9]*$/.test(match?.match_id) && Number.isSafeInteger(Number(match.match_id))
    && Number.isInteger(match.duration) && match.duration > 900
    && Number.isInteger(match.start_time) && match.start_time > 0
    && Array.isArray(match.players) && match.players.length === 4
    && match.players.every(p => typeof p?.hero === "string" && p.hero);
}

const PUBLIC_FEED = "https://athena.tail8f8986.ts.net:10000/matches.json";

async function readSnapshot(url, timeout) {
  const response = await fetch(url, { credentials: "omit", signal: AbortSignal.timeout(timeout) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const data = await response.json();
  if (!Array.isArray(data?.matches) || !Number.isFinite(Date.parse(data.updated_at))) {
    throw new Error("Invalid snapshot");
  }
  return data;
}

async function load() {
  status.textContent = "Loading leaderboard…";
  try {
    let data, fallback = false;
    if (location.hostname === "7596ff.github.io") {
      try {
        data = await readSnapshot(PUBLIC_FEED, 4500);
      } catch {
        fallback = true;
        data = await readSnapshot("./matches.json", 4500);
      }
    } else {
      data = await readSnapshot("./matches.json", 4500);
    }
    showCoverage(data, fallback);
    render(data);
  } catch {
    status.textContent = "Could not load the leaderboard. Reload to try again.";
  }
}

load();
