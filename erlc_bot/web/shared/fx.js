(() => {
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const finePointer = window.matchMedia('(pointer: fine)').matches;

  // Pointer-tracking radial spotlight glow on glass cards
  if (!reduceMotion && finePointer) {
    const spotlightSelector = '.card, .stat-card, .bento-card, .profile-card, .feature, [data-spotlight="1"]';
    document.addEventListener('pointermove', (e) => {
      const target = e.target && e.target.closest ? e.target.closest(spotlightSelector) : null;
      if (!target) return;
      const rect = target.getBoundingClientRect();
      target.style.setProperty('--mx', `${(e.clientX - rect.left).toFixed(1)}px`);
      target.style.setProperty('--my', `${(e.clientY - rect.top).toFixed(1)}px`);
    }, { passive: true });

    // Subtle 3D tilt on hero/showcase cards opted in with data-tilt="1"
    document.querySelectorAll('[data-tilt="1"]').forEach((card) => {
      let rafId = null;
      let rx = 0;
      let ry = 0;
      card.addEventListener('pointermove', (e) => {
        const rect = card.getBoundingClientRect();
        const px = (e.clientX - rect.left) / rect.width - 0.5;
        const py = (e.clientY - rect.top) / rect.height - 0.5;
        rx = (-py * 4.5).toFixed(2);
        ry = (px * 4.5).toFixed(2);
        if (!rafId) {
          rafId = requestAnimationFrame(() => {
            card.style.transform = `perspective(1100px) rotateX(${rx}deg) rotateY(${ry}deg)`;
            rafId = null;
          });
        }
      });
      card.addEventListener('pointerleave', () => {
        card.style.transform = '';
      });
    });
  }

  // Query-param synced guild dashboard tabs
  const tabNav = document.querySelector('[data-dash-tabs="1"]');
  if (tabNav) {
    const tabs = Array.from(tabNav.querySelectorAll('[data-tab-target]'));
    const panels = Array.from(document.querySelectorAll('[data-tab-panel]'));
    const validTabs = new Set(tabs.map((el) => el.getAttribute('data-tab-target')));

    function activateTab(tabName, pushUrl) {
      if (!validTabs.has(tabName)) return;
      tabs.forEach((btn) => {
        const isMatch = btn.getAttribute('data-tab-target') === tabName;
        btn.classList.toggle('active', isMatch);
        btn.setAttribute('aria-selected', isMatch ? 'true' : 'false');
      });
      panels.forEach((panel) => {
        const isMatch = panel.getAttribute('data-tab-panel') === tabName;
        panel.hidden = !isMatch;
      });
      if (pushUrl) {
        try {
          const url = new URL(window.location.href);
          url.searchParams.set('tab', tabName);
          window.history.replaceState(null, '', url.toString());
        } catch (_) {
          // Ignore URL errors
        }
      }
    }

    tabs.forEach((btn) => {
      btn.addEventListener('click', (e) => {
        const target = btn.getAttribute('data-tab-target');
        if (!target) return;
        e.preventDefault();
        activateTab(target, true);
      });
    });

    // Also allow any in-page jump button with data-open-tab="settings"
    document.querySelectorAll('[data-open-tab]').forEach((el) => {
      el.addEventListener('click', (e) => {
        const target = el.getAttribute('data-open-tab');
        if (target && validTabs.has(target)) {
          e.preventDefault();
          activateTab(target, true);
          window.scrollTo({ top: 0, behavior: reduceMotion ? 'auto' : 'smooth' });
        }
      });
    });
  }
  // Mobile topbar dropdown menu (shared across landing, dashboard, admin, and setup)
  document.querySelectorAll('[data-nav-toggle="1"]').forEach((btn) => {
    const targetId = btn.getAttribute('aria-controls');
    const drawer = targetId ? document.getElementById(targetId) : null;
    if (!drawer) return;

    function setOpen(open) {
      btn.setAttribute('aria-expanded', open ? 'true' : 'false');
      btn.classList.toggle('is-open', open);
      drawer.classList.toggle('is-open', open);
    }

    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      setOpen(!drawer.classList.contains('is-open'));
    });

    document.addEventListener('click', (e) => {
      if (!drawer.classList.contains('is-open')) return;
      if (!drawer.contains(e.target) && !btn.contains(e.target)) {
        setOpen(false);
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && drawer.classList.contains('is-open')) {
        setOpen(false);
      }
    });

    drawer.querySelectorAll('a').forEach((link) => {
      link.addEventListener('click', () => setOpen(false));
    });

    window.addEventListener('resize', () => {
      if (window.innerWidth > 760 && drawer.classList.contains('is-open')) {
        setOpen(false);
      }
    }, { passive: true });
  });
})();
