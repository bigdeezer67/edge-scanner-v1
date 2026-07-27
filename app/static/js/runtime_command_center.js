(() => {
  const $ = (id) => document.getElementById(id);
  const state = { busy: new Set() };
  const fmtAge = (ts) => {
    if (!ts) return "Never";
    const s = Math.max(0, Math.floor(Date.now() / 1000 - ts));
    if (s < 60) return `${s}s ago`;
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  };
  const fmtFuture = (ts) => {
    if (!ts) return "—";
    const s = Math.floor(ts - Date.now() / 1000);
    return s <= 0 ? "Due" : s < 60 ? `${s}s` : `${Math.ceil(s / 60)}m`;
  };
  const fmtDuration = (ms) => ms == null ? "—" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;
  const fmtUptime = (s) => {
    s = Number(s || 0);
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  };
  const esc = (v) => String(v ?? "").replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
  const toast = (message, bad = false) => {
    const el = $("runtime-toast"); el.textContent = message; el.className = `runtime-toast show ${bad ? "bad" : ""}`;
    setTimeout(() => el.className = "runtime-toast", 2600);
  };
  function renderRuntime(runtime, jobs) {
    const counts = runtime.health_counts || {};
    $("metric-runtime").textContent = runtime.status === "ok" ? "Operational" : "Degraded";
    $("metric-workers").textContent = `${runtime.running_tasks || 0} / ${runtime.job_count || jobs.length}`;
    $("metric-healthy").textContent = `${counts.HEALTHY || 0} / ${counts.IDLE || 0}`;
    $("metric-problems").textContent = `${(counts.FAILED || 0) + (counts.STALLED || 0)}`;
    $("metric-uptime").textContent = fmtUptime(runtime.uptime_seconds);
    const pill = $("manager-pill"); pill.className = `runtime-pill ${runtime.status === "ok" ? "ok" : "degraded"}`;
    pill.querySelector("b").textContent = runtime.status === "ok" ? "Runtime healthy" : "Runtime degraded";
  }
  function controls(job) {
    const name = encodeURIComponent(job.name), busy = state.busy.has(job.name) ? "disabled" : "";
    if (job.paused || job.health === "PAUSED") {
      return `<button ${busy} data-action="resume" data-job="${esc(job.name)}">Resume</button><button ${busy} data-action="run-now" data-job="${esc(job.name)}">Run now</button>`;
    }
    return `<button ${busy} data-action="pause" data-job="${esc(job.name)}">Pause</button><button ${busy} data-action="run-now" data-job="${esc(job.name)}">Run now</button><button ${busy} data-action="restart" data-job="${esc(job.name)}">Restart</button>`;
  }
  function renderJobs(jobs) {
    $("runtime-jobs").innerHTML = jobs.length ? jobs.map(job => `
      <tr>
        <td><b>${esc(job.name)}</b><small>${esc(job.metadata?.category || "runtime worker")}</small></td>
        <td><span class="health-badge ${String(job.health).toLowerCase()}">${esc(job.health)}</span></td>
        <td>${fmtAge(job.last_success_at)}</td><td>${fmtDuration(job.average_duration_ms)}</td>
        <td>${job.runs || 0}<small>${job.successes || 0} successful</small></td>
        <td class="${job.errors ? "error-text" : ""}">${job.errors || 0}<small>${job.consecutive_errors || 0} consecutive</small></td>
        <td>${job.total_work_units || 0}<small>${job.last_work_units || 0} last run</small></td>
        <td>${fmtFuture(job.next_run_at)}</td><td><div class="job-controls">${controls(job)}</div></td>
      </tr>`).join("") : `<tr><td colspan="9" class="empty-state">No runtime workers are registered.</td></tr>`;
  }
  function renderAudit(events) {
    $("audit-count").textContent = `${events.length} events`;
    $("runtime-audit").innerHTML = events.length ? events.map(e => `<div class="audit-row"><span class="audit-severity ${String(e.severity).toLowerCase()}">${esc(e.severity)}</span><div><b>${esc(e.event.replaceAll('_',' '))}</b><p>${esc(e.job_name || "Runtime manager")} · ${fmtAge(e.timestamp)}</p></div></div>`).join("") : `<div class="empty-state">No audit events recorded yet.</div>`;
  }
  async function load() {
    try {
      const [runtimeRes, jobsRes, auditRes] = await Promise.all([
        fetch("/api/system/runtime", {cache:"no-store"}), fetch("/api/system/runtime/jobs", {cache:"no-store"}), fetch("/api/system/runtime/audit?limit=40", {cache:"no-store"})
      ]);
      if (!runtimeRes.ok || !jobsRes.ok || !auditRes.ok) throw new Error("Runtime API request failed");
      const runtime = await runtimeRes.json(), jobsData = await jobsRes.json(), audit = await auditRes.json();
      renderRuntime(runtime, jobsData.jobs || []); renderJobs(jobsData.jobs || []); renderAudit(audit.events || []);
    } catch (err) { toast(err.message || "Unable to load runtime status", true); }
  }
  async function action(job, action) {
    state.busy.add(job); await load();
    try {
      const res = await fetch(`/api/system/runtime/jobs/${encodeURIComponent(job)}/${action}`, {method:"POST"});
      const data = await res.json(); if (!res.ok) throw new Error(data.detail || "Control request failed");
      toast(`${job}: ${action.replace('-', ' ')} accepted`);
    } catch (err) { toast(err.message || "Control request failed", true); }
    finally { state.busy.delete(job); await load(); }
  }
  document.addEventListener("click", e => {
    const btn = e.target.closest("[data-action]"); if (btn) action(btn.dataset.job, btn.dataset.action);
  });
  $("refresh-runtime").addEventListener("click", load);
  load(); setInterval(load, 5000);
})();
