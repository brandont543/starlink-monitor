const state = {
  range: "24h",
  sort: "start",
  dir: "desc",
  kind: "all",
  severity: "all",
  status: null,
  settings: null,
};

const charts = {};

function $(id) {
  return document.getElementById(id);
}

function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));
}

function formatMs(value) {
  if (value == null || Number.isNaN(value)) return "—";
  return `${Math.round(value)} ms`;
}

function formatMbps(value) {
  if (value == null || Number.isNaN(value)) return "—";
  if (value >= 100) return `${value.toFixed(0)} Mbps`;
  return `${value.toFixed(1)} Mbps`;
}

function formatPct(value, digits = 1) {
  if (value == null || Number.isNaN(value)) return "—";
  return `${value.toFixed(digits)}%`;
}

function formatDuration(seconds) {
  if (seconds == null || Number.isNaN(seconds)) return "—";
  const s = Math.max(0, seconds);
  if (s < 10) return `${s.toFixed(1)}s`;
  if (s < 60) return `${Math.round(s)}s`;
  const minutes = Math.floor(s / 60);
  if (minutes < 60) return `${minutes}m ${Math.round(s % 60)}s`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ${minutes % 60}m`;
  const days = Math.floor(hours / 24);
  return `${days}d ${hours % 24}h`;
}

function formatClock(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}

function formatTick(ts, span) {
  const date = new Date(ts * 1000);
  if (span > 2 * 86400) {
    return date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }
  return date.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

function toast(message) {
  const el = $("toast");
  el.hidden = false;
  el.textContent = message;
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => {
    el.hidden = true;
  }, 6000);
}

function showBanner(message) {
  const el = $("banner");
  if (!message) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.textContent = message;
}

class TimeChart {
  constructor(canvas) {
    this.canvas = canvas;
    this.frame = canvas.parentElement;
    this.tip = document.createElement("div");
    this.tip.className = "chart-tip";
    this.tip.hidden = true;
    this.frame.appendChild(this.tip);
    this.model = null;
    this.pointer = null;
    canvas.addEventListener("mousemove", (event) => {
      const rect = canvas.getBoundingClientRect();
      this.pointer = { x: event.clientX - rect.left, y: event.clientY - rect.top };
      this.draw();
    });
    canvas.addEventListener("mouseleave", () => {
      this.pointer = null;
      this.tip.hidden = true;
      this.draw();
    });
    new ResizeObserver(() => this.draw()).observe(this.frame);
  }

  setModel(model) {
    this.model = model;
    this.draw();
  }

  draw() {
    const canvas = this.canvas;
    const model = this.model;
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    const width = canvas.clientWidth || this.frame.clientWidth;
    const height = canvas.clientHeight || this.frame.clientHeight || 220;
    if (width < 20 || height < 20) return;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    const series = (model && model.series) || [];
    const hasPoints = series.some((item) => (item.points || []).some((point) => Number.isFinite(point.y)));
    if (!model || !hasPoints) {
      ctx.fillStyle = "#93a1b3";
      ctx.font = "13px Segoe UI, sans-serif";
      ctx.fillText((model && model.empty) || "Waiting for samples…", 16, 28);
      this.tip.hidden = true;
      return;
    }

    const pad = { l: 54, r: model.right ? 54 : 16, t: 14, b: 28 };
    const innerW = width - pad.l - pad.r;
    const innerH = height - pad.t - pad.b;
    const times = [];
    series.forEach((item) => item.points.forEach((point) => {
      if (Number.isFinite(point.t)) times.push(point.t);
    }));
    (model.bands || []).forEach((band) => {
      if (Number.isFinite(band.start)) times.push(band.start);
      if (Number.isFinite(band.end)) times.push(band.end);
    });
    let x0 = model.start != null ? model.start : Math.min(...times);
    let x1 = model.end != null ? model.end : Math.max(...times);
    if (!(x1 > x0)) {
      x1 = x0 + 1;
    }
    const xOf = (t) => pad.l + ((t - x0) / (x1 - x0)) * innerW;

    const leftVals = [];
    const rightVals = [];
    series.forEach((item) => {
      item.points.forEach((point) => {
        if (!Number.isFinite(point.y)) return;
        (item.axis === "right" ? rightVals : leftVals).push(point.y);
      });
    });
    const left = scaleOf(leftVals, model.yMin, model.yMax);
    const right = scaleOf(rightVals.length ? rightVals : [0, 1], model.y2Min, model.y2Max);
    const yOf = (value, axis) => {
      const scale = axis === "right" ? right : left;
      return pad.t + (1 - (value - scale[0]) / (scale[1] - scale[0])) * innerH;
    };

    ctx.strokeStyle = "rgba(232,238,246,0.08)";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#6d7c8f";
    ctx.font = "11px Segoe UI, sans-serif";
    for (let i = 0; i <= 4; i += 1) {
      const y = pad.t + (innerH * i) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(width - pad.r, y);
      ctx.stroke();
      const value = left[1] - ((left[1] - left[0]) * i) / 4;
      ctx.fillText(formatAxis(value, model.formatLeft), 6, y + 4);
    }
    if (model.right) {
      ctx.textAlign = "right";
      for (let i = 0; i <= 4; i += 1) {
        const y = pad.t + (innerH * i) / 4;
        const value = right[1] - ((right[1] - right[0]) * i) / 4;
        ctx.fillText(formatAxis(value, model.formatRight), width - 6, y + 4);
      }
      ctx.textAlign = "left";
    }

    (model.bands || []).forEach((band) => {
      const start = Math.max(band.start, x0);
      const end = Math.min(band.end ?? x1, x1);
      if (end <= start) return;
      ctx.fillStyle = band.severity === "micro" ? "rgba(158,183,255,0.13)" : "rgba(255,109,109,0.16)";
      ctx.fillRect(xOf(start), pad.t, Math.max(1, xOf(end) - xOf(start)), innerH);
    });

    series.forEach((item) => {
      ctx.beginPath();
      ctx.lineWidth = 1.8;
      ctx.strokeStyle = item.color;
      let drawing = false;
      item.points.forEach((point) => {
        if (!Number.isFinite(point.t) || !Number.isFinite(point.y)) {
          drawing = false;
          return;
        }
        const x = xOf(point.t);
        const y = yOf(point.y, item.axis);
        if (!drawing) {
          ctx.moveTo(x, y);
          drawing = true;
        } else {
          ctx.lineTo(x, y);
        }
      });
      ctx.stroke();
      const finite = item.points.filter((point) => Number.isFinite(point.y));
      if (finite.length && finite.length < 4) {
        finite.forEach((point) => {
          ctx.fillStyle = item.color;
          ctx.beginPath();
          ctx.arc(xOf(point.t), yOf(point.y, item.axis), 3, 0, Math.PI * 2);
          ctx.fill();
        });
      }
    });

    const span = x1 - x0;
    ctx.fillStyle = "#6d7c8f";
    ctx.font = "11px Segoe UI, sans-serif";
    for (let i = 0; i < 4; i += 1) {
      const t = x0 + (span * i) / 3;
      ctx.fillText(formatTick(t, span), xOf(t), height - 8);
    }

    if (!this.pointer) {
      this.tip.hidden = true;
      return;
    }
    const t = x0 + ((this.pointer.x - pad.l) / innerW) * (x1 - x0);
    if (t < x0 || t > x1) {
      this.tip.hidden = true;
      return;
    }
    ctx.strokeStyle = "rgba(232,238,246,0.35)";
    ctx.beginPath();
    ctx.moveTo(this.pointer.x, pad.t);
    ctx.lineTo(this.pointer.x, pad.t + innerH);
    ctx.stroke();
    const rows = [`<strong>${esc(formatClock(t))}</strong>`];
    series.forEach((item) => {
      const nearest = nearestPoint(item.points, t);
      if (!nearest || !Number.isFinite(nearest.y)) return;
      const formatted = item.axis === "right" ? formatAxis(nearest.y, model.formatRight) : formatAxis(nearest.y, model.formatLeft);
      rows.push(`${esc(item.name)} ${esc(formatted)}`);
    });
    this.tip.hidden = false;
    this.tip.innerHTML = rows.join("<br>");
    const leftPx = Math.min(width - 180, Math.max(8, this.pointer.x + 12));
    this.tip.style.left = `${leftPx}px`;
    this.tip.style.top = "18px";
  }
}

function scaleOf(values, forcedMin, forcedMax) {
  const nums = values.filter((value) => Number.isFinite(value));
  if (!nums.length) return [0, 1];
  let min = forcedMin != null ? forcedMin : Math.min(...nums);
  let max = forcedMax != null ? forcedMax : Math.max(...nums);
  if (min === max) {
    min -= 1;
    max += 1;
  }
  const pad = (max - min) * 0.1;
  if (forcedMin == null) min -= pad;
  if (forcedMax == null) max += pad;
  if (forcedMin != null) min = forcedMin;
  if (forcedMax != null) max = forcedMax;
  return [min, max];
}

function formatAxis(value, kind) {
  if (kind === "ms") return Math.abs(value) < 10 ? value.toFixed(1) : String(Math.round(value));
  if (kind === "pct") return `${value.toFixed(0)}%`;
  if (kind === "mbps") return value >= 100 ? value.toFixed(0) : value.toFixed(1);
  return String(Math.round(value));
}

function nearestPoint(points, t) {
  let best = null;
  let bestDist = Infinity;
  points.forEach((point) => {
    if (!Number.isFinite(point.t)) return;
    const dist = Math.abs(point.t - t);
    if (dist < bestDist) {
      best = point;
      bestDist = dist;
    }
  });
  return best;
}

function legend(id, items) {
  $(id).innerHTML = items.map((item) => `<span><i class="swatch" style="background:${item.color}"></i>${esc(item.name)}</span>`).join("");
}

function renderStatus() {
  const status = state.status;
  if (!status) return;
  const link = status.state || "pending";
  $("hero").dataset.state = link === "online" || link === "degraded" || link === "offline" ? link : "pending";
  const labels = { online: "Online", degraded: "Degraded", offline: "Offline" };
  $("hero-state").textContent = labels[link] || "Waiting";
  $("hero-latency").textContent = formatMs(status.latency_ms);
  $("hero-jitter").textContent = formatMs(status.jitter_ms);
  $("hero-loss").textContent = status.loss_pct == null ? "—" : formatPct(status.loss_pct);
  const speed = status.speed || {};
  $("hero-down").textContent = formatMbps(speed.download_mbps);
  $("hero-up").textContent = formatMbps(speed.upload_mbps);
  const dish = status.dish || {};
  if (dish.reachable) {
    const obst = dish.obstruction_pct == null ? "" : ` · ${dish.obstruction_pct.toFixed(2)}% sky blocked`;
    $("hero-dish").textContent = `${dish.state || "Reachable"}${obst}`;
    $("dish-tip").hidden = true;
  } else if (dish.reachable === false) {
    $("hero-dish").textContent = "Unreachable";
    $("dish-tip").hidden = false;
    $("dish-tip").textContent = dish.tip || "Dish telemetry is unavailable.";
  } else {
    $("hero-dish").textContent = "Checking";
    $("dish-tip").hidden = true;
  }
  const session = status.server_time && status.session_started_at
    ? `This session ${formatDuration(status.server_time - status.session_started_at)}`
    : "Starting";
  const since = status.recording_since ? ` · recording since ${formatClock(status.recording_since)}` : "";
  const method = status.probe_method && status.probe_method !== "auto" ? ` · probes via ${status.probe_method.toUpperCase()}` : "";
  $("hero-session").textContent = session + since + method;
  $("hero-targets").innerHTML = (status.targets || []).map((target) => {
    const cls = target.ok ? "on" : "off";
    const latency = target.ok && target.latency_ms != null ? ` ${Math.round(target.latency_ms)}ms` : "";
    return `<span class="target"><i class="dot ${cls}"></i>${esc(target.target)}${esc(latency)}</span>`;
  }).join("");

  const test = status.speedtest || {};
  const running = Boolean(test.running);
  if (running) {
    state.speedWatch = true;
    state.sawRunning = true;
  }
  const finished = state.sawRunning && !running && (test.phase === "done" || test.phase === "error");
  if (state.speedWatch && finished && !state.speedWatchTimer) {
    state.speedWatchTimer = setTimeout(() => {
      state.speedWatch = false;
      state.speedWatchTimer = null;
      $("speed-progress").hidden = true;
    }, 6000);
    if (!state.refreshedAfterSpeed) {
      state.refreshedAfterSpeed = true;
      loadRange().catch(() => {});
    }
  }
  $("run-speed").disabled = running;
  $("run-speed").textContent = running ? "Testing…" : "Run speed test";
  $("pause-speed").textContent = test.paused ? "Resume tests" : "Pause tests";
  $("pause-speed").setAttribute("aria-pressed", test.paused ? "true" : "false");
  const showProgress = running || state.speedWatch || test.phase === "error";
  $("speed-progress").hidden = !showProgress;
  if (showProgress) {
    $("speed-progress-label").textContent = state.speedWatch && !test.message ? "Starting speed test" : (test.message || "Speed test");
    const pct = Math.round((test.progress || (running ? 0.04 : 0)) * 100);
    $("speed-progress-pct").textContent = `${Math.max(0, Math.min(100, pct))}%`;
    $("speed-progress-bar").style.width = `${Math.max(4, Math.min(100, pct || 4))}%`;
  }
  const awake = Boolean(status.keep_awake);
  $("keep-awake").setAttribute("aria-pressed", awake ? "true" : "false");
  $("keep-awake").textContent = status.keep_awake_supported
    ? (awake ? "Keep awake on" : "Keep awake off")
    : (awake ? "Keep awake saved" : "Keep awake off");
  $("footer-version").textContent = `Starlink Monitor ${status.version || ""}`.trim();
  if (status.server_time) {
    $("updated").textContent = `Updated ${new Date(status.server_time * 1000).toLocaleTimeString()}`;
  }
}

function speedSpread(count, low, high) {
  if (!count) return "no tests yet";
  if (low == null || high == null || Math.abs(low - high) < 0.05) {
    return count === 1 ? "1 test" : `${count} tests`;
  }
  return `${formatMbps(low)} – ${formatMbps(high)}`;
}

function renderSummary(summary) {
  if (!summary) return;
  $("score-uptime").textContent = summary.uptime_pct == null ? "—" : formatPct(summary.uptime_pct, summary.uptime_pct > 99 ? 2 : 1);
  $("score-coverage").textContent = summary.monitored_s ? `over ${formatDuration(summary.monitored_s)}` : "no samples yet";
  $("score-outages").textContent = summary.outage_count == null ? "—" : String(summary.outage_count);
  const bits = [];
  if (summary.micro_count) bits.push(`${summary.micro_count} micro`);
  if (summary.dish_outage_count) bits.push(`${summary.dish_outage_count} dish`);
  $("score-micros").textContent = bits.join(" · ");
  $("score-down").textContent = formatDuration(summary.downtime_s || 0);
  $("score-longest").textContent = summary.longest_outage_s ? `longest ${formatDuration(summary.longest_outage_s)}` : "";
  const latency = summary.latency || {};
  $("score-latency").textContent = latency.median == null ? "—" : formatMs(latency.median);
  $("score-latency-tail").textContent = latency.p95 == null ? "" : `p95 ${formatMs(latency.p95)} · p99 ${formatMs(latency.p99)}`;
  const speed = summary.speed || {};
  $("score-download").textContent = speed.tests ? formatMbps(speed.download_avg) : "—";
  $("score-download-range").textContent = speedSpread(speed.tests, speed.download_min, speed.download_max);
  $("score-upload").textContent = speed.tests ? formatMbps(speed.upload_avg) : "—";
  $("score-upload-range").textContent = speedSpread(speed.tests, speed.upload_min, speed.upload_max);
  const names = {
    video_calls: "Video calls",
    gaming: "Gaming",
    streaming: "Streaming",
    browsing: "Browsing",
  };
  $("ready").innerHTML = Object.entries(summary.readiness || {}).map(([key, item]) => `
    <article class="${esc(item.rating)}">
      <h3>${esc(names[key] || key)}</h3>
      <div class="rating">${esc(item.rating)}</div>
      <p>${esc(item.detail)}</p>
    </article>
  `).join("");
}

function renderHistory(history) {
  const bands = (history.outages || []).map((outage) => ({
    start: outage.start_ts,
    end: outage.end_ts || history.end,
    severity: outage.severity,
  }));
  charts.latency.setModel({
    empty: "Waiting for latency samples…",
    start: history.start,
    end: history.end,
    formatLeft: "ms",
    series: [
      { name: "Latency", color: "#8ee7c8", axis: "left", points: (history.latency || []).map((p) => ({ t: p.t, y: p.latency_ms })) },
      { name: "Jitter", color: "#9eb7ff", axis: "left", points: (history.latency || []).map((p) => ({ t: p.t, y: p.jitter_ms })) },
    ],
    bands,
  });
  legend("legend-latency", [
    { name: "Latency", color: "#8ee7c8" },
    { name: "Jitter", color: "#9eb7ff" },
  ]);
  charts.speed.setModel({
    empty: "No speed tests in this range yet.",
    start: history.start,
    end: history.end,
    formatLeft: "mbps",
    series: [
      { name: "Download", color: "#8ee7c8", axis: "left", points: (history.speed || []).map((p) => ({ t: p.t, y: p.download_mbps })) },
      { name: "Upload", color: "#e6b15a", axis: "left", points: (history.speed || []).map((p) => ({ t: p.t, y: p.upload_mbps })) },
    ],
  });
  legend("legend-speed", [
    { name: "Download", color: "#8ee7c8" },
    { name: "Upload", color: "#e6b15a" },
  ]);
  charts.loss.setModel({
    empty: "Waiting for loss samples…",
    start: history.start,
    end: history.end,
    formatLeft: "pct",
    yMin: 0,
    yMax: 100,
    series: [
      { name: "Loss", color: "#ff8b8b", axis: "left", points: (history.loss || []).map((p) => ({ t: p.t, y: p.loss_pct })) },
    ],
    bands,
  });
  legend("legend-loss", [{ name: "Packet loss", color: "#ff8b8b" }]);
  const dish = history.dish || [];
  const card = $("dish-chart-card");
  if (!dish.length) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  charts.dish.setModel({
    empty: "No dish telemetry in this range.",
    start: history.start,
    end: history.end,
    right: true,
    formatLeft: "pct",
    formatRight: "ms",
    series: [
      { name: "Obstruction", color: "#e6b15a", axis: "left", points: dish.map((p) => ({ t: p.t, y: p.obstruction_pct })) },
      { name: "Pop ping", color: "#9eb7ff", axis: "right", points: dish.map((p) => ({ t: p.t, y: p.pop_ping_latency_ms })) },
    ],
  });
  legend("legend-dish", [
    { name: "Obstruction %", color: "#e6b15a" },
    { name: "Pop ping ms", color: "#9eb7ff" },
  ]);
}

function renderOutages(rows) {
  const body = $("outage-body");
  if (!rows.length) {
    body.innerHTML = '<tr><td class="empty" colspan="6">No outages in this range.</td></tr>';
    return;
  }
  body.innerHTML = rows.map((row) => {
    const end = row.open ? "ongoing" : formatClock(row.end_ts);
    return `<tr>
      <td>${esc(formatClock(row.start_ts))}<div class="muted">${row.open ? "ongoing" : esc(end)}</div></td>
      <td>${esc(formatDuration(row.duration_s))}</td>
      <td>${esc(row.kind)}</td>
      <td class="sev ${esc(row.severity)}">${esc(row.severity)}</td>
      <td class="reason">${esc(row.reason || "")}</td>
      <td>${esc(row.dish_reason || "")}</td>
    </tr>`;
  }).join("");
}

async function loadRange() {
  const range = new URLSearchParams({ range: state.range });
  const outageQuery = new URLSearchParams({
    range: state.range,
    kind: state.kind,
    severity: state.severity,
    sort: state.sort,
    direction: state.dir,
  });
  const [historyRes, summaryRes, outageRes] = await Promise.all([
    fetch(`/api/history?${range}`),
    fetch(`/api/summary?${range}`),
    fetch(`/api/outages?${outageQuery}`),
  ]);
  if (!historyRes.ok || !summaryRes.ok || !outageRes.ok) {
    throw new Error("history request failed");
  }
  renderHistory(await historyRes.json());
  renderSummary(await summaryRes.json());
  const outages = await outageRes.json();
  renderOutages(outages.outages || []);
}

let statusGeneration = 0;

async function refreshStatus() {
  const generation = ++statusGeneration;
  clearTimeout(state.statusTimer);
  try {
    const response = await fetch("/api/status");
    if (generation !== statusGeneration) return;
    if (!response.ok) throw new Error(String(response.status));
    state.status = await response.json();
    renderStatus();
    showBanner("");
    const test = state.status.speedtest || {};
    const soon = test.next_in_s != null && test.next_in_s < 8;
    const wait = test.running || state.speedWatch || soon ? 250 : 2000;
    state.statusTimer = setTimeout(refreshStatus, wait);
  } catch (error) {
    if (generation !== statusGeneration) return;
    showBanner("Can't reach the local monitor service. It may still be starting.");
    state.statusTimer = setTimeout(refreshStatus, 2000);
  }
}

async function loadSettings() {
  const response = await fetch("/api/settings");
  if (!response.ok) return;
  const settings = await response.json();
  state.settings = settings;
  $("set-ping").value = settings.ping_interval_s;
  $("set-speed").value = Math.round(settings.speedtest_interval_s / 60);
  $("set-dish-interval").value = settings.dish_poll_interval_s;
  $("set-targets").value = (settings.ping_targets || []).join(", ");
  $("set-dns").value = settings.dns_check_host;
  $("set-http").value = settings.http_check_url;
  $("set-dish").value = settings.dish_grpc_addr;
  $("set-awake").checked = Boolean(settings.keep_awake);
}

async function saveSettings(event) {
  event.preventDefault();
  const body = {
    ping_interval_s: Number($("set-ping").value),
    speedtest_interval_s: Number($("set-speed").value) * 60,
    dish_poll_interval_s: Number($("set-dish-interval").value),
    ping_targets: $("set-targets").value.split(/[\s,]+/).filter(Boolean),
    dns_check_host: $("set-dns").value.trim(),
    http_check_url: $("set-http").value.trim(),
    dish_grpc_addr: $("set-dish").value.trim(),
    keep_awake: $("set-awake").checked,
  };
  const response = await fetch("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json().catch(() => ({}));
  $("settings-msg").textContent = response.ok ? "Saved" : (payload.detail || "Could not save");
  if (response.ok) {
    state.settings = payload;
    toast("Settings saved");
  }
}

async function toggleAwake() {
  const next = !($("keep-awake").getAttribute("aria-pressed") === "true");
  const response = await fetch("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ keep_awake: next }),
  });
  if (response.ok) {
    $("set-awake").checked = next;
  }
}

async function togglePause() {
  const paused = state.status && state.status.speedtest && state.status.speedtest.paused;
  await fetch(paused ? "/api/speedtest/resume" : "/api/speedtest/pause", { method: "POST" });
}

async function runSpeed() {
  clearTimeout(state.speedWatchTimer);
  state.speedWatchTimer = null;
  state.speedWatch = true;
  state.sawRunning = false;
  state.refreshedAfterSpeed = false;
  $("speed-progress").hidden = false;
  $("speed-progress-label").textContent = "Starting speed test";
  $("speed-progress-pct").textContent = "4%";
  $("speed-progress-bar").style.width = "4%";
  $("run-speed").disabled = true;
  $("run-speed").textContent = "Testing…";
  const response = await fetch("/api/speedtest/start", { method: "POST" });
  const payload = await response.json().catch(() => ({}));
  if (payload.queued) toast("Speed test queued");
  refreshStatus();
}

async function downloadExport(fmt) {
  const response = await fetch(`/api/export.${fmt}?range=${encodeURIComponent(state.range)}&save=1`);
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    toast(payload.detail || "Export failed");
    return;
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  const match = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
  link.href = url;
  link.download = match ? match[1] : `starlink.${fmt}`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
  const saved = response.headers.get("X-Saved-Path");
  toast(saved ? `Saved ${saved}` : "Export ready");
}

function init() {
  charts.latency = new TimeChart($("chart-latency"));
  charts.speed = new TimeChart($("chart-speed"));
  charts.loss = new TimeChart($("chart-loss"));
  charts.dish = new TimeChart($("chart-dish"));
  document.querySelectorAll(".ranges button").forEach((button) => {
    button.addEventListener("click", () => {
      state.range = button.dataset.range;
      document.querySelectorAll(".ranges button").forEach((item) => {
        const active = item === button;
        item.classList.toggle("active", active);
        item.setAttribute("aria-selected", active ? "true" : "false");
      });
      loadRange().catch(() => showBanner("Couldn't load this time range."));
    });
  });
  $("filter-kind").addEventListener("change", (event) => {
    state.kind = event.target.value;
    loadRange().catch(() => {});
  });
  $("filter-severity").addEventListener("change", (event) => {
    state.severity = event.target.value;
    loadRange().catch(() => {});
  });
  document.querySelectorAll("[data-sort]").forEach((button) => {
    button.addEventListener("click", () => {
      const key = button.dataset.sort;
      if (state.sort === key) state.dir = state.dir === "desc" ? "asc" : "desc";
      else {
        state.sort = key;
        state.dir = "desc";
      }
      loadRange().catch(() => {});
    });
  });
  $("settings-form").addEventListener("submit", (event) => {
    saveSettings(event).catch(() => {
      $("settings-msg").textContent = "Could not save";
    });
  });
  $("keep-awake").addEventListener("click", () => toggleAwake().catch(() => {}));
  $("pause-speed").addEventListener("click", () => togglePause().catch(() => {}));
  $("run-speed").addEventListener("click", () => runSpeed().catch(() => {}));
  $("export-csv").addEventListener("click", () => downloadExport("csv").catch(() => toast("Export failed")));
  $("export-json").addEventListener("click", () => downloadExport("json").catch(() => toast("Export failed")));
  loadSettings().catch(() => {});
  loadRange().catch(() => showBanner("Couldn't load history yet."));
  refreshStatus();
  setInterval(() => {
    if (!document.hidden) loadRange().catch(() => {});
  }, 15000);
}

init();
