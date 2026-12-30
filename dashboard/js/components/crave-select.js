/* CRAVE Custom Searchable Select Component
 * Progressively enhances native <select> elements while preserving 100% compatibility
 * with programmatic `.value = ...`, `.innerHTML = ...`, and `change` events.
 */
(function (global) {
  'use strict';

  const VALUE_DESC = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
  let activeMenu = null;
  let globalListenersBound = false;

  const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));

  function closeActiveMenu() {
    if (!activeMenu) return;
    const { pop, wrap, trigger, onDocClick, onKeyDown, onScrollResize } = activeMenu;
    if (pop && pop.parentNode) pop.parentNode.removeChild(pop);
    if (wrap) wrap.classList.remove('open');
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
    document.removeEventListener('mousedown', onDocClick, true);
    document.removeEventListener('keydown', onKeyDown, true);
    window.removeEventListener('resize', onScrollResize, true);
    window.removeEventListener('scroll', onScrollResize, true);
    activeMenu = null;
  }

  function bindGlobal() {
    if (globalListenersBound) return;
    globalListenersBound = true;
    global.addEventListener('craveThemeChanged', () => closeActiveMenu());
  }

  function getSelectedLabel(sel) {
    const idx = sel.selectedIndex;
    const opt = idx >= 0 ? sel.options[idx] : sel.options[0];
    return opt ? opt.textContent.trim() : (sel.getAttribute('placeholder') || 'Select…');
  }

  function syncTrigger(sel) {
    const wrap = sel._cselWrap;
    if (!wrap) return;
    const lbl = wrap.querySelector('.csel-label');
    if (lbl) lbl.textContent = getSelectedLabel(sel);
    wrap.classList.toggle('disabled', !!sel.disabled);
    const trigger = wrap.querySelector('.csel-trigger');
    if (trigger) trigger.disabled = !!sel.disabled;
  }

  function openMenu(sel) {
    if (sel.disabled) return;
    const wrap = sel._cselWrap;
    if (!wrap) return;
    const trigger = wrap.querySelector('.csel-trigger');
    if (activeMenu && activeMenu.sel === sel) {
      closeActiveMenu();
      return;
    }
    closeActiveMenu();

    const pop = document.createElement('div');
    pop.className = 'csel-popover';
    pop.setAttribute('role', 'listbox');
    const totalOpts = sel.options.length;
    const useSearch = totalOpts >= 7 || sel.dataset.searchable === 'true';

    let searchInput = null;
    if (useSearch) {
      const sw = document.createElement('div');
      sw.className = 'csel-search-wrap';
      sw.innerHTML = `<svg class="csel-search-ico" viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg><input type="search" class="csel-search" placeholder="Search options…" aria-label="Search options">`;
      pop.appendChild(sw);
      searchInput = sw.querySelector('input');
    }

    const listEl = document.createElement('div');
    listEl.className = 'csel-list';
    pop.appendChild(listEl);

    function renderItems(q = '') {
      const ql = q.trim().toLowerCase();
      const curVal = VALUE_DESC ? VALUE_DESC.get.call(sel) : sel.value;
      const frag = document.createDocumentFragment();
      let renderedCount = 0;

      const appendOpt = (opt) => {
        const text = (opt.textContent || '').trim();
        const val = opt.value;
        if (ql && !text.toLowerCase().includes(ql) && !val.toLowerCase().includes(ql)) return false;
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'csel-option' + (val === curVal ? ' selected' : '') + (opt.disabled ? ' disabled' : '');
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', val === curVal ? 'true' : 'false');
        item.dataset.value = val;
        if (opt.disabled) item.disabled = true;
        item.innerHTML = `<span class="csel-opt-txt">${esc(text)}</span><span class="csel-opt-chk">${val === curVal ? '✓' : ''}</span>`;
        item.addEventListener('click', (ev) => {
          ev.stopPropagation();
          if (opt.disabled) return;
          if (VALUE_DESC) VALUE_DESC.set.call(sel, val);
          else sel.value = val;
          syncTrigger(sel);
          closeActiveMenu();
          sel.dispatchEvent(new Event('change', { bubbles: true }));
          sel.dispatchEvent(new Event('input', { bubbles: true }));
        });
        frag.appendChild(item);
        renderedCount++;
        return true;
      };

      Array.from(sel.children).forEach(node => {
        if (node.tagName === 'OPTGROUP') {
          const children = Array.from(node.children).filter(c => c.tagName === 'OPTION');
          const matches = children.filter(c => {
            if (!ql) return true;
            const txt = (c.textContent || '').toLowerCase();
            return txt.includes(ql) || (c.value || '').toLowerCase().includes(ql);
          });
          if (!matches.length) return;
          const grp = document.createElement('div');
          grp.className = 'csel-group';
          grp.textContent = node.label || '';
          frag.appendChild(grp);
          matches.forEach(appendOpt);
        } else if (node.tagName === 'OPTION') {
          appendOpt(node);
        }
      });

      listEl.innerHTML = '';
      if (!renderedCount) {
        const empty = document.createElement('div');
        empty.className = 'csel-empty';
        empty.textContent = 'No matching options';
        listEl.appendChild(empty);
      } else {
        listEl.appendChild(frag);
      }
    }

    renderItems('');
    document.body.appendChild(pop);

    // Position anchored cleanly within viewport
    const rect = trigger.getBoundingClientRect();
    const minW = Math.max(rect.width, 190);
    pop.style.minWidth = minW + 'px';
    pop.style.maxWidth = Math.min(window.innerWidth - 20, Math.max(minW + 80, 360)) + 'px';
    const popH = Math.min(320, pop.scrollHeight || 260);
    const spaceBelow = window.innerHeight - rect.bottom - 12;
    const openUp = spaceBelow < popH && rect.top > spaceBelow;
    const left = Math.max(10, Math.min(window.innerWidth - minW - 10, rect.left));
    pop.style.left = left + 'px';
    if (openUp) {
      pop.style.bottom = (window.innerHeight - rect.top + 6) + 'px';
      pop.style.top = 'auto';
    } else {
      pop.style.top = (rect.bottom + 6) + 'px';
      pop.style.bottom = 'auto';
    }

    wrap.classList.add('open');
    trigger.setAttribute('aria-expanded', 'true');

    const selItem = listEl.querySelector('.csel-option.selected');
    if (selItem && typeof selItem.scrollIntoView === 'function') {
      selItem.scrollIntoView({ block: 'nearest' });
    }

    if (searchInput) {
      searchInput.addEventListener('input', () => renderItems(searchInput.value));
      setTimeout(() => { try { searchInput.focus(); } catch (_) {} }, 10);
    }

    const onDocClick = (e) => {
      if (pop.contains(e.target) || wrap.contains(e.target)) return;
      closeActiveMenu();
    };
    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        closeActiveMenu();
        trigger.focus();
      } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        const items = Array.from(listEl.querySelectorAll('.csel-option:not(:disabled)'));
        if (!items.length) return;
        e.preventDefault();
        const curIdx = items.indexOf(document.activeElement);
        const nextIdx = e.key === 'ArrowDown'
          ? (curIdx < items.length - 1 ? curIdx + 1 : 0)
          : (curIdx > 0 ? curIdx - 1 : items.length - 1);
        items[nextIdx].focus();
      }
    };
    const onScrollResize = (e) => {
      if (e && e.target && pop.contains(e.target)) return;
      closeActiveMenu();
    };

    document.addEventListener('mousedown', onDocClick, true);
    document.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('resize', onScrollResize, true);
    window.addEventListener('scroll', onScrollResize, true);

    activeMenu = { sel, pop, wrap, trigger, onDocClick, onKeyDown, onScrollResize };
  }

  function enhance(sel, opts = {}) {
    if (!sel || sel.tagName !== 'SELECT') return null;
    if (sel._cselEnhanced) {
      syncTrigger(sel);
      return sel._cselWrap;
    }
    bindGlobal();
    sel._cselEnhanced = true;

    const wrap = document.createElement('div');
    wrap.className = 'csel-wrap' + (opts.compact || sel.classList.contains('bt-ctrl') || sel.id === 'account-selector' ? ' compact' : '');
    if (sel.id) wrap.dataset.for = sel.id;

    // Preserve wrapper layout while hiding native select accessibly
    sel.parentNode.insertBefore(wrap, sel);
    sel.classList.add('csel-native-hidden');
    sel.tabIndex = -1;
    sel.setAttribute('aria-hidden', 'true');
    wrap.appendChild(sel);

    const trigger = document.createElement('button');
    trigger.type = 'button';
    trigger.className = 'csel-trigger';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.innerHTML = `<span class="csel-label"></span><svg class="csel-chevron" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>`;
    wrap.appendChild(trigger);

    sel._cselWrap = wrap;

    trigger.addEventListener('click', (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      openMenu(sel);
    });

    sel.addEventListener('change', () => syncTrigger(sel));

    // Intercept programmatic `sel.value = '...'` so trigger stays synced
    if (VALUE_DESC && VALUE_DESC.configurable) {
      Object.defineProperty(sel, 'value', {
        configurable: true,
        get() { return VALUE_DESC.get.call(this); },
        set(v) {
          VALUE_DESC.set.call(this, v);
          syncTrigger(this);
        }
      });
    }

    // Watch option list or disabled attribute changes
    const obs = new MutationObserver(() => syncTrigger(sel));
    obs.observe(sel, { childList: true, subtree: true, attributes: true, attributeFilter: ['disabled'] });
    sel._cselObserver = obs;

    syncTrigger(sel);
    return wrap;
  }

  function enhanceAll(root = document, opts = {}) {
    if (!root || !root.querySelectorAll) return;
    root.querySelectorAll('select:not([data-native="true"])').forEach(sel => {
      // Skip hidden single-purpose file helpers if explicitly marked native
      enhance(sel, opts);
    });
  }

  global.CraveSelect = { enhance, enhanceAll, sync: syncTrigger, close: closeActiveMenu };
})(window);
