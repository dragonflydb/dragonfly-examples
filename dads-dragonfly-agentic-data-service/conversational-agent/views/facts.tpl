<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Facts &amp; Preferences &mdash; {{user_id}}</title><style>
% include('common_css.tpl')

.container { max-width: 860px; margin: 40px auto; padding: 0 20px; }
.breadcrumb { color: #4a5568; font-size: 13px; margin-bottom: 20px; }
h1 { font-size: 24px; font-weight: 700; margin-bottom: 6px; }
.user-badge { display: inline-block; background: #2c5282; color: #90cdf4; padding: 3px 10px; border-radius: 4px; font-size: 13px; font-weight: 600; margin-left: 10px; vertical-align: middle; }
.subtitle { color: #718096; margin-bottom: 32px; font-size: 14px; }
.bulk-bar { display: none; background: #1a202c; border: 1px solid #e53e3e; border-radius: 8px; padding: 10px 16px; margin-bottom: 20px; align-items: center; gap: 12px; }
.bulk-bar.visible { display: flex; }
.bulk-count { font-size: 13px; color: #fc8181; font-weight: 600; flex: 1; }
.card { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; padding: 24px; margin-bottom: 20px; }
.card-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
.card-header h2 { font-size: 13px; font-weight: 700; color: #718096; text-transform: uppercase; letter-spacing: .07em; margin: 0; }
.scope-note { font-size: 11px; color: #4a5568; font-style: italic; }
.select-all-label { display: flex; align-items: center; gap: 6px; font-size: 12px; color: #718096; cursor: pointer; user-select: none; }
.entry-row { display: flex; gap: 10px; align-items: flex-start; margin-bottom: 12px; padding: 8px 6px 12px; border-bottom: 1px solid #2d3748; border-radius: 6px; transition: background .1s; }
.entry-row:last-child { border-bottom: none; margin-bottom: 0; padding-bottom: 0; }
.entry-row.selected { background: #2d1a1a; border-bottom-color: #4a2020; }
.entry-checkbox { width: 16px; height: 16px; accent-color: #e53e3e; cursor: pointer; flex-shrink: 0; margin-top: 14px; }
.entry-text { flex: 1; background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 8px 12px; font-size: 14px; font-family: inherit; resize: vertical; min-height: 44px; line-height: 1.5; }
.entry-text:focus { outline: none; border-color: #3182ce; }
.entry-actions { display: flex; flex-direction: column; gap: 6px; }
.btn-sm { padding: 5px 12px; font-size: 12px; }
.entry-status { font-size: 12px; margin-top: 4px; min-height: 16px; }
.empty { color: #4a5568; font-style: italic; font-size: 14px; padding: 8px 0; }
.add-form { display: flex; flex-direction: column; gap: 12px; }
.add-controls { display: flex; gap: 16px; align-items: center; flex-wrap: wrap; }
.add-controls label { display: flex; align-items: center; gap: 6px; font-size: 14px; color: #e2e8f0; cursor: pointer; }
input[type=radio] { accent-color: #3182ce; }
input[type=checkbox] { accent-color: #e53e3e; }
.sess-group { margin-bottom: 18px; border: 1px solid #2d3748; border-radius: 8px; overflow: hidden; }
.sess-group:last-child { margin-bottom: 0; }
.sess-group-header { background: #171e2b; padding: 8px 14px; font-size: 11px; font-family: monospace; color: #63b3ed; border-bottom: 1px solid #2d3748; }
.sess-group-body { padding: 10px 14px 4px; }
</style></head><body>
<div class='container'>
  <div class='breadcrumb'><a href='/u/{{user_id}}/'>&#8592; Sessions</a></div>
  <h1>Facts &amp; Preferences <span class='user-badge'>{{user_id}}</span></h1>
  <p class='subtitle'>Persistent entries are shared across all sessions. Session memories expire with their session.</p>

  <div id='bulk-bar' class='bulk-bar'>
    <span class='bulk-count'><span id='bulk-count-num'>0</span> item(s) selected</span>
    <button class='btn-danger btn-sm' onclick='deleteSelected()'>Delete Selected</button>
    <button class='btn-secondary btn-sm' onclick='clearSelection()'>Clear Selection</button>
  </div>

  <div class='card'>
    <div class='card-header'>
      <h2>Persistent Facts <span class='scope-note'>shared across all sessions</span></h2>
      <label class='select-all-label'><input type='checkbox' id='select-all-facts' onchange='toggleSelectAll(this, "facts-list")'> Select all</label>
    </div>
    <div id='facts-list'>
      % for entry in facts:
      <div class='entry-row' data-uid='user::{{entry["key"]}}' data-key='{{entry["key"]}}' data-scope='user' data-session=''>
        <input type='checkbox' class='entry-checkbox' onchange='onCheckboxChange(this)'>
        <textarea class='entry-text'>{{entry["text"]}}</textarea>
        <div>
          <div class='entry-actions'>
            <button class='btn-primary btn-sm' onclick='saveEntry(this)'>Save</button>
            <button class='btn-danger btn-sm' onclick='deleteEntry(this)'>Delete</button>
          </div>
          <div class='entry-status'></div>
        </div>
      </div>
      % end
      % if not facts:
      <div class='empty'>No persistent facts stored yet.</div>
      % end
    </div>
  </div>

  <div class='card'>
    <div class='card-header'>
      <h2>Persistent Preferences <span class='scope-note'>shared across all sessions</span></h2>
      <label class='select-all-label'><input type='checkbox' id='select-all-prefs' onchange='toggleSelectAll(this, "prefs-list")'> Select all</label>
    </div>
    <div id='prefs-list'>
      % for entry in prefs:
      <div class='entry-row' data-uid='user::{{entry["key"]}}' data-key='{{entry["key"]}}' data-scope='user' data-session=''>
        <input type='checkbox' class='entry-checkbox' onchange='onCheckboxChange(this)'>
        <textarea class='entry-text'>{{entry["text"]}}</textarea>
        <div>
          <div class='entry-actions'>
            <button class='btn-primary btn-sm' onclick='saveEntry(this)'>Save</button>
            <button class='btn-danger btn-sm' onclick='deleteEntry(this)'>Delete</button>
          </div>
          <div class='entry-status'></div>
        </div>
      </div>
      % end
      % if not prefs:
      <div class='empty'>No persistent preferences stored yet.</div>
      % end
    </div>
  </div>

  <div class='card' style='border-color:#3d4f6b'>
    <div class='card-header'>
      <h2>Session Memories <span class='scope-note'>expire with their session</span></h2>
    </div>
    % if sess_groups:
    % for group in sess_groups:
    <div class='sess-group'>
      <div class='sess-group-header'>session: {{group["session_id"]}}</div>
      <div class='sess-group-body'>
        % for entry in group["entries"]:
        <div class='entry-row' data-uid='session:{{entry["session_id"]}}:{{entry["key"]}}' data-key='{{entry["key"]}}' data-scope='session' data-session='{{entry["session_id"]}}'>
          <input type='checkbox' class='entry-checkbox' onchange='onCheckboxChange(this)'>
          <textarea class='entry-text'>{{entry["text"]}}</textarea>
          <div>
            <div class='entry-actions'>
              <button class='btn-primary btn-sm' onclick='saveEntry(this)'>Save</button>
              <button class='btn-danger btn-sm' onclick='deleteEntry(this)'>Delete</button>
            </div>
            <div class='entry-status'></div>
          </div>
        </div>
        % end
      </div>
    </div>
    % end
    % else:
    <div class='empty'>No session-scoped memories stored yet.</div>
    % end
  </div>

  <div class='card' style='border-color:#276749'>
    <h2 style='color:#68d391;font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;margin-bottom:16px'>Add Persistent Entry</h2>
    <div class='add-form'>
      <textarea id='add-text' class='entry-text' rows='2' placeholder='Type a new fact or preference…' style='min-height:60px'></textarea>
      <div class='add-controls'>
        <label><input type='radio' name='add-type' value='fact' checked> Fact</label>
        <label><input type='radio' name='add-type' value='pref'> Preference</label>
        <button class='btn-primary' id='add-btn' onclick='addEntry()'>Add</button>
        <span id='add-status' style='font-size:12px'></span>
      </div>
    </div>
  </div>
</div>

<script>
const USER_ID = {{!json.dumps(user_id)}};
const BASE = '/u/' + USER_ID + '/facts';

// Map from uid (scope:session:key) -> {key, scope, session_id}
const selected = new Map();

function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function getRow(btn) { return btn.closest('.entry-row'); }
function setStatus(el, msg, ok) {
  el.textContent = msg;
  el.style.color = ok ? '#68d391' : '#fc8181';
  setTimeout(() => { el.textContent = ''; }, 3000);
}

function updateBulkBar() {
  document.getElementById('bulk-count-num').textContent = selected.size;
  document.getElementById('bulk-bar').classList.toggle('visible', selected.size > 0);
}

function onCheckboxChange(cb) {
  const row = cb.closest('.entry-row');
  const uid = row.dataset.uid;
  if (cb.checked) {
    selected.set(uid, {key: row.dataset.key, scope: row.dataset.scope, session_id: row.dataset.session || ''});
    row.classList.add('selected');
  } else {
    selected.delete(uid);
    row.classList.remove('selected');
  }
  updateBulkBar();
}

function toggleSelectAll(masterCb, listId) {
  document.getElementById(listId).querySelectorAll('.entry-checkbox').forEach(cb => {
    cb.checked = masterCb.checked;
    onCheckboxChange(cb);
  });
}

function clearSelection() {
  document.querySelectorAll('.entry-checkbox').forEach(cb => {
    cb.checked = false;
    const row = cb.closest('.entry-row');
    if (row) row.classList.remove('selected');
  });
  ['select-all-facts','select-all-prefs'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.checked = false;
  });
  selected.clear();
  updateBulkBar();
}

function removeRowsByUid(uids) {
  uids.forEach(uid => {
    const row = document.querySelector(`.entry-row[data-uid="${CSS.escape(uid)}"]`);
    if (!row) return;
    const list = row.parentElement;
    row.remove();
    if (!list.querySelector('.entry-row')) {
      const empty = document.createElement('div');
      empty.className = 'empty';
      empty.textContent = 'No entries remaining.';
      list.appendChild(empty);
    }
  });
}

async function deleteSelected() {
  if (!selected.size) return;
  if (!confirm('Move ' + selected.size + ' selected item(s) to junk? They will no longer appear here or influence the agent.')) return;
  const items = Array.from(selected.values());
  const uids  = Array.from(selected.keys());
  try {
    const r = await fetch(BASE + '/delete_bulk', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({items})});
    const d = await r.json();
    if (d.ok) {
      removeRowsByUid(uids);
      selected.clear();
      updateBulkBar();
      ['select-all-facts','select-all-prefs'].forEach(id => {
        const el = document.getElementById(id); if (el) el.checked = false;
      });
    }
  } catch(e) { alert('Delete failed: ' + e.message); }
}

async function saveEntry(btn) {
  const row = getRow(btn);
  const text = row.querySelector('.entry-text').value.trim();
  if (!text) return;
  btn.disabled = true;
  const statusEl = row.querySelector('.entry-status');
  try {
    const body = {key: row.dataset.key, text, scope: row.dataset.scope, session_id: row.dataset.session || ''};
    const r = await fetch(BASE + '/update', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d = await r.json();
    setStatus(statusEl, d.ok ? 'Saved' : ('Error: ' + (d.error || '?')), d.ok);
  } catch(e) { setStatus(statusEl, 'Error: ' + e.message, false); }
  finally { btn.disabled = false; }
}

async function deleteEntry(btn) {
  const row = getRow(btn);
  const uid = row.dataset.uid;
  if (!confirm('Move this entry to junk? It will no longer appear here or influence the agent.')) return;
  btn.disabled = true;
  try {
    const body = {key: row.dataset.key, scope: row.dataset.scope, session_id: row.dataset.session || ''};
    const r = await fetch(BASE + '/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d = await r.json();
    if (d.ok) { selected.delete(uid); updateBulkBar(); removeRowsByUid([uid]); }
  } catch(e) {}
  finally { btn.disabled = false; }
}

async function addEntry() {
  const text = document.getElementById('add-text').value.trim();
  const type = document.querySelector('input[name="add-type"]:checked').value;
  if (!text) return;
  const btn = document.getElementById('add-btn');
  const statusEl = document.getElementById('add-status');
  btn.disabled = true;
  try {
    const r = await fetch(BASE + '/add', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({type, text})});
    const d = await r.json();
    if (d.ok) {
      const listId = type === 'fact' ? 'facts-list' : 'prefs-list';
      const list = document.getElementById(listId);
      const empty = list.querySelector('.empty');
      if (empty) empty.remove();
      const uid = 'user::' + d.key;
      const row = document.createElement('div');
      row.className = 'entry-row';
      row.dataset.uid = uid; row.dataset.key = d.key; row.dataset.scope = 'user'; row.dataset.session = '';
      row.innerHTML = `<input type='checkbox' class='entry-checkbox' onchange='onCheckboxChange(this)'><textarea class='entry-text'>${esc(text)}</textarea><div><div class='entry-actions'><button class='btn-primary btn-sm' onclick='saveEntry(this)'>Save</button><button class='btn-danger btn-sm' onclick='deleteEntry(this)'>Delete</button></div><div class='entry-status'></div></div>`;
      list.appendChild(row);
      document.getElementById('add-text').value = '';
      setStatus(statusEl, 'Added', true);
    } else {
      setStatus(statusEl, 'Error: ' + (d.error || '?'), false);
    }
  } catch(e) { setStatus(statusEl, 'Error: ' + e.message, false); }
  finally { btn.disabled = false; }
}
</script>
</body></html>
