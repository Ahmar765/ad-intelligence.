/* Ad Intelligence — restored dashboard layout, bound to direct Meta ingestion. */
(function () {
  const root = document.getElementById("vault");
  if (!root) return;
  const $ = (id) => document.getElementById(id);
  const esc = window.esc || function (value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  };
  const PAGE_SIZE = 12;
  const DIRECT_STATUS = "DIRECT_META_VERIFIED";
  const PLATFORM_ICONS = {
    facebook: "pf-facebook", instagram: "pf-instagram", messenger: "pf-messenger",
    threads: "pf-threads", "audience network": "pf-facebook",
  };
  const state = {
    days: 0, countries: [], q: "", status: "all", sort: "score", shopify: false,
    page: 1, tab: "overview", mode: "live", total: 0, running: false, jobId: null,
    timer: null, autoOpened: false, stats: null, products: null, stores: null,
    wasRunning: false,
  };

  function api(path) { return "/api/meta-intel" + path; }
  function num(value) { const n = Number(value); return Number.isFinite(n) ? n : 0; }
  function fmt(value) { return num(value).toLocaleString(); }
  function dateText(value) { return value ? String(value).replace("T", " ").slice(0, 16) : "—"; }
  function verified(ad) { return String(ad.verification_status || "").toUpperCase() === DIRECT_STATUS; }
  function band(score) {
    score = num(score);
    return score >= 80 ? "elite" : score >= 60 ? "strong" : score >= 40 ? "building" : "early";
  }

  // ---------------------------------------------------------------- filters
  function filterParams() {
    const params = new URLSearchParams();
    if (state.days > 0) params.set("days", String(state.days));
    if (state.countries.length) params.set("country", state.countries.join(","));
    if (state.q) params.set("q", state.q);
    if (state.status !== "all") params.set("status", state.status);
    if (state.shopify) params.set("shopify", "1");
    return params;
  }

  function activeFilterNote() {
    const parts = [];
    if (state.days) parts.push("running ≥ " + state.days + "d");
    if (state.countries.length) parts.push("countries " + state.countries.join(", "));
    if (state.status !== "all") parts.push(state.status === "verified" ? "Direct Meta Verified" : "Ended on Meta");
    if (state.shopify) parts.push("Shopify verified only");
    if (state.q) parts.push("“" + state.q + "”");
    $("activeFilterNote").hidden = parts.length === 0;
    $("activeFilterText").textContent = parts.join(" · ");
  }

  function renderCountryChips() {
    const host = $("countryChips");
    if (!host) return;
    host.innerHTML = state.countries.length
      ? state.countries.map(function (code) {
          return '<button type="button" class="country-chip" data-code="' + esc(code) +
            '" aria-label="Remove ' + esc(code) + '">' + esc(code) + '<span aria-hidden="true">×</span></button>';
        }).join("")
      : '<span class="chip-empty">All countries</span>';
  }

  function buildCountryOptions(rows) {
    const select = $("countryAdd");
    if (!select) return;
    const chosen = state.countries;
    const options = ['<option value="">+ Add country</option>'];
    (rows || []).forEach(function (row) {
      const code = String(row.country || "").toUpperCase();
      if (!code || chosen.indexOf(code) >= 0) return;
      options.push('<option value="' + esc(code) + '">' + esc(code) + " (" + fmt(row.ads) + ")</option>");
    });
    select.innerHTML = options.join("");
  }

  // ---------------------------------------------------------------- ad cards
  function platformBadges(ad) {
    const list = Array.isArray(ad.publisher_platforms) ? ad.publisher_platforms : [];
    if (!list.length) return "";
    return list.map(function (name) {
      const icon = PLATFORM_ICONS[String(name || "").toLowerCase()] || "pf-facebook";
      return '<span class="pf-icon" title="' + esc(name) + '"><svg aria-hidden="true"><use href="#' + icon + '"/></svg></span>';
    }).join("");
  }

  function storeLink(ad) {
    if (!ad.landing_url) return "";
    let label = ad.shopify_domain;
    if (!label) { try { label = new URL(ad.landing_url).hostname.replace(/^www\./, ""); } catch (e) { label = ad.landing_url; } }
    return '<a class="ad-store" href="' + esc(ad.landing_url) + '" target="_blank" rel="noopener noreferrer" title="' + esc(ad.landing_url) + '">' + esc(label) + "</a>";
  }

  function adCard(ad) {
    const id = esc(ad.ad_archive_id);
    const isVerified = verified(ad);
    const score = num(ad.ad_scale_score);
    const days = ad.days_active === null || ad.days_active === undefined ? null : num(ad.days_active);
    const name = ad.page_name || "Unnamed advertiser";
    const creative = ad.ad_body || ad.ad_title || "Creative captured directly from the Meta Ad Library.";
    const media = ad.media_url || "";
    return '<article class="ad-card" data-band="' + band(score) + '">' +
      '<div class="ad-media' + (media ? "" : " is-empty") + '">' +
        '<span class="media-fallback"><svg aria-hidden="true"><use href="#ic-image"/></svg>NO CREATIVE PREVIEW</span>' +
        (media ? '<img src="' + esc(media) + '" alt="Ad creative preview for ' + esc(name) + '" loading="lazy" referrerpolicy="no-referrer" data-media>' : "") +
        '<div class="ad-media-top"><span class="proof-badge ' + (isVerified ? "ok" : "ended") + '">' +
          (isVerified ? "Direct Meta Verified" : "Ended on Meta") + "</span></div>" +
        '<div class="ad-media-platforms">' + platformBadges(ad) + "</div>" +
        (String(ad.media_type).toLowerCase() === "video" ? '<span class="media-tag">VIDEO</span>' : "") +
      "</div>" +
      '<div class="ad-card-body">' +
        '<div class="ad-brand-row"><span class="ad-crest" aria-hidden="true">' + esc(name.slice(0, 1).toUpperCase()) + "</span>" +
          '<div class="ad-brand"><span class="ad-brand-name" title="' + esc(name) + '">' + esc(name) + "</span>" +
          '<span class="ad-brand-page">PAGE ' + esc(ad.page_id || "—") + " · " + esc(ad.country || "—") + "</span></div></div>" +
        '<p class="ad-creative">' + esc(creative) + "</p>" +
        '<div class="metric-strip">' +
          '<span class="metric-pill ' + (isVerified ? "is-live" : "is-ended") + '">' +
            (isVerified ? "Running: " : "Ended: ") + (days === null ? "—" : fmt(days) + "d") + "</span>" +
          '<span class="metric"><em>Started</em><b>' + esc(ad.start_date || "—") + "</b></span>" +
          '<span class="metric"><em>Score</em><b>' + score + "/100</b></span>" +
        "</div>" +
        '<div class="score-track" role="img" aria-label="Ad Scale Score ' + score + ' of 100"><span style="width:' + Math.max(0, Math.min(100, score)) + '%"></span></div>' +
        '<div class="badge-row">' +
          '<span class="badge badge-brand">1 Brand → ' + fmt(Math.max(1, num(ad.page_active_ads))) + " Active Ads</span>" +
          (num(ad.shopify_detected) ? '<span class="badge badge-shopify">Shopify</span>' : "") +
          (ad.cta_text ? '<span class="badge badge-ghost">' + esc(ad.cta_text) + "</span>" : "") +
        "</div>" +
        '<div class="ad-actions">' +
          '<a class="btn btn-verify" href="' + esc(ad.meta_ad_library_url) + '" target="_blank" rel="noopener noreferrer">Verify on Meta ↗</a>' +
          storeLink(ad) +
          '<button type="button" class="btn btn-ghost btn-tiny ad-verify" data-ad="' + id + '">Re-check</button>' +
        "</div>" +
        '<div class="ad-proof"><span>ad_archive_id ' + id + "</span><span>verified " + esc(dateText(ad.verified_at)) + "</span></div>" +
      "</div></article>";
  }

  function wireMedia(board) {
    board.querySelectorAll("img[data-media]").forEach(function (img) {
      img.addEventListener("error", function () {
        const frame = img.closest(".ad-media");
        if (frame) frame.classList.add("is-empty");
        img.remove();
      });
    });
    board.querySelectorAll(".ad-verify").forEach(function (button) {
      button.addEventListener("click", function () { verifyOne(button); });
    });
  }

  function renderAds(payload) {
    const ads = payload.ads || [];
    state.total = num(payload.total);
    const board = $("adBoard");
    if (!ads.length) {
      board.innerHTML = '<div class="empty-state"><strong>No ads match these filters.</strong>Ask for a niche below to harvest directly from Meta, or clear the filters.</div>';
    } else {
      board.innerHTML = ads.map(adCard).join("");
      wireMedia(board);
    }
    const pages = Math.max(1, Math.ceil(state.total / PAGE_SIZE));
    $("pageLabel").textContent = "Page " + state.page + " / " + pages;
    $("pagePrev").disabled = state.page <= 1;
    $("pageNext").disabled = state.page >= pages;
    $("tabAds").textContent = "(" + fmt(state.total) + ")";
    $("boardFoot").textContent = state.total
      ? "Showing " + ((state.page - 1) * PAGE_SIZE + 1) + "–" + Math.min(state.page * PAGE_SIZE, state.total) + " of " + fmt(state.total)
      : "No records";
    $("resultsMeta").textContent = state.total + " ad record(s) · every row verified at ingestion from Meta's own payload.";
  }

  // ---------------------------------------------------------------- overview
  function productRow(product, index) {
    const score = num(product.top_score);
    return '<div class="rank-row">' +
      '<span class="rank-index">' + (index + 1) + "</span>" +
      '<div class="rank-body"><strong title="' + esc(product.product_name) + '">' + esc(product.product_name) + "</strong>" +
      '<small>' + esc(product.page_name || "Unnamed advertiser") + " · " + fmt(product.active_ads) + " active ad(s)</small></div>" +
      '<span class="score-badge" data-band="' + band(score) + '">Score ' + score + "</span></div>";
  }

  function merchantRow(brand) {
    const score = num(brand.scale_score);
    return '<div class="rank-row">' +
      '<span class="rank-crest" aria-hidden="true">' + esc(String(brand.page_name || "?").slice(0, 1).toUpperCase()) + "</span>" +
      '<div class="rank-body"><strong title="' + esc(brand.page_name) + '">' + esc(brand.page_name || "Unnamed advertiser") + "</strong>" +
      '<small>' + esc(brand.shopify_domain || ("page " + brand.page_id)) + "</small></div>" +
      '<span class="count-badge">' + fmt(brand.active_ads) + " ads</span>" +
      (num(score) ? '<span class="score-badge" data-band="' + band(score) + '">' + score + "</span>" : "") + "</div>";
  }

  function renderOverview() {
    const products = (state.products && state.products.products) || [];
    const merchants = (state.brands && state.brands.brands) || [];
    $("overviewProducts").innerHTML = products.length
      ? products.slice(0, 6).map(productRow).join("")
      : '<p class="empty-state">No product URLs captured yet.</p>';
    $("overviewMerchants").innerHTML = merchants.length
      ? merchants.slice(0, 6).map(merchantRow).join("")
      : '<p class="empty-state">No merchants identified yet.</p>';
    $("overviewMerchantTotal").textContent = fmt((state.brands && state.brands.total) || 0) + " merchants";
    $("tabProducts").textContent = "(" + fmt((state.products && state.products.total) || 0) + ")";
    $("tabStores").textContent = "(" + fmt((state.stores && state.stores.total) || 0) + ")";
  }

  function renderProducts(payload) {
    const rows = payload.products || [];
    $("productsTotal").textContent = fmt(payload.total) + " products";
    $("productsMeta").textContent = rows.length
      ? fmt(payload.total) + " product URL(s) extracted from verified landing pages."
      : "No product URLs captured yet.";
    $("productRows").innerHTML = rows.length ? rows.map(function (product) {
      return "<tr><td class=\"advertiser-cell\"><span class=\"advertiser-name\" title=\"" + esc(product.product_name) + "\">" + esc(product.product_name) + "</span>" +
        "<span class=\"advertiser-sub\">" + esc(product.landing_url) + "</span></td>" +
        "<td><a class=\"text-link\" href=\"" + esc(product.landing_url) + "\" target=\"_blank\" rel=\"noopener noreferrer\">" + esc(product.page_name || "—") + " ↗</a></td>" +
        '<td class="numeric">' + fmt(product.active_ads) + "</td>" +
        '<td><span class="brand-score" data-band="' + band(product.top_score) + '">' + num(product.top_score) + "</span></td>" +
        '<td class="mono">' + num(product.avg_days).toFixed(1) + "d</td>" +
        "<td>" + (num(product.shopify_detected) ? '<span class="chip shopify">Shopify</span>' : '<span class="muted">—</span>') + "</td>" +
        '<td><a class="text-link" href="' + esc(product.meta_ad_library_url) + '" target="_blank" rel="noopener noreferrer">Meta ↗</a></td></tr>';
    }).join("") : '<tr><td colspan="7"><div class="empty-state"><strong>No products extracted yet.</strong>Harvest ads with landing pages to populate this view.</div></td></tr>';
    $("tabProducts").textContent = "(" + fmt(payload.total) + ")";
  }

  function renderStores(payload) {
    const rows = payload.stores || [];
    $("storesTotal").textContent = fmt(payload.total) + " storefronts";
    $("storesMeta").textContent = rows.length
      ? fmt(payload.total) + " storefront(s) with active ads in this research."
      : "No storefront domains identified yet.";
    $("storeRows").innerHTML = rows.length ? rows.map(function (store) {
      return "<tr><td class=\"advertiser-cell\"><span class=\"advertiser-name\" title=\"" + esc(store.domain) + "\">" + esc(store.domain) + "</span>" +
        "<span class=\"advertiser-sub\">" + esc(store.page_name || "Unnamed advertiser") + "</span></td>" +
        '<td class="numeric">' + fmt(store.merchants) + "</td>" +
        '<td class="numeric">' + fmt(store.ads) + "</td>" +
        '<td><span class="brand-score" data-band="' + band(store.top_score) + '">' + num(store.top_score) + "</span></td>" +
        '<td class="mono">' + num(store.avg_days).toFixed(1) + "d</td>" +
        "<td>" + (num(store.shopify_detected) ? '<span class="chip shopify">Shopify Verified</span>' : '<span class="chip">Landing domain</span>') + "</td></tr>";
    }).join("") : '<tr><td colspan="6"><div class="empty-state"><strong>No storefronts yet.</strong>Harvest ads that link to a shop to populate this view.</div></td></tr>';
    $("tabStores").textContent = "(" + fmt(payload.total) + ")";
  }

  function renderEvidence(payload) {
    const rows = payload.evidence || [];
    $("evidenceTotal").textContent = fmt(payload.total) + " records";
    $("evidenceMeta").textContent = rows.length
      ? "Showing " + rows.length + " of " + fmt(payload.total) + " native proof row(s)."
      : "No evidence rows stored yet.";
    $("evidenceRows").innerHTML = rows.length ? rows.map(function (row) {
      return '<tr><td class="mono">' + esc(row.ad_archive_id) + "</td>" +
        "<td>" + esc(row.page_name || "—") + "</td>" +
        '<td class="mono">' + esc(row.page_id || "—") + "</td>" +
        "<td>" + esc(row.country || "—") + "</td>" +
        "<td>" + (String(row.verification_status).toUpperCase() === DIRECT_STATUS
          ? '<span class="chip shopify">Direct Meta Verified</span>'
          : '<span class="chip muted">' + esc(row.verification_status) + "</span>") + "</td>" +
        '<td class="mono">' + esc(dateText(row.verified_at)) + "</td>" +
        '<td><a class="text-link" href="' + esc(row.meta_ad_library_url) + '" target="_blank" rel="noopener noreferrer">Meta ↗</a></td></tr>';
    }).join("") : '<tr><td colspan="7"><div class="empty-state"><strong>No evidence yet.</strong>Every ingested ad writes one proof row here.</div></td></tr>';
  }

  function renderSummary(stats) {
    const products = (state.products && state.products.total) || 0;
    const stores = (state.stores && state.stores.total) || 0;
    const countries = (stats.country_counts || []).map(function (row) { return row.country; }).filter(Boolean);
    $("summaryCopy").innerHTML =
      "<p>This research holds <b>" + fmt(stats.total) + "</b> ad record(s) ingested directly from Meta's Ad Library GraphQL response" +
      (countries.length ? " across <b>" + esc(countries.join(", ")) + "</b>" : "") + ".</p>" +
      "<p><b>" + fmt(stats.verified) + "</b> record(s) are <b>Direct Meta Verified</b> and <b>" + fmt(stats.ended) + "</b> have ended on Meta. " +
      "The vault identifies <b>" + fmt(stats.brands) + "</b> advertiser page(s), extracts <b>" + fmt(products) + "</b> landing product URL(s) " +
      "and confirms <b>" + fmt(stats.shopify_ads) + "</b> ad(s) on <b>" + fmt(stores) + "</b> Shopify storefront(s).</p>" +
      "<p>Average longevity is <b>" + num(stats.avg_days).toFixed(1) + " days</b>, with a top Ad Scale Score of <b>" + fmt(stats.top_score) + "/100</b>. " +
      "Every claim links back to its <code>ad_archive_id</code> on facebook.com/ads/library.</p>";
    $("summaryFacts").innerHTML = [
      ["Active ads", fmt(stats.verified)],
      ["Merchants", fmt(stats.brands)],
      ["Products", fmt(products)],
      ["Shopify verified", fmt(stats.shopify_ads)],
      ["Observed ads", fmt(stats.total)],
      ["Data queried", fmt(stats.queried)],
      ["Avg longevity", num(stats.avg_days).toFixed(1) + "d"],
      ["Last verified", dateText(stats.last_verified)],
    ].map(function (pair) {
      return '<div class="summary-fact"><span>' + esc(pair[0]) + "</span><strong>" + esc(pair[1]) + "</strong></div>";
    }).join("");
    $("summaryMeta").textContent = "Generated from " + fmt(stats.total) + " stored native record(s) · " + dateText(stats.last_verified);
  }

  // ---------------------------------------------------------------- loaders
  async function getJson(path) {
    const response = await fetch(api(path), { cache: "no-store" });
    if (!response.ok) throw new Error(path.split("?")[0] + " returned " + response.status);
    return response.json();
  }

  async function loadStats() {
    try {
      const stats = await getJson("/stats");
      state.stats = stats;
      $("kpiActive").textContent = fmt(stats.verified);
      $("kpiMerchants").textContent = fmt(stats.brands);
      $("kpiProducts").textContent = fmt(stats.products);
      $("kpiShopify").textContent = fmt(stats.shopify_ads);
      $("kpiObserved").textContent = fmt(stats.total);
      $("kpiData").textContent = fmt(stats.queried);
      $("tabAds").textContent = "(" + fmt(stats.verified) + ")";
      buildCountryOptions(stats.country_counts || []);
      renderCountryChips();
      const run = (stats.runs || [])[0];
      if (run) {
        $("runTitle").textContent = run.query || (run.kind === "verify" ? "Native re-verification" : "All fashion ads · all markets");
        $("runId").textContent = String(run.id || "").slice(0, 18);
        const status = String(run.status || "completed").toUpperCase();
        const pill = $("runStatus");
        pill.className = "state-badge " + (status === "RUNNING" ? "running" : status === "COMPLETED" ? "verified" : "stopped");
        pill.querySelector("span").textContent = status;
      }
      if (state.tab === "summary") renderSummary(stats);
    } catch (error) { /* stats are non-critical */ }
  }

  async function loadOverviewData() {
    const params = filterParams();
    try {
      const [products, brands, stores] = await Promise.all([
        getJson("/products?" + params.toString()),
        getJson("/brands?" + params.toString()),
        getJson("/stores?" + params.toString()),
      ]);
      state.products = products;
      state.brands = brands;
      state.stores = stores;
      renderOverview();
    } catch (error) {
      $("overviewProducts").innerHTML = '<p class="empty-state">' + esc(error.message) + "</p>";
    }
  }

  async function loadAds() {
    const params = filterParams();
    params.set("sort", state.sort);
    params.set("limit", String(PAGE_SIZE));
    params.set("offset", String((state.page - 1) * PAGE_SIZE));
    try {
      renderAds(await getJson("/ads?" + params.toString()));
    } catch (error) {
      $("resultsMeta").textContent = "Could not load the vault: " + error.message;
    }
  }

  async function loadProducts() {
    try { renderProducts(await getJson("/products?" + filterParams().toString())); }
    catch (error) { $("productsMeta").textContent = error.message; }
  }

  async function loadStores() {
    try { renderStores(await getJson("/stores?" + filterParams().toString())); }
    catch (error) { $("storesMeta").textContent = error.message; }
  }

  async function loadEvidence() {
    try { renderEvidence(await getJson("/evidence?" + filterParams().toString())); }
    catch (error) { $("evidenceMeta").textContent = error.message; }
  }

  function loadTab() {
    activeFilterNote();
    if (state.tab === "ads") return loadAds();
    if (state.tab === "products") return loadProducts();
    if (state.tab === "stores") return loadStores();
    if (state.tab === "evidence") return loadEvidence();
    if (state.tab === "summary") { if (state.stats) renderSummary(state.stats); return Promise.resolve(); }
    return loadOverviewData();
  }

  function setTab(tab) {
    state.tab = tab;
    document.querySelectorAll(".tab").forEach(function (button) {
      const on = button.dataset.tab === tab;
      button.classList.toggle("is-on", on);
      button.setAttribute("aria-selected", on ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach(function (panel) {
      panel.hidden = panel.dataset.panel !== tab;
    });
    loadTab();
  }

  function refreshAll() {
    state.page = 1;
    loadStats();
    loadTab();
    if (state.tab !== "overview") loadOverviewData();
  }

  async function verifyOne(button) {
    const adId = button.getAttribute("data-ad");
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Checking Meta…";
    try {
      const response = await fetch(api("/verify-now"), {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ad_archive_id: adId }),
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "Verification failed");
      button.textContent = data.updated ? "Updated" : "Unchanged";
      loadStats();
      loadTab();
    } catch (error) {
      button.textContent = "Failed";
    } finally {
      setTimeout(function () { button.disabled = false; button.textContent = original; }, 2600);
    }
  }

  // ---------------------------------------------------------------- sidebar
  const shell = $("appShell");
  function setCollapsed(collapsed) {
    shell.classList.toggle("is-collapsed", collapsed);
    $("collapseSidebar").setAttribute("aria-expanded", collapsed ? "false" : "true");
    try { localStorage.setItem("adintel.sidebar", collapsed ? "1" : "0"); } catch (e) { /* ignore */ }
  }
  try { if (localStorage.getItem("adintel.sidebar") === "1") setCollapsed(true); } catch (e) { /* ignore */ }
  $("collapseSidebar").addEventListener("click", function () { setCollapsed(!shell.classList.contains("is-collapsed")); });

  $("historyBtn").addEventListener("click", function () {
    setCollapsed(false);
    const list = $("recentResearch");
    list.scrollIntoView({ block: "nearest", behavior: "smooth" });
    list.classList.remove("is-flash");
    void list.offsetWidth;
    list.classList.add("is-flash");
  });

  document.querySelectorAll(".recent-item[data-query]").forEach(function (item) {
    item.addEventListener("click", function () {
      const query = item.getAttribute("data-query");
      if (!query) return;
      $("askInput").value = query;
      $("askForm").requestSubmit();
    });
  });

  document.querySelectorAll(".mode-pill").forEach(function (pill) {
    pill.addEventListener("click", function () {
      state.mode = pill.dataset.mode;
      document.querySelectorAll(".mode-pill").forEach(function (other) {
        other.classList.toggle("is-on", other === pill);
      });
      const demo = state.mode === "demo";
      $("askHint").textContent = demo ? "Demo Mode · harvesting paused" : "Direct Meta GraphQL";
      $("askSubmit").disabled = demo;
      $("askInput").placeholder = demo
        ? "Demo Mode — switch to Live Meta to harvest new ads from the Ad Library..."
        : "Ask anything about fashion ads, brands, or products (e.g. Find hoodies streetwear in FR, US)...";
      $("startHarvest").disabled = demo;
      document.querySelectorAll(".btn-verify, #startVerify").forEach(function (button) { button.disabled = demo; });
    });
  });

  // ---------------------------------------------------------------- filters
  $("countryChips").addEventListener("click", function (event) {
    const chip = event.target.closest(".country-chip");
    if (!chip) return;
    state.countries = state.countries.filter(function (code) { return code !== chip.dataset.code; });
    buildCountryOptions((state.stats && state.stats.country_counts) || []);
    refreshAll();
  });

  $("countryAdd").addEventListener("change", function () {
    const code = this.value;
    if (!code) return;
    if (state.countries.indexOf(code) < 0) state.countries = state.countries.concat(code);
    this.value = "";
    buildCountryOptions((state.stats && state.stats.country_counts) || []);
    refreshAll();
  });

  document.querySelectorAll("#daysPills .pill").forEach(function (button) {
    button.addEventListener("click", function () {
      document.querySelectorAll("#daysPills .pill").forEach(function (other) { other.classList.remove("is-on"); });
      button.classList.add("is-on");
      $("customDays").value = "";
      state.days = num(button.dataset.days);
      refreshAll();
    });
  });

  $("applyCustomDays").addEventListener("click", function () {
    state.days = Math.max(0, num($("customDays").value));
    document.querySelectorAll("#daysPills .pill").forEach(function (other) { other.classList.remove("is-on"); });
    refreshAll();
  });

  $("categorySelect").addEventListener("change", function () {
    state.status = this.value;
    $("activeOnly").checked = state.status === "verified";
    refreshAll();
  });

  $("activeOnly").addEventListener("change", function () {
    state.status = this.checked ? "verified" : "all";
    $("categorySelect").value = state.status;
    refreshAll();
  });

  let searchTimer = null;
  $("vaultSearch").addEventListener("input", function () {
    clearTimeout(searchTimer);
    const value = this.value.trim();
    searchTimer = setTimeout(function () { state.q = value; refreshAll(); }, 260);
  });

  $("sortBy").addEventListener("change", function () { state.sort = this.value; state.page = 1; loadAds(); });
  $("pagePrev").addEventListener("click", function () { state.page = Math.max(1, state.page - 1); loadAds(); });
  $("pageNext").addEventListener("click", function () { state.page += 1; loadAds(); });

  document.querySelectorAll(".tab").forEach(function (button) {
    button.addEventListener("click", function () { setTab(button.dataset.tab); });
  });

  $("clearFilters").addEventListener("click", function () {
    state.days = 0; state.countries = []; state.q = ""; state.status = "all"; state.page = 1; state.shopify = false;
    $("vaultSearch").value = ""; $("customDays").value = ""; $("categorySelect").value = "all"; $("activeOnly").checked = false;
    document.querySelectorAll("#daysPills .pill").forEach(function (other) {
      other.classList.toggle("is-on", other.dataset.days === "0");
    });
    buildCountryOptions((state.stats && state.stats.country_counts) || []);
    refreshAll();
  });

  function exportUrl(format) {
    const params = filterParams();
    params.set("format", format);
    return api("/export?" + params.toString());
  }
  $("exportCsv").addEventListener("click", function () { window.location = exportUrl("csv"); });
  $("exportJson").addEventListener("click", function () { window.location = exportUrl("json"); });

  // ---------------------------------------------------------------- ask bar
  function parseAsk(text) {
    const codes = [];
    let query = String(text || "").trim();
    query = query.replace(/\b(?:in|for)\s+((?:[A-Za-z]{2}\s*,\s*)+[A-Za-z]{2})\b/g, function (match, list) {
      list.split(",").forEach(function (code) {
        code = code.trim().toUpperCase();
        if (/^[A-Z]{2}$/.test(code) && codes.indexOf(code) < 0) codes.push(code);
      });
      return " ";
    });
    query = query.replace(/\s+/g, " ").replace(/^[\s,.-]+|[\s,.-]+$/g, "");
    return { query: query, countries: codes };
  }

  function startAskHarvest(text) {
    if (state.mode === "demo") return;
    const parsed = parseAsk(text);
    if (!parsed.query) {
      $("askProgress").hidden = false;
      $("askProgressText").textContent = "Ask for a niche first — for example “linen dress in FR, US”.";
      return;
    }
    const countries = parsed.countries.length ? parsed.countries : (state.countries.length ? state.countries : ["US"]);
    const payload = {
      countries: countries.join(","),
      query: parsed.query,
      limit: 60,
      min_days: state.days || 0,
    };
    $("askSubmit").disabled = true;
    $("askProgress").hidden = false;
    $("askProgressText").textContent = "Starting direct Meta harvest for “" + parsed.query + "” · " + countries.join(", ") + "…";
    $("askFill").style.width = "4%";
    fetch(api("/harvest"), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    }).then(function (response) {
      return response.json().then(function (data) { return { ok: response.ok, data: data }; });
    }).then(function (result) {
      if (!result.ok || !result.data.ok) throw new Error(result.data.error || "Could not start the harvest.");
      state.running = true;
      state.jobId = result.data.job_id;
      $("runTitle").textContent = parsed.query;
      $("runId").textContent = String(result.data.job_id || "").slice(0, 18);
      setTab("ads");
      pollJob();
    }).catch(function (error) {
      $("askProgressText").textContent = error.message;
      $("askFill").style.width = "0%";
    }).finally(function () {
      if (state.mode !== "demo") $("askSubmit").disabled = false;
    });
  }

  $("askForm").addEventListener("submit", function (event) {
    event.preventDefault();
    startAskHarvest($("askInput").value);
  });

  $("askStop").addEventListener("click", function () {
    fetch(api("/job/stop"), { method: "POST" }).catch(function () { /* ignore */ });
  });

  // ---------------------------------------------------------------- drawer
  const drawer = $("harvestDrawer");
  const scrim = $("drawerScrim");

  function openDrawer() {
    if (!drawer) return;
    drawer.hidden = false;
    scrim.hidden = false;
    document.body.classList.add("drawer-open");
    const close = $("closeHarvest");
    if (close) close.focus({ preventScroll: true });
  }

  function closeDrawer() {
    if (!drawer) return;
    drawer.hidden = true;
    scrim.hidden = true;
    document.body.classList.remove("drawer-open");
  }

  $("newResearch").addEventListener("click", openDrawer);
  ["closeHarvest", "cancelHarvest"].forEach(function (id) {
    if ($(id)) $(id).addEventListener("click", closeDrawer);
  });
  if (scrim) scrim.addEventListener("click", closeDrawer);
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && drawer && !drawer.hidden) closeDrawer();
  });

  // ---------------------------------------------------------------- job monitor
  function progressText(progress) {
    if (!progress) return "";
    const parts = [];
    if (progress.phase) parts.push(progress.phase);
    if (progress.current) parts.push(progress.current);
    if (progress.countries_total) parts.push(progress.countries_done + "/" + progress.countries_total + " target(s)");
    if (progress.ads) parts.push(fmt(progress.ads) + " ad(s)");
    return parts.join(" · ");
  }

  function renderJob(data) {
    const job = data.job;
    state.running = Boolean(data.running);
    if (!job) {
      $("jobCard").hidden = true;
      if (!state.running) { $("askProgress").hidden = true; $("askFill").style.width = "0%"; }
      return;
    }
    state.jobId = job.id;
    const total = Math.max(1, num(job.progress && job.progress.countries_total));
    const done = num(job.progress && job.progress.countries_done);
    const percent = state.running ? Math.min(99, Math.round((done / total) * 100)) : 100;
    $("jobCard").hidden = false;
    $("jobTitle").textContent = (job.kind === "verify" ? "Re-verification" : "Direct Meta harvest") + " · " + job.status;
    $("jobMeta").textContent = job.id;
    $("jobFill").style.width = percent + "%";
    $("jobProgress").textContent = progressText(job.progress) + (job.message ? " — " + job.message : "");
    const log = $("jobLog");
    const lines = (data.log || []).map(function (entry) { return entry.at + "  " + entry.text; }).join("\n");
    if (lines !== log.textContent) { log.textContent = lines || "Waiting for job output…"; log.scrollTop = log.scrollHeight; }
    $("startHarvest").disabled = state.running || state.mode === "demo";
    $("stopJob").hidden = !state.running;
    $("askProgress").hidden = false;
    $("askFill").style.width = (state.running ? Math.max(4, percent) : 100) + "%";
    $("askProgressText").textContent = state.running
      ? "Harvesting “" + ($("runTitle").textContent || "research") + "” · " + (progressText(job.progress) || "working…")
      : "Harvest " + job.status + " · " + (job.message || (progressText(job.progress) || "done"));
    $("askStop").hidden = !state.running;
    const pill = $("runStatus");
    pill.className = "state-badge " + (state.running ? "running" : "verified");
    pill.querySelector("span").textContent = state.running ? "RUNNING" : String(job.status || "completed").toUpperCase();
    if (state.running && !state.autoOpened && drawer.hidden) { state.autoOpened = true; openDrawer(); }
    if (state.wasRunning && !state.running) {
      state.autoOpened = false;
      loadStats();
      loadOverviewData();
      loadTab();
    }
    state.wasRunning = state.running;
  }

  async function pollJob() {
    try {
      const response = await fetch(api("/job"), { cache: "no-store" });
      if (response.ok) renderJob(await response.json());
    } catch (error) { /* keep polling */ }
    clearTimeout(state.timer);
    state.timer = setTimeout(pollJob, state.running ? 2000 : 9000);
  }

  $("harvestForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    if (state.mode === "demo") {
      $("harvestError").textContent = "Demo Mode is on. Switch to Live Meta to harvest.";
      return;
    }
    $("harvestError").textContent = "";
    $("startHarvest").disabled = true;
    const payload = {
      countries: $("harvestCountries").value,
      query: $("harvestQuery").value.trim(),
      page_ids: $("harvestPages").value.trim(),
      limit: num($("harvestLimit").value) || 60,
      min_days: num($("harvestDays").value) || 0,
    };
    try {
      const response = await fetch(api("/harvest"), { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "Could not start the harvest.");
      state.running = true;
      if (payload.query) $("runTitle").textContent = payload.query;
      $("jobCard").hidden = false;
      setTab("ads");
      pollJob();
    } catch (error) {
      $("harvestError").textContent = error.message;
    } finally {
      $("startHarvest").disabled = state.running;
    }
  });

  $("startVerify").addEventListener("click", async function () {
    this.disabled = true;
    try {
      const response = await fetch(api("/verify"), { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limit: 25 }) });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || "Could not start verification.");
      state.running = true;
      $("jobCard").hidden = false;
      pollJob();
    } catch (error) {
      $("verifyNote").textContent = error.message;
    } finally {
      this.disabled = state.mode === "demo";
    }
  });

  $("stopJob").addEventListener("click", async function () {
    this.disabled = true;
    try { await fetch(api("/job/stop"), { method: "POST" }); } catch (error) { /* ignore */ }
    this.disabled = false;
  });

  document.body.classList.add("has-ask-dock");
  renderCountryChips();
  loadStats();
  loadOverviewData();
  setTab("overview");
  pollJob();
  setInterval(function () { if (!state.running) loadStats(); }, 20000);
})();
