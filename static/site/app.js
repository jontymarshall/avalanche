// The static copy of the Avalanche dashboard: everything comes from the files export.py writes in data/.
"use strict";

const $ = (id) => document.getElementById(id);
const DASH = "–";
const PALETTE = ["#e8590c", "#1c7ed6", "#2f9e44", "#9775fa", "#f08c00", "#0c8599", "#d6336c", "#868e96"];
const AXIS = "#868e96";
const GRID = "rgba(134,142,150,0.25)";
const DUST_MODEL_COLUMNS = ["disk_size_exponent", "disk_amin_um"];

let index, table;

// ---------- small helpers (text is always set as text, never as HTML) ----------
function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) node[key] = value;
  node.append(...children);
  return node;
}

async function load(path) {
  const response = await fetch(path);
  if (!response.ok) throw new Error(`${path}: ${response.status}`);
  return response.json();
}

function rowsTable(rows, rowClass) {
  if (!rows.length) return el("p", { className: "muted", textContent: "Nothing stored yet." });
  const head = el("thead", {}, el("tr", {}, ...Object.keys(rows[0]).map((k) => el("th", { textContent: k }))));
  const body = el("tbody", {}, ...rows.map((row) =>
    el("tr", { className: (rowClass && rowClass(row)) || "" },
      ...Object.values(row).map((v) => el("td", { textContent: v })))));
  return el("div", { className: "scroll" }, el("table", {}, head, body));
}

function pairs(rows, empty) {
  if (!rows.length) return el("p", { className: "muted", textContent: empty });
  return el("dl", {}, ...rows.flatMap(([k, v]) => [el("dt", { textContent: k }), el("dd", { textContent: v })]));
}

const notice = (text, kind = "") => $("message").replaceChildren(el("div", { className: `notice ${kind}`, textContent: text }));

// ---------- finding a star by name (the same rules as avalanchedb.names.name_key) ----------
function nameKey(name) {
  let text = name.normalize("NFKC").trim().toLowerCase().replaceAll("_", " ");
  text = text.normalize("NFD").replace(/\p{M}/gu, "");
  text = text.replace(/^(?:(?:\*\*|\*|v\*)\s*|name\s+)+/, "");
  // constellations named in two words ("canis majoris") are shortened before the name is cut into pieces
  for (const [pattern, short] of index.two_words) text = text.replace(new RegExp(pattern, "g"), short);
  const pieces = text.match(/\p{L}+|\p{N}+|[^\s\p{L}\p{N}_]/gu) || [];
  const out = [];
  for (let piece of pieces) {
    if (/^\p{N}+$/u.test(piece)) {
      if (out[out.length - 1] !== ".") piece = piece.replace(/^0+/, "") || "0";
    } else {
      piece = index.greek[piece] || index.constellations[piece] || piece;
    }
    out.push(piece);
  }
  return out.join("");
}

const findStar = (name) => index.exact[name.trim().toLowerCase()] ?? index.keys[nameKey(name)];

// ---------- the single-star page ----------
async function showStar(name) {
  $("content").hidden = true;
  $("download").hidden = true;
  $("message").replaceChildren();
  $("name").value = name;
  if (!name) return notice("Enter a star name to see what the database holds about it.");
  const id = findStar(name);
  if (id === undefined) return notice(`${name} is not in this copy of the database.`);
  const star = await load(`data/stars/${id}.json`);
  if (location.hash !== `#/star/${encodeURIComponent(name)}`) return; // the visitor has moved on
  $("content").hidden = false;
  $("download").hidden = false;
  $("download").href = `data/records/${id}.json`;
  $("download").download = `${star.name.replace(/[^A-Za-z0-9._-]+/g, "_").replace(/^_|_$/g, "")}.json`;
  $("summary").replaceChildren(pairs(star.summary, ""));
  $("disk").replaceChildren(pairs(star.disk, "No disk stored."));
  const sub = (title, rows) => [el("h3", { textContent: title }),
    rows.length ? rowsTable(rows) : el("p", { className: "muted", textContent: "Not fitted." })];
  $("fits").replaceChildren(...(star.fitted
    ? [...sub("Modified blackbody", star.blackbody), ...sub("Dust model (artefact)", star.dust)]
    : [el("p", { className: "muted", textContent: "No SED fit." })]));
  $("observations").replaceChildren(rowsTable(star.observations));
  $("photometry").replaceChildren(rowsTable(star.photometry, (r) => (r["used in fit"] === "no" ? "dim" : "")));
  $("catalogs").replaceChildren(rowsTable(star.catalogs, (r) => ({ "no match": "dim", error: "bad" })[r.status]));
  $("photometry-title").textContent = `Photometry (${star.photometry.length} points)`;
  $("catalogs-title").textContent = `Catalog queries (${star.catalogs.length})`;
  const { data, layout, wave } = star.figure;
  for (const trace of data) if (trace.x === "wave") trace.x = wave;
  Plotly.react("sed", data, layout, { displaylogo: false, responsive: true });
}

// ---------- numbers and column titles ----------
function number(value, digits = 4) {
  if (value === null || value === undefined) return DASH;
  if (value === 0) return "0";
  const places = Math.min(Math.max(digits - 1 - Math.floor(Math.log10(Math.abs(value))), 0), 15);
  const text = value.toFixed(places);
  return text.includes(".") ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
}

const SUPER = { "-": "⁻", 0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹" };
const power = (e) => (e ? "×10" + [...String(e)].map((c) => SUPER[c]).join("") : "");

function title(name, exponent = table.columns[name].exponent || 0) {
  const { label, unit } = table.columns[name];
  const inside = [power(exponent), unit].filter(Boolean).join(" ");
  return inside ? `${label} (${inside})` : label;
}

function exponentFor(name, values) {
  if (table.columns[name].exponent !== null) return table.columns[name].exponent;
  const sizes = values.filter((v) => v).map(Math.abs).sort((a, b) => a - b);
  if (!sizes.length) return 0;
  const mid = Math.floor(sizes.length / 2);
  const typical = sizes.length % 2 ? sizes[mid] : (sizes[mid - 1] + sizes[mid]) / 2;
  return typical >= 0.01 && typical < 10000 ? 0 : 3 * Math.floor(Math.log10(typical) / 3);
}

function cell(name, value) {
  if (value === null) return DASH;
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (typeof value === "number") return number(value / 10 ** (table.columns[name].exponent || 0));
  return String(value);
}

// ---------- the sample page ----------
const state = { sort: "main_id", desc: false, page: 0, columns: [] };

// Row numbers of the stars that pass the survey, name and column filters, in the sorted order.
function matching() {
  const { data } = table;
  const survey = index.surveys.find((s) => s.key === $("survey").value);
  const members = survey && new Set(survey.ids);
  const wanted = $("q").value.trim().toLowerCase();
  const named = wanted && new Set(Object.entries(index.exact).filter(([n]) => n.includes(wanted)).map(([, id]) => id));
  const bounds = [...$("filters").children].map((row) => {
    const [column, low, high] = row.children;
    const scale = 10 ** (table.columns[column.value]?.exponent || 0);
    const read = (box) => (box.value.trim() === "" || Number.isNaN(Number(box.value)) ? null : Number(box.value) * scale);
    return { column: column.value, low: read(low), high: read(high) };
  }).filter((b) => b.column && (b.low !== null || b.high !== null));
  const rows = data.star_id.map((_, i) => i).filter((i) =>
    (!members || members.has(data.star_id[i])) && (!named || named.has(data.star_id[i])) &&
    bounds.every(({ column, low, high }) => {
      const value = data[column][i];
      return value !== null && (low === null || value >= low) && (high === null || value <= high);
    }));
  const values = data[state.sort];
  return rows.sort((a, b) => {
    const [x, y] = [values[a], values[b]];
    if (x === null || y === null) return (x === null) - (y === null); // empty values last
    const order = typeof x === "number" ? x - y : String(x).localeCompare(String(y));
    return state.desc ? -order : order;
  });
}

const starLink = (name) => el("a", { href: `#/star/${encodeURIComponent(name)}`, textContent: name });

function showTable(rows) {
  const size = Number($("size").value);
  state.page = Math.min(Math.max(state.page, 0), Math.max(Math.ceil(rows.length / size) - 1, 0));
  const offset = state.page * size;
  const shown = rows.slice(offset, offset + size);
  $("status").textContent = rows.length ? `Stars ${offset + 1}–${offset + shown.length} of ${rows.length}` : "No stars match.";
  const heading = (name, text) => el("th", {}, el("button", {
    textContent: text + (state.sort === name ? (state.desc ? " ▼" : " ▲") : ""),
    onclick: () => { state.desc = state.sort === name && !state.desc; state.sort = name; state.page = 0; update(); },
  }));
  const head = el("thead", {}, el("tr", {}, heading("main_id", "Name"), ...state.columns.map((c) => heading(c, title(c)))));
  const body = el("tbody", {}, ...shown.map((i) => el("tr", {},
    el("td", {}, starLink(table.data.main_id[i])),
    ...state.columns.map((c) => el("td", { textContent: cell(c, table.data[c][i]) })))));
  $("table").replaceChildren(el("div", { className: "scroll rows10" }, el("table", {}, head, body)));
}

function downloadCsv() {
  const names = ["main_id", ...state.columns];
  const quote = (v) => {
    if (v === null) return "";
    let text = String(v);
    if (typeof v === "string" && /^[=+\-@]/.test(text)) text = `'${text}`; // not a spreadsheet formula
    return /[",\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
  };
  const lines = [names.join(","), ...matching().map((i) => names.map((n) => quote(table.data[n][i])).join(","))];
  const url = URL.createObjectURL(new Blob([lines.join("\n") + "\n"], { type: "text/csv" }));
  el("a", { href: url, download: "avalanche_stars.csv" }).click();
  URL.revokeObjectURL(url);
}

function axes(xTitle, yTitle, logX, logY) {
  const axis = { gridcolor: GRID, zeroline: false, linecolor: AXIS };
  return {
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", margin: { l: 64, r: 16, t: 24, b: 56 },
    hovermode: "closest", font: { color: AXIS }, legend: { font: { size: 11 } },
    xaxis: { ...axis, title: { text: xTitle }, type: logX ? "log" : "linear" },
    yaxis: { ...axis, title: { text: yTitle }, type: logY ? "log" : "linear" },
  };
}

function scatter(rows) {
  const [x, y, colour] = [$("x").value, $("y").value, $("colour").value];
  const { data, columns } = table;
  const pick = (name) => rows.map((i) => data[name][i]);
  const [expX, expY] = [exponentFor(x, pick(x)), exponentFor(y, pick(y))];
  const [logX, logY] = [$("logx").checked, $("logy").checked];
  const keep = rows.filter((i) => data[x][i] !== null && data[y][i] !== null &&
    (!logX || data[x][i] > 0) && (!logY || data[y][i] > 0));
  const marked = [x, y, colour].some((n) => DUST_MODEL_COLUMNS.includes(n)) && data.disk_model_radius;
  const errors = (name, exponent, chosen) => {
    const pair = columns[name].errors;
    if (!pair || !data[pair[0]] || !data[pair[1]]) return undefined;
    const bar = (c) => chosen.map((i) => (data[c][i] || 0) / 10 ** exponent);
    return { type: "data", symmetric: false, thickness: 1, width: 0, array: bar(pair[1]), arrayminus: bar(pair[0]),
      color: "rgba(134,142,150,0.55)" };
  };
  const trace = (chosen, name, marker) => ({
    type: "scatter", mode: "markers", name: name || "stars", showlegend: name !== null,
    x: chosen.map((i) => data[x][i] / 10 ** expX), y: chosen.map((i) => data[y][i] / 10 ** expY),
    text: chosen.map((i) => data.main_id[i]), error_x: errors(x, expX, chosen), error_y: errors(y, expY, chosen),
    marker: { size: 8, ...marker, ...(marked && { symbol: chosen.map((i) => (data.disk_model_radius[i] === "assumed" ? "circle-open" : "circle")) }) },
    hovertemplate: `%{text}<br>${columns[x].label}: %{x:.4~r}<br>${columns[y].label}: %{y:.4~r}<extra></extra>`,
  });
  const traces = [];
  if (colour && columns[colour].kind === "number") {
    const exp = exponentFor(colour, pick(colour));
    const without = keep.filter((i) => data[colour][i] === null);
    const having = keep.filter((i) => data[colour][i] !== null);
    if (without.length) traces.push(trace(without, "no value", { color: AXIS, opacity: 0.5 }));
    traces.push(trace(having, null, { color: having.map((i) => data[colour][i] / 10 ** exp), colorscale: "Viridis",
      showscale: true, colorbar: { title: { text: title(colour, exp) }, thickness: 12 } }));
  } else if (colour) {
    const groups = new Map();
    for (const i of keep) {
      const label = cell(colour, data[colour][i]);
      groups.set(label, [...(groups.get(label) || []), i]);
    }
    [...groups.keys()].sort().forEach((label, n) => traces.push(trace(groups.get(label), label, { color: PALETTE[n % PALETTE.length] })));
  } else {
    traces.push(trace(keep, null, { color: PALETTE[1] }));
  }
  const layout = axes(title(x, expX), title(y, expY), logX, logY);
  layout.annotations = [{ text: `${keep.length} stars`, xref: "paper", yref: "paper", x: 0, y: 1.08, showarrow: false, font: { size: 11 } }];
  if (marked) {
    for (const [symbol, name] of [["circle", "resolved radius"], ["circle-open", "assumed radius"]])
      traces.push({ type: "scatter", mode: "markers", name, x: [null], y: [null], marker: { size: 8, symbol, color: AXIS } });
    layout.showlegend = true;
    layout.legend = { orientation: "h", x: 1, xanchor: "right", y: 1.02, yanchor: "bottom" };
  }
  Plotly.react("scatter", traces, layout, { displaylogo: false, responsive: true });
  $("scatter").removeAllListeners("plotly_click");
  $("scatter").on("plotly_click", (event) => {
    const name = event.points[0].text;
    if (name) location.hash = `#/star/${encodeURIComponent(name)}`;
  });
}

function histogram(rows) {
  const column = $("hcol").value;
  const { data } = table;
  const log = $("hlog").checked;
  const exp = exponentFor(column, rows.map((i) => data[column][i]));
  const kept = rows.filter((i) => data[column][i] !== null && (!log || data[column][i] > 0));
  const values = kept.map((i) => data[column][i] / 10 ** exp);
  const layout = axes(title(column, exp), "Number of stars", log, false);
  const bins = Math.min(Math.max(Math.trunc(Number($("bins").value)) || 20, 2), 200);
  const traces = [];
  if (values.length) {
    let low = Math.min(...values), high = Math.max(...values);
    if (log) [low, high] = [Math.log10(low), Math.log10(high * (1 + 1e-9))];
    else if (high <= low) high = low + 1;
    const edges = Array.from({ length: bins + 1 }, (_, k) => low + ((high - low) * k) / bins).map((e) => (log ? 10 ** e : e));
    const count = (chosen) => {
      const counts = new Array(bins).fill(0);
      for (const v of chosen) {
        const k = edges.findIndex((edge, n) => n > 0 && v < edge);
        counts[k === -1 ? bins - 1 : k - 1] += 1;
      }
      return counts;
    };
    const bar = (chosen, name, fill) => ({
      type: "bar", name, x: edges.slice(1).map((e, k) => (e + edges[k]) / 2), width: edges.slice(1).map((e, k) => e - edges[k]),
      y: count(chosen), marker: { color: fill, line: { color: PALETTE[1], width: name ? 1.5 : 0 } },
      hovertemplate: `%{x:.4~r}: %{y} stars<extra>${name || ""}</extra>`,
    });
    if (DUST_MODEL_COLUMNS.includes(column) && data.disk_model_radius) {
      const assumed = kept.map((i) => data.disk_model_radius[i] === "assumed");
      traces.push(bar(values.filter((_, n) => !assumed[n]), "resolved radius", PALETTE[1]),
        bar(values.filter((_, n) => assumed[n]), "assumed radius", "rgba(0,0,0,0)"));
      Object.assign(layout, { barmode: "stack", showlegend: true, legend: { orientation: "h", x: 1, xanchor: "right", y: 1.02, yanchor: "bottom" } });
    } else {
      traces.push(bar(values, "", PALETTE[1]));
    }
  }
  Plotly.react("histogram", traces, layout, { displaylogo: false, responsive: true });
}

function update() {
  const survey = index.surveys.find((s) => s.key === $("survey").value);
  $("survey-info").textContent = survey
    ? `${survey.name || ""} · ${survey.stars} stars · ${(survey.bibcodes || []).toString().replaceAll(",", ", ")}` : "";
  const rows = matching();
  showTable(rows);
  scatter(rows);
  histogram(rows);
}

const menuColumns = (numbersOnly) => Object.keys(table.columns).filter((n) =>
  n !== "star_id" && n !== "main_id" && table.columns[n].menu && (!numbersOnly || table.columns[n].kind === "number"));

function options(select, names, chosen, none) {
  select.replaceChildren(...(none ? [el("option", { value: "", textContent: none })] : []),
    ...names.map((n) => el("option", { value: n, textContent: title(n) })));
  select.value = names.includes(chosen) ? chosen : none ? "" : names[0];
}

function addFilter() {
  const column = el("select");
  options(column, menuColumns(true), "", "filter on column…");
  const changed = () => { state.page = 0; update(); };
  const low = el("input", { placeholder: "min", className: "bound", onchange: changed });
  const high = el("input", { placeholder: "max", className: "bound", onchange: changed });
  column.onchange = changed;
  $("filters").append(el("div", { className: "filter-row" }, column, low, high));
}

function buildSample() {
  // surveys, each followed by its subsets
  const item = (s, indent) => el("option", { value: s.key, textContent: `${indent}${s.alias || s.key} (${s.stars})` });
  const list = [el("option", { value: "", textContent: "all exported stars" })];
  for (const survey of index.surveys.filter((s) => !s.parent)) {
    list.push(item(survey, ""));
    list.push(...index.surveys.filter((s) => s.parent === survey.key).map((s) => item(s, "  └ ")));
  }
  $("survey").replaceChildren(...list);
  const reasons = index.surveys.find((s) => s.alias === "REASONS" && s.stars);
  $("survey").value = reasons ? reasons.key : "";

  state.columns = table.defaults.filter((c) => c in table.columns);
  $("columns").replaceChildren(...menuColumns(false).map((name) => {
    const box = el("input", { type: "checkbox", value: name, checked: state.columns.includes(name) });
    box.onchange = () => {
      state.columns = box.checked ? [...state.columns, name] : state.columns.filter((c) => c !== name);
      update();
    };
    return el("label", {}, box, ` ${title(name)}`);
  }));
  options($("x"), menuColumns(true), "lstar");
  options($("y"), menuColumns(true), "disk_fractional_luminosity");
  options($("colour"), menuColumns(false), "", "(none)");
  options($("hcol"), menuColumns(true), "distance_pc");
  for (const id of ["survey", "q", "size", "x", "y", "colour", "logx", "logy", "hcol", "bins", "hlog"])
    $(id).onchange = () => { state.page = 0; update(); };
  $("add-filter").onclick = () => { if ($("filters").children.length < 6) addFilter(); };
  $("previous").onclick = () => { state.page -= 1; showTable(matching()); };
  $("next").onclick = () => { state.page += 1; showTable(matching()); };
  $("csv").onclick = downloadCsv;
  addFilter();
}

// ---------- which page the address shows: #/star/<name> or #/sample ----------
let sampleBuilt = false;

async function route() {
  const sample = location.hash.startsWith("#/sample");
  $("page-star").hidden = sample;
  $("page-sample").hidden = !sample;
  $("nav-star").className = sample ? "" : "current";
  $("nav-sample").className = sample ? "current" : "";
  try {
    if (!sample) {
      const match = location.hash.match(/^#\/star\/(.+)$/);
      return await showStar(match ? decodeURIComponent(match[1]) : "");
    }
    table ||= await load("data/table.json");
    if (!sampleBuilt) {
      buildSample();
      sampleBuilt = true;
    }
    update();
  } catch (error) {
    notice(`The data could not be read: ${error.message}. Run export.py, then serve this folder over HTTP.`, "error");
  }
}

async function start() {
  index = await load("data/index.json");
  $("star-names").replaceChildren(...Object.values(index.names).sort().map((n) => el("option", { value: n })));
  $("footer").textContent = `A read-only copy of the Avalanche database, exported ${index.exported}. Data from SIMBAD, VizieR, the Gaia archive and the cited papers.`;
  $("search").onsubmit = (event) => {
    event.preventDefault();
    location.hash = `#/star/${encodeURIComponent($("name").value.trim())}`;
  };
  window.onhashchange = route;
  await route();
}

start().catch((error) => notice(`The data could not be read: ${error.message}. Run export.py first.`, "error"));
