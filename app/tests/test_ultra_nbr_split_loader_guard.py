"""Guard tests (NBR): a stale, slow or failed lazy bundle never loses a scan, typed text or the page."""
import json
import os
import re
import shutil
import subprocess
import sys

ULTRA = os.path.join(os.path.dirname(__file__), "..", "..", "ultra")
sys.path.insert(0, ULTRA)
try:
    import live_stream_site as L
finally:
    sys.path.pop(0)

SNAP = {
    "seq": 1, "_ver": 1, "mode": "report", "status": "done", "done": True, "scan_enabled": True, "chat_enabled": True,
    "report": {"total": 0, "likely": 0, "possible": 0, "pages": 0, "direct_media": 0, "domains": [], "aliases": [],
               "phase": "done", "cse_sites": [], "top_leaks": [], "google_total": 0, "handle": "janedoee", "quote": 0},
    "by_domain": {}, "recent": [], "scan": {"running": False, "lines": []}, "dm": {},
}
FULL = json.loads(json.dumps(SNAP))
FULL["report"].update(total=1, likely=1, direct_media=1, domains=[{"domain": "site01.example", "n": 1}])
FULL["by_domain"] = {"site01.example": [{"url": "https://site01.example/a.jpg", "kind": "image", "bucket": "LIKELY"}]}

# Fake browser: `net(url)` decides each bundle (200 / 410 / 0 = connection error); a 200 script really runs.
HARNESS = r"""
const vm=require('vm'),P=JSON.parse(require('fs').readFileSync(0,'utf8'));
function el(tag){const c=new Set(),ls={};return{tagName:(tag||'div').toUpperCase(),dataset:{},attrs:{},style:{},children:[],childNodes:[],hidden:false,value:'',_t:'',innerHTML:'',disabled:false,
 get className(){return[...c].join(' ')},set className(v){c.clear();String(v||'').split(/\s+/).filter(Boolean).forEach(x=>c.add(x))},
 setAttribute(k,v){this.attrs[k]=String(v)},getAttribute(k){return k in this.attrs?this.attrs[k]:null},appendChild(x){this.children.push(x);return x},insertBefore(x){this.children.unshift(x);return x},
 insertAdjacentHTML(){},removeChild(){},remove(){},closest(){return null},focus(){},select(){},setSelectionRange(){},scrollIntoView(){},
 addEventListener(t,f){(ls[t]=ls[t]||[]).push(f)},fire(t,e){(ls[t]||[]).forEach(f=>f(e||{}))},has(t){return!!ls[t]},
 classList:{add(...a){a.forEach(x=>c.add(x))},remove(...a){a.forEach(x=>c.delete(x))},contains(x){return c.has(x)},toggle(x,f){f=f===undefined?!c.has(x):f;f?c.add(x):c.delete(x)}},
 querySelector(){return null},querySelectorAll(){return[]},get textContent(){return this._t},set textContent(v){this._t=String(v)},get childElementCount(){return this.children.length}}}
global.page=function(path,entry,umap,snap,net,store){
 const ids={},log=[],posts=[],timers=[];if(snap){ids.__init=el('script');ids.__init.textContent=JSON.stringify(snap)}
 const ctx={URL,URLSearchParams,Set,Map,Math,Date,JSON,Object,Array,String,Number,RegExp,Error,Promise,TextDecoder,encodeURIComponent,decodeURIComponent,console,CSS:{escape:s=>s},
  performance:{now:()=>0},requestAnimationFrame:()=>0,clearTimeout(){},setInterval:()=>0,clearInterval(){},addEventListener(){},sessionStorage:store||{},navigator:{clipboard:{writeText:t=>{log.push('copy');return Promise.resolve()}}},
  setTimeout:(f,ms)=>{timers.push([ms||0,f]);return timers.length},
  fetch:(u,o)=>{if(o&&o.method==='POST'){posts.push(u);return Promise.resolve({ok:true,status:200,json:()=>Promise.resolve({ok:true,slug:'newScan0001',share:'/s/newScan0001'})})}
   const st=u.startsWith('/static/')?net(u):200;return st?Promise.resolve({ok:st===200,status:st,json:()=>Promise.resolve([]),text:()=>Promise.resolve('')}):Promise.reject(new Error('net'))},
  EventSource:function(){this.addEventListener=()=>{};this.close=()=>{};this.readyState=1},
  location:{pathname:path,search:'',origin:'http://127.0.0.1',host:'127.0.0.1',reload(){log.push('reload')},set href(v){log.push('open '+v)}},history:{pushState:(a,b,u)=>log.push('push '+u)}};
 const head=el('head');head.appendChild=e=>{const u=e.src||e.href;if(e.rel==='preload')return e;log.push('load '+u.replace('/static/',''));const st=net(u);
  Promise.resolve().then(()=>{if(st===200){if(e.src)vm.runInContext(P.js[u.slice(8).split('.')[0]],ctx);e.onload&&e.onload()}else e.onerror&&e.onerror(new Error('x'))});return e};
 ctx.document={hidden:false,head,body:el('body'),getElementById:i=>ids[i]||(/^__/.test(i)?null:(ids[i]=el('div'))),createElement:el,createDocumentFragment:()=>el('f'),addEventListener(){},querySelectorAll:()=>[],execCommand:()=>true};
 ctx.window=ctx;ctx.__U=umap;vm.createContext(ctx);for(const i of['chatsec','askbar'])ctx.document.getElementById(i).hidden=true;
 vm.runInContext(entry,ctx);
 const flush=async(max)=>{for(let k=0;k<60;k++){await new Promise(r=>setImmediate(r));const d=timers.filter(t=>t[0]<=(max||1000));if(!d.length&&k>5)break;for(const t of d){timers.splice(timers.indexOf(t),1);t[1]()}}};
 return{ids,log,posts,flush,$:i=>ctx.document.getElementById(i),toast:()=>ctx.document.getElementById('toast').textContent}};
global.must=(c,m)=>{if(!c){console.error('FAIL '+m);process.exit(1)}};
const once=(re,code)=>{const seen={};return u=>re.test(u)&&!seen[u]?(seen[u]=1,code||0):200};
const landing=(net,store)=>page('/',P.js.landing,P.ul,null,net,store),report=(snap,net,store)=>page('/s/demoReport01',P.report,P.ur,snap,net,store);
const go=async p=>{await p.flush();p.$('scanhandle').value='janedoee';p.$('scanaliases').value='jdoeex';p.$('scango').onclick();await p.flush()};
(async()=>{BODY})().catch(e=>{console.error(e);process.exit(1)});
"""


def _run(body):
    b = L._build_static_bundles(L.PAGE.encode("utf-8"))
    rep = b["boot_mid"].decode("utf-8")
    payload = {
        "js": {k.split(".", 1)[0]: v["raw"].decode("utf-8") for k, v in b["files"].items() if k.endswith(".js")},
        "report": re.search(r"window\.__U=\{[^;]+\};(.*?)</script>", rep, re.S).group(1),
        "ur": json.loads(re.search(r"window\.__U=(\{[^;]+\});", rep).group(1)),
        "ul": json.loads(re.search(r"window\.__U=(\{[^;]+\})<", b["landing_html"].decode("utf-8")).group(1)),
        "empty": SNAP, "full": FULL,
    }
    node = shutil.which("node")
    assert node, "node required"
    r = subprocess.run([node, "-e", HARNESS.replace("BODY", body)], input=json.dumps(payload), capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr or r.stdout


def test_start_opens_the_scan_when_its_bundles_are_stale_or_dead():
    """The POST already started the scan: open its page, no reload of '/', no second scan."""
    _run("""for(const code of[410,0]){const p=landing(u=>/report_ext|scan/.test(u)?code:200);await go(p);
      must(p.posts.length===1,'posts '+p.posts);must(p.log.includes('open /s/newScan0001'),code+' scan page not opened: '+p.log);
      must(!p.log.includes('reload'),'reloaded / and lost the scan');must(!/Could not start/.test(p.toast()),'said it failed')}""")


def test_one_failed_load_is_retried():
    _run("""const p=landing(once(/report_ext.*js/));await go(p);must(p.log.includes('push /s/newScan0001'),'start: '+p.log);must(p.posts.length===1,'posts');
      const c=report(P.full,once(/chat.*js/));await c.flush();must(!c.$('askbar').hidden&&c.$('askform').has('submit'),'chat dead after one failed load');
      const m=report(P.full,u=>/actions/.test(u)?0:200);await m.flush();m.$('mailbtn').onclick();await m.flush();must(/Could not load/.test(m.toast()),'silent dead button')""")


def test_chat_is_hidden_until_it_works():
    _run("""const c=report(P.full,u=>/chat.*js/.test(u)?0:200);await c.flush();must(c.$('askbar').hidden&&c.$('chatsec').hidden,'dead ask box shown')""")


def test_reload_after_deploy_keeps_typed_text_and_never_loops():
    _run("""const st={},stale=u=>/actions/.test(u)?410:200;const a=report(P.full,stale,st);await a.flush();
      a.$('mailto').value='v@example.invalid';a.$('askinput').value='typed';a.$('mailbtn').onclick();await a.flush();must(a.log.includes('reload'),'no reload');
      const b=report(P.full,stale,st);await b.flush();must(b.$('mailto').value==='v@example.invalid'&&b.$('askinput').value==='typed','typed text lost');
      b.$('mailbtn').onclick();await b.flush();must(!b.log.includes('reload'),'reload loop')""")


def test_empty_finished_report_has_a_working_form():
    _run("""const p=report(P.empty,()=>200);await p.flush();must(p.log.some(x=>/landing_ext.*css/.test(x)),'form unstyled');must(p.$('scango').onclick,'Start is dead');
      await go(p);must(p.posts.length===1,'no scan started')""")


def test_share_copy_runs_inside_the_tap():
    """Safari refuses a copy that waits for a script first."""
    _run("""const p=report(P.full,()=>200);await p.flush();p.$('sharebtn').onclick();must(p.log.includes('copy'),'copy waits for a bundle')""")


def test_landing_entry_files_have_a_retry():
    html = L._build_static_bundles(L.PAGE.encode("utf-8"))["landing_html"].decode("utf-8")
    assert html.index("function _lf(") < html.index("<link rel=stylesheet")
    assert html.count('onerror="_lf(this)"') == 2


def test_minify_css_keeps_math_functions():
    assert L._minify_css("a{width: calc(100% + 0px); margin: 0px}") == "a{width:calc(100% + 0px);margin:0}"
    assert L._minify_css("a{top:calc(env(safe-area-inset-top, 0px) + 10px)}") == "a{top:calc(env(safe-area-inset-top, 0px) + 10px)}"
