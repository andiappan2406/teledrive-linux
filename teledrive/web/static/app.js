/* TeleDrive Linux Web UI */
(() => {
  const state = {
    currentPath: "/",
    currentView: "files",
    status: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtBytes(bytes) {
    if (!bytes) return "0 B";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    let v = bytes;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(v >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
  }

  function fmtDate(ts) {
    if (!ts) return "—";
    return new Date(ts * 1000).toLocaleString([], {
      year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"
    });
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("toastStack").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    const isJson = (res.headers.get("content-type") || "").includes("application/json");
    const data = isJson ? await res.json() : await res.text();
    if (!res.ok) {
      const detail = (isJson && (data.detail || data.message)) || String(data) || `HTTP ${res.status}`;
      throw new Error(detail);
    }
    return data;
  }

  function switchView(view) {
    state.currentView = view;
    document.querySelectorAll(".nav-item").forEach((b) =>
      b.classList.toggle("active", b.dataset.view === view)
    );
    document.querySelectorAll(".view").forEach((v) =>
      v.classList.toggle("active", v.id === `view-${view}`)
    );
    if (view === "files") loadFiles(state.currentPath);
    if (view === "trash") loadTrash();
    if (view === "backup" || view === "settings" || view === "mount") refreshStatus();
  }

  async function refreshStatus() {
    try {
      const st = await api("/api/status");
      state.status = st;
      const ready = st.authorized && st.config.channel_selected;
      const dot = $("connectionBadge").querySelector(".dot");
      dot.className = `dot ${ready ? "online" : "offline"}`;
      $("connectionText").textContent = ready
        ? `Connected · ${st.config.channel_title || "Vault"}`
        : st.authorized
        ? "Select a storage channel"
        : "Setup required";

      $("storageSummary").textContent = `${st.stats.file_count} files · ${fmtBytes(st.stats.total_bytes)}`;
      $("cacheUsageText").textContent = fmtBytes(st.stats.cache_bytes || 0);
      $("lastSyncText").textContent = st.stats.last_manifest_sync
        ? fmtDate(Number(st.stats.last_manifest_sync))
        : "Never";

      $("davUrlText").textContent = st.config.dav_url;
      $("httpDavUrlText").textContent = st.config.webdav_url;

      $("setupBanner").hidden = ready;
      $("lockBanner").hidden = !(st.config.encryption_enabled && !st.unlocked);
      $("btnLockToggle").hidden = !st.config.encryption_enabled;
      $("btnLockToggle").textContent = st.unlocked ? "🔒 Lock Vault" : "🔓 Unlock Vault";

      if (st.config.phone) $("cfgPhone").value = $("cfgPhone").value || st.config.phone;
      $("setChunkMb").value = st.config.chunk_size_mb;
      $("setCacheMb").value = st.config.max_cache_mb;
      $("setAutoSync").checked = !!st.config.auto_sync_manifest;
    } catch (e) {
      toast(`Status error: ${e.message}`, "err");
    }
  }

  function renderBreadcrumbs(path) {
    const bc = $("breadcrumbs");
    bc.innerHTML = "";
    const parts = path.split("/").filter(Boolean);
    const addCrumb = (label, target) => {
      const btn = document.createElement("button");
      btn.className = "crumb";
      btn.textContent = label;
      btn.onclick = () => loadFiles(target);
      bc.appendChild(btn);
    };
    addCrumb("My Drive", "/");
    let acc = "";
    parts.forEach((p) => {
      const sep = document.createElement("span");
      sep.textContent = "/";
      bc.appendChild(sep);
      acc += "/" + p;
      addCrumb(p, acc);
    });
  }

  function renderFileRows(folders, files) {
    const body = $("fileTableBody");
    body.innerHTML = "";
    $("emptyState").hidden = folders.length + files.length > 0;

    folders.forEach((f) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><div class="item-name"><span class="item-icon">📁</span><span></span></div></td>
        <td class="col-size">—</td>
        <td class="col-date">${fmtDate(f.updated_at)}</td>
        <td class="col-sec"><span class="badge">Folder</span></td>
        <td class="col-actions">
          <div class="row-actions">
            <button class="btn btn-ghost btn-sm" data-act="rename-folder">Rename</button>
            <button class="btn btn-danger btn-sm" data-act="trash-folder">Trash</button>
          </div>
        </td>`;
      tr.querySelector(".item-name span:last-child").textContent = f.name;
      tr.querySelector(".item-name").onclick = () => loadFiles(f.path);
      tr.querySelector('[data-act="rename-folder"]').onclick = async () => {
        const name = prompt("New folder name:", f.name);
        if (!name || name === f.name) return;
        const parent = f.path.slice(0, f.path.lastIndexOf("/")) || "";
        const next = `${parent}/${name}`.replace(/\/+/g, "/");
        await api("/api/folders/rename", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ old_path: f.path, new_path: next }),
        });
        toast("Folder renamed");
        loadFiles(state.currentPath);
      };
      tr.querySelector('[data-act="trash-folder"]').onclick = async () => {
        if (!confirm(`Move folder "${f.name}" to Trash?`)) return;
        await api(`/api/folders?path=${encodeURIComponent(f.path)}`, { method: "DELETE" });
        toast("Moved to Trash");
        loadFiles(state.currentPath);
      };
      body.appendChild(tr);
    });

    files.forEach((f) => {
      const tr = document.createElement("tr");
      const icon = f.mime_type.startsWith("image/") ? "🖼"
        : f.mime_type.startsWith("video/") ? "🎬"
        : f.mime_type.startsWith("audio/") ? "🎵"
        : f.mime_type === "application/pdf" ? "📄"
        : "📦";
      tr.innerHTML = `
        <td><div class="item-name"><span class="item-icon">${icon}</span><span></span></div></td>
        <td class="col-size">${fmtBytes(f.size)}</td>
        <td class="col-date">${fmtDate(f.updated_at)}</td>
        <td class="col-sec">${f.encrypted ? '<span class="badge badge-enc">AES-256</span>' : '<span class="badge">SHA-256</span>'}</td>
        <td class="col-actions">
          <div class="row-actions">
            <button class="btn btn-ghost btn-sm" data-act="dl">Download</button>
            <button class="btn btn-ghost btn-sm" data-act="verify" title="Verify SHA-256">Verify</button>
            <button class="btn btn-ghost btn-sm" data-act="rename">Rename</button>
            <button class="btn btn-danger btn-sm" data-act="trash">Trash</button>
          </div>
        </td>`;
      tr.querySelector(".item-name span:last-child").textContent = f.name;
      tr.querySelector(".item-name").onclick = () => openPreview(f);
      tr.querySelector('[data-act="dl"]').onclick = () => {
        window.location.href = `/api/download/${f.id}`;
      };
      tr.querySelector('[data-act="verify"]').onclick = async () => {
        try {
          toast(`Verifying ${f.name}...`);
          const res = await api(`/api/files/${f.id}/verify`, { method: "POST" });
          toast(res.ok ? `✅ ${f.name} checksum verified (${res.chunks_verified} chunks)` : `❌ Checksum mismatch!`, res.ok ? "ok" : "err");
        } catch (e) {
          toast(e.message, "err");
        }
      };
      tr.querySelector('[data-act="rename"]').onclick = async () => {
        const name = prompt("New file name:", f.name);
        if (!name || name === f.name) return;
        const parent = f.path.slice(0, f.path.lastIndexOf("/")) || "";
        const next = `${parent}/${name}`.replace(/\/+/g, "/");
        await api("/api/files/rename", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ old_path: f.path, new_path: next }),
        });
        toast("File renamed");
        loadFiles(state.currentPath);
      };
      tr.querySelector('[data-act="trash"]').onclick = async () => {
        await api(`/api/files/${f.id}`, { method: "DELETE" });
        toast("Moved to Trash (recoverable)");
        loadFiles(state.currentPath);
        refreshStatus();
      };
      body.appendChild(tr);
    });
  }

  async function loadFiles(path = "/") {
    state.currentPath = path;
    renderBreadcrumbs(path);
    try {
      const data = await api(`/api/files?path=${encodeURIComponent(path)}`);
      renderFileRows(data.folders, data.files);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  async function loadTrash() {
    const data = await api("/api/trash");
    const body = $("trashTableBody");
    body.innerHTML = "";
    const total = data.folders.length + data.files.length;
    $("trashEmpty").hidden = total > 0;

    data.folders.forEach((f) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>📁 ${f.name}</td><td class="muted">${f.path}</td><td class="col-size">—</td>
        <td class="col-actions"><button class="btn btn-secondary btn-sm">Restore</button></td>`;
      tr.querySelector("button").onclick = async () => {
        await api(`/api/trash/restore/folder/${f.id}`, { method: "POST" });
        toast("Folder restored");
        loadTrash();
      };
      body.appendChild(tr);
    });

    data.files.forEach((f) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${f.name}</td><td class="muted">${f.path}</td><td class="col-size">${fmtBytes(f.size)}</td>
        <td class="col-actions"><div class="row-actions">
          <button class="btn btn-secondary btn-sm" data-act="restore">Restore</button>
          <button class="btn btn-danger btn-sm" data-act="purge">Delete Forever</button>
        </div></td>`;
      tr.querySelector('[data-act="restore"]').onclick = async () => {
        await api(`/api/trash/restore/file/${f.id}`, { method: "POST" });
        toast("File restored");
        loadTrash();
        refreshStatus();
      };
      tr.querySelector('[data-act="purge"]').onclick = async () => {
        if (!confirm(`Permanently delete "${f.name}" from both local index and Telegram?`)) return;
        await api(`/api/trash/purge/${f.id}`, { method: "DELETE" });
        toast("Permanently deleted");
        loadTrash();
        refreshStatus();
      };
      body.appendChild(tr);
    });
  }

  async function uploadFiles(fileList) {
    for (const file of fileList) {
      toast(`Uploading ${file.name} (${fmtBytes(file.size)})...`);
      const fd = new FormData();
      fd.append("file", file);
      fd.append("folder", state.currentPath);
      try {
        await api("/api/upload", { method: "POST", body: fd });
        toast(`✅ Uploaded ${file.name}`);
      } catch (e) {
        toast(`Upload failed (${file.name}): ${e.message}`, "err");
      }
    }
    loadFiles(state.currentPath);
    refreshStatus();
  }

  function openPreview(f) {
    const url = `/api/download/${f.id}?inline=true`;
    $("previewTitle").textContent = f.name;
    const body = $("previewBody");
    body.innerHTML = "";
    if (f.mime_type.startsWith("image/")) {
      const img = document.createElement("img"); img.src = url; body.appendChild(img);
    } else if (f.mime_type.startsWith("video/")) {
      const v = document.createElement("video"); v.src = url; v.controls = true; v.autoplay = true; body.appendChild(v);
    } else if (f.mime_type.startsWith("audio/")) {
      const a = document.createElement("audio"); a.src = url; a.controls = true; a.autoplay = true; body.appendChild(a);
    } else if (f.mime_type === "application/pdf") {
      const ifr = document.createElement("iframe"); ifr.src = url; ifr.style.width = "100%"; ifr.style.height = "70vh"; body.appendChild(ifr);
    } else {
      body.innerHTML = `<div style="text-align:center"><p>No inline preview for <code>${f.mime_type}</code></p><a class="btn btn-primary" href="/api/download/${f.id}">Download File</a></div>`;
    }
    $("previewModal").hidden = false;
  }

  // Event bindings
  document.querySelectorAll(".nav-item").forEach((b) =>
    b.addEventListener("click", () => switchView(b.dataset.view))
  );
  $("btnOpenSetup").onclick = () => switchView("settings");
  $("btnUploadTrigger").onclick = () => $("fileInput").click();
  $("fileInput").onchange = (e) => {
    if (e.target.files.length) uploadFiles(e.target.files);
    e.target.value = "";
  };
  $("btnRefresh").onclick = () => {
    loadFiles(state.currentPath);
    refreshStatus();
  };
  $("btnNewFolder").onclick = async () => {
    const name = prompt("Folder name:");
    if (!name) return;
    const target = `${state.currentPath}/${name}`.replace(/\/+/g, "/");
    await api("/api/folders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: target }),
    });
    toast(`Created folder "${name}"`);
    loadFiles(state.currentPath);
  };

  // Search
  let searchTimer;
  $("searchInput").oninput = (e) => {
    clearTimeout(searchTimer);
    const q = e.target.value.trim();
    searchTimer = setTimeout(async () => {
      if (!q) return loadFiles(state.currentPath);
      const data = await api(`/api/search?q=${encodeURIComponent(q)}`);
      renderFileRows(data.folders, data.files);
    }, 250);
  };

  // Drag & drop
  const dz = $("dropzone");
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer.files.length) uploadFiles(e.dataTransfer.files);
  });

  // Preview close
  $("btnClosePreview").onclick = $("previewBackdrop").onclick = () => {
    $("previewModal").hidden = true;
    $("previewBody").innerHTML = "";
  };

  // Mount
  $("btnCopyDav").onclick = () => {
    navigator.clipboard.writeText($("davUrlText").textContent);
    toast("WebDAV URL copied");
  };
  $("btnMountGio").onclick = async () => {
    const res = await api("/api/mount/gio", { method: "POST" });
    $("mountResult").textContent = res.ok
      ? `✅ Mounted ${res.url} — open your file manager sidebar!`
      : `Could not auto-mount: ${res.stderr || "open manually via Other Locations"}`;
  };

  // Backup & Recovery
  $("btnSyncManifest").onclick = async () => {
    try {
      const res = await api("/api/backup/sync", { method: "POST" });
      toast(`✅ Manifest synced (${res.files} files, msg #${res.message_id})`);
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnRecoverManifest").onclick = async () => {
    if (!confirm("Rebuild local index from the latest manifest in Telegram?")) return;
    try {
      const res = await api("/api/backup/recover", { method: "POST" });
      toast(`✅ Recovered ${res.files} files & ${res.folders} folders!`);
      loadFiles("/");
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };
  $("importManifestInput").onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const fd = new FormData();
    fd.append("file", f);
    try {
      const res = await api("/api/backup/import", { method: "POST", body: fd });
      toast(`✅ Imported ${res.files} files & ${res.folders} folders!`);
      loadFiles("/");
      refreshStatus();
    } catch (err) { toast(err.message, "err"); }
    e.target.value = "";
  };
  $("btnClearCache").onclick = async () => {
    const res = await api("/api/cache/clear", { method: "POST" });
    toast(`Cleared ${res.removed_chunks} cached chunks (${fmtBytes(res.freed_bytes)} freed)`);
    refreshStatus();
  };

  // Auth & Setup
  $("btnSaveCreds").onclick = async () => {
    try {
      await api("/api/auth/credentials", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          api_id: Number($("cfgApiId").value),
          api_hash: $("cfgApiHash").value,
          phone: $("cfgPhone").value,
        }),
      });
      $("authMessage").textContent = "✅ Credentials saved. Now click 'Send Login Code'.";
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnSendCode").onclick = async () => {
    try {
      const res = await api("/api/auth/send-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone: $("cfgPhone").value }),
      });
      $("authMessage").textContent = `${res.message} Enter the code in the "Login Code" box above and click "Sign In to Telegram".`;
      const codeInput = $("cfgCode");
      codeInput.disabled = false;
      codeInput.scrollIntoView({ behavior: "smooth", block: "center" });
      codeInput.style.borderColor = "#3b82f6";
      codeInput.focus();
      toast("Code sent! Type it in the Login Code box.");
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnSignIn").onclick = async () => {
    try {
      const res = await api("/api/auth/sign-in", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          phone: $("cfgPhone").value,
          code: $("cfgCode").value,
          password: $("cfg2FA").value || null,
        }),
      });
      if (res.requires_2fa) {
        $("authMessage").textContent = "Enter your 2FA password above and click Sign In again.";
        return;
      }
      $("authMessage").textContent = `✅ Signed in as ${res.user.first_name || res.user.username || res.user.phone}`;
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };

  // Channels
  $("btnLoadChannels").onclick = async () => {
    try {
      const res = await api("/api/channels");
      const sel = $("channelSelect");
      sel.innerHTML = "";
      res.channels.forEach((c) => {
        const opt = document.createElement("option");
        opt.value = c.id;
        opt.textContent = `${c.title} (${c.id})`;
        sel.appendChild(opt);
      });
      toast(`Loaded ${res.channels.length} channels`);
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnSelectChannel").onclick = async () => {
    const sel = $("channelSelect");
    if (!sel.value) return;
    const title = sel.options[sel.selectedIndex].textContent.replace(/\s*\(\d+\)$/, "");
    await api("/api/channels/select", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ channel_id: Number(sel.value), title }),
    });
    toast(`Active vault channel set to "${title}"`);
    refreshStatus();
  };
  $("btnCreateChannel").onclick = async () => {
    try {
      const res = await api("/api/channels/create", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: $("newChannelTitle").value || "TeleDrive Linux Vault" }),
      });
      toast(`✅ Created & selected private channel "${res.channel.title}"`);
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };

  // Encryption
  $("btnEnableEnc").onclick = async () => {
    try {
      await api("/api/encryption/configure", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: true, passphrase: $("encPassphrase").value }),
      });
      toast("🔒 AES-256-GCM encryption enabled! Keep your passphrase backed up.");
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnDisableEnc").onclick = async () => {
    if (!confirm("Disable encryption for NEW uploads? (Existing encrypted files remain encrypted.)")) return;
    await api("/api/encryption/configure", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: false }),
    });
    toast("Encryption disabled for new uploads");
    refreshStatus();
  };
  $("btnUnlock").onclick = async () => {
    try {
      const remember = $("rememberUnlock") ? $("rememberUnlock").checked : false;
      await api("/api/encryption/unlock", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ passphrase: $("unlockPassphrase").value, remember }),
      });
      $("unlockPassphrase").value = "";
      toast(remember ? "🔓 Vault unlocked (auto-unlock enabled on this PC)" : "🔓 Vault unlocked");
      refreshStatus();
    } catch (e) { toast(e.message, "err"); }
  };
  $("btnLockToggle").onclick = async () => {
    if (state.status?.unlocked) {
      await api("/api/encryption/lock", { method: "POST" });
      toast("🔒 Vault locked");
      refreshStatus();
    } else {
      $("unlockPassphrase").focus();
    }
  };

  // Settings
  $("btnSaveSettings").onclick = async () => {
    await api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chunk_size_mb: Number($("setChunkMb").value),
        max_cache_mb: Number($("setCacheMb").value),
        auto_sync_manifest: $("setAutoSync").checked,
      }),
    });
    toast("Settings saved");
    refreshStatus();
  };

  // Init
  refreshStatus();
  loadFiles("/");
})();
