// The page's half of a team run (decisions 3, 4 and 8).
//
// The server hands this file out only to a run of a team server (AER_TEAM=1); the page loads it when api/status says
// team:true. It is window.TEAM:
// who            the name this browser reviews under (kept in this browser), or null
// ask            "Who are you?": asks, keeps the name, tells the server (whoami); the name or null
//   sync(marks)      sends the rows that changed since the last marks sent (the row model of team_rows.diff_marks),
//                    one delta, nothing when nothing changed; no name, or no answer, and the rows wait: each poll sends
//                    them again, and no Finalize, workbook or package is sealed while they wait
//   undo(marksAfter) undoes this name's last change on the server, as a new change, only when that change is exactly
//                    the one the page undid; else the page's revert goes as an ordinary change
//   start(opts)      the heartbeat (15 s) and the poll (5 s): another's change is a toast with Load (a reload), and
//                    nothing in the page changes before Load; a toast stays until dismissed or Load
// prep / seal / release   Finalize's three steps against finalize-prep and finalize-release
// Every POST the page makes inside a team run carries X-Review: 1; a run-wide action carries ?by=<name>, a save
// (Finalize, the workbook, the package) ?by=<name>&seq=<the last change this page has loaded>, a note POST "by".
// Names are shown through textContent only, never as HTML.
(function(G){
"use strict";
const NAME_KEY="aer-team-name";
const HEARTBEAT_MS=15000,POLL_MS=5000;
const NAME_MAX=40;
const RUN_KEY=/^[0-9a-f]{8}(-{1,3}[A-Za-z0-9]+)*$/;
const ACTIONS=["api/link-rules/apply","api/a11y-settings/apply","api/links/check","api/fetch","api/run-test","api/speed/measure","api/links/verify"];
const SEALS=["api/finalized","api/workbook","api/package"];
const START_FIRST="Start Finalize first.";

// ---------- the row model (team_rows.py: marks_row_list, marks_rows, diff_marks) ----------
// canonical JSON as team_rows._canon writes it: keys sorted, no spaces
function canon(v){
  if(v===null||typeof v!=="object")return JSON.stringify(v===undefined?null:v);
  if(Array.isArray(v))return "["+v.map(canon).join(",")+"]";
  return "{"+Object.keys(v).sort().filter(k=>v[k]!==undefined).map(k=>JSON.stringify(k)+":"+canon(v[k])).join(",")+"}";}
function utf8(s){const out=[];for(let i=0;i<s.length;i++){let c=s.charCodeAt(i);
    if(c>=0xd800&&c<0xdc00&&i+1<s.length){const d=s.charCodeAt(i+1);if(d>=0xdc00&&d<0xe000){c=0x10000+((c-0xd800)<<10)+(d-0xdc00);i++;}}
    if(c<0x80)out.push(c);else if(c<0x800)out.push(0xc0|c>>6,0x80|c&63);
    else if(c<0x10000)out.push(0xe0|c>>12,0x80|c>>6&63,0x80|c&63);
    else out.push(0xf0|c>>18,0x80|c>>12&63,0x80|c>>6&63,0x80|c&63);}
  return out;}
const K256=[0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,0xd807aa98,0x12835b01,
  0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,
  0x4a7484aa,0x5cb0a9dc,0x76f988da,0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
  0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,0xa2bfe8a1,0xa81a664b,0xc24b8b70,
  0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,
  0x5b9cca4f,0x682e6ff3,0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
// SHA-256 of a string's UTF-8 bytes, hex: an unplaced mark's key is a digest of its canonical JSON (unplaced_key)
function sha256(s){const b=utf8(s),n=b.length,L=((n+9+63)>>6)<<6,m=new Uint8Array(L);m.set(b);m[n]=0x80;
  const bits=n*8;for(let i=0;i<8;i++)m[L-1-i]=Math.floor(bits/Math.pow(2,8*i))&255;
  const H=[0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19],W=new Array(64);
  const r=(x,k)=>(x>>>k)|(x<<(32-k));
  for(let o=0;o<L;o+=64){
    for(let i=0;i<16;i++)W[i]=(m[o+4*i]<<24|m[o+4*i+1]<<16|m[o+4*i+2]<<8|m[o+4*i+3])>>>0;
    for(let i=16;i<64;i++){const s0=r(W[i-15],7)^r(W[i-15],18)^(W[i-15]>>>3),s1=r(W[i-2],17)^r(W[i-2],19)^(W[i-2]>>>10);
      W[i]=(W[i-16]+s0+W[i-7]+s1)>>>0;}
    let [a,b2,c,d,e,f,g,h]=H;
    for(let i=0;i<64;i++){const t1=(h+(r(e,6)^r(e,11)^r(e,25))+((e&f)^(~e&g))+K256[i]+W[i])>>>0,
        t2=((r(a,2)^r(a,13)^r(a,22))+((a&b2)^(a&c)^(b2&c)))>>>0;
      h=g;g=f;f=e;e=(d+t1)>>>0;d=c;c=b2;b2=a;a=(t1+t2)>>>0;}
    H[0]=(H[0]+a)>>>0;H[1]=(H[1]+b2)>>>0;H[2]=(H[2]+c)>>>0;H[3]=(H[3]+d)>>>0;
    H[4]=(H[4]+e)>>>0;H[5]=(H[5]+f)>>>0;H[6]=(H[6]+g)>>>0;H[7]=(H[7]+h)>>>0;}
  return H.map(x=>x.toString(16).padStart(8,"0")).join("");}
const unplacedKey=e=>"u:"+sha256(canon(e)).slice(0,32);
function refPath(ref,path){
  if(typeof ref!=="string"||!ref||ref.includes("|"))throw new Error("an issue ref must be a non-empty string without '|'");
  if(typeof path!=="string"||!path)throw new Error("a marked page needs a path");
  return ref+"|"+path;}
// a v3 (or v2) marks blob as its rows [kind, key, value], in the blob's own order
function rowList(m){m=m||{};const out=[];
  (m.issues||[]).forEach(e=>(e[2]||[]).forEach(p=>out.push(["issue",refPath(e[0],p),{text:e[1]}])));
  (m.blocks||[]).forEach(k=>out.push(["block",k,true]));
  (m.pairs||[]).forEach(([a,b])=>out.push(["pair",a,b]));
  (m.pagesOut||[]).forEach(e=>{const v={};Object.keys(e).forEach(k=>{if(k!=="path")v[k]=e[k];});out.push(["out",e.path,v]);});
  (m.unplaced||[]).forEach(e=>out.push(["unplaced",unplacedKey(e),e]));
  Object.entries(m.pageSigs||{}).forEach(([ref,by])=>Object.entries(by).forEach(([p,s])=>out.push(["psig",refPath(ref,p),s])));
  Object.entries(m.blockSigs||{}).forEach(([k,s])=>out.push(["bsig",k,s]));
  const re=m.reopened||{};
  Object.entries(re.pages||{}).forEach(([ref,by])=>Object.entries(by).forEach(([p,f])=>out.push(["reopened","page|"+refPath(ref,p),f])));
  Object.entries(re.blocks||{}).forEach(([k,f])=>out.push(["reopened","block|"+k,f]));
  return out;}
const rk=(kind,key)=>kind+"\u0000"+key;
// {kind+key: [kind, key, value]}, a repeated row the last one (in the first one's place), as marks_rows reads it
function rowMap(m){if(m instanceof Map)return m;const map=new Map();rowList(m).forEach(r=>map.set(rk(r[0],r[1]),r));return map;}
// the rows that take `a` to `b` (each a marks blob, or a row map): each changed or added row with its new value, then each removed row as a tombstone
function diff(a,b){const A=rowMap(a),B=rowMap(b),out=[];
  B.forEach((r,k)=>{if(!A.has(k)||canon(A.get(k)[2])!==canon(r[2]))out.push([r[0],r[1],r[2]]);});
  A.forEach((r,k)=>{if(!B.has(k))out.push([r[0],r[1],null]);});
  return out;}
// the row keys of a marks blob: what a Finalize keeps
const rowKeys=m=>new Set(rowList(m).map(r=>rk(r[0],r[1])));
// `m` (a finalize-prep's marks: the team's, credited as the store credits them) cut to the rows in `keys`: a Finalize may
// leave the team's marks out (left-out pages, hidden issues), never add or change one
function keepOnly(m,keys){m=m||{};const has=(kind,key)=>keys.has(rk(kind,key)),out={v:3};
  out.issues=(m.issues||[]).map(e=>[e[0],e[1],(e[2]||[]).filter(p=>has("issue",e[0]+"|"+p)),e[3]]).filter(e=>e[2].length);
  out.blocks=(m.blocks||[]).filter(k=>has("block",k));
  out.pairs=(m.pairs||[]).filter(([a])=>has("pair",a));
  if(m.pagesOut){const po=m.pagesOut.filter(e=>has("out",e.path));if(po.length)out.pagesOut=po;}
  if(m.unplaced){const u=m.unplaced.filter(e=>has("unplaced",unplacedKey(e)));if(u.length)out.unplaced=u;}
  const sub=(o,kind,pre)=>{const r={};Object.entries(o||{}).forEach(([ref,by])=>Object.entries(by).forEach(([p,s])=>{
    if(has(kind,pre+ref+"|"+p))(r[ref]||(r[ref]={}))[p]=s;}));return r;};
  out.pageSigs=sub(m.pageSigs,"psig","");
  out.blockSigs={};Object.entries(m.blockSigs||{}).forEach(([k,s])=>{if(has("bsig",k))out.blockSigs[k]=s;});
  if(m.reopened){const rp=sub(m.reopened.pages,"reopened","page|"),rb={};
    Object.entries(m.reopened.blocks||{}).forEach(([k,f])=>{if(has("reopened","block|"+k))rb[k]=f;});
    if(Object.keys(rp).length||Object.keys(rb).length)out.reopened={pages:rp,blocks:rb};}
  return out;}

// ---------- state ----------
// last: the marks the server has from this page; want: the page's marks now (undefined: none given yet); hist: this
// page's own changes as sent, {seq, before, after}, newest last, an undone one dropped; twin: the newest change of this
// name that this page did not send (another tab's, or one it could not tell was its own); stuck: the sentence of a 4xx
// the server answered a change with (it is not sent again quietly until the page's next change; a 5xx, no answer, or
// a send with no rows to send clears it)
const S={name:null,seen:0,polled:0,mine:new Set(),last:null,want:undefined,hist:[],twin:0,stuck:null,q:Promise.resolve(),raw:null,
  page:()=>null,greeted:new Set(),started:false,timers:[],kept:null,quiet:new Set()};
const HIST_MAX=100;
// a delta's body stays under this many bytes (the server reads at most 1 MiB): a larger change goes as several deltas.
// "Every kind" across a 300-400 page run is ~3,700 issue-page marks at ~290 bytes each, over 1 MiB in one delta
const CHUNK_MAX=512*1024;
const D=()=>G.document,L=()=>G.location;
function store(){try{return G.localStorage;}catch(e){return null;}}
function who(){if(S.name)return S.name;const ls=store();let n=null;try{n=ls&&ls.getItem(NAME_KEY);}catch(e){}
  return n&&typeof n==="string"?(S.name=n):null;}
function keep(n){const was=S.name;S.name=n;if(was!==n)tell2("name");const ls=store();try{if(ls){if(n)ls.setItem(NAME_KEY,n);else ls.removeItem(NAME_KEY);}}catch(e){}}
// why a typed name cannot be used, or "" (the server's rules: 1-40 characters, no control characters, and no " — ",
// which a note's author suffix uses)
function nameWhy(n){
  if(!n)return "it is empty";
  if([...n].length>NAME_MAX)return `it is longer than ${NAME_MAX} characters`;
  if(/[\u0000-\u001f\u007f-\u009f​-‏‪-‮⁠-⁤﻿]/.test(n))return "it has a control character in it";
  if(n.includes(" — "))return "it has \" — \" in it";
  return "";}
// "Who are you?": asks (three tries at most), keeps the name in this browser; the name, or null when not given
function askName(){let why="";
  for(let i=0;i<3;i++){const got=G.prompt(why?`Who are you? (That name cannot be used: ${why}.)`:"Who are you?",who()||"");
    if(got===null||got===undefined)return null;
    const n=String(got).trim().normalize("NFC");why=nameWhy(n);
    if(!why){keep(n);return n;}}
  return null;}
// the server is told the name (whoami) and keeps it as it stores it (NFC); a name it refuses is forgotten, and said
async function tell(n){const r=await post("api/team/whoami",{name:n});
  if(r.ok&&r.body&&typeof r.body.name==="string"){if(S.name===n)keep(r.body.name);}
  else if(r.status===400){if(S.name===n)keep(null);note((r.body&&r.body.error)||"That name cannot be used.",{bad:true});}
  return who();}
function ask(){const n=askName();if(n)enqueue(()=>tell(n));return n;}
const need=()=>who()||ask();
// inside the queue: the name, asked for and told to the server first when there is none
async function named(){let n=who();if(n)return n;n=askName();return n?await tell(n):null;}

// ---------- requests ----------
function raw(){return S.raw||G.fetch.bind(G);}
async function post(route,body,extra){
  try{const r=await raw()(route,{method:"POST",headers:{"Content-Type":"application/json","X-Review":"1"},
      body:JSON.stringify(body),...(extra||{})});
    let j=null;try{j=await r.json();}catch(e){}
    return {ok:r.ok,status:r.status,body:j||{}};}
  catch(e){return {ok:false,status:0,body:{}};}}
function enqueue(fn){const p=S.q.then(fn,fn);S.q=p.then(()=>{},()=>{});return p;}
const reload=()=>L().reload();
function pagePath(){let p=null;try{p=S.page();}catch(e){}return typeof p==="string"&&p?p:null;}
const NOT_SHARED=", so your change is not shared with the team yet. It is kept on this page and sent again when the server answers.";
const NO_ANSWER="The team server did not answer"+NOT_SHARED;
// what a waiting change does to each save (a Finalize's copy and its locked workbook; a plain workbook; the package)
const SAVE_WHAT={finalize:"a Finalize would leave it out",workbook:"the workbook was not made: it would not match the team's marks",
  package:"the package was not made: it would not match the team's marks"};
const full=t=>{t=String(t).trim();return /[.!?]$/.test(t)?t:t+".";};
// the refusal of a save while a change waits: a server that did not answer is tried again; a change it refused is not
function unsentText(what){const w=SAVE_WHAT[what]||SAVE_WHAT.finalize;
  return S.stuck?`The team server refused your last change: ${full(S.stuck)} So ${w}. Reload the page, then make the change again.`
    :`Your last change is not shared with the team yet, so ${w}. Try again when the team server answers.`;}
const RELOAD_TAIL=" Your change is not shared with the team: Reload the page, then make it again.";
// a delta (or an undo) the server did not take: its own sentence for a refusal, else that the change is not shared yet
const failText=r=>!r.status?NO_ANSWER:r.status>=500?`The team server answered ${r.status}`+NOT_SHARED
  :(r.body.error||`The team server answered ${r.status}.`);
// rows the page holds that the server does not
const unsent=()=>S.want!==undefined&&diff(S.last,S.want).length>0;

// ---------- marks ----------
// inside the queue: sends the rows that take the server's marks from this page to `marks`. quiet (a resend): no name
// is asked for and a refusal is not said again
// quiet (a resend): no name is asked for, a refusal is not said again, and a change the server refused (a 4xx) is
// not sent again. A change over CHUNK_MAX goes as several deltas, in the diff's order, each its own seq
async function send(marks,quiet){
  if(marks===undefined)return {sent:0};
  const rows=diff(S.last,marks);
  // nothing the server lacks: a refusal of rows the page no longer holds is spent
  if(!rows.length){S.stuck=null;return {sent:0};}
  if(quiet&&S.stuck)return {sent:0};
  const n=quiet?who():await named();
  if(!n)return {sent:0,waiting:rows.length};     // no name: nothing is sent, and the rows wait
  const page=pagePath(),parts=chunks(rows.map(([kind,key,value])=>({kind,key,value})),n,page);
  let sent=0,seq=null;const touches=[];
  for(let i=0;i<parts.length;i++){
    const r=await post("api/team/delta",{name:n,base_seq:S.seen,rows:parts[i],page});
    if(!r.ok){
      if(r.status===409&&r.body.reset){reload();return {sent};}
      if(r.status>=400&&r.status<500){S.stuck=r.body.error||`The team server answered ${r.status}.`;
        if(!quiet)note(full(S.stuck)+RELOAD_TAIL,{bad:true});}
      // a 5xx or no answer says nothing about rows refused before: the next quiet resend re-learns a 4xx still true
      else{S.stuck=null;if(!quiet)note(failText(r),{bad:true});}
      return {sent,error:r.status};}
    // the server's rows now: the whole change after the last part, else the rows so far over what it had
    const before=S.last,after=i===parts.length-1?marks:overlay(before,parts[i]);
    S.last=after;seq=r.body.seq;sent+=parts[i].length;touches.push(...(r.body.touches||[]));
    // C-B: a part that wrote nothing (every row already as sent) answers the run's head, which may be
    // another tab's change: that seq is never this page's, so the poll toasts it with Load and the seen seq holds.
    // Only a reply that says it wrote, at a seq past the last poll, is this page's own change (and its undo target)
    if(r.body.wrote===true&&Number.isInteger(seq)&&seq>S.polled){own(seq);S.hist.push({seq,before,after});
      if(S.hist.length>HIST_MAX)S.hist.shift();}}
  S.stuck=null;
  // a change on pages someone else has claimed is applied, and the writer is told who sees it as a
  // change to their pages (each claimant gets their own toast on their next poll)
  if(!quiet&&touches.length){const by=new Map();touches.forEach(t=>{if(t&&t.path&&t.claimant&&!by.has(t.path))by.set(t.path,t.claimant);});
    if(by.size)note(`Your change is on ${by.size===1?"a page":"pages"} someone else has claimed: ${namedList([...by].map(([p,c])=>`${p} (${c})`),by.size)}. `
      +`${[...new Set(by.values())].join(", ")} ${new Set(by.values()).size===1?"is":"are"} told.`);}
  return {sent,seq,touches};}
// the first `cap` items, then "and N more"
function namedList(items,total,cap){cap=cap||12;const shown=items.slice(0,cap),more=total-shown.length;
  return shown.join(", ")+(more>0?`, and ${more} more`:"");}
const bytes=s=>typeof G.TextEncoder==="function"?new G.TextEncoder().encode(s).length:utf8(s).length;
// rows cut into deltas whose bodies stay under CHUNK_MAX, in order (a row larger than that goes alone)
function chunks(rows,n,page){const room=CHUNK_MAX-bytes(JSON.stringify({name:n,base_seq:Number.MAX_SAFE_INTEGER,rows:[],page}));
  const out=[];let cur=[],size=0;
  rows.forEach(r=>{const b=bytes(JSON.stringify(r))+1;if(cur.length&&size+b>room){out.push(cur);cur=[];size=0;}cur.push(r);size+=b;});
  if(cur.length)out.push(cur);return out;}
// a row map: `m`'s rows with `rows` applied (a null value removes the row)
function overlay(m,rows){const map=new Map(rowMap(m));
  rows.forEach(({kind,key,value})=>{const k=rk(kind,key);if(value===null)map.delete(k);else map.set(k,[kind,key,value]);});
  return map;}
function sync(marks){S.want=marks;return enqueue(()=>send(marks,false));}
const resend=()=>send(S.want,true);
function own(seq){if(Number.isInteger(seq)&&seq>0)S.mine.add(seq);}
const UNDO_OVERRIDDEN="Not undone for the team: someone has changed it since you did. Load to see it as it stands.";
// The server's undo undoes this NAME's newest change, which is not always the page's last click: a change still
// waiting here, another tab of the same name, or a later change of this page's (a page left out) makes them differ.
// So the server is asked only when (a) the page holds no rows the server does not, (b) after a poll, this page's own
// newest change is the newest of this name's (no other tab's after it), and (c) undoing it on the server gives exactly
// the marks the page now shows. Otherwise the page's revert goes as an ordinary change (the next sync, or the next
// poll, sends it), so page and store agree.
// The server answers the seq of the undo, 0 when the change was since overridden (nothing changed), null
// when there is nothing of this name's to undo. 0 keeps the server as it is and says so; null lets the page's own
// revert go to the server as an ordinary change
function undo(marksAfter){const before=S.want;S.want=marksAfter;return enqueue(async()=>{
  const n=who();if(!n)return {seq:null};
  if(before!==undefined&&diff(S.last,before).length)return {seq:null,local:true};
  await pollNow();
  const t=S.hist[S.hist.length-1];
  if(!t||S.twin>t.seq||diff(S.last,t.after).length||diff(t.before,marksAfter).length)return {seq:null,local:true};
  // the server undoes exactly this change, or nothing: another tab of this name may write between the poll and here
  const r=await post("api/team/undo",{name:n,target:t.seq});
  if(r.status===409&&r.body.moved)return {seq:null,local:true};
  if(!r.ok){note(failText(r),{bad:true});return {seq:null,error:r.status};}
  const seq=r.body.seq;
  if(seq===0){S.hist.pop();S.last=marksAfter;note(UNDO_OVERRIDDEN,{load:true});}
  else if(Number.isInteger(seq)){S.hist.pop();S.last=marksAfter;own(seq);}
  else S.hist.length=0;    // the server has nothing of this name's to undo: none of this page's changes is its target
  return {seq};});}

// ---------- toasts (spec decision 8): each stays until dismissed, or Load ----------
// Drawn in the page's theme tokens (--surface, --ink, --rule-strong, and
// .btn's own), so a dark page draws a dark toast; same-kind toasts of one person coalesce (counted); at most
// TOAST_MAX show, the older ones fold into one "+N more" line (dismissible; its Load loads everything)
const CSS=".teamtoasts{position:fixed;left:16px;bottom:40px;z-index:2147483000;display:flex;flex-direction:column;gap:8px;"
  +"max-width:min(440px,calc(100vw - 32px))}.teamtoast{display:flex;align-items:center;gap:8px;padding:8px 10px;border-radius:6px;"
  +"background:var(--surface,#fff);color:var(--ink,#1f1f1f);border:1px solid var(--rule-strong,#7683a1);box-shadow:0 2px 8px rgba(0,0,0,.25);"
  +"font:13px/1.4 system-ui,sans-serif}.teamtoast[hidden]{display:none}.teamtoast span{flex:1;overflow-wrap:anywhere}"
  +".teamtoast.bad{border-left:4px solid #e03131}.teamtoast.more span{font-weight:600}"
  +".teamtoast a{color:inherit;font-weight:600}";
const TOAST_MAX=3;
// the toasts up, oldest first: {el, span, text, load, key (a counted toast's), count}; MORE: the "+N more" line
const TQ=[];let MORE=null,MORE_SIG="";
function box(){const d=D();let c=d.getElementById("teamtoasts");
  if(!c&&d.head&&!d.getElementById("teamtoaststyle")){const st=d.createElement("style");st.id="teamtoaststyle";st.textContent=CSS;d.head.appendChild(st);}
  if(!c){c=d.createElement("div");c.id="teamtoasts";c.className="teamtoasts";c.setAttribute("role","status");
    c.setAttribute("aria-live","polite");d.body.appendChild(c);}
  return c;}
function button(label,cls){const b=D().createElement("button");b.type="button";b.className=cls||"btn";b.textContent=label;return b;}
// a change of one thing counted, as the server's summary says it ("marked 1 issue Not a problem", "claimed 2 pages",
// "took Done off 1 page"): {by, pre, n, noun, tail}, or null (a compound change, an event, anything else keeps its own
// sentence). Nouns and plurals as team_core.summary writes them
const COUNTED=/^(\D*?)(\d+) (unplaced mark|issue|area|pair|page|mark)s?((?: [^,\d]+)?)$/;
function counted(by,sum){const m=COUNTED.exec(String(sum||""));
  return m&&typeof by==="string"&&!sum.includes(",")?{by,pre:m[1],n:Number(m[2]),noun:m[3],tail:m[4]||""}:null;}
const countText=c=>`${c.by} ${c.pre}${c.n} ${c.noun}${c.n===1?"":"s"}${c.tail}`;
const lastOf=c=>c.children[c.children.length-1];
const inBox=(c,e)=>typeof c.contains==="function"?c.contains(e):e.parent===c;
// a toast dismissed (or dropped with "+N more") seals every toast older than it -- a sealed toast is never
// merged into, since the dismissed one may have touched its items (a clear of A between a mark of A and a mark of B)
function drop(r){const i=TQ.indexOf(r);if(i>=0){TQ.slice(0,i).forEach(o=>{o.sealed=true;});TQ.splice(i,1);}r.el.remove();}
// Load: every toast with Load goes (the reload brings what each offered), then the page reloads
function loadAll(){TQ.filter(r=>r.load).forEach(drop);paintToasts();reload();}
// the newest TOAST_MAX show; the rest are hidden (never removed: each stays until dismissed or Load) behind "+N more"
function paintToasts(){const c=box(),cut=Math.max(0,TQ.length-TOAST_MAX),folded=TQ.slice(0,cut);
  TQ.forEach((r,i)=>{r.el.hidden=i<cut;if(!inBox(c,r.el))c.appendChild(r.el);});
  const sig=folded.length?`${folded.length}|${folded.some(r=>r.load)}|${folded.map(r=>r.span.textContent).join("\u0000")}`:"";
  if(sig!==MORE_SIG){MORE_SIG=sig;if(MORE){MORE.remove();MORE=null;}
    if(folded.length){const d=D(),t=d.createElement("div");t.className="teamtoast more";
      const s=d.createElement("span");s.textContent=`+${folded.length} more`;t.appendChild(s);
      t.setAttribute("title",folded.map(r=>r.span.textContent).join(" · "));
      if(folded.some(r=>r.load)){const b=button("Load","btn primary");b.onclick=loadAll;t.appendChild(b);}
      const x=button("×","btn x");x.setAttribute("aria-label",`Dismiss these ${folded.length}`);x.title=`Dismiss these ${folded.length}`;
      x.onclick=()=>{TQ.slice(0,Math.max(0,TQ.length-TOAST_MAX)).forEach(drop);paintToasts();};t.appendChild(x);MORE=t;}}
  if(MORE&&lastOf(c)!==MORE){MORE.remove();c.appendChild(MORE);}}
// `text` is shown as text (a name is whatever someone typed); act: {load} a Load button, {href, label} a link, {bad},
// {count} (counted): a toast of the same kind, person and Load still up takes this one's count, and moves to newest
// A count asserts distinct items only -- act.count.ids are the items it counts (one per item, as the
// server counts them), act.ids every item the change touched. A re-mark of an item already counted adds nothing, and no
// toast is merged into across a later toast that touched the same items (a clear between two marks stays between them)
// "the same items" is what the toast merged into already holds AND what this change adds (mark A, clear A,
// mark B keeps three toasts), and a toast whose change names an item it cannot tell (a row with no key) is never merged
// into nor across
function note(text,act){act=act||{};const d=D(),all=act.ids||[],ids=new Set(all.filter(i=>i!=null)),blind=all.some(i=>i==null);
  const key=!blind&&act.count&&Array.isArray(act.count.ids)?[act.count.by,act.count.pre,act.count.noun,act.count.tail,!!act.load].join("\u0000"):null;
  // the newest toast of the same kind: an older one is behind it, and never the better home
  const same=key&&[...TQ].reverse().find(r=>r.key===key);
  if(same&&!same.sealed&&!TQ.slice(TQ.indexOf(same)+1).some(r=>r.blind||[...same.ids,...ids].some(i=>r.ids.has(i)))){
    act.count.ids.forEach(i=>same.count.ids.add(i));ids.forEach(i=>same.ids.add(i));
    same.count.n=same.count.ids.size;same.span.textContent=countText(same.count);
    TQ.splice(TQ.indexOf(same),1);TQ.push(same);same.el.remove();paintToasts();return same.el;}
  const t=d.createElement("div");t.className="teamtoast"+(act.bad?" bad":"");
  const s=d.createElement("span");s.textContent=String(text);t.appendChild(s);
  const r={el:t,span:s,load:!!act.load,key,ids,blind,count:key?{...act.count,ids:new Set(act.count.ids)}:null};
  if(act.load){const b=button("Load","btn primary");b.onclick=loadAll;t.appendChild(b);}
  if(act.href){const a=d.createElement("a");a.href=act.href;a.textContent=act.label||act.href;t.appendChild(a);}
  const x=button("×","btn x");x.setAttribute("aria-label","Dismiss");x.title="Dismiss";x.onclick=()=>{drop(r);paintToasts();};t.appendChild(x);
  TQ.push(r);paintToasts();return t;}
const two=v=>String(v).padStart(2,"0");
function hhmm(iso){const t=new Date(iso);return isNaN(t)?"":`${two(t.getHours())}:${two(t.getMinutes())}`;}

// ---------- the poll ----------
// a change of this name's own, from this page, made right after the last one it has loaded, is loaded too; anyone
// else's (another tab's of the same name too) waits for Load
// So is anyone's change made only of claim, Done, a takeover's event, or the news of Run Test or a
// Fetch (each starts or builds ANOTHER run: fetch_run.new_bundle_name is never an existing file) -- it holds nothing of
// this run's page data, so stepping over it skips nothing Load would bring, and the chips show it live. A change with a
// mark in it holds the seen seq, and so does a rebuild of this run (Check links, Apply WCAG setting,
// Apply link rules change its pages with no mark row) or any event this list does not name
const LIVE_EVENT=k=>typeof k==="string"&&(k.startsWith("e:")||k==="action:run-test"||k==="rebuild:fetch");
const liveRow=c=>c.kind==="claim"||c.kind==="done"||c.kind==="event"&&LIVE_EVENT(c.key);
// the item a change row is about, as team_core.summary counts it: an issue by its id (on any page), anything else by its key
// (null for a row with no key: it names no item, and two such rows are never one item)
const itemOf=c=>{const k=c.kind==="issue"?String(c.key||"").split("|")[0]:c.key==null?"":String(c.key);return k?c.kind+"\u0000"+k:null;};
function seenStep(d,live){if(d.seq===S.seen+1&&(live||S.mine.has(d.seq)&&d.by===S.name))S.seen=d.seq;}
// the poll runs in the queue, after the page's own change in flight (its seq is then known as this page's), and sends
// waiting rows again first
function poll(){return enqueue(async()=>{await resend();return pollNow();});}
async function pollNow(){
  const n=who();
  let r;try{r=await raw()(`api/team/poll?since=${S.polled}${n?"&name="+encodeURIComponent(n):""}`,{cache:"no-store"});}
  catch(e){return null;}
  if(!r.ok)return null;
  let j;try{j=await r.json();}catch(e){return null;}
  if(j.reset){reload();return j;}
  const had=B.claims;boardFrom(j);
  (j.presence||[]).forEach(p=>{if(!p||p.name===n||S.greeted.has(p.name))return;S.greeted.add(p.name);
    const at=hhmm(p.since);note(`${p.name} is also in this run${at?` (opened ${at})`:""}`);});
  (j.deltas||[]).slice().sort((a,b)=>a.seq-b.seq).forEach(d=>{
    if(d.seq<=S.polled)return;
    const rows=(j.changes||[]).filter(c=>c&&c.seq===d.seq);
    // claims, Done and takeovers show live in the chips: Load only for a change with marks in it
    const live=rows.length>0&&rows.every(liveRow);
    seenStep(d,live);
    if(S.mine.has(d.seq)&&d.by===n)return;
    // a board reply's seq is never taken as this page's change: it is the run's head when the body wrote nothing,
    // which may be another tab's change of this name. It only spares this page a toast of its own board change, and
    // only for a change with no marks in it -- a mark there is still toasted with Load
    const q=S.quiet.delete(d.seq);if(q&&live&&d.by===n)return;
    if(d.by===n)S.twin=Math.max(S.twin,d.seq);
    const fetched=/^fetched run (\S+)$/.exec(d.summary||"");
    if(fetched&&RUN_KEY.test(fetched[1])){note(`${d.by} fetched run ${fetched[1]}`,{href:`/r/${fetched[1]}/`,label:"Open it"});return;}
    // a claimant is told when someone else's change is on a page they claimed
    const mine=n?[...new Set(rows.filter(c=>c.kind!=="claim"&&c.kind!=="done").map(changePath)
      .filter(p=>p&&B.claims[p]&&B.claims[p].by===n))]:[];
    // Done on a page this reader had claimed ended the claim (the server's _done)
    const ended=n?[...new Set(rows.filter(c=>c.kind==="done"&&rows.some(o=>o.kind==="claim"&&o.key===c.key)&&had[c.key]&&had[c.key].by===n
      &&!(B.claims[c.key]&&B.claims[c.key].by===n)).map(c=>c.key))]:[];
    // a takeover's summary already names who took over
    const sum=String(d.summary||""),head=sum.startsWith(`${d.by} took over `)?sum:`${d.by} ${sum}`;
    // a plain counted change coalesces with the same kind of that person's still up; a takeover,
    // or one that names the reader's claimed pages, keeps its own sentence
    // It counts only the items its own rows name (each row's own summary of the same kind), and only
    // when they are exactly as many as its sentence says; else it is shown on its own
    const plain=head===`${d.by} ${sum}`&&!ended.length&&!mine.length,cnt=plain?counted(d.by,sum):null;
    const items=cnt?new Set(rows.filter(c=>{const k=counted(d.by,c.summary);return k&&k.n===1&&k.pre===cnt.pre&&k.noun===cnt.noun&&k.tail===cnt.tail;}).map(itemOf)):null;
    note(head+(ended.length?` · that ends your claim on ${namedList(ended,ended.length)}`:"")
      +(mine.length?` · on ${mine.length===1?"a page":"pages"} you claimed: ${namedList(mine,mine.length)}`:""),
      {...(live?{}:{load:true}),ids:rows.filter(c=>c.kind!=="psig"&&c.kind!=="bsig").map(itemOf),
       ...(cnt&&!items.has(null)&&items.size===cnt.n?{count:{...cnt,ids:[...items]}}:{})});});
  if(Number.isInteger(j.seq))S.polled=Math.max(S.polled,j.seq);
  return j;}
function beat(leaving){const n=who();if(!n)return Promise.resolve(null);
  return post("api/team/presence",{name:n,page:pagePath(),leaving:!!leaving},leaving?{keepalive:true}:undefined);}

// ---------- every POST of the page ----------
function refused(error){const j={error};
  if(typeof G.Response==="function")return new G.Response(JSON.stringify(j),{status:409,headers:{"Content-Type":"application/json"}});
  return {ok:false,status:409,json:async()=>j,text:async()=>JSON.stringify(j),headers:{get:()=>null}};}
function base(){const p=L().pathname||"/";return p.slice(0,p.lastIndexOf("/")+1);}
function routeOf(u){const b=base();return u.pathname.startsWith(b)?u.pathname.slice(b.length):null;}
function withReview(h){if(h&&typeof h.set==="function"){h.set("X-Review","1");return h;}return {...(h||{}),"X-Review":"1"};}
function wrap(){const rawFetch=S.raw=G.fetch.bind(G);
  G.fetch=async function(input,init){
    const method=String((init&&init.method)||"GET").toUpperCase();
    if(typeof input!=="string"||method!=="POST")return rawFetch(input,init);
    let u;try{u=new URL(input,L().href);}catch(e){return rawFetch(input,init);}
    if(u.origin!==new URL(L().href).origin)return rawFetch(input,init);
    init={...init,headers:withReview(init.headers)};
    const route=routeOf(u);
    if(ACTIONS.includes(route)||SEALS.includes(route)){
      if(SEALS.includes(route)){   // a save names the last change this page has loaded, and never leaves out a waiting one
        const what=route==="api/package"?"package":route==="api/workbook"&&!u.searchParams.has("locked")?"workbook":"finalize";
        const bad=await enqueue(async()=>{await resend();if(unsent())return unsentText(what);await pollNow();return null;});
        if(bad)return refused(bad);}
      const n=need();
      if(n&&!u.searchParams.has("by"))u.searchParams.set("by",n);
      if(SEALS.includes(route)&&!u.searchParams.has("seq"))u.searchParams.set("seq",String(S.seen));}
    if(route==="api/notes"&&typeof init.body==="string"){
      try{const b=JSON.parse(init.body);if(b&&typeof b==="object"&&!Array.isArray(b)&&!("by" in b)){const n=need();
        if(n){b.by=n;init.body=JSON.stringify(b);}}}catch(e){}}
    return rawFetch(u.pathname+u.search,init);};}

// ---------- Finalize (finalize-prep, finalize-release; rulings R29) ----------
// the queue's own: waiting rows go first, and no Finalize is held while one still waits
function prepRaw(marks){return enqueue(async()=>{
  await resend();
  if(unsent())return {ok:false,status:409,body:{error:unsentText("finalize")}};
  await pollNow();
  const n=await named();
  if(!n)return {ok:false,status:0,body:{error:"Finalize in a team run needs your name."}};
  const r=await post("api/team/finalize-prep",{name:n,seen_seq:S.seen,...(marks?{marks}:{})});
  if(r.status===409&&r.body.reset)reload();
  return r;});}
// before the dialog: the run's Finalize is held for this name, or the refusal is a toast (with Load when the page has
// not loaded someone's changes); the reply or null
async function prep(){const r=await prepRaw();
  if(r.ok)return r.body;
  note(r.status?(r.body.error||`The team server answered ${r.status}.`):"The team server did not answer, so nothing was saved.",
    {bad:true,load:!!(r.body&&r.body.unseen)});
  return null;}
// right before the file is built: the team's marks as of now, cut to the rows the page keeps, and the team block over
// exactly those (the stamp names only people whose marks the file holds). Writes final.marks, final.team (its four
// keys, as given) and final.by (the saver); throws the server's sentence
async function seal(final){
  const r1=await prepRaw();
  if(!r1.ok)throw new Error(r1.body.error||`the team server answered ${r1.status}`);
  const kept=keepOnly(r1.body.marks,rowKeys(final.marks));
  const r2=await prepRaw(kept);
  if(!r2.ok)throw new Error(r2.body.error||`the team server answered ${r2.status}`);
  S.kept=kept;
  final.marks=kept;
  final.team={seq:r2.body.seq,finalizer:r2.body.finalizer,contributors:r2.body.contributors,stamp:r2.body.stamp};
  final.by=r2.body.finalizer;
  return final.team;}
// "Start Finalize first.": the hold lapsed; take it again over the same marks. {ok}, or {ok:false, error: why not}
async function renew(){if(!S.kept)return {ok:false};const r=await prepRaw(S.kept);
  return r.ok?{ok:true}:{ok:false,error:r.status?(r.body.error||`The team server answered ${r.status}.`)
    :"The team server did not answer, so nothing was saved."};}
function release(){const n=who();if(!n)return Promise.resolve(null);return post("api/team/finalize-release",{name:n});}

// ---------- the team board ----------
// Three independent signals per page, as the last poll gave them: Here now (presence: who has the page open), Claimed
// by (intent; ends only by Unclaim, Done or Take over) and Done by (a person's statement "I have reviewed this page", with
// name and time; never "every issue resolved", never an issue mark, never the locked copy's checklist). Each is a chip
// with words and its own glyph, so no colour is the only signal; every name goes in through textContent.
// picks: the pages selected for one Claim or Done; filter: null | "mine" | "unclaimed" | "done"; on(why): the page's redraw
const B={claims:{},done:{},presence:[],sig:"",picks:new Set(),filter:null,on:null};
const FILTERS=[["mine","My pages","The pages you have claimed"],
  ["unclaimed","Unclaimed","The pages nobody has claimed and nobody has said are Done"],
  ["done","Done","The pages someone has said are Done: reviewed by that person, not every issue resolved"]];
function boardFrom(j){
  const v=x=>x&&typeof x==="object"&&!Array.isArray(x)?x:{};
  B.claims=v(j.claims);B.done=v(j.done);B.presence=Array.isArray(j.presence)?j.presence.filter(p=>p&&typeof p.name==="string"):[];
  const sig=canon([B.claims,B.done,B.presence.map(p=>[p.name,p.page||null])]);
  if(sig!==B.sig){B.sig=sig;tell2("board");}}
function tell2(why){if(typeof B.on==="function")try{B.on(why);}catch(e){}}
// the path a change row is on (issue, psig and a reopened page carry it in their key; a left-out page is its key)
function changePath(c){const k=String(c.key||"");
  if(c.kind==="issue"||c.kind==="psig"){const i=k.indexOf("|");return i>0?k.slice(i+1):null;}
  if(c.kind==="reopened"&&k.startsWith("page|")){const r=k.slice(5),i=r.indexOf("|");return i>0?r.slice(i+1):null;}
  if(c.kind==="out")return k||null;
  return null;}
const here=path=>B.presence.filter(p=>p.page===path).map(p=>p.name).sort();
const claimOf=path=>{const c=B.claims[path];return c&&typeof c.by==="string"?c:null;};
const doneOf=path=>{const d=B.done[path];return d&&typeof d.by==="string"?d:null;};
// whether the filter in force lists the page (no filter: every page)
function shows(path,f){f=f===undefined?B.filter:f;const me=who(),c=claimOf(path),d=doneOf(path);
  if(f==="mine")return !!(c&&me&&c.by===me);
  if(f==="unclaimed")return !c&&!d;
  if(f==="done")return !!d;
  return true;}
const youOr=n=>n===who()?`${n} (you)`:n;
function el(tag,cls,text){const e=D().createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=String(text);return e;}
function chip(cls,glyph,words,title){const c=el("span","tbchip "+cls);c.setAttribute("title",title);
  const g=el("span","tbg",glyph);g.setAttribute("aria-hidden","true");c.appendChild(g);c.appendChild(el("span","tbw",words));return c;}
function act(label,what,paths,title){const b=el("button","btn tbbtn",label);b.type="button";b.setAttribute("data-teamact",what);
  b.setAttribute("aria-label",`${label}: ${paths.join(", ")}`);b.setAttribute("title",title);
  b.onclick=e=>{if(e&&e.stopPropagation)e.stopPropagation();board(what,paths);};return b;}
// one page's cell: its chips (only the signals it has), then its buttons and its pick box
function cell(path){const box=el("div","tb"),me=who(),c=claimOf(path),d=doneOf(path),h=here(path);
  box.setAttribute("data-tbpath",path);
  const chips=el("div","tbchips");
  if(h.length)chips.appendChild(chip("tbhere","◉",`Here now: ${h.map(youOr).join(", ")}`,
    `Has this page open now: ${h.map(youOr).join(", ")}. Lapses about a minute after their tab closes.`));
  if(c)chips.appendChild(chip("tbclaim","⚑",`Claimed by ${youOr(c.by)}`,
    `Claimed by ${youOr(c.by)}${hhmm(c.at)?` at ${hhmm(c.at)}`:""}. A claim is a sign, not a lock: anyone may still mark this page.`));
  if(d)chips.appendChild(chip("tbdone","✓",`Done by ${youOr(d.by)}${hhmm(d.at)?` ${hhmm(d.at)}`:""}`,
    `${youOr(d.by)} said they have reviewed this page${hhmm(d.at)?` (${hhmm(d.at)})`:""}. Done is a person's statement, not every issue resolved.`));
  if(chips.children.length)box.appendChild(chips);
  const bs=el("div","tbacts");
  if(!c)bs.appendChild(act("Claim","claim",[path],"Claim this page: a sign to the team that you are reviewing it"));
  else if(me&&c.by===me)bs.appendChild(act("Unclaim","unclaim",[path],"Give up your claim on this page"));
  else bs.appendChild(act("Take over","takeover",[path],`Take ${c.by}'s claim on this page; the team's history records it`));
  bs.appendChild(d?act("Not done","notdone",[path],"Take Done off this page"):act("Done","done",[path],"Say you have reviewed this page. Its issue marks are not changed"
    +(c&&c.by!==me?`; Done ends ${c.by}'s claim on it, and ${c.by} is told`:"")));
  const lab=el("label","tbpick"),cb=el("input");cb.type="checkbox";cb.checked=B.picks.has(path);
  cb.setAttribute("data-tbpick",path);cb.setAttribute("aria-label",`Select ${path} for Claim or Done`);
  cb.onchange=()=>{cb.checked?B.picks.add(path):B.picks.delete(path);tell2("picks");};
  lab.appendChild(cb);lab.appendChild(el("span","",`Select`));bs.appendChild(lab);
  box.appendChild(bs);return box;}
// the filters, each a toggle (aria-pressed), one at a time, with words
function filters(){const g=el("span","tbfilts");g.appendChild(el("span","tbflab","Team:"));
  FILTERS.forEach(([k,label,title])=>{const b=el("button","btn tbf",label);b.type="button";b.setAttribute("data-teamfilter",k);
    b.setAttribute("aria-pressed",String(B.filter===k));b.setAttribute("title",title);
    b.onclick=e=>{if(e&&e.stopPropagation)e.stopPropagation();B.filter=B.filter===k?null:k;tell2("filter");};g.appendChild(b);});
  return g;}
const filterWords=()=>({mine:"claimed by you",unclaimed:"unclaimed and not Done",done:"Done"})[B.filter]||"";
// the bar over the picked pages: one Claim / Unclaim / Done / Not done for all of them
function pickBar(){const g=el("span","tbbar"),P=[...B.picks];if(!P.length)return null;
  g.appendChild(el("span","",`${P.length===1?"1 page":P.length+" pages"} selected:`));
  // Done ends a claim on its page, whoever holds it (the server's _done): the bar's Done says whose
  const me=who(),cl=P.map(claimOf).filter(c=>c&&c.by!==me),by=[...new Set(cl.map(c=>c.by))];
  const ends=cl.length?`; Done ends ${by.map(b=>b+"'s").join(", ")} claim on ${cl.length} of them, and ${by.length===1?"they are":"each is"} told`:"";
  [["Claim","claim"],["Unclaim","unclaim"],["Done","done"],["Not done","notdone"]].forEach(([l,w])=>g.appendChild(act(l,w,P,`${l}: every page selected${w==="done"?ends:""}`)));
  const x=el("button","btn tbbtn","Clear");x.type="button";x.onclick=e=>{if(e&&e.stopPropagation)e.stopPropagation();B.picks.clear();tell2("picks");};
  g.appendChild(x);return g;}
// the page's board: every [data-teampath] cell, #teamfilt and #teampickbar under root, drawn again from the board
function paint(root){if(!root||typeof root.querySelectorAll!=="function")return;
  root.querySelectorAll("[data-teampath]").forEach(t=>{t.replaceChildren(cell(t.getAttribute("data-teampath")));});
  const f=root.querySelector("#teamfilt");if(f)f.replaceChildren(filters());
  const b=root.querySelector("#teampickbar");if(b){const g=pickBar();b.hidden=!g;b.replaceChildren(...(g?[g]:[]));}}
// [what was not saved, what the pages were not] for the failure sentence
const BOARD_WORDS={claim:["Claim","claimed"],unclaim:["Unclaim","unclaimed"],takeover:["Take over","taken over"],
  done:["Done","marked Done"],notdone:["Not done","taken off Done"]};
const ROUTE={claim:["claim",null],unclaim:["unclaim",null],takeover:["takeover",null],done:["done",true],notdone:["done",false]};
// paths cut into bodies under CHUNK_MAX, in order: one row per page on the server (a multi-select is one claim or Done
// row per path), each body its own change
function pathChunks(paths,n){const room=CHUNK_MAX-bytes(JSON.stringify({name:n,paths:[],on:false}));const out=[];let cur=[],size=0;
  paths.forEach(p=>{const b=bytes(JSON.stringify(p))+1;if(cur.length&&size+b>room){out.push(cur);cur=[];size=0;}cur.push(p);size+=b;});
  if(cur.length)out.push(cur);return out;}
// Claim, Unclaim, Take over, Done or Not done on these pages: never a mark, never the page's marks (Done is the team's
// statement about the page); a page another holds is said, never taken without Take over. The board is read again after
function board(what,paths){const R=ROUTE[what];if(!R)return Promise.resolve(null);
  paths=[...new Set((paths||[]).filter(p=>typeof p==="string"&&p))];if(!paths.length)return Promise.resolve(null);
  return enqueue(async()=>{const n=await named();if(!n)return null;const held=[],done=[];let seq=null;
    for(const part of pathChunks(paths,n)){
      const r=await post("api/team/"+R[0],{name:n,paths:part,...(R[1]===null?{}:{on:R[1]})});
      if(!r.ok){
        // nothing of this body or after it was saved: said so, never "sent again" (a board change is not resent),
        // and the pages not saved stay selected for a retry
        const left=paths.slice(done.length),picked=left.some(p=>B.picks.has(p));
        const why=!r.status?"the team server did not answer":r.status>=500?`the team server answered ${r.status}`
          :String(r.body.error||`the team server answered ${r.status}`).replace(/[.!?]\s*$/,"");
        note(`${BOARD_WORDS[what][0]} was not saved: ${why}. Not ${BOARD_WORDS[what][1]}: ${namedList(left,left.length)}.`
          +(picked?` They stay selected: try again when the team server answers.`:""),{bad:true});
        break;}
      done.push(...part);seq=r.body.seq;
      const h=(r.body.held||[]).filter(x=>x&&x.path);held.push(...h);
      // the reply's seq is never owned: a body that wrote nothing (held whole, or a Claim / Unclaim / Not done
      // that changed nothing) answers the run's head, which may be another tab's mark; the poll steps seen over a
      // board-only change of anyone's, and only spares this page the toast of its own
      if(Number.isInteger(seq)&&seq>S.polled)S.quiet.add(seq);}
    if(held.length)note(what==="claim"
      ?`Not claimed: ${namedList(held.map(h=>`${h.path} (claimed by ${h.claimant})`),held.length)}. Take over on a page's row claims it from them.`
      :`Not unclaimed: ${namedList(held.map(h=>`${h.path} (claimed by ${h.claimant})`),held.length)} ${held.length===1?"is":"are"} not yours.`);
    if(what!=="takeover")done.forEach(p=>B.picks.delete(p));
    await pollNow();tell2("board");return {seq,held};});}
// a write that touches pages other than the one open (all of them when none is open) asks
// first only when one of those pages is claimed, or said Done, by someone other than the writer -- the question names
// each such page and why; unclaimed pages and the writer's own have nothing to protect. touchWords: that sentence
// (without its question), or "" when there is nothing to ask; verb: what the change does to the pages ("marks")
function touchWords(paths,open,verb){const me=who();verb=verb||"marks";
  const others=[...new Set((paths||[]).filter(p=>typeof p==="string"&&p&&p!==open))];
  const theirC=p=>{const c=claimOf(p);return c&&c.by!==me?c:null;},theirD=p=>{const d=doneOf(p);return d&&d.by!==me?d:null;};
  const named=others.filter(p=>theirC(p)||theirD(p));
  if(!named.length)return "";
  const listed=named.map(p=>`${p} (${[theirC(p)?`claimed by ${theirC(p).by}`:"",theirD(p)?`Done by ${theirD(p).by}`:""].filter(Boolean).join(", ")})`);
  const theirs=named.filter(p=>theirC(p)),who2=[...new Set(theirs.map(p=>theirC(p).by))];
  const n=others.length===1?"1 page":others.length+" pages";
  return (open?`This change also ${verb} ${n} other than the one open`:`This change ${verb} ${n}`)
    +(named.length===others.length?": ":", among them ")+`${namedList(listed,listed.length)}.`
    +(who2.length?` ${who2.join(", ")} ${who2.length===1?"has":"have"} claimed `
      +`${theirs.length===1?"it":theirs.length===others.length?"them":theirs.length+" of them"} and ${who2.length===1?"is":"are"} told.`:"");}
// true: go on; false: nothing is written
function touchOk(paths,open){const s=touchWords(paths,open);return !s||!!G.confirm(s+" Apply it?");}
// the open page's notice (spec decision 7, the page view's half): claimed, or said Done, by someone other than the
// reader. An element (a glyph hidden from a screen reader, then words; names as text), or null: nothing to say
function notice(path){if(typeof path!=="string"||!path)return null;const me=who(),c=claimOf(path),d=doneOf(path),box=el("div","tbnotice");
  if(c&&c.by!==me)box.appendChild(chip("tbclaim","⚑",`${c.by} has claimed this page`,
    `${c.by} has claimed this page${hhmm(c.at)?` (${hhmm(c.at)})`:""}. A claim is a sign, not a lock: you may still mark it, and ${c.by} is told.`));
  if(d&&d.by!==me)box.appendChild(chip("tbdone","✓",`Done by ${d.by}${hhmm(d.at)?` ${hhmm(d.at)}`:""}`,
    `${d.by} said they have reviewed this page${hhmm(d.at)?` (${hhmm(d.at)})`:""}. Done is a person's statement, not every issue resolved.`));
  return box.children.length?box:null;}

// ---------- start ----------
// opts: {seq (TEAM_SEQ), seed (MARKS_SEED), page (the path of the page shown, or null), pending (marks saved before
// this file arrived), timers (false: none, for tests), board(why) (the page's redraw when the board, its filter or its
// picks change)}
function init(opts){opts=opts||{};
  S.seen=S.polled=Number.isInteger(opts.seq)?opts.seq:0;
  S.last=opts.seed||null;S.want=undefined;S.hist=[];S.twin=0;S.stuck=null;
  if(typeof opts.page==="function")S.page=opts.page;
  if(typeof opts.board==="function")B.on=opts.board;}
function start(opts){if(S.started)return;S.started=true;init(opts);opts=opts||{};wrap();
  if(!who())ask();
  if(opts.pending)sync(opts.pending);
  beat(false);poll();
  if(opts.timers!==false){S.timers.push(G.setInterval(()=>beat(false),HEARTBEAT_MS),G.setInterval(poll,POLL_MS));
    if(G.addEventListener)G.addEventListener("pagehide",()=>{beat(true);});}}

G.TEAM={who,ask,sync,undo,start,init,poll,beat,prep,seal,renew,release,note,
  seen:()=>S.seen,diff,rowKeys,keepOnly,canon,sha256,START_FIRST,
  cell,paint,shows,board,touchOk,touchWords,notice,filter:()=>B.filter,filterWords,picks:()=>[...B.picks]};
})(typeof window!=="undefined"?window:globalThis);
