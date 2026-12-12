/* Presentation only: never modifies forms, login cookies, or business data. */
(() => {
  'use strict';
  const root = document.documentElement;
  const key = 'xiaoaosite.theme.v1', cookieName = 'xiaoaosite_theme';
  const script = document.currentScript;
  const fallback = script?.dataset.defaultTheme === 'dark' ? 'dark' : 'light';
  const valid = value => value === 'dark' || value === 'light';
  let preference = null, current = fallback;
  function saved() {
    try {
      const stored = localStorage.getItem(key);
      if (valid(stored)) return stored;
      for (const legacyKey of ['site-theme', 'portal-theme', 'theme', 'color-theme']) {
        const legacy = localStorage.getItem(legacyKey);
        if (valid(legacy)) return legacy;
      }
    } catch (_) { /* Storage restrictions do not prevent switching. */ }
    const match = document.cookie.split(';').map(s => s.trim()).find(s => s.startsWith(cookieName + '='));
    const cookie = match?.slice(cookieName.length + 1);
    if (valid(cookie)) return cookie;
    return null;
  }
  function persist(theme) {
    try { localStorage.setItem(key, theme); } catch (_) {}
    // A non-sensitive, host-only cookie carries the choice across the two SSH ports.
    document.cookie = cookieName + '=' + theme + '; Path=/; Max-Age=31536000; SameSite=Lax' +
      (location.protocol === 'https:' ? '; Secure' : '');
  }
  function paint(theme) {
    current = theme;
    root.dataset.siteTheme = theme;
    root.dataset.theme = theme;
    root.style.colorScheme = theme;
    root.classList.toggle('dark', theme === 'dark');
    document.querySelectorAll('[data-site-theme-toggle]').forEach(button => {
      button.textContent = theme === 'dark' ? '日间模式' : '暗夜模式';
      button.setAttribute('aria-label', '切换为' + (theme === 'dark' ? '日间模式' : '暗夜模式'));
      button.setAttribute('aria-pressed', String(theme === 'dark'));
    });
    document.querySelectorAll('button').forEach(button => {
      if (!button.querySelector?.('svg.lucide-sun, svg.lucide-moon')) return;
      button.dataset.siteThemeNative='';
      button.setAttribute('aria-label','切换为'+(theme==='dark'?'日间模式':'暗夜模式'));
      button.setAttribute('title',theme==='dark'?'日间模式':'暗夜模式');
    });
  }
  function broadcast(theme) {
    for (const frame of document.querySelectorAll('iframe')) {
      try { frame.contentWindow?.postMessage({type: 'xiaoaosite-theme', theme}, location.origin); } catch (_) {}
    }
  }
  function set(theme, save = true) {
    if (!valid(theme)) return;
    if (save) { preference = theme; persist(theme); }
    paint(theme); broadcast(theme);
    window.dispatchEvent(new CustomEvent('site-theme-change', {detail: {theme}}));
  }
  preference = saved();
  if (preference) persist(preference);
  paint(preference || fallback); // Runs in <head>, before first paint.
  window.SiteTheme = Object.freeze({set, get: () => current});
  // Scientific React modules retain their icon control, but it now changes the
  // shared preference instead of a second private theme state.
  document.addEventListener('click',event=>{
    const button=event.target?.closest?.('button');
    if(!button?.querySelector?.('svg.lucide-sun, svg.lucide-moon'))return;
    event.preventDefault();event.stopImmediatePropagation();set(current==='dark'?'light':'dark');
  },true);
  if (typeof MutationObserver !== 'undefined') {
    new MutationObserver(()=>{
      if(root.classList.contains('dark')!==(current==='dark') || root.dataset.theme!==current || root.dataset.siteTheme!==current)paint(current);
    }).observe(root,{attributes:true,attributeFilter:['class','data-theme','data-site-theme']});
  }
  function injectPortalQuickBar() {
    if (typeof location === 'undefined' || typeof location.pathname !== 'string') return;
    if (!location.pathname.startsWith('/apps/') || location.pathname.startsWith('/apps/file-receiver/')) return;
    if (window.self !== undefined && window.self !== window.top) return;
    if (document.querySelector('[data-portal-quick-bar]')) return;
    const nav = document.createElement('nav');
    nav.className = 'portal-quick-bar';
    nav.dataset.portalQuickBar = 'true';
    nav.setAttribute('aria-label', '科研工具快捷切换');
    const brand = document.createElement('a');
    brand.href = '/';
    brand.className = 'portal-quick-brand';
    brand.textContent = '奥 小奥工作台';
    nav.appendChild(brand);
    const links = [
      ['/dashboard', '邮件'],
      ['/meeting', '会议'],
      ['/ai-hub', 'AI 情报'],
      ['/apps/formula/', '公式'],
      ['/apps/nk/', '折射率'],
      ['/apps/perovskite-db/', '叠层文献库'],
      ['/apps/research-toolkit/', '论文工作台'],
      ['/apps/spectral/', '光谱'],
      ['/apps/drawing3d/molecule/', '三维分子'],
      ['/apps/optics/', '光学'],
      ['/apps/jv/', 'JV'],
      ['/apps/solar/', '太阳光谱'],
      ['/apps/hadamard/', 'Hadamard'],
    ];
    for (const [href, label] of links) {
      const a = document.createElement('a');
      a.href = href;
      a.textContent = label;
      if (href.startsWith('/apps/') && location.pathname.startsWith(href)) a.setAttribute('aria-current', 'page');
      nav.appendChild(a);
    }
    if (typeof document.body?.prepend === 'function') document.body.prepend(nav);
    else document.body?.insertBefore?.(nav, document.body.firstChild || null);
  }
  function recordRecentTool() {
    if (typeof location === 'undefined' || typeof location.pathname !== 'string' || typeof localStorage === 'undefined') return;
    const p = location.pathname;
    const defs = [
      { match: '/apps/drawing3d/perovskite', href: '/apps/drawing3d/perovskite/', label: '钙钛矿晶体三维', group: '科研工具' },
      { match: '/apps/drawing3d/molecule', href: '/apps/drawing3d/molecule/', label: '三维分子与碳纳米球', group: '科研工具' },
      { match: '/apps/nk', href: '/apps/nk/', label: '材料折射率库', group: '科研工具' },
      { match: '/apps/perovskite-db', href: '/apps/perovskite-db/', label: '钙钛矿叠层文献库', group: '科研工具' },
      { match: '/apps/research-toolkit', href: '/apps/research-toolkit/', label: '论文工作台', group: '科研工具' },
      { match: '/apps/formula', href: '/apps/formula/', label: 'AI 公式识别', group: '科研工具' },
      { match: '/apps/optics', href: '/apps/optics/', label: '光学模型工作台', group: '科研工具' },
      { match: '/apps/spectral', href: '/apps/spectral/', label: 'NREL 光谱分析', group: '科研工具' },
      { match: '/apps/solar', href: '/apps/solar/', label: '太阳辐照量查询', group: '科研工具' },
      { match: '/apps/jv', href: '/apps/jv/', label: '光态 J-V 曲线拟合', group: '科研工具' },
      { match: '/apps/hadamard', href: '/apps/hadamard/', label: 'Hadamard-SPI', group: '科研工具' },
      { match: '/apps/file-receiver/meeting', href: '/apps/file-receiver/meeting', label: '腾讯会议预约', group: '常用服务' },
      { match: '/apps/file-receiver/dashboard', href: '/apps/file-receiver/dashboard', label: '邮件验证码获取', group: '常用服务' },
      { match: '/secretary', href: '/secretary', label: '小奥同学秘书', group: '常用服务' },
      { match: '/ai-hub', href: '/ai-hub', label: 'AI 情报', group: '常用服务' },
      { match: '/meeting', href: '/apps/file-receiver/meeting', label: '腾讯会议预约', group: '常用服务' },
      { match: '/dashboard', href: '/apps/file-receiver/dashboard', label: '邮件验证码获取', group: '常用服务' },
    ];
    const hit = defs.find(d => p.startsWith(d.match));
    if (!hit) return;
    try {
      const storageKey = 'xiaoaosite.recent_tools.v1';
      const raw = localStorage.getItem(storageKey);
      const prev = raw ? JSON.parse(raw) : [];
      const list = Array.isArray(prev) ? prev.filter(item => item && item.href !== hit.href) : [];
      list.unshift({ href: hit.href, label: hit.label, group: hit.group, ts: Date.now() });
      localStorage.setItem(storageKey, JSON.stringify(list.slice(0, 3)));
    } catch (_) {}
  }
  function initCommandPalette() {
    if (typeof document.createElement !== 'function') return;
    const probe = document.createElement('div');
    if (!probe || typeof probe.appendChild !== 'function') return;
    const onPortal = typeof location !== 'undefined' && typeof location.pathname === 'string' &&
      (location.pathname.startsWith('/apps/') || Boolean(document.body?.classList?.contains?.('portal-page')));
    const portalOrigin = typeof location !== 'undefined' && /^work\./i.test(location.hostname || '')
      ? ((location.protocol || 'https:') + '//' + location.hostname.replace(/^work\./i, '')) : '';
    const biz = onPortal ? '/apps/file-receiver' : '';
    const isAdminVisible = Boolean(document.querySelector?.('a[href*="/admin"]'));
    const items = [
      { label: '邮件验证码获取', desc: '选择可用邮箱并一键提取复制验证码', href: biz + '/dashboard', keys: 'mail email 邮件 验证码 extract', tag: '常用' },
      { label: '腾讯会议预约', desc: '查看空闲时段、预约会议与导出日历', href: biz + '/meeting', keys: 'meeting 会议 预约 腾讯 ics', tag: '常用' },
      { label: '我的预约列表', desc: '查看、再次预约或取消个人会议', href: biz + '/meeting#my-meetings', keys: 'meeting list 预约列表 记录', tag: '常用' },
      { label: 'AI 情报', desc: '精选 AI 动态、热点综述、模型榜与重置监控', href: '/ai-hub', keys: 'ai hub 情报 热点 模型榜 重置 antigravity news', tag: '常用' },
      { label: '个人中心', desc: '账号资料、密码管理、个人绑定与邀请码流转', href: biz + '/account', keys: 'account profile password 个人中心 密码 绑定 邀请码', tag: '常用' },
      ...(isAdminVisible ? [{ label: '成员与团队管理', desc: '管理账号权限、团队归属与可用邮箱', href: '/admin/members', keys: 'admin member team 成员 团队 权限', tag: '管理' }] : []),
      { label: '材料折射率数据库', desc: 'n/k 曲线对比、波段缩放与波长插值', href: portalOrigin + '/apps/nk/', keys: 'nk refractive 折射率 材料 光学', tag: '科研' },
      { label: '钙钛矿叠层仿真文献库', desc: '50 篇核验文献、112 条定量指标与综述报告', href: portalOrigin + '/apps/perovskite-db/', keys: 'perovskite tandem simulation 钙钛矿 叠层 文献 数据库 综述', tag: '科研' },
      { label: '论文工作台 · 论文投稿检查', desc: 'DOCX 参考文献、公式、缩写与斜体离线检查', href: portalOrigin + '/apps/research-toolkit/#/paper-check', keys: 'paper check docx csl 论文 检查 文献 缩写 公式', tag: '科研' },
      { label: '论文工作台 · 科研配色箱', desc: '20 套学术配色、色盲模拟与多语言代码导出', href: portalOrigin + '/apps/research-toolkit/#/palettes', keys: 'palette color 配色 色盲 hex python matlab', tag: '科研' },
      { label: '三维分子与碳纳米球', desc: '分子结构绘制、预置快载与 PNG 导出', href: portalOrigin + '/apps/drawing3d/molecule/', keys: '3d molecule smiles c60 三维 分子 纳米球', tag: '科研' },
      { label: '钙钛矿晶体三维', desc: 'ABX3 钙钛矿晶胞建模与高清导出', href: portalOrigin + '/apps/drawing3d/perovskite/', keys: 'perovskite crystal 钙钛矿 晶体 3d', tag: '科研' },
      { label: 'AI 公式图片识别', desc: '上传公式截图转 LaTeX / Word 公式', href: portalOrigin + '/apps/formula/', keys: 'formula ocr latex 公式 识别', tag: '科研' },
      { label: '光学模型工作台', desc: 'TMM / RCWA 多层膜光学仿真', href: portalOrigin + '/apps/optics/', keys: 'optics tmm rcwa 光学 仿真', tag: '科研' },
      { label: 'NREL 光谱分析', desc: '内置城市光谱与 CV 分析对比', href: portalOrigin + '/apps/spectral/', keys: 'spectral nrel 光谱 分析', tag: '科研' },
      { label: '太阳辐照量查询', desc: '经纬度太阳光谱与辐照统计', href: portalOrigin + '/apps/solar/', keys: 'solar 太阳 辐照 光伏', tag: '科研' },
      { label: '光态 J-V 曲线拟合', desc: '双二极管 J-V 拟合与参数导出', href: portalOrigin + '/apps/jv/', keys: 'jv solar cell 拟合 曲线', tag: '科研' },
      { label: 'Hadamard-SPI', desc: '单像素压缩感知成像重建', href: portalOrigin + '/apps/hadamard/', keys: 'hadamard spi 单像素 成像', tag: '科研' },
      { label: '工作台首页', desc: '返回工作台总览与最近工具', href: portalOrigin + '/', keys: 'home portal 首页 工作台', tag: '导航' },
    ];
    if (!document.querySelector('[data-cmd-palette-trigger]')) {
      const dock = document.querySelector('[data-site-utility-dock]');
      if (dock && typeof dock.appendChild === 'function') {
        const trigger = document.createElement('button');
        trigger.type = 'button';
        trigger.dataset.cmdPaletteTrigger = '';
        trigger.className = 'cmd-trigger-btn';
        trigger.textContent = '⌘K 快速跳转';
        trigger.title = '快捷键 Ctrl+K / ⌘K 全局跳转';
        trigger.addEventListener('click', () => openPalette());
        dock.appendChild(trigger);
      }
    }
    let backdrop = null, input = null, listEl = null, filtered = items.slice(), activeIdx = 0;
    function navigateTo(href) {
      closePalette();
      try {
        const targetUrl = new URL(href, location.href);
        if (targetUrl.origin === location.origin && targetUrl.pathname === location.pathname && targetUrl.search === location.search && targetUrl.hash) {
          location.hash = targetUrl.hash;
          const el = document.getElementById(decodeURIComponent(targetUrl.hash.slice(1)));
          if (el) {
            el.scrollIntoView({ behavior: 'smooth', block: 'start' });
            el.focus?.({ preventScroll: true });
          }
          return;
        }
      } catch (_) {}
      location.href = href;
    }
    function renderList() {
      if (!listEl) return;
      listEl.innerHTML = '';
      if (!filtered.length) {
        const empty = document.createElement('div');
        empty.className = 'cmd-palette-empty';
        empty.textContent = '未找到匹配的模块或功能';
        listEl.appendChild(empty);
        return;
      }
      filtered.forEach((item, idx) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cmd-palette-item' + (idx === activeIdx ? ' is-active' : '');
        const left = document.createElement('span');
        left.className = 'cmd-palette-item-main';
        const title = document.createElement('strong');
        title.textContent = item.label;
        const desc = document.createElement('small');
        desc.textContent = item.desc;
        left.appendChild(title);
        left.appendChild(desc);
        const tag = document.createElement('span');
        tag.className = 'cmd-palette-tag';
        tag.textContent = item.tag;
        btn.appendChild(left);
        btn.appendChild(tag);
        btn.addEventListener('mouseenter', () => { activeIdx = idx; updateActive(); });
        btn.addEventListener('click', () => navigateTo(item.href));
        listEl.appendChild(btn);
      });
    }
    function updateActive() {
      if (!listEl) return;
      Array.from(listEl.children).forEach((el, idx) => el.classList?.toggle?.('is-active', idx === activeIdx));
    }
    function ensureModal() {
      if (backdrop) return;
      backdrop = document.createElement('div');
      backdrop.className = 'cmd-palette-backdrop';
      backdrop.hidden = true;
      const dialog = document.createElement('div');
      dialog.className = 'cmd-palette-dialog';
      dialog.setAttribute('role', 'dialog');
      dialog.setAttribute('aria-label', '全局快速跳转');
      input = document.createElement('input');
      input.type = 'search';
      input.className = 'cmd-palette-input';
      input.placeholder = '搜索模块或功能（邮件、会议、折射率、三维分子、钙钛矿…）';
      listEl = document.createElement('div');
      listEl.className = 'cmd-palette-list';
      const hint = document.createElement('div');
      hint.className = 'cmd-palette-hint';
      hint.textContent = '↑↓ 选择 · Enter 打开 · Esc 关闭';
      input.addEventListener('input', () => {
        const q = input.value.trim().toLowerCase();
        filtered = !q ? items.slice() : items.filter(it =>
          (it.label + ' ' + it.desc + ' ' + it.keys + ' ' + it.tag).toLowerCase().includes(q)
        );
        activeIdx = 0;
        renderList();
      });
      input.addEventListener('keydown', e => {
        if (e.key === 'ArrowDown' && filtered.length) {
          e.preventDefault(); activeIdx = (activeIdx + 1) % filtered.length; updateActive();
        } else if (e.key === 'ArrowUp' && filtered.length) {
          e.preventDefault(); activeIdx = (activeIdx - 1 + filtered.length) % filtered.length; updateActive();
        } else if (e.key === 'Enter' && filtered[activeIdx]) {
          e.preventDefault(); navigateTo(filtered[activeIdx].href);
        } else if (e.key === 'Escape') {
          e.preventDefault(); closePalette();
        }
      });
      backdrop.addEventListener('click', e => { if (e.target === backdrop) closePalette(); });
      dialog.appendChild(input);
      dialog.appendChild(listEl);
      dialog.appendChild(hint);
      backdrop.appendChild(dialog);
      document.body?.appendChild?.(backdrop);
    }
    function openPalette() {
      ensureModal();
      filtered = items.slice();
      activeIdx = 0;
      input.value = '';
      renderList();
      backdrop.hidden = false;
      setTimeout(() => input?.focus?.(), 10);
    }
    function closePalette() {
      if (backdrop) backdrop.hidden = true;
    }
    document.addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && String(e.key || '').toLowerCase() === 'k') {
        e.preventDefault();
        if (backdrop && !backdrop.hidden) closePalette();
        else openPalette();
      } else if (e.key === 'Escape' && backdrop && !backdrop.hidden) {
        closePalette();
      }
    });
  }
  function controls() {
    injectPortalQuickBar();
    if (!document.querySelector('[data-site-theme-toggle]')) {
      const button = document.createElement('button');
      button.type = 'button'; button.dataset.siteThemeToggle = '';
      button.className = 'site-theme-toggle';
      button.addEventListener('click', () => set(current === 'dark' ? 'light' : 'dark'));
      const probe = document.createElement('div');
      if (probe && typeof probe.appendChild === 'function' && document.body && typeof document.body.appendChild === 'function') {
        let dock = document.querySelector('[data-site-utility-dock]');
        if (!dock) {
          dock = document.createElement('div');
          dock.className = 'site-utility-dock';
          dock.dataset.siteUtilityDock = 'true';
          dock.setAttribute('role', 'region');
          dock.setAttribute('aria-label', '快捷工具栏');
          document.body.appendChild(dock);
        }
        dock.appendChild(button);
      } else {
        button.classList.add('site-theme-floating');
        document.body?.appendChild?.(button);
      }
    }
    paint(current);
    recordRecentTool();
    initCommandPalette();
    document.querySelectorAll('iframe').forEach(frame => frame.addEventListener('load', () => broadcast(current)));
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', controls, {once: true});
  else controls();
  window.addEventListener('storage', event => { if (event.key === key && valid(event.newValue)) { preference = event.newValue; paint(preference); broadcast(preference); } });
  window.addEventListener('focus', () => { const value = saved(); if (value && value !== current) { preference = value; paint(value); broadcast(value); } });
  window.addEventListener('pageshow', () => { const value = saved(); if (value) { preference = value; paint(value); broadcast(value); } });
  window.addEventListener('message', event => {
    if (event.origin !== location.origin || event.data?.type !== 'xiaoaosite-theme' || !valid(event.data.theme)) return;
    if (event.source !== window.parent) return;
    set(event.data.theme, false);
  });
})();
