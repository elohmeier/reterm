(() => {
  let state = null;
  let photos = [];
  let heroProof = "working";
  let modalProof = "working";
  let editingPhoto = null;
  let draftFocal = null;

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => { el.hidden = true; }, 3200);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, opts);
    if (!res.ok) {
      const txt = await res.text();
      throw new Error(txt || `HTTP ${res.status}`);
    }
    return res.json();
  }

  function formatWake(epoch) {
    if (!epoch) return "—";
    try {
      return new Date(epoch * 1000).toLocaleString([], {
        weekday: "short", hour: "2-digit", minute: "2-digit"
      });
    } catch { return "—"; }
  }

  function renderHero() {
    if (!state) return;
    const cfg = state.settings;
    $("deviceSubtitle").textContent =
      `${cfg.device_id} · ${cfg.device_model.toUpperCase()} · ${cfg.orientation} · ${cfg.framing_mode}`;
    $("bezel").classList.toggle("landscape", cfg.orientation === "landscape");
    $("pauseBtn").textContent = cfg.paused ? "Resume" : "Pause";

    const bat = state.frame.battery_pct;
    $("statBattery").textContent = bat != null ? `${bat}%` : "Waiting…";
    $("statWake").textContent = formatWake(state.frame.next_wake);
    $("statEncoding").textContent = state.encoding || "raw";
    $("statSync").textContent = state.sync?.status || "idle";

    const win = state.window || [];
    const today = win[0];
    if (!today) {
      $("heroImg").hidden = true;
      $("heroEmpty").hidden = false;
      $("heroCaption").textContent = "No photos in album";
    } else {
      $("heroEmpty").hidden = true;
      $("heroImg").hidden = false;
      const bust = encodeURIComponent(today.sha256 || Date.now());
      $("heroImg").src = `./api/pages/today/preview?proof=${heroProof}&v=${bust}`;
      $("heroCaption").textContent = today.caption || today.title;
    }

    const strip = $("windowStrip");
    strip.innerHTML = "";
    win.forEach((p, idx) => {
      const card = document.createElement("div");
      card.className = "window-card" + (idx === 0 ? " current" : "");
      const bust = encodeURIComponent(p.sha256 || Date.now());
      card.innerHTML = `
        <img src="./api/pages/${encodeURIComponent(p.name)}/preview?proof=working&v=${bust}" alt="${p.title}">
        <div class="wmeta">
          <div class="wname">${p.title}</div>
          <div class="subtle">${p.kind === "diptych" ? "2-up diptych" : "Single"}</div>
        </div>
      `;
      strip.appendChild(card);
    });
  }

  function renderGallery() {
    const showHidden = $("showHiddenToggle").checked;
    const visible = photos.filter((p) => showHidden || !p.hidden);
    $("galleryCount").textContent = `${state?.counts?.active ?? visible.length} active · ${state?.counts?.hidden ?? 0} hidden`;

    const grid = $("galleryGrid");
    grid.innerHTML = "";
    for (const photo of visible) {
      const card = document.createElement("div");
      card.className = "photo-card" + (photo.hidden ? " is-hidden" : "");

      const orientTag = photo.orientation === "landscape" ? "L" : (photo.orientation === "square" ? "SQ" : "P");
      card.innerHTML = `
        <div class="photo-thumb-wrap">
          <img loading="lazy" src="./api/photos/${encodeURIComponent(photo.guid)}/thumb" alt="">
          <div class="badges">
            <span class="badge">${orientTag}</span>
            ${photo.pinned ? '<span class="badge pin">Pinned</span>' : ""}
            ${photo.hidden ? '<span class="badge">Hidden</span>' : ""}
          </div>
        </div>
        <div class="photo-footer">
          <div class="photo-caption" title="${(photo.caption || photo.exif_date || "").replace(/"/g, "&quot;")}">
            ${photo.caption || (photo.exif_date || photo.date_created || photo.guid).slice(0, 10)}
          </div>
          <div class="card-actions">
            <button type="button" class="btn btn-ghost act-pin">${photo.pinned ? "Unpin" : "Pin"}</button>
            <button type="button" class="btn btn-ghost act-hide">${photo.hidden ? "Unhide" : "Hide"}</button>
          </div>
        </div>
      `;

      card.querySelector(".photo-thumb-wrap").addEventListener("click", () => openPhotoModal(photo));
      card.querySelector(".act-pin").addEventListener("click", async () => {
        await patchPhoto(photo.guid, { pinned: !photo.pinned });
      });
      card.querySelector(".act-hide").addEventListener("click", async () => {
        await patchPhoto(photo.guid, { hidden: !photo.hidden });
      });
      grid.appendChild(card);
    }
  }

  async function refreshAll() {
    const [st, list] = await Promise.all([
      api("./api/status"),
      api("./api/photos?include_hidden=true"),
    ]);
    state = st;
    photos = list.photos || [];
    renderHero();
    renderGallery();
  }

  async function patchPhoto(guid, patch) {
    try {
      const res = await api(`./api/photos/${encodeURIComponent(guid)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      state = res.status;
      const idx = photos.findIndex((p) => p.guid === guid);
      if (idx >= 0) photos[idx] = res.photo;
      renderHero();
      renderGallery();
      showToast("Updated photo");
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  }

  function refreshModalPreview() {
    if (!editingPhoto) return;
    const params = new URLSearchParams({ proof: modalProof, t: String(Date.now()) });
    const f = $("photoFraming").value;
    const p = $("photoPreset").value;
    if (f) params.set("framing_mode", f);
    if (p) params.set("dither_preset", p);
    if (draftFocal) {
      params.set("focal_x", draftFocal.x.toFixed(3));
      params.set("focal_y", draftFocal.y.toFixed(3));
    }
    $("modalPreview").src = `./api/photos/${encodeURIComponent(editingPhoto.guid)}/preview?${params}`;
    const dot = $("focalDot");
    if (draftFocal) {
      dot.hidden = false;
      dot.style.left = `${draftFocal.x * 100}%`;
      dot.style.top = `${draftFocal.y * 100}%`;
    } else {
      dot.hidden = true;
    }
  }

  function openPhotoModal(photo) {
    editingPhoto = photo;
    modalProof = "working";
    draftFocal = photo.focal_x != null && photo.focal_y != null
      ? { x: photo.focal_x, y: photo.focal_y }
      : null;

    $("modalTitle").textContent = photo.caption || photo.guid;
    $("photoCaption").value = photo.caption || "";
    $("photoFraming").value = photo.framing_override || "";
    $("photoPreset").value = photo.preset_override || "";
    $("modalPinBtn").textContent = photo.pinned ? "Unpin" : "Pin";
    $("modalHideBtn").textContent = photo.hidden ? "Unhide" : "Hide";
    document.querySelectorAll(".modal-proof").forEach((b) => {
      b.classList.toggle("active", b.dataset.proof === modalProof);
    });
    refreshModalPreview();
    $("photoModal").showModal();
  }

  function openSettings() {
    if (!state) return;
    const cfg = state.settings;
    $("setAlbum").value = cfg.icloud_album || "";
    $("setOrientation").value = cfg.orientation || "portrait";
    $("setFraming").value = cfg.framing_mode || "auto_diptych";
    $("setPreset").value = cfg.dither_preset || "natural";
    $("setTimes").value = (cfg.schedule_times || ["06:30"]).join(", ");
    $("setTimezone").value = cfg.timezone || "Europe/Berlin";
    $("setEncoding").value = cfg.encoding || "auto";
    $("setCaptions").checked = Boolean(cfg.show_captions);
    $("settingsDrawer").showModal();
  }

  // Event wiring
  document.querySelectorAll(".proof-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      heroProof = btn.dataset.proof;
      document.querySelectorAll(".proof-tab").forEach((b) => b.classList.toggle("active", b === btn));
      renderHero();
    });
  });

  document.querySelectorAll(".modal-proof").forEach((btn) => {
    btn.addEventListener("click", () => {
      modalProof = btn.dataset.proof;
      document.querySelectorAll(".modal-proof").forEach((b) => b.classList.toggle("active", b === btn));
      refreshModalPreview();
    });
  });

  $("nextBtn").addEventListener("click", async () => {
    state = await api("./api/deck/next", { method: "POST" });
    renderHero();
    showToast("Advanced to next photo");
  });

  $("prevBtn").addEventListener("click", async () => {
    state = await api("./api/deck/prev", { method: "POST" });
    renderHero();
    showToast("Moved to previous photo");
  });

  $("pauseBtn").addEventListener("click", async () => {
    const nextPaused = !(state?.settings?.paused);
    state = await api("./api/deck/pause", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused: nextPaused }),
    });
    renderHero();
    showToast(nextPaused ? "Rotation paused" : "Rotation resumed");
  });

  $("syncBtn").addEventListener("click", async () => {
    $("syncBtn").disabled = true;
    try {
      await api("./api/sync", { method: "POST" });
      await refreshAll();
      showToast("Album synced");
    } catch (err) {
      showToast(`Sync failed: ${err.message}`);
    } finally {
      $("syncBtn").disabled = false;
    }
  });

  $("uploadInput").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    try {
      await api("./api/photos/upload", { method: "POST", body: form });
      await refreshAll();
      showToast(`Uploaded ${file.name}`);
    } catch (err) {
      showToast(`Upload failed: ${err.message}`);
    } finally {
      e.target.value = "";
    }
  });

  $("showHiddenToggle").addEventListener("change", renderGallery);
  $("settingsBtn").addEventListener("click", openSettings);
  $("drawerClose").addEventListener("click", () => $("settingsDrawer").close());
  $("modalClose").addEventListener("click", () => $("photoModal").close());

  $("focalContainer").addEventListener("click", (e) => {
    const rect = $("modalPreview").getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const x = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const y = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
    draftFocal = { x, y };
    refreshModalPreview();
  });

  $("photoFraming").addEventListener("change", refreshModalPreview);
  $("photoPreset").addEventListener("change", refreshModalPreview);
  $("resetFocalBtn").addEventListener("click", () => {
    draftFocal = null;
    refreshModalPreview();
  });

  $("showNowBtn").addEventListener("click", async () => {
    if (!editingPhoto) return;
    state = await api(`./api/photos/${encodeURIComponent(editingPhoto.guid)}/show`, { method: "POST" });
    renderHero();
    $("photoModal").close();
    showToast("Queued photo on frame");
  });

  $("modalPinBtn").addEventListener("click", async () => {
    if (!editingPhoto) return;
    await patchPhoto(editingPhoto.guid, { pinned: !editingPhoto.pinned });
    editingPhoto = photos.find((p) => p.guid === editingPhoto.guid) || editingPhoto;
    $("modalPinBtn").textContent = editingPhoto.pinned ? "Unpin" : "Pin";
  });

  $("modalHideBtn").addEventListener("click", async () => {
    if (!editingPhoto) return;
    await patchPhoto(editingPhoto.guid, { hidden: !editingPhoto.hidden });
    editingPhoto = photos.find((p) => p.guid === editingPhoto.guid) || editingPhoto;
    $("modalHideBtn").textContent = editingPhoto.hidden ? "Unhide" : "Hide";
  });

  $("photoForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!editingPhoto) return;
    await patchPhoto(editingPhoto.guid, {
      caption: $("photoCaption").value,
      framing_override: $("photoFraming").value || null,
      preset_override: $("photoPreset").value || null,
      focal_x: draftFocal ? draftFocal.x : null,
      focal_y: draftFocal ? draftFocal.y : null,
    });
    $("photoModal").close();
  });

  $("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      state = await api("./api/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          icloud_album: $("setAlbum").value.trim(),
          orientation: $("setOrientation").value,
          framing_mode: $("setFraming").value,
          dither_preset: $("setPreset").value,
          schedule_times: $("setTimes").value.split(",").map((s) => s.trim()).filter(Boolean),
          timezone: $("setTimezone").value.trim(),
          encoding: $("setEncoding").value,
          show_captions: $("setCaptions").checked,
        }),
      });
      await refreshAll();
      $("settingsDrawer").close();
      showToast("Settings saved");
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  });

  refreshAll().catch((err) => showToast(`Failed to load: ${err.message}`));
})();
