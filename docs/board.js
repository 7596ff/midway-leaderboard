import { icons } from "./icons.js";

const search = document.querySelector("input");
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

function matchRow(match) {
  const row = document.createElement("tr");
  const link = document.createElement("a");
  link.href = `https://www.opendota.com/matches/${match.match_id}`;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.title = `OpenDota match ${match.match_id}`;
  link.textContent = clock(match.duration);
  row.insertCell().append(link);

  const fields = [match.match_id];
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
    fields.push(hero, name.textContent);
  }
  row.insertCell().append(roster);

  const start = new Date(match.start_time * 1000);
  const time = document.createElement("time");
  time.dateTime = start.toISOString();
  time.title = start.toUTCString();
  time.textContent = stamp(start);
  row.insertCell().append(time);
  return { row, fields: fields.join(" ").toLowerCase() };
}

function render(rows) {
  const query = search.value.trim().toLowerCase();
  const visible = rows.filter(({ fields }) => fields.includes(query));
  body.replaceChildren(...visible.map(({ row }) => row));
  document.querySelector("#count").textContent = query
    ? `${visible.length} of ${rows.length}`
    : `${rows.length} ${rows.length === 1 ? "run" : "runs"}`;
  status.hidden = visible.length > 0;
  if (!visible.length) {
    status.textContent = rows.length ? "No matching runs." : "No qualifying wins yet.";
  } else {
    status.textContent = "";
  }
}

function showCoverage(data, partial, fallback) {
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
    if (partial) warnings.push("Partial coverage. Some runs may be missing.");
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
    const matches = data.matches.filter(usable);
    const rows = matches.slice(0, 100).map(matchRow);
    showCoverage(data, data.partial || matches.length !== data.matches.length, fallback);
    search.disabled = !rows.length;
    search.addEventListener("input", () => render(rows));
    render(rows);
  } catch {
    status.textContent = "Could not load the leaderboard. Reload to try again.";
  }
}

load();
