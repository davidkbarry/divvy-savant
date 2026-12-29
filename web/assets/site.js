/*
 * Shared code for every page of the site: web/index.html (homepage),
 * web/station_map/ (Station Map), web/station/ (Station Savant),
 * web/trip_explorer/ (Trip Explorer) and web/wrapped/ (Divvy Wrapped).
 * Every page that loads it gets the site top bar and the site footer.
 * Load it with a <script> tag before
 * the page's own script; everything is on the global object `Site`, e.g.
 * Site.fmtDate("2026-11-30") or const { el, fmtDate } = Site;
 */

const Site = (() => {
  // CARTO Positron base map (no API key needed).
  const BASEMAP = "https://basemaps.cartocdn.com/gl/positron-gl-style/style.json";

  // The site's root (the web folder), worked out from this file's own
  // address (.../web/assets/site.js -> .../web/), so links in the top bar
  // work from pages at any depth.
  const ROOT = new URL("../", document.currentScript.src).href;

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
  // Maps
  // --------------------------------------------------
  // A MapLibre map, or null if the browser can't draw one (WebGL is off).
  // Then a note takes the map's place, so check for null before using the
  // map: the rest of the page should still load. Takes the same options as
  // maplibregl.Map; container must be an element's id. Only for pages that
  // load MapLibre. Styles: .map-note in site.css.

  function createMap(options) {
    try {
      return new maplibregl.Map(options);
    } catch (err) {
      console.warn("Couldn't draw the map.", err);
      const box = document.getElementById(options.container);
      box.classList.remove("maplibregl-map");   // MapLibre has already added it
      box.replaceChildren(el("p", "map-note", "Maps need WebGL, which isn't available in this browser."));
      return null;
    }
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

  // --------------------------------------------------
  // Site top bar
  // --------------------------------------------------
  // Each page has an empty placeholder at the top of its <body>:
  //   <header id="site-topbar" data-page="wrapped"></header>
  // and this fills it in, so the logo, page links and station search are
  // only here. data-page is the current page (its PAGES key, or "station"
  // for a Station Savant page, which isn't a link); data-search="off" leaves
  // out the station search (the homepage, whose page is a station search).
  // Styles: .site-topbar in site.css.

  // [key, link text, path from ROOT]
  const PAGES = [
    ["home", "Home", ""],
    ["station_map", "Station Map", "station_map/"],
    ["trip_explorer", "Trip Explorer", "trip_explorer/"],
    ["wrapped", "Divvy Wrapped", "wrapped/"],
  ];
  const LOGO = "assets/divvy_savant_logo_underconst.png";
  const STATIONS_URL = "station_map/json/stations.json";   // export_station_map_json.py
  const STATION_PAGE_URL = "station/?station=";

  function addTopbar() {
    const bar = document.getElementById("site-topbar");
    if (!bar) return;
    bar.classList.add("site-topbar");

    // Logo (falls back to the name as text if the image is missing).
    const brand = el("a", "brand");
    brand.href = ROOT;
    brand.title = "Go to the homepage";
    const img = el("img");
    img.src = ROOT + LOGO;
    img.alt = "Divvy Savant";
    const text = el("span", "brand-text", "Divvy Savant");
    text.hidden = true;
    img.addEventListener("error", () => { img.hidden = true; text.hidden = false; });
    brand.append(img, text);

    const nav = el("nav", "nav");
    nav.setAttribute("aria-label", "Site");
    for (const [key, label, path] of PAGES) {
      const a = el("a", key === bar.dataset.page ? "on" : "", label);
      a.href = ROOT + path;
      if (key === bar.dataset.page) a.setAttribute("aria-current", "page");
      nav.append(a);
    }
    bar.replaceChildren(brand, nav);

    if (bar.dataset.search === "off") { bar.classList.add("no-search"); return; }
    const wrap = el("div", "ss-wrap");
    const box = el("div", "ss-box");
    box.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
      '<circle cx="10.5" cy="10.5" r="6.5"></circle><line x1="15.5" y1="15.5" x2="21" y2="21"></line></svg>';
    const input = el("input");
    Object.assign(input, { id: "site-search", type: "text", placeholder: "Search stations",
                           autocomplete: "off", spellcheck: false });
    for (const [k, v] of [["aria-label", "Search stations"], ["role", "combobox"],
                          ["aria-expanded", "false"], ["aria-controls", "site-search-list"]]) {
      input.setAttribute(k, v);
    }
    const list = el("ul", "ss-list");
    Object.assign(list, { id: "site-search-list", hidden: true });
    list.setAttribute("role", "listbox");
    box.append(input);
    wrap.append(box, list);
    bar.append(wrap);

    fetch(ROOT + STATIONS_URL).then(r => r.json()).then(data => {
      setupStationSearch({
        input, list, stations: data.stations,
        onPick: s => { window.location.href = ROOT + STATION_PAGE_URL + encodeURIComponent(s.station_id); },
      });
    }).catch(err => console.warn("Station search: couldn't load the station list.", err));
  }

  // --------------------------------------------------
  // Site footer
  // --------------------------------------------------
  // Added to the end of every page that loads this file, so the text is
  // only here. Styles: .site-footer in site.css.

  function addFooter() {
    const link = (text, url) => {
      const a = el("a", "", text);
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
      return a;
    };
    const footer = el("footer", "site-footer");
    footer.append(
      "This site is not endorsed by Divvy, Lyft, or the City of Chicago. Trip data from ",
      link("Divvy", "https://divvybikes.com/system-data"),
      " and the City of Chicago. Made by ",
      link("David Barry", "https://github.com/davidkbarry"),
      ". Trip data updated monthly, station status data updated every 15 minutes.");
    document.body.append(footer);
  }

  document.addEventListener("DOMContentLoaded", () => { addTopbar(); addFooter(); });

  return { BASEMAP, ROOT, REGION_ORDER, REGION_LABELS, el, MONTHS, toDate, toISO, fmtDate,
           createMap, setupStationSearch };
})();