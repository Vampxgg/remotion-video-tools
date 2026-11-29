import {el,panel,button,pill,status,time} from '../components/ui.js';
import {state} from '../state.js';
export function render(ctx){
 const runtime=state.workers.runtime;
 return el('div',{},!runtime?el('div',{class:'notice'},'BOSS 服务未运行。以下为期望配置，实际绑定在服务启动后显示。'):null,...state.workers.expected.map(w=>{
 const actual=runtime?.workers?.[w.worker_id],proxy=state.proxies.nodes.find(n=>n.id===actual?.proxy_id);
 const select=el('select',{'aria-label':'切换 '+w.worker_id+' 的代理'},state.proxies.nodes.filter(n=>n.enabled).map(n=>el('option',{value:n.id},n.name+' · '+n.port)));select.value=actual?.proxy_id||w.proxy_id;
 return panel(w.worker_id,el('div',{class:'row'},el('span',{},'状态'),actual?status(actual.state):pill('未运行')),el('div',{class:'row'},'期望绑定',el('code',{},w.proxy_id)),el('div',{class:'row'},'实际绑定',el('code',{},actual?.proxy_id||'—')),
 actual&&actual.proxy_id!==w.proxy_id?el('div',{class:'notice'},'实际绑定与期望配置不同，可能发生过自动故障切换。'):null,
 el('div',{class:'row'},'最近测得出口',el('span',{},proxy?.check?.egress_ip||'未检测',el('small',{},' · '+time(proxy?.check?.checked_at)))),el('div',{class:'row'},'占用 / 冷却',`${actual?.in_flight||0} 个任务 / ${actual?.cooldown_remaining_seconds||0} 秒`),
 el('div',{class:'toolbar'},button('恢复 / 验证登录',()=>ctx.queue(`/workers/${w.worker_id}/actions`,{action:'resume'})),button(actual?.paused?'已暂停':'暂停接单',()=>ctx.queue(`/workers/${w.worker_id}/actions`,{action:'pause'})),select,button('等待空闲后切换',()=>ctx.queue(`/workers/${w.worker_id}/actions`,{action:'switch',proxy_id:select.value,expected_version:state.proxies.revision}),'primary')));
 }));
}
