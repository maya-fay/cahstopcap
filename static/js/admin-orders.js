// Owner dashboard: Dashboard, Orders and Proof of Payment tabs.
// Uses apiFetch, escapeHtml and loadHats from templates/admin.html.

let ordersCache = [];
let dashboardData = null;
let dashMonth = null; // 'YYYY-MM' shown in the calendar; null = this month
let overlapMinutes = 60;

// ── Formatting ──────────────────────────────────────────────────────
function money(amount) {
  const value = Number(amount);
  const cents = Number.isInteger(value) ? 0 : 2;
  return value.toLocaleString('en-US', {
    style: 'currency', currency: 'USD', minimumFractionDigits: cents, maximumFractionDigits: cents,
  });
}

// Scheduled times are shop-local and have no time zone: parsing them
// without one keeps the clock time exactly as entered.
function fmtWhen(iso, withDay = true) {
  if (!iso) return '';
  const d = new Date(iso);
  const time = d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit' });
  if (!withDay) return time;
  return d.toLocaleDateString('en-US', { weekday: 'short', day: 'numeric', month: 'short' }) + ', ' + time;
}

function fmtDate(iso) {
  return iso ? new Date(iso).toLocaleDateString('en-US', { day: 'numeric', month: 'short', year: 'numeric' }) : '';
}

function methodLabel(method) {
  return method === 'delivery' ? 'Delivery' : 'Pickup';
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

async function postJson(url, body) {
  const res = await apiFetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || 'Something went wrong. Please try again.');
  return data;
}

async function orderAction(url, body, button) {
  if (button) button.disabled = true;
  try {
    await postJson(url, body);
    await refreshOrders();
    return true;
  } catch (err) {
    alert(err.message);
    if (button) button.disabled = false;
    return false;
  }
}

async function refreshOrders() {
  await Promise.all([loadOrders(), loadDashboard()]);
}

// Jump to an order's card on the Orders tab and flash it.
function focusOrder(id) {
  if (orderSearch.value) {
    orderSearch.value = '';
    renderOrdersBoard();
  }
  showTab('orders');
  const card = document.getElementById('order-' + id);
  if (!card) return;
  card.scrollIntoView({ behavior: 'smooth', block: 'center' });
  card.classList.remove('flash');
  void card.offsetWidth; // restart the animation
  card.classList.add('flash');
}

// ── Orders tab ──────────────────────────────────────────────────────
async function loadOrders() {
  const res = await apiFetch('/api/admin/orders');
  ordersCache = await res.json();
  renderOrdersBoard();
  renderProofs();
}

function tagsHtml(order) {
  return order.tags.map(t => `<span class="order-tag order-tag--${t.key}">${escapeHtml(t.label)}</span>`).join('');
}

function orderCardHtml(o) {
  const isBank = o.payment_method === 'bank_transfer';
  const unpaid = isBank && o.payment_status !== 'received';
  const items = o.items.map(i => `<li>${i.quantity} &times; ${escapeHtml(i.hat_name)}</li>`).join('');
  const requested = o.fulfillment_type === 'delivery'
    ? `Delivery${o.delivery_address ? ': ' + escapeHtml(o.delivery_address) : ''}`
    : 'Pickup';

  let schedule = '';
  if (o.scheduled_at) {
    schedule = `
      <div class="order-schedule">
        <strong>${methodLabel(o.scheduled_method)} &middot; ${escapeHtml(fmtWhen(o.scheduled_at))}</strong>
        <span>${escapeHtml(o.scheduled_location)}</span>
      </div>`;
  }

  let actions = '';
  if (o.status === 'placed') {
    actions = `
      <button type="button" class="order-btn order-btn--primary" data-action="schedule">Enter delivery/pickup details</button>
      <button type="button" class="order-btn order-btn--danger" data-action="cancel">Cancel</button>`;
  } else if (o.status === 'confirmed') {
    actions = `
      <button type="button" class="order-btn order-btn--primary" data-action="complete" ${unpaid ? 'disabled' : ''}
        title="${unpaid ? 'Validate the payment on the Proof of Payment tab first' : 'Hats handed over'}">Completed</button>
      <button type="button" class="order-btn" data-action="schedule">Edit details</button>
      <button type="button" class="order-btn order-btn--danger" data-action="cancel">Cancel</button>
      ${unpaid ? '<p class="order-note">Can be completed once payment is validated.</p>' : ''}`;
  } else if (o.status === 'completed') {
    actions = `<p class="order-note">Completed ${escapeHtml(fmtDate(o.completed_at))}</p>`;
  } else if (o.status === 'cancelled') {
    actions = `<p class="order-note">Cancelled ${escapeHtml(fmtDate(o.cancelled_at))}</p>`;
  }

  return `
    <div class="order-card-header">
      <strong>${escapeHtml(o.code)}</strong>
      <span>${money(o.total_price)}</span>
    </div>
    <p class="order-customer">${escapeHtml(o.customer_name)}</p>
    ${o.created_at ? `<p class="order-date">Placed ${escapeHtml(new Date(o.created_at).toLocaleString())}</p>` : ''}
    <div class="order-tags">${tagsHtml(o)}</div>
    ${schedule}
    <p class="order-contact"><a href="mailto:${escapeHtml(o.customer_email)}">${escapeHtml(o.customer_email)}</a></p>
    <p class="order-contact"><a href="tel:${escapeHtml(o.customer_phone)}">${escapeHtml(o.customer_phone)}</a>
      ${o.instagram_handle ? ` &middot; ${escapeHtml(o.instagram_handle)}` : ''}</p>
    <p class="order-fulfillment">Asked for: ${requested}</p>
    <p class="order-fulfillment">Payment: ${isBank ? 'Bank transfer' : 'Cash'}</p>
    <ul class="order-items">${items}</ul>
    <div class="order-actions">${actions}</div>
  `;
}

// Search by order code (with or without "CSC-"), name, email or phone.
const orderSearch = document.getElementById('orderSearch');
orderSearch.addEventListener('input', renderOrdersBoard);

function matchesSearch(o, query) {
  if (!query) return true;
  const compact = query.replace(/[^a-z0-9]/g, '');
  const code = o.code.toLowerCase().replace(/[^a-z0-9]/g, '');
  return (compact && (code.includes(compact) || code.replace(/^csc/, '').startsWith(compact))) ||
    [o.customer_name, o.customer_email, o.customer_phone, o.instagram_handle]
      .some(v => (v || '').toLowerCase().includes(query));
}

function renderOrdersBoard() {
  const query = orderSearch.value.trim().toLowerCase();
  const byStatus = { placed: [], confirmed: [], completed: [], cancelled: [] };
  ordersCache.filter(o => matchesSearch(o, query)).forEach(o => (byStatus[o.status] || []).push(o));
  // Confirmed: soonest first. Others: newest first (as sent by the server).
  byStatus.confirmed.sort((a, b) => (a.scheduled_at || '').localeCompare(b.scheduled_at || ''));

  Object.entries(byStatus).forEach(([status, orders]) => {
    const list = document.querySelector(`[data-status-list="${status}"]`);
    document.querySelector(`[data-count="${status}"]`).textContent = orders.length ? `(${orders.length})` : '';
    list.innerHTML = orders.length ? '' : `<p class="column-empty">${query ? 'No matches' : 'No orders'}</p>`;
    orders.forEach(o => {
      const card = document.createElement('div');
      card.className = 'order-card';
      card.id = 'order-' + o.id;
      card.innerHTML = orderCardHtml(o);
      card.querySelectorAll('[data-action]').forEach(btn => {
        btn.addEventListener('click', () => handleOrderAction(o, btn.dataset.action, btn));
      });
      list.appendChild(card);
    });
  });
}

async function handleOrderAction(order, action, button) {
  if (action === 'schedule') {
    openScheduleModal(order);
  } else if (action === 'cancel') {
    if (!confirm(`Cancel order ${order.code}? Its hats go back on sale and ${order.customer_name} is emailed. This can't be undone.`)) return;
    if (await orderAction(`/api/admin/orders/${order.id}/cancel`, null, button)) loadHats();
  } else if (action === 'complete') {
    if (!confirm(`Mark order ${order.code} as completed (hats handed over)?`)) return;
    orderAction(`/api/admin/orders/${order.id}/complete`, null, button);
  }
}

// ── Delivery/pickup details modal ───────────────────────────────────
const scheduleModal = document.getElementById('scheduleModal');
const scheduleForm = document.getElementById('scheduleForm');
const methodBoxes = [...scheduleForm.querySelectorAll('input[name="method"]')];
let scheduleOrder = null;
let locationEdited = false;

function defaultLocation(order, method) {
  return method === 'delivery' ? (order.delivery_address || '') : 'UWI';
}

function openScheduleModal(order) {
  scheduleOrder = order;
  const method = order.scheduled_method || order.fulfillment_type;
  methodBoxes.forEach(box => { box.checked = box.value === method; });
  scheduleForm.location.value = order.scheduled_location || defaultLocation(order, method);
  scheduleForm.scheduled_at.value = order.scheduled_at || '';
  locationEdited = Boolean(order.scheduled_location);
  document.getElementById('scheduleSub').textContent =
    `Order ${order.code} · ${order.customer_name} asked for ${order.fulfillment_type}` +
    (order.fulfillment_type === 'delivery' && order.delivery_address ? ` to ${order.delivery_address}` : '') + '.';
  document.getElementById('scheduleSubmit').textContent =
    order.status === 'confirmed' ? 'Save & email customer' : 'Confirm & email customer';
  document.getElementById('scheduleError').hidden = true;
  checkScheduleOverlap();
  scheduleModal.showModal();
}

// Delivery and pickup can't both be ticked.
methodBoxes.forEach(box => {
  box.addEventListener('change', () => {
    if (box.checked) methodBoxes.forEach(other => { if (other !== box) other.checked = false; });
    if (box.checked && !locationEdited && scheduleOrder) {
      scheduleForm.location.value = defaultLocation(scheduleOrder, box.value);
    }
  });
});
scheduleForm.location.addEventListener('input', () => { locationEdited = true; });
scheduleForm.scheduled_at.addEventListener('input', checkScheduleOverlap);

function checkScheduleOverlap() {
  const warning = document.getElementById('scheduleOverlap');
  const value = scheduleForm.scheduled_at.value;
  warning.hidden = true;
  if (!value || !scheduleOrder) return;
  const at = new Date(value).getTime();
  const clashes = ordersCache.filter(o =>
    o.id !== scheduleOrder.id && o.status === 'confirmed' && o.scheduled_at &&
    Math.abs(new Date(o.scheduled_at).getTime() - at) < overlapMinutes * 60000);
  if (clashes.length) {
    warning.textContent = '⚠ Within ' + overlapMinutes + ' minutes of ' + clashes.map(o =>
      `${o.code} ${o.customer_name} (${methodLabel(o.scheduled_method).toLowerCase()} ${fmtWhen(o.scheduled_at, false)})`).join(', ');
    warning.hidden = false;
  }
}

scheduleModal.querySelectorAll('[data-close]').forEach(btn => btn.addEventListener('click', () => scheduleModal.close()));

scheduleForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const errorEl = document.getElementById('scheduleError');
  errorEl.hidden = true;
  const method = methodBoxes.find(b => b.checked);
  const location = scheduleForm.location.value.trim();
  const when = scheduleForm.scheduled_at.value;
  let problem = '';
  if (!method) problem = 'Tick Delivery or Pickup.';
  else if (!location) problem = 'Enter the location.';
  else if (!when) problem = 'Enter the date and time.';
  if (problem) {
    errorEl.textContent = problem;
    errorEl.hidden = false;
    return;
  }

  const submit = document.getElementById('scheduleSubmit');
  submit.disabled = true;
  try {
    await postJson(`/api/admin/orders/${scheduleOrder.id}/schedule`, {
      method: method.value, location, scheduled_at: when,
    });
    scheduleModal.close();
    await refreshOrders();
  } catch (err) {
    errorEl.textContent = err.message;
    errorEl.hidden = false;
  } finally {
    submit.disabled = false;
  }
});

// ── Proof of Payment tab ────────────────────────────────────────────
const proofViewer = document.getElementById('proofViewer');
proofViewer.querySelectorAll('[data-close]').forEach(btn => btn.addEventListener('click', () => proofViewer.close()));
proofViewer.addEventListener('click', (e) => { if (e.target === proofViewer) proofViewer.close(); });

function openProof(proof) {
  document.getElementById('proofViewerImg').src = proof.url;
  document.getElementById('proofViewerOpen').href = proof.url;
  proofViewer.showModal();
}

function renderProofs() {
  const open = ordersCache.filter(o => o.status !== 'cancelled' && o.payment_method === 'bank_transfer');
  const toReview = open.filter(o => o.payment_status === 'proof_submitted' && o.proof);
  const waiting = open.filter(o => o.payment_status === 'awaiting_proof');

  const badge = document.getElementById('proofsBadge');
  badge.textContent = toReview.length;
  badge.hidden = toReview.length === 0;

  const grid = document.getElementById('proofReview');
  grid.innerHTML = toReview.length ? '' : '<p class="column-empty">Nothing to review.</p>';
  toReview.forEach(o => {
    const isPdf = o.proof.content_type === 'application/pdf';
    const card = document.createElement('div');
    card.className = 'proof-card';
    card.innerHTML = `
      ${isPdf
        ? `<a class="proof-thumb proof-thumb--pdf" href="${escapeHtml(o.proof.url)}" download>PDF<br><small>Download</small></a>`
        : `<button type="button" class="proof-thumb" aria-label="View proof for order ${escapeHtml(o.code)}">
             <img src="${escapeHtml(o.proof.url)}" alt="Proof of payment for order ${escapeHtml(o.code)}" />
           </button>`}
      <div class="proof-info">
        <div class="order-card-header"><strong>${escapeHtml(o.code)}</strong><span>${money(o.total_price)}</span></div>
        <p class="order-customer">${escapeHtml(o.customer_name)}</p>
        <p class="order-date">Uploaded ${escapeHtml(new Date(o.proof.uploaded_at).toLocaleString())}</p>
        <div class="order-actions">
          <button type="button" class="order-btn order-btn--primary" data-action="validate">Validate</button>
          <button type="button" class="order-btn order-btn--danger" data-action="reject">Reject</button>
        </div>
      </div>`;
    if (!isPdf) card.querySelector('.proof-thumb').addEventListener('click', () => openProof(o.proof));
    card.querySelector('[data-action="validate"]').addEventListener('click', (e) => {
      if (!confirm(`Confirm you've received ${money(o.total_price)} for order ${o.code}? ${o.customer_name} will be emailed.`)) return;
      orderAction(`/api/admin/orders/${o.id}/payment/validate`, null, e.target);
    });
    card.querySelector('[data-action="reject"]').addEventListener('click', (e) => {
      const reason = prompt(`Why can't you accept this proof? This is emailed to ${o.customer_name} with a new upload link. (Optional)`, '');
      if (reason === null) return;
      orderAction(`/api/admin/orders/${o.id}/payment/reject`, { reason }, e.target);
    });
    grid.appendChild(card);
  });

  const list = document.getElementById('proofWaiting');
  list.innerHTML = waiting.length ? '' : '<p class="column-empty">No orders waiting for proof.</p>';
  waiting.forEach(o => {
    const days = o.created_at ? Math.floor((Date.now() - new Date(o.created_at).getTime()) / 86400000) : 0;
    const row = document.createElement('div');
    row.className = 'waiting-row';
    row.innerHTML = `
      <button type="button" class="link-btn" data-action="open">${escapeHtml(o.code)}</button>
      <span>${escapeHtml(o.customer_name)}</span>
      <span>${money(o.total_price)}</span>
      <span class="${days >= 7 ? 'text-alert' : ''}">${days === 0 ? 'Today' : plural(days, 'day')}</span>
      ${o.proof_reject_reason ? `<span class="order-note">Rejected: ${escapeHtml(o.proof_reject_reason)}</span>` : '<span></span>'}
      <span class="waiting-actions">
        <button type="button" class="order-btn" data-action="link">Send upload link</button>
        <button type="button" class="order-btn" data-action="paid">Mark as paid</button>
      </span>`;
    row.querySelector('[data-action="open"]').addEventListener('click', () => focusOrder(o.id));
    row.querySelector('[data-action="link"]').addEventListener('click', (e) => {
      if (!confirm(`Email ${o.customer_name} a new upload link? Any earlier link stops working.`)) return;
      orderAction(`/api/admin/orders/${o.id}/payment/send-link`, null, e.target).then(ok => {
        if (ok) alert('Upload link sent.');
      });
    });
    row.querySelector('[data-action="paid"]').addEventListener('click', (e) => {
      if (!confirm(`Mark order ${o.code} as paid without an uploaded proof? ${o.customer_name} will be emailed that payment was received.`)) return;
      orderAction(`/api/admin/orders/${o.id}/payment/validate`, null, e.target);
    });
    list.appendChild(row);
  });
}

// ── Dashboard tab ───────────────────────────────────────────────────
async function loadDashboard() {
  const res = await apiFetch('/api/admin/dashboard' + (dashMonth ? `?month=${dashMonth}` : ''));
  dashboardData = await res.json();
  overlapMinutes = dashboardData.settings.overlap_minutes;
  renderTiles();
  renderCalendar();
  renderPanels();
}

function renderTiles() {
  const d = dashboardData;
  const tiles = [
    { label: 'Awaiting details', value: d.counts.awaiting_details, tab: 'orders', alert: d.counts.awaiting_details > 0 },
    { label: 'Proofs to review', value: d.counts.proofs_to_review, tab: 'proofs', alert: d.counts.proofs_to_review > 0 },
    { label: 'Awaiting payment', value: d.counts.awaiting_payment, tab: 'proofs' },
    { label: 'Overlaps (next 14 days)', value: d.counts.upcoming_overlaps, alert: d.counts.upcoming_overlaps > 0 },
    { label: 'Cash to collect (14 days)', value: money(d.cash_to_collect) },
    { label: 'Revenue this week', value: money(d.revenue.week) },
    { label: 'Revenue this month', value: money(d.revenue.month) },
  ];
  const wrap = document.getElementById('dashTiles');
  wrap.innerHTML = '';
  tiles.forEach(t => {
    const el = document.createElement(t.tab ? 'button' : 'div');
    if (t.tab) el.type = 'button';
    el.className = 'dash-tile' + (t.alert ? ' dash-tile--alert' : '') + (t.tab ? ' dash-tile--link' : '');
    el.innerHTML = `<span class="dash-tile-value">${escapeHtml(String(t.value))}</span><span class="dash-tile-label">${escapeHtml(t.label)}</span>`;
    if (t.tab) el.addEventListener('click', () => showTab(t.tab));
    wrap.appendChild(el);
  });
}

function renderCalendar() {
  const d = dashboardData;
  const [year, month] = d.month.split('-').map(Number);
  const first = new Date(year, month - 1, 1);
  const daysInMonth = new Date(year, month, 0).getDate();
  const offset = (first.getDay() + 6) % 7; // Monday first
  document.getElementById('calTitle').textContent =
    first.toLocaleDateString('en-US', { month: 'long', year: 'numeric' });
  document.getElementById('calOverlapNote').textContent =
    `Overlap = less than ${overlapMinutes} minutes apart.`;

  const byDay = {};
  d.calendar.forEach(e => {
    const day = Number(e.scheduled_at.slice(8, 10));
    (byDay[day] = byDay[day] || []).push(e);
  });

  const cal = document.getElementById('calendar');
  cal.innerHTML = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
    .map(n => `<div class="cal-head">${n}</div>`).join('');
  for (let i = 0; i < offset; i++) cal.insertAdjacentHTML('beforeend', '<div class="cal-day cal-day--blank"></div>');

  for (let day = 1; day <= daysInMonth; day++) {
    const iso = `${d.month}-${String(day).padStart(2, '0')}`;
    const cell = document.createElement('div');
    const entries = byDay[day] || [];
    const hasOverlap = entries.some(e => e.overlap);
    cell.className = 'cal-day' + (iso === d.today ? ' cal-day--today' : '') + (hasOverlap ? ' cal-day--overlap' : '');
    cell.innerHTML = `<span class="cal-date">${day}</span>`;
    entries.forEach(e => {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = `cal-chip cal-chip--${e.method}` +
        (e.overlap ? ' cal-chip--overlap' : '') + (e.status === 'completed' ? ' cal-chip--done' : '');
      chip.title = `${e.code} ${e.customer_name} · ${methodLabel(e.method)} · ${e.location || ''}` +
        (e.overlap ? ' · overlaps another booking' : '');
      chip.innerHTML = `${e.overlap ? '&#9888; ' : ''}${escapeHtml(fmtWhen(e.scheduled_at, false))} ${escapeHtml(e.customer_name)}`;
      chip.addEventListener('click', () => focusOrder(e.id));
      cell.appendChild(chip);
    });
    cal.appendChild(cell);
  }
}

function orderRow(e, extra = '') {
  return `<li><button type="button" class="link-btn" data-order="${Number(e.id)}">${escapeHtml(e.code)}</button>
    <span>${escapeHtml(e.customer_name)}</span>${extra}</li>`;
}

function panel(title, items, empty, note = '') {
  return `<div class="dash-panel">
    <h3>${escapeHtml(title)}</h3>
    ${note ? `<p class="dash-note">${escapeHtml(note)}</p>` : ''}
    ${items.length ? `<ul class="dash-list">${items.join('')}</ul>` : `<p class="column-empty">${escapeHtml(empty)}</p>`}
  </div>`;
}

function renderPanels() {
  const d = dashboardData;
  const overdueDays = d.settings.overdue_days;
  const html = [];

  html.push(panel('Upcoming deliveries & pickups', d.upcoming.map(e => orderRow(e,
    `<span>${escapeHtml(fmtWhen(e.scheduled_at))} · ${methodLabel(e.method)}${e.location ? ' · ' + escapeHtml(e.location) : ''}</span>
     ${e.payment_method === 'cash_on_delivery' ? `<span class="dash-amount">Collect ${money(e.total_price)}</span>` : ''}
     ${e.overlap ? '<span class="text-alert">&#9888; Overlap</span>' : ''}`)),
    'Nothing booked in the next 14 days.', 'Next 14 days'));

  if (d.past_due.length) {
    html.push(panel('Booked time has passed', d.past_due.map(e => orderRow(e,
      `<span class="text-alert">${escapeHtml(fmtWhen(e.scheduled_at))} · ${methodLabel(e.method)}</span>`)),
      '', 'Confirmed but not marked completed. Mark them completed, or edit the details if they were moved.'));
  }

  html.push(panel('Outstanding payments', d.outstanding_payments.map(e => orderRow(e,
    `<span class="dash-amount">${money(e.total_price)}</span>
     <span class="${e.overdue ? 'text-alert' : ''}">${e.days_waiting === 0 ? 'Today' : plural(e.days_waiting, 'day')}${e.overdue ? ' — over a week' : ''}</span>
     ${e.payment_status === 'proof_submitted' ? '<span class="order-tag order-tag--proof_submitted">Proof to review</span>' : ''}`)),
    'No unpaid bank transfers.', `Bank transfers not yet validated. Over ${overdueDays} days is flagged.`));

  html.push(panel(`Not confirmed in over a week`, d.unconfirmed_overdue.map(e => orderRow(e,
    `<span class="text-alert">Placed ${plural(e.days_waiting, 'day')} ago</span>
     <span>Asked for ${escapeHtml(e.method)}</span>`)),
    'Every order placed over a week ago has its details confirmed.'));

  const stockItems = [
    ...d.out_of_stock.map(h => `<li><span>${escapeHtml(h.name)}</span><span class="text-alert">Out of stock</span></li>`),
    ...d.low_stock.map(h => `<li><span>${escapeHtml(h.name)}</span><span>${h.stock_quantity} left</span></li>`),
  ];
  html.push(panel('Stock', stockItems, 'Nothing low on stock.',
    `Hats on sale with ${d.settings.low_stock_threshold} or fewer left.`));

  html.push(panel('Best sellers', d.best_sellers.map(b =>
    `<li><span>${escapeHtml(b.name)}</span><span class="dash-amount">${b.sold} sold</span></li>`),
    'No sales in the last 30 days.', 'Last 30 days, not counting cancelled orders.'));

  const wrap = document.getElementById('dashPanels');
  wrap.innerHTML = html.join('');
  wrap.querySelectorAll('[data-order]').forEach(btn =>
    btn.addEventListener('click', () => focusOrder(Number(btn.dataset.order))));
}

function shiftMonth(delta) {
  const [y, m] = dashboardData.month.split('-').map(Number);
  const next = new Date(y, m - 1 + delta, 1);
  dashMonth = `${next.getFullYear()}-${String(next.getMonth() + 1).padStart(2, '0')}`;
  loadDashboard();
}
document.getElementById('calPrev').addEventListener('click', () => shiftMonth(-1));
document.getElementById('calNext').addEventListener('click', () => shiftMonth(1));
document.getElementById('calToday').addEventListener('click', () => { dashMonth = null; loadDashboard(); });

// Fresh numbers whenever the dashboard is opened.
document.addEventListener('admin:tab', (e) => { if (e.detail === 'dashboard' && dashboardData) loadDashboard(); });

refreshOrders();
