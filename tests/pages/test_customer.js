const mk=require('./harness.js');
const path=require('path');const PUB=path.join(__dirname,'..','..','public');
let bad=0;const L=console.log;console.log=(...a)=>{const s=a.join(' ');if(/: false|FAIL/.test(s))bad++;L(...a)};

let state='requested';
const booking=()=>({id:'u1',code:'MB-TEST12',vehicle_type:'bike',vehicle_model:'CB150',mode:'in_workshop',status:state,quoted_price:['requested','quoted'].includes(state)?null:2800,service:'Flat tyre / puncture repair',
 scheduled_at:'2026-12-20T05:00:00+00:00',
 workshop:['requested','quoted'].includes(state)?null:{name:'Rahman Auto Care',area:'Mirpur',address:'Road 4',phone:'01711000111'},phone:'01712345678',reviewed:false,
 quotes:state==='quoted'?[{id:'q1',price:'2800.00',eta_minutes:20,note:'Bring the key',distance_km:1.2,workshop:{name:'Rahman Auto Care',area:'Mirpur',rating:'4.60',rating_count:3}},{id:'q2',price:'3100.00',eta_minutes:null,note:null,distance_km:null,workshop:{name:'Uttara Motors',area:'Uttara',rating:'0',rating_count:0}}]:[],
 events:[{status:'requested',note:null,created_at:'2026-12-12T10:00:00+00:00'}],
 payments:state==='paid'?[{method:'bkash',status:'pending'}]:[]});
const T=mk(path.join(PUB,'customer.html'),(m,p,b)=>{
 if(p==='/services')return[200,{services:[{id:2,name:'Flat tyre / puncture repair',vehicle:'both',sos_ok:true,base_price:'300.00'},{id:5,name:'Engine oil change',vehicle:'both',sos_ok:false,base_price:1800}]}];
 if(p==='/workshops')return[200,{workshops:[{id:'w1',name:'Rahman Auto Care',area:'Mirpur',modes:['sos','in_workshop'],rating:'4.60'}]}];
 if(p==='/bookings'&&m==='POST')return[201,{code:'MB-TEST12'}];
 if(p==='/bookings/track')return[200,booking()];
 if(p.endsWith('/accept')){state='accepted';return[200,{}]}
 if(p==='/auth/forgot'||p==='/auth/reset'||p==='/auth/resend-otp')return[200,{message:'ok'}];
 if(p.endsWith('/pay')){state='paid';return[201,{}]}
 if(p==='/auth/login')return[200,{token:'t',role:'customer',name:'Rahim U',phone:'+8801712345678'}];
 if(p==='/me/bookings')return[200,{bookings:[booking()]}];
 return[404,{error:'nf'}]});
(async()=>{
 await new Promise(r=>setTimeout(r,20));
 const v=()=>T.el('#view').innerHTML;
 console.log('home page:',/Broken down\?/.test(v())&&/How it works/.test(v())&&/Register your workshop/.test(v()));
 await T.click({start:'sos'});console.log('start sos -> step1 sos:',/What do you need fixed/.test(v())&&T.run('S.f.mode')==='sos');
 await T.click({vt:'bike'});await T.click({mode:'in_home'});await T.click({act:'next'});await T.click({svc:'2'});await T.click({act:'next'});
 await T.click({act:'gps'});console.log('gps pinned:',T.run('S.f.lat')===23.8103&&/Location pinned/.test(v()));
 T.run('S.f.name="G";S.f.phone="01712345678"');await T.click({act:'next'});await T.click({act:'send'});
 console.log('gps booking body:',/"lat":23.8103,"lng":90.4125/.test(T.log.filter(l=>l.startsWith('POST /api/v3/bookings')).pop()));
 await T.click({act:'again'});await T.click({tab:'book'});
 await T.click({vt:'bike'});await T.click({mode:'in_workshop'});await T.click({act:'next'});
 console.log('step2 lists service:',/Flat tyre/.test(v())&&/Engine oil/.test(v()));
 await T.click({svc:'2'});await T.click({act:'next'});
 console.log('step3 shows workshop:',/Rahman Auto Care/.test(v()));
 T.run('S.f.name="Rahim";S.f.phone="01712345678";S.f.ws="w1"');
 await T.click({act:'next'});console.log('step4:',/Check and send/.test(v())&&/Rahman/.test(v()));
 await T.click({act:'send'});console.log('sent code shown:',/MB-TEST12/.test(v()));
 console.log('POST body ok:',T.log.find(l=>l.startsWith('POST /api/v3/bookings')));
 await T.click({go:'track',code:'MB-TEST12'});T.run('S.tq.phone="01712345678"');
 await T.click({act:'find'});console.log('track status:',/Waiting for a quote/.test(v()));
 console.log('waiting for quotes shown:',/Waiting for quotes/.test(v()));
 state='quoted';await T.click({act:'find'});console.log('two quotes compared:',/2 quotes received/.test(v())&&/2,800/.test(v())&&/3,100/.test(v())&&/Choose this quote/.test(v())&&/1.2 km away/.test(v())&&/rated 4.6/.test(v()));
 console.log('scheduled time shown:',/When/.test(v()));
 await T.click({act:'choose',qid:'q1'});console.log('choose sends quote_id:',/"quote_id":"q1"/.test(T.log.filter(l=>l.includes('/accept')).pop()));console.log('after choose pay form:',/Pay ৳ 2,800/.test(v())&&/01711000111/.test(v()));
 T.el('#p-m').value='bkash';T.el('#p-t').value='TX1';await T.click({act:'pay'});
 console.log('after pay:',/Waiting for the workshop to confirm/.test(v()));
 T.el('#a-email').value='r@x.com';T.el('#a-pw').value='password1';await T.click({tab:'account'});await T.click({auth:'login'});
 await T.click({act:'login'});await new Promise(r=>setTimeout(r,20));console.log('logged in:',/Hi, Rahim/.test(v()),'| my bookings:',/Flat tyre/.test(v()));
 await T.click({tab:'account'});await T.click({act:'logout'});await T.click({auth:'forgot'});
 console.log('forgot form:',/Forgot your password/.test(v()));
 T.el('#a-email').value='r@x.com';await T.click({act:'forgot'});console.log('reset form:',/Set a new password/.test(v())&&/r@x.com/.test(v()));
 T.el('#a-code').value='123456';T.el('#a-pw').value='newpassword1';await T.click({act:'reset'});
 console.log('reset body:',/"code":"123456","password":"newpassword1"/.test(T.log.filter(l=>l.includes('/auth/reset')).pop()),'| back at login:',/Log in/.test(v()));
 T.run('LANG="bn"');
 const bn=['Book a repair','Step 2 of 4','From about ৳ 300','Hi, Rahim','Flat tyre / puncture repair'].map(x=>T.run('tr('+JSON.stringify(x)+')'));console.log('bangla:',bn.join(' | '));
 await T.click({lang:'toggle'});console.log('toggle back to en:',T.run('LANG')==='en');
 process.exit(bad?1:0)})().catch(e=>{console.error('FAIL',e);process.exit(1)});
