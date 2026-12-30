// The guide overlay: opens over the landing page, streams one turn at a time from /api/chat,
// draws each tool call as it runs (with errors and recoveries), renders the answer and its
// sources as plain text, and keeps the conversation to a question and five follow-ups.

import { GuideMap, wxIcon } from "./map.js?v=13";

const { el, url } = NY;
const TOOL = {
  ask_lake: ["L", "lake", "City data lake"], lake_freshness: ["L", "lake", "Lake freshness"],
  weather: ["W", "live", "Live weather"], road_speeds: ["R", "live", "Road sensors"],
  road_events: ["R", "live", "511NY road events"], subway_alerts: ["S", "live", "Subway alerts"],
  find_place: ["P", "live", "Place search"], open_data: ["O", "live", "NYC Open Data"],
  area_stats: ["C", "live", "Census by neighborhood"],
  trip_plan: ["T", "live", "Trip planner"], citibike_now: ["B", "live", "Citi Bike now"], nearby: ["N", "live", "Restrooms and fountains"], opening_hours: ["H", "live", "Opening hours"], restaurant_inspections: ["I", "live", "Restaurant inspections"], alerts_near: ["!", "live", "Alerts near a place"], street_closures: ["X", "live", "Street closures"], air_quality: ["A", "live", "Air quality"], next_trains: ["T", "live", "Next trains"], station_access: ["E", "live", "Station elevators"], transit_changes: ["T", "live", "Train and bus changes"],
  web_search: ["G", "web", "Web search"], read_page: ["R", "web", "Reading a page"],
};
const MODEL_NAMES = { "claude-sonnet-5.6": "Claude Sonnet 5.6", "claude-sonnet-5.5": "Claude Sonnet 5.5", "gemini-3.8-flash": "Gemini 3.8 Flash", "gemini-3.7-flash": "Gemini 3.7 Flash" };

const $ = (id) => document.getElementById(id);

class Guide {
  constructor() {
    this.root = $("guide");
    this.log = $("g-log");
    this.form = $("g-form");
    this.input = $("g-q");
    this.send = $("g-send");
    this.chat = null;
    this.turn = 0;
    this.maxTurns = 6;
    this.busy = false;
    this.where = null;
    this.config = NY.get("api/config").catch(() => ({ max_turns: 6 }));
    this.map = null;
    this.root.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => this.close()));
    $("g-new").addEventListener("click", () => this.reset(true));
    this.form.addEventListener("submit", (e) => { e.preventDefault(); this.ask(this.input.value); });
    this.input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); this.ask(this.input.value); }
    });
    this.input.addEventListener("input", () => {
      this.input.style.height = "auto";
      this.input.style.height = Math.min(120, this.input.scrollHeight) + "px";
    });
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && this.isOpen() && !e.target.closest?.(".rate")) this.close(); });
    addEventListener("popstate", () => { if (this.isOpen() && location.hash !== "#guide") this.close(true); });
    this.setupLocation();
    this.setupVoice();
    document.addEventListener("keydown", (e) => {
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName || "");
      if (e.key === "/" && !typing && !e.metaKey && !e.ctrlKey) { e.preventDefault(); this.open(); this.input.focus(); }
    });
    this.renderTurns();
    this.welcome();
  }

  // "Use my location": asked for only when the reader taps the pin, rounded to about 100 m, sent
  // with each question while it is on, and taken out of what the server keeps of the turn.
  setupLocation() {
    const btn = $("g-loc"), pill = $("g-where");
    const save = $("g-save");
    const set = (where, note) => {
      this.where = where;
      btn.setAttribute("aria-pressed", String(!!where));
      btn.classList.toggle("on", !!where);
      pill.hidden = !where && !note;
      pill.firstElementChild.textContent = where ? "Using where you are" : note || "";
      pill.classList.toggle("warn", !where && !!note);
      // While the location is on, it can be kept on this device as home or work.
      save.replaceChildren(...(where ? ["home", "work"].map((kind) => {
        const b = el("button", { type: "button", class: "g-keep", title: `Remember this spot as ${kind}, on this device only` }, `Save as ${kind}`);
        b.addEventListener("click", () => { keepPlace(kind, where); b.textContent = `Saved as ${kind}`; b.disabled = true; });
        return b;
      }) : []));
    };
    $("g-where-off").addEventListener("click", () => set(null));
    btn.addEventListener("click", () => {
      if (this.where) return set(null);
      if (!navigator.geolocation) return set(null, "This browser cannot share a location.");
      btn.classList.add("wait");
      navigator.geolocation.getCurrentPosition((p) => {
        btn.classList.remove("wait");
        const lat = +p.coords.latitude.toFixed(3), lon = +p.coords.longitude.toFixed(3);
        if (lat < 40.0 || lat > 41.8 || lon < -75 || lon > -71.8) return set(null, "You seem to be outside the New York area, so your location is not used.");
        set(`${lat},${lon}`);
        this.input.focus();
      }, () => { btn.classList.remove("wait"); set(null, "Location was not shared. You can name a place instead."); },
      { enableHighAccuracy: false, timeout: 10000, maximumAge: 300000 });
    });
  }

  // Ask by voice, where the browser can turn speech into text. The words land in the box to check
  // before sending.
  setupVoice() {
    const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
    const btn = $("g-mic");
    if (!Rec) return;
    btn.hidden = false;
    let rec = null;
    btn.addEventListener("click", () => {
      if (rec) { rec.stop(); return; }
      rec = new Rec();
      rec.lang = "en-US"; rec.interimResults = true; rec.maxAlternatives = 1;
      const before = this.input.value ? this.input.value.trim() + " " : "";
      rec.onresult = (e) => {
        this.input.value = before + [...e.results].map((r) => r[0].transcript).join("");
        this.input.dispatchEvent(new Event("input"));
      };
      const end = () => { rec = null; btn.classList.remove("on"); btn.setAttribute("aria-pressed", "false"); this.input.focus(); };
      rec.onend = end;
      // Say why voice did not work, instead of a button that seems to do nothing.
      rec.onerror = (e) => {
        const why = {
          "not-allowed": "Microphone access is blocked for this site. Allow it in the browser's site settings.",
          "service-not-allowed": "This browser doesn't allow voice input here. Try Chrome or Safari.",
          "no-speech": "Didn't catch anything. Tap the mic and speak.",
          "audio-capture": "No microphone was found.",
          "network": "Voice input needs a connection to the browser's speech service.",
        }[e.error];
        if (why) this.note(why);
        end();
      };
      btn.classList.add("on"); btn.setAttribute("aria-pressed", "true");
      try { rec.start(); } catch (_) { this.note("Voice input couldn't start. Try again."); end(); }
    });
  }

  // A short note above the input (voice or location problems), gone after a few seconds.
  note(text) {
    const pill = $("g-where");
    if (this.where) return;  // the location pill is in use
    pill.firstElementChild.textContent = text;
    pill.classList.add("warn");
    pill.hidden = false;
    clearTimeout(this.noteTimer);
    this.noteTimer = setTimeout(() => { if (!this.where) pill.hidden = true; }, 6000);
  }

  // An empty chat: what to try, and the reader's own recent questions on this device.
  welcome() {
    if (this.log.children.length) return;
    const recent = recall();
    const box = el("div", { class: "welcome" },
      el("p", { class: "w-title" }, "Ask about getting around, the weather, the streets or the city's own records."),
      el("p", { class: "w-sub" }, "Answers use live feeds and city data, with every source shown. Tap the pin to plan from where you are, or to save it as home or work."));
    const kept = places();
    if (kept.home || kept.work) {
      const forget = el("button", { type: "button", class: "w-forget" }, "Forget");
      forget.addEventListener("click", () => { keepPlace("home", null); keepPlace("work", null); group.remove(); });
      const qs = kept.home && kept.work
        ? ["How do I get from home to work?", "How do I get from work to home?"]
        : [kept.home ? "What's the weather like near home?" : "Anything going on near work?"];
      const group = el("div", { class: "w-group" },
        el("span", { class: "w-label" }, `Saved on this device: ${["home", "work"].filter((k) => kept[k]).join(" and ")} `, forget),
        ...qs.map((q) => el("button", { type: "button", class: "w-q", onclick: () => this.ask(q) }, q)));
      box.append(group);
    }
    const list = (title, items) => items.length && box.append(el("div", { class: "w-group" }, el("span", { class: "w-label" }, title),
      ...items.map((q) => el("button", { type: "button", class: "w-q", onclick: () => this.ask(q) }, q))));
    box.append(this.alertsButton());
    list("Your recent questions", recent.slice(0, 4));
    this.config.then((cfg) => {
      if (this.log.firstElementChild !== box) return;
      list("Try", (cfg.examples || []).map((x) => x.q).filter((q) => !recent.includes(q)).slice(0, 4));
    });
    this.log.append(box);
  }

  // "Get alerts near you": a push notification when a road incident, closure, station alert or
  // weather warning appears near the reader's spot. Asked for only on a tap; renewed on visits.
  alertsButton() {
    const can = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
    const wrap = el("div", { class: "w-alerts" });
    if (!can) return wrap;
    const btn = el("button", { type: "button", class: "w-alert-btn" });
    const note = el("span", { class: "muted-note" });
    const draw = () => {
      const on = !!watching();
      btn.textContent = on ? "Stop alerts near me" : "Get alerts near you";
      note.textContent = on ? "You'll get a notification when something new happens near your spot." : "Road closures, incidents, station alerts and weather warnings, as they happen.";
    };
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try { if (watching()) await this.stopAlerts(); else await this.startAlerts(); }
      catch (e) { note.textContent = e.message || "Alerts couldn't be turned on in this browser."; btn.disabled = false; return; }
      btn.disabled = false; draw();
    });
    draw();
    this.renewAlerts();
    wrap.append(btn, note);
    return wrap;
  }

  async connectBase() { return (await this.config).connect_base || "https://giriworks.com/nycynapse"; }

  async startAlerts() {
    if ((await Notification.requestPermission()) !== "granted") throw new Error("Notifications are blocked for this site.");
    const spot = this.where ? this.where.split(",").map(Number) : await new Promise((res, rej) =>
      navigator.geolocation.getCurrentPosition((p) => res([p.coords.latitude, p.coords.longitude]),
        () => rej(new Error("Location is needed to know what's near you.")), { timeout: 10000, maximumAge: 300000 }));
    const base = await this.connectBase();
    const { key } = await (await fetch(base + "/connect/watch")).json();
    const reg = await navigator.serviceWorker.ready;
    const sub = (await reg.pushManager.getSubscription()) || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64(key) });
    const r = await fetch(base + "/connect/watch", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ subscription: sub.toJSON(), lat: +spot[0].toFixed(3), lon: +spot[1].toFixed(3), radius_m: 1000 }) });
    if (!r.ok) throw new Error("That spot is outside the area NYCynapse covers.");
    try { localStorage.setItem(WATCH, JSON.stringify({ lat: +spot[0].toFixed(3), lon: +spot[1].toFixed(3) })); } catch (_) { /* private mode */ }
  }

  async stopAlerts() {
    const reg = await navigator.serviceWorker.ready;
    const sub = await reg.pushManager.getSubscription();
    if (sub) {
      await fetch((await this.connectBase()) + "/connect/watch", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "stop", subscription: sub.toJSON() }) }).catch(() => {});
      await sub.unsubscribe().catch(() => {});
    }
    try { localStorage.removeItem(WATCH); } catch (_) { /* private mode */ }
  }

  async renewAlerts() {
    const spot = watching();
    if (!spot || this.renewed) return;
    this.renewed = true;
    try {
      const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
      if (!sub) return;
      await fetch((await this.connectBase()) + "/connect/watch", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subscription: sub.toJSON(), lat: spot.lat, lon: spot.lon, radius_m: 1000 }) });
    } catch (_) { /* tried again next visit */ }
  }

  isOpen() { return !!this.opened; }

  // The page behind the open guide is out of reach for the keyboard and screen readers.
  behind(off) {
    for (const n of document.body.children) if (n !== this.root && !n.contains(this.root) && n.tagName !== "SCRIPT") n.inert = off;
  }

  open(origin) {
    if (this.opened) return;
    this.opened = true;
    clearTimeout(this.hideTimer);  // reopened while the close animation was still running
    const r = origin?.getBoundingClientRect?.();
    const panel = this.root.querySelector(".panel");
    if (r) {
      panel.style.setProperty("--ox", `${r.left + r.width / 2}px`);
      panel.style.setProperty("--oy", `${r.top + r.height / 2}px`);
    }
    this.root.hidden = false;
    this.behind(true);
    document.body.classList.add("locked");
    requestAnimationFrame(() => requestAnimationFrame(() => this.root.classList.add("open")));
    if (location.hash !== "#guide") history.pushState(null, "", "#guide");
    if (!this.map) this.map = new GuideMap($("g-map"), $("g-legend"), $("g-chipbar"));
    setTimeout(() => { this.map.resize(); if (!TOUCH) this.input.focus(); }, 480);
  }

  close(fromHistory) {
    if (!this.opened) return;
    this.opened = false;
    this.root.classList.remove("open");
    document.body.classList.remove("locked");
    this.behind(false);
    this.hideTimer = setTimeout(() => { this.root.hidden = true; }, 380);
    if (!fromHistory && location.hash === "#guide") history.back();
  }

  reset(keepOpen) {
    if (this.busy) return;
    this.chat = null;
    this.turn = 0;
    this.log.replaceChildren();
    this.map?.ready.then(() => this.map.clear());
    this.renderTurns();
    this.welcome();
    if (keepOpen) this.input.focus();
  }

  renderTurns() {
    const box = $("g-turns");
    box.replaceChildren(el("span", { class: "lbl" }, "Follow-ups"), ...Array.from({ length: this.maxTurns - 1 }, (_, i) =>
      el("i", { class: i < Math.max(0, this.turn - 1) ? "used" : "" })));
    const left = this.turn === 0 ? "A question and up to 5 follow-ups"
      : this.turn >= this.maxTurns ? "That's the last follow-up for this chat during the beta. Start a new chat to keep going."
      : `${this.maxTurns - this.turn} follow-up${this.maxTurns - this.turn === 1 ? "" : "s"} left`;
    $("g-left").textContent = left;
    const done = this.turn >= this.maxTurns;
    this.input.disabled = done || this.busy;
    this.send.disabled = done || this.busy;
    this.input.placeholder = done ? "Start a new chat to ask more" : this.turn ? "Ask a follow-up…" : "Ask about New York…";
  }

  async token(view) {
    const cfg = await this.config;
    if (!cfg.turnstile_site_key) return "";
    try { await loadTurnstile(); } catch (_) { return ""; }
    const box = $("ts-box");
    return new Promise((resolve) => {
      let done = false, id = null;
      const finish = (t) => {
        if (done) return;
        done = true;
        resolve(t || "");
        setTimeout(() => { try { if (id != null) window.turnstile.remove(id); } catch (_) { /* gone */ } box.replaceChildren(); }, 50);
      };
      box.replaceChildren();
      id = window.turnstile.render(box, {
        sitekey: cfg.turnstile_site_key, appearance: "interaction-only", size: "flexible",
        retry: "auto", "refresh-expired": "auto",
        callback: finish,
        "before-interactive-callback": () => view.status("Please tick the box below so we know you're human."),
        "error-callback": () => { view.status("Checking you're human…"); return true; },
        "timeout-callback": () => { view.status("The check timed out; please tick the box below."); try { window.turnstile.reset(id); } catch (_) { /* gone */ } },
      });
      setTimeout(() => finish(""), 180000);
    });
  }

  async ask(raw) {
    const q = (raw || "").replace(/\s+/g, " ").trim();
    if (!q || this.busy || this.turn >= this.maxTurns) return;
    if (q.length < 3) return;
    this.open();
    this.input.value = "";
    this.input.style.height = "auto";
    this.busy = true;
    this.renderTurns();
    this.log.querySelector(".welcome")?.remove();
    remember(q);
    const qEl = el("div", { class: "msg-q" }, q);
    this.log.append(qEl);
    const view = new TurnView(this.log);
    this.hold = false;
    // A failed answer can be asked again in one tap; the failed attempt is cleared away.
    view.retry = () => { qEl.remove(); view.box.remove(); this.ask(q); };
    this.scroll(true);
    await this.map?.ready;
    this.map?.clear();
    this.map?.busy(true);
    let token = "";
    if (!this.chat && (await this.config).turnstile_site_key) {
      view.status("Checking you're not a bot");
      token = await this.token(view);
      if (!token) {
        view.error("We couldn't confirm you're human. Please reload the page and try again; if a box appears, tick it.");
        this.busy = false;
        this.map?.busy(false);
        this.renderTurns();
        return;
      }
    }
    // Saved home and work go only with a question that names them, and with the follow-ups to it, because the server does not keep them. The question
    // and these places travel in the body of a post, never in the address or headers, which end up in logs along the way.
    const kept = places(), spots = {};
    if (!this.chat) this.named = new Set();
    for (const kind of ["home", "work"]) {
      if (NAMES[kind].test(q)) this.named.add(kind);
      if (kept[kind] && this.named.has(kind)) spots[kind] = kept[kind];
    }
    if (this.where) spots.at = this.where;
    this.personal = Object.keys(spots).length > 0;
    const body = JSON.stringify({ q, chat: this.chat || "", token, ...spots });
    try {
      const r = await fetch(url("api/chat"), {
        method: "POST", body, headers: { Accept: "text/event-stream", "Content-Type": "application/json" },
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "", ended = false;
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let cut;
        while ((cut = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, cut); buf = buf.slice(cut + 2);
          const ev = (chunk.match(/^event: (.*)$/m) || [])[1];
          const data = (chunk.match(/^data: (.*)$/m) || [])[1];
          if (!ev || !data) continue;
          const d = JSON.parse(data);
          if (ev === "chat") { this.chat = d.id; this.maxTurns = d.max_turns || 6; }
          else if (ev === "queue") view.queue(d.position);
          else if (ev === "status") view.status(d.text);
          else if (ev === "urgent") view.urgent(d.text);
          else if (ev === "draft") view.draft(d.text);
          else if (ev === "tool") view.tool(d);
          else if (ev === "lake") view.lake(d);
          else if (ev === "map") { view.layers.push(...(d.layers || [])); this.map?.show(d.layers)?.catch(() => {}); }
          else if (ev === "answer") {
            ended = true;
            this.turn = d.turn;
            // The trip the answer talks about replaces the last one drawn on the way.
            if (d.trip) {
              view.layers = view.layers.filter((L) => L.type !== "trip").concat([d.trip]);
              try { this.map?.showTrip(d.trip, { i: d.trip.default === "transit" ? d.trip.pick || 0 : 0 }); } catch (e) { /* the card still shows it */ }
            }
            d.personal = this.personal;
            // Only the answer's own places stay highlighted, not what a tool drew on the way.
            if (!(d.places || []).length) this.map?.clearHighlight();
            view.answer(d, (f) => this.ask(f), (i) => this.map?.focus(i), {
              place: (i) => this.map?.reveal(i), done: () => this.map?.revealAll(), scroll: () => this.scroll(),
              trip: (trip, sel) => this.map?.showTrip(trip, sel) });
            $("g-status").textContent = d.declined ? "" : "Answer ready";
            // The reader starts at the top of the answer, not at its end.
            this.hold = true;
            this.log.scrollTo({ top: qEl.getBoundingClientRect().top - this.log.getBoundingClientRect().top + this.log.scrollTop - 8, behavior: "smooth" });
            const name = MODEL_NAMES[d.model] || d.model;
            if (name) $("g-model").textContent = name + (d.fell_back ? " (backup)" : "");
          } else if (ev === "error") {
            ended = true;
            view.error(d.message, d.code);
            if (["expired", "full", "unknown_chat"].includes(d.code)) this.chat = null, this.turn = 0;
          }
          this.scroll();
        }
      }
      if (!ended) view.error("The connection closed before the answer arrived. Please try again.");
    } catch (e) {
      view.error("Lost the connection while answering. Please try again.");
    } finally {
      this.busy = false;
      this.map?.busy(false);
      this.renderTurns();
      this.scroll();
      if (this.turn < this.maxTurns && !TOUCH) this.input.focus();
    }
  }

  // Follows new lines only while the reader is at the bottom, and stops once the answer is in.
  scroll(force) {
    const log = this.log;
    if (force || (!this.hold && log.scrollHeight - log.scrollTop - log.clientHeight < 120)) log.scrollTop = log.scrollHeight;
  }

  // A shared answer, opened from its link: shown as asked, with its map, read only.
  async showShared(id) {
    this.open();
    this.log.querySelector(".welcome")?.remove();
    let d;
    try { d = await NY.get("api/shared/" + encodeURIComponent(id)); }
    catch (e) { this.log.append(el("div", { class: "notice warn" }, e.message || "That shared answer was not found.")); return; }
    this.log.append(el("div", { class: "msg-q" }, d.question));
    const view = new TurnView(this.log);
    await this.map?.ready;
    this.map?.clear();
    view.layers = d.map || [];
    if (view.layers.length) this.map?.show(view.layers)?.catch(() => {});
    const when = d.asked_at ? new Date(d.asked_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" }) : "";
    view.answer({ ...d, shared: true, cached: true, follow_ups: [], follow_ups_left: 0 }, (f) => this.ask(f), (i) => this.map?.focus(i), {
      place: (i) => this.map?.reveal(i), done: () => this.map?.revealAll(), scroll: () => this.scroll(),
      trip: (trip, sel) => this.map?.showTrip(trip, sel) });
    view.box.append(el("div", { class: "notice" }, `Shared answer${when ? `, from ${when}` : ""}. Times and conditions may have changed since. Ask your own question below.`));
    this.scroll();
  }
}


// A trip the way map apps show one: a switch between transit, car, walking and bike with each
// one's time, route cards for transit with the lines in their own colors, and the steps of the
// chosen route. Choosing a mode or a route redraws it on the map.
const MODE_NAME = { transit: "Transit", drive: "Car", walk: "Walk", bike: "Bike" };
const MODE_ICON = {
  transit: '<svg viewBox="0 0 24 24"><path d="M12 2c-4 0-8 .5-8 4v9.5A3.5 3.5 0 0 0 7.5 19L6 20.5v.5h12v-.5L16.5 19a3.5 3.5 0 0 0 3.5-3.5V6c0-3.5-4-4-8-4zM7.5 17a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm3.5-7H6V6h5v4zm2 0V6h5v4h-5zm3.5 7a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3z"/></svg>',
  drive: '<svg viewBox="0 0 24 24"><path d="M18.9 6c-.2-.6-.8-1-1.4-1h-11c-.7 0-1.2.4-1.4 1L3 12v8a1 1 0 0 0 1 1h1a1 1 0 0 0 1-1v-1h12v1a1 1 0 0 0 1 1h1a1 1 0 0 0 1-1v-8l-2.1-6zM6.5 16a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zm11 0a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3zM5 11l1.5-4.5h11L19 11H5z"/></svg>',
  walk: '<svg viewBox="0 0 24 24"><path d="M13.5 5.5a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM9.8 8.9 7 23h2.1l1.8-8 2.1 2v6h2v-7.5l-2.1-2 .6-3A7.3 7.3 0 0 0 19 13v-2a5 5 0 0 1-4.3-2.4l-1-1.6a2 2 0 0 0-1.7-1c-.3 0-.5.1-.8.1L6 8.3V13h2V9.6l1.8-.7"/></svg>',
  bike: '<svg viewBox="0 0 24 24"><path d="M15.5 5.5a2 2 0 1 0 0-4 2 2 0 0 0 0 4zM5 12a5 5 0 1 0 0 10 5 5 0 0 0 0-10zm0 8.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7zm5.8-10.3 2.4-2.4.8.8a7 7 0 0 0 5 2.1V8.9a5.3 5.3 0 0 1-3.6-1.5l-1.9-1.9c-.4-.4-1-.6-1.5-.6s-1.1.2-1.4.6L7.8 8.4a2 2 0 0 0 0 2.8L11 14v5h2v-6.2l-2.2-2.6zM19 12a5 5 0 1 0 0 10 5 5 0 0 0 0-10zm0 8.5a3.5 3.5 0 1 1 0-7 3.5 3.5 0 0 1 0 7z"/></svg>',
};

function icon(kind, cls = "ico") {
  const i = el("span", { class: cls, "aria-hidden": "true" });
  i.innerHTML = MODE_ICON[kind] || "";
  return i;
}

function minLabel(m) {
  if (m == null) return "";
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60 ? (m % 60) + " min" : ""}`.trim() : `${m} min`;
}

function lineBadge(leg) {
  const bg = leg.color || "#5f6368";
  const fg = leg.text_color || (/^#?(fccc0a|ffd200|ffc72c|fdb827)/i.test(bg) ? "#000" : "#fff");
  const name = leg.name || (leg.mode === "train" ? "Train" : leg.mode === "ferry" ? "Ferry" : "Bus");
  return el("span", { class: `badge ${leg.mode}${name.length <= 2 ? " round" : ""}`, style: `background:${bg};color:${fg}` }, name);
}

function chain(legs) {
  const out = [];
  legs.forEach((g, i) => {
    if (i) out.push(el("span", { class: "sep", "aria-hidden": "true" }, "›"));
    out.push(g.mode === "walk" ? el("span", { class: "walkbit" }, icon("walk", "ico sm"), el("small", {}, String(g.minutes || ""))) : lineBadge(g));
  });
  return el("span", { class: "chain" }, out);
}

// Bus stops and destinations arrive in capitals ("7 AV/W 44 ST"): show them in normal case.
function tidy(name) {
  if (!name) return name;
  const letters = name.replace(/[^A-Za-z]/g, "");
  const caps = letters.replace(/[^A-Z]/g, "").length;
  if (letters.length < 4 || caps / letters.length < 0.7) return name;
  return name.toLowerCase().replace(/(^|[\s/(-])([a-z])/g, (m, a, b) => a + b.toUpperCase())
    .replace(/\b(Av|St|Blvd|Pl|Rd|Pkwy|Ctr|Sq|Hts|Jct)\b/g, (m) => m)
    .replace(/\b(Sbs|Lirr|Jfk|Nyc|Cuny|Ii|Iii)\b/g, (m) => m.toUpperCase())
    .replace(/\b(\d+)(St|Nd|Rd|Th)\b/g, (m, d, x) => d + x.toLowerCase())
    .replace(/\b(Via|And|Of|To|At)\b/g, (m) => m.toLowerCase());
}

function stepList(legs, trip) {
  return el("ol", { class: "steps" }, legs.map((g) => {
    if (g.mode === "walk") {
      return el("li", { class: "walk" }, icon("walk", "ico sm"), el("span", {}, `Walk ${minLabel(g.minutes)}`, ` to ${tidy(g.to || trip.to.name)}`));
    }
    const bits = [g.depart ? `${g.depart} from ${tidy(g.from)}` : g.from ? `from ${tidy(g.from)}` : "",
      g.stops ? `${g.stops} stop${g.stops > 1 ? "s" : ""}` : "", minLabel(g.minutes)].filter(Boolean).join(" · ");
    return el("li", { class: "ride" }, lineBadge(g),
      el("span", {}, el("b", {}, g.headsign ? `toward ${tidy(g.headsign)}` : `to ${tidy(g.to) || ""}`), el("br"),
        el("small", {}, bits, g.live ? el("i", { class: "livedot", title: "Live times" }) : "", g.headsign && g.to ? ` · get off at ${tidy(g.to)}` : "")));
  }));
}

function tripPanel(trip, draw) {
  const modes = Object.keys(trip.modes || {});
  // The option the answer leads with, when the server could tell.
  const state = { mode: trip.default || modes[0], i: trip.default === "transit" ? trip.pick || 0 : 0 };
  const box = el("div", { class: "trip" });
  const head = el("div", { class: "trip-head" },
    el("span", { class: "dot start" }), el("b", {}, trip.from.name), el("span", { class: "arrow" }, "→"),
    el("span", { class: "dot end" }), el("b", {}, trip.to.name), el("small", { class: "when" }, trip.when || ""));
  const tabs = el("div", { class: "trip-modes", role: "tablist" });
  const body = el("div", { class: "trip-body" });
  box.append(head, tabs, body);
  if (trip.step_free) {
    box.append(el("div", { class: "trip-note" }, "Step-free checks cover subway stations and their elevators. LIRR, Metro-North, NJ Transit and PATH stations aren't checked."));
  }

  const render = () => {
    tabs.replaceChildren(...modes.map((m) => el("button", {
      type: "button", role: "tab", class: "mode" + (m === state.mode ? " on" : ""), "aria-selected": String(m === state.mode),
      onclick: () => { state.mode = m; state.i = 0; render(); draw?.(trip, state); },
    }, icon(m), el("span", {}, el("b", {}, minLabel(trip.modes[m].minutes)), el("small", {}, MODE_NAME[m])))));
    const M = trip.modes[state.mode];
    if (state.mode === "transit") {
      body.replaceChildren(...M.options.map((o, i) => {
        const on = i === state.i;
        const card = el("button", { type: "button", class: "opt" + (on ? " on" : ""),
          onclick: () => { state.i = i; render(); draw?.(trip, state); } },
          el("div", { class: "row1" }, chain(o.legs), el("b", { class: "dur" }, minLabel(o.minutes[0]) + (o.minutes[1] > o.minutes[0] ? "+" : ""))),
          el("div", { class: "row2" }, `${o.leave} – ${o.arrive || ""}`,
            ` · ${o.transfers ? `${o.transfers} change${o.transfers > 1 ? "s" : ""}` : "no changes"}`,
            o.walk_minutes ? ` · ${o.walk_minutes} min walk` : "",
            o.fare ? ` · ${o.fare}` : "",
            ...(o.tags || []).map((t) => el("span", { class: "tag" }, t)),
            // On a step-free search, each option says whether its stations checked out.
            o.step_free === true ? el("span", { class: "tag" }, "Step-free") : "",
            o.step_free === false ? el("span", { class: "tag warn", title: o.access || "" }, "Stairs or elevator out") : ""));
        return on ? el("div", { class: "optwrap" }, card, stepList(o.legs, trip)) : card;
      }));
    } else if (state.mode === "drive") {
      const traffic = M.delay == null ? "" : M.delay >= 2 ? `${M.delay} min slower than usual from traffic` : "Light traffic";
      body.replaceChildren(el("div", { class: "drive" },
        el("div", { class: "big" }, el("b", {}, minLabel(M.minutes)), M.miles ? el("small", {}, ` · ${M.miles} mi`) : ""),
        el("div", { class: "row2" }, M.live ? `${traffic} right now` : M.coords?.length ? "Traffic forecast for that time" : "Typical time"),
        M.typical ? el("div", { class: "row2" }, `Usually ${minLabel(M.typical)} by taxi at this hour`) : "",
        (M.taxi_fare || M.app_fare) ? el("div", { class: "fares" },
          M.taxi_fare ? el("span", {}, "Yellow taxi ", el("b", {}, `$${Math.round(M.taxi_fare)}`)) : "",
          M.app_fare ? el("span", {}, "Uber or Lyft ", el("b", {}, `$${Math.round(M.app_fare)}`)) : "",
          el("small", {}, "typical, with tolls and fees, before tip")) : ""));
    } else {
      body.replaceChildren(el("div", { class: "drive" },
        el("div", { class: "big" }, el("b", {}, minLabel(M.minutes)), el("small", {}, ` · ${M.km} km`)),
        el("div", { class: "row2" }, state.mode === "bike" ? "On bike lanes and quieter streets where possible" : "Walking the whole way")));
    }
  };
  render();
  return box;
}

let uid = 0;

const WATCH = "nycynapse.watch";
function watching() {
  try { return JSON.parse(localStorage.getItem(WATCH) || "null"); } catch (_) { return null; }
}
function b64(s) {
  const pad = "=".repeat((4 - (s.length % 4)) % 4);
  const raw = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

// On phones the keyboard would cover half the screen, so the box is not focused by itself.
const TOUCH = matchMedia("(pointer: coarse)").matches;

// Home and work, kept on this device only, as rounded coordinates ("40.712,-74.006").
const PLACES = "nycynapse.places";
const NAMES = { home: /\b(home|my place|my apartment)\b/i, work: /\b(work|office)\b/i };
function places() {
  try {
    const p = JSON.parse(localStorage.getItem(PLACES) || "{}");
    return Object.fromEntries(["home", "work"].filter((k) => typeof p?.[k] === "string" && /^-?\d+\.\d+,-?\d+\.\d+$/.test(p[k])).map((k) => [k, p[k]]));
  } catch (_) { return {}; }
}
function keepPlace(kind, spot) {
  const p = places();
  if (spot) p[kind] = spot; else delete p[kind];
  try { localStorage.setItem(PLACES, JSON.stringify(p)); } catch (_) { /* private mode */ }
}

// The reader's last questions, on this device only.
const RECENT = "nycynapse.recent";
function recall() {
  try { return JSON.parse(localStorage.getItem(RECENT) || "[]").filter((x) => typeof x === "string"); } catch (_) { return []; }
}
function remember(q) {
  try { localStorage.setItem(RECENT, JSON.stringify([q, ...recall().filter((x) => x !== q)].slice(0, 8))); } catch (_) { /* private mode */ }
}

// The answer as plain text, for copying: no citation numbers, no markdown stars.
function plain(text) {
  return (text || "").replace(/\s?\[\d{1,2}(?:\s*[,;]\s*\d{1,2})*\]/g, "").replace(/\*\*/g, "").trim();
}

// "Was this right?" under an answer: one tap, and for a no, an optional line saying what was off.
function rateRow(d) {
  const row = el("div", { class: "rate" });
  const send = (v, note = "") => fetch(url("api/chat/rate?" + new URLSearchParams({ chat: d.chat, turn: d.turn, v, note })))
    .catch(() => { /* a lost rating is not worth a message */ });
  const thanks = (text) => row.replaceChildren(el("span", { class: "rate-done" }, text));
  const yes = el("button", { type: "button", "aria-label": "This answer was right" }, "Yes");
  const no = el("button", { type: "button", "aria-label": "This answer was wrong or unhelpful" }, "No");
  yes.addEventListener("click", () => { send("up"); thanks("Thanks, noted."); });
  no.addEventListener("click", () => {
    send("down");
    const what = el("input", { type: "text", maxlength: "300", placeholder: "What was off? (optional)", "aria-label": "What was off?" });
    const ok = el("button", { type: "button" }, "Send");
    const done = () => { if (what.value.trim()) send("down", what.value.trim()); thanks("Thanks, that helps fix it."); };
    ok.addEventListener("click", done);
    what.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); e.stopPropagation(); done(); } });
    row.replaceChildren(what, ok);
    what.focus();
  });
  row.append(el("span", {}, "Was this right?"), yes, no);
  return row;
}

class TurnView {
  constructor(log) {
    this.uid = ++uid;
    this.box = el("div", { class: "msg-a" });
    this.rail = el("div", { class: "rail" });
    this.now = el("div", { class: "now" }, "Reading your question…");
    this.rail.append(this.now);
    this.box.append(this.rail);
    // Where the answer will appear, so the reader sees the shape of what is coming.
    this.skeleton = el("div", { class: "answer-card skeleton", "aria-hidden": "true" }, el("i"), el("i"), el("i"));
    this.box.append(this.skeleton);
    this.steps = {};
    this.layers = [];
    this.started = performance.now();
    this.text = "Reading your question";
    // A status can stand for many seconds (a model call, the fact check): count them, so the
    // page is visibly alive, and say early how long answers usually take.
    this.timer = setInterval(() => this.tick(), 1000);
    log.append(this.box);
  }

  // Screen readers hear each new step once, not the seconds counter.
  status(text) { this.text = text; this.tick(); const sr = document.getElementById("g-status"); if (sr) sr.textContent = text; }

  tick() {
    if (this.text == null) return;
    const s = Math.round((performance.now() - this.started) / 1000);
    const slow = s >= 8 && s < 25 ? " · most answers take 20 to 40 seconds" : "";
    this.now.textContent = this.text.replace(/…$/, "") + (s >= 4 ? ` · ${s} s${slow}` : "…");
  }

  stop() {
    clearInterval(this.timer); this.text = null;
    this.skeleton?.remove(); this.skeleton = null;
    this.draftEl?.remove(); this.draftEl = null;
  }

  // The number to call for someone in danger. It stays until an answer that begins with it is
  // there, and for good when there is none.
  urgent(text) {
    this.urgentEl = el("div", { class: "urgent-card", role: "alert" }, ...renderText(text || "", {}));
    this.box.prepend(this.urgentEl);
  }

  // The answer as first written, shown faded while it is checked against the sources. The
  // checked answer takes its place.
  draft(text) {
    this.skeleton?.remove(); this.skeleton = null;
    const card = el("div", { class: "answer-card draft", "aria-hidden": "true" },
      el("div", { class: "draft-label" }, "Draft · checking it against the sources"),
      ...renderText(text || "", {}));
    if (this.draftEl) this.draftEl.replaceWith(card); else this.box.append(card);
    this.draftEl = card;
  }

  queue(pos) {
    this.text = null;
    this.now.replaceChildren(el("span", { class: "queue" },
      el("span", { class: "platform" }, el("i"), el("i"), el("i")),
      pos > 0 ? `Busy right now: you're number ${pos} in line. Your question will start shortly.` : "Starting…"));
  }

  tool(d) {
    const [letter, kind, label] = TOOL[d.name] || ["?", d.kind || "live", d.name];
    let s = this.steps[d.id];
    if (!s) {
      s = this.steps[d.id] = {
        row: el("div", { class: `step ${kind} running` }),
        st: el("span", { class: "st" }, ""),
      };
      const what = el("span", { class: "what" }, label, " ", el("small", {}, describe(d.name, d.args)));
      s.row.append(el("span", { class: "ic" }, letter), what, s.st);
      this.rail.insertBefore(s.row, this.now);
    }
    if (d.state === "done" || d.state === "error") {
      s.row.classList.remove("running");
      s.row.classList.add(d.state);
      s.st.append(d.ms != null ? ms(d.ms) : "", d.via === "mcp" ? " · MCP" : "");
      if (d.state === "error" && d.error) {
        // Tool errors carry advice for the model after a semicolon; readers see only what failed.
        const msg = d.error.split(/;\s*(?:use|try|ask|name|call)\b/i)[0].replace(/[.\s]*$/, ".");
        s.row.append(el("span", { class: "err" }, `${msg[0].toUpperCase()}${msg.slice(1)} Trying another way.`));
      }
      if (s.stages) s.stages.querySelectorAll("span").forEach((x) => x.classList.add("on"));
      const sql = (d.sources || []).map((x) => x.sql).find(Boolean);
      if (sql) s.row.append(el("details", { class: "sqlbox" }, el("summary", {}, "SQL"), el("pre", {}, sql)));
    }
  }

  lake(d) {
    const s = this.steps[d.id];
    if (!s) return;
    if (!s.stages) { s.stages = el("div", { class: "stages" }); s.row.append(s.stages); }
    const seen = [...s.stages.children].find((x) => x.dataset.stage === d.stage);
    if (!seen) s.stages.append(el("span", { class: "on", "data-stage": d.stage }, d.label));
    if (d.problem) s.stages.append(el("span", {}, "repairing"));
  }

  answer(d, onFollow, onPlace, cue = {}) {
    const srcs = (d.sources || []).filter((x) => x.title);
    const numbered = Object.fromEntries(srcs.filter((x) => x.n).map((x) => [x.n, x]));
    this.fold(d, srcs.length);
    this.urgentEl?.remove();
    const card = el("div", { class: "answer-card" + (d.declined ? " declined" : "") });
    card.append(...renderText(d.text || "", { sources: numbered, places: d.places || [], onPlace }));
    // The longest forecast when the answer looked at the weather more than once.
    const wx = this.layers.filter((L) => L.type === "weather" && (L.daily || []).length >= 3)
      .sort((a, b) => b.daily.length - a.daily.length)[0];
    if (wx && !d.declined) card.append(forecast(wx.daily));
    const trip = this.layers.filter((L) => L.type === "trip").pop();
    if (trip && !d.declined && Object.keys(trip.modes || {}).length) card.append(tripPanel(trip, cue.trip));
    if (srcs.length && !d.declined) {
      const list = el("ol", { class: "srclist" }, srcs.map((x, i) => {
        const safe = safeUrl(x.url);
        const host = safe ? new URL(safe).hostname.replace(/^www\./, "") : kindName(x.kind);
        const when = x.updated_at ? stamp(x.updated_at) : "";
        const row = [el("span", { class: "n" }, String(x.n || i + 1)),
          el("span", { class: "t" }, x.title),
          el("span", { class: "h" }, [host, when].filter(Boolean).join(" · ")),
          x.stale ? el("span", { class: "stale" }, "old reading") : ""];
        const attrs = { class: `src ${x.kind || "live"}`, title: x.note || x.title, id: x.n ? `s${this.uid}-${x.n}` : null };
        return el("li", {}, safe ? el("a", { ...attrs, href: safe, target: "_blank", rel: "noopener noreferrer nofollow" }, row) : el("span", attrs, row));
      }));
      card.append(el("details", { class: "sources", open: srcs.length <= 3 ? true : null },
        el("summary", {}, `Sources · ${srcs.length}`), list));
      const notes = [...new Set(srcs.filter((x) => x.note || x.attribution).map((x) => x.attribution ? `${x.title}: ${x.attribution}` : x.note))];
      if (notes.length) card.append(el("div", { class: "meta" }, notes.join(" ")));
    }
    if ((d.untraced || []).length) {
      card.append(el("div", { class: "meta warnline" }, `Not matched to the data found: ${d.untraced.join(", ")}`));
    }
    if (!d.declined && d.text) {
      const actions = el("div", { class: "actions" });
      if (d.can_rate && d.chat) actions.append(rateRow(d));
      const copy = el("button", { type: "button", class: "copy", "aria-label": "Copy the answer" }, "Copy");
      copy.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(plain(d.text)); copy.textContent = "Copied"; }
        catch (_) { copy.textContent = "Copy failed"; }
        setTimeout(() => { copy.textContent = "Copy"; }, 1800);
      });
      actions.append(copy);
      if (d.can_rate && d.chat && !d.shared) {
        const share = el("button", { type: "button", class: "copy", "aria-label": "Share a link to this answer" }, "Share");
        share.addEventListener("click", async () => {
          if (d.personal && !window.confirm("This answer was planned from your location or a saved place. The shared copy leaves out the map, but its text may name streets or stations near you. Share it anyway?")) return;
          try {
            const r = await NY.get("api/chat/share?" + new URLSearchParams({ chat: d.chat, turn: d.turn }));
            if (!r.ok) throw new Error("not shared");
            const link = new URL(url("./"), location.href);
            link.hash = "a=" + r.id;
            if (navigator.share) await navigator.share({ title: "NYCynapse answer", text: d.question || "", url: link.href }).catch(() => {});
            else { await navigator.clipboard.writeText(link.href); share.textContent = "Link copied"; }
          } catch (_) { share.textContent = "Could not share"; }
          setTimeout(() => { share.textContent = "Share"; }, 2200);
        });
        actions.append(share);
      }
      card.append(actions);
    }
    this.box.append(card);
    let follow = null;
    if (d.follow_ups_left > 0 && (d.follow_ups || []).length) {
      follow = el("div", { class: "follow" }, d.follow_ups.map((f) =>
        el("button", { type: "button", onclick: () => onFollow(f) }, f)));
      this.box.append(follow);
    }
    this.stage(card, follow, cue);
  }

  // Lines of the answer appear one after another; as a line naming a place appears, that place
  // lights up on the map. The sources and follow-ups come in last.
  stage(card, follow, cue) {
    const lines = [...card.querySelectorAll(":scope > p, :scope > ul > li")];
    const rest = [...card.children].filter((x) => x.tagName !== "P" && x.tagName !== "UL");
    if (follow) rest.push(follow);
    const all = [...lines, ...rest];
    all.forEach((x) => x.classList.add("rv"));
    const quick = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const step = quick ? 0 : Math.max(110, Math.min(260, 1500 / Math.max(lines.length, 1)));
    lines.forEach((line, n) => setTimeout(() => {
      line.classList.add("on");
      line.querySelectorAll("[data-place]").forEach((b) => cue.place?.(+b.dataset.place));
    }, n * step));
    setTimeout(() => {
      rest.forEach((x) => x.classList.add("on"));
      cue.done?.();
      cue.scroll?.();
    }, lines.length * step + (quick ? 0 : 120));
  }

  // Once the answer is in, the work log folds into one line that opens again on click.
  fold(d, nSources) {
    const steps = Object.keys(this.steps).length;
    const secs = ((d.latency_ms || performance.now() - this.started) / 1000).toFixed(1);
    const ago = d.asked_at ? Math.max(1, Math.round((Date.now() / 1000 - d.asked_at) / 60)) : null;
    const bits = d.shared ? ["Shared answer"] : d.cached ? [ago != null ? `Same question answered ${ago} min ago` : "Stored answer from earlier today"]
      : [`Worked for ${secs} s`, steps ? `${steps} ${steps === 1 ? "check" : "checks"}` : "",
        d.fell_back ? "backup model" : ""];
    this.stop();
    this.now.textContent = "";
    this.now.hidden = true;
    if (!steps) { this.rail.hidden = true; return; }
    const toggle = el("button", { type: "button", class: "worked", "aria-expanded": "false" },
      bits.filter(Boolean).join(" · "));
    toggle.addEventListener("click", () => {
      const open = this.rail.classList.toggle("folded") === false;
      toggle.setAttribute("aria-expanded", String(open));
    });
    this.rail.classList.add("folded");
    this.box.insertBefore(toggle, this.rail);
  }

  error(message, code) {
    this.stop();
    this.now.textContent = "";
    const notice = el("div", { class: "notice" + (code === "full" || code === "models" ? "" : " warn") }, message);
    const again = ["waited", "models", "failed", undefined].includes(code) || (code === "full" && /capacity/i.test(message));
    if (again && this.retry) {
      notice.append(" ", el("button", { type: "button", class: "retry", onclick: () => this.retry() }, "Try again"));
    }
    this.box.append(notice);
  }
}

// Plain text with three small extras: "- " lines become a list, **bold**, citation numbers
// like [2] become source pills, and the places the answer names become buttons that move the map.
function renderText(text, ctx = {}) {
  const out = [];
  let list = null;
  ctx.seen = new Set();
  for (const line of text.split(/\n+/)) {
    const t = line.trim();
    if (!t) continue;
    if (/^[-•*]\s+/.test(t)) {
      if (!list) { list = el("ul"); out.push(list); }
      list.append(el("li", {}, inline(t.replace(/^[-•*]\s+/, ""), ctx)));
    } else {
      list = null;
      out.push(el("p", {}, inline(t, ctx)));
    }
  }
  return out;
}

// A place name that is only part of a longer name is not that place: "Queens" in
// "Brooklyn–Queens Expressway" or "Queensboro", "Brooklyn" in "Brooklyn Bridge".
const LONGER = /^\s(?:Expressway|Expwy|Parkway|Pkwy|Boulevard|Blvd|Bridge|Tunnel|Avenue|Ave|Street|St|Plaza|Center|Mall|College|Hospital|Highway|Hwy|Line|Railroad|Navy Yard|Heights|Museum|Botanic|Public Library|Bus Terminal)\b/;
function insideName(text, start, end) {
  const before = text[start - 1] || " ", after = text[end] || " ";
  if (/[\w'’]/.test(before) || /[\w'’]/.test(after)) return true;
  if (/[–—/]/.test(before) && /\w/.test(text[start - 2] || "")) return true;
  // A borough joined on by a hyphen names a crossing, not a neighborhood: "Queens-Midtown",
  // "Brooklyn-Battery", "Brooklyn-Queens".
  if (/(?:Queens|Brooklyn|Bronx|Manhattan)-$/.test(text.slice(Math.max(0, start - 10), start))) return true;
  if (/^-(?:Queens|Brooklyn|Bronx|Manhattan|Battery|Midtown)\b/.test(text.slice(end, end + 12))) return true;
  return LONGER.test(text.slice(end, end + 20));
}

function inline(text, ctx, bold = false) {
  const names = (ctx.places || []).map((p, i) => ({ name: p.name, i }))
    .filter((p) => p.name && p.name.length > 2 && !ctx.seen.has(p.i))
    .sort((a, b) => b.name.length - a.name.length);
  const alts = [String.raw`\*\*(.+?)\*\*`, String.raw`((?:\[\d{1,2}\])+)`];
  if (names.length) alts.push(`(${names.map((p) => escRe(p.name)).join("|")})`);
  const re = new RegExp(alts.join("|"), "gi");
  const kids = [];
  let at = 0, m;
  while ((m = re.exec(text))) {
    if (m.index > at) kids.push(text.slice(at, m.index));
    if (m[1] != null && !bold) kids.push(el("strong", {}, inline(m[1], ctx, true)));
    else if (m[1] != null) kids.push(m[1]);
    else if (m[2] != null) kids.push(cite(m[2], ctx.sources || {}));
    else if (m[3] != null) {
      const p = names.find((x) => x.name.toLowerCase() === m[3].toLowerCase());
      if (p && !ctx.seen.has(p.i) && ctx.onPlace && !insideName(text, m.index, re.lastIndex)) {
        ctx.seen.add(p.i);
        // Take in the rest of a hyphenated name: "Spring Creek-Starrett City", "Mott Haven-Port Morris".
        const before = text.slice(at, m.index).match(/(?:[A-Z0-9][\w'’]*(?: [A-Z0-9][\w'’]*)*-)+$/);
        const after = text.slice(re.lastIndex).match(/^(?:-[A-Z0-9][\w'’]*(?: [A-Z0-9][\w'’]*)*)+/);
        const start = before ? m.index - before[0].length : m.index;
        if (before) kids[kids.length - 1] = text.slice(at, start);
        const end = re.lastIndex + (after ? after[0].length : 0);
        kids.push(el("button", { type: "button", class: "place", title: "Show on the map", "data-place": String(p.i), onclick: () => ctx.onPlace(p.i) },
          el("i", {}, String(p.i + 1)), text.slice(start, end)));
        re.lastIndex = end;
      } else kids.push(m[3]);
    }
    at = re.lastIndex;
  }
  if (at < text.length) kids.push(text.slice(at));
  return kids;
}

// "[1][3]" -> one pill naming the first source, "+1" for the rest, linking to the source list.
function cite(raw, sources) {
  const ns = [...raw.matchAll(/\d+/g)].map((x) => +x[0]).filter((n) => sources[n]);
  if (!ns.length) return "";
  const first = sources[ns[0]];
  const safe = safeUrl(first.url);
  // A small number per source, like a footnote; the source names are in the list below the
  // answer and in the tooltip, so the text itself stays clean.
  const tip = ns.map((n) => `${n}. ${sources[n].title}${sources[n].updated_at ? " (" + stamp(sources[n].updated_at) + ")" : ""}`).join("\n");
  const kids = [ns.join(" ")];
  const attrs = { class: `cite ${first.kind || "live"}`, title: tip, "aria-label": `Sources ${ns.join(", ")}: ${shortName(first)}` };
  return safe ? el("a", { ...attrs, href: safe, target: "_blank", rel: "noopener noreferrer nofollow" }, kids)
    : el("span", attrs, kids);
}

const HOSTS = {
  "open-meteo.com": "Open-Meteo", "weather.gov": "NWS", "mta.info": "MTA", "new.mta.info": "MTA",
  "censusreporter.org": "Census", "data.cityofnewyork.us": "NYC Open Data", "geosearch.planninglabs.nyc": "NYC Planning",
  "511ny.org": "511NY", "nyc.gov": "NYC.gov", "forecast.weather.gov": "NWS",
};
function shortName(src) {
  if (src.kind === "lake") return "City data";
  const safe = safeUrl(src.url);
  if (!safe) return kindName(src.kind);
  const host = new URL(safe).hostname.replace(/^www\./, "");
  if (HOSTS[host]) return HOSTS[host];
  const parts = host.split(".");
  return parts.length > 1 ? parts[parts.length - 2] : host;
}
const kindName = (k) => (k === "lake" ? "City data lake" : k === "web" ? "Web" : k === "data" ? "Official data" : "Live feed");

function stamp(v) {
  const s = String(v);
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s)) return s;
  if (!/[zZ]$|[+-]\d{2}:\d{2}$/.test(s)) {
    // Already New York time: show it as written.
    const [, hh, mm] = s.match(/T(\d{2}):(\d{2})/);
    return `${(+hh % 12) || 12}:${mm} ${+hh < 12 ? "AM" : "PM"}`;
  }
  const d = new Date(s);
  if (Number.isNaN(+d)) return s;
  return d.toLocaleString("en-US", { timeZone: "America/New_York", weekday: "short", hour: "numeric", minute: "2-digit" });
}

function forecast(days) {
  return el("div", { class: "fc" }, days.map((d) => {
    const cell = el("div", { class: "fd" + (d.rain_chance_pct >= 50 ? " wet" : ""), title: `${d.label}: ${d.sky}` });
    const ico = el("span", { class: "ico" });
    ico.innerHTML = wxIcon(d.icon, true);
    cell.append(el("b", {}, d.short), ico,
      el("span", { class: "hi" }, `${d.high_f}°`), el("span", { class: "lo" }, `${d.low_f}°`),
      el("span", { class: "rn" }, `${d.rain_chance_pct}%`));
    return cell;
  }));
}

const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

function safeUrl(u) {
  try {
    const x = new URL(u);
    return x.protocol === "https:" || x.protocol === "http:" ? x.href : null;
  } catch (_) { return null; }
}

function describe(name, args) {
  if (!args) return "";
  if (name === "ask_lake") return args.question ? `“${String(args.question).slice(0, 70)}”` : "";
  if (name === "weather") return args.days ? `next ${args.days} days` : args.hours ? `next ${args.hours} h` : "";
  if (name === "area_stats") return [String(args.measure || "").replace("_", " "), args.area || args.borough].filter(Boolean).join(", ");
  if (name === "subway_alerts") return args.line ? `${args.line} line` : "all lines";
  if (name === "road_speeds" || name === "road_events") return args.borough || "all boroughs";
  if (name === "open_data") return args.dataset || "";
  if (name === "web_search") return args.query ? `“${String(args.query).slice(0, 60)}”` : "";
  if (name === "read_page") { try { return new URL(args.url).hostname; } catch (_) { return ""; } }
  if (name === "find_place") return args.text || "";
  return "";
}

const ms = (v) => (v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${v} ms`);

let tsLoading = null;
function loadTurnstile() {
  if (window.turnstile) return Promise.resolve();
  if (!tsLoading) {
    tsLoading = new Promise((res, rej) => {
      const s = document.createElement("script");
      s.src = "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";
      s.async = true; s.onload = res; s.onerror = rej;
      document.head.append(s);
    });
  }
  return tsLoading;
}

export const guide = new Guide();
