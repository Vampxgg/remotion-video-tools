import {el,panel,button,status,time} from '../components/ui.js';
import {paginatedTable} from '../components/pagination.js';
import {state} from '../state.js';
import {exportUrl} from '../api.js';
export function render(ctx){return panel('检测记录',el('div',{class:'toolbar'},button('检测全部网络与出口',()=>ctx.queue('/checks',{}),'primary'),button('检测全部 BOSS 首页',()=>ctx.queue('/checks',{target:true})),el('a',{href:exportUrl,download:'boss-proxy-checks.json'},'导出脱敏 JSON')),
 el('p',{class:'muted'},'BOSS 首页检测不使用账号 Cookie，不代表可采集。自动巡检只检查网络与出口。'),paginatedTable({key:'checks',label:'检测记录',pageSize:20,headers:['节点','网络','出口 IP','延迟','BOSS 首页','错误','时间'],items:state.checks,row:r=>[r.node_id,status(r.network),r.egress_ip||'—',r.latency_ms==null?'—':r.latency_ms+' ms',status(r.target),r.error||'—',time(r.checked_at)]}));}
