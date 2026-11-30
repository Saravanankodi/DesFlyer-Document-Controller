const form = document.querySelector('#client-form');
const message = document.querySelector('#client-message');
const photoInput = document.querySelector('#client-photo-input');
const photoPreview = document.querySelector('#client-avatar');
const previewAvatar = document.querySelector('#preview-avatar');
const removePhotoFlag = document.querySelector('#client-remove-photo');
let photoUrl = null;
let hasExistingPhoto = false;
const setText = (selector, value) => {
  const element = document.querySelector(selector);
  if (element) element.textContent = value;
};
const setMessage = (value) => setText('#client-message', value);

function updatePreview() {
  const name = document.querySelector('#client-name').value.trim();
  const company = document.querySelector('#client-company').value.trim();
  const email = document.querySelector('#client-email').value.trim();
  const code = document.querySelector('#client-code').value;
  const initials = name.split(/\s+/).filter(Boolean).map((part) => part[0]).join('').slice(0, 2).toUpperCase() || 'C';
  if (!photoUrl && !hasExistingPhoto) {
    setText('#client-avatar', initials);
    setText('#preview-avatar', initials);
  }
  setText('#client-intro-name', name || 'New Client');
  setText('#preview-name', name || 'New Client');
  setText('#preview-company', company || 'Company');
  setText('#preview-code', code || 'DFC-0001');
  setText('#preview-email', email || 'contact@company.com');
}
async function loadClientCode() {
  if (form.dataset.editId) return;
  try {
    const response = await fetch('/api/clients/next-id');
    const result = await response.json();
    if (response.ok) { document.querySelector('#client-code').value = result.client_code; updatePreview(); }
  } catch { /* Keep the starter preview until the server responds. */ }
}
async function loadClientForEdit() {
  if (!form.dataset.editId) return;
  try {
    const response = await fetch('/api/clients');
    const clients = await response.json();
    if (!response.ok) throw new Error(clients.error || 'Could not load client details.');
    const client = clients.find((item) => Number(item.id) === Number(form.dataset.editId));
    if (!client) throw new Error('Client not found.');
    document.querySelector('#client-name').value = client.name || '';
    document.querySelector('#client-code').value = client.client_code || '';
    document.querySelector('#client-company').value = client.company || '';
    document.querySelector('#client-email').value = client.email || '';
    document.querySelector('#client-status').value = client.status || 'Active';
    if (client.photo_filename) {
      const imageUrl = `/profile-photos/${encodeURIComponent(client.photo_filename)}`;
      const image = document.createElement('img');
      image.src = imageUrl;
      image.alt = 'Client photo';
      photoPreview.replaceChildren(image);
      previewAvatar.replaceChildren(image.cloneNode());
      hasExistingPhoto = true;
    }
    updatePreview();
  } catch (error) { setMessage(error.message); }
}
document.querySelectorAll('#client-name,#client-company,#client-email').forEach((field) => field.addEventListener('input', updatePreview));
document.querySelector('#client-choose-photo').addEventListener('click', () => photoInput.click());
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
  image.alt = 'Client photo preview';
  photoPreview.replaceChildren(image);
  previewAvatar.replaceChildren(image.cloneNode());
});
document.querySelector('#client-remove-photo-button').addEventListener('click', () => {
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
    const response = await fetch(editId ? `/api/clients/${editId}` : '/api/clients', { method: editId ? 'PUT' : 'POST', body: new FormData(form) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Could not add client.');
    location.href = '/clients';
  } catch (error) { setMessage(error.message); submit.disabled = false; submit.textContent = form.dataset.editId ? 'Save Changes' : 'Add Client'; }
});
loadClientCode();
loadClientForEdit();
