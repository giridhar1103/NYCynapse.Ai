// The catalog page.
const { el, get, bullet } = NY;
NY.header("catalog");
(async () => {
  let c;
  try { c = await get("api/catalog"); }
  catch (e) { document.getElementById("areas").replaceChildren(el("div", { class: "error-box" }, e.message)); return; }
  document.getElementById("version").textContent =
    `${c.workspaces.length} areas, ${c.models.length} tables, ${c.metrics.length} metrics, ${c.relationships} join paths. Catalog version ${c.version}.`;
  const byName = Object.fromEntries(c.models.map((m) => [m.name, m]));
  const modelItem = (m) => {
    const info = byName[m];
    return el("li", {}, info ? info.label || m : m, info && info.grain ? el("span", { class: "hint" }, ` · ${info.grain}`) : null);
  };
  document.getElementById("areas").replaceChildren(...c.workspaces.map((w) => el("div", { class: "card board" },
    el("h3", {}, bullet(w.id, true), w.label),
    el("p", { class: "hint", style: "margin:0 0 10px" }, w.description),
    el("ul", { style: "margin:0;padding-left:18px;font-size:14px" }, w.models.map(modelItem)))));
  const area = Object.fromEntries(c.models.map((m) => [m.name, m.workspace]));
  document.getElementById("metrics").replaceChildren(el("div", { class: "table-wrap" }, el("table", { class: "data" },
    el("thead", {}, el("tr", {}, ["", "Metric", "Meaning", "Unit", "Adds up"].map((h) => el("th", {}, h)))),
    el("tbody", {}, c.metrics.map((m) => el("tr", {},
      el("td", {}, bullet(area[m.sources[0]])),
      el("td", {}, el("strong", {}, m.label)),
      el("td", { style: "white-space:normal;min-width:280px" }, m.description),
      el("td", {}, m.unit || ""),
      el("td", {}, m.additivity === "additive" ? "yes" : m.additivity === "semi_additive" ? "not over time" : "no")))))));
})();
