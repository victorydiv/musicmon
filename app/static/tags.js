// "Extended tags" dialog in the Library tab: shows every tag field of one song
// or a whole album. Only fields that were edited are sent to the server.
(() => {
  const dialog = document.getElementById("tags-dialog");
  if (!dialog) return;
  const $ = sel => dialog.querySelector(sel);
  const body = $("tbody"), note = $(".tags-note"), save = $(".tags-save");
  let target = null;   // {folder, id}; an empty id means the whole album
  let original = {};   // name -> field as sent by the server
  let fileCount = 0;

  const call = async (url, opts) => {
    const r = await fetch(url, { cache: "no-store", ...opts });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `The server answered ${r.status}`);
    return data;
  };
  const say = (text, failed = false) => {
    note.textContent = text;
    note.classList.toggle("status-error", failed);
  };
  const plural = n => `${n} file${n === 1 ? "" : "s"}`;

  function addRow(name, value, varied, hint) {
    const tr = body.insertRow();
    const nameCell = tr.insertCell(), valueCell = tr.insertCell(), buttonCell = tr.insertCell();
    if (name) {
      nameCell.textContent = name;
      tr.dataset.name = name;
    } else {
      const input = document.createElement("input");
      input.type = "text";
      input.placeholder = "Field, e.g. COMPOSER";
      input.setAttribute("list", "tag-names");
      input.setAttribute("aria-label", "Field name");
      nameCell.append(input);
    }
    const area = document.createElement("textarea");
    area.value = value;
    area.rows = Math.min(8, value.split("\n").length);
    area.placeholder = hint || "";
    area.setAttribute("aria-label", name ? `Value of ${name}` : "Value");
    tr.original = value;
    tr.keep = varied;  // differs between files: left alone unless typed in
    area.addEventListener("input", () => { tr.edited = true; tr.keep = varied && !area.value.trim(); });
    valueCell.append(area);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn small";
    remove.textContent = "Remove";
    remove.addEventListener("click", () => tr.remove());
    buttonCell.append(remove);
    return tr;
  }

  // {name: [values]} for the fields that differ from what was loaded.
  function changes() {
    const now = {}, keep = new Set();
    for (const tr of body.rows) {
      const value = tr.edited ? tr.querySelector("textarea").value.trim() : tr.original;
      const name = (tr.dataset.name || tr.querySelector("input").value).trim().toUpperCase();
      if (tr.keep) { keep.add(name); continue; }
      if (!name) {
        if (value) throw new Error(`Give the field with the value "${value}" a name.`);
        continue;
      }
      if (!tr.dataset.name && !value) continue;
      (now[name] ||= []).push(value);
    }
    const out = {};
    for (const name of new Set([...Object.keys(original), ...Object.keys(now)])) {
      if (keep.has(name) && !now[name]) continue;
      const values = (now[name] || []).filter(v => v);
      const old = original[name];
      if (old && !old.varied && JSON.stringify(old.values) === JSON.stringify(values)) continue;
      out[name] = values;
    }
    return out;
  }

  async function open(btn) {
    const wanted = target = { folder: btn.dataset.folder, id: btn.dataset.id || "" };
    original = {};
    body.replaceChildren();
    $("h2").textContent = target.id ? "Extended tags: this song" : "Extended tags: whole album";
    $(".tags-target").textContent = btn.dataset.name;
    $(".tags-other").textContent = "";
    say("Reading tags…");
    save.disabled = $(".tags-add").disabled = true;
    dialog.showModal();
    try {
      const data = await call(dialog.dataset.url + "?" + new URLSearchParams(wanted));
      if (target !== wanted) return;  // closed or reopened meanwhile
      fileCount = data.files;
      for (const f of data.fields) {
        original[f.name] = f;
        if (f.varied) {
          const about = [];
          if (f.distinct > 1) about.push(`${f.distinct} different values`);
          if (f.have < data.files) about.push(`on ${f.have} of ${plural(data.files)}`);
          addRow(f.name, "", true, `< keep > (${about.join(", ")})`);
        } else {
          f.values.forEach(v => addRow(f.name, v, false));
        }
      }
      if (data.other.length) $(".tags-other").textContent = `Also present, not editable here: ${data.other.join(", ")}.`;
      say(wanted.id ? "Changes apply to this song only."
        : `Changes apply to all songs in this album (${plural(data.files)}). Fields marked < keep > differ between songs and stay as they are unless you type a value.`);
      save.textContent = wanted.id ? "Save" : `Save to ${plural(data.files)}`;
      save.disabled = $(".tags-add").disabled = false;
    } catch (e) {
      if (target === wanted) say(e.message, true);
    }
  }

  async function submit() {
    let changed;
    try { changed = changes(); } catch (e) { say(e.message, true); return; }
    const names = Object.keys(changed);
    if (!names.length) { dialog.close(); return; }
    if (!target.id && fileCount > 1) {
      const perSong = names.filter(n => changed[n].length && ["TITLE", "TRACKNUMBER", "TRACK"].includes(n));
      const varied = names.filter(n => original[n] && original[n].distinct > 1 && !perSong.includes(n));
      const lines = [];
      if (perSong.length) lines.push(`${perSong.join(", ")} will be the same on all ${fileCount} songs.`);
      if (varied.length) lines.push(`The different values of ${varied.join(", ")} will be replaced or removed on all ${fileCount} songs.`);
      if (lines.length && !confirm(lines.join("\n") + "\n\nSave anyway?")) return;
    }
    save.disabled = true;
    say("Saving…");
    try {
      await call(dialog.dataset.url, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...target, changes: changed }),
      });
      location.reload();
    } catch (e) {
      say(e.message, true);
      save.disabled = false;
    }
  }

  document.querySelectorAll("button.tags").forEach(btn => btn.addEventListener("click", () => open(btn)));
  $(".tags-add").addEventListener("click", () => addRow("", "", false).querySelector("input").focus());
  $(".tags-cancel").addEventListener("click", () => dialog.close());
  save.addEventListener("click", submit);
  dialog.addEventListener("close", () => { if (!dialog.open) target = null; });
})();
