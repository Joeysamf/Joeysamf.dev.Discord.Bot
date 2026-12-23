/* Web setup wizard. Vanilla JS, no build step. All DOM is built with textContent
   (never innerHTML with data) because channel/role names are user-controlled. */
(() => {
  'use strict';

  const guildId = location.pathname.split('/').filter(Boolean).pop();
  const API = `/api/setup/${guildId}`;
  const $ = (sel) => document.querySelector(sel);

  /* ------------------------------------------------------------------ helpers */
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = v;
      else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
      else if (k === 'value' || k === 'checked' || k === 'disabled' || k === 'selected') el[k] = v;
      else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
      else el.setAttribute(k, v === true ? '' : v);
    }
    const add = (kid) => {
      if (kid === null || kid === undefined || kid === false) return;
      if (Array.isArray(kid)) kid.forEach(add);
      else el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    };
    kids.forEach(add);
    return el;
  }

  function toast(message, kind) {
    const t = h('div', { class: `toast ${kind || ''}`, text: message });
    $('#toasts').append(t);
    setTimeout(() => t.remove(), 4200);
  }

  async function api(path, opts = {}) {
    const headers = { Accept: 'application/json', ...(opts.headers || {}) };
    if (opts.method && opts.method !== 'GET') headers['X-CSRF-Token'] = S.csrf;
    const res = await fetch(API + path, { credentials: 'same-origin', ...opts, headers });
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON */ }
    if (!res.ok) {
      const err = new Error((data && (data.error || (data.errors || []).join(' '))) || `Request failed (${res.status})`);
      err.status = res.status; err.data = data;
      throw err;
    }
    return data;
  }

  const KIND_ICON = { text: '#', news: '📢', voice: '🔊', stage: '🎙️', category: '📁', forum: '💬' };
  const FEATURE_ORDER = [];
  const SLOT_KEY = {
    status_banner: 'status_banner_url', vote_banner: 'vote_banner_url', session_banner: 'session_banner_url',
    shutdown_banner: 'shutdown_banner_url', reminder_banner: 'reminder_banner_url',
    ticket_banner: 'ticket_banner_url', ticket_logo: 'ticket_logo_url', bot_avatar: 'bot_avatar_url',
  };
  const DEFAULT_TICKETS = [
    { key: 'general', short_slug: 'general', label: 'General Support', emoji: '🏠',
      description: 'For in-game issues, general questions, or Discord help, and to **report players or members**.',
      select_description: 'In-game issues, general questions, Discord help, or reports', roleField: 'ticket_general_role_ids', catField: 'ticket_general_category_id' },
    { key: 'internal_affairs', short_slug: 'ia', label: 'Internal Affairs Support', emoji: '🔨',
      description: 'For staff reports, inquiries in-game when a higher rank is needed.',
      select_description: 'Staff reports or inquiries requiring a higher rank', roleField: 'ticket_ia_role_ids', catField: 'ticket_ia_category_id' },
    { key: 'executive', short_slug: 'exec', label: 'Executive Support', emoji: '🛒',
      description: 'For store issues, senior high rank + report, purchases, perks, or affiliations.',
      select_description: 'Store issues, SHR+ reports, purchases, perks, or affiliations', roleField: 'ticket_executive_role_ids', catField: 'ticket_executive_category_id' },
  ];

  const S = {
    boot: null, cfg: null, csrf: '', steps: [], index: 0, visited: new Set(),
    secrets: { server_key: '', authorization: '' }, postPanel: true,
    users: {}, saving: false, done: null, errors: [],
  };

  /* ------------------------------------------------------------ option sources */
  function channelOptions(kinds) {
    const list = S.boot.channels.filter((c) => kinds.includes(c.kind));
    const groupPos = {};
    list.forEach((c) => {
      const g = c.category || 'No category';
      groupPos[g] = Math.min(groupPos[g] ?? 1e9, c.category ? c.position : -1);
    });
    return list
      .sort((a, b) => (groupPos[a.category || 'No category'] - groupPos[b.category || 'No category']) || a.position - b.position)
      .map((c) => ({ id: c.id, label: c.name, group: c.category || (c.kind === 'category' ? 'Categories' : 'No category'), icon: KIND_ICON[c.kind] }));
  }
  function roleOptions(assignableOnly) {
    return S.boot.roles.map((r) => ({
      id: r.id, label: r.name, color: r.color, icon: '@',
      disabled: !!assignableOnly && !r.assignable,
      note: assignableOnly && !r.assignable ? (r.managed ? 'managed' : 'above my role') : '',
    }));
  }
  const labelFor = (opts, id) => (opts.find((o) => o.id === id) || { label: `Unknown (${id})` });

  /* ---------------------------------------------------------------- components */
  /** Unified searchable picker. multi=false behaves as a single select. */
  function combo({ options, remote, values, onChange, multi = true, placeholder = 'Search…', max = 25, disabled = false }) {
    const wrap = h('div', { class: 'multi' });
    let menu = null; let focusIdx = 0; let query = ''; let remoteOpts = [];
    const input = h('input', { type: 'text', placeholder, autocomplete: 'off', disabled });
    const chips = h('div', { class: `chips${disabled ? ' off' : ''}` });
    const allOpts = () => (remote ? remoteOpts : options());

    function chipFor(id) {
      let label; let color = null; let avatar = null;
      if (remote) { const u = S.users[id]; label = u ? u.name : `User ${id}`; avatar = u && u.avatar; }
      else { const o = labelFor(options(), id); label = (o.icon === '#' || o.icon === '📢' || o.icon === '🔊' || o.icon === '🎙️' || o.icon === '📁' || o.icon === '💬') ? `${o.icon} ${o.label}` : o.label; color = o.color; }
      return h('span', { class: 'chip-item' },
        avatar ? h('img', { src: avatar, alt: '', style: { width: '18px', height: '18px', borderRadius: '50%' } }) : (color !== null || (!remote && options()[0] && options()[0].icon === '@')) ? h('span', { class: 'rdot', style: color ? { background: color } : {} }) : null,
        h('span', { text: label }),
        disabled ? null : h('button', { class: 'x', type: 'button', 'aria-label': 'Remove', text: '×', onclick: (e) => { e.stopPropagation(); onChange(values().filter((v) => v !== id)); draw(); } }));
    }
    function pick(id) {
      const cur = values();
      if (multi) { if (cur.length < max && !cur.includes(id)) onChange([...cur, id]); }
      else onChange([id]);
      query = ''; input.value = ''; closeMenu(); draw();
    }
    function closeMenu() { if (menu) { menu.remove(); menu = null; } chips.classList.remove('open'); }
    function openMenu() {
      if (disabled) return;
      chips.classList.add('open');
      if (!menu) { menu = h('div', { class: 'menu', role: 'listbox' }); wrap.append(menu); }
      drawMenu();
    }
    function drawMenu() {
      if (!menu) return;
      menu.replaceChildren();
      const sel = new Set(values());
      const q = query.toLowerCase();
      const items = allOpts().filter((o) => !sel.has(o.id) && (!q || o.label.toLowerCase().includes(q)));
      if (!items.length) {
        menu.append(h('div', { class: 'empty', text: remote ? (query.length < 2 ? 'Type at least 2 letters to search members…' : 'No members found.') : 'Nothing to pick.' }));
        return;
      }
      focusIdx = Math.min(focusIdx, items.length - 1);
      let lastGroup = null; const frag = [];
      items.slice(0, 250).forEach((o, i) => {
        if (o.group && o.group !== lastGroup) { frag.push(h('div', { class: 'group', text: o.group })); lastGroup = o.group; }
        frag.push(h('button', { type: 'button', class: `opt${i === focusIdx ? ' focus' : ''}${o.disabled ? ' disabled' : ''}`, 'data-i': i,
          onmousedown: (e) => { e.preventDefault(); if (!o.disabled) pick(o.id); } },
          o.avatar ? h('img', { src: o.avatar, alt: '', style: { width: '20px', height: '20px', borderRadius: '50%' } })
            : o.color ? h('span', { class: 'rdot', style: { background: o.color, width: '10px', height: '10px', borderRadius: '50%' } })
              : h('span', { class: 'k', text: o.icon || '' }),
          h('span', { text: o.label }),
          o.note ? h('span', { class: 'hint', text: `(${o.note})` }) : null));
      });
      menu.append(...frag);
      menu._items = items;
    }
    function draw() {
      chips.replaceChildren(...values().map(chipFor), input);
      if (!multi && values().length) input.placeholder = ''; else input.placeholder = placeholder;
    }
    input.addEventListener('focus', openMenu);
    input.addEventListener('input', async () => {
      query = input.value; focusIdx = 0;
      if (remote) {
        if (query.trim().length >= 2) {
          try {
            const data = await api(`/members?q=${encodeURIComponent(query.trim())}`);
            remoteOpts = data.members.map((m) => { S.users[m.id] = { name: m.name, avatar: m.avatar }; return { id: m.id, label: `${m.name} (@${m.username})`, avatar: m.avatar }; });
          } catch (_) { remoteOpts = []; }
        } else remoteOpts = [];
      }
      openMenu(); drawMenu();
    });
    input.addEventListener('keydown', (e) => {
      if (!menu || !menu._items) { if (e.key === 'ArrowDown') openMenu(); return; }
      if (e.key === 'ArrowDown') { focusIdx = Math.min(focusIdx + 1, menu._items.length - 1); drawMenu(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { focusIdx = Math.max(focusIdx - 1, 0); drawMenu(); e.preventDefault(); }
      else if (e.key === 'Enter') { const o = menu._items[focusIdx]; if (o && !o.disabled) pick(o.id); e.preventDefault(); }
      else if (e.key === 'Escape') closeMenu();
      else if (e.key === 'Backspace' && !input.value && values().length) { onChange(values().slice(0, -1)); draw(); }
    });
    input.addEventListener('blur', () => setTimeout(closeMenu, 120));
    chips.addEventListener('click', () => input.focus());
    wrap.append(chips); draw();
    return wrap;
  }

  const field = (label, control, hint) => h('div', { class: 'field' }, label ? h('label', { text: label }) : null, control, hint ? h('div', { class: 'hint', text: hint }) : null);
  const section = (title, ...kids) => h('div', { class: 'section' }, title ? h('h3', { class: 'section-title', text: title }) : null, ...kids);

  function textInput(key, { placeholder = '', max, type = 'text', transform } = {}) {
    return h('input', { type, placeholder, maxlength: max, value: S.cfg[key] ?? '', autocomplete: 'off',
      oninput: (e) => { S.cfg[key] = transform ? transform(e.target.value) : e.target.value; touch(); } });
  }
  function textArea(key, { placeholder = '', max = 1000, rows = 4, onchange } = {}) {
    return h('textarea', { placeholder, maxlength: max, rows, value: S.cfg[key] ?? '',
      oninput: (e) => { S.cfg[key] = e.target.value; touch(); if (onchange) onchange(); } });
  }
  function toggle(key, title, desc) {
    return h('div', { class: 'toggle-row' },
      h('div', {}, h('div', { style: { fontWeight: 600 }, text: title }), desc ? h('div', { class: 'hint', text: desc }) : null),
      h('label', { class: 'switch' }, h('input', { type: 'checkbox', checked: !!S.cfg[key], onchange: (e) => { S.cfg[key] = e.target.checked; touch(); } }), h('span')));
  }
  function channelField(key, label, kinds, hint, placeholder) {
    return field(label, combo({
      options: () => channelOptions(kinds), multi: false, placeholder: placeholder || 'Choose a channel…',
      values: () => (S.cfg[key] ? [S.cfg[key]] : []),
      onChange: (ids) => { S.cfg[key] = ids[0] || null; touch(); },
    }), hint);
  }
  function roleField(key, label, hint, { assignable = false, disabled = false } = {}) {
    return field(label, combo({
      options: () => roleOptions(assignable), placeholder: 'Add roles…', disabled,
      values: () => S.cfg[key] || [], onChange: (ids) => { S.cfg[key] = ids; touch(); },
    }), hint);
  }
  function userField(key, label, hint, { disabled = false } = {}) {
    return field(label, combo({
      remote: true, placeholder: 'Search members by name…', disabled,
      values: () => S.cfg[key] || [], onChange: (ids) => { S.cfg[key] = ids; touch(); },
    }), hint);
  }

  function uploader(slot, label, hint) {
    const key = SLOT_KEY[slot];
    const thumb = h('div', { class: 'thumb' });
    const urlInput = h('input', { type: 'text', placeholder: 'or paste an image URL (https://…)', value: S.cfg[key] || '',
      oninput: (e) => { S.cfg[key] = e.target.value.trim() || null; paint(); touch(); } });
    const fileInput = h('input', { type: 'file', accept: 'image/png,image/jpeg,image/gif,image/webp', hidden: true });
    const box = h('div', { class: 'upload' });
    const status = h('div', { class: 'hint' });
    function paint() {
      const url = S.cfg[key];
      thumb.style.backgroundImage = url ? `url("${String(url).replace(/"/g, '%22')}")` : '';
      thumb.textContent = url ? '' : 'No image';
    }
    async function send(file) {
      if (!file) return;
      if (file.size > 8 * 1024 * 1024) { toast('Image is too large (max 8 MB).', 'bad'); return; }
      const fd = new FormData(); fd.append('file', file);
      status.textContent = 'Uploading…';
      try {
        const data = await api(`/upload/${slot}`, { method: 'POST', body: fd });
        S.cfg[key] = data.url; urlInput.value = data.url; paint(); touch();
        status.textContent = slot === 'bot_avatar' ? 'Uploaded and applied to the bot in your server.' : 'Uploaded ✓';
        toast(data.warning || 'Image uploaded', data.warning ? 'bad' : 'ok');
      } catch (e) { status.textContent = ''; toast(e.message, 'bad'); }
    }
    fileInput.addEventListener('change', () => send(fileInput.files[0]));
    ['dragenter', 'dragover'].forEach((ev) => box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.add('drag'); }));
    ['dragleave', 'drop'].forEach((ev) => box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.remove('drag'); }));
    box.addEventListener('drop', (e) => send(e.dataTransfer.files[0]));
    box.append(thumb, h('div', { class: 'u-main' },
      h('div', { class: 'u-title', text: label }),
      hint ? h('div', { class: 'hint', text: hint }) : null,
      h('div', { class: 'u-actions' },
        h('button', { class: 'btn btn-sm', type: 'button', text: 'Upload image', onclick: () => fileInput.click() }),
        h('button', { class: 'btn btn-sm btn-ghost btn-danger', type: 'button', text: 'Remove', onclick: () => { S.cfg[key] = null; urlInput.value = ''; paint(); touch(); } })),
      urlInput, status, fileInput));
    paint();
    return box;
  }

  function embedPreview({ title, body, thumb }) {
    return h('div', { class: 'preview' },
      h('div', { class: 'p-row' },
        h('div', {}, h('div', { class: 'p-title', text: title }), h('div', { class: 'p-body', text: body })),
        thumb ? h('img', { src: thumb, alt: '' }) : null));
  }

  /* --------------------------------------------------------------------- steps */
  const STEP_RENDER = {};

  STEP_RENDER.features = () => {
    const wrap = h('div');
    const draftNote = localStorage.getItem(draftKey()) ? h('div', { class: 'alert info' },
      'Restored your unsaved draft from this browser. ',
      h('button', { class: 'btn btn-sm btn-ghost', text: 'Discard draft', onclick: () => { localStorage.removeItem(draftKey()); location.reload(); } })) : null;
    if (draftNote) wrap.append(draftNote);
    wrap.append(h('p', { class: 'muted', style: { margin: '0 0 16px' }, text: 'Pick everything you want to use. You will be guided through permissions and then only the features you select.' }));
    const grid = h('div', { class: 'feature-grid' });
    S.boot.features.forEach((f) => {
      const on = S.cfg.enabled_features.includes(f.key);
      grid.append(h('button', { type: 'button', class: `feature${on ? ' on' : ''}`, 'aria-pressed': on,
        onclick: () => {
          const set = new Set(S.cfg.enabled_features);
          if (set.has(f.key)) set.delete(f.key); else set.add(f.key);
          S.cfg.enabled_features = FEATURE_ORDER.filter((k) => set.has(k));
          buildSteps(); touch(); render();
        } },
        h('span', { class: 'check', text: '✓' }), h('div', { class: 'f-icon', text: f.icon }),
        h('div', { class: 'f-title', text: f.title }), h('div', { class: 'f-desc', text: f.description })));
    });
    wrap.append(grid, h('div', { class: 'row-end', style: { marginTop: '14px' } },
      h('button', { class: 'btn btn-sm', type: 'button', text: 'Select all', onclick: () => { S.cfg.enabled_features = [...FEATURE_ORDER]; buildSteps(); touch(); render(); } }),
      h('button', { class: 'btn btn-sm btn-ghost', type: 'button', text: 'Clear', onclick: () => { S.cfg.enabled_features = []; buildSteps(); touch(); render(); } })));
    return wrap;
  };

  STEP_RENDER.permissions = () => {
    const locked = !S.boot.privileged;
    const tier = (cls, badge, title, lines, ...controls) => h('div', { class: `tier ${cls}` },
      h('span', { class: 'badge', text: badge }), h('h2', { text: title }), h('ul', {}, lines.map((l) => h('li', { text: l }))), ...controls);
    return h('div', {},
      h('p', { class: 'muted', style: { margin: '0 0 18px' }, text: 'Choose who can do what. Higher tiers include everything below them. Anyone with Manage Server is always a Mod Manager.' }),
      h('div', { class: 'grid cols-3' },
        tier('t1', 'Tier 1', 'Mods', ['Run ER:LC mod-level in-game commands', 'No :ban, :shutdown, :kickall…', 'Use /purge and view mod calls'],
          roleField('mod_role_ids', 'Mod roles'), userField('mod_user_ids', 'Mod members')),
        tier('t2', 'Tier 2', 'Admins', ['Run every in-game ER:LC command', 'Includes bans and shutdowns'],
          roleField('admin_role_ids', 'Admin roles'), userField('admin_user_ids', 'Admin members')),
        tier('t3', 'Tier 3', 'Mod Managers', ['Use /setup, /upload', 'Ticket panels, sessions, staff & auto-roles', 'Manage this setup page'],
          roleField('mod_manager_role_ids', 'Mod Manager roles', null, { disabled: locked }),
          userField('mod_manager_user_ids', 'Mod Manager members', null, { disabled: locked }),
          locked ? h('div', { class: 'alert warn', text: 'Only members with Manage Server can change Mod Managers.' }) : null)));
  };

  STEP_RENDER.erlc = () => {
    const c = S.cfg; const wrap = h('div');
    const testOut = h('div', { style: { marginTop: '10px' } });
    const keyInput = h('input', { type: 'password', autocomplete: 'off', placeholder: c.has_server_key ? '•••••••• (saved — leave blank to keep)' : 'Paste your ER:LC Server Key',
      oninput: (e) => { S.secrets.server_key = e.target.value; touch(); } });
    const authInput = S.boot.uses_global_authorization ? null : h('input', { type: 'password', autocomplete: 'off',
      placeholder: c.has_authorization ? '•••••••• (saved — leave blank to keep)' : 'Paste your ER:LC Authorization Key',
      oninput: (e) => { S.secrets.authorization = e.target.value; touch(); } });
    wrap.append(
      section('Connection',
        h('div', { class: 'grid' },
          field('Server Key', keyInput, 'ER:LC → Server Settings → API. Stored encrypted; never shown again after saving.'),
          authInput ? field('Authorization Key', authInput, null) : h('div', { class: 'alert ok', text: 'This bot provides the Authorization Key for you — you only need your Server Key.' })),
        h('div', { style: { marginTop: '12px', display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' } },
          h('button', { class: 'btn', type: 'button', text: 'Test connection', onclick: async (e) => {
            if (!S.secrets.server_key.trim()) { testOut.replaceChildren(h('div', { class: 'alert warn', text: 'Enter a Server Key above to test it.' })); return; }
            e.target.disabled = true; testOut.replaceChildren(h('span', { class: 'hint', text: 'Testing…' }));
            try {
              const r = await api('/erlc/test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ server_key: S.secrets.server_key, authorization: S.secrets.authorization }) });
              testOut.replaceChildren(r.ok ? h('div', { class: 'alert ok', text: `Connected to "${r.server_name || 'your server'}" — ${r.players ?? '?'} / ${r.max_players ?? '?'} players online.` })
                : h('div', { class: 'alert bad', text: `Connection failed: ${r.error}` }));
            } catch (err) { testOut.replaceChildren(h('div', { class: 'alert bad', text: err.message })); }
            e.target.disabled = false;
          } }),
          c.has_server_key ? h('span', { class: 'pill ok', text: `Saved${c.server_name ? ` · ${c.server_name}` : ''}` }) : h('span', { class: 'pill', text: 'Not connected yet' })),
        testOut),
      section('Channels', h('div', { class: 'grid cols-2' },
        channelField('status_channel_id', 'Live status & sessions channel', ['text', 'news'], 'The auto-updating server card and session announcements appear here. Announcement channels are supported.'),
        channelField('log_channel_id', 'In-game command log channel', ['text', 'news'], 'Where commands run through the bot are logged.'),
        channelField('erlc_log_channel_id', 'Live ER:LC feed channel', ['text', 'news'], 'Join/leave, kills, commands and mod calls stream here.'),
        field('Command channels', combo({ options: () => channelOptions(['text', 'news']), placeholder: 'Anywhere (leave empty)…', values: () => S.cfg.command_channel_ids || [], onChange: (ids) => { S.cfg.command_channel_ids = ids; touch(); } }), 'Limit where prefix commands work. Empty = everywhere.'))),
      section('Live feeds', h('div', { class: 'checks' }, [['joinlogs', 'Join / leave'], ['killlogs', 'Kill log'], ['commandlogs', 'Command log'], ['modcalls', 'Mod calls']].map(([k, label]) =>
        h('label', { class: 'check-pill' }, h('input', { type: 'checkbox', checked: c.erlc_log_feeds.includes(k),
          onchange: (e) => { const s = new Set(c.erlc_log_feeds); if (e.target.checked) s.add(k); else s.delete(k); c.erlc_log_feeds = [...s]; touch(); } }), label)))));
    return wrap;
  };

  STEP_RENDER.sessions = () => h('div', {},
    section('Pings & voting', h('div', { class: 'grid cols-2' },
      roleField('ping_role_ids', 'Session ping roles', 'Pinged for /ssv votes, session starts and /su reminder.'),
      field('Vote threshold', textInput('vote_threshold', { type: 'number', placeholder: '15', transform: (v) => Number(v) || 15 }), 'Votes needed before a session can start (1–100).'))),
    section('Schedule & footer', h('div', { class: 'grid cols-2' },
      field('SSU start times', textArea('schedule_text', { max: 500, placeholder: 'Monday - Friday: 3:00 PM ~ 4:00 PM\nSaturday - Sunday: 1:00 PM ~ 2:00 PM' })),
      field('Status card footer', textArea('status_footer_text', { max: 500, placeholder: 'Leave blank for the default notice.' })))),
    section('Banners', h('div', { class: 'grid' },
      uploader('status_banner', 'Live status banner', 'Top of the live server card.'),
      uploader('vote_banner', 'Session vote banner', 'Shown on /ssv.'),
      uploader('session_banner', 'Session startup banner', 'Shown on /ss.'),
      uploader('shutdown_banner', 'Shutdown banner', 'Shown on /ssd.'),
      uploader('reminder_banner', 'SSU reminder banner', 'Shown on /su reminder (falls back to the startup banner).'))));

  function seedTickets() {
    S.cfg.ticket_categories = DEFAULT_TICKETS.map((t) => ({ key: t.key, short_slug: t.short_slug, label: t.label, emoji: t.emoji,
      description: t.description, select_description: t.select_description, role_ids: [...(S.cfg[t.roleField] || [])], category_id: S.cfg[t.catField] || null }));
  }
  STEP_RENDER.tickets = () => {
    const c = S.cfg; const cats = c.ticket_categories; const wrap = h('div');
    wrap.append(section('Setup', h('div', { class: 'grid cols-2' },
      channelField('ticket_panel_channel_id', 'Ticket embed channel', ['text', 'news'], 'The auto-updating ticket support embed is posted here automatically when you save.'),
      channelField('ticket_category_id', 'Default ticket category', ['category'], 'Fallback Discord category when a ticket type does not pick its own.', 'Choose a default category…')),
      h('div', { class: 'grid cols-2', style: { marginTop: '14px' } },
        toggle('ticket_per_category_limit', 'One ticket per type', 'Members can have one open ticket in each type instead of one total.'),
        toggle('ticket_require_modal', 'Ask a few questions first', 'Show a short form before the ticket opens.'))));
    if (!cats.length) {
      wrap.append(section('Ticket types',
        h('div', { class: 'alert info', text: 'Using the 3 default ticket types. Pick staff roles and an optional separate Discord category for each one, or customize the types below.' }),
        h('div', { class: 'grid cols-3', style: { marginTop: '14px' } }, DEFAULT_TICKETS.map((t) => h('div', { class: 'tier' },
          h('h2', { text: `${t.emoji} ${t.label}` }),
          roleField(t.roleField, 'Staff roles (view + ping)'),
          channelField(t.catField, 'Discord category (optional)', ['category'], null, 'Use default category…')))),
        h('div', { style: { marginTop: '14px' } }, h('button', { class: 'btn', type: 'button', text: 'Customize ticket types', onclick: () => { seedTickets(); touch(); render(); } }))));
    } else {
      const list = h('div');
      cats.forEach((cat, i) => {
        const bind = (k, opts = {}) => h('input', { type: 'text', value: cat[k] || '', maxlength: opts.max, placeholder: opts.ph || '', oninput: (e) => { cat[k] = e.target.value; touch(); } });
        list.append(h('div', { class: 'list-card' },
          h('div', { class: 'grid', style: { gridTemplateColumns: '90px 1fr' } }, field('Emoji', bind('emoji', { max: 64, ph: '🎫' })), field('Name', bind('label', { max: 80, ph: 'e.g. Staff Applications' }))),
          field('Panel description', h('textarea', { rows: 2, maxlength: 500, value: cat.description || '', oninput: (e) => { cat.description = e.target.value; touch(); } })),
          field('Dropdown hint', bind('select_description', { max: 100, ph: 'Short text under the name in the menu' })),
          h('div', { class: 'grid cols-2' },
            field('Staff roles (view + ping)', combo({ options: () => roleOptions(false), placeholder: 'Add roles…', values: () => cat.role_ids || [], onChange: (ids) => { cat.role_ids = ids; touch(); } })),
            field('Discord category (optional)', combo({ options: () => channelOptions(['category']), multi: false, placeholder: 'Use default category…', values: () => (cat.category_id ? [cat.category_id] : []), onChange: (ids) => { cat.category_id = ids[0] || null; touch(); } }))),
          h('div', { class: 'row-end' },
            h('button', { class: 'btn btn-sm btn-ghost', type: 'button', text: '↑', disabled: i === 0, onclick: () => { [cats[i - 1], cats[i]] = [cats[i], cats[i - 1]]; touch(); render(); } }),
            h('button', { class: 'btn btn-sm btn-ghost', type: 'button', text: '↓', disabled: i === cats.length - 1, onclick: () => { [cats[i + 1], cats[i]] = [cats[i], cats[i + 1]]; touch(); render(); } }),
            h('button', { class: 'btn btn-sm btn-danger', type: 'button', text: 'Delete', onclick: () => { cats.splice(i, 1); touch(); render(); } }))));
      });
      wrap.append(section('Ticket types', list, h('div', { class: 'row-end', style: { marginTop: '14px' } },
        h('button', { class: 'btn btn-sm', type: 'button', text: '+ Add ticket type', disabled: cats.length >= 25, onclick: () => { cats.push({ key: '', short_slug: '', label: 'New ticket type', emoji: '🎫', description: '', select_description: '', role_ids: [], category_id: null }); touch(); render(); } }),
        h('button', { class: 'btn btn-sm btn-ghost btn-danger', type: 'button', text: 'Reset to defaults', onclick: () => { if (confirm('Remove your custom ticket types and use the 3 defaults?')) { c.ticket_categories = []; touch(); render(); } } }))));
    }
    wrap.append(section('Panel images', h('div', { class: 'grid' }, uploader('ticket_banner', 'Ticket panel banner', 'Shown at the top of the ticket support embed.'), uploader('ticket_logo', 'Ticket panel bottom logo', null))),
      h('div', { class: 'alert info', style: { marginTop: '18px' }, text: 'Your ticket embed is posted automatically to the selected channel when you save and stays updated whenever settings change.' }));
    return wrap;
  };

  STEP_RENDER.music = () => h('div', {}, roleField('dj_role_ids', 'DJ roles', 'Members with these roles can control music. Leave empty to let everyone control playback.'));
  STEP_RENDER.staff_management = () => h('div', {},
    h('p', { class: 'muted', style: { margin: '0 0 16px' }, text: 'Powers /promote, /demote and /infraction (issue, history, void).' }),
    h('div', { class: 'grid cols-2' },
      channelField('staff_promotions_channel_id', 'Promotions channel', ['text', 'news']),
      channelField('staff_infractions_channel_id', 'Infractions & demotions channel', ['text', 'news'])));
  STEP_RENDER.feedback = () => h('div', {},
    h('div', { class: 'grid cols-2' },
      channelField('feedback_channel_id', 'Staff feedback reviews channel', ['text', 'news'], 'Reviews from /staff feedback are posted here.'),
      channelField('feedback_panel_channel_id', 'Staff feedback embed channel', ['text', 'news'], 'The auto-updating Staff Feedback info embed is posted here automatically when you save.')));
  STEP_RENDER.mod_scenes = () => h('div', {}, channelField('mod_scene_lobby_vc_id', 'Mod scene lobby voice channel', ['voice', 'stage'], 'Joining this channel creates a temporary private scene channel.', 'Choose a voice channel…'));

  STEP_RENDER.autoroles = () => {
    const c = S.cfg; const maps = c.reaction_role_mappings; const rows = h('div', { class: 'grid' });
    maps.forEach((m, i) => rows.append(h('div', { class: 'map-row' },
      h('input', { type: 'text', value: m.emoji, maxlength: 64, placeholder: '😀', oninput: (e) => { m.emoji = e.target.value; touch(); } }),
      combo({ options: () => roleOptions(true), multi: false, placeholder: 'Role…', values: () => (m.role_id ? [m.role_id] : []), onChange: (ids) => { m.role_id = ids[0] || null; touch(); } }),
      h('input', { type: 'text', value: m.label || '', maxlength: 80, placeholder: 'Label (optional)', oninput: (e) => { m.label = e.target.value; touch(); } }),
      h('button', { class: 'btn btn-sm btn-danger', type: 'button', text: '✕', 'aria-label': 'Remove', onclick: () => { maps.splice(i, 1); touch(); render(); } }))));
    const rr = (id) => (S.boot.roles.find((r) => r.id === id) || {}).name;
    return h('div', {},
      section('Join roles', roleField('join_role_ids', 'Give new members these roles', 'e.g. a "Member" role, applied automatically when someone joins.', { assignable: true })),
      section('Reaction roles', h('div', { class: 'grid' },
        h('div', { class: 'grid cols-2' }, channelField('reaction_role_channel_id', 'Panel channel', ['text', 'news']),
          field('Panel title', textInput('reaction_role_title', { max: 256, placeholder: 'Pick your roles' }))),
        field('Panel description', textArea('reaction_role_description', { max: 2000, rows: 3, placeholder: 'React below to get a role.' })),
        rows,
        h('div', { class: 'row-end' }, h('button', { class: 'btn btn-sm', type: 'button', text: '+ Add emoji → role', disabled: maps.length >= 20, onclick: () => { maps.push({ emoji: '', role_id: null, label: '' }); touch(); render(); } })),
        toggle('__postPanel', 'Post / refresh the panel when I save', 'Posts the embed with every reaction attached.'),
        maps.length ? embedPreview({ title: c.reaction_role_title || 'Pick your roles', body: `${c.reaction_role_description || 'React below to get a role.'}\n\n${maps.filter((m) => m.emoji && m.role_id).map((m) => `${m.emoji}  ${m.label || rr(m.role_id) || 'Role'}`).join('\n')}` }) : null)));
  };

  STEP_RENDER.welcome = () => {
    const out = h('div');
    const paint = () => {
      const count = S.boot.guild.member_count || 1;
      const msg = (S.cfg.welcome_message || "Welcome to {server}, {user}! You're member #{member_count}.")
        .replace(/\{user\}/g, `@${S.boot.user.name}`).replace(/\{username\}/g, S.boot.user.name)
        .replace(/\{server\}/g, S.boot.guild.name).replace(/\{member_count\}/g, String(count));
      out.replaceChildren(h('div', { class: 'preview', style: { borderLeft: 'none', padding: '14px 16px' } },
        h('div', { class: 'p-body', style: { marginBottom: '10px' }, text: msg }),
        h('button', { class: 'btn btn-sm', type: 'button', disabled: true, text: `Members: ${count}` })));
    };
    paint();
    return h('div', {},
      h('div', { class: 'grid cols-2' },
        h('div', { class: 'grid' },
          channelField('welcome_channel_id', 'Welcome channel', ['text', 'news'], 'Every new member gets a welcome message with a member count button.'),
          field('Custom message (optional)', textArea('welcome_message', { max: 1000, onchange: paint, placeholder: "Welcome to {server}, {user}! You're member **#{member_count}**." }), 'Placeholders: {user} {username} {server} {member_count}')),
        h('div', {}, h('h3', { class: 'section-title', text: 'Preview' }), out)));
  };

  STEP_RENDER.stats_channels = () => h('div', {},
    h('div', { class: 'alert info', text: 'Tip: use a voice channel and deny @everyone "Connect" so it looks like a counter. Discord limits renames to about 2 per 10 minutes, so these update every ~5 minutes.' }),
    h('div', { class: 'grid cols-2', style: { marginTop: '16px' } },
      h('div', { class: 'grid' }, channelField('member_count_channel_id', 'Member count channel', ['voice', 'text', 'news', 'stage']),
        field('Name format', textInput('member_count_format', { max: 100, placeholder: 'Members: {count}' }), 'Use {count}.')),
      h('div', { class: 'grid' }, channelField('join_code_channel_id', 'In-game join code channel', ['voice', 'text', 'news', 'stage']),
        field('Name format', textInput('join_code_format', { max: 100, placeholder: 'Join Code: {code}' }), 'Use {code}. Shows "Offline" when the server is down.'))));

  STEP_RENDER.branding = () => h('div', {},
    h('div', { class: 'grid cols-2' },
      field('Bot name in this server', textInput('bot_nickname', { max: 32, placeholder: S.boot.bot.name }), 'Leave blank to use the default name.'),
      h('div', { class: 'grid' }, uploader('bot_avatar', 'Bot profile picture', 'Applied to the bot in your server immediately when you upload.'))));

  STEP_RENDER.review = () => {
    const c = S.cfg; const wrap = h('div');
    if (S.errors.length) wrap.append(h('div', {}, S.errors.map((e) => h('div', { class: 'alert bad', text: e }))));
    const perm = S.boot.bot_permissions.filter((p) => !p.granted);
    if (perm.length) wrap.append(h('div', { class: 'alert warn', style: { marginBottom: '14px' } },
      `I'm missing permissions in this server: ${perm.map((p) => p.name).join(', ')}. Some features may not work until they're granted.`));
    const sum = [];
    const count = (a) => (a || []).length;
    sum.push(['🔐', 'Permissions', `${count(c.mod_role_ids) + count(c.mod_user_ids)} mod · ${count(c.admin_role_ids) + count(c.admin_user_ids)} admin · ${count(c.mod_manager_role_ids) + count(c.mod_manager_user_ids)} manager`]);
    S.boot.features.filter((f) => c.enabled_features.includes(f.key)).forEach((f) => {
      const chosen = [];
      const ch = (k) => { if (c[k]) chosen.push(labelFor(channelOptions(['text', 'news', 'voice', 'stage', 'category']), c[k]).label); };
      if (f.key === 'erlc') { ch('status_channel_id'); chosen.push(c.has_server_key || S.secrets.server_key ? 'connected' : 'NOT connected'); }
      if (f.key === 'sessions') chosen.push(`${count(c.ping_role_ids)} ping role(s)`, `vote ${c.vote_threshold}`);
      if (f.key === 'tickets') { ch('ticket_panel_channel_id'); chosen.push(count(c.ticket_categories) ? `${count(c.ticket_categories)} custom types` : '3 default types'); }
      if (f.key === 'autoroles') chosen.push(`${count(c.join_role_ids)} join role(s)`, `${count(c.reaction_role_mappings)} reaction role(s)`);
      if (f.key === 'welcome') ch('welcome_channel_id');
      if (f.key === 'stats_channels') { ch('member_count_channel_id'); ch('join_code_channel_id'); }
      if (f.key === 'staff_management') { ch('staff_promotions_channel_id'); ch('staff_infractions_channel_id'); }
      if (f.key === 'feedback') { ch('feedback_channel_id'); ch('feedback_panel_channel_id'); }
      if (f.key === 'mod_scenes') ch('mod_scene_lobby_vc_id');
      if (f.key === 'music') chosen.push(`${count(c.dj_role_ids)} DJ role(s)`);
      if (f.key === 'branding') chosen.push(c.bot_nickname || 'default name');
      sum.push([f.icon, f.title, chosen.join(' · ') || 'Default settings']);
    });
    wrap.append(h('p', { class: 'muted', style: { margin: '0 0 16px' }, text: 'Here is what will be applied. Live cards, panels and channel names refresh as soon as you save.' }),
      h('div', { class: 'review-grid' }, sum.map(([icon, title, body]) => h('div', { class: 'review-item' }, h('div', { class: 'r-h' }, h('span', { text: icon }), h('span', { text: title })), h('div', { class: 'r-b', text: body })))),
      section('Bot permissions in this server', h('div', { class: 'perm-list' }, S.boot.bot_permissions.map((p) => h('div', { class: `perm ${p.granted ? 'ok' : 'no'}`, text: p.name })))));
    return wrap;
  };

  /* ---------------------------------------------------------------- navigation */
  const META = {
    features: { title: 'Choose your features', icon: '🧭', sub: 'Pick what you want to set up' },
    permissions: { title: 'Permissions', icon: '🔐', sub: 'Mods, Admins & Mod Managers' },
    review: { title: 'Review & save', icon: '🚀', sub: 'Apply everything' },
  };
  const SUBTITLES = {
    erlc: 'Connect your private server and pick where live info appears.',
    sessions: 'Votes, reminders, schedules and banners for hosting sessions.',
    tickets: 'Ticket types, staff roles and panel look.',
    music: 'Who can DJ in voice channels.',
    staff_management: 'Where promotions, demotions and infractions are logged.',
    feedback: 'Where staff reviews are posted.',
    mod_scenes: 'Temporary private voice scenes for moderation.',
    autoroles: 'Join roles and reaction-role panels.',
    welcome: 'Greet new members with their name and avatar.',
    stats_channels: 'Auto-updating member count and join code channels.',
    branding: 'Your bot’s name and profile picture in this server.',
  };

  function buildSteps() {
    const feats = S.boot.features.filter((f) => S.cfg.enabled_features.includes(f.key));
    S.steps = [
      { id: 'features', ...META.features },
      { id: 'permissions', ...META.permissions },
      ...feats.map((f) => ({ id: f.key, title: f.title, icon: f.icon, sub: 'Configure' })),
      { id: 'review', ...META.review },
    ];
    if (S.index >= S.steps.length) S.index = S.steps.length - 1;
  }

  function renderStepper() {
    const nav = $('#stepper'); nav.replaceChildren();
    S.steps.forEach((st, i) => nav.append(h('button', { type: 'button', class: `step${i === S.index ? ' active' : ''}${S.visited.has(st.id) && i !== S.index ? ' done' : ''}`,
      onclick: () => go(i) },
      h('span', { class: 'dot', text: S.visited.has(st.id) && i !== S.index ? '✓' : st.icon }),
      h('span', {}, h('div', { class: 'label', text: st.title }), h('div', { class: 'sub', text: st.sub })))));
    const pct = S.steps.length > 1 ? Math.round((S.index / (S.steps.length - 1)) * 100) : 0;
    $('#progressBar').style.width = `${pct}%`; $('#progressPct').textContent = `${pct}%`;
    $('#progressText').textContent = `Step ${S.index + 1} of ${S.steps.length}`;
  }

  function render({ scrollTop = false } = {}) {
    if (S.done) return renderDone();
    const st = S.steps[S.index];
    S.visited.add(st.id);
    renderStepper();
    $('#stepIcon').textContent = st.icon; $('#stepTitle').textContent = st.title;
    $('#stepSubtitle').textContent = SUBTITLES[st.id] || ({ features: 'Choose what this bot should do for your server.', permissions: 'Control who can run commands and manage the bot.', review: 'Double-check, then save.' })[st.id] || '';
    const body = $('#stepBody'); body.replaceChildren(STEP_RENDER[st.id]());
    const card = $('#card'); card.hidden = false;
    if (scrollTop) {
      card.style.animation = 'none'; void card.offsetWidth; card.style.animation = '';
    }
    const last = S.index === S.steps.length - 1;
    $('#backBtn').style.visibility = S.index === 0 ? 'hidden' : 'visible';
    const next = $('#nextBtn'); next.textContent = last ? (S.saving ? 'Saving…' : 'Save & Apply ✨') : 'Next →'; next.disabled = S.saving;
    $('#navBar').hidden = false;
    if (scrollTop) window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function go(i) {
    if (i < 0 || i >= S.steps.length) return;
    if (S.index === 0 && i > 0 && !S.cfg.enabled_features.length) { toast('Pick at least one feature to continue.', 'bad'); return; }
    S.index = i; render({ scrollTop: true });
  }

  /* ----------------------------------------------------------------- persistence */
  const draftKey = () => `erlc-setup:${S.boot.guild.id}:${S.boot.user.id}`;
  let draftTimer = null;
  function touch() {
    S.errors = [];
    clearTimeout(draftTimer);
    draftTimer = setTimeout(() => {
      try { localStorage.setItem(draftKey(), JSON.stringify(S.cfg)); $('#saveState').textContent = 'Draft saved in this browser'; } catch (_) { /* ignore */ }
    }, 400);
  }

  function buildPayload() {
    const p = { ...S.cfg };
    ['has_server_key', 'has_authorization', 'uses_global_authorization', 'server_name', 'configured', '__postPanel'].forEach((k) => delete p[k]);
    p.ticket_categories = (S.cfg.ticket_categories || []).map((c) => ({ ...c }));
    p.reaction_role_mappings = (S.cfg.reaction_role_mappings || []).filter((m) => m.emoji && m.role_id);
    if (S.secrets.server_key.trim()) p.server_key = S.secrets.server_key.trim();
    if (S.secrets.authorization.trim()) p.authorization = S.secrets.authorization.trim();
    return p;
  }

  async function save() {
    if (S.saving) return;
    if (!S.cfg.enabled_features.length) { toast('Pick at least one feature first.', 'bad'); go(0); return; }
    S.saving = true; S.errors = []; render();
    try {
      const data = await api('/apply', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ config: buildPayload(), post_reaction_panel: S.postPanel }) });
      localStorage.removeItem(draftKey());
      S.done = data; S.saving = false; render();
    } catch (e) {
      S.saving = false; S.errors = (e.data && e.data.errors) || [e.message];
      render(); toast('Some settings need attention.', 'bad');
    }
  }

  function renderDone() {
    const d = S.done; $('#navBar').hidden = true;
    $('#stepper').querySelectorAll('.step').forEach((el) => el.classList.add('done'));
    $('#progressBar').style.width = '100%'; $('#progressPct').textContent = '100%';
    const lic = d.license && d.license.auto_activated && d.license.key ? d.license : null;
    const licBox = lic ? h('div', {
      class: 'alert ok',
      style: { maxWidth: '560px', margin: '18px auto', textAlign: 'left', display: 'flex', flexDirection: 'column', gap: '8px' },
    },
      h('div', { style: { fontWeight: '650' }, text: '🔑 License auto-generated & bot activated!' }),
      h('div', { class: 'muted', style: { fontSize: '13px' }, text: 'Your server has been automatically activated with a dedicated license key. Save a copy for your records:' }),
      h('div', { style: { display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' } },
        h('code', { style: { flex: '1', padding: '7px 10px', borderRadius: '8px', background: 'rgba(0,0,0,0.35)', wordBreak: 'break-all', fontSize: '12px' }, text: lic.key }),
        h('button', {
          class: 'btn',
          type: 'button',
          text: 'Copy key',
          onclick: () => {
            if (navigator.clipboard && navigator.clipboard.writeText) {
              navigator.clipboard.writeText(lic.key).then(() => toast('License key copied!', 'ok')).catch(() => {});
            }
          },
        }),
      ),
    ) : null;
    $('#card').replaceChildren(h('div', { class: 'success' },
      h('div', { class: 'big', text: '✓' }), h('h1', { text: 'Your server is set up!' }),
      h('p', { class: 'muted', text: lic ? 'Your license is active and live cards, panels and channels have been updated.' : 'Live cards, panels and channels have been updated.' }),
      licBox,
      d.warnings && d.warnings.length ? h('div', { style: { textAlign: 'left', maxWidth: '560px', margin: '18px auto' } }, d.warnings.map((w) => h('div', { class: 'alert warn', text: w }))) : null,
      h('div', { class: 'alert info', style: { maxWidth: '560px', margin: '18px auto', textAlign: 'left' }, text: 'Next in Discord: your configured embeds have been posted automatically — use /ssv or /ss when you are ready to host a session.' }),
      h('div', { style: { display: 'flex', gap: '10px', justifyContent: 'center', flexWrap: 'wrap', marginTop: '10px' } },
        h('a', { class: 'btn btn-primary', href: S.boot.dashboard_url, text: 'Open dashboard' }),
        h('button', { class: 'btn', type: 'button', text: 'Keep editing', onclick: () => { S.done = null; S.visited.clear(); location.reload(); } }))));
    $('#card').hidden = false;
  }

  /* ------------------------------------------------------------------------ boot */
  function fatal(title, message) {
    $('#loading').hidden = true; $('#card').hidden = true; $('#navBar').hidden = true;
    const f = $('#fatal'); f.hidden = false;
    f.replaceChildren(h('h2', { text: title }), h('p', { text: message }), h('p', {}, h('a', { class: 'btn', href: '/dashboard', text: '← Back to servers' })));
  }

  async function init() {
    let boot;
    try { boot = await api('/bootstrap'); } catch (e) {
      if (e.status === 401) { location.href = `/auth/login?next=${encodeURIComponent(location.pathname)}`; return; }
      fatal(e.status === 403 ? 'No access' : 'Could not load setup', e.message); return;
    }
    S.boot = boot; S.csrf = boot.csrf; S.cfg = boot.config;
    S.boot.features.forEach((f) => FEATURE_ORDER.push(f.key));
    Object.assign(S.users, boot.users || {});
    Object.defineProperty(S.cfg, '__postPanel', { enumerable: false, configurable: true,
      get: () => S.postPanel, set: (v) => { S.postPanel = !!v; } });
    let hadDraft = false;
    try {
      const raw = localStorage.getItem(draftKey());
      if (raw) {
        const d = JSON.parse(raw);
        Object.keys(d).forEach((k) => { if (k in S.cfg || k in d) S.cfg[k] = d[k]; });
        hadDraft = true;
      }
    } catch (_) { /* ignore corrupt draft */ }
    const savedFeats = FEATURE_ORDER.filter((k) => (S.cfg.enabled_features || []).includes(k));
    S.cfg.enabled_features = !hadDraft && !savedFeats.length ? [...FEATURE_ORDER] : savedFeats;
    ['ticket_categories', 'reaction_role_mappings', 'erlc_log_feeds'].forEach((k) => { if (!Array.isArray(S.cfg[k])) S.cfg[k] = []; });

    $('#brandName').textContent = `${boot.bot.name} Setup`;
    const exitBtn = $('#exitBtn');
    if (exitBtn && boot.dashboard_url) exitBtn.href = boot.dashboard_url;
    document.title = `Set up ${boot.guild.name}`;
    $('#guildChip').replaceChildren(h('span', { class: 'chip' }, boot.guild.icon ? h('img', { src: boot.guild.icon, alt: '' }) : h('span', { class: 'ph' }), h('span', { text: boot.guild.name })));
    $('#userChip').replaceChildren(h('span', { class: 'chip' }, boot.user.avatar ? h('img', { src: boot.user.avatar, alt: '' }) : h('span', { class: 'ph' }), h('span', { text: boot.user.name })));
    $('#backBtn').addEventListener('click', () => go(S.index - 1));
    $('#nextBtn').addEventListener('click', () => (S.index === S.steps.length - 1 ? save() : go(S.index + 1)));
    window.addEventListener('beforeunload', (e) => { if (!S.done && draftTimer) { e.preventDefault(); } });
    buildSteps(); $('#loading').hidden = true; render();
  }

  init();
})();
