// The data page.
const { el, get, fmt, compact, ago } = NY;
NY.header("data");
const day = (v) => (v ? String(v).slice(0, 10) : "");
(async () => {
  let d;
  try { d = await get("api/freshness"); }
  catch (e) { document.getElementById("tables").replaceChildren(el("div", { class: "error-box" }, e.message)); return; }
  const rows = d.tables.map((t) => el("tr", {},
    el("td", {}, el("span", { class: `status ${t.is_stale || t.is_source_late ? "stale" : "ok"}`, title: t.is_stale ? "Our load is behind schedule" : t.is_source_late ? "Our load works, but the source has not published anything new" : "Loaded on schedule" }, t.is_stale ? "Late" : t.is_source_late ? "Source late" : "Fresh")),
    el("td", {}, el("strong", {}, t.table), el("div", { class: "hint" }, t.domain)),
    el("td", {}, t.cadence || ""),
    el("td", {}, t.coverage_start ? `${day(t.coverage_start)} to ${day(t.coverage_end)}` : el("span", { class: "hint" }, "reference table")),
    el("td", { class: "num" }, compact(t.rows)),
    el("td", {}, t.last_success_at ? ago(t.last_success_at) : "")));
  document.getElementById("tables").replaceChildren(el("div", { class: "table-wrap" }, el("table", { class: "data" },
    el("thead", {}, el("tr", {}, ["", "Table", "Loaded", "Covers", "Rows", "Last load"].map((h, i) => el("th", { class: i === 4 ? "num" : null }, h)))),
    el("tbody", {}, rows))));
  if ((d.incidents || []).length) {
    document.getElementById("now").hidden = false;
    document.getElementById("incidents").append(...d.incidents.map((i) => el("li", {}, el("strong", {}, i.source), ` ${i.text}, since ${day(i.since)}.`)));
  }
  const gaps = document.getElementById("gaps");
  if (!d.gaps.length) gaps.append(el("p", { class: "hint" }, "No gaps recorded."));
  else gaps.append(NY.table(["Source", "Feed", "From", "To", "Minutes", "Reason"],
    d.gaps.map((g) => [g.source, g.feed, String(g.start).slice(0, 16), String(g.end).slice(0, 16), g.minutes, g.reason || ""])));
})();
