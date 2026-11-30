const form = document.querySelector('#project-form');
const message = document.querySelector('#project-message');
const clientSelect = document.querySelector('#project-client');
const photoInput = document.querySelector('#project-photo-input');
const photoPreview = document.querySelector('#project-avatar');
const previewAvatar = document.querySelector('#preview-avatar');
const removePhotoFlag = document.querySelector('#project-remove-photo');
let photoUrl = null;
let hasExistingPhoto = false;
const setText = (selector, value) => {
  const element = document.querySelector(selector);
  if (element) element.textContent = value;
};
const setMessage = (value) => setText('#project-message', value);

function updatePreview() {
  const name = document.querySelector('#project-name').value.trim() || 'New Project';
  const client = clientSelect.selectedOptions[0]?.textContent || 'No client linked';
  const code = document.querySelector('#project-code').value || 'DFP-0001';
  const status = document.querySelector('#project-status').value;
  const initials = name.split(/\s+/).filter(Boolean).map((part) => part[0]).join('').slice(0, 2).toUpperCase() || 'P';
  if (!photoUrl && !hasExistingPhoto) {
    setText('#project-avatar', initials);
    setText('#preview-avatar', initials);
  }
  setText('#project-intro-name', name);
  setText('#preview-name', name);
  setText('#preview-client', client);
  setText('#preview-code', code);
  setText('#preview-status', status);
}

async function loadProjectCode() {
  if (form.dataset.editId) return;
  try {
    const response = await fetch('/api/projects/next-id');
    const result = await response.json();
    if (response.ok) { document.querySelector('#project-code').value = result.project_code; updatePreview(); }
  } catch { /* Keep the starter preview until the server responds. */ }
}

async function loadClients() {
  try {
    const response = await fetch('/api/clients');
    const clients = await response.json();
    if (!response.ok) throw new Error(clients.error || 'Could not load clients.');
    clientSelect.innerHTML = '<option value="">No client linked</option>' + clients.map((client) => `<option value="${client.id}">${String(client.name).replace(/[&<>"']/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char])}</option>`).join('');
    updatePreview();
    return clients;
  } catch (error) { setMessage(error.message); }
}

async function loadProjectForEdit() {
  if (!form.dataset.editId) return;
  try {
    await loadClients();
    const response = await fetch('/api/projects');
    const projects = await response.json();
    if (!response.ok) throw new Error(projects.error || 'Could not load project details.');
    const project = projects.find((item) => Number(item.id) === Number(form.dataset.editId));
    if (!project) throw new Error('Project not found.');
    document.querySelector('#project-name').value = project.name || '';
    document.querySelector('#project-code').value = project.project_code || '';
    clientSelect.value = project.client_id || '';
    document.querySelector('#project-status').value = project.status || 'Active';
    if (project.photo_filename) {
      const imageUrl = `/profile-photos/${encodeURIComponent(project.photo_filename)}`;
      const image = document.createElement('img');
      image.src = imageUrl;
      image.alt = 'Project photo';
      photoPreview.replaceChildren(image);
      previewAvatar.replaceChildren(image.cloneNode());
      hasExistingPhoto = true;
    }
    updatePreview();
  } catch (error) { setMessage(error.message); }
}

document.querySelector('#project-name').addEventListener('input', updatePreview);
clientSelect.addEventListener('change', updatePreview);
document.querySelector('#project-status').addEventListener('change', updatePreview);
document.querySelector('#project-choose-photo').addEventListener('click', () => photoInput.click());
photoInput.addEventListener('change', () => {
  const file = photoInput.files[0];
  setMessage('');
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) {
    setMessage('Photo must be 2MB or smaller.');
    photoInput.value = '';
    return;
  }
  if (photoUrl) URL.revokeObjectURL(photoUrl);
  hasExistingPhoto = false;
  removePhotoFlag.value = '0';
  photoUrl = URL.createObjectURL(file);
  const image = document.createElement('img');
  image.src = photoUrl;
  image.alt = 'Project photo preview';
  photoPreview.replaceChildren(image);
  previewAvatar.replaceChildren(image.cloneNode());
});
document.querySelector('#project-remove-photo-button').addEventListener('click', () => {
  photoInput.value = '';
  if (photoUrl) URL.revokeObjectURL(photoUrl);
  photoUrl = null;
  hasExistingPhoto = false;
  removePhotoFlag.value = form.dataset.editId ? '1' : '0';
  updatePreview();
});
form.addEventListener('submit', async (event) => {
  event.preventDefault(); setMessage('');
  const submit = form.querySelector('.submit-button'); submit.disabled = true; submit.textContent = form.dataset.editId ? 'Saving…' : 'Adding…';
  try {
    const editId = form.dataset.editId;
    const response = await fetch(editId ? `/api/projects/${editId}` : '/api/projects', { method: editId ? 'PUT' : 'POST', body: new FormData(form) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not add project.');
    location.href = '/projects';
  } catch (error) { setMessage(error.message); submit.disabled = false; submit.textContent = form.dataset.editId ? 'Save Changes' : 'Add Project'; }
});

loadProjectCode();
loadProjectForEdit();
if (!form.dataset.editId) loadClients();
