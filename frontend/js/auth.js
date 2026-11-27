/**
 * AgriTwin-RAG Client Authentication & Profile Manager (js/auth.js)
 * Manages authenticated farmer sessions, dynamic UI identity updates, dropdown menus, and logout actions.
 */

const AgriAuth = (function () {
  let currentUser = null;
  let currentFarm = null;
  let userFarms = [];

  async function checkAuth(autoRedirect = true) {
    try {
      const response = await apiFetch("/api/auth/user");
      if (!response.ok) {
        if (autoRedirect && !isPublicPage()) {
          window.location.href = `/login.html?next=${encodeURIComponent(window.location.pathname)}`;
        }
        return null;
      }
      const data = await response.json();
      if (data && data.success && data.farmer) {
        const prevFarmerId = localStorage.getItem("agritwin_farmer_id");
        if (prevFarmerId && String(prevFarmerId) !== String(data.farmer.id)) {
          if (typeof FarmState !== "undefined" && FarmState.clearLocalCaches) {
            FarmState.clearLocalCaches();
          }
        }
        localStorage.setItem("agritwin_farmer_id", String(data.farmer.id));
        localStorage.setItem("currentUser", JSON.stringify({
          id: data.farmer.id,
          name: data.farmer.name,
          avatar: (data.farmer.name || "F").charAt(0).toUpperCase(),
        }));

        currentUser = data.farmer;
        currentFarm = data.farm || null;
        userFarms = Array.isArray(data.farms) ? data.farms : (currentFarm ? [currentFarm] : []);

        updateUI(currentUser, currentFarm, userFarms);
        return { farmer: currentUser, farm: currentFarm, farms: userFarms };
      } else {
        if (autoRedirect && !isPublicPage()) {
          window.location.href = "/login.html";
        }
        return null;
      }
    } catch (err) {
      console.warn("Auth status check warning:", err);
      return null;
    }
  }

  function isPublicPage() {
    const path = window.location.pathname.toLowerCase();
    return (
      path.endsWith("login.html") ||
      path.endsWith("register.html") ||
      path.endsWith("login") ||
      path.endsWith("register")
    );
  }

  function updateUI(user, farm, farms = []) {
    if (!user) return;

    const displayName = user.name || "Farmer";
    const initial = displayName.charAt(0).toUpperCase();

    // Topbar elements
    const topbarAvatar = document.getElementById("topbarAvatar");
    if (topbarAvatar) topbarAvatar.textContent = initial;

    const topbarName = document.getElementById("topbarName");
    if (topbarName) topbarName.textContent = displayName;

    const topbarRole = document.getElementById("topbarRole");
    if (topbarRole) topbarRole.textContent = "Authenticated Account";

    const heroFarmerName = document.getElementById("heroFarmerName");
    if (heroFarmerName) heroFarmerName.textContent = displayName;

    // Dropdown header & standard account actions across all pages
    const dropdownMenu = document.getElementById("userDropdownMenu");
    const subLabel =
      user.email ||
      (user.mobile ? `+91 ${user.mobile}` : "Authenticated Farmer");
    const escapeStr = (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    const safeDisplay = escapeStr(displayName);
    const safeSub = escapeStr(subLabel);
    if (dropdownMenu) {
      dropdownMenu.innerHTML = `
        <div class="dropdown-user-header">
          <div class="user-avatar-sm" id="dropdownAvatar">${escapeStr(initial)}</div>
          <div class="dropdown-user-info">
            <div class="dropdown-name" id="dropdownName">${safeDisplay}</div>
            <div class="dropdown-sub" id="dropdownSub">${safeSub}</div>
          </div>
        </div>
        <div class="dropdown-divider"></div>
        <a href="settings.html#my-account" class="dropdown-item">
          <i class="fas fa-id-card"></i>
          <span>My Account</span>
        </a>
        <a href="settings.html#edit-profile" class="dropdown-item">
          <i class="fas fa-user-edit"></i>
          <span>Account Settings</span>
        </a>
        <a href="settings.html#system-integrations" class="dropdown-item">
          <i class="fas fa-plug"></i>
          <span>Settings &amp; Provenance</span>
        </a>
        <a href="settings.html#change-password" class="dropdown-item">
          <i class="fas fa-key"></i>
          <span>Change Password</span>
        </a>
        <div class="dropdown-divider"></div>
        <button type="button" class="dropdown-item text-danger btn-logout" id="topbarLogoutBtn">
          <i class="fas fa-sign-out-alt"></i>
          <span>Logout</span>
        </button>
      `;
    }

    // Sidebar elements
    const userAvatar = document.getElementById("userAvatar");
    if (userAvatar) userAvatar.textContent = initial;

    const userName = document.getElementById("userName");
    if (userName) userName.textContent = displayName;

    const userMeta = document.getElementById("userMeta");
    if (userMeta) {
      userMeta.textContent =
        user.email ||
        (user.mobile ? `+91 ${user.mobile}` : "Authenticated Farmer");
    }

    // Topbar location text
    const locationText = document.getElementById("locationText") || document.getElementById("topbarLocationText");
    if (locationText) {
      if (farm) {
        const locLabel =
          farm.locality ||
          farm.district ||
          farm.place_name ||
          (farm.latitude && farm.longitude
            ? `${farm.latitude.toFixed(4)}, ${farm.longitude.toFixed(4)}`
            : "Location: Optional");
        locationText.textContent = locLabel;
      } else {
        locationText.textContent = "Location: Optional";
      }
    }

    renderFarmSwitcher(farm, farms);
    setupUserDropdown();
    attachLogoutHandler();
  }

  function renderFarmSwitcher(activeFarm, farms) {
    const topbarRight = document.querySelector(".topbar-right");
    if (!topbarRight || isPublicPage()) return;

    const existing = document.getElementById("topbarFarmSwitcherWrap");
    const list = Array.isArray(farms) ? farms : [];
    if (list.length <= 1) {
      if (existing) existing.remove();
      return;
    }

    let wrap = existing;
    if (!wrap) {
      wrap = document.createElement("div");
      wrap.id = "topbarFarmSwitcherWrap";
      wrap.className = "d-flex align-items-center gap-1";
      topbarRight.insertBefore(wrap, topbarRight.firstChild);
    }

    const optionsHtml = list
      .map((f) => {
        const selected = activeFarm && Number(f.id) === Number(activeFarm.id) ? "selected" : "";
        const label = `${f.farm_name || "Location"}`;
        return `<option value="${f.id}" ${selected}>${label}</option>`;
      })
      .join("");

    wrap.innerHTML = `
      <select id="topbarFarmSelector" class="form-select form-select-sm border-success-subtle" title="Switch Saved Location" style="max-width: 190px; font-size: 0.78rem; font-weight: 600;">
        ${optionsHtml}
      </select>
    `;

    const sel = document.getElementById("topbarFarmSelector");
    if (sel) {
      sel.addEventListener("change", async (e) => {
        const nextId = e.target.value;
        if (!nextId) return;
        sel.disabled = true;
        if (typeof FarmState !== "undefined" && FarmState.switchFarm) {
          const res = await FarmState.switchFarm(nextId);
          if (res.success && res.farm) {
            currentFarm = res.farm;
          }
        } else {
          await apiFetch(`/api/farms/${encodeURIComponent(nextId)}/select`, { method: "POST" });
          window.location.reload();
        }
        sel.disabled = false;
      });
    }
  }

  function setupUserDropdown() {
    const userMenuBtn = document.getElementById("userMenuBtn");
    const userMenuWrapper = document.getElementById("userMenuWrapper");
    const userDropdownMenu = document.getElementById("userDropdownMenu");

    if (userMenuBtn && userDropdownMenu && userMenuWrapper) {
      // Toggle dropdown on button click
      userMenuBtn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        const isOpen = userDropdownMenu.classList.contains("show");
        if (isOpen) {
          userDropdownMenu.classList.remove("show");
          userMenuWrapper.classList.remove("open");
          userMenuBtn.setAttribute("aria-expanded", "false");
        } else {
          userDropdownMenu.classList.add("show");
          userMenuWrapper.classList.add("open");
          userMenuBtn.setAttribute("aria-expanded", "true");
        }
      };

      // Close dropdown when clicking outside
      document.addEventListener("click", (e) => {
        if (!userMenuWrapper.contains(e.target)) {
          userDropdownMenu.classList.remove("show");
          userMenuWrapper.classList.remove("open");
          userMenuBtn.setAttribute("aria-expanded", "false");
        }
      });
    }
  }

  function attachLogoutHandler() {
    document
      .querySelectorAll(".btn-logout, #logoutBtn, #topbarLogoutBtn")
      .forEach((btn) => {
        btn.onclick = (e) => {
          e.preventDefault();
          logout();
        };
      });
  }

  async function logout() {
    try {
      await apiFetch("/api/auth/logout", { method: "POST" });
    } catch (e) {
      console.warn("Logout fetch failed:", e);
    }
    try {
      localStorage.clear();
      sessionStorage.clear();
    } catch (e) {}
    window.location.replace("login.html");
  }

  // Automatically check authentication on DOM ready for all pages
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => {
      if (!isPublicPage()) {
        checkAuth(true);
      }
      setupUserDropdown();
      attachLogoutHandler();
    });
  } else {
    if (!isPublicPage()) {
      checkAuth(true);
    }
    setupUserDropdown();
    attachLogoutHandler();
  }

  return {
    checkAuth,
    getUser: () => currentUser,
    getFarm: () => currentFarm,
    logout,
    updateUI,
  };
})();

// Export if in module context
if (typeof module !== "undefined" && module.exports) {
  module.exports = AgriAuth;
}
