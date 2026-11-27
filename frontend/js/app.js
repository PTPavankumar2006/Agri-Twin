// AgriTwin-RAG Dashboard - Main Application Controller
// Synchronizes Real-Time UI with Centralized FarmState, Activity, Risk & System Health
// Strictly NO mock data, NO invented values, NO fake charts

function formatLocalTimestamp(isoStr) {
  if (!isoStr) return "Unavailable";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  return d.toLocaleString("en-IN", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text == null ? "" : String(text);
  return div.innerHTML;
}

function initDashboard() {
  const user = JSON.parse(localStorage.getItem("currentUser") || "null") || {
    name: "Farmer",
    avatar: "F",
  };

  const heroFarmerName = document.getElementById("heroFarmerName");
  if (heroFarmerName) heroFarmerName.textContent = user.name || "Farmer";

  const heroCurrentDate = document.getElementById("heroCurrentDate");
  if (heroCurrentDate) {
    heroCurrentDate.textContent = new Date().toLocaleDateString("en-IN", {
      weekday: "short",
      day: "2-digit",
      month: "short",
      year: "numeric",
    });
  }

  const userNameEl = document.getElementById("userName");
  const userAvatarEl = document.getElementById("userAvatar");
  const topbarNameEl = document.getElementById("topbarName");
  const topbarAvatarEl = document.getElementById("topbarAvatar");
  const initial = (user.avatar || (user.name || "F").charAt(0)).toUpperCase();

  if (userNameEl) userNameEl.textContent = user.name || "Farmer";
  if (userAvatarEl) userAvatarEl.textContent = initial;
  if (topbarNameEl) topbarNameEl.textContent = user.name || "Farmer";
  if (topbarAvatarEl) topbarAvatarEl.textContent = initial;

  setActiveNavigation();
  setupGlobalInteractions();

  if (typeof FarmState !== "undefined") {
    FarmState.subscribe(renderDashboardState);
    renderDashboardState(FarmState.get());
  }

  loadDashboardActivityAndReports();
  loadDashboardRiskSummary();
  loadDashboardHealth(false);
}

async function loadDashboardActivityAndReports() {
  const countEl = document.getElementById("dashReportsCount");
  const dateEl = document.getElementById("dashReportsDate");
  const listEl = document.getElementById("dashActivityList");

  try {
    if (typeof API === "undefined") return;
    const [actRes, repRes] = await Promise.all([
      typeof API.getDashboardActivity === "function" ? API.getDashboardActivity() : Promise.resolve(null),
      typeof API.getReportsHistory === "function" ? API.getReportsHistory() : Promise.resolve(null),
    ]);

    const reports = repRes && repRes.success && Array.isArray(repRes.reports) ? repRes.reports : [];
    const reportsCount = actRes && typeof actRes.reports_count === "number" ? actRes.reports_count : reports.length;
    const latestReportAt = (actRes && actRes.latest_report_at) || (reports[0] && (reports[0].generated_at || reports[0].created_at));

    if (countEl) countEl.textContent = String(reportsCount);
    if (dateEl) {
      dateEl.textContent = latestReportAt
        ? `Latest report: ${formatLocalTimestamp(latestReportAt)}`
        : "No chat-generated reports yet";
    }

    if (listEl) {
      const items = actRes && actRes.success && Array.isArray(actRes.activities) ? actRes.activities : [];
      if (items.length === 0) {
        listEl.innerHTML = `
          <div class="p-3 bg-light rounded border text-center text-muted">
            No recent activity recorded yet. Start by asking a question in the
            <a href="assistant.html" class="text-success fw-semibold text-decoration-none">RAG Assistant</a>
            or scanning a crop leaf.
          </div>
        `;
      } else {
        listEl.innerHTML = items.slice(0, 6).map((item) => `
          <div class="activity-item-row">
            <div class="d-flex align-items-start gap-2" style="min-width: 0;">
              <div class="metric-icon-wrap icon-wrap-teal flex-shrink-0" style="width: 30px; height: 30px; font-size: 0.8rem;">
                <i class="fas ${escapeHtml(item.icon || "fa-check-circle")}"></i>
              </div>
              <div style="min-width: 0;">
                <div class="fw-semibold text-dark text-truncate">${escapeHtml(item.title || item.type)}</div>
                <div class="text-muted small text-truncate">${escapeHtml(item.type)} • ${escapeHtml(item.description || "")}</div>
                <div class="text-muted" style="font-size: 0.72rem;">${formatLocalTimestamp(item.timestamp)}</div>
              </div>
            </div>
            <a href="${escapeHtml(item.url || "dashboard.html")}" class="btn btn-sm btn-outline-success flex-shrink-0">Open</a>
          </div>
        `).join("");
      }
    }
  } catch (err) {
    if (listEl) {
      listEl.innerHTML = `<div class="text-muted small">Unable to load activity log.</div>`;
    }
  }
}

async function loadDashboardRiskSummary() {
  const badgeEl = document.getElementById("dashRiskStatusBadge");
  const bodyEl = document.getElementById("dashRiskBody");
  const tsEl = document.getElementById("dashRiskTimestamp");
  if (!bodyEl) return;

  try {
    const res = typeof API !== "undefined" && typeof API.getLatestRiskAssessment === "function"
      ? await API.getLatestRiskAssessment()
      : null;

    if (!res || !res.success || !res.evaluated) {
      if (badgeEl) {
        badgeEl.className = "badge bg-secondary-subtle text-secondary border small";
        badgeEl.textContent = "Assessment not available";
      }
      if (tsEl) tsEl.textContent = "Timestamp: Unavailable";
      bodyEl.innerHTML = `
        <div class="p-3 bg-light rounded border">
          <div class="fw-semibold text-dark mb-1">Assessment not available</div>
          <p class="mb-0 text-muted small">
            No risk assessment has been completed yet. Select a location and run a biophysical assessment to evaluate irrigation, crop stress, and disease risk.
          </p>
        </div>
      `;
      return;
    }

    const r = res.risks || {};
    const rr = res.risk_results || {};
    const overallLvl = (r.overall_farm_risk || "Evaluated").toUpperCase();
    const overallScore = rr.overall_farm_risk?.score;

    if (badgeEl) {
      const cls = overallLvl.includes("HIGH")
        ? "bg-danger-subtle text-danger border-danger-subtle"
        : overallLvl.includes("MODERATE")
          ? "bg-warning-subtle text-warning border-warning-subtle"
          : "bg-success-subtle text-success border-success-subtle";
      badgeEl.className = `badge ${cls} border small`;
      badgeEl.textContent = overallScore != null ? `${overallLvl} (${overallScore}/100)` : overallLvl;
    }

    if (tsEl) {
      tsEl.textContent = `Assessed: ${formatLocalTimestamp(res.assessed_at)}`;
    }

    const formatCell = (label, level, scoreObj) => {
      const val = level || "Unavailable";
      const score = scoreObj && scoreObj.score != null ? ` (${scoreObj.score}/100)` : "";
      return `
        <div class="col-6">
          <div class="p-2 bg-light rounded border h-100">
            <div class="text-muted" style="font-size: 0.72rem;">${label}</div>
            <div class="fw-bold text-dark text-truncate">${escapeHtml(val)}${escapeHtml(score)}</div>
          </div>
        </div>
      `;
    };

    const factors = Array.isArray(res.factors) ? res.factors : [];
    const factorsHtml = factors.length > 0
      ? `<div class="mt-2 small text-muted"><strong>Contributing factors:</strong> ${factors.slice(0, 2).map((f) => escapeHtml(f.name || f.factor || f.rule || "")).filter(Boolean).join("; ")}</div>`
      : "";

    bodyEl.innerHTML = `
      <div class="row g-2">
        ${formatCell("Irrigation Risk", r.irrigation_risk, rr.irrigation_risk)}
        ${formatCell("Crop Stress Risk", r.crop_stress_risk, rr.crop_stress_risk)}
        ${formatCell("Disease Risk", r.disease_risk, rr.disease_risk)}
        ${formatCell("Overall Risk", r.overall_farm_risk, rr.overall_farm_risk)}
      </div>
      ${factorsHtml}
    `;
  } catch (err) {
    bodyEl.innerHTML = `<div class="text-muted small">Assessment not available.</div>`;
  }
}

async function loadDashboardHealth(forceProbe = false) {
  const gridEl = document.getElementById("dashHealthGrid");
  const checkedEl = document.getElementById("dashHealthChecked");
  if (!gridEl) return;
  if (forceProbe && checkedEl) checkedEl.textContent = "Probing live services...";

  try {
    const res = typeof API !== "undefined" && typeof API.getSystemStatus === "function"
      ? await API.getSystemStatus(forceProbe)
      : null;

    if (!res || !res.success || !res.integrations) {
      if (checkedEl) checkedEl.textContent = "Verification failed";
      gridEl.innerHTML = `<div class="text-danger small">Unable to query backend integration health.</div>`;
      return;
    }

    if (checkedEl && res.checked_at) {
      checkedEl.textContent = `Last checked: ${formatLocalTimestamp(res.checked_at)}`;
    }

    const services = [
      { key: "openweather", title: "OpenWeather", icon: "fa-cloud-sun" },
      { key: "soilgrids", title: "ISRIC SoilGrids", icon: "fa-seedling" },
      { key: "sentinel2", title: "Sentinel-2", icon: "fa-satellite" },
      { key: "groq_llm", title: "RAG / LLM Service", icon: "fa-robot" },
      { key: "disease_model", title: "Crop Disease ML Model", icon: "fa-virus" },
      { key: "database", title: "Database", icon: "fa-database" },
    ];

    gridEl.innerHTML = services.map((svc) => {
      const info = res.integrations[svc.key] || {};
      const ok = Boolean(info.available === true);
      const statusLabel = ok ? "Operational" : "Disconnected";
      const badgeCls = ok
        ? "bg-success-subtle text-success border-success-subtle"
        : "bg-danger-subtle text-danger border-danger-subtle";
      const errText = !ok && info.error ? `<div class="text-danger small mt-1">${escapeHtml(info.error)}</div>` : "";
      const tsText = formatLocalTimestamp(info.checked_at || res.checked_at);

      return `
        <div class="health-card">
          <div class="d-flex justify-content-between align-items-center gap-2">
            <div class="d-flex align-items-center gap-2 fw-semibold text-dark small text-truncate">
              <i class="fas ${svc.icon} text-success"></i>
              <span class="text-truncate">${svc.title}</span>
            </div>
            <span class="badge ${badgeCls} border small flex-shrink-0">${statusLabel}</span>
          </div>
          <div class="text-muted" style="font-size: 0.74rem;">${escapeHtml(info.source || svc.title)}</div>
          <div class="text-muted" style="font-size: 0.72rem;">Checked: ${escapeHtml(tsText)}</div>
          ${errText}
        </div>
      `;
    }).join("");
  } catch (err) {
    gridEl.innerHTML = `<div class="text-danger small">Health verification error.</div>`;
  }
}

function renderDashboardState(state) {
  if (!state) return;

  const user = JSON.parse(localStorage.getItem("currentUser") || "null");
  const heroFarmerName = document.getElementById("heroFarmerName");
  if (heroFarmerName && user?.name) heroFarmerName.textContent = user.name;

  const hasCoords = state.location.latitude !== null && state.location.longitude !== null;
  const locName = state.location.place_name || (hasCoords ? `${Number(state.location.latitude).toFixed(4)}°, ${Number(state.location.longitude).toFixed(4)}°` : null);

  const locationTextEl = document.getElementById("locationText");
  if (locationTextEl) locationTextEl.textContent = locName || "Location: Optional";

  const heroLocationPill = document.getElementById("heroLocationPill");
  const heroLocation = document.getElementById("heroLocation");
  if (heroLocationPill && heroLocation) {
    if (hasCoords && locName) {
      heroLocationPill.classList.remove("d-none");
      heroLocation.textContent = locName;
    } else {
      heroLocationPill.classList.add("d-none");
    }
  }

  const heroLastUpdated = document.getElementById("heroLastUpdated");
  if (heroLastUpdated) {
    heroLastUpdated.textContent = state.last_synced
      ? `Synced: ${formatLocalTimestamp(state.last_synced)}`
      : hasCoords ? "Ready to sync" : "Direct Workspace Mode";
  }

  // Card 1: Current Weather
  const weatherTemp = document.getElementById("weatherTemp");
  const weatherCondition = document.getElementById("weatherCondition");
  const weatherHumidity = document.getElementById("weatherHumidity");
  const weatherRainfall = document.getElementById("weatherRainfall");
  const weatherTimestamp = document.getElementById("weatherTimestamp");
  const weatherSource = document.getElementById("weatherSource");

  const hasTemp = state.weather.temperature !== null && state.weather.temperature !== undefined;
  if (weatherTemp) weatherTemp.textContent = hasTemp ? Number(state.weather.temperature).toFixed(1) : "--";
  if (weatherCondition) {
    weatherCondition.textContent = state.weather.condition || (hasCoords ? "Data unavailable" : "Data unavailable (select a location)");
  }
  if (weatherHumidity) {
    weatherHumidity.textContent = state.weather.humidity !== null && state.weather.humidity !== undefined ? `${state.weather.humidity}%` : "--";
  }
  if (weatherRainfall) {
    weatherRainfall.textContent = state.weather.rainfall !== null && state.weather.rainfall !== undefined ? `${Number(state.weather.rainfall).toFixed(1)} mm` : "0.0 mm";
  }
  if (weatherSource) weatherSource.textContent = state.weather.source || "OpenWeather";
  if (weatherTimestamp) {
    weatherTimestamp.textContent = `Last updated: ${formatLocalTimestamp(state.weather.timestamp)}`;
  }

  // Card 2: Soil Condition
  const soilMoisture = document.getElementById("soilMoisture");
  const soilPh = document.getElementById("soilPh");
  const soilTexture = document.getElementById("soilTexture");
  const soilOrganicCarbon = document.getElementById("soilOrganicCarbon");
  const soilSource = document.getElementById("soilSource");
  const soilTimestamp = document.getElementById("soilTimestamp");

  const hasMoist = state.soil.moisture !== null && state.soil.moisture !== undefined;
  if (soilMoisture) soilMoisture.textContent = hasMoist ? Number(state.soil.moisture).toFixed(1) : "--";
  if (soilPh) soilPh.textContent = state.soil.ph !== null && state.soil.ph !== undefined ? Number(state.soil.ph).toFixed(2) : "--";
  if (soilTexture) soilTexture.textContent = state.soil.texture || (hasCoords ? "Data unavailable" : "Data unavailable (select a location)");
  if (soilOrganicCarbon) {
    soilOrganicCarbon.textContent = state.soil.organicCarbon !== null && state.soil.organicCarbon !== undefined ? `${Number(state.soil.organicCarbon).toFixed(1)} g/kg` : "--";
  }
  if (soilSource) soilSource.textContent = state.soil.source || "ISRIC SoilGrids 2.0";
  if (soilTimestamp) {
    soilTimestamp.textContent = `Retrieved: ${formatLocalTimestamp(state.soil.timestamp)}`;
  }

  // Card 3: Satellite Vegetation
  const satNdviVal = document.getElementById("satNdviVal");
  const satVegStatus = document.getElementById("satVegStatus");
  const satAcqDate = document.getElementById("satAcqDate");
  const satCloudCover = document.getElementById("satCloudCover");
  const satSource = document.getElementById("satSource");

  const hasNdvi = state.satellite.ndvi !== null && state.satellite.ndvi !== undefined;
  if (satNdviVal) satNdviVal.textContent = hasNdvi ? Number(state.satellite.ndvi).toFixed(3) : "--";
  if (satVegStatus) {
    satVegStatus.textContent = state.satellite.vegetationStatus || (hasCoords ? "Data unavailable" : "Data unavailable (select a location)");
  }
  if (satAcqDate) {
    satAcqDate.textContent = state.satellite.acquisitionDate
      ? `Observation date: ${state.satellite.acquisitionDate}`
      : "Observation date: Unavailable";
  }
  if (satCloudCover) {
    satCloudCover.textContent = state.satellite.cloudCover !== null && state.satellite.cloudCover !== undefined ? `${Number(state.satellite.cloudCover).toFixed(1)}%` : "--";
  }
  if (satSource) satSource.textContent = state.satellite.source || "Sentinel-2 Level-2A";
}

function setActiveNavigation() {
  const currentPage = window.location.pathname.split("/").pop() || "dashboard.html";
  document.querySelectorAll(".nav-item").forEach((link) => {
    link.classList.remove("active");
    const href = link.getAttribute("href");
    if (href === currentPage || (currentPage === "" && href === "dashboard.html")) {
      link.classList.add("active");
    }
  });
}

function setupGlobalInteractions() {
  const appSidebar = document.getElementById("appSidebar");
  const mobileMenuBtn = document.getElementById("mobileMenuBtn");
  const sidebarCollapseBtn = document.getElementById("sidebarCollapseBtn");

  if (mobileMenuBtn && appSidebar) {
    mobileMenuBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      appSidebar.classList.toggle("sidebar-open");
    });
  }

  if (sidebarCollapseBtn && appSidebar) {
    sidebarCollapseBtn.addEventListener("click", () => {
      document.querySelector(".app-layout")?.classList.toggle("sidebar-collapsed");
    });
  }

  const refreshBtns = [
    document.getElementById("refreshFarmDataBtn"),
    document.getElementById("refreshFarmDataBtnTop"),
  ];

  refreshBtns.forEach((btn) => {
    if (!btn) return;
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      const originalHtml = btn.innerHTML;
      btn.innerHTML = '<i class="fas fa-spinner fa-spin"></i> Refreshing...';
      try {
        const state = typeof FarmState !== "undefined" ? FarmState.get() : null;
        if (state && state.location.latitude !== null && state.location.longitude !== null) {
          await FarmState.refreshFarmData();
        }
        await Promise.all([
          loadDashboardActivityAndReports(),
          loadDashboardRiskSummary(),
          loadDashboardHealth(true),
        ]);
        showToast("Dashboard data synchronized.", "success");
      } catch (err) {
        showToast("Unable to refresh telemetry: " + err.message, "warning");
      } finally {
        btn.disabled = false;
        btn.innerHTML = originalHtml;
      }
    });
  });

  const verifyHealthBtn = document.getElementById("dashVerifyHealthBtn");
  if (verifyHealthBtn) {
    verifyHealthBtn.addEventListener("click", async () => {
      verifyHealthBtn.disabled = true;
      const orig = verifyHealthBtn.innerHTML;
      verifyHealthBtn.innerHTML = '<i class="fas fa-spinner fa-spin me-1"></i> Probing...';
      await loadDashboardHealth(true);
      verifyHealthBtn.disabled = false;
      verifyHealthBtn.innerHTML = orig;
    });
  }
}

function showToast(message, type = "info") {
  const toast = document.createElement("div");
  toast.className = `alert alert-${type}`;
  toast.style.cssText = "position:fixed;bottom:24px;right:24px;z-index:9999;padding:0.75rem 1.25rem;border-radius:12px;box-shadow:0 10px 25px rgba(0,0,0,0.15);display:flex;align-items:center;gap:0.5rem;";
  toast.innerHTML = `<i class="fas fa-${type === "success" ? "check-circle" : type === "warning" ? "exclamation-triangle" : "info-circle"}"></i> <span>${escapeHtml(message)}</span>`;
  document.body.appendChild(toast);
  setTimeout(() => toast.remove(), 4000);
}

document.addEventListener("DOMContentLoaded", () => {
  initDashboard();
});
