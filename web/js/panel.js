// 控制面板：账户概览、配额、Stremio 接入、密码。
// 全部动态数据 textContent 渲染（防 XSS）。
(function () {
  var meData = null;

  function badge(text, cls) {
    var s = el('span', 'badge' + (cls ? ' ' + cls : ''));
    s.textContent = text;
    return s;
  }

  // 配额小卡片（仿 admin API 统计卡风格）
  var QUOTA_LABEL = {
    play:     { label: '播放', desc: 'Stremio 在线播放' },
    stremio_search: { label: 'Stremio 搜索', desc: '目录搜索' },
  };

  function _quotaCard(qk, q) {
    var label = QUOTA_LABEL[qk] || { label: qk, desc: '' };
    var card = el('div');
    card.style.cssText = 'flex:1;min-width:160px;padding:12px 14px;'
      + 'border:1px solid var(--border,rgba(255,255,255,.1));'
      + 'border-radius:10px;background:rgba(255,255,255,.03);';

    var h4 = el('div');
    h4.style.cssText = 'font-size:.78rem;opacity:.6;margin-bottom:4px';
    h4.textContent = label.label + ' · ' + label.desc;
    card.appendChild(h4);

    var big = el('div');
    big.style.cssText = 'font-size:1.6rem;font-weight:600';
    big.textContent = (q && q.total) || 0;
    card.appendChild(big);

    var sub = el('div');
    sub.style.cssText = 'font-size:.78rem;opacity:.7;margin-top:4px';
    if (!q) {
      sub.textContent = '加载失败';
    } else if (q.limit == null) {
      sub.textContent = '今日 ' + q.used + ' 次';
    } else {
      var limitTxt = q.unlimited ? '∞' : q.limit;
      sub.textContent = '今日 ' + q.used + ' / ' + limitTxt + ' 次';
    }
    card.appendChild(sub);
    return card;
  }

  function renderAccount() {
    document.getElementById('acc-email').textContent = meData.email;
    var roleEl = document.getElementById('acc-role');
    roleEl.textContent = meData.role === 'admin' ? '管理员' : '用户';
    roleEl.className = 'badge' + (meData.role === 'admin' ? ' ok' : '');
    roleEl.hidden = false;
    // 管理员用户在 top bar 显示「管理」入口
    document.getElementById('btn-admin').hidden = (meData.role !== 'admin');
    var tierEl = document.getElementById('acc-tier');
    tierEl.textContent = meData.tier === 'pro' ? 'Pro' : 'Lite';
    tierEl.className = 'badge' + (meData.tier === 'pro' ? ' ok' : ' warn');
    tierEl.hidden = false;
    // 配额小卡片区
    var box = document.getElementById('quota-summary');
    box.textContent = '';
    var q = meData.quota || {};
    box.appendChild(_quotaCard('play', q.play));
    box.appendChild(_quotaCard('stremio_search', q.stremio_search));
  }

  function renderAddon() {
    document.getElementById('addon-url').value = meData.addon_url || '';
  }

  function loadMe() {
    return me().then(function (data) {
      meData = data;
      renderAccount();
      renderAddon();
      return data;
    }).catch(function (e) {
      // 401 已由 api() 跳登录；其余错误行内提示
      showMsg(e.message, false);
      throw e;
    });
  }

  // ---- Stremio 接入 ----
  // 剪贴板写入：clipboard API 仅在 HTTPS 可用，HTTP 环境回退 execCommand
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext)
      return navigator.clipboard.writeText(text);
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { /* 忽略 */ }
    document.body.removeChild(ta);
    return ok ? Promise.resolve()
              : Promise.reject(new Error('浏览器拒绝了剪贴板访问'));
  }

  document.getElementById('addon-copy').addEventListener('click', function () {
    var url = document.getElementById('addon-url').value;
    if (!url) return;
    copyText(url)
      .then(function () { showMsg('已复制到剪贴板', true); })
      .catch(function () {
        // 复制彻底不可用时的兜底：选中内容让用户手动 Ctrl+C
        var input = document.getElementById('addon-url');
        input.select();
        showMsg('已选中内容，请按 Ctrl+C 复制', true);
      });
  });

  document.getElementById('addon-rotate').addEventListener('click', function () {
    if (!confirm('确定重置 Add-on 地址？旧地址将立即失效。')) return;
    api('/api/me/token/rotate', { method: 'POST' })
      .then(function () { showMsg('Add-on 地址已重置', true); return loadMe(); })
      .catch(function (e) { showMsg(e.message, false); });
  });

  // ---- 修改密码 ----
  document.getElementById('form-pass').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var oldv = document.getElementById('pw-old').value;
    var newv = document.getElementById('pw-new').value;
    if (newv.length < 8) { showMsg('新密码至少 8 位', false); return; }
    api('/api/me/password', { method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ old_password: oldv, new_password: newv }) })
      .then(function (r) {
        document.getElementById('pw-old').value = '';
        document.getElementById('pw-new').value = '';
        showMsg(r.message, true);
      })
      .catch(function (e) { showMsg(e.message, false); });
  });

  // ---- 登出 ----
  document.getElementById('btn-logout').addEventListener('click', logout);

  loadMe().catch(function () {});
})();
