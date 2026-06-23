// dashboard.js — polls Flask endpoints and renders state.

const POLL_FAST = 2000;   // status, price, orderbook (from status payload)
const POLL_SLOW = 30000;  // predictions feed, performance
const POLL_TRADER = 8000; // live bot snapshot

// ---------- helpers -------------------------------------------------

function $(id) { return document.getElementById(id); }

const FETCH_TIMEOUT_MS = 20000;
const FETCH_TIMEOUT_FAST_MS = 15000;
let statusInFlight = false;
let paperInFlight = false;

async function fetchJSON(url, timeoutMs = FETCH_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function setApiBanner(msg, isError) {
  const banner = $('stream-banner');
  if (!banner) return;
  if (!msg) {
    banner.classList.remove('warn');
    return;
  }
  banner.classList.add('warn');
  banner.innerHTML = msg;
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
function fmtUsd(n, digits = 2) {
  if (n == null || isNaN(n)) return '—';
  const sign = n < 0 ? '-' : '';
  return sign + '$' + Math.abs(n).toFixed(digits);
}
function fmtCents(c) {
  if (c == null || isNaN(c)) return '—';
  return Math.round(c) + '¢';
}
function fmtStopCents(price) {
  if (price == null || isNaN(price)) return '55¢';
  return Math.round(Number(price) * 100) + '¢';
}
function fmtPaperExitReason(reason, rules) {
  const r = (reason || '').toLowerCase();
  if (r === 'won' || r === 'resolved-win-redeem') return 'WON · settlement';
  if (r === 'lost' || r === 'resolved-loss') return 'LOST · settlement';
  if (r === 'expired' || r === 'expired-unsold-loss') return 'EXPIRED · no cash-out';
  if (r === 'stop-loss' || r === 'stopped') return 'stop-loss';
  if (r === 'time-exit') return 'time-exit';
  if (r === 'sold-wallet-flat') return 'sold · wallet flat';
  return reason || '—';
}

function tripExitClass(reason, pnlVal) {
  const r = (reason || '').toLowerCase();
  if (r === 'time-exit' || r === 'won' || r === 'resolved-win-redeem') return 'tag-ok';
  if (r === 'stop-loss' || r === 'stopped' || r === 'expired' || r === 'lost') {
    return pnlVal != null && pnlVal < 0 ? 'tag-bad' : 'tag-warn';
  }
  return '';
}

function normalizeHuntReason(h, rules) {
  const lo = h.min_entry ?? rules.min_entry_price ?? 0.65;
  const hi = h.max_entry ?? rules.max_buy_price ?? 0.75;
  const a = h.min_ask;
  if (a == null || isNaN(a)) return h.reason || 'no_ask_seen';
  if (a < lo - 1e-9) return 'ask_below_floor';
  if (a > hi + 1e-9) return 'ask_above_max';
  return 'in_band_no_fill';
}

function fmtHuntNoFillLabel(h, rules) {
  const conf = Math.round((h.confidence || 0) * 100);
  const lo = Math.round((h.min_entry ?? rules.min_entry_price ?? 0.65) * 100);
  const hi = Math.round((h.max_entry ?? rules.max_buy_price ?? 0.75) * 100);
  const low = h.min_ask != null && !isNaN(h.min_ask) ? Math.round(h.min_ask * 100) : null;
  const reason = normalizeHuntReason(h, rules);
  let why = 'no buy';
  if (reason === 'ask_below_floor') {
    why = `ask never ≥ ${lo}¢ (need ${lo}–${hi}¢)`;
  } else if (reason === 'ask_above_max') {
    why = `ask never ≤ ${hi}¢ (need ${lo}–${hi}¢)`;
  } else if (reason === 'in_band_no_fill') {
    why = `saw ${lo}–${hi}¢ band but no fill`;
  } else if (reason === 'no_ask_seen') {
    why = 'no ask on book';
  } else if (reason) {
    why = reason.replace(/_/g, ' ');
  }
  const lowPart = low != null ? ` · lowest ${low}¢` : '';
  return `NO FILL · ${conf}% conf · ${why}${lowPart}`;
}

function fillRoundTripsBody(body, trips, rules) {
  if (!body) return;
  if (!trips.length) {
    body.innerHTML = '<tr><td colspan="6" style="color:var(--text-dim);">No round-trips yet</td></tr>';
    return;
  }
  body.innerHTML = trips.map(t => {
    const isNoFill = !!t.is_no_fill;
    const pnlVal = t.pnl_usdc;
    const cls = pnlVal > 0 ? 'poly-pnl-pos' : pnlVal < 0 ? 'poly-pnl-neg' : '';
    const candleTs = t.candle_open_ms ? fmtMsShort(t.candle_open_ms) : '—';
    const candleTitle = t.candle_open_ms ? fmtCandleUtc(t.candle_open_ms) : '—';
    const exitLabel = isNoFill
      ? fmtHuntNoFillLabel(t, rules)
      : fmtPaperExitReason(t.exit_reason, rules);
    const exitCls = isNoFill
      ? 'tag-warn'
      : tripExitClass(t.exit_reason, pnlVal);
    const entryCell = isNoFill ? '—' : fmtCents((t.entry_price || 0) * 100);
    const exitCell = isNoFill ? '—' : fmtCents((t.exit_price || 0) * 100);
    const pnlCell = isNoFill ? '—' : (pnlVal != null ? (pnlVal >= 0 ? '+' : '') + fmtUsd(pnlVal) : '—');
    return `<tr>
      <td class="mono" title="${candleTitle}">${candleTs}</td>
      <td>${t.side || '—'}</td>
      <td class="mono">${entryCell}</td>
      <td class="mono">${exitCell}</td>
      <td class="${exitCls}">${exitLabel}</td>
      <td class="mono ${cls}">${pnlCell}</td>
    </tr>`;
  }).join('');
}

function applyScalpPanelStats(d, prefix) {
  const rules = d.rules || {};
  const staleSec = d.stale_sec;
  const staleWarn = staleSec != null && staleSec > 45 ? ` · stale ${staleSec}s` : '';
  const up = $(`${prefix}-updated`);
  if (up) {
    up.textContent =
      `Updated ${(d.updated_at || d.received_at || '—').replace('T', ' ').slice(0, 19)} UTC${staleWarn}`;
  }
  const c = d.candle || {};
  const candleLabel = c.open_ms ? fmtMsShort(c.open_ms) : '—';
  const cm = $(`${prefix}-candle-meta`);
  if (cm) {
    cm.textContent =
      c.sec_into != null
        ? `candle ${candleLabel} · sec ${c.sec_into}/300`
        : `candle ${candleLabel}`;
  }
  const cap = d.paper_capital != null ? d.paper_capital : d.collateral_usdc;
  const capEl = $(`${prefix}-capital`);
  if (capEl) {
    capEl.textContent = cap != null ? fmtUsd(cap) : '—';
    capEl.className = 'v';
  }
  const startEl = $(`${prefix}-start`);
  if (startEl) {
    startEl.textContent = prefix === 'lt'
      ? (d.locked_usdc ? `locked ${fmtUsd(d.locked_usdc)} in OPEN` : 'CLOB collateral')
      : `start ${fmtUsd(d.starting_capital || 100)} · free after open legs`;
  }
  const pnl = prefix === 'lt' && d.recent_stats
    ? d.recent_stats.recent_pnl_usdc
    : d.total_pnl;
  const pnlEl = $(`${prefix}-pnl`);
  if (pnlEl) {
    pnlEl.textContent = (pnl >= 0 ? '+' : '') + fmtUsd(pnl);
    pnlEl.className = 'v' + (pnl > 0 ? ' pos' : pnl < 0 ? ' neg' : '');
  }
  const retEl = $(`${prefix}-return`);
  if (retEl) {
    retEl.textContent = prefix === 'lt'
      ? (d.recent_stats
        ? `last ${d.recent_stats.recent_legs || 0} legs (session)`
        : 'sum of closed legs (bot state)')
      : `return ${(d.return_pct ?? 0) >= 0 ? '+' : ''}${(d.return_pct ?? 0).toFixed(2)}%`;
  }
  const recEl = $(`${prefix}-record`);
  if (recEl) {
    if (prefix === 'lt' && d.recent_stats) {
      recEl.textContent = `${d.recent_stats.recent_wins ?? 0}W / ${d.recent_stats.recent_losses ?? 0}L`;
    } else {
      recEl.textContent = `${d.wins ?? 0}W / ${d.losses ?? 0}L`;
    }
  }
  const stake = rules.stake_usdc ?? 20;
  const conf = rules.min_confidence != null ? `${(rules.min_confidence * 100).toFixed(0)}%` : '90%';
  const band = rules.buy_band || '65–75¢';
  const stop = fmtStopCents(rules.stop_loss_price);
  const hunt = rules.price_hunt_until_sec ?? 285;
  const legsEl = $(`${prefix}-legs`);
  if (legsEl) legsEl.textContent = `${d.total_legs ?? 0} legs · $${stake} stake`;
  const rb = $(`${prefix}-rules-band`);
  if (rb) rb.textContent = `$${stake} · ${band}`;
  const rd = $(`${prefix}-rules-detail`);
  if (rd) rd.textContent = `${conf} conf · stop ${stop} · hunt to ${hunt}s`;
  const op = d.open_position;
  const le = d.live_edge || {};
  const openEl = $(`${prefix}-open`);
  if (openEl) {
    openEl.textContent = op
      ? `${op.side} @ ${fmtCents((op.entry_price || 0) * 100)}`
      : 'flat';
  }
  const edgeEl = $(`${prefix}-edge`);
  if (edgeEl) {
    edgeEl.textContent = op && le.edge_cents != null
      ? `now ${le.edge_cents}¢ · bid ${le.bid != null ? fmtCents(le.bid * 100) : '—'}`
      : (d.reentry_ready ? `re-entry ${band} armed` : '—');
  }
  const ew = d.candle_5m_edge_live || d.candle_edge_live;
  const er = $(`${prefix}-edge-range`);
  const erm = $(`${prefix}-edge-range-meta`);
  if (er && ew && ew.min && ew.max) {
    const lo = ew.min.edge_cents ?? '—';
    const hi = ew.max.edge_cents ?? '—';
    const samples = ew.sample_count;
    er.textContent = `${lo}¢ @ ${ew.min.sec_into ?? '?'}s → ${hi}¢ @ ${ew.max.sec_into ?? '?'}s`;
    if (erm) {
      const sampleNote = samples != null ? ` · ${samples} samples` : '';
      erm.textContent =
        `${ew.side || '?'} token · scanning sec ${ew.scan_from_sec ?? 0}–300${sampleNote}`;
    }
  } else if (er) {
    er.textContent = '—';
    if (erm) erm.textContent = 'starts when model arms · predicted side only';
  }
}
function fmtPredResult(t) {
  if (t.pred_correct === true) return { text: 'CORRECT', cls: 'tag-ok' };
  if (t.pred_correct === false) return { text: 'WRONG', cls: 'tag-bad' };
  return { text: '—', cls: 'dim' };
}
function fmtEdgeCell(cents, sec, atUtc, sampleCount) {
  if (cents == null) return { text: '—', cls: 'dim', title: 'No edge scan for this leg (pre-tracking trade)' };
  const partial = sampleCount != null && sampleCount < 8;
  const same = false; // caller can pass hint
  let title = `Edge ${cents}¢ at sec ${sec ?? '?'} (${atUtc || 'UTC'})`;
  if (sampleCount != null) title += ` · ${sampleCount} samples`;
  if (partial) title += ' · partial scan (more samples on new trades)';
  return {
    text: `${cents}¢@${sec ?? '?'}s`,
    cls: partial ? 'partial-scan' : '',
    title,
  };
}
function shortTitle(t, max = 36) {
  if (!t) return '—';
  return t.length > max ? t.slice(0, max - 1) + '…' : t;
}

// ---------- UTC clock -----------------------------------------------
function tickClock() {
  const el = $('utc-clock');
  if (!el) return;
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  el.textContent = `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
}
setInterval(tickClock, 1000); tickClock();

// ---------- status + price + current candle -------------------------

let lastOpenPrice = null;
let candleHi = -Infinity, candleLo = Infinity;
let lastCandleId = null;

async function refreshStatus() {
  if (statusInFlight) return;
  statusInFlight = true;
  try {
    const s = await fetchJSON('/api/status', FETCH_TIMEOUT_FAST_MS);
    if (!s) {
      setApiBanner(
        '<strong>Dashboard waking up</strong> — retrying. If this persists after 2 min, redeploy or check Fly logs.',
        true
      );
      return;
    }
    if (s.booting || s.boot_status === 'starting') {
      setApiBanner(
        '<strong>Predictor booting</strong> — page loaded; live price/predictions appear in ~1–2 min.',
        true
      );
    } else {
      setApiBanner('', false);
    }

    const banner = $('stream-banner');
    if (banner) {
      const wsSt = s.ws_status || (s.ws_healthy ? 'live' : 'down');
      if (wsSt === 'live') {
        banner.classList.remove('warn');
        banner.innerHTML = '';
      } else if (wsSt === 'booting' || wsSt === 'starting' || wsSt === 'reconnecting') {
        banner.classList.remove('warn');
        banner.innerHTML = '';
      } else if (wsSt === 'stale') {
        banner.classList.add('warn');
        const age = s.ws_last_msg_age_s != null ? `${s.ws_last_msg_age_s}s` : 'brief gap';
        banner.innerHTML =
          `<strong>Stream catching up</strong> (${age} since last tick) — auto-reconnecting. Price may use REST briefly.`;
      } else {
        banner.classList.add('warn');
        const age = s.ws_last_msg_age_s != null
          ? `${s.ws_last_msg_age_s}s since last tick`
          : 'no websocket data';
        banner.innerHTML =
          `<strong>Market stream down</strong> (${age}). Predictions paused until Binance WS reconnects.`;
      }
    }

    const pxSrc = s.latest_price_display != null ? s.latest_price_display : s.latest_price;
    const psEl = $('price-source');
    if (psEl) {
      if (s.latest_price_display_source === 'binance_rest') {
        psEl.textContent = s.ws_status === 'live'
          ? 'Price: Binance REST (fallback)'
          : 'Price: Binance REST (WS connecting…)';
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

  // Pills — red = fault; amber = boot/warming (normal); green = ready
  const wsSt = s.ws_status || (s.ws_healthy ? 'live' : 'down');
  let wsOk = s.ws_healthy ? true : null;
  let wsLabel = 'WS LIVE';
  if (s.ws_healthy) {
    wsLabel = 'WS LIVE';
  } else if (wsSt === 'booting' || wsSt === 'starting') {
    wsLabel = 'WS BOOT';
  } else if (wsSt === 'reconnecting' || s.ws_connected) {
    wsLabel = wsSt === 'reconnecting' ? 'WS CONNECT' : 'WS STALE';
  } else {
    wsOk = false;
    wsLabel = 'WS DOWN';
  }
  setPill('pill-ws', wsOk, wsLabel);

  const booting = s.booting || s.boot_status === 'starting';
  if (booting && !s.model_ready) {
    setPill('pill-model', null, 'MODEL BOOT');
  } else {
    setPill('pill-model', s.model_ready, s.model_ready ? 'MODEL OK' : 'MODEL UNTRAINED');
  }

  const buf = s.buffered_seconds || 0;
  const sec = s.seconds_into_candle || 0;
  let bufOk = buf >= 80 ? true : null;
  let bufLabel = `BUFFER ${buf}/90`;
  if (sec > 120 && buf >= 80 && !s.predicted_this_candle) {
    bufOk = null;
    bufLabel = 'BUFFER ok · no pred this candle';
  } else if (sec > 95 && buf < 80) {
    bufOk = booting ? null : false;
    bufLabel = booting ? `BUFFER ${buf}/90 · warming` : `BUFFER ${buf}/90 · wait next candle`;
  }
  setPill('pill-buffer', bufOk, bufLabel);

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
  } finally {
    statusInFlight = false;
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
  if (!p || p.pred_proba == null) return;
  const proba = Number(p.pred_proba);
  const dirUp = proba >= 0.5;
  const conf = Math.abs(proba - 0.5) * 2;
  const card = $('pred-card');
  const pd = $('pred-direction');
  const pf = $('pred-prob-fill');
  const pp = $('pred-prob');
  const pc = $('pred-conf');
  if (!card || !pd || !pf || !pp || !pc) return;
  if (dirUp) {
    card.className = 'prediction-card up';
    pd.textContent = 'UP';
    pd.className = 'pred-direction up';
    pf.className = 'pred-prob-fill';
    pf.style.width = (proba * 100).toFixed(1) + '%';
  } else {
    card.className = 'prediction-card down';
    pd.textContent = 'DOWN';
    pd.className = 'pred-direction down';
    pf.className = 'pred-prob-fill down';
    pf.style.width = ((1 - proba) * 100).toFixed(1) + '%';
  }
  pp.textContent = proba.toFixed(4);
  pc.textContent = `conf ${(conf * 100).toFixed(1)}%`;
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

/** Actual direction from canonical open/close (guards stale actual_dir in DB). */
function actualDirFromPrices(r) {
  if (r.open_price == null || r.close_price == null) return r.actual_dir;
  if (r.close_price > r.open_price) return 1;
  if (r.close_price < r.open_price) return 0;
  return r.actual_dir;
}

async function refreshPredictionFeed() {
  const tbody = $('feed-body');
  const rows = await fetchJSON('/api/predictions');
  if (!rows) {
    if (tbody) {
      tbody.innerHTML =
        '<tr><td colspan="9" style="text-align:center;color:var(--amber);">API slow or unreachable — retrying…</td></tr>';
    }
    return;
  }
  const fc = $('feed-count');
  if (fc) fc.textContent = `${rows.length} shown · CORRECT = pred matched actual close`;
  if (rows.length === 0) {
    if (tbody) {
      tbody.innerHTML =
        '<tr><td colspan="9" style="text-align:center;color:var(--text-dim);">No predictions in database yet.</td></tr>';
    }
    return;
  }
  if (!tbody) return;
  tbody.innerHTML = '';
  for (const r of rows) {
    const tr = document.createElement('tr');
    const delta = (r.close_price != null && r.open_price != null) ? (r.close_price - r.open_price) : null;
    const actualDir = actualDirFromPrices(r);
    const predDir = r.pred_dir;
    const judged = actualDir == null ? null : (predDir === actualDir ? 1 : 0);
    const result = judged == null ? 'pending' : (judged ? 'ok' : 'bad');
    const resultLabel = judged == null ? 'pending' : (judged ? 'CORRECT' : 'WRONG');
    tr.innerHTML = `
      <td class="mono">${fmtCandleUtc(r.candle_open_ms).replace(' UTC', '')}</td>
      <td class="dir ${r.pred_dir ? 'up' : 'down'}">${r.pred_dir ? 'UP' : 'DOWN'}</td>
      <td class="mono">${(r.pred_proba ?? 0).toFixed(4)}</td>
      <td class="mono">${((r.confidence ?? 0) * 100).toFixed(1)}%</td>
      <td class="mono">${r.open_price ? fmtPrice(r.open_price) : '—'}</td>
      <td class="mono">${r.close_price ? fmtPrice(r.close_price) : '—'}</td>
      <td class="mono" style="color:${delta == null ? 'var(--text-dim)' : (delta >= 0 ? 'var(--green)' : 'var(--red)')}">
        ${delta == null ? '—' : (delta >= 0 ? '+' : '') + delta.toFixed(2)}
      </td>
      <td class="dir ${actualDir == null ? '' : (actualDir ? 'up' : 'down')}">
        ${actualDir == null ? '—' : (actualDir ? 'UP' : 'DOWN')}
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

// ---------- Polymarket portfolio ------------------------------------

async function refreshPolymarketPortfolio() {
  const p = await fetchJSON('/api/polymarket/portfolio');
  const disabled = $('poly-disabled');
  const content = $('poly-content');
  if (!p || !p.enabled) {
    if (disabled) {
      disabled.style.display = 'block';
      disabled.textContent = (p && p.message) || 'Portfolio unavailable.';
    }
    if (content) content.style.display = 'none';
    return;
  }
  if (disabled) disabled.style.display = 'none';
  if (content) content.style.display = 'block';

  $('poly-updated').textContent = `Updated ${p.updated_at || '—'}`;
  const link = $('poly-profile-link');
  if (link && p.profile_url) link.href = p.profile_url;

  const cash = p.cash && p.cash.clob_usdc;
  const cashEl = $('poly-cash');
  if (cashEl) {
    cashEl.textContent = cash != null ? fmtUsd(cash) : '—';
    cashEl.className = 'v';
  }
  $('poly-cash-sub').textContent =
    cash != null ? 'live from ai trader' : 'deposit on polymarket.com';

  $('poly-value').textContent =
    p.portfolio_value_usdc != null ? fmtUsd(p.portfolio_value_usdc) : '—';
  $('poly-open-count').textContent = String(p.open_positions_count ?? 0);
  const opnl = p.open_cash_pnl_usdc;
  const opnlEl = $('poly-open-pnl');
  if (opnlEl) {
    opnlEl.textContent = opnl != null ? `unrealized ${fmtUsd(opnl)}` : 'unrealized —';
    opnlEl.style.color = opnl > 0 ? 'var(--green)' : opnl < 0 ? 'var(--red)' : '';
  }

  const net = p.activity_stats && p.activity_stats.net_flow_usdc;
  const netEl = $('poly-net-flow');
  if (netEl) {
    netEl.textContent = net != null ? fmtUsd(net) : '—';
    netEl.className = 'v' + (net > 0 ? ' pos' : net < 0 ? ' neg' : '');
  }
  const st = p.activity_stats || {};
  $('poly-activity-sub').textContent =
    `buys ${fmtUsd(st.buy_usdc)} · redeems ${fmtUsd(st.redeem_usdc)}`;

  const botOpen = (p.trader_snapshot && p.trader_snapshot.open_bot_trades) || [];
  $('poly-bot-open').textContent = String(botOpen.length);
  $('poly-bot-sub').textContent =
    botOpen.length
      ? botOpen.map(t => `${t.side} @ ${fmtCents((t.price || 0) * 100)}`).join(', ')
      : 'no open bot trades';

  const posBody = $('poly-positions-body');
  if (posBody) {
    const positions = p.positions || [];
    if (!positions.length) {
      posBody.innerHTML =
        '<tr><td colspan="6" style="color:var(--text-dim);">No open positions</td></tr>';
    } else {
      posBody.innerHTML = positions.map(row => {
        const pnl = row.cash_pnl;
        const pnlCls = pnl > 0 ? 'poly-pnl-pos' : pnl < 0 ? 'poly-pnl-neg' : '';
        return `<tr>
          <td title="${row.title}">${shortTitle(row.title, 28)}</td>
          <td>${row.outcome || '—'}</td>
          <td class="mono">${row.size ?? '—'}</td>
          <td class="mono">${fmtCents((row.avg_price || 0) * 100)}</td>
          <td class="mono">${fmtCents((row.cur_price || 0) * 100)}</td>
          <td class="mono ${pnlCls}">${pnl != null ? fmtUsd(pnl) : '—'}</td>
        </tr>`;
      }).join('');
    }
  }

  const actBody = $('poly-activity-body');
  if (actBody) {
    const groups = p.trade_pnl || [];
    const pnlBySlug = {};
    for (const g of groups) pnlBySlug[g.slug] = g.pnl_usdc;

    const activity = p.activity || [];
    if (!activity.length) {
      actBody.innerHTML =
        '<tr><td colspan="5" style="color:var(--text-dim);">No recent activity</td></tr>';
    } else {
      actBody.innerHTML = activity.slice(0, 25).map(a => {
        let action = a.type || '—';
        if (a.side) action = `${a.side} ${a.outcome || ''}`.trim();
        const sideCls = a.side === 'BUY' ? 'poly-buy' : a.side === 'SELL' ? 'poly-sell' : '';
        const pnl = pnlBySlug[a.slug];
        const showPnl = a.type === 'REDEEM' && pnl != null;
        const pnlCls = pnl > 0 ? 'poly-pnl-pos' : pnl < 0 ? 'poly-pnl-neg' : '';
        const ts = a.ts_iso ? a.ts_iso.replace(' UTC', '').slice(11, 19) : '—';
        return `<tr>
          <td class="mono">${ts}</td>
          <td class="${sideCls}">${action}</td>
          <td title="${a.title}">${shortTitle(a.title, 22)}</td>
          <td class="mono">${fmtUsd(a.usdc)}</td>
          <td class="mono ${pnlCls}">${showPnl ? fmtUsd(pnl) : '—'}</td>
        </tr>`;
      }).join('');
    }
  }
}

// ---------- Paper scalp (Fly) -----------------------------------------

let liveInFlight = false;

async function refreshLiveTrader() {
  if (liveInFlight) return;
  liveInFlight = true;
  try {
    const d = await fetchJSON('/api/live-trader', FETCH_TIMEOUT_FAST_MS);
    const disabled = $('lt-disabled');
    const content = $('lt-content');
    if (!d || !d.enabled) {
      if (disabled) {
        disabled.style.display = 'block';
        disabled.textContent = (d && d.message) || 'Live bot not connected.';
      }
      if (content) content.style.display = 'none';
      return;
    }
    if (content) content.style.display = 'block';
    if (d.trading_halted) {
      if (disabled) {
        disabled.style.display = 'block';
        disabled.textContent = `Trading paused — capital ${fmtUsd(d.capital_usdc)} below $1.00 minimum (stops still run).`;
      }
    } else if (disabled) {
      disabled.style.display = 'none';
    }
    applyScalpPanelStats(d, 'lt');
    fillRoundTripsBody(
      $('lt-trips-body'),
      (d.recent_trips || []).slice(0, 20),
      d.rules || {}
    );
  } finally {
    liveInFlight = false;
  }
}

async function refreshPaperScalp() {
  if (paperInFlight) return;
  paperInFlight = true;
  try {
  const d = await fetchJSON('/api/paper-scalp', FETCH_TIMEOUT_FAST_MS);
  const disabled = $('ps-disabled');
  const content = $('ps-content');
  if (!d || !d.enabled) {
    if (disabled) {
      disabled.style.display = 'block';
      disabled.textContent = (d && d.message) || 'Paper bot not connected.';
    }
    if (content) content.style.display = 'none';
    return;
  }
  if (disabled) disabled.style.display = 'none';
  if (content) content.style.display = 'block';

  applyScalpPanelStats(d, 'ps');
  fillRoundTripsBody($('ps-trips-body'), d.recent_trips || [], d.rules || {});
  } finally {
    paperInFlight = false;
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

function bootDashboard() {
  refreshStatus();
  refreshLiveTrader();
  setTimeout(refreshPredictionFeed, 500);
  setTimeout(refreshPerformance, 1500);
}
bootDashboard();

setInterval(refreshStatus, POLL_FAST);
setInterval(refreshPredictionFeed, POLL_SLOW);
setInterval(refreshPerformance, POLL_SLOW);
setInterval(refreshLiveTrader, POLL_TRADER);
