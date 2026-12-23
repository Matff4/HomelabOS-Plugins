// Both widgets draw the same measured series. Never interpolate across outages.
function powerPlot(canvas, miniature = false) {
  let data;
  function draw() {
    const w=canvas.clientWidth, h=canvas.clientHeight, scale=devicePixelRatio || 1;
    canvas.width=Math.round(w*scale);
    canvas.height=Math.round(h*scale);
    if (!data?.points?.length || w<32 || h<16) return;
    const {points,start,end,bucket}=data;
    const ctx=canvas.getContext('2d');
    ctx.scale(scale,scale);
    const colors=getComputedStyle(document.documentElement);
    const color=key=>colors.getPropertyValue('--'+key).trim();
    const low=Math.min(...points.map(p=>p.low)), high=Math.max(...points.map(p=>p.high));
    const padding=Math.max(0.5,(high-low)*.12);
    const min=Math.max(0, Math.floor(low-padding)), max=Math.ceil(high+padding);
    const font=Math.max(11,Math.min(16,w*.03,h*.12));
    const margin=miniature ? 5 : font*.8;
    const intervals=h>=140 ? 4 : 2;
    const labels=Array.from({length:intervals+1},(_,i)=>min+(max-min)*i/intervals);
    ctx.font=font+'px system-ui';
    ctx.textBaseline='middle';
    const left=miniature ? 3 : Math.ceil(Math.max(...labels.map(v=>ctx.measureText(String(v)).width)))+10;
    const x=t=>left+(w-left-6)*(t-start)/(end-start);
    const y=v=>margin+(h-margin*2)*(max-v)/(max-min);
    if(!miniature){
      for(const v of labels){
        ctx.fillStyle=color('dim');
        ctx.fillText(String(v),0,y(v));
        ctx.fillStyle=color('line');
        ctx.fillRect(left,y(v),w-left,1);
      }
    }
    const ink=color('accent');
    const stroke = document.documentElement.classList.contains('light')
      ? 'color-mix(in srgb,'+ink+' 60%,black)' : ink;
    const shade=ctx.createLinearGradient(0,0,0,h);
    shade.addColorStop(0,ink+'55');
    shade.addColorStop(1,ink+'02');
    ctx.lineJoin=ctx.lineCap='round';
    ctx.strokeStyle=stroke;
    ctx.lineWidth=miniature ? 1.7 : 2.2;
    let first=0;
    for(let i=0;i<points.length;i++){
      const p=points[i];
      if(i===first){
        ctx.beginPath();
        ctx.moveTo(x(p.ts),y(p.watts));
      }else ctx.lineTo(x(p.ts),y(p.watts));
      if(i+1<points.length && points[i+1].ts-p.ts<=bucket*2) continue;
      ctx.stroke();
      ctx.lineTo(x(p.ts),h);
      ctx.lineTo(x(points[first].ts),h);
      ctx.closePath();
      ctx.fillStyle=shade;
      ctx.fill();
      if(i===first || i===points.length-1){
        ctx.fillStyle=ink;
        ctx.beginPath();
        ctx.arc(x(p.ts),y(p.watts),miniature?2.5:3.5,0,Math.PI*2);
        ctx.fill();
      }
      first=i+1;
    }
  }
  new ResizeObserver(draw).observe(canvas);
  window.addEventListener('message',e=>{if(e.data?.type==='OS_THEME_UPDATE') draw();});
  return result=>{data=result;draw();};
}
