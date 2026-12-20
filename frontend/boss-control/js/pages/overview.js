import {el,panel,button,pill,status,short,time} from '../components/ui.js';
import {state} from '../state.js';
import {post} from '../api.js';
export function render(ctx){
  const o=state.overview;
  const metrics=[['代理节点',o.total??'—','已接管的节点库存'],['已启用',o.enabled??'—','允许分配的节点'],['网络健康',o.healthy??'—','连续两次检测成功'],['不同出口 IP',o.distinct_ips??'—','基于最近检测结果']];
  return el('div',{},el('div',{class:'grid'},metrics.map(([label,value,note])=>el('div',{class:'metric'},el('div',{class:'metric-label'},label),el('div',{class:'metric-value'},value),el('small',{},note)))),
    el('div',{class:'toolbar'},button('启动采集环境',()=>ctx.queue('/services/environment/actions',{action:'start'}),'primary'),button('停止采集环境',()=>ctx.queue('/services/environment/actions',{action:'stop'})),button('重试初始化 / 恢复',async()=>{await post('/recover');await ctx.refresh();})),
    el('div',{class:'two-col'},panel('服务状态',...['mihomo','boss'].map(name=>{const s=o.services?.[name]||{};return el('div',{class:'row'},el('div',{},el('strong',{},name==='mihomo'?'代理转发 · mihomo':'BOSS 采集服务'),el('div',{class:'list-detail'},s.pid?'PID '+s.pid+' · '+time(s.started_at):'尚未启动')),el('div',{class:'row-actions'},pill(s.running?'运行中':'已停止',s.running?'good':''),button(s.running?'停止':'启动',()=>ctx.queue(`/services/${name}/actions`,{action:s.running?'stop':'start'})),button('重启',()=>ctx.queue(`/services/${name}/actions`,{action:'restart'}))));})),
    panel('当前配置',el('div',{class:'row'},'活动版本',el('code',{},short(o.active_revision))),el('div',{class:'row'},'PostgreSQL',pill(o.database?'已连接':'不可用',o.database?'good':'bad')),el('div',{class:'row'},'采集接单',pill(o.boss?.maintenance?'维护中':o.boss?.error?'管理接口不可达':o.boss?.capacity?'本机可接单 '+o.boss.capacity.dispatchable+' / '+o.boss.capacity.total:o.boss?'容量未知':'服务未运行',o.boss?.capacity?.dispatchable?'good':'warn')),el('div',{class:'hero-note'},'导入先生成候选版本。测试候选节点不会切换正在采集的出口。'))),
    panel('最近操作',state.operation?el('div',{},el('div',{class:'row'},el('span',{},short(state.operation.id)+' · '+state.operation.phase),status(state.operation.status)),el('p',{class:'muted'},state.operation.result?.message||'后台操作会在关闭页面后继续执行')):el('p',{class:'muted'},'暂无执行中的操作。')));
}
