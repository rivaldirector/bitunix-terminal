// node pump_replay.cjs data   (unzipped Binance Vision monthly 5m and fundingRate CSV)
const fs=require('fs'),assert=require('assert'),dir=process.argv[2]||'data';
const src=fs.readFileSync('squeeze.html','utf8').split('// BEGIN pump study')[1].split('// END pump study')[0];
const {pumpStudy,pumpReplay}=require('vm').runInNewContext(src+';({pumpStudy,pumpReplay})');
const files=fs.readdirSync(dir).filter(f=>f.endsWith('.csv')).sort();
function read(sym,type){
 return files.filter(f=>f.startsWith(sym+'-'+type+'-')).flatMap(f=>
 fs.readFileSync(dir+'/'+f,'utf8').trim().split(/\r?\n/).slice(1).map(l=>l.split(',').map(Number)));
}
const btc=read('BTCUSDT','5m'), price=new Map(btc.map(r=>[r[0],r[4]]));
const day=86400000, all=[];
let seed=1234;
function rand(){seed=seed*16807%2147483647;return seed/2147483647}
for(const sym of new Set(files.filter(f=>f.includes('-5m-')).map(f=>f.split('-')[0]))){
 if(sym==='BTCUSDT')continue;
 const k=read(sym,'5m'),fr=read(sym,'fundingRate');
 assert(fr.length&&fr[0][0]<k[0][0]+day&&fr.at(-1)[0]>k.at(-1)[0]-day,sym);
 const m=k.map((r,i)=>pumpStudy(k,i));
 let last=-100;
 for(let i=11;i+300<k.length;i++){
   if(!m[i]?.pump)continue;
   const gap=i-last;last=i;
   if(i<2016||gap<48||k[i+300][0]-k[i-2016][0]!==2316*300000)continue;
   const t=k[i][0],b=price.get(t)/price.get(t-day)-1;
   if(!Number.isFinite(b))continue;
   function pnl(j,hours=1){
     const e=k[j+1][1],stop=e*1.05;
     let n=j+12*hours,x=k[n][4];
     for(let h=j+1;h<=n;h++)if(k[h][2]>=stop){x=Math.max(stop,k[h][1]);n=h;break}
     let funding=0;
     for(const [time,,rate] of fr)if(time>k[j+1][0]&&time<=k[n][6])funding+=rate;
     return 100*(1-x/e+funding)-0.2;
   }
   const a=m.slice(i+1,i+13);
   const j=a.findIndex(x=>x&&x.breakdown&&x.delta<0);
   const v=a.findIndex(x=>x&&x.breakdown&&x.delta<0&&x.below);
   const d=a.findIndex(x=>x&&x.breakdown);
   const ret=n=>n<0?null:pnl(i+1+n);
   const random=Array.from({length:100},()=>pnl(i+1+Math.floor(rand()*12))).reduce((x,y)=>x+y)/100;
   const check=pumpReplay(k.slice(i-71<0?0:i-71,i+1+(j<0?12:j+1)));
   assert.equal(check.event?.entry!=null,j>=0);
   const rate=fr.filter(r=>r[0]<=k[i][6]).at(-1);
   const setup=rate&&rate[2]<0&&k[i][6]-rate[0]<8*3600000&&k[i][4]>=1.3*k[i-2016][4];
   all.push({sym,t,b,base24:pnl(i,24),week:setup?pnl(i):null,week24:setup?pnl(i,24):null,wait24:setup&&j>=0?pnl(i+1+j,24):null,now:pnl(i),random,low:ret(d),sell:ret(j),vwap:ret(v)});
 }
}
const mean=a=>a.length?(a.reduce((x,y)=>x+y,0)/a.length).toFixed(3):'-';
console.log('events',all.length,'symbols',new Set(all.map(x=>x.sym)).size);
console.log("rule n mean perEvent Oct Nov trimmed BTCdown BTCup pairedBaseline");
for(const key of ['now','random','low','sell','vwap','base24','week','week24','wait24']){
 const rows=all.filter(r=>r[key]!=null),p=rows.map(x=>x[key]);
 const avg=f=>mean(rows.filter(f).map(x=>x[key]));
 console.log(key,p.length,mean(p),mean(all.map(x=>x[key]??0)),avg(x=>x.t<Date.UTC(2026,10)),avg(x=>x.t>=Date.UTC(2026,10)),mean([...p].sort((a,b)=>b-a).slice(10)),avg(x=>x.b<0),avg(x=>x.b>=0),mean(rows.map(x=>key.endsWith("24")?x.base24:x.now)));
}
