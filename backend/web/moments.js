(() => {
  'use strict';

  // 外观主题初始化（支持跟随系统与手动切换记忆）
  const THEME_KEY = 'wechat-archive-moments-theme';
  const rootEl = document.documentElement;
  const themeBtn = document.getElementById('theme-toggle');
  const printBtn = document.getElementById('print-archive');
  const prefersDark = () => window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  const isDarkNow = () => {
    const explicit = rootEl.getAttribute('data-theme');
    if (explicit === 'dark') return true;
    if (explicit === 'light') return false;
    return prefersDark();
  };
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'dark' || saved === 'light') rootEl.setAttribute('data-theme', saved);
  } catch { /* 本地文件或隐私模式下忽略存储异常 */ }
  if (themeBtn) {
    themeBtn.addEventListener('click', () => {
      const next = isDarkNow() ? 'light' : 'dark';
      rootEl.classList.add('theme-switching');
      rootEl.setAttribute('data-theme', next);
      void rootEl.offsetHeight;
      requestAnimationFrame(() => rootEl.classList.remove('theme-switching'));
      try { localStorage.setItem(THEME_KEY, next); } catch { /* 忽略 */ }
    });
  }
  if (printBtn) {
    printBtn.addEventListener('click', () => window.print());
  }

  const input = document.getElementById('archive-search');
  const result = document.getElementById('search-result');
  const empty = document.getElementById('search-empty');
  const clear = document.getElementById('clear-search');
  const feedback = document.getElementById('archive-feedback');
  const month = document.getElementById('archive-month');
  const order = document.getElementById('archive-order');
  const reset = document.getElementById('reset-filters');
  const feed = document.getElementById('feed-list');
  const galleryView = document.getElementById('gallery-view');
  const orderDescription = document.getElementById('order-description');
  const filters = Array.from(document.querySelectorAll('.filter'));
  const viewButtons = Array.from(document.querySelectorAll('.view-btn'));
  const backToTop = document.getElementById('back-to-top');

  const normalize = value => value.normalize('NFKC').toLocaleLowerCase();
  const formatMonthLabel = key => {
    if (!key || key === 'undated') return '日期未记录';
    const [y, m] = key.split('-');
    return `${Number(y)}年${Number(m)}月`;
  };

  const records = Array.from(document.querySelectorAll('article.post-card')).map((element, position) => {
    const photos = Array.from(element.querySelectorAll('.media-link')).map(link => ({
      link,
      href: link.getAttribute('href') || '',
      alt: link.querySelector('img')?.alt || '图片',
      postId: element.id,
      month: element.dataset.month || 'undated',
      timeText: element.querySelector('.post-time')?.textContent?.trim() || '',
      snippet: (element.querySelector('.post-text')?.textContent || '').trim().slice(0, 60),
    }));
    return {
      element,
      position,
      id: element.id,
      text: normalize(Array.from(element.querySelectorAll('.post-author, .post-time, .post-text, .comment-speaker, .comment-text, .likes-names, .share-card-copy, .private-tag, .missing, pre')).map(part => part.textContent).join(' ')),
      month: element.dataset.month,
      time: element.dataset.timestamp && Number.isFinite(Number(element.dataset.timestamp))
        ? Number(element.dataset.timestamp) : null,
      image: element.dataset.image === 'true',
      video: element.dataset.video === 'true',
      photos,
    };
  });

  let kind = 'all';
  let viewMode = 'timeline';
  let highlightTimer = 0;

  // 安全 DOM 搜索关键词高亮（绝不拼接 innerHTML，避免 XSS 风险）
  function clearHighlights(container) {
    const marks = container.querySelectorAll('mark.hl');
    for (const mark of marks) {
      const parent = mark.parentNode;
      if (!parent) continue;
      parent.replaceChild(document.createTextNode(mark.textContent || ''), mark);
      parent.normalize();
    }
  }

  function applyHighlights(words) {
    clearHighlights(feed);
    if (!words.length) return;
    const escaped = words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).filter(Boolean);
    if (!escaped.length) return;
    const pattern = new RegExp(`(${escaped.join('|')})`, 'giu');
    const targets = feed.querySelectorAll('article.post-card:not([hidden]) .post-text, article.post-card:not([hidden]) .comment-text, article.post-card:not([hidden]) .share-card-copy strong');
    for (const host of targets) {
      const walker = document.createTreeWalker(host, NodeFilter.SHOW_TEXT);
      const textNodes = [];
      let current;
      while ((current = walker.nextNode())) {
        if (current.nodeValue && pattern.test(current.nodeValue)) {
          textNodes.push(current);
        }
        pattern.lastIndex = 0;
      }
      for (const node of textNodes) {
        const text = node.nodeValue || '';
        const frag = document.createDocumentFragment();
        let lastIndex = 0;
        pattern.lastIndex = 0;
        let match;
        while ((match = pattern.exec(text)) !== null) {
          if (match.index > lastIndex) {
            frag.append(document.createTextNode(text.slice(lastIndex, match.index)));
          }
          const mark = document.createElement('mark');
          mark.className = 'hl';
          mark.textContent = match[0];
          frag.append(mark);
          lastIndex = pattern.lastIndex;
          if (!match[0]) break;
        }
        if (lastIndex < text.length) {
          frag.append(document.createTextNode(text.slice(lastIndex)));
        }
        node.parentNode?.replaceChild(frag, node);
      }
    }
  }

  function visiblePhotos() {
    const orderedIds = Array.from(feed.children).filter(el => !el.hidden).map(el => el.id);
    const byId = new Map(records.map(r => [r.id, r]));
    const items = [];
    for (const id of orderedIds) {
      const rec = byId.get(id);
      if (rec) items.push(...rec.photos);
    }
    return items;
  }

  function renderGallery() {
    if (!galleryView || viewMode !== 'gallery') return;
    const items = visiblePhotos();
    galleryView.textContent = '';
    if (!items.length) {
      const p = document.createElement('p');
      p.className = 'empty';
      p.textContent = '当前筛选条件下没有可展示的照片。';
      galleryView.append(p);
      return;
    }
    const groups = new Map();
    for (const item of items) {
      const list = groups.get(item.month) || [];
      list.push(item);
      groups.set(item.month, list);
    }
    const frag = document.createDocumentFragment();
    for (const [mKey, list] of groups) {
      const section = document.createElement('div');
      const heading = document.createElement('div');
      heading.className = 'gallery-group-title';
      const span = document.createElement('span');
      span.textContent = formatMonthLabel(mKey);
      const countEl = document.createElement('small');
      countEl.textContent = `${list.length} 张`;
      heading.append(span, countEl);
      const grid = document.createElement('div');
      grid.className = 'gallery-grid';
      for (const photo of list) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'gallery-tile';
        btn.setAttribute('aria-label', `${photo.timeText || '照片'} ${photo.snippet}`);
        const img = document.createElement('img');
        img.src = photo.href;
        img.alt = photo.alt;
        img.loading = 'lazy';
        img.decoding = 'async';
        const meta = document.createElement('span');
        meta.className = 'gallery-tile-meta';
        meta.textContent = photo.timeText ? photo.timeText.slice(0, 10) + (photo.snippet ? ' · ' + photo.snippet : '') : photo.snippet || '查看照片';
        btn.append(img, meta);
        btn.addEventListener('click', () => openViewer(items, items.indexOf(photo), btn, true));
        grid.append(btn);
      }
      section.append(heading, grid);
      frag.append(section);
    }
    galleryView.append(frag);
  }

  function setViewMode(next) {
    viewMode = next === 'gallery' ? 'gallery' : 'timeline';
    viewButtons.forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.view === viewMode)));
    if (galleryView) galleryView.hidden = viewMode !== 'gallery';
    feed.hidden = viewMode === 'gallery';
    if (viewMode === 'gallery') renderGallery();
  }

  viewButtons.forEach(btn => btn.addEventListener('click', () => setViewMode(btn.dataset.view)));

  function filter() {
    const words = normalize(input.value).trim().split(/\s+/u).filter(Boolean);
    let count = 0;
    for (const record of records) {
      const match = (kind === 'all' || record[kind]) && (!month.value || month.value === record.month)
        && words.every(word => record.text.includes(word));
      record.element.hidden = !match;
      if (match) count++;
    }
    const filtered = words.length > 0 || kind !== 'all' || Boolean(month.value);
    result.textContent = filtered ? `${count} / ${records.length} 条` : `${records.length} 条动态`;
    empty.hidden = count !== 0 || viewMode === 'gallery';
    clear.hidden = !input.value;
    reset.disabled = !input.value && kind === 'all' && !month.value && order.value === 'archive';
    empty.textContent = records.length
      ? '没有找到符合条件的动态，请尝试其他关键词、月份，或重置筛选。'
      : '当前归档没有动态记录。';
    document.getElementById('feed-end').textContent = filtered
      ? '已显示符合条件的动态' : '已显示归档中的全部动态';

    clearTimeout(highlightTimer);
    highlightTimer = setTimeout(() => applyHighlights(words), words.length ? 80 : 0);
    if (viewMode === 'gallery') renderGallery();
  }

  function applyOrder() {
    const direction = order.value === 'newest' ? -1 : 1;
    const sorted = records.slice().sort((a, b) => {
      if (order.value === 'archive') return a.position - b.position;
      if (a.time === null && b.time !== null) return 1;
      if (a.time !== null && b.time === null) return -1;
      return (a.time - b.time) * direction || a.position - b.position;
    });
    const fragment = document.createDocumentFragment();
    sorted.forEach(record => fragment.append(record.element));
    feed.append(fragment);
    orderDescription.textContent = order.value === 'archive' ? '按归档顺序'
      : order.value === 'newest' ? '最新在前' : '最早在前';
  }

  function resetFilters(focusSearch = true) {
    input.value = '';
    month.value = '';
    order.value = 'archive';
    kind = 'all';
    filters.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.kind === kind)));
    applyOrder();
    filter();
    if (focusSearch) input.focus({ preventScroll: true });
  }

  function clearSearch() {
    input.value = '';
    filter();
    input.focus();
  }

  input.addEventListener('input', filter);
  input.addEventListener('search', filter);
  input.addEventListener('keydown', event => {
    if (event.key === 'Escape' && input.value) {
      event.preventDefault();
      clearSearch();
    }
  });
  clear.addEventListener('click', clearSearch);
  month.addEventListener('change', filter);
  order.addEventListener('change', () => {
    applyOrder();
    filter();
  });
  reset.addEventListener('click', () => resetFilters());
  filters.forEach(button => { button.disabled = records.length === 0; });
  filters.forEach(button => button.addEventListener('click', () => {
    kind = button.dataset.kind;
    filters.forEach(other => other.setAttribute('aria-pressed', String(other === button)));
    filter();
  }));

  for (const button of document.querySelectorAll('.post-more')) {
    let resetTimer;
    button.addEventListener('click', async () => {
      if (button.getAttribute('aria-busy') === 'true') return;
      clearTimeout(resetTimer);
      button.setAttribute('aria-busy', 'true');
      button.dataset.state = 'loading';
      const anchor = `${location.href.split('#')[0]}${button.dataset.anchor}`;
      try {
        await navigator.clipboard.writeText(anchor);
        button.textContent = '✓';
        button.dataset.state = 'success';
        button.setAttribute('aria-label', '已复制动态链接');
        feedback.textContent = '已复制动态链接';
      } catch {
        location.hash = button.dataset.anchor.slice(1);
        button.textContent = '↗';
        button.dataset.state = 'located';
        button.setAttribute('aria-label', '已定位到本条动态');
        feedback.textContent = '已定位到本条动态，可复制地址栏中的链接';
      } finally {
        button.removeAttribute('aria-busy');
      }
      resetTimer = setTimeout(() => {
        button.textContent = '···';
        delete button.dataset.state;
        button.setAttribute('aria-label', '复制动态链接');
      }, 1500);
    });
  }

  // 沉浸式图片灯箱（支持单动态/全相册模式、缩放平移、底部缩略条与原动态定位）
  const dialog = document.getElementById('photo-viewer');
  const viewport = document.getElementById('photo-viewport');
  const image = document.getElementById('photo-image');
  const counter = document.getElementById('photo-counter');
  const download = document.getElementById('photo-download');
  const caption = document.getElementById('photo-caption');
  const message = document.getElementById('photo-message');
  const previous = document.getElementById('photo-prev');
  const next = document.getElementById('photo-next');
  const scopeBtn = document.getElementById('photo-scope');
  const locateBtn = document.getElementById('photo-locate');
  const strip = document.getElementById('photo-strip');

  let album = [];
  let index = 0;
  let opener = null;
  let wholeAlbumMode = false;
  let scale = 1;
  let offsetX = 0;
  let offsetY = 0;
  let dragging = false;
  let dragStartX = 0;
  let dragStartY = 0;

  function applyTransform() {
    image.style.transform = scale === 1 ? '' : `translate(${offsetX}px, ${offsetY}px) scale(${scale})`;
    viewport.classList.toggle('is-scaled', scale > 1.02);
  }

  function resetScale() {
    scale = 1;
    offsetX = 0;
    offsetY = 0;
    applyTransform();
  }

  function renderStrip() {
    if (!strip) return;
    strip.textContent = '';
    if (album.length <= 1) {
      strip.hidden = true;
      return;
    }
    strip.hidden = false;
    const frag = document.createDocumentFragment();
    album.forEach((item, idx) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'strip-thumb' + (idx === index ? ' active' : '');
      btn.setAttribute('aria-label', `第 ${idx + 1} 张`);
      const img = document.createElement('img');
      img.src = item.href;
      img.alt = '';
      img.loading = 'lazy';
      btn.append(img);
      btn.addEventListener('click', () => {
        index = idx;
        show();
      });
      frag.append(btn);
    });
    strip.append(frag);
  }

  function syncStripActive() {
    if (!strip || strip.hidden) return;
    const buttons = strip.querySelectorAll('.strip-thumb');
    buttons.forEach((btn, idx) => {
      const active = idx === index;
      btn.classList.toggle('active', active);
      if (active) btn.scrollIntoView({ inline: 'center', block: 'nearest', behavior: 'smooth' });
    });
  }

  function show() {
    const item = album[index];
    if (!item) return;
    resetScale();
    image.hidden = true;
    message.textContent = '正在打开本地图片…';
    message.hidden = false;
    image.alt = item.alt || '图片';
    image.src = item.href;
    download.href = item.href;
    const parts = [item.timeText, item.snippet].filter(Boolean);
    caption.textContent = parts.join(' · ') || item.alt;
    counter.textContent = `${index + 1} / ${album.length}`;
    previous.disabled = index === 0;
    next.disabled = index === album.length - 1;
    if (locateBtn) locateBtn.hidden = !item.postId || (!wholeAlbumMode && viewMode === 'timeline');
    syncStripActive();
  }

  function openViewer(items, startIndex, trigger, isWholeAlbum) {
    if (!dialog.showModal || !items.length) return;
    opener = trigger;
    album = items;
    index = Math.max(0, Math.min(startIndex, items.length - 1));
    wholeAlbumMode = Boolean(isWholeAlbum);
    if (scopeBtn) {
      const all = visiblePhotos();
      scopeBtn.hidden = wholeAlbumMode || all.length <= items.length;
    }
    dialog.showModal();
    document.body.classList.add('viewer-open');
    renderStrip();
    show();
  }

  function move(offset) {
    const target = index + offset;
    if (target >= 0 && target < album.length) {
      index = target;
      show();
    }
  }

  if (scopeBtn) {
    scopeBtn.addEventListener('click', () => {
      const current = album[index];
      const all = visiblePhotos();
      const nextIdx = Math.max(0, all.findIndex(item => item.link === current?.link));
      album = all;
      index = nextIdx;
      wholeAlbumMode = true;
      scopeBtn.hidden = true;
      renderStrip();
      show();
    });
  }

  if (locateBtn) {
    locateBtn.addEventListener('click', () => {
      const postId = album[index]?.postId;
      dialog.close();
      if (!postId) return;
      setViewMode('timeline');
      const target = document.getElementById(postId);
      if (target) {
        if (target.hidden) resetFilters(false);
        target.scrollIntoView({ block: 'center', behavior: 'smooth' });
        target.classList.add('locate-flash');
        setTimeout(() => target.classList.remove('locate-flash'), 1600);
      }
    });
  }

  image.addEventListener('load', () => {
    if (!dialog.open) return;
    message.hidden = true;
    image.hidden = false;
    caption.title = caption.textContent;
  });
  image.addEventListener('error', () => {
    if (!dialog.open) return;
    image.hidden = true;
    message.textContent = '这张图片无法预览，可尝试下载原图。';
    message.hidden = false;
  });
  image.addEventListener('dblclick', () => {
    if (scale > 1.1) {
      resetScale();
    } else {
      scale = 2.2;
      offsetX = 0;
      offsetY = 0;
      applyTransform();
    }
  });
  viewport.addEventListener('wheel', event => {
    if (image.hidden) return;
    event.preventDefault();
    const factor = event.deltaY < 0 ? 1.18 : 0.85;
    scale = Math.max(1, Math.min(4, Number((scale * factor).toFixed(3))));
    if (scale <= 1.02) resetScale();
    else applyTransform();
  }, { passive: false });
  viewport.addEventListener('pointerdown', event => {
    if (scale <= 1.02 || event.button !== 0) return;
    dragging = true;
    dragStartX = event.clientX - offsetX;
    dragStartY = event.clientY - offsetY;
    viewport.classList.add('is-dragging');
    viewport.setPointerCapture?.(event.pointerId);
  });
  viewport.addEventListener('pointermove', event => {
    if (!dragging) return;
    offsetX = event.clientX - dragStartX;
    offsetY = event.clientY - dragStartY;
    applyTransform();
  });
  const endDrag = () => {
    if (!dragging) return;
    dragging = false;
    viewport.classList.remove('is-dragging');
  };
  viewport.addEventListener('pointerup', endDrag);
  viewport.addEventListener('pointercancel', endDrag);

  document.querySelectorAll('.media-link').forEach(link => link.addEventListener('click', event => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey || !dialog.showModal) return;
    event.preventDefault();
    const article = link.closest('article');
    const rec = records.find(item => item.element === article);
    const items = rec ? rec.photos : [];
    const startIdx = Math.max(0, items.findIndex(item => item.link === link));
    openViewer(items, startIdx, link, false);
  }));

  document.getElementById('photo-close').addEventListener('click', () => dialog.close());
  previous.addEventListener('click', () => move(-1));
  next.addEventListener('click', () => move(1));
  dialog.addEventListener('keydown', event => {
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      move(event.key === 'ArrowLeft' ? -1 : 1);
    }
  });
  dialog.addEventListener('click', event => {
    if (event.target === dialog || event.target === viewport) dialog.close();
  });
  dialog.addEventListener('close', () => {
    document.body.classList.remove('viewer-open');
    resetScale();
    image.removeAttribute('src');
    image.hidden = true;
    message.hidden = true;
    opener?.focus({ preventScroll: true });
  });

  window.addEventListener('hashchange', () => {
    const record = records.find(item => '#' + item.element.id === location.hash);
    if (record) {
      setViewMode('timeline');
      if (record.element.hidden) resetFilters(false);
      record.element.scrollIntoView({ block: 'start' });
    }
  });
  document.addEventListener('keydown', event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLocaleLowerCase() === 'f' && !dialog.open) {
      event.preventDefault();
      input.focus();
      input.select();
    }
  });

  if (backToTop) {
    const syncTopBtn = () => {
      backToTop.hidden = window.scrollY < 420;
    };
    window.addEventListener('scroll', syncTopBtn, { passive: true });
    backToTop.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
    syncTopBtn();
  }

  const timeline = document.getElementById('archive-timeline');
  if (timeline) {
    const monthButtons = new Map();
    timeline.querySelectorAll('button[data-month]').forEach(button => monthButtons.set(button.dataset.month, button));
    timeline.addEventListener('click', event => {
      const button = event.target.closest('button[data-month]');
      if (!button) return;
      setViewMode('timeline');
      const visibleMatch = () => Array.from(feed.children).find(item => item.dataset.month === button.dataset.month && !item.hidden);
      let target = visibleMatch();
      if (!target) {
        resetFilters(false);
        target = visibleMatch();
      }
      if (target) target.scrollIntoView({ block: 'start', behavior: 'smooth' });
    });
    if ('IntersectionObserver' in window) {
      const nearTop = new Map();
      const setActiveMonth = () => {
        let best = null;
        for (const [element, m] of nearTop) {
          const top = element.getBoundingClientRect().top;
          if (best === null || top < best.top) best = { top, month: m };
        }
        if (!best) return;
        monthButtons.forEach((button, m) => {
          if (m === best.month) {
            button.setAttribute('aria-current', 'true');
            button.scrollIntoView({ block: 'nearest' });
          } else {
            button.removeAttribute('aria-current');
          }
        });
      };
      const observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (entry.isIntersecting) nearTop.set(entry.target, entry.target.dataset.month);
          else nearTop.delete(entry.target);
        }
        setActiveMonth();
      }, { rootMargin: '-12% 0px -78% 0px' });
      records.forEach(record => observer.observe(record.element));
    }
  }
  filter();
})();
