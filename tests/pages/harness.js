const vm=require('vm'),fs=require('fs');
function mk(file,routes){
  const els={},handlers={},store={};
  const el=k=>els[k]||(els[k]={innerHTML:'',textContent:'',value:'',classList:{add(){},remove(){}},dataset:{}});
  const log=[];
  const sb={console,setTimeout,clearTimeout,setInterval:()=>0,Promise,JSON,Date,Math,Object,Array,Number,String,Error,isNaN,encodeURIComponent,
   localStorage:{getItem:k=>store[k]??null,setItem:(k,v)=>{store[k]=String(v)},removeItem:k=>{delete store[k]}},
   window:{scrollTo(){}},
   NodeFilter:{SHOW_TEXT:4},navigator:{geolocation:{getCurrentPosition:(ok)=>ok({coords:{latitude:23.8103,longitude:90.4125}})}},
   document:{documentElement:{},createTreeWalker:()=>({nextNode:()=>null}),querySelector:el,querySelectorAll:()=>sb._checked||[],activeElement:null,addEventListener:(t,f)=>{handlers[t]=f}},
   fetch:async(url,opt={})=>{const m=opt.method||'GET',p=url.replace('/api/v3','').split('?')[0];log.push(m+' '+url+(opt.body?' '+opt.body:''));
     const r=routes(m,p,opt.body?JSON.parse(opt.body):{},url);const st=r[0];return{ok:st<400,status:st,json:async()=>r[1]}}};
  vm.createContext(sb);
  const html=fs.readFileSync(file,'utf8'),js=html.match(/<script>([\s\S]*)<\/script>/)[1];
  vm.runInContext(js,sb);
  const click=async d=>{await handlers.click({target:{closest:()=>({dataset:d})}})};
  return{sb,els,el,click,log,run:c=>vm.runInContext(c,sb),handlers};
}
module.exports=mk;
