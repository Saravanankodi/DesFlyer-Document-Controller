const page = document.body;
const entityType = page.dataset.entityType;
const endpoint = `/api/${entityType}s`;
const form = document.querySelector('#entity-form');
const message = document.querySelector('#entity-message');
const rows = document.querySelector('#entity-rows');
const dialog = document.querySelector('#entity-dialog');
const queryNode = document.querySelector('#entity-search');
const filterNode = document.querySelector('#entity-filter');
const sortNode = document.querySelector('#entity-sort');
const pageSizeNode = document.querySelector('#entity-page-size');
let records = [];
let currentPage = 1;

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
}

function initials(name) {
  return String(name || '?').trim().split(/\s+/).map((part) => part[0]).join('').slice(0, 2).toUpperCase();
}

function filteredRecords() {
  const query = queryNode.value.trim().toLowerCase();
  const filter = filterNode.value;
  const visible = records.filter((record) => {
    const code = record.client_code || record.project_code || '';
    const searchable = `${record.name} ${code} ${record.company || ''} ${record.email || ''} ${record.client_name || ''} ${record.status || ''}`.toLowerCase();
    if (!searchable.includes(query)) return false;
    if (entityType === 'client' && filter === 'with-documents') return Number(record.document_count || 0) > 0;
    if (entityType === 'client' && filter === 'without-documents') return Number(record.document_count || 0) === 0;
    if (entityType === 'project' && filter !== 'all') return (record.status || 'Active') === filter;
    return true;
  });

  if (sortNode.value === 'name') visible.sort((a, b) => a.name.localeCompare(b.name));
  else if (sortNode.value === 'documents') visible.sort((a, b) => Number(b.document_count || 0) - Number(a.document_count || 0) || a.name.localeCompare(b.name));
  else visible.sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')) || Number(b.id) - Number(a.id));
  return visible;
}

function renderRecords() {
  const filtered = filteredRecords();
  const pageSize = Number(pageSizeNode.value);
  const pages = Math.max(1, Math.ceil(filtered.length / pageSize));
  currentPage = Math.min(currentPage, pages);
  const start = (currentPage - 1) * pageSize;
  const visible = filtered.slice(start, start + pageSize);

  rows.innerHTML = visible.map((record) => {
    const code = record.client_code || record.project_code || '—';
    const count = Number(record.document_count || 0);
    const avatar = record.photo_filename
      ? `<img src="/profile-photos/${encodeURIComponent(record.photo_filename)}" alt="" />`
      : esc(initials(record.name));
    const owner = entityType === 'client' ? record.company || '—' : record.client_name || '—';
    const detail = entityType === 'client' ? record.email || '—' : record.status || 'Active';
    const status = record.status || 'Active';
    const ownerCell = esc(owner);
    const statusCell = `<span class="directory-status-pill ${status.toLowerCase() === 'active' ? 'active' : 'inactive'}">${esc(status)}</span>`;
    const action = `<a class="employee-view-link" href="/${entityType}s/${Number(record.id)}/documents">View Documents →</a>`;
    return entityType === 'client'
      ? `<tr><td><div class="directory-name"><span class="directory-avatar">${avatar}</span><span>${esc(record.name)}</span></div></td><td>${esc(code)}</td><td>${ownerCell}</td><td>${statusCell}</td><td>${esc(detail)}</td><td class="document-count-cell">${count ? `${count} documents` : '<span class="no-documents">0 documents</span>'}</td><td><div class="directory-row-actions">${action}<a class="employee-row-icon edit-entity" href="/${entityType}s/${Number(record.id)}/edit" aria-label="Edit ${esc(record.name)}" title="Edit ${entityType}"><svg viewBox="0 0 24 24"><path d="m14 5 5 5M4 20l4.5-1 10-10a2.1 2.1 0 0 0-3-3l-10 10z"/></svg></a><button class="employee-row-icon delete-entity" type="button" data-entity-id="${Number(record.id)}" aria-label="Delete ${esc(record.name)}" title="Delete ${entityType}"><svg viewBox="0 0 24 24"><path d="M4 7h16M10 11v6m4-6v6M6 7l1 14h10l1-14M9 7V4h6v3"/></svg></button></div></td></tr>`
      : `<tr><td><div class="directory-name"><span class="directory-avatar">${avatar}</span><span>${esc(record.name)}</span></div></td><td>${esc(code)}</td><td>${ownerCell}</td><td>${statusCell}</td><td class="document-count-cell">${count ? `${count} documents` : '<span class="no-documents">0 documents</span>'}</td><td><div class="directory-row-actions">${action}<a class="employee-row-icon edit-entity" href="/${entityType}s/${Number(record.id)}/edit" aria-label="Edit ${esc(record.name)}" title="Edit ${entityType}"><svg viewBox="0 0 24 24"><path d="m14 5 5 5M4 20l4.5-1 10-10a2.1 2.1 0 0 0-3-3l-10 10z"/></svg></a><button class="employee-row-icon delete-entity" type="button" data-entity-id="${Number(record.id)}" aria-label="Delete ${esc(record.name)}" title="Delete ${entityType}"><svg viewBox="0 0 24 24"><path d="M4 7h16M10 11v6m4-6v6M6 7l1 14h10l1-14M9 7V4h6v3"/></svg></button></div></td></tr>`;
  }).join('');

  document.querySelector('#entity-empty').hidden = filtered.length !== 0;
  const rangeText = `Showing ${filtered.length ? start + 1 : 0}–${Math.min(start + pageSize, filtered.length)} of ${filtered.length} ${entityType} records`;
  document.querySelector('#entity-footer-count').textContent = rangeText;
  document.querySelector('.employees-content').style.setProperty('--mobile-visible-rows', Math.max(1, visible.length));
  document.querySelector('#entity-prev').disabled = currentPage <= 1;
  document.querySelector('#entity-next').disabled = currentPage >= pages;
  const pageNumbers = document.querySelector('#entity-page-numbers');
  pageNumbers.innerHTML = Array.from({ length: pages }, (_, index) => index + 1).map((number) =>
    `<button type="button" class="${number === currentPage ? 'current' : ''}" data-page="${number}" aria-label="Page ${number}">${number}</button>`,
  ).join('');
  pageNumbers.querySelectorAll('[data-page]').forEach((button) => button.addEventListener('click', () => {
    currentPage = Number(button.dataset.page);
    renderRecords();
  }));

  const totalDocs = records.reduce((sum, record) => sum + Number(record.document_count || 0), 0);
  const withDocuments = records.filter((record) => Number(record.document_count || 0) > 0).length;
  document.querySelector('#entity-total').textContent = records.length.toLocaleString();
  document.querySelector('#entity-doc-total').textContent = totalDocs.toLocaleString();
  document.querySelector('#entity-third-label').textContent = (entityType === 'client' ? 'Clients' : 'Projects') + ' with Documents';
  document.querySelector('#entity-third-total').textContent = withDocuments.toLocaleString();
}

async function loadRecords() {
  try {
    const response = await fetch(endpoint);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Could not load ${entityType} records.`);
    records = data;
    renderRecords();
  } catch (error) {
    message.textContent = error.message;
    document.querySelector('#entity-empty').textContent = error.message;
    document.querySelector('#entity-empty').hidden = false;
  }
}

async function loadClients() {
  if (entityType !== 'project') return;
  const response = await fetch('/api/clients');
  const clients = await response.json();
  document.querySelector('#client-select').innerHTML = '<option value="">No client linked</option>'
    + clients.map((client) => `<option value="${client.id}">${esc(client.name)}</option>`).join('');
}

queryNode.addEventListener('input', () => { currentPage = 1; renderRecords(); });
filterNode.addEventListener('change', () => { currentPage = 1; renderRecords(); });
sortNode.addEventListener('change', () => { currentPage = 1; renderRecords(); });
pageSizeNode.addEventListener('change', () => { currentPage = 1; renderRecords(); });
document.querySelector('#entity-prev').addEventListener('click', () => { currentPage -= 1; renderRecords(); });
document.querySelector('#entity-next').addEventListener('click', () => { currentPage += 1; renderRecords(); });
rows.addEventListener('click', (event) => {
  const button = event.target.closest('.delete-entity');
  if (!button) return;
  const record = records.find((item) => Number(item.id) === Number(button.dataset.entityId));
  if (!record) return;
  document.querySelector('#entity-delete-title').textContent = `Delete ${entityType}?`;
  document.querySelector('#entity-delete-message').textContent = `Delete “${record.name}”? Records with linked documents${entityType === 'client' ? ' or projects' : ''} cannot be deleted.`;
  document.querySelector('#entity-delete-confirm').textContent = `Delete ${entityType}`;
  document.querySelector('#entity-delete-dialog').dataset.entityId = String(record.id);
  document.querySelector('#entity-delete-dialog').showModal();
});
document.querySelector('#entity-delete-cancel').addEventListener('click', () => document.querySelector('#entity-delete-dialog').close());
document.querySelector('#entity-delete-confirm').addEventListener('click', async (event) => {
  const button = event.currentTarget;
  const deleteDialog = document.querySelector('#entity-delete-dialog');
  button.disabled = true;
  try {
    const response = await fetch(`${endpoint}/${deleteDialog.dataset.entityId}`, { method: 'DELETE' });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Could not delete this ${entityType}.`);
    deleteDialog.close();
    records = records.filter((record) => Number(record.id) !== Number(deleteDialog.dataset.entityId));
    renderRecords();
    const toast = document.querySelector('#employees-toast');
    toast.textContent = `${entityType[0].toUpperCase()}${entityType.slice(1)} deleted.`;
    toast.classList.add('visible');
    window.setTimeout(() => toast.classList.remove('visible'), 2400);
  } catch (error) {
    document.querySelector('#entity-delete-message').textContent = error.message;
  } finally { button.disabled = false; }
});
document.querySelectorAll('[data-open-form]').forEach((button) => button.addEventListener('click', () => dialog.showModal()));
document.querySelectorAll('[data-close-form]').forEach((button) => button.addEventListener('click', () => dialog.close()));
dialog.addEventListener('click', (event) => { if (event.target === dialog) dialog.close(); });
form.addEventListener('submit', async (event) => {
  event.preventDefault();
  message.textContent = '';
  const payload = Object.fromEntries(new FormData(form));
  try {
    const response = await fetch(endpoint, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Could not add this ${entityType}.`);
    form.reset();
    dialog.close();
    await loadRecords();
  } catch (error) { message.textContent = error.message; }
});

loadClients();
loadRecords();
