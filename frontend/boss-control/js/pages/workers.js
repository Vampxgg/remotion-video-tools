import {el,button,pill,time,short,toast} from '../components/ui.js';
import {post,api} from '../api.js';
import {state} from '../state.js';

const labels={
  requesting:'发送命令',preparing:'准备保存',maintenance:'全局维护', paused:'已暂停', source_cooldown:'来源保护中', browser_unavailable:'浏览器不可用',
  proxy_unavailable:'代理不可用', binding_inconsistent:'绑定异常', recovering:'恢复中', switching:'切换中',
  unverified:'待验证', login_required:'需登录', account_restricted:'账号受限', busy:'采集中', cooldown:'冷却中',
  unknown:'未知', healthy:'业务已确认', candidate:'验证通过，待业务确认', online:'在线', offline:'离线',
  starting:'启动中', error:'异常', idle:'空闲', collecting:'采集中', verifying:'验证中', draining:'等待收尾',
  matched:'一致', drifted:'绑定偏差', inconsistent:'绑定异常', leased:'使用中', available:'可用',
  disabled:'已禁用', unhealthy:'网络异常', waiting_idle:'等待空闲', waiting_timeout:'等待超时',
  restarting:'重启浏览器', queued:'排队中', checking_exit:'检测出口', committing:'保存中',
  succeeded:'已完成', failed:'失败', interrupted:'中断', cancelled:'已取消', rolled_back:'已回滚', committed:'已切换',
  checking:'验证中', unknown_execution:'等待底层执行结束', attention:'待恢复', rolling_back:'正在回滚'
};
const name=v=>labels[v]||v||'未知';
const text=(tag,cls,value)=>el(tag,{class:cls},value);
const div=(cls,...children)=>el('div',{class:cls},...children);
const metric=(k,v)=>div('wc-stat',text('span','',k),text('strong','',v));
const field=(k,v)=>div('wc-field',text('span','wc-key',k),el('strong',{},v??'—'));
const workerPath=id=>'/workers/'+encodeURIComponent(id);
const stamp=v=>v?time(v):'—';
const nodeName=id=>{
  const n=state.proxies.nodes.find(p=>p.id===id);
  return n?n.name+' · '+n.port:id||'—';
};
const cooling=(until,seconds)=>until?stamp(until)+' 截止':seconds===0?'无':'—';
const openDetails=new Set(), ops=new Map();
let filter='全部';

function action(title,fn,disabled=false,style=''){
  const b=button(title,fn,style);
  b.disabled=disabled;
  return b;
}
export function pending(){
  for(const o of state.workers.active||[])ops.set(o.worker_id,o);
  return [...ops.values()].filter(o=>['running','waiting'].includes(o.status));
}
export async function poll(ctx){
  await Promise.all(pending().map(async o=>{
    const next=await api('/operations/'+o.id);
    if(ops.get(o.worker_id)?.id!==o.id)return;
    ops.set(o.worker_id,next);
    if(!['running','waiting'].includes(next.status)){
      toast(o.worker_id+' · '+(next.result?.message||name(next.status)));
      await ctx.refresh();
    }
  }));
}
async function queue(ctx,id,path,payload){
  const result=await post(path,{...payload,idempotency_key:crypto.randomUUID()});
  ops.set(id,{id:result.operation_id,worker_id:id,status:'running',phase:'queued'});
  ctx.render();
  await ctx.refresh();
}
function dialog(title){
  const d=el('dialog',{class:'wc-dialog','aria-label':title});
  d.append(div('wc-head',el('h2',{},title),button('关闭',()=>d.close())));
  document.body.append(d);
  d.addEventListener('close',()=>d.remove());
  return d;
}
async function binding(ctx,id,save,target){
  const revision=state.workers.revision;
  const d=dialog(id+(save?' · 保存为期望配置':' · 切换运行代理'));
  const preview=div('wc-preview'), error=div('wc-error');
  const root=save?'/workers/bindings':workerPath(id)+'/switch';
  let seq=0;
  async function inspect(proxy){
    const token=++seq;
    const body={expected_version:revision,...(save?{worker_id:id}:{action:'switch',proxy_id:proxy})};
    error.textContent='';preview.textContent='正在检查…';
    try{
      const data=await post(root+'/preview',body);
      if(token!==seq)return;
      const submit=action(save?'确认保存':'等待空闲后切换',async()=>{
        try{
          await queue(ctx,id,root+(save?'/commit':''),{...body,preview_token:data.preview_token});
          d.close();
        }catch(e){error.textContent=e.message;}
      },false,'primary');
      preview.replaceChildren(
        text('p','',save?'以下期望绑定将一起保存，运行中的浏览器和租约保持不变。':'只重启 '+id+' 的浏览器，完成后按账号状态验证。期望配置保持不变。'),
        ...data.changes.map(c=>field(c.worker_id,nodeName(save?c.expected:c.before)+' → '+nodeName(c.after))),
        ...(data.warning?[div('notice',data.warning)]:[]),submit);
    }catch(e){if(token===seq){preview.replaceChildren();error.textContent=e.message;}}
  }
  if(!save&&!target){
    const search=el('input',{type:'search',placeholder:'搜索地区、节点名、端口或 IP','aria-label':'搜索代理'});
    const only=el('input',{type:'checkbox',checked:true});
    const list=div('wc-list');
    let selected=null;
    function update(){
      const options=[];
      for(const n of state.proxies.nodes){
        const p=state.workers.runtime?.proxy_states?.[n.id];
        const reason=!n.enabled?'已禁用':!p?'未知':p.reserved_by?'预留 · '+p.reserved_by:
          p.lease_worker_id?'占用 · '+p.lease_worker_id:p.state==='cooldown'?'冷却至 '+stamp(p.cooldown_until):
          p.state!=='available'?name(p.state):!p.health_checked?'请先检测':'';
        if((only.checked&&reason)||![n.name,n.id,n.port,p?.egress_ip].join(' ').toLowerCase().includes(search.value.trim().toLowerCase()))continue;
        const b=action(nodeName(n.id),()=>{selected=n.id;update();return inspect(n.id);},!!reason,selected===n.id?'selected':'');
        b.append(text('small','',reason||p?.egress_ip||'可用'));
        options.push(b);
      }
      list.replaceChildren(...(options.length?options:[div('empty','没有符合条件的代理')]));
    }
    only.onchange=search.oninput=()=>{seq++;selected=null;preview.replaceChildren();error.textContent='';update();};
    d.append(div('toolbar',search,el('label',{},only,'仅显示可用')),list);
    update();
  }
  d.append(preview,error); d.showModal();
  if(save||target)await inspect(target);
}
function card(ctx,w,actual,disabled){
  const id=w.worker_id,x=actual||{},op=ops.get(id);
  const working=op&&['running','waiting'].includes(op.status);
  const locked=disabled||!actual||working;
  const run=(a)=>queue(ctx,id,workerPath(id)+'/actions',{action:a,expected_version:state.workers.revision});
  const verify=x.execution==='verifying';
  const cannotVerify=(x.blockers||[]).some(r=>!['login_required','account_restricted','paused','unverified'].includes(r));
  const reasons=(x.blockers||[]).filter(r=>r!=='unverified'||x.account_state==='unknown').map(name);
  const phase=x.switch?.phase||op?.phase;
  const last=x.last_verification;
  const old=last&&(last.instance_id!==x.instance_id||last.proxy_id!==x.proxy_id);
  const exit=x.browser_exit;
  const checks=x.node_check;
  const current=state.workers.runtime?.proxy_states?.[x.proxy_id];
  const expected=state.workers.runtime?.proxy_states?.[w.proxy_id];
  const drift=x.binding_state==='drifted';
  const details=el('details',{open:openDetails.has(id)?'':null},el('summary',{},'运行详情'),
    field('Profile',x.profile_id),field('调试地址',x.browser_host_port),
    field('Chrome PID',x.chrome_pid),field('浏览器观测',stamp(x.browser_observed_at)),
    field('当前代理 ID',x.proxy_id),field('期望代理 ID',w.proxy_id),
    field('验证编号',last?.operation_id),field('最近错误',x.last_recovery_error||x.verification?.error),
    ...(state.workers.runtime?.lease_events||[]).filter(e=>e.worker_id===id).slice(-4).reverse().map(e=>
      field(stamp(e.time),name(e.outcome)+' · '+nodeName(e.old)+' → '+nodeName(e.target))));
  details.ontoggle=()=>{if(details.isConnected){if(details.open)openDetails.add(id);else openDetails.delete(id);}};
  const more=el('details',{open:openDetails.has(id+'-more')?'':null},el('summary',{},'更多操作'),
    div('wc-actions',action('检查出口',()=>run('check_exit'),locked),
      action('重启浏览器',()=>{if(confirm('等待 '+id+' 空闲后重启其浏览器？'))return run('restart');},locked),
      action('回到期望代理',()=>binding(ctx,id,false,w.proxy_id),locked||!drift||expected?.state!=='available'||!!expected?.reserved_by)));
  more.ontoggle=()=>{if(more.isConnected){if(more.open)openDetails.add(id+'-more');else openDetails.delete(id+'-more');}};
  return el('article',{class:'wc-card'},
    div('wc-head',div('wc-title',el('h2',{},id),pill(!actual?'未知':x.can_accept?'可接单':'不可接单',!actual?'':x.can_accept?'good':'warn')),
      action(verify?'验证中':'验证账号',()=>run('verify'),locked||verify||cannotVerify,'primary')),
    div('wc-reason',reasons.length?reasons.join(' · '):actual?'当前可领取采集任务':'暂无运行快照'),
    div('wc-pairs',field('浏览器',name(x.browser_state)+(x.browser_host_port?' · '+x.browser_host_port.split(':').pop():'')),
      field('当前任务',name(x.execution)+(actual?' · '+x.in_flight+' 个':'')),
      field('账号',x.account_state==='unknown'?'待验证':name(x.account_state)),
      field('节点冷却',cooling(x.cooldown_until,x.cooldown_remaining_seconds))),
    div('wc-bindings',
      field('实际代理',nodeName(x.proxy_id)),field('期望代理',nodeName(w.proxy_id)),
      div('wc-flags',pill(name(x.proxy_state),current?.state==='leased'?'good':''),pill(name(x.binding_state),drift?'warn':''),
        expected?.lease_worker_id&&expected.lease_worker_id!==id?text('small','','期望节点由 '+expected.lease_worker_id+' 使用'):null,
        expected?.cooldown_until?text('small','','期望节点冷却至 '+stamp(expected.cooldown_until)):null)),
    div('wc-evidence',field('代理冷却',cooling(x.proxy_cooldown_until,current?.cooldown_remaining_seconds)),
      field('节点检测',checks?.egress_ip?checks.egress_ip+' · '+stamp(checks.checked_at):'未检测'),
      field('浏览器出口',exit?(Date.now()/1000-exit.checked_at>900?'历史 · ':'')+exit.ip+' · '+stamp(exit.checked_at):'未检测'),
      field('上次验证',last?.checked_at?stamp(last.checked_at)+' · '+(old?'历史 · '+(last.state==='candidate'?'验证通过':name(last.state)):name(last.state)):'—'),
      field('采集成功',stamp(x.verification?.last_success_at))),
    op?div('wc-result',text('span','',short(op.id)+' · '+(working?name(phase):op.result?.message||name(op.status))),
      working&&['queued','waiting_idle','waiting_timeout'].includes(op.phase)?button('取消',()=>post('/operations/'+op.id+'/cancel')):null,
      op.status==='waiting'?button('继续',()=>post('/operations/'+op.id+'/continue')):null):null,
    div('wc-actions',action(x.paused?'恢复接单':'暂停接单',()=>run(x.paused?'resume':'pause'),locked),
      action('切换代理',()=>binding(ctx,id,false),locked),
      action('保存当前绑定',()=>binding(ctx,id,true),locked||!drift)),
    div('wc-fold',details,more));
}
export function render(ctx){
  pending();
  const {runtime:r,expected,error,revision}=state.workers;
  const list=expected.map(w=>[w,r?.workers?.[w.worker_id]]);
  const count=fn=>r?list.filter(([,x])=>x&&fn(x)).length:'—';
  const cap=r?.capacity;
  const disabled=!!error||!state.overview.database||r?.maintenance||r?.revision!==revision||state.proxies.revision!==revision||r?.control_version!==2;
  const filters={'全部':()=>true,'可接单':x=>x?.can_accept,'异常':x=>!x||(!x.can_accept&&x.unavailable_reason!=='busy')||x.binding_state==='inconsistent','暂停':x=>x?.paused,'绑定偏差':x=>x?.binding_state==='drifted'};
  const shown=list.filter(([,x])=>filters[filter](x));
  return div('wc',
    div('wc-strip',metric('Worker 总数',cap?.total??'—'),metric('可接单',cap?cap.dispatchable+' / '+cap.total:'—'),
      metric('采集中',cap?.busy??'—'),metric('待验证',count(x=>x.account_state==='unknown')),
      metric('需人工处理',count(x=>['login_required','account_restricted'].includes(x.account_state)))),
    r?.source_cooldown?.active?div('notice','来源保护至 '+stamp(r.source_cooldown.blocked_until)):null,
    error||disabled?div('notice',error||(r?.maintenance?'本机服务正在维护':'正在等待一致的运行版本，操作已暂停')):
      cap?.dispatchable===0?div('notice',el('strong',{},'当前没有可接单 Worker'),div('',list.map(([w,x])=>w.worker_id+' · '+name(x?.unavailable_reason)).join('　 /　 '))):null,
    div('wc-tools',div('wc-tabs',...Object.keys(filters).map(k=>action(k,()=>{filter=k;ctx.render();},false,filter===k?'active':''))),
      div('wc-title',text('small','',r?'本机在线 · '+stamp(r.time):'未连接'),button('刷新',ctx.refresh))),
    shown.length?div('wc-grid',...shown.map(([w,x])=>card(ctx,w,x,disabled))):div('empty','没有符合条件的 Worker'));
}
