import {el,panel,button,status,short,time} from '../components/ui.js';
import {paginatedTable} from '../components/pagination.js';
import {state} from '../state.js';
import {api,post} from '../api.js';
const filters={worker_id:'',action:'',status:''};
export function query(){return '?'+new URLSearchParams(Object.entries(filters).filter(([,v])=>v));}
export function render(ctx){
 const select=(k,title,options)=>el('select',{'aria-label':title,onchange:e=>{filters[k]=e.target.value;ctx.refresh();}},
  ...Object.entries({'':title,...options}).map(([value,label])=>el('option',{value,selected:filters[k]===value?'':null},label)));
 return el('div',{},panel('后台操作',el('div',{class:'toolbar'},
 select('worker_id','全部 Worker',Object.fromEntries(state.proxies.workers.map(w=>[w.worker_id,w.worker_id]))),
 select('action','全部动作',{pause:'暂停',resume:'恢复',verify:'验证',switch:'切换',bindings:'保存绑定',restart:'重启',check_exit:'检测出口'}),
 select('status','全部状态',{running:'执行中',waiting:'等待',attention:'待恢复',succeeded:'成功',failed:'失败',cancelled:'取消',interrupted:'中断',recovered:'已恢复'})),paginatedTable({key:'history-operations',label:'后台操作',headers:['操作','状态','阶段 / 结果','时间','操作'],items:state.history.operations,row:o=>[el('div',{},[o.worker_id,o.action||o.kind,short(o.id)].filter(Boolean).join(' · '),el('small',{},[o.before,o.target].filter(Boolean).join(' → ')),o.result?.verification_id?el('small',{},'验证 '+short(o.result.verification_id)):null),status(o.status),el('div',{},o.phase,el('small',{},o.result?.message||`${o.result?.completed??''} / ${o.result?.total??''}`)),time(o.updated_at),el('div',{class:'row-actions'},['queued','checking','waiting_idle','waiting_timeout'].includes(o.phase)&&['running','waiting'].includes(o.status)?button('取消',async()=>{await post(`/operations/${o.id}/cancel`);await ctx.refresh();}):null,o.status==='waiting'?button('继续等待',async()=>{await post(`/operations/${o.id}/continue`);await ctx.refresh();}):null,o.status==='attention'?button('重试恢复',async()=>{await post('/recover');await ctx.refresh();}):null)]})),
 panel('配置版本',paginatedTable({key:'history-revisions',label:'配置版本',headers:['版本','节点数','创建时间','操作'],items:state.history.revisions,row:r=>[short(r.id)+(r.id===state.overview.active_revision?' · 当前':''),r.count,time(r.created_at),button('预览此版本',async()=>{const data=await api(`/imports/${r.id}`);const enabled=new Set(data.nodes.filter(n=>n.enabled).map(n=>n.id));state.candidate={...data,expected_version:state.proxies.revision,preview:{affected_workers:data.workers.filter(w=>!enabled.has(w.proxy_id)).map(w=>w.worker_id)}};ctx.navigate('imports');})]})),
 panel('导入记录',paginatedTable({key:'history-imports',label:'导入记录',headers:['文件','候选版本','新增 / 删除'],items:state.history.imports,row:i=>[i.filename,short(i.revision_id),`${i.preview.added?.length||0} / ${i.preview.removed?.length||0}`]})),panel('事件',paginatedTable({key:'history-events',label:'事件',headers:['时间','事件'],items:state.history.events,row:e=>[time(e.created_at),e.message]})));
}
