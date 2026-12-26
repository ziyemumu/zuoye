/* SlowQuery Lab 前端（原生 JS，无外部依赖） */
(function () {
  'use strict';

  var STORE_KEY = 'slowquery-lab-v1';

  var DEMO_PLAN = {
    indexes: [
      { table: 'orders', cols: ['customer_id'] },
      { table: 'orders', cols: ['status', 'created_at'] },
      { table: 'orders', cols: ['region', 'status', 'created_at'] },
      { table: 'orders', cols: ['created_at', 'status'] },
      { table: 'audit_logs', cols: ['order_id', 'created_at'] },
      { table: 'order_items', cols: ['product_id', 'order_id'] },
      { table: 'order_items', cols: ['order_id'] }
    ],
    rewrites: ['Q03', 'Q06']
  };

  var TABS = {
    diagnose: { title: '慢查询诊断', sub: '读懂执行计划，判断每个慢查询的根因' },
    plan: { title: '索引方案与仿真', sub: '在索引数量、存储与写放大之间做取舍，并用真实引擎验证' },
    review: { title: 'RAG 变更评审', sub: '检索企业规范与事故复盘，逐条确认风险后生成变更单' },
    kb: { title: '知识库', sub: '企业规范、事故复盘与表台账（评审智能体的检索源）' }
  };

  var SEV_LABEL = { blocking: '阻断', warn: '警告', info: '提示' };
  var SEV_CLASS = { blocking: 'pill-blocking', warn: 'pill-warn', info: 'pill-info' };
  var SPIN = '<span class="spinner" aria-hidden="true"></span>';

  var meta = { overview: null, kb: null };
  var ui = {
    builderTable: 'orders',
    builderCols: [],
    simPending: false,
    reviewPending: false,
    diagPending: false,
    ackErrors: {},
    kbQuery: '',
    bootError: null
  };

  var toastTimer = null;

  /* ------------------------------------------------------------------ *
   *  基础工具
   * ------------------------------------------------------------------ */
  function $(sel, root) { return (root || document).querySelector(sel); }

  function esc(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function mdLite(text) {
    return esc(text)
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`\n]+)`/g, '<code>$1</code>');
  }

  function fmtMs(n) {
    if (n === null || n === undefined || isNaN(Number(n))) return '—';
    return Number(n).toFixed(1) + ' ms';
  }

  function fmtRows(n) {
    var v = Number(n) || 0;
    return v >= 10000 ? (Math.round(v / 1000) / 10) + ' 万' : v.toLocaleString('zh-CN');
  }

  function fmtTime(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleString('zh-CN', { hour12: false });
  }

  function pct(v, max) {
    if (!max) return 0;
    return Math.min(100, Math.max(0, (Number(v) / Number(max)) * 100));
  }

  function priorityPill(p) {
    return '<span class="pill ' + (p === 'P1' ? 'pill-p1' : 'pill-p2') + '">' + esc(p) + '</span>';
  }

  function showToast(message, kind) {
    var el = $('#toast');
    if (!el) return;
    el.textContent = message;
    el.className = 'toast show ' + (kind || 'info');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.className = 'toast ' + (kind || 'info');
    }, 3600);
  }

  function api(path, body) {
    var opts = { method: body === undefined ? 'GET' : 'POST', headers: {} };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) {
          throw new Error('服务端返回了非 JSON 响应（HTTP ' + res.status + '）');
        }
        if (!res.ok || !data || data.ok !== true) {
          throw new Error((data && data.error) || ('请求失败（HTTP ' + res.status + '）'));
        }
        return data.data;
      });
    }, function () {
      throw new Error('无法连接本地服务，请确认 app.py 仍在运行');
    });
  }

  /* ------------------------------------------------------------------ *
   *  状态与持久化
   * ------------------------------------------------------------------ */
  function defaultState() {
    return {
      tab: 'diagnose',
      selectedTicket: null,
      diagSel: {},
      diagNotes: {},
      diagResults: {},
      plan: { indexes: [], rewrites: [] },
      sim: null,
      simKey: null,
      review: null,
      reviewKey: null,
      acks: {},
      confirmedKey: null,
      confirmedAt: null
    };
  }

  var state = defaultState();

  function loadState() {
    try {
      var raw = localStorage.getItem(STORE_KEY);
      if (!raw) return;
      var parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return;
      state = Object.assign(defaultState(), parsed);
      if (!state.plan || !Array.isArray(state.plan.indexes) || !Array.isArray(state.plan.rewrites)) {
        state.plan = { indexes: [], rewrites: [] };
      }
      state.plan.indexes = state.plan.indexes
        .filter(function (ix) { return ix && typeof ix.table === 'string' && Array.isArray(ix.cols); })
        .map(function (ix) { return { table: ix.table, cols: ix.cols.map(String).slice(0, 4) }; });
      state.plan.rewrites = state.plan.rewrites.filter(function (r) { return typeof r === 'string'; });
      if (!TABS[state.tab]) state.tab = 'diagnose';
      ['diagSel', 'diagNotes', 'diagResults', 'acks'].forEach(function (k) {
        if (!state[k] || typeof state[k] !== 'object' || Array.isArray(state[k])) state[k] = {};
      });
    } catch (e) {
      state = defaultState();
    }
  }

  function save() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify(state)); } catch (e) { /* ignore quota */ }
  }

  function planKey() {
    return JSON.stringify({
      i: state.plan.indexes.map(function (ix) { return { t: ix.table, c: ix.cols }; }),
      r: state.plan.rewrites.slice().sort()
    });
  }

  function sanitizePlan() {
    var ov = meta.overview;
    if (!ov) return;
    var tableMap = {};
    ov.tables.forEach(function (t) {
      tableMap[t.name] = {};
      t.columns.forEach(function (c) { tableMap[t.name][c.name] = true; });
    });
    state.plan.indexes = state.plan.indexes
      .filter(function (ix) {
        return tableMap[ix.table] && ix.cols.length && ix.cols.every(function (c) { return tableMap[ix.table][c]; });
      })
      .map(function (ix) { return { table: ix.table, cols: ix.cols.slice(0, 4) }; });
    var rwIds = {};
    ov.tickets.forEach(function (t) { if (t.rewrite) rwIds[t.id] = true; });
    state.plan.rewrites = state.plan.rewrites.filter(function (id) { return rwIds[id]; });
    if (!tableMap[ui.builderTable]) ui.builderTable = ov.tables[0].name;
    ui.builderCols = ui.builderCols.filter(function (c) {
      var t = ov.tables.filter(function (x) { return x.name === ui.builderTable; })[0];
      return t && t.columns.some(function (col) { return col.name === c; });
    });
  }

  /* ------------------------------------------------------------------ *
   *  启动与整体渲染
   * ------------------------------------------------------------------ */
  function bindNav() {
    var nav = $('#nav');
    nav.addEventListener('click', function (e) {
      var btn = e.target.closest('.nav-item');
      if (!btn) return;
      switchTab(btn.getAttribute('data-tab'));
    });
  }

  function switchTab(tab) {
    if (!TABS[tab]) return;
    state.tab = tab;
    save();
    renderShell();
    renderView();
    window.scrollTo(0, 0);
  }

  function renderShell() {
    var navItems = document.querySelectorAll('.nav-item');
    for (var i = 0; i < navItems.length; i++) {
      var on = navItems[i].getAttribute('data-tab') === state.tab;
      navItems[i].classList.toggle('active', on);
      navItems[i].setAttribute('aria-selected', on ? 'true' : 'false');
    }
    var tab = TABS[state.tab];
    $('#topTitle').textContent = tab.title;
    $('#topSub').textContent = tab.sub;
    if (!meta.overview) return;

    var llm = meta.overview.llm || { configured: false, mode: 'rules', mode_label: '规则引擎 + 检索', model: null };
    var modeChip = llm.configured
      ? '<span class="mode-chip" title="' + esc(llm.mode_label) + '"><span class="mode-dot"></span>大模型评审 · ' + esc(llm.model || 'LLM') + '</span>'
      : '<span class="mode-chip rules" title="' + esc(llm.mode_label) + '"><span class="mode-dot rules"></span>规则引擎 + 检索</span>';
    $('#topRight').innerHTML = modeChip + '<span class="meta-chip">' + esc(meta.overview.company) + '</span>';

    var kb = meta.kb;
    $('#sideFoot').innerHTML =
      '<div class="side-card"><b>' + (llm.configured ? '评审模式：大模型 + 检索' : '评审模式：规则 + 检索') + '</b>' +
      (llm.configured ? '模型 ' + esc(llm.model) + ' 补充评审，硬约束由规则层兜底。' : '未配置 LLM_API_KEY，自动降级；配置后启用大模型补充评审。') +
      '</div>' +
      '<div class="side-card"><b>知识库 ' + (kb ? kb.chunk_count : '—') + ' 个切片</b>' + (kb ? esc(kb.retriever) : '') + '</div>' +
      '<div class="side-card"><b>数据：本地 SQLite 实时生成</b>orders 4 万 · order_items 12 万 · audit_logs 8 万（教学数据集，非生产数据）</div>';
  }

  function renderView(opts) {
    opts = opts || {};
    var view = $('#view');
    if (!meta.overview) return;
    var y = window.scrollY;
    try {
      if (state.tab === 'diagnose') view.innerHTML = renderDiagnose();
      else if (state.tab === 'plan') view.innerHTML = renderPlan();
      else if (state.tab === 'review') view.innerHTML = renderReview();
      else view.innerHTML = renderKB();
      if (state.tab === 'kb') refreshKBList();
    } catch (err) {
      view.innerHTML = '<div class="callout bad">页面渲染失败：' + esc(err && err.message ? err.message : err) + '</div>';
    }
    if (opts.keepScroll) window.scrollTo(0, y);
  }

  function renderBootError() {
    var view = $('#view');
    view.innerHTML = '<div class="empty" style="margin-top:40px">' +
      '<h3>加载企业场景失败</h3>' +
      '<p>' + esc(ui.bootError || '未知错误') + '</p>' +
      '<p class="muted">请确认 app.py 正在运行，然后重试。</p>' +
      '<button type="button" class="btn btn-primary" id="retryBoot">重新加载</button>' +
      '</div>';
  }

  function bootstrapData() {
    var view = $('#view');
    if (view) view.innerHTML = '<div class="boot">' + SPIN + '正在加载企业场景数据与知识库…</div>';
    return Promise.all([api('/api/overview'), api('/api/kb')]).then(function (res) {
      meta.overview = res[0];
      meta.kb = res[1];
      if (!state.selectedTicket || !meta.overview.tickets.some(function (t) { return t.id === state.selectedTicket; })) {
        state.selectedTicket = meta.overview.tickets[0].id;
      }
      sanitizePlan();
      save();
      renderShell();
      renderView();
    }, function (err) {
      ui.bootError = err && err.message ? err.message : String(err);
      renderBootError();
    });
  }

  /* ------------------------------------------------------------------ *
   *  功能一：慢查询诊断
   * ------------------------------------------------------------------ */
  function renderTicketListItem(t) {
    var r = state.diagResults[t.id];
    var selCount = (state.diagSel[t.id] || []).length;
    var scoreCls = r ? (r.score === 100 ? 'good' : (r.score > 0 ? 'part' : 'bad')) : '';
    return '<button type="button" class="ticket-item ' + (t.id === state.selectedTicket ? 'active' : '') + '" data-ticket="' + esc(t.id) + '">' +
      '<span class="ti-top"><span class="ti-id">' + esc(t.id) + '</span>' + priorityPill(t.priority) +
      (r ? '<span class="ti-score ' + scoreCls + '">' + r.score + ' 分</span>' : '') + '</span>' +
      '<span class="ti-title">' + esc(t.title) + '</span>' +
      '<span class="ti-meta"><span>基线 ' + fmtMs(t.baseline_ms) + '</span>' +
      (t.simulated ? '<span>SLA ' + t.sla_ms + ' ms</span>' : '<span class="warn">仅诊断</span>') +
      (!r && selCount ? '<span>已选 ' + selCount + ' 标签</span>' : '') +
      '</span></button>';
  }

  function renderDiagResult(res) {
    var cls = res.score === 100 ? 'good' : (res.score > 0 ? 'part' : 'bad');
    var matched = res.matched || [];
    var missed = res.missed || [];
    var wrong = res.wrong || [];
    function mini(list, kind) {
      return list.map(function (k) { return '<span class="tag-mini ' + kind + '">' + esc(k) + '</span>'; }).join('');
    }
    return '<div class="result ' + cls + '" style="margin-top:14px">' +
      '<div class="result-head"><span class="verdict-text">诊断结果：' + esc(res.verdict) + (res.correct ? ' ✓' : '') + '</span>' +
      '<span class="score-big">' + res.score + '<small>分</small></span></div>' +
      '<p>' + esc(res.explanation) + '</p>' +
      '<div class="result-tags">' +
      (matched.length ? '<div class="rt-row"><span class="rt-label">命中</span>' + mini(matched, 'ok') + '</div>' : '') +
      (missed.length ? '<div class="rt-row"><span class="rt-label">遗漏</span>' + mini(missed, 'miss') + '</div>' : '') +
      (wrong.length ? '<div class="rt-row"><span class="rt-label">误选</span>' + mini(wrong, 'wrong') + '</div>' : '') +
      '</div>' +
      '<div class="hint-line"><b>优化方向</b> · ' + esc(res.fix_hint) + '</div>' +
      (res.note ? '<div class="hint-line"><b>我的判断</b> · ' + esc(res.note) + '</div>' : '') +
      '</div>';
  }

  function renderTicketDetail(t) {
    var sel = state.diagSel[t.id] || [];
    var res = state.diagResults[t.id];
    var note = state.diagNotes[t.id] || '';
    var causes = meta.overview.cause_tags || [];
    var selectedMeta = causes.filter(function (c) { return sel.indexOf(c.key) >= 0; });
    var baselinePlan = (t.baseline_plan || []).map(function (l) { return '<span>' + esc(l) + '</span>'; }).join('');

    return '<div class="meta-row">' +
      '<span class="meta-chip chip-mono">' + esc(t.id) + '</span>' + priorityPill(t.priority) +
      '<span class="meta-chip">基线 <b>' + fmtMs(t.baseline_ms) + '</b></span>' +
      (t.simulated ? '<span class="meta-chip">SLA ≤ ' + t.sla_ms + ' ms</span>' : '<span class="meta-chip">不纳入索引仿真</span>') +
      '<span class="meta-chip chip-mono">' + esc(t.topic) + '</span>' +
      '</div>' +
      '<h2>' + esc(t.title) + '</h2>' +
      '<div class="sub-block mt-12"><div class="section-label">工单 SQL</div>' +
      '<pre class="code-block">' + esc(t.sql) + '</pre></div>' +
      '<div class="sub-block"><div class="section-label">基线执行计划</div>' +
      '<div class="plan-lines">' + baselinePlan + '</div></div>' +
      (t.rewrite ? '<div class="sub-block"><div class="section-label">可选 SQL 改写：' + esc(t.rewrite.label) + '</div>' +
        '<pre class="code-light">' + esc(t.rewrite.sql) + '</pre>' +
        '<div class="builder-tip">改写属于业务侧变更，去掉列上的函数后查询才能命中索引；是否采用由你决定（可在「索引方案与仿真」页勾选）。</div></div>' : '') +
      '<div class="sub-block"><div class="section-label">选择根因标签（可多选）</div>' +
      '<div class="tag-grid">' + causes.map(function (c) {
        return '<button type="button" class="tag-option ' + (sel.indexOf(c.key) >= 0 ? 'on' : '') + '" data-tag="' + esc(c.key) + '" title="' + esc(c.desc) + '">' +
          '<span class="tag-key">' + esc(c.key) + '</span><span class="tag-label">' + esc(c.label) + '</span></button>';
      }).join('') + '</div>' +
      (selectedMeta.length ? '<ul class="selected-hints">' + selectedMeta.map(function (c) {
        return '<li><code>' + esc(c.key) + '</code> ' + esc(c.desc) + '</li>';
      }).join('') + '</ul>' : '') + '</div>' +
      '<div class="sub-block"><div class="section-label">判断依据（可选）</div>' +
      '<textarea id="diagNote" class="textarea" placeholder="例如：WHERE 条件命中约 70% 的行，且 ORDER BY 字段不在索引中…" aria-label="判断依据">' + esc(note) + '</textarea></div>' +
      (res ? renderDiagResult(res) : '') +
      '<div class="diag-actions">' +
      '<button type="button" class="btn btn-primary" id="diagSubmit" ' + (ui.diagPending ? 'disabled' : '') + '>' +
      (ui.diagPending ? SPIN + '诊断中…' : (res ? '重新提交诊断' : '提交诊断')) + '</button>' +
      '<span class="input-hint">' + (sel.length ? '已选 ' + sel.length + ' 个标签' : '请至少选择 1 个根因标签') + '</span>' +
      '</div>';
  }

  function renderDiagnose() {
    var ov = meta.overview;
    var tickets = ov.tickets;
    var t = tickets.filter(function (x) { return x.id === state.selectedTicket; })[0] || tickets[0];
    var done = 0;
    var sum = 0;
    tickets.forEach(function (x) {
      var r = state.diagResults[x.id];
      if (r) { done++; sum += Number(r.score) || 0; }
    });
    var avg = done ? Math.round(sum / done) : 0;

    return '<div class="page-head"><div><h2>① 慢查询诊断</h2>' +
      '<p>' + esc(ov.scenario) + '：阅读工单 SQL 与真实执行计划，判断每条慢查询的根因。每条工单有必需标签与可选标签，选错会扣分；诊断结论会在第二阶段由真实仿真验证。</p></div>' +
      '<div class="progress-chip">已诊断 <b>' + done + '</b> / ' + tickets.length + (done ? ' · 均分 <b>' + avg + '</b>' : '') + '</div></div>' +
      '<div class="diag-layout">' +
      '<aside class="card ticket-list" aria-label="工单列表">' + tickets.map(renderTicketListItem).join('') + '</aside>' +
      '<section class="card ticket-detail">' + renderTicketDetail(t) + '</section>' +
      '</div>';
  }

  function submitDiagnosis() {
    if (ui.diagPending) return;
    var tid = state.selectedTicket;
    var tags = state.diagSel[tid] || [];
    if (!tags.length) {
      showToast('请至少选择 1 个根因标签', 'warn');
      return;
    }
    var btn = $('#diagSubmit');
    ui.diagPending = true;
    if (btn) {
      btn.disabled = true;
      btn.innerHTML = SPIN + '诊断中…';
    }
    api('/api/diagnose', {
      ticket_id: tid,
      tags: tags,
      note: state.diagNotes[tid] || ''
    }).then(function (data) {
      state.diagResults[tid] = data;
      save();
      ui.diagPending = false;
      renderView({ keepScroll: true });
      showToast('已记录 ' + tid + ' 诊断：' + data.verdict + '（' + data.score + ' 分）',
        data.score === 100 ? 'ok' : (data.score > 0 ? 'warn' : 'err'));
    }, function (err) {
      ui.diagPending = false;
      if (btn) {
        btn.disabled = false;
        btn.textContent = state.diagResults[tid] ? '重新提交诊断' : '提交诊断';
      }
      showToast('诊断提交失败：' + err.message, 'err');
    });
  }

  /* ------------------------------------------------------------------ *
   *  功能二：索引方案与仿真
   * ------------------------------------------------------------------ */
  function currentBuilderTable() {
    var tables = meta.overview.tables;
    var bt = tables.filter(function (x) { return x.name === ui.builderTable; })[0] || tables[0];
    ui.builderTable = bt.name;
    // 保证列选择不跨表残留
    ui.builderCols = ui.builderCols.filter(function (c) {
      return bt.columns.some(function (col) { return col.name === c; });
    }).slice(0, 4);
    return bt;
  }

  function renderBuilder() {
    var bt = currentBuilderTable();
    var selected = ui.builderCols;
    var preview = selected.length
      ? 'CREATE INDEX IF NOT EXISTS idx_new ON ' + bt.name + ' (' + selected.join(', ') + ');'
      : '点击列名按顺序选择（最多 4 列，再点一次移除）';
    var tableOptions = meta.overview.tables.map(function (t) {
      return '<option value="' + esc(t.name) + '"' + (t.name === bt.name ? ' selected' : '') + '>' +
        esc(t.name) + ' · ' + esc(t.label) + '（' + fmtRows(t.rows) + ' 行）</option>';
    }).join('');
    var chips = bt.columns.map(function (col) {
      var idx = selected.indexOf(col.name);
      var on = idx >= 0;
      return '<button type="button" class="col-chip ' + (on ? 'on' : '') + '" data-bcol="' + esc(col.name) + '" ' +
        (ui.simPending ? 'disabled ' : '') + 'title="' + esc(col.name + ' · ' + col.type) + '">' +
        (on ? '<span class="ord">' + (idx + 1) + '</span>' : '') + esc(col.name) + '</button>';
    }).join('');
    return '<div class="builder">' +
      '<div class="builder-row"><label for="builderTable">目标表</label>' +
      '<select id="builderTable" class="select" ' + (ui.simPending ? 'disabled' : '') + '>' + tableOptions + '</select>' +
      '<span class="builder-tip" style="margin:0">写入 QPS 约 ' + esc(bt.write_qps) + ' · owner ' + esc(bt.owner) + ' · 变更窗口 ' + esc(bt.window) + '</span></div>' +
      '<div class="col-chips" aria-label="选择索引列">' + chips + '</div>' +
      '<div class="builder-bottom">' +
      '<span class="builder-preview" title="' + esc(preview) + '">' + esc(preview) + '</span>' +
      '<button type="button" class="btn btn-sm btn-ghost" id="resetBuilderBtn" ' + ((!selected.length || ui.simPending) ? 'disabled' : '') + '>重置</button>' +
      '<button type="button" class="btn btn-sm btn-primary" id="addIndexBtn" ' + ((!selected.length || ui.simPending) ? 'disabled' : '') + '>添加到方案</button>' +
      '</div>' +
      '<div class="builder-tip">复合索引列序建议：等值过滤列在前 → 排序列其次 → 范围列最后；优先设计能同时服务多条工单的索引。</div>' +
      '</div>';
  }

  function renderIndexList() {
    var ixs = state.plan.indexes;
    if (!ixs.length) {
      return '<div class="empty"><h3>还没有添加索引</h3>' +
        '<p>针对高代价或重复的查询模式设计索引；务必同时关注写放大、存储与索引数量预算。</p></div>';
    }
    var simIdx = (state.sim && state.sim.indexes) ? state.sim.indexes : [];
    return '<div class="index-list">' + ixs.map(function (ix, i) {
      var match = null;
      for (var k = 0; k < simIdx.length; k++) {
        var x = simIdx[k];
        if (x.table === ix.table && (x.cols || []).join(',') === ix.cols.join(',')) { match = x; break; }
      }
      var name = match ? match.name : '待仿真生成';
      var size = (match && typeof match.size_mb === 'number') ? match.size_mb.toFixed(2) + ' MB' : '';
      var cols = ix.cols.map(function (c, ci) {
        return (ci ? '<span class="col-sep">→</span>' : '') + '<span class="col-tag">' + esc(c) + '</span>';
      }).join('');
      var simTag = match ? '（上次仿真）' : '';
      return '<div class="index-row">' +
        '<span class="index-num">' + (i + 1) + '</span>' +
        '<div class="index-info">' +
        '<div class="index-name" title="' + esc(name) + '">' + esc(name) + '</div>' +
        '<div class="index-main"><span class="index-table">' + esc(ix.table) + '</span>' +
        '<span class="index-cols">' + cols + '</span>' +
        '<span class="index-size">' + esc(size + simTag) + '</span></div>' +
        '</div>' +
        '<button type="button" class="icon-btn" data-remove-index="' + i + '" title="移除索引" aria-label="移除索引" ' + (ui.simPending ? 'disabled' : '') + '>×</button>' +
        '</div>';
    }).join('') + '</div>';
  }

  function renderRewrites() {
    var rwTickets = meta.overview.tickets.filter(function (t) { return t.rewrite; });
    if (!rwTickets.length) return '<div class="empty">本场景没有可改写的工单。</div>';
    return rwTickets.map(function (t) {
      var checked = state.plan.rewrites.indexOf(t.id) >= 0;
      return '<div class="rewrite-item">' +
        '<label class="rewrite-check"><input type="checkbox" data-rewrite="' + esc(t.id) + '" ' +
        (checked ? 'checked ' : '') + (ui.simPending ? 'disabled ' : '') + '>' +
        '<span><b>' + esc(t.id) + '</b> ' + esc(t.rewrite.label) + '</span></label>' +
        '<details' + (checked ? ' open' : '') + '><summary class="builder-tip" style="cursor:pointer;margin-top:6px">查看改写后 SQL</summary>' +
        '<pre class="code-light">' + esc(t.rewrite.sql) + '</pre></details>' +
        '</div>';
    }).join('');
  }

  function renderPlan() {
    var ov = meta.overview;
    var b = ov.budget;
    var simValid = !!(state.sim && state.simKey === planKey());
    var simStale = !!(state.sim && !simValid);
    var s = simValid ? state.sim.summary : null;
    var lastS = state.sim ? state.sim.summary : null;
    var idxCount = state.plan.indexes.length;
    var countOver = idxCount > b.index_max;

    var storageVal = s ? s.storage_mb : (lastS ? lastS.storage_mb : null);
    var writeVal = s ? s.write_amp : (lastS ? lastS.write_amp : null);
    var metVal = s ? s.sla_met : (lastS ? lastS.sla_met : null);
    var simTotal = s ? s.sla_total : (lastS ? lastS.sla_total : ov.simulated_count);
    var lastFlag = simValid ? '' : '（上次）';

    var storeCls = storageVal === null ? '' : (storageVal > b.storage_mb ? 'bad' : (storageVal > b.storage_mb * 0.85 ? 'warn' : ''));
    var writeCls = writeVal === null ? '' : (writeVal > b.write_amp ? 'bad' : (writeVal > b.write_amp * 0.85 ? 'warn' : ''));
    var metCls = metVal === null ? '' : (metVal === simTotal ? 'good' : '');

    var budgetHtml = '<div class="budget-strip">' +
      '<div class="budget-tile"><div class="bt-label"><span>索引数量</span><span>' + idxCount + ' / ' + b.index_max + '</span></div>' +
      '<div class="bt-value">' + idxCount + '<small>个</small></div>' +
      '<div class="bar ' + (countOver ? 'bad' : '') + '"><i style="width:' + pct(idxCount, b.index_max) + '%"></i></div></div>' +
      '<div class="budget-tile"><div class="bt-label"><span>存储增量' + lastFlag + '</span><span>' + (storageVal === null ? '待仿真' : b.storage_mb + ' MB') + '</span></div>' +
      '<div class="bt-value">' + (storageVal === null ? '—' : storageVal.toFixed(2)) + '<small>MB</small></div>' +
      '<div class="bar ' + storeCls + '"><i style="width:' + (storageVal === null ? 0 : pct(storageVal, b.storage_mb)) + '%"></i></div></div>' +
      '<div class="budget-tile"><div class="bt-label"><span>写放大' + lastFlag + '</span><span>' + (writeVal === null ? '待仿真' : b.write_amp + '×') + '</span></div>' +
      '<div class="bt-value">' + (writeVal === null ? '—' : writeVal.toFixed(2)) + '<small>×</small></div>' +
      '<div class="bar ' + writeCls + '"><i style="width:' + (writeVal === null ? 0 : pct(writeVal, b.write_amp)) + '%"></i></div></div>' +
      '<div class="budget-tile"><div class="bt-label"><span>SLA 达标' + lastFlag + '</span><span>' + (metVal === null ? '待仿真' : simTotal + ' 条') + '</span></div>' +
      '<div class="bt-value ' + metCls + '">' + (metVal === null ? '—' : metVal) + '<small>/ ' + simTotal + '</small></div>' +
      '<div class="bar ' + (metVal === null ? '' : (metVal === simTotal ? '' : 'warn')) + '"><i style="width:' + (metVal === null ? 0 : pct(metVal, simTotal)) + '%"></i></div></div>' +
      '</div>';

    var statusLine = '';
    if (ui.simPending) {
      statusLine = '<div class="status-line">' + SPIN + '<span class="muted">正在数据库副本上重建索引并执行 13 条工单及写压测（通常 2–5 秒）…</span></div>';
    } else if (simStale) {
      statusLine = '<div class="status-line"><span class="stale-flag">方案已修改：下方为上一次仿真结果，请重新运行仿真</span></div>';
    } else if (simValid) {
      statusLine = '<div class="status-line"><span class="pill pill-good">仿真结果与当前方案一致</span><span class="muted">索引由引擎真实创建并执行，结果可复现</span></div>';
    }

    var actions = '<div class="head-actions">' +
      '<button type="button" class="btn" id="loadDemoBtn" ' + (ui.simPending ? 'disabled' : '') + '>载入参考方案</button>' +
      '<button type="button" class="btn btn-danger-ghost" id="clearPlanBtn" ' + (ui.simPending ? 'disabled' : '') + '>清空方案</button>' +
      '<button type="button" class="btn btn-primary" id="runSimBtn" ' + (ui.simPending ? 'disabled' : '') + '>' +
      (ui.simPending ? SPIN + '仿真中…' : (state.sim ? '重新运行仿真' : '运行仿真')) + '</button>' +
      '</div>';

    return '<div class="page-head"><div><h2>② 索引方案与仿真</h2>' +
      '<p>为工单设计新增索引与 SQL 改写，在「索引数量 ≤ ' + b.index_max + '、存储 ≤ ' + b.storage_mb + ' MB、写放大 ≤ ' + b.write_amp + '×」的预算内做取舍。仿真会在数据库副本上真实执行全部 workload 与写压测，并对比 p95 与每条工单 SLA。</p></div>' +
      actions + '</div>' + statusLine + budgetHtml +
      '<div class="plan-layout">' +
      '<section class="card"><div class="card-head"><h3>新增索引</h3><span class="sub">索引名与体积在仿真后生成</span></div>' +
      '<div class="card-body">' + renderBuilder() +
      '<div class="section-label">已选索引（' + state.plan.indexes.length + '）</div>' + renderIndexList() +
      '</div></section>' +
      '<aside class="card"><div class="card-head"><h3>SQL 改写（业务侧）</h3><span class="sub">函数包裹时间列的工单</span></div>' +
      '<div class="card-body">' + renderRewrites() +
      '<div class="rewrite-note">改写与索引叠加生效：去掉列上的函数后，查询才能用范围谓词命中索引；保留原 SQL 则会继续全表扫描。</div>' +
      '</div></aside>' +
      '</div>' +
      renderSimSection();
  }

  function renderSimSection() {
    if (ui.simPending) {
      return '<section class="card sim-card"><div class="card-head"><h3>仿真结果</h3><span class="sub">真实引擎 · 确定性指令步数</span></div>' +
        '<div class="empty" style="margin:18px">' + SPIN + ' 正在数据库副本上重建索引、执行 13 条工单与写压测…</div></section>';
    }
    if (!state.sim) {
      return '<section class="card sim-card"><div class="card-head"><h3>仿真结果</h3><span class="sub">13 条工单 · 写压测 · 存储增量</span></div>' +
        '<div class="empty" style="margin:18px"><h3>还没有仿真结果</h3>' +
        '<p>配置好索引与 SQL 改写后点击「运行仿真」。引擎会复制数据库、真实创建索引并重跑全部 13 条工单，同时执行事务内写入压测后回滚。</p></div></section>';
    }
    var sim = state.sim;
    var s = sim.summary;
    var stale = state.simKey !== planKey();
    var gradeCls = ['A', 'B', 'C', 'D'].indexOf(s.grade) >= 0 ? s.grade : 'D';

    var kpi = '<div class="kpi-grid">' +
      '<div class="kpi ' + (s.grade === 'A' || s.grade === 'B' ? 'good' : '') + '"><div class="kpi-label">SLA 达标</div>' +
      '<div class="kpi-val">' + s.sla_met + '<small>/ ' + s.sla_total + ' 条</small></div><div class="kpi-sub">计入仿真的工单</div></div>' +
      '<div class="kpi ' + (s.improvement_pct > 0 ? 'good' : 'bad') + '"><div class="kpi-label">p95 延迟（仿真后）</div>' +
      '<div class="kpi-val">' + fmtMs(s.p95_after_ms) + '</div><div class="kpi-sub">基线 ' + fmtMs(s.p95_before_ms) + ' · 改善 ' + s.improvement_pct + '%</div></div>' +
      '<div class="kpi ' + (s.storage_mb > s.storage_limit_mb ? 'bad' : 'good') + '"><div class="kpi-label">存储增量</div>' +
      '<div class="kpi-val">' + s.storage_mb.toFixed(2) + '<small>MB</small></div><div class="kpi-sub">预算 ' + s.storage_limit_mb + ' MB</div></div>' +
      '<div class="kpi ' + (s.write_amp > s.write_amp_limit ? 'bad' : 'good') + '"><div class="kpi-label">写放大</div>' +
      '<div class="kpi-val">' + s.write_amp.toFixed(2) + '<small>×</small></div><div class="kpi-sub">红线 ' + s.write_amp_limit + '× · 预算' + (s.budget_ok ? '合规' : '超限') + '</div></div>' +
      '<div class="kpi ' + (s.index_count > s.index_max ? 'bad' : 'good') + '"><div class="kpi-label">索引数量</div>' +
      '<div class="kpi-val">' + s.index_count + '<small>/ ' + s.index_max + ' 个</small></div><div class="kpi-sub">新增二级索引</div></div>' +
      '<div class="kpi"><div class="kpi-label">写压测步数</div>' +
      '<div class="kpi-val">' + s.write_steps_after + '<small>步</small></div><div class="kpi-sub">基线 ' + s.write_steps_baseline + ' 步</div></div>' +
      '</div>';

    var alerts = '';
    if (s.violations && s.violations.length) {
      alerts += '<div class="callout bad" style="margin:0 18px 12px"><div><b>预算红线被触发：</b>' + esc(s.violations.join('；')) + '。总分封顶 59 分，请调整方案。</div></div>';
    }
    if (s.errors && s.errors.length) {
      alerts += '<div class="callout warn" style="margin:0 18px 12px"><div><b>引擎提示：</b>' + esc(s.errors.join('；')) + '</div></div>';
    }
    if (stale) {
      alerts += '<div class="callout warn" style="margin:0 18px 12px"><div>方案在上次仿真后发生了修改，此结果仅供参考，请重新运行仿真。</div></div>';
    }

    var simTickets = (sim.tickets || []).filter(function (t) { return t.simulated; });
    var rows = simTickets.map(function (t) {
      var planText = (t.plan_after || []).join('; ') || '—';
      return '<tr class="' + (t.sla_met ? '' : 'row-fail') + '">' +
        '<td><span class="mono" style="font-size:11px;font-weight:700">' + esc(t.id) + '</span><br><span class="muted" style="font-size:11px">' + esc(t.title) + '</span></td>' +
        '<td>' + priorityPill(t.priority) + '</td>' +
        '<td class="num before">' + fmtMs(t.before_ms) + '</td>' +
        '<td class="num after">' + fmtMs(t.after_ms) + '</td>' +
        '<td class="num">' + t.sla_ms + ' ms</td>' +
        '<td>' + (t.sla_met ? '<span class="ok-dot">✓ 达标</span>' : '<span class="fail-dot">✗ 未达标</span>') + '</td>' +
        '<td>' + (t.rewritten ? '<span class="pill pill-info">已改写</span>' : '<span class="muted">—</span>') + '</td>' +
        '<td><div class="plan-text" title="' + esc(planText) + '">' + esc(planText) + '</div></td>' +
        '</tr>';
    }).join('');

    return '<section class="card sim-card">' +
      '<div class="card-head"><h3>仿真结果</h3><span class="sub">' + simTickets.length + ' 条计入工单 · 真实数据库副本执行</span></div>' +
      '<div class="sim-top">' +
      '<div class="grade-box ' + gradeCls + '"><div class="grade-letter">' + esc(s.grade) + '</div>' +
      '<div class="grade-score">综合 <b>' + s.score + '</b> 分</div><div class="grade-label">SLA 60 + p95 25 + 预算 15</div></div>' +
      kpi + '</div>' + alerts +
      '<div class="table-wrap"><table class="tbl"><thead><tr>' +
      '<th>工单</th><th>优先级</th><th>基线</th><th>仿真后</th><th>SLA</th><th>结果</th><th>SQL 改写</th><th>执行计划（仿真后）</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>' +
      '<div class="sim-foot">仿真口径：每条 SQL 取两次执行的最小虚拟机指令步数换算延迟（确定性、可复现）；写压测为事务内 400 订单插入 + 800 明细插入 + 400 订单更新 + 300 审计日志插入后回滚；存储为数据库页增量。Q05、Q14 为索引无法直接解决的工单，不纳入 SLA 统计。</div>' +
      '</section>';
  }

  function toggleBuilderCol(col) {
    if (ui.simPending) return;
    var bt = currentBuilderTable();
    if (!bt.columns.some(function (c) { return c.name === col; })) return;
    var i = ui.builderCols.indexOf(col);
    if (i >= 0) {
      ui.builderCols.splice(i, 1);
    } else {
      if (ui.builderCols.length >= 4) {
        showToast('每个索引最多 4 列；请先点掉一列', 'warn');
        return;
      }
      ui.builderCols.push(col);
    }
    renderView({ keepScroll: true });
  }

  function addIndex() {
    if (ui.simPending) return;
    var table = ui.builderTable;
    var cols = ui.builderCols.slice();
    if (!cols.length) { showToast('请先选择索引列', 'warn'); return; }
    if (cols.length > 4) { showToast('每个索引最多 4 列', 'warn'); return; }
    if (state.plan.indexes.length >= 12) { showToast('方案最多 12 个索引（超过 7 个会触发预算红线）', 'warn'); return; }
    var dup = state.plan.indexes.some(function (ix) {
      return ix.table === table && ix.cols.join(',') === cols.join(',');
    });
    if (dup) { showToast('相同索引已存在，无需重复添加', 'warn'); return; }
    state.plan.indexes.push({ table: table, cols: cols });
    ui.builderCols = [];
    save();
    renderView({ keepScroll: true });
    showToast('已添加索引 ' + table + '(' + cols.join(', ') + ')，请重新运行仿真', 'ok');
  }

  function removeIndex(i) {
    if (ui.simPending) return;
    if (!state.plan.indexes[i]) return;
    var removed = state.plan.indexes.splice(i, 1)[0];
    save();
    renderView({ keepScroll: true });
    showToast('已移除索引 ' + removed.table + '(' + removed.cols.join(', ') + ')', 'info');
  }

  function toggleRewrite(id, checked) {
    if (ui.simPending) return;
    var arr = state.plan.rewrites;
    var i = arr.indexOf(id);
    if (checked && i < 0) arr.push(id);
    if (!checked && i >= 0) arr.splice(i, 1);
    save();
    renderView({ keepScroll: true });
  }

  function clearPlan() {
    if (ui.simPending) return;
    state.plan = { indexes: [], rewrites: [] };
    ui.builderCols = [];
    save();
    renderView({ keepScroll: true });
    showToast('已清空方案（上次仿真结果已过期）', 'info');
  }

  function loadDemo() {
    if (ui.simPending) return;
    state.plan = JSON.parse(JSON.stringify(DEMO_PLAN));
    ui.builderCols = [];
    save();
    showToast('已载入参考方案：7 个索引 + 2 项 SQL 改写，正在仿真…', 'info');
    runSim();
  }

  function runSim() {
    if (ui.simPending) return;
    var key = planKey();
    ui.simPending = true;
    renderView({ keepScroll: true });
    api('/api/simulate', {
      indexes: state.plan.indexes,
      rewrites: state.plan.rewrites
    }).then(function (data) {
      state.sim = data;
      state.simKey = key;
      save();
      ui.simPending = false;
      renderView({ keepScroll: true });
      var s = data.summary;
      showToast('仿真完成：' + s.sla_met + '/' + s.sla_total + ' 达标 · 综合 ' + s.score + ' 分（' + s.grade + '）',
        (s.grade === 'A' || s.grade === 'B') ? 'ok' : 'warn');
    }, function (err) {
      ui.simPending = false;
      renderView({ keepScroll: true });
      showToast('仿真失败：' + err.message, 'err');
    });
  }

  /* ------------------------------------------------------------------ *
   *  功能三：RAG 变更评审
   * ------------------------------------------------------------------ */
  function verdictMeta(v) {
    if (v === 'pass') return { label: '通过', cls: 'good' };
    if (v === 'conditional') return { label: '有条件通过', cls: 'warn' };
    return { label: '驳回', cls: 'bad' };
  }

  function ackValid(it) {
    var a = state.acks[it.id] || { checked: false, note: '' };
    var note = (a.note || '').trim();
    if (!a.checked || note.length < 10) return false;
    var cites = it.citations || [];
    if (cites.length && !cites.some(function (c) { return note.indexOf(c) >= 0; })) return false;
    return true;
  }

  function sortedReviewItems(rv) {
    var order = { blocking: 0, warn: 1, info: 2 };
    return (rv.items || []).slice().sort(function (a, b) {
      var oa = order[a.severity] === undefined ? 9 : order[a.severity];
      var ob = order[b.severity] === undefined ? 9 : order[b.severity];
      return oa - ob;
    });
  }

  function renderReviewItem(it, stale) {
    var sev = it.severity || 'info';
    var sevLabel = SEV_LABEL[sev] || '提示';
    var pillCls = SEV_CLASS[sev] || 'pill-info';
    var a = state.acks[it.id] || { checked: false, note: '' };
    var errMsg = ui.ackErrors[it.id] || '';
    var cites = it.citations || [];
    var citeHtml = '';
    if (cites.length) {
      citeHtml = '<div class="cite-chips"><span class="chips-label">引用条款</span>' + cites.map(function (c) {
        if (sev === 'info') return '<span class="cite-chip">' + esc(c) + '</span>';
        return '<button type="button" class="cite-chip" data-insert-cite="' + esc(c) + '" data-item="' + esc(it.id) + '" title="点击插入到修订说明">' + esc(c) + '</button>';
      }).join('') + '</div>';
    }
    var ackHtml = '';
    if (sev !== 'info') {
      ackHtml = '<div class="ack-box ' + (errMsg ? 'invalid' : '') + '" data-ack-box="' + esc(it.id) + '">' +
        '<label class="ack-check"><input type="checkbox" data-ack-check="' + esc(it.id) + '" ' + (a.checked ? 'checked ' : '') + (stale ? 'disabled ' : '') + '>' +
        '<span>我已阅读并确认该意见</span></label>' +
        '<textarea class="textarea" data-ack-note="' + esc(it.id) + '" rows="2" placeholder="写修订说明：至少 10 个字，并引用至少 1 个上方条款编号…" ' +
        (stale ? 'disabled ' : '') + 'aria-label="' + esc(it.id) + ' 修订说明">' + esc(a.note || '') + '</textarea>' +
        '<div class="ack-meta">修订说明需 ≥10 字并引用至少 1 个条款编号；点击上方条款编号可插入。</div>' +
        (errMsg ? '<div class="ack-err">' + esc(errMsg) + '</div>' : '') +
        '</div>';
    }
    return '<article class="review-item sev-' + esc(sev) + ' ' + (a.checked ? 'acked' : '') + '" data-item-card="' + esc(it.id) + '">' +
      '<div class="ri-head"><span class="pill ' + pillCls + '">' + sevLabel + '</span>' +
      '<span class="ri-id">' + esc(it.id) + '</span>' +
      '<h3 class="ri-title">' + esc(it.title) + '</h3>' +
      '<span class="src-tag ' + (it.source === 'llm' ? 'llm' : '') + '">' + (it.source === 'llm' ? '大模型补充' : '规则 / 检索') + '</span></div>' +
      '<p class="ri-detail">' + esc(it.detail) + '</p>' +
      (it.suggestion ? '<div class="ri-sugg"><b>建议</b> · ' + esc(it.suggestion) + '</div>' : '') +
      citeHtml + ackHtml + '</article>';
  }

  function renderReview() {
    var rv = state.review;
    var head = '<div class="page-head"><div><h2>③ RAG 变更评审</h2>' +
      '<p>评审前会重新运行仿真复核，再对企业规范、历史事故复盘、表台账与 Runbook 做 BM25 检索。硬性约束由规则层兜底，配置大模型后由模型补充风险分析。提交前必须逐条确认阻断/警告项，并引用条款写修订说明。</p></div>' +
      '<div class="head-actions"><button type="button" class="btn btn-primary" id="runReviewBtn" ' + (ui.reviewPending ? 'disabled' : '') + '>' +
      (ui.reviewPending ? SPIN + '评审中…' : (rv ? '重新提交评审' : '开始评审')) + '</button></div></div>';

    if (ui.reviewPending) {
      return head + '<section class="card card-pad"><div class="empty" style="border:none;background:transparent">' +
        SPIN + ' 正在复核仿真、检索知识库并生成评审单…（通常 3–8 秒）</div></section>';
    }
    if (!rv) {
      return head + '<section class="card card-pad"><div class="empty" style="border:none;background:transparent;padding:26px 10px">' +
        '<h3>还没有评审结果</h3>' +
        '<p>点击「开始评审」后，系统按 Runbook 执行四步：<br>① 仿真复核　② 知识库检索　③ 约束核对　④ 生成评审单</p>' +
        '<p class="muted" style="margin-top:8px">当前方案：' + state.plan.indexes.length + ' 个索引、' + state.plan.rewrites.length + ' 项 SQL 改写。' +
        (state.plan.indexes.length ? '' : '提示：空方案通常会被大量 P1 未达标项阻断。') + '</p></div></section>';
    }

    var vm = verdictMeta(rv.verdict);
    var stale = state.reviewKey !== planKey();
    var confirmed = !stale && state.confirmedKey === state.reviewKey;
    var items = sortedReviewItems(rv);
    var reqItems = items.filter(function (it) { return it.severity !== 'info'; });
    var validCount = reqItems.filter(ackValid).length;
    var reject = rv.verdict === 'reject';
    var confirmDisabled = stale || reject || validCount !== reqItems.length || !!confirmed;

    var footInfo;
    if (confirmed) footInfo = '变更单已生成，可进入下一阶段（回滚方案与上线窗口排期）。';
    else if (stale) footInfo = '方案已修改，需重新提交评审后才能确认。';
    else if (reject) footInfo = '存在阻断项：请先修复索引方案并重新运行评审。仍然可以逐条阅读并填写确认说明。';
    else footInfo = '请逐条勾选确认，并填写引用条款的修订说明；全部有效后即可生成变更单。';

    var banner = '<div class="verdict-banner ' + vm.cls + '">' +
      '<div class="verdict-main"><div class="verdict-label">' + esc(vm.label) + '</div>' +
      '<div class="verdict-sub">' + esc(rv.summary) + '</div></div>' +
      '<div class="verdict-side">' +
      '<div class="verdict-count"><span class="pill pill-blocking">阻断 ' + rv.blocking_count + '</span>' +
      '<span class="pill pill-warn">警告 ' + rv.warn_count + '</span>' +
      '<span class="pill pill-info">意见 ' + (rv.items || []).length + '</span></div>' +
      '<div style="margin-top:5px">' + esc(rv.mode_label) + '</div>' +
      '<div style="margin-top:2px">仿真复核 <b>' + rv.sim_summary.score + '</b> 分 · 等级 <b>' + esc(rv.sim_summary.grade) + '</b></div>' +
      '</div></div>';

    var notices = '';
    if (rv.llm_error) notices += '<div class="callout warn"><div><b>大模型调用失败，已自动降级：</b>' + esc(rv.llm_error) + '</div></div>';
    if (stale) notices += '<div class="callout warn"><div><b>评审结论已过期：</b>方案在评审后发生了修改，请重新提交评审（逐条确认记录会在重新评审后重置）。</div></div>';
    if (confirmed) notices += '<div class="callout ok"><div><b>评审确认已完成。</b>变更单已生成（' + esc(fmtTime(state.confirmedAt)) + '），所有阻断/警告项均已确认并填写修订说明。</div></div>';

    var trace = '<div class="trace">' + (rv.trace || []).map(function (t, i) {
      return '<div class="trace-step ' + (t.status === 'fallback' ? 'fallback' : '') + '">' +
        '<div class="trace-name"><span class="trace-num">' + (i + 1) + '</span>' + esc(t.step) + '</div>' +
        '<div class="trace-detail">' + esc(t.detail) + '</div></div>';
    }).join('') + '</div>';

    var itemsHtml = items.map(function (it) { return renderReviewItem(it, stale); }).join('');

    var retrieval = rv.retrieval || [];
    var citations = rv.citations || [];
    var evidence = '<div class="two-col">' +
      '<section class="card"><div class="card-head"><h3>BM25 检索片段</h3><span class="sub">top ' + retrieval.length + ' · 用于约束核对</span></div>' +
      (retrieval.length
        ? '<ol class="retr-list">' + retrieval.map(function (r, i) {
            return '<li class="retr-item"><div class="retr-head"><span class="retr-rank">#' + (i + 1) + '</span>' +
              '<code class="cite">' + esc(r.cite) + '</code><span class="retr-title">' + esc(r.title) + '</span>' +
              '<span class="score-badge">' + Number(r.score).toFixed(1) + '</span></div>' +
              '<div class="retr-snip">' + esc(r.snippet) + '</div></li>';
          }).join('') + '</ol>'
        : '<div class="empty" style="margin:14px">本次查询未命中知识库片段</div>') +
      '</section>' +
      '<section class="card"><div class="card-head"><h3>引用条款全文</h3><span class="sub">' + citations.length + ' 条</span></div>' +
      (citations.length
        ? citations.map(function (c) {
            return '<details class="cite-detail"><summary><code class="cite">' + esc(c.cite) + '</code>' +
              '<span>' + esc(c.doc_title) + ' · ' + esc(c.title) + '</span></summary>' +
              '<div class="cite-text">' + mdLite(c.text) + '</div></details>';
          }).join('')
        : '<div class="empty" style="margin:14px">暂无引用条款</div>') +
      '</section></div>';

    var foot = '<div class="review-foot">' +
      '<div class="foot-info">' + esc(footInfo) + '</div>' +
      '<div class="foot-actions"><span class="foot-progress" id="ackProgress">' + validCount + '/' + reqItems.length + '</span>' +
      '<button type="button" class="btn btn-primary" id="confirmReviewBtn" ' + (confirmDisabled ? 'disabled' : '') + '>' +
      (confirmed ? '变更单已生成' : '确认评审意见并生成变更单') + '</button></div></div>';

    return head + banner + notices + trace +
      '<div class="section-label" style="margin-top:16px">评审意见（' + items.length + ' 条）</div>' +
      '<div class="review-items">' + itemsHtml + '</div>' +
      foot + evidence;
  }

  function runReview() {
    if (ui.reviewPending) return;
    var key = planKey();
    ui.reviewPending = true;
    renderView({ keepScroll: true });
    api('/api/review', {
      indexes: state.plan.indexes,
      rewrites: state.plan.rewrites
    }).then(function (data) {
      state.review = data;
      state.reviewKey = key;
      state.acks = {};
      state.confirmedKey = null;
      state.confirmedAt = null;
      ui.ackErrors = {};
      save();
      ui.reviewPending = false;
      renderView();
      window.scrollTo(0, 0);
      var v = data.verdict;
      showToast('评审完成：' + (v === 'pass' ? '通过' : (v === 'conditional' ? '有条件通过' : '驳回')), v === 'reject' ? 'warn' : 'ok');
    }, function (err) {
      ui.reviewPending = false;
      renderView({ keepScroll: true });
      showToast('评审失败：' + err.message, 'err');
    });
  }

  function setAck(id, checked) {
    var prev = state.acks[id] || { checked: false, note: '' };
    state.acks[id] = { checked: !!checked, note: prev.note || '' };
    delete ui.ackErrors[id];
    save();
    var card = document.querySelector('[data-item-card="' + id + '"]');
    if (card) {
      card.classList.toggle('acked', !!checked);
      var box = card.querySelector('[data-ack-box]');
      if (box) box.classList.remove('invalid');
      var err = card.querySelector('.ack-err');
      if (err) err.remove();
    }
    updateReviewFooter();
  }

  function setAckNote(id, note) {
    var prev = state.acks[id] || { checked: false, note: '' };
    state.acks[id] = { checked: !!prev.checked, note: note };
    delete ui.ackErrors[id];
    save();
    var card = document.querySelector('[data-item-card="' + id + '"]');
    if (card) {
      var box = card.querySelector('[data-ack-box]');
      if (box) box.classList.remove('invalid');
      var err = card.querySelector('.ack-err');
      if (err) err.remove();
    }
    updateReviewFooter();
  }

  function insertCite(itemId, cite) {
    var ta = document.querySelector('[data-ack-note="' + itemId + '"]');
    if (!ta || ta.disabled) return;
    var cur = ta.value;
    if (cur.indexOf(cite) < 0) {
      var trimmed = cur.replace(/\s+$/, '');
      var token = '[' + cite + ']';
      ta.value = trimmed ? trimmed + ' ' + token : token;
    }
    setAckNote(itemId, ta.value);
    ta.focus();
    try { ta.setSelectionRange(ta.value.length, ta.value.length); } catch (e) { /* ignore */ }
  }

  function updateReviewFooter() {
    var rv = state.review;
    if (!rv) return;
    var items = (rv.items || []).filter(function (it) { return it.severity !== 'info'; });
    var validCount = items.filter(ackValid).length;
    var prog = $('#ackProgress');
    if (prog) prog.textContent = validCount + '/' + items.length;
    var btn = $('#confirmReviewBtn');
    if (btn) {
      var stale = state.reviewKey !== planKey();
      var confirmed = !stale && state.confirmedKey === state.reviewKey;
      btn.disabled = stale || rv.verdict === 'reject' || validCount !== items.length || !!confirmed;
    }
  }

  function confirmReview() {
    var rv = state.review;
    if (!rv) return;
    var stale = state.reviewKey !== planKey();
    if (stale) { showToast('方案已修改，请先重新提交评审', 'warn'); return; }
    if (rv.verdict === 'reject') { showToast('存在阻断项，修复方案并重新评审后才能提交变更单', 'warn'); return; }
    var items = (rv.items || []).filter(function (it) { return it.severity !== 'info'; });
    var errs = {};
    items.forEach(function (it) {
      var a = state.acks[it.id] || { checked: false, note: '' };
      var note = (a.note || '').trim();
      var cites = it.citations || [];
      if (!a.checked) {
        errs[it.id] = '请先勾选「我已阅读并确认该意见」。';
      } else if (note.length < 10) {
        errs[it.id] = '修订说明至少需要 10 个字（当前 ' + note.length + ' 字）。';
      } else if (cites.length && !cites.some(function (c) { return note.indexOf(c) >= 0; })) {
        errs[it.id] = '修订说明需要引用至少 1 个该意见的条款编号（例如 ' + cites[0] + '），可点击上方条款编号插入。';
      }
    });
    if (Object.keys(errs).length) {
      ui.ackErrors = errs;
      renderView({ keepScroll: true });
      showToast('还有 ' + Object.keys(errs).length + ' 条确认未填写完整，请查看标红项', 'warn');
      return;
    }
    ui.ackErrors = {};
    state.confirmedKey = state.reviewKey;
    state.confirmedAt = new Date().toISOString();
    save();
    renderView({ keepScroll: true });
    showToast('评审确认完成，变更单已生成', 'ok');
  }

  /* ------------------------------------------------------------------ *
   *  功能四：知识库
   * ------------------------------------------------------------------ */
  function kbListHtml() {
    var kb = meta.kb;
    var terms = ui.kbQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
    var found = 0;
    var html = '';
    kb.docs.forEach(function (doc) {
      var chunks = doc.chunks.filter(function (ch) {
        if (!terms.length) return true;
        var hay = (doc.doc_title + ' ' + ch.cite + ' ' + ch.title + ' ' + (ch.tags || []).join(' ') + ' ' + ch.text).toLowerCase();
        return terms.every(function (t) { return hay.indexOf(t) >= 0; });
      });
      if (!chunks.length) return;
      found += chunks.length;
      html += '<section class="card kb-doc"><div class="card-head"><h3>' + esc(doc.doc_title) + '</h3>' +
        '<span class="sub">' + chunks.length + ' / ' + doc.chunks.length + ' 片段</span></div>' +
        chunks.map(function (ch) {
          return '<article class="kb-chunk"><div class="kb-chunk-head"><code class="cite">' + esc(ch.cite) + '</code><h4>' + esc(ch.title) + '</h4></div>' +
            '<p>' + mdLite(ch.text) + '</p>' +
            (ch.tags && ch.tags.length ? '<div class="kb-tags">' + ch.tags.map(function (t) { return '<span class="kb-tag">' + esc(t) + '</span>'; }).join('') + '</div>' : '') +
            '</article>';
        }).join('') + '</section>';
    });
    if (!html) {
      html = '<div class="empty"><h3>没有匹配的片段</h3><p>试试更短的关键词，或清空搜索查看全部 ' + kb.chunk_count + ' 个切片。</p></div>';
    }
    kbListHtml.found = found;
    return html;
  }

  function refreshKBList() {
    var list = $('#kbList');
    var count = $('#kbCount');
    if (!list || !meta.kb) return;
    list.innerHTML = kbListHtml();
    if (count) {
      count.textContent = ui.kbQuery.trim()
        ? '匹配 ' + kbListHtml.found + ' 个片段'
        : '共 ' + meta.kb.chunk_count + ' 个片段';
    }
  }

  function renderKB() {
    var kb = meta.kb;
    return '<div class="page-head"><div><h2>④ 知识库</h2>' +
      '<p>企业规范、历史事故复盘、表资产台账与变更 Runbook。评审智能体每一步都会对这些文档做 BM25 检索，引用时以 <code>cite</code> 编号标注。</p></div>' +
      '<div class="progress-chip">' + kb.chunk_count + ' 个切片 · ' + kb.docs.length + ' 篇文档</div></div>' +
      '<div class="kb-search"><input id="kbSearch" class="input" type="search" placeholder="搜索条款编号、表名、事故编号或关键词（如 写放大、audit_logs、incident-0312）" value="' + esc(ui.kbQuery) + '" aria-label="搜索知识库">' +
      '<span class="count" id="kbCount"></span></div>' +
      '<div id="kbList">' + kbListHtml() + '</div>';
  }

  /* ------------------------------------------------------------------ *
   *  事件绑定
   * ------------------------------------------------------------------ */
  function onViewClick(e) {
    var t = e.target;
    var el;

    if ((el = t.closest('[data-ticket]'))) {
      var tid = el.getAttribute('data-ticket');
      if (tid !== state.selectedTicket) {
        state.selectedTicket = tid;
        save();
        renderView({ keepScroll: true });
      }
      return;
    }
    if ((el = t.closest('[data-tag]'))) {
      var key = el.getAttribute('data-tag');
      var id = state.selectedTicket;
      var arr = (state.diagSel[id] || []).slice();
      var i = arr.indexOf(key);
      if (i >= 0) arr.splice(i, 1); else arr.push(key);
      state.diagSel[id] = arr;
      save();
      renderView({ keepScroll: true });
      return;
    }
    if (t.closest('#diagSubmit')) { submitDiagnosis(); return; }
    if ((el = t.closest('[data-bcol]'))) { toggleBuilderCol(el.getAttribute('data-bcol')); return; }
    if (t.closest('#addIndexBtn')) { addIndex(); return; }
    if (t.closest('#resetBuilderBtn')) {
      if (ui.simPending) return;
      ui.builderCols = [];
      renderView({ keepScroll: true });
      return;
    }
    if ((el = t.closest('[data-remove-index]'))) {
      removeIndex(Number(el.getAttribute('data-remove-index')));
      return;
    }
    if (t.closest('#clearPlanBtn')) { clearPlan(); return; }
    if (t.closest('#loadDemoBtn')) { loadDemo(); return; }
    if (t.closest('#runSimBtn')) { runSim(); return; }
    if (t.closest('#runReviewBtn')) { runReview(); return; }
    if (t.closest('#confirmReviewBtn')) { confirmReview(); return; }
    if ((el = t.closest('[data-insert-cite]'))) {
      insertCite(el.getAttribute('data-item'), el.getAttribute('data-insert-cite'));
      return;
    }
    if (t.closest('#retryBoot')) { bootstrapData(); return; }
  }

  function onViewChange(e) {
    var t = e.target;
    var el;
    if ((el = t.closest('#builderTable'))) {
      if (ui.simPending) return;
      ui.builderTable = el.value;
      ui.builderCols = [];
      renderView({ keepScroll: true });
      return;
    }
    if ((el = t.closest('[data-rewrite]'))) {
      toggleRewrite(el.getAttribute('data-rewrite'), el.checked);
      return;
    }
    if ((el = t.closest('[data-ack-check]'))) {
      setAck(el.getAttribute('data-ack-check'), el.checked);
      return;
    }
  }

  function onViewInput(e) {
    var t = e.target;
    var el;
    if (t.closest('#kbSearch')) {
      ui.kbQuery = t.value;
      refreshKBList();
      return;
    }
    if (t.closest('#diagNote')) {
      state.diagNotes[state.selectedTicket] = t.value;
      save();
      return;
    }
    if ((el = t.closest('[data-ack-note]'))) {
      setAckNote(el.getAttribute('data-ack-note'), el.value);
      return;
    }
  }

  function bindView() {
    var view = $('#view');
    view.addEventListener('click', onViewClick);
    view.addEventListener('change', onViewChange);
    view.addEventListener('input', onViewInput);
  }

  function init() {
    loadState();
    bindNav();
    bindView();
    renderShell();
    bootstrapData();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
