(() => {
  const popups = [...document.querySelectorAll('.help-popup')];
  const narrow = matchMedia('(max-width:960px)');
  const conversation = $('conversation');
  const inspector = $('debug-workspace');
  const field = $('situation-panel');
  function syncPanels() {
    if (narrow.matches && !inspector.hidden && !field.hidden) showSituation(false);
    const overlay = narrow.matches && (!inspector.hidden || !field.hidden);
    conversation.inert = overlay;
    document.querySelector('.page-header').inert = overlay;
    if (overlay) {
      const panel = field.hidden ? inspector : field;
      if (!panel.contains(document.activeElement)) panel.querySelector('.panel-close').focus();
    }
  }
  const visibility = new MutationObserver(syncPanels);
  for (const panel of [inspector, field]) {
    visibility.observe(panel, { attributes: true, attributeFilter: ['hidden'] });
  }
  narrow.addEventListener('change', syncPanels);
  syncPanels();

  document.addEventListener('click', event => {
    for (const popup of popups) {
      if (!popup.contains(event.target)) popup.open = false;
    }
    if (conversation.inert && !field.contains(event.target) && !inspector.contains(event.target)
        && !event.target.closest('.page-header')) {
      (field.hidden ? $('close-inspector') : $('close-situation')).click();
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || event.defaultPrevented || $('media-view').open) return;
    const popup = popups.find(node => node.open);
    if (popup) {
      popup.open = false;
      popup.querySelector('summary').focus();
    } else if (!inspector.hidden && (field.hidden || inspector.contains(document.activeElement))) {
      $('close-inspector').click();
    } else if (!field.hidden) {
      $('close-situation').click();
    }
  });
})();
