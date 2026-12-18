/* ==========================================================================
   Ad Intelligence — shared UI behaviour
   Dependency-free: sidebar, drawer, dialogs, toasts, SVG charts, library,
   harvest polling, verification actions, history and settings.
   ========================================================================== */
(function () {
  'use strict';

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }
  function num(value) {
    var n = Number(value || 0);
    return n.toLocaleString();
  }
  function fmtDate(value) {
    var text = String(value || '').replace('T', ' ');
    return text.replace(/:\d{2}$/, '') || '—';
  }
  function timeAgo(value) {
    if (!value) return '—';
    var then = new Date(String(value).replace(' ', 'T')).getTime();
    if (!then || isNaN(then)) return String(value);
    var diff = Math.max(0, Date.now() - then) / 1000;
    if (diff < 60) return 'just now';
    if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    return Math.floor(diff / 86400) + 'd ago';
  }
  function debounce(fn, wait) {
    var timer;
    return function () {
      var args = arguments, self = this;
      clearTimeout(timer);
      timer = setTimeout(function () { fn.apply(self, args); }, wait || 300);
    };
  }

  /* ---------------------------------------------------------------- toasts */
  var ICONS = { ok: 'ic-check', bad: 'ic-alert', warn: 'ic-alert', info: 'ic-sparkle' };
  function toast(message, tone, timeout) {
    var stack = $('#toastStack');
    if (!stack) return;
    var el = document.createElement('div');
    el.className = 'toast toast-' + (tone || 'info');
    el.setAttribute('role', tone === 'bad' ? 'alert' : 'status');
    el.innerHTML = '<svg class="ic" aria-hidden="true"><use href="#' + (ICONS[tone] || ICONS.info) + '"/></svg><span>' + esc(message) + '</span>';
    stack.appendChild(el);
    setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, timeout || 5200);
  }

  /* ---------------------------------------------------------------- fetch */
  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    if (meta && meta.content) return meta.content;
    var match = document.cookie.match(/(?:^|; )csrf_token=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : '';
  }

  function api(url, options) {
    var opts = options || {};
    var config = { method: opts.method || 'GET', headers: {}, cache: 'no-store' };
    var token = csrfToken();
    if (token) config.headers['X-CSRF-Token'] = token;
    if (opts.body) {
      config.headers['Content-Type'] = 'application/json';
      config.body = JSON.stringify(opts.body);
    }
    return fetch(url, config).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok || data.ok === false) {
          var message = data.error || ('Request failed (' + response.status + ')');
          throw new Error(message);
        }
        return data;
      });
    });
  }

  /* ---------------------------------------------------------------- copy */
  function copyText(text) {
    if (!text) return;
    var done = function () { toast('Copied to clipboard.', 'ok', 2600); };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done).catch(fallback);
    } else { fallback(); }
    function fallback() {
      var area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      try { document.execCommand('copy'); done(); } catch (e) { toast('Copy failed. Select the text manually.', 'bad'); }
      document.body.removeChild(area);
    }
  }

  document.addEventListener('click', function (event) {
    var target = event.target.closest('[data-copy]');
    if (!target) return;
    event.preventDefault();
    copyText(target.getAttribute('data-copy'));
  });

  /* ---------------------------------------------------------------- dialogs */
  var pendingConfirm = null;
  function confirmDialog(title, body, label) {
    var scrim = $('#confirmScrim'), modal = $('#confirmModal');
    if (!scrim || !modal) return Promise.resolve(false);
    $('#confirmTitle').textContent = title || 'Are you sure?';
    $('#confirmBody').textContent = body || '';
    $('#confirmYes').textContent = label || 'Confirm';
    scrim.hidden = false; modal.hidden = false;
    document.body.classList.add('no-scroll');
    $('#confirmYes').focus();
    return new Promise(function (resolve) {
      pendingConfirm = function (value) {
        scrim.hidden = true; modal.hidden = true;
        document.body.classList.remove('no-scroll');
        pendingConfirm = null;
        resolve(value);
      };
    });
  }
  $('#confirmYes') && $('#confirmYes').addEventListener('click', function () { pendingConfirm && pendingConfirm(true); });
  $('#confirmNo') && $('#confirmNo').addEventListener('click', function () { pendingConfirm && pendingConfirm(false); });
  $('#confirmScrim') && $('#confirmScrim').addEventListener('click', function () { pendingConfirm && pendingConfirm(false); });

  /* ---------------------------------------------------------------- job modal */
  var jobPoll = 0;
  function closeJobModal() {
    jobPoll += 1;
    var modal = $('#jobModal'); if (!modal) return;
    modal.hidden = true;
    if ($('#jobScrim')) $('#jobScrim').hidden = true;
    document.body.classList.remove('no-scroll');
    modal.setAttribute('data-closed', '1');
  }
  function reportActions(job) {
    var exec = job.execution_id || '';
    if (!exec) return '';
    var links = job.report_links || {};
    var view = links.view || ('/reports/' + encodeURIComponent(exec));
    var html = links.html || ('/api/reports/' + encodeURIComponent(exec) + '/export?format=html');
    var csv = links.csv || ('/api/reports/' + encodeURIComponent(exec) + '/export?format=csv');
    var json = links.json || ('/api/reports/' + encodeURIComponent(exec) + '/export?format=json');
    return '<div class="job-report-cta">' +
      '<div class="job-report-head"><span class="section-kicker">Report ready</span>' +
      '<span class="mono muted-sm">' + esc(exec) + '</span></div>' +
      '<a class="btn btn-primary" href="' + esc(view) + '">View Report ↗</a>' +
      '<div class="job-report-actions">' +
      '<a class="btn btn-secondary btn-small" href="' + esc(html) + '">Download HTML</a>' +
      '<a class="btn btn-ghost btn-small" href="' + esc(csv) + '">CSV</a>' +
      '<a class="btn btn-ghost btn-small" href="' + esc(json) + '">JSON</a>' +
      '</div></div>';
  }

  function stage2Block(job) {
    var stage = job.stage2 || {};
    if (!stage.status || stage.status === 'not_started') return '';
    var tone = stage.status === 'completed' ? 'ok' : stage.status === 'failed' ? 'bad' : 'warn';
          var text = stage.label || 'Meta verification';
    return '<div class="stage2-pill is-' + tone + '">' +
      '<span class="stage2-dot" aria-hidden="true"></span>' +
      '<span class="stage2-text">' + esc(text) + '</span></div>';
  }

  function renderJob(job) {
    var kindLabel = job.kind === 'harvest' ? 'Ad search' :
      job.kind === 'discovery' ? 'Ad search' : 'Meta verification';
    var rows = [
      ['Search', kindLabel], ['Status', statusLabel(job.status)],
      ['Started', fmtDate(job.started)], ['Finished', fmtDate(job.ended)],
      ['Ads found', num(job.new_ads + job.existing_ads)],
      ['Verified on Meta', num(job.records_verified)]
    ];
    var grid = rows.map(function (row) {
      return '<div><span>' + esc(row[0]) + '</span><b>' + esc(String(row[1] || '—')) + '</b></div>';
    }).join('');
    return reportActions(job) + stage2Block(job) +
      '<div class="job-detail-grid">' + grid + '</div>' +
      (job.message ? '<p class="muted-sm">' + esc(job.message) + '</p>' : '');
  }
  function statusLabel(status) {
    return { completed: 'Finished', finished: 'Finished', running: 'Running', queued: 'Queued',
      failed: 'Failed', cancelled: 'Stopped' }[status] || status || '—';
  }
  function openJob(jobId) {
    var modal = $('#jobModal'), scrim = $('#jobScrim'), body = $('#jobModalBody');
    if (!modal || !body) return;
    $('#jobModalTitle').textContent = jobId;
    body.innerHTML = '<p class="muted-sm">Loading job…</p>';
    modal.hidden = false; scrim.hidden = false;
    document.body.classList.add('no-scroll');
    var token = ++jobPoll;
    function load() {
      if (token !== jobPoll) return;
      api('/api/research/jobs/' + encodeURIComponent(jobId)).then(function (data) {
        var job = data.job || {};
        body.innerHTML = renderJob(job);
        var stage = job.stage2 || {};
        if (job.status === 'running' || job.status === 'queued' || stage.running) {
          setTimeout(load, 2500);
        }
      }).catch(function (error) {
        body.innerHTML = '<p class="form-error" style="display:block">' + esc(error.message) + '</p>';
      });
    }
    load();
  }
  $('#jobModalClose') && $('#jobModalClose').addEventListener('click', closeJobModal);
  $('#jobScrim') && $('#jobScrim').addEventListener('click', closeJobModal);
  document.addEventListener('click', function (event) {
    var trigger = event.target.closest('[data-job]');
    if (trigger) { event.preventDefault(); openJob(trigger.getAttribute('data-job')); }
  });

  /* ---------------------------------------------------------------- shell */
  function initShell() {
    var body = document.body;
    var openSidebar = $('#openSidebar'), scrim = $('#sidebarScrim'), collapse = $('#collapseSidebar');

    function closeMobile() {
      body.classList.remove('sidebar-open');
      if (scrim) scrim.hidden = true;
      if (openSidebar) openSidebar.setAttribute('aria-expanded', 'false');
    }
    openSidebar && openSidebar.addEventListener('click', function () {
      var open = !body.classList.contains('sidebar-open');
      body.classList.toggle('sidebar-open', open);
      if (scrim) scrim.hidden = !open;
      openSidebar.setAttribute('aria-expanded', String(open));
    });
    scrim && scrim.addEventListener('click', closeMobile);

    if (collapse) {
      var stored = null;
      try { stored = localStorage.getItem('adintel.sidebar'); } catch (e) { stored = null; }
      if (stored === 'collapsed') body.classList.add('sidebar-collapsed');
      collapse.setAttribute('aria-expanded', String(stored !== 'collapsed'));
      collapse.addEventListener('click', function () {
        var collapsed = body.classList.toggle('sidebar-collapsed');
        collapse.setAttribute('aria-expanded', String(!collapsed));
        try { localStorage.setItem('adintel.sidebar', collapsed ? 'collapsed' : 'open'); } catch (e) { /* ignore */ }
      });
    }

    /* quick harvest drawer */
    var drawer = $('#harvest-drawer'), drawerScrim = $('#drawerScrim');
    function openDrawer() {
      if (!drawer) return;
      drawer.hidden = false; drawerScrim.hidden = false;
      document.body.classList.add('no-scroll');
      setTimeout(function () { var q = $('#quickQuery'); if (q) q.focus(); }, 120);
    }
    function closeDrawer() {
      if (!drawer) return;
      drawer.hidden = true; drawerScrim.hidden = true;
      document.body.classList.remove('no-scroll');
    }
    $$('#openHarvest').forEach(function (btn) { btn.addEventListener('click', openDrawer); });
    ['#closeHarvest', '#quickCancel'].forEach(function (sel) { var el = $(sel); el && el.addEventListener('click', closeDrawer); });
    drawerScrim && drawerScrim.addEventListener('click', closeDrawer);

    var form = $('#quickHarvestForm');
    if (form) {
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        var errorBox = $('#quickError');
        errorBox.hidden = true;
        var payload = {
          query: $('#quickQuery').value.trim(),
          countries: $('#quickCountries').value.trim(),
          limit: Number($('#quickLimit').value || 60),
          page_ids: $('#quickPages') ? $('#quickPages').value.trim() : '',
          sources: ['meta']
        };
        api('/api/v1/intel/discovery', { method: 'POST', body: payload }).then(function (data) {
          toast('Discovery started. Candidates will wait for Meta verification.', 'ok');
          trackJob(data.job_id);
        }).catch(function (error) {
          errorBox.textContent = error.message;
          errorBox.hidden = false;
        });
      });
    }

    var quickTimer = null;
    function trackJob(jobId) {
      var panel = $('#quickProgress');
      if (!panel) return;
      panel.hidden = false;
      clearInterval(quickTimer);
      var lastLog = '';
      function poll() {
        api('/api/v1/intel/jobs/' + encodeURIComponent(jobId)).then(function (data) {
          var job = data.job;
          $('#quickPhase').textContent = (job.status === 'running' ? 'Discovering' : job.status) +
            (job.progress_current ? ' · ' + job.progress_current : '');
          $('#quickCount').textContent = num(job.new_ads + job.existing_ads);
          var total = Math.max(1, job.progress_total || job.records_queried || 1);
          var done = job.progress_done || job.progress_total || job.records_queried || 0;
          $('#quickFill').style.width = Math.min(100, Math.round((done / total) * 100)) + '%';
          var text = (job.logs || []).map(function (entry) { return entry.at + '  ' + entry.text; }).join('\n');
          if (text !== lastLog) {
            var log = $('#quickLog');
            if (log) {
              log.textContent = text || 'Waiting for Meta…';
              log.scrollTop = log.scrollHeight;
            }
            lastLog = text;
          }
          if (job.status !== 'running' && job.status !== 'queued') {
            clearInterval(quickTimer);
            toast(job.message || ('Discovery ' + job.status + '.'), job.status === 'completed' ? 'ok' : job.status === 'failed' ? 'bad' : 'warn', 8000);
          }
        }).catch(function () { clearInterval(quickTimer); });
      }
      poll();
      quickTimer = setInterval(poll, 1600);
    }
    var stop = $('#quickStop');
    stop && stop.addEventListener('click', function () {
      api('/api/v1/intel/jobs', { method: 'GET' }).catch(function () {});
      var running = document.body.getAttribute('data-running') === '1';
      if (!running) { /* the server still resolves the live job by id below */ }
      api('/api/v1/intel/jobs?limit=1&status=running').then(function (data) {
        var job = (data.jobs || [])[0];
        if (!job) { toast('No harvest is running.', 'warn'); return; }
        return api('/api/v1/intel/jobs/' + job.id + '/cancel', { method: 'POST' }).then(function () {
          toast('Stop requested.', 'warn');
        });
      }).catch(function (error) { toast(error.message, 'bad'); });
    });

    /* export menu */
    var exportToggle = $('#exportToggle'), exportMenu = $('#exportMenu');
    if (exportToggle && exportMenu) {
      exportToggle.addEventListener('click', function (event) {
        event.stopPropagation();
        var open = exportMenu.hidden;
        exportMenu.hidden = !open;
        exportToggle.setAttribute('aria-expanded', String(open));
      });
      document.addEventListener('click', function () { exportMenu.hidden = true; exportToggle.setAttribute('aria-expanded', 'false'); });
      exportMenu.addEventListener('click', function (event) { event.stopPropagation(); });
    }

    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        closeDrawer(); closeJobModal(); closeMobile();
        var menu = $('#exportMenu'); if (menu) menu.hidden = true;
        if (pendingConfirm) pendingConfirm(false);
      }
    });

    /* keep the source status honest */
    var status = $('#topStatus');
    if (status) {
      api('/api/v1/intel/health').then(function (data) {
        if (data.running) {
          status.classList.add('is-running');
          status.querySelector('span').textContent = 'Search running';
        }
      }).catch(function () {
        status.querySelector('span').textContent = 'Source status unknown';
      });
    }
  }

  /* ---------------------------------------------------------------- charts */
  function svgEl(attrs) {
    var el = document.createElementNS('http://www.w3.org/2000/svg', attrs.shift());
    for (var i = 0; i < attrs.length; i += 2) el.setAttribute(attrs[i], attrs[i + 1]);
    return el;
  }
  function niceMax(value) {
    if (value <= 4) return 4;
    var pow = Math.pow(10, Math.floor(Math.log10(value)));
    return Math.ceil(value / pow) * pow;
  }
  function emptyChart(host, message) {
    host.innerHTML = '<div class="chart-empty">' + esc(message) + '</div>';
  }

  function lineChart(host, series, labels) {
    var totals = series.reduce(function (sum, item) { return sum + item.values.reduce(function (a, b) { return a + b; }, 0); }, 0);
    if (!totals) { emptyChart(host, 'No activity recorded in this period yet.'); return; }
    var width = 720, height = 220, padL = 34, padR = 12, padT = 12, padB = 26;
    var max = niceMax(Math.max.apply(null, series.map(function (s) { return Math.max.apply(null, s.values); })));
    var svg = svgEl(['svg', 'viewBox', '0 0 ' + width + ' ' + height, 'role', 'presentation']);
    for (var g = 0; g <= 3; g++) {
      var y = padT + ((height - padT - padB) / 3) * g;
      svg.appendChild(svgEl(['line', 'x1', padL, 'x2', width - padR, 'y1', y, 'y2', y,
        'stroke', 'rgba(39,50,74,0.7)', 'stroke-width', '1']));
      var text = svgEl(['text', 'x', padL - 8, 'y', y + 4, 'text-anchor', 'end',
        'fill', '#64718a', 'font-size', '10', 'font-family', 'inherit']);
      text.textContent = String(Math.round(max - (max / 3) * g));
      svg.appendChild(text);
    }
    var stepX = (width - padL - padR) / Math.max(1, labels.length - 1);
    series.forEach(function (item) {
      var points = item.values.map(function (value, index) {
        return [padL + stepX * index, padT + (height - padT - padB) * (1 - value / max)];
      });
      if (item.fill && points.length) {
        var area = points.map(function (p, i) { return (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1); }).join(' ');
        area += ' L' + points[points.length - 1][0].toFixed(1) + ' ' + (height - padB) +
          ' L' + points[0][0].toFixed(1) + ' ' + (height - padB) + ' Z';
        svg.appendChild(svgEl(['path', 'd', area, 'fill', item.color, 'opacity', '0.1']));
      }
      var path = points.map(function (p, i) { return (i ? 'L' : 'M') + p[0].toFixed(1) + ' ' + p[1].toFixed(1); }).join(' ');
      svg.appendChild(svgEl(['path', 'd', path, 'fill', 'none', 'stroke', item.color,
        'stroke-width', '2', 'stroke-linejoin', 'round', 'stroke-linecap', 'round']));
      if (item.name === 'Collected' && points.length) {
        var last = points[points.length - 1];
        svg.appendChild(svgEl(['circle', 'cx', last[0], 'cy', last[1], 'r', '3.2', 'fill', item.color]));
      }
    });
    var labelEvery = Math.max(1, Math.ceil(labels.length / 6));
    labels.forEach(function (label, index) {
      if (index % labelEvery !== 0 && index !== labels.length - 1) return;
      var text = svgEl(['text', 'x', padL + stepX * index, 'y', height - 8, 'text-anchor', 'middle',
        'fill', '#64718a', 'font-size', '10', 'font-family', 'inherit']);
      text.textContent = label.slice(5);
      svg.appendChild(text);
    });
    host.innerHTML = '';
    host.appendChild(svg);
  }

  function hBars(host, items) {
    if (!items.length) { emptyChart(host, 'No country data stored yet.'); return; }
    var width = 720, rowH = 30, labelW = 74, valueW = 42;
    var height = items.length * rowH + 8;
    var max = Math.max.apply(null, items.map(function (item) { return item.count; })) || 1;
    var svg = svgEl(['svg', 'viewBox', '0 0 ' + width + ' ' + height]);
    items.forEach(function (item, index) {
      var y = index * rowH + 6;
      var label = svgEl(['text', 'x', 0, 'y', y + 14, 'fill', '#c3cddf', 'font-size', '11.5', 'font-family', 'inherit']);
      label.textContent = item.value || '—';
      svg.appendChild(label);
      svg.appendChild(svgEl(['rect', 'x', labelW, 'y', y + 4, 'width', width - labelW - valueW,
        'height', '13', 'rx', '4', 'fill', 'rgba(39,50,74,0.55)']));
      svg.appendChild(svgEl(['rect', 'x', labelW, 'y', y + 4, 'width', Math.max(3, (width - labelW - valueW) * item.count / max),
        'height', '13', 'rx', '4', 'fill', '#4d8dff']));
      var value = svgEl(['text', 'x', width, 'y', y + 15, 'text-anchor', 'end', 'fill', '#8f9db6',
        'font-size', '11', 'font-family', 'inherit']);
      value.textContent = num(item.count);
      svg.appendChild(value);
    });
    host.innerHTML = '';
    host.appendChild(svg);
  }

  function vBars(host, items) {
    if (!items.length) { emptyChart(host, 'No creative formats stored yet.'); return; }
    var width = 720, height = 200, padB = 30, padT = 16;
    var max = Math.max.apply(null, items.map(function (item) { return item.count; })) || 1;
    var slot = width / items.length;
    var barW = Math.min(68, slot * 0.52);
    var svg = svgEl(['svg', 'viewBox', '0 0 ' + width + ' ' + height]);
    var colors = ['#4d8dff', '#56c8ff', '#3ddc97', '#f2b64c', '#a78bfa'];
    items.forEach(function (item, index) {
      var h = (height - padT - padB) * (item.count / max);
      var x = slot * index + (slot - barW) / 2;
      svg.appendChild(svgEl(['rect', 'x', x, 'y', height - padB - h, 'width', barW, 'height', Math.max(3, h),
        'rx', '6', 'fill', colors[index % colors.length], 'opacity', '0.9']));
      var value = svgEl(['text', 'x', x + barW / 2, 'y', height - padB - h - 6, 'text-anchor', 'middle',
        'fill', '#e9eef8', 'font-size', '11.5', 'font-family', 'inherit']);
      value.textContent = num(item.count);
      svg.appendChild(value);
      var label = svgEl(['text', 'x', x + barW / 2, 'y', height - 10, 'text-anchor', 'middle',
        'fill', '#8f9db6', 'font-size', '10.5', 'font-family', 'inherit']);
      label.textContent = item.value;
      svg.appendChild(label);
    });
    host.innerHTML = '';
    host.appendChild(svg);
  }

  function donut(host, segments, total) {
    if (!total) { emptyChart(host, 'No verification results yet.'); return; }
    var colors = { 'DIRECT_META_VERIFIED': '#3ddc97', 'META_VERIFIED': '#3ddc97', 'ENDED': '#8f9db6',
      'PENDING': '#f2b64c', 'PROCESSING': '#f2b64c', 'NEEDS_RE_VERIFICATION': '#f2b64c',
      'MATCH_CANDIDATE': '#56c8ff', 'REVIEW_REQUIRED': '#a78bfa',
      'VERIFICATION_FAILED': '#f87171', 'SOURCE_UNAVAILABLE': '#f87171', 'RATE_LIMITED': '#f87171',
      'UNMATCHED': '#f87171', 'NOT_FOUND_IN_SOURCE': '#f87171' };
    var radius = 62, circumference = 2 * Math.PI * radius, offset = 0;
    var svg = svgEl(['svg', 'viewBox', '0 0 168 168', 'width', '168', 'height', '168']);
    svg.appendChild(svgEl(['circle', 'cx', '84', 'cy', '84', 'r', String(radius), 'fill', 'none',
      'stroke', 'rgba(39,50,74,0.6)', 'stroke-width', '16']));
    segments.forEach(function (item) {
      if (!item.count) return;
      var length = circumference * (item.count / total);
      var circle = svgEl(['circle', 'cx', '84', 'cy', '84', 'r', String(radius), 'fill', 'none',
        'stroke', colors[item.value] || '#4d8dff', 'stroke-width', '16',
        'stroke-dasharray', length + ' ' + (circumference - length),
        'stroke-dashoffset', String(-offset), 'transform', 'rotate(-90 84 84)']);
      svg.appendChild(circle);
      offset += length;
    });
    var big = svgEl(['text', 'x', '84', 'y', '80', 'text-anchor', 'middle', 'fill', '#e9eef8',
      'font-size', '26', 'font-weight', '680', 'font-family', 'inherit']);
    big.textContent = num(total);
    svg.appendChild(big);
    var caption = svgEl(['text', 'x', '84', 'y', '98', 'text-anchor', 'middle', 'fill', '#8f9db6',
      'font-size', '10.5', 'font-family', 'inherit']);
    caption.textContent = 'ads stored';
    svg.appendChild(caption);

    var legend = segments.filter(function (item) { return item.count > 0; }).map(function (item) {
      return '<div class="donut-item"><span class="swatch" style="background:' + (colors[item.value] || '#4d8dff') +
        '"></span><span>' + esc(item.label || item.value) + '</span><b>' + num(item.count) + '</b></div>';
    }).join('') || '<div class="donut-item"><span>No states</span><b>0</b></div>';

    host.innerHTML = '<div class="donut-holder">' + svg.outerHTML + '</div><div class="donut-legend">' + legend + '</div>';
  }

  /* ---------------------------------------------------------------- dashboard */
  var QUEUE_LABELS = { PENDING: 'Pending', PROCESSING: 'Processing', META_VERIFIED: 'Meta verified',
    MATCH_CANDIDATE: 'Match candidate', REVIEW_REQUIRED: 'Review required', UNMATCHED: 'Unmatched',
    SOURCE_UNAVAILABLE: 'Source unavailable', RATE_LIMITED: 'Rate limited',
    VERIFICATION_FAILED: 'Verification failed', NEEDS_RE_VERIFICATION: 'Needs re-verification' };

  function renderDashboard(data) {
    var discovery = data.discovery || {};
    var series = discovery.series || [];
    if ($('#chartDiscovery')) {
      lineChart($('#chartDiscovery'), [
        { name: 'Discovered', color: '#4d8dff', fill: true, values: series.map(function (p) { return p.discovered || 0; }) },
        { name: 'Meta verified', color: '#3ddc97', values: series.map(function (p) { return p.verified || 0; }) }
      ], series.map(function (p) { return p.date; }));
    }
    var segments = (discovery.status_counts || []).map(function (row) {
      return { value: row.value, label: row.label || QUEUE_LABELS[row.value] || row.value, count: row.count };
    });
    if ($('#chartQueue')) donut($('#chartQueue'), segments, discovery.total || 0);
    if ($('#chartSources')) hBars($('#chartSources'), (discovery.source_stats || []).map(function (row) {
      return { value: row.source, count: row.count };
    }));
    if ($('#chartCountries')) hBars($('#chartCountries'), discovery.countries || []);

    var set = function (sel, value) { var el = $(sel); if (el) el.textContent = value; };
    set('#kpiDiscovered', num(discovery.total || 0));
    set('#kpiVerified', num(discovery.verified || 0));
    set('#kpiPending', num((data.queue || {}).pending || 0));
    set('#kpiReview', num((data.queue || {}).review || 0));
    set('#kpiFailed', num((discovery.unmatched || 0) + (discovery.failed || 0)));
    set('#lastSync', 'Last discovery ' + fmtDate(discovery.last_collected || ''));
  }

  function initDashboard() {
    var source = $('#dashboard-data');
    if (!source) return;
    var data;
    try { data = JSON.parse(source.textContent); } catch (e) { return; }
    renderDashboard(data);

    var refresh = $('#refreshDashboard');
    refresh && refresh.addEventListener('click', function () {
      refresh.disabled = true;
      api('/api/v1/intel/dashboard?days=' + (data.range_days || 30)).then(function (fresh) {
        data = fresh;
        renderDashboard(fresh);
        toast('Dashboard refreshed from the database.', 'ok');
      }).catch(function (error) { toast(error.message, 'bad'); })
        .finally(function () { refresh.disabled = false; });
    });
  }

  /* ---------------------------------------------------------------- library */
  var META_ICON = '<svg class="ic" aria-hidden="true"><use href="#ic-facebook"/></svg>';
  var SHIELD = '<svg class="ic" aria-hidden="true"><use href="#ic-shield"/></svg>';
  var COPY = '<svg class="ic" aria-hidden="true"><use href="#ic-copy"/></svg>';
  var EXTERNAL = '<svg class="ic" aria-hidden="true"><use href="#ic-external"/></svg>';

  function statusTone(state) {
    return { DIRECT_META_VERIFIED: 'ok', ENDED: 'neutral', PENDING: 'warn', NEEDS_RE_VERIFICATION: 'warn',
      VERIFICATION_FAILED: 'bad', SOURCE_UNAVAILABLE: 'bad', NOT_FOUND_IN_SOURCE: 'bad' }[state] || 'warn';
  }

  function mediaBlock(ad) {
    var placeholder = '<span class="media-ph"><svg class="ic" aria-hidden="true"><use href="#ic-image"/></svg>' +
      (ad.display_format === 'UNKNOWN' ? 'No creative preview' : ad.display_format + ' creative') + '</span>';
    var image = (ad.media_url && !/\/\/video/i.test(ad.media_url))
      ? '<img src="' + esc(ad.media_url) + '" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.style.display=\'none\'">'
      : '';
    return '<a class="ad-media" href="/ad-vault/' + esc(ad.ad_archive_id) + '" aria-label="Open advertisement ' + esc(ad.ad_archive_id) + '">' +
      placeholder + image +
      '<span class="ad-format">' + (ad.display_format === 'VIDEO' ? '<svg class="ic"><use href="#ic-play"/></svg>' : '') + esc(ad.display_format) + '</span>' +
      '<span class="ad-country">' + esc(ad.country || '??') + '</span>' +
      '<span class="ad-verify-badge badge badge-' + statusTone(ad.verification_state) + '">' + esc(ad.verification_label) + '</span>' +
      '</a>';
  }

  function adCard(ad) {
    var verifyUrl = 'https://www.facebook.com/ads/library/?id=' + encodeURIComponent(ad.ad_archive_id);
    var daysPill = '<span class="days-pill">' + num(ad.days_active || 0) + 'd</span>';
    var shopifyBadge = ad.shopify_detected ? '<span class="badge badge-ok">Shopify</span>' : '';
    var scaleBadge = '<span class="tag">Scale ' + num(ad.ad_scale_score || 0) + '</span>';
    var platformIcon = '<span class="tag">' + esc(ad.discovery_source || 'meta') + '</span>';
    var countryFlag = '<span class="tag">' + esc(ad.country || '—') + '</span>';
    var countBadge = '<span class="tag">' + esc(ad.country || '—') + ' · ' + num(ad.days_active || 0) + 'd</span>';
    return '<article class="ad-card" data-ad="' + esc(ad.ad_archive_id) + '">' + mediaBlock(ad) +
      '<div class="ad-body">' +
        '<div class="ad-top"><span class="days-pill">' + num(ad.days_active || 0) + 'd</span>' + platformIcon + countryFlag +
          '<span class="ad-page-wrap"><span class="ad-page">' + esc(ad.page_name || 'Unknown advertiser') + '</span>' +
          '<span class="ad-page-meta">' + esc(ad.page_id || 'page unknown') + '</span></span>' + countBadge + '</div>' +
        '<details class="ad-copy-details"><summary>read full</summary><p class="ad-copy">' + esc(ad.ad_body || 'No creative copy stored for this ad.') + '</p></details>' +
        (ad.ad_title ? '<p class="ad-headline">' + esc(ad.ad_title) + '</p>' : '') +
        '<div class="ad-tags">' + (ad.cta_text ? '<span class="tag">' + esc(ad.cta_text) + '</span>' : '') +
          (ad.domain ? '<span class="tag">' + esc(ad.domain) + '</span>' : '') + shopifyBadge + scaleBadge + '</div>' +
        '<div class="ad-dates"><span>First ' + esc(ad.start_date || '—') + '</span><span>Last ' + esc(ad.last_seen_date || '—') + '</span></div>' +
      '</div>' +
      '<div class="ad-actions">' +
        '<a class="btn btn-small btn-secondary" href="/ad-vault/' + esc(ad.ad_archive_id) + '">Details</a>' +
        '<a class="btn btn-small btn-primary" href="' + esc(verifyUrl) + '" target="_blank" rel="noopener noreferrer">Verify on Meta ↗</a>' +
      '</div></article>';
  }

  function tableRow(ad) {
    var thumb = (ad.media_url && !/\/\/video/i.test(ad.media_url))
      ? '<img src="' + esc(ad.media_url) + '" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.parentNode.innerHTML=\'<svg class=&quot;ic&quot;><use href=&quot;#ic-image&quot;/></svg>\'">'
      : '<svg class="ic" aria-hidden="true"><use href="#ic-image"/></svg>';
    return '<tr>' +
      '<td><span class="ad-table-thumb">' + thumb + '</span></td>' +
      '<td><a class="row-link" href="/ad-vault/' + esc(ad.ad_archive_id) + '">' + esc(ad.page_name || 'Unknown') +
        '</a><div class="ad-page-meta">' + esc(ad.page_id || '—') + '</div></td>' +
      '<td class="mono">' + esc(ad.ad_archive_id) + '</td>' +
      '<td>' + esc(ad.country || '—') + '</td>' +
      '<td>' + esc(ad.display_format) + '</td>' +
      '<td class="muted-sm">' + esc(ad.start_date || '—') + '</td>' +
      '<td class="muted-sm">' + esc(ad.last_seen_date || '—') + '</td>' +
      '<td><span class="badge badge-' + (ad.status === 'active' ? 'ok' : ad.status === 'inactive' ? 'neutral' : 'warn') + '">' + esc(ad.status) + '</span></td>' +
      '<td><span class="badge badge-' + statusTone(ad.verification_state) + '">' + esc(ad.verification_label) + '</span></td>' +
      '</tr>';
  }

  function initLibrary() {
    var host = $('#library-data');
    if (!host) return;
    var initial;
    try { initial = JSON.parse(host.textContent); } catch (e) { return; }

    var params = new URLSearchParams(location.search);
    var state = {
      q: params.get('q') || '', countries: (params.get('countries') || params.get('country') || '').split(',').filter(Boolean),
      window: params.get('window') || 'all', time_field: params.get('time_field') || 'last_seen',
      date_from: params.get('date_from') || '', date_to: params.get('date_to') || '',
      status: params.get('status') || 'all', verification: params.get('verification') || 'all',
      format: params.get('format') || 'all', page_name: params.get('page_name') || '',
      page_id: params.get('page_id') || '', domain: params.get('domain') || '',
      platform: params.get('platform') || 'all', source: params.get('source') || 'all',
      verified_from: params.get('verified_from') || '', verified_to: params.get('verified_to') || '',
      sort: params.get('sort') || 'newest', limit: Number(params.get('limit') || 24),
      offset: Number(params.get('offset') || 0)
    };
    var view = 'grid';
    try { view = localStorage.getItem('adintel.view') || 'grid'; } catch (e) { view = 'grid'; }

    /* hydrate controls */
    $('#libSearch').value = state.q;
    $('#libSort').value = state.sort;
    $('#libWindow').value = state.window;
    $('#libTimeField').value = state.time_field;
    $('#libFrom').value = state.date_from;
    $('#libTo').value = state.date_to;
    $('#libPageName').value = state.page_name;
    $('#libPageId').value = state.page_id;
    $('#libDomain').value = state.domain;
    if ($('#libPlatform')) $('#libPlatform').value = state.platform;
    if ($('#libSource')) $('#libSource').value = state.source;
    if ($('#libVerifiedFrom')) $('#libVerifiedFrom').value = state.verified_from;
    if ($('#libVerifiedTo')) $('#libVerifiedTo').value = state.verified_to;
    $('#customRange').hidden = state.window !== 'custom';
    $$('#countryFilters input').forEach(function (box) {
      box.checked = state.countries.indexOf(box.value) >= 0;
    });
    $$('#statusFilters [data-status]').forEach(function (btn) {
      btn.classList.toggle('is-on', btn.getAttribute('data-status') === state.status);
    });
    $$('#verificationFilters [data-verification]').forEach(function (btn) {
      btn.classList.toggle('is-on', btn.getAttribute('data-verification') === state.verification);
    });
    $$('#formatFilters [data-format]').forEach(function (btn) {
      btn.classList.toggle('is-on', btn.getAttribute('data-format') === state.format);
    });

    function setView(next) {
      view = next;
      try { localStorage.setItem('adintel.view', next); } catch (e) { /* ignore */ }
      $$('.seg-btn[data-view]').forEach(function (btn) {
        var on = btn.getAttribute('data-view') === next;
        btn.classList.toggle('is-on', on);
        btn.setAttribute('aria-pressed', String(on));
      });
      $('#adGrid').hidden = next !== 'grid';
      $('#adTableWrap').hidden = next !== 'table';
    }
    setView(view);

    function query() {
      var parts = [];
      Object.keys(state).forEach(function (key) {
        var value = state[key];
        if (key === 'countries') { if (value.length) parts.push('countries=' + encodeURIComponent(value.join(','))); return; }
        if (value === '' || value === 'all' || value == null) return;
        if (key === 'offset' && !value) return;
        if (key === 'limit' && Number(value) === 24) return;
        parts.push(key + '=' + encodeURIComponent(value));
      });
      return parts.join('&');
    }

    function activeChip(label, onClear) {
      var chip = document.createElement('span');
      chip.className = 'filter-chip';
      chip.innerHTML = esc(label) + '<button type="button" aria-label="Remove filter">×</button>';
      chip.querySelector('button').addEventListener('click', function () { onClear(); fetchResults(); });
      return chip;
    }

    function renderChips() {
      var box = $('#activeFilters');
      box.innerHTML = '';
      var chips = [];
      if (state.q) chips.push(activeChip('Search: ' + state.q, function () { state.q = ''; $('#libSearch').value = ''; }));
      state.countries.forEach(function (code) {
        chips.push(activeChip('Country: ' + code, function () {
          state.countries = state.countries.filter(function (item) { return item !== code; });
          $$('#countryFilters input').forEach(function (b) { if (b.value === code) b.checked = false; });
        }));
      });
      if (state.window !== 'all') {
        var label = state.window === 'custom' ? ('Dates: ' + (state.date_from || '…') + ' → ' + (state.date_to || '…')) : ('Last ' + state.window + ' days');
        chips.push(activeChip(label, function () { state.window = 'all'; state.date_from = ''; state.date_to = ''; $('#libWindow').value = 'all'; $('#customRange').hidden = true; }));
      }
      if (state.status !== 'all') chips.push(activeChip('Status: ' + state.status, function () { state.status = 'all'; $$('#statusFilters .seg-btn').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-status') === 'all'); }); }));
      if (state.verification !== 'all') chips.push(activeChip('Verification: ' + state.verification.replace('_', ' '), function () { state.verification = 'all'; $$('#verificationFilters .seg-btn').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-verification') === 'all'); }); }));
      if (state.format !== 'all') chips.push(activeChip('Format: ' + state.format, function () { state.format = 'all'; $$('#formatFilters .chip').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-format') === 'all'); }); }));
      if (state.page_name) chips.push(activeChip('Advertiser: ' + state.page_name, function () { state.page_name = ''; $('#libPageName').value = ''; }));
      if (state.page_id) chips.push(activeChip('Page ID: ' + state.page_id, function () { state.page_id = ''; $('#libPageId').value = ''; }));
      if (state.domain) chips.push(activeChip('Domain: ' + state.domain, function () { state.domain = ''; $('#libDomain').value = ''; }));
      chips.forEach(function (chip) { box.appendChild(chip); });
      box.hidden = chips.length === 0;
      var counter = $('#filterCount');
      if (counter) {
        counter.textContent = String(chips.length);
        counter.hidden = chips.length === 0;
      }
    }

    function renderResults(data) {
      var grid = $('#adGrid'), body = $('#adTableBody');
      if (!data.ads.length) {
        grid.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><span class="empty-mark">' + META_ICON +
          '</span><strong>No advertisements match these filters</strong><p>Clear a filter, or harvest more ads from Meta.</p>' +
          '<a class="btn btn-secondary btn-small" href="/discover">Discover ads</a></div>';
        body.innerHTML = '<tr><td colspan="9" class="muted-sm">No advertisements match these filters.</td></tr>';
      } else {
        grid.innerHTML = data.ads.map(adCard).join('');
        body.innerHTML = data.ads.map(tableRow).join('');
      }
      $('#resultsCount').textContent = num(data.total) + ' advertisement' + (data.total === 1 ? '' : 's');
      $('#resultsState').textContent = data.total ? ('Showing ' + (data.offset + 1) + '–' + Math.min(data.offset + data.limit, data.total) + ' of ' + num(data.total)) : 'No results';
      var pager = $('#pagination');
      pager.hidden = data.total <= data.limit;
      $('#pagePrev').disabled = data.offset <= 0;
      $('#pageNext').disabled = data.offset + data.limit >= data.total;
      $('#pageLabel').textContent = 'Page ' + (Math.floor(data.offset / data.limit) + 1) + ' of ' + Math.max(1, Math.ceil(data.total / data.limit));
      renderChips();
    }

    var skeleton = '<div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div><div class="skeleton skeleton-card"></div>';
    var timer = null;
    function fetchResults(resetOffset) {
      if (resetOffset) state.offset = 0;
      $('#adGrid').innerHTML = skeleton;
      $('#resultsState').textContent = 'Searching Meta-verified records…';
      api('/api/v1/intel/verified?' + query()).then(function (data) {
        renderResults(data);
        var url = query();
        history.replaceState(null, '', '/ad-vault' + (url ? '?' + url : ''));
      }).catch(function (error) {
        $('#adGrid').innerHTML = '<p class="form-error" style="display:block;grid-column:1/-1">' + esc(error.message) + '</p>';
        $('#resultsState').textContent = 'Search failed';
        toast(error.message, 'bad');
      });
    }

    /* wire controls */
    $('#libSearch').addEventListener('input', debounce(function (event) {
      state.q = event.target.value.trim();
      fetchResults(true);
    }, 320));
    $('#libSearch').addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { state.q = event.target.value.trim(); fetchResults(true); }
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === '/' && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'SELECT') {
        event.preventDefault();
        $('#libSearch').focus();
      }
    });
    $('#libSort').addEventListener('change', function (event) { state.sort = event.target.value; fetchResults(true); });
    $$('.seg-btn[data-view]').forEach(function (btn) {
      btn.addEventListener('click', function () { setView(btn.getAttribute('data-view')); });
    });
    $('#filterToggle').addEventListener('click', function () {
      var panel = $('#filterPanel');
      var open = panel.hidden;
      panel.hidden = !open;
      $('#filterToggle').setAttribute('aria-expanded', String(open));
    });
    $$('#statusFilters [data-status]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.status = btn.getAttribute('data-status');
        $$('#statusFilters .seg-btn').forEach(function (other) { other.classList.toggle('is-on', other === btn); });
      });
    });
    $$('#verificationFilters [data-verification]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.verification = btn.getAttribute('data-verification');
        $$('#verificationFilters .seg-btn').forEach(function (other) { other.classList.toggle('is-on', other === btn); });
      });
    });
    $$('#formatFilters [data-format]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.format = btn.getAttribute('data-format');
        $$('#formatFilters .chip').forEach(function (other) { other.classList.toggle('is-on', other === btn); });
      });
    });
    $('#libWindow').addEventListener('change', function (event) {
      state.window = event.target.value;
      $('#customRange').hidden = state.window !== 'custom';
    });
    $('#applyFilters').addEventListener('click', function () {
      state.countries = $$('#countryFilters input:checked').map(function (box) { return box.value; });
      state.date_from = $('#libFrom').value;
      state.date_to = $('#libTo').value;
      state.time_field = $('#libTimeField').value;
      state.page_name = $('#libPageName').value.trim();
      state.page_id = $('#libPageId').value.trim();
      state.domain = $('#libDomain').value.trim();
      state.platform = $('#libPlatform') ? $('#libPlatform').value : 'all';
      state.source = $('#libSource') ? $('#libSource').value : 'all';
      state.verified_from = $('#libVerifiedFrom') ? $('#libVerifiedFrom').value : '';
      state.verified_to = $('#libVerifiedTo') ? $('#libVerifiedTo').value : '';
      state.limit = Number($('#pageSize').value || state.limit);
      fetchResults(true);
      if (window.matchMedia('(max-width: 820px)').matches) $('#filterPanel').hidden = true;
    });
    $('#clearFilters').addEventListener('click', function () {
      state = { q: '', countries: [], window: 'all', time_field: 'last_seen', date_from: '', date_to: '',
        status: 'all', verification: 'all', format: 'all', page_name: '', page_id: '', domain: '',
        sort: 'newest', limit: Number($('#pageSize').value || 24), offset: 0 };
      $('#libSearch').value = ''; $('#libSort').value = 'newest'; $('#libWindow').value = 'all';
      $('#libTimeField').value = 'last_seen'; $('#libFrom').value = ''; $('#libTo').value = '';
      $('#libPageName').value = ''; $('#libPageId').value = ''; $('#libDomain').value = '';
      $('#customRange').hidden = true;
      $$('#countryFilters input').forEach(function (box) { box.checked = false; });
      $$('#statusFilters .seg-btn').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-status') === 'all'); });
      $$('#verificationFilters .seg-btn').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-verification') === 'all'); });
      $$('#formatFilters .chip').forEach(function (b) { b.classList.toggle('is-on', b.getAttribute('data-format') === 'all'); });
      fetchResults(true);
    });
    $('#pagePrev').addEventListener('click', function () {
      state.offset = Math.max(0, state.offset - state.limit);
      fetchResults(false);
    });
    $('#pageNext').addEventListener('click', function () {
      state.offset = state.offset + state.limit;
      fetchResults(false);
    });
    $('#pageSize').addEventListener('change', function (event) {
      state.limit = Number(event.target.value);
      fetchResults(true);
    });
    $('#refreshLibrary').addEventListener('click', function () { fetchResults(false); });

    renderResults(initial);
    if (location.search) fetchResults(false);
  }

  /* ---------------------------------------------------------------- verify actions */
  function verifyOne(adId, button) {
    if (button) { button.disabled = true; button.classList.add('is-busy'); }
    toast('Checking ' + adId + ' directly on Meta…', 'info', 4000);
    api('/api/v1/intel/verify/one', { method: 'POST', body: { ad_archive_id: adId } }).then(function (data) {
      var state = data.result ? data.result.state : '';
      var tone = data.result && data.result.status === 'confirmed' ? 'ok' : 'warn';
      var label = data.result ? data.result.label : 'Checked';
      toast('Verification result: ' + label + (data.result && data.result.error ? ' — ' + data.result.error : ''), tone, 8000);
      if (document.body.getAttribute('data-page') === 'detail') {
        setTimeout(function () { location.reload(); }, 1600);
      } else {
        var card = button && button.closest('.ad-card');
        if (card) {
          var badge = card.querySelector('.ad-verify-badge');
          if (badge) {
            badge.className = 'ad-verify-badge badge badge-' + statusTone(state);
            badge.textContent = label;
          }
        }
      }
      return data;
    }).catch(function (error) {
      toast(error.message, 'bad', 8000);
    }).finally(function () {
      if (button) { button.disabled = false; button.classList.remove('is-busy'); }
    });
  }
  document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-verify]');
    if (!button) return;
    event.preventDefault();
    verifyOne(button.getAttribute('data-verify'), button);
  });

  /* ---------------------------------------------------------------- detail */
  function initDetail() {
    var media = $('#detailMedia');
    if (media) {
      media.addEventListener('error', function () {
        media.style.display = 'none';
        var fallback = $('#mediaFallback');
        if (fallback) fallback.hidden = false;
        var play = document.querySelector('.media-play');
        if (play) play.style.display = 'none';
      });
    }
  }

  /* ---------------------------------------------------------------- harvest page */
  function initHarvest() {
    var form = $('#harvestForm');
    if (!form) return;
    var timer = null;
    var lastLog = '';

    function setJob(job) {
      $('#jobPhase').textContent = job.status === 'running' ? 'Harvesting' : job.status;
      $('#jobCollected').textContent = num(job.new_ads + job.existing_ads);
      $('#jobNew').textContent = num(job.new_ads);
      $('#jobExisting').textContent = num(job.existing_ads);
      $('#jobFailed').textContent = num(job.failed_records);
      $('#jobQueried').textContent = num(job.records_queried);
      $('#jobCurrent').textContent = job.progress_current
        ? ('Reading ' + job.progress_current + ' directly from Meta.')
        : (job.message || 'Working…');
      var total = Math.max(1, job.progress_total || job.records_queried || 1);
      var done = job.progress_done || job.records_queried || 0;
      $('#jobFill').style.width = Math.min(100, Math.round((done / total) * 100)) + '%';
      var badge = $('#jobStatusBadge');
      badge.textContent = job.status.charAt(0).toUpperCase() + job.status.slice(1);
      badge.className = 'badge badge-' + (job.status === 'completed' ? 'ok' : job.status === 'failed' ? 'bad' :
        job.status === 'running' ? 'warn' : 'neutral');
      $('#jobSubtitle').textContent = job.kind === 'harvest' ? ('Job ' + job.id) : ('Job ' + job.id);
      $('#jobStop').disabled = job.status !== 'running';
      var text = (job.logs || []).map(function (entry) { return entry.at + '  ' + entry.text; }).join('\n');
      if (text !== lastLog) {
        var pre = $('#jobLog');
        pre.textContent = text || 'Waiting for Meta…';
        pre.scrollTop = pre.scrollHeight;
        lastLog = text;
      }
      if (job.status !== 'running' && job.status !== 'queued') {
        clearInterval(timer);
        $('#harvestSubmit').disabled = false;
      }
    }

    function poll(jobId) {
      clearInterval(timer);
      api('/api/v1/intel/jobs/' + encodeURIComponent(jobId)).then(function (data) { setJob(data.job); })
        .catch(function () { clearInterval(timer); });
      timer = setInterval(function () {
        api('/api/v1/intel/jobs/' + encodeURIComponent(jobId)).then(function (data) {
          setJob(data.job);
          if (data.job.status === 'completed') toast('Harvest complete: ' + num(data.job.new_ads) + ' new ads.', 'ok', 8000);
          if (data.job.status === 'failed') toast('Harvest failed. Open the log for the exact error.', 'bad', 9000);
        }).catch(function () { clearInterval(timer); });
      }, 1800);
    }

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var errorBox = $('#harvestError');
      errorBox.hidden = true;
      var button = $('#harvestSubmit');
      button.disabled = true;
      var payload = {
        query: $('#harvestQuery').value.trim(),
        countries: $('#harvestCountries').value.trim(),
        limit: Number($('#harvestLimit').value || 60),
        min_days: Number($('#harvestDays').value || 0),
        page_ids: $('#harvestPages').value.trim()
      };
      api('/api/v1/intel/harvest', { method: 'POST', body: payload }).then(function (data) {
        toast('Harvest started.', 'ok');
        poll(data.job_id);
      }).catch(function (error) {
        button.disabled = false;
        errorBox.textContent = error.message;
        errorBox.hidden = false;
      });
    });

    $('#harvestReset').addEventListener('click', function () { form.reset(); $('#harvestError').hidden = true; });
    $('#jobStop').addEventListener('click', function () {
      var label = $('#jobSubtitle').textContent.replace('Job ', '').trim();
      api('/api/v1/intel/jobs/' + encodeURIComponent(label) + '/cancel', { method: 'POST' })
        .then(function () { toast('Stop requested.', 'warn'); })
        .catch(function (error) { toast(error.message, 'bad'); });
    });

    /* resume a running job after a reload */
    api('/api/v1/intel/jobs?kind=harvest&limit=1').then(function (data) {
      var job = (data.jobs || [])[0];
      if (!job) return;
      setJob(job);
      if (job.status === 'running') poll(job.id);
    }).catch(function () { /* the page still works without it */ });
  }

  /* ---------------------------------------------------------------- verification page */
  function initVerification() {
    var checks = $$('.row-check');
    var bar = $('#bulkBar');
    function selected() { return $$('.row-check:checked').map(function (box) { return box.value; }); }
    function sync() {
      var ids = selected();
      if (bar) bar.hidden = ids.length === 0;
      $('#bulkCount').textContent = ids.length + ' selected';
    }
    checks.forEach(function (box) { box.addEventListener('change', sync); });
    var all = $('#selectAll');
    all && all.addEventListener('change', function () {
      checks.forEach(function (box) { box.checked = all.checked; });
      sync();
    });
    $('#bulkClear') && $('#bulkClear').addEventListener('click', function () {
      checks.forEach(function (box) { box.checked = false; });
      if (all) all.checked = false;
      sync();
    });
    $('#bulkExport') && $('#bulkExport').addEventListener('click', function () {
      var ids = selected();
      if (!ids.length) return;
      location.href = '/api/v1/intel/export?format=csv&ids=' + encodeURIComponent(ids.join(','));
    });
    $('#bulkVerify') && $('#bulkVerify').addEventListener('click', function () {
      var ids = selected();
      if (!ids.length) return;
      confirmDialog('Verify ' + ids.length + ' advertisement' + (ids.length === 1 ? '' : 's') + '?',
        'Each ad is re-read on Meta Ad Library. Only an explicit source answer changes its verification state.',
        'Start verification').then(function (ok) {
        if (!ok) return;
        api('/api/v1/intel/verify', { method: 'POST', body: { ad_ids: ids, scope: 'selected' } })
          .then(function () {
            toast('Verification started for ' + ids.length + ' ads.', 'ok');
            openJobFromLatest();
          }).catch(function (error) { toast(error.message, 'bad'); });
      });
    });
    ['#verifyPending', '#verifyAllStale'].forEach(function (sel) {
      var btn = $(sel);
      btn && btn.addEventListener('click', function () {
        api('/api/v1/intel/verify', { method: 'POST', body: { scope: 'pending', limit: 25 } })
          .then(function () { toast('Verification job started.', 'ok'); openJobFromLatest(); })
          .catch(function (error) { toast(error.message, 'bad'); });
      });
    });
    function openJobFromLatest() {
      setTimeout(function () {
        api('/api/v1/intel/jobs?kind=verify&limit=1').then(function (data) {
          var job = (data.jobs || [])[0];
          if (job) openJob(job.id);
        }).catch(function () { /* ignore */ });
      }, 700);
    }
  }

  /* ---------------------------------------------------------------- history */
  function initHistory() {
    /* job detail is wired globally through [data-job] */
  }

  /* ---------------------------------------------------------------- settings */
  function initSettings() {
    var form = $('#settingsForm');
    if (!form) return;
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var errorBox = $('#settingsError');
      errorBox.hidden = true;
      var data = Object.fromEntries(new FormData(form).entries());
      api('/api/v1/intel/settings', { method: 'POST', body: data }).then(function () {
        var saved = $('#settingsSaved');
        saved.hidden = false;
        setTimeout(function () { saved.hidden = true; }, 4000);
        toast('Defaults saved.', 'ok');
      }).catch(function (error) {
        errorBox.textContent = error.message;
        errorBox.hidden = false;
      });
    });

    var backup = $('#backupNow');
    backup && backup.addEventListener('click', function () {
      backup.disabled = true;
      api('/api/v1/intel/backup', { method: 'POST' }).then(function (data) {
        var result = $('#backupResult');
        result.hidden = false;
        result.textContent = 'Verified backup created: ' + data.backup.ads + ' ads · ' + data.backup.path;
        toast('Backup verified with SQLite integrity check.', 'ok', 9000);
      }).catch(function (error) {
        toast(error.message, 'bad', 9000);
      }).finally(function () { backup.disabled = false; });
    });
  }

  /* ---------------------------------------------------------------- discovery */
  function pollDiscoveryJob(jobId) {
    var panel = $('#discoverProgress');
    if (!panel) return;
    panel.hidden = false;
    panel.setAttribute('data-job', jobId);
    var timer = setInterval(function () {
      api('/api/v1/intel/jobs/' + encodeURIComponent(jobId)).then(function (data) {
        var job = data.job || {};
        $('#discoverPhase').textContent = (job.status === 'running' ? 'Running' : job.status || 'queued') +
          (job.progress_current ? ' · ' + job.progress_current : '');
        $('#discoverCounts').textContent = (job.new_ads || 0) + ' new · ' + (job.existing_ads || 0) +
          ' refreshed · ' + (job.records_queried || 0) + ' queried';
        var total = Math.max(1, job.progress_total || 1);
        var done = job.progress_done || (job.status === 'completed' ? total : 0);
        $('#discoverFill').style.width = Math.min(100, Math.round((done / total) * 100)) + '%';
        var text = (job.logs || []).map(function (entry) { return entry.at + '  ' + entry.text; }).join('\n');
        var log = $('#discoverLog');
        if (log.textContent !== text) { log.textContent = text || 'Waiting for the source…'; log.scrollTop = log.scrollHeight; }
        if (job.status !== 'running' && job.status !== 'queued') {
          clearInterval(timer);
          toast(job.message || ('Discovery ' + job.status + '.'),
            job.status === 'completed' ? 'ok' : job.status === 'failed' ? 'bad' : 'warn', 9000);
        }
      }).catch(function () { clearInterval(timer); });
    }, 1600);
  }

  function initDiscover() {
    var form = $('#discoverForm');
    if (!form) return;
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var errorBox = $('#discoverError');
      errorBox.hidden = true;
      var sources = $$('input[name="sources"]:checked').map(function (box) { return box.value; });
      if (!sources.length) { errorBox.textContent = 'Select at least one available source.'; errorBox.hidden = false; return; }
      var button = $('#discoverSubmit');
      button.disabled = true;
      api('/api/v1/intel/discovery', { method: 'POST', body: {
        query: $('#discoverQuery').value.trim(),
        keywords: ($('#discoverKeywords') || {}).value ? $('#discoverKeywords').value.trim() : '',
        countries: $('#discoverCountries').value.trim(),
        limit: Number($('#discoverLimit').value || 40),
        date_from: $('#discoverFrom').value,
        date_to: $('#discoverTo').value,
        page_ids: $('#discoverPages').value.trim(),
        sources: sources
      } }).then(function (data) {
        toast('Discovery started. Stage 1 runs independently of verification.', 'ok');
        pollDiscoveryJob(data.job_id);
      }).catch(function (error) {
        errorBox.textContent = error.message;
        errorBox.hidden = false;
      }).finally(function () { button.disabled = false; });
    });
    var stop = $('#discoverStop');
    stop && stop.addEventListener('click', function () {
      var jobId = $('#discoverProgress').getAttribute('data-job');
      if (!jobId) return;
      api('/api/v1/intel/jobs/' + encodeURIComponent(jobId) + '/cancel', { method: 'POST' })
        .then(function () { toast('Stop requested.', 'warn'); })
        .catch(function (error) { toast(error.message, 'bad'); });
    });
    var live = $('#discover-live');
    if (live) {
      try {
        var state = JSON.parse(live.textContent);
        if (state.discovery_job) pollDiscoveryJob(state.discovery_job);
      } catch (e) { /* ignore */ }
    }
  }

  function verifyCandidate(candidateId, button) {
    if (button) button.disabled = true;
    api('/api/v1/intel/discovered/' + encodeURIComponent(candidateId) + '/verify', { method: 'POST' })
      .then(function (data) {
        toast('Verification started for this candidate.', 'ok');
        setTimeout(function () {
          api('/api/v1/intel/jobs/' + encodeURIComponent(data.job_id)).then(function (job) {
            var status = (job.job || {}).status;
            if (status === 'completed' || status === 'failed') {
              toast((job.job || {}).message || 'Verification finished.', status === 'completed' ? 'ok' : 'warn', 9000);
              if (document.body.getAttribute('data-page') === 'discovery') location.reload();
            }
          }).catch(function () {});
        }, 2200);
      })
      .catch(function (error) { toast(error.message, 'bad', 8000); })
      .finally(function () { if (button) button.disabled = false; });
  }

  function initInbox() {
    document.addEventListener('click', function (event) {
      var button = event.target.closest('[data-verify-candidate]');
      if (!button) return;
      event.preventDefault();
      verifyCandidate(button.getAttribute('data-verify-candidate'), button);
    });
  }

  function initDiscoveryDetail() {
    var button = $('#verifyCandidate');
    button && button.addEventListener('click', function () {
      verifyCandidate(button.getAttribute('data-candidate'), button);
    });
  }

  function initQueue() {
    var checks = $$('.queue-check');
    var bar = $('#queueBulkBar');
    function selected() { return $$('.queue-check:checked').map(function (box) { return box.value; }); }
    function sync() {
      var ids = selected();
      if (bar) bar.hidden = ids.length === 0;
      var count = $('#queueBulkCount');
      if (count) count.textContent = ids.length + ' selected';
      var exportLink = $('#queueExportSelected');
      if (exportLink) exportLink.href = '/api/v1/intel/export/candidates?format=csv&ids=' + encodeURIComponent(ids.join(','));
    }
    checks.forEach(function (box) { box.addEventListener('change', sync); });
    var all = $('#queueSelectAll');
    all && all.addEventListener('change', function () {
      checks.forEach(function (box) { box.checked = all.checked; });
      sync();
    });
    $('#queueClear') && $('#queueClear').addEventListener('click', function () {
      checks.forEach(function (box) { box.checked = false; });
      if (all) all.checked = false;
      sync();
    });
    $('#queueVerifySelected') && $('#queueVerifySelected').addEventListener('click', function () {
      var ids = selected();
      if (!ids.length) return;
      confirmDialog('Verify ' + ids.length + ' candidate' + (ids.length === 1 ? '' : 's') + ' against Meta?',
        'Stage 2 looks up each candidate on Meta. Only an exact identity with corroborating evidence enters the verified library.',
        'Start verification').then(function (ok) {
        if (!ok) return;
        api('/api/v1/intel/queue/verify', { method: 'POST', body: { ids: ids } }).then(function (data) {
          toast('Verification job started.', 'ok');
          openJob(data.job_id);
        }).catch(function (error) { toast(error.message, 'bad'); });
      });
    });
    $('#queueRetryFailed') && $('#queueRetryFailed').addEventListener('click', function () {
      api('/api/v1/intel/queue/retry', { method: 'POST', body: { scope: 'failed' } }).then(function (data) {
        toast('Retrying ' + data.selected + ' failed candidate(s).', 'ok');
        if (data.job_id) openJob(data.job_id);
      }).catch(function (error) { toast(error.message, 'bad'); });
    });
    sync();
  }

  /* ---------------------------------------------------------------- sources */
  function initSources() {
    var button = $('#proxyTest');
    if (!button) return;
    button.addEventListener('click', function () {
      var out = $('#proxyResult');
      button.disabled = true;
      api('/api/providers/proxy-test', { method: 'POST' }).then(function (data) {
        var result = data.result || {};
        out.hidden = false;
        out.textContent = 'Proxy OK \u00b7 HTTP ' + (result.status || '?') + ' \u00b7 ' + (result.latency_ms || 0) + ' ms \u00b7 ' + (result.bytes || 0) + ' bytes';
        toast('Proxy connection succeeded.', 'ok');
      }).catch(function (error) {
        out.hidden = false;
        out.textContent = error.message;
        toast(error.message, 'bad', 9000);
      }).finally(function () { button.disabled = false; });
    });
  }

  window.IntelPage = {
    initDashboard: initDashboard,
    initLibrary: initLibrary,
    initDetail: initDetail,
    initHarvest: initHarvest,
    initVerification: initVerification,
    initHistory: initHistory,
    initSettings: initSettings,
    initDiscover: initDiscover,
    initInbox: initInbox,
    initQueue: initQueue,
    initDiscoveryDetail: initDiscoveryDetail,
    initSources: initSources,
    toast: toast,
    confirm: confirmDialog,
    api: api,
    $: $,
    $$: $$,
    esc: esc,
    toast: toast
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initShell);
  } else {
    initShell();
  }
})();
