const mobileNav = document.querySelector('.mobile-bottom-nav');
const mobileFab = mobileNav?.querySelector('.mobile-nav-fab');
const mobileActions = document.querySelector('#mobile-quick-actions');
const entityToggle = mobileNav?.querySelector('.entity-nav-toggle');
const entityMenu = mobileNav?.querySelector('#mobile-entity-menu');

// On mobile, keep the dashboard from exiting on the first Back press.
// Navigating away from the dashboard still uses the browser's normal history.
if (window.matchMedia('(max-width: 767px)').matches && window.location.pathname === '/') {
  const backWindowMs = 2000;
  let lastBackAt = 0;
  let backNoticeTimer;
  const navigationType = performance.getEntriesByType('navigation')[0]?.type;
  const referrer = document.referrer ? new URL(document.referrer) : null;
  const cameFromAppPage = referrer?.origin === window.location.origin && referrer.pathname !== '/login';
  const needsExitGuard = !cameFromAppPage || navigationType === 'reload';

  if (needsExitGuard) history.pushState({ dcMobileBackGuard: true }, '', window.location.href);

  window.addEventListener('popstate', () => {
    if (!needsExitGuard) return;
    const now = Date.now();
    if (now - lastBackAt <= backWindowMs) {
      clearTimeout(backNoticeTimer);
      return;
    }

    lastBackAt = now;
    history.pushState({ dcMobileBackGuard: true }, '', window.location.href);
    const notice = document.querySelector('#toast');
    if (notice) {
      notice.textContent = 'Press back again to exit';
      notice.classList.add('visible');
      clearTimeout(backNoticeTimer);
      backNoticeTimer = setTimeout(() => notice.classList.remove('visible'), backWindowMs);
    }
  });
}

function setMobileActionsOpen(open) {
  if (!mobileNav || !mobileFab || !mobileActions) return;
  if (open) setEntityMenuOpen(false);
  mobileNav.dataset.expanded = String(open);
  mobileFab.setAttribute('aria-expanded', String(open));
  mobileFab.setAttribute('aria-label', open ? 'Close quick actions' : 'Open quick actions');
  mobileActions.hidden = !open;
}

function setEntityMenuOpen(open) {
  if (!entityToggle || !entityMenu) return;
  entityMenu.hidden = !open;
  entityToggle.setAttribute('aria-expanded', String(open));
}

mobileFab?.addEventListener('click', () => {
  setMobileActionsOpen(mobileNav.dataset.expanded !== 'true');
});

entityToggle?.addEventListener('click', () => {
  const open = entityMenu?.hidden ?? true;
  setMobileActionsOpen(false);
  setEntityMenuOpen(open);
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    setMobileActionsOpen(false);
    setEntityMenuOpen(false);
  }
});

document.addEventListener('click', (event) => {
  if (mobileNav?.dataset.expanded === 'true' && !event.target.closest('.mobile-bottom-nav')) {
    setMobileActionsOpen(false);
  }
  if (entityMenu && !entityMenu.hidden && !event.target.closest('.mobile-bottom-nav')) {
    setEntityMenuOpen(false);
  }
});
