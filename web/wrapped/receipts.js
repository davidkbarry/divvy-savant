/*
 * Divvy Wrapped: reads Divvy "Ride Receipt" emails in the browser and turns
 * each one into a ride. Nothing is uploaded anywhere: files are read with
 * the File API and parsed here.
 *
 * Accepted files:
 *   .msg   Outlook (drag emails out of classic Outlook)
 *   .eml   one email (Gmail "Download message", Apple Mail, Thunderbird)
 *   .mbox  many emails (Google Takeout for a Gmail label, Thunderbird)
 *
 * Everything is on the global object `Receipts` (and module.exports in Node,
 * for testing):
 *   Receipts.readFile(name, arrayBuffer) -> [{ride} | {error}], one per email
 *   Receipts.parseReceipt({text, html}) -> ride or null
 *   Receipts.decodePolyline(text) -> [[lat, lng], ...]
 *   Receipts.distanceMeters(points)
 *
 * A ride:
 *   receipt_number, date ("2026-12-12"), start_time / end_time ("17:39"),
 *   start_minute (minutes after midnight), duration_min, billed_min,
 *   bike_type ("Ebike", "Classic", ...), bike_number ("225-4837"),
 *   start_place / end_place (station name or street address),
 *   start_is_address / end_is_address, origin / dest ([lat, lng]),
 *   route ([[lat, lng], ...]), distance_m, total, savings, parking_fee,
 *   tax, credits, items ([{label, amount}]).
 */

const Receipts = (() => {

  // --------------------------------------------------
  // Outlook .msg files (Compound File Binary format)
  // --------------------------------------------------
  // A .msg file is a small file system: a header, a sector allocation table
  // (FAT), a directory of named streams, and a "mini stream" for streams
  // under 4096 bytes. The email's properties are streams named
  // __substg1.0_<property id><type>, e.g. __substg1.0_1000001F is the plain
  // text body in UTF-16.

  const ENDOFCHAIN = 0xFFFFFFFE;

  function readCFB(buffer) {
    const view = new DataView(buffer);
    const bytes = new Uint8Array(buffer);
    const sig = [0xD0, 0xCF, 0x11, 0xE0, 0xA1, 0xB1, 0x1A, 0xE1];
    if (sig.some((b, i) => bytes[i] !== b)) throw new Error("Not an Outlook .msg file");

    const u32 = off => view.getUint32(off, true);
    const sectorSize = 1 << view.getUint16(0x1E, true);
    const miniSectorSize = 1 << view.getUint16(0x20, true);
    const numFatSectors = u32(0x2C);
    const firstDirSector = u32(0x30);
    const miniCutoff = u32(0x38);
    const firstMiniFat = u32(0x3C);
    let difatSector = u32(0x44);
    const sectorOffset = s => (s + 1) * sectorSize;

    // FAT sector list: 109 in the header, the rest in a DIFAT chain.
    const fatSectors = [];
    for (let i = 0; i < 109 && fatSectors.length < numFatSectors; i++) {
      fatSectors.push(u32(0x4C + i * 4));
    }
    const perSector = sectorSize / 4;
    let guard = 0;
    while (fatSectors.length < numFatSectors && difatSector < ENDOFCHAIN && guard++ < 10000) {
      const off = sectorOffset(difatSector);
      for (let i = 0; i < perSector - 1 && fatSectors.length < numFatSectors; i++) {
        fatSectors.push(u32(off + i * 4));
      }
      difatSector = u32(off + (perSector - 1) * 4);
    }
    const fat = new Uint32Array(fatSectors.length * perSector);
    fatSectors.forEach((s, i) => {
      for (let j = 0; j < perSector; j++) fat[i * perSector + j] = u32(sectorOffset(s) + j * 4);
    });

    function chain(start, table) {
      const out = [];
      let s = start;
      while (s < ENDOFCHAIN && out.length <= table.length) { out.push(s); s = table[s]; }
      return out;
    }
    function readChain(start, size) {
      const sectors = chain(start, fat);
      const out = new Uint8Array(sectors.length * sectorSize);
      sectors.forEach((s, i) => out.set(bytes.subarray(sectorOffset(s), sectorOffset(s) + sectorSize), i * sectorSize));
      return size === undefined ? out : out.subarray(0, size);
    }

    // Directory: 128-byte entries.
    const dirBytes = readChain(firstDirSector);
    const dv = new DataView(dirBytes.buffer, dirBytes.byteOffset, dirBytes.byteLength);
    const entries = [];
    for (let off = 0; off + 128 <= dirBytes.length; off += 128) {
      const nameLen = dv.getUint16(off + 0x40, true);
      let name = "";
      for (let i = 0; i < Math.max(0, nameLen / 2 - 1); i++) name += String.fromCharCode(dv.getUint16(off + i * 2, true));
      entries.push({
        name,
        type: dv.getUint8(off + 0x42),
        left: dv.getUint32(off + 0x44, true),
        right: dv.getUint32(off + 0x48, true),
        child: dv.getUint32(off + 0x4C, true),
        start: dv.getUint32(off + 0x74, true),
        size: dv.getUint32(off + 0x78, true),
      });
    }
    const root = entries[0];

    // Mini stream (held in the root entry's chain) and its allocation table.
    const miniStream = readChain(root.start, root.size);
    const miniFatBytes = firstMiniFat < ENDOFCHAIN ? readChain(firstMiniFat) : new Uint8Array(0);
    const miniFat = new Uint32Array(miniFatBytes.buffer.slice(miniFatBytes.byteOffset, miniFatBytes.byteOffset + miniFatBytes.byteLength));

    function readStream(e) {
      if (e.size < miniCutoff) {
        const sectors = chain(e.start, miniFat);
        const out = new Uint8Array(sectors.length * miniSectorSize);
        sectors.forEach((s, i) => out.set(miniStream.subarray(s * miniSectorSize, (s + 1) * miniSectorSize), i * miniSectorSize));
        return out.subarray(0, e.size);
      }
      return readChain(e.start, e.size);
    }

    // Only the root's own streams (not attachments' or recipients').
    const streams = new Map();
    const stack = [root.child];
    const seen = new Set();
    while (stack.length) {
      const id = stack.pop();
      if (id >= entries.length || seen.has(id)) continue;
      seen.add(id);
      const e = entries[id];
      if (e.type === 2) streams.set(e.name.toUpperCase(), e);
      stack.push(e.left, e.right);
    }
    return { get: name => (streams.has(name) ? readStream(streams.get(name)) : null) };
  }

  const utf16 = b => new TextDecoder("utf-16le").decode(b).replace(/\0+$/, "");

  function readMsg(buffer) {
    const cfb = readCFB(buffer);
    const str = id => {
      const w = cfb.get(`__SUBSTG1.0_${id}001F`);
      if (w) return utf16(w);
      const a = cfb.get(`__SUBSTG1.0_${id}001E`);
      return a ? new TextDecoder("windows-1252").decode(a).replace(/\0+$/, "") : "";
    };
    let html = str("1013");
    const htmlBin = cfb.get("__SUBSTG1.0_10130102");
    if (!html && htmlBin) html = new TextDecoder("utf-8").decode(htmlBin);
    return { subject: str("0037"), text: str("1000"), html };
  }

  // --------------------------------------------------
  // .eml and .mbox files (MIME)
  // --------------------------------------------------

  // Bytes <-> "binary string" (one char per byte), so 8-bit parts survive
  // until we know their charset.
  const latin1 = new TextDecoder("latin1");
  const toBytes = s => Uint8Array.from(s, c => c.charCodeAt(0) & 0xFF);

  function decodeCharset(bytes, charset) {
    try { return new TextDecoder(charset || "utf-8").decode(bytes); }
    catch { return new TextDecoder("utf-8").decode(bytes); }
  }

  function splitHeaders(raw) {
    const m = raw.match(/\r?\n\r?\n/);
    const head = m ? raw.slice(0, m.index) : raw;
    const body = m ? raw.slice(m.index + m[0].length) : "";
    const headers = {};
    head.replace(/\r?\n[ \t]+/g, " ").split(/\r?\n/).forEach(line => {
      const i = line.indexOf(":");
      if (i > 0) headers[line.slice(0, i).trim().toLowerCase()] = line.slice(i + 1).trim();
    });
    return { headers, body };
  }

  const param = (value, name) => {
    const m = (value || "").match(new RegExp(`${name}\\s*=\\s*(?:"([^"]*)"|([^;\\s]+))`, "i"));
    return m ? (m[1] ?? m[2]) : null;
  };

  function decodeBody(body, encoding) {
    encoding = (encoding || "").toLowerCase();
    if (encoding === "base64") {
      const clean = body.replace(/[^A-Za-z0-9+/=]/g, "");
      return toBytes(atob(clean));
    }
    if (encoding === "quoted-printable") {
      const s = body.replace(/=\r?\n/g, "").replace(/=([0-9A-Fa-f]{2})/g, (_, h) => String.fromCharCode(parseInt(h, 16)));
      return toBytes(s);
    }
    return toBytes(body);
  }

  // Encoded-word headers like =?UTF-8?Q?Ride_Receipt?=
  function decodeHeader(v) {
    return (v || "").replace(/=\?([^?]+)\?([QqBb])\?([^?]*)\?=/g, (_, cs, enc, txt) => {
      const bytes = enc.toUpperCase() === "B"
        ? toBytes(atob(txt))
        : toBytes(txt.replace(/_/g, " ").replace(/=([0-9A-Fa-f]{2})/g, (__, h) => String.fromCharCode(parseInt(h, 16))));
      return decodeCharset(bytes, cs);
    });
  }

  // Walks the MIME tree and keeps the first text/plain and text/html parts.
  function readMime(raw, out = { text: "", html: "", subject: "" }, depth = 0) {
    const { headers, body } = splitHeaders(raw);
    if (depth === 0) out.subject = decodeHeader(headers.subject);
    const type = (headers["content-type"] || "text/plain").toLowerCase();
    if (type.startsWith("multipart/") && depth < 10) {
      const boundary = param(headers["content-type"], "boundary");
      if (boundary) {
        const parts = body.split(new RegExp(`\\r?\\n?--${boundary.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?:--)?[^\\n]*\\n`));
        parts.slice(1).forEach(p => { if (p.trim()) readMime(p, out, depth + 1); });
      }
      return out;
    }
    if (type.startsWith("message/rfc822") && depth < 10) return readMime(body, out, depth + 1);
    const isHtml = type.startsWith("text/html");
    const isText = type.startsWith("text/plain");
    if ((isHtml && !out.html) || (isText && !out.text)) {
      const decoded = decodeCharset(decodeBody(body, headers["content-transfer-encoding"]), param(headers["content-type"], "charset"));
      if (isHtml) out.html = decoded; else out.text = decoded;
    }
    return out;
  }

  // An mbox file is emails joined together, each starting with a "From " line.
  function splitMbox(raw) {
    return raw.split(/\r?\n(?=From [^\r\n]*\r?\n)/).map(m => m.replace(/^From [^\r\n]*\r?\n/, ""))
      .filter(m => m.trim())
      .map(m => m.replace(/^>(>*From )/gm, "$1"));
  }

  // --------------------------------------------------
  // Receipt parsing
  // --------------------------------------------------

  const ENTITIES = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " ", copy: "©", zwnj: "" };
  const unescapeHtml = s => s.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (m, e) => {
    if (e[0] === "#") return String.fromCodePoint(e[1].toLowerCase() === "x" ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10));
    return ENTITIES[e.toLowerCase()] ?? m;
  });

  function htmlToText(html) {
    return unescapeHtml(html
      .replace(/<(style|script|head|title)\b[^>]*>[\s\S]*?<\/\1>/gi, "")
      .replace(/<br\s*\/?>|<\/(p|div|td|th|tr|h\d|li|table)>/gi, "\n")
      .replace(/<[^>]+>/g, ""));
  }

  // One token per piece of visible text, in reading order. Works for the
  // plain text body (pieces split by new lines and tabs) and for HTML.
  function tokens(text) {
    return text.replace(/<https?:[^>\s]*>/g, "\n").split(/[\r\n\t]+/)
      .map(t => t.replace(/[​-‍͏­﻿]/g, "").replace(/\s+/g, " ").trim())
      .filter(Boolean);
  }

  const MONTHS = ["JANUARY", "FEBRUARY", "MARCH", "APRIL", "MAY", "JUNE", "JULY",
                  "AUGUST", "SEPTEMBER", "OCTOBER", "NOVEMBER", "DECEMBER"];
  const pad = n => String(n).padStart(2, "0");
  const isAmount = t => /^-?\$\d[\d,]*\.\d{2}$/.test(t);
  const amount = t => Number(t.replace(/[$,]/g, ""));

  // "5:39 pm" -> minutes after midnight
  function clockMinutes(t) {
    const m = (t || "").match(/(\d{1,2}):(\d{2})\s*([ap])\.?m/i);
    if (!m) return null;
    return ((Number(m[1]) % 12) + (m[3].toLowerCase() === "p" ? 12 : 0)) * 60 + Number(m[2]);
  }
  const hhmm = mins => (mins == null ? null : `${pad(Math.floor(mins / 60))}:${pad(mins % 60)}`);

  // Street addresses look like "1730 W Wolfram St, Chicago, IL 60657, United States";
  // stations look like "Halsted St & Wrightwood Ave".
  const isAddress = place => /,\s*[A-Z]{2}\s+\d{5}/.test(place) || /United States$/.test(place);

  function parseReceipt({ text = "", html = "" }) {
    // Use the plain text part if it has the receipt; some emails' plain text
    // is only "view this email in a browser", so fall back to the HTML.
    const body = /Your Trip/i.test(text) || !html ? text : htmlToText(html);
    const t = tokens(body);
    const joined = t.join(" ");
    if (!/Your Trip/i.test(joined) && !/api\.lyft\.com\/v1\/staticmap/.test(text + html)) return null;

    const ride = { items: [] };

    // Ride date and start time: "DECEMBER 12, 2026 AT 5:39 PM"
    const d = joined.match(/\b([A-Z]+)\s+(\d{1,2}),\s+(\d{4})\s+AT\s+(\d{1,2}:\d{2}\s*[AP]M)/i);
    if (!d || !MONTHS.includes(d[1].toUpperCase())) return null;
    ride.date = `${d[3]}-${pad(MONTHS.indexOf(d[1].toUpperCase()) + 1)}-${pad(d[2])}`;

    const receiptNo = joined.match(/Receipt #\s*(\d+)/i);
    ride.receipt_number = receiptNo ? receiptNo[1] : null;
    ride.bike_number = t.find(x => /^\d{3}-\d{4}$/.test(x)) || null;

    // Charges: label followed by an amount, between "Thanks for riding" and
    // "Member savings" / "Your Trip".
    const from = Math.max(0, t.findIndex(x => /Thanks for riding/i.test(x)));
    let to = t.findIndex((x, i) => i > from && /^(Member savings|Your Trip)$/i.test(x));
    if (to < 0) to = t.length;
    for (let i = from; i < to - 1; i++) {
      if (!isAmount(t[i]) && isAmount(t[i + 1])) {
        const label = t[i];
        if (/^\d{1,2}\/\d{1,2}\/\d{4}$/.test(label) || /billing date/i.test(label)) continue;
        ride.items.push({ label, amount: amount(t[i + 1]) });
        i++;
      }
    }
    const total = joined.match(/total:\s*(-?\$\d[\d,]*\.\d{2})/i);
    const sum = ride.items.reduce((a, it) => a + it.amount, 0);
    ride.total = total ? amount(total[1]) : Math.round(sum * 100) / 100;
    const items = re => ride.items.filter(it => re.test(it.label)).reduce((a, it) => a + it.amount, 0);
    ride.parking_fee = items(/parking fee/i);
    ride.tax = items(/tax/i);
    ride.credits = ride.items.filter(it => it.amount < 0).reduce((a, it) => a + it.amount, 0);

    // "Ebike ride ($0.20 per min for 6 min)"
    const rideLine = ride.items.find(it => /\bride\b/i.test(it.label)) ||
                     { label: t.find(x => /\bride\b.*\bmin\b/i.test(x)) || "" };
    const type = rideLine.label.match(/^(.*?)\s*ride\b/i);
    ride.bike_type = type && type[1] ? type[1].trim() : null;
    const billed = rideLine.label.match(/for\s+(\d+)\s*min/i);
    ride.billed_min = billed ? Number(billed[1]) : null;

    const saved = t.findIndex(x => /^Saved this trip$/i.test(x));
    ride.savings = saved >= 0 && isAmount(t[saved + 1] || "") ? amount(t[saved + 1]) : 0;

    // Your Trip: <place> Start <time> <place> End <time>
    const s = t.findIndex(x => x === "Start");
    const e = t.findIndex((x, i) => i > s && x === "End");
    ride.start_place = s > 0 ? t[s - 1] : null;
    ride.end_place = e > 0 ? t[e - 1] : null;
    const startMin = s >= 0 ? clockMinutes(t[s + 1]) : null;
    const endMin = e >= 0 ? clockMinutes(t[e + 1]) : null;
    const headerMin = clockMinutes(d[4]);
    ride.start_minute = startMin ?? headerMin;
    ride.start_time = hhmm(ride.start_minute);
    ride.end_time = hhmm(endMin);
    ride.start_is_address = !!ride.start_place && isAddress(ride.start_place);
    ride.end_is_address = !!ride.end_place && isAddress(ride.end_place);

    // Duration: billed minutes when given (whole minutes, rounded up),
    // otherwise end time minus start time (past midnight wraps).
    let clock = null;
    if (ride.start_minute != null && endMin != null) clock = (endMin - ride.start_minute + 1440) % 1440;
    ride.duration_min = ride.billed_min ?? clock;

    // Route: the map image's address carries start, end and the GPS path.
    const url = (text + " " + html).match(/https:\/\/api\.lyft\.com\/v1\/staticmap\/[^\s"'<>]+/);
    ride.route = [];
    if (url) {
      const q = new URLSearchParams(unescapeHtml(url[0]).split("?")[1] || "");
      const num = k => (q.get(k) == null || q.get(k) === "" ? null : Number(q.get(k)));
      if (num("origin_lat") != null) ride.origin = [num("origin_lat"), num("origin_lng")];
      if (num("dest_lat") != null) ride.dest = [num("dest_lat"), num("dest_lng")];
      const poly = q.get("polyline");
      if (poly) {
        try { ride.route = decodePolyline(poly); } catch { ride.route = []; }
      }
    }
    if (!ride.route.length && ride.origin && ride.dest) ride.route = [ride.origin, ride.dest];
    ride.distance_m = distanceMeters(ride.route);
    return ride;
  }

  // --------------------------------------------------
  // Route math
  // --------------------------------------------------

  // Google's encoded polyline format, 5 decimal places.
  function decodePolyline(encoded, precision = 5) {
    const points = [];
    let index = 0, lat = 0, lng = 0;
    const factor = 10 ** precision;
    while (index < encoded.length) {
      for (let k = 0; k < 2; k++) {
        let result = 0, shift = 0, b;
        do {
          if (index >= encoded.length) throw new Error("Bad polyline");
          b = encoded.charCodeAt(index++) - 63;
          result |= (b & 0x1F) << shift;
          shift += 5;
        } while (b >= 0x20);
        const delta = result & 1 ? ~(result >> 1) : result >> 1;
        if (k === 0) lat += delta; else lng += delta;
      }
      points.push([lat / factor, lng / factor]);
    }
    return points;
  }

  function haversine([lat1, lng1], [lat2, lng2]) {
    const R = 6371008.8;
    const toRad = x => (x * Math.PI) / 180;
    const p1 = toRad(lat1), p2 = toRad(lat2);
    const h = Math.sin((p2 - p1) / 2) ** 2 +
              Math.cos(p1) * Math.cos(p2) * Math.sin(toRad(lng2 - lng1) / 2) ** 2;
    return 2 * R * Math.asin(Math.sqrt(h));
  }

  function distanceMeters(points) {
    let total = 0;
    for (let i = 1; i < points.length; i++) total += haversine(points[i - 1], points[i]);
    return total;
  }

  // --------------------------------------------------
  // Files
  // --------------------------------------------------

  // Returns one entry per email in the file: {ride} for a Divvy receipt,
  // {skipped: subject} for any other email, {error: message} if unreadable.
  function readFile(name, buffer) {
    const lower = name.toLowerCase();
    try {
      let emails;
      if (lower.endsWith(".msg")) {
        emails = [readMsg(buffer)];
      } else {
        const raw = latin1.decode(new Uint8Array(buffer));
        emails = (lower.endsWith(".mbox") || /^From [^\r\n]*\r?\n/.test(raw)) ? splitMbox(raw).map(m => readMime(m)) : [readMime(raw)];
      }
      return emails.map(em => {
        const ride = parseReceipt(em);
        return ride ? { ride } : { skipped: em.subject || "(no subject)" };
      });
    } catch (err) {
      return [{ error: err.message || String(err) }];
    }
  }

  return { readFile, readMsg, readMime, splitMbox, parseReceipt, decodePolyline,
           distanceMeters, haversine, htmlToText };
})();

if (typeof module !== "undefined") module.exports = Receipts;
