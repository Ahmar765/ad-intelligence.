(function () {
  'use strict';
  var I = window.IntelPage || {};
  var $ = I.$ || function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = I.$$ || function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  var esc = I.esc || function (v) { return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); };
  var api = I.api;
  var toast = I.toast || function () {};

  function init() {
    var modal = $('#workflowModal');
    if (!modal) return;
    var meta = {};
    try { meta = JSON.parse(($('#discover-meta') || {}).textContent || '{}'); } catch (e) { meta = {}; }
    var proxyEnabled = !!meta.proxy_enabled;

    function openWorkflow() {
      var scrim = $('#workflowScrim');
      var today = new Date();
      var from = new Date(today.getTime() - 6 * 86400000);
      function iso(d) { return d.toISOString().slice(0, 10); }
      var fromEl = $('#wfFrom'), toEl = $('#wfTo');
      if (fromEl && !fromEl.value) fromEl.value = iso(from);
      if (toEl && !toEl.value) toEl.value = iso(today);
      modal.hidden = false; if (scrim) scrim.hidden = false;
      document.body.classList.add('no-scroll');
    }
    function closeWorkflow() {
      var scrim = $('#workflowScrim');
      modal.hidden = true; if (scrim) scrim.hidden = true;
      document.body.classList.remove('no-scroll');
    }
    var openBtn = $('#openWorkflow');
    openBtn && openBtn.addEventListener('click', openWorkflow);
    $('#workflowClose') && $('#workflowClose').addEventListener('click', closeWorkflow);
    $('#workflowCancel') && $('#workflowCancel').addEventListener('click', closeWorkflow);
    $('#workflowScrim') && $('#workflowScrim').addEventListener('click', closeWorkflow);

    $$('#wfCountryPills .pill').forEach(function (pill) {
      pill.addEventListener('click', function () {
        pill.classList.toggle('is-on');
        var codes = $$('#wfCountryPills .pill.is-on').map(function (p) { return p.getAttribute('data-country'); });
        var input = $('#wfCountries');
        if (input && codes.length) input.value = codes.join(',');
      });
    });
    var countriesInput = $('#wfCountries');
    if (countriesInput) countriesInput.addEventListener('input', function () {
      var selected = (countriesInput.value || '').toUpperCase().split(/[^A-Z]+/).filter(Boolean);
      $$('#wfCountryPills .pill').forEach(function (pill) {
        pill.classList.toggle('is-on', selected.indexOf(pill.getAttribute('data-country')) >= 0);
      });
    });

    function showMonitor() { var m = $('#workflowMonitor'); if (m) m.hidden = false; }
    function setMonitorHeader(job, executionId, mode, countries, dateFrom, dateTo) {
      var exec = executionId || (job && (job.execution_id || ((job.params || {}).execution_id))) || '';
      $('#monitorExec').textContent = exec || (job && job.id) || '—';
      var status = job && job.status ? job.status : 'running';
      var statusEl = $('#monitorStatus');
      statusEl.textContent = String(status).toUpperCase();
      $('#monitorMode').textContent = mode || (job && (job.params || {}).mode) || 'scan';
      $('#monitorCountries').textContent = (countries && countries.length ? countries.join(',') : (job && (job.params || {}).countries || []).join(','));
      var df = dateFrom || (job && (job.params || {}).date_from) || '';
      var dt = dateTo || (job && (job.params || {}).date_to) || '';
      $('#monitorDates').textContent = (df || '…') + ' → ' + (dt || '…');
      $('#monitorTransport').textContent = proxyEnabled ? 'Residential Proxy Active • Country-Routed' : 'Direct Host • $0';
      var round = (job && (job.params || {}).round) || 1;
      $('#monitorRound').textContent = 'Round ' + round;
      var view = $('#monitorViewReport');
      if (view && exec) view.href = '/reports/' + encodeURIComponent(exec);
    }
    function renderMonitorCountries(job, elapsedMin) {
      var params = (job && job.params) || {};
      var by = params.by_country || {};
      var container = $('#monitorCountryRows');
      if (!container) return;
      var codes = Object.keys(by).sort();
      if (!codes.length) {
        var countries = params.countries || [];
        codes = countries.slice();
        codes.forEach(function (c) { by[c] = by[c] || { done: 0, total: 0, verified: 0 }; });
      }
      container.innerHTML = codes.map(function (code) {
        var row = by[code] || {};
        var total = Number(row.total || 0);
        var checked = Number(row.done || 0);
        var verified = Number(row.verified || 0);
        var left = Math.max(0, total - checked);
        var perMinNum = (row.per_minute != null) ? Number(row.per_minute) : (elapsedMin > 0 ? (checked / elapsedMin) : 0);
        var perMin = perMinNum.toFixed(1);
        var pct = total ? Math.min(100, Math.round(checked * 100 / total)) : 0;
        var eta = (row.eta != null) ? row.eta : (perMinNum > 0 && left > 0 ? Math.ceil(left / perMinNum) + ' min' : '—');
        return '<div class="monitor-country">' +
          '<div class="monitor-country-head"><b>' + esc(code) + '</b><span class="mono">' +
          verified.toLocaleString() + ' verified · ' + left.toLocaleString() + ' left · ' + perMin + ' items/min · ETA ' + esc(eta) + '</span></div>' +
          '<div class="progress-rail"><div class="progress-fill" style="width:' + pct + '%"></div></div>' +
          '</div>';
      }).join('');
    }

    function pollMonitor(jobId, mode, countries, dateFrom, dateTo) {
      showMonitor();
      var monitorTimer = 0;
      var lastLog = '';
      var startedAt = Date.now();
      function tick() {
        api('/api/research/jobs/' + encodeURIComponent(jobId)).then(function (data) {
          var job = data.job || {};
          var execId = job.execution_id || ((job.params || {}).execution_id) || '';
          setMonitorHeader(job, execId, mode, countries, dateFrom, dateTo);
          $('#monitorPhase').textContent = (job.status === 'running' ? 'Running' : (job.status || 'queued')) +
            (job.progress_current ? ' · ' + job.progress_current : '');
          var total = Math.max(1, job.progress_total || 1);
          var done = job.progress_done || (job.status === 'completed' ? total : 0);
          $('#monitorFill').style.width = Math.min(100, Math.round((done / total) * 100)) + '%';
          $('#monitorCounts').textContent = (job.new_ads || 0) + ' new · ' + (job.existing_ads || 0) +
            ' refreshed · ' + (job.records_queried || 0) + ' queried';
          var elapsedMin = (Date.now() - startedAt) / 60000;
          renderMonitorCountries(job, elapsedMin);
          var text = (job.logs || []).map(function (e) { return e.at + '  ' + e.text; }).join('\n');
          if (text !== lastLog) {
            var log = $('#monitorLog');
            log.textContent = text || 'Waiting…';
            log.scrollTop = log.scrollHeight;
            lastLog = text;
          }
          var elapsed = (Date.now() - startedAt) / 60000;
          var rate = (job.records_queried || 0) / Math.max(0.1, elapsed);
          $('#monitorEta').textContent = 'Measured ' + rate.toFixed(1) + ' items/min';
          var stage = job.stage2 || {};
          if (job.status !== 'running' && job.status !== 'queued' && !stage.running) {
            clearInterval(monitorTimer);
            toast(job.message || ('Run ' + job.status + '.'), job.status === 'completed' ? 'ok' : 'warn', 9000);
          }
        }).catch(function () { clearInterval(monitorTimer); });
      }
      tick();
      monitorTimer = setInterval(tick, 1000);
    }

    var wform = $('#workflowForm');
    if (wform) {
      wform.addEventListener('submit', function (event) {
        event.preventDefault();
        var err = $('#workflowError');
        err.hidden = true;
        var countries = $('#wfCountries').value.trim();
        var mode = $('#wfMode').value;
        var dateFrom = $('#wfFrom').value;
        var dateTo = $('#wfTo').value;
        if (!dateFrom || !dateTo) {
          var today = new Date();
          var from = new Date(today.getTime() - 6 * 86400000);
          function iso(d) { return d.toISOString().slice(0, 10); }
          if (!dateFrom) dateFrom = iso(from);
          if (!dateTo) dateTo = iso(today);
          $('#wfFrom').value = dateFrom;
          $('#wfTo').value = dateTo;
        }
        var payload = {
          mode: mode,
          query: $('#wfQuery').value.trim(),
          countries: countries,
          limit: Number($('#wfLimit').value || 40),
          target_ads_per_country: Number($('#wfLimit').value || 40),
          max_calls: Number($('#wfLimit').value || 40),
          date_from: dateFrom,
          date_to: dateTo,
          page_ids: $('#wfPages').value.trim(),
          sources: ['meta', 'google_ads', 'pinterest']
        };
        var btn = $('#workflowSubmit');
        btn.disabled = true;
        api('/api/research/start', { method: 'POST', body: payload }).then(function (data) {
          toast('Workflow started.', 'ok');
          closeWorkflow();
          var countryList = String(countries || '').split(/[^A-Za-z]+/).filter(Boolean).map(function (c) { return c.toUpperCase(); });
          pollMonitor(data.job_id, mode, countryList, dateFrom, dateTo);
        }).catch(function (error) {
          err.textContent = error.message;
          err.hidden = false;
        }).finally(function () { btn.disabled = false; });
      });
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();