const mk=require('./harness.js');
const path=require('path');const PUB=path.join(__dirname,'..','..','public');
let bad=0;const L=console.log;console.log=(...a)=>{const s=a.join(' ');if(/: false|FAIL/.test(s))bad++;L(...a)};

let role='workshop',bstatus='requested',payStatus='pending';
const P=mk(path.join(PUB,'portal.html'),(m,p,b)=>{
 if(p==='/services')return[200,{services:[{id:1,name:'Battery jump-start'}]}];
 if(p==='/auth/login')return[200,{token:'t',role,name:'Abdur'}];
 if(p==='/workshop/bookings')return[200,{workshop:{id:'w1',name:'Rahman Auto Care',area:'Mirpur',status:'approved',rating:4.6,rating_count:3,modes:['sos']},bookings:[
   {id:'b1',code:'MB-AAA111',guest_name:'Rahim',guest_phone:null,vehicle_type:'bike',vehicle_model:'CB150',mode:'sos',service_name:'Flat tyre',address:'Mirpur 10',description:'flat',status:bstatus,quoted_price:bstatus==='requested'?null:900,workshop_id:bstatus==='requested'?null:'w1',created_at:new Date().toISOString()}]}];
 if(p==='/workshop/payments')return[200,{payments:[{id:'p1',code:'MB-AAA111',method:'bkash',trx_id:'TX9',amount:900,platform_fee:0,status:payStatus}]}];
 if(p.endsWith('/quote')){bstatus='quoted';return[200,{}]}
 if(p.includes('/payments/')){payStatus='confirmed';return[200,{}]}
 if(p==='/admin/overview')return[200,{bookings:{requested:2,completed:1},workshops:{pending:1},gmv:900,fees:90}];
 if(p==='/admin/workshops')return[200,{workshops:[{id:'w9',name:'Uttara Motors',area:'Uttara',owner_name:'Kamal',phone:'019',email:'k@x',modes:['in_workshop'],status:'pending'}]}];
 if(p==='/admin/bookings')return[200,{bookings:[{id:'b1',code:'MB-AAA111',guest_name:'Rahim',vehicle_type:'bike',mode:'sos',service_name:'Flat tyre',status:'quoted',quoted_price:900,workshop_name:'Rahman Auto Care',created_at:new Date().toISOString()}]}];
 if(p==='/admin/payments')return[200,{payments:[]}];
 if(p.endsWith('/status'))return[200,{}];
 return[404,{error:'nf'}]});
(async()=>{
 await new Promise(r=>setTimeout(r,20));const v=()=>P.el('#view').innerHTML;
 console.log('login form:',/Log in/.test(v()));
 P.el('#a-email').value='a@x.com';P.el('#a-pw').value='password1';await P.click({act:'login'});
 console.log('workshop requests:',/Flat tyre/.test(v())&&/Send quote/.test(v())&&/Phone shown after/.test(v()));
 P.el('#pr-b1').value='900';P.el('#eta-b1').value='20';await P.click({act:'quote',id:'b1'});
 console.log('quote body:',P.log.find(l=>l.includes('/quote')));console.log('after quote:',/Waiting for customer/.test(v()));
 await P.click({tab:'payments'});console.log('payments row:',/Needs confirmation/.test(v()));
 await P.click({act:'payok',id:'p1'});console.log('confirm path:',P.log.find(l=>l.includes('/workshop/payments/p1/confirm')),'| confirmed:',/Confirmed/.test(v()));
 await P.click({act:'logout'});role='admin';P.el('#a-email').value='admin@x.com';await P.click({act:'login'});
 console.log('admin overview:',/Total bookings/.test(v())&&/৳ 90/.test(v()));
 await P.click({tab:'workshops'});console.log('admin workshops:',/Uttara Motors/.test(v())&&/Approve/.test(v()));
 await P.click({act:'wapprove',id:'w9'});console.log('approve call:',P.log.find(l=>l.includes('/admin/workshops/w9/status')));
 await P.click({tab:'bookings'});console.log('admin bookings:',/Rahman Auto Care/.test(v()));
 process.exit(bad?1:0)})().catch(e=>{console.error('FAIL',e);process.exit(1)});
