// ==UserScript==
// @name         Peach MPV progress sync
// @namespace    local.peach.mpv.bridge
// @version      2.5.0
// @description  Click cover to open MPV, disable embedded web player with toggle, show unwatched folded-corner & tiered 1-5 rating badges, and keep web playback from overwriting MPV progress.
// @match        http://*:8900/*
// @match        http://localhost:8900/*
// @match        http://127.0.0.1:8900/*
// Tip: If your Peach runs on another port or domain, add it in Tampermonkey -> Settings -> User matches.
// @run-at       document-start
// @grant        none
// @sandbox      raw
// @noframes
// ==/UserScript==
(() => {
  'use strict';
  const originalFetch = window.fetch.bind(window);
  const LOCK_KEY = 'peach.mpv-bridge.locks.v1';
  const COVER_KEY = 'peach.mpv-bridge.cover-mpv.v1';
  const EMBED_KEY = 'peach.mpv-bridge.embed-player.v1';
  const COLLAPSE_KEY = 'peach.mpv-bridge.bar-collapsed.v1';

  const records = new Map();
  const itemMeta = new Map();
  const codeToIds = new Map();
  const fetchedMissingIds = new Set();
  let pointerAt = 0;
  let lastPosition = null;
  let toastText = '';
  let toastUntil = 0;
  let badgePaintQueued = false;

  const readBool = (k, fallback) => {
    try {
      const v = localStorage.getItem(k);
      if (v === null) return fallback;
      return v === 'true' || v === '1';
    } catch { return fallback; }
  };
  const writeBool = (k, val) => {
    try { localStorage.setItem(k, val ? 'true' : 'false'); } catch {}
  };

  let coverOpenMpv = readBool(COVER_KEY, true);
  let embedPlayerEnabled = readBool(EMBED_KEY, false);
  let barCollapsed = readBool(COLLAPSE_KEY, false);

  const locks = () => { try { return JSON.parse(localStorage.getItem(LOCK_KEY) || '{}'); } catch { return {}; } };
  const locked = id => Number(locks()[id] || 0) > Date.now();
  function lock(id, enabled) {
    const data = locks();
    if (enabled) data[id] = Date.now() + 12 * 3600 * 1000;
    else delete data[id];
    try { localStorage.setItem(LOCK_KEY, JSON.stringify(data)); } catch {}
  }

  function showToast(text, ms = 2600) {
    toastText = text;
    toastUntil = Date.now() + ms;
    paintBadge();
  }

  function activeId() {
    const trace = document.querySelector('[data-item-trace]');
    if (trace && Number(trace.dataset.itemTrace)) return Number(trace.dataset.itemTrace);
    const select = document.querySelector('[id^="external-player-"]');
    return select ? Number(select.id.match(/^external-player-(\d+)/)?.[1] || 0) : 0;
  }

  function pauseWeb() {
    document.querySelectorAll('video').forEach(video => {
      try { video.pause(); } catch {}
    });
  }

  function collectPageNavIds(currentId) {
    const cards = document.querySelectorAll('[data-media-card][data-id]');
    const ids = [];
    const seen = new Set();
    for (const card of cards) {
      const cid = Number(card.getAttribute('data-id'));
      if (Number.isInteger(cid) && cid > 0 && !seen.has(cid)) {
        seen.add(cid);
        ids.push(cid);
      }
    }
    if (ids.length <= 1) return [];
    const idx = ids.indexOf(Number(currentId));
    if (idx < 0) return [];
    const start = Math.max(0, idx - 60);
    const end = Math.min(ids.length, idx + 61);
    return ids.slice(start, end);
  }

  function launchProtocolUrl(mediaHref, currentId) {
    let finalHref = mediaHref;
    try {
      const u = new URL(mediaHref);
      const id = Number(currentId) || Number(u.pathname.match(/^\/external-stream\/(\d+)$/)?.[1] || 0);
      const navIds = id ? collectPageNavIds(id) : [];
      if (navIds.length > 1) {
        u.searchParams.set('peach_nav', navIds.join(','));
        finalHref = u.href;
      }
    } catch {}
    const frame = document.createElement('iframe');
    frame.hidden = true;
    frame.setAttribute('aria-hidden', 'true');
    frame.src = 'potplayer://' + finalHref;
    document.documentElement.append(frame);
    setTimeout(() => frame.remove(), 15000);
  }

  async function openInMpv(id) {
    if (!id) return;
    const wasLocked = locked(id);
    lock(id, true);
    pauseWeb();
    showToast(`正在唤起 MPV #${id}…`, 4000);
    try {
      const response = await originalFetch(`/api/external-playback?id=${id}`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      if (!data || !data.url) throw new Error('missing stream url');
      const mediaUrl = new URL(data.url, location.origin).href;
      launchProtocolUrl(mediaUrl, id);
      showToast(`已唤起 MPV #${id}`, 3000);
    } catch (error) {
      if (!wasLocked) lock(id, false);
      showToast(`唤起 MPV 失败: ${error.message || error}`, 4000);
    }
  }

  function mergeItemMeta(obj) {
    if (!obj || typeof obj !== 'object') return false;
    const id = Number(obj.id);
    if (!Number.isInteger(id) || id <= 0) return false;
    const hasSignal =
      'play_count' in obj || 'play_seconds' in obj || 'leave_ratio' in obj ||
      'max_reached' in obj || 'last_played' in obj || 'rating' in obj || 'feedback' in obj ||
      'part_group' in obj || 'code' in obj || 'disposal' in obj;
    if (!hasSignal) return false;
    const prev = itemMeta.get(id) || {};
    const next = { ...prev };
    for (const k of ['play_count', 'play_seconds', 'leave_ratio', 'max_reached', 'last_played', 'rating', 'feedback', 'part_group', 'code', 'disposal', 'medium']) {
      if (k in obj) next[k] = obj[k];
    }
    itemMeta.set(id, next);
    const codeKey = typeof next.code === 'string' ? next.code.trim().toUpperCase() : '';
    if (codeKey) {
      if (next.disposal != null || (next.medium && next.medium !== 'video')) {
        const set = codeToIds.get(codeKey);
        if (set) set.delete(id);
      } else {
        let set = codeToIds.get(codeKey);
        if (!set) {
          set = new Set();
          codeToIds.set(codeKey, set);
        }
        set.add(id);
      }
    }
    return true;
  }

  function harvestMeta(payload, depth = 0) {
    if (!payload || typeof payload !== 'object' || depth > 5) return false;
    let changed = false;
    if (Array.isArray(payload)) {
      for (const entry of payload) {
        if (harvestMeta(entry, depth + 1)) changed = true;
      }
      return changed;
    }
    if (mergeItemMeta(payload)) changed = true;
    for (const k of ['items', 'item', 'videos', 'results', 'rows', 'entries', 'data', 'editions', 'parts', 'related', 'recommended', 'recent']) {
      if (k in payload && payload[k] && typeof payload[k] === 'object') {
        if (harvestMeta(payload[k], depth + 1)) changed = true;
      }
    }
    return changed;
  }

  function isWatched(meta) {
    if (!meta) return true;
    return (
      Number(meta.play_count) > 0 ||
      Number(meta.play_seconds) > 0 ||
      Number(meta.leave_ratio) > 0 ||
      Number(meta.max_reached) > 0 ||
      Boolean(meta.last_played) ||
      meta.feedback === 'seen'
    );
  }

  function ratingStars(meta) {
    if (!meta || !Number.isFinite(Number(meta.rating)) || Number(meta.rating) <= 0) return 0;
    return Math.max(1, Math.min(5, Math.round(Number(meta.rating) / 20)));
  }

  function scheduleCoverBadges() {
    if (badgePaintQueued) return;
    badgePaintQueued = true;
    requestAnimationFrame(() => {
      badgePaintQueued = false;
      paintCoverBadges();
    });
  }

  const RATING_TIERS = {
    1: { a: '#3b82f6', b: '#1d4ed8', glow: '' },
    2: { a: '#22c55e', b: '#15803d', glow: '' },
    3: { a: '#a855f7', b: '#7e22ce', glow: '' },
    4: { a: '#f59e0b', b: '#b45309', glow: '' },
    5: { a: '#ef4444', b: '#b91c1c', glow: '0 0 8px rgba(239,68,68,0.65)' },
  };

  function ratingBadgeSvg(stars, id, size = 32, watched = false) {
    if (!stars) {
      if (watched) {
        return `<svg viewBox="0 0 32 32" width="${size}" height="${size}" aria-hidden="true" style="display:block">` +
          `<circle cx="16" cy="16" r="14.2" fill="rgba(30,32,38,0.82)" stroke="rgba(255,255,255,0.52)" stroke-width="1.5" stroke-dasharray="3.5 2.2"/>` +
          `<text x="50%" y="52%" text-anchor="middle" dominant-baseline="central" fill="#e4e4e7" ` +
          `font-family="Inter, system-ui, -apple-system, Segoe UI, sans-serif" font-weight="800" font-size="19">?</text>` +
          `</svg>`;
      }
      return `<svg viewBox="0 0 32 32" width="${size}" height="${size}" aria-hidden="true" style="display:block">` +
        `<circle cx="16" cy="16" r="14.2" fill="rgba(20,20,24,0.68)" stroke="rgba(255,255,255,0.32)" stroke-width="1.5" stroke-dasharray="3.5 2.5"/>` +
        `<circle cx="16" cy="16" r="2.6" fill="rgba(255,255,255,0.45)"/>` +
        `</svg>`;
    }
    const t = RATING_TIERS[stars] || RATING_TIERS[1];
    const gid = `pmpv_r_${id}_${stars}_${size}`;
    return `<svg viewBox="0 0 32 32" width="${size}" height="${size}" aria-hidden="true" style="display:block${t.glow ? `;filter:drop-shadow(${t.glow})` : ''}">` +
      `<defs><linearGradient id="${gid}" x1="0" y1="0" x2="1" y2="1">` +
      `<stop offset="0%" stop-color="${t.a}"/><stop offset="100%" stop-color="${t.b}"/>` +
      `</linearGradient></defs>` +
      `<circle cx="16" cy="16" r="14.8" fill="url(#${gid})" stroke="rgba(255,255,255,0.38)" stroke-width="1.3"/>` +
      `<text x="50%" y="51%" text-anchor="middle" dominant-baseline="central" fill="#ffffff" ` +
      `font-family="Inter, system-ui, -apple-system, Segoe UI, sans-serif" font-weight="800" font-size="20">${stars}</text>` +
      `</svg>`;
  }

  function ensureSiblingMeta(ids) {
    for (const gid of ids) {
      if (itemMeta.has(gid) || fetchedMissingIds.has(gid)) continue;
      fetchedMissingIds.add(gid);
      originalFetch(`/api/item?id=${gid}`, { credentials: 'same-origin' })
        .then(r => (r.ok ? r.json() : null))
        .then(data => {
          if (data && mergeItemMeta(data)) scheduleCoverBadges();
        })
        .catch(() => {});
    }
  }

  function paintCoverBadges() {
    ensureEmbedStyle();
    const cards = Array.from(document.querySelectorAll('[data-media-card][data-id]'));
    const domCodeCount = new Map();
    for (const card of cards) {
      const id = Number(card.getAttribute('data-id'));
      const m = itemMeta.get(id);
      const ck = m && typeof m.code === 'string' ? m.code.trim().toUpperCase() : '';
      if (ck) domCodeCount.set(ck, (domCodeCount.get(ck) || 0) + 1);
    }

    cards.forEach(card => {
      const id = Number(card.getAttribute('data-id'));
      const pic = card.querySelector('[data-media-pic]');
      if (!id || !pic) return;
      const meta = itemMeta.get(id);
      let corner = pic.querySelector(':scope > .peach-mpv-unwatched-corner');
      let rateBadge = pic.querySelector(':scope > .peach-mpv-rating-badge');
      if (!meta) {
        if (corner) corner.remove();
        if (rateBadge) rateBadge.remove();
        return;
      }

      // Resolve multi-part or collapsed multi-version group IDs
      let groupIds = [id];
      let groupLabel = '';
      const pg = meta.part_group;
      if (pg && Array.isArray(pg.item_ids) && pg.item_ids.length > 1) {
        const filtered = pg.item_ids
          .map(Number)
          .filter(gid => Number.isInteger(gid) && gid > 0 && !(itemMeta.get(gid) && itemMeta.get(gid).disposal != null));
        if (filtered.length > 1) {
          groupIds = filtered;
          groupLabel = '卷';
        }
      } else if (typeof meta.code === 'string' && meta.code.trim()) {
        const ck = meta.code.trim().toUpperCase();
        const verSet = codeToIds.get(ck);
        if (verSet && verSet.size > 1 && (domCodeCount.get(ck) || 0) <= 1) {
          groupIds = Array.from(verSet).sort((a, b) => a - b);
          groupLabel = '版';
        }
      }

      if (groupIds.length > 1) ensureSiblingMeta(groupIds);

      const unwatched = groupIds.length > 1
        ? groupIds.some(gid => {
            const gm = itemMeta.get(gid);
            return gm ? !isWatched(gm) : false;
          })
        : !isWatched(meta);

      if (unwatched) {
        if (!corner) {
          corner = document.createElement('div');
          corner.className = 'peach-mpv-unwatched-corner';
          corner.title = '未观看';
          pic.append(corner);
        }
      } else if (corner) {
        corner.remove();
      }

      if (groupIds.length > 1) {
        const states = groupIds.map(gid => {
          const gm = itemMeta.get(gid);
          return { gid, stars: ratingStars(gm), watched: gm ? isWatched(gm) : false };
        });
        const hasAny = states.some(st => st.stars > 0 || st.watched);
        if (hasAny) {
          const size = groupIds.length >= 4 ? 22 : 26;
          const sig = `stack-${size}-${states.map(st => `${st.stars}:${st.watched ? 1 : 0}`).join(',')}-${unwatched ? 1 : 0}`;
          if (!rateBadge) {
            rateBadge = document.createElement('span');
            rateBadge.className = 'peach-mpv-rating-badge';
            pic.append(rateBadge);
          }
          if (rateBadge.dataset.sig !== sig) {
            rateBadge.dataset.sig = sig;
            rateBadge.classList.add('is-stack');
            rateBadge.classList.toggle('has-corner', unwatched);
            rateBadge.innerHTML = states
              .map((st, idx) => {
                const label = st.stars > 0 ? `${st.stars} 星` : (st.watched ? '已看未评分' : '未看未评分');
                const tip = `${groupLabel} ${idx + 1}：${label}`;
                return `<span class="peach-mpv-rating-item" title="${tip}">${ratingBadgeSvg(st.stars, st.gid, size, st.watched)}</span>`;
              })
              .join('');
            rateBadge.title = states
              .map((st, idx) => `${groupLabel}${idx + 1}:${st.stars > 0 ? st.stars + '星' : (st.watched ? '?' : '未看')}`)
              .join(' / ');
          }
        } else if (rateBadge) {
          rateBadge.remove();
        }
      } else {
        const stars = ratingStars(meta);
        const watched = !unwatched;
        if (stars > 0 || watched) {
          const sig = `c32-${stars}-${watched ? 1 : 0}-${unwatched ? 1 : 0}`;
          if (!rateBadge) {
            rateBadge = document.createElement('span');
            rateBadge.className = 'peach-mpv-rating-badge';
            pic.append(rateBadge);
          }
          if (rateBadge.dataset.sig !== sig) {
            rateBadge.dataset.sig = sig;
            rateBadge.dataset.tier = String(stars);
            rateBadge.classList.remove('is-stack');
            rateBadge.classList.toggle('has-corner', unwatched);
            rateBadge.innerHTML = ratingBadgeSvg(stars, id, 32, watched);
            rateBadge.title = stars > 0 ? `评分：${stars} 星` : '已观看 · 未评分';
          }
        } else if (rateBadge) {
          rateBadge.remove();
        }
      }
    });
  }

  async function refresh(id) {
    const response = await originalFetch(`/api/item?id=${id}`, { credentials: 'same-origin' });
    if (!response.ok) throw new Error('Peach item read failed');
    const item = await response.json();
    records.set(id, item);
    if (mergeItemMeta(item)) scheduleCoverBadges();
    lastPosition = Number(item.leave_ratio) * Number(item.duration);
    if (id === activeId() && (locked(id) || !embedPlayerEnabled)) {
      document.querySelectorAll('#stage video').forEach(video => {
        if (!video.paused) video.pause();
        const duration = Number.isFinite(video.duration) ? video.duration : item.duration;
        const target = Number(item.leave_ratio) * duration;
        if (embedPlayerEnabled && Number.isFinite(target) && duration > 0 && Math.abs(video.currentTime - target) > 1) {
          try { video.currentTime = target; } catch {}
        }
      });
    }
    document.dispatchEvent(new CustomEvent('peach-playback-progress', { detail: {
      id, play_seconds: item.play_seconds, leave_ratio: item.leave_ratio,
    } }));
    paintBadge();
    return item;
  }

  function ensureEmbedStyle() {
    if (!document.head || document.getElementById('peach-mpv-embed-style')) return;
    const style = document.createElement('style');
    style.id = 'peach-mpv-embed-style';
    style.textContent = `
      dialog#stage[data-mpv-embed-off="1"] video {
        display: none !important;
      }
      .peach-mpv-stage-placeholder {
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        gap: 10px;
        min-height: 220px;
        padding: 20px;
        border-radius: 10px;
        background: #141820;
        border: 1px solid #2b3242;
        color: #d7deea;
        font: 13px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei UI", sans-serif;
        text-align: center;
      }
      .peach-mpv-stage-placeholder .peach-mpv-ph-actions {
        display: flex;
        gap: 10px;
        flex-wrap: wrap;
        justify-content: center;
      }
      .peach-mpv-stage-placeholder button {
        padding: 7px 14px;
        border-radius: 8px;
        border: 1px solid #394357;
        background: #232a38;
        color: #f3f6fb;
        cursor: pointer;
        font-size: 13px;
      }
      .peach-mpv-stage-placeholder button.primary {
        background: #3b7cff;
        border-color: #3b7cff;
        font-weight: 600;
      }
      .peach-mpv-stage-placeholder button:hover {
        filter: brightness(1.1);
      }
      [data-media-pic] {
        position: relative;
      }
      .peach-mpv-unwatched-corner {
        position: absolute;
        top: 0;
        right: 0;
        width: 24px;
        height: 24px;
        z-index: 6;
        pointer-events: none;
        background: linear-gradient(225deg, #f59e0b 0%, #f59e0b 48%, rgba(0,0,0,0.38) 50%, transparent 54%);
        border-top-right-radius: inherit;
        filter: drop-shadow(-1px 1px 2px rgba(0,0,0,0.45));
      }
      .peach-mpv-unwatched-corner::after {
        content: "";
        position: absolute;
        top: 0;
        right: 0;
        width: 11px;
        height: 11px;
        background: linear-gradient(45deg, rgba(255,255,255,0.42) 0%, rgba(255,255,255,0.12) 50%, transparent 52%);
        transform: translate(-11px, 11px);
        opacity: 0.7;
      }
      .peach-mpv-rating-badge {
        position: absolute;
        top: 6px;
        right: 6px;
        z-index: 7;
        width: 32px;
        height: 32px;
        display: block;
        pointer-events: none;
        filter: drop-shadow(0 2px 6px rgba(0,0,0,0.52));
      }
      .peach-mpv-rating-badge.is-stack {
        width: auto;
        height: auto;
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 3px;
      }
      .peach-mpv-rating-badge .peach-mpv-rating-item {
        display: block;
        line-height: 0;
      }
      .peach-mpv-rating-badge.has-corner {
        right: 26px;
      }
    `;
    document.head.append(style);
  }

  function disableStageVideo(video) {
    if (!video) return;
    try { video.pause(); } catch {}
    const currentSrc = video.getAttribute('src') || video.currentSrc || '';
    if (currentSrc && !video.dataset.mpvSavedSrc) {
      video.dataset.mpvSavedSrc = currentSrc;
    }
    const sources = video.querySelectorAll('source');
    if (sources.length) {
      const saved = [];
      sources.forEach(s => {
        if (s.getAttribute('src')) saved.push({ src: s.getAttribute('src'), type: s.getAttribute('type') || '' });
        s.remove();
      });
      if (saved.length && !video.dataset.mpvSavedSources) {
        video.dataset.mpvSavedSources = JSON.stringify(saved);
      }
    }
    if (video.hasAttribute('src')) {
      video.removeAttribute('src');
      try { video.load(); } catch {}
    }
  }

  function restoreStageVideo(video) {
    if (!video) return;
    let restored = false;
    if (video.dataset.mpvSavedSources) {
      try {
        const list = JSON.parse(video.dataset.mpvSavedSources);
        for (const entry of list) {
          const s = document.createElement('source');
          s.src = entry.src;
          if (entry.type) s.type = entry.type;
          video.append(s);
        }
        delete video.dataset.mpvSavedSources;
        restored = true;
      } catch {}
    }
    if (video.dataset.mpvSavedSrc) {
      video.setAttribute('src', video.dataset.mpvSavedSrc);
      delete video.dataset.mpvSavedSrc;
      restored = true;
    }
    if (restored) {
      try { video.load(); } catch {}
    }
  }

  function syncStagePlayerState() {
    ensureEmbedStyle();
    const stage = document.getElementById('stage');
    if (!stage) return;
    const videos = stage.querySelectorAll('video');
    if (!embedPlayerEnabled) {
      stage.setAttribute('data-mpv-embed-off', '1');
      videos.forEach(video => {
        disableStageVideo(video);
        const host = video.parentElement;
        if (host && !host.querySelector('.peach-mpv-stage-placeholder')) {
          const box = document.createElement('div');
          box.className = 'peach-mpv-stage-placeholder';
          const title = document.createElement('div');
          title.textContent = '网页内嵌播放器已关闭';
          const actions = document.createElement('div');
          actions.className = 'peach-mpv-ph-actions';

          const mpvBtn = document.createElement('button');
          mpvBtn.type = 'button';
          mpvBtn.className = 'primary';
          mpvBtn.textContent = '用 MPV 播放';
          mpvBtn.onclick = () => {
            const id = activeId();
            if (id) openInMpv(id);
          };

          const enableBtn = document.createElement('button');
          enableBtn.type = 'button';
          enableBtn.textContent = '开启网页播放器';
          enableBtn.onclick = () => {
            setEmbedPlayerEnabled(true);
            const id = activeId();
            if (id) lock(id, false);
          };

          actions.append(mpvBtn, enableBtn);
          box.append(title, actions);
          host.append(box);
        }
      });
    } else {
      stage.removeAttribute('data-mpv-embed-off');
      stage.querySelectorAll('.peach-mpv-stage-placeholder').forEach(el => el.remove());
      videos.forEach(restoreStageVideo);
    }
  }

  function setCoverOpenMpv(enabled) {
    coverOpenMpv = !!enabled;
    writeBool(COVER_KEY, coverOpenMpv);
    paintBadge();
  }

  function setEmbedPlayerEnabled(enabled) {
    embedPlayerEnabled = !!enabled;
    writeBool(EMBED_KEY, embedPlayerEnabled);
    syncStagePlayerState();
    paintBadge();
  }

  function setBarCollapsed(collapsed) {
    barCollapsed = !!collapsed;
    writeBool(COLLAPSE_KEY, barCollapsed);
    paintBadge();
  }

  window.fetch = async function(input, init) {
    const url = new URL(typeof input === 'string' || input instanceof URL ? input : input.url, location.href);
    const method = String(init?.method || input?.method || 'GET').toUpperCase();
    if (url.origin !== location.origin) return originalFetch(input, init);
    if (method === 'GET' && url.pathname.startsWith('/api/')) {
      const response = await originalFetch(input, init);
      if (response.ok) {
        response.clone().json().then(data => {
          if (harvestMeta(data)) scheduleCoverBadges();
        }).catch(() => {});
      }
      return response;
    }
    if (method !== 'POST') return originalFetch(input, init);
    if (url.pathname === '/api/feedback') {
      let body = null;
      try {
        body = JSON.parse(typeof init?.body === 'string' ? init.body : await input.clone().text());
      } catch {}
      const response = await originalFetch(input, init);
      if (response.ok && body && Number(body.id)) {
        response.clone().json().then(data => {
          if (data && typeof data === 'object' && mergeItemMeta({ id: Number(body.id), ...data })) {
            scheduleCoverBadges();
          }
        }).catch(() => {});
      }
      return response;
    }
    if (url.pathname === '/api/external-playback') {
      const id = Number(url.searchParams.get('id'));
      if (id) {
        const wasLocked = locked(id);
        lock(id, true);
        pauseWeb();
        paintBadge();
        try {
          const response = await originalFetch(input, init);
          if (!response.ok && !wasLocked) lock(id, false);
          return response;
        } catch (error) {
          if (!wasLocked) lock(id, false);
          throw error;
        }
      }
    }
    if (url.pathname === '/api/activity' || url.pathname === '/api/play') {
      let body;
      try {
        body = JSON.parse(typeof init?.body === 'string' ? init.body : await input.clone().text());
      } catch { return originalFetch(input, init); }
      const id = Number(body.id);
      if (id && (locked(id) || !embedPlayerEnabled)) {
        const item = await refresh(id);
        return new Response(JSON.stringify({
          ok: true,
          play_seconds: item.play_seconds,
          leave_ratio: item.leave_ratio,
          real_ratio: item.duration > 0 ? item.play_seconds / item.duration : null,
          external_player_owns_progress: true,
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
    }
    return originalFetch(input, init);
  };

  function isCoverClick(target, card) {
    if (!target || !card) return false;
    if (card.hasAttribute('data-selected') || card.hasAttribute('data-pending-delete')) return false;
    const medium = card.getAttribute('data-medium');
    if (medium && medium !== 'video') return false;
    if (card.querySelector('[data-media-open][aria-pressed]')) return false;
    if (target.closest('[data-media-meta], [data-media-seek], [data-media-check], [data-media-menu], [role="menu"], .hovertools')) {
      return false;
    }
    const btn = target.closest('button, a');
    if (btn && !btn.hasAttribute('data-media-open')) return false;
    return true;
  }

  document.addEventListener('click', event => {
    // 1. Intercept potplayer:// protocol links to avoid blank Firefox tabs.
    const anchor = event.target.closest?.('a[href]');
    if (anchor && /^potplayer:/i.test(anchor.href)) {
      const fixed = anchor.href.replace(/^potplayer:(\/\/)?/i, '').replace(/^(https?)\/\//i, '$1://');
      let media;
      try { media = new URL(fixed); } catch { return; }
      const id = Number(media.pathname.match(/^\/external-stream\/(\d+)$/)?.[1]);
      if (!id || media.origin !== location.origin) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      lock(id, true);
      pauseWeb();
      launchProtocolUrl(media.href, id);
      paintBadge();
      return;
    }

    // 2. Intercept media card cover click -> open directly in MPV.
    if (!coverOpenMpv) return;
    if (event.button !== 0 || event.ctrlKey || event.shiftKey || event.altKey || event.metaKey) return;
    const card = event.target.closest?.('[data-media-card][data-id]');
    if (!card) return;
    const id = Number(card.getAttribute('data-id'));
    if (!id || !isCoverClick(event.target, card)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    openInMpv(id);
  }, true);

  function pillButton(label, active, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = label;
    btn.style.cssText = [
      'padding:3px 8px',
      'border-radius:6px',
      'border:1px solid ' + (active ? '#4f8cff' : '#3a4254'),
      'background:' + (active ? '#233554' : '#252b37'),
      'color:' + (active ? '#dbe9ff' : '#aeb7c7'),
      'font:12px/1.3 "Microsoft YaHei UI", sans-serif',
      'cursor:pointer',
      'white-space:nowrap',
    ].join(';');
    btn.onclick = onClick;
    return btn;
  }

  function paintBadge() {
    if (!document.body) return;
    let badge = document.getElementById('peach-mpv-sync-status');
    if (!badge) {
      badge = document.createElement('div');
      badge.id = 'peach-mpv-sync-status';
      badge.style.cssText = [
        'position:fixed',
        'bottom:12px',
        'right:12px',
        'z-index:2147483647',
        'padding:6px 10px',
        'border-radius:10px',
        'background:rgba(24,28,36,0.94)',
        'border:1px solid #323949',
        'color:#e6ebf5',
        'font:12px/1.4 "Microsoft YaHei UI", sans-serif',
        'box-shadow:0 4px 16px rgba(0,0,0,0.35)',
        'display:flex',
        'align-items:center',
        'gap:6px',
        'flex-wrap:wrap',
        'max-width:460px',
      ].join(';');
      document.body.append(badge);
    }

    badge.textContent = '';

    if (barCollapsed) {
      badge.style.padding = '4px 9px';
      const expand = document.createElement('button');
      expand.type = 'button';
      expand.textContent = 'MPV';
      expand.title = '展开 Peach MPV 控制栏';
      expand.style.cssText = 'background:none;border:none;color:#dbe9ff;font:bold 12px sans-serif;cursor:pointer;padding:0';
      expand.onclick = () => setBarCollapsed(false);
      badge.append(expand);
      return;
    }

    badge.style.padding = '6px 10px';
    badge.append(
      pillButton(coverOpenMpv ? '封面→MPV: 开' : '封面→MPV: 关', coverOpenMpv, () => setCoverOpenMpv(!coverOpenMpv)),
      pillButton(embedPlayerEnabled ? '网页播放器: 开' : '网页播放器: 关', embedPlayerEnabled, () => setEmbedPlayerEnabled(!embedPlayerEnabled)),
    );

    const id = activeId();
    const remote = id && locked(id);
    const seconds = Number.isFinite(lastPosition) ? Math.floor(lastPosition) : null;
    const statusText = (Date.now() < toastUntil && toastText)
      ? toastText
      : (remote
        ? `MPV 接管${seconds === null ? '' : ' · ' + Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0')}`
        : '');
    if (statusText) {
      const span = document.createElement('span');
      span.textContent = statusText;
      span.style.cssText = 'color:#9db2ce;font-size:12px;margin-left:2px';
      badge.append(span);
    }

    if (remote && embedPlayerEnabled) {
      badge.append(pillButton('切回网页', false, () => { lock(id, false); paintBadge(); }));
    }

    const hideBtn = document.createElement('button');
    hideBtn.type = 'button';
    hideBtn.textContent = '—';
    hideBtn.title = '收起';
    hideBtn.style.cssText = 'background:none;border:none;color:#8d96a8;cursor:pointer;padding:0 2px;font-size:12px';
    hideBtn.onclick = () => setBarCollapsed(true);
    badge.append(hideBtn);
  }

  document.addEventListener('pointerdown', event => {
    if (event.target.closest?.('#stage')) pointerAt = Date.now();
  }, true);
  document.addEventListener('keydown', event => {
    if ((event.code === 'Space' || event.key?.toLowerCase() === 'k') &&
        !/INPUT|TEXTAREA|SELECT/.test(event.target.tagName)) pointerAt = Date.now();
  }, true);
  document.addEventListener('play', event => {
    if (event.target.tagName !== 'VIDEO') return;
    if (!embedPlayerEnabled && event.target.closest?.('#stage')) {
      disableStageVideo(event.target);
      syncStagePlayerState();
      return;
    }
    const id = activeId();
    if (!id || !locked(id)) return;
    if (Date.now() - pointerAt < 1500) { lock(id, false); paintBadge(); }
    else event.target.pause();
  }, true);
  document.addEventListener('loadedmetadata', event => {
    if (event.target.tagName === 'VIDEO' && !embedPlayerEnabled && event.target.closest?.('#stage')) {
      disableStageVideo(event.target);
      syncStagePlayerState();
    }
  }, true);

  window.addEventListener('storage', event => {
    if (event.key === LOCK_KEY && locked(activeId())) pauseWeb();
    if (event.key === COVER_KEY) { coverOpenMpv = readBool(COVER_KEY, true); paintBadge(); }
    if (event.key === EMBED_KEY) { embedPlayerEnabled = readBool(EMBED_KEY, false); syncStagePlayerState(); paintBadge(); }
  });

  function startObserver() {
    if (!document.documentElement) return;
    const observer = new MutationObserver(() => {
      if (!embedPlayerEnabled) syncStagePlayerState();
      scheduleCoverBadges();
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
    syncStagePlayerState();
    paintBadge();
    scheduleCoverBadges();
  }

  setInterval(() => {
    const id = activeId();
    syncStagePlayerState();
    paintBadge();
    if (id && locked(id)) refresh(id).catch(() => {});
  }, 3000);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startObserver, { once: true });
  } else {
    startObserver();
  }
})();
