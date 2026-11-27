"""Dashboard page and its JSON API endpoints."""

from __future__ import annotations

import os

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
from nc_py_api import NextcloudApp
from nc_py_api.ex_app import nc_app

import job_queue

router = APIRouter()

_NC_URL = os.environ.get("NEXTCLOUD_URL", "").rstrip("/")
_APP_ID = os.environ.get("APP_ID", "recognize_llm")
_PROXY_BASE = f"{_NC_URL}/index.php/apps/app_api/proxy/{_APP_ID}"


# ── JSON API ──────────────────────────────────────────────────────────────────

@router.get("/dashboard/api/status")
async def api_status(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> dict:
    return job_queue.engine_status(user_id=nc.user or None, include_details=False)


@router.get("/dashboard/api/recent")
async def api_recent(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> list:
    return job_queue.get_recent(20, user_id=nc.user or None)


@router.post("/dashboard/api/retry-failed")
async def api_retry_failed(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> dict:
    count = job_queue.retry_failed(user_id=nc.user or None)
    return {"reset": count}


# ── Admin variants: every user's queue at once ────────────────────────────────
# No app-side admin check needed: these paths match none of the USER routes in
# info.xml, so AppAPI's catch-all ADMIN route 403s non-admins before proxying
# (same mechanism that gates /backfill). The frontend probes /all/status and
# falls back to the per-user endpoints on 403.

@router.get("/dashboard/api/all/status")
async def api_all_status(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> dict:
    out = job_queue.engine_status(user_id=None, include_details=True)
    out["by_user"] = job_queue.status_by_user()
    return out


@router.get("/dashboard/api/all/recent")
async def api_all_recent(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> list:
    return job_queue.get_recent(20, user_id=None)


@router.post("/dashboard/api/all/retry-failed")
async def api_all_retry_failed(nc: Annotated[NextcloudApp, Depends(nc_app)]) -> dict:
    return {"reset": job_queue.retry_failed(user_id=None)}


@router.get("/dashboard/api/all/thumb")
async def api_all_thumb(
    nc: Annotated[NextcloudApp, Depends(nc_app)],
    user: str,
    file_id: int,
    x: int = 260,
    y: int = 195,
) -> Response:
    """Preview of any user's file, fetched in the owner's context.

    The browser can't use NC's /core/preview for this: it runs with the admin's
    session, and NC admins have no filesystem access to other users' files (404).
    The app impersonates the owner instead — same mechanism the processor uses.
    Non-2xx passes through so the card's onerror fallback shows the placeholder.
    """
    nc.set_user(user)
    r = nc._session.adapter.get(
        f"/index.php/core/preview?fileId={int(file_id)}&x={int(x)}&y={int(y)}&a=true&forceIcon=0"
    )
    return Response(
        content=r.content if r.status_code == 200 else b"",
        status_code=r.status_code,
        media_type=r.headers.get("content-type", "image/jpeg"),
        headers={"Cache-Control": "private, max-age=3600"},
    )


# ── Loader JS — runs inline in NC's embedded page, no iframe needed ───────────
# NC sets frame-ancestors 'none' on all proxy responses, so we can't use an
# iframe. Instead this script injects the full dashboard UI directly into #content.

_LOADER_JS = r"""
(function () {
'use strict';

var PROXY  = window.location.origin + '/index.php/apps/app_api/proxy/__APP_ID__';
var API    = PROXY + '/dashboard/api';
var _poll  = null;

/* Admins get the /all variants (every user's queue); AppAPI 403s non-admins. */
var ADMIN  = false;
function api(p) { return API + (ADMIN ? '/all' : '') + p; }

/* ── Scoped CSS ──────────────────────────────────────────────────────────── */
var CSS = `
#rlm-dash {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: #1a1b1e;
  color: #e0e0e0;
  padding: 24px;
  box-sizing: border-box;
  height: calc(100vh - var(--header-height, 50px));
  overflow-y: auto;
}
#rlm-dash *, #rlm-dash *::before, #rlm-dash *::after { box-sizing: border-box; }

#rlm-dash .hdr {
  display: flex; align-items: center; gap: 12px; margin-bottom: 28px;
}
#rlm-dash .hdr h1 {
  font-size: 1.4rem; font-weight: 600; color: #fff; margin: 0;
}
#rlm-dash .hdr h1 span { color: #4dabf7; }
#rlm-dash .dot {
  width: 10px; height: 10px; border-radius: 50%;
  background: #51cf66; flex-shrink: 0;
  animation: rlm-pulse 2s ease-in-out infinite;
}
@keyframes rlm-pulse {
  0%,100% { transform:scale(1); opacity:1; }
  50%     { transform:scale(1.4); opacity:0.6; }
}
#rlm-dash .lup { margin-left: auto; font-size: 0.75rem; color: #666; }

/* Engine status: what the backend is doing right now */
#rlm-dash .engine {
  background:#25262b; border-radius:12px; border:1px solid #2c2d32; border-left-width:4px;
  padding:14px 16px; margin:-12px 0 24px;
}
#rlm-dash .engine.h-working  { border-left-color:#51cf66; }
#rlm-dash .engine.h-idle     { border-left-color:#868e96; }
#rlm-dash .engine.h-degraded { border-left-color:#fcc419; }
#rlm-dash .engine.h-yielding { border-left-color:#4dabf7; }
#rlm-dash .engine.h-paused, #rlm-dash .engine.h-stalled, #rlm-dash .engine.h-stopped,
#rlm-dash .engine.h-unreachable { border-left-color:#ff6b6b; }
#rlm-dash .eline { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap; }
#rlm-dash .epill {
  font-size:0.65rem; text-transform:uppercase; letter-spacing:1px; font-weight:700;
  padding:3px 10px; border-radius:20px; flex-shrink:0;
}
#rlm-dash .h-working .epill  { background:rgba(81,207,102,.15); color:#51cf66; }
#rlm-dash .h-idle .epill     { background:rgba(134,142,150,.15); color:#adb5bd; }
#rlm-dash .h-degraded .epill { background:rgba(252,196,25,.15); color:#fcc419; }
#rlm-dash .h-yielding .epill { background:rgba(77,171,247,.15); color:#4dabf7; }
#rlm-dash .h-paused .epill, #rlm-dash .h-stalled .epill, #rlm-dash .h-stopped .epill,
#rlm-dash .h-unreachable .epill { background:rgba(255,107,107,.15); color:#ff6b6b; }
#rlm-dash .emsg { color:#e0e0e0; font-size:0.9rem; min-width:0; overflow-wrap:anywhere; }
#rlm-dash .emeta { color:#888; font-size:0.75rem; margin-top:8px; display:flex; gap:16px; flex-wrap:wrap; }
#rlm-dash .emeta b { color:#ccc; font-weight:600; }
#rlm-dash .eslots { margin-top:10px; border-top:1px solid #2c2d32; }
#rlm-dash .eslot {
  display:flex; gap:12px; align-items:baseline; padding:7px 0; font-size:0.78rem;
  border-bottom:1px solid #2c2d32;
}
#rlm-dash .eslot:last-child { border-bottom:none; }
#rlm-dash .eslot .sid { color:#666; flex-shrink:0; width:62px; }
#rlm-dash .eslot .sstate { flex-shrink:0; width:120px; font-weight:600; }
#rlm-dash .eslot .sfile { flex:1; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; color:#ccc; }
#rlm-dash .eslot .sage { flex-shrink:0; color:#888; font-variant-numeric:tabular-nums; }
#rlm-dash .eslot.stuck .sage, #rlm-dash .eslot.stuck .sstate { color:#ff6b6b; }
#rlm-dash .st-processing { color:#4dabf7; }
#rlm-dash .st-idle { color:#868e96; }
#rlm-dash .st-waiting_vision { color:#ff6b6b; }
#rlm-dash .st-waiting_gpu { color:#4dabf7; }
#rlm-dash .st-backoff { color:#fcc419; }
#rlm-dash details.eevents { margin-top:10px; font-size:0.75rem; color:#888; }
#rlm-dash details.eevents summary { cursor:pointer; user-select:none; }
#rlm-dash .eev { display:flex; gap:10px; padding:3px 0; }
#rlm-dash .eev .et { flex-shrink:0; color:#666; font-variant-numeric:tabular-nums; width:70px; }
#rlm-dash .eev .em { min-width:0; overflow-wrap:anywhere; color:#aaa; }
@media (max-width: 600px) {
  #rlm-dash .eslot { flex-wrap:wrap; }
  #rlm-dash .eslot .sfile { flex-basis:100%; order:3; }
}
#rlm-dash .badge {
  font-size:0.6rem; text-transform:uppercase; letter-spacing:1px; font-weight:600;
  padding:3px 10px; border-radius:20px; background:rgba(77,171,247,0.12);
  color:#4dabf7; border:1px solid rgba(77,171,247,0.3);
}

#rlm-dash .byuser {
  background:#25262b; border-radius:8px; border:1px solid #2c2d32;
  padding:6px 16px; margin:-12px 0 24px;
}
#rlm-dash .burow {
  display:flex; gap:14px; align-items:baseline; padding:6px 0;
  border-bottom:1px solid #2c2d32; font-size:0.75rem;
}
#rlm-dash .burow:last-child { border-bottom:none; }
#rlm-dash .buname {
  font-weight:600; color:#fff; flex:1; min-width:0;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
#rlm-dash .bunum { color:#666; flex-shrink:0; }
#rlm-dash .bunum b { font-weight:600; }
#rlm-dash .bupend b { color:#adb5bd; }
#rlm-dash .buproc b { color:#4dabf7; }
#rlm-dash .budone b { color:#51cf66; }
#rlm-dash .bufail b { color:#ff6b6b; }

#rlm-dash .stats {
  display: grid; grid-template-columns: repeat(4,1fr); gap: 12px; margin-bottom: 24px;
}
#rlm-dash .stat {
  background: #25262b; border-radius: 12px; padding: 20px 16px;
  text-align: center; border: 1px solid #2c2d32; position: relative; overflow: hidden;
}
#rlm-dash .stat::before {
  content:''; position:absolute; inset:0 0 auto 0; height:3px; border-radius:12px 12px 0 0;
}
#rlm-dash .stat.pending::before    { background:#868e96; }
#rlm-dash .stat.processing::before { background:#4dabf7; }
#rlm-dash .stat.done::before       { background:#51cf66; }
#rlm-dash .stat.failed::before     { background:#ff6b6b; }
#rlm-dash .snum {
  font-size:2.4rem; font-weight:700; line-height:1; letter-spacing:-1px;
}
#rlm-dash .stat.pending   .snum { color:#adb5bd; }
#rlm-dash .stat.processing .snum { color:#4dabf7; }
#rlm-dash .stat.done      .snum { color:#51cf66; }
#rlm-dash .stat.failed    .snum { color:#ff6b6b; }
#rlm-dash .slbl {
  font-size:0.7rem; text-transform:uppercase; letter-spacing:1px; color:#666; margin-top:6px;
}
#rlm-dash .snum.bump { animation: rlm-bump 0.4s cubic-bezier(0.34,1.56,0.64,1); }
@keyframes rlm-bump {
  0%   { transform:scale(1); }
  40%  { transform:scale(1.25); }
  100% { transform:scale(1); }
}

#rlm-dash .pwrap {
  background:#25262b; border-radius:8px; padding:14px 16px;
  margin-bottom:28px; border:1px solid #2c2d32;
}
#rlm-dash .plbl {
  display:flex; justify-content:space-between; font-size:0.75rem; color:#888; margin-bottom:8px;
}
#rlm-dash .pbar { height:8px; background:#2c2d32; border-radius:4px; overflow:hidden; }
#rlm-dash .pfill {
  height:100%; background:linear-gradient(90deg,#4dabf7,#51cf66);
  border-radius:4px; transition:width 0.8s cubic-bezier(0.4,0,0.2,1); min-width:2px;
}

#rlm-dash .stitle {
  font-size:0.7rem; text-transform:uppercase; letter-spacing:2px; color:#555; margin-bottom:16px;
}
#rlm-dash .grid {
  display:grid; grid-template-columns:repeat(auto-fill,minmax(380px,1fr)); gap:16px;
}
#rlm-dash .card {
  background:#25262b; border-radius:14px; border:1px solid #2c2d32;
  display:flex; overflow:hidden; transform-origin:top center;
}
#rlm-dash .card.pop {
  animation: rlm-pop 0.5s cubic-bezier(0.34,1.56,0.64,1) both;
}
@keyframes rlm-pop {
  0%   { transform:scale(0.7) translateY(-12px); opacity:0; }
  60%  { transform:scale(1.03) translateY(2px); }
  100% { transform:scale(1) translateY(0); opacity:1; }
}
#rlm-dash .thumb {
  width:130px; flex-shrink:0; background:#1a1b1e; overflow:hidden;
}
#rlm-dash .thumb img {
  width:100%; height:100%; object-fit:cover; display:block; transition:transform 0.3s;
}
#rlm-dash .card:hover .thumb img { transform:scale(1.06); }
#rlm-dash .nothumb {
  width:100%; height:100%; display:flex; align-items:center; justify-content:center;
  font-size:2.5rem; color:#333;
}
#rlm-dash .cbody {
  padding:14px 16px; flex:1; min-width:0; display:flex; flex-direction:column; gap:6px;
}
#rlm-dash .cname {
  font-size:0.85rem; font-weight:600; color:#fff;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
#rlm-dash .cuser { font-size:0.7rem; color:#555; }
#rlm-dash .cdesc {
  font-size:0.78rem; color:#aaa; line-height:1.45; flex:1;
  display:-webkit-box; -webkit-line-clamp:3; -webkit-box-orient:vertical; overflow:hidden;
}
#rlm-dash .ctags { display:flex; flex-wrap:wrap; gap:5px; margin-top:4px; }
#rlm-dash .tag {
  font-size:0.65rem; padding:2px 8px; border-radius:20px; font-weight:500;
  opacity:0; transform:scale(0);
}
#rlm-dash .tag.show { animation: rlm-tpop 0.35s cubic-bezier(0.34,1.56,0.64,1) forwards; }
@keyframes rlm-tpop {
  0%   { opacity:0; transform:scale(0); }
  70%  { transform:scale(1.12); }
  100% { opacity:1; transform:scale(1); }
}
#rlm-dash .ctime { font-size:0.65rem; color:#444; margin-top:2px; }
#rlm-dash .rbtn {
  margin-top:8px; font-size:0.65rem; padding:3px 12px; border-radius:20px;
  background:rgba(255,107,107,0.12); color:#ff6b6b; border:1px solid rgba(255,107,107,0.3);
  cursor:pointer; transition:all 0.2s;
}
#rlm-dash .rbtn:hover:not(:disabled) { background:rgba(255,107,107,0.28); }
#rlm-dash .rbtn:disabled { opacity:0.5; cursor:default; }
#rlm-dash .sbtn {
  font-size:0.72rem; padding:5px 14px; border-radius:20px; flex-shrink:0;
  background:rgba(77,171,247,0.12); color:#4dabf7; border:1px solid rgba(77,171,247,0.3);
  cursor:pointer; transition:all 0.2s;
}
#rlm-dash .sbtn:hover:not(:disabled) { background:rgba(77,171,247,0.28); }
#rlm-dash .sbtn:disabled { opacity:0.5; cursor:default; }
#rlm-dash .sbtn.running {
  background:rgba(255,107,107,0.12); color:#ff6b6b; border-color:rgba(255,107,107,0.3);
}
#rlm-dash .scanline { font-size:0.72rem; color:#888; margin:-16px 0 20px; }
#rlm-dash .tmcard { border:1px solid rgba(128,128,128,0.25); border-radius:10px; padding:14px 16px; margin:0 0 22px; }
#rlm-dash .tmcard h2 { font-size:0.85rem; margin:0 0 8px; opacity:0.85; }
#rlm-dash .tmline { font-size:0.72rem; color:#888; margin:6px 0 10px; }
#rlm-dash .tmgroups { max-height:420px; overflow-y:auto; margin:8px 0; }
#rlm-dash .tmgroup { margin:0 0 8px; font-size:0.78rem; }
#rlm-dash .tmcanon { font-weight:600; }
#rlm-dash .tmchip { display:inline-block; margin:2px 4px 2px 0; padding:1px 8px; border-radius:10px;
  background:rgba(77,171,247,0.16); cursor:pointer; font-size:0.72rem; }
#rlm-dash .tmchip.off { background:rgba(255,107,107,0.16); text-decoration:line-through; opacity:0.7; }
#rlm-dash .tmbtns { display:flex; gap:8px; flex-wrap:wrap; margin-top:8px; }
#rlm-dash .empty {
  grid-column:1/-1; text-align:center; padding:48px; color:#444; font-size:0.9rem;
}
#rlm-dash .empty-icon { font-size:3rem; margin-bottom:12px; }
`;

/* ── HTML skeleton ───────────────────────────────────────────────────────── */
var HTML = `
<div class="hdr">
  <div class="dot" id="rlm-dot"></div>
  <h1>Recognize <span>LLM</span> \xB7 Queue</h1>
  <span class="badge" id="rlm-badge" style="display:none">all users</span>
  <div class="lup" id="rlm-lup">connecting…</div>
  <button id="rlm-scan" class="sbtn" style="display:none">Scan library</button>
</div>
<div class="scanline" id="rlm-scanline" style="display:none"></div>
<div class="tmcard" id="rlm-tmcard" style="display:none">
  <h2>Tag cleanup</h2>
  <div class="tmline" id="rlm-tmline">—</div>
  <div class="tmgroups" id="rlm-tmgroups" style="display:none"></div>
  <div class="tmbtns">
    <button id="rlm-tm-analyze" class="sbtn">Consolidate tags</button>
    <button id="rlm-tm-approve" class="sbtn" style="display:none">Approve</button>
    <button id="rlm-tm-apply" class="sbtn" style="display:none">Apply now</button>
    <button id="rlm-tm-discard" class="rbtn" style="display:none">Discard</button>
    <button id="rlm-tm-stop" class="rbtn" style="display:none">Stop</button>
  </div>
</div>
<div class="engine h-idle" id="rlm-engine">
  <div class="eline"><span class="epill" id="rlm-epill">…</span><span class="emsg" id="rlm-emsg">Checking the engine…</span></div>
  <div class="emeta" id="rlm-emeta"></div>
  <div class="eslots" id="rlm-eslots" style="display:none"></div>
  <details class="eevents" id="rlm-eevents" style="display:none"><summary>Recent engine events</summary><div id="rlm-eevlist"></div></details>
</div>
<div class="stats">
  <div class="stat pending">  <div class="snum" id="rlm-pending">—</div>  <div class="slbl">Pending</div></div>
  <div class="stat processing"><div class="snum" id="rlm-processing">—</div><div class="slbl">Processing</div></div>
  <div class="stat done">     <div class="snum" id="rlm-done">—</div>     <div class="slbl">Done</div></div>
  <div class="stat failed">   <div class="snum" id="rlm-failed">—</div>   <div class="slbl">Failed</div>
    <button id="rlm-retry" class="rbtn" style="display:none">Retry all</button>
  </div>
</div>
<div class="byuser" id="rlm-byuser" style="display:none"></div>
<div class="pwrap">
  <div class="plbl"><span id="rlm-plbl">Loading…</span><span id="rlm-ppct">—</span></div>
  <div class="pbar"><div class="pfill" id="rlm-pfill" style="width:0%"></div></div>
</div>
<div class="stitle">Recently processed</div>
<div class="grid" id="rlm-grid">
  <div class="empty"><div class="empty-icon">🔍</div>No results yet — queue is warming up.</div>
</div>
`;

/* ── Mount ───────────────────────────────────────────────────────────────── */
function mount() {
  var style = document.createElement('style');
  style.textContent = CSS;
  document.head.appendChild(style);

  var root = document.createElement('div');
  root.id = 'rlm-dash';
  root.innerHTML = HTML;

  var content = document.getElementById('content') || document.body;
  content.innerHTML = '';
  // NC's layout constrains #content to the viewport below the topbar (overflow:hidden).
  // height:100% doesn't resolve if #content has no explicit height (flex/position sizing).
  // Measure the real available height from #content's top edge to the viewport bottom,
  // then size #rlm-dash to exactly that so overflow-y:auto has a concrete container to scroll within.
  var availH = window.innerHeight - content.getBoundingClientRect().top;
  root.style.height = availH + 'px';
  root.style.overflowY = 'auto';
  content.appendChild(root);

  var retryBtn = document.getElementById('rlm-retry');
  if (retryBtn) retryBtn.addEventListener('click', retryFailed);
  var scanBtn = document.getElementById('rlm-scan');
  if (scanBtn) scanBtn.addEventListener('click', scanToggle);
  [['rlm-tm-analyze', '/analyze'], ['rlm-tm-approve', '/approve'], ['rlm-tm-apply', '/apply'],
   ['rlm-tm-discard', '/discard'], ['rlm-tm-stop', '/stop']].forEach(function(pair) {
    var el = document.getElementById(pair[0]);
    if (el) el.addEventListener('click', function() { tmAction(pair[1]); });
  });

  // Probe the admin-only /all endpoints first; a 403 means regular user.
  fetch(API + '/all/status', {credentials:'same-origin'})
    .then(function(r) { ADMIN = r.ok; })
    .catch(function() {})
    .then(function() {
      if (ADMIN) {
        var b = document.getElementById('rlm-badge');
        if (b) b.style.display = 'inline-block';
      }
      startPolling();
      bfPoll();  // shows the scan button only if the admin-only backfill API answers
      tmPoll();  // same trick for the tag-cleanup card
    });
}

/* ── Helpers ─────────────────────────────────────────────────────────────── */
var PALETTE = [
  ['#1971c2','#d0ebff'],['#2f9e44','#d3f9d8'],['#e67700','#fff3bf'],
  ['#c92a2a','#ffe3e3'],['#6741d9','#e5dbff'],['#0c8599','#c5f6fa'],
  ['#862e9c','#f3d9fa'],['#5c940d','#e9fac8'],['#1864ab','#dbe4ff'],
  ['#a61e4d','#ffdeeb'],
];
function tagColor(tag) {
  var h = 0;
  for (var i = 0; i < tag.length; i++) h = (Math.imul(31, h) + tag.charCodeAt(i)) | 0;
  return PALETTE[Math.abs(h) % PALETTE.length];
}
function relTime(ts) {
  var d = Math.floor(Date.now()/1000) - ts;
  if (d < 5)    return 'just now';
  if (d < 60)   return d + 's ago';
  if (d < 3600) return Math.floor(d/60) + 'm ago';
  if (d < 86400)return Math.floor(d/3600) + 'h ago';
  return Math.floor(d/86400) + 'd ago';
}
function fmt(n) { return n.toLocaleString(); }

/* ── Retry failed ────────────────────────────────────────────────────────── */
function retryFailed() {
  var btn = document.getElementById('rlm-retry');
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  btn.textContent = '…';
  fetch(api('/retry-failed'), {method:'POST', credentials:'same-origin'})
    .then(function(r) { return r.json(); })
    .then(function() {
      btn.disabled = false;
      btn.textContent = 'Retry all';
      if (_poll) _poll();
    })
    .catch(function() {
      btn.disabled = false;
      btn.textContent = 'Retry all';
    });
}

/* ── Library scan (backfill endpoints are admin-only; 403 hides the button) ─ */
var BF = PROXY + '/backfill';
var _bfTimer = null;

function updateScan(st) {
  var btn  = document.getElementById('rlm-scan');
  var line = document.getElementById('rlm-scanline');
  if (!btn || !line) return;
  var c = st.crawl || {};
  if (c.running) {
    btn.classList.add('running');
    btn.textContent = 'Stop scan';
    var who = c.current_user ? ' (' + c.current_user + ')' : '';
    line.style.display = 'block';
    line.textContent = 'Scanning all users for untagged media — user ' +
      c.users_done + '/' + c.users_total + who + ', ' + fmt(c.enqueued || 0) + ' queued so far';
  } else {
    btn.classList.remove('running');
    btn.textContent = 'Scan library';
    if (c.error) {
      line.style.display = 'block';
      line.textContent = 'Scan failed: ' + c.error;
    } else if (c.enqueued) {
      line.style.display = 'block';
      line.textContent = 'Last scan queued ' + fmt(c.enqueued) + ' file(s) across ' +
        c.users_done + ' user(s). Already-described files are skipped automatically.';
    } else {
      line.style.display = 'none';
    }
  }
}

function bfPoll() {
  fetch(BF + '/status', {credentials:'same-origin'})
    .then(function(r) { if (!r.ok) throw 0; return r.json(); })
    .then(function(st) {
      var btn = document.getElementById('rlm-scan');
      if (btn) btn.style.display = 'block';
      updateScan(st);
      var running = (st.crawl || {}).running;
      if (running && !_bfTimer) _bfTimer = setInterval(bfPoll, 3000);
      if (!running && _bfTimer) { clearInterval(_bfTimer); _bfTimer = null; }
    })
    .catch(function() {});  // non-admin (or proxy error): button stays hidden
}

function scanToggle() {
  var btn = document.getElementById('rlm-scan');
  if (!btn || btn.disabled) return;
  var stopping = btn.classList.contains('running');
  btn.disabled = true;
  fetch(BF + (stopping ? '/stop' : '/start'), {
    method: 'POST',
    credentials: 'same-origin',
    headers: {'Content-Type': 'application/json'},
    body: '{}',
  })
    .then(function(r) { return r.json(); })
    .then(function() { btn.disabled = false; bfPoll(); if (_poll) _poll(); })
    .catch(function() { btn.disabled = false; });
}

/* ── Tag consolidation (admin-only; 403 hides the card) ─────────────────────── */
var TM = PROXY + '/tags/merge';
var _tmTimer = null;
var _tmShowAll = false;

function tmSet(id, show, text) {
  var el = document.getElementById(id);
  if (!el) return el;
  el.style.display = show ? '' : 'none';
  if (text !== undefined) el.textContent = text;
  return el;
}

function tmRenderProposal(editable) {
  fetch(TM + '/proposal', {credentials:'same-origin'})
    .then(function(r) { if (!r.ok) throw 0; return r.json(); })
    .then(function(p) {
      var box = document.getElementById('rlm-tmgroups');
      if (!box) return;
      box.innerHTML = '';
      var groups = p.groups || [];
      var shown = _tmShowAll ? groups : groups.slice(0, 200);
      shown.forEach(function(g) {
        var div = document.createElement('div');
        div.className = 'tmgroup';
        var head = document.createElement('span');
        head.className = 'tmcanon';
        head.textContent = g.canonical + ' — ' + fmt(g.canonical_count || 0) + '  ← ';
        div.appendChild(head);
        (g.sources || []).forEach(function(s) {
          var chip = document.createElement('span');
          chip.className = 'tmchip' + (s.status === 'rejected' ? ' off' : '');
          chip.textContent = s.source + ' ×' + fmt(s.source_count || 0);
          if (!editable) {
            chip.style.cursor = 'default';
            chip.title = s.reason || '';
            div.appendChild(chip);
            return;
          }
          chip.title = (s.reason || '') + ' — click to toggle this merge';
          chip.addEventListener('click', function() {
            var rejecting = !chip.classList.contains('off');
            fetch(TM + '/reject', {method:'POST', credentials:'same-origin',
              headers:{'Content-Type':'application/json'},
              body: JSON.stringify({source: s.source, rejected: rejecting})})
              .then(function(r) { return r.json(); })
              .then(function(j) {
                if (j.status === 'ok') chip.classList.toggle('off', rejecting);
              })
              .catch(function() {});
          });
          div.appendChild(chip);
        });
        box.appendChild(div);
      });
      if (!_tmShowAll && groups.length > 200) {
        var more = document.createElement('a');
        more.href = '#';
        more.textContent = 'show all ' + groups.length + ' groups…';
        more.addEventListener('click', function(e) { e.preventDefault(); _tmShowAll = true; tmRenderProposal(editable); });
        box.appendChild(more);
      }
      box.style.display = 'block';
    })
    .catch(function() {});
}

function tmUpdate(st) {
  tmSet('rlm-tmcard', true);
  var phase = st.phase || 'none';
  var counts = st.pair_counts || {};
  var proposed = counts.proposed || 0, approved = counts.approved || 0;
  var applied = counts.applied || 0, failed = counts.failed || 0;
  var line = document.getElementById('rlm-tmline');
  var running = st.running;

  tmSet('rlm-tm-analyze', !running && (phase === 'none' || phase === 'applied' || phase === 'discarded' || phase === 'failed' || phase === 'proposed'));
  tmSet('rlm-tm-approve', !running && phase === 'proposed' && proposed > 0,
        'Approve ' + fmt(proposed) + ' merges');
  tmSet('rlm-tm-apply', !running && (phase === 'approved' || phase === 'applying'));
  tmSet('rlm-tm-discard', !running && (phase === 'proposed' || phase === 'approved' || phase === 'failed'));
  tmSet('rlm-tm-stop', running);
  var showGroups = phase === 'proposed' || phase === 'approved';
  if (!showGroups) tmSet('rlm-tmgroups', false);

  if (running && st.mode === 'analyze') {
    line.textContent = 'Analyzing vocabulary — ' + st.current;
  } else if (running && st.mode === 'apply') {
    line.textContent = 'Applying — pairs ' + fmt(st.pairs_done) + '/' + fmt(st.pairs_total) +
      ' · ' + fmt(st.files_retagged) + ' files re-tagged · ' + (st.current || '');
  } else if (phase === 'proposed') {
    line.textContent = fmt(proposed) + ' merges proposed (click a chip to veto), ' +
      fmt(st.alias_count || 0) + ' aliases active.';
    tmRenderProposal(true);
  } else if (phase === 'approved' || phase === 'applying') {
    line.textContent = fmt(approved) + ' approved, ' + fmt(applied) + ' applied' +
      (failed ? ', ' + fmt(failed) + ' failed' : '') + '. Aliases already shape new captions.';
    tmRenderProposal(false);
  } else if (phase === 'applied') {
    line.textContent = 'Last run applied ' + fmt(applied) + ' merges' +
      (failed ? ' (' + fmt(failed) + ' failed)' : '') + '. ' +
      fmt(st.alias_count || 0) + ' aliases active.';
  } else if (phase === 'failed') {
    line.textContent = 'Analyze failed: ' + (st.error || 'see logs');
  } else {
    line.textContent = fmt(st.alias_count || 0) + ' aliases active. Analyze the vocabulary to find duplicate tags.';
  }
}

function tmPoll() {
  fetch(TM + '/status', {credentials:'same-origin'})
    .then(function(r) { if (!r.ok) throw 0; return r.json(); })
    .then(function(st) {
      tmUpdate(st);
      if (st.running && !_tmTimer) _tmTimer = setInterval(tmPoll, 3000);
      if (!st.running && _tmTimer) { clearInterval(_tmTimer); _tmTimer = null; }
    })
    .catch(function() {});  // non-admin: card stays hidden
}

function tmAction(path) {
  fetch(TM + path, {method:'POST', credentials:'same-origin',
    headers:{'Content-Type':'application/json'}, body:'{}'})
    .then(function() {
      _tmShowAll = false;
      tmPoll();
      setTimeout(tmPoll, 2000);  // BackgroundTasks start after the response; re-check
    })
    .catch(function() {});
}

/* ── Stats update ────────────────────────────────────────────────────────── */
function updateStats(s) {
  ['pending','processing','done','failed'].forEach(function(k) {
    var el = document.getElementById('rlm-' + k);
    var val = s[k] || 0;
    if (el && el.dataset.val !== String(val)) {
      el.textContent = fmt(val);
      el.dataset.val = val;
      el.classList.remove('bump');
      void el.offsetWidth;
      el.classList.add('bump');
    }
  });
  var total = s.total || 1, done = s.done || 0;
  var pct = Math.round(done / total * 100);
  var pf = document.getElementById('rlm-pfill');
  if (pf) pf.style.width = pct + '%';
  var pp = document.getElementById('rlm-ppct');
  if (pp) pp.textContent = pct + '%';
  var pl = document.getElementById('rlm-plbl');
  if (pl) pl.textContent = fmt(done) + ' / ' + fmt(total) + ' images processed';
  var rb = document.getElementById('rlm-retry');
  if (rb) rb.style.display = (s.failed || 0) > 0 ? 'block' : 'none';
  updateByUser(s.by_user);
  updateEngine(s.engine);
}

/* ── Engine status (what the backend is doing right now) ─────────────────── */
var HEALTH_LABEL = {
  working:'Working', idle:'Idle', yielding:'GPU busy', paused:'Paused', degraded:'Retrying',
  stalled:'Stalled', stopped:'Stopped', unreachable:'Unreachable'
};
var HEALTH_COLOR = {
  working:'#51cf66', idle:'#868e96', yielding:'#4dabf7', degraded:'#fcc419',
  paused:'#ff6b6b', stalled:'#ff6b6b', stopped:'#ff6b6b', unreachable:'#ff6b6b'
};
var STATE_LABEL = {
  processing:'Processing', idle:'Idle', waiting_vision:'Waiting for model', waiting_gpu:'Waiting for GPU', backoff:'Backing off'
};
var _eng = null, _engAt = 0;  /* last engine payload + local receipt time, for live ages */

function age(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 90) return sec + 's';
  if (sec < 5400) return Math.round(sec / 60) + ' min';
  return Math.floor(sec / 3600) + ' h ' + Math.round(sec % 3600 / 60) + ' min';
}
function srvNow() { return _eng ? _eng.now + (Date.now() - _engAt) / 1000 : Date.now() / 1000; }

function setHealth(h, msg) {
  var box = document.getElementById('rlm-engine');
  if (!box) return;
  box.className = 'engine h-' + h;
  document.getElementById('rlm-epill').textContent = HEALTH_LABEL[h] || h;
  document.getElementById('rlm-emsg').textContent = msg;
  var dot = document.getElementById('rlm-dot');
  if (dot) {
    dot.style.background = HEALTH_COLOR[h] || '#868e96';
    dot.style.animation = h === 'working' ? '' : 'none';
  }
}

function updateEngine(e) {
  if (!e) return;
  _eng = e; _engAt = Date.now();
  setHealth(e.health, e.message);
  renderEngineAges();

  var ev = document.getElementById('rlm-eevents');
  if (e.events && e.events.length) {
    ev.style.display = 'block';
    document.getElementById('rlm-eevlist').innerHTML = e.events.map(function(x) {
      return '<div class="eev"><span class="et">' + new Date(x.ts * 1000).toLocaleTimeString() +
        '</span><span class="em">' + esc(x.message) + '</span></div>';
    }).join('');
  } else {
    ev.style.display = 'none';
  }
}

/* Re-rendered every second so elapsed times tick between polls. */
function renderEngineAges() {
  var e = _eng;
  if (!e) return;
  var now = srvNow();
  var meta = [];
  meta.push('Last completed: <b>' + (e.last_done_ts ? age(now - e.last_done_ts) + ' ago' : 'never') + '</b>');
  meta.push('Last hour: <b>' + fmt(e.done_last_hour) + '</b> files');
  if (e.done_last_15min) meta.push('Rate: <b>' + (e.done_last_15min / 15).toFixed(1) + '</b>/min');
  if (e.eta_seconds) meta.push('Queue clears in ~<b>' + age(e.eta_seconds) + '</b>');
  meta.push('Workers: <b>' + e.workers_alive + '/' + e.concurrency + '</b>');
  meta.push('Engine up: <b>' + age(now - e.started_at) + '</b>');
  document.getElementById('rlm-emeta').innerHTML = meta.join('');

  var box = document.getElementById('rlm-eslots');
  if (!e.slots || !e.slots.length) { box.style.display = 'none'; return; }
  box.style.display = 'block';
  box.innerHTML = e.slots.map(function(s) {
    var j = s.job || {};
    var what, since;
    if (s.state === 'processing') {
      what = (j.path || j.name || ('file ' + j.file_id)) + (j.user_id ? '  ·  ' + j.user_id : '') +
             (j.attempt > 1 ? '  ·  attempt ' + j.attempt : '');
      since = s.stage_since;
    } else if (s.state === 'backoff') {
      what = 'retry in ' + age((s.until || now) - now) + (s.detail ? '  ·  ' + s.detail : '');
      since = s.since;
    } else if (s.state === 'waiting_vision' || s.state === 'waiting_gpu') {
      what = s.detail || (s.state === 'waiting_gpu' ? 'GPU with another tenant' : 'vision model unreachable');
      since = s.since;
    } else {
      what = 'no work queued';
      since = s.since;
    }
    var st = s.state === 'processing' && s.stage ? s.stage : (STATE_LABEL[s.state] || s.state);
    return '<div class="eslot' + (s.stalled ? ' stuck' : '') + '">' +
      '<span class="sid">Worker ' + (s.slot + 1) + '</span>' +
      '<span class="sstate st-' + s.state + '">' + esc(st) + '</span>' +
      '<span class="sfile" title="' + esc(what) + '">' + esc(what) + '</span>' +
      '<span class="sage">' + age(now - since) + '</span></div>';
  }).join('');
}

/* ── Per-user breakdown (admin only — /all/status includes by_user) ──────── */
function esc(s) { return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }

function updateByUser(list) {
  var box = document.getElementById('rlm-byuser');
  if (!box) return;
  if (!list || !list.length) { box.style.display = 'none'; return; }
  box.style.display = 'block';
  box.innerHTML = list.map(function(u) {
    return '<div class="burow">' +
      '<span class="buname">' + esc(u.user_id) + '</span>' +
      '<span class="bunum bupend"><b>' + fmt(u.pending) + '</b> pending</span>' +
      '<span class="bunum buproc"><b>' + fmt(u.processing) + '</b> processing</span>' +
      '<span class="bunum budone"><b>' + fmt(u.done) + '</b> done</span>' +
      '<span class="bunum bufail"><b>' + fmt(u.failed) + '</b> failed</span>' +
      '</div>';
  }).join('');
}

/* ── Cards ───────────────────────────────────────────────────────────────── */
var knownIds = new Set();

function makeCard(item, isNew) {
  // Own files: NC's preview endpoint (browser-cached, no proxy hop). Other users'
  // files 404 there even for admins, so admin mode fetches through the app, which
  // impersonates the file owner.
  var thumbUrl = ADMIN
    ? PROXY + '/dashboard/api/all/thumb?user=' + encodeURIComponent(item.user_id) +
      '&file_id=' + item.file_id + '&x=260&y=195'
    : '/index.php/core/preview?fileId=' + item.file_id + '&x=260&y=195&a=true&forceIcon=0';
  var name = item.name || ('File #' + item.file_id);
  var tags = item.tags || [];

  var card = document.createElement('div');
  card.className = 'card' + (isNew ? ' pop' : '');
  card.dataset.id = item.file_id;
  card.dataset.ts = item.processed_at;

  var tagHtml = tags.map(function(t, i) {
    var c = tagColor(t);
    return '<span class="tag" style="background:' + c[0] + ';color:' + c[1] +
           ';animation-delay:' + (0.08 + i*0.05) + 's">' + t + '</span>';
  }).join('');

  var desc = item.description
    ? item.description.replace(/</g,'&lt;').replace(/>/g,'&gt;')
    : '<em style="color:#444">no description</em>';

  card.innerHTML =
    '<div class="thumb">' +
      '<img src="' + thumbUrl + '" alt="" loading="lazy" ' +
           'onerror="this.parentNode.innerHTML=\'<div class=nothumb>🖼</div>\'">' +
    '</div>' +
    '<div class="cbody">' +
      '<div class="cname" title="' + name + '">' + name + '</div>' +
      '<div class="cuser">by ' + item.user_id + '</div>' +
      '<div class="cdesc">' + desc + '</div>' +
      '<div class="ctags">' + tagHtml + '</div>' +
      '<div class="ctime">' + relTime(item.processed_at) + '</div>' +
    '</div>';

  if (isNew) {
    setTimeout(function() {
      card.querySelectorAll('.tag').forEach(function(el) { el.classList.add('show'); });
    }, 300);
  } else {
    card.querySelectorAll('.tag').forEach(function(el) {
      el.style.opacity = '1'; el.style.transform = 'scale(1)';
    });
  }
  return card;
}

function updateRecent(items) {
  var grid = document.getElementById('rlm-grid');
  if (!grid) return;

  if (!items.length) {
    if (!knownIds.size)
      grid.innerHTML = '<div class="empty"><div class="empty-icon">🔍</div>No results yet.</div>';
    return;
  }

  if (!knownIds.size) {
    grid.innerHTML = '';
    items.forEach(function(item) { knownIds.add(item.file_id); grid.appendChild(makeCard(item,false)); });
    return;
  }

  items.filter(function(i) { return !knownIds.has(i.file_id); }).forEach(function(item) {
    knownIds.add(item.file_id);
    grid.prepend(makeCard(item, true));
  });

  var curIds = new Set(items.map(function(i) { return i.file_id; }));
  grid.querySelectorAll('.card').forEach(function(card) {
    var item = items.find(function(i) { return String(i.file_id) === card.dataset.id; });
    if (item) card.querySelector('.ctime').textContent = relTime(item.processed_at);
    if (!curIds.has(Number(card.dataset.id))) { knownIds.delete(Number(card.dataset.id)); card.remove(); }
  });
}

/* ── Polling ─────────────────────────────────────────────────────────────── */
function startPolling() {
  function poll() {
    Promise.all([
      fetch(api('/status'), {credentials:'same-origin'}).then(function(r){return r.json();}),
      fetch(api('/recent'), {credentials:'same-origin'}).then(function(r){return r.json();}),
    ]).then(function(results) {
      updateStats(results[0]);
      updateRecent(results[1]);
      var lup = document.getElementById('rlm-lup');
      if (lup) lup.textContent = 'Updated ' + new Date().toLocaleTimeString();
    }).catch(function() {
      var lup = document.getElementById('rlm-lup');
      if (lup) lup.textContent = 'Error — retrying…';
      setHealth('unreachable', 'The dashboard cannot reach the Recognize LLM app (container down or restarting?). Retrying every 4 s.');
    });
  }

  _poll = poll;
  poll();
  setInterval(poll, 4000);
  setInterval(renderEngineAges, 1000);
  setInterval(function() {
    document.querySelectorAll('#rlm-dash .card').forEach(function(card) {
      if (card.dataset.ts) card.querySelector('.ctime').textContent = relTime(Number(card.dataset.ts));
    });
  }, 30000);
}

/* ── Boot ────────────────────────────────────────────────────────────────── */
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', mount);
} else {
  mount();
}

})();
"""


@router.get("/js/dashboard-loader", response_class=PlainTextResponse)
@router.get("/js/dashboard-loader.js", response_class=PlainTextResponse)
async def dashboard_loader_js() -> PlainTextResponse:
    js = _LOADER_JS.replace("__APP_ID__", _APP_ID)
    return PlainTextResponse(js, media_type="application/javascript")


# ── Standalone HTML page (direct proxy access, optional) ─────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AI Queue · Recognize LLM</title>
</head>
<body>
<script>
// Redirect to the embedded NC page instead of showing raw proxy content
window.location.href = '/embedded/recognize_llm/dashboard';
</script>
</body>
</html>
"""


@router.get("/top_menu/dashboard", response_class=HTMLResponse)
async def dashboard_page() -> HTMLResponse:
    return HTMLResponse(_HTML)
