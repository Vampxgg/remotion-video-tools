"use strict";
const $ = id => document.getElementById(id);
const buttons = [...document.querySelectorAll("[data-act]")];
const labels = {
  paused:"已暂停", checking:"验证中", unverified:"待验证", healthy:"正常", candidate:"验证通过",
  failed:"验证失败", login_required:"需要登录", account_restricted:"账号受限", busy:"采集中",
  security_verification:"等待人工安全验证",
  recovering:"恢复中", maintenance:"维护中", matched:"原标签匹配", missing:"原空间丢失", present:"空间匹配",
  user:"归属变化", conflict:"绑定冲突", handoff:"等待本人操作", replaced:"标签变化", login:"等待登录",
  blocked:"访问受限", off_site:"已离开 BOSS", unknown:"无法确认", ok:"页面已核验", archived:"已归档",
  minimized:"专属窗口", dedicated:"独立桌面", placed:"独立桌面已绑定"
};
const stages = {check:"操作检查",inspect:"绑定检查",open:"创建采集页",archive:"归档绑定",login:"登录交接",
  review:"人工核查",start:"服务启动",verify:"节点验证",drain:"等待排空",resume:"登录检查",bind:"窗口检查",result:"操作结果"};
const prompts = {
  launch:"打开本机安装的 ego lite 浏览器。浏览器就绪后请检查绑定。",
  open:"创建专属 Space，在 p1 打开 BOSS 首页。请只在页面显示的专属空间操作。",
  rebuild:"管理台会等待受管服务排空并退出。复核丢失后，归档原 Space 与窗口绑定，创建新专属页供你登录。其他空间将保留。",
  login:"如有受管服务，将先排空并停止。仅交接原专属 p1 页面，请在对应 Space 完成登录。",
  review:"旧暂停记录没有具体原因。仅当你已人工排查并解决导致暂停的问题，才可确认。旧标记将在登录及窗口核验成功后归档。此操作不会启动服务。",
  finish:"请确认已在指定 p1 登录，且仅保留专属采集窗口。管理台会检查登录、绑定窗口、启动并验证 2936。若上游允许，可能立即开始采集。",
  start:"从当前项目启动 2936。上游可能自动验证并派单。",
  stop:"停止接收新任务，等待已有操作结束后正常退出。超时会停止维护，不会强制结束进程。",
  restart:"等待当前任务结束后，重启 2936 并重新加载配置。上游可能自动验证并派单。",
  verify:"核验 boss-ocr-1 的窗口、登录和页面状态。验证通过后，若上游允许，可能立即收到任务。"
};
const clock = t => t ? new Date(t*1000).toLocaleTimeString("zh-CN",{hour12:false}) : "—";
const date = t => t ? new Date(t*1000).toLocaleString("zh-CN",{hour12:false}) : "";
const label = key => labels[key] || key || "—";
const text = (id,v) => { $(id).textContent=v; };
const pill = (id,v,tone="") => { text(id,v); $(id).className="pill "+tone; };
let snapshot, running=false, pending=null, requestId=0, lastNotice=null;
function notice(message,tone) {
  $("notice").hidden=!message;
  text("notice",message || "");
  $("notice").className=tone;
}
function historyRows() {
  const rows = snapshot.events.filter(e=>!$("errors").checked || ["error","blocked","unknown","missing","off_site","conflict","replaced"].includes(e.code));
  const body=$("events");
  body.replaceChildren();
  if (!rows.length) {
    const empty=document.createElement("p");
    empty.className="empty";
    empty.textContent=$("errors").checked?"没有符合条件的异常记录。":"暂无管理操作。检查绑定、登录交接和验证结果将在这里显示。";
    body.append(empty);
  }
  for (const e of rows) {
    const row=document.createElement("div");
    row.className="event"+(e.code==="error"?" error":"");
    for (const [tag,value] of [["time",date(e.time)],["b",stages[e.stage]||e.stage],["span",e.message],["div",e.id]]) {
      const item=document.createElement(tag);
      item.textContent=value;
      if(tag==="div") item.className="mono";
      row.append(item);
    }
    body.append(row);
  }
}
function render(s) {
  snapshot=s;
  const online=s.service==="boss_ocr", offline=s.service==="offline", external=online&&!s.owned;
  const w=s.worker, b=s.binding, d=s.desktop, i=s.inspection, flow=s.flow;
  const bound=b.id!=null, lost=i?.status==="missing";
  const handoff=i?.status==="handoff"||(!i&&flow.space===b.id&&["login","handoff"].includes(flow.state));
  const restricted=s.pause==="account_restricted"||w.state==="account_restricted";
  const challenge=s.pause==="security_verification"||w.state==="security_verification";
  const lock=s.stopped || restricted || (!online&&!offline);
  const detail=w.state==="checking"?null:w.pause_detail||s.detail;
  const state=w.unavailable_reason||w.state||s.pause;
  const current=s.active;
  const count=Object.keys(s.windows).length;
  const window=s.windows[d.handle];
  const busy=running||!!current;
  const ready=online&&w.can_accept;
  text("stamp",clock(s.time)+" 更新");
  pill("state",ready?"可接单":state?label(state):offline?"服务离线":"状态未知",ready?"good":state==="account_restricted"?"bad":"warn");
  text("reason",detail?.message||(
    w.state==="checking"?"正在核验原页面、登录状态和采集窗口。":
    ready?"本机已就绪，实际派单由 data_server 决定。":
    restricted?"请本人核查账号限制。":state==="login_required"?"需要在原专属页面重新登录。":
    !online?"启动本机 OCR 服务后可获取节点状态。":state==="busy"?"节点正在处理任务。":"请检查采集页、窗口和验证结果。"));
  text("diagnostic",[date(detail?.occurred_at),detail?.failure_stage,detail?.operation_id].filter(Boolean).join(" · "));
  text("capacity",online?(ready?"1 / 1":"0 / 1"):"—");
  text("tasks",w.in_flight??"—");
  text("interval",s.interval!=null?s.interval+" 秒":"—");
  pill("online",online?"在线":offline?"离线":"响应异常",online?"good":offline?"":"bad");
  text("owner",s.owned?"管理台启动":external?"外部启动":"—");
  text("busy",current?.message || (s.drained==null?"—":s.drained?"空闲":"执行中"));
  text("serviceNote",external?"此实例由外部启动。首次切换时，请等待任务结束，在原终端按 Ctrl+C 停止 2936，保留 ego 窗口。":
    s.owned?"停止或重启将先等待当前任务结束。":"使用当前项目的 Python 环境启动，仅管理本机受管实例。");
  text("space",bound?"Space "+b.id+" · p1":b.exists?"创建尚未完成":"尚未绑定");
  text("name",b.name||"");
  pill("match",i?label(i.status):bound?"待检查":"未绑定",i?(["matched","present"].includes(i.status)?"good":"warn"):"");
  const other=i?.other_ids?.length?" · 其他空间 "+i.other_ids.join("、"):"";
  text("inspection",i?clock(i.time)+" 检查"+other+(i.on_boss===false?" · 原标签已离开 BOSS":""):
    bound?"这是本地保存的绑定。点击「检查绑定」核对浏览器中的实际状态。":"创建后会显示专属 Space 编号和名称。");
  text("windows",count+" 个窗口"+(d.handle?(window?(window.active?" · 位于前台":window.minimized?" · 已最小化":" · 未最小化"):" · 原窗口已丢失"):""));
  text("mode",d.handle?label(d.mode)+" · "+d.handle:"待绑定");
  text("login",ready?"已通过节点核验":challenge?"安全验证 · 原标签 "+(detail?.challenge_page||"p1"):handoff?"请在该页完成登录":
    lost?"需要重建":w.state==="login_required"?"需重新登录":
    flow.state&&flow.space===b.id?label(flow.state)+" · "+clock(flow.time):"尚未核对");
  text("verification",w.verification?.state?label(w.verification.state)+(w.verification.checked_at?" · "+clock(w.verification.checked_at):""):"—");
  text("next",current?.message || (
    s.stopped?"检测到 STOP，保留人工停采状态。":restricted?"存在账号访问限制，请先人工处理。":
    w.state==="checking"?"正在验证 Worker，请保留原窗口。":
    challenge?(offline?"请启动 2936，等待原页面交还。":
      "在原页完成人工安全验证，回到已登录页面后点击「交还给 Agent」。Worker 验证通过后，请到上游申请业务恢复。"):
    lock?"2936 响应异常，已停止维护。":!count?"请先打开 ego，再核对绑定。":
    external&&lost?"原 Space 已丢失。请在运行 2936 的原终端按 Ctrl+C，保留 ego。服务离线后重新检查绑定，即可重建。":
    external?"可先检查绑定。修改登录或绑定前，请先在原终端停服。":
    !bound?"请创建专属采集页，管理台将显示登录位置。":
    lost?"原 Space 已确认丢失。重建将归档原绑定并保留其他空间。":
    s.legacy&&!s.reviewed?"旧记录未注明暂停原因。请检查绑定并人工排查，确认问题解决后再归档旧暂停。":
    ready?"当前节点可以接单。正常采集期间无需重新绑定。":
    handoff||flow.state==="login"?"请在上方指定的 Space 登录，登录后可以前台观看或最小化。":
    !i?"先核对专属 Space。仅登录过期时，使用原页重新登录。":
    ["user","conflict","replaced"].includes(i.status)?"绑定身份有变化，请人工核对。":
    d.mode==="dedicated"?"请切回工作桌面，再验证原采集窗口。":"登录完成后，请仅保留一个专属 ego 窗口，可直接观看采集。"));
  const visible={
    launch:!count, open:!bound, rebuild:lost,login:bound&&!lost&&!handoff&&!ready,
    finish:bound&&!lost&&!ready, review:bound&&s.legacy&&!s.reviewed&&!lost, start:!online, stop:online,restart:online,verify:online,inspect:true
  };
  const allowed={
    inspect:bound&&count>0&&(!online||s.drained), launch:!online||s.drained,
    open:offline&&count>0, rebuild:!external&&lost,
    login:!external&&count>0,finish:!external&&(!s.legacy||s.reviewed)&&count>0,
    review:offline&&!lost, start:offline&&bound&&d.handle&&(!s.pause||challenge),
    stop:s.owned,restart:s.owned,verify:s.drained&&!s.pause&&bound&&d.handle
  };
  for(const btn of buttons){
    const a=btn.dataset.act;
    btn.hidden=!visible[a];
    btn.disabled=busy||!allowed[a]||(lock&&a!=="inspect"&&a!=="stop")||
      (challenge&&!["inspect","stop","start","restart"].includes(a));
  }
  $("warning").hidden=ready||lock||challenge;
  if(current) notice(current.message||"正在处理…","warn");
  else notice(lastNotice?.message,lastNotice?.tone);
  historyRows();
}
async function refresh() {
  const id=++requestId;
  try{
    const res=await fetch("/api/status");
    if(!res.ok) throw Error();
    const s=await res.json();
    if(id===requestId) render(s);
  } catch {
    if(id!==requestId) return;
    text("stamp","连接中断");
    buttons.forEach(b=>b.disabled=true);
    notice("无法读取管理服务，以下为上次状态，请检查 2937。","bad");
  }
}
async function execute(command) {
  running=true;
  lastNotice=null;
  buttons.forEach(b=>b.disabled=true);
  notice("正在执行，请稍候…","warn");
  try{
    const response=await fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json","X-OCR-Control":"1"},body:JSON.stringify(command)});
    const data=await response.json();
    lastNotice={message:data.message||data.detail||"未收到操作结果",tone:!response.ok?"bad":["missing","blocked","unknown","off_site","user","conflict","replaced","login"].includes(data.status)?"warn":"good"};
  }catch{
    lastNotice={message:"连接中断，操作可能仍在执行。请刷新并查看操作记录。",tone:"bad"};
  }finally{
    running=false;
    await refresh();
  }
}
for(const btn of buttons) btn.onclick=()=>{
  const a=btn.dataset.act;
  pending={action:a,revision:snapshot.revision,confirm:true};
  if(a==="inspect"){execute(pending);return;}
  text("confirmTitle",btn.textContent);
  const b=snapshot.binding, other=snapshot.inspection?.other_ids;
  const info=b.id!=null?"\n\nSpace "+b.id+" · "+b.name+" · p1":"";
  text("confirmText",prompts[a]+info+(a==="rebuild"&&other?.length?"\n保留的空间编号 "+other.join("、"):""));
  const choose=a==="finish"&&snapshot.flow.mode==="dedicated"&&!snapshot.desktop.handle;
  $("windowChoice").hidden=!choose;
  $("hwnd").replaceChildren(new Option("请选择",""),...Object.keys(snapshot.windows).map(h=>new Option(h,h)));
  $("accept").disabled=choose;
  $("hwnd").onchange=()=>{$("accept").disabled=!$("hwnd").value;};
  text("accept",a==="review"?"已人工排查，问题已解决":"确认"+btn.textContent);
  $("dialog").showModal();
};
$("accept").onclick=()=>{
  if(!$("windowChoice").hidden) pending.hwnd=Number($("hwnd").value);
  $("dialog").close();
  execute(pending);
};
$("cancel").onclick=()=>$("dialog").close();
$("refresh").onclick=refresh;
$("errors").onchange=historyRows;
refresh();
setInterval(refresh,5000);
