<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Sessions — {{user_id}}</title><style>
% include('common_css.tpl')

.container { max-width: 900px; margin: 60px auto; padding: 0 20px; }
.breadcrumb { color: #4a5568; font-size: 13px; margin-bottom: 20px; }
h1 { font-size: 24px; font-weight: 700; margin-bottom: 6px; }
.user-badge { display: inline-block; background: #2c5282; color: #90cdf4; padding: 3px 10px; border-radius: 4px; font-size: 13px; font-weight: 600; margin-left: 10px; vertical-align: middle; }
.subtitle { color: #718096; margin-bottom: 32px; font-size: 14px; }
.card { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; padding: 24px; margin-bottom: 20px; }
.card h2 { font-size: 13px; font-weight: 700; margin-bottom: 16px; color: #718096; text-transform: uppercase; letter-spacing: .07em; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th { text-align: left; padding: 8px 12px; color: #718096; font-weight: 600; border-bottom: 1px solid #2d3748; font-size: 12px; }
td { padding: 10px 12px; border-bottom: 1px solid #1e2533; vertical-align: top; }
tr:last-child td { border-bottom: none; }
.sid { font-family: monospace; font-size: 12px; color: #63b3ed; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; margin-right: 4px; }
.badge-fact { background: #1a365d; color: #63b3ed; }
.badge-pref { background: #1c4532; color: #68d391; }
.summary-text { color: #a0aec0; font-size: 13px; max-width: 340px; line-height: 1.4; }
.new-form { display: flex; gap: 14px; align-items: center; }
.trim-form { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.trim-form select, .trim-form input[type=number] { background: #0f1117; border: 1px solid #2d3748; border-radius: 6px; color: #e2e8f0; padding: 6px 10px; font-size: 13px; font-family: inherit; }
.trim-form input[type=number] { width: 80px; }
.trim-hint { color: #718096; font-size: 12px; width: 100%; }
.empty { color: #4a5568; font-style: italic; padding: 20px 0; text-align: center; font-size: 14px; }
</style></head><body>
<div class='container'>
  <div class='breadcrumb'><a href='/'>&#8592; All Users</a></div>
  <h1>Sessions <span class='user-badge'>{{user_id}}</span></h1>
  <p class='subtitle'>Memory is isolated to this user &mdash; other users cannot see these sessions.</p>

  <div class='card'>
    <h2>Start New Session</h2>
    <form method='POST' action='/u/{{user_id}}/session/new' class='new-form'>
      <button type='submit' class='btn-primary'>+ New Session</button>
      <span style='color:#718096;font-size:13px'>Creates a fresh session with no prior messages</span>
    </form>
  </div>

  <div class='card'>
    <h2>Trim Sessions</h2>
    <form method='POST' action='/u/{{user_id}}/session/trim' class='trim-form'
          onsubmit='return confirm("Delete the matching sessions and all their memories? This cannot be undone.")'>
      <span>Keep only the</span>
      <select name='mode'>
        <option value='volume'>most recent N sessions</option>
        <option value='date'>sessions from the last N days</option>
      </select>
      <input type='number' name='value' min='1' required placeholder='N'>
      <button type='submit' class='btn-secondary'>Trim</button>
      <span class='trim-hint'>Deletes whatever falls outside that window, same as the Delete button above.</span>
    </form>
  </div>

  <div class='card'>
    <h2>API Access</h2>
    <div class='trim-form'>
      <button type='button' class='btn-secondary' onclick='apiKey("/u/{{user_id}}/api/key")'>Generate/Rotate Key</button>
      <button type='button' class='btn-danger' onclick='apiKey("/u/{{user_id}}/api/key/revoke")'>Revoke</button>
      <input type='text' id='api-key-out' readonly onclick='this.select()' placeholder='No key shown' style='flex:1;min-width:280px'>
      <span class='trim-hint' id='api-key-note'>One key per account. Generating replaces the previous one. Call the agent with
        <code>POST /u/{{user_id}}/api/chat/&lt;session_id&gt;</code>, header <code>Authorization: Bearer &lt;key&gt;</code>,
        body <code>{"input": "...", "tool_mode": true}</code> (Manual-Query-Mode), or <code>"assisted": true</code> (Assisted-Query-Mode) to let the agent decide when to look things up.</span>
    </div>
  </div>
  <script>
  async function apiKey(url) {
    const out = document.getElementById('api-key-out'), note = document.getElementById('api-key-note');
    const r = await fetch(url, {method: 'POST'});
    const d = await r.json();
    out.value = d.api_key || '';
    note.textContent = d.api_key
      ? 'Copy it now. This key will not be shown again, and generating a new one revokes it.'
      : 'Key revoked. Requests using it now get 401.';
  }
  </script>

  <div class='card'>
    <h2>Resume Existing Session</h2>
    % if sessions:
    <table>
      <thead><tr><th>Session ID</th><th>Memories</th><th>Latest Summary</th><th colspan='2'></th></tr></thead>
      <tbody>
        % for s in sessions:
        <tr>
          <td><span class='sid'>{{s['session_id'][:8]}}&hellip;{{s['session_id'][-4:]}}</span></td>
          <td>
            <span class='badge badge-fact'>{{s['facts']}} facts</span>
            <span class='badge badge-pref'>{{s['prefs']}} prefs</span>
          </td>
          <td><div class='summary-text'>{{s['summary'] or '—'}}</div></td>
          <td>
            <form method='POST' action='/u/{{user_id}}/session/select'>
              <input type='hidden' name='session_id' value='{{s["session_id"]}}'>
              <button type='submit' class='btn-secondary'>Resume &rarr;</button>
            </form>
          </td>
          <td>
            <form method='POST' action='/u/{{user_id}}/session/delete'
                  onsubmit='return confirm("Delete this session and all its memories? This cannot be undone.")'>
              <input type='hidden' name='session_id' value='{{s["session_id"]}}'>
              <button type='submit' class='btn-danger'>Delete</button>
            </form>
          </td>
        </tr>
        % end
      </tbody>
    </table>
    % else:
    <p class='empty'>No sessions with stored memories yet. Start a new session above.</p>
    % end
  </div>
</div>
</body></html>
