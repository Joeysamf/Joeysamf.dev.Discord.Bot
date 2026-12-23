(() => {
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const scenes = Array.from(document.querySelectorAll('[data-scene]'));
  if (!scenes.length) return;

  const progressBar = document.getElementById('scroll-progress-bar');
  const scrollCue = document.getElementById('scroll-cue');
  const railButtons = Array.from(document.querySelectorAll('[data-scene-jump]'));
  const railFill = document.getElementById('scene-rail-fill');
  const body = document.body;

  // 1. Mark scenes active as they enter the viewport for choreographed reveals
  if (reduceMotion) {
    scenes.forEach((s) => s.setAttribute('data-scene-active', 'true'));
  } else if ('IntersectionObserver' in window) {
    const revealObs = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          if (entry.isIntersecting) {
            entry.target.setAttribute('data-scene-active', 'true');
          }
        });
      },
      { threshold: 0.22, rootMargin: '0px 0px -6% 0px' }
    );
    scenes.forEach((s) => revealObs.observe(s));
    // Ensure hero is active immediately on load
    scenes[0].setAttribute('data-scene-active', 'true');
  } else {
    scenes.forEach((s) => s.setAttribute('data-scene-active', 'true'));
  }

  // 2. Smooth jump via right-side Scene Rail
  railButtons.forEach((btn) => {
    btn.addEventListener('click', () => {
      const targetId = btn.getAttribute('data-scene-jump');
      const target = targetId ? document.getElementById(targetId) : null;
      if (target) {
        target.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' });
      }
    });
  });

  // 3. Continuous scroll-driven parallax, active scene glow, and progress rail
  let ticking = false;
  let lastActiveIdx = -1;
  let scrollYRef = window.scrollY || 0;

  function updateOnScroll() {
    ticking = false;
    const vh = window.innerHeight || 800;
    const scrollY = window.scrollY || window.pageYOffset || 0;
    scrollYRef = scrollY;
    const maxScroll = Math.max(1, document.documentElement.scrollHeight - vh);
    const totalPct = Math.min(1, Math.max(0, scrollY / maxScroll));

    if (progressBar) {
      progressBar.style.transform = `scaleX(${totalPct.toFixed(4)})`;
    }
    if (railFill) {
      railFill.style.transform = `scaleY(${totalPct.toFixed(4)})`;
    }
    if (scrollCue) {
      scrollCue.classList.toggle('is-hidden', scrollY > 70);
    }

    let closestIdx = 0;
    let closestDist = Infinity;

    for (let i = 0; i < scenes.length; i++) {
      const s = scenes[i];
      const rect = s.getBoundingClientRect();
      const center = rect.top + rect.height * 0.5;
      const dist = Math.abs(center - vh * 0.5);
      if (dist < closestDist) {
        closestDist = dist;
        closestIdx = i;
      }

      if (!reduceMotion) {
        // Normalized progress: -1 (below viewport) -> 0 (centered) -> 1 (above viewport)
        const p = Math.max(-1.2, Math.min(1.2, ((vh * 0.5) - center) / (vh * 0.85)));
        s.style.setProperty('--scene-p', p.toFixed(3));
      }
    }

    if (closestIdx !== lastActiveIdx) {
      lastActiveIdx = closestIdx;
      const activeScene = scenes[closestIdx];
      const sceneNum = activeScene.getAttribute('data-scene') || '1';
      body.setAttribute('data-active-scene', sceneNum);

      railButtons.forEach((btn, idx) => {
        const isCurrent = idx === closestIdx;
        btn.classList.toggle('is-active', isCurrent);
        btn.setAttribute('aria-current', isCurrent ? 'true' : 'false');
      });
    }
  }

  function requestScrollTick() {
    if (!ticking) {
      ticking = true;
      requestAnimationFrame(updateOnScroll);
    }
  }

  window.addEventListener('scroll', requestScrollTick, { passive: true });
  window.addEventListener('resize', requestScrollTick, { passive: true });
  updateOnScroll();

  // 4. Interactive Setup Wizard preview stepper in Scene 05
  const wizTabs = Array.from(document.querySelectorAll('[data-wiz-step]'));
  const wizPanels = Array.from(document.querySelectorAll('[data-wiz-panel]'));
  if (wizTabs.length && wizPanels.length) {
    let currentStep = 0;
    let autoTimer = null;

    function setWizStep(idx) {
      currentStep = ((idx % wizTabs.length) + wizTabs.length) % wizTabs.length;
      wizTabs.forEach((tab, i) => {
        tab.classList.toggle('is-active', i === currentStep);
        tab.setAttribute('aria-selected', i === currentStep ? 'true' : 'false');
      });
      wizPanels.forEach((panel, i) => {
        panel.classList.toggle('is-active', i === currentStep);
      });
    }

    wizTabs.forEach((tab, idx) => {
      tab.addEventListener('click', () => {
        setWizStep(idx);
        if (autoTimer) {
          clearInterval(autoTimer);
          autoTimer = null;
        }
      });
    });

    if (!reduceMotion) {
      autoTimer = setInterval(() => {
        if (body.getAttribute('data-active-scene') === '5' && !document.hidden) {
          setWizStep(currentStep + 1);
        }
      }, 3200);
    }
  }

  // 5. Subtle depth-parallax starfield canvas
  const canvas = document.getElementById('landing-stars');
  if (canvas && canvas.getContext) {
    const ctx = canvas.getContext('2d');
    let width = 0;
    let height = 0;
    let dpr = 1;
    let stars = [];
    let rafId = null;
    let lastTime = performance.now();

    function buildStars() {
      const count = Math.max(55, Math.min(130, Math.floor((width * height) / 14500)));
      stars = [];
      for (let i = 0; i < count; i++) {
        const depth = Math.random();
        stars.push({
          x: Math.random() * width,
          y: Math.random() * height,
          r: 0.45 + depth * 1.15,
          depth,
          baseAlpha: 0.16 + depth * 0.48,
          phase: Math.random() * Math.PI * 2,
          speed: 0.6 + Math.random() * 1.4,
        });
      }
    }

    function resizeCanvas() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      buildStars();
    }

    function render(now) {
      const t = now / 1000;
      lastTime = now;
      ctx.clearRect(0, 0, width, height);

      for (let i = 0; i < stars.length; i++) {
        const s = stars[i];
        const parallaxOffset = reduceMotion ? 0 : (scrollYRef * (0.04 + s.depth * 0.12));
        let y = (s.y - parallaxOffset) % height;
        if (y < 0) y += height;

        const twinkle = reduceMotion ? 1 : 0.72 + 0.28 * Math.sin(t * s.speed + s.phase);
        ctx.beginPath();
        ctx.arc(s.x, y, s.r, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(236, 240, 255, ${(s.baseAlpha * twinkle).toFixed(3)})`;
        ctx.fill();
      }

      if (!reduceMotion && !document.hidden) {
        rafId = requestAnimationFrame(render);
      } else {
        rafId = null;
      }
    }

    resizeCanvas();
    if (reduceMotion) {
      render(performance.now());
    } else {
      rafId = requestAnimationFrame(render);
    }

    let resizeTimer = null;
    window.addEventListener('resize', () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        resizeCanvas();
        if (reduceMotion) render(performance.now());
      }, 150);
    });

    document.addEventListener('visibilitychange', () => {
      if (document.hidden && rafId) {
        cancelAnimationFrame(rafId);
        rafId = null;
      } else if (!document.hidden && !reduceMotion && !rafId) {
        lastTime = performance.now();
        rafId = requestAnimationFrame(render);
      }
    });
  }

  // 6. Refresh server & member counts every 1 hour
  const metricServers = document.getElementById('metric-servers');
  const metricMembers = document.getElementById('metric-members');
  const metricPing = document.getElementById('metric-ping');
  const heroStatusText = document.getElementById('hero-status-text');

  if (metricServers || metricMembers) {
    const HOUR_MS = 60 * 60 * 1000;
    async function refreshBotStats() {
      try {
        const resp = await fetch('/api/stats', { cache: 'no-store' });
        if (!resp.ok) return;
        const data = await resp.json();
        if (!data || typeof data !== 'object') return;
        if (metricServers && typeof data.servers_display === 'string') {
          metricServers.textContent = data.servers_display;
        }
        if (metricMembers && typeof data.members_display === 'string') {
          metricMembers.textContent = data.members_display;
        }
        if (metricPing && typeof data.ping_display === 'string') {
          metricPing.textContent = data.ping_display;
        }
        if (heroStatusText && typeof data.status_label === 'string') {
          heroStatusText.textContent = data.status_label;
        }
      } catch (_) {
        // Ignore transient network errors
      }
    }
    setInterval(refreshBotStats, HOUR_MS);
  }
})();
