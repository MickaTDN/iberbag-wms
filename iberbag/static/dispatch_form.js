const rows = Array.from(document.querySelectorAll('#dispatch-lines tr'));
const add = document.querySelector('#add-dispatch-line');
const destination = document.querySelector('#next-destination');
const options = new Map(Array.from(document.querySelectorAll('#known-lots option'),
  option => [option.value, option.dataset]));
const totals = document.querySelector('#dispatch-totals');

function openLine(row) {
  row.hidden = false;
  const select = row.querySelector('select');
  if (select && destination?.value) select.value = destination.value;
  row.querySelector('input[type="number"]').value = '1';
  row.querySelector('input[list]').focus();
}

function updateAvailability() {
  if (!totals) return;
  const remaining = new Map();
  let asked = 0;
  let available = 0;
  for (const row of rows.filter(candidate => !candidate.hidden)) {
    const lot = row.querySelector('input[list]').value.trim();
    const article = row.querySelector('input[name^="artigo_sem_lote_"]')?.value.trim();
    const stock = options.get(lot);
    const quantity = Number(row.querySelector('input[type="number"]').value);
    const type = row.querySelector('input[type="checkbox"]')?.checked ? 'stacked' : 'normal';
    const key = JSON.stringify([lot, type]);
    const demand = (lot || article) && Number.isSafeInteger(quantity) && quantity > 0 ? quantity : 0;
    const free = remaining.get(key) ?? Number(stock?.[type] ?? 0);
    const ready = Math.min(demand, free);
    remaining.set(key, free - ready);
    asked += demand;
    available += ready;
    row.querySelector('.lot-article').textContent = stock?.article || article || '—';
    row.querySelector('.line-available').textContent = demand && (stock?.article || article) ? ready : '—';
    const status = row.querySelector('.line-status');
    status.className = 'pill line-status';
    status.textContent = article && !lot ? 'A receber' : demand ? 'A rever' : '—';
    if (demand && stock?.article) {
      status.classList.add(ready === demand ? 'success' : ready ? 'warn' : 'unavailable');
      status.textContent = ready === demand ? 'Completo' : ready ? 'Parcial' : 'Sem stock';
    }
  }
  totals.textContent = 'Pedidas: ' + asked + ' · Disponíveis: ' + available + ' · Pendentes: ' + (asked - available);
}

function updateAdd() {
  add.disabled = !rows.some(row => row.hidden);
  updateAvailability();
}

for (const row of rows) {
  const quantity = row.querySelector('input[type="number"]').value;
  row.hidden = !row.querySelector('input[list]').value && !quantity
    && !row.querySelector('input[name^="artigo_sem_lote_"]')?.value
    && !row.querySelector('input[type="checkbox"]')?.checked;
  row.addEventListener('input', updateAvailability);
  row.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target instanceof HTMLInputElement && destination) {
      event.preventDefault();
      if (!add.disabled) add.click();
    }
  });
  row.querySelector('button').addEventListener('click', () => {
    for (const input of row.querySelectorAll('input, select')) {
      if (input.type === 'checkbox') input.checked = false;
      else input.value = '';
    }
    row.hidden = true;
    updateAdd();
  });
}

add.hidden = false;
add.addEventListener('click', () => {
  openLine(rows.find(row => row.hidden));
  updateAdd();
});

destination?.addEventListener('change', () => {
  for (const row of rows) {
    if (!row.hidden && !row.querySelector('input[list]').value) {
      row.querySelector('select').value = destination.value;
    }
  }
});

if (rows.every(row => row.hidden)) openLine(rows[0]);
updateAdd();
