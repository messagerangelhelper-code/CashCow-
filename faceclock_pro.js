// Paid part of the Face clock: photo tools, Christmas pack, frames.
const SNOW=[[40,60,9],[120,30,6],[520,40,8],[570,140,6],[30,200,7],[560,300,9],[45,420,6],[575,460,7],[90,540,8],[510,560,6],[160,110,5],[450,90,6],[25,640,6],[580,630,7],[250,25,5],[360,20,6]].map(([x,y,r])=>`<circle cx='${x}' cy='${y}' r='${r}' fill='#fff' opacity='.85'/>`).join('');
const holly=(x,y,k)=>`<g transform='translate(${x} ${y}) scale(${k})'><ellipse cx='-16' cy='0' rx='20' ry='9' fill='#15803d' transform='rotate(-25 -16 0)'/><ellipse cx='16' cy='0' rx='20' ry='9' fill='#15803d' transform='rotate(25 16 0)'/><circle cx='-5' cy='-6' r='7' fill='#dc2626'/><circle cx='6' cy='-6' r='7' fill='#dc2626'/><circle cx='0' cy='4' r='7' fill='#dc2626'/></g>`;
const SANTA_ADD=`<path d='M108 360 C100 520 180 690 300 695 C420 690 500 520 492 360 C470 430 410 455 300 455 C190 455 130 430 108 360Z' fill='#fafafa'/>`+[[140,470],[150,540],[185,605],[240,655],[300,672],[360,655],[415,605],[450,540],[460,470]].map(([x,y])=>`<circle cx='${x}' cy='${y}' r='42' fill='#fafafa'/>`).join('')+`<circle cx='300' cy='400' r='26' fill='#f29b9b'/><path d='M215 458 C248 412 290 424 300 446 C310 424 352 412 385 458 C352 484 312 474 300 464 C288 474 248 484 215 458Z' fill='#fff' stroke='#e2e2e2' stroke-width='4'/><path d='M112 218 Q160 30 360 40 Q520 52 562 250 L502 248 Q484 160 428 128 L490 218 Z' fill='#c8102e'/><rect x='92' y='176' width='416' height='74' rx='37' fill='#fff'/><circle cx='532' cy='268' r='40' fill='#fff'/>`;
const MRS_ADD=`<path d='M178 182 C188 70 280 30 340 40 C400 50 452 92 472 142 L442 152 C430 122 402 104 372 102 C402 132 420 160 426 182 Z' fill='#c8102e'/><rect x='158' y='160' width='292' height='50' rx='25' fill='#fff'/><circle cx='464' cy='150' r='28' fill='#fff'/>${holly(205,172,1)}<path d='M196 600 Q300 652 404 600 L424 642 Q300 702 176 642Z' fill='#fff'/>`;
const ELF_SKIN='#f6d0b1',ELF_EAR=dk(ELF_SKIN,0.88);
const ELF_BACK=`<path d='M112 330 C80 300 45 240 30 200 C80 225 115 280 140 320 C150 380 130 420 108 420 Z' fill='${ELF_EAR}'/><path d='M488 330 C520 300 555 240 570 200 C520 225 485 280 460 320 C450 380 470 420 492 420 Z' fill='${ELF_EAR}'/>`;
const ELF_ADD=[[165,420],[190,440],[178,402],[200,416],[435,420],[410,440],[422,402],[400,416]].map(([x,y])=>`<circle cx='${x}' cy='${y}' r='5' fill='#c2703d'/>`).join('')+`<path d='M100 222 C120 90 250 20 380 30 C470 38 530 70 568 118 C512 112 470 122 440 152 C470 175 490 200 500 222 Z' fill='#15803d'/><rect x='86' y='186' width='428' height='58' rx='29' fill='#dc2626'/><line x1='118' y1='215' x2='482' y2='215' stroke='#fff' stroke-width='40' stroke-dasharray='26 26'/><circle cx='566' cy='124' r='24' fill='#f5c542'/><path d='M553 130 L579 130' stroke='#8a6a10' stroke-width='5' stroke-linecap='round'/><polygon points='160,612 200,662 240,616 300,668 360,616 400,662 440,612 440,598 160,598' fill='#dc2626'/>`;
function reindeer(){
  const b='#8b5a2b',bd='#6d4522',m='#e3c29b',ant='#7a4a1f';
  const svg=`<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 600 700' width='600' height='700'><rect width='600' height='700' fill='#1e3a8a'/>${SNOW}<path d='M40 700 C70 565 530 565 560 700Z' fill='#15803d'/><g fill='none' stroke='${ant}' stroke-width='26' stroke-linecap='round' stroke-linejoin='round'><path d='M215 175 C185 115 150 70 118 22 M168 98 C130 98 95 82 68 56 M192 138 C216 98 222 62 216 30'/><path d='M385 175 C415 115 450 70 482 22 M432 98 C470 98 505 82 532 56 M408 138 C384 98 378 62 384 30'/></g><ellipse cx='118' cy='250' rx='72' ry='32' fill='${b}' transform='rotate(-25 118 250)'/><ellipse cx='482' cy='250' rx='72' ry='32' fill='${b}' transform='rotate(25 482 250)'/><ellipse cx='112' cy='252' rx='44' ry='16' fill='#f0a9a0' transform='rotate(-25 112 252)'/><ellipse cx='488' cy='252' rx='44' ry='16' fill='#f0a9a0' transform='rotate(25 488 252)'/><rect x='250' y='540' width='100' height='80' fill='${bd}'/><path d='M188 588 Q300 640 412 588 L418 630 Q300 682 182 630Z' fill='#dc2626'/><path d='M360 630 L392 690 L428 684 L400 622Z' fill='#dc2626'/><ellipse cx='300' cy='350' rx='185' ry='235' fill='${b}'/><path d='M255 132 Q280 95 300 126 Q320 92 345 132 Q300 152 255 132Z' fill='${bd}'/><ellipse cx='300' cy='455' rx='130' ry='105' fill='${m}'/><ellipse cx='180' cy='425' rx='34' ry='20' fill='#ff6b8a' opacity='.35'/><ellipse cx='420' cy='425' rx='34' ry='20' fill='#ff6b8a' opacity='.35'/><circle cx='220' cy='300' r='17' fill='#1d1713'/><circle cx='380' cy='300' r='17' fill='#1d1713'/><path d='M182 258 Q220 238 258 258 M342 258 Q380 238 418 258' stroke='${bd}' stroke-width='10' fill='none' stroke-linecap='round'/><circle cx='300' cy='395' r='42' fill='#e11d2a'/><circle cx='286' cy='381' r='11' fill='#fff' opacity='.7'/></svg>`;
  return 'data:image/svg+xml,'+encodeURIComponent(svg);
}
const XMAS=[
  {group:'Christmas',name:'Santa',style:'bald',skin:'#f6d0b1',hair:'#f4f4f4',bg:'#14532d',bgx:SNOW,shirt:'#c8102e',blush:1,add:SANTA_ADD,frame:'christmas'},
  {group:'Christmas',name:'Mrs. Claus',girl:1,noRings:1,style:'bun',skin:'#f6d0b1',hair:'#efefef',bg:'#3b82f6',bgx:SNOW,shirt:'#c8102e',glasses:1,add:MRS_ADD,frame:'christmas'},
  {group:'Christmas',name:'Elf',style:'short',skin:ELF_SKIN,hair:'#c2410c',bg:'#b91c1c',bgx:SNOW,shirt:'#16a34a',noEars:1,blush:1,addBack:ELF_BACK,add:ELF_ADD,frame:'christmas'},
  {group:'Christmas',name:'Reindeer',src:reindeer(),frame:'christmas'},
].map(f=>({...f,src:f.src||face(f)}));
FACES.unshift(...XMAS);
PRO.frames.christmas=function(){
  const W=S.W,H=S.H,b=Math.min(W,H)*0.045,i=b/2;
  G.snow=[];const sg=el('g',{},G.frame);
  for(let n=0;n<22;n++){const r=Math.min(W,H)*(0.006+((n*37)%10)/1000);
    G.snow.push({c:el('circle',{r,fill:'#fff',opacity:0.85},sg),x0:((n*0.618)%1)*W,y0:((n*0.377)%1)*H,v:H*(0.035+((n*13)%7)/250),a:W*0.012,w:0.6+((n*7)%5)/10,p:n})}
  el('rect',{x:i,y:i,width:W-b,height:H-b,fill:'none',stroke:'#fff','stroke-width':b},G.frame);
  el('rect',{x:i,y:i,width:W-b,height:H-b,fill:'none',stroke:'#d42a2a','stroke-width':b,'stroke-dasharray':`${b*1.2} ${b*1.2}`},G.frame);
  const k=b/14;
  for(const[x,y]of[[b,b],[W-b,b],[b,H-b],[W-b,H-b]]){const g=el('g',{transform:`translate(${x} ${y}) scale(${k})`},G.frame);
    el('ellipse',{cx:-16,cy:0,rx:20,ry:9,fill:'#15803d',stroke:'#0b4d24','stroke-width':2,transform:'rotate(-25 -16 0)'},g);
    el('ellipse',{cx:16,cy:0,rx:20,ry:9,fill:'#15803d',stroke:'#0b4d24','stroke-width':2,transform:'rotate(25 16 0)'},g);
    for(const[cx,cy]of[[-5,-6],[6,-6],[0,4]])el('circle',{cx,cy,r:7,fill:'#dc2626',stroke:'#7f1d1d','stroke-width':1.5},g);}
}

$('file').addEventListener('change',()=>{
  const f=$('file').files&&$('file').files[0];if(!f)return;
  say.textContent='Loading your photo…';
  const done=src=>{const im=new Image();
    im.onload=()=>{
      raw=im;$('file').value='';phone=false;startCrop();
    };
    im.onerror=()=>{if(src.startsWith('blob:')){URL.revokeObjectURL(src);const fr=new FileReader();fr.onload=()=>done(fr.result);fr.onerror=bad;fr.readAsDataURL(f)}else bad()};
    im.src=src};
  const bad=()=>{say.textContent="That file didn't open as a picture. Try a different photo.";$('file').value=''};
  try{done(URL.createObjectURL(f))}catch(err){const fr=new FileReader();fr.onload=()=>done(fr.result);fr.onerror=bad;fr.readAsDataURL(f)}
});
function startCrop(){const iw=raw.naturalWidth,ih=raw.naturalHeight,s0=Math.max(FW/iw,FH/ih);
  C={iw,ih,s0,s:s0,ox:(FW-iw*s0)/2,oy:(FH-ih*s0)/2};$('zoom').value=1;S.mode='crop';show()}
function clampC(){C.ox=Math.min(0,Math.max(FW-C.iw*C.s,C.ox));C.oy=Math.min(0,Math.max(FH-C.ih*C.s,C.oy))}
function zoomAt(ns,px,py){ns=Math.max(C.s0,Math.min(C.s0*5,ns));C.ox=px-(px-C.ox)*ns/C.s;C.oy=py-(py-C.oy)*ns/C.s;C.s=ns;clampC();$('zoom').value=C.s/C.s0;drawC()}
function drawC(){if(!C||!raw)return;const x=cx2;x.fillStyle='#15110e';x.fillRect(0,0,FW,FH);x.drawImage(raw,C.ox,C.oy,C.iw*C.s,C.ih*C.s);
  x.save();x.beginPath();x.rect(0,0,FW,FH);x.ellipse(FW/2,FH*0.47,FW*0.33,FH*0.34,0,0,Math.PI*2);x.fillStyle='rgba(0,0,0,0.45)';x.fill('evenodd');
  x.beginPath();x.ellipse(FW/2,FH*0.47,FW*0.33,FH*0.34,0,0,Math.PI*2);x.setLineDash([22,14]);x.lineWidth=6;x.strokeStyle='#fff';x.stroke();
  x.setLineDash([]);x.font='700 40px Nunito,sans-serif';x.textAlign='center';x.fillStyle='#fff';x.fillText('Face here',FW/2,FH*0.955);x.restore()}
const ptrs=new Map();let pinch=null;
cropC.addEventListener('pointerdown',e=>{if(!C)return;e.preventDefault();try{cropC.setPointerCapture(e.pointerId)}catch(err){}ptrs.set(e.pointerId,[e.clientX,e.clientY]);pinch=null});
cropC.addEventListener('pointermove',e=>{if(!C||!ptrs.has(e.pointerId))return;e.preventDefault();
  const r=cropC.getBoundingClientRect(),f=FW/r.width,prev=ptrs.get(e.pointerId);ptrs.set(e.pointerId,[e.clientX,e.clientY]);
  if(ptrs.size===1){C.ox+=(e.clientX-prev[0])*f;C.oy+=(e.clientY-prev[1])*f;clampC();drawC();return}
  const[a,b]=[...ptrs.values()],dist=Math.hypot(a[0]-b[0],a[1]-b[1])||1,mx=((a[0]+b[0])/2-r.left)*f,my=((a[1]+b[1])/2-r.top)*f;
  if(pinch){C.ox+=mx-pinch.mx;C.oy+=my-pinch.my;zoomAt(C.s*dist/pinch.dist,mx,my)}
  pinch={dist,mx,my}});
const endP=e=>{ptrs.delete(e.pointerId);pinch=null};
cropC.addEventListener('pointerup',endP);cropC.addEventListener('pointercancel',endP);
cropC.addEventListener('wheel',e=>{if(!C)return;e.preventDefault();const r=cropC.getBoundingClientRect(),f=FW/r.width;zoomAt(C.s*(e.deltaY<0?1.1:0.9),(e.clientX-r.left)*f,(e.clientY-r.top)*f)},{passive:false});
$('zoom').addEventListener('input',()=>{if(C)zoomAt(C.s0*(+$('zoom').value),FW/2,FH*0.47)});
function finish(cv){const W=cv.width,H=cv.height,u=cv.toDataURL('image/jpeg',0.86);S={...S,src:u,orig:u,kind:'photo',W,H,pts:guess(W,H),mode:'edit',sample:false};setPic();save();show();if(S.toon)makeToon()}
function toon(d,W,H){
  const n=W*H,r=new Float32Array(n),g=new Float32Array(n),b=new Float32Array(n);
  for(let i=0;i<n;i++){r[i]=d[i*4];g[i]=d[i*4+1];b[i]=d[i*4+2]}
  const blur=(a,rad)=>{const t=new Float32Array(n),w=rad*2+1;
    for(let y=0;y<H;y++){let s=0;const o=y*W;for(let x=-rad;x<=rad;x++)s+=a[o+Math.min(W-1,Math.max(0,x))];
      for(let x=0;x<W;x++){t[o+x]=s/w;s+=a[o+Math.min(W-1,x+rad+1)]-a[o+Math.max(0,x-rad)]}}
    for(let x=0;x<W;x++){let s=0;for(let y=-rad;y<=rad;y++)s+=t[Math.min(H-1,Math.max(0,y))*W+x];
      for(let y=0;y<H;y++){a[y*W+x]=s/w;s+=t[Math.min(H-1,y+rad+1)*W+x]-t[Math.max(0,y-rad)*W+x]}}};
  const rad=Math.max(1,Math.round(Math.max(W,H)/400));
  for(const a of[r,g,b]){blur(a,rad);blur(a,rad)}
  const L=new Float32Array(n);for(let i=0;i<n;i++)L[i]=0.299*r[i]+0.587*g[i]+0.114*b[i];
  const M=new Float32Array(n);
  for(let y=1;y<H-1;y++)for(let x=1;x<W-1;x++){const i=y*W+x;
    const gx=L[i-W+1]+2*L[i+1]+L[i+W+1]-L[i-W-1]-2*L[i-1]-L[i+W-1];
    const gy=L[i+W-1]+2*L[i+W]+L[i+W+1]-L[i-W-1]-2*L[i-W]-L[i-W+1];M[i]=Math.hypot(gx,gy)}
  const smp=[];for(let i=0;i<n;i+=31)smp.push(M[i]);smp.sort((p,q)=>p-q);
  const th=Math.max(40,smp[Math.floor(smp.length*0.9)]);
  const c=v=>v<0?0:v>255?255:v;
  for(let i=0;i<n;i++){let R=r[i],G=g[i],B=b[i];const gr=0.299*R+0.587*G+0.114*B;
    R=gr+(R-gr)*1.15;G=gr+(G-gr)*1.15;B=gr+(B-gr)*1.15;
    const lq=Math.min(250,Math.floor(gr/36)*36+26),f=lq/Math.max(gr,1);R=c(R*f);G=c(G*f);B=c(B*f);
    if(M[i]>th){const k=Math.min(1,(M[i]-th)/th+0.6);R*=1-k*0.85;G*=1-k*0.85;B*=1-k*0.85}
    d[i*4]=R;d[i*4+1]=G;d[i*4+2]=B}
}
function makeToon(){if(!S.orig)return;busy=true;show();setTimeout(()=>{const im=new Image();
  im.onload=()=>{try{const cv=document.createElement('canvas');cv.width=im.naturalWidth;cv.height=im.naturalHeight;const x=cv.getContext('2d');x.drawImage(im,0,0);
    const id=x.getImageData(0,0,cv.width,cv.height);toon(id.data,cv.width,cv.height);x.putImageData(id,0,0);S.src=cv.toDataURL('image/jpeg',0.88);pic.src=S.src}catch(e){S.toon=false}busy=false;save();show()};
  im.onerror=()=>{busy=false;S.toon=false;show()};im.src=S.orig},40)}
$('toon').addEventListener('click',()=>{if(busy)return;S.toon=!S.toon;if(S.toon)makeToon();else{S.src=S.orig;pic.src=S.src;save();show()}});
$('usecrop').addEventListener('click',()=>{const cv=document.createElement('canvas');cv.width=FW;cv.height=FH;const x=cv.getContext('2d');x.fillStyle='#fff';x.fillRect(0,0,FW,FH);x.drawImage(raw,C.ox,C.oy,C.iw*C.s,C.ih*C.s);finish(cv)});
$('whole').addEventListener('click',()=>{const sc=Math.min(1,1000/Math.max(raw.naturalWidth,raw.naturalHeight)),cv=document.createElement('canvas');
  cv.width=Math.max(1,Math.round(raw.naturalWidth*sc));cv.height=Math.max(1,Math.round(raw.naturalHeight*sc));const x=cv.getContext('2d');x.fillStyle='#fff';x.fillRect(0,0,cv.width,cv.height);x.drawImage(raw,0,0,cv.width,cv.height);finish(cv)});
$('recrop').addEventListener('click',()=>{if(raw)startCrop()});
PRO.drawC=drawC;PRO.startCrop=startCrop;PRO.frameList.push(['christmas','Christmas']);
