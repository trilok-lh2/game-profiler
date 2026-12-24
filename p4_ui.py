"""The Perforce mode of the browser UI: its form, its browser script and its server handlers.

Kept apart from ``game_ui.py`` so that the shared UI file only gets a few hooks. The password reaches the server
only in the request that needs it (browse, history preview, start); it is given to ``p4`` in the environment, never
saved in the form settings, the UI state, the browser's storage or a log line.
"""
from __future__ import annotations

import os
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

import p4_metrics

PASSWORD_FIELD = "p4_password"
TREE_SOURCES = ("download", "full", "local")
# Form fields kept between visits (in the browser and in the UI state). Never the password.
SETTINGS = ("p4_port", "p4_user", "p4_fingerprint", "p4_paths", "p4_history", "p4_changelist", "p4_tree_source",
            "p4_local_dir", "p4_workspace", "p4_client_prefix")


def default_workspaces_dir(docker: bool, root: Path) -> str:
    """Folder of synced Perforce workspaces (mounted read-only in Docker), used instead of downloading."""
    return os.environ.get("DEFAULT_P4_WORKSPACES_DIR",
                          "/data/p4-workspaces" if docker else str((root / "p4-workspaces").resolve()))


def _text(fields: dict[str, list[str]], name: str) -> str:
    return fields.get(name, [""])[0].strip()


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def form_settings(fields: dict[str, list[str]]) -> dict[str, str]:
    out = {name: _text(fields, name) for name in SETTINGS}
    out["p4_tree_source"] = out["p4_tree_source"] if out["p4_tree_source"] in TREE_SOURCES else "download"
    return out


def _histories(text: str) -> dict[str, str]:
    """``PATH=HISTORY`` lines -> ``{normalized path: normalized history}``. Raises ValueError."""
    out = {}
    for line in _lines(text):
        path, sep, history = line.rpartition("=")
        if not sep:
            raise ValueError(f"history path line without PATH=: {line!r}")
        out[p4_metrics.normalize_depot_path(path)] = p4_metrics.normalize_depot_path(history)
    return out


def _connect(fields: dict[str, list[str]]) -> p4_metrics.P4Conn:
    port, user = _text(fields, "p4_port"), _text(fields, "p4_user")
    if not port or not user:
        raise ValueError("Enter the Perforce server and user first.")
    conn = p4_metrics.P4Conn(port=port, user=user, password=fields.get(PASSWORD_FIELD, [""])[0])
    p4_metrics.connect(conn, fingerprint=_text(fields, "p4_fingerprint"))
    return conn


def _respond_error(log: Callable[..., None], what: str, fields: dict[str, list[str]], exc: Exception,
                   ) -> tuple[int, dict[str, Any]]:
    log(f"{what} failed port={_text(fields, 'p4_port')!r} user={_text(fields, 'p4_user')!r}: {str(exc)[:300]}")
    return HTTPStatus.BAD_REQUEST, {"error": str(exc)[:500]}


def discover(fields: dict[str, list[str]], log: Callable[..., None]) -> tuple[int, dict[str, Any]]:
    """What is below ``p4_browse``: the depots ("" ), a stream depot's streams, or a folder's sub-folders.

    Each item: ``{path, label, open (has something below), add (can be measured)}``."""
    where = _text(fields, "p4_browse").rstrip("/")
    try:
        conn = _connect(fields)
        if not where:
            items = [{"path": f"//{d['name']}", "label": f"//{d['name']}  ({d['type']} depot)", "open": True,
                      "add": d["type"] != "stream"} for d in p4_metrics.list_depots(conn)]
        else:
            if not where.startswith("//") or any(ch in where for ch in "@#*") or "..." in where:
                raise ValueError(f"not a depot folder: {where!r}")
            depot = where[2:].split("/", 1)[0]
            types = {d["name"]: d["type"] for d in p4_metrics.list_depots(conn)}
            if "/" not in where[2:] and types.get(depot) == "stream":
                items = [{"path": s["stream"], "label": f"{s['stream']}  ({s['type']}"
                          + (f", parent {s['parent']}" if s["parent"] != "none" else "") + ")", "open": True, "add": True}
                         for s in sorted(p4_metrics.list_streams(conn, depot), key=lambda s: s["stream"].lower())]
            else:
                items = [{"path": d["dir"], "label": d["dir"], "open": True, "add": True}
                         for d in p4_metrics.run_marshal(conn, "dirs", f"{where}/*", timeout=120) if d.get("dir")]
        log(f"Discover p4 ok port={conn.port!r} user={conn.user!r} at={where or '//'!r} count={len(items)}")
    except Exception as exc:  # noqa: BLE001 - P4Error messages carry no credentials (scrubbed)
        return _respond_error(log, "Discover p4", fields, exc)
    return HTTPStatus.OK, {"at": where, "items": items}


def preview(fields: dict[str, list[str]], log: Callable[..., None]) -> tuple[int, dict[str, Any]]:
    """For each lines path: where its commits are counted from, as the run will do it, so the user sees and can
    change it before starting. A row with an error blocks the start."""
    try:
        paths = _lines(fields.get("p4_paths", [""])[0])
        if not paths:
            raise ValueError("Add at least one depot path or stream.")
        given = _histories(fields.get("p4_history", [""])[0])
        conn = _connect(fields)
    except Exception as exc:  # noqa: BLE001
        return _respond_error(log, "Preview p4", fields, exc)
    rows = []
    for raw in paths:
        row: dict[str, Any] = {"input": raw}
        try:
            path = p4_metrics.normalize_depot_path(raw)
            row["path"] = path
            suggested = p4_metrics.resolve_scope(conn, path)
            scope = p4_metrics.resolve_scope(conn, path, given.get(path, "")) if path in given else suggested
            row.update(
                stream=scope.stream, history=[p + "..." for p in scope.history],
                suggested=[p + "..." for p in suggested.history], override=given.get(path, ""),
                warnings=scope.warnings)
        except Exception as exc:  # noqa: BLE001
            row["error"] = str(exc)[:300]
        rows.append(row)
    log(f"Preview p4 ok port={conn.port!r} user={conn.user!r} paths={len(rows)}")
    return HTTPStatus.OK, {"rows": rows}


def add_to_command(fields: dict[str, list[str]], command: list[str], env: dict[str, str], *, resume: bool,
                   workspaces_dir: str) -> str:
    """Append the Perforce options to the profiler command; "" when fine, else the error to show."""
    password = fields.get(PASSWORD_FIELD, [""])[0]
    if password:
        env["P4_PASSWORD"] = password  # the environment only: never argv, never a file
    if resume:
        return ""  # the targets come from the run's repos.json
    port, user = _text(fields, "p4_port"), _text(fields, "p4_user")
    paths = _lines(fields.get("p4_paths", [""])[0])
    if not (port and user and paths):
        return "Enter the Perforce server and user, and add at least one depot path or stream."
    try:
        normalized = [p4_metrics.normalize_depot_path(p) for p in paths]
        histories = _histories(fields.get("p4_history", [""])[0])
    except ValueError as exc:
        return str(exc)
    command.extend(["--p4-port", port, "--p4-user", user])
    for path in normalized:
        command.extend(["--p4-path", path])
    for path, history in histories.items():
        if path in normalized:
            command.extend(["--p4-history-path", f"{path}={history}"])
    changelist = _text(fields, "p4_changelist")
    if changelist:
        if not changelist.isdigit() or int(changelist) < 1:
            return "The changelist must be a submitted changelist number, or empty for the newest."
        command.extend(["--p4-changelist", str(int(changelist))])
    for flag, name in (("--p4-fingerprint", "p4_fingerprint"), ("--p4-client-prefix", "p4_client_prefix")):
        if _text(fields, name):
            command.extend([flag, _text(fields, name)])
    source = _text(fields, "p4_tree_source")
    if source == "full":
        command.append("--p4-full-download")
    elif source == "local":
        root = Path(workspaces_dir)
        if not root.is_dir():
            return (f"Workspaces folder not found: {workspaces_dir}. Put your synced workspace there "
                    "(./p4-workspaces, or set DEFAULT_P4_WORKSPACES_DIR), or choose to download.")
        sub = _text(fields, "p4_local_dir").strip("/\\")
        if sub:
            if len(normalized) != 1:
                return "A workspace folder can be given for one depot path at a time."
            folder = (root / sub).resolve()
            if root.resolve() != folder and root.resolve() not in folder.parents:
                return "The workspace folder must be inside the workspaces folder."
            command.extend(["--p4-local-dir", f"{normalized[0]}={folder}"])
        else:
            command.extend(["--p4-local-root", str(root)])
        if _text(fields, "p4_workspace"):
            command.extend(["--p4-workspace", _text(fields, "p4_workspace")])
    return ""


CHOICE_HTML = """
  <label class="choice"><input type="radio" name="mode" value="p4"> <strong>Perforce (server)</strong><span class="small">Depot paths and streams on a Perforce (Helix Core) server. Read-only; needs <code>p4</code> on the machine running this UI (the Docker image has it).</span></label>"""

FIELDS_HTML = """
  <style>#p4-browser .repo-option{align-items:center;gap:8px}#p4-browser button{margin-top:0}#p4-preview-box input{min-height:36px}</style>
  <div id="p4-fields" class="hidden">
    <label class="field">Server (P4PORT)<span class="req">*</span></label><input name="p4_port" id="p4-port" placeholder="ssl:perforce.example.com:1666" autocomplete="off" spellcheck="false">
    <label class="field">User<span class="req">*</span></label><input name="p4_user" id="p4-user" autocomplete="off" spellcheck="false">
    <label class="field">Password <span class="small">(held in memory for this run only; given to p4 in its environment and turned into a ticket; never saved or logged)</span></label><input name="p4_password" id="p4-password" type="password" autocomplete="off" spellcheck="false">
    <label class="field">SSL fingerprint <span class="small">(only for an <code>ssl:</code> server: the fingerprint your Perforce admin confirmed; it is never accepted automatically)</span></label><input name="p4_fingerprint" id="p4-fingerprint" autocomplete="off" spellcheck="false">
    <div class="inline-actions"><button type="button" id="p4-browse-root" class="secondary">List depots and streams</button><span class="small" id="p4-browse-at"></span></div>
    <div id="p4-browser" class="repo-picker hidden"></div>
    <label class="field">Depot paths or streams to measure<span class="req">*</span> <span class="small">(one per line; Add from the list above or type them)</span></label>
    <textarea name="p4_paths" id="p4-paths" placeholder="//depot/Game/Main&#10;//GameStreams/main"></textarea>
    <div class="inline-actions"><button type="button" id="p4-preview" class="secondary">Show history paths</button><span class="small" id="p4-preview-state"></span></div>
    <div id="p4-preview-box"></div>
    <textarea name="p4_history" id="p4-history" hidden></textarea>
    <label class="field">Changelist <span class="small">(empty: the newest submitted one when the run starts; files and history both stop there)</span></label><input name="p4_changelist" id="p4-changelist" type="number" min="1" autocomplete="off">
    <label class="field">Where do the files come from?</label>
    <select name="p4_tree_source" id="p4-tree-source"><option value="download">Download the changelist: code and the files the rules read (binary assets stay empty placeholders)</option><option value="full">Download every file of the changelist, binary assets included</option><option value="local">Use a workspace I already synced on this computer</option></select>
    <div id="p4-local-fields" class="hidden">
      <p class="notice"><strong>Synced workspace:</strong> put it in the workspaces folder (default <code>./p4-workspaces</code>, or <code>DEFAULT_P4_WORKSPACES_DIR</code>; read-only in Docker). It is read in place and never changed: no <code>p4</code> command runs in it.</p>
      <label class="field">Folder inside the workspaces folder <span class="small">(empty: found as <code>&lt;path under the depot&gt;</code> or <code>&lt;depot&gt;/&lt;path&gt;</code>; one depot path only when given)</span></label><input name="p4_local_dir" id="p4-local-dir" placeholder="studio-ws" autocomplete="off" spellcheck="false">
      <label class="field">Workspace name <span class="small">(recommended: every file's revision is compared with the changelist; without it only names and sizes are)</span></label><input name="p4_workspace" id="p4-workspace" autocomplete="off" spellcheck="false">
    </div>
    <label class="field">Temporary client name prefix <span class="small">(optional, for servers whose triggers require a name pattern; the client is <code>&lt;prefix&gt;lh2-profiler-&lt;random&gt;</code> and is deleted at the end)</span></label><input name="p4_client_prefix" id="p4-client-prefix" autocomplete="off" spellcheck="false">
    <p class="notice"><strong>Perforce:</strong> each path becomes one row. Lines are counted on that path (one branch or stream) at the pinned changelist; commits on its history path, shown above before the run, which you can change. Nothing on the server is changed: only reading commands run, and a download goes through a temporary client that is deleted at the end. Reading file lists and line counts of the history has its own time limit (<code>P4_DETAIL_TIMEOUT</code>); what does not fit is left out with a warning.</p>
  </div>"""

SCRIPT = r"""<script>
(function(){
const $=s=>document.querySelector(s);
const val=n=>(($('[name='+n+']')||{}).value||'').trim();
let userHistory={};   // normalized path -> history path the user typed
let previewedKey=null, previewRows=[];
function conn(){ return {p4_port:val('p4_port'), p4_user:val('p4_user'), p4_password:($('#p4-password')||{}).value||'', p4_fingerprint:val('p4_fingerprint')}; }
function paths(){ return val('p4_paths').split(/\n+/).map(s=>s.trim()).filter(Boolean); }
function historyLines(){ return Object.entries(userHistory).filter(([,v])=>v).map(([p,v])=>p+'='+v); }
function syncHistory(){ $('#p4-history').value=historyLines().join('\n'); }
function key(){ return JSON.stringify([conn().p4_port, conn().p4_user, paths(), historyLines()]); }
function showState(){
  const el=$('#p4-preview-state');
  if (!paths().length) { el.textContent=''; return; }
  el.textContent = previewedKey===key() ? 'History paths checked.' : 'Press Show history paths to check where commits are counted from.';
  el.className='small '+(previewedKey===key() ? 'success-text' : 'warning-text');
}
function addPath(path){
  const list=paths(); if (!list.includes(path)) list.push(path);
  $('#p4-paths').value=list.join('\n'); showState(); preview();
}
async function browse(where){
  showFormError('');
  const box=$('#p4-browser'); const button=$('#p4-browse-root');
  setButtonLoading(button, true, 'List depots and streams');
  box.innerHTML='<p class="picker-loading">Reading the server…</p>'; box.classList.remove('hidden');
  try {
    const payload=await postDiscover('/discover/p4', {...conn(), p4_browse:where||''});
    $('#p4-browse-at').textContent=payload.at ? 'In '+payload.at : 'Depots';
    box.innerHTML='';
    if (payload.at) {
      const up=payload.at.lastIndexOf('/')>1 ? payload.at.slice(0, payload.at.lastIndexOf('/')) : '';
      const row=document.createElement('div'); row.className='repo-option';
      const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Up'; b.onclick=()=>browse(up);
      row.appendChild(b); box.appendChild(row);
    }
    if (!payload.items.length) { const p=document.createElement('p'); p.className='picker-empty'; p.textContent='Nothing below this folder.'; box.appendChild(p); }
    payload.items.forEach(item=>{
      const row=document.createElement('div'); row.className='repo-option';
      const name=document.createElement('span'); name.textContent=item.label; name.style.flex='1';
      row.appendChild(name);
      if (item.open) { const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Open'; b.onclick=()=>browse(item.path); row.appendChild(b); }
      if (item.add) { const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Add'; b.onclick=()=>addPath(item.path); row.appendChild(b); }
      box.appendChild(row);
    });
  } catch (error) {
    box.classList.add('hidden'); showFormError(error.message);
  } finally { setButtonLoading(button, false); }
}
function cell(tr, text, mono){ const td=document.createElement('td'); td.textContent=text; if (mono) td.style.fontFamily='var(--mono)'; tr.appendChild(td); return td; }
function renderPreview(rows){
  const box=$('#p4-preview-box'); box.innerHTML='';
  const table=document.createElement('table');
  const head=document.createElement('tr'); ['Lines from','Commits counted from','Change it to'].forEach(t=>{ const th=document.createElement('th'); th.textContent=t; head.appendChild(th); });
  table.appendChild(head);
  rows.forEach(row=>{
    const tr=document.createElement('tr');
    cell(tr, (row.path||row.input)+(row.stream ? '  (stream '+row.stream+')' : ''), true);
    if (row.error) { const td=cell(tr, row.error); td.className='bad'; td.colSpan=2; table.appendChild(tr); return; }
    const td=cell(tr, row.history.join(', '), true);
    if (row.override) td.appendChild(Object.assign(document.createElement('div'), {className:'small', textContent:'suggested: '+row.suggested.join(', ')}));
    (row.warnings||[]).forEach(w=>td.appendChild(Object.assign(document.createElement('div'), {className:'small warning-text', textContent:w})));
    const inputCell=document.createElement('td');
    const input=document.createElement('input'); input.dataset.path=row.path; input.value=userHistory[row.path]||''; input.placeholder='e.g. //depot/Game'; input.spellcheck=false;
    input.addEventListener('input', ()=>{ userHistory[row.path]=input.value.trim(); syncHistory(); showState(); persistFormSettings(readFormSettings()); });
    inputCell.appendChild(input); tr.appendChild(inputCell); table.appendChild(tr);
  });
  box.appendChild(table);
}
async function preview(){
  showFormError('');
  if (!paths().length) { $('#p4-preview-box').innerHTML=''; showState(); return false; }
  const button=$('#p4-preview'); setButtonLoading(button, true, 'Show history paths');
  const asked=key();
  try {
    syncHistory();
    const payload=await postDiscover('/preview/p4', {...conn(), p4_paths:paths().join('\n'), p4_history:historyLines().join('\n')});
    previewRows=payload.rows; renderPreview(previewRows);
    previewedKey = previewRows.some(r=>r.error) ? null : asked;
    return previewedKey!==null;
  } catch (error) { previewedKey=null; showFormError(error.message); return false; }
  finally { setButtonLoading(button, false); showState(); }
}
function chooseSource(){ $('#p4-local-fields').classList.toggle('hidden', val('p4_tree_source')!=='local'); }
window.p4ReadSettings=function(data){
  syncHistory();
  const out={};
  ['p4_port','p4_user','p4_fingerprint','p4_paths','p4_history','p4_changelist','p4_tree_source','p4_local_dir','p4_workspace','p4_client_prefix'].forEach(n=>out[n]=data.get(n)||'');
  return out;   // never the password
};
window.p4RestoreSettings=function(settings){
  ['p4_port','p4_user','p4_fingerprint','p4_paths','p4_history','p4_changelist','p4_local_dir','p4_workspace','p4_client_prefix'].forEach(n=>{ const el=$('[name='+n+']'); if (el && settings[n]!=null) el.value=settings[n]; });
  if (settings.p4_tree_source) $('#p4-tree-source').value=settings.p4_tree_source;
  userHistory={};
  (settings.p4_history||'').split(/\n+/).filter(Boolean).forEach(line=>{ const i=line.lastIndexOf('='); if (i>0) userHistory[line.slice(0,i)]=line.slice(i+1); });
  chooseSource(); showState();
};
// The start is refused until the history paths of exactly these paths were shown: the run counts commits there.
window.p4Validate=function(errors){
  if (!val('p4_port')) errors.push(['p4-port','Enter the Perforce server (P4PORT).']);
  if (!val('p4_user')) errors.push(['p4-user','Enter the Perforce user.']);
  if (!paths().length) errors.push(['p4-paths','Add at least one depot path or stream.']);
  else if (previewedKey!==key()) {
    errors.push(['p4-paths','Check where commits are counted from (below), then press Create output again.']);
    if (val('p4_port') && val('p4_user')) preview();
  }
};
document.addEventListener('DOMContentLoaded', ()=>{
  $('#p4-browse-root').addEventListener('click', ()=>browse(''));
  $('#p4-preview').addEventListener('click', preview);
  $('#p4-tree-source').addEventListener('change', chooseSource);
  $('#p4-paths').addEventListener('input', showState);
  ['p4_port','p4_user'].forEach(n=>$('[name='+n+']').addEventListener('input', showState));
  chooseSource();
});
})();
</script>"""
