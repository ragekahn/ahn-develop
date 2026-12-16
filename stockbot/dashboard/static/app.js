const $ = id => document.getElementById(id);

let chart = null;
let autoTimer = null;
let currentDryRun = true;
let activeScreenerTab = 'momentum';
let screenerCache = null;
const REFRESH_MS = 30_000;

function fmtKRW(v) {
  if (v == null || Number.isNaN(v)) return '—';
  return `${Math.round(v).toLocaleString('ko-KR')}원`;
}

function fmtPrice(v, kr = true) {
  if (v == null || Number.isNaN(v)) return '—';
  if (kr) return `${Math.round(v).toLocaleString('ko-KR')}원`;
  return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2 }).format(v);
}

function fmtPct(v) {
  if (v == null || Number.isNaN(v)) return '—';
  return `${v >= 0 ? '+' : ''}${Number(v).toFixed(2)}%`;
}

function clsSign(v) {
  if (v == null || Number.isNaN(v) || v === 0) return '';
  return v > 0 ? 'up' : 'down';
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

async function fetchJSON(url, options = {}) {
  const r = await fetch(url, options);
  const body = await r.json().catch(() => ({ error: r.statusText }));
  if (!r.ok) {
    throw new Error(body.error || r.statusText);
  }
  return body;
}

async function postJSON(url, payload = {}) {
  return fetchJSON(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
}

function setFooter(msg, isError = false) {
  const el = $('footer-status');
  el.textContent = msg;
  el.style.color = isError ? 'var(--red)' : 'var(--text-dim)';
}

function updateHealth(ok) { $('health-dot').classList.toggle('ok', ok); }

// --- 1. Holdings ---
async function loadHoldings() {
  try {
    const data = await fetchJSON('/api/holdings');
    const isKRW = (data.currency || 'KRW') === 'KRW';
    const f = v => fmtPrice(v, isKRW);
    $('acct-cash').textContent = f(data.cash);
    $('acct-mv').textContent = f(data.total_market_value);
    $('acct-equity').textContent = f(data.equity);

    const pnlEl = $('acct-pnl');
    const pnlSign = (data.total_unrealized_pnl || 0) >= 0 ? '+' : '';
    pnlEl.textContent = `${pnlSign}${f(data.total_unrealized_pnl)} (${fmtPct(data.total_return_pct)})`;
    pnlEl.className = clsSign(data.total_unrealized_pnl);

    const holdings = data.holdings || [];
    const dtCount = holdings.filter(h => h.category === 'daytrade').length;
    const ltCount = holdings.length - dtCount;
    $('acct-pos-count').textContent = `당일 ${dtCount} · 장기 ${ltCount}`;

    const tbody = document.querySelector('#positions-table tbody');
    if (!holdings.length) {
      tbody.innerHTML = '<tr><td colspan="11" class="empty-row">현재 보유 중인 종목이 없습니다.</td></tr>';
      return;
    }
    tbody.innerHTML = holdings.map(h => {
      const kr = (h.currency || '') === 'KRW' || /^\d{6}$/.test(h.symbol);
      const sign = h.unrealized_pnl >= 0 ? '+' : '';
      const isDay = h.category === 'daytrade';
      const catBadge = isDay
        ? '<span class="badge dual">당일매매</span>'
        : '<span class="badge mkt">장기보유</span>';
      return `<tr>
        <td>${catBadge}</td>
        <td><a class="code-link" data-chart-symbol="${esc(h.symbol)}">${esc(h.symbol)}</a></td>
        <td>${esc(h.name || '—')}</td>
        <td class="num">${Number(h.quantity).toLocaleString()}</td>
        <td class="num">${fmtPrice(h.avg_price, kr)}</td>
        <td class="num">${fmtPrice(h.current_price, kr)}</td>
        <td class="num">${fmtPrice(h.market_value, kr)}</td>
        <td class="num ${clsSign(h.unrealized_pnl)}">${sign}${fmtPrice(h.unrealized_pnl, kr)}</td>
        <td class="num ${clsSign(h.return_pct)}">${fmtPct(h.return_pct)}</td>
        <td class="num">${Number(h.weight_pct || 0).toFixed(1)}%</td>
        <td>
          <button class="btn mini secondary" data-chart-symbol="${esc(h.symbol)}">차트</button>
          <button class="btn mini danger" data-sell-symbol="${esc(h.symbol)}">매도</button>
        </td>
      </tr>`;
    }).join('');
  } catch (e) {
    setFooter(`보유종목 조회 오류: ${e.message}`, true);
  }
}

// --- 2. Screener TOP 10 ---
function renderScreenerTable() {
  const tbody = document.querySelector('#screener-table tbody');
  const metaEl = $('screener-meta');
  if (!screenerCache) {
    tbody.innerHTML = '<tr><td colspan="10" class="empty-row">스캔 기록이 없습니다. 상단 스캔 버튼을 눌러 조회하세요.</td></tr>';
    return;
  }

  let rows = [];
  let meta = '';
  if (activeScreenerTab === 'momentum') {
    rows = screenerCache.momentum_picks || [];
    const has1 = !!screenerCache.first_scan;
    const has2 = !!screenerCache.second_scan;
    meta = `08:00(${has1 ? '완료' : '대기'}) · 09:00(${has2 ? '완료' : '대기'}) 기준 추천 ${rows.length}종목`;
  } else if (activeScreenerTab === 'first') {
    const snap = screenerCache.first_scan;
    rows = snap?.stocks || [];
    meta = snap ? `08:00 1차 스캔 (${new Date(snap.scanned_at).toLocaleTimeString('ko-KR')})` : '08:00 1차 스캔 기록 없음';
  } else if (activeScreenerTab === 'second') {
    const snap = screenerCache.second_scan;
    rows = snap?.stocks || [];
    meta = snap ? `09:00 2차 스캔 (${new Date(snap.scanned_at).toLocaleTimeString('ko-KR')})` : '09:00 2차 스캔 기록 없음';
  } else {
    const snap = screenerCache.latest_scan;
    rows = snap?.stocks || [];
    meta = snap ? `최신 [${snap.label}] (${new Date(snap.scanned_at).toLocaleTimeString('ko-KR')})` : '최신 스캔 없음';
  }
  metaEl.textContent = meta;

  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="11" class="empty-row">표시할 급등 종목이 없습니다.</td></tr>';
    return;
  }

  tbody.innerHTML = rows.map((s, idx) => {
    const deltaCell = s.matched_both_scans && s.momentum_delta_pct != null
      ? `<span class="badge dual">8→9 ${s.momentum_delta_pct >= 0 ? '+' : ''}${Number(s.momentum_delta_pct).toFixed(2)}%p</span>`
      : '—';
    const sigs = (s.tech_signals || []).slice(0, 3);
    const sigCell = sigs.length
      ? sigs.map(t => {
          const strong = t.includes('정배열') || t.includes('신고가') || t.includes('골든');
          return `<span class="badge tech${strong ? ' strong' : ''}">${esc(t)}</span>`;
        }).join('')
      : '<span class="meta-text">—</span>';
    return `<tr>
      <td class="num">${idx + 1}</td>
      <td><a class="code-link" data-chart-symbol="${esc(s.symbol)}">${esc(s.symbol)}</a></td>
      <td>${esc(s.name)}</td>
      <td><span class="badge mkt">${esc(s.market)}</span></td>
      <td class="num">${fmtKRW(s.price)}</td>
      <td class="num ${clsSign(s.change_pct)}">${fmtPct(s.change_pct)}</td>
      <td class="num">${Number(s.volume).toLocaleString('ko-KR')}</td>
      <td class="num">${deltaCell}</td>
      <td>${sigCell}</td>
      <td class="num">${Number(s.score).toFixed(3)}</td>
      <td>
        <button class="btn mini secondary" data-chart-symbol="${esc(s.symbol)}">차트</button>
        <button class="btn mini primary" data-buy-symbol="${esc(s.symbol)}" data-buy-name="${esc(s.name)}" data-buy-price="${s.price}">매수</button>
      </td>
    </tr>`;
  }).join('');
}

async function loadScreener() {
  try {
    screenerCache = await fetchJSON('/api/screener/top10');
    renderScreenerTable();
  } catch (e) {
    setFooter(`스크리너 조회 오류: ${e.message}`, true);
  }
}

async function triggerScan(label) {
  setFooter(`${label} TOP 10 급등주 스캔 중…`);
  try {
    await postJSON('/api/screener/scan', { label });
    await loadScreener();
    await loadDaytradeStatus();
    setFooter(`${label} TOP 10 스캔 완료`);
  } catch (e) {
    setFooter(`스캔 실패: ${e.message}`, true);
  }
}

// --- 3. Daytrade Status & Actions ---
async function loadDaytradeStatus() {
  try {
    const st = await fetchJSON('/api/daytrade/status');
    currentDryRun = !!st.dry_run;
    $('broker-label').textContent = `브로커: ${st.broker}`;

    const dryBtn = $('dryrun-toggle');
    if (currentDryRun) {
      dryBtn.textContent = 'DRY_RUN (모의)';
      dryBtn.className = 'pill warn';
    } else {
      dryBtn.textContent = 'LIVE (실주문)';
      dryBtn.className = 'pill live';
    }

    const schedPill = $('scheduler-pill');
    if (st.scheduler_running) {
      schedPill.textContent = '스케줄러 실행 중';
      schedPill.className = 'pill active';
    } else {
      schedPill.textContent = '스케줄러 중지';
      schedPill.className = 'pill';
    }

    const r = st.rules || {};
    const scanTimes = [];
    if (r.continuous_trading_enabled) {
      const firstScan = (r.scan_times && r.scan_times[0]) ? `${r.scan_times[0]}(장전)` : '';
      if (firstScan) scanTimes.push(firstScan);
      scanTimes.push(`${r.continuous_start_time || '09:05'}~${r.continuous_end_time || '14:40'}(상시${r.ai_advisor_enabled ? '·AI' : ''})`);
    } else {
      scanTimes.push(...(r.scan_times || ['08:00', '09:00']));
      if (r.morning_exit_time) {
        scanTimes.push(`${r.morning_exit_time}(오전종료)`);
      }
      if (r.afternoon_buy_time) {
        const afBase = r.afternoon_prescan_time ? `${r.afternoon_prescan_time}→` : '';
        const afLabel = r.afternoon_buy_end_time
          ? `${afBase}${r.afternoon_buy_time}~${r.afternoon_buy_end_time}(오후)`
          : `${afBase}${r.afternoon_buy_time}(오후)`;
        scanTimes.push(afLabel);
      }
    }
    if (r.evening_prep_time) {
      scanTimes.push(`${r.evening_prep_time}(사전분석)`);
    }
    $('rule-scans').textContent = scanTimes.join(' · ');
    const tpText = (r.ai_exit_override_enabled && r.ai_advisor_enabled)
      ? (r.dynamic_tp_enabled
          ? `+${r.dynamic_tp_activate_pct ?? 3}%(AI판단·5%+유지)`
          : `+${r.take_profit_pct ?? 5}%(AI판단)`)
      : (r.dynamic_tp_enabled
          ? `+${r.dynamic_tp_activate_pct ?? 3}%(AI·트레일-${r.trailing_stop_pct ?? 1.5}%)`
          : `+${r.take_profit_pct ?? 5}%`);
    const emergencyText = (r.emergency_stop_loss_pct > 0)
      ? `·-${r.emergency_stop_loss_pct}%(비상)`
      : '';
    const slText = (r.ai_exit_override_enabled && r.ai_advisor_enabled)
      ? `-${r.stop_loss_pct ?? 3}%·-${r.hard_stop_loss_pct ?? 5}%(AI판단)${emergencyText}`
      : ((r.stop_loss_analysis_enabled && r.hard_stop_loss_pct > (r.stop_loss_pct ?? 3))
          ? `-${r.stop_loss_pct ?? 3}%(분석) · -${r.hard_stop_loss_pct}%(강제)`
          : `-${r.stop_loss_pct ?? 3}%`);
    $('rule-tpsl').textContent = `${tpText} / ${slText}`;
    $('rule-liq').textContent = `${r.liquidation_time || '15:15'} KST`;

    const td = st.today || {};
    const marks = [];
    if (r.continuous_trading_enabled) {
      marks.push(`8시${td.first_scan_done ? '✓' : '·'}`);
      marks.push(`회전 ${td.daily_trades_used ?? 0}/${r.max_daily_trades || '∞'}`);
      if (td.daily_loss_halted) marks.push('손실중단!');
    } else {
      marks.push(
        `8시${td.first_scan_done ? '✓' : '·'}`,
        `9시${td.second_scan_done ? '✓' : '·'}`,
        `매수${td.morning_buy_done ? '✓' : '·'}`,
      );
      if (r.morning_exit_time) {
        marks.push(`오전종료${td.morning_closed ? '✓' : '·'}`);
      }
      if (r.afternoon_buy_time) {
        marks.push(`오후${td.afternoon_buy_done ? '✓' : '·'}`);
      }
    }
    marks.push(`청산${td.liquidated ? '✓' : '·'}`);
    if (r.evening_prep_time) {
      marks.push(`사전${td.evening_prep_done ? '✓' : '·'}`);
    }
    $('today-progress').textContent = marks.join(' ');
    $('last-event').textContent = st.last_event || '대기 중';

    const logs = st.trade_log || [];
    const tbody = document.querySelector('#tradelog-table tbody');
    if (!logs.length) {
      tbody.innerHTML = '<tr><td colspan="8" class="empty-row">오늘 체결/주문 내역이 없습니다.</td></tr>';
    } else {
      tbody.innerHTML = logs.map(item => {
        const isBuy = item.side === 'buy';
        const pnlText = item.pnl != null
          ? `<span class="${clsSign(item.pnl)}">${item.pnl >= 0 ? '+' : ''}${fmtKRW(item.pnl)} (${fmtPct(item.return_pct)})</span>`
          : '—';
        return `<tr>
          <td>${new Date(item.timestamp).toLocaleTimeString('ko-KR')}</td>
          <td><span class="badge ${isBuy ? 'buy' : 'sell'}">${isBuy ? '매수' : '매도'}</span></td>
          <td>${esc(item.name || item.symbol)} <span class="meta-text">(${esc(item.symbol)})</span></td>
          <td class="num">${Number(item.quantity).toLocaleString()}</td>
          <td class="num">${fmtKRW(item.price)}</td>
          <td class="num">${pnlText}</td>
          <td>${esc(item.status)}</td>
          <td>${esc(item.reason)}</td>
        </tr>`;
      }).join('');
    }
  } catch (e) {
    setFooter(`상태 조회 오류: ${e.message}`, true);
  }
}

async function runDaytradeAction(payload, label) {
  setFooter(`${label} 실행 중…`);
  try {
    await postJSON('/api/daytrade/action', payload);
    await Promise.all([loadHoldings(), loadDaytradeStatus()]);
    setFooter(`${label} 완료`);
  } catch (e) {
    setFooter(`${label} 오류: ${e.message}`, true);
  }
}

// --- 4. Chart & SMA ---
function pctChange(bars) {
  if (bars.length < 2) return null;
  const last = bars[bars.length - 1].close;
  const prev = bars[bars.length - 2].close;
  return ((last - prev) / prev) * 100;
}

function buildChart(labels, close, smaShort, smaLong, wShort, wLong) {
  const ctx = $('price-chart').getContext('2d');
  if (chart) chart.destroy();
  chart = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: '종가', data: close, borderColor: '#58a6ff',
          backgroundColor: 'rgba(88,166,255,0.08)', fill: true,
          pointRadius: 0, borderWidth: 2, tension: 0.1
        },
        {
          label: `SMA ${wShort}`, data: smaShort, borderColor: '#f2cc60',
          borderDash: [6, 3], pointRadius: 0, borderWidth: 1.5,
          spanGaps: false, tension: 0
        },
        {
          label: `SMA ${wLong}`, data: smaLong, borderColor: '#bc8cff',
          borderDash: [3, 3], pointRadius: 0, borderWidth: 1.5,
          spanGaps: false, tension: 0
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#8b949e', font: { size: 11 } } },
        tooltip: {
          backgroundColor: '#161b22', titleColor: '#c9d1d9',
          bodyColor: '#c9d1d9', borderColor: '#30363d', borderWidth: 1,
        },
      },
      scales: {
        x: { ticks: { color: '#8b949e', maxTicksLimit: 15 }, grid: { color: '#21262d' } },
        y: { ticks: { color: '#8b949e' }, grid: { color: '#21262d' } },
      },
    },
  });
}

async function loadBars(overrideSymbol = null) {
  if (overrideSymbol) {
    $('symbol-input').value = overrideSymbol;
  }
  const symbol = $('symbol-input').value.trim().toUpperCase();
  if (!symbol) return;
  const interval = $('interval-select').value;
  const wS = $('sma-short').value || 20;
  const wL = $('sma-long').value || 50;
  try {
    const data = await fetchJSON(
      `/api/bars?symbol=${encodeURIComponent(symbol)}&interval=${interval}` +
      `&sma_short=${wS}&sma_long=${wL}`
    );
    buildChart(
      data.bars.map(b => b.timestamp.slice(0, 10)),
      data.bars.map(b => b.close),
      data.sma_short, data.sma_long,
      data.sma_windows.short, data.sma_windows.long
    );
    const bars = data.bars;
    if (bars.length) {
      const kr = data.is_korean;
      $('stat-close').textContent = fmtPrice(bars[bars.length - 1].close, kr);
      const chg = pctChange(bars);
      const chgEl = $('stat-change');
      chgEl.textContent = chg == null ? '—' : fmtPct(chg);
      chgEl.className = chg == null ? '' : clsSign(chg);
      const ss = data.sma_short[data.sma_short.length - 1];
      const sl = data.sma_long[data.sma_long.length - 1];
      $('stat-sma-short').textContent = ss != null ? fmtPrice(ss, kr) : '—';
      $('stat-sma-long').textContent = sl != null ? fmtPrice(sl, kr) : '—';
      const tag = $('market-label');
      tag.textContent = kr ? 'KRX' : 'US';
      tag.className = 'market-tag ' + (kr ? 'kr' : 'us');

      const tech = data.technical || {};
      const rsiText = tech.rsi_14 != null ? `RSI ${Number(tech.rsi_14).toFixed(1)}` : 'RSI —';
      $('stat-tech').textContent = `${Math.round((tech.score || 0) * 100)}점 · ${rsiText}`;
      const sigBar = $('tech-signals-bar');
      const tSigs = tech.signals || [];
      sigBar.innerHTML = tSigs.length
        ? tSigs.map(t => {
            const strong = t.includes('정배열') || t.includes('신고가') || t.includes('골든');
            return `<span class="badge tech${strong ? ' strong' : ''}">${esc(t)}</span>`;
          }).join('')
        : '<span class="meta-text">감지된 주요 차트 돌파/정배열 신호 없음</span>';
    }
    $('last-update').textContent = new Date().toLocaleTimeString('ko-KR');
  } catch (e) {
    setFooter(`차트 조회 오류 (${symbol}): ${e.message}`, true);
  }
}

function wireEvents() {
  $('refresh-holdings-btn').addEventListener('click', loadHoldings);
  $('scan-08-btn').addEventListener('click', () => triggerScan('08:00'));
  $('scan-09-btn').addEventListener('click', () => triggerScan('09:00'));
  $('buy-candidates-btn').addEventListener('click', () => {
    if (!currentDryRun && !confirm('실주문(LIVE) 모드입니다. 추천 급등주를 자동 매수하시겠습니까?')) return;
    runDaytradeAction({ action: 'buy_candidates' }, '추천주 자동매수');
  });

  $('scheduler-start-btn').addEventListener('click', () => runDaytradeAction({ action: 'start_scheduler' }, '스케줄러 시작'));
  $('scheduler-stop-btn').addEventListener('click', () => runDaytradeAction({ action: 'stop_scheduler' }, '스케줄러 중지'));
  $('monitor-now-btn').addEventListener('click', () => runDaytradeAction({ action: 'monitor_now', include_all: true }, '익절/손절 점검'));
  $('liquidate-btn').addEventListener('click', () => {
    if (!confirm('당일 매수한 종목을 전량 청산하시겠습니까?')) return;
    runDaytradeAction({ action: 'liquidate_all' }, '당일 종목 전량 청산');
  });

  $('dryrun-toggle').addEventListener('click', () => {
    const nextDry = !currentDryRun;
    if (!nextDry && !confirm('DRY_RUN을 해제하고 실주문(LIVE) 모드로 전환할까요?')) return;
    runDaytradeAction({ action: 'set_dry_run', dry_run: nextDry }, nextDry ? 'DRY_RUN 전환' : 'LIVE 전환');
  });

  document.querySelectorAll('#screener-tabs .tab').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('#screener-tabs .tab').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      activeScreenerTab = btn.dataset.tab;
      renderScreenerTable();
    });
  });

  // Delegated click handlers for chart / buy / sell buttons in tables
  document.body.addEventListener('click', e => {
    const chartEl = e.target.closest('[data-chart-symbol]');
    if (chartEl) {
      e.preventDefault();
      loadBars(chartEl.dataset.chartSymbol);
      $('chart-wrapper').scrollIntoView({ behavior: 'smooth' });
      return;
    }
    const buyEl = e.target.closest('[data-buy-symbol]');
    if (buyEl) {
      const sym = buyEl.dataset.buySymbol;
      const name = buyEl.dataset.buyName || sym;
      const price = Number(buyEl.dataset.buyPrice) || null;
      if (!currentDryRun && !confirm(`[실주문] ${name}(${sym})을 매수하시겠습니까?`)) return;
      runDaytradeAction({ action: 'buy_symbol', symbol: sym, name, price }, `${name} 매수`);
      return;
    }
    const sellEl = e.target.closest('[data-sell-symbol]');
    if (sellEl) {
      const sym = sellEl.dataset.sellSymbol;
      if (!confirm(`${sym} 보유 수량을 전량 매도하시겠습니까?`)) return;
      runDaytradeAction({ action: 'sell_symbol', symbol: sym }, `${sym} 매도`);
    }
  });

  $('refresh-btn').addEventListener('click', () => loadBars());
  $('symbol-input').addEventListener('keydown', e => { if (e.key === 'Enter') loadBars(); });
  $('interval-select').addEventListener('change', () => loadBars());
  $('sma-short').addEventListener('change', () => loadBars());
  $('sma-long').addEventListener('change', () => loadBars());
}

async function init() {
  wireEvents();
  try {
    const cfg = await fetchJSON('/api/config');
    if (cfg.symbols?.length) {
      $('symbol-input').value = cfg.symbols[0];
    }
  } catch { /* non-critical */ }

  await Promise.all([loadHoldings(), loadScreener(), loadDaytradeStatus()]);
  loadBars();

  const pollHealth = async () => {
    try { await fetchJSON('/api/health'); updateHealth(true); }
    catch { updateHealth(false); }
  };
  pollHealth();
  setInterval(pollHealth, 30_000);

  autoTimer = setInterval(() => {
    loadHoldings();
    loadScreener();
    loadDaytradeStatus();
  }, REFRESH_MS);
  setFooter('준비 완료');
}

init();
