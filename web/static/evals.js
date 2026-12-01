// The evals page.
const { el, get } = NY;
NY.header("evals");
const SPLITS = [["holdout", "Holdout", "Never seen while building. The honest number."],
  ["dev", "Development", "Questions used while building, one run per model. Holdout results are being produced."],
  ["regression", "Regression", "Earlier mistakes, kept so they stay fixed."]];
const pct = (v) => (v == null ? "n/a" : (v * 100).toFixed(1).replace(/\.0$/, "") + "%");
const CAT = { single_table: "One table", temporal: "Dates and periods", grounding: "Names and values",
  geographic: "Places", multi_join: "Joins", cross_domain: "Across sources", live: "Live feeds",
  ambiguous: "Needs clarifying", unsupported: "Data not available", non_data: "Not a data question",
  adversarial: "Unsafe requests" };
const VENDOR = (m) => (m.startsWith("claude") ? "c2" : m.startsWith("gpt") ? "c3" : "c1");

function bar(est, color, faded) {
  const v = est && est.value != null ? est.value : 0;
  const track = el("div", { class: "track ci" },
    el("span", { style: `width:${v * 100}%;background:var(--${color});opacity:${faded ? 0.45 : 1}` }));
  if (est && est.low != null) {
    track.append(el("i", { style: `left:${est.low * 100}%;width:${(est.high - est.low) * 100}%` }));
  }
  return track;
}

(async () => {
  let summary;
  try { summary = await get("api/evals"); }
  catch (e) { document.getElementById("splits").replaceChildren(el("div", { class: "error-box" }, e.message)); return; }
  const box = document.getElementById("splits");
  box.replaceChildren();
  const groups = (summary.groups || []).filter((g) => g.series === "current");
  if (!groups.length) { box.append(el("p", { class: "hint" }, "Results are being produced. Check back soon.")); return; }
  for (const [split, title, note] of SPLITS) {
    const gs = groups.filter((g) => g.split === split);
    if (!gs.length) continue;
    const by = {};
    for (const g of gs) (by[g.model] = by[g.model] || { label: g.model_label, model: g.model })[g.system] = g;
    const models = Object.values(by).filter((m) => m.e4 || m.e0)
      .sort((a, b) => ((b.e4 || b.e0).accuracy.value - (a.e4 || a.e0).accuracy.value));
    const paired = (summary.paired || []).filter((p) => p.series === "current" && p.split === split && p.kind === "build");
    const test = (m) => paired.find((p) => p.a === `${m}/e0` && p.b === `${m}/e4`);

    const rows = models.map((m) => {
      const t = test(m.model);
      const gain = m.e0 && m.e4 ? m.e4.accuracy.value - m.e0.accuracy.value : null;
      const sig = t && t.p_value < 0.05;
      return el("div", { class: "lb-row" },
        el("div", { class: "lb-name" }, el("span", { class: `dot ${VENDOR(m.model)}` }), m.label),
        el("div", { class: "lb-bars" },
          el("div", { class: "lb-line" }, el("span", { class: "lb-k" }, "Pipeline"), bar(m.e4 && m.e4.accuracy, VENDOR(m.model)), el("b", {}, pct(m.e4 && m.e4.accuracy.value))),
          el("div", { class: "lb-line" }, el("span", { class: "lb-k" }, "Bare"), bar(m.e0 && m.e0.accuracy, VENDOR(m.model), true), el("span", {}, pct(m.e0 && m.e0.accuracy.value)))),
        el("div", { class: "lb-gain" + (sig ? " sig" : "") }, gain == null ? "" : (gain >= 0 ? "+" : "") + (gain * 100).toFixed(1),
          el("small", {}, sig ? "points, significant" : "points")));
    });

    const metrics = [
      ["Right answer", (g) => pct(g.accuracy.value)],
      ["Right answer, all columns exact", (g) => pct(g.strict_accuracy.value)],
      ["Answered when it should have declined", (g) => pct(g.answered_should_decline.value)],
      ["Declined an answerable question", (g) => pct(g.declined_answerable.value)],
      ["Query ran", (g) => pct(g.query_ran)],
      ["Median time", (g) => (g.latency_ms_p50 == null ? "n/a" : (g.latency_ms_p50 / 1000).toFixed(1) + " s")],
      ["Slowest 5%", (g) => (g.latency_ms_p95 == null ? "n/a" : (g.latency_ms_p95 / 1000).toFixed(0) + " s")],
      ["Model cost per question", (g) => "$" + (g.cost_usd_per_question || 0).toFixed(3)],
    ];
    const withE4 = models.filter((m) => m.e4);
    const head = el("tr", {}, el("th", {}, "Full pipeline"), withE4.map((m) => el("th", { class: "num" }, m.label)));
    const body = metrics.map(([label, f]) => el("tr", {}, el("td", {}, label), withE4.map((m) => el("td", { class: "num" }, f(m.e4)))));

    const cats = [...new Set(withE4.flatMap((m) => Object.keys(m.e4.by_category || {})))];
    const catTable = el("table", { class: "data" },
      el("thead", {}, el("tr", {}, el("th", {}, "Question type"), withE4.map((m) => el("th", { class: "num" }, m.label)))),
      el("tbody", {}, cats.map((c) => el("tr", {},
        el("td", {}, `${CAT[c] || c} `, el("span", { class: "hint" }, `(${(withE4[0].e4.by_category[c] || {}).n || 0})`)),
        withE4.map((m) => el("td", { class: "num" }, pct((m.e4.by_category[c] || {}).accuracy)))))));

    const any = gs[0];
    box.append(el("section", { class: "block" },
      el("h2", { class: "rule" }, `${title} · ${any.cases} questions`),
      el("p", { class: "hint", style: "margin-top:-6px" }, note),
      el("div", { class: "legend hint" },
        el("span", {}, el("span", { class: "dot c2" }), "Anthropic"), el("span", {}, el("span", { class: "dot c3" }), "OpenAI"),
        el("span", {}, el("span", { class: "dot c1" }), "Google"), el("span", {}, "Thin band: 95% interval")),
      el("div", { class: "lb" }, rows),
      el("h3", { style: "margin-top:34px" }, "Detail, full pipeline"),
      el("div", { class: "table-wrap" }, el("table", { class: "data" }, el("thead", {}, head), el("tbody", {}, body))),
      el("h3", { style: "margin-top:34px" }, "By question type, full pipeline"),
      el("div", { class: "table-wrap" }, catTable),
      el("p", { class: "hint" }, `${summary.method.interval}. Gains are tested with ${summary.method.paired_test}. ` +
        `Costs are at each vendor's list price. Lake snapshot ${any.snapshot}.`)));
  }
})();
