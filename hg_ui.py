"""The Mercurial mode of the browser UI: its form, its browser script and its server handlers.

Kept apart from ``game_ui.py`` so that the shared UI file only gets a few hooks. The repositories are folders in the
repositories folder (``./hg-repos``, ``DEFAULT_HG_REPOS_DIR``; read-only in Docker). Before a run the UI shows every
open head of each repository and the one that will be measured; the user can pick another. A head chosen only for
being the newest has to be confirmed (or another picked) before the run starts: the server checks that too.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

import hg_metrics

# Form fields kept between visits (in the browser and in the UI state).
SETTINGS = ("hg_repos", "hg_branch", "hg_rev", "hg_heads", "hg_picks")
MAX_HEADS_SHOWN = 50  # open heads listed (with a file count each) per repository
MISSING = ("Mercurial is missing. Close the profiler and start it with run.bat, run.sh or run.command, which set it up "
           "(or: python -m pip install --require-hashes -r requirements-hg.txt).")

# What the last preview showed for each set of inputs: (folder, branch, rev, heads) -> measured node, or "" when that
# head was chosen only for being the newest (it must be confirmed by picking it).
_PREVIEWED: dict[tuple[str, str, str, str], str] = {}
_LOCK = threading.Lock()


def default_repos_dir(docker: bool, root: Path) -> str:
    """Folder of local Mercurial repositories, one per sub-folder (mounted read-only in Docker)."""
    return os.environ.get("DEFAULT_HG_REPOS_DIR", "/data/hg-repos" if docker else str((root / "hg-repos").resolve()))


def _text(fields: dict[str, list[str]], name: str) -> str:
    return fields.get(name, [""])[0].strip()


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def form_settings(fields: dict[str, list[str]]) -> dict[str, str]:
    return {name: _text(fields, name) for name in SETTINGS}


def _names(fields: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for name in _lines(fields.get("hg_repos", [""])[0]):
        name = name.strip("/\\")
        if name and name not in out:
            out.append(name)
    return out


def _folder(root: Path, name: str) -> Path:
    """The repository folder ``name`` inside the repositories folder. Raises ValueError."""
    folder = (root / name).resolve()
    base = root.resolve()
    if folder == base or base not in folder.parents:
        raise ValueError(f"{name}: the repository must be a folder inside the repositories folder")
    if not (folder / ".hg").is_dir():
        raise ValueError(f"{name}: not a Mercurial repository (no .hg folder) in the repositories folder")
    return folder


def _per_name(text: str, names: list[str], what: str, *, shared: bool) -> dict[str, str]:
    """``NAME=VALUE`` lines, or one bare ``VALUE`` for every repository (``shared``) or for the only one.

    Raises ValueError."""
    out: dict[str, str] = {}
    bare = ""
    for line in _lines(text):
        key, sep, value = line.rpartition("=")
        if sep and key.strip().strip("/\\") in names:
            out[key.strip().strip("/\\")] = value.strip()
        elif sep and key.strip():
            raise ValueError(f"{what}: {key.strip()} is not one of the repositories chosen")
        elif bare:
            raise ValueError(f"{what}: give one value, or NAME=VALUE lines, one per repository")
        else:
            bare = line
    if bare:
        if not shared and len(names) > 1:
            raise ValueError(f"{what} names commits of one repository: with several, write NAME=VALUE lines")
        for name in names:
            out.setdefault(name, bare)
    return out


def _heads(text: str, what: str) -> str:
    nodes = [n.lower() for n in re.split(r"[\s,]+", text) if n]
    bad = [n for n in nodes if not re.fullmatch(r"[0-9a-f]{40}", n)]
    if bad:
        raise ValueError(f"{what}: saved heads are full 40-character hashes (from hg_source.json), not {bad[0]!r}")
    return ",".join(nodes)


def _inputs(fields: dict[str, list[str]], root: Path) -> list[dict[str, Any]]:
    """One entry per chosen repository: folder, branch, rev (the head picked in the preview first), heads, picked.

    Raises ValueError."""
    names = _names(fields)
    if not names:
        raise ValueError("Choose at least one repository from the repositories folder.")
    branches = _per_name(fields.get("hg_branch", [""])[0], names, "Branch or bookmark", shared=True)
    revs = _per_name(fields.get("hg_rev", [""])[0], names, "Commit", shared=False)
    heads = _per_name(fields.get("hg_heads", [""])[0], names, "Saved heads", shared=False)
    picks = _per_name(fields.get("hg_picks", [""])[0], names, "Picked head", shared=False)
    out = []
    for name in names:
        pick = picks.get(name, "").lower()
        if pick and not re.fullmatch(r"[0-9a-f]{40}", pick):
            raise ValueError(f"{name}: the picked head is not a full hash")
        out.append({"name": name, "folder": _folder(root, name), "branch": "" if pick else branches.get(name, ""),
                    "rev": pick or revs.get(name, ""), "heads": _heads(heads.get(name, ""), f"{name} saved heads"),
                    "picked": bool(pick)})
    return out


def _key(entry: dict[str, Any]) -> tuple[str, str, str, str]:
    return (str(entry["folder"]), entry["branch"], entry["rev"], entry["heads"])


def discover(fields: dict[str, list[str]], log: Callable[..., None], repos_dir: str) -> tuple[int, dict[str, Any]]:
    """The Mercurial repositories in the repositories folder: each sub-folder with a ``.hg`` folder."""
    root = Path(repos_dir)
    if not root.is_dir():
        return HTTPStatus.BAD_REQUEST, {"error": f"Repositories folder not found: {repos_dir}. Put your repositories "
                                        "there (./hg-repos, or set DEFAULT_HG_REPOS_DIR)."}
    items = [{"path": d.name, "label": d.name, "add": True}
             for d in sorted(root.iterdir(), key=lambda d: d.name.lower()) if d.is_dir() and (d / ".hg").is_dir()]
    log(f"Discover hg ok count={len(items)}")
    return HTTPStatus.OK, {"at": str(root), "items": items}


def _head_row(h: hg_metrics.HgRepo, c: hg_metrics.Commit, measured: hg_metrics.Commit) -> dict[str, Any]:
    return {"rev": c.rev, "node": c.node, "branch": c.branch, "bookmarks": c.bookmarks, "date": c.date,
            "closed": c.closes, "files": len(hg_metrics.manifest(h, c.rev)), "measured": c.rev == measured.rev}


def _preview_one(entry: dict[str, Any], log: logging.Logger) -> dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="lh2-hg-preview-"))
    try:
        h = hg_metrics.open_repo(entry["folder"], tmp / "work", log)
        try:
            pin_rev, pin_node = hg_metrics.tip(h)
            if pin_rev < 0:
                raise hg_metrics.HgError(f"{entry['name']} has no commits")
            commits = hg_metrics.read_commits(h, f"0:{pin_rev}", 600)
            sel = hg_metrics.select(h, commits, name=entry["name"], given_rev=entry["rev"],
                                    given_heads=[n for n in entry["heads"].split(",") if n],
                                    given_branch=entry["branch"])
            heads = [_head_row(h, c, sel.chosen) for c in sel.open_heads[:MAX_HEADS_SHOWN]]
            measured = next((r for r in heads if r["measured"]), None) or _head_row(h, sel.chosen, sel.chosen)
        finally:
            hg_metrics.close_repo(h)
    finally:
        hg_metrics.remove_tree(tmp)
    return {"pin": {"rev": pin_rev, "node": pin_node}, "commits": len(sel.history), "rule": sel.rule,
            "heads": heads, "more_heads": max(0, len(sel.open_heads) - MAX_HEADS_SHOWN), "measured": measured,
            "chosen_by": sel.chosen_by, "needs_confirm": sel.chosen_by == "newest head", "warnings": sel.warnings}


def preview(fields: dict[str, list[str]], log: Callable[..., None], repos_dir: str) -> tuple[int, dict[str, Any]]:
    """For each repository: every open head, the one that will be measured and why, as the run will choose it."""
    if not hg_metrics.hg_available():
        return HTTPStatus.BAD_REQUEST, {"error": MISSING}
    try:
        entries = _inputs(fields, Path(repos_dir))
    except ValueError as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)[:500]}
    quiet = logging.getLogger("hg-ui-preview")
    rows = []
    for entry in entries:
        row: dict[str, Any] = {"name": entry["name"], "picked": entry["picked"]}
        try:
            row.update(_preview_one(entry, quiet))
            with _LOCK:
                _PREVIEWED[_key(entry)] = "" if row["needs_confirm"] else row["measured"]["node"]
        except (hg_metrics.HgError, OSError, ValueError) as exc:
            row["error"] = str(exc)[:300]
        rows.append(row)
    log(f"Preview hg repos={len(rows)} errors={sum(1 for r in rows if 'error' in r)} "
        f"to_confirm={sum(1 for r in rows if r.get('needs_confirm'))}")
    return HTTPStatus.OK, {"rows": rows}


def add_to_command(fields: dict[str, list[str]], command: list[str], *, resume: bool, repos_dir: str) -> str:
    """Append the Mercurial options to the profiler command; "" when fine, else the error to show."""
    if resume:
        return ""  # the targets come from the run's repos.json
    if not hg_metrics.hg_available():
        return MISSING
    root = Path(repos_dir)
    if not root.is_dir():
        return f"Repositories folder not found: {repos_dir}. Put your repositories there (./hg-repos, or set DEFAULT_HG_REPOS_DIR)."
    try:
        entries = _inputs(fields, root)
    except ValueError as exc:
        return str(exc)
    for entry in entries:
        if entry["picked"]:
            continue  # the user picked this head in the preview: it is measured
        with _LOCK:
            seen = _PREVIEWED.get(_key(entry))
        if seen is None:
            return f"{entry['name']}: press Show heads first to see which head will be measured."
        if not seen:
            return (f"{entry['name']}: the head to measure was chosen only for being the newest. Confirm it, or pick "
                    "another head, under Show heads.")
    for entry in entries:
        folder = str(entry["folder"])
        command.extend(["--hg-repo", folder])
        for flag, value in (("--hg-branch", entry["branch"]), ("--hg-rev", entry["rev"]), ("--hg-heads", entry["heads"])):
            if value:
                command.extend([flag, f"{folder}={value}"])
    return ""


CHOICE_HTML = """
  <label class="choice"><input type="radio" name="mode" value="hg"> <strong>Mercurial (local)</strong><span class="small">Mercurial repositories in a folder on this computer. Read-only: read through a temporary view, never changed; nothing is downloaded.</span></label>"""

FIELDS_HTML = """
  <style>#hg-browser .repo-option{align-items:center;gap:8px}#hg-browser button{margin-top:0}#hg-preview-box table{margin-top:8px}#hg-preview-box td,#hg-preview-box th{vertical-align:top}#hg-preview-box .measured td{font-weight:600}</style>
  <div id="hg-fields" class="hidden">
    <p class="notice"><strong>Repositories folder:</strong> put each repository (a folder with <code>.hg</code>) in <code>__HG_REPOS_DIR__</code> (default <code>./hg-repos</code>, or <code>DEFAULT_HG_REPOS_DIR</code>; read-only in Docker).</p>
    <div class="inline-actions"><button type="button" id="hg-list" class="secondary">List repositories</button><span class="small" id="hg-list-at"></span></div>
    <div id="hg-browser" class="repo-picker hidden"></div>
    <label class="field">Repositories to measure<span class="req">*</span> <span class="small">(folder names, one per line; Add from the list above or type them)</span></label>
    <textarea name="hg_repos" id="hg-repos" placeholder="my-game&#10;my-tools"></textarea>
    <label class="field">Branch or bookmark <span class="small">(empty: <code>default</code>; with several repositories also <code>NAME=branch</code> lines)</span></label><input name="hg_branch" id="hg-branch" placeholder="default" autocomplete="off" spellcheck="false">
    <label class="field">Commit <span class="small">(optional: a hash, revision number, tag or bookmark whose files are measured; one repository, or <code>NAME=commit</code> lines)</span></label><input name="hg_rev" id="hg-rev" autocomplete="off" spellcheck="false">
    <label class="field">Saved heads <span class="small">(optional: the <code>heads</code> of an earlier run's <code>hg_source.json</code>, to repeat it exactly; one repository, or <code>NAME=hash,hash</code> lines)</span></label><textarea name="hg_heads" id="hg-heads" spellcheck="false"></textarea>
    <div class="inline-actions"><button type="button" id="hg-preview" class="secondary">Show heads</button><span class="small" id="hg-preview-state"></span></div>
    <div id="hg-preview-box"></div>
    <textarea name="hg_picks" id="hg-picks" hidden></textarea>
    <p class="notice"><strong>Mercurial:</strong> each repository becomes one row. The newest commit is pinned when the run starts. Commits are counted on every branch, merges and closed branches included (secret ones are left out); lines on one branch: of several open heads, the one with the <code>@</code> bookmark, then <code>main</code>, <code>master</code>, <code>trunk</code> or <code>default</code>, else the newest, which you must confirm. Largefiles and LFS files are never downloaded.</p>
  </div>"""

SCRIPT = r"""<script>
(function(){
const $=s=>document.querySelector(s);
const val=n=>(($('[name='+n+']')||{}).value||'').trim();
let picks={};   // repository name -> full hash of the head the user picked
let previewedKey=null, previewRows=[];
function repos(){ return [...new Set(val('hg_repos').split(/\n+/).map(s=>s.trim().replace(/^[\\/]+|[\\/]+$/g,'')).filter(Boolean))]; }
function pickLines(){ const names=repos(); return Object.entries(picks).filter(([n,v])=>v && names.includes(n)).map(([n,v])=>n+'='+v); }
function syncPicks(){ $('#hg-picks').value=pickLines().join('\n'); }
function key(){ return JSON.stringify([repos(), val('hg_branch'), val('hg_rev'), val('hg_heads'), pickLines()]); }
function showState(){
  const el=$('#hg-preview-state');
  if (!repos().length) { el.textContent=''; return; }
  const checked=previewedKey===key();
  const open=checked && previewRows.some(r=>r.needs_confirm);
  el.textContent = !checked ? 'Press Show heads to see which head of each repository will be measured.' : open ? 'Confirm the head marked below, or pick another.' : 'Heads checked.';
  el.className='small '+(checked && !open ? 'success-text' : 'warning-text');
}
function addRepo(name){
  const list=repos(); if (!list.includes(name)) list.push(name);
  $('#hg-repos').value=list.join('\n'); showState(); preview();
}
async function listRepos(){
  showFormError('');
  const box=$('#hg-browser'); const button=$('#hg-list');
  setButtonLoading(button, true, 'List repositories');
  box.innerHTML='<p class="picker-loading">Reading the repositories folder…</p>'; box.classList.remove('hidden');
  try {
    const payload=await postDiscover('/discover/hg', {});
    $('#hg-list-at').textContent='In '+payload.at;
    box.innerHTML='';
    if (!payload.items.length) { const p=document.createElement('p'); p.className='picker-empty'; p.textContent='No folder with .hg in the repositories folder.'; box.appendChild(p); }
    payload.items.forEach(item=>{
      const row=document.createElement('div'); row.className='repo-option';
      const name=document.createElement('span'); name.textContent=item.label; name.style.flex='1'; row.appendChild(name);
      const b=document.createElement('button'); b.type='button'; b.className='secondary'; b.textContent='Add'; b.onclick=()=>addRepo(item.path); row.appendChild(b);
      box.appendChild(row);
    });
  } catch (error) { box.classList.add('hidden'); showFormError(error.message); }
  finally { setButtonLoading(button, false); }
}
function cell(tr, text, mono){ const td=document.createElement('td'); td.textContent=text; if (mono) td.style.fontFamily='var(--mono)'; tr.appendChild(td); return td; }
function note(parent, text, cls){ parent.appendChild(Object.assign(document.createElement('div'), {className:'small '+(cls||''), textContent:text})); }
function pick(name, node){ if (node) picks[name]=node; else delete picks[name]; syncPicks(); persistFormSettings(readFormSettings()); preview(); }
function headName(h){ return h.branch+(h.bookmarks.length ? '  ['+h.bookmarks.join(', ')+']' : '')+(h.closed ? '  (closed)' : ''); }
function renderPreview(rows){
  const box=$('#hg-preview-box'); box.innerHTML='';
  rows.forEach(row=>{
    const card=document.createElement('div'); card.className='notice'; card.dataset.repo=row.name;
    const title=document.createElement('strong'); title.textContent=row.name; card.appendChild(title);
    if (row.error) { note(card, row.error, 'bad'); box.appendChild(card); return; }
    note(card, row.commits.toLocaleString()+' commits counted ('+row.rule+'); newest commit r'+row.pin.rev+' '+row.pin.node.slice(0,12)+', pinned again when the run starts.');
    const table=document.createElement('table');
    const head=document.createElement('tr'); ['Measure','Branch [bookmarks]','Commit','Date (UTC)','Files'].forEach(t=>{ const th=document.createElement('th'); th.textContent=t; head.appendChild(th); });
    table.appendChild(head);
    const list=row.heads.some(h=>h.measured) ? row.heads : [row.measured, ...row.heads];
    list.forEach(h=>{
      const tr=document.createElement('tr'); if (h.measured) tr.className='measured';
      const radioCell=document.createElement('td');
      const radio=document.createElement('input'); radio.type='radio'; radio.name='hg-head-'+row.name; radio.value=h.node; radio.checked=h.measured;
      radio.addEventListener('change', ()=>pick(row.name, h.node)); radioCell.appendChild(radio); tr.appendChild(radioCell);
      cell(tr, headName(h));
      cell(tr, 'r'+h.rev+' '+h.node.slice(0,12), true);
      cell(tr, (h.date||'no date').replace('T',' ').slice(0,16));
      cell(tr, h.files.toLocaleString());
      table.appendChild(tr);
    });
    card.appendChild(table);
    if (row.more_heads) note(card, row.more_heads+' more open heads are not listed.');
    const why={'head given':'the head you picked or gave','commit given':'the commit you gave','only head':'the only open head of the branch','newest head':'only the newest of the open heads: no @, main, master, trunk or default bookmark marks one','newest closed head':'the newest head of a closed branch'}[row.chosen_by] || (/^bookmark .* given$/.test(row.chosen_by) ? 'the bookmark you gave, '+row.chosen_by.slice(9,-6) : /^bookmark /.test(row.chosen_by) ? 'the open head with the bookmark '+row.chosen_by.slice(9) : row.chosen_by);
    note(card, 'Measured: r'+row.measured.rev+' '+row.measured.node.slice(0,12)+' ('+why+').', row.needs_confirm ? 'warning-text' : '');
    (row.warnings||[]).forEach(w=>note(card, w, 'warning-text'));
    const actions=document.createElement('div'); actions.className='inline-actions';
    if (row.needs_confirm) {
      const b=document.createElement('button'); b.type='button'; b.textContent='Confirm: measure this newest head'; b.className='secondary'; b.dataset.confirm=row.name;
      b.onclick=()=>pick(row.name, row.measured.node); actions.appendChild(b);
    }
    if (row.picked) {
      const b=document.createElement('button'); b.type='button'; b.textContent='Use the automatic choice'; b.className='secondary';
      b.onclick=()=>pick(row.name, ''); actions.appendChild(b);
    }
    if (actions.children.length) card.appendChild(actions);
    box.appendChild(card);
  });
}
async function preview(){
  showFormError('');
  if (!repos().length) { $('#hg-preview-box').innerHTML=''; previewRows=[]; showState(); return false; }
  const button=$('#hg-preview'); setButtonLoading(button, true, 'Show heads');
  syncPicks();
  const asked=key();
  try {
    const payload=await postDiscover('/preview/hg', {hg_repos:repos().join('\n'), hg_branch:val('hg_branch'), hg_rev:val('hg_rev'), hg_heads:val('hg_heads'), hg_picks:pickLines().join('\n')});
    previewRows=payload.rows; renderPreview(previewRows);
    previewedKey = previewRows.some(r=>r.error) ? null : asked;
    return previewedKey!==null;
  } catch (error) { previewedKey=null; previewRows=[]; $('#hg-preview-box').innerHTML=''; showFormError(error.message); return false; }
  finally { setButtonLoading(button, false); showState(); }
}
window.hgReadSettings=function(data){
  syncPicks();
  const out={};
  ['hg_repos','hg_branch','hg_rev','hg_heads','hg_picks'].forEach(n=>out[n]=data.get(n)||'');
  return out;
};
window.hgRestoreSettings=function(settings){
  ['hg_repos','hg_branch','hg_rev','hg_heads','hg_picks'].forEach(n=>{ const el=$('[name='+n+']'); if (el && settings[n]!=null) el.value=settings[n]; });
  picks={};
  (settings.hg_picks||'').split(/\n+/).filter(Boolean).forEach(line=>{ const i=line.lastIndexOf('='); if (i>0) picks[line.slice(0,i)]=line.slice(i+1); });
  showState();
};
// The start is refused until the heads of exactly these inputs were shown, and no head is measured only for being
// the newest without the user confirming it.
window.hgValidate=function(errors){
  if (!repos().length) { errors.push(['hg-repos','Choose at least one repository.']); return; }
  if (previewedKey!==key()) {
    errors.push(['hg-repos','Check which head of each repository will be measured (Show heads), then press Create output again.']);
    preview(); return;
  }
  const open=previewRows.filter(r=>r.needs_confirm).map(r=>r.name);
  if (open.length) errors.push(['hg-repos','Confirm the head measured in '+open.join(', ')+', or pick another (below).']);
};
document.addEventListener('DOMContentLoaded', ()=>{
  $('#hg-list').addEventListener('click', listRepos);
  $('#hg-preview').addEventListener('click', preview);
  ['hg_repos','hg_branch','hg_rev','hg_heads'].forEach(n=>$('[name='+n+']').addEventListener('input', showState));
});
})();
</script>"""
