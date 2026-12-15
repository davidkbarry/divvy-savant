/*
 * Shared code for the JavaScript pages: web/index.html (homepage) and
 * web/station/index.html (Station Savant). Load it with a <script> tag before
 * the page's own script; everything is on the global object `Site`, e.g.
 * Site.fmtDate("2026-11-30") or const { el, fmtDate } = Site;
 */

const Site = (() => {
  // CARTO Positron base map (no API key needed).
  const BASEMAP = "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json";

  // Card order (north to south) and display names for the `region` values
  // in `community_areas`. Same as REGION_ORDER / REGION_LABELS in
  // station_savant.py.
  const REGION_ORDER = ["North", "Northwest", "Central", "West", "Southwest",
                        "South", "Far South"];
  const REGION_LABELS = Object.fromEntries(REGION_ORDER.map(r => [r, `${r} Side`]));
  REGION_LABELS.Central = "Downtown";

  // Create an element with a class and text. Text goes in with textContent,
  // so station names can never inject markup.
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // Dates are "YYYY-MM-DD" text, handled in UTC so no time zone can shift
  // them by a day.
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  function toDate(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    return new Date(Date.UTC(y, m - 1, d));
  }
  function toISO(dt) { return dt.toISOString().slice(0, 10); }
  // "2026-11-30" -> "Nov 30, 2026"
  function fmtDate(iso) {
    const d = toDate(iso);
    return `${MONTHS[d.getUTCMonth()]} ${d.getUTCDate()}, ${d.getUTCFullYear()}`;
  }

  // --------------------------------------------------
  // Station search box
  // --------------------------------------------------
  // Suggestions appear as you type. Every typed word must appear in the
  // name; an exact station_id also matches. Names that start with the first
  // word come first (same rules as the Streamlit search bar). Arrow keys,
  // Enter and Esc work. Picking a station calls onPick(station).
  //
  //   input:    the <input> element
  //   list:     the <ul> for suggestions
  //   stations: [{station_id, name, is_retired}, ...]
  //   onPick:   function (station) { ... }

  function setupStationSearch({ input, list, stations, onPick, max = 10 }) {
    const all = stations.map(s => ({ ...s, lower: s.name.toLowerCase() }));
    let shown = [];
    let active = -1;

    function search(text) {
      const words = text.toLowerCase().replace(/&/g, " ").split(/\s+/).filter(Boolean);
      if (!words.length) return [];
      const typed = text.trim();
      const hits = all.filter(s =>
        s.station_id === typed || words.every(w => s.lower.includes(w)));
      const starts = hits.filter(s => s.lower.startsWith(words[0]));
      const rest = hits.filter(s => !s.lower.startsWith(words[0]));
      return starts.concat(rest).slice(0, max);
    }

    function close() {
      list.hidden = true;
      input.setAttribute("aria-expanded", "false");
      shown = [];
      active = -1;
    }

    function render() {
      list.replaceChildren();
      if (!input.value.trim()) { close(); return; }
      shown = search(input.value);
      if (!shown.length) list.append(el("li", "empty", "No matching stations"));
      shown.forEach((s, i) => {
        const li = el("li", i === active ? "active" : "", s.name);
        li.setAttribute("role", "option");
        if (s.is_retired) li.append(" ", el("span", "retired", "(retired)"));
        // mousedown (not click) so it fires before the input loses focus.
        li.addEventListener("mousedown", e => { e.preventDefault(); onPick(s); });
        li.addEventListener("mouseenter", () => setActive(i));
        list.append(li);
      });
      list.hidden = false;
      input.setAttribute("aria-expanded", "true");
    }

    function setActive(i) {
      active = i;
      [...list.children].forEach((li, j) => li.classList.toggle("active", j === active));
      if (list.children[active]) list.children[active].scrollIntoView({ block: "nearest" });
    }

    input.addEventListener("input", () => { active = -1; render(); });
    input.addEventListener("focus", render);
    input.addEventListener("blur", close);
    input.addEventListener("keydown", e => {
      if (e.key === "ArrowDown" && shown.length) {
        e.preventDefault(); setActive((active + 1) % shown.length);
      } else if (e.key === "ArrowUp" && shown.length) {
        e.preventDefault(); setActive((active - 1 + shown.length) % shown.length);
      } else if (e.key === "Enter" && shown.length) {
        e.preventDefault(); onPick(shown[Math.max(active, 0)]);
      } else if (e.key === "Escape") {
        input.value = ""; close();
      }
    });
  }

  return { BASEMAP, REGION_ORDER, REGION_LABELS, el, MONTHS, toDate, toISO, fmtDate,
           setupStationSearch };
})();
