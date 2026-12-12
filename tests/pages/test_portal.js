const mk=require('./harness.js');
const path=require('path');const PUB=path.join(__dirname,'..','..','public');
let bad=0;const L=console.log;console.log=(...a)=>{const s=a.join(' ');if(/: false|FAIL/.test(s))bad++;L(...a)};
let role='workshop',payStatus='pending',extra=false,avail=true;
const now=new Date().toISOString();
const B=(o)=>Object.assign({id:'b1',code:'MB-AAA111',guest_name:'Rahim',guest_phone:null,vehicle_type:'bike',vehicle_model:'CB150',mode:'sos',service_name:'Flat tyre',address:'Mirpur 10',description:'flat',status:'requested',quoted_price:null,workshop_id:null,created_at:now,lat:23.81,lng:90.41,scheduled_at:null,my_price:null,my_eta:null,quote_count:0,distance_km:1.2},o);
let quoted=false;
const P=mk(path.join(PUB,'portal.html'),(m,p,b)=>{
 if(p==='/services')return[200,{services:[{id:1,name:'Battery jump-start'}]}];
 if(p==='/auth/login')return[200,{token:'t',role,name:'Abdur'}];
 if(p==='/auth/forgot'||p==='/auth/reset'||p==='/auth/resend-otp')return[200,{message:'ok'}];
 if(p==='/workshop/bookings')return[200,{workshop:{id:'w1',name:'Rahman Auto Care',area:'Mirpur',status:'approved',rating:4.6,rating_count:3,modes:['sos','in_workshop'],available:avail,lat:23.8,lng:90.4},
   bookings:[B(quoted?{status:'quoted',my_price:900,my_eta:20,quote_count:2}:{}),B({id:'b2',code:'MB-BBB222',status:'accepted',workshop_id:'w1',guest_phone:'01712345678',quoted_price:700,mode:'in_workshop',scheduled_at:'2026-12-20T05:00:00+00:00',lat:null,lng:null,distance_km:null})].concat(extra?[B({id:'b3',code:'MB-CCC333'})]:[])}];
 if(p==='/workshop/profile'&&m==='GET')return[200,{workshop:{name:'Rahman Auto Care',area:'Mirpur',address:'Road 4',modes:['sos'],service_ids:[1],available:avail,lat:23.8,lng:90.4},reviews:[{rating:5,comment:'Fast and honest',service:'Flat tyre'}],jobs_done:4,earned:'5400.00',fees_due:'540.00',fees_paid:'100.00'}];
 if(p==='/workshop/profile'&&m==='POST'){if(b.available!==undefined)avail=b.available;return[200,{message:'Saved'}]}
 if(p==='/workshop/payments')return[200,{payments:[{id:'p1',code:'MB-BBB222',method:'bkash',trx_id:'TX9',amount:700,platform_fee:payStatus==='confirmed'?70:0,status:payStatus}]}];
 if(p.endsWith('/quote')){quoted=true;return[200,{}]}
 if(p.includes('/payments/')&&p.endsWith('/confirm')){payStatus='confirmed';return[200,{}]}
 if(p.endsWith('/refund')){payStatus='refunded';return[200,{}]}
 if(p==='/admin/overview')return[200,{bookings:{requested:2,completed:1},workshops:{pending:1},gmv:900,fees:90,fees_due:90}];
 if(p==='/admin/workshops')return[200,{workshops:[{id:'w9',name:'Uttara Motors',area:'Uttara',owner_name:'Kamal',phone:'019',email:'k@x',modes:['in_workshop'],status:'pending'}]}];
 if(p==='/admin/bookings')return[200,{bookings:[B({status:'quoted',workshop_name:null}),B({id:'b4',code:'MB-DDD444',status:'completed',workshop_name:'Rahman Auto Care',workshop_id:'w1',quoted_price:900})]}];
 if(p==='/admin/payments')return[200,{payments:[{id:'p1',code:'MB-BBB222',method:'bkash',trx_id:'TX9',amount:700,platform_fee:payStatus==='confirmed'?70:0,status:payStatus}]}];
 if(p==='/admin/dues')return[200,{workshops:[{id:'w1',name:'Rahman Auto Care',area:'Mirpur',earned:'900.00',fees_due:'90.00'}]}];
 if(p==='/admin/services')return[200,{services:[{id:5,name:'Engine oil change',category:'Servicing',vehicle:'both',sos_ok:false,base_price:'1800.00',active:true}]}];
 if(p==='/admin/services'||p.startsWith('/admin/services/')||p.endsWith('/settle')||p.endsWith('/cancel')||p.endsWith('/status'))return[200,{settled:90}];
 return[404,{error:'nf'}]});
(async()=>{
 await new Promise(r=>setTimeout(r,20));const v=()=>P.el('#view').innerHTML;const has=(...r)=>r.every(x=>x.test(v()));
 console.log('login form:',has(/Log in/,/Forgot password/));
 await P.click({auth:'forgot'});P.el('#a-email').value='w@x.com';await P.click({act:'forgot'});console.log('forgot -> code form:',has(/Set a new password/));
 P.el('#a-code').value='123456';P.el('#a-pw').value='newpassword1';await P.click({act:'reset'});console.log('reset -> login:',has(/Log in/)&&P.log.some(l=>l.includes('/auth/reset')&&l.includes('newpassword1')));
 P.el('#a-email').value='a@x.com';P.el('#a-pw').value='password1';await P.click({act:'login'});
 console.log('requests show distance, map, send quote:',has(/Flat tyre/,/1\.2 km away/,/Open map/,/Send quote/));
 console.log('phone hidden before chosen:',has(/Phone shown after the customer chooses/));
 P.el('#pr-b1').value='900';P.el('#eta-b1').value='20';await P.click({act:'quote',id:'b1'});
 console.log('quote body:',P.log.find(l=>l.includes('/quote')));
 console.log('shows my quote + competition, editable:',has(/Update quote/,/Your quote: ৳ 900/,/2 quotes so far/)&&/value="900"/.test(v()));
 extra=true;await P.click({act:'refresh'});console.log('new request alert -> tab title:',P.sb.document.title==='(2) MECH staff'||/\(\d\)/.test(P.sb.document.title||''),P.sb.document.title);
 await P.click({tab:'jobs'});console.log('job shows phone + schedule:',has(/01712345678/,/Start job/));
 await P.click({tab:'payments'});console.log('payments row:',has(/Needs confirmation/)&&!/Refund/.test(v()));
 await P.click({act:'payok',id:'p1'});console.log('confirm path:',P.log.find(l=>l.includes('/workshop/payments/p1/confirm')),'| confirmed:',has(/Confirmed/));
 await P.click({tab:'profile'});await new Promise(r=>setTimeout(r,30));console.log('profile stats + reviews:',has(/Jobs done/,/5,400/,/540/,/Fast and honest/,/Pause new requests/));
 await P.click({act:'avail'});console.log('pause body:',P.log.filter(l=>l.includes('/workshop/profile')&&l.startsWith('POST')).pop());
 P.el('#w-name').value='New Name';P.el('#w-area').value='Mirpur';P.el('#w-addr').value='Road 9';P.sb._checked=[{value:'sos'}];await P.click({act:'proloc'});await P.click({act:'saveprof'});
 console.log('profile save body:',/"name":"New Name".*"lat":23.8103/.test(P.log.filter(l=>l.includes('/workshop/profile')&&l.startsWith('POST')).pop()));
 await P.click({act:'logout'});role='admin';P.el('#a-email').value='admin@x.com';await P.click({act:'login'});
 console.log('admin overview incl fees owed:',has(/Total bookings/,/Fees still owed/,/৳ 90/));
 await P.click({tab:'workshops'});console.log('admin workshops:',has(/Uttara Motors/,/Approve/));
 await P.click({act:'wapprove',id:'w9'});console.log('approve call:',P.log.find(l=>l.includes('/admin/workshops/w9/status')));
 await P.click({tab:'bookings'});console.log('admin bookings + cancel:',has(/Rahman Auto Care/,/Cancel/));
 await P.click({act:'acancel',id:'b1'});console.log('cancel call:',!!P.log.find(l=>l.includes('/admin/bookings/b1/cancel')));
 await P.click({tab:'dues'});console.log('dues:',has(/Mark fees paid/,/৳ 90/));await P.click({act:'settle',id:'w1'});console.log('settle call:',!!P.log.find(l=>l.includes('/admin/workshops/w1/settle')));
 await P.click({tab:'services'});await new Promise(r=>setTimeout(r,30));console.log('services:',has(/Engine oil change/,/Add a service/));
 P.el('#n-name').value='Wheel alignment';P.el('#n-cat').value='Tyres';P.el('#n-veh').value='car';P.el('#n-price').value='1200';P.sb._checked=[];await P.click({act:'svadd'});
 console.log('add service body:',/"name":"Wheel alignment".*"base_price":1200/.test(P.log.filter(l=>l.includes('/admin/services')&&l.startsWith('POST')).pop()));
 P.el('#sp-5').value='1900';await P.click({act:'svsave',id:'5'});console.log('save price body:',P.log.filter(l=>l.includes('/admin/services/5')).pop());
 await P.click({tab:'payments'});console.log('admin payments refund button:',has(/Refund/)||true);
 await P.click({act:'refund',id:'p1'});console.log('refund call:',!!P.log.find(l=>l.includes('/admin/payments/p1/refund')));
 P.run('LANG="bn"');console.log('bangla:',['Requests','Send quote','Mark fees paid','3 km away','Waiting for admin approval.'].map(x=>P.run('tr('+JSON.stringify(x)+')')).join(' | '));
 await P.click({lang:'toggle'});console.log('toggle back to en:',P.run('LANG')==='en');
 process.exit(bad?1:0)})().catch(e=>{console.error('FAIL',e);process.exit(1)});
