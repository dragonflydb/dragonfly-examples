<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>DragonflyDB Agent</title><style>
% include('common_css.tpl')

.container { max-width: 680px; margin: 60px auto; padding: 0 20px; }
h1 { font-size: 26px; font-weight: 700; margin-bottom: 6px; }
.subtitle { color: #718096; margin-bottom: 32px; font-size: 14px; }
.card { background: #1a202c; border: 1px solid #2d3748; border-radius: 10px; padding: 24px; margin-bottom: 20px; }
.card h2 { font-size: 13px; font-weight: 700; margin-bottom: 16px; color: #718096; text-transform: uppercase; letter-spacing: .07em; }
.new-form { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
input[type=text], input[type=password], select { background: #0f1117; border: 1px solid #4a5568; border-radius: 6px; color: #e2e8f0; padding: 8px 12px; font-size: 14px; width: 260px; }
input[type=text]:focus, input[type=password]:focus, select:focus { outline: none; border-color: #3182ce; }
.hint { color: #4a5568; font-size: 12px; margin-top: 10px; }
.user-grid { display: flex; flex-wrap: wrap; gap: 10px; }
.user-btn { background: #2d3748; border: 1px solid #4a5568; border-radius: 8px; padding: 12px 20px; cursor: pointer; font-size: 14px; color: #e2e8f0; font-weight: 600; transition: border-color .15s, background .15s; }
.user-btn:hover { border-color: #63b3ed; background: #1e3a5f; }
.empty { color: #4a5568; font-style: italic; font-size: 14px; }
.banner-ok { background: #22543d; border: 1px solid #276749; color: #9ae6b4; padding: 10px 16px; border-radius: 6px; font-size: 13px; margin-bottom: 20px; }
.banner-err { background: #63171b; border: 1px solid #9b2c2c; color: #feb2b2; padding: 10px 16px; border-radius: 6px; font-size: 13px; margin-bottom: 20px; }
</style></head><body>
<div class='container'>
  <h1>DragonflyDB Conversational Agent</h1>
  <p class='subtitle'>Multi-user &middot; Per-user memory isolation &middot; Semantic cache + long-term vector store</p>

  % if pw == 'ok':
  <div class='banner-ok'>Password updated.</div>
  % elif pw == 'err':
  <div class='banner-err'>Password change failed &mdash; check the user ID and current password.</div>
  % end

  <div class='card'>
    <h2>Select or Create User</h2>
    <form method='POST' action='/user/new' class='new-form'>
      <input type='text' name='user_id' placeholder='Enter user ID…' required autocomplete='off' pattern='[\w\-]{1,64}'>
      <input type='password' name='password' placeholder='Password (new accounts only)' autocomplete='new-password'>
      <select name='role'>
        <option value='user'>Role: user</option>
        <option value='librarian'>Role: librarian</option>
      </select>
      <button type='submit' class='btn-primary'>Continue &rarr;</button>
    </form>
    <p class='hint'>Alphanumeric, hyphens and underscores only. To resume an existing ID, its password/role fields
    above are ignored -- you'll be prompted for the password separately. New IDs need a password here; role only
    applies the first time an ID is created.</p>
  </div>

  % if users:
  <div class='card'>
    <h2>Existing Users</h2>
    <div class='user-grid'>
      % for uid in users:
      <form method='POST' action='/user/new'>
        <input type='hidden' name='user_id' value='{{uid}}'>
        <button type='submit' class='user-btn'>{{uid}}</button>
      </form>
      % end
    </div>
  </div>
  % end

  <div class='card'>
    <h2>Change Password</h2>
    <form method='POST' action='/user/password/change' class='new-form'>
      <input type='text' name='user_id' placeholder='User ID' required autocomplete='off'>
      <input type='password' name='current_password' placeholder='Current password' required autocomplete='current-password'>
      <input type='password' name='new_password' placeholder='New password' required autocomplete='new-password'>
      <button type='submit' class='btn-secondary'>Update Password</button>
    </form>
  </div>

  <div class='card' style='border-color:#276749'>
    <h2 style='color:#68d391'>Analytics</h2>
    <a href='/topk' style='display:inline-block;background:#276749;color:#9ae6b4;padding:9px 18px;border-radius:6px;font-weight:600;font-size:14px;text-decoration:none'>&#9642; Token Usage Rankings &rarr;</a>
    <p class='hint' style='margin-top:10px'>Top-100 token consumers by session and user &mdash; across all time scopes</p>
  </div>
</div>
</body></html>
