(() => {
  const state = {
    activePanel: null,
    videosCache: {},
    searchTerm: {},
    sortOrder: {},
    browse: {
      anime: { path: "", folders: [], videos: [] },
      series: { path: "", folders: [], videos: [] },
    },
    renameTarget: null,
    confirmResolve: null,
    torrentPollTimer: null,
    progressList: [],
    progress: {},
    player: null,
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // Panels with folder browsing (breadcrumbs, subfolder creation).
  const BROWSE_PANELS = ["anime", "series"];
  const BROWSE_META = {
    anime: { icon: "🍥", label: "Anime" },
    series: { icon: "📺", label: "Series" },
  };

  function escapeHtml(str) {
    return str.replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
  }

  // ---- Tabs ----
  function initTabs() {
    const buttons = $$(".tab-btn[data-panel]");
    buttons.forEach((btn) => {
      btn.addEventListener("click", () => {
        const panel = btn.dataset.panel;
        if (panel === state.activePanel) return;
        buttons.forEach((b) => b.classList.toggle("active", b === btn));
        $$(".panel").forEach((p) => {
          const show = p.dataset.panel === panel;
          p.classList.toggle("active", show);
          if (show) animatePanelIn(p);
        });
        state.activePanel = panel;
        loadPanel(panel);
        if (panel === "torrents") {
          startTorrentPolling();
        } else {
          stopTorrentPolling();
        }
      });
    });
    state.activePanel = buttons[0]?.dataset.panel;
  }

  function animatePanelIn(panel) {
    panel.classList.add("panel-enter");
    requestAnimationFrame(() => {
      requestAnimationFrame(() => panel.classList.remove("panel-enter"));
    });
  }

  // ---- Load panel data ----
  async function loadFolder(panel) {
    const res = await fetch(`/api/folder/${panel}`);
    const data = await res.json();
    $(`#folder-path-${panel}`).textContent = data.folder;
  }

  function skeletonCards(n = 8) {
    return Array.from({ length: n }).map((_, i) => `
      <div class="video-card skeleton-card" style="--d:${i}">
        <div class="video-thumb skeleton-shimmer"></div>
        <div class="video-info">
          <div class="skeleton-line skeleton-shimmer" style="width:85%"></div>
          <div class="skeleton-line skeleton-shimmer" style="width:45%"></div>
        </div>
      </div>
    `).join("");
  }

  async function loadVideos(panel) {
    const grid = $(`#video-grid-${panel}`);
    grid.innerHTML = skeletonCards();
    try {
      const [res] = await Promise.all([fetch(`/api/videos/${panel}`), refreshProgress()]);
      const data = await res.json();
      state.videosCache[panel] = data.videos;
      renderVideos(panel);
      renderContinueRow(panel);
    } catch (err) {
      grid.innerHTML = `<p class="empty-state">Could not load library.</p>`;
      showToast("Could not load the video library.", "error");
    }
  }

  function sortVideos(videos, order) {
    const sorted = [...videos];
    switch (order) {
      case "name-desc": sorted.sort((a, b) => b.name.localeCompare(a.name)); break;
      case "date-desc": sorted.sort((a, b) => b.mtime - a.mtime); break;
      case "date-asc": sorted.sort((a, b) => a.mtime - b.mtime); break;
      case "size-desc": sorted.sort((a, b) => b.size - a.size); break;
      case "size-asc": sorted.sort((a, b) => a.size - b.size); break;
      default: sorted.sort((a, b) => a.name.localeCompare(b.name));
    }
    return sorted;
  }

  const NEW_BADGE_MAX_AGE = 48 * 3600; // seconds since upload/download

  function watchBarHtml(panel, name) {
    const entry = (state.progress[panel] || {})[name];
    if (!entry || !entry.duration) return "";
    const pct = Math.min(100, (entry.position / entry.duration) * 100);
    return `<div class="watch-bar"><div class="watch-bar-fill" style="width:${pct}%"></div></div>`;
  }

  function videoCardHtml(panel, v, i) {
    const isNew = Date.now() / 1000 - v.mtime < NEW_BADGE_MAX_AGE;
    return `
      <div class="video-card" data-name="${escapeHtml(v.name)}" style="--d:${i}">
        <div class="video-thumb${v.has_thumb ? "" : " no-thumb"}" data-action="play">
          ${v.has_thumb ? `<img class="thumb-img" src="/thumb/${panel}/${encodeURIComponent(v.name)}" alt="" loading="lazy">` : ""}
          <span class="play-overlay">▶</span>
          ${isNew ? `<span class="new-badge">NEW</span>` : ""}
          ${v.duration_human ? `<span class="duration-badge">${v.duration_human}</span>` : ""}
          ${watchBarHtml(panel, v.name)}
        </div>
        <div class="video-info">
          <div class="video-name" data-action="play" title="${escapeHtml(v.name)}">${escapeHtml(v.name)}</div>
          <div class="video-meta">${v.size_human} · ${v.ext.toUpperCase()}</div>
          <div class="video-actions">
            ${v.audio_compatible === false
              ? `<button class="btn btn-primary" data-action="fix-audio" title="This file's audio (${escapeHtml(v.audio_codec || "unknown")}) isn't supported by browsers — click to create a playable copy">🔈 Fix Audio</button>`
              : ""}
            <button class="btn btn-secondary" data-action="download" title="Download">⬇</button>
            <button class="btn btn-secondary" data-action="rename" title="Rename">✎</button>
            <button class="btn btn-danger" data-action="delete" title="Delete">🗑</button>
          </div>
        </div>
      </div>
    `;
  }

  function bindVideoCardActions(grid, panel, onChanged) {
    $$(".video-card:not(.folder-card)", grid).forEach((card) => {
      card.addEventListener("animationend", () => { card.style.animation = "none"; }, { once: true });
      const name = card.dataset.name;
      $$('[data-action="play"]', card).forEach((el) =>
        el.addEventListener("click", () => openPlayer(panel, name))
      );
      $('[data-action="download"]', card).addEventListener("click", () => {
        window.location = `/download/${panel}/${encodeURIComponent(name)}`;
      });
      $('[data-action="rename"]', card).addEventListener("click", () => openRenameModal(panel, name, onChanged));
      const fixAudioBtn = $('[data-action="fix-audio"]', card);
      if (fixAudioBtn) {
        fixAudioBtn.addEventListener("click", () => fixAudio(panel, name, fixAudioBtn, onChanged));
      }
      $('[data-action="delete"]', card).addEventListener("click", async () => {
        const ok = await confirmDialog("Delete video?", `Delete "${name}"? This cannot be undone.`);
        if (!ok) return;
        const res = await fetch(`/api/videos/${panel}/${encodeURIComponent(name)}`, { method: "DELETE" });
        if (res.ok) {
          showToast(`Deleted "${name}"`, "success");
          onChanged();
        } else {
          showToast("Failed to delete file.", "error");
        }
      });
    });
  }

  function renderVideos(panel) {
    const grid = $(`#video-grid-${panel}`);
    const all = state.videosCache[panel] || [];
    const term = (state.searchTerm[panel] || "").toLowerCase();
    const order = state.sortOrder[panel] || "name-asc";

    const filtered = term ? all.filter((v) => v.name.toLowerCase().includes(term)) : all;
    const videos = sortVideos(filtered, order);

    if (!all.length) {
      grid.innerHTML = `<p class="empty-state">No videos yet. Upload something to get started.</p>`;
      return;
    }
    if (!videos.length) {
      grid.innerHTML = `<p class="empty-state">No videos match "${escapeHtml(state.searchTerm[panel] || "")}".</p>`;
      return;
    }

    grid.innerHTML = videos.map((v, i) => videoCardHtml(panel, v, i)).join("");
    bindVideoCardActions(grid, panel, () => loadVideos(panel));
  }

  function loadPanel(panel) {
    if (panel === "archive") return; // search-driven panel, no folder/auto-load
    loadFolder(panel);
    if (panel === "torrents") {
      loadTorrents();
    } else if (BROWSE_PANELS.includes(panel)) {
      loadBrowseFolder(panel, state.browse[panel].path || "");
    } else {
      loadVideos(panel);
    }
  }

  // ---- Folder browsing (anime & series panels) ----
  async function loadBrowseFolder(panel, path) {
    const grid = $(`#video-grid-${panel}`);
    grid.innerHTML = skeletonCards();
    try {
      const [res] = await Promise.all([
        fetch(`/api/${panel}/browse?path=${encodeURIComponent(path)}`),
        refreshProgress(),
      ]);
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Could not load folder.");
      state.browse[panel].path = data.path;
      state.browse[panel].folders = data.folders;
      state.browse[panel].videos = data.videos;
      renderBrowseBreadcrumb(panel, data);
      renderBrowseGrid(panel);
      renderContinueRow(panel);
    } catch (err) {
      grid.innerHTML = `<p class="empty-state">Could not load library.</p>`;
      showToast(`Could not load the ${BROWSE_META[panel].label.toLowerCase()} library.`, "error");
    }
  }

  function renderBrowseBreadcrumb(panel, data) {
    const el = $(`#${panel}-breadcrumb`);
    if (!el) return;
    const meta = BROWSE_META[panel];
    const parts = data.path ? data.path.split("/") : [];
    const crumbs = [`<button class="crumb-item" data-path="">${meta.icon} ${meta.label}</button>`];
    let acc = "";
    parts.forEach((part) => {
      acc = acc ? `${acc}/${part}` : part;
      crumbs.push(`<span class="crumb-sep">›</span><button class="crumb-item" data-path="${escapeHtml(acc)}">${escapeHtml(part)}</button>`);
    });
    el.innerHTML = crumbs.join("");
    $$(".crumb-item", el).forEach((btn) => {
      btn.addEventListener("click", () => loadBrowseFolder(panel, btn.dataset.path));
    });
  }

  function folderCardHtml(f, i) {
    return `
      <div class="video-card folder-card" data-path="${escapeHtml(f.path)}" style="--d:${i}">
        <div class="video-thumb no-thumb" data-action="open-folder">
          <span class="play-overlay">📁</span>
        </div>
        <div class="video-info">
          <div class="video-name" data-action="open-folder" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</div>
          <div class="video-meta">Folder</div>
          <div class="video-actions">
            <button class="btn btn-danger" data-action="delete-folder" title="Delete folder">🗑</button>
          </div>
        </div>
      </div>
    `;
  }

  function renderBrowseGrid(panel) {
    const grid = $(`#video-grid-${panel}`);
    const term = (state.searchTerm[panel] || "").toLowerCase();
    const order = state.sortOrder[panel] || "name-asc";

    const folders = [...(state.browse[panel].folders || [])]
      .filter((f) => !term || f.name.toLowerCase().includes(term))
      .sort((a, b) => a.name.localeCompare(b.name));
    const filteredVideos = term
      ? (state.browse[panel].videos || []).filter((v) => v.name.toLowerCase().includes(term))
      : (state.browse[panel].videos || []);
    const videos = sortVideos(filteredVideos, order);

    if (!folders.length && !videos.length) {
      grid.innerHTML = term
        ? `<p class="empty-state">Nothing matches "${escapeHtml(state.searchTerm[panel] || "")}".</p>`
        : `<p class="empty-state">Empty folder. Create a subfolder or upload something.</p>`;
      return;
    }

    grid.innerHTML =
      folders.map((f, i) => folderCardHtml(f, i)).join("") +
      videos.map((v, i) => videoCardHtml(panel, v, i)).join("");

    $$(".folder-card", grid).forEach((card) => {
      const path = card.dataset.path;
      const name = card.querySelector(".video-name").title;
      $$('[data-action="open-folder"]', card).forEach((el) =>
        el.addEventListener("click", () => loadBrowseFolder(panel, path))
      );
      $('[data-action="delete-folder"]', card).addEventListener("click", async () => {
        const ok = await confirmDialog("Delete folder?", `Delete "${name}" and everything inside it? This cannot be undone.`);
        if (!ok) return;
        const res = await fetch(`/api/${panel}/folders/${encodeURIComponent(path)}`, { method: "DELETE" });
        if (res.ok) {
          showToast(`Deleted "${name}"`, "success");
          loadBrowseFolder(panel, state.browse[panel].path);
        } else {
          showToast("Failed to delete folder.", "error");
        }
      });
    });

    bindVideoCardActions(grid, panel, () => loadBrowseFolder(panel, state.browse[panel].path));
  }

  function initFolderCreation(panel) {
    const addBtn = $(`#${panel}-add-folder-btn`);
    if (!addBtn) return;
    const form = $(`#${panel}-new-folder-form`);
    const input = $(`#${panel}-new-folder-name`);
    const cancelBtn = $(`#${panel}-new-folder-cancel`);

    addBtn.addEventListener("click", () => {
      form.hidden = !form.hidden;
      if (!form.hidden) input.focus();
    });
    cancelBtn.addEventListener("click", () => {
      form.hidden = true;
      input.value = "";
    });
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = input.value.trim();
      if (!name) return;
      const res = await fetch(`/api/${panel}/folders`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ parent: state.browse[panel].path, name }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.error || "Could not create folder.", "error");
        return;
      }
      input.value = "";
      form.hidden = true;
      showToast(`Folder "${name}" created`, "success");
      loadBrowseFolder(panel, state.browse[panel].path);
    });
  }

  // ---- Search & sort ----
  function initSearchSort() {
    $$(".search-input").forEach((input) => {
      const panel = input.dataset.panel;
      input.addEventListener("input", () => {
        state.searchTerm[panel] = input.value;
        if (BROWSE_PANELS.includes(panel)) renderBrowseGrid(panel); else renderVideos(panel);
      });
    });
    $$(".sort-select").forEach((select) => {
      const panel = select.dataset.panel;
      state.sortOrder[panel] = select.value;
      select.addEventListener("change", () => {
        state.sortOrder[panel] = select.value;
        if (BROWSE_PANELS.includes(panel)) renderBrowseGrid(panel); else renderVideos(panel);
      });
    });
  }

  // ---- Watch progress / Continue Watching ----
  async function refreshProgress() {
    try {
      const res = await fetch("/api/progress");
      if (!res.ok) return;
      const data = await res.json();
      state.progressList = data.progress || [];
      state.progress = {};
      state.progressList.forEach((e) => {
        (state.progress[e.panel] = state.progress[e.panel] || {})[e.name] = e;
      });
    } catch (err) {
      // keep whatever we had; progress is a nice-to-have
    }
  }

  function timeLeftLabel(entry) {
    if (!entry.duration) return "";
    const minutes = Math.round(Math.max(0, entry.duration - entry.position) / 60);
    if (minutes < 1) return "less than a minute left";
    if (minutes >= 60) return `${Math.floor(minutes / 60)}h ${minutes % 60}m left`;
    return `${minutes} min left`;
  }

  function continueCardHtml(entry, i) {
    const pct = entry.duration ? Math.min(100, (entry.position / entry.duration) * 100) : 0;
    const baseName = entry.name.includes("/") ? entry.name.slice(entry.name.lastIndexOf("/") + 1) : entry.name;
    return `
      <div class="video-card continue-card" data-name="${escapeHtml(entry.name)}" style="--d:${i}">
        <div class="video-thumb" data-action="play">
          <img class="thumb-img" src="/thumb/${entry.panel}/${encodeURIComponent(entry.name)}" alt="" loading="lazy"
               onerror="this.remove()">
          <span class="play-overlay">▶</span>
          <div class="watch-bar"><div class="watch-bar-fill" style="width:${pct}%"></div></div>
        </div>
        <div class="video-info">
          <div class="video-name" data-action="play" title="${escapeHtml(entry.name)}">${escapeHtml(baseName)}</div>
          <div class="video-meta">${timeLeftLabel(entry) || `${Math.round(pct)}% watched`}</div>
        </div>
        <button class="continue-remove" data-action="remove-progress" title="Remove from Continue Watching">✕</button>
      </div>
    `;
  }

  function renderContinueRow(panel) {
    const section = $(`#continue-section-${panel}`);
    if (!section) return;
    const row = $(`#continue-row-${panel}`);
    const entries = state.progressList.filter((e) => e.panel === panel);

    if (!entries.length) {
      section.hidden = true;
      row.innerHTML = "";
      return;
    }

    section.hidden = false;
    row.innerHTML = entries.map((e, i) => continueCardHtml(e, i)).join("");

    $$(".continue-card", row).forEach((card) => {
      card.addEventListener("animationend", () => { card.style.animation = "none"; }, { once: true });
      const name = card.dataset.name;
      $$('[data-action="play"]', card).forEach((el) =>
        el.addEventListener("click", () => openPlayer(panel, name))
      );
      $('[data-action="remove-progress"]', card).addEventListener("click", async () => {
        await fetch(`/api/progress/${panel}/${encodeURIComponent(name)}`, { method: "DELETE" });
        await refreshProgress();
        renderContinueRow(panel);
        rerenderActiveGrid();
      });
    });
  }

  function rerenderActiveGrid() {
    if (BROWSE_PANELS.includes(state.activePanel)) {
      renderBrowseGrid(state.activePanel);
    } else if (state.videosCache[state.activePanel]) {
      renderVideos(state.activePanel);
    }
  }

  function sendProgress() {
    const video = $("#player-video");
    if (!state.player || !video.duration || !video.currentTime) return;
    const { panel, name } = state.player;
    fetch(`/api/progress/${panel}/${encodeURIComponent(name)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ position: video.currentTime, duration: video.duration }),
    }).catch(() => {});
  }

  function initProgressTracking() {
    const video = $("#player-video");
    video.addEventListener("timeupdate", () => {
      if (!state.player) return;
      const now = Date.now();
      if (now - state.player.lastSaved < 5000) return;
      state.player.lastSaved = now;
      sendProgress();
    });
    video.addEventListener("pause", sendProgress);
    // Best effort if the tab is closed mid-playback.
    window.addEventListener("beforeunload", sendProgress);
  }

  // ---- Player modal ----
  const SUBTITLE_LANGUAGE_NAMES = {
    eng: "English", spa: "Spanish", fra: "French", fre: "French", por: "Portuguese",
    tur: "Turkish", deu: "German", ger: "German", ita: "Italian", jpn: "Japanese",
    kor: "Korean", chi: "Chinese", zho: "Chinese", ara: "Arabic", rus: "Russian",
    hin: "Hindi", nld: "Dutch", swe: "Swedish", pol: "Polish", ukr: "Ukrainian",
    und: "Unknown",
  };

  function clearSubtitleTracks(video) {
    $$("track", video).forEach((t) => t.remove());
  }

  async function loadSubtitleTracks(panel, name) {
    const video = $("#player-video");
    clearSubtitleTracks(video);
    try {
      const res = await fetch(`/api/subtitle-tracks/${panel}/${encodeURIComponent(name)}`);
      if (!res.ok) return;
      const data = await res.json();
      const tracks = data.tracks || [];
      let defaultSet = false;
      tracks.forEach((t) => {
        const lang = (t.language || "und").toLowerCase();
        const label = t.title || SUBTITLE_LANGUAGE_NAMES[lang] || lang.toUpperCase();
        const track = document.createElement("track");
        track.kind = "subtitles";
        track.src = `/api/subtitle-track/${panel}/${encodeURIComponent(name)}?index=${t.index}`;
        track.srclang = lang === "und" ? "en" : lang;
        track.label = label;
        if (!defaultSet && lang.startsWith("en")) {
          track.default = true;
          defaultSet = true;
        }
        video.appendChild(track);
      });
    } catch (err) {
      // no embedded subtitle tracks available; ignore
    }
  }

  function openPlayer(panel, name) {
    const modal = $("#player-modal");
    const video = $("#player-video");
    const title = $("#player-title");
    title.textContent = name;
    title.title = name;
    video.src = `/stream/${panel}/${encodeURIComponent(name)}`;
    state.player = { panel, name, lastSaved: 0 };

    const entry = (state.progress[panel] || {})[name];
    if (entry && entry.position > 5) {
      video.addEventListener("loadedmetadata", () => {
        // Re-check against the real duration; back up a few seconds so the
        // viewer re-hears the moment they stopped at.
        if (!video.duration || entry.position < video.duration * 0.95) {
          video.currentTime = Math.max(0, entry.position - 3);
          showToast(`Resuming from ${formatClock(video.currentTime)}`, "info");
        }
      }, { once: true });
    }

    loadSubtitleTracks(panel, name);
    modal.classList.add("active");
  }

  function formatClock(seconds) {
    seconds = Math.floor(seconds);
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    return h
      ? `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`
      : `${m}:${String(s).padStart(2, "0")}`;
  }

  async function closePlayer() {
    const modal = $("#player-modal");
    const video = $("#player-video");
    sendProgress();
    state.player = null;
    video.pause();
    video.removeAttribute("src");
    clearSubtitleTracks(video);
    video.load();
    modal.classList.remove("active");

    await refreshProgress();
    ["movies", ...BROWSE_PANELS].forEach((p) => renderContinueRow(p));
    rerenderActiveGrid();
  }

  // ---- Audio fix (remux incompatible audio, e.g. E-AC-3, to AAC) ----
  async function fixAudio(panel, name, btn, onChanged) {
    btn.disabled = true;
    btn.textContent = "Starting…";
    try {
      const res = await fetch("/api/audio-fix", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ video_panel: panel, video_filename: name }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.error || "Could not start audio fix.", "error");
        btn.disabled = false;
        btn.textContent = "🔈 Fix Audio";
        return;
      }
      showToast("Fixing audio…", "success");
      pollAudioFixJob(data.job_id, btn, onChanged);
    } catch (err) {
      showToast("Could not start audio fix.", "error");
      btn.disabled = false;
      btn.textContent = "🔈 Fix Audio";
    }
  }

  function pollAudioFixJob(jobId, btn, onChanged) {
    const poll = async () => {
      let job;
      try {
        const res = await fetch("/api/audio-fix/jobs");
        const data = await res.json();
        job = (data.jobs || []).find((j) => j.id === jobId);
      } catch (err) {
        setTimeout(poll, 2000);
        return;
      }
      if (!job) return;
      if (job.status === "running") {
        btn.textContent = `Fixing… ${Math.round(job.progress)}%`;
        setTimeout(poll, 2000);
      } else if (job.status === "done") {
        showToast(`Audio fixed: "${job.output_name}"`, "success");
        onChanged();
      } else if (job.status === "error") {
        showToast(`Failed to fix audio: ${job.error || "unknown error"}`, "error");
        btn.disabled = false;
        btn.textContent = "🔈 Fix Audio";
      } else if (job.status === "cancelled") {
        btn.disabled = false;
        btn.textContent = "🔈 Fix Audio";
      }
    };
    poll();
  }

  // ---- Torrents ----
  async function addMagnet(magnet, dest) {
    const res = await fetch("/api/torrents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ magnet, ...dest }),
    });
    return res.ok;
  }

  async function populateTorrentDestSubfolder(panel) {
    const select = $("#torrent-dest-subfolder");
    if (!select) return;
    const current = select.value;
    select.innerHTML = `<option value="">${BROWSE_META[panel].label} (root folder)</option>`;
    try {
      const res = await fetch(`/api/${panel}/folders`);
      const data = await res.json();
      const folders = data.folders || [];
      select.innerHTML += folders.map((f) =>
        `<option value="${escapeHtml(f.path)}">${"— ".repeat(f.depth)}${escapeHtml(f.path.split("/").pop())}</option>`
      ).join("");
      if (folders.some((f) => f.path === current)) select.value = current;
    } catch (err) {
      // keep just the root option on failure
    }
  }

  function initTorrents() {
    const form = $("#magnet-form");
    if (!form) return;

    const input = $("#magnet-input");
    const autoGrow = () => {
      input.style.height = "auto";
      input.style.height = `${input.scrollHeight}px`;
    };
    input.addEventListener("input", autoGrow);

    const destPanel = $("#torrent-dest-panel");
    const destSubfolder = $("#torrent-dest-subfolder");
    destPanel.addEventListener("change", () => {
      const isBrowse = BROWSE_PANELS.includes(destPanel.value);
      destSubfolder.hidden = !isBrowse;
      if (isBrowse) populateTorrentDestSubfolder(destPanel.value);
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const lines = input.value.split("\n").map((l) => l.trim()).filter(Boolean);
      if (!lines.length) {
        showToast("Paste at least one magnet: link.", "error");
        return;
      }

      const magnets = lines.filter((l) => l.toLowerCase().startsWith("magnet:?"));
      const invalidCount = lines.length - magnets.length;
      if (!magnets.length) {
        showToast("None of those look like magnet: links.", "error");
        return;
      }

      const dest = { dest_panel: destPanel.value };
      if (BROWSE_PANELS.includes(destPanel.value)) dest.dest_subfolder = destSubfolder.value;

      let added = 0;
      for (const magnet of magnets) {
        if (await addMagnet(magnet, dest)) added++;
      }
      const failed = magnets.length - added;

      input.value = "";
      autoGrow();
      const parts = [];
      if (added) parts.push(`${added} torrent${added === 1 ? "" : "s"} added`);
      if (failed) parts.push(`${failed} failed`);
      if (invalidCount) parts.push(`${invalidCount} skipped (not a magnet link)`);
      showToast(parts.join(", "), failed || invalidCount ? "error" : "success");
      loadTorrents();
    });
  }

  function startTorrentPolling() {
    stopTorrentPolling();
    state.torrentPollTimer = setInterval(loadTorrents, 2000);
  }

  function stopTorrentPolling() {
    if (state.torrentPollTimer) {
      clearInterval(state.torrentPollTimer);
      state.torrentPollTimer = null;
    }
  }

  const TORRENT_STATE_LABELS = {
    downloading_metadata: "Fetching metadata…",
    checking_files: "Checking files…",
    checking_resume_data: "Checking files…",
    queued_for_checking: "Queued…",
    allocating: "Allocating…",
    downloading: "Downloading",
    finished: "Finished",
    seeding: "Seeding",
  };

  async function loadTorrents() {
    const list = $("#torrent-list");
    if (!list) return;
    try {
      const res = await fetch("/api/torrents");
      const data = await res.json();
      renderTorrents(data.torrents || []);
      (data.rejected || []).forEach((name) => {
        showToast(`Removed "${name}": torrent had no video files.`, "error");
      });
    } catch (err) {
      list.innerHTML = `<p class="empty-state">Could not load torrents.</p>`;
    }
  }

  function torrentMetaLine(t) {
    const stateLabel = t.paused ? "Paused" : (TORRENT_STATE_LABELS[t.state] || t.state);
    const sizeLine = t.size_total_human
      ? `${t.size_done_human} / ${t.size_total_human}`
      : t.size_done_human;
    const speedLine = !t.paused && !t.is_finished
      ? ` · ⬇ ${t.download_rate_human} · ${t.num_peers} peers${t.eta_human ? " · ETA " + t.eta_human : ""}`
      : "";
    return `${stateLabel} · ${t.progress}% · ${sizeLine}${speedLine}`;
  }

  function buildTorrentCard(t) {
    const card = document.createElement("div");
    card.className = "torrent-card";
    card.dataset.id = t.id;
    card.innerHTML = `
      <div class="torrent-info">
        <div class="torrent-name" title="${escapeHtml(t.name)}">${escapeHtml(t.name)}</div>
        <div class="torrent-meta">${torrentMetaLine(t)}</div>
        <div class="progress-bar-track">
          <div class="progress-bar-fill${t.is_finished ? " done" : ""}" style="width:${t.progress}%"></div>
        </div>
      </div>
      <div class="torrent-actions">
        <button class="btn btn-secondary" data-action="pause" title="Pause">⏸</button>
        <button class="btn btn-secondary" data-action="resume" title="Resume" hidden>▶</button>
        <button class="btn btn-danger" data-action="remove" title="Remove from list (keeps downloaded files)">✕</button>
        <button class="btn btn-danger-solid" data-action="delete" title="Remove and delete downloaded files">🗑</button>
      </div>
    `;
    card.addEventListener("animationend", () => { card.style.animation = "none"; }, { once: true });

    const id = t.id;
    $('[data-action="pause"]', card).addEventListener("click", () => setTorrentPaused(id, true));
    $('[data-action="resume"]', card).addEventListener("click", () => setTorrentPaused(id, false));
    $('[data-action="remove"]', card).addEventListener("click", () => removeTorrent(id, false));
    $('[data-action="delete"]', card).addEventListener("click", () => removeTorrent(id, true));

    updateTorrentCard(card, t);
    return card;
  }

  function updateTorrentCard(card, t) {
    $(".torrent-name", card).textContent = t.name;
    $(".torrent-name", card).title = t.name;
    $(".torrent-meta", card).textContent = torrentMetaLine(t);
    const fill = $(".progress-bar-fill", card);
    fill.style.width = `${t.progress}%`;
    fill.classList.toggle("done", t.is_finished);
    $('[data-action="pause"]', card).hidden = t.paused;
    $('[data-action="resume"]', card).hidden = !t.paused;
  }

  function renderTorrents(torrents) {
    const list = $("#torrent-list");
    const emptyState = $(".empty-state", list);

    if (!torrents.length) {
      if (!emptyState) {
        list.innerHTML = `<p class="empty-state">No torrents yet. Paste a magnet link above to start downloading.</p>`;
      }
      return;
    }
    if (emptyState) emptyState.remove();

    const seen = new Set();
    torrents.forEach((t) => {
      seen.add(t.id);
      const existing = list.querySelector(`.torrent-card[data-id="${t.id}"]`);
      if (existing) {
        updateTorrentCard(existing, t);
      } else {
        list.appendChild(buildTorrentCard(t));
      }
    });

    $$(".torrent-card", list).forEach((card) => {
      if (!seen.has(card.dataset.id)) card.remove();
    });
  }

  async function setTorrentPaused(id, paused) {
    await fetch(`/api/torrents/${id}/${paused ? "pause" : "resume"}`, { method: "POST" });
    loadTorrents();
  }

  async function removeTorrent(id, deleteFiles) {
    if (deleteFiles) {
      const ok = await confirmDialog(
        "Delete downloaded files?",
        "This removes the torrent and permanently deletes its downloaded file(s). This cannot be undone."
      );
      if (!ok) return;
    }
    const res = await fetch(`/api/torrents/${id}?delete_files=${deleteFiles ? "1" : "0"}`, {
      method: "DELETE",
    });
    if (res.ok) {
      showToast(deleteFiles ? "Torrent and files removed." : "Torrent removed from list.", "success");
      loadTorrents();
    } else {
      showToast("Failed to remove torrent.", "error");
    }
  }

  // ---- Archive movie search ----
  function renderArchiveResults(results) {
    const grid = $("#archive-results");
    if (!results.length) {
      grid.innerHTML = `<p class="empty-state">No public-domain titles found for that search.</p>`;
      return;
    }

    grid.innerHTML = results.map((r, i) => `
      <div class="video-card" data-identifier="${escapeHtml(r.identifier)}" style="--d:${i}">
        <div class="video-thumb">
          <img class="thumb-img" src="${escapeHtml(r.thumbnail)}" alt="" loading="lazy"
               onerror="this.remove()">
        </div>
        <div class="video-info">
          <div class="video-name" title="${escapeHtml(r.title)}">${escapeHtml(r.title)}</div>
          <div class="video-meta">${r.year ? r.year : "Internet Archive"}</div>
          <div class="video-actions">
            <a class="btn btn-secondary" href="${escapeHtml(r.archive_url)}" target="_blank" rel="noopener">Details</a>
            <button class="btn btn-primary" data-action="archive-download">Download</button>
          </div>
        </div>
      </div>
    `).join("");

    $$(".video-card", grid).forEach((card) => {
      card.addEventListener("animationend", () => { card.style.animation = "none"; }, { once: true });
      const identifier = card.dataset.identifier;
      const title = $(".video-name", card).textContent;
      $('[data-action="archive-download"]', card).addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        btn.textContent = "Adding…";
        const res = await fetch("/api/archive/download", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ identifier }),
        });
        const data = await res.json();
        if (!res.ok) {
          showToast(data.error || `Could not add "${title}".`, "error");
          btn.disabled = false;
          btn.textContent = "Download";
          return;
        }
        showToast(`"${title}" added to Torrents.`, "success");
        btn.textContent = "Added";
      });
    });
  }

  async function runArchiveSearch(query) {
    const grid = $("#archive-results");
    grid.innerHTML = skeletonCards(6);
    try {
      const res = await fetch(`/api/archive/search?q=${encodeURIComponent(query)}`);
      const data = await res.json();
      if (!res.ok) {
        grid.innerHTML = `<p class="empty-state">${escapeHtml(data.error || "Search failed.")}</p>`;
        return;
      }
      renderArchiveResults(data.results || []);
    } catch (err) {
      grid.innerHTML = `<p class="empty-state">Search failed. Check your connection and try again.</p>`;
    }
  }

  function initArchiveSearch() {
    const form = $("#archive-search-form");
    if (!form) return;
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const query = $("#archive-search-input").value.trim();
      if (!query) return;
      runArchiveSearch(query);
    });
  }

  // ---- Upload ----
  function initUploads() {
    $$(".upload-input").forEach((input) => {
      input.addEventListener("change", () => {
        const panel = input.dataset.panel;
        const files = Array.from(input.files);
        input.value = "";
        files.forEach((file) => uploadFile(panel, file));
      });
    });
  }

  function uploadFile(panel, file) {
    const list = $(`#upload-progress-${panel}`);
    const item = document.createElement("div");
    item.className = "upload-progress-item";
    item.innerHTML = `
      <div class="filename"><span>${escapeHtml(file.name)}</span><span class="pct">0%</span></div>
      <div class="progress-bar-track"><div class="progress-bar-fill"></div></div>
    `;
    list.appendChild(item);

    const fill = $(".progress-bar-fill", item);
    const pct = $(".pct", item);

    const formData = new FormData();
    formData.append("file", file);
    if (BROWSE_PANELS.includes(panel) && state.browse[panel].path) {
      formData.append("subfolder", state.browse[panel].path);
    }

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/upload/${panel}`);

    xhr.upload.addEventListener("progress", (e) => {
      if (e.lengthComputable) {
        const p = Math.round((e.loaded / e.total) * 100);
        fill.style.width = `${p}%`;
        pct.textContent = `${p}%`;
      }
    });

    xhr.addEventListener("load", () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        item.classList.add("done");
        pct.textContent = "Done";
        if (state.activePanel === panel && BROWSE_PANELS.includes(panel)) {
          loadBrowseFolder(panel, state.browse[panel].path);
        } else if (state.activePanel === panel) {
          loadVideos(panel);
        }
        try {
          const data = JSON.parse(xhr.responseText);
          if (data.skipped && data.skipped.length) {
            showToast(`Skipped unsupported file: ${data.skipped.join(", ")}`, "error");
          }
        } catch (e) { /* ignore */ }
        setTimeout(() => item.remove(), 4000);
      } else {
        item.classList.add("error");
        pct.textContent = "Failed";
        showToast(`Upload failed: ${file.name}`, "error");
      }
    });

    xhr.addEventListener("error", () => {
      item.classList.add("error");
      pct.textContent = "Failed";
      showToast(`Upload failed: ${file.name}`, "error");
    });

    xhr.send(formData);
  }

  // ---- Drag & drop upload ----
  function initDragDrop() {
    $$(".panel").forEach((panel) => {
      const key = panel.dataset.panel;
      let dragCounter = 0;

      panel.addEventListener("dragenter", (e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        dragCounter++;
        panel.classList.add("drag-active");
      });

      panel.addEventListener("dragover", (e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
      });

      panel.addEventListener("dragleave", () => {
        dragCounter = Math.max(0, dragCounter - 1);
        if (dragCounter === 0) panel.classList.remove("drag-active");
      });

      panel.addEventListener("drop", (e) => {
        e.preventDefault();
        dragCounter = 0;
        panel.classList.remove("drag-active");
        const files = Array.from(e.dataTransfer.files || []);
        files.forEach((file) => uploadFile(key, file));
      });
    });
  }

  // ---- Rename modal ----
  function initRenameModal() {
    $$('[data-action="close-rename-modal"]').forEach((btn) => {
      btn.addEventListener("click", closeRenameModal);
    });
    $("#rename-modal").addEventListener("click", (e) => {
      if (e.target.id === "rename-modal") closeRenameModal();
    });
    $("#rename-save-btn").addEventListener("click", saveRename);
    $("#rename-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") saveRename();
    });
  }

  function openRenameModal(panel, name, onChanged) {
    const baseName = name.includes("/") ? name.slice(name.lastIndexOf("/") + 1) : name;
    state.renameTarget = { panel, name, baseName, onChanged: onChanged || (() => loadVideos(panel)) };
    $("#rename-error").textContent = "";
    const input = $("#rename-input");
    input.value = baseName;
    $("#rename-modal").classList.add("active");
    const dot = baseName.lastIndexOf(".");
    input.focus();
    input.setSelectionRange(0, dot > 0 ? dot : baseName.length);
  }

  function closeRenameModal() {
    $("#rename-modal").classList.remove("active");
    state.renameTarget = null;
  }

  async function saveRename() {
    if (!state.renameTarget) return;
    const { panel, name, baseName, onChanged } = state.renameTarget;
    const newName = $("#rename-input").value.trim();
    if (!newName || newName === baseName) { closeRenameModal(); return; }

    const res = await fetch(`/api/videos/${panel}/${encodeURIComponent(name)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ new_name: newName }),
    });
    const data = await res.json();
    if (!res.ok) {
      $("#rename-error").textContent = data.error || "Could not rename file.";
      return;
    }
    closeRenameModal();
    showToast(`Renamed to "${data.new_name}"`, "success");
    onChanged();
  }

  // ---- Confirm modal ----
  function initConfirmModal() {
    $("#confirm-cancel-btn").addEventListener("click", () => resolveConfirm(false));
    $("#confirm-ok-btn").addEventListener("click", () => resolveConfirm(true));
    $("#confirm-modal").addEventListener("click", (e) => {
      if (e.target.id === "confirm-modal") resolveConfirm(false);
    });
  }

  function resolveConfirm(value) {
    $("#confirm-modal").classList.remove("active");
    if (state.confirmResolve) {
      state.confirmResolve(value);
      state.confirmResolve = null;
    }
  }

  function confirmDialog(title, message) {
    $("#confirm-title").textContent = title;
    $("#confirm-message").textContent = message;
    $("#confirm-modal").classList.add("active");
    return new Promise((resolve) => { state.confirmResolve = resolve; });
  }

  // ---- Toasts ----
  const TOAST_ICONS = { success: "✓", error: "⚠", info: "ℹ" };

  function showToast(message, type = "info", duration = 3800) {
    const container = $("#toast-container");
    const toast = document.createElement("div");
    toast.className = `toast toast-${type}`;

    const icon = document.createElement("span");
    icon.className = "toast-icon";
    icon.textContent = TOAST_ICONS[type] || TOAST_ICONS.info;

    const text = document.createElement("span");
    text.className = "toast-text";
    text.textContent = message;

    toast.appendChild(icon);
    toast.appendChild(text);
    container.appendChild(toast);

    setTimeout(() => {
      toast.classList.add("toast-leaving");
      toast.addEventListener("animationend", () => toast.remove(), { once: true });
    }, duration);
  }

  // ---- FX: gentle orb parallax, soft card highlight, button ripple ----
  function initFX() {
    document.addEventListener("click", (e) => {
      const btn = e.target.closest(".btn");
      if (!btn) return;
      const rect = btn.getBoundingClientRect();
      const size = Math.max(rect.width, rect.height) * 1.4;
      const ripple = document.createElement("span");
      ripple.className = "ripple";
      ripple.style.width = `${size}px`;
      ripple.style.height = `${size}px`;
      ripple.style.left = `${e.clientX - rect.left - size / 2}px`;
      ripple.style.top = `${e.clientY - rect.top - size / 2}px`;
      btn.appendChild(ripple);
      ripple.addEventListener("animationend", () => ripple.remove());
    });

    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    const bgOrbs = $(".bg-orbs");
    let raf = null;
    window.addEventListener("mousemove", (e) => {
      if (raf) return;
      raf = requestAnimationFrame(() => {
        if (bgOrbs) {
          const dx = (e.clientX / window.innerWidth - 0.5) * 14;
          const dy = (e.clientY / window.innerHeight - 0.5) * 14;
          bgOrbs.style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
        }
        raf = null;
      });
    }, { passive: true });

    document.addEventListener("mousemove", (e) => {
      const card = e.target.closest(".video-card");
      if (!card) return;
      const rect = card.getBoundingClientRect();
      const px = (e.clientX - rect.left) / rect.width;
      const py = (e.clientY - rect.top) / rect.height;
      card.style.setProperty("--lx", `${px * 100}%`);
      card.style.setProperty("--ly", `${py * 100}%`);
    }, { passive: true });
  }

  // ---- Splash / welcome screen ----
  function dismissSplash() {
    const splash = $("#splash");
    if (!splash) return;
    splash.classList.add("splash-hide");
    sessionStorage.setItem("cinebox-splash-seen", "1");
  }

  function initSplash() {
    const splash = $("#splash");
    if (!splash) return;

    if (sessionStorage.getItem("cinebox-splash-seen")) {
      splash.classList.add("splash-skip");
      return;
    }

    $$(".js-splash-dismiss", splash).forEach((btn) => btn.addEventListener("click", dismissSplash));

    // Scroll-triggered reveals (cards, features, zoom words)
    const io = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          entry.target.classList.add("in");
          io.unobserve(entry.target);
        }
      });
    }, { root: splash, threshold: 0.2 });
    $$(".w-reveal, .w-zoom", splash).forEach((el) => io.observe(el));

    // Custom cursor: dot tracks the pointer, ring lags via CSS transition
    // and grows over interactive elements. Fine pointers only.
    const ring = $("#w-cursor-ring");
    const dot = $("#w-cursor-dot");
    const finePointer = window.matchMedia("(hover: hover) and (pointer: fine)").matches;
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (ring && dot && finePointer && !reducedMotion) {
      splash.addEventListener("pointermove", (e) => {
        splash.classList.add("w-cursor-on");
        const t = `translate(${e.clientX}px, ${e.clientY}px) translate(-50%, -50%)`;
        dot.style.transform = t;
        ring.style.transform = t;
      }, { passive: true });
      splash.addEventListener("pointerover", (e) => {
        ring.classList.toggle("hover", !!e.target.closest("a, button, [data-hover]"));
      });
    }
  }

  // ---- Theme toggle (dark by default; choice persists in localStorage) ----
  function initThemeToggle() {
    const btn = $("#theme-toggle");
    if (!btn) return;
    const icon = $("#theme-toggle-icon");
    const label = $("#theme-toggle-label");

    // The button shows what you'd switch TO.
    const apply = (theme) => {
      document.documentElement.dataset.theme = theme;
      const light = theme === "light";
      icon.textContent = light ? "🌙" : "☀️";
      label.textContent = light ? "Dark mode" : "Light mode";
    };

    apply(localStorage.getItem("cinebox-theme") === "light" ? "light" : "dark");

    btn.addEventListener("click", () => {
      const next = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      localStorage.setItem("cinebox-theme", next);
      apply(next);
    });
  }

  // ---- Disk space ----
  async function loadDiskSpace() {
    try {
      const res = await fetch("/api/disk");
      if (!res.ok) return;
      const data = await res.json();
      $("#disk-free").textContent = `${data.free_human} free`;
      $("#disk-detail").textContent = `${data.used_human} of ${data.total_human} used`;
      const fill = $("#disk-bar-fill");
      fill.style.width = `${data.percent_used}%`;
      fill.classList.toggle("disk-bar-warn", data.percent_used >= 90);
      $("#disk-widget").hidden = false;
    } catch (err) {
      /* keep the widget hidden if the endpoint is unreachable */
    }
  }

  function initDiskSpace() {
    loadDiskSpace();
    setInterval(loadDiskSpace, 60000);
  }

  // ---- Init ----
  document.addEventListener("DOMContentLoaded", () => {
    initSplash();
    initThemeToggle();
    initFX();
    initTabs();
    initUploads();
    initDragDrop();
    initRenameModal();
    initConfirmModal();
    BROWSE_PANELS.forEach((p) => initFolderCreation(p));
    initSearchSort();
    initTorrents();
    initArchiveSearch();
    initDiskSpace();
    initProgressTracking();
    $("#brand-refresh").addEventListener("click", () => window.location.reload());
    $('[data-action="close-player-modal"]').addEventListener("click", closePlayer);
    $("#player-modal").addEventListener("click", (e) => {
      if (e.target.id === "player-modal") closePlayer();
    });
    loadPanel(state.activePanel);
  });
})();
