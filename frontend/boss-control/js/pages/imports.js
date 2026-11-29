import {el,panel,button,pill} from '../components/ui.js';
import {paginatedTable} from '../components/pagination.js';
import {state} from '../state.js';
import {api} from '../api.js';
export function render(ctx){
 const file=el('input',{type:'file',accept:'.yaml,.yml,.json,.txt','aria-label':'代理配置文件'});
 const mode=el('select',{},el('option',{value:'replace'},'全量替换（默认）'),el('option',{value:'merge'},'合并更新'));
 const upload=panel('导入代理配置',el('div',{class:'drop-zone'},el('strong',{},'选择你的节点文件'),el('span',{class:'muted'},'支持 YAML、JSON、TXT · 最大 5 MB / 1,000 个节点'),file),el('div',{class:'toolbar'},mode,button('解析并预览',async()=>{if(!file.files.length)throw new Error('请先选择文件');const form=new FormData();form.append('file',file.files[0]);form.append('mode',mode.value);state.candidate=await api('/imports',{method:'POST',body:form});ctx.render();},'primary')),el('small',{},'上传和预览不会更改运行配置。凭据仅由本机后端处理。'));
 const candidate=state.candidate;if(!candidate)return el('div',{},upload);
 const preview=candidate.preview||{},bindings={},affected=preview.affected_workers||[];
 const acceptDrift=el('input',{type:'checkbox'});
 const selectors=affected.map(worker=>{const select=el('select',{onchange:e=>bindings[worker]=e.target.value},el('option',{value:''},'选择替代节点'),candidate.nodes.filter(n=>n.enabled).map(n=>el('option',{value:n.id},n.name+' · '+n.port)));return el('div',{class:'binding'},el('strong',{},worker),select);});
 return el('div',{},upload,panel('候选版本预览',el('div',{class:'toolbar'},pill('新增 '+(preview.added?.length||0),'good'),pill('删除 '+(preview.removed?.length||0),'warn'),pill('保留 '+(preview.retained?.length||0)),pill('合并重复 '+(preview.duplicates||0))),affected.length?el('div',{class:'notice'},'以下 worker 需要重新指定启用的代理。',...selectors):null,
 state.overview.configuration_drift?el('label',{class:'notice'},acceptDrift,'我已核对候选配置，接管外部修改并以本版本为准'):null,
 el('div',{class:'toolbar'},button('测试候选节点',()=>ctx.queue('/checks',{revision_id:candidate.revision_id})),button('等待空闲后应用',async()=>{for(const worker of affected)if(!bindings[worker])throw new Error('请为受影响的 worker 选择代理');if(state.overview.configuration_drift&&!acceptDrift.checked)throw new Error('请先确认接管外部修改');await ctx.queue(`/revisions/${candidate.revision_id}/apply`,{expected_version:candidate.expected_version,bindings,accept_drift:acceptDrift.checked});state.candidate=null;ctx.navigate('history');},'primary'),button('放弃预览',()=>{state.candidate=null;ctx.render();})),
 paginatedTable({key:'candidate:'+candidate.revision_id,label:'候选节点',pageSize:30,headers:['节点','协议','端口','状态'],items:candidate.nodes,row:n=>[n.name,n.protocol,n.port,pill(n.enabled?'启用':'禁用')]})));
}
