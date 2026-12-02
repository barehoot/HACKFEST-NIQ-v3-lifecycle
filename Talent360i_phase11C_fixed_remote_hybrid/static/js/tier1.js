// Tier 1 of the skills & capability assessment (templates/capability/tier1.html).
// The test runs in parts, in order, each time bound: questions (one per screen, any can be revisited from
// the navigator) -> data pack -> work tasks. A part's time running out moves the test on; a finished part
// can't be reopened; the last part's time running out submits. Answers, the part and each part's start
// time are kept in sessionStorage, so a reload (itself a proctoring strike) restores the page and the clock.
(() => {
  const form = document.getElementById('assessment-form');
  if (!form) return;
  const $ = (id) => document.getElementById(id);
  const key = `t360-tier1:${form.dataset.cycle}`;
  const order = form.dataset.phases.split(',').filter(Boolean);
  const phases = Object.fromEntries([...form.querySelectorAll('.t1-phase')].map((el) => [el.dataset.phase, el]));
  const panels = [...form.querySelectorAll('.question-panel')];
  const numbers = [...form.querySelectorAll('.question-number:not(.task-number)')];
  const tasks = [...form.querySelectorAll('.task-panel')];
  const taskNumbers = [...form.querySelectorAll('.task-number')];
  const notice = $('t1-notice');
  let submitted = false;

  // ---- state ------------------------------------------------------------------------
  let state = null;
  try { state = JSON.parse(sessionStorage.getItem(key) || 'null'); } catch (e) { state = null; }
  if (!state || !order.includes(state.phase)) {
    // First open: the questions' clock started when the server first served Tier 1.
    state = { phase: order[0], started: { [order[0]]: Date.now() - Number(form.dataset.elapsed || 0) * 1000 },
              question: 0, task: 0, answers: {} };
  }
  const save = () => { try { sessionStorage.setItem(key, JSON.stringify(state)); } catch (e) { /* storage blocked */ } };

  function restoreAnswers() {
    Object.entries(state.answers || {}).forEach(([name, value]) => {
      const fields = form.querySelectorAll(`[name="${CSS.escape(name)}"]`);
      fields.forEach((field) => {
        if (field.type === 'radio') field.checked = field.value === value;
        else field.value = value;
      });
    });
  }
  form.addEventListener('change', (e) => {
    const field = e.target;
    if (!field.name || field.name === 'csrf_token') return;
    state.answers[field.name] = field.value;
    save();
    renderQuestion(state.question);
  });
  form.addEventListener('input', (e) => {
    if (e.target.tagName === 'TEXTAREA') { state.answers[e.target.name] = e.target.value; save(); }
  });

  // ---- questions: one per screen, navigator --------------------------------------------
  const answered = () => panels.filter((p) => p.querySelector('input:checked')).length;
  function renderQuestion(index) {
    if (!panels.length) return;
    state.question = Math.max(0, Math.min(panels.length - 1, index));
    panels.forEach((p, i) => p.classList.toggle('visible', i === state.question));
    numbers.forEach((n, i) => {
      n.classList.toggle('active', i === state.question);
      n.classList.toggle('answered', Boolean(panels[i].querySelector('input:checked')));
    });
    $('answered-count').textContent = answered();
    $('previous-question').disabled = state.question === 0;
    const last = state.question === panels.length - 1;
    $('next-question').classList.toggle('hidden', last);
    $('finish-questions').classList.toggle('hidden', !last);
    save();
  }
  numbers.forEach((n, i) => n.addEventListener('click', () => renderQuestion(i)));
  $('next-question')?.addEventListener('click', () => renderQuestion(state.question + 1));
  $('previous-question')?.addEventListener('click', () => renderQuestion(state.question - 1));

  // ---- work tasks: one per screen ------------------------------------------------------
  function renderTask(index) {
    if (!tasks.length) return;
    state.task = Math.max(0, Math.min(tasks.length - 1, index));
    tasks.forEach((t, i) => { t.hidden = i !== state.task; });
    taskNumbers.forEach((n, i) => {
      n.classList.toggle('active', i === state.task);
      n.classList.toggle('answered', Boolean(tasks[i].querySelector('textarea')?.value.trim()));
    });
    $('previous-task').disabled = state.task === 0;
    const last = state.task === tasks.length - 1;
    $('next-task').classList.toggle('hidden', last);
    $('finish-tasks').classList.toggle('hidden', !last);
    save();
  }
  taskNumbers.forEach((n, i) => n.addEventListener('click', () => renderTask(i)));
  $('next-task')?.addEventListener('click', () => renderTask(state.task + 1));
  $('previous-task')?.addEventListener('click', () => renderTask(state.task - 1));
  // Tab inserts four spaces in the code boxes instead of leaving the field.
  form.querySelectorAll('textarea.code-input').forEach((ta) => ta.addEventListener('keydown', (e) => {
    if (e.key !== 'Tab') return;
    e.preventDefault();
    const s = ta.selectionStart;
    ta.value = `${ta.value.slice(0, s)}    ${ta.value.slice(ta.selectionEnd)}`;
    ta.selectionStart = ta.selectionEnd = s + 4;
  }));

  // ---- parts, in order ---------------------------------------------------------------
  const labels = { questions: 'the questions', pack: 'the data pack', tasks: 'the work tasks' };
  function showPhase(name) {
    state.phase = name;
    state.started[name] = state.started[name] || Date.now();
    Object.entries(phases).forEach(([k, el]) => { el.hidden = k !== name; });
    const reached = order.indexOf(name);
    document.querySelectorAll('[data-phase-step]').forEach((li) => {
      const i = order.indexOf(li.dataset.phaseStep);
      li.classList.toggle('done', i < reached);
      li.classList.toggle('current', i === reached);
    });
    $('t1-timer-label').textContent = `TIME LEFT · ${phases[name].dataset.label.toUpperCase()}`;
    if (name === 'questions') renderQuestion(state.question || 0);
    if (name === 'tasks') renderTask(state.task || 0);
    save();
    tick();
    window.scrollTo(0, 0);
  }
  function nextPhase(reason) {
    const i = order.indexOf(state.phase);
    if (i >= order.length - 1) { submit(); return; }
    const next = order[i + 1];
    if (reason === 'time') {
      notice.hidden = false;
      notice.textContent = `Time is up for ${labels[state.phase]}. Your answers are kept. Next: ${labels[next]}.`;
      document.dispatchEvent(new CustomEvent('t360:proctor-event', { detail: { kind: 'time_up' } }));
    } else notice.hidden = true;
    showPhase(next);
  }

  const phaseModal = $('phase-modal');
  const submitModal = $('submit-modal');
  function askToMoveOn() {
    const i = order.indexOf(state.phase);
    if (i >= order.length - 1) { openSubmit(); return; }
    $('phase-title').textContent = `Move on to ${labels[order[i + 1]]}?`;
    $('phase-text').textContent = state.phase === 'questions'
      ? `You answered ${answered()} of ${panels.length} questions. You can't come back to the questions after this.`
      : `You can't come back to ${labels[state.phase]} after this.`;
    phaseModal.classList.remove('hidden');
  }
  $('finish-questions')?.addEventListener('click', askToMoveOn);
  form.querySelectorAll('[data-finish-phase]').forEach((b) => b.addEventListener('click', askToMoveOn));
  $('phase-confirm').addEventListener('click', () => { phaseModal.classList.add('hidden'); nextPhase('choice'); });

  function openSubmit() {
    $('modal-answered').textContent = answered();
    submitModal.classList.remove('hidden');
  }
  document.querySelectorAll('[data-close-modal]').forEach((b) => b.addEventListener('click', () => {
    phaseModal.classList.add('hidden');
    submitModal.classList.add('hidden');
  }));
  function submit() {
    if (submitted) return;
    submitted = true;
    submitModal.classList.add('hidden');
    try { sessionStorage.removeItem(key); } catch (e) { /* nothing kept */ }
    if (form.requestSubmit) form.requestSubmit(); else form.submit();
  }
  // Also used by proctoring (the strike limit) and by Exit.
  $('confirm-submit').addEventListener('click', submit);

  // ---- the clock -----------------------------------------------------------------------
  const timer = $('t1-timer');
  const box = $('t1-timer-box');
  function tick() {
    if (submitted) return;
    const budget = Number(phases[state.phase].dataset.seconds || 0);
    const left = Math.max(0, Math.round(budget - (Date.now() - state.started[state.phase]) / 1000));
    timer.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
    box.classList.toggle('warn', left <= 60);
    if (left <= 0) nextPhase('time');
  }

  restoreAnswers();
  showPhase(state.phase);
  window.setInterval(tick, 1000);
})();
