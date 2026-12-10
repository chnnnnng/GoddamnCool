// 管理后台：用户管理（建号/级别/禁用/重置密码/删除）与运行时配置。
// 非管理员访问自动跳回控制面板；全部动态数据 textContent 渲染（防 XSS）。
(function () {
  // 权限门卫：非管理员直接离开
  me().then(function (data) {
    if (data.role !== 'admin') location.href = '/panel';
  }).catch(function () {});

  document.getElementById('btn-logout').addEventListener('click', logout);

  // ---- 用户表格（仅邮箱/角色/级别 + 详情入口；完整信息在弹窗中） ----

  var allUsers = [];  // 缓存全量用户，搜索框做前端过滤

  function opBtn(text, fn, cls) {
    var b = el('button', cls || 'sec', text);
    b.type = 'button';
    b.addEventListener('click', fn);
    return b;
  }

  function act(userId, body, okMsg) {
    return api('/api/admin/users/' + userId, { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) })
      .then(function () { showMsg(okMsg, true); loadUsers(); loadAbuse(); })
      .catch(function (e) { showMsg(e.message, false); });
  }

  function banText(u) {
    if (!u.banned_until || u.banned_until * 1000 <= Date.now()) return '';
    return (u.ban_level === 1 ? '限制至 ' : '封禁至 ')
      + new Date(u.banned_until * 1000).toLocaleString();
  }

  function banLevelText(level) {
    if (level === 1) return '一级 · 短冷却';
    if (level === 2) return '二级 · 封禁';
    if (level === 3) return '三级 · 累犯重罚';
    return '';
  }

  function renderUsers(users) {
    var tbody = document.getElementById('user-rows');
    tbody.textContent = '';
    if (!users.length) {
      var tr0 = el('tr');
      var td0 = el('td', 'meta', '无匹配用户');
      td0.colSpan = 5;
      tr0.appendChild(td0);
      tbody.appendChild(tr0);
      return;
    }
    users.forEach(function (u) {
      var tr = el('tr');
      var banned = banText(u);
      if (u.disabled || banned) tr.style.opacity = '.5';
      tr.appendChild(el('td', null, u.email));
      tr.appendChild(el('td', null, u.role === 'admin' ? '管理员' : '用户'));
      tr.appendChild(el('td', null, u.tier === 'pro' ? 'Pro' : 'Lite'));
      tr.appendChild(el('td', banned ? 'bad' : null,
        u.disabled ? '已禁用' : (banned || '正常')));
      var ops = el('td', 'wrap');
      ops.appendChild(opBtn('详情', function () { openUserModal(u); }));
      tr.appendChild(ops);
      tbody.appendChild(tr);
    });
  }

  // 用户详情弹窗：完整信息 + 全部操作（表格行与搜索结果共用）
  function openUserModal(u) {
    document.getElementById('um-email').textContent = u.email;
    var kv = document.getElementById('um-kv');
    kv.textContent = '';
    function kvRow(k, v) {
      kv.appendChild(el('dt', null, k));
      kv.appendChild(el('dd', null, v));
    }
    kvRow('角色', u.role === 'admin' ? '管理员' : '用户');
    kvRow('级别', u.tier === 'pro' ? 'Pro' : 'Lite');
    var banned = banText(u);
    kvRow('状态', u.disabled ? '已禁用' : (banned || '正常'));
    if (banned) {
      kvRow('处罚等级', banLevelText(u.ban_level));
      kvRow('原因', u.ban_reason || '');
      kvRow('窗口内违规', String(u.strike_count || 0) + ' 次');
      kvRow('累计触发', String(u.ban_count || 0) + ' 次');
    }
    kvRow('今日播放', String(u.play_used));
    kvRow('今日 Stremio 搜索', String(u.stremio_search_used));
    kvRow('注册时间', u.created_at || '');

    var ops = document.getElementById('um-ops');
    ops.textContent = '';
    ops.appendChild(opBtn(u.tier === 'pro' ? '降 Lite' : '升 Pro',
      function () { return act(u.id, { tier: u.tier === 'pro' ? 'lite' : 'pro' },
        '已更新级别'); }));
    ops.appendChild(opBtn(u.role === 'admin' ? '撤管理员' : '设管理员',
      function () { return act(u.id, { role: u.role === 'admin' ? 'user' : 'admin' },
        '已更新角色'); }));
    ops.appendChild(opBtn(u.disabled ? '启用' : '禁用',
      function () { return act(u.id, { disabled: !u.disabled },
        u.disabled ? '已启用' : '已禁用（会话已清除）'); }));
    if (banned) {
      ops.appendChild(opBtn('解除处罚',
        function () { return act(u.id, { unban: true }, '已解除处罚并重置分级'); }));
    }
    ops.appendChild(opBtn('重置密码', function () {
      var pw = prompt('输入新密码（至少 8 位）');
      if (pw === null) return;
      if (pw.length < 8) { showMsg('密码至少 8 位', false); return; }
      return act(u.id, { password: pw }, '密码已重置');
    }));
    ops.appendChild(opBtn('删除', function () {
      if (!confirm('确定删除用户 ' + u.email + '？其会话与用量记录将被清除。')) return;
      api('/api/admin/users/' + u.id, { method: 'DELETE' })
        .then(function () { showMsg('已删除', true); loadUsers(); })
        .catch(function (e) { showMsg(e.message, false); });
    }, 'danger'));
    document.getElementById('u-modal').classList.add('show');
  }

  function closeUserModal() {
    document.getElementById('u-modal').classList.remove('show');
  }
  document.getElementById('u-modal-close').addEventListener('click', closeUserModal);
  document.getElementById('u-modal').addEventListener('click', function (ev) {
    if (ev.target === this) closeUserModal();  // 点遮罩关闭
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape') closeUserModal();
  });

  // 用户搜索：按邮箱子串过滤（前端过滤缓存列表）
  document.getElementById('u-search').addEventListener('input', function () {
    var kw = this.value.trim().toLowerCase();
    renderUsers(!kw ? allUsers
      : allUsers.filter(function (u) {
          return u.email.toLowerCase().indexOf(kw) >= 0; }));
  });

  function loadUsers() {
    api('/api/admin/users')
      .then(function (r) {
        allUsers = r.users || [];
        var kw = document.getElementById('u-search').value.trim().toLowerCase();
        renderUsers(!kw ? allUsers
          : allUsers.filter(function (u) {
              return u.email.toLowerCase().indexOf(kw) >= 0; }));
      })
      .catch(function (e) { showMsg(e.message, false); });
  }

  // ---- 新建用户 ----
  document.getElementById('form-newuser').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var email = document.getElementById('nu-email').value.trim();
    var pass = document.getElementById('nu-pass').value;
    var tier = document.getElementById('nu-tier').value;
    var role = document.getElementById('nu-role').value;
    api('/api/admin/users', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email: email, password: pass, tier: tier, role: role }) })
      .then(function () {
        showMsg('用户已创建', true);
        document.getElementById('nu-email').value = '';
        document.getElementById('nu-pass').value = '';
        loadUsers();
      })
      .catch(function (e) { showMsg(e.message, false); });
  });

  // ---- 运行时配置 ----

  function configInput(item) {
    var t = item.type || (typeof item.value === 'boolean' ? 'bool' : (typeof item.value === 'number' ? 'number' : 'str'));
    if (t === 'bool' || typeof item.value === 'boolean') {
      var wrap = document.createElement('label');
      wrap.style.display = 'flex';
      wrap.style.alignItems = 'center';
      wrap.style.gap = '8px';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.id = 'cfg-' + item.key;
      cb.checked = !!item.value;
      cb.style.width = 'auto';
      wrap.appendChild(cb);
      var txt = document.createElement('span');
      txt.className = 'meta';
      txt.textContent = item.value ? '已开启' : '已关闭';
      cb.addEventListener('change', function(){ txt.textContent = cb.checked ? '已开启' : '已关闭'; });
      wrap.appendChild(txt);
      wrap._cfgType = 'bool';
      return wrap;
    }
    var input = document.createElement('input');
    input.id = 'cfg-' + item.key;
    input.value = item.value === null || item.value === undefined ? '' : String(item.value);
    if (t === 'int' || t === 'float' || typeof item.value === 'number') input.type = 'number';
    if (t === 'int') input.step = '1';
    else input.step = 'any';
    input._cfgType = t;
    return input;
  }

  function renderConfig(items) {
    var box = document.getElementById('config-rows');
    box.textContent = '';
    items.forEach(function (item) {
      var lab = el('label');
      lab.textContent = item.key + (item.meta ? '（' + item.meta + '）' : '');
      lab.htmlFor = 'cfg-' + item.key;
      box.appendChild(lab);
      box.appendChild(configInput(item));
    });
  }

  function loadConfig() {
    api('/api/admin/config')
      .then(function (r) { renderConfig(r.config || []); })
      .catch(function (e) { showMsg(e.message, false); });
  }

  document.getElementById('cfg-save').addEventListener('click', function () {
    var updates = {};
    document.querySelectorAll('#config-rows [id^="cfg-"]').forEach(function (input) {
      var key = input.id.slice(4);
      if (input.type === 'checkbox') {
        updates[key] = !!input.checked;
        return;
      }
      var raw = input.value.trim();
      var t = input._cfgType || (input.type === 'number' ? 'number' : 'str');
      if (t === 'int') updates[key] = raw === '' ? 0 : parseInt(raw, 10);
      else if (t === 'float' || (t === 'number')) updates[key] = raw === '' ? 0 : Number(raw);
      else updates[key] = raw;
    });
    api('/api/admin/config', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(updates) })
      .then(function () { showMsg('配置已保存并生效', true); loadConfig(); })
      .catch(function (e) { showMsg(e.message, false); });
  });

  // ---- 缓存管理 ----

  function renderCacheInfo(data) {
    var c = data.caches || {};
    var lines = [];
    if (!Object.keys(c).length) {
      lines.push('（无缓存）');
    } else {
      Object.keys(c).forEach(function (k) {
        lines.push(k + '：' + c[k] + ' 条');
      });
    }
    document.getElementById('cache-info').textContent = lines.join('  ·  ');
  }

  function loadCache() {
    api('/api/admin/cache-info').then(renderCacheInfo).catch(function () {});
  }

  function clearCache(prefix, label) {
    api('/api/admin/cache-clear', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ prefix: prefix }),
    }).then(function (data) {
      alert(label + '：已清理 ' + data.removed + ' 条');
      loadCache();
    }).catch(function (e) { alert('清理失败：' + (e.message || e)); });
  }

  document.getElementById('cache-clear-all').addEventListener('click', function () {
    if (!confirm('确定清理**所有**缓存？\n（直链与目录缓存全部清空）')) return;
    clearCache(null, '全部缓存');
  });
  document.getElementById('cache-clear-drpys').addEventListener('click', function () {
    clearCache('drpys', '直链缓存');
  });
  document.getElementById('cache-clear-catalog').addEventListener('click', function () {
    clearCache('catalog', '目录缓存');
  });

  // ---- API 调用统计 ----

  var KIND_LABEL = {
    drpys: { label: 'drpys', desc: '在线直链取链' },
    tmdb:  { label: 'TMDB',  desc: '元数据查询' },
  };

  function renderStats(data) {
    var sumBox = document.getElementById('stats-summary');
    sumBox.textContent = '';

    // 总数徽标
    document.getElementById('stats-total').textContent =
      '累计 ' + (data.total || 0) + ' 次';

    var kinds = ['drpys', 'tmdb'];
    kinds.forEach(function (k) {
      var s = (data.summary || {})[k] || { total: 0, ok: 0, fail: 0, avg_ms: 0, max_ms: 0 };
      var rate = s.total ? Math.round((s.ok / s.total) * 100) : 0;
      var label = KIND_LABEL[k] || { label: k, desc: '' };

      var card = document.createElement('div');
      card.style.cssText = 'flex:1;min-width:180px;padding:12px 14px;border:1px solid var(--border,rgba(255,255,255,.1));border-radius:10px;background:rgba(255,255,255,.03);';

      var h4 = document.createElement('div');
      h4.style.cssText = 'font-size:.78rem;opacity:.6;margin-bottom:4px';
      h4.textContent = label.label + ' · ' + label.desc;
      card.appendChild(h4);

      var big = document.createElement('div');
      big.style.cssText = 'font-size:1.6rem;font-weight:600';
      big.textContent = s.total;
      card.appendChild(big);

      var sub = document.createElement('div');
      sub.style.cssText = 'font-size:.78rem;opacity:.7;margin-top:4px';
      sub.textContent = '成功率 ' + rate + '%  ·  平均 ' + s.avg_ms + 'ms  ·  失败 ' + s.fail;
      card.appendChild(sub);

      sumBox.appendChild(card);
    });

    // 最近 30 条
    var tbody = document.getElementById('stats-recent');
    tbody.textContent = '';
    var recent = data.recent || [];
    if (!recent.length) {
      var tr0 = document.createElement('tr');
      var td0 = document.createElement('td');
      td0.colSpan = 7;
      td0.className = 'meta';
      td0.textContent = '暂无调用记录';
      tr0.appendChild(td0);
      tbody.appendChild(tr0);
    } else {
      recent.forEach(function (r) {
        var tr = document.createElement('tr');
        tr.appendChild(el('td', 'meta', r.created_at || ''));
        tr.appendChild(el('td', null, (KIND_LABEL[r.kind] || {}).label || r.kind || ''));
        tr.appendChild(el('td', null, r.endpoint || ''));
        tr.appendChild(el('td', null, String(r.duration_ms || 0)));
        tr.appendChild(el('td', r.success ? '' : 'bad', r.success ? '成功' : '失败'));
        var metaText = '';
        try { metaText = typeof r.meta === 'string' ? r.meta : JSON.stringify(r.meta || {}); }
        catch (e) { metaText = ''; }
        if (r.error) metaText += (metaText ? ' · ' : '') + 'err: ' + r.error;
        tr.appendChild(el('td', 'td-meta', metaText.slice(0, 120)));
        // 完整请求/响应查看按钮
        var tdAct = document.createElement('td');
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.textContent = '查看';
        btn.style.padding = '2px 8px';
        btn.addEventListener('click', function () { openCallDetail(r); });
        tdAct.appendChild(btn);
        tr.appendChild(tdAct);
        tbody.appendChild(tr);
      });
    }
  }

  function openCallDetail(r) {
    var metaStr = '';
    try {
      var parsed = typeof r.meta === 'string' ? JSON.parse(r.meta || '{}') : (r.meta || {});
      metaStr = JSON.stringify(parsed, null, 2);
    } catch (e) {
      metaStr = String(r.meta || '');
    }
    var body = [
      'kind:       ' + r.kind,
      'endpoint:   ' + (r.endpoint || ''),
      'duration_ms:' + (r.duration_ms || 0),
      'success:    ' + (r.success ? 'true' : 'false'),
      'error:      ' + (r.error || ''),
      'created_at: ' + (r.created_at || ''),
      '',
      '---- meta (request / response) ----',
      metaStr || '(空)',
    ].join('\n');
    var w = window.open('', '_blank', 'width=720,height=800');
    if (!w) { alert('请允许弹窗'); return; }
    w.document.open();
    w.document.write(
      '<html><head><meta charset="utf-8">' +
      '<title>API 调用详情 — ' + (r.endpoint || r.kind || '') + '</title>' +
      '<style>' +
      'body{font-family:ui-monospace,Menlo,Consolas,monospace;background:#111;color:#eee;margin:0;padding:16px;}' +
      'pre{white-space:pre-wrap;word-break:break-word;margin:0;font-size:13px;line-height:1.5;}' +
      'h2{font-family:system-ui,-apple-system,sans-serif;font-size:14px;margin:0 0 12px;color:#bbb;font-weight:500;}' +
      '</style></head><body>' +
      '<h2>API 调用详情 · ' + (r.kind || '') + ' / ' + (r.endpoint || '') + ' · ' + (r.created_at || '') + '</h2>' +
      '<pre>' + body + '</pre>' +
      '</body></html>');
    w.document.close();
    w.focus();
  }

  function loadStats() {
    api('/api/admin/api-stats')
      .then(renderStats)
      .catch(function (e) {
        document.getElementById('stats-total').textContent = '加载失败';
      });
  }

  // ---- 反滥用记录 ----

  var ABUSE_LABEL = {
    rate: '请求过频',
    heavy: '取流/搜索过频',
    ip: '多地网络',
    combo: '疑似账号共享',
  };

  function loadAbuse() {
    var tbody = document.getElementById('abuse-rows');
    api('/api/admin/abuse-events')
      .then(function (r) {
        var events = r.events || [];
        tbody.textContent = '';
        if (!events.length) {
          var tr0 = el('tr');
          var td0 = el('td', 'meta', '暂无触发记录');
          td0.colSpan = 5;
          tr0.appendChild(td0);
          tbody.appendChild(tr0);
          return;
        }
        events.forEach(function (e) {
          var tr = el('tr');
          tr.appendChild(el('td', 'meta', e.created_at || ''));
          tr.appendChild(el('td', null, e.email || e.user_id || ''));
          tr.appendChild(el('td', 'bad', ABUSE_LABEL[e.kind] || e.kind || ''));
          tr.appendChild(el('td', null, e.detail || ''));
          tr.appendChild(el('td', 'meta', e.ip || ''));
          tbody.appendChild(tr);
        });
      })
      .catch(function () {
        tbody.textContent = '';
        var tr0 = el('tr');
        var td0 = el('td', 'meta', '加载失败');
        td0.colSpan = 5;
        tr0.appendChild(td0);
        tbody.appendChild(tr0);
      });
  }

  loadUsers();
  loadConfig();
  loadCache();
  loadStats();
  loadAbuse();
})();
