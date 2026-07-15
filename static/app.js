(() => {
  const views = {
    form: document.getElementById("view-form"),
    loading: document.getElementById("view-loading"),
    error: document.getElementById("view-error"),
    dashboard: document.getElementById("view-dashboard"),
  };
  const btnNewSearch = document.getElementById("btn-new-search");
  const btnTryAgain = document.getElementById("btn-try-again");
  const searchForm = document.getElementById("search-form");
  const formError = document.getElementById("form-error");
  const progressLog = document.getElementById("progress-log");
  const elapsedTimeEl = document.getElementById("elapsed-time");
  const errorMessageEl = document.getElementById("error-message");

  const statRow = document.getElementById("stat-row");
  const leadsGrid = document.getElementById("leads-grid");
  const emptyState = document.getElementById("empty-state");
  const resultsCount = document.getElementById("results-count");
  const btnDownload = document.getElementById("btn-download");
  const searchName = document.getElementById("search-name");
  const searchWebsite = document.getElementById("search-website");
  const searchPhone = document.getElementById("search-phone");
  const filterClass = document.getElementById("filter-class");
  const sortBy = document.getElementById("sort-by");
  const leadCardTemplate = document.getElementById("lead-card-template");

  let pollTimer = null;
  let elapsedTimer = null;
  let elapsedSeconds = 0;
  let currentJobId = null;
  let allLeads = [];

  const CLASS_LABELS = { hot: "🔥 Hot", warm: "🟠 Warm", cold: "❄️ Cold" };
  const SOCIAL_LABELS = {
    facebook: "Facebook",
    instagram: "Instagram",
    twitter_x: "X / Twitter",
    linkedin: "LinkedIn",
    youtube: "YouTube",
    whatsapp: "WhatsApp",
  };

  function showView(name) {
    Object.entries(views).forEach(([key, el]) => {
      el.hidden = key !== name;
    });
    btnNewSearch.hidden = name === "form";
  }

  function resetToForm() {
    stopPolling();
    currentJobId = null;
    allLeads = [];
    formError.hidden = true;
    showView("form");
  }

  btnNewSearch.addEventListener("click", resetToForm);
  btnTryAgain.addEventListener("click", resetToForm);

  searchForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    formError.hidden = true;

    const formData = new FormData(searchForm);
    const payload = {
      category: formData.get("category"),
      keyword: formData.get("keyword"),
      area: formData.get("area"),
      city: formData.get("city"),
      state: formData.get("state"),
      country: formData.get("country"),
      target_count: formData.get("target_count"),
    };

    try {
      const resp = await fetch("/api/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok) {
        formError.textContent = data.error || "Could not start the search.";
        formError.hidden = false;
        return;
      }
      currentJobId = data.job_id;
      startLoading();
    } catch (err) {
      formError.textContent = "Could not reach the server. Is app.py running?";
      formError.hidden = false;
    }
  });

  function startLoading() {
    progressLog.textContent = "";
    elapsedSeconds = 0;
    elapsedTimeEl.textContent = "0s";
    showView("loading");

    elapsedTimer = setInterval(() => {
      elapsedSeconds += 1;
      elapsedTimeEl.textContent =
        elapsedSeconds < 60
          ? `${elapsedSeconds}s`
          : `${Math.floor(elapsedSeconds / 60)}m ${elapsedSeconds % 60}s`;
    }, 1000);

    pollTimer = setInterval(pollStatus, 1500);
    pollStatus();
  }

  function stopPolling() {
    if (pollTimer) clearInterval(pollTimer);
    if (elapsedTimer) clearInterval(elapsedTimer);
    pollTimer = null;
    elapsedTimer = null;
  }

  async function pollStatus() {
    if (!currentJobId) return;
    try {
      const resp = await fetch(`/api/status/${currentJobId}`);
      const data = await resp.json();

      if (data.log) {
        progressLog.textContent = data.log.join("\n");
        progressLog.scrollTop = progressLog.scrollHeight;
      }

      if (data.status === "done") {
        stopPolling();
        allLeads = data.leads || [];
        btnDownload.href = `/api/download/${currentJobId}`;
        renderDashboard();
        showView("dashboard");
      } else if (data.status === "error") {
        stopPolling();
        errorMessageEl.textContent = data.error || "The scraper failed unexpectedly.";
        showView("error");
      }
    } catch (err) {
      // transient network hiccup while polling — keep trying, don't derail the run
    }
  }

  function classifyCounts(leads) {
    const counts = { hot: 0, warm: 0, cold: 0 };
    leads.forEach((l) => counts[l.lead_class]++);
    return counts;
  }

  function renderStatRow(leads) {
    const counts = classifyCounts(leads);
    const avgScore = leads.length
      ? Math.round(leads.reduce((sum, l) => sum + (l.lead_score || 0), 0) / leads.length)
      : 0;

    const tiles = [
      { label: "Total leads", value: leads.length, cls: "" },
      { label: "🔥 Hot leads", value: counts.hot, cls: "hot" },
      { label: "🟠 Warm leads", value: counts.warm, cls: "warm" },
      { label: "❄️ Cold leads", value: counts.cold, cls: "cold" },
      { label: "Average lead score", value: avgScore, cls: "" },
    ];

    statRow.innerHTML = tiles
      .map(
        (t) => `
        <div class="stat-tile ${t.cls}">
          <div class="stat-label">${t.label}</div>
          <div class="stat-value">${t.value}</div>
        </div>`
      )
      .join("");
  }

  function matchesFilters(lead) {
    const nameQ = searchName.value.trim().toLowerCase();
    const siteQ = searchWebsite.value.trim().toLowerCase();
    const phoneQ = searchPhone.value.trim().toLowerCase();
    const classQ = filterClass.value;

    if (nameQ && !lead.title.toLowerCase().includes(nameQ)) return false;
    if (siteQ && !lead.website.toLowerCase().includes(siteQ)) return false;
    if (phoneQ && !lead.phone.toLowerCase().includes(phoneQ)) return false;
    if (classQ !== "all" && lead.lead_class !== classQ) return false;
    return true;
  }

  function sortLeads(leads) {
    const key = sortBy.value;
    return [...leads].sort((a, b) => {
      const av = a[key] ?? -1;
      const bv = b[key] ?? -1;
      // Lead score is inverted: a LOW score is a hotter lead, so ascending
      // order here shows Hot leads first, then Warm, then Cold.
      return key === "lead_score" ? av - bv : bv - av;
    });
  }

  function buildLeadCard(lead) {
    const node = leadCardTemplate.content.cloneNode(true);
    const card = node.querySelector(".lead-card");
    card.classList.add(lead.lead_class);

    node.querySelector(".lead-title").textContent = lead.title || "Untitled business";

    const badge = node.querySelector(".badge");
    badge.classList.add(lead.lead_class);
    badge.textContent = CLASS_LABELS[lead.lead_class] || lead.lead_class;

    node.querySelector(".score-fill").style.width = `${Math.max(0, Math.min(100, lead.lead_score))}%`;
    node.querySelector(".score-value").textContent = `${lead.lead_score}/100`;

    const ratingRow = node.querySelector(".rating-row");
    if (lead.rating != null) {
      const reviewsText = lead.reviews != null ? ` (${lead.reviews.toLocaleString()} reviews)` : "";
      ratingRow.querySelector(".rating-value").textContent = `${lead.rating.toFixed(1)} ★${reviewsText}`;
    } else {
      ratingRow.classList.add("empty");
      ratingRow.querySelector(".rating-value").textContent = "Not available";
    }

    const phoneRow = node.querySelector(".phone-row");
    if (lead.phone) {
      phoneRow.querySelector(".phone-value").innerHTML = `<a href="tel:${lead.phone}">${lead.phone}</a>`;
    } else {
      phoneRow.classList.add("empty");
      phoneRow.querySelector(".phone-value").textContent = "Not available";
    }

    const websiteRow = node.querySelector(".website-row");
    if (lead.website) {
      const href = lead.website.startsWith("http") ? lead.website : `https://${lead.website}`;
      websiteRow.querySelector(".website-value").innerHTML =
        `<a href="${href}" target="_blank" rel="noopener">${lead.website}</a>`;
    } else {
      websiteRow.classList.add("empty");
      websiteRow.querySelector(".website-value").textContent = "Not available";
    }

    const emailRow = node.querySelector(".email-row");
    if (lead.email) {
      emailRow.querySelector(".email-value").innerHTML = `<a href="mailto:${lead.email}">${lead.email}</a>`;
    } else {
      emailRow.classList.add("empty");
      emailRow.querySelector(".email-value").textContent = "Not available";
    }

    const addressRow = node.querySelector(".address-row");
    addressRow.querySelector(".address-value").textContent = lead.address || "Not available";
    if (!lead.address) addressRow.classList.add("empty");

    const socialsEl = node.querySelector(".lead-socials");
    Object.entries(lead.socials || {}).forEach(([key, url]) => {
      if (!url) return;
      const a = document.createElement("a");
      a.className = "social-pill";
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
      a.textContent = SOCIAL_LABELS[key] || key;
      socialsEl.appendChild(a);
    });

    const mapsLink = node.querySelector(".maps-link");
    if (lead.maps_url) {
      mapsLink.href = lead.maps_url;
    } else {
      mapsLink.style.display = "none";
    }

    return node;
  }

  function renderDashboard() {
    renderStatRow(allLeads);
    renderLeadsGrid();
  }

  function renderLeadsGrid() {
    const filtered = sortLeads(allLeads.filter(matchesFilters));

    resultsCount.textContent = `Showing ${filtered.length} of ${allLeads.length} leads`;
    leadsGrid.innerHTML = "";
    emptyState.hidden = filtered.length !== 0;

    const fragment = document.createDocumentFragment();
    filtered.forEach((lead) => fragment.appendChild(buildLeadCard(lead)));
    leadsGrid.appendChild(fragment);
  }

  [searchName, searchWebsite, searchPhone].forEach((input) =>
    input.addEventListener("input", renderLeadsGrid)
  );
  filterClass.addEventListener("change", renderLeadsGrid);
  sortBy.addEventListener("change", renderLeadsGrid);
})();
