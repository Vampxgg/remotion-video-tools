import {el,table} from './ui.js';

const positions=new Map();

export function resetPagination(key){
 const position=positions.get(key);
 if(position)position.page=1;
}

// Only redraw the table so paging cannot reset surrounding forms or uploads.
export function paginatedTable({key,label,headers,items,row,pageSize=10}){
 if(!positions.has(key))positions.set(key,{page:1,size:pageSize});
 const position=positions.get(key),root=el('div',{class:'paginated-table'});
 function draw(focusKey){
  const pages=Math.max(1,Math.ceil(items.length/position.size));
  position.page=Math.max(1,Math.min(position.page,pages));
  const start=(position.page-1)*position.size,visible=items.slice(start,start+position.size);
  const content=table(typeof headers==='function'?headers(visible):headers,visible.map(row));
  if(!items.length){root.replaceChildren(content);return;}
  function go(page,focus){position.page=page;draw(focus);}
  function pageButton(text,page,disabled=false,focus=text){
   return el('button',{type:'button',disabled,'data-focus':focus,'aria-label':/^\d+$/.test(text)?`第 ${text} 页`:text,'aria-current':page===position.page&&/^\d+$/.test(text)?'page':null,onclick:()=>go(page,focus)},text);
  }
  const size=el('select',{'aria-label':label+'每页条数','data-focus':'size',onchange:event=>{
   position.size=Number(event.target.value);position.page=Math.floor(start/position.size)+1;draw('size');
  }},[10,20,30,50,100].map(value=>el('option',{value},value+' 条 / 页')));
  size.value=String(position.size);
  const numbers=[...new Set([1,position.page-1,position.page,position.page+1,pages])].filter(n=>n>=1&&n<=pages).sort((a,b)=>a-b);
  const links=[];
  numbers.forEach((n,index)=>{
   if(index&&n-numbers[index-1]>1)links.push(el('span',{class:'pagination-gap','aria-hidden':'true'},'…'));
   links.push(pageButton(String(n),n));
  });
  const controls=el('nav',{class:'pagination','aria-label':label+'分页'},
   el('span',{class:'pagination-summary',role:'status'},`共 ${items.length} 条 · 显示 ${start+1}–${Math.min(start+position.size,items.length)} 条`),size,
   el('div',{class:'pagination-pages'},pageButton('上一页',position.page-1,position.page===1),...links,pageButton('下一页',position.page+1,position.page===pages)));
  root.replaceChildren(content,controls);
  if(focusKey){
   const target=[...controls.querySelectorAll('[data-focus]')].find(node=>node.dataset.focus===focusKey);
   (target&&!target.disabled?target:controls.querySelector('[aria-current="page"]'))?.focus({preventScroll:true});
  }
 }
 draw();return root;
}
