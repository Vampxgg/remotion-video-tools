const prefix='/api/control/v1';
let csrf='';
export async function api(path,options={}){
  const headers={...(options.headers||{})};
  if(options.method&&options.method!=='GET')headers['x-csrf-token']=csrf;
  if(options.body&&!(options.body instanceof FormData)){headers['content-type']='application/json';options={...options,body:JSON.stringify(options.body)};}
  const response=await fetch(prefix+path,{...options,headers,credentials:'same-origin'});
  const data=await response.json();
  if(!response.ok){const error=new Error(typeof data.detail==='string'?data.detail:'请求失败，请检查输入或服务状态');error.status=response.status;throw error;}
  return data;
}
export const post=(path,body={})=>api(path,{method:'POST',body});
export async function authenticate(){
  const params=new URLSearchParams(location.hash.slice(1));
  const token=params.get('token');
  if(token){history.replaceState(null,'',location.pathname+(params.get('page')==='workers'?'#workers':''));csrf=(await post('/session',{token})).csrf;}
  else csrf=(await api('/session')).csrf;
}
export const exportUrl=prefix+'/checks/export';
