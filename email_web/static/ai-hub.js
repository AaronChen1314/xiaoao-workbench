(() => {
  'use strict';

  const app = document.getElementById('ai-hub-app');
  if (!app) return;

  const VALID_TABS = new Set(['selected', 'all', 'hot', 'leaderboard', 'resets']);
  const VALID_PRODUCTS = new Set(['antigravity', 'codex']);
  const CATEGORY_LABELS = {
    '': '全部',
    'ai-models': '模型发布',
    'ai-products': '产品更新',
    industry: '行业动态',
    paper: '论文研究',
    tip: '教程实践',
    opinion: '观点',
  };
  const WEEKDAYS_ZH = ['星期日', '星期一', '星期二', '星期三', '星期四', '星期五', '星期六'];

  const mainCol = document.getElementById('ai-hub-main');
  const viewEyebrowEl = document.getElementById('ai-hub-view-eyebrow');
  const viewTitleEl = document.getElementById('ai-hub-view-title');
  const statusEl = document.getElementById('ai-hub-status');
  const noticeEl = document.getElementById('ai-hub-notice');
  const refreshBtn = document.getElementById('ai-hub-refresh');

  const panels = {
    feed: document.getElementById('panel-feed'),
    hot: document.getElementById('panel-hot'),
    leaderboard: document.getElementById('panel-leaderboard'),
    resets: document.getElementById('panel-resets'),
  };

  const state = {
    tab: VALID_TABS.has(app.dataset.initialTab) ? app.dataset.initialTab : 'selected',
    resetProduct: VALID_PRODUCTS.has(app.dataset.initialProduct) ? app.dataset.initialProduct : 'codex',
    feed: {
      selected: { window: '24h', category: '', q: '', items: [], nextCursor: null, loaded: false },
      all: { window: '24h', category: '', q: '', items: [], nextCursor: null, loaded: false },
    },
    hot: { items: [], loaded: false },
    leaderboard: { board: 'overall', mode: 'rank', dataByBoard: {} },
    resets: {
      antigravity: { recent: null, all: null },
      codex: { recent: null, all: null },
      calYear: null,
      calMonth: null,
      selectedDate: null,
      countdownTimer: null,
    },
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function safeHref(raw) {
    if (typeof raw !== 'string') return null;
    try {
      const parsed = new URL(raw, location.origin);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return parsed.href;
      }
    } catch (_) {}
    return null;
  }

  function extLink(href, text, className = 'ai-hub-link-pill') {
    const valid = safeHref(href);
    if (!valid) return null;
    const a = el('a', className, text);
    a.href = valid;
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
    return a;
  }

  function shanghaiDateParts(iso) {
    const d = iso ? new Date(iso) : new Date();
    if (Number.isNaN(d.getTime())) return null;
    const fmt = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
    const map = {};
    fmt.formatToParts(d).forEach(p => { map[p.type] = p.value; });
    const key = `${map.year}-${map.month}-${map.day}`;
    const shObj = new Date(`${key}T${map.hour}:${map.minute}:00+08:00`);
    return {
      date: d,
      key,
      year: Number(map.year),
      month: Number(map.month),
      day: Number(map.day),
      hhmm: `${map.hour}:${map.minute}`,
      weekday: WEEKDAYS_ZH[shObj.getDay()] || '',
    };
  }

  function todayShanghaiKey() {
    return shanghaiDateParts(new Date().toISOString()).key;
  }

  function formatExactTime(iso) {
    const p = shanghaiDateParts(iso);
    if (!p) return iso || '';
    return `${p.year}/${p.month}/${p.day} ${p.hhmm}`;
  }

  function formatMonthDay(iso) {
    const p = shanghaiDateParts(iso);
    if (!p) return '—';
    return `${p.month}月${p.day}日`;
  }

  function formatShortTime(iso) {
    const p = shanghaiDateParts(iso);
    if (!p) return '';
    return `${p.month}/${p.day} ${p.hhmm}`;
  }

  function formatRelativeTime(iso) {
    if (!iso || typeof iso !== 'string') return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
    if (diffSec < 0) return formatExactTime(iso);
    if (diffSec < 60) return '刚刚';
    const diffMin = Math.floor(diffSec / 60);
    if (diffMin < 60) return `${diffMin} 分钟前`;
    const diffHour = Math.floor(diffMin / 60);
    if (diffHour < 24) return `${diffHour} 小时前`;
    const diffDay = Math.floor(diffHour / 24);
    if (diffDay < 7) return `${diffDay} 天前`;
    return formatMonthDay(iso);
  }

  function timeSpan(iso, prefix = '') {
    const rel = formatRelativeTime(iso);
    const exact = formatExactTime(iso);
    const span = el('span', '', (prefix ? prefix + ' ' : '') + (rel || exact));
    if (exact) span.title = '北京时间 ' + exact;
    return span;
  }

  function setStatus(meta, fallbackLabel) {
    if (!meta) {
      statusEl.textContent = fallbackLabel || '已同步';
      noticeEl.hidden = true;
      return;
    }
    const stamp = formatShortTime(meta.updatedAt);
    if (meta.unavailable) {
      statusEl.textContent = '暂时离线';
      noticeEl.textContent = '上游数据同步暂时受限，当前未获取到可用快照，请稍后刷新重试。';
      noticeEl.hidden = false;
    } else if (meta.stale) {
      statusEl.textContent = '缓存快照 · ' + (stamp || '近期');
      noticeEl.textContent = '当前展示最近一次同步的本地缓存快照，后台将在冷却结束后自动更新。';
      noticeEl.hidden = false;
    } else if (meta.revalidating) {
      statusEl.textContent = '同步中 · ' + (stamp || '最新');
      noticeEl.hidden = true;
    } else {
      statusEl.textContent = (meta.cached ? '已同步 · ' : '刚更新 · ') + (stamp || '最新');
      noticeEl.hidden = true;
    }
  }

  async function apiGet(url) {
    const resp = await fetch(url, {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: AbortSignal.timeout(15000),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || '请求未完成，请稍后重试');
    }
    return data;
  }

  function renderSkeleton(container, count = 3) {
    container.innerHTML = '';
    for (let i = 0; i < count; i += 1) {
      container.appendChild(el('div', 'ai-hub-skeleton'));
    }
  }

  function updateUrlParams(updates) {
    if (typeof history === 'undefined' || !history.replaceState) return;
    const url = new URL(location.href);
    Object.entries(updates).forEach(([k, v]) => {
      if (v === null || v === undefined || v === '') url.searchParams.delete(k);
      else url.searchParams.set(k, v);
    });
    history.replaceState(null, '', url.pathname + url.search);
  }

  // -------------------- Navigation & Tabs --------------------
  function syncHeading() {
    const titles = {
      selected: ['', '精选'],
      all: ['', '全部 AI 动态'],
      hot: ['实时热度', 'AI 热点榜'],
      leaderboard: ['', '大模型排行榜'],
      resets: ['', '额度重置监控'],
    };
    const [eyebrow, t] = titles[state.tab] || titles.selected;
    if (eyebrow) {
      viewEyebrowEl.innerHTML = '';
      viewEyebrowEl.className = 'ai-hub-eyebrow' + (state.tab === 'hot' ? ' is-hot' : '');
      if (state.tab === 'hot') viewEyebrowEl.appendChild(el('span', 'cr-dot-live'));
      viewEyebrowEl.appendChild(document.createTextNode(eyebrow));
      viewEyebrowEl.hidden = false;
    } else {
      viewEyebrowEl.hidden = true;
    }
    viewTitleEl.textContent = t;
    mainCol.classList.toggle('is-wide', state.tab === 'leaderboard' || state.tab === 'resets');
  }

  function syncTabsUI() {
    document.querySelectorAll('.ai-hub-nav-item').forEach(btn => {
      const matchTab = btn.dataset.tab === state.tab;
      const matchProd = btn.dataset.tab !== 'resets' || btn.dataset.product === state.resetProduct;
      const active = matchTab && matchProd;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    panels.feed.hidden = !(state.tab === 'selected' || state.tab === 'all');
    panels.hot.hidden = state.tab !== 'hot';
    panels.leaderboard.hidden = state.tab !== 'leaderboard';
    panels.resets.hidden = state.tab !== 'resets';
    syncHeading();
  }

  function switchTab(nextTab, { product = null, pushUrl = true, force = false } = {}) {
    if (!VALID_TABS.has(nextTab)) return;
    if (product && VALID_PRODUCTS.has(product)) {
      state.resetProduct = product;
    }
    state.tab = nextTab;
    syncTabsUI();
    if (pushUrl) {
      updateUrlParams({
        tab: nextTab,
        product: nextTab === 'resets' ? state.resetProduct : null,
      });
    }
    if (nextTab === 'selected' || nextTab === 'all') {
      syncFeedControls();
      if (force || !state.feed[nextTab].loaded) loadFeed(nextTab, { append: false });
    } else if (nextTab === 'hot') {
      if (force || !state.hot.loaded) loadHot();
    } else if (nextTab === 'leaderboard') {
      const key = state.leaderboard.mode === 'prices' ? 'prices' : state.leaderboard.board;
      if (force || !state.leaderboard.dataByBoard[key]) loadLeaderboard(key);
      else renderLeaderboard(state.leaderboard.dataByBoard[key]);
    } else if (nextTab === 'resets') {
      syncResetControls();
      showResets({ force });
    }
  }

  document.querySelectorAll('.ai-hub-nav-item').forEach(btn => {
    btn.addEventListener('click', () => {
      switchTab(btn.dataset.tab, { product: btn.dataset.product || null });
    });
  });

  refreshBtn.addEventListener('click', () => {
    switchTab(state.tab, { pushUrl: false, force: true });
  });

  document.addEventListener('keydown', e => {
    if (e.key !== '/' || e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = (document.activeElement?.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
    if (state.tab === 'selected' || state.tab === 'all') {
      e.preventDefault();
      feedSearchInput.focus();
    } else if (state.tab === 'leaderboard') {
      e.preventDefault();
      lbSearch.focus();
    }
  });

  // -------------------- 1. Feed (Selected / All) Timeline --------------------
  const feedList = document.getElementById('feed-list');
  const feedEmpty = document.getElementById('feed-empty');
  const feedMoreBtn = document.getElementById('feed-load-more');
  const feedSearchForm = document.getElementById('feed-search-form');
  const feedSearchInput = document.getElementById('feed-search-input');
  const feedSearchClear = document.getElementById('feed-search-clear');
  const feedFilterBar = document.getElementById('feed-filter-bar');
  const feedFilterSummary = document.getElementById('feed-filter-summary');
  const feedFilterReset = document.getElementById('feed-filter-reset');

  function currentFeedMode() {
    return state.tab === 'all' ? 'all' : 'selected';
  }

  function syncFeedControls() {
    const model = state.feed[currentFeedMode()];
    panels.feed.querySelectorAll('[data-window]').forEach(btn => {
      btn.classList.toggle('is-active', btn.dataset.window === model.window);
    });
    panels.feed.querySelectorAll('[data-category]').forEach(btn => {
      btn.classList.toggle('is-active', btn.dataset.category === model.category);
    });
    feedSearchInput.value = model.q;
    feedSearchClear.hidden = !model.q;
    const hasFilter = model.window !== '24h' || Boolean(model.category) || Boolean(model.q);
    feedFilterBar.hidden = !hasFilter;
    if (hasFilter) {
      const parts = [
        model.window === '7d' ? '近 7 天' : '24 小时',
        model.category ? CATEGORY_LABELS[model.category] : '',
        model.q ? `关键词“${model.q}”` : '',
        model.loaded ? `共 ${model.items.length} 条` : '',
      ].filter(Boolean);
      feedFilterSummary.textContent = '当前筛选：' + parts.join(' · ');
    }
  }

  function renderFeed(mode) {
    const model = state.feed[mode];
    syncFeedControls();
    feedList.innerHTML = '';
    if (!model.items.length) {
      feedEmpty.hidden = false;
      feedMoreBtn.hidden = true;
      return;
    }
    feedEmpty.hidden = true;

    // Group items chronologically by Shanghai calendar day (matching reference timeline)
    const groups = new Map();
    model.items.forEach(item => {
      const parts = shanghaiDateParts(item.publishedAt || item.discoveredAt);
      const dayKey = parts ? parts.key : 'recent';
      if (!groups.has(dayKey)) groups.set(dayKey, { parts, items: [] });
      groups.get(dayKey).items.push(item);
    });

    const todayKey = todayShanghaiKey();
    groups.forEach((group, dayKey) => {
      const sec = el('section', 'ai-hub-day-group');
      const bar = el('div', 'ai-hub-day-bar');
      const dayTitle = group.parts
        ? (dayKey === todayKey ? '今天 · ' : '') + `${group.parts.month} 月 ${group.parts.day} 日`
        : '近期动态';
      const toggleBtn = el('button', 'ai-hub-day-btn', dayTitle);
      toggleBtn.type = 'button';
      const chev = el('span', '', '⌄');
      toggleBtn.appendChild(chev);
      bar.appendChild(toggleBtn);
      const metaText = [group.parts?.weekday || '', `${group.items.length} 条`].filter(Boolean).join(' · ');
      bar.appendChild(el('span', 'ai-hub-day-meta num', metaText));
      sec.appendChild(bar);

      const rowsWrap = el('div', 'ai-hub-day-rows');
      toggleBtn.addEventListener('click', () => {
        rowsWrap.hidden = !rowsWrap.hidden;
        chev.textContent = rowsWrap.hidden ? '›' : '⌄';
      });

      group.items.forEach(item => {
        const row = el('div', 'ai-hub-timeline-row');
        const tsIso = item.publishedAt || item.discoveredAt;
        const p = shanghaiDateParts(tsIso);
        const timeCol = el('div', 'ai-hub-time-col', p ? p.hhmm : '');
        if (tsIso) timeCol.title = '北京时间 ' + formatExactTime(tsIso);
        row.appendChild(timeCol);

        const railCol = el('div', 'ai-hub-rail-col');
        railCol.appendChild(el('span', 'ai-hub-rail-dot'));
        row.appendChild(railCol);

        const card = el('article', 'hub-feed-card');
        const head = el('div', 'hub-feed-card-head');
        const metaLeft = el('div', 'ai-hub-card-top');
        if (item.sourceName) metaLeft.appendChild(el('span', '', item.sourceName));
        if (item.categoryLabel) metaLeft.appendChild(el('span', 'ai-hub-badge', item.categoryLabel));
        if (item.selected) metaLeft.appendChild(el('span', 'hub-featured-pill', '精选'));
        head.appendChild(metaLeft);

        if (typeof item.score === 'number') {
          const scorePill = el('span', 'hub-score-pill');
          scorePill.appendChild(el('span', '', '综合评分'));
          scorePill.appendChild(el('span', 'hub-score-pill-sep'));
          scorePill.appendChild(el('strong', '', item.score));
          head.appendChild(scorePill);
        }
        card.appendChild(head);

        const h3 = el('h3', 'ai-hub-card-title');
        const titleText = item.title || '未命名资讯';
        const titleLink = extLink(item.originalUrl, `${titleText} ↗`, '');
        if (titleLink) h3.appendChild(titleLink);
        else h3.textContent = titleText;
        card.appendChild(h3);

        if (item.summary) {
          card.appendChild(el('p', 'ai-hub-card-summary', item.summary));
        }
        if (item.reason && mode === 'selected') {
          card.appendChild(el('p', 'ai-hub-card-note', item.reason));
        }

        row.appendChild(card);
        rowsWrap.appendChild(row);
      });

      sec.appendChild(rowsWrap);
      feedList.appendChild(sec);
    });

    feedMoreBtn.hidden = !model.nextCursor;
    feedMoreBtn.disabled = false;
  }

  async function loadFeed(mode, { append = false } = {}) {
    const model = state.feed[mode];
    if (!append) {
      model.nextCursor = null;
      renderSkeleton(feedList, 4);
      feedEmpty.hidden = true;
      feedMoreBtn.hidden = true;
    } else {
      feedMoreBtn.disabled = true;
    }
    const params = new URLSearchParams({ mode, window: model.window, limit: '20' });
    if (model.category) params.set('category', model.category);
    if (model.q) params.set('q', model.q);
    if (append && model.nextCursor) params.set('cursor', model.nextCursor);
    try {
      const data = await apiGet('/api/ai-hub/items?' + params.toString());
      const incoming = Array.isArray(data.items) ? data.items : [];
      model.items = append ? model.items.concat(incoming) : incoming;
      model.nextCursor = data.page?.hasMore ? data.page.nextCursor : null;
      model.loaded = true;
      setStatus(data.meta);
      renderFeed(mode);
    } catch (err) {
      if (!append) feedList.innerHTML = '';
      feedEmpty.hidden = false;
      feedEmpty.textContent = err.message || '加载失败';
      statusEl.textContent = '加载失败';
    }
  }

  panels.feed.querySelectorAll('[data-window]').forEach(btn => {
    btn.addEventListener('click', () => {
      const mode = currentFeedMode();
      state.feed[mode].window = btn.dataset.window;
      syncFeedControls();
      loadFeed(mode);
    });
  });

  panels.feed.querySelectorAll('[data-category]').forEach(btn => {
    btn.addEventListener('click', () => {
      const mode = currentFeedMode();
      state.feed[mode].category = btn.dataset.category;
      syncFeedControls();
      loadFeed(mode);
    });
  });

  feedSearchForm.addEventListener('submit', e => {
    e.preventDefault();
    const mode = currentFeedMode();
    const q = feedSearchInput.value.trim();
    if (q && q.length < 2) {
      if (typeof showToast === 'function') showToast('请输入至少 2 个字符进行检索', 'warning');
      return;
    }
    state.feed[mode].q = q;
    syncFeedControls();
    loadFeed(mode);
  });

  feedSearchClear.addEventListener('click', () => {
    const mode = currentFeedMode();
    state.feed[mode].q = '';
    syncFeedControls();
    loadFeed(mode);
  });

  feedFilterReset.addEventListener('click', () => {
    const mode = currentFeedMode();
    state.feed[mode].window = '24h';
    state.feed[mode].category = '';
    state.feed[mode].q = '';
    syncFeedControls();
    loadFeed(mode);
  });

  feedMoreBtn.addEventListener('click', () => {
    loadFeed(currentFeedMode(), { append: true });
  });

  // -------------------- 2. Hot Topics Bento + No.04-10 List --------------------
  const hotBento = document.getElementById('hot-bento');
  const hotRestHead = document.getElementById('hot-rest-head');
  const hotRestCard = document.getElementById('hot-rest-card');
  const hotRestList = document.getElementById('hot-rest-list');
  const hotEmpty = document.getElementById('hot-empty');

  async function loadHot() {
    renderSkeleton(hotBento, 3);
    hotRestHead.hidden = true;
    hotRestCard.hidden = true;
    hotEmpty.hidden = true;
    try {
      const data = await apiGet('/api/ai-hub/hot-topics');
      state.hot.items = Array.isArray(data.items) ? data.items : [];
      state.hot.loaded = true;
      setStatus(data.meta);
      renderHot();
    } catch (err) {
      hotBento.innerHTML = '';
      hotEmpty.hidden = false;
      hotEmpty.textContent = err.message || '热点加载失败';
    }
  }

  function appendSourcePills(container, names, limit = 5) {
    if (!Array.isArray(names) || !names.length) return;
    const pills = el('div', 'ai-hub-hot-sources');
    names.slice(0, limit).forEach(name => pills.appendChild(el('span', 'ai-hub-badge', name)));
    if (names.length > limit) {
      const moreBtn = el('button', 'ai-hub-badge', `+${names.length - limit}`);
      moreBtn.type = 'button';
      moreBtn.style.cursor = 'pointer';
      moreBtn.addEventListener('click', () => {
        moreBtn.remove();
        names.slice(limit).forEach(name => pills.appendChild(el('span', 'ai-hub-badge', name)));
      });
      pills.appendChild(moreBtn);
    }
    container.appendChild(pills);
  }

  function renderHot() {
    hotBento.innerHTML = '';
    hotRestList.innerHTML = '';
    if (!state.hot.items.length) {
      hotRestHead.hidden = true;
      hotRestCard.hidden = true;
      hotEmpty.hidden = false;
      return;
    }
    hotEmpty.hidden = true;
    const maxHeat = Math.max(
      1,
      ...state.hot.items.map(it => it.participantCount || it.signalCount || it.sourceCount || 1)
    );

    const top3 = state.hot.items.slice(0, 3);
    const rest = state.hot.items.slice(3);

    top3.forEach(item => {
      const card = el('article', 'hub-bento-card' + (item.rank === 1 ? ' is-rank1' : ''));
      const mainPart = el('div');

      const top = el('div', 'hub-bento-top');
      const left = el('div', 'ai-hub-card-top');
      const rankSpan = el('span', `hub-rank-mono r${item.rank}`, `NO.${String(item.rank).padStart(2, '0')}`);
      left.appendChild(rankSpan);
      if (item.rank === 1) left.appendChild(el('span', 'ai-hub-badge ai-hub-badge-warn', '持续发酵'));
      if (item.sourceName) left.appendChild(el('span', 'ai-hub-badge', item.sourceName));
      top.appendChild(left);
      if (item.latestAt) top.appendChild(timeSpan(item.latestAt));
      mainPart.appendChild(top);

      const h3 = el('h3', 'hub-bento-title');
      if (item.storyId) {
        const titleBtn = el('button', 'ai-hub-model-btn', item.title);
        titleBtn.type = 'button';
        titleBtn.addEventListener('click', () => openStoryDrawer(item.storyId, item.title));
        h3.appendChild(titleBtn);
      } else {
        h3.textContent = item.title;
      }
      mainPart.appendChild(h3);

      appendSourcePills(mainPart, item.sourceNames, item.rank === 1 ? 3 : 2);
      card.appendChild(mainPart);

      const foot = el('div', 'hub-heat-metric');
      const actions = el('div', 'ai-hub-card-top');
      if (item.storyId) {
        const btn = el('button', 'hub-pill-btn', '事件时间线与综述');
        btn.type = 'button';
        btn.addEventListener('click', () => openStoryDrawer(item.storyId, item.title));
        actions.appendChild(btn);
      }
      const out = extLink(item.originalUrl, '原文 ↗');
      if (out) actions.appendChild(out);
      foot.appendChild(actions);

      const heatScore = item.participantCount || item.signalCount || item.sourceCount || 0;
      const heatBox = el('div', 'hub-heat-num');
      heatBox.appendChild(el('strong', '', heatScore));
      heatBox.appendChild(el('span', '', `${item.sourceCount || 0} 信源 · ${item.signalCount || 0} 信号`));
      foot.appendChild(heatBox);

      card.appendChild(foot);
      hotBento.appendChild(card);
    });

    hotRestHead.hidden = !rest.length;
    hotRestCard.hidden = !rest.length;
    rest.forEach(item => {
      const row = el('div', 'ai-hub-hot-rest-row');
      row.appendChild(el('div', 'ai-hub-hot-rest-rank', String(item.rank).padStart(2, '0')));

      const mid = el('div');
      const h3 = el('h3', 'ai-hub-card-title');
      h3.style.marginTop = '0';
      if (item.storyId) {
        const titleBtn = el('button', 'ai-hub-model-btn', item.title);
        titleBtn.type = 'button';
        titleBtn.addEventListener('click', () => openStoryDrawer(item.storyId, item.title));
        h3.appendChild(titleBtn);
      } else {
        h3.textContent = item.title;
      }
      mid.appendChild(h3);

      const meta = el('div', 'ai-hub-card-top');
      meta.style.marginTop = '5px';
      if (item.sourceName) meta.appendChild(el('span', '', item.sourceName));
      meta.appendChild(el('span', '', `${item.sourceCount || 0} 个信源 · ${item.signalCount || 0} 条信号`));
      if (item.latestAt) meta.appendChild(timeSpan(item.latestAt));
      const out = extLink(item.originalUrl, '原文 ↗');
      if (out) meta.appendChild(out);
      mid.appendChild(meta);
      row.appendChild(mid);

      const right = el('div', 'hub-heat-num');
      const heatScore = item.participantCount || item.signalCount || item.sourceCount || 0;
      right.appendChild(el('strong', '', heatScore));
      const bar = el('div', 'ai-hub-heat-bar');
      const fill = el('span');
      fill.style.width = Math.max(12, Math.round((heatScore / maxHeat) * 100)) + '%';
      bar.appendChild(fill);
      right.appendChild(bar);
      row.appendChild(right);

      hotRestList.appendChild(row);
    });
  }

  // -------------------- Drawer (Story Timeline / Model Details) --------------------
  const drawerBackdrop = document.getElementById('ai-hub-drawer-backdrop');
  const drawerKicker = document.getElementById('ai-hub-drawer-kicker');
  const drawerTitle = document.getElementById('ai-hub-drawer-title');
  const drawerBody = document.getElementById('ai-hub-drawer-body');
  const drawerClose = document.getElementById('ai-hub-drawer-close');

  function openDrawer(kicker, title) {
    drawerKicker.textContent = kicker;
    drawerTitle.textContent = title;
    drawerBody.innerHTML = '';
    drawerBody.appendChild(el('div', 'ai-hub-skeleton'));
    drawerBackdrop.hidden = false;
    drawerClose.focus();
  }

  function closeDrawer() {
    drawerBackdrop.hidden = true;
    updateUrlParams({ story: null, model: null });
  }

  drawerClose.addEventListener('click', closeDrawer);
  drawerBackdrop.addEventListener('click', e => {
    if (e.target === drawerBackdrop) closeDrawer();
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !drawerBackdrop.hidden) closeDrawer();
  });

  async function openStoryDrawer(storyId, fallbackTitle) {
    updateUrlParams({ story: storyId, model: null });
    openDrawer('事件综述与报道时间线', fallbackTitle || '事件详情');
    try {
      const data = await apiGet('/api/ai-hub/stories/' + encodeURIComponent(storyId));
      const story = data.story;
      if (!story) throw new Error('暂无该事件详情');
      drawerTitle.textContent = story.title || fallbackTitle;
      drawerBody.innerHTML = '';

      const metaRow = el('div', 'ai-hub-card-top');
      metaRow.appendChild(el('span', 'ai-hub-badge ai-hub-badge-accent', story.status === 'settled' ? '已沉淀' : '持续进展中'));
      metaRow.appendChild(el('span', '', `${story.sourceCount} 个信源 · ${story.reportCount} 篇报道`));
      if (story.latestAt) metaRow.appendChild(timeSpan(story.latestAt, '更新'));
      drawerBody.appendChild(metaRow);

      if (story.digest) {
        const box = el('section');
        box.appendChild(el('h3', '', 'AI 事件综述'));
        box.appendChild(el('div', 'ai-hub-digest', story.digest));
        drawerBody.appendChild(box);
      }

      if (Array.isArray(story.reports) && story.reports.length) {
        const repSec = el('section');
        repSec.appendChild(el('h3', '', '报道时间线'));
        const list = el('div', 'ai-hub-timeline-list');
        story.reports.forEach(rep => {
          const item = el('div', 'ai-hub-timeline-item');
          const head = el('div', 'ai-hub-card-top');
          if (rep.sourceName) head.appendChild(el('span', 'ai-hub-badge', rep.sourceName));
          if (rep.firstParty) head.appendChild(el('span', 'ai-hub-badge ai-hub-badge-success', '一手信源'));
          if (rep.publishedAt) head.appendChild(timeSpan(rep.publishedAt));
          item.appendChild(head);
          item.appendChild(el('strong', '', rep.title));
          if (rep.summary) item.appendChild(el('p', 'ai-hub-card-summary', rep.summary));
          const link = extLink(rep.originalUrl, '查看原文 ↗');
          if (link) {
            const wrap = el('div');
            wrap.style.marginTop = '8px';
            wrap.appendChild(link);
            item.appendChild(wrap);
          }
          list.appendChild(item);
        });
        repSec.appendChild(list);
        drawerBody.appendChild(repSec);
      }

      const neighbors = [].concat(story.storyline || [], story.related || []);
      if (neighbors.length) {
        const nSec = el('section');
        nSec.appendChild(el('h3', '', '关联事件'));
        const nWrap = el('div', 'ai-hub-neighbor-list');
        neighbors.forEach(nb => {
          const btn = el('button', 'hub-pill-btn', nb.title);
          btn.type = 'button';
          btn.addEventListener('click', () => openStoryDrawer(nb.storyId, nb.title));
          nWrap.appendChild(btn);
        });
        nSec.appendChild(nWrap);
        drawerBody.appendChild(nSec);
      }
    } catch (err) {
      drawerBody.innerHTML = '';
      drawerBody.appendChild(el('div', 'ai-hub-empty', err.message || '事件详情加载失败'));
    }
  }

  // -------------------- 3. Model Leaderboard --------------------
  const lbSearch = document.getElementById('lb-search');
  const lbVendor = document.getElementById('lb-vendor');
  const lbSort = document.getElementById('lb-sort');
  const lbMeta = document.getElementById('lb-meta');
  const lbBoardHeading = document.getElementById('lb-board-heading');
  const lbBoardCount = document.getElementById('lb-board-count');
  const lbThead = document.getElementById('lb-thead');
  const lbTbody = document.getElementById('lb-tbody');
  const lbEmpty = document.getElementById('lb-empty');
  const lbUnrankedDetails = document.getElementById('lb-unranked-details');
  const lbUnrankedTbody = document.getElementById('lb-unranked-tbody');
  const lbNotesDetails = document.getElementById('lb-notes-details');
  const lbNotesList = document.getElementById('lb-notes-list');

  panels.leaderboard.querySelectorAll('[data-board]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.leaderboard.board = btn.dataset.board;
      state.leaderboard.mode = 'rank';
      panels.leaderboard.querySelectorAll('[data-board]').forEach(b => b.classList.toggle('is-active', b === btn));
      panels.leaderboard.querySelectorAll('[data-lb-mode]').forEach(b => b.classList.toggle('is-active', b.dataset.lbMode === 'rank'));
      loadLeaderboard(state.leaderboard.board);
    });
  });

  panels.leaderboard.querySelectorAll('[data-lb-mode]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.leaderboard.mode = btn.dataset.lbMode;
      panels.leaderboard.querySelectorAll('[data-lb-mode]').forEach(b => b.classList.toggle('is-active', b === btn));
      const key = state.leaderboard.mode === 'prices' ? 'prices' : state.leaderboard.board;
      if (state.leaderboard.dataByBoard[key]) renderLeaderboard(state.leaderboard.dataByBoard[key]);
      else loadLeaderboard(key);
    });
  });

  [lbSearch, lbVendor, lbSort].forEach(ctrl => {
    ctrl.addEventListener('input', renderLeaderboardTable);
    ctrl.addEventListener('change', renderLeaderboardTable);
  });

  function syncLeaderboardSortOptions(isPrices) {
    const prev = lbSort.value;
    const options = isPrices
      ? [
          ['rank', '按默认名次'],
          ['score_desc', '按综合评分 ↓'],
          ['blended_asc', '按一般用量折算价 ↑'],
          ['price_asc', '按输入价格 ↑'],
        ]
      : [
          ['rank', '按默认名次'],
          ['score_desc', '按综合评分 ↓'],
          ['price_asc', '按输入价格 ↑'],
          ['date_desc', '按发布时间 ↓'],
        ];
    lbSort.innerHTML = '';
    options.forEach(([val, text]) => {
      const opt = el('option', '', text);
      opt.value = val;
      lbSort.appendChild(opt);
    });
    if (options.some(([val]) => val === prev)) lbSort.value = prev;
  }

  async function loadLeaderboard(boardKey) {
    lbMeta.textContent = '正在加载榜单数据…';
    lbTbody.innerHTML = '';
    lbEmpty.hidden = true;
    try {
      const data = await apiGet('/api/ai-hub/leaderboard?board=' + encodeURIComponent(boardKey));
      state.leaderboard.dataByBoard[boardKey] = data;
      setStatus(data.meta);
      renderLeaderboard(data);
    } catch (err) {
      lbMeta.textContent = err.message || '模型榜加载失败';
      lbEmpty.hidden = false;
    }
  }

  function renderLeaderboard(data) {
    const isPrices = data.board === 'prices';
    syncLeaderboardSortOptions(isPrices);
    lbBoardHeading.textContent = data.boardLabel || data.title || '综合榜';
    lbBoardCount.textContent = `${(data.rows || []).length} 个模型`;

    const prevVendor = lbVendor.value;
    lbVendor.innerHTML = '<option value="">全部厂商</option>';
    (data.vendors || []).forEach(v => {
      const opt = el('option', '', v);
      opt.value = v;
      lbVendor.appendChild(opt);
    });
    if ((data.vendors || []).includes(prevVendor)) lbVendor.value = prevVendor;

    const bits = [data.evaluationSummary || '', data.updatedAtText ? data.updatedAtText + ' 更新' : ''].filter(Boolean).join(' · ');
    lbMeta.textContent = bits;

    const unranked = Array.isArray(data.unranked) ? data.unranked : [];
    lbUnrankedDetails.hidden = !unranked.length;
    lbUnrankedTbody.innerHTML = '';
    unranked.forEach(row => {
      const tr = el('tr');
      const tdName = el('td');
      if (row.slug) {
        const btn = el('button', 'ai-hub-model-btn', row.model);
        btn.type = 'button';
        btn.addEventListener('click', () => openModelDrawer(row.slug, row.model));
        tdName.appendChild(btn);
      } else {
        tdName.textContent = row.model;
      }
      tr.appendChild(tdName);
      tr.appendChild(el('td', '', row.vendor));
      tr.appendChild(el('td', '', row.scoreText || '—'));
      tr.appendChild(el('td', '', row.reason || '—'));
      lbUnrankedTbody.appendChild(tr);
    });

    const notes = Array.isArray(data.notes) ? data.notes : [];
    lbNotesDetails.hidden = !notes.length;
    lbNotesList.innerHTML = '';
    notes.forEach(note => lbNotesList.appendChild(el('li', '', note)));

    renderLeaderboardTable();
  }

  function renderLeaderboardTable() {
    const key = state.leaderboard.mode === 'prices' ? 'prices' : state.leaderboard.board;
    const data = state.leaderboard.dataByBoard[key];
    if (!data) return;
    const isPrices = data.board === 'prices';
    const q = lbSearch.value.trim().toLowerCase();
    const vendor = lbVendor.value;
    const sortMode = lbSort.value;

    let rows = (data.rows || []).filter(r => {
      if (vendor && r.vendor !== vendor) return false;
      if (q && !(String(r.model || '').toLowerCase().includes(q) || String(r.vendor || '').toLowerCase().includes(q))) {
        return false;
      }
      return true;
    });

    if (sortMode === 'score_desc') {
      rows.sort((a, b) => (b.score ?? -1) - (a.score ?? -1));
    } else if (sortMode === 'blended_asc' && isPrices) {
      rows.sort((a, b) => (a.blendedValue ?? 1e9) - (b.blendedValue ?? 1e9));
    } else if (sortMode === 'price_asc') {
      rows.sort((a, b) => (a.inputPriceRmb ?? 1e9) - (b.inputPriceRmb ?? 1e9));
    } else if (sortMode === 'date_desc' && !isPrices) {
      rows.sort((a, b) => String(b.releaseDate || '').localeCompare(String(a.releaseDate || '')));
    } else {
      rows.sort((a, b) => (a.rank ?? 9999) - (b.rank ?? 9999));
    }

    lbThead.innerHTML = '';
    const headTr = el('tr');
    const cols = isPrices
      ? ['名次', '模型', '输入', '输出', '缓存命中', '折算参考', '上下文', '综合评分', '官方价目表']
      : ['名次', '模型', '输入价格 / 百万 Token', '输出价格 / 百万 Token', '综合评分'];
    cols.forEach(c => headTr.appendChild(el('th', '', c)));
    lbThead.appendChild(headTr);

    lbTbody.innerHTML = '';
    if (!rows.length) {
      lbEmpty.hidden = false;
      return;
    }
    lbEmpty.hidden = true;

    rows.forEach(row => {
      const tr = el('tr');
      const tdRank = el('td', 'num', row.rank != null ? String(row.rank).padStart(2, '0') : '—');
      tr.appendChild(tdRank);

      const tdModel = el('td');
      const mWrap = el('div', 'hub-model-cell');
      mWrap.appendChild(el('span', 'hub-vendor-mark', (row.vendor || 'A').slice(0, 1).toUpperCase()));
      const mInfo = el('div');
      if (row.slug) {
        const btn = el('button', 'ai-hub-model-btn', row.model);
        btn.type = 'button';
        btn.addEventListener('click', () => openModelDrawer(row.slug, row.model));
        mInfo.appendChild(btn);
      } else {
        mInfo.appendChild(el('strong', '', row.model));
      }
      const subText = [row.vendor, row.releaseDate].filter(Boolean).join(' · ');
      if (subText) mInfo.appendChild(el('div', 'hub-model-sub', subText));
      mWrap.appendChild(mInfo);
      tdModel.appendChild(mWrap);
      tr.appendChild(tdModel);

      if (isPrices) {
        tr.appendChild(el('td', 'num', row.inputPrice || '—'));
        tr.appendChild(el('td', 'num', row.outputPrice || '—'));
        tr.appendChild(el('td', 'num', row.cacheHitPrice || '—'));
        tr.appendChild(el('td', 'num', row.blendedPrice || '—'));
        tr.appendChild(el('td', 'num', row.contextWindow || '—'));
        tr.appendChild(el('td', 'hub-lb-score', row.scoreText || '—'));
        const tdUrl = el('td');
        const official = extLink(row.officialPriceUrl, '官网 ↗');
        if (official) tdUrl.appendChild(official);
        else tdUrl.textContent = '—';
        tr.appendChild(tdUrl);
      } else {
        const inCell = el('td', 'num', row.inputPriceRmb != null ? `¥${row.inputPriceRmb}` : '—');
        if (row.inputPriceUsd != null) inCell.title = `原价 $${row.inputPriceUsd} / 百万 Token`;
        const outCell = el('td', 'num', row.outputPriceRmb != null ? `¥${row.outputPriceRmb}` : '—');
        if (row.outputPriceUsd != null) outCell.title = `原价 $${row.outputPriceUsd} / 百万 Token`;
        tr.appendChild(inCell);
        tr.appendChild(outCell);
        tr.appendChild(el('td', 'hub-lb-score', row.scoreText || '—'));
      }
      lbTbody.appendChild(tr);
    });
  }

  async function openModelDrawer(slug, fallbackName) {
    updateUrlParams({ model: slug, story: null });
    openDrawer('模型评测与官方定价详情', fallbackName || slug);
    try {
      const data = await apiGet('/api/ai-hub/leaderboard/model/' + encodeURIComponent(slug));
      const m = data.model;
      if (!m) throw new Error('暂无该模型详细评测');
      drawerTitle.textContent = m.title || fallbackName;
      drawerBody.innerHTML = '';

      if (m.summary) drawerBody.appendChild(el('div', 'ai-hub-digest', m.summary));

      const meta = m.meta || {};
      const badges = el('div', 'ai-hub-card-top');
      if (meta.vendor) badges.appendChild(el('span', 'ai-hub-badge ai-hub-badge-accent', '厂商：' + meta.vendor));
      if (meta.releaseDate) badges.appendChild(el('span', 'ai-hub-badge', '发布：' + meta.releaseDate));
      if (meta.contextWindow) badges.appendChild(el('span', 'ai-hub-badge', '上下文：' + meta.contextWindow));
      if (meta.openWeights) badges.appendChild(el('span', 'ai-hub-badge', '开源权重：' + meta.openWeights));
      drawerBody.appendChild(badges);

      const pricing = m.pricing || {};
      if (pricing.input || pricing.output) {
        const pSec = el('section', 'cr-quote-card');
        pSec.appendChild(el('h3', '', '官方 API 价格（每百万 Token）'));
        pSec.appendChild(el('p', 'ai-hub-card-summary', `输入：${pricing.input || '—'} · 输出：${pricing.output || '—'} · 缓存命中：${pricing.cacheHit || '—'}`));
        const official = extLink(pricing.officialPriceUrl, '查看官方价格页 ↗');
        if (official) pSec.appendChild(official);
        drawerBody.appendChild(pSec);
      }

      if (Array.isArray(m.boardRanks) && m.boardRanks.length) {
        const rSec = el('section');
        rSec.appendChild(el('h3', '', '分领域排名'));
        const wrap = el('div', 'ai-hub-table-wrap');
        const tbl = el('table', 'ai-hub-table');
        tbl.style.minWidth = '0';
        const thead = el('thead');
        const htr = el('tr');
        ['榜单', '名次', '综合评分', '评测数'].forEach(h => htr.appendChild(el('th', '', h)));
        thead.appendChild(htr);
        tbl.appendChild(thead);
        const tbody = el('tbody');
        m.boardRanks.forEach(b => {
          const tr = el('tr');
          tr.appendChild(el('td', '', b.board));
          tr.appendChild(el('td', 'num', b.rank ?? '—'));
          tr.appendChild(el('td', 'num', b.scoreText || '—'));
          tr.appendChild(el('td', 'num', b.benchmarkCount ?? '—'));
          tbody.appendChild(tr);
        });
        tbl.appendChild(tbody);
        wrap.appendChild(tbl);
        rSec.appendChild(wrap);
        drawerBody.appendChild(rSec);
      }

      if (Array.isArray(m.benchmarkGroups) && m.benchmarkGroups.length) {
        m.benchmarkGroups.forEach((group, idx) => {
          const det = el('details', 'ai-hub-details');
          if (idx === 0) det.open = true;
          det.appendChild(el('summary', '', `${group.name}（${(group.benchmarks || []).length} 项）`));
          const wrap = el('div', 'ai-hub-table-wrap');
          wrap.style.marginTop = '10px';
          const tbl = el('table', 'ai-hub-table');
          tbl.style.minWidth = '0';
          const thead = el('thead');
          const htr = el('tr');
          ['评测', '机构', '公布成绩', '折算分', '原榜名次'].forEach(h => htr.appendChild(el('th', '', h)));
          thead.appendChild(htr);
          tbl.appendChild(thead);
          const tbody = el('tbody');
          (group.benchmarks || []).forEach(bm => {
            const tr = el('tr');
            const tdName = el('td');
            const link = extLink(bm.url, bm.name, 'ai-hub-link-pill');
            if (link) tdName.appendChild(link);
            else tdName.textContent = bm.name;
            if (bm.description) tdName.title = bm.description;
            tr.appendChild(tdName);
            tr.appendChild(el('td', '', bm.org || '—'));
            tr.appendChild(el('td', 'num', bm.rawScore || '—'));
            tr.appendChild(el('td', 'num', bm.normalizedScore || '—'));
            tr.appendChild(el('td', 'num', bm.sourceRank || '—'));
            tbody.appendChild(tr);
          });
          tbl.appendChild(tbody);
          wrap.appendChild(tbl);
          det.appendChild(wrap);
          drawerBody.appendChild(det);
        });
      }
    } catch (err) {
      drawerBody.innerHTML = '';
      drawerBody.appendChild(el('div', 'ai-hub-empty', err.message || '模型详情加载失败'));
    }
  }

  // -------------------- 4. Reset Monitor (Compact Panel + Collapsible History) --------------------
  const resetsHero = document.getElementById('resets-hero');
  const resetsHistoryDetails = document.getElementById('resets-history-details');
  const resetsHistorySummary = document.getElementById('resets-history-summary');
  const resetsHistoryBody = document.getElementById('resets-history-body');
  const resetRequests = new Set();
  const resetsStatsWrap = document.getElementById('resets-stats-wrap');
  const resetsStats = document.getElementById('resets-stats');
  const resetsCalTitle = document.getElementById('resets-calendar-title');
  const resetsCalSummary = document.getElementById('resets-calendar-summary');
  const resetsCalGrid = document.getElementById('resets-calendar-grid');
  const resetsCalLegend = document.getElementById('resets-calendar-legend');
  const resetsDayDetail = document.getElementById('resets-day-detail');
  const resetsTimeline = document.getElementById('resets-timeline');
  const resetsEmpty = document.getElementById('resets-empty');

  function stopResetCountdown() {
    if (state.resets.countdownTimer) {
      clearInterval(state.resets.countdownTimer);
      state.resets.countdownTimer = null;
    }
  }

  function pad2(n) {
    return String(Math.max(0, Math.floor(n))).padStart(2, '0');
  }

  function formatHardCountdown(targetIso) {
    const targetMs = new Date(targetIso).getTime();
    if (Number.isNaN(targetMs)) return { reached: false, text: '时间格式无效' };
    const diffMs = targetMs - Date.now();
    if (diffMs <= 0) {
      return { reached: true, text: '重置时间已到，等待额度恢复确认' };
    }
    const totalMins = Math.floor(diffMs / 60000);
    const days = Math.floor(totalMins / 1440);
    const hours = Math.floor((totalMins % 1440) / 60);
    const mins = totalMins % 60;
    return {
      reached: false,
      text: `距离硬重置还有 ${pad2(days)}天 ${pad2(hours)}小时 ${pad2(mins)}分钟`,
    };
  }

  function formatShanghaiDateTime(isoStr) {
    if (!isoStr) return '—';
    const m = String(isoStr).match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (m) return `${m[1]}年${Number(m[2])}月${Number(m[3])}日`;
    const p = shanghaiDateParts(isoStr);
    return p ? `${p.year}年${p.month}月${p.day}日 ${p.hhmm}` : String(isoStr);
  }

  function syncResetControls() {
    panels.resets.querySelectorAll('[data-reset-product]').forEach(btn => {
      btn.classList.toggle('is-active', btn.dataset.resetProduct === state.resetProduct);
    });
  }

  panels.resets.querySelectorAll('[data-reset-product]').forEach(btn => {
    btn.addEventListener('click', () => {
      const prod = btn.dataset.resetProduct;
      if (!VALID_PRODUCTS.has(prod)) return;
      state.resetProduct = prod;
      state.resets.selectedDate = null;
      state.resets.calYear = null;
      state.resets.calMonth = null;
      syncTabsUI();
      syncResetControls();
      updateUrlParams({ tab: 'resets', product: prod });
      showResets();
    });
  });

  if (resetsHistoryDetails) {
    resetsHistoryDetails.addEventListener('toggle', () => {
      if (resetsHistoryDetails.open && state.tab === 'resets') showResets();
    });
  }

  function isPendingEvent(ev) {
    return ev && (ev.status === 'announced' || ev.status === 'in_progress' || ev.status === 'expired_unconfirmed' || ev.status === 'likely_completed');
  }

  function eventDateKey(ev) {
    const raw = ev.occurredOn || ev.confirmedAt || ev.estimate?.from || ev.schedule?.from || ev.reportedAt || ev.createdAt;
    if (typeof raw === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
    const p = shanghaiDateParts(raw);
    return p ? p.key : null;
  }

  function eventShortPill(ev) {
    if (ev.status === 'likely_completed') return '待确认';
    if (isPendingEvent(ev)) {
      if (ev.status === 'in_progress') return '进行中';
      return '待生效';
    }
    return ev.type === 'reset_credit' ? '发重置卡' : '额度重置';
  }

  function eventToneClass(ev) {
    if (isPendingEvent(ev)) return 'tone-pending';
    return ev.type === 'reset_credit' ? 'tone-credit' : 'tone-reset';
  }

  function renderCompactAnnouncementCard(ev) {
    const card = el('article', 'hub-feed-card cr-compact-card');
    const top = el('div', 'ai-hub-card-top');
    const typeLabel = ev.type === 'reset_credit' ? '发重置卡' : '全员重置';
    const badgeCls = isPendingEvent(ev)
      ? 'ai-hub-badge ai-hub-badge-warn'
      : (ev.type === 'reset_credit' ? 'ai-hub-badge ai-hub-badge-accent' : 'ai-hub-badge ai-hub-badge-success');
    top.appendChild(el('span', badgeCls, typeLabel));
    const statusMap = {
      confirmed: '已确认',
      likely_completed: '疑似完成（待确认）',
      in_progress: '预计重置中',
      announced: '已预告',
      expired_unconfirmed: '待确认',
    };
    top.appendChild(el('span', 'ai-hub-badge', statusMap[ev.status] || ev.status || '—'));
    const pubTs = ev.confirmedAt || ev.reportedAt || ev.createdAt;
    if (pubTs) top.appendChild(timeSpan(pubTs));
    card.appendChild(top);

    card.appendChild(el('h3', 'ai-hub-card-title', ev.title || typeLabel));

    const firstPost = ev.posts?.[0];
    const summaryText = firstPost?.text || firstPost?.originalText || ev.estimate?.label || '';
    if (summaryText) {
      card.appendChild(el('p', 'cr-compact-summary', summaryText));
    }

    const links = el('div', 'cr-compact-links');
    const origLink = extLink(firstPost?.originalUrl, '查看原始公告 ↗');
    if (origLink) links.appendChild(origLink);
    if (links.childNodes.length) card.appendChild(links);

    return card;
  }

  function latestEventDateKey(events) {
    let best = null;
    (events || []).forEach(ev => {
      const dk = eventDateKey(ev);
      if (dk && (!best || dk > best)) best = dk;
    });
    return best;
  }

  function renderHeroQuoteCard(post, stageLabel) {
    const card = el('aside', 'cr-quote-card');
    const head = el('div', 'cr-quote-head');

    const authorWrap = el('div', 'cr-quote-author');
    const handle = post.author || '';
    authorWrap.appendChild(el('span', 'cr-avatar', (handle || '官').slice(0, 1).toUpperCase()));
    const authorMeta = el('div', 'cr-quote-author-meta');
    authorMeta.appendChild(el('strong', '', handle || '官方消息'));
    if (handle) authorMeta.appendChild(el('span', '', `@${handle}`));
    authorWrap.appendChild(authorMeta);
    head.appendChild(authorWrap);

    if (stageLabel) head.appendChild(el('span', 'cr-stage-pill', stageLabel));
    card.appendChild(head);

    const bodyText = post.text || post.originalText || '';
    if (bodyText) {
      card.appendChild(el('p', 'cr-quote-text', bodyText));
    }

    const foot = el('div', 'cr-quote-foot');
    foot.appendChild(el('span', '', post.publishedAt ? formatShortTime(post.publishedAt) : ''));
    const xLink = extLink(post.originalUrl, '在 X 查看 ↗', 'ai-hub-link-pill');
    if (xLink) foot.appendChild(xLink);
    card.appendChild(foot);

    if (post.originalText && post.originalText !== post.text) {
      const origDet = el('details', 'cr-quote-orig');
      origDet.appendChild(el('summary', '', '英文原文'));
      origDet.appendChild(el('p', '', post.originalText));
      card.appendChild(origDet);
    }
    return card;
  }

  function renderResetsHero(data) {
    stopResetCountdown();
    resetsHero.innerHTML = '';
    const eff = data.effective || {};
    const statusObj = eff.status || { code: 'idle', label: '暂无待重置预告' };
    const lastReset = eff.lastReset || { value: null, source: 'none', sourceLabel: '暂无可靠记录' };
    const hardReset = eff.hardReset || { enabled: false };
    const pendingEv = eff.pendingEvent || null;
    const latestConfirmedEv = eff.latestConfirmedEvent || null;
    const isPending = ['hard_reset_countdown', 'target_reached_unconfirmed', 'in_progress', 'waiting_confirmation', 'likely_completed'].includes(statusObj.code);
    resetsHero.classList.toggle('is-pending', isPending);

    const topGrid = el('div', 'cr-panel-top');
    const leftCol = el('div', 'cr-panel-left');

    // 1. 当前重置状态
    const statusRow = el('div', 'cr-panel-status');
    const dot = el('span', isPending ? 'cr-dot-live' : 'cr-dot cr-dot-ok');
    statusRow.appendChild(dot);
    const statusLabelEl = el('strong', 'cr-panel-status-text', statusObj.label);
    statusRow.appendChild(statusLabelEl);
    leftCol.appendChild(statusRow);

    // 2. 最核心的时间信息
    const coreBox = el('div', 'cr-panel-core');
    if (hardReset.enabled && hardReset.targetAt && !hardReset.confirmedAfterTarget) {
      const cdEl = el('div', 'cr-hero-time cr-countdown-text', '');
      const subEl = el('p', 'cr-hero-sub', `目标硬重置时间：${formatShanghaiDateTime(hardReset.targetAt)}（北京时间，管理员设置）`);
      coreBox.appendChild(cdEl);
      coreBox.appendChild(subEl);

      const tick = () => {
        const res = formatHardCountdown(hardReset.targetAt);
        cdEl.textContent = res.text;
        cdEl.classList.toggle('is-reached', res.reached);
        statusLabelEl.textContent = res.reached ? '重置时间已到，等待额度恢复确认' : '硬重置倒计时';
      };
      tick();
      state.resets.countdownTimer = setInterval(tick, 1000);
    } else if (hardReset.enabled && hardReset.confirmedAfterTarget) {
      coreBox.appendChild(el('div', 'cr-hero-time is-confirmed', '官方已确认本次重置完成'));
      if (hardReset.confirmedPostAt) {
        coreBox.appendChild(el('p', 'cr-hero-sub', `官方确认帖发布于 ${formatShanghaiDateTime(hardReset.confirmedPostAt)}（非实际到账时间）`));
      }
    } else if (pendingEv) {
      const est = pendingEv.estimate;
      const sch = pendingEv.schedule;
      if (est && (est.label || est.from)) {
        const winLabel = est.label
          ? est.label.replace(/^北京时间\s*/, '')
          : `${formatShanghaiDateTime(est.from)} – ${formatShanghaiDateTime(est.through || est.from)}`;
        coreBox.appendChild(el('div', 'cr-hero-time', `预计窗口：${winLabel}`));
      } else {
        coreBox.appendChild(el('div', 'cr-hero-time', '官方已预告，具体时间待定'));
      }
      if (sch && sch.precision === 'exact' && sch.from) {
        const schCd = formatHardCountdown(sch.from);
        const noticeText = schCd.reached
          ? `官方预告时间（${formatShanghaiDateTime(sch.from)}）已到，实际执行以官方确认为准`
          : `距官方预告时间（非确认执行时间）：${schCd.text.replace(/^距离硬重置还有\s*/, '')}`;
        coreBox.appendChild(el('p', 'cr-hero-sub', noticeText));
      } else if (sch && sch.label) {
        coreBox.appendChild(el('p', 'cr-hero-sub', `官方预告：${sch.label}`));
      }
    } else {
      const confirmedTs = latestConfirmedEv?.confirmedAt || latestConfirmedEv?.reportedAt || lastReset.lastConfirmedPostAt;
      if (lastReset.source === 'admin' && lastReset.value) {
        coreBox.appendChild(el('div', 'cr-hero-time is-confirmed', `上一次额度重置：${formatMonthDay(lastReset.value)}（管理员校准）`));
      } else if (lastReset.source === 'api_occurred_on' && lastReset.value) {
        coreBox.appendChild(el('div', 'cr-hero-time is-confirmed', `上一次额度重置：${formatMonthDay(lastReset.value)}`));
      } else if (confirmedTs) {
        coreBox.appendChild(el('div', 'cr-hero-time is-confirmed', `上一次额度重置：${formatMonthDay(confirmedTs)}确认`));
      } else {
        coreBox.appendChild(el('div', 'cr-hero-time is-confirmed', '当前暂无进行中的重置窗口'));
      }
      if (latestConfirmedEv || confirmedTs) {
        const scopeText = latestConfirmedEv?.scopeKnown && latestConfirmedEv?.audience
          ? latestConfirmedEv.audience
          : '未说明适用范围';
        coreBox.appendChild(el('p', 'cr-hero-sub', `适用范围：${scopeText}`));
        coreBox.appendChild(el('p', 'cr-hero-scope', '确认帖时间不代表精确触发时间，不预测尚未宣布的下一次重置；官方发布新预告后，这里会第一时间更新预计时间与原帖。'));
      }
    }
    leftCol.appendChild(coreBox);
    topGrid.appendChild(leftCol);

    if (!hardReset.enabled || hardReset.confirmedAfterTarget) {
      const featuredEv = pendingEv || latestConfirmedEv;
      const featuredPost = featuredEv?.posts?.[0] || null;
      if (featuredPost) {
        topGrid.classList.add('has-quote');
        topGrid.appendChild(renderHeroQuoteCard(featuredPost, pendingEv ? '官方预告原帖' : '确认完成原帖'));
      }
    }
    resetsHero.appendChild(topGrid);

    // 3. 最近一次重置 + 4. 数据状态
    const metaGrid = el('div', 'cr-panel-meta-grid');

    const lastCard = el('div', 'cr-panel-meta-card');
    lastCard.appendChild(el('span', 'cr-meta-label', '最近一次重置'));
    const lastValRow = el('div', 'cr-meta-val-row');
    if (lastReset.value) {
      lastValRow.appendChild(el('strong', 'cr-meta-val', formatShanghaiDateTime(lastReset.value)));
      lastValRow.appendChild(el('span', `cr-source-tag is-${lastReset.source || 'none'}`, lastReset.sourceLabel || '暂无可靠记录'));
      lastCard.appendChild(lastValRow);
    } else if (lastReset.lastConfirmedPostAt) {
      lastValRow.appendChild(el('strong', 'cr-meta-val', `${formatMonthDay(lastReset.lastConfirmedPostAt)}确认`));
      lastValRow.appendChild(el('span', 'cr-source-tag', '官方确认帖'));
      lastCard.appendChild(lastValRow);
      lastCard.appendChild(el('div', 'cr-meta-hint', `官方确认帖发布于 ${formatShanghaiDateTime(lastReset.lastConfirmedPostAt)}（非实际重置时间）`));
    } else {
      lastValRow.appendChild(el('strong', 'cr-meta-val', '暂无可靠记录'));
      lastValRow.appendChild(el('span', 'cr-source-tag is-none', '暂无可靠记录'));
      lastCard.appendChild(lastValRow);
    }
    metaGrid.appendChild(lastCard);

    const statusCard = el('div', 'cr-panel-meta-card');
    statusCard.appendChild(el('span', 'cr-meta-label', '数据状态'));
    const syncBits = [
      data.checkedAt ? `核验：${formatShortTime(data.checkedAt)}` : '核验：—',
      data.meta?.updatedAt ? `同步：${formatShortTime(data.meta.updatedAt)}` : '',
      data.meta?.stale ? '（缓存降级）' : '',
    ].filter(Boolean).join(' · ');
    statusCard.appendChild(el('div', 'cr-meta-val', syncBits));
    metaGrid.appendChild(statusCard);

    resetsHero.appendChild(metaGrid);
  }

  function renderResetsStats(data, events) {
    const stats = data.stats || {};
    resetsStats.innerHTML = '';
    if (!events.length) {
      resetsStatsWrap.hidden = true;
      return;
    }
    resetsStatsWrap.hidden = false;
    const isCodex = state.resetProduct === 'codex';
    resetsStats.classList.toggle('cols-3', !isCodex);

    const lastReset = data.effective?.lastReset;
    const lastVal = lastReset?.value
      ? formatMonthDay(lastReset.value)
      : (lastReset?.lastConfirmedPostAt ? formatMonthDay(lastReset.lastConfirmedPostAt) : '暂无可靠记录');
    const intervalVal = stats.typicalIntervalDays ?? stats.avgIntervalDays;
    const cells = isCodex
      ? [
          ['近 90 天额度重置', `${stats.last90DaysDirectResets ?? stats.directResetCount ?? 0} 次`],
          ['近 90 天发重置卡', `${stats.last90DaysCredits ?? stats.creditCount ?? 0} 次`],
          ['通常间隔', intervalVal != null ? `${intervalVal} 天` : '—'],
          ['上次重置记录', lastVal],
        ]
      : [
          ['近 90 天额度重置', `${stats.last90DaysDirectResets ?? stats.directResetCount ?? 0} 次`],
          ['通常间隔', intervalVal != null ? `${intervalVal} 天` : '—'],
          ['上次重置记录', lastVal],
        ];

    cells.forEach(([label, value]) => {
      const cell = el('div', 'cr-stat-cell');
      cell.appendChild(el('span', '', label));
      cell.appendChild(el('strong', '', value));
      resetsStats.appendChild(cell);
    });
  }

  function renderSelectedDayDetail(dateKey, dayMap, events) {
    resetsDayDetail.innerHTML = '';
    const todayKey = todayShanghaiKey();
    const parts = dateKey ? dateKey.split('-').map(Number) : null;

    const head = el('div', 'cr-detail-head');
    const dateLabel = parts ? `${parts[1]} 月 ${parts[2]} 日${dateKey === todayKey ? ' 今天' : ''}` : '日期详情';
    head.appendChild(el('strong', 'cr-detail-date', dateLabel));
    if (parts) head.appendChild(el('span', 'cr-detail-year', String(parts[0])));
    resetsDayDetail.appendChild(head);

    const dayEvents = dayMap.get(dateKey) || [];
    if (!dayEvents.length) {
      const empty = el('div', 'cr-detail-empty');
      empty.appendChild(el('p', '', '这一天没有收录重置或发卡记录。'));
      if (events.length) {
        const latestKey = latestEventDateKey(events);
        if (latestKey) {
          const btn = el('button', 'hub-text-btn', '查看最近一次记录 →');
          btn.type = 'button';
          btn.addEventListener('click', () => selectResetDate(latestKey));
          empty.appendChild(btn);
        }
      }
      resetsDayDetail.appendChild(empty);
      return;
    }

    dayEvents.forEach(ev => {
      resetsDayDetail.appendChild(renderCompactAnnouncementCard(ev));
    });
  }

  function buildDayMap(events) {
    const dayMap = new Map();
    events.forEach(ev => {
      const dk = eventDateKey(ev);
      if (!dk) return;
      if (!dayMap.has(dk)) dayMap.set(dk, []);
      dayMap.get(dk).push(ev);
    });
    return dayMap;
  }

  function selectResetDate(dateKey) {
    const prodState = state.resets[state.resetProduct];
    const data = prodState.all || prodState.recent;
    if (!data) return;
    const events = data.events || [];
    const dayMap = buildDayMap(events);
    state.resets.selectedDate = dateKey;
    const [y, m] = dateKey.split('-').map(Number);
    state.resets.calYear = y;
    state.resets.calMonth = m - 1;
    renderSplitCalendar(data, events, dayMap);
  }

  function renderSplitCalendar(data, events, dayMap) {
    const todayKey = todayShanghaiKey();
    const todayParts = shanghaiDateParts(new Date().toISOString());
    if (state.resets.calYear === null) {
      state.resets.calYear = todayParts.year;
      state.resets.calMonth = todayParts.month - 1;
    }
    if (!state.resets.selectedDate) {
      state.resets.selectedDate = dayMap.has(todayKey)
        ? todayKey
        : (latestEventDateKey(events) || todayKey);
    }

    const year = state.resets.calYear;
    const month = state.resets.calMonth;
    resetsCalTitle.textContent = `${year} 年 ${month + 1} 月`;

    const firstOfMonth = new Date(year, month, 1);
    const offset = (firstOfMonth.getDay() + 6) % 7;
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const totalCells = Math.ceil((offset + daysInMonth) / 7) * 7;

    let monthDirect = 0;
    let monthCredit = 0;
    let monthPending = 0;
    const monthPrefix = `${year}-${String(month + 1).padStart(2, '0')}-`;
    dayMap.forEach((evs, dk) => {
      if (!dk.startsWith(monthPrefix)) return;
      evs.forEach(ev => {
        if (isPendingEvent(ev)) monthPending += 1;
        else if (ev.type === 'reset_credit') monthCredit += 1;
        else monthDirect += 1;
      });
    });

    const summaryParts = [];
    if (monthDirect) summaryParts.push(`额度重置 ${monthDirect} 次`);
    if (monthCredit) summaryParts.push(`发重置卡 ${monthCredit} 次`);
    if (monthPending) summaryParts.push(`待生效 ${monthPending} 次`);
    resetsCalSummary.textContent = summaryParts.length ? `本月 ${summaryParts.join(' · ')}` : '本月暂无记录';

    resetsCalGrid.innerHTML = '';
    for (let idx = 0; idx < totalCells; idx += 1) {
      const cellDate = new Date(year, month, 1 - offset + idx);
      const cy = cellDate.getFullYear();
      const cm = cellDate.getMonth();
      const cd = cellDate.getDate();
      const key = `${cy}-${String(cm + 1).padStart(2, '0')}-${String(cd).padStart(2, '0')}`;
      const isOutside = cm !== month;
      const evList = dayMap.get(key) || [];
      const primaryEv = evList[0] || null;
      const toneCls = primaryEv ? eventToneClass(primaryEv) : '';

      const cell = el('button', 'cr-cal-cell' + (isOutside ? ' is-outside' : '') + (key === todayKey ? ' is-today' : '') + (key === state.resets.selectedDate ? ' is-selected' : '') + (toneCls ? ` ${toneCls}` : ''));
      cell.type = 'button';
      cell.appendChild(el('span', 'cr-cal-day-num', cd));
      if (key === todayKey) cell.appendChild(el('span', 'cr-cal-today-dot'));
      if (primaryEv) {
        const pill = el('span', `cr-cal-pill ${toneCls}`, eventShortPill(primaryEv));
        cell.appendChild(pill);
        cell.title = `${key} ${primaryEv.displayLabel} · ${primaryEv.title}`;
      }
      cell.addEventListener('click', () => selectResetDate(key));
      resetsCalGrid.appendChild(cell);
    }

    resetsCalLegend.innerHTML = '';
    const legendItems = state.resetProduct === 'codex'
      ? [['cr-swatch-reset', '额度重置'], ['cr-swatch-credit', '发重置卡'], ['cr-swatch-pending', '已预告或待确认']]
      : [['cr-swatch-reset', '额度重置'], ['cr-swatch-pending', '已预告或待确认']];
    legendItems.forEach(([cls, txt]) => {
      const span = el('span');
      span.appendChild(el('i', cls));
      span.appendChild(document.createTextNode(txt));
      resetsCalLegend.appendChild(span);
    });

    renderSelectedDayDetail(state.resets.selectedDate, dayMap, events);
  }

  document.getElementById('resets-cal-today').addEventListener('click', () => {
    selectResetDate(todayShanghaiKey());
  });

  document.getElementById('resets-cal-latest').addEventListener('click', () => {
    const prodState = state.resets[state.resetProduct];
    const events = (prodState.all || prodState.recent)?.events || [];
    const dk = latestEventDateKey(events);
    if (dk) selectResetDate(dk);
  });

  document.getElementById('resets-cal-prev').addEventListener('click', () => {
    if (state.resets.calMonth === 0) {
      state.resets.calYear -= 1;
      state.resets.calMonth = 11;
    } else {
      state.resets.calMonth -= 1;
    }
    const prodState = state.resets[state.resetProduct];
    const data = prodState.all || prodState.recent;
    if (data) renderSplitCalendar(data, data.events || [], buildDayMap(data.events || []));
  });

  document.getElementById('resets-cal-next').addEventListener('click', () => {
    if (state.resets.calMonth === 11) {
      state.resets.calYear += 1;
      state.resets.calMonth = 0;
    } else {
      state.resets.calMonth += 1;
    }
    const prodState = state.resets[state.resetProduct];
    const data = prodState.all || prodState.recent;
    if (data) renderSplitCalendar(data, data.events || [], buildDayMap(data.events || []));
  });

  function showResets({ force = false } = {}) {
    const product = state.resetProduct;
    const scope = resetsHistoryDetails.open ? 'all' : 'recent';
    const prodState = state.resets[product];
    const cached = prodState[scope] || prodState.all || prodState.recent;
    if (cached) {
      renderResets(cached);
    } else {
      stopResetCountdown();
      resetsHero.innerHTML = '<div class="ai-hub-skeleton"></div>';
      resetsHistoryBody.hidden = true;
      resetsEmpty.hidden = true;
    }
    if (force || !(prodState[scope] || (scope === 'recent' && prodState.all))) {
      void loadResets(product, scope);
    }
  }

  async function loadResets(product, scope) {
    const key = `${product}:${scope}`;
    if (resetRequests.has(key)) return;
    resetRequests.add(key);
    const isCurrent = () => state.tab === 'resets' && state.resetProduct === product;
    const prodState = state.resets[product];
    try {
      const data = await apiGet(`/api/ai-hub/resets?product=${encodeURIComponent(product)}&scope=${encodeURIComponent(scope)}`);
      prodState[scope] = data;
      if (isCurrent()) {
        const displayed = resetsHistoryDetails.open ? prodState.all || data : prodState.recent || data;
        setStatus(displayed.meta);
        renderResets(displayed);
      }
    } catch (err) {
      if (!isCurrent()) return;
      if (scope === 'all' && !prodState.recent && !prodState.all) {
        void loadResets(product, 'recent');
      } else if (!prodState.recent && !prodState.all) {
        resetsHero.innerHTML = '';
        resetsEmpty.hidden = false;
        resetsEmpty.textContent = err.message || '重置监控加载失败';
      }
    } finally {
      resetRequests.delete(key);
    }
  }

  function renderResetsHistory(data) {
    const events = Array.isArray(data.events) ? data.events : [];
    renderResetsStats(data, events);
    const dayMap = buildDayMap(events);
    renderSplitCalendar(data, events, dayMap);
    resetsHistorySummary.textContent = `历史统计、重置日历与官方公告（共 ${events.length} 条记录）`;
    resetsTimeline.innerHTML = '';
    events.forEach(ev => {
      resetsTimeline.appendChild(renderCompactAnnouncementCard(ev));
    });
  }

  function renderResets(data) {
    const events = Array.isArray(data.events) ? data.events : [];
    resetsHistoryBody.hidden = false;
    resetsEmpty.hidden = Boolean(events.length || data.effective);
    renderResetsHero(data);
    if (resetsHistoryDetails && resetsHistoryDetails.open) {
      const prodState = state.resets[state.resetProduct];
      renderResetsHistory(prodState.all || data);
    } else {
      resetsHistorySummary.textContent = '展开历史统计、重置日历与官方公告';
    }
  }

  // -------------------- Initial boot & deep link --------------------
  switchTab(state.tab, { product: state.resetProduct, pushUrl: false });
  const initialParams = new URLSearchParams(location.search);
  const deepStory = initialParams.get('story');
  const deepModel = initialParams.get('model');
  if (deepStory && /^[a-f0-9-]{8,64}$/i.test(deepStory)) {
    openStoryDrawer(deepStory, '事件详情');
  } else if (deepModel && /^[a-z0-9][a-z0-9-]{0,95}$/i.test(deepModel)) {
    openModelDrawer(deepModel, deepModel);
  }
})();
