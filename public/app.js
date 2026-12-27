// Progressive enhancement for the HTML controls. No application records are stored.
const dialogs = new WeakMap();
document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  if (button.matches('[data-sidebar]')) {
    const compact = document.body.classList.toggle('sidebar-compact');
    button.setAttribute('aria-expanded', String(!compact));
  }
  if (button.dataset.open) {
    const dialog = document.getElementById(button.dataset.open);
    if (!dialog || dialog.open) return;
    dialogs.set(dialog, button);
    dialog.showModal();
    button.setAttribute('aria-expanded', 'true');
  }
  if (button.dataset.copy) {
    const field = document.getElementById(button.dataset.copy);
    field.select();
    if (!navigator.clipboard) { button.textContent = 'Select and copy'; return; }
    navigator.clipboard.writeText(field.value).then(
      () => { button.textContent = 'Copied'; },
      () => { button.textContent = 'Select and copy'; },
    );
  }
});

document.querySelectorAll('dialog').forEach(dialog => {
  dialog.addEventListener('click', event => {
    const box = dialog.getBoundingClientRect();
    if (event.target === dialog && (event.clientY < box.top || event.clientY > box.bottom || event.clientX < box.left || event.clientX > box.right)) dialog.close();
  });
  dialog.addEventListener('close', () => {
    const trigger = dialogs.get(dialog);
    trigger?.setAttribute('aria-expanded', 'false');
    trigger?.focus();
    if (dialog.returnValue === 'confirm' && dialog.dataset.hide) {
      document.getElementById(dialog.dataset.hide).hidden = true;
    }
    dialog.returnValue = '';
  });
});

document.querySelectorAll('[role=tablist]').forEach(list => {
  const tabs = [...list.querySelectorAll('[role=tab]')];
  function select(tab, focus = false) {
    tabs.forEach(item => {
      const active = item === tab;
      item.setAttribute('aria-selected', String(active));
      item.tabIndex = active ? 0 : -1;
      document.getElementById(item.getAttribute('aria-controls')).hidden = !active;
    });
    if (focus) tab.focus();
  }
  list.addEventListener('click', event => {
    if (tabs.includes(event.target)) select(event.target);
  });
  list.addEventListener('keydown', event => {
    const keys = { ArrowRight: 1, ArrowLeft: -1, Home: 'first', End: 'last' };
    const move = keys[event.key];
    if (move === undefined) return;
    event.preventDefault();
    select(tabs[move === 'first' ? 0 : move === 'last' ? tabs.length - 1 : (tabs.indexOf(event.target) + move + tabs.length) % tabs.length], true);
  });
});

document.querySelectorAll('[data-filter]').forEach(input => {
  const group = document.getElementById(input.dataset.filter);
  input.addEventListener('input', () => {
    let matches = 0;
    group.querySelectorAll('[data-item]').forEach(row => {
      row.hidden = !row.textContent.toLowerCase().includes(input.value.trim().toLowerCase());
      if (!row.hidden) matches++;
    });
    group.querySelector('[data-no-results]').hidden = matches > 0;
  });
});

document.querySelectorAll('[data-reveal]').forEach(form => {
  form.addEventListener('submit', event => {
    event.preventDefault();
    form.querySelectorAll('input[type=password]').forEach(input => { input.value = ''; });
    const result = document.getElementById(form.dataset.reveal);
    const skeleton = result.parentElement.querySelector('.skeleton');
    if (!skeleton) { result.hidden = false; return; }
    const button = form.querySelector('[type=submit]');
    button.disabled = true;
    result.hidden = true;
    skeleton.hidden = false;
    setTimeout(() => { skeleton.hidden = true; result.hidden = false; button.disabled = false; }, 450);
  });
});
