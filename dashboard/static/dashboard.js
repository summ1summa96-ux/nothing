// dashboard.js — polls Flask endpoints and renders state.

const POLL_FAST = 1000;   // status, price, current candle
const POLL_MED  = 2500;   // orderbook
const POLL_SLOW = 5000;   // predictions feed, performance, failures
const POLL_VERY_SLOW = 60000; // feature importance

// ---------- helpers -------------------------------------------------

function $(id) { return document.getElementById(id); }

async function fetchJSON(url) {
  try {
    const r = await fetch(url, { cache: 'no-store' });
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  }
}

function fmtPrice(p) {
  if (p == null || isNaN(p)) return '—';
  return p.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtPct(p, digits=2) {
  if (p == null || isNaN(p)) return '—';
  return (p * 100).toFixed(digits) + '%';
}
function fmtMs(ms) {
  if (!ms) return '—';
  const d = new Date(ms);
  return d.toISOString().substring(11, 19);
}
function fmtMsShort(ms) {
  if (!ms) return '—';
  const d = new Date(ms);
  const pad = n => String(n).padStart(2, '0');
  return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}
function fmtCandleUtc(ms) {
  if (!ms) return '—';
  return new Date(ms).toISOString().replace('T', ' ').slice(0, 16) + ' UTC';
}
function fmtRelTime(ms) {
  if (!ms) return '—';
  const diff = Math.floor((Date.now() - ms) / 1000);
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff/60)}m ago`;
  return `${Math.floor(diff/3600)}h ago`;
}

// ---------- UTC clock -----------------------------------------------
function tickClock() {
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  $('utc-clock').textContent = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
}
setInterval(tickClock, 1000); tickClock();

// ---------- status + price + current candle -------------------------

let lastOpenPrice = null;
let candleHi = -Infinity, candleLo = Infinity;
let lastCandleId = null;

async function refreshStatus() {
  try {
    const s = await fetchJSON('/api/status');
    if (!s) return;

    const banner = $('stream-banner');
    if (banner) {
      if (!s.ws_healthy) {
        banner.classList.add('warn');
        const age = s.ws_last_msg_age_s != null
          ? `${s.ws_last_msg_age_s}s since last websocket frame`
          : 'websocket unhealthy';
        banner.innerHTML =
          `<strong>Market stream paused</strong> (${age}). ` +
          `Price uses Binance REST while WS is down; <strong>predictions need a live stream</strong> — restart <code>run.py</code> or the daemon if this persists.`;
      } else {
        banner.classList.remove('warn');
        banner.innerHTML = '';
      }
    }

    const pxSrc = s.latest_price_display != null ? s.latest_price_display : s.latest_price;
    const psEl = $('price-source');
    if (psEl) {
      if (s.latest_price_display_source === 'binance_rest') {
        psEl.textContent = 'Price: Binance REST (websocket stale or silent)';
      } else if (s.latest_price_display_source === 'websocket_stale_cache') {
        psEl.textContent = 'Price: last websocket tick (stream disconnected)';
      } else if (s.ws_healthy) {
        psEl.textContent = 'Price: live websocket';
      } else {
        psEl.textContent = '';
      }
    }

  // Price
  if (pxSrc != null && !isNaN(Number(pxSrc))) {
    const p = Number(pxSrc);
    const big = $('price-big');
    if (big) {
      big.textContent = fmtPrice(p);
      if (lastOpenPrice != null) {
        big.className = 'price-big ' + (p > lastOpenPrice ? 'up' : (p < lastOpenPrice ? 'down' : ''));
      }
      if (p > candleHi) candleHi = p;
      if (p < candleLo) candleLo = p;
    }
  }
  const hiEl = $('m-hi');
  const loEl = $('m-lo');
  if (hiEl) hiEl.textContent = isFinite(candleHi) ? fmtPrice(candleHi) : '—';
  if (loEl) loEl.textContent = isFinite(candleLo) ? fmtPrice(candleLo) : '—';

  // Current candle progress
  if (s.current_candle_open_ms) {
    if (s.current_candle_open_ms !== lastCandleId) {
      // new candle — reset hi/lo and pred card
      lastCandleId = s.current_candle_open_ms;
      candleHi = -Infinity;
      candleLo = Infinity;
      lastOpenPrice = pxSrc != null && !isNaN(Number(pxSrc)) ? Number(pxSrc) : s.latest_price;
      const card = $('pred-card');
      if (card) card.className = 'prediction-card none';
      const pd = $('pred-direction');
      if (pd) {
        pd.textContent = 'WAITING';
        pd.className = 'pred-direction';
      }
      const pp = $('pred-prob');
      if (pp) pp.textContent = '—';
      const pf = $('pred-prob-fill');
      if (pf) pf.style.width = '50%';
      const pc = $('pred-conf');
      if (pc) pc.textContent = '—';
    }
    const ccid = $('current-candle-id');
    if (ccid) ccid.textContent = fmtMs(s.current_candle_open_ms);
    const elapsed = Math.min(300, s.seconds_into_candle || 0);
    const cel = $('candle-elapsed');
    if (cel) cel.textContent = elapsed;
    const rem = Math.max(0, 300 - elapsed);
    const crem = $('candle-remaining');
    if (crem) crem.textContent = `${Math.floor(rem / 60)}:${String(rem % 60).padStart(2, '0')}`;
    const cp = $('candle-progress');
    if (cp) cp.style.width = (elapsed / 300 * 100).toFixed(1) + '%';
    const mo = $('m-open');
    if (mo) mo.textContent = lastOpenPrice ? fmtPrice(lastOpenPrice) : '—';
    if (lastOpenPrice != null && pxSrc != null && !isNaN(Number(pxSrc))) {
      const p = Number(pxSrc);
      const dp = p - lastOpenPrice;
      const pctChange = (dp / lastOpenPrice) * 100;
      const sign = dp >= 0 ? '+' : '';
      const md = $('m-delta');
      if (md) {
        md.textContent = `${sign}${dp.toFixed(2)}  (${sign}${pctChange.toFixed(3)}%)`;
        md.style.color = dp >= 0 ? 'var(--green)' : 'var(--red)';
      }
    }
  }

  // Pills
  setPill('pill-ws', s.ws_healthy, s.ws_healthy ? 'WS LIVE' : (s.ws_connected ? 'WS STALE' : 'WS DOWN'));
  setPill('pill-model', s.model_ready, s.model_ready ? 'MODEL OK' : 'MODEL UNTRAINED');
  const buf = s.buffered_seconds || 0;
  setPill('pill-buffer', buf >= 80, `BUFFER ${buf}/90`);

  // Orderbook latest from status
  if (s.orderbook_latest) renderOrderbook(s.orderbook_latest);
  const obMeta = $('ob-meta');
  if (obMeta) {
    if (s.orderbook_ready && s.orderbook_age_ms != null) {
      obMeta.textContent = `depth20@100ms · snapshot ${s.orderbook_age_ms}ms ago`;
    } else if (s.orderbook_ready) {
      obMeta.textContent = 'depth20@100ms · live';
    } else if (s.ws_connected) {
      obMeta.textContent = 'depth20@100ms · no snapshot yet';
    } else {
      obMeta.textContent = 'websocket disconnected · OB stale';
    }
  }

  // Did we predict this candle?
  if (s.predicted_this_candle) {
    await refreshLatestPrediction(s.current_candle_open_ms);
  }
  } catch (e) {
    console.error('refreshStatus', e);
  }
}

function setPill(id, ok, text) {
  const el = $(id);
  const tel = $(id + '-text');
  if (!el || !tel) return;
  el.classList.remove('ok', 'bad', 'warn');
  if (ok === true) el.classList.add('ok');
  else if (ok === false) el.classList.add('bad');
  else el.classList.add('warn');
  tel.textContent = text;
}

async function refreshLatestPrediction(candleId) {
  if (!candleId) return;
  const p = await fetchJSON(`/api/prediction/${candleId}`);
  if (!p || p.pred_dir === undefined) return;
  const card = $('pred-card');
  if (p.pred_dir === 1) {
    card.className = 'prediction-card up';
    $('pred-direction').textContent = 'UP';
    $('pred-direction').className = 'pred-direction up';
    $('pred-prob-fill').className = 'pred-prob-fill';
    $('pred-prob-fill').style.width = (p.pred_proba * 100).toFixed(1) + '%';
  } else if (p.pred_dir === 0) {
    card.className = 'prediction-card down';
    $('pred-direction').textContent = 'DOWN';
    $('pred-direction').className = 'pred-direction down';
    $('pred-prob-fill').className = 'pred-prob-fill down';
    $('pred-prob-fill').style.width = ((1 - p.pred_proba) * 100).toFixed(1) + '%';
  }
  $('pred-prob').textContent = (p.pred_proba || 0).toFixed(4);
  $('pred-conf').textContent = `conf ${(p.confidence * 100).toFixed(1)}%`;
}

// ---------- orderbook -----------------------------------------------

function renderOrderbook(ob) {
  if (!ob) return;
  const bid = $('ob-bid'), ask = $('ob-ask'), spr = $('ob-spread');
  const b5 = $('ob-bid5'), a5 = $('ob-ask5'), i5el = $('ob-imb5'), i20txt = $('ob-imb20-num');
  const bar = $('ob-imb-bar');
  if (!bid || !ask || !spr || !b5 || !a5 || !i5el || !i20txt || !bar) return;

  const imb5 = ob.imbalance_top5 || 0;
  const i20 = ob.imbalance_top20 || 0;

  bid.textContent = fmtPrice(ob.bid_price);
  ask.textContent = fmtPrice(ob.ask_price);
  spr.textContent = ob.spread != null ? ob.spread.toFixed(2) : '—';
  b5.textContent = ob.bid_vol_top5 != null ? ob.bid_vol_top5.toFixed(3) : '—';
  a5.textContent = ob.ask_vol_top5 != null ? ob.ask_vol_top5.toFixed(3) : '—';
  i5el.textContent = imb5.toFixed(3);
  i5el.style.color = imb5 > 0 ? 'var(--green)' : 'var(--red)';
  i20txt.textContent = i20.toFixed(3);

  const absPct = Math.min(50, Math.abs(i20) * 50);
  if (i20 >= 0) {
    bar.className = 'ob-imbalance-bar';
    bar.style.left = '50%';
    bar.style.right = 'auto';
    bar.style.width = absPct + '%';
  } else {
    bar.className = 'ob-imbalance-bar neg';
    bar.style.left = 'auto';
    bar.style.right = '50%';
    bar.style.width = absPct + '%';
  }
}

async function refreshOrderbookPanel() {
  const ob = await fetchJSON('/api/orderbook');
  // Live snapshots always have bid/ask; do not require ts_ms (DB fallback may differ).
  if (ob && ob.bid_price != null && ob.ask_price != null) renderOrderbook(ob);
}

// ---------- predictions feed ----------------------------------------

async function refreshPredictionFeed() {
  const rows = await fetchJSON('/api/predictions');
  if (!rows) return;
  $('feed-count').textContent = `${rows.length} shown`;
  if (rows.length === 0) return;
  const tbody = $('feed-body');
  tbody.innerHTML = '';
  for (const r of rows) {
    const tr = document.createElement('tr');
    const delta = (r.close_price != null && r.open_price != null) ? (r.close_price - r.open_price) : null;
    const result = r.correct == null ? 'pending' : (r.correct ? 'ok' : 'bad');
    const resultLabel = r.correct == null ? 'pending' : (r.correct ? 'CORRECT' : 'WRONG');
    tr.innerHTML = `
      <td class="mono">${fmtMs(r.candle_open_ms)}</td>
      <td class="dir ${r.pred_dir ? 'up' : 'down'}">${r.pred_dir ? 'UP' : 'DOWN'}</td>
      <td class="mono">${(r.pred_proba ?? 0).toFixed(4)}</td>
      <td class="mono">${((r.confidence ?? 0) * 100).toFixed(1)}%</td>
      <td class="mono">${r.open_price ? fmtPrice(r.open_price) : '—'}</td>
      <td class="mono">${r.close_price ? fmtPrice(r.close_price) : '—'}</td>
      <td class="mono" style="color:${delta == null ? 'var(--text-dim)' : (delta >= 0 ? 'var(--green)' : 'var(--red)')}">
        ${delta == null ? '—' : (delta >= 0 ? '+' : '') + delta.toFixed(2)}
      </td>
      <td class="dir ${r.actual_dir == null ? '' : (r.actual_dir ? 'up' : 'down')}">
        ${r.actual_dir == null ? '—' : (r.actual_dir ? 'UP' : 'DOWN')}
      </td>
      <td class="result ${result}">${resultLabel}</td>
    `;
    tbody.appendChild(tr);
  }
}

// ---------- performance ---------------------------------------------

async function refreshPerformance() {
  const p = await fetchJSON('/api/performance');
  if (!p) return;
  for (const [w, id] of [['last_50', 'stat-50'], ['last_200', 'stat-200'], ['last_1000', 'stat-1000']]) {
    const data = p[w] || { total: 0, correct: 0, accuracy: 0 };
    const el = $(id);
    if (!el) continue;
    const valEl = el.querySelector('.value');
    const subEl = el.querySelector('.sub');
    if (!valEl || !subEl) continue;
    if (data.total === 0) {
      valEl.textContent = '—';
      subEl.textContent = '0 / 0';
      el.classList.remove('beat', 'miss');
    } else {
      valEl.textContent = (data.accuracy * 100).toFixed(1) + '%';
      subEl.textContent = `${data.correct} / ${data.total}`;
      el.classList.toggle('beat', data.accuracy > 0.52);
      el.classList.toggle('miss', data.accuracy < 0.48);
    }
  }
}

// ---------- feature importance --------------------------------------

async function refreshFeatureImportance() {
  const fi = await fetchJSON('/api/feature_importance');
  if (!fi || fi.length === 0) return;
  const list = $('fi-list');
  list.innerHTML = '';
  const maxGain = fi[0].gain || 1;
  for (const f of fi) {
    const row = document.createElement('div');
    row.className = 'fi-row';
    const pct = (f.gain / maxGain * 100).toFixed(1);
    row.innerHTML = `
      <span class="name" title="${f.feature}">${f.feature}</span>
      <span class="fi-val">${f.gain.toFixed(0)}</span>
      <div class="fi-bar-wrap"><div class="fi-bar" style="width:${pct}%"></div></div>
    `;
    list.appendChild(row);
  }
}

function fmtNum(x, d = 4) {
  if (x == null || typeof x !== 'number' || isNaN(x)) return '—';
  const ax = Math.abs(x);
  if (ax >= 1000) return x.toFixed(1);
  if (ax >= 1) return x.toFixed(d);
  return x.toFixed(Math.min(6, d + 2));
}

// ---------- latest candle insight ------------------------------------

async function refreshCandleInsight() {
  const data = await fetchJSON('/api/candle_insight');
  if (!data) return;
  const pm = data.pattern_memory || {};
  $('pm-total').textContent = pm.total_candles != null ? String(pm.total_candles) : '—';
  $('pm-buckets').textContent = pm.buckets_with_data != null ? String(pm.buckets_with_data) : '—';
  $('pm-ready').textContent = pm.buckets_ready != null ? String(pm.buckets_ready) : '—';
  $('pm-fstats').textContent = pm.feature_stats_size != null ? String(pm.feature_stats_size) : '—';

  const lc = data.latest_candle;
  const tbody = $('insight-delta-body');
  const imeta = $('insight-meta');
  if (!lc) {
    $('insight-headline').textContent = data.message || 'No data yet.';
    if (tbody) tbody.innerHTML = '<tr><td colspan="4" style="color:var(--text-dim); padding:12px;">—</td></tr>';
    return;
  }
  const predL = lc.pred_dir ? 'UP' : 'DOWN';
  const actL = lc.actual_dir ? 'UP' : 'DOWN';
  const res = lc.correct ? 'CORRECT' : 'WRONG';
  const mainP = lc.main_proba_up != null
    ? ` · main P(UP) ${(lc.main_proba_up * 100).toFixed(1)}%`
    : '';
  if (imeta) imeta.textContent = data.ready ? 'vs previous 5m close' : 'warming up';
  if (!data.ready) {
    $('insight-headline').textContent =
      `${fmtCandleUtc(lc.candle_open_ms)} · pred ${predL} · actual ${actL} · ${res}${mainP}. ${data.message || ''}`;
    tbody.innerHTML = '<tr><td colspan="4" style="color:var(--text-dim); padding:12px;">Need one more closed candle for Δ table.</td></tr>';
    return;
  }
  $('insight-headline').textContent =
    `${fmtCandleUtc(lc.candle_open_ms)} · pred ${predL} · actual ${actL} · ${res}${mainP} · blended P(UP) ${(lc.pred_proba * 100).toFixed(1)}%. ` +
    'Largest feature moves vs the prior candle (OB / tape / microstructure included):';

  const deltas = data.feature_deltas_vs_prev || [];
  tbody.innerHTML = '';
  if (deltas.length === 0) {
    tbody.innerHTML = '<tr><td colspan="4" style="color:var(--text-dim); padding:12px;">No numeric deltas (empty features).</td></tr>';
    return;
  }
  for (const row of deltas) {
    const tr = document.createElement('tr');
    const sign = row.delta >= 0 ? 'pos' : 'neg';
    tr.innerHTML = `
      <td class="feat" title="${row.feature}">${row.feature}</td>
      <td class="mono">${fmtNum(row.previous)}</td>
      <td class="mono">${fmtNum(row.current)}</td>
      <td class="mono delta ${sign}">${row.delta >= 0 ? '+' : ''}${fmtNum(row.delta)}</td>
    `;
    tbody.appendChild(tr);
  }
}

// ---------- failures ------------------------------------------------

async function refreshFailures() {
  const fails = await fetchJSON('/api/failures');
  if (!fails) return;
  const root = $('failures-list');
  if (fails.length === 0) {
    root.innerHTML = '<div style="color:var(--text-dim);">No wrong predictions logged yet.</div>';
    return;
  }
  root.innerHTML = '';
  for (const f of fails) {
    const diffs = f.feature_diffs_parsed || {};
    const card = document.createElement('div');
    card.className = 'failure-card';
    const diffRows = Object.entries(diffs).map(([k, v]) => {
      const d = v.delta ?? 0;
      const sign = d >= 0 ? 'pos' : 'neg';
      const cur = v.current;
      const avg = v.avg_correct;
      return `
        <span class="feat">${k}<br/><span style="font-size:10px;color:var(--text-dim)">this candle ${fmtNum(cur, 5)} · avg when correct ${fmtNum(avg, 5)}</span></span>
        <span class="delta ${sign}">${d >= 0 ? '+' : ''}${fmtNum(d, 5)}</span>
      `;
    }).join('');
    const hl = f.headline || 'Wrong-direction trade — feature context:';
    card.innerHTML = `
      <div class="failure-headline">${hl}</div>
      <div class="failure-header">
        <span class="time">${fmtMs(f.candle_open_ms)} UTC · ${fmtRelTime(f.created_at_ms)}</span>
        <span>open ${fmtPrice(f.open_price)} → close ${fmtPrice(f.close_price)}
        · model said ${f.pred_dir ? 'UP' : 'DOWN'} · actual ${f.actual_dir ? 'UP' : 'DOWN'} · p_up ${(f.pred_proba ?? 0).toFixed(3)}</span>
      </div>
      <div class="failure-diffs">${diffRows || '<span style="color:var(--text-dim);">(no diff snapshot)</span>'}</div>
    `;
    root.appendChild(card);
  }
}

// ---------- main loop -----------------------------------------------

setInterval(refreshStatus, POLL_FAST); refreshStatus();
setInterval(refreshOrderbookPanel, POLL_MED); refreshOrderbookPanel();
setInterval(refreshPredictionFeed, POLL_SLOW); refreshPredictionFeed();
setInterval(refreshPerformance, POLL_SLOW); refreshPerformance();
setInterval(refreshFailures, POLL_SLOW); refreshFailures();
setInterval(refreshCandleInsight, POLL_SLOW); refreshCandleInsight();
setInterval(refreshFeatureImportance, POLL_VERY_SLOW); refreshFeatureImportance();
