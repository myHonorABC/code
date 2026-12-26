/* Quant Trader Web 控制台前端逻辑（无第三方依赖）。 */
'use strict';

const $ = (id) => document.getElementById(id);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const TABS = {
  download: {
    title: '数据下载',
    desc: '从雪球 / Tushare / AkShare / CSV 增量更新行情缓存，只下载缺失数据。',
  },
  calendar: {
    title: '交易日历',
    desc: '查看 A 股交易日与节假日，下载或更新本地交易日历缓存。',
  },
  config: {
    title: '回测配置',
    desc: '配置标的、策略、交易成本与风控参数，保存为 YAML 或直接运行回测。',
  },
  report: {
    title: '回测报告',
    desc: '查看绩效指标、净值曲线、回撤曲线与成交明细。',
  },
  select: {
    title: '快速选股',
    desc: '独立选股：加载行情后直接跑策略选股逻辑，秒级返回目标持仓，不依赖回测起点。',
  },
  docs: {
    title: '策略说明',
    desc: '查看每个策略的定位、交易逻辑、参数、历史回测参考与使用注意事项。',
  },
  paper: {
    title: '模拟交易',
    desc: '配置参数后启动日线回放或实时行情模拟，实时监控持仓、成交与净值。',
  },
};

const STATUS_TEXT = {
  pending: '排队中',
  running: '执行中',
  success: '已完成',
  error: '失败',
  cancelled: '已取消',
};

const PAPER_STATUS_TEXT = {
  pending: '排队中',
  running: '运行中',
  paused: '已暂停',
  stopped: '已停止',
  finished: '已完成',
  error: '失败',
};

const PAPER_ACTIVE_STATUSES = new Set(['running', 'pending', 'paused']);

const state = {
  strategies: [],
  configs: [],
  defaultConfig: null,
  currentConfig: null,
  lastResult: null,
  trades: [],
  universeFiles: [],
  membershipFiles: [],
  leaderPools: [],
  poolDetail: null,
  configLabels: {},
  strategyPhaseDefaults: {},
  activeTab: 'download',
  paper: { session: null, timer: null, selected: new Set(), history: [], quoteSignature: '' },
  report: { selected: new Set(), items: [] },
  calendar: { month: '' },
  docs: null,
};

/* ------------------------------------------------------------------ 基础工具 */
function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[char]));
}

function fmtNumber(value, digits = 2) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '—';
  return num.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtPct(value, digits = 2) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '—';
  return `${(num * 100).toFixed(digits)}%`;
}

function fmtMoney(value) {
  return `¥${fmtNumber(value, 2)}`;
}

function todayString() {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 10);
}

function splitSymbols(value) {
  return String(value || '')
    .split(/[\s,，;；]+/)
    .map((item) => item.trim().toUpperCase())
    .filter(Boolean);
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const text = await response.text();
  let data = {};
  if (text) {
    try {
      data = JSON.parse(text);
    } catch (error) {
      data = { detail: text };
    }
  }
  if (!response.ok) {
    throw new Error(data.detail || data.error || `请求失败（${response.status}）`);
  }
  return data;
}

let toastTimer = null;
function toast(message, kind = 'info') {
  const el = $('toast');
  el.textContent = message;
  el.className = `toast show ${kind}`;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    el.className = 'toast';
  }, 3600);
}

function setServerState(online) {
  const dot = $('serverDot');
  dot.className = `status-dot ${online ? 'online' : 'offline'}`;
  $('serverText').textContent = online ? '本地服务已连接' : '本地服务未连接';
}

function setValue(id, value) {
  const el = $(id);
  if (!el) return;
  el.value = value === null || value === undefined ? '' : value;
}

function valueOf(id) {
  const el = $(id);
  return el ? String(el.value || '').trim() : '';
}

function numberValue(id, { optional = false, label = '参数' } = {}) {
  const raw = valueOf(id);
  if (raw === '') {
    if (optional) return null;
    throw new Error(`请填写${label}`);
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) throw new Error(`${label}必须是数字`);
  return num;
}

/* 候选档位：接受逗号/空格分隔的百分比（12.5 或 0.125 等价），留空返回 null 用内置 7 档 */
function parseVolLevels(id) {
  const raw = valueOf(id);
  if (raw === '') return null;
  const levels = [];
  for (const part of raw.split(/[\s,，;；]+/)) {
    if (!part) continue;
    const num = Number(part);
    if (!Number.isFinite(num)) throw new Error('候选档位必须是数字，用逗号分隔');
    const value = num > 1 ? num / 100 : num;
    if (value <= 0) throw new Error('候选档位必须大于 0');
    if (!levels.some((item) => Math.abs(item - value) < 1e-9)) levels.push(value);
  }
  if (!levels.length) return null;
  return levels.sort((a, b) => a - b);
}

/* ------------------------------------------------------------------ 页签 */
function switchTab(name) {
  if (!TABS[name]) return;
  state.activeTab = name;
  $$('.nav-item').forEach((item) => {
    item.classList.toggle('active', item.dataset.tab === name);
  });
  $$('.tab-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.id === `tab-${name}`);
  });
  $('pageTitle').textContent = TABS[name].title;
  $('pageDesc').textContent = TABS[name].desc;
  if (name === 'report' && state.lastResult) {
    window.requestAnimationFrame(() => drawReportCharts(state.lastResult));
  }
  if (name === 'paper' && state.paper.session) {
    window.requestAnimationFrame(() => drawPaperChart(state.paper.session));
  }
}

/* ------------------------------------------------------------------ 策略说明 */
async function loadStrategyDocs() {
  try {
    state.docs = await api('/api/strategy-docs');
    renderStrategyDocs();
  } catch (error) {
    $('docsContent').innerHTML = `<div class="card empty-mini">策略说明加载失败：${escapeHtml(error.message)}</div>`;
  }
}

function renderStrategyDocs() {
  const docs = state.docs;
  if (!docs) return;
  const general = docs.general || { items: [] };
  $('docsGeneral').innerHTML = `
    <div class="card-head">
      <div><h2>${escapeHtml(general.title || '通用约定')}</h2><p class="sub">所有策略共用的交易规则与风险提示</p></div>
    </div>
    <ul class="doc-list">${(general.items || []).map((item) => `<li>${escapeHtml(item)}</li>`).join('')}</ul>`;

  const strategies = docs.strategies || [];
  $('docsNav').innerHTML = `
    <div class="card-head"><div><h2>策略列表</h2><p class="sub">共 ${strategies.length} 个</p></div></div>
    <div class="docs-nav-list">${strategies.map((item) => `
      <button class="docs-nav-item" type="button" data-doc="${escapeHtml(item.name)}">
        <strong>${escapeHtml(item.label)}</strong>
        <span>${escapeHtml(item.tagline || '')}</span>
      </button>`).join('')}</div>`;
  if (strategies.length) showStrategyDoc(strategies[0].name);
}

function showStrategyDoc(name) {
  const docs = state.docs;
  if (!docs) return;
  const doc = (docs.strategies || []).find((item) => item.name === name);
  if (!doc) return;
  $$('.docs-nav-item').forEach((item) => {
    item.classList.toggle('active', item.dataset.doc === name);
  });

  const paramRows = (doc.params || []).map((param) => {
    const range = param.type === 'text' ? '文本' : `${param.min ?? '—'} ~ ${param.max ?? '—'}`;
    return `<tr><td>${escapeHtml(param.label || param.name)}</td><td>${escapeHtml(param.name)}</td><td>${escapeHtml(param.default ?? '—')}</td><td>${range}</td></tr>`;
  }).join('');

  const results = doc.results;
  const resultBlock = results ? `
    <h3 class="doc-h">历史回测参考</h3>
    <p class="sub">${escapeHtml(results.range || '')}</p>
    <div class="table-wrap"><table><tbody>${(results.metrics || []).map(([key, value]) => `<tr><td>${escapeHtml(key)}</td><td>${escapeHtml(value)}</td></tr>`).join('')}</tbody></table></div>
    ${results.note ? `<p class="doc-note">${escapeHtml(results.note)}</p>` : ''}` : '';

  const configs = (doc.configs || []).map((item) => `<code>${escapeHtml(item)}</code>`).join('、');
  $('docsContent').innerHTML = `
    <div class="card">
      <div class="card-head">
        <div>
          <div class="report-title-line"><h2>${escapeHtml(doc.label)}</h2><span class="tag">${escapeHtml(doc.tagline || '')}</span></div>
          <p class="sub">${escapeHtml(doc.summary || '')}</p>
        </div>
      </div>
      <h3 class="doc-h">交易逻辑</h3>
      <ol class="doc-list">${(doc.logic || []).map((item) => `<li>${escapeHtml(item)}</li>`).join('')}</ol>
      <h3 class="doc-h">数据与标的</h3>
      <p class="doc-text">${escapeHtml(doc.data || '')}</p>
      <h3 class="doc-h">参数</h3>
      <div class="table-wrap"><table><thead><tr><th>参数</th><th>名称</th><th>默认值</th><th>取值范围</th></tr></thead><tbody>${paramRows || '<tr><td colspan="4">—</td></tr>'}</tbody></table></div>
      ${resultBlock}
      <h3 class="doc-h">注意事项</h3>
      <ul class="doc-list">${(doc.caveats || []).map((item) => `<li>${escapeHtml(item)}</li>`).join('')}</ul>
      <h3 class="doc-h">配置文件</h3>
      <p class="doc-text">${configs || '—'}</p>
    </div>`;
}

/* ------------------------------------------------------------------ 初始化 */
async function init() {
  bindTaskDock();
  bindEvents();
  try {
    const boot = await api('/api/bootstrap');
    setServerState(true);
    state.strategies = boot.strategies || [];
    state.configs = boot.configs || [];
    state.configLabels = boot.config_labels || {};
    state.strategyPhaseDefaults = boot.strategy_phase_defaults || {};
    state.defaultConfig = boot.default_config || null;

    $('rootPill').textContent = `工作目录：${boot.root}`;
    $('rootPill').title = boot.root;

    fillStrategySelect();
    if (state.defaultConfig) {
      populateConfig(state.defaultConfig);
      syncDownloadFromConfig(state.defaultConfig);
      populatePaperFromConfig(state.defaultConfig);
    }
    fillConfigSelect(state.configs, state.configLabels);
    fillPaperStrategySelect();
    fillSelectStrategy();
    applySelectUniverseMode();
    renderDataTable(boot.data || []);
    renderReportsTable(boot.reports || []);
    renderPaperHistory(boot.paper_sessions || []);
    loadStrategyDocs();
    loadUniverseFiles();
    loadMembershipFiles();
    loadLeaderPools();
    initLeaderPoolForm();
    loadFundamentalFiles();
    if (boot.last_result) renderReport(boot.last_result);
    const activePaper = (boot.paper_sessions || []).find(
      (item) => item.status === 'running'
    );
    if (activePaper) loadPaperSession(activePaper.id, true);
    setPaperModeState();
    await loadTradeCalendar();
  } catch (error) {
    setServerState(false);
    toast(`初始化失败：${error.message}`, 'error');
  }
}

function bindEvents() {
  $$('.nav-item').forEach((item) => {
    item.addEventListener('click', () => switchTab(item.dataset.tab));
  });

  $('docsNav').addEventListener('click', (event) => {
    const button = event.target.closest('.docs-nav-item');
    if (button) showStrategyDoc(button.dataset.doc);
  });

  $('downloadForm').addEventListener('submit', handleDownload);
  $('fundamentalForm').addEventListener('submit', handleFundamentalDownload);
  $('configForm').addEventListener('submit', handleBacktest);
  $('selectForm').addEventListener('submit', handleSelectForm);
  $('selectStrategy').addEventListener('change', () => {
    renderStrategyParams($('selectStrategy').value, {}, 'selectParamsWrap');
  });
  $('selectUniverseMode').addEventListener('change', applySelectUniverseMode);
  $('copyBacktestToSelect').addEventListener('click', () => {
    try {
      const config = collectConfig();
      populateSelectFromConfig(config);
      toast('已从回测配置填入', 'success');
      switchTab('select');
    } catch (error) {
      toast(error.message, 'error');
    }
  });
  $('dlFromConfig').addEventListener('click', () => {
    try {
      const cfg = collectConfig();
      state.currentConfig = cfg;
      syncDownloadFromConfig(cfg);
      toast('已从当前配置填入下载参数', 'info');
    } catch (error) {
      toast(error.message, 'error');
    }
  });

  $('refreshData').addEventListener('click', refreshData);
  $('refreshReports').addEventListener('click', refreshReports);
  $('calendarPrev').addEventListener('click', () => shiftCalendarMonth(-1));
  $('calendarNext').addEventListener('click', () => shiftCalendarMonth(1));
  $('calendarToday').addEventListener('click', () => loadTradeCalendar());
  $('calendarDownloadBtn').addEventListener('click', refreshTradeCalendar);
  $('reportBatchDeleteBtn').addEventListener('click', batchDeleteReports);
  $('reportsTableWrap').addEventListener('click', handleReportHistoryClick);
  $('reportsTableWrap').addEventListener('change', handleReportHistoryCheck);
  $('loadConfigBtn').addEventListener('click', loadSelectedConfig);
  $('saveConfigBtn').addEventListener('click', saveConfig);
  $('saveConfigBtn2').addEventListener('click', saveConfig);
  $('resetConfigBtn').addEventListener('click', resetConfig);
  $('cfgLoadUniverseBtn').addEventListener('click', loadUniverseIntoConfig);
  $('cfgSavePoolBtn').addEventListener('click', saveCustomPool);
  $('cfgSyncDownloadBtn').addEventListener('click', syncConfigUniverseToDownload);
  $('cfgUniverseMode').addEventListener('change', () => {
    applyCfgUniverseMode();
    syncStrategyIndexSymbol();
  });
  $('paperUniverseMode').addEventListener('change', () => {
    applyPaperUniverseMode();
    syncStrategyIndexSymbol('paperStrategyParams');
  });
  $('cfgMembership').addEventListener('change', () => syncStrategyIndexSymbol());
  $('paperMembership').addEventListener('change', () =>
    syncStrategyIndexSymbol('paperStrategyParams')
  );
  $('lpBuildBtn').addEventListener('click', buildLeaderPool);
  $('lpScheme').addEventListener('change', applyLeaderWeightState);
  $('leaderPoolsWrap').addEventListener('click', handleLeaderPoolClick);
  ['leaderFilterKeyword'].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener('input', () => renderLeaderPools(state.leaderPools));
  });
  ['leaderFilterSize', 'leaderFilterDetect', 'leaderFilterScheme'].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener('change', () => renderLeaderPools(state.leaderPools));
  });
  $('poolTabs').addEventListener('click', (event) => {
    const button = event.target.closest('[data-pool-tab]');
    if (button) switchPoolTab(button.dataset.poolTab);
  });
  document.querySelectorAll('[data-batch-update]').forEach((button) => {
    button.addEventListener('click', () =>
      updateAllPools(button.dataset.batchUpdate, button)
    );
  });
  $('poolDetailPeriod').addEventListener('change', renderPoolDetailSymbols);
  $('poolDetailClose').addEventListener('click', closePoolDetail);
  $('poolDetailMask').addEventListener('click', (event) => {
    if (event.target === $('poolDetailMask')) closePoolDetail();
  });
  ['indexPoolsWrap', 'boardPoolsWrap', 'staticPoolsWrap'].forEach((id) => {
    const el = $(id);
    if (el) el.addEventListener('click', handleMembershipPoolClick);
  });
  Object.entries(MEMBERSHIP_GROUPS).forEach(([name, group]) => {
    const keywordEl = $(group.keyword);
    if (keywordEl) keywordEl.addEventListener('input', () => renderMembershipGroup(name));
    const kindEl = group.kindFilter ? $(group.kindFilter) : null;
    if (kindEl) kindEl.addEventListener('change', () => renderMembershipGroup(name));
  });
  $('cfgUniverseFile').addEventListener('change', () => syncStrategyIndexSymbol());
  $('cfgStrategy').addEventListener('change', () => {
    renderStrategyParams($('cfgStrategy').value, {});
    syncStrategyIndexSymbol();
    applyStrategyPhaseDefault($('cfgStrategy').value);
  });
  $('cfgPhaseAverage').addEventListener('change', syncPhaseInputsState);
  $('cfgPhaseReturnMode').addEventListener('change', syncVoteThresholdState);
  $('tradeSearch').addEventListener('input', () => renderTrades(state.trades));
  $('gotoConfigBtn').addEventListener('click', () => switchTab('config'));

  $('paperConfigForm').addEventListener('submit', handlePaperStart);
  $('paperMode').addEventListener('change', setPaperModeState);
  $('paperStrategy').addEventListener('change', () => {
    renderStrategyParams($('paperStrategy').value, {}, 'paperStrategyParams');
    syncStrategyIndexSymbol('paperStrategyParams');
  });
  $('paperCopyBtn').addEventListener('click', copyBacktestToPaper);
  $('paperPauseBtn').addEventListener('click', () => paperControl('pause'));
  $('paperResumeBtn').addEventListener('click', () => paperControl('resume'));
  $('paperStopBtn').addEventListener('click', () => paperControl('stop'));
  $('paperQuoteFilter').addEventListener('input', () => {
    state.paper.quoteSignature = '';
    if (state.paper.session) renderPaperQuotes(state.paper.session);
  });
  $('refreshPaperHistory').addEventListener('click', refreshPaperHistory);
  $('paperBatchStopBtn').addEventListener('click', () => paperBatch('stop'));
  $('paperBatchDeleteBtn').addEventListener('click', () => paperBatch('delete'));
  $('paperHistoryWrap').addEventListener('click', handlePaperHistoryClick);
  $('paperHistoryWrap').addEventListener('change', handlePaperHistoryCheck);

  let resizeTimer = null;
  window.addEventListener('resize', () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      if (state.activeTab === 'report' && state.lastResult) {
        drawReportCharts(state.lastResult);
      }
      if (state.activeTab === 'paper' && state.paper.session) {
        drawPaperChart(state.paper.session);
      }
    }, 160);
  });
}

document.addEventListener('DOMContentLoaded', init);

/* ------------------------------------------------------------------ 配置表单 */
function fillStrategySelect() {
  const select = $('cfgStrategy');
  select.innerHTML = state.strategies
    .map((item) => `<option value="${escapeHtml(item.name)}">${escapeHtml(item.label)}</option>`)
    .join('');
}

function fillConfigSelect(names, labels = {}, selected = '') {
  const select = $('configSelect');
  select.innerHTML = `<option value="">— 选择 YAML —</option>${names
    .map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(labels[name] || name)}</option>`)
    .join('')}`;
  if (selected) select.value = selected;
}

function renderStrategyParams(strategyName, values = {}, containerId = 'strategyParams') {
  const meta = state.strategies.find((item) => item.name === strategyName);
  const container = $(containerId);
  const desc = $(containerId.replace('Params', 'Desc'));
  if (!container) return;
  if (!meta) {
    container.innerHTML = '';
    if (desc) desc.textContent = '';
    return;
  }
  if (desc) desc.textContent = meta.description || '';
  const fields = meta.params
    .map((param) => {
      const value = Object.prototype.hasOwnProperty.call(values, param.name)
        ? values[param.name]
        : param.default;
      const isText = param.type === 'text';
      const min = param.min !== undefined ? `min="${param.min}"` : '';
      const max = param.max !== undefined ? `max="${param.max}"` : '';
      const constraints = isText
        ? ''
        : `${min} ${max} step="${escapeHtml(param.step ?? 'any')}"`;
      return `<label class="field">
        <span>${escapeHtml(param.label)}</span>
        <input type="${isText ? 'text' : 'number'}" data-param="${escapeHtml(param.name)}" value="${escapeHtml(value)}"
          ${constraints} required>
      </label>`;
    })
    .join('');
  container.innerHTML = `<div class="form-grid three">${fields}</div>`;
}

function populateConfig(config) {
  state.currentConfig = config;
  setValue('cfgStart', config.start_date);
  setValue('cfgEnd', config.end_date);
  setValue('cfgWarmupDays', config.warmup_days ?? 400);
  const warmupOn = (config.warmup_days ?? 400) > 0;
  $('cfgWarmupEnable').checked = warmupOn;
  $('cfgWarmupDays').disabled = !warmupOn;
  setValue('cfgCapital', config.initial_capital);
  setValue('cfgBenchmark', config.benchmark);
  setValue('cfgReportDir', config.report_dir);
  $('cfgUniverse').value = (config.universe || []).join('\n');
  setValue('cfgUniverseMode', config.membership_file ? 'index' : 'static');
  if (config.membership_file && $('cfgMembership')) {
    const wanted = String(config.membership_file);
    const item = (state.membershipFiles || []).find(
      (entry) => entry.path === wanted || wanted.endsWith(entry.name)
    );
    $('cfgMembership').value = item ? item.path : wanted;
  }
  if ($('cfgMembershipForceSell')) {
    $('cfgMembershipForceSell').checked = Boolean(config.membership_force_sell);
  }
  if ($('cfgDeferBuy')) {
    $('cfgDeferBuy').checked = Boolean(config.defer_buy_until_sold);
  }
  if ($('cfgRiskAfterSell')) {
    $('cfgRiskAfterSell').checked = Boolean(config.risk_check_after_sell);
  }
  applyCfgUniverseMode();

  setValue('cfgStrategy', config.strategy);
  renderStrategyParams(config.strategy, config.strategy_params || {});
  syncStrategyIndexSymbol();

  // 相位设置按配置回填，否则切换 YAML 后仍显示页面上的上一档数字
  $('cfgPhaseAverage').checked = Boolean(config.phase_average);
  setValue('cfgPhaseCount', config.phase_count ?? 10);
  setValue('cfgPhaseReturnMode', config.phase_return_mode || 'vote');

  const data = config.data || {};
  setValue('cfgSource', data.source || 'xueqiu');
  setValue('cfgAdjust', data.adjust || 'qfq');
  setValue('cfgCacheDir', data.cache_dir || 'data_cache');
  setValue('cfgToken', data.token || '');

  const cost = config.cost || {};
  setValue('cfgCommission', cost.commission_rate);
  setValue('cfgMinCommission', cost.min_commission);
  setValue('cfgStampTax', cost.stamp_tax_rate);
  setValue('cfgTransferFee', cost.transfer_fee_rate);
  setValue('cfgSlippage', cost.slippage_bps);

  const risk = config.risk || {};
  setValue('cfgMaxPosition', risk.max_position_pct);
  setValue('cfgMaxTotalPosition', risk.max_total_position_pct);
  setValue('cfgMaxDrawdown', risk.max_drawdown_stop);
  setValue('cfgDrawdownCooldown', risk.drawdown_cooldown_days);
  setValue('cfgStopLoss', risk.stop_loss_pct);
  setValue('cfgTakeProfit', risk.take_profit_pct);
  setValue('cfgVoteThreshold', risk.vote_threshold ?? 0.5);
  setValue('cfgVolTarget', config.portfolio_vol_target);
  setValue('cfgVolWindow', config.vol_window ?? 20);
  setValue('cfgPoolVolWindow', config.pool_vol_window ?? 126);
  if ($('cfgPoolVolAuto')) {
    $('cfgPoolVolAuto').checked = Boolean(config.pool_vol_auto);
    $('cfgPoolVolWindow').disabled = !$('cfgPoolVolAuto').checked;
  }
  if ($('cfgDynamicVolTarget')) {
    $('cfgDynamicVolTarget').checked = Boolean(config.dynamic_vol_target);
  }
  if ($('cfgDynamicVolLevels')) {
    const levels = Array.isArray(config.dynamic_vol_levels) ? config.dynamic_vol_levels : null;
    // 百分比展示更直观（0.125 → 12.5），留空表示沿用内置 7 档
    setValue(
      'cfgDynamicVolLevels',
      levels && levels.length ? levels.map((item) => +(item * 100).toFixed(4)).join(',') : ''
    );
    $('cfgDynamicVolLevels').disabled = !$('cfgDynamicVolTarget').checked;
  }
  // 放在最后：按相位平均勾选与收益口径锁定/清空那些不生效的输入
  syncPhaseInputsState();
}

/* 相位数量/收益口径只在勾选「相位平均」时可用，与勾选框的 onchange 保持一致 */
function syncPhaseInputsState() {
  const on = $('cfgPhaseAverage').checked;
  $('cfgPhaseCount').disabled = !on;
  $('cfgPhaseReturnMode').disabled = !on;
  syncVoteThresholdState();
}

/* 投票支持率阈值只在「相位平均 + 多数投票 / 绩效加权投票」下可改 */
function syncVoteThresholdState() {
  const el = $('cfgVoteThreshold');
  if (!el) return;
  const mode = valueOf('cfgPhaseReturnMode');
  const enabled = $('cfgPhaseAverage').checked && ['vote', 'weighted_vote', 'smooth_weighted_vote'].includes(mode);
  el.disabled = !enabled;
  if (!enabled) {
    el.value = '';
    return;
  }
  if (!valueOf('cfgVoteThreshold')) el.value = '0.5';
}

/* 切换策略时把「起点数」带到该策略配置里的默认相位数量（momentum 为 20，其余 10） */
function applyStrategyPhaseDefault(strategy) {
  const defaults = state.strategyPhaseDefaults || {};
  setValue('cfgPhaseCount', Object.prototype.hasOwnProperty.call(defaults, strategy)
    ? defaults[strategy]
    : 10);
  syncPhaseInputsState();
}

function syncDownloadFromConfig(config) {
  setValue('dlStart', config.start_date);
  setValue('dlEnd', config.end_date);
  $('dlSymbols').value = (config.universe || []).join('\n');
  const data = config.data || {};
  setValue('dlSource', data.source || 'xueqiu');
  setValue('dlAdjust', data.adjust || 'qfq');
  setValue('dlCacheDir', data.cache_dir || 'data_cache');
  setValue('dlToken', data.token || '');
}

function collectConfig() {
  const { universe, membership_file } = resolveUniverseByMode(
    'cfgUniverseMode',
    'cfgMembership',
    'cfgUniverse'
  );
  const start = valueOf('cfgStart');
  const end = valueOf('cfgEnd');
  if (!start || !end) throw new Error('请选择开始与结束日期');
  if (end < start) throw new Error('结束日期不能早于开始日期');
  const warmupOn = $('cfgWarmupEnable').checked;
  const warmupDays = warmupOn
    ? numberValue('cfgWarmupDays', { label: '行情预热天数' })
    : 0;
  if (warmupOn && (!Number.isInteger(warmupDays) || warmupDays < 1)) {
    throw new Error('行情预热天数必须为正整数');
  }

  const params = {};
  const strategyMeta = state.strategies.find((item) => item.name === valueOf('cfgStrategy'));
  // 保留同策略下表单未展示的参数（如 fundamental_dir、index_symbol）
  if (state.currentConfig && state.currentConfig.strategy === valueOf('cfgStrategy')) {
    Object.assign(params, state.currentConfig.strategy_params || {});
  }
  $$('[data-param]', $('strategyParams')).forEach((input) => {
    const paramMeta = (strategyMeta?.params || []).find(
      (item) => item.name === input.dataset.param
    );
    const label = paramMeta?.label || input.dataset.param;
    const raw = String(input.value || '').trim();
    if (!raw) throw new Error(`请填写策略参数「${label}」`);
    if (paramMeta?.type === 'text') {
      params[input.dataset.param] = raw;
      return;
    }
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(`策略参数「${label}」必须是数字`);
    if (paramMeta?.min !== undefined && value < paramMeta.min) {
      throw new Error(`策略参数「${label}」不能小于 ${paramMeta.min}`);
    }
    if (paramMeta?.max !== undefined && value > paramMeta.max) {
      throw new Error(`策略参数「${label}」不能大于 ${paramMeta.max}`);
    }
    params[input.dataset.param] = value;
  });

  const token = valueOf('cfgToken');
  const benchmark = valueOf('cfgBenchmark') || '000300.SH';
  const previousBenchmark = (state.currentConfig || {}).benchmark;
  const configuredBenchmarks = (state.currentConfig && state.currentConfig.benchmarks) || [];
  // 主基准改了，对比基准列表里的对应项也要跟着改，否则曲线仍是旧指数
  const benchmarks = configuredBenchmarks.length
    ? configuredBenchmarks.map((item) => (item === previousBenchmark ? benchmark : item))
    : [benchmark];
  return {
    start_date: start,
    end_date: end,
    warmup_days: warmupDays,
    initial_capital: numberValue('cfgCapital', { label: '初始资金' }),
    benchmark,
    benchmarks,
    frequency: '1d',
    universe,
    membership_file,
    membership_force_sell: membership_file
      ? Boolean($('cfgMembershipForceSell') && $('cfgMembershipForceSell').checked)
      : false,
    strategy: valueOf('cfgStrategy'),
    strategy_params: params,

    data: {
      ...((state.currentConfig || state.defaultConfig || {}).data || {}),
      source: valueOf('cfgSource'),
      cache_dir: valueOf('cfgCacheDir') || 'data_cache',
      adjust: valueOf('cfgAdjust'),
      token: token || null,
    },
    cost: {
      commission_rate: numberValue('cfgCommission', { label: '佣金费率' }),
      min_commission: numberValue('cfgMinCommission', { label: '最低佣金' }),
      stamp_tax_rate: numberValue('cfgStampTax', { label: '印花税率' }),
      transfer_fee_rate: numberValue('cfgTransferFee', { label: '过户费率' }),
      slippage_bps: numberValue('cfgSlippage', { label: '滑点' }),
    },
    risk: {
      max_position_pct: numberValue('cfgMaxPosition', { label: '单票最大仓位' }),
      max_total_position_pct: numberValue('cfgMaxTotalPosition', { label: '总仓位上限' }),
      max_drawdown_stop: numberValue('cfgMaxDrawdown', { label: '最大回撤熔断' }),
      drawdown_cooldown_days: numberValue('cfgDrawdownCooldown', { label: '熔断冷却' }),
      stop_loss_pct: numberValue('cfgStopLoss', { optional: true, label: '个股止损' }),
      take_profit_pct: numberValue('cfgTakeProfit', { optional: true, label: '个股止盈' }),
      vote_threshold: numberValue('cfgVoteThreshold', {
        optional: true,
        label: '投票支持率阈值',
      }) ?? 0.5,
      
    },
    portfolio_vol_target: numberValue('cfgVolTarget', { optional: true, label: '波动率目标' }),
    vol_window: numberValue('cfgVolWindow', { label: '组合波动窗口' }),
    pool_vol_auto: Boolean($('cfgPoolVolAuto') && $('cfgPoolVolAuto').checked),
    pool_vol_window: numberValue('cfgPoolVolWindow', { label: '定标滚动窗口' }),
    dynamic_vol_target: Boolean($('cfgDynamicVolTarget') && $('cfgDynamicVolTarget').checked),
    dynamic_vol_levels: parseVolLevels('cfgDynamicVolLevels'),
    defer_buy_until_sold: Boolean($('cfgDeferBuy') && $('cfgDeferBuy').checked),
    risk_check_after_sell: Boolean($('cfgRiskAfterSell') && $('cfgRiskAfterSell').checked),
    report_dir: valueOf('cfgReportDir') || 'reports',
    // 控制参数（不属于 BacktestConfig，后端 pop 出来单独处理）
    phase_average: Boolean($('cfgPhaseAverage') && $('cfgPhaseAverage').checked),
    phase_count: numberValue('cfgPhaseCount', { optional: true, default: 0 }) || 0,
    phase_return_mode: valueOf('cfgPhaseReturnMode') || 'vote',
  };
}

function collectDownloadConfig() {
  const base = state.currentConfig || state.defaultConfig;
  if (!base) throw new Error('配置尚未加载，请刷新页面');
  const universe = splitSymbols(valueOf('dlSymbols'));
  if (!universe.length) throw new Error('请至少填写一个标的代码');
  const start = valueOf('dlStart');
  const end = valueOf('dlEnd');
  if (!start || !end) throw new Error('请选择开始与结束日期');
  if (end < start) throw new Error('结束日期不能早于开始日期');
  const token = valueOf('dlToken');
  return {
    ...base,
    start_date: start,
    end_date: end,
    universe,
    data: {
      ...(base.data || {}),
      source: valueOf('dlSource'),
      adjust: valueOf('dlAdjust'),
      cache_dir: valueOf('dlCacheDir') || 'data_cache',
      token: token || null,
    },
  };
}

/* ------------------------------------------------------------------ 配置读写 */
async function saveConfig() {
  try {
    const name = valueOf('configName');
    if (!name) {
      toast('请先填写配置名称', 'warn');
      $('configName').focus();
      return;
    }
    const config = collectConfig();
    state.currentConfig = config;
    const result = await api('/api/configs', {
      method: 'POST',
      body: JSON.stringify({ name, config }),
    });
    state.configs = result.configs || [];
    state.configLabels = result.config_labels || state.configLabels;
    fillConfigSelect(state.configs, state.configLabels, result.name);
    setValue('configName', result.name);
    toast(`配置已保存到 configs/${result.name}.yaml`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function loadSelectedConfig() {
  try {
    const name = valueOf('configSelect');
    if (!name) {
      toast('请选择要载入的配置文件', 'warn');
      return;
    }
    const config = await api(`/api/configs/${encodeURIComponent(name)}`);
    populateConfig(config);
    syncDownloadFromConfig(config);
    setValue('configName', name);
    toast(`已载入配置 ${name}`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function resetConfig() {
  if (!state.defaultConfig) return;
  populateConfig(state.defaultConfig);
  syncDownloadFromConfig(state.defaultConfig);
  setValue('configName', '');
  toast('已恢复默认配置', 'info');
}

function currentCacheDir() {
  const cfg = state.currentConfig || state.defaultConfig || {};
  return (cfg.data && cfg.data.cache_dir) || 'data_cache';
}

function currentReportDir() {
  const cfg = state.currentConfig || state.defaultConfig || {};
  return cfg.report_dir || 'reports';
}

async function refreshData() {
  try {
    const items = await api(`/api/data?cache_dir=${encodeURIComponent(currentCacheDir())}`);
    renderDataTable(items);
    loadUniverseFiles();
    toast('缓存列表已刷新', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function loadUniverseFiles() {
  try {
    const payload = await api('/api/universe-files?dir=configs');
    state.universeFiles = payload.items || [];
    renderUniverseFiles(state.universeFiles);
  } catch (error) {
    console.warn('成分股列表加载失败', error);
  }
}

function renderUniverseFiles(items) {
  fillUniverseSelect($('cfgUniverseFile'), items, '— 选择成分股文件 —');
  const fundamentalSelect = $('fdUniverse');
  fillUniverseSelect(fundamentalSelect, items, '— 选择成分股文件 —');
  if (fundamentalSelect && !fundamentalSelect.value) {
    const preferred =
      items.find((item) => item.path === 'configs/hs300_universe.txt') || items[0];
    if (preferred) fundamentalSelect.value = preferred.path;
  }
}

function fillUniverseSelect(select, items, placeholder) {
  if (!select) return;
  const current = select.value;
  select.innerHTML =
    `<option value="">${placeholder}</option>` +
    items
      .map(
        (item) =>
          `<option value="${escapeHtml(item.path)}">${escapeHtml(
            item.label || item.path
          )}（${item.symbols} 个）</option>`
      )
      .join('');
  if (items.some((item) => item.path === current)) {
    select.value = current;
  }
}

async function loadMembershipFiles() {
  try {
    const payload = await api('/api/membership-files?dir=data_cache');
    state.membershipFiles = payload.items || [];
    renderMembershipFiles(state.membershipFiles);
    refreshMembershipGroups();
    // 龙头池的「查看成分」依赖池文件路径，成分列表晚到时需要补渲染
    if (state.leaderPools.length) renderLeaderPools(state.leaderPools);
  } catch (error) {
    console.warn('成分时间轴加载失败', error);
  }
}

function renderMembershipFiles(items) {
  // 给 kind 加 emoji 前缀，用户一眼能区分龙头池/指数池/板块池/静态池
  const KIND_EMOJI = {
    index: '📈', leader: '🚨', board: '🧩',
    static: '📦', custom: '📁',
  };
  const kindLabel = (item) => {
    const emoji = KIND_EMOJI[item.kind] || '📁';
    return `${emoji} ${item.kind_label || item.kind}`;
  };

  ['cfgMembership', 'paperMembership', 'selectMembership'].forEach((id) => {
    const select = $(id);
    if (!select) return;
    const current = select.value;
    select.innerHTML =
      '<option value="">— 选择成分时间轴 —</option>' +
      items
        .map(
          (item) =>
            `<option value="${escapeHtml(item.path)}">${kindLabel(item)} · ${escapeHtml(item.label)}（${item.periods} 期，${escapeHtml(item.start)} 起）</option>`
        )
        .join('');
    if (items.some((item) => item.path === current)) {
      select.value = current;
    }
  });
  // 配置里的路径可能为绝对路径，按文件名回填
  const wanted = (state.currentConfig && state.currentConfig.membership_file) || '';
  const target = wanted
    ? items.find((item) => item.path === wanted || wanted.endsWith(item.name))
    : null;
  if (target && $('cfgMembership')) $('cfgMembership').value = target.path;
  const paperWanted = (state.paperSourceConfig && state.paperSourceConfig.membership_file) || '';
  const paperTarget = paperWanted
    ? items.find((item) => item.path === paperWanted || paperWanted.endsWith(item.name))
    : null;
  if (paperTarget && $('paperMembership')) $('paperMembership').value = paperTarget.path;
  applyCfgUniverseMode();
  applyPaperUniverseMode();
  // 快速选股页如果已载入配置，也回填一下 selectMembership
  const selectWanted = ($('selectMembership') && $('selectMembership').value)
    || ((state.selectSourceConfig && state.selectSourceConfig.membership_file) || '');
  const selectTarget = selectWanted
    ? items.find((item) => item.path === selectWanted || selectWanted.endsWith(item.name))
    : null;
  if (selectTarget && $('selectMembership')) $('selectMembership').value = selectTarget.path;
}

function membershipItem(path) {
  return (state.membershipFiles || []).find((item) => item.path === path);
}

/* -------------------------------------------------------------- 股票池标签页 */

const MEMBERSHIP_GROUPS = {
  index: {
    kinds: ['index'],
    wrap: 'indexPoolsWrap',
    count: 'indexPoolCount',
    keyword: 'indexFilterKeyword',
    kindFilter: '',
    badge: 'poolTabCountIndex',
    empty: '暂无真实指数成分时间轴',
  },
  board: {
    kinds: ['board'],
    wrap: 'boardPoolsWrap',
    count: 'boardPoolCount',
    keyword: 'boardFilterKeyword',
    kindFilter: '',
    badge: 'poolTabCountBoard',
    empty: '暂无板块池',
  },
  static: {
    kinds: ['static', 'custom'],
    wrap: 'staticPoolsWrap',
    count: 'staticPoolCount',
    keyword: 'staticFilterKeyword',
    kindFilter: 'staticFilterKind',
    badge: 'poolTabCountStatic',
    empty: '暂无静态抽样池 / 自建池',
  },
};

function switchPoolTab(name) {
  $$('#poolTabs .pool-tab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.poolTab === name);
  });
  $$('.pool-panel').forEach((panel) => {
    panel.classList.toggle('active', panel.dataset.poolPanel === name);
  });
}

function refreshMembershipGroups() {
  Object.keys(MEMBERSHIP_GROUPS).forEach((name) => renderMembershipGroup(name));
}

function renderMembershipGroup(name) {
  const group = MEMBERSHIP_GROUPS[name];
  const wrap = group && $(group.wrap);
  if (!group || !wrap) return;
  const items = (state.membershipFiles || []).filter((item) => group.kinds.includes(item.kind));
  const badge = $(group.badge);
  if (badge) badge.textContent = String(items.length);
  const counter = $(group.count);
  if (!items.length) {
    wrap.innerHTML = `<p class="note">${group.empty}</p>`;
    if (counter) counter.textContent = '';
    return;
  }
  const keywordEl = $(group.keyword);
  const keyword = keywordEl ? String(keywordEl.value || '').trim().toLowerCase() : '';
  const kindEl = group.kindFilter ? $(group.kindFilter) : null;
  const kind = kindEl ? String(kindEl.value || '') : '';
  const visible = items
    .filter((item) => {
      if (kind && String(item.kind || '') !== kind) return false;
      if (!keyword) return true;
      const text = `${item.label || ''} ${item.name || ''} ${item.index_code || ''}`.toLowerCase();
      return text.includes(keyword);
    })
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')));
  if (counter) {
    counter.textContent =
      visible.length === items.length
        ? `共 ${items.length} 套`
        : `筛出 ${visible.length} / ${items.length} 套`;
  }
  if (!visible.length) {
    wrap.innerHTML = '<p class="note">没有匹配的池，试试调整筛选条件</p>';
    return;
  }
  const rows = visible
    .map((item) => {
      const canUpdate = Boolean(item.index_code && item.kind === 'index');
      const canRebuild = item.kind === 'board' || item.kind === 'static';
      const canRefreshLeader = item.kind === 'leader';
      const deleteBtn = `<button class="btn ghost" type="button" data-membership-delete="${escapeHtml(item.path)}">删除</button>`;
      let updateBtn = '<button class="btn ghost" type="button" disabled title="该池需按生成脚本重建">更新成分</button>';
      if (canUpdate) {
        updateBtn = `<button class="btn ghost" type="button" data-membership-update="${escapeHtml(item.path)}">更新成分</button>`;
      } else if (canRebuild) {
        const rebuildText = item.kind === 'board' ? '更新成分' : '重建';
        updateBtn = `<button class="btn ghost" type="button" data-membership-rebuild="${escapeHtml(item.path)}">${rebuildText}</button>`;
      } else if (canRefreshLeader) {
        updateBtn = `<button class="btn ghost" type="button" data-membership-rebuild="${escapeHtml(item.path)}">更新成分</button>`;
      }
      return `<tr>
        <td title="${escapeHtml(item.name)}">${escapeHtml(item.label || item.name)}</td>
        <td>${escapeHtml(item.kind_label || '—')}</td>
        <td>${escapeHtml(item.index_code || '—')}</td>
        <td>${escapeHtml(String(item.periods || 0))}</td>
        <td>${escapeHtml(item.start || '')} ~ ${escapeHtml(item.end || '')}</td>
        <td>${escapeHtml(String(item.union_count ?? '—'))}</td>
        <td>${(() => {
          const cov = item.coverage;
          if (!cov) return '<span class="muted">—</span>';
          const pct = (cov.coverage * 100).toFixed(1);
          const cls = cov.coverage >= 0.95 ? 'ok' : cov.coverage >= 0.7 ? 'warn' : 'bad';
          return `<span class="cov ${cls}" title="${cov.covered_count}/${cov.union_count} · 预热 ${cov.warmup_start}~${cov.warmup_end}">${pct}%</span>`;
        })()}</td>
        <td>${escapeHtml(item.updated_at || '')}</td>
        <td>${(() => {
          const cov = item.coverage;
          if (!cov || cov.coverage >= 1) return '';
          return `<button class="btn ghost" type="button" data-pool-warmup="${escapeHtml(item.path)}" title="补齐 400 天预热行情">补齐预热</button>`;
        })()}<button class="btn ghost" type="button" data-membership-view="${escapeHtml(item.path)}">查看成分</button>${updateBtn}${deleteBtn}
          <button class="btn ghost" type="button" data-membership-use="${escapeHtml(item.path)}">用于回测</button></td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML =
    '<table><thead><tr><th>名称</th><th>类型</th><th>指数代码</th><th>期数</th><th>成分区间</th>' +
    '<th>并集只数</th><th>预热覆盖率</th><th>更新时间</th><th>操作</th></tr></thead>' +
    `<tbody>${rows}</tbody></table>`;
}

function handleMembershipPoolClick(event) {
  const viewBtn = event.target.closest('[data-membership-view]');
  if (viewBtn) {
    viewPoolDetail(viewBtn.dataset.membershipView);
    return;
  }
  const updateBtn = event.target.closest('[data-membership-update]');
  if (updateBtn) {
    updateMembershipFile(updateBtn.dataset.membershipUpdate, updateBtn);
    return;
  }
  const rebuildBtn = event.target.closest('[data-membership-rebuild]');
  if (rebuildBtn) {
    rebuildPoolFile(rebuildBtn.dataset.membershipRebuild, rebuildBtn);
    return;
  }
  const warmupBtn = event.target.closest('[data-pool-warmup]');
  if (warmupBtn) {
    warmupPoolByPath(warmupBtn.dataset.poolWarmup, warmupBtn);
    return;
  }
  const deleteBtn = event.target.closest('[data-membership-delete]');
  if (deleteBtn) {
    deletePoolFile(deleteBtn.dataset.membershipDelete);
    return;
  }
  const useBtn = event.target.closest('[data-membership-use]');
  if (useBtn) applyMembershipToBacktest(useBtn.dataset.membershipUse);
}

async function warmupPoolByPath(membershipPath, btn) {
  try {
    const task = await runTask({
      url: '/api/warmup-pool',
      payload: { membership_file: membershipPath, warmup_days: 400 },
      card: $('membershipTaskCard'),
      badge: $('membershipTaskBadge'),
      messageEl: $('membershipTaskMessage'),
      progressEl: $('membershipProgress'),
      consoleEl: $('membershipConsole'),
      button: btn,
    });
    await Promise.all([loadMembershipFiles(), loadLeaderPools()]);
    toast('预热行情补齐完成', 'success');
  } catch (e) {
    toast(`预热下载失败: ${e.message || e}`, 'error');
  }
}

async function rebuildPoolFile(path, button) {
  if (!path) return;
  const item = membershipItem(path);
  const isStatic = Boolean(item && item.kind === 'static');
  if (isStatic) {
    const ok = window.confirm(
      `「${(item && item.label) || path}」是固定样本池：` +
        '可用市值全集变化后，同一种子也无法复原原抽样，重抽会换掉大部分成分。\n\n' +
        '确定要重抽吗？'
    );
    if (!ok) return;
  }
  try {
    const task = await runTask({
      url: '/api/rebuild-pool',
      payload: { membership_file: path, confirm: isStatic },
      card: $('membershipTaskCard'),
      badge: $('membershipTaskBadge'),
      messageEl: $('membershipTaskMessage'),
      progressEl: $('membershipProgress'),
      consoleEl: $('membershipConsole'),
      button,
    });
    const result = task.result || {};
    await loadMembershipFiles();
    if (path.includes('leader_')) loadLeaderPools();
    if (result.changed) {
      const added = (result.added || []).length;
      const removed = (result.removed || []).length;
      toast(
        `已更新「${result.label || path}」：${result.periods} 期，` +
          `最新期别 ${result.new_date || result.end_period || '—'}（${result.count || result.size || 0} 只，调入 ${added}、调出 ${removed}）`,
        'success'
      );
    } else {
      toast(`「${result.label || path}」成分未变，文件未改动`, 'success');
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function updateAllPools(group, button) {
  const labels = { leader: '龙头池', index: '动态指数池', static: '静态池' };
  const label = labels[group] || group;
  if (group === 'static') {
    const ok = window.confirm(
      '一键更新会重建该标签下的全部板块池；静态抽样池（固定样本）与自建池不参与，需逐个操作。\n\n确定继续吗？'
    );
    if (!ok) return;
  }
  try {
    const task = await runTask({
      url: '/api/rebuild-pools',
      payload: { group },
      card: $('membershipTaskCard'),
      badge: $('membershipTaskBadge'),
      messageEl: $('membershipTaskMessage'),
      progressEl: $('membershipProgress'),
      consoleEl: $('membershipConsole'),
      button,
    });
    const result = task.result || {};
    await loadMembershipFiles();
    loadLeaderPools();
    const failed = result.failed || [];
    const summary =
      `「${label}」一键更新完成：变更 ${result.changed || 0} 个、` +
      `未变 ${result.unchanged || 0} 个、跳过 ${result.skipped || 0} 个` +
      (failed.length ? `、失败 ${failed.length} 个` : '');
    toast(summary, failed.length ? 'error' : 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function deletePoolFile(path) {
  if (!path) return;
  const item = membershipItem(path);
  const label = (item && item.label) || path;
  if (!window.confirm(`确定删除股票池「${label}」？删除后无法恢复，需要时可重新生成。`)) return;
  try {
    const result = await api('/api/pools/delete', {
      method: 'POST',
      body: JSON.stringify({ membership_file: path }),
    });
    await loadMembershipFiles();
    toast(`已删除股票池「${result.label || label}」`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function viewPoolDetail(path) {
  if (!path) return;
  try {
    const payload = await api(`/api/membership-detail?file=${encodeURIComponent(path)}`);
    state.poolDetail = payload;
    $('poolDetailTitle').textContent = `成分股 · ${payload.name}`;
    $('poolDetailMeta').textContent = `${payload.periods.length} 期 · 并集 ${payload.union_count} 只`;
    const select = $('poolDetailPeriod');
    select.innerHTML =
      payload.periods
        .map(
          (period, index) =>
            `<option value="${index}">${escapeHtml(period.date)}（${period.count} 只）</option>`
        )
        .join('') + `<option value="union">并集（${payload.union_count} 只）</option>`;
    select.value = String(Math.max(payload.periods.length - 1, 0));
    renderPoolDetailSymbols();
    $('poolDetailMask').classList.remove('hidden');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function renderPoolDetailSymbols() {
  const payload = state.poolDetail;
  const wrap = $('poolDetailSymbols');
  if (!payload || !wrap) return;
  const value = valueOf('poolDetailPeriod');
  const symbols =
    value === 'union'
      ? payload.union
      : ((payload.periods[Number(value)] || {}).symbols || []);
  wrap.innerHTML = symbols.length
    ? symbols
        .map((symbol) => `<span class="symbol-chip">${escapeHtml(symbol)}</span>`)
        .join('')
    : '<p class="note">该期别没有成分</p>';
}

function closePoolDetail() {
  state.poolDetail = null;
  $('poolDetailMask').classList.add('hidden');
}

function applyMembershipToBacktest(path) {
  setValue('cfgUniverseMode', 'index');
  applyCfgUniverseMode();
  $('cfgMembership').value = path;
  $('cfgUniverse').value = '';
  syncStrategyIndexSymbol();
  switchTab('config');
  const item = membershipItem(path);
  toast(`已切换到「${(item && item.label) || path}」，可直接运行回测`, 'success');
}

async function updateMembershipFile(path, button) {
  if (!path) return;
  try {
    const task = await runTask({
      url: '/api/update-membership',
      payload: { membership_file: path },
      card: $('membershipTaskCard'),
      badge: $('membershipTaskBadge'),
      messageEl: $('membershipTaskMessage'),
      progressEl: $('membershipProgress'),
      consoleEl: $('membershipConsole'),
      button,
    });
    const result = task.result || {};
    await loadMembershipFiles();
    if (result.changed) {
      toast(
        `已更新：新增期别 ${result.new_date}（调入 ${(result.added || []).length} 只、` +
          `调出 ${(result.removed || []).length} 只），共 ${result.periods} 期`,
        'success'
      );
    } else {
      toast(
        `成分无调整（当前 ${result.count} 只，共 ${result.periods} 期），文件未改动`,
        'success'
      );
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function saveCustomPool() {
  const name = valueOf('cfgSavePoolName');
  const raw = valueOf('cfgUniverse');
  if (!name) {
    toast('请填写自建池名称', 'error');
    $('cfgSavePoolName').focus();
    return;
  }
  if (!raw) {
    toast('请先在标的列表填写代码', 'error');
    $('cfgUniverse').focus();
    return;
  }
  const button = $('cfgSavePoolBtn');
  button.disabled = true;
  try {
    const result = await api('/api/create-pool', {
      method: 'POST',
      body: JSON.stringify({ name, symbols: raw }),
    });
    setValue('cfgSavePoolName', '');
    await loadMembershipFiles();
    toast(
      `已创建自建池「${result.label}」：${result.count} 只，可在「静态池（可更新）」标签查看`,
      'success'
    );
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    button.disabled = false;
  }
}

function resolveUniverseByMode(modeId, membershipId, universeId) {
  const mode = valueOf(modeId) || 'static';
  if (mode !== 'index') {
    const universe = splitSymbols(valueOf(universeId));
    if (!universe.length) throw new Error('请至少填写一个标的代码');
    return { universe, membership_file: null };
  }
  const path = valueOf(membershipId);
  const item = membershipItem(path);
  if (!item) throw new Error('请选择成分时间轴文件');
  return { universe: item.symbols || [], membership_file: path };
}

function applyUniverseMode(modeId, group) {
  const isIndex = (valueOf(modeId) || 'static') === 'index';
  // 静态侧：仅静态模式可用；切到动态时清空并禁用
  (group.fieldsStatic || []).forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.disabled = isIndex;
    if (isIndex) el.value = '';
  });
  (group.buttonsStatic || []).forEach((id) => {
    const el = $(id);
    if (el) el.disabled = isIndex;
  });
  // 动态侧：仅动态模式可用；切到静态时清空并禁用
  (group.fieldsDynamic || []).forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.disabled = !isIndex;
    if (!isIndex) el.value = '';
  });
  (group.buttonsDynamic || []).forEach((id) => {
    const el = $(id);
    if (el) el.disabled = !isIndex;
  });
}

function applyCfgUniverseMode() {
  applyUniverseMode('cfgUniverseMode', {
    fieldsStatic: ['cfgUniverse', 'cfgUniverseFile'],
    buttonsStatic: ['cfgLoadUniverseBtn'],
    fieldsDynamic: ['cfgMembership'],
    buttonsDynamic: [],
  });
}

function applyPaperUniverseMode() {
  applyUniverseMode('paperUniverseMode', {
    fieldsStatic: ['paperUniverse'],
    buttonsStatic: [],
    fieldsDynamic: ['paperMembership'],
    buttonsDynamic: [],
  });
}

// 市场择时指数默认用沪深300；用户手动改成其他指数后不再自动改写。
const DEFAULT_TIMING_INDEX_SYMBOL = '000300.SH';

function syncStrategyIndexSymbol(containerId = 'strategyParams') {
  const container = $(containerId);
  const input = container
    ? container.querySelector('[data-param="index_symbol"]')
    : null;
  if (!input) return;
  // 已有值（配置带入或用户手动修改）一律保留
  if (String(input.value || '').trim()) return;
  input.value = DEFAULT_TIMING_INDEX_SYMBOL;
}

function loadUniverseIntoConfig() {
  const path = valueOf('cfgUniverseFile');
  const item = state.universeFiles.find((entry) => entry.path === path);
  if (!item) {
    toast('请先选择成分股文件', 'warn');
    return;
  }
  const content = String(item.content || '').trim();
  if (!content) {
    toast('成分股文件为空', 'warn');
    return;
  }
  const lines = content
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
  $('cfgUniverse').value = lines.join('\n');
  syncStrategyIndexSymbol();
  const indexInput = $('strategyParams').querySelector('[data-param="index_symbol"]');
  const indexSym = indexInput ? indexInput.value : '';
  toast(
    `已载入 ${item.symbols} 个标的${indexSym ? `，指数 ${indexSym}` : ''}`,
    'success'
  );
}

function syncConfigUniverseToDownload() {
  const isIndex = (valueOf('cfgUniverseMode') || 'static') === 'index';
  let symbols = valueOf('cfgUniverse').trim();
  let fundUniverse = valueOf('cfgUniverseFile');
  let fundIndex = '';
  if (isIndex) {
    const item = membershipItem(valueOf('cfgMembership'));
    if (item) {
      symbols = (item.symbols || []).join('\n');
      fundUniverse = item.union_file || '';
      fundIndex = item.index_code || '';
    } else {
      symbols = '';
    }
  }
  if (!symbols) {
    toast('请先填写或载入标的列表', 'warn');
    return;
  }
  $('dlSymbols').value = symbols;
  setValue('dlStart', valueOf('cfgStart'));
  setValue('dlEnd', valueOf('cfgEnd'));
  setValue('dlSource', valueOf('cfgSource'));
  setValue('dlAdjust', valueOf('cfgAdjust'));
  setValue('dlCacheDir', valueOf('cfgCacheDir'));
  setValue('dlToken', valueOf('cfgToken'));
  const hint = syncFundamentalWindow(fundUniverse, fundIndex);
  toast(`已同步到数据下载与基本面下载${hint}`, 'success');
}


/* ------------------------------------------------------------------ 行业龙头池 */
function initLeaderPoolForm() {
  const today = new Date();
  if ($('lpStart') && !$('lpStart').value) {
    $('lpStart').value = formatDay(new Date(today.getFullYear() - 9, 0, 1));
  }
  if ($('lpEnd') && !$('lpEnd').value) $('lpEnd').value = todayString();
  applyLeaderWeightState();
}

function applyLeaderWeightState() {
  const custom = valueOf('lpScheme') === '0';
  ['lpWeightCap', 'lpWeightProfit', 'lpWeightRoe', 'lpWeightGrowth'].forEach((id) => {
    const input = $(id);
    if (input) input.disabled = !custom;
  });
}

function collectLeaderPoolPayload() {
  const size = Number(valueOf('lpSize'));
  if (!Number.isFinite(size) || size < 5 || size > 500) {
    throw new Error('股票数量需在 5 ~ 500 之间');
  }
  const start = valueOf('lpStart');
  const end = valueOf('lpEnd');
  if (!start || !end) throw new Error('请选择龙头池的开始与结束日期');
  if (end < start) throw new Error('结束日期不能早于开始日期');
  const scheme = Number(valueOf('lpScheme'));
  const payload = {
    size,
    scheme,
    detect: valueOf('lpDetect') || 'annual',
    start,
    end,
    output: valueOf('lpOutput'),
  };
  if (scheme === 0) {
    const weights = ['lpWeightCap', 'lpWeightProfit', 'lpWeightRoe', 'lpWeightGrowth'].map(
      (id) => Number(valueOf(id))
    );
    if (weights.some((value) => !Number.isFinite(value) || value < 0)) {
      throw new Error('自定义权重需为 4 个非负数');
    }
    if (weights.reduce((sum, value) => sum + value, 0) <= 0) {
      throw new Error('自定义权重之和需大于 0');
    }
    payload.weights = weights;
  }
  return payload;
}

async function buildLeaderPool() {
  let payload;
  try {
    payload = collectLeaderPoolPayload();
  } catch (error) {
    toast(error.message, 'error');
    return;
  }
  let result;
  try {
    const task = await runTask({
      url: '/api/build-leader-pool',
      payload,
      card: $('leaderPoolTaskCard'),
      badge: $('leaderPoolTaskBadge'),
      messageEl: $('leaderPoolTaskMessage'),
      progressEl: $('leaderPoolProgress'),
      consoleEl: $('leaderPoolConsole'),
      button: $('lpBuildBtn'),
    });
    result = task.result || {};
  } catch (error) {
    toast(error.message, 'error');
    return;
  }
  await loadMembershipFiles();
  await loadLeaderPools();
  if (result.changed === false) {
    toast(
      `龙头池无变化：${result.label || result.name}，共 ${result.periods || 0} 期` +
        `（最后期别 ${result.end_period || '—'}），文件未改动`,
      'info'
    );
  } else {
    const newPeriods = (result.added_periods || []).length
      ? `，新增期别 ${result.added_periods.join('、')}`
      : '';
    toast(
      `龙头池已更新：${result.label || result.name}，共 ${result.periods || 0} 期${newPeriods}` +
        `（最后期别调入 ${(result.added || []).length} 只、调出 ${(result.removed || []).length} 只）`,
      'success'
    );
  }
  if (result.name) await selectLeaderPool(result.name);
}

async function loadLeaderPools() {
  try {
    const payload = await api('/api/leader-pools');
    state.leaderPools = payload.items || [];
    renderLeaderPools(state.leaderPools);
  } catch (error) {
    console.warn('龙头池列表加载失败', error);
  }
}

function leaderPoolFilterValues() {
  const read = (id) => {
    const el = $(id);
    return el ? String(el.value || '').trim() : '';
  };
  return {
    keyword: read('leaderFilterKeyword').toLowerCase(),
    size: read('leaderFilterSize'),
    detect: read('leaderFilterDetect'),
    scheme: read('leaderFilterScheme'),
  };
}

function filterLeaderPools(items) {
  const filters = leaderPoolFilterValues();
  return items.filter((item) => {
    if (filters.size && String(item.size) !== filters.size) return false;
    if (filters.detect && String(item.detect || '') !== filters.detect) return false;
    if (filters.scheme && String(item.scheme || '') !== filters.scheme) return false;
    if (filters.keyword) {
      const text = `${item.label || ''} ${item.name || ''} ${item.scheme_label || ''}`.toLowerCase();
      if (!text.includes(filters.keyword)) return false;
    }
    return true;
  });
}

function renderLeaderPools(items) {
  const wrap = $('leaderPoolsWrap');
  if (!wrap) return;
  const counter = $('leaderPoolCount');
  const badge = $('poolTabCountLeader');
  if (badge) badge.textContent = String((items || []).length);
  if (!items || !items.length) {
    wrap.innerHTML = '<p class="note">尚未生成龙头池</p>';
    if (counter) counter.textContent = '';
    return;
  }
  const visible = filterLeaderPools(items);
  if (counter) {
    counter.textContent =
      visible.length === items.length
        ? `共 ${items.length} 套`
        : `筛出 ${visible.length} / ${items.length} 套`;
  }
  if (!visible.length) {
    wrap.innerHTML = '<p class="note">没有匹配的龙头池，试试调整筛选条件</p>';
    return;
  }
  const rows = visible
    .map((item) => {
      const entry = (state.membershipFiles || []).find((file) => file.name === item.name);
      const viewBtn = entry
        ? `<button class="btn ghost" type="button" data-membership-view="${escapeHtml(entry.path)}">查看成分</button>`
        : '';
      const refreshBtn = entry
        ? `<button class="btn ghost" type="button" data-leader-refresh="${escapeHtml(entry.path)}">更新成分</button>`
        : '';
      // 预热覆盖率
      const cov = item.coverage;
      let covCell = '<span class="muted">—</span>';
      if (cov) {
        const pct = (cov.coverage * 100).toFixed(1);
        const cls = cov.coverage >= 0.95 ? 'ok' : cov.coverage >= 0.7 ? 'warn' : 'bad';
        covCell = `<span class="cov ${cls}" title="${cov.covered_count}/${cov.union_count} · 预热区间 ${cov.warmup_start} ~ ${cov.warmup_end}">${pct}%</span>`;
      }
      const warmupBtn = cov && cov.coverage < 1
        ? `<button class="btn ghost" type="button" data-pool-warmup="${escapeHtml(item.name)}" title="补齐 400 天预热行情">补齐预热</button>`
        : '';
      return `<tr>
        <td>${escapeHtml(item.label || item.name)}</td>
        <td>${escapeHtml(item.size)}</td>
        <td>${escapeHtml(item.scheme_label || '')}</td>
        <td>${escapeHtml(item.detect_label || '')}</td>
        <td>${escapeHtml(item.start_period || '')} ~ ${escapeHtml(item.end_period || '')}</td>
        <td>${item.periods}</td>
        <td>${item.industry_count || '—'}</td>
        <td>${item.union_count || '—'}</td>
        <td>${covCell}</td>
        <td>${fmtPct(item.churn_rate || 0, 1)}</td>
        <td>${escapeHtml(item.updated_at || item.created_at || '')}</td>
        <td>${warmupBtn}${viewBtn}${refreshBtn}
          <button class="btn ghost" type="button" data-leader-pool="${escapeHtml(item.name)}">用于回测</button></td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML =
    '<table><thead><tr><th>名称</th><th>规模</th><th>龙头定义</th><th>重检</th>' +
    '<th>成分区间</th><th>期数</th><th>行业</th><th>并集</th><th>预热覆盖率</th><th>年均换出</th><th>更新时间</th><th>操作</th></tr></thead>' +
    `<tbody>${rows}</tbody></table>`;
}

function handleLeaderPoolClick(event) {
  const viewBtn = event.target.closest('[data-membership-view]');
  if (viewBtn) {
    viewPoolDetail(viewBtn.dataset.membershipView);
    return;
  }
  const refreshBtn = event.target.closest('[data-leader-refresh]');
  if (refreshBtn) {
    rebuildPoolFile(refreshBtn.dataset.leaderRefresh, refreshBtn);
    return;
  }
  const warmupBtn = event.target.closest('[data-pool-warmup]');
  if (warmupBtn) {
    warmupPool(warmupBtn.dataset.poolWarmup, warmupBtn);
    return;
  }
  const button = event.target.closest('[data-leader-pool]');
  if (!button) return;
  selectLeaderPool(button.dataset.leaderPool);
}

async function warmupPool(fileName, btn) {
  try {
    await runTask({
      url: '/api/warmup-pool',
      payload: { membership_file: `data_cache/${fileName}`, warmup_days: 400 },
      card: $('leaderPoolTaskCard'),
      badge: $('leaderPoolTaskBadge'),
      messageEl: $('leaderPoolTaskMessage'),
      progressEl: $('leaderPoolProgress'),
      consoleEl: $('leaderPoolConsole'),
      button: btn,
    });
    await loadLeaderPools();
    toast('预热行情补齐完成', 'success');
  } catch (e) {
    toast(`预热下载失败: ${e.message || e}`, 'error');
  }
}

async function selectLeaderPool(name) {
  let item = (state.membershipFiles || []).find((entry) => entry.name === name);
  if (!item) {
    await loadMembershipFiles();
    item = (state.membershipFiles || []).find((entry) => entry.name === name);
  }
  if (!item) {
    toast('未找到该龙头池文件，请重新生成', 'error');
    return;
  }
  setValue('cfgUniverseMode', 'index');
  applyCfgUniverseMode();
  $('cfgMembership').value = item.path;
  $('cfgUniverse').value = '';
  syncStrategyIndexSymbol();
  switchTab('config');
  toast(`已切换到「${item.label}」，可直接运行回测`, 'success');
}

function parseDay(text) {
  const parts = String(text || '')
    .split('-')
    .map((part) => Number(part));
  if (parts.length !== 3 || parts.some((value) => !Number.isFinite(value) || value <= 0)) {
    return null;
  }
  return new Date(parts[0], parts[1] - 1, parts[2]);
}

function formatDay(day) {
  const pad = (value) => String(value).padStart(2, '0');
  return `${day.getFullYear()}-${pad(day.getMonth() + 1)}-${pad(day.getDate())}`;
}

function quarterEndIndex(day) {
  return day.getFullYear() * 4 + Math.floor(day.getMonth() / 3);
}

function quarterEndDate(index) {
  const year = Math.floor(index / 4);
  return new Date(year, (index % 4) * 3 + 3, 0);
}

function fundamentalWindow(startText, endText) {
  const start = parseDay(startText);
  const end = parseDay(endText);
  if (!start || !end || end < start) return null;
  let last = quarterEndIndex(end);
  // 结束日期所在季度尚未结束，不能算作可下载的报告期
  while (last >= 0 && quarterEndDate(last) > end) last -= 1;
  // 回测开始时可见的是上一季报告，因此再多取一期
  const first = quarterEndIndex(start) - 1;
  const quarters = Math.min(40, last - first + 1);
  if (quarters < 1) return null;
  return { quarters, end: formatDay(quarterEndDate(last)) };
}

function resolveFundamentalIndex(path) {
  const fromFile = String(path || '').match(/(\d{6})/);
  if (fromFile) return fromFile[1];
  const param = $('strategyParams')?.querySelector('[data-param="index_symbol"]');
  const fromParam = param ? String(param.value || '').match(/(\d{6})/) : null;
  if (fromParam) return fromParam[1];
  const fromBenchmark = valueOf('cfgBenchmark').match(/(\d{6})/);
  return fromBenchmark ? fromBenchmark[1] : '';
}

function syncFundamentalWindow(universePath, explicitIndexCode) {
  const indexCode = explicitIndexCode || resolveFundamentalIndex(universePath);
  if (indexCode) setValue('fdIndexCode', indexCode);
  const select = $('fdUniverse');
  if (universePath && select && [...select.options].some((item) => item.value === universePath)) {
    select.value = universePath;
  }
  const window = fundamentalWindow(valueOf('cfgStart'), valueOf('cfgEnd'));
  if (!window) return '';
  setValue('fdQuarters', window.quarters);
  setValue('fdEnd', window.end);
  return `（${window.quarters} 个报告期，截止 ${window.end}）`;
}

async function loadFundamentalFiles() {
  try {
    const dir = valueOf('fdOutDir') || 'data_fundamentals_pit';
    const payload = await api(`/api/fundamentals-files?dir=${encodeURIComponent(dir)}`);
    renderFundamentalFiles(payload.items || []);
  } catch (error) {
    console.warn('PIT 基本面数据加载失败', error);
  }
}

function renderFundamentalFiles(items) {
  const wrap = $('fundTableWrap');
  const rows = items || [];
  const records = rows.reduce((total, item) => total + Number(item.rows || 0), 0);
  $('fundSummary').textContent = rows.length
    ? `已下载的 PIT 基本面（${fmtNumber(records, 0)} 条记录）`
    : '已下载的 PIT 基本面';
  if (!rows.length) {
    wrap.innerHTML = '<div class="empty-mini">暂无 PIT 基本面文件，请在上方下载。</div>';
    return;
  }
  const body = rows
    .map(
      (item) => `<tr>
        <td><strong>${escapeHtml(item.name)}</strong></td>
        <td>${escapeHtml(item.report_range || '—')}</td>
        <td>${escapeHtml(item.announce_range || '—')}</td>
        <td class="num">${fmtNumber(item.rows, 0)}</td>
        <td class="num">${fmtNumber(item.codes, 0)}</td>
        <td class="num">${fmtNumber(item.size_kb, 1)} KB</td>
        <td>${escapeHtml(item.updated_at || '—')}</td>
      </tr>`
    )
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>文件名</th><th>报告期</th><th>公告日范围</th><th>记录数</th><th>股票数</th><th>大小</th><th>更新时间</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

async function fetchReports() {
  const items = await api(
    `/api/reports?report_dir=${encodeURIComponent(currentReportDir())}`
  );
  renderReportsTable(items);
  return items;
}

async function refreshReports() {
  try {
    await fetchReports();
    toast('报告列表已刷新', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ------------------------------------------------------------------ 交易日历 */
function currentMonthString() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}`;
}

function shiftCalendarMonth(delta) {
  const base = state.calendar.month || currentMonthString();
  const [year, month] = base.split('-').map(Number);
  const shifted = new Date(year, month - 1 + delta, 1);
  loadTradeCalendar(
    `${shifted.getFullYear()}-${String(shifted.getMonth() + 1).padStart(2, '0')}`
  );
}

async function loadTradeCalendar(month = '') {
  const query = month ? `?month=${encodeURIComponent(month)}` : '';
  try {
    const data = await api(`/api/trade-calendar${query}`);
    state.calendar.month = data.month || '';
    renderTradeCalendar(data);
  } catch (error) {
    const grid = $('calendarGrid');
    if (grid) {
      grid.innerHTML = `<div class="empty-mini">交易日历加载失败：${escapeHtml(error.message)}</div>`;
    }
  }
}

function setCalendarBusy(busy) {
  ['calendarPrev', 'calendarNext', 'calendarToday', 'calendarDownloadBtn'].forEach((id) => {
    const element = $(id);
    if (element) element.disabled = busy;
  });
  const button = $('calendarDownloadBtn');
  if (button) button.textContent = busy ? '下载中…' : '下载 / 更新日历';
}

async function refreshTradeCalendar() {
  const status = $('calendarStatus');
  setCalendarBusy(true);
  if (status) {
    status.hidden = false;
    status.className = '';
    status.textContent = '正在从 akshare 下载交易日历…';
  }
  try {
    const data = await api('/api/trade-calendar/refresh', {
      method: 'POST',
      body: JSON.stringify({ month: state.calendar.month || currentMonthString() }),
    });
    state.calendar.month = data.month || state.calendar.month;
    renderTradeCalendar(data);
    const elapsed =
      data.refresh && data.refresh.elapsed_ms != null
        ? `，用时 ${data.refresh.elapsed_ms} ms`
        : '';
    if (status) {
      status.className = 'success';
      status.textContent = `下载成功：${data.count} 个交易日，覆盖 ${data.start_date} ~ ${data.end_date}，已写入 data_cache/trade_calendar.json${elapsed}`;
    }
    toast('交易日历已更新', 'success');
  } catch (error) {
    if (status) {
      status.className = 'error';
      status.textContent = `下载失败：${error.message}`;
    }
    toast(error.message, 'error');
  } finally {
    setCalendarBusy(false);
  }
}

function renderTradeCalendar(data) {
  const summary = $('calendarSummary');
  const monthLabel = $('calendarMonth');
  const grid = $('calendarGrid');
  const info = $('calendarInfo');
  if (!summary || !monthLabel || !grid) return;

  const parts = [
    `今天 ${data.today}`,
    data.is_trading_day ? '交易日' : '非交易日',
    data.is_trading_time ? '当前交易时段' : '当前非交易时段',
  ];
  if (data.next_trading_day) parts.push(`下一交易日 ${data.next_trading_day}`);
  summary.textContent = parts.join(' · ');
  if (info) {
    info.textContent =
      data.start_date && data.end_date
        ? `日历覆盖 ${data.start_date} ~ ${data.end_date} · ${data.count} 个交易日 · 缓存更新于 ${data.updated_at || '—'}`
        : data.status || '未加载交易日历，按周一至周五判断';
  }

  const [year, month] = String(data.month || '').split('-');
  monthLabel.textContent = year && month ? `${year} 年 ${Number(month)} 月` : '交易日历';

  const weekdays = ['一', '二', '三', '四', '五', '六', '日'];
  const cells = weekdays.map((label) => `<div class="calendar-weekday">${label}</div>`);
  const days = data.days || [];
  if (days.length) {
    const first = new Date(`${days[0].date}T00:00:00`);
    const leading = (first.getDay() + 6) % 7;
    for (let i = 0; i < leading; i += 1) {
      cells.push('<div class="calendar-cell empty"></div>');
    }
    days.forEach((item) => {
      const classes = ['calendar-cell'];
      if (item.trading) classes.push('trading');
      if (item.today) classes.push('today');
      cells.push(
        `<div class="${classes.join(' ')}" title="${escapeHtml(item.date)}">${Number(
          item.date.slice(8)
        )}</div>`
      );
    });
  }
  grid.innerHTML = cells.join('');
}

/* ------------------------------------------------------------------ 任务执行 */
async function runTask(options) {
  const {
    url,
    payload,
    card,
    badge,
    messageEl,
    progressEl,
    consoleEl,
    button,
  } = options;
  const started = await api(url, {
    method: 'POST',
    body: JSON.stringify(payload),
  });

  card.classList.remove('hidden');
  // 自动激活对应的 dock tab，并把折叠的任务面板展开（无任务时保持折叠）
  const tabKey = card.id.replace('TaskCard', '');
  activateDockTab(tabKey);
  setDockCollapsed(false);
  messageEl.textContent = '任务已提交，等待执行…';
  badge.textContent = '排队中';
  badge.className = 'task-badge';
  progressEl.style.width = '0%';
  consoleEl.textContent = '';
  if (button) {
    button.disabled = true;
    button.classList.add('is-loading');
  }

  // 任务取消：回测 / 下载跑起来后可在任务卡片上直接取消（引擎按交易日安全退出）
  const cancelBtn = document.createElement('button');
  cancelBtn.type = 'button';
  cancelBtn.className = 'btn small ghost task-cancel-btn';
  cancelBtn.textContent = '取消任务';
  cancelBtn.addEventListener('click', async () => {
    cancelBtn.disabled = true;
    cancelBtn.textContent = '取消中…';
    try {
      await api(`/api/tasks/${started.id}/cancel`, { method: 'POST' });
      toast('已发送取消请求，等待当前步骤安全退出');
    } catch (error) {
      toast(error.message, 'error');
      cancelBtn.disabled = false;
      cancelBtn.textContent = '取消任务';
    }
  });
  (card.querySelector('.card-head') || card).appendChild(cancelBtn);

  try {
    let renderedSignature = '';
    let logLines = [];
    let logTotal = 0;
    for (;;) {
      // logs_from 让后端只回传新增日志，长任务轮询不再重复下发全部历史
      const task = await api(`/api/tasks/${started.id}?logs_from=${logTotal}`);
      const pct = Math.round((task.progress || 0) * 100);
      progressEl.style.width = `${pct}%`;
      messageEl.textContent = `${task.message || '执行中'}（${pct}%）`;
      badge.textContent = STATUS_TEXT[task.status] || task.status;
      badge.className = `task-badge ${task.status}`;
      const fresh = task.logs || [];
      const logStart = typeof task.log_start === 'number' ? task.log_start : 0;
      if (logStart > logLines.length) {
        // 服务端日志已被裁剪，本地历史不再连续，直接用「配置摘要 + 服务端窗口」
        logLines = (task.summary || []).slice();
        renderedSignature = '';
      }
      if (logStart < logLines.length) logLines.length = logStart;
      if (fresh.length || logStart === 0) {
        logLines = logLines.concat(fresh);
        logTotal = typeof task.log_total === 'number' ? task.log_total : logLines.length;
        const signature = `${logLines.length}|${logLines[logLines.length - 1] || ''}`;
        if (signature !== renderedSignature) {
          consoleEl.textContent = logLines.join('\n');
          consoleEl.scrollTop = consoleEl.scrollHeight;
          renderedSignature = signature;
        }
      }
      if (task.status === 'success') {
        task.logs = logLines;
        return task;
      }
      if (task.status === 'error') {
        throw new Error(task.error || task.message || '任务失败');
      }
      if (task.status === 'cancelled') {
        throw new Error('任务已取消');
      }
      await sleep(400);
    }
  } finally {
    cancelBtn.remove();
    if (button) {
      button.disabled = false;
      button.classList.remove('is-loading');
    }
  }
}

async function handleDownload(event) {
  event.preventDefault();
  try {
    const payload = collectDownloadConfig();
    const task = await runTask({
      url: '/api/download',
      payload,
      card: $('downloadTaskCard'),
      badge: $('downloadTaskBadge'),
      messageEl: $('downloadTaskMessage'),
      progressEl: $('downloadProgress'),
      consoleEl: $('downloadConsole'),
      button: $('dlSubmit'),
    });
    const result = task.result || {};
    renderDataTable(result.data || []);
    state.currentConfig = {
      ...(state.currentConfig || {}),
      start_date: payload.start_date,
      end_date: payload.end_date,
      universe: payload.universe,
      data: payload.data,
    };
    const errors = result.errors || [];
    if (errors.length) {
      toast(`下载完成，但有 ${errors.length} 个标的失败：${errors.map((e) => e.symbol).join(', ')}`, 'warn');
    } else {
      toast('行情数据下载完成', 'success');
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function handleFundamentalDownload(event) {
  event.preventDefault();
  try {
    const payload = {
      index_code: $('fdIndexCode').value.trim() || '000300',
      quarters: Number($('fdQuarters').value || 13),
      end: $('fdEnd').value || null,
      out_dir: $('fdOutDir').value.trim() || 'data_fundamentals_pit',
      universe_file: $('fdUniverse').value.trim() || 'configs/hs300_universe.txt',
    };
    const task = await runTask({
      url: '/api/fundamentals',
      payload,
      card: $('fundTaskCard'),
      badge: $('fundTaskBadge'),
      messageEl: $('fundTaskMessage'),
      progressEl: $('fundProgress'),
      consoleEl: $('fundConsole'),
      button: $('fdSubmit'),
    });
    const result = task.result || {};
    const count = (result.snapshots || []).length;
    const skipped = Number(result.skipped || 0);
    loadFundamentalFiles();
    loadUniverseFiles();
    const parts = count ? [`更新 ${count} 个报告期`] : ['PIT 基本面已是最新'];
    if (skipped) parts.push(`跳过已覆盖 ${skipped} 期`);
    toast(`基本面更新完成：${parts.join('，')}`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ------------------------------------------------------------------ 表格渲染 */
function renderDataTable(items) {
  const wrap = $('dataTableWrap');
  const rows = items || [];
  $('dataSummary').textContent = rows.length
    ? `共 ${rows.length} 个数据集，合计 ${fmtNumber(rows.reduce((sum, item) => sum + (item.rows || 0), 0), 0)} 条记录`
    : '暂无缓存';
  if (!rows.length) {
    wrap.innerHTML = '<div class="empty-mini">暂无本地行情缓存，请先在上方下载数据。</div>';
    return;
  }
  const body = rows
    .map(
      (item) => `<tr>
        <td><strong>${escapeHtml(item.symbol)}</strong></td>
        <td>${escapeHtml(item.source || '—')}</td>
        <td>${escapeHtml(item.adjust || '—')}</td>
        <td class="num">${fmtNumber(item.rows, 0)}</td>
        <td>${escapeHtml(item.start || '—')} ~ ${escapeHtml(item.end || '—')}</td>
        <td class="num">${fmtNumber(item.size_kb, 1)} KB</td>
        <td>${escapeHtml(item.updated_at || '—')}</td>
      </tr>`
    )
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>标的</th><th>数据源</th><th>复权</th><th>记录数</th><th>日期范围</th><th>大小</th><th>更新时间</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function renderReportsTable(items) {
  const wrap = $('reportsTableWrap');
  const rows = items || [];
  state.report.items = rows;
  const validNames = new Set(rows.map((item) => item.name));
  state.report.selected = new Set(
    Array.from(state.report.selected).filter((name) => validNames.has(name))
  );
  if (!rows.length) {
    wrap.innerHTML = '<div class="empty-mini">暂无历史报告，运行一次回测后会自动生成。</div>';
    updateReportBatchButtons();
    return;
  }
  const allSelected = rows.every((item) => state.report.selected.has(item.name));
  const body = rows
    .map((item) => {
      const name = escapeHtml(item.name);
      const checked = state.report.selected.has(item.name) ? 'checked' : '';
      return `<tr>
        <td class="check"><input type="checkbox" data-check-report="${name}" ${checked} aria-label="选择报告 ${name}"></td>
        <td><a class="link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener">${name}</a></td>
        <td class="num">${fmtNumber(item.size_kb, 1)} KB</td>
        <td>${escapeHtml(item.created_at || '—')}</td>
        <td>
          <a class="link" href="${escapeHtml(item.url)}" target="_blank" rel="noopener">打开报告</a>
          <button class="btn small ghost" type="button" data-report-move="top" data-report-name="${name}" title="置顶">置顶</button>
          <button class="btn small ghost" type="button" data-report-move="up" data-report-name="${name}" title="上移">↑</button>
          <button class="btn small ghost" type="button" data-report-move="down" data-report-name="${name}" title="下移">↓</button>
          <button class="btn small ghost" type="button" data-report-rename="${name}">重命名</button>
          <button class="btn small ghost" type="button" data-report-name="${name}">删除</button>
        </td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th class="check"><input type="checkbox" id="reportSelectAll" ${allSelected ? 'checked' : ''} aria-label="全选报告"></th><th>文件名</th><th>大小</th><th>生成时间</th><th>操作</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
  updateReportBatchButtons();
}

function updateReportBatchButtons() {
  const deleteButton = $('reportBatchDeleteBtn');
  if (!deleteButton) return;
  deleteButton.disabled = state.report.selected.size === 0;
}

function handleReportHistoryCheck(event) {
  const target = event.target;
  if (!(target instanceof HTMLInputElement)) return;
  if (target.id === 'reportSelectAll') {
    state.report.selected = target.checked
      ? new Set(state.report.items.map((item) => item.name))
      : new Set();
    $$('[data-check-report]', $('reportsTableWrap')).forEach((input) => {
      input.checked = target.checked;
    });
    updateReportBatchButtons();
    return;
  }
  const name = target.dataset.checkReport;
  if (!name) return;
  if (target.checked) {
    state.report.selected.add(name);
  } else {
    state.report.selected.delete(name);
  }
  const allSelected =
    state.report.items.length > 0 &&
    state.report.items.every((item) => state.report.selected.has(item.name));
  const selectAll = $('reportSelectAll');
  if (selectAll) selectAll.checked = allSelected;
  updateReportBatchButtons();
}

function handleReportHistoryClick(event) {
  const moveBtn = event.target.closest('[data-report-move]');
  if (moveBtn) {
    moveReport(moveBtn.dataset.reportName, moveBtn.dataset.reportMove);
    return;
  }
  const renameBtn = event.target.closest('[data-report-rename]');
  if (renameBtn) {
    renameReport(renameBtn.dataset.reportRename);
    return;
  }
  const button = event.target.closest('[data-report-name]');
  if (!button) return;
  deleteReport(button.dataset.reportName);
}

async function deleteReport(name) {
  if (!window.confirm(`确定删除报告 ${name}？删除后无法恢复。`)) return;
  try {
    await api(`/api/reports/${encodeURIComponent(name)}/delete`, {
      method: 'POST',
      body: '{}',
    });
    state.report.selected.delete(name);
    await fetchReports();
    toast('报告已删除', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function renameReport(name) {
  const input = window.prompt('请输入新的报告文件名（.html 后缀可省略）：', name);
  if (input === null) return;
  const newName = input.trim();
  if (!newName) {
    toast('文件名不能为空', 'warn');
    return;
  }
  try {
    await api(`/api/reports/${encodeURIComponent(name)}/rename`, {
      method: 'POST',
      body: JSON.stringify({ new_name: newName }),
    });
    await fetchReports();
    toast('报告已重命名', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function moveReport(name, action) {
  try {
    await api(`/api/reports/${encodeURIComponent(name)}/move`, {
      method: 'POST',
      body: JSON.stringify({ action }),
    });
    await fetchReports();
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function batchDeleteReports() {
  const names = Array.from(state.report.selected);
  if (!names.length) {
    toast('请先勾选要删除的报告', 'warn');
    return;
  }
  if (!window.confirm(`确定删除选中的 ${names.length} 个报告？删除后无法恢复。`)) return;
  try {
    const result = await api('/api/reports/batch', {
      method: 'POST',
      body: JSON.stringify({ names }),
    });
    const succeeded = result.succeeded || [];
    const errors = result.errors || [];
    state.report.selected.clear();
    await fetchReports();
    if (succeeded.length) {
      toast(
        `已删除 ${succeeded.length} 个报告${errors.length ? `，${errors.length} 个失败` : ''}`,
        errors.length ? 'warn' : 'success'
      );
    } else {
      toast(errors.length ? errors[0].error : '没有可删除的报告', 'warn');
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ------------------------------------------------------------------ 报告渲染 */
const METRIC_DEFS = [
  { key: 'total_return', label: '总收益率', format: fmtPct, signed: true },
  { key: 'annual_return', label: '年化收益率', format: fmtPct, signed: true },
  { key: 'sharpe', label: '夏普比率', format: (v) => fmtNumber(v, 2) },
  { key: 'max_drawdown', label: '最大回撤', format: fmtPct, negative: true },
  { key: 'calmar', label: '卡玛比率', format: (v) => fmtNumber(v, 2) },
  { key: 'win_rate', label: '胜率', format: fmtPct },
  { key: 'trade_count', label: '成交笔数', format: (v) => fmtNumber(v, 0) },
  { key: 'annual_volatility', label: '年化波动率', format: fmtPct },
  { key: 'turnover', label: '换手率', format: (v) => fmtNumber(v, 2) },
  { key: 'final_value', label: '期末资产', format: fmtMoney },
];

function renderReport(result) {
  state.lastResult = result;
  const meta = result.meta || {};
  $('reportEmpty').classList.add('hidden');
  $('reportContent').classList.remove('hidden');
  const phaseLabel = meta.phase_average
    ? ` · 相位平均（${meta.phase_return_mode_label || ({ vote: '多数投票', weighted_vote: '绩效加权投票', smooth_weighted_vote: '平滑绩效加权投票', mean: '等权平均' }[meta.phase_return_mode] || '中位净值')}）`
    : '';
  $('reportTitle').textContent = `回测报告 · ${meta.strategy_label || meta.strategy || '策略'}${phaseLabel}`;
  $('reportStrategyTag').textContent = meta.strategy || '—';
  $('reportMeta').textContent = [
    `${meta.start_date || '—'} ~ ${meta.end_date || '—'}`,
    `初始资金 ${fmtMoney(meta.initial_capital || 0)}`,
    `标的 ${(meta.universe || []).length} 个`,
    `生成于 ${meta.generated_at || '—'}`,
  ].join(' · ');
  const link = $('openReportLink');
  if (result.report && result.report.url) {
    link.href = result.report.url;
    link.classList.remove('hidden');
  } else {
    link.href = '#';
    link.classList.add('hidden');
  }
  renderMetrics(result.metrics || {});
  renderPreflight(result.preflight || {});
  renderNextTrades(result.next_trade || {});
  renderTrades(result.trades || []);
  window.requestAnimationFrame(() => drawReportCharts(result));
}

/* 数据体检：把行情/基本面缺失与告警展示在报告页，完整日志仍在任务面板 */
function renderPreflight(preflight) {
  const card = $('preflightCard');
  if (!card) return;
  const warnings = preflight.warnings || [];
  const market = preflight.market || {};
  const fundamental = preflight.fundamental || {};
  const rows = [];
  Object.entries(market.details || {}).forEach(([symbol, reason]) => {
    rows.push(['行情', symbol, reason]);
  });
  (fundamental.missing_at_start || []).forEach((item) => {
    rows.push(['基本面', item.symbol, item.reason]);
  });
  (fundamental.missing_in_latest || []).forEach((symbol) => {
    rows.push(['基本面', symbol, '最新报告期未收录']);
  });

  if (!warnings.length && !rows.length) {
    card.hidden = true;
    $('preflightWarnings').innerHTML = '';
    $('preflightDetailsWrap').hidden = true;
    return;
  }

  card.hidden = false;
  $('preflightWarnings').innerHTML = warnings.length
    ? warnings.map((item) => `<li>${escapeHtml(item)}</li>`).join('')
    : '<li>未发现数据覆盖问题，以下为明细</li>';
  $('preflightSummary').textContent = warnings.length
    ? `${warnings.length} 条提示${rows.length ? '，可展开缺失明细' : ''}；完整日志见任务面板`
    : '数据覆盖正常';

  const detailsWrap = $('preflightDetailsWrap');
  if (!rows.length) {
    detailsWrap.hidden = true;
    $('preflightDetails').innerHTML = '';
    return;
  }
  const limit = 60;
  const body = rows
    .slice(0, limit)
    .map(([kind, symbol, reason]) => `<tr><td>${escapeHtml(kind)}</td><td>${escapeHtml(symbol)}</td><td>${escapeHtml(reason)}</td></tr>`)
    .join('');
  const more = rows.length > limit
    ? `<tr><td colspan="3">其余 ${rows.length - limit} 只见任务日志</td></tr>`
    : '';
  detailsWrap.hidden = false;
  $('preflightDetails').innerHTML = body + more;
}

function renderMetrics(metrics) {
  $('metricGrid').innerHTML = METRIC_DEFS.map((def) => {
    const value = metrics[def.key];
    let cls = '';
    if (def.signed) cls = Number(value) >= 0 ? 'positive' : 'negative';
    if (def.negative && Number(value) > 0) cls = 'negative';
    return `<div class="metric">
      <div class="label">${def.label}</div>
      <div class="value ${cls}">${def.format(value)}</div>
    </div>`;
  }).join('');
}

function renderNextTrades(plan) {
  const wrap = $('nextTradesWrap');
  const summary = $('nextTradeSummary');
  const trades = plan.trades || [];
  if (plan.disabled) {
    // 相位平均的中位净值口径是合成曲线，不对应单一账户，后端已禁用次日建议
    summary.textContent = '相位平均 · 中位净值口径：不提供次日交易建议';
    wrap.innerHTML = `<div class="empty-mini">${escapeHtml(
      plan.note || '中位净值口径为各相位合成曲线，不对应单一账户，因此不提供次日交易建议；如需建议请把收益口径改为「多数投票」。'
    )}</div>`;
    return;
  }
  if (!trades.length) {
    summary.textContent = plan.signal_date
      ? `信号日 ${plan.signal_date} · 次日无交易建议`
      : '—';
    wrap.innerHTML =
      '<div class="empty-mini">策略在回测最后一日没有产生待执行委托，次日无交易建议。</div>';
    return;
  }
  const parts = [];
  if (plan.trade_date) parts.push(`预计交易日 ${plan.trade_date}`);
  if (plan.signal_date) parts.push(`信号日 ${plan.signal_date}`);
  if (plan.last_rebalance_date) parts.push(`最近调仓 ${plan.last_rebalance_date}`);
  parts.push(`共 ${trades.length} 笔`);
  if (plan.execution) parts.push(plan.execution);
  summary.textContent = parts.join(' · ');
  const body = trades
    .map((trade) => {
      const isBuy = trade.side === 'buy';
      const typeText = trade.order_type === 'limit' ? '限价' : '市价';
      const tradeDay = trade.signal_date || plan.last_rebalance_date || plan.signal_date || '—';
      const reference = trade.reference_price == null ? '—' : fmtNumber(trade.reference_price, 3);
      const amount = trade.amount == null ? '—' : fmtNumber(trade.amount, 2);
      return `<tr>
        <td>${escapeHtml(trade.symbol)}</td>
        <td><span class="side ${isBuy ? 'buy' : 'sell'}">${isBuy ? '买入' : '卖出'}</span></td>
        <td>${escapeHtml(tradeDay)}</td>
        <td>${typeText}</td>
        <td class="num">${fmtNumber(trade.quantity, 0)}</td>
        <td class="num">${reference}</td>
        <td class="num">${amount}</td>
        <td>${escapeHtml(trade.reason || '策略信号')}</td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>标的</th><th>方向</th><th>调仓日</th><th>类型</th><th>数量</th><th>参考价</th><th>预计金额</th><th>原因</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function renderTrades(trades) {
  state.trades = trades || [];
  const wrap = $('tradesTableWrap');
  const keyword = valueOf('tradeSearch').toLowerCase();
  const filtered = keyword
    ? state.trades.filter((trade) => {
        const sideText = trade.side === 'buy' ? '买入 buy' : '卖出 sell';
        return `${trade.symbol} ${sideText} ${trade.datetime}`.toLowerCase().includes(keyword);
      })
    : state.trades;
  $('tradeSummary').textContent = keyword
    ? `筛选出 ${filtered.length} 笔 / 共 ${state.trades.length} 笔`
    : `共 ${state.trades.length} 笔`;
  if (!filtered.length) {
    wrap.innerHTML = `<div class="empty-mini">${state.trades.length ? '没有匹配的成交记录。' : '本次回测没有产生成交。'}</div>`;
    return;
  }
  const body = filtered
    .map((trade) => {
      const isBuy = trade.side === 'buy';
      return `<tr>
        <td>${escapeHtml(trade.datetime)}</td>
        <td>${escapeHtml(trade.symbol)}</td>
        <td><span class="side ${isBuy ? 'buy' : 'sell'}">${isBuy ? '买入' : '卖出'}</span></td>
        <td class="num">${fmtNumber(trade.quantity, 0)}</td>
        <td class="num">${fmtNumber(trade.price, 3)}</td>
        <td class="num">${fmtNumber(trade.amount, 2)}</td>
        <td class="num">${fmtNumber(trade.cost, 2)}</td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>时间</th><th>标的</th><th>方向</th><th>数量</th><th>价格</th><th>金额</th><th>费用</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

async function handleBacktest(event) {
  event.preventDefault();
  try {
    const config = collectConfig();
    state.currentConfig = config;
    const task = await runTask({
      url: '/api/backtest',
      payload: config,
      card: $('backtestTaskCard'),
      badge: $('backtestTaskBadge'),
      messageEl: $('backtestTaskMessage'),
      progressEl: $('backtestProgress'),
      consoleEl: $('backtestConsole'),
      button: $('runBacktestBtn'),
    });
    if (task.result) {
      renderReport(task.result);
      switchTab('report');
      const reports = await api(
        `/api/reports?report_dir=${encodeURIComponent(currentReportDir())}`
      );
      renderReportsTable(reports);
      toast('回测完成，报告已生成', 'success');
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

/* ------------------------------------------------------------------ 模拟交易 */
function fillPaperStrategySelect() {
  const select = $('paperStrategy');
  if (!select) return;
  select.innerHTML = state.strategies
    .map((item) => `<option value="${escapeHtml(item.name)}">${escapeHtml(item.label)}</option>`)
    .join('');
  const preferred = (state.defaultConfig && state.defaultConfig.strategy) || 'dual_ma';
  if (Array.from(select.options).some((option) => option.value === preferred)) {
    select.value = preferred;
  }
  renderStrategyParams(select.value, {}, 'paperStrategyParams');
}

function setPaperModeState() {
  const modeEl = $('paperMode');
  if (!modeEl) return;
  const live = modeEl.value === 'live';
  ['paperStart', 'paperEnd'].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = live;
  });
  const speed = $('paperSpeed');
  if (speed) speed.disabled = live;
  const poll = $('paperPoll');
  if (poll) poll.disabled = !live;
  const quoteSource = $('paperQuoteSource');
  if (quoteSource) quoteSource.disabled = !live;
  if (live) {
    const today = todayString();
    setValue('paperStart', today);
    setValue('paperEnd', today);
  }
}

function populatePaperFromConfig(config) {
  if (!config) return;
  state.paperSourceConfig = config;
  setValue('paperCapital', config.initial_capital);
  $('paperUniverse').value = (config.universe || []).join('\n');
  setValue('paperUniverseMode', config.membership_file ? 'index' : 'static');
  if (config.membership_file && $('paperMembership')) {
    $('paperMembership').value = config.membership_file;
  }
  applyPaperUniverseMode();

  const strategy = config.strategy || 'dual_ma';
  setValue('paperStrategy', strategy);
  renderStrategyParams(strategy, config.strategy_params || {}, 'paperStrategyParams');
  syncStrategyIndexSymbol('paperStrategyParams');

  const data = config.data || {};
  setValue('paperSource', data.source || 'xueqiu');
  setValue('paperAdjust', data.adjust || 'qfq');
  setValue('paperCacheDir', data.cache_dir || 'data_cache');
  setValue('paperToken', data.token || '');

  const cost = config.cost || {};
  setValue('paperCommission', cost.commission_rate);
  setValue('paperMinCommission', cost.min_commission);
  setValue('paperStampTax', cost.stamp_tax_rate);
  setValue('paperTransferFee', cost.transfer_fee_rate);
  setValue('paperSlippage', cost.slippage_bps);

  const risk = config.risk || {};
  setValue('paperMaxPosition', risk.max_position_pct);
  setValue('paperMaxTotalPosition', risk.max_total_position_pct);
  setValue('paperMaxDrawdown', risk.max_drawdown_stop);
  setValue('paperDrawdownCooldown', risk.drawdown_cooldown_days);
  setValue('paperStopLoss', risk.stop_loss_pct);
  setValue('paperTakeProfit', risk.take_profit_pct);
  setValue('paperVolTarget', config.portfolio_vol_target);
  setValue('paperVolWindow', config.vol_window ?? 20);
  if ($('paperDeferBuy')) {
    $('paperDeferBuy').checked = Boolean(config.defer_buy_until_sold);
  }
  if ($('paperRiskAfterSell')) {
    $('paperRiskAfterSell').checked = Boolean(config.risk_check_after_sell);
  }
  if ($('paperMembershipForceSell')) {
    $('paperMembershipForceSell').checked = Boolean(config.membership_force_sell);
  }
  // 预热开关与回测一致：天数 0 视为关闭；关闭时保留输入框数值，便于再次启用
  const paperWarmupDays = Number(config.warmup_days ?? 400);
  const paperWarmupOn = paperWarmupDays > 0;
  if ($('paperWarmupEnable')) {
    $('paperWarmupEnable').checked = paperWarmupOn;
    setValue('paperWarmup', paperWarmupOn ? paperWarmupDays : 400);
    $('paperWarmup').disabled = !paperWarmupOn;
  }

  setValue('paperStart', config.start_date || todayString());
  setValue('paperEnd', config.end_date || config.start_date || todayString());
  setPaperModeState();
}

function copyBacktestToPaper() {
  try {
    const config = collectConfig();
    populatePaperFromConfig(config);
    toast('已复制当前回测配置', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function collectPaperConfig() {
  const { universe, membership_file } = resolveUniverseByMode(
    'paperUniverseMode',
    'paperMembership',
    'paperUniverse'
  );
  const mode = valueOf('paperMode') || 'replay';
  let start = valueOf('paperStart');
  let end = valueOf('paperEnd');
  if (mode === 'live') {
    start = todayString();
    end = start;
  }
  if (!start || !end) throw new Error('请选择开始与结束日期');
  if (end < start) throw new Error('结束日期不能早于开始日期');

  const params = {};
  const strategyMeta = state.strategies.find((item) => item.name === valueOf('paperStrategy'));
  // 保留同源配置下表单未展示的参数（避免未声明参数被静默丢弃），与 collectConfig 一致
  if (state.paperSourceConfig && state.paperSourceConfig.strategy === valueOf('paperStrategy')) {
    Object.assign(params, state.paperSourceConfig.strategy_params || {});
  }
  $$('[data-param]', $('paperStrategyParams')).forEach((input) => {
    const paramMeta = (strategyMeta?.params || []).find(
      (item) => item.name === input.dataset.param
    );
    const label = paramMeta?.label || input.dataset.param;
    const raw = String(input.value || '').trim();
    if (!raw) throw new Error(`请填写策略参数「${label}」`);
    if (paramMeta?.type === 'text') {
      params[input.dataset.param] = raw;
      return;
    }
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(`策略参数「${label}」必须是数字`);
    if (paramMeta?.min !== undefined && value < paramMeta.min) {
      throw new Error(`策略参数「${label}」不能小于 ${paramMeta.min}`);
    }
    if (paramMeta?.max !== undefined && value > paramMeta.max) {
      throw new Error(`策略参数「${label}」不能大于 ${paramMeta.max}`);
    }
    params[input.dataset.param] = value;
  });

  const token = valueOf('paperToken');
  // 优先沿用「复制回测配置」带入的配置，其次当前回测配置：基准与数据口径与回测保持一致
  const base = state.paperSourceConfig || state.currentConfig || state.defaultConfig || {};
  const benchmark = base.benchmark || '000300.SH';
  const configuredBenchmarks = base.benchmarks || [];
  const benchmarks = configuredBenchmarks.length ? configuredBenchmarks : [benchmark];
  const warmupOn = $('paperWarmupEnable') ? $('paperWarmupEnable').checked : true;
  const warmupDays = warmupOn ? numberValue('paperWarmup', { label: '预热天数' }) : 0;
  if (warmupOn && (!Number.isInteger(warmupDays) || warmupDays < 60 || warmupDays > 1500)) {
    throw new Error('预热天数需为 60 ~ 1500 的整数');
  }
  return {
    start_date: start,
    end_date: end,
    initial_capital: numberValue('paperCapital', { label: '初始资金' }),
    benchmark,
    benchmarks,
    frequency: '1d',
    universe,
    membership_file,
    membership_force_sell: membership_file
      ? Boolean($('paperMembershipForceSell') && $('paperMembershipForceSell').checked)
      : false,
    strategy: valueOf('paperStrategy'),
    strategy_params: params,

    data: {
      ...(base.data || {}),
      source: valueOf('paperSource'),
      cache_dir: valueOf('paperCacheDir') || 'data_cache',
      adjust: valueOf('paperAdjust'),
      token: token || null,
    },
    cost: {
      commission_rate: numberValue('paperCommission', { label: '佣金费率' }),
      min_commission: numberValue('paperMinCommission', { label: '最低佣金' }),
      stamp_tax_rate: numberValue('paperStampTax', { label: '印花税率' }),
      transfer_fee_rate: numberValue('paperTransferFee', { label: '过户费率' }),
      slippage_bps: numberValue('paperSlippage', { label: '滑点' }),
    },
    risk: {
      max_position_pct: numberValue('paperMaxPosition', { label: '单票最大仓位' }),
      max_total_position_pct: numberValue('paperMaxTotalPosition', { label: '总仓位上限' }),
      max_drawdown_stop: numberValue('paperMaxDrawdown', { label: '最大回撤熔断' }),
      drawdown_cooldown_days: numberValue('paperDrawdownCooldown', { label: '熔断冷却' }),
      stop_loss_pct: numberValue('paperStopLoss', { optional: true, label: '个股止损' }),
      take_profit_pct: numberValue('paperTakeProfit', { optional: true, label: '个股止盈' }),
      // 模拟交易不做相位投票，沿用复制来源的阈值以保持配置一致
      vote_threshold: Number((base.risk || {}).vote_threshold ?? 0.5),
    },
    paper: {
      mode,
      quote_source: valueOf('paperQuoteSource') || 'snowball',
      speed: Number(valueOf('paperSpeed') || 0),
      poll_seconds: Number(valueOf('paperPoll') || 30),
      warmup_days: warmupDays,
    },
    portfolio_vol_target: numberValue('paperVolTarget', { optional: true, label: '波动率目标' }),
    vol_window: numberValue('paperVolWindow', { label: '波动窗口' }),
    defer_buy_until_sold: Boolean($('paperDeferBuy') && $('paperDeferBuy').checked),
    risk_check_after_sell: Boolean($('paperRiskAfterSell') && $('paperRiskAfterSell').checked),
  };
}

async function handlePaperStart(event) {
  event.preventDefault();
  try {
    const payload = collectPaperConfig();
    const session = await api('/api/paper/start', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    renderPaperSession(session);
    startPaperPolling(session.id);
    refreshPaperHistory();
    switchTab('paper');
    toast('模拟交易已启动', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

function startPaperPolling(sessionId) {
  stopPaperPolling();
  state.paper.timer = window.setInterval(() => pollPaperSession(sessionId), 1000);
  pollPaperSession(sessionId);
}

function stopPaperPolling() {
  if (state.paper.timer) {
    window.clearInterval(state.paper.timer);
    state.paper.timer = null;
  }
}

async function pollPaperSession(sessionId) {
  try {
    const session = await api(`/api/paper/sessions/${encodeURIComponent(sessionId)}`);
    renderPaperSession(session);
    if (['finished', 'stopped', 'error'].includes(session.status)) {
      stopPaperPolling();
      refreshPaperHistory();
    }
  } catch (error) {
    stopPaperPolling();
    toast(error.message, 'error');
  }
}

async function loadPaperSession(sessionId, poll = false) {
  stopPaperPolling();
  try {
    const session = await api(`/api/paper/sessions/${encodeURIComponent(sessionId)}`);
    renderPaperSession(session);
    if (poll && session.status === 'running') startPaperPolling(sessionId);
    switchTab('paper');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function paperControl(action) {
  const session = state.paper.session;
  if (!session) {
    toast('请先启动或选择一个模拟交易会话', 'warn');
    return;
  }
  await paperControlFor(session.id, action);
}

async function paperControlFor(sessionId, action) {
  try {
    const session = await api(
      `/api/paper/${encodeURIComponent(sessionId)}/${action}`,
      { method: 'POST', body: '{}' }
    );
    renderPaperSession(session);
    if (action === 'resume') startPaperPolling(sessionId);
    if (action === 'stop') stopPaperPolling();
    refreshPaperHistory();
    const labels = { pause: '已暂停', resume: '已继续', stop: '已停止' };
    toast(labels[action] || '操作成功', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function refreshPaperHistory() {
  try {
    const items = await api('/api/paper/sessions');
    renderPaperHistory(items || []);
  } catch (error) {
    toast(error.message, 'error');
  }
}

function handlePaperHistoryClick(event) {
  const button = event.target.closest('[data-session-id]');
  if (!button) return;
  const sessionId = button.dataset.sessionId;
  const action = button.dataset.sessionAction;
  if (action === 'view') {
    loadPaperSession(sessionId, button.dataset.sessionStatus === 'running');
  } else if (action === 'delete') {
    deletePaperSession(sessionId);
  } else if (action) {
    paperControlFor(sessionId, action);
  }
}

function handlePaperHistoryCheck(event) {
  const target = event.target;
  if (!(target instanceof HTMLInputElement)) return;
  if (target.id === 'paperSelectAll') {
    state.paper.selected = target.checked
      ? new Set(state.paper.history.map((item) => item.id))
      : new Set();
    $$('[data-check-session]', $('paperHistoryWrap')).forEach((input) => {
      input.checked = target.checked;
    });
    updatePaperBatchButtons();
    return;
  }
  const sessionId = target.dataset.checkSession;
  if (!sessionId) return;
  if (target.checked) {
    state.paper.selected.add(sessionId);
  } else {
    state.paper.selected.delete(sessionId);
  }
  const allSelected =
    state.paper.history.length > 0 &&
    state.paper.history.every((item) => state.paper.selected.has(item.id));
  const selectAll = $('paperSelectAll');
  if (selectAll) selectAll.checked = allSelected;
  updatePaperBatchButtons();
}

function updatePaperBatchButtons() {
  const stopButton = $('paperBatchStopBtn');
  const deleteButton = $('paperBatchDeleteBtn');
  if (!stopButton || !deleteButton) return;
  const selectedRows = state.paper.history.filter((item) =>
    state.paper.selected.has(item.id)
  );
  stopButton.disabled = !selectedRows.some((item) => PAPER_ACTIVE_STATUSES.has(item.status));
  deleteButton.disabled = !selectedRows.some(
    (item) => !PAPER_ACTIVE_STATUSES.has(item.status)
  );
}

async function deletePaperSession(sessionId) {
  if (!window.confirm('确定删除该会话？删除后无法恢复。')) return;
  try {
    await api(`/api/paper/${encodeURIComponent(sessionId)}/delete`, {
      method: 'POST',
      body: '{}',
    });
    const currentId = state.paper.session && state.paper.session.id;
    if (currentId === sessionId) {
      stopPaperPolling();
      state.paper.session = null;
      resetPaperMonitor();
    }
    state.paper.selected.delete(sessionId);
    await refreshPaperHistory();
    toast('会话已删除', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}

async function paperBatch(action) {
  const selected = Array.from(state.paper.selected);
  if (!selected.length) {
    toast('请先勾选要操作的会话', 'warn');
    return;
  }
  const rows = new Map(state.paper.history.map((item) => [item.id, item]));
  const ids = selected.filter((id) => {
    const row = rows.get(id);
    if (!row) return false;
    return action === 'delete'
      ? !PAPER_ACTIVE_STATUSES.has(row.status)
      : PAPER_ACTIVE_STATUSES.has(row.status);
  });
  if (!ids.length) {
    toast(
      action === 'delete'
        ? '运行中或已暂停的会话请先停止再删除'
        : '选中的会话都不在运行或暂停状态',
      'warn'
    );
    return;
  }
  const label = action === 'delete' ? '删除' : '停止';
  const extra = action === 'delete' ? '删除后无法恢复。' : '';
  if (!window.confirm(`确定${label}选中的 ${ids.length} 个会话？${extra}`)) return;
  try {
    const result = await api('/api/paper/batch', {
      method: 'POST',
      body: JSON.stringify({ action, ids }),
    });
    const succeeded = result.succeeded || [];
    const errors = result.errors || [];
    const currentId = state.paper.session && state.paper.session.id;
    state.paper.selected.clear();
    if (action === 'delete' && currentId && succeeded.includes(currentId)) {
      stopPaperPolling();
      state.paper.session = null;
      resetPaperMonitor();
    } else if (action === 'stop' && currentId && succeeded.includes(currentId)) {
      await loadPaperSession(currentId, false);
    }
    await refreshPaperHistory();
    if (succeeded.length) {
      toast(
        `已${label} ${succeeded.length} 个会话${errors.length ? `，${errors.length} 个失败` : ''}`,
        errors.length ? 'warn' : 'success'
      );
    } else {
      toast(errors.length ? errors[0].error : '没有可操作的会话', 'warn');
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

function resetPaperMonitor() {
  const badge = $('paperStatusBadge');
  badge.textContent = '未启动';
  badge.className = 'task-badge';
  $('paperStatusMessage').textContent = '尚未启动';
  $('paperProgress').style.width = '0%';
  $('paperMetricGrid').innerHTML = '';
  $('paperAccountMeta').textContent = '—';
  $('paperPositionsWrap').innerHTML = '';
  $('paperPositionSummary').textContent = '—';
  $('paperTradesWrap').innerHTML = '';
  $('paperTradeSummary').textContent = '—';
  $('paperConsole').textContent = '';
  $('paperPauseBtn').disabled = true;
  $('paperResumeBtn').disabled = true;
  $('paperStopBtn').disabled = true;
  drawPaperChart(null);
}

function renderPaperHistory(items) {
  const wrap = $('paperHistoryWrap');
  if (!wrap) return;
  const rows = items || [];
  state.paper.history = rows;
  const validIds = new Set(rows.map((item) => item.id));
  state.paper.selected = new Set(
    Array.from(state.paper.selected).filter((id) => validIds.has(id))
  );
  if (!rows.length) {
    wrap.innerHTML = '<div class="empty-mini">暂无模拟交易会话，请在上方配置并启动。</div>';
    updatePaperBatchButtons();
    return;
  }
  const allSelected = rows.every((item) => state.paper.selected.has(item.id));
  const body = rows
    .map((item) => {
      const sessionId = escapeHtml(item.id);
      const checked = state.paper.selected.has(item.id) ? 'checked' : '';
      const actions = [
        `<button class="btn small ghost" type="button" data-session-id="${sessionId}" data-session-action="view" data-session-status="${escapeHtml(item.status)}">查看</button>`,
      ];
      if (item.status === 'running') {
        actions.push(
          `<button class="btn small ghost" type="button" data-session-id="${sessionId}" data-session-action="pause">暂停</button>`
        );
      }
      if (item.status === 'paused') {
        actions.push(
          `<button class="btn small ghost" type="button" data-session-id="${sessionId}" data-session-action="resume">继续</button>`
        );
      }
      if (['running', 'paused'].includes(item.status)) {
        actions.push(
          `<button class="btn small ghost" type="button" data-session-id="${sessionId}" data-session-action="stop">停止</button>`
        );
      }
      if (!PAPER_ACTIVE_STATUSES.has(item.status)) {
        actions.push(
          `<button class="btn small ghost" type="button" data-session-id="${sessionId}" data-session-action="delete">删除</button>`
        );
      }
      const progress = item.progress || {};
      return `<tr>
        <td class="check"><input type="checkbox" data-check-session="${sessionId}" ${checked} aria-label="选择会话 ${sessionId}"></td>
        <td><strong>${sessionId}</strong></td>
        <td>${item.mode === 'live' ? '实时行情' : '日线回放'}</td>
        <td><span class="task-badge ${escapeHtml(item.status)}">${escapeHtml(
          PAPER_STATUS_TEXT[item.status] || item.status
        )}</span></td>
        <td>${escapeHtml(progress.current_date || '—')}</td>
        <td class="num">${fmtPct(item.total_return)}</td>
        <td>${escapeHtml(item.updated_at || '—')}</td>
        <td>${actions.join(' ')}</td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table class="paper-history-table">
    <thead><tr><th class="check"><input type="checkbox" id="paperSelectAll" ${allSelected ? 'checked' : ''} aria-label="全选会话"></th><th>会话</th><th>模式</th><th>状态</th><th>当前日期</th><th>收益率</th><th>更新时间</th><th>操作</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
  updatePaperBatchButtons();
}

function renderPaperSession(session) {
  if (!session) return;
  state.paper.session = session;
  const status = session.status || 'pending';
  const badge = $('paperStatusBadge');
  badge.textContent = PAPER_STATUS_TEXT[status] || status;
  badge.className = `task-badge ${status}`;

  const progress = session.progress || {};
  const modeLabel = session.mode === 'live' ? '实时行情' : '日线回放';
  const percent = Number(progress.percent || 0);
  const pieces = [modeLabel, PAPER_STATUS_TEXT[status] || status];
  if (progress.current_date) pieces.push(`当前：${progress.current_date}`);
  if (session.mode === 'replay' && progress.total_days) {
    pieces.push(`${progress.done_days || 0}/${progress.total_days} 个交易日`);
  }
  if (session.error) pieces.push(`错误：${session.error}`);
  $('paperStatusMessage').textContent = pieces.join(' · ');
  $('paperProgress').style.width = `${Math.round(percent * 100)}%`;

  renderPaperMetrics(session);
  renderPaperPositions(session);
  renderPaperTrades(session);
  const filter = ($('paperQuoteFilter')?.value || '').trim();
  const quoteSignature = `${session.id}|${session.quotes_updated_at || ''}|${filter}`;
  if (quoteSignature !== state.paper.quoteSignature) {
    renderPaperQuotes(session);
    state.paper.quoteSignature = quoteSignature;
  }

  const logs = session.logs || [];
  const consoleEl = $('paperConsole');
  consoleEl.textContent = logs.join('\n');
  consoleEl.scrollTop = consoleEl.scrollHeight;

  $('paperPauseBtn').disabled = status !== 'running';
  $('paperResumeBtn').disabled = status !== 'paused';
  $('paperStopBtn').disabled = !['running', 'paused'].includes(status);

  window.requestAnimationFrame(() => drawPaperChart(session));
}

function renderPaperMetrics(session) {
  const account = session.account || {};
  const defs = [
    ['总资产', fmtMoney(account.total_value || 0), ''],
    ['现金', fmtMoney(account.cash || 0), ''],
    ['持仓市值', fmtMoney(account.market_value || 0), ''],
    ['总收益率', fmtPct(account.total_return || 0), Number(account.total_return) >= 0 ? 'positive' : 'negative'],
    ['最大回撤', fmtPct(account.drawdown || 0), Number(account.drawdown) < 0 ? 'negative' : ''],
    ['成交笔数', fmtNumber(account.trade_count || 0, 0), ''],
  ];
  $('paperMetricGrid').innerHTML = defs
    .map(
      ([label, value, cls]) => `<div class="metric">
        <div class="label">${escapeHtml(label)}</div>
        <div class="value ${cls}">${escapeHtml(value)}</div>
      </div>`
    )
    .join('');
  const progress = session.progress || {};
  $('paperAccountMeta').textContent = [
    `初始资金 ${fmtMoney(account.initial_capital || 0)}`,
    `持仓 ${account.position_count || 0} 只`,
    `当前 ${progress.current_date || '—'}`,
    `更新于 ${session.updated_at || '—'}`,
  ].join(' · ');
}

function renderPaperPositions(session) {
  const wrap = $('paperPositionsWrap');
  const positions = session.positions || [];
  $('paperPositionSummary').textContent = positions.length
    ? `共 ${positions.length} 只`
    : '当前空仓';
  if (!positions.length) {
    wrap.innerHTML = '<div class="empty-mini">当前没有持仓。</div>';
    return;
  }
  const body = positions
    .map((item) => {
      const pnl = Number(item.unrealized_pnl || 0);
      return `<tr>
        <td><strong>${escapeHtml(item.symbol)}</strong></td>
        <td class="num">${fmtNumber(item.quantity, 0)}</td>
        <td class="num">${fmtNumber(item.available, 0)}</td>
        <td class="num">${fmtNumber(item.avg_price, 3)}</td>
        <td class="num">${fmtNumber(item.last_price, 3)}</td>
        <td class="num">${fmtNumber(item.market_value, 2)}</td>
        <td class="num ${pnl >= 0 ? 'positive' : 'negative'}">${fmtNumber(pnl, 2)}</td>
        <td class="num ${pnl >= 0 ? 'positive' : 'negative'}">${fmtPct(item.pnl_pct)}</td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>代码</th><th>数量</th><th>可卖</th><th>成本价</th><th>现价</th><th>市值</th><th>浮动盈亏</th><th>盈亏率</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function renderPaperQuotes(session) {
  const wrap = $('paperQuotesWrap');
  const summary = $('paperQuoteSummary');
  if (!wrap || !summary) return;
  const quotes = session.quotes || [];
  if (session.mode !== 'live') {
    summary.textContent = '仅实时行情模式拉取实时报价';
    wrap.innerHTML = '<div class="empty-mini">日线回放模式不拉取实时行情。</div>';
    return;
  }
  if (!quotes.length) {
    const active = ['running', 'pending'].includes(session.status);
    summary.textContent = active ? '等待首轮实时报价…' : '会话未运行，暂无实时报价';
    wrap.innerHTML = active
      ? '<div class="empty-mini">正在拉取标的报价，请稍候。</div>'
      : '<div class="empty-mini">继续或启动会话后将拉取实时报价。</div>';
    return;
  }

  const filter = ($('paperQuoteFilter')?.value || '').trim().toLowerCase();
  const rows = filter
    ? quotes.filter((item) => String(item.symbol || '').toLowerCase().includes(filter))
    : quotes;
  const liveCount = quotes.filter((item) => item.source === 'live').length;
  const fallbackCount = quotes.length - liveCount;
  summary.textContent = `共 ${quotes.length} 个标的 · 实时 ${liveCount} · 日线回退 ${fallbackCount} · 更新 ${
    session.quotes_updated_at || '—'
  }`;

  if (!rows.length) {
    wrap.innerHTML = '<div class="empty-mini">没有匹配的代码。</div>';
    return;
  }

  const body = rows
    .map((item) => {
      const pct = Number(item.change_pct);
      const hasPct = item.change_pct !== null && item.change_pct !== undefined && Number.isFinite(pct);
      const changeCls = hasPct ? (pct > 0 ? 'quote-up' : pct < 0 ? 'quote-down' : '') : '';
      const isLive = item.source === 'live';
      return `<tr>
        <td><strong>${escapeHtml(item.symbol)}</strong></td>
        <td class="num">${fmtNumber(item.price, 3)}</td>
        <td class="num ${changeCls}">${hasPct ? fmtPct(pct) : '—'}</td>
        <td class="num ${changeCls}">${
          item.change !== null && item.change !== undefined ? fmtNumber(item.change, 3) : '—'
        }</td>
        <td class="num">${fmtNumber(item.open, 3)}</td>
        <td class="num">${fmtNumber(item.high, 3)}</td>
        <td class="num">${fmtNumber(item.low, 3)}</td>
        <td class="num">${fmtNumber(item.volume, 0)}</td>
        <td class="num">${fmtNumber(item.amount, 0)}</td>
        <td>${escapeHtml(item.time || '—')}</td>
        <td><span class="task-badge ${isLive ? 'running' : 'paused'}">${
          isLive ? '实时' : '日线'
        }</span></td>
      </tr>`;
    })
    .join('');

  wrap.innerHTML = `<table>
    <thead><tr><th>代码</th><th>最新价</th><th>涨跌幅</th><th>涨跌额</th><th>今开</th><th>最高</th><th>最低</th><th>成交量</th><th>成交额</th><th>时间</th><th>来源</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function renderPaperTrades(session) {
  const wrap = $('paperTradesWrap');
  const trades = (session.trades || []).slice(-200).reverse();
  $('paperTradeSummary').textContent = (session.trades || []).length
    ? `共 ${(session.trades || []).length} 笔，展示最近 ${trades.length} 笔`
    : '暂无成交';
  if (!trades.length) {
    wrap.innerHTML = '<div class="empty-mini">本次会话还没有成交。</div>';
    return;
  }
  const body = trades
    .map((trade) => {
      const isBuy = trade.side === 'buy';
      return `<tr>
        <td>${escapeHtml(trade.datetime)}</td>
        <td>${escapeHtml(trade.symbol)}</td>
        <td><span class="side ${isBuy ? 'buy' : 'sell'}">${isBuy ? '买入' : '卖出'}</span></td>
        <td class="num">${fmtNumber(trade.quantity, 0)}</td>
        <td class="num">${fmtNumber(trade.price, 3)}</td>
        <td class="num">${fmtNumber(trade.amount, 2)}</td>
        <td class="num">${fmtNumber(trade.cost, 2)}</td>
      </tr>`;
    })
    .join('');
  wrap.innerHTML = `<table>
    <thead><tr><th>时间</th><th>标的</th><th>方向</th><th>数量</th><th>价格</th><th>金额</th><th>费用</th></tr></thead>
    <tbody>${body}</tbody>
  </table>`;
}

function drawPaperChart(session) {
  const canvas = $('paperEquityChart');
  if (!canvas) return;
  // 先恢复自适应宽度，renderChart 才能按当前容器宽度计算坐标
  canvas.style.width = '100%';
  drawLineChart(canvas, (session && session.equity) || [], {
    color: '#2563eb',
    fillColor: 'rgba(37, 99, 235, 0.12)',
    baseline: 1,
    kind: 'equity',
  });
}

/* ------------------------------------------------------------------ 图表 */
const chartStore = new WeakMap();
const CHART_FONT = '11px -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif';

function drawReportCharts(result) {
  if (!result) return;
  const benchmarks = result.benchmarks || {};
  const benchColors = { '000300.SH': '#f59e0b', '000016.SH': '#10b981' };
  const benchLabels = { '000300.SH': '沪深300', '000016.SH': '上证50' };
  const seriesOf = (key) =>
    Object.keys(benchmarks).map((symbol) => ({
      label: benchLabels[symbol] || symbol,
      color: benchColors[symbol] || '#94a3b8',
      points: (benchmarks[symbol] && benchmarks[symbol][key]) || [],
    }));
  const toReturn = (points) =>
    (points || []).map((point) => ({ ...point, value: Number(point.value) - 1 }));
  drawLineChart($('equityChart'), result.equity || [], {
    color: '#2563eb',
    fillColor: 'rgba(37, 99, 235, 0.12)',
    baseline: 1,
    kind: 'equity',
    series: seriesOf('equity'),
  });
  drawLineChart($('returnChart'), toReturn(result.equity), {
    color: '#0f766e',
    fillColor: 'rgba(15, 118, 110, 0.10)',
    baseline: 0,
    kind: 'return',
    series: Object.keys(benchmarks).map((symbol) => ({
      label: benchLabels[symbol] || symbol,
      color: benchColors[symbol] || '#94a3b8',
      points: toReturn(benchmarks[symbol] && benchmarks[symbol].equity),
    })),
  });
  drawLineChart($('drawdownChart'), result.drawdown || [], {
    color: '#dc2626',
    fillColor: 'rgba(220, 38, 38, 0.12)',
    baseline: 0,
    kind: 'drawdown',
    series: seriesOf('drawdown'),
  });
}

function drawLineChart(canvas, points, options) {
  if (!canvas) return;
  let chart = chartStore.get(canvas);
  if (!chart) {
    chart = { points: [], options: {}, hover: null, geom: null, bound: false };
    chartStore.set(canvas, chart);
    bindChartEvents(canvas, chart);
  }
  chart.points = points || [];
  chart.options = options || {};
  chart.hover = null;
  renderChart(canvas);
}

function bindChartEvents(canvas, chart) {
  if (chart.bound) return;
  chart.bound = true;
  canvas.addEventListener('mousemove', (event) => {
    const current = chartStore.get(canvas);
    if (!current || !current.geom || !current.points.length) return;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const ratio = (x - current.geom.left) / Math.max(current.geom.plotW, 1);
    const index = Math.max(
      0,
      Math.min(current.points.length - 1, Math.round(ratio * (current.points.length - 1)))
    );
    if (current.hover !== index) {
      current.hover = index;
      renderChart(canvas);
    }
  });
  canvas.addEventListener('mouseleave', () => {
    const current = chartStore.get(canvas);
    if (current && current.hover !== null) {
      current.hover = null;
      renderChart(canvas);
    }
  });
}

function chartValueLabel(value, kind) {
  if (kind === 'drawdown' || kind === 'return') return `${(Number(value) * 100).toFixed(2)}%`;
  return Number(value).toFixed(4);
}

function chartAxisLabel(value, kind) {
  if (kind === 'drawdown' || kind === 'return') return `${(Number(value) * 100).toFixed(1)}%`;
  const abs = Math.abs(Number(value));
  return Number(value).toFixed(abs >= 10 ? 1 : 3);
}

function renderChart(canvas) {
  const chart = chartStore.get(canvas);
  if (!chart) return;
  const points = chart.points || [];
  const options = chart.options || {};
  // 尺寸取自 data-* 固定值；canvas.width/height 会被 dpr 放大，不能回读
  const width = Number(canvas.dataset.chartWidth) ||
    Math.max(canvas.clientWidth || canvas.parentElement.clientWidth || 560, 280);
  const height = Number(canvas.dataset.chartHeight) || 200;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;

  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, width, height);
  ctx.font = CHART_FONT;

  if (!points.length) {
    chart.geom = null;
    ctx.fillStyle = '#94a3b8';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText('暂无数据', width / 2, height / 2);
    return;
  }

  const pad = { left: 58, right: 16, top: 18, bottom: 30 };
  const plotW = Math.max(width - pad.left - pad.right, 10);
  const plotH = Math.max(height - pad.top - pad.bottom, 10);
  const values = points.map((point) => Number(point.value));
  const extras = (options.series || []).filter(
    (item) => item && Array.isArray(item.points) && item.points.length
  );
  const allValues = values.slice();
  extras.forEach((item) => {
    item.points.forEach((point) => allValues.push(Number(point.value)));
  });
  const baseline = Number(options.baseline ?? values[0]);
  let min = Math.min(...allValues, baseline);
  let max = Math.max(...allValues, baseline);
  if (!Number.isFinite(min) || !Number.isFinite(max) || max - min < 1e-9) {
    const delta = Math.abs(max) * 0.01 || 0.01;
    min -= delta;
    max += delta;
  }
  const margin = (max - min) * 0.08;
  min -= margin;
  max += margin;

  const xFor = (index) =>
    points.length === 1
      ? pad.left + plotW / 2
      : pad.left + (index / (points.length - 1)) * plotW;
  const yFor = (value) => pad.top + ((max - value) / (max - min)) * plotH;
  chart.geom = { left: pad.left, plotW, top: pad.top, plotH };

  // 横向网格与 Y 轴刻度
  ctx.textAlign = 'right';
  ctx.textBaseline = 'middle';
  for (let step = 0; step <= 4; step += 1) {
    const value = max - ((max - min) * step) / 4;
    const y = yFor(value);
    ctx.beginPath();
    ctx.strokeStyle = '#eef2f8';
    ctx.lineWidth = 1;
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();
    ctx.fillStyle = '#94a3b8';
    ctx.fillText(chartAxisLabel(value, options.kind), pad.left - 8, y);
  }

  // 基线（净值 1.0 / 回撤 0）
  if (baseline >= min && baseline <= max) {
    const baselineY = yFor(baseline);
    ctx.beginPath();
    ctx.setLineDash([5, 4]);
    ctx.strokeStyle = '#cbd5e1';
    ctx.lineWidth = 1;
    ctx.moveTo(pad.left, baselineY);
    ctx.lineTo(pad.left + plotW, baselineY);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // 面积填充
  if (options.fillColor) {
    const baseY = yFor(Math.min(Math.max(baseline, min), max));
    ctx.beginPath();
    ctx.moveTo(xFor(0), baseY);
    points.forEach((point, index) => ctx.lineTo(xFor(index), yFor(Number(point.value))));
    ctx.lineTo(xFor(points.length - 1), baseY);
    ctx.closePath();
    ctx.fillStyle = options.fillColor;
    ctx.fill();
  }

  // 曲线
  ctx.beginPath();
  points.forEach((point, index) => {
    const x = xFor(index);
    const y = yFor(Number(point.value));
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = options.color || '#2563eb';
  ctx.lineWidth = 1.8;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.stroke();

  // 对比基准曲线（虚线）
  extras.forEach((item) => {
    ctx.beginPath();
    item.points.forEach((point, index) => {
      const x = xFor(index);
      const y = yFor(Number(point.value));
      if (index === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = item.color || '#94a3b8';
    ctx.lineWidth = 1.1;
    ctx.setLineDash([4, 3]);
    ctx.stroke();
    ctx.setLineDash([]);
  });

  // X 轴日期
  const labelIndices = Array.from(
    new Set([
      0,
      Math.floor((points.length - 1) / 3),
      Math.floor(((points.length - 1) * 2) / 3),
      points.length - 1,
    ])
  );
  ctx.fillStyle = '#94a3b8';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  labelIndices.forEach((index) => {
    const date = String(points[index].date || '');
    ctx.fillText(date.length >= 10 ? date.slice(5) : date, xFor(index), pad.top + plotH + 8);
  });

  // 图例（策略 + 对比基准）
  if (extras.length) {
    let legendX = pad.left + 8;
    const legendY = pad.top + 7;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.font = CHART_FONT;
    extras.forEach((item) => {
      ctx.beginPath();
      ctx.setLineDash([4, 3]);
      ctx.strokeStyle = item.color || '#94a3b8';
      ctx.lineWidth = 1.3;
      ctx.moveTo(legendX, legendY);
      ctx.lineTo(legendX + 14, legendY);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = '#64748b';
      ctx.fillText(item.label, legendX + 18, legendY);
      legendX += 18 + ctx.measureText(item.label).width + 14;
    });
  }

  // 鼠标悬浮提示
  if (chart.hover !== null && points[chart.hover]) {
    const index = Math.min(chart.hover, points.length - 1);
    const point = points[index];
    const x = xFor(index);
    const y = yFor(Number(point.value));
    ctx.beginPath();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = '#94a3b8';
    ctx.lineWidth = 1;
    ctx.moveTo(x, pad.top);
    ctx.lineTo(x, pad.top + plotH);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.fillStyle = '#fff';
    ctx.strokeStyle = options.color || '#2563eb';
    ctx.lineWidth = 2;
    ctx.arc(x, y, 4, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    const text = `${point.date}   ${chartValueLabel(point.value, options.kind)}`;
    ctx.font = CHART_FONT;
    const textWidth = ctx.measureText(text).width;
    const boxW = textWidth + 20;
    const boxH = 24;
    let boxX = x + 12;
    if (boxX + boxW > width - 4) boxX = x - boxW - 12;
    const boxY = Math.min(Math.max(y - boxH - 10, 4), height - boxH - 4);
    roundedRect(ctx, boxX, boxY, boxW, boxH, 6);
    ctx.fillStyle = 'rgba(15, 23, 42, 0.92)';
    ctx.fill();
    ctx.fillStyle = '#fff';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, boxX + 10, boxY + boxH / 2);
  }
}

function roundedRect(ctx, x, y, width, height, radius) {
  const r = Math.min(radius, width / 2, height / 2);
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.lineTo(x + width - r, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + r);
  ctx.lineTo(x + width, y + height - r);
  ctx.quadraticCurveTo(x + width, y + height, x + width - r, y + height);
  ctx.lineTo(x + r, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - r);
  ctx.lineTo(x, y + r);
  ctx.quadraticCurveTo(x, y, x + r, y);
  ctx.closePath();
}

/* ------------------------------------------------------------------ 任务面板 */
function bindTaskDock() {
  const tabs = document.querySelectorAll('.task-dock-tab');
  tabs.forEach(tab => {
    tab.addEventListener('click', () => activateDockTab(tab.dataset.task));
  });
  const dock = $('taskDock');
  if (dock) {
    // 让 body 的底部留白跟随 dock 实际高度，收起后不再保留大片空白
    const syncDockSpace = () => {
      document.documentElement.style.setProperty('--dock-space', `${dock.offsetHeight + 8}px`);
    };
    syncDockSpace();
    if (window.ResizeObserver) new ResizeObserver(syncDockSpace).observe(dock);
  }
  const closeBtn = $('taskDockClose');
  if (closeBtn) closeBtn.addEventListener('click', () => {
    if (!dock) return;
    // 折叠：把 dock 收起成只有标题栏；再次点击展开（展开后与改动前一致，完整显示日志）
    setDockCollapsed(!dock.classList.contains('collapsed'));
  });
}

/* 任务面板折叠状态：收起时只留标题栏，展开时显示进度与完整日志 */
function setDockCollapsed(collapsed) {
  const dock = $('taskDock');
  const closeBtn = $('taskDockClose');
  if (!dock) return;
  dock.classList.toggle('collapsed', collapsed);
  if (closeBtn) {
    closeBtn.textContent = collapsed ? '▴' : '×';
    closeBtn.title = collapsed ? '展开任务面板' : '收起任务面板';
  }
}

function activateDockTab(key) {
  // tab 按钮
  document.querySelectorAll('.task-dock-tab').forEach(t => {
    t.classList.toggle('active', t.dataset.task === key);
  });
  // 任务卡片（把 dock 内所有 body 隐藏，只显示对应的）
  const bodies = document.querySelectorAll('.task-dock-body');
  bodies.forEach(b => {
    b.classList.toggle('hidden', b.id !== `${key}TaskCard`);
  });
}

/* ------------------------------------------------------------------ 快速选股 */
function fillSelectStrategy() {
  const select = $('selectStrategy');
  if (!select || !state.strategies) return;
  select.innerHTML = state.strategies
    .map((item) => `<option value="${escapeHtml(item.name)}">${escapeHtml(item.label)}</option>`)
    .join('');
  const preferred = (state.defaultConfig && state.defaultConfig.strategy) || 'momentum';
  if (Array.from(select.options).some((opt) => opt.value === preferred)) {
    select.value = preferred;
  }
  renderStrategyParams(select.value, {}, 'selectParamsWrap');
  // selectMembership 由 renderMembershipFiles 统一渲染（带 kind emoji 前缀），这里不重复
}

function applySelectUniverseMode() {
  const mode = $('selectUniverseMode').value;
  // static → 显示自定义文本框，其余都显示成分文件下拉
  const isStatic = mode === 'static';
  $('selectUniverseIndexWrap').classList.toggle('hidden', isStatic);
  $('selectUniverseStaticWrap').classList.toggle('hidden', !isStatic);
}

function populateSelectFromConfig(config) {
  if (!config) return;
  state.selectSourceConfig = config;
  const strategy = config.strategy || 'momentum';
  setValue('selectStrategy', strategy);
  renderStrategyParams(strategy, config.strategy_params || {}, 'selectParamsWrap');

  const data = config.data || {};
  setValue('selectSource', data.source || 'xueqiu');
  setValue('selectAdjust', data.adjust || 'qfq');

  // 股票池：优先用 membership_file（龙头池/指数池/板块池都走这个），否则用静态 universe
  const mf = config.membership_file || '';
  const select = $('selectMembership');
  if (mf && select) {
    // 兼容相对路径/绝对路径/只给文件名的三种写法
    const item = (state.membershipFiles || []).find(
      (entry) => entry.path === mf || mf.endsWith(entry.name)
    );
    if (item) {
      // kind: index / leader / board / static / custom → 对应 selectUniverseMode value
      $('selectUniverseMode').value = item.kind || 'index';
      select.value = item.path;
    } else {
      // 没找到对应 membership 文件，退回静态列表
      $('selectUniverseMode').value = 'static';
      $('selectUniverseText').value = (config.universe || []).join('\n');
    }
  } else {
    $('selectUniverseMode').value = 'static';
    $('selectUniverseText').value = (config.universe || []).join('\n');
  }
  applySelectUniverseMode();

  // 选股基准日 = 回测 end_date
  setValue('selectEndDate', config.end_date || todayString());
  setValue('selectWarmup', config.warmup_days ?? 400);
}

async function handleSelectForm(event) {
  event.preventDefault();
  const submitBtn = $('selectSubmit');
  submitBtn.disabled = true;
  const origText = submitBtn.textContent;
  submitBtn.textContent = '选股中…';
  try {
    const strategyName = valueOf('selectStrategy');
    const strategyParams = collectStrategyParams('selectParamsWrap');
    const endDate = valueOf('selectEndDate');
    const warmupDays = parseInt(valueOf('selectWarmup') || '400', 10);
    const source = valueOf('selectSource');
    const adjust = valueOf('selectAdjust');
    const holdingsText = valueOf('selectHoldings');

    // 股票池：除了 static 文本框模式，其余（index/leader/board/custom）都走 membership 文件
    let universe = [];
    const universeMode = valueOf('selectUniverseMode');
    let membershipFile = '';
    if (universeMode === 'static') {
      const raw = valueOf('selectUniverseText');
      universe = raw.split(/[\n,;\s]+/).filter((s) => s.trim());
    } else {
      membershipFile = valueOf('selectMembership');
      if (membershipFile) {
        const detail = await api(`/api/membership-detail?file=${encodeURIComponent(membershipFile)}`);
        // 用 latest_symbols（最新一期成分），没有则回退所有 union_symbols
        universe = (detail && (detail.latest_symbols || detail.symbols)) || [];
      }
    }

    const payload = {
      strategy: strategyName,
      strategy_params: strategyParams,
      end_date: endDate || undefined,
      warmup_days: warmupDays,
      membership_file: membershipFile || undefined,
      universe: universe.length ? universe : undefined,
      holdings: holdingsText
        ? holdingsText.split(/[\n,;\s]+/).filter((s) => s.trim())
        : [],
      data: {
        source,
        adjust,
        cache_dir: 'data_cache',
      },
    };

    const result = await api('/api/select-tickers', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    renderSelectResult(result);
    $('selectResultCard').hidden = false;
    toast('选股完成', 'success');
  } catch (error) {
    toast(error.message || '选股失败', 'error');
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = origText;
  }
}

function renderSelectResult(result) {
  const body = $('selectResultBody');
  if (!body) return;

  const marketBadge = $('selectMarketBadge');
  if (result.market_ok) {
    marketBadge.textContent = '🟢 大盘风控通过';
    marketBadge.className = 'pill success';
  } else {
    marketBadge.textContent = '🔴 大盘风控未通过';
    marketBadge.className = 'pill danger';
  }

  const trades = result.trades || [];
  const buys = trades.filter((t) => t.side === 'buy');
  const sells = trades.filter((t) => t.side === 'sell');

  let html = '';
  html += `<p class="sub">信号日 <strong>${result.signal_date}</strong> → 下一交易日 <strong>${result.trade_date || '待定'}</strong></p>`;

  if (result.rationale) {
    html += `<p class="rationale">💡 ${escapeHtml(result.rationale)}</p>`;
  }

  if (buys.length || sells.length) {
    html += '<div class="table-wrap"><table class="data-table"><thead><tr><th>方向</th><th>代码</th><th>支持率</th></tr></thead><tbody>';
    for (const t of buys) {
      const sup = t.support_rate ? `（${(t.support_rate * 100).toFixed(0)}%）` : '';
      html += `<tr><td><span class="tag buy">买</span></td><td>${escapeHtml(t.symbol)}</td><td>${sup}</td></tr>`;
    }
    for (const t of sells) {
      const sup = t.support_rate ? `（${(t.support_rate * 100).toFixed(0)}%）` : '';
      html += `<tr><td><span class="tag sell">卖</span></td><td>${escapeHtml(t.symbol)}</td><td>${sup}</td></tr>`;
    }
    html += '</tbody></table></div>';
  } else {
    html += '<p class="sub" style="color:#94a3b8">无买卖建议（今日可能非调仓日或大盘风控）</p>';
  }

  if (result.targets && result.targets.length) {
    html += '<h4 style="margin-top:16px">🎯 目标持仓</h4>';
    html += '<div class="chip-row">';
    for (const sym of result.targets) {
      const score = result.scores && result.scores[sym] !== undefined
        ? ` <span class="chip-score">${Number(result.scores[sym]).toFixed(3)}</span>`
        : '';
      html += `<span class="chip">${escapeHtml(sym)}${score}</span>`;
    }
    html += '</div>';
  }

  body.innerHTML = html;
}

function collectStrategyParams(containerId) {
  const wrap = $(containerId);
  if (!wrap) return {};
  const params = {};
  wrap.querySelectorAll('[data-param]').forEach((input) => {
    const name = input.dataset.param;
    const raw = input.value;
    let value = raw;
    if (input.type === 'number') {
      value = raw === '' ? undefined : Number(raw);
    } else if (input.type === 'checkbox') {
      value = input.checked;
    } else if (input.type === 'text' || input.tagName === 'SELECT') {
      // 布尔型参数（use_index_filter 等）
      if (input.dataset.bool === 'true') {
        value = raw !== 'false' && raw !== '0' && raw !== 'no';
      }
    }
    if (value !== undefined && value !== '') {
      params[name] = value;
    }
  });
  return params;
}
