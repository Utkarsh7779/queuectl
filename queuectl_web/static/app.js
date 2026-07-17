/* ============================================================================
   queuectl dashboard

   Rules this file lives by:
   - The server owns the retry math. We render `run_at` as a deadline; we never
     compute `base ** attempts` here. If a number is interesting, it came from
     the API.
   - Live updates land in place. No full-page spinner after first paint, and a
     row changing state must not move the rows below it.
   - The connection state is never faked. If SSE is down, it says so.
   ========================================================================= */

const API = (window.QUEUECTL_API_BASE || "").replace(/\/$/, "");
const STATES = ["pending", "processing", "completed", "failed", "dead"];

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

/* ------------------------------------------------------------------ helpers */

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );

/** Server timestamps are fixed-width ISO-8601 UTC. Parse, don't reformat. */
const parseTs = (iso) => (iso ? new Date(iso.replace(/(\.\d{3})\d+Z$/, "$1Z")) : null);

const ago = (iso) => {
  const t = parseTs(iso);
  if (!t) return "—";
  const s = Math.max(0, (Date.now() - t.getTime()) / 1000);
  if (s < 60) return `${Math.floor(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
};

const clock = (secs) => {
  const s = Math.max(0, Math.ceil(secs));
  if (s >= 3600) return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}`;
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

const dur = (ms) => {
  if (ms == null) return "—";
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.floor(ms / 60000)}m${String(Math.round((ms % 60000) / 1000)).padStart(2, "0")}s`;
};

/** Clock skew between this browser and the server, measured on every payload.
 *  Without this a countdown drifts on any machine whose clock is off. */
let skewMs = 0;
const trackSkew = (serverTime) => {
  const t = parseTs(serverTime);
  if (t) skewMs = Date.now() - t.getTime();
};
const secondsUntil = (iso) => {
  const t = parseTs(iso);
  if (!t) return 0;
  return (t.getTime() - (Date.now() - skewMs)) / 1000;
};

async function api(path, options = {}) {
  const res = await fetch(`${API}/api${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : {};
  if (!res.ok) {
    const err = new Error(body?.error?.message || `HTTP ${res.status}`);
    err.code = body?.error?.code;
    throw err;
  }
  return body;
}

function toast(message, kind = "ok") {
  const el = document.createElement("div");
  el.className = "toast";
  el.dataset.kind = kind;
  el.textContent = message;
  $("[data-toasts]").append(el);
  setTimeout(() => el.remove(), 5200);
}

/* Respect the user's motion preference everywhere, not as an afterthought. */
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

/** Run a DOM update inside a view transition when the platform allows it. */
function transition(fn) {
  if (!document.startViewTransition || reduceMotion.matches) return fn();
  return document.startViewTransition(fn);
}

/* -------------------------------------------------------------------- state */

const state = {
  screen: "overview",
  stats: null,
  jobs: [],
  cursor: null,
  filter: null,
  query: "",
  selected: -1,
  loaded: new Set(),
};

/* ------------------------------------------------------------------ theme */

const themes = ["auto", "light", "dark"];
function applyTheme(name) {
  document.documentElement.dataset.theme = name;
  $("[data-theme-label]").textContent = name;
  try {
    localStorage.setItem("queuectl-theme", name);
  } catch {
    /* private mode: the toggle still works for this session */
  }
}
$("[data-theme-toggle]").addEventListener("click", () => {
  const next = themes[(themes.indexOf(document.documentElement.dataset.theme) + 1) % themes.length];
  applyTheme(next);
});
try {
  applyTheme(localStorage.getItem("queuectl-theme") || "auto");
} catch {
  applyTheme("auto");
}

/* ------------------------------------------------------------------ router */

const SCREENS = ["overview", "jobs", "dlq", "workers", "config", "enqueue"];

function route() {
  const name = (location.hash.replace(/^#\//, "") || "overview").split("?")[0];
  state.screen = SCREENS.includes(name) ? name : "overview";

  $$("[data-screen]").forEach((el) => (el.hidden = el.dataset.screen !== state.screen));
  $$("[data-nav]").forEach((el) =>
    el.setAttribute("aria-current", el.dataset.nav === state.screen ? "page" : "false")
  );
  render(state.screen, { first: !state.loaded.has(state.screen) });
  state.loaded.add(state.screen);
}
window.addEventListener("hashchange", route);

/* --------------------------------------------------------------- skeletons */

const skeleton = (rows = 8) =>
  `<div class="skel">${Array.from({ length: rows }, (_, i) => `<div class="skel__row" style="--i:${i}"></div>`).join("")}</div>`;

const errorState = (err, retryLabel = "Try again") => `
  <div class="err-state">
    <p class="err-state__t">${esc(err.code || "request_failed")}</p>
    <p>${esc(err.message)}</p>
    <button class="btn" data-retry-load>${retryLabel}</button>
  </div>`;

/* =========================================================================
   SIGNATURE: the retry rack
   ====================================================================== */

function retryStrip(job, i) {
  const remaining = secondsUntil(job.run_at);
  const total = Math.max(remaining, 1);
  // p0 = how far through the wait we already are. The animation carries it the
  // rest of the way; the duration is the real seconds left, from the server.
  const p0 = remaining <= 0 ? 1 : 0;
  return `
    <button class="retry" role="listitem" data-job="${esc(job.id)}" data-run-at="${esc(job.run_at)}"
            style="--i:${i}; --dur:${Math.max(remaining, 0).toFixed(2)}s; --p0:${p0}; --p:${p0}"
            aria-label="Job ${esc(job.id)} retries in ${clock(remaining)}">
      <span class="retry__fill" aria-hidden="true"></span>
      <span class="retry__id">${esc(job.id.slice(0, 10))}</span>
      <span class="retry__cmd">${esc(job.command)}</span>
      <span class="retry__t" data-countdown="${esc(job.run_at)}">${clock(remaining)}</span>
    </button>`;
}

async function renderRack(first) {
  const host = $("[data-rack]");
  if (first) host.innerHTML = skeleton(4);
  try {
    const data = await api("/retries?limit=12");
    trackSkew(data.server_time);
    $("[data-rack-total]").textContent = data.total;

    if (!data.jobs.length) {
      // Empty states are invitations, and this one is good news -- say so.
      host.innerHTML = `
        <div class="empty">
          <p class="empty__t">Nothing is waiting to retry</p>
          <p class="empty__d">Every job either ran or is running. Jobs in backoff appear here with the time until their next attempt.</p>
        </div>`;
      return;
    }
    host.innerHTML = data.jobs.map(retryStrip).join("");
  } catch (err) {
    host.innerHTML = errorState(err);
  }
}

/* One ticker for every countdown on the page. The bars are CSS; this only
   updates the text, which is what has to stay true under reduced motion. */
setInterval(() => {
  $$("[data-countdown]").forEach((el) => {
    const left = secondsUntil(el.dataset.countdown);
    el.textContent = left <= 0 ? "due" : clock(left);
    const strip = el.closest(".retry");
    if (strip && left <= 0 && !strip.classList.contains("is-firing")) {
      strip.classList.add("is-firing");
    }
  });
}, 1000);

/* =========================================================================
   Overview
   ====================================================================== */

async function renderOverview(first) {
  renderRack(first);

  const statesEl = $("[data-states]");
  const tpEl = $("[data-throughput]");
  const wEl = $("[data-overview-workers]");
  if (first) {
    statesEl.innerHTML = skeleton(5);
    tpEl.innerHTML = skeleton(2);
  }

  try {
    const s = await api("/stats");
    trackSkew(s.server_time);
    state.stats = s;

    const max = Math.max(...STATES.map((k) => s.jobs[k]), 1);
    statesEl.innerHTML = STATES.map(
      (k) => `
      <li>
        <a class="state" href="#/jobs?state=${k}" data-state="${k}" style="--c: var(--c-${k})">
          <span class="state__bar" aria-hidden="true" style="opacity:${0.25 + 0.75 * (s.jobs[k] / max)}"></span>
          <span class="state__k">${k}</span>
          <span class="state__n num">${s.jobs[k]}</span>
        </a>
      </li>`
    ).join("");

    const t5 = s.throughput["5m"];
    const t1h = s.throughput["1h"];
    const peak = Math.max(t5.per_minute, t1h.per_minute, 0.001);
    tpEl.innerHTML = `
      <div class="tp__row">
        <span class="tp__k">5m</span>
        <span class="tp__meter" style="--v:${t5.per_minute / peak}"></span>
        <span><span class="tp__n num">${t5.per_minute}</span><span class="tp__u">/min</span></span>
      </div>
      <div class="tp__row">
        <span class="tp__k">1h</span>
        <span class="tp__meter" style="--v:${t1h.per_minute / peak}"></span>
        <span><span class="tp__n num">${t1h.per_minute}</span><span class="tp__u">/min</span></span>
      </div>
      <div class="tp__row" style="grid-template-columns:1fr auto">
        <span class="tp__k">failure rate, last hour</span>
        <span class="tp__n num" style="color:${t1h.failure_rate > 0 ? "var(--alarm)" : "inherit"}">
          ${t1h.failure_rate == null ? "—" : t1h.failure_rate + "%"}
        </span>
      </div>
      <div class="tp__row" style="grid-template-columns:1fr auto">
        <span class="tp__k">avg duration</span>
        <span class="tp__n num">${dur(t1h.avg_duration_ms)}</span>
      </div>`;

    const dlq = $("[data-dlq-count]");
    dlq.hidden = !s.jobs.dead;
    dlq.textContent = s.jobs.dead;

    const w = await api("/workers");
    wEl.innerHTML = w.workers.length
      ? w.workers
          .map(
            (x) => `
        <div class="ov-worker">
          <span class="ov-worker__dot" style="background:var(--c-${x.status === "stopping" ? "failed" : "completed"})"></span>
          <span>${esc(x.id)}</span>
          <span class="ov-worker__job">${x.current_job_id ? esc(x.current_job_id) : "idle"}</span>
        </div>`
          )
          .join("")
      : `<div class="empty"><p class="empty__d">No workers running. Nothing will be claimed until you start one.</p>
         <a class="btn" href="#/workers">Start workers</a></div>`;
  } catch (err) {
    statesEl.innerHTML = errorState(err);
  }
}

/* =========================================================================
   Jobs
   ====================================================================== */

function jobStrip(job, i) {
  const retryIn = job.state === "failed" ? secondsUntil(job.run_at) : null;
  return `
    <button class="strip" role="row" data-job="${esc(job.id)}" data-state="${esc(job.state)}"
            style="--i:${i}; --c: var(--c-${job.state}); --tint: var(--tint-${job.state}); view-transition-name: job-${cssId(job.id)}">
      <span class="strip__edge" aria-hidden="true"></span>
      <span class="strip__id">${esc(job.id.slice(0, 11))}</span>
      <span class="strip__cmd">${esc(job.command)}</span>
      <span class="strip__meta">${job.attempts}/${job.max_retries + 1}</span>
      <span class="strip__state">${esc(job.state)}</span>
      <span class="strip__time">${
        retryIn != null
          ? `<span data-countdown="${esc(job.run_at)}">${clock(retryIn)}</span>`
          : job.duration_ms != null
          ? dur(job.duration_ms)
          : ago(job.created_at)
      }</span>
    </button>`;
}

// view-transition-name must be a valid ident; job ids are user-supplied.
const cssId = (id) => String(id).replace(/[^a-zA-Z0-9_-]/g, "_");

function renderFilters() {
  const el = $("[data-filters]");
  if (el.childElementCount) return;
  el.innerHTML = [["all", null], ...STATES.map((s) => [s, s])]
    .map(
      ([label, value]) =>
        `<button data-filter="${value ?? ""}" aria-pressed="${state.filter === value}">${label}</button>`
    )
    .join("");
  el.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-filter]");
    if (!btn) return;
    state.filter = btn.dataset.filter || null;
    state.cursor = null;
    $$("[data-filter]", el).forEach((b) =>
      b.setAttribute("aria-pressed", (b.dataset.filter || null) === state.filter)
    );
    // A row moving between filtered views is exactly what view transitions are
    // for -- it animates from where it was to where it now belongs.
    transition(() => loadJobs({ replace: true }));
  });
}

async function loadJobs({ replace = false, first = false } = {}) {
  const host = $("[data-jobs]");
  if (first) host.innerHTML = skeleton(12);

  const params = new URLSearchParams({ limit: "100" });
  if (state.filter) params.set("state", state.filter);
  if (state.query) params.set("q", state.query);
  if (state.cursor && !replace) params.set("cursor", state.cursor);

  try {
    const data = await api(`/jobs?${params}`);
    trackSkew(data.server_time);
    state.jobs = replace || !state.cursor ? data.jobs : [...state.jobs, ...data.jobs];
    state.cursor = data.next_cursor;
    $("[data-jobs-count]").textContent = data.total;
    $("[data-load-more]").hidden = !data.next_cursor;
    paintJobs();
  } catch (err) {
    host.innerHTML = errorState(err);
  }
}

/* Virtualization. Past ~200 rows we stop putting every strip in the DOM and
   render a window instead. Rows are a fixed height by design, which is what
   makes this ~40 lines rather than a library. */
const ROW_H = 34;
const OVERSCAN = 10;
let virtualScroll = null;

function paintJobs() {
  const host = $("[data-jobs]");
  if (!state.jobs.length) {
    host.style.height = "";
    host.innerHTML = `
      <div class="empty">
        <p class="empty__t">${state.query || state.filter ? "No jobs match" : "The queue is empty"}</p>
        <p class="empty__d">${
          state.query || state.filter
            ? "Try a different state or search."
            : "Enqueue a job and it will appear here the moment a worker claims it."
        }</p>
        ${state.query || state.filter ? "" : `<a class="btn" href="#/enqueue">Enqueue a job</a>`}
      </div>`;
    return;
  }

  if (state.jobs.length <= 200) {
    host.style.height = "";
    host.innerHTML = state.jobs.map(jobStrip).join("");
    if (virtualScroll) {
      window.removeEventListener("scroll", virtualScroll);
      virtualScroll = null;
    }
    return;
  }

  host.style.height = `${state.jobs.length * ROW_H}px`;
  host.style.position = "relative";

  const paintWindow = () => {
    const top = host.getBoundingClientRect().top;
    const start = Math.max(0, Math.floor((-top) / ROW_H) - OVERSCAN);
    const count = Math.ceil(window.innerHeight / ROW_H) + OVERSCAN * 2;
    const slice = state.jobs.slice(start, start + count);
    host.innerHTML = `<div style="position:absolute;top:${start * ROW_H}px;left:0;right:0">
      ${slice.map((j, i) => jobStrip(j, i)).join("")}</div>`;
  };
  paintWindow();
  if (!virtualScroll) {
    virtualScroll = () => requestAnimationFrame(paintWindow);
    window.addEventListener("scroll", virtualScroll, { passive: true });
  }
}

function renderJobs(first) {
  renderFilters();
  const hash = location.hash.split("?")[1];
  if (hash) {
    const preset = new URLSearchParams(hash).get("state");
    if (preset && STATES.includes(preset)) {
      state.filter = preset;
      state.cursor = null;
      $$("[data-filter]").forEach((b) =>
        b.setAttribute("aria-pressed", (b.dataset.filter || null) === state.filter)
      );
    }
  }
  loadJobs({ replace: true, first });
}

let searchTimer;
$("[data-search]").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.query = e.target.value.trim();
    state.cursor = null;
    loadJobs({ replace: true });
  }, 180);
});
$("[data-load-more]").addEventListener("click", () => loadJobs());

/* =========================================================================
   DLQ -- the failure is the headline, not the id
   ====================================================================== */

async function renderDLQ(first) {
  const host = $("[data-dlq]");
  if (first) host.innerHTML = skeleton(6);
  try {
    const data = await api("/dlq?limit=100");
    trackSkew(data.server_time);
    if (!data.jobs.length) {
      host.innerHTML = `
        <div class="empty">
          <p class="empty__t">The dead letter queue is empty</p>
          <p class="empty__d">Nothing has exhausted its retries. Jobs land here after the last attempt fails, with the error that killed them.</p>
          <a class="btn" href="#/jobs?state=failed">See what's retrying</a>
        </div>`;
      return;
    }
    host.innerHTML = data.jobs
      .map(
        (job, i) => `
      <div class="strip strip--dlq" role="row" data-job="${esc(job.id)}"
           style="--i:${i}; --c: var(--c-dead); --tint: var(--tint-dead)">
        <span class="strip__edge" aria-hidden="true"></span>
        <span class="strip__id">${esc(job.id.slice(0, 11))}</span>
        <span class="strip__cmd">${esc(job.command)}</span>
        <span class="strip__err">${esc(job.last_error || "no error recorded")}</span>
        <span style="display:flex;gap:var(--sp-2)">
          <button class="btn" data-retry="${esc(job.id)}">Retry</button>
          <button class="btn btn--danger" data-purge="${esc(job.id)}">Purge</button>
        </span>
      </div>`
      )
      .join("");
  } catch (err) {
    host.innerHTML = errorState(err);
  }
}

/* =========================================================================
   Workers
   ====================================================================== */

async function renderWorkers(first) {
  const host = $("[data-workers]");
  if (first) host.innerHTML = skeleton(3);
  try {
    const data = await api("/workers");
    trackSkew(data.server_time);
    if (!data.workers.length) {
      host.innerHTML = `
        <div class="empty">
          <p class="empty__t">No workers running</p>
          <p class="empty__d">Jobs will sit in pending until at least one worker is claiming. Each worker runs one job at a time.</p>
        </div>`;
      return;
    }
    host.innerHTML = `<div class="workers">${data.workers
      .map(
        (w) => `
      <div class="worker" data-status="${esc(w.status)}">
        <span>${esc(w.id)}</span>
        <span class="worker__k">pid ${w.pid}</span>
        <span class="worker__job">${
          w.current_job_id
            ? (w.status === "stopping" ? "finishing " : "") + esc(w.current_job_id) + "…"
            : "<span class='worker__k'>idle</span>"
        }</span>
        <span class="worker__k">${dur(w.uptime_seconds * 1000)} up · ${w.jobs_processed} done</span>
        <span class="worker__status">${esc(w.status)}</span>
      </div>`
      )
      .join("")}</div>`;
  } catch (err) {
    host.innerHTML = errorState(err);
  }
}

$("[data-worker-count]").addEventListener("input", (e) => {
  $("[data-start-count]").textContent = e.target.value || "1";
});

$("[data-start-workers]").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const count = Number($("[data-worker-count]").value || 1);
  btn.disabled = true;
  // spawn_workers blocks until the workers self-register, so this is a real
  // wait -- say what's happening rather than rendering workers that don't exist.
  btn.textContent = `Starting ${count}…`;
  try {
    const res = await api("/workers/start", {
      method: "POST",
      body: JSON.stringify({ count }),
    });
    toast(`Started ${res.count} worker${res.count === 1 ? "" : "s"}`);
    renderWorkers();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.innerHTML = `Start <span data-start-count>${count}</span> workers`;
  }
});

$("[data-stop-workers]").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  btn.textContent = "Stopping…";
  try {
    const res = await api("/workers/stop", { method: "POST", body: JSON.stringify({}) });
    const stuck = res.stopped.filter((w) => w.result !== "stopped").length;
    toast(
      stuck
        ? `${res.count - stuck} stopped, ${stuck} still finishing their job`
        : `Stopped ${res.count} worker${res.count === 1 ? "" : "s"}`
    );
    renderWorkers();
  } catch (err) {
    toast(err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = "Stop all";
  }
});

/* =========================================================================
   Config -- show the consequence of the numbers, not just the inputs
   ====================================================================== */

function renderLadder() {
  const retries = Number($('[data-cfg="max-retries"]').value);
  const base = Number($('[data-cfg="backoff-base"]').value);
  const el = $("[data-ladder]");
  if (!Number.isFinite(retries) || !Number.isFinite(base) || base <= 0 || retries < 0) {
    el.innerHTML = `<p class="ladder__note">Enter a retry count and a backoff base above.</p>`;
    return;
  }

  // Mirrors store.py: attempts increments at claim, so the first failure waits
  // base**1. Capped by max-backoff, like the core does.
  const cap = Number(state.configCache?.["max-backoff"]?.value ?? 3600);
  const delays = [];
  for (let attempt = 1; attempt <= retries; attempt++) {
    delays.push(Math.min(Math.pow(base, attempt), cap));
  }
  const total = delays.reduce((a, b) => a + b, 0);
  const peak = Math.max(...delays, 1);

  el.innerHTML = `
    <h3 class="eyebrow">What that means</h3>
    <div class="ladder__rungs">
      ${
        delays.length
          ? delays
              .map(
                (d, i) => `
        <div class="ladder__rung">
          <span class="ladder__k">fail ${i + 1}</span>
          <span class="ladder__bar" style="--w:${d / peak}"></span>
          <span class="ladder__n num">${d < 60 ? d.toFixed(d < 10 ? 0 : 0) + "s" : (d / 60).toFixed(1) + "m"}</span>
        </div>`
              )
              .join("")
          : `<p class="ladder__note">No retries: the first failure sends the job straight to the DLQ.</p>`
      }
    </div>
    <div class="ladder__end">
      <span>${retries + 1} attempt${retries ? "s" : ""} in total, then</span>
      <strong>dead</strong>
      <span>~${total < 60 ? Math.round(total) + "s" : (total / 60).toFixed(1) + "m"} after the first failure.</span>
    </div>
    <p class="ladder__note" style="margin-top:var(--sp-2)">
      Delays are capped at ${cap}s by max-backoff.
    </p>`;
}

async function renderConfig(first) {
  const rest = $("[data-config-rest]");
  if (first) rest.innerHTML = skeleton(6);
  try {
    const data = await api("/config");
    state.configCache = data.config;
    $('[data-cfg="max-retries"]').value = data.config["max-retries"].value;
    $('[data-cfg="backoff-base"]').value = data.config["backoff-base"].value;
    renderLadder();

    rest.innerHTML = `<div class="kv">${Object.entries(data.config)
      .filter(([k]) => !["max-retries", "backoff-base"].includes(k))
      .map(
        ([k, meta]) => `
        <span class="kv__k" title="${esc(meta.description)}">${esc(k)}</span>
        <span class="kv__v">${esc(meta.value)}${
          meta.source === "default" ? ' <span class="opt">default</span>' : ""
        }</span>`
      )
      .join("")}</div>`;
  } catch (err) {
    rest.innerHTML = errorState(err);
  }
}

$$('[data-cfg]').forEach((el) => el.addEventListener("input", renderLadder));

$("[data-save-config]").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    await api("/config", {
      method: "PATCH",
      body: JSON.stringify({
        "max-retries": $('[data-cfg="max-retries"]').value,
        "backoff-base": $('[data-cfg="backoff-base"]').value,
      }),
    });
    const saved = $("[data-config-saved]");
    saved.hidden = false;
    setTimeout(() => (saved.hidden = true), 2000);
    toast("Retry policy saved. New jobs will use it.");
  } catch (err) {
    toast(err.message, "error");
    renderConfig();
  } finally {
    btn.disabled = false;
  }
});

/* =========================================================================
   Enqueue
   ====================================================================== */

$$("[data-mode]").forEach((btn) =>
  btn.addEventListener("click", () => {
    const mode = btn.dataset.mode;
    $$("[data-mode]").forEach((b) => {
      b.classList.toggle("is-on", b === btn);
      b.setAttribute("aria-pressed", b === btn);
    });
    $("[data-enqueue-form]").hidden = mode !== "form";
    $("[data-enqueue-json]").hidden = mode !== "json";
  })
);

$("[data-enqueue]").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  const out = $("[data-enqueue-result]");
  const jsonMode = !$("[data-enqueue-json]").hidden;
  let payload;

  if (jsonMode) {
    try {
      payload = JSON.parse($("[data-eq-json]").value);
    } catch (err) {
      out.textContent = `That isn't valid JSON — ${err.message}`;
      out.dataset.err = "";
      delete out.dataset.ok;
      return;
    }
  } else {
    payload = {};
    $$("[data-eq]").forEach((el) => {
      const v = el.value.trim();
      if (!v) return;
      const key = el.dataset.eq;
      payload[key] = ["max_retries", "priority", "timeout", "delay"].includes(key)
        ? Number(v)
        : v;
    });
  }

  btn.disabled = true;
  try {
    const job = await api("/jobs", { method: "POST", body: JSON.stringify(payload) });
    out.textContent = `Enqueued ${job.id}`;
    out.dataset.ok = "";
    delete out.dataset.err;
    toast(`Enqueued ${job.id}`);
    if (!jsonMode) $$("[data-eq]").forEach((el) => (el.value = ""));
  } catch (err) {
    // Errors say what happened and what to do -- the server already phrases it
    // that way, so don't flatten it into "something went wrong".
    out.textContent = err.message;
    out.dataset.err = "";
    delete out.dataset.ok;
  } finally {
    btn.disabled = false;
  }
});

/* =========================================================================
   Job detail drawer
   ====================================================================== */

const drawer = $("[data-drawer]");
const scrim = $("[data-scrim]");
let lastFocus = null;

async function openJob(id) {
  lastFocus = document.activeElement;
  drawer.hidden = false;
  scrim.hidden = false;
  $("[data-drawer-body]").innerHTML = `<div class="dtl">${skeleton(5)}</div>`;
  drawer.focus();

  try {
    const job = await api(`/jobs/${encodeURIComponent(id)}`);
    trackSkew(job.server_time);
    const retryIn = job.state === "failed" ? secondsUntil(job.run_at) : null;

    $("[data-drawer-body]").innerHTML = `
      <div class="dtl" style="--c: var(--c-${job.state}); --tint: var(--tint-${job.state})">
        <div class="dtl__top">
          <div>
            <p class="eyebrow">${esc(job.state)}</p>
            <p class="dtl__id">${esc(job.id)}</p>
          </div>
          <div class="dtl__actions">
            ${job.state === "dead" ? `<button class="btn btn--go" data-retry="${esc(job.id)}">Retry</button>` : ""}
            ${job.state === "dead" ? `<button class="btn btn--danger" data-purge="${esc(job.id)}">Purge</button>` : ""}
            <button class="link-btn" data-close aria-label="Close">esc</button>
          </div>
        </div>

        <div class="dtl__cmd">${esc(job.command)}</div>

        ${
          retryIn != null
            ? `<div class="ring-wrap">
                 <div class="ring" style="--dur:${Math.max(retryIn, 0).toFixed(2)}s; --p0:${retryIn <= 0 ? 1 : 0}; --p:${retryIn <= 0 ? 1 : 0}"></div>
                 <div>
                   <p class="ring-wrap__t" data-countdown="${esc(job.run_at)}">${clock(retryIn)}</p>
                   <p class="ring-wrap__k">until attempt ${job.attempts + 1} of ${job.max_retries + 1}</p>
                   <p class="ring-wrap__k">next wait ${job.next_backoff_seconds}s · run_at ${esc(job.run_at.slice(11, 19))}Z</p>
                 </div>
               </div>`
            : ""
        }

        <div class="kv">
          <span class="kv__k">attempts</span><span class="kv__v">${job.attempts} of ${job.max_retries + 1}</span>
          <span class="kv__k">exit code</span><span class="kv__v">${job.exit_code ?? "—"}</span>
          <span class="kv__k">duration</span><span class="kv__v">${dur(job.duration_ms)}</span>
          <span class="kv__k">priority</span><span class="kv__v">${job.priority}</span>
          <span class="kv__k">timeout</span><span class="kv__v">${job.timeout || "none"}</span>
          <span class="kv__k">worker</span><span class="kv__v">${esc(job.worker_id || "—")}</span>
          <span class="kv__k">created</span><span class="kv__v">${ago(job.created_at)} ago</span>
          <span class="kv__k">run_at</span><span class="kv__v">${esc(job.run_at)}</span>
          ${job.last_error ? `<span class="kv__k">last error</span><span class="kv__v" style="color:var(--alarm)">${esc(job.last_error)}</span>` : ""}
        </div>

        <div>
          <h3 class="eyebrow" style="margin-bottom:var(--sp-3)">Attempts</h3>
          <div class="attempts">
            ${
              job.attempts_history.length
                ? job.attempts_history
                    .map(
                      (a) => `
              <div class="attempt" style="--c: var(--c-${a.outcome}); --tint: var(--tint-${a.outcome})">
                <span class="attempt__n">#${a.attempt}</span>
                <span class="attempt__err">${esc(a.error || "completed cleanly")}</span>
                <span class="attempt__meta">exit ${a.exit_code ?? "—"} · ${dur(a.duration_ms)}</span>
              </div>`
                    )
                    .join("")
                : `<p class="empty__d">No attempts recorded yet. This job hasn't been claimed by a worker.</p>`
            }
          </div>
        </div>

        <div>
          <h3 class="eyebrow" style="margin-bottom:var(--sp-3)">stdout <span class="opt">latest attempt</span></h3>
          <pre class="log">${esc(job.stdout)}</pre>
        </div>
        <div>
          <h3 class="eyebrow" style="margin-bottom:var(--sp-3)">stderr <span class="opt">latest attempt</span></h3>
          <pre class="log">${esc(job.stderr)}</pre>
        </div>
      </div>`;
  } catch (err) {
    $("[data-drawer-body]").innerHTML = `<div class="dtl">${errorState(err, "Close")}</div>`;
  }
}

function closeDrawer() {
  if (drawer.hidden) return;
  drawer.hidden = true;
  scrim.hidden = true;
  lastFocus?.focus();
}
scrim.addEventListener("click", closeDrawer);

/* =========================================================================
   Actions (delegated, so they work in the list and the drawer alike)
   ====================================================================== */

document.addEventListener("click", async (e) => {
  const strip = e.target.closest("[data-job]");
  const retryBtn = e.target.closest("[data-retry]");
  const purgeBtn = e.target.closest("[data-purge]");
  const closeBtn = e.target.closest("[data-close]");
  const retryLoad = e.target.closest("[data-retry-load]");

  if (closeBtn) return closeDrawer();
  if (retryLoad) return render(state.screen, { first: true });

  if (retryBtn) {
    e.stopPropagation();
    const id = retryBtn.dataset.retry;
    const row = retryBtn.closest(".strip");
    // Optimistic: the row leaves the DLQ immediately, and comes back if the
    // server disagrees.
    row?.style.setProperty("opacity", "0.4");
    try {
      await api(`/dlq/${encodeURIComponent(id)}/retry`, { method: "POST" });
      toast(`Retried ${id} — back in pending`);
      closeDrawer();
      refresh();
    } catch (err) {
      row?.style.removeProperty("opacity");
      toast(err.message, "error");
    }
    return;
  }

  if (purgeBtn) {
    e.stopPropagation();
    const id = purgeBtn.dataset.purge;
    if (!confirm(`Purge ${id}? This deletes the job and its attempt history.`)) return;
    try {
      await api(`/dlq/${encodeURIComponent(id)}`, { method: "DELETE" });
      toast(`Purged ${id}`);
      closeDrawer();
      refresh();
    } catch (err) {
      toast(err.message, "error");
    }
    return;
  }

  if (strip && strip.dataset.job) {
    transition(() => openJob(strip.dataset.job));
  }
});

$("[data-dlq-retry-all]").addEventListener("click", async () => {
  const n = state.stats?.jobs.dead ?? 0;
  if (!confirm(`Retry all ${n} dead jobs? Each goes back to pending with a fresh retry budget.`)) return;
  try {
    const res = await api("/dlq/retry-all", { method: "POST", body: JSON.stringify({}) });
    toast(`Retried ${res.count} job${res.count === 1 ? "" : "s"}`);
    refresh();
  } catch (err) {
    toast(err.message, "error");
  }
});

/* =========================================================================
   Keyboard
   ====================================================================== */

const sheet = $("[data-sheet]");
const toggleSheet = (show) => (sheet.hidden = !show);
$("[data-shortcuts]").addEventListener("click", () => toggleSheet(true));
$("[data-sheet-close]").addEventListener("click", () => toggleSheet(false));
sheet.addEventListener("click", (e) => e.target === sheet && toggleSheet(false));

let goMode = false;
const GO = { o: "overview", j: "jobs", d: "dlq", w: "workers", c: "config", e: "enqueue" };

document.addEventListener("keydown", (e) => {
  const typing = /^(INPUT|TEXTAREA)$/.test(e.target.tagName);

  if (e.key === "Escape") {
    if (!sheet.hidden) return toggleSheet(false);
    if (!drawer.hidden) return closeDrawer();
    if (typing) e.target.blur();
    return;
  }
  if (typing) return;

  if (goMode) {
    goMode = false;
    if (GO[e.key]) location.hash = `#/${GO[e.key]}`;
    return;
  }

  switch (e.key) {
    case "/":
      e.preventDefault();
      location.hash = "#/jobs";
      $("[data-search]").focus();
      break;
    case "?":
      toggleSheet(sheet.hidden);
      break;
    case "g":
      goMode = true;
      setTimeout(() => (goMode = false), 1200);
      break;
    case "j":
    case "k": {
      const rows = $$(`[data-screen="${state.screen}"] [data-job]`);
      if (!rows.length) return;
      e.preventDefault();
      rows[state.selected]?.setAttribute("aria-selected", "false");
      state.selected = Math.max(
        0,
        Math.min(rows.length - 1, state.selected + (e.key === "j" ? 1 : -1))
      );
      const row = rows[state.selected];
      row.setAttribute("aria-selected", "true");
      row.scrollIntoView({ block: "nearest" });
      break;
    }
    case "Enter": {
      const row = $$(`[data-screen="${state.screen}"] [data-job]`)[state.selected];
      if (row) transition(() => openJob(row.dataset.job));
      break;
    }
    case "r": {
      const row = $$(`[data-screen="${state.screen}"] [data-job]`)[state.selected];
      row?.querySelector("[data-retry]")?.click();
      break;
    }
  }
});

/* =========================================================================
   Live: SSE with real reconnect and an honest connection state
   ====================================================================== */

let es = null;
let backoff = 1000;
let refreshTimer = null;

const conn = $("[data-conn]");
function setConn(status, text) {
  conn.dataset.conn = status;
  $(".conn__text", conn).textContent = text;
}

/** Coalesce bursts: a chatty stream must not cause a render per event. */
function refresh() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => render(state.screen, { first: false }), 120);
}

function connect() {
  es?.close();
  setConn("connecting", "connecting");
  es = new EventSource(`${API}/api/events`);

  es.onopen = () => {
    backoff = 1000;
    setConn("live", "live");
  };
  ["job.updated", "job.removed", "worker.updated", "config.updated"].forEach((evt) =>
    es.addEventListener(evt, refresh)
  );
  es.onerror = () => {
    es.close();
    // Never pretend stale data is live.
    setConn("down", `reconnecting in ${Math.round(backoff / 1000)}s`);
    setTimeout(connect, backoff);
    backoff = Math.min(backoff * 2, 30000);
  };
}

/* ------------------------------------------------------------------ render */

function render(screen, { first = false } = {}) {
  ({
    overview: renderOverview,
    jobs: renderJobs,
    dlq: renderDLQ,
    workers: renderWorkers,
    config: renderConfig,
    enqueue: () => {},
  })[screen](first);
}

route();
connect();
