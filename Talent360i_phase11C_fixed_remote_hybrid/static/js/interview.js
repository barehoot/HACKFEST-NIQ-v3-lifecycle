// Tier 2 interview clock (templates/capability/interview.html): each competency has a time budget set by
// the expected level. When it runs out the answer box is sent as it stands and the competency closes.
// Proctoring swaps the page content after each answer, so the clock re-reads it then.
(() => {
  let handle;
  function init() {
    window.clearInterval(handle);
    const box = document.getElementById('iv-timer');
    if (!box) return;
    const out = box.querySelector('b');
    const end = Date.now() + Number(box.dataset.seconds || 0) * 1000;
    const form = document.getElementById('iv-form');
    const tick = () => {
      const left = Math.max(0, Math.round((end - Date.now()) / 1000));
      out.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
      box.classList.toggle('warn', left <= 60);
      if (left > 0 || !form) return;
      window.clearInterval(handle);
      form.querySelector('[name="timed_out"]').value = '1';
      document.dispatchEvent(new CustomEvent('t360:proctor-event', { detail: { kind: 'time_up' } }));
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    };
    tick();
    handle = window.setInterval(tick, 1000);
  }
  document.addEventListener('t360:content-swapped', init);
  init();
})();
