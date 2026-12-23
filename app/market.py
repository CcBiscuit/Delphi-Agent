from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import uuid

from app.config import WORKSPACES_DIR
from app.workspace import WorkspaceError, WorkspaceManager

_ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_COVER_FILENAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}\.(?:svg|png|jpg|jpeg|webp)$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 7 个真正可直接游玩/使用的预置社区精选作品（桌面+移动端双端自适应，接入 DelphiGame/DelphiApp SDK）
# ---------------------------------------------------------------------------
_SEED_SCHEMA_VERSION = 2

_SEED_GOMOKU_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>奥林匹斯联机五子棋</title><style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#1B1612;color:#F6EFE2;font-family:system-ui,-apple-system,sans-serif;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:12px}
.app{display:flex;flex-direction:row;align-items:center;justify-content:center;gap:18px;max-width:860px;width:100%}
.board-wrap{position:relative;display:flex;flex-direction:column;align-items:center;gap:8px;flex-shrink:0}
canvas{background:linear-gradient(145deg,#E7D3AD,#C9AA78);border:2px solid #9A7844;border-radius:12px;box-shadow:0 12px 32px rgba(0,0,0,.42);width:min(86vw,56vh,400px);height:min(86vw,56vh,400px);touch-action:manipulation;cursor:pointer}
.panel{width:270px;max-width:90vw;background:#261F19;border:1px solid rgba(216,178,102,.28);border-radius:14px;padding:14px;display:flex;flex-direction:column;gap:10px}
.hd{display:flex;align-items:center;justify-content:space-between;gap:8px}.title{font-size:15px;font-weight:700;color:#F7EBD3}.badge{font-size:11px;padding:2px 8px;border-radius:999px;background:rgba(216,178,102,.16);color:#E5BE6E;border:1px solid rgba(216,178,102,.32)}
.status{font-size:12.5px;padding:8px 10px;border-radius:9px;background:#1C1612;border:1px solid rgba(255,255,255,.08);color:#EFE3CC;line-height:1.45}
.sec{display:flex;flex-direction:column;gap:7px;padding-top:6px;border-top:1px solid rgba(255,255,255,.07)}
.sec-lbl{font-size:11px;color:#B5A48B;letter-spacing:.03em}
.row{display:flex;gap:6px}
input{flex:1;min-width:0;background:#17120E;color:#FAF3E6;border:1px solid rgba(216,178,102,.3);border-radius:8px;padding:7px 9px;font-size:13px;text-transform:uppercase;letter-spacing:.14em;outline:none}
input:focus{border-color:#E5BE6E}
button{background:#352B23;color:#F7EEDB;border:1px solid rgba(216,178,102,.28);padding:7px 11px;border-radius:8px;cursor:pointer;font-size:12px;font-weight:600;transition:filter .15s;white-space:nowrap}
button:hover{filter:brightness(1.12)}button.pri{background:#8C3B2B;border-color:#A84B39;color:#FFFDF8}button.gold{background:#B58A3A;border-color:#D2A856;color:#1D1610}
.room-box{display:none;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px;border-radius:9px;background:rgba(66,99,72,.22);border:1px solid rgba(120,175,130,.38)}
.room-code{font-family:ui-monospace,monospace;font-size:18px;font-weight:800;letter-spacing:.18em;color:#BCE5C3}
.foot{display:flex;justify-content:space-between;font-size:11.5px;color:#B5A48B}
@media (max-width:700px){.app{flex-direction:column;gap:10px}.panel{width:min(92vw,400px);padding:11px;gap:8px}canvas{width:min(90vw,46vh,360px);height:min(90vw,46vh,360px)}}
</style></head><body>
<div class="app">
  <div class="board-wrap">
    <canvas id="cv" width="420" height="420"></canvas>
  </div>
  <div class="panel">
    <div class="hd"><span class="title">奥林匹斯五子棋</span><span id="modeTag" class="badge">单人 AI</span></div>
    <div id="status" class="status">黑子先行 · 点击棋盘落子，或在下方创建双人联机房间</div>
    <div class="sec">
      <div class="sec-lbl">双人跨设备在线对战</div>
      <div id="roomBox" class="room-box"><div><div style="font-size:10px;color:#9DC7A5">房间号（发给好友加入）</div><div id="codeTxt" class="room-code">----</div></div><button id="copyBtn" type="button">复制</button></div>
      <div class="row"><button id="createBtn" class="gold" style="flex:1">创建房间</button><button id="leaveBtn" style="display:none">退出房间</button></div>
      <div class="row"><input id="codeInp" maxlength="6" placeholder="4位房间号"><button id="joinBtn" class="pri">加入房间</button></div>
    </div>
    <div class="sec">
      <div class="row"><button id="rematchBtn" style="flex:1">重新开局</button><button id="aiBtn" style="flex:1">切回单人 AI</button></div>
    </div>
    <div class="foot"><span>累计胜场：<b id="winsEl" style="color:#E5BE6E">0</b> 胜</span><span id="roleEl">你执黑子</span></div>
  </div>
</div>
<script>
const N=15,cv=document.getElementById('cv'),ctx=cv.getContext('2d'),PAD=22,STEP=(420-PAD*2)/(N-1);
let board,turn,winner,winLine,lastMove,mode='ai',myColor=1,roomCode='',oppOnline=false,wins=0;
const statusEl=document.getElementById('status'),modeTag=document.getElementById('modeTag'),roomBox=document.getElementById('roomBox'),codeTxt=document.getElementById('codeTxt'),roleEl=document.getElementById('roleEl'),winsEl=document.getElementById('winsEl'),leaveBtn=document.getElementById('leaveBtn');
function loadWins(){try{wins=+localStorage.getItem('delphi_gomoku_wins')||0}catch(_){}winsEl.textContent=wins;if(window.DelphiApp&&window.DelphiApp.storage){window.DelphiApp.storage.get('wins',wins).then(v=>{const n=Number(v)||0;if(n>wins){wins=n;winsEl.textContent=wins;try{localStorage.setItem('delphi_gomoku_wins',wins)}catch(_){}}}).catch(()=>{})}}
function recordWin(){wins+=1;winsEl.textContent=wins;try{localStorage.setItem('delphi_gomoku_wins',wins)}catch(_){}if(window.DelphiApp&&window.DelphiApp.storage)window.DelphiApp.storage.set('wins',wins).catch(()=>{});if(window.DelphiGame)window.DelphiGame.submitScore(wins,{unit:'胜'}).catch(()=>{})}
function resetBoard(syncRemote){board=Array.from({length:N},()=>Array(N).fill(0));turn=1;winner=0;winLine=null;lastMove=null;updateStatus();draw();if(syncRemote&&mode==='online'&&window.DelphiGame)window.DelphiGame.room.send({kind:'reset'}).catch(()=>{})}
function updateStatus(){
  roleEl.textContent=myColor===1?'你执黑子':'你执白子';
  if(winner){statusEl.textContent=(winner===1?'黑子':'白子')+'五子连珠获胜！点击「重新开局」再来一盘';return}
  if(mode==='online'){
    if(!oppOnline){statusEl.textContent='已创建房间 '+roomCode+'，把房间号发给好友（或新开一页加入）即可实时对战';return}
    statusEl.textContent=(turn===myColor?'轮到你落子':'等待对手落子…')+'（'+(turn===1?'黑子':'白子')+'回合）';
  }else{statusEl.textContent=turn===1?'轮到你落子（黑子）':'AI 思考中…'}
}
function draw(){
  ctx.clearRect(0,0,420,420);ctx.strokeStyle='rgba(78,56,30,.62)';ctx.lineWidth=1;
  for(let i=0;i<N;i++){const p=PAD+i*STEP;ctx.beginPath();ctx.moveTo(PAD,p);ctx.lineTo(420-PAD,p);ctx.moveTo(p,PAD);ctx.lineTo(p,420-PAD);ctx.stroke()}
  [[3,3],[3,11],[7,7],[11,3],[11,11]].forEach(([r,c])=>{ctx.fillStyle='#5A4022';ctx.beginPath();ctx.arc(PAD+c*STEP,PAD+r*STEP,3.2,0,Math.PI*2);ctx.fill()});
  for(let r=0;r<N;r++)for(let c=0;c<N;c++){const v=board[r][c];if(!v)continue;const x=PAD+c*STEP,y=PAD+r*STEP;const g=ctx.createRadialGradient(x-4,y-4,2,x,y,12);
    if(v===1){g.addColorStop(0,'#5C544B');g.addColorStop(.5,'#231F1B');g.addColorStop(1,'#0B0908')}else{g.addColorStop(0,'#FFF');g.addColorStop(.7,'#EFE6D6');g.addColorStop(1,'#BFB098')}
    ctx.fillStyle=g;ctx.beginPath();ctx.arc(x,y,STEP*.44,0,Math.PI*2);ctx.fill();
    if(lastMove&&lastMove[0]===r&&lastMove[1]===c){ctx.strokeStyle='#E5B955';ctx.lineWidth=2;ctx.stroke()}}
  if(winLine){ctx.strokeStyle='#E8B955';ctx.lineWidth=4;ctx.lineCap='round';ctx.beginPath();ctx.moveTo(PAD+winLine[0][1]*STEP,PAD+winLine[0][0]*STEP);ctx.lineTo(PAD+winLine[1][1]*STEP,PAD+winLine[1][0]*STEP);ctx.stroke()}
}
function checkWin(r,c,col){
  const dirs=[[0,1],[1,0],[1,1],[1,-1]];
  for(const[dr,dc]of dirs){let pts=[[r,c]];for(let s=1;s<5;s++){const nr=r+dr*s,nc=c+dc*s;if(nr>=0&&nr<N&&nc>=0&&nc<N&&board[nr][nc]===col)pts.push([nr,nc]);else break}
    for(let s=1;s<5;s++){const nr=r-dr*s,nc=c-dc*s;if(nr>=0&&nr<N&&nc>=0&&nc<N&&board[nr][nc]===col)pts.unshift([nr,nc]);else break}
    if(pts.length>=5){winLine=[pts[0],pts[pts.length-1]];return true}}
  return false
}
function place(r,c,col,isLocal){
  if(winner||board[r][c])return false;
  board[r][c]=col;lastMove=[r,c];
  if(checkWin(r,c,col)){winner=col;if((mode==='ai'&&col===1)||(mode==='online'&&col===myColor))recordWin()}else{turn=col===1?2:1}
  updateStatus();draw();
  if(isLocal&&mode==='online'&&window.DelphiGame)window.DelphiGame.room.send({kind:'move',r,c,col}).catch(()=>{});
  return true
}
function aiEval(r,c,col){let sc=0;for(const[dr,dc]of[[0,1],[1,0],[1,1],[1,-1]]){let cnt=1,open=0;for(const sg of[1,-1]){for(let s=1;s<5;s++){const nr=r+dr*s*sg,nc=c+dc*s*sg;if(nr<0||nr>=N||nc<0||nc>=N)break;if(board[nr][nc]===col)cnt++;else{if(board[nr][nc]===0)open++;break}}}
  if(cnt>=5)sc+=100000;else if(cnt===4&&open===2)sc+=15000;else if(cnt===4&&open===1)sc+=2600;else if(cnt===3&&open===2)sc+=1200;else if(cnt===3&&open===1)sc+=180;else if(cnt===2&&open===2)sc+=90;else sc+=cnt*8}return sc}
function aiTurn(){if(winner||mode!=='ai'||turn!==2)return;let best=-1,br=7,bc=7;for(let r=0;r<N;r++)for(let c=0;c<N;c++){if(board[r][c])continue;const s=aiEval(r,c,2)*1.12+aiEval(r,c,1)-(Math.abs(r-7)+Math.abs(c-7));if(s>best){best=s;br=r;bc=c}}place(br,bc,2,false)}
cv.addEventListener('pointerdown',e=>{
  if(winner)return;if(mode==='online'&&(!oppOnline||turn!==myColor))return;if(mode==='ai'&&turn!==1)return;
  const rect=cv.getBoundingClientRect(),x=(e.clientX-rect.left)*(420/rect.width),y=(e.clientY-rect.top)*(420/rect.height);
  const c=Math.round((x-PAD)/STEP),r=Math.round((y-PAD)/STEP);
  if(r>=0&&r<N&&c>=0&&c<N&&place(r,c,mode==='online'?myColor:1,true)&&mode==='ai'&&!winner)setTimeout(aiTurn,240);
});
function enterOnline(info){
  mode='online';roomCode=info.room_code||info.roomCode||'';myColor=info.is_host?1:2;oppOnline=(info.players||[]).length>=2;
  modeTag.textContent='联机 '+roomCode;roomBox.style.display='flex';codeTxt.textContent=roomCode;leaveBtn.style.display='';resetBoard(false);
}
function leaveOnline(){if(window.DelphiGame)window.DelphiGame.room.leave().catch(()=>{});mode='ai';roomCode='';oppOnline=false;myColor=1;modeTag.textContent='单人 AI';roomBox.style.display='none';leaveBtn.style.display='none';resetBoard(false)}
document.getElementById('createBtn').onclick=async()=>{if(!window.DelphiGame){statusEl.textContent='当前离线环境不支持联机';return}statusEl.textContent='正在创建房间…';try{const info=await window.DelphiGame.room.create({maxPlayers:2});enterOnline(info)}catch(e){statusEl.textContent='建房失败：'+e.message}};
document.getElementById('joinBtn').onclick=async()=>{const code=document.getElementById('codeInp').value.trim().toUpperCase();if(!code){statusEl.textContent='请先输入 4 位房间号';return}if(!window.DelphiGame)return;statusEl.textContent='正在加入 '+code+'…';try{const info=await window.DelphiGame.room.join(code);enterOnline(info)}catch(e){statusEl.textContent='加入失败：'+e.message}};
document.getElementById('copyBtn').onclick=()=>{if(!roomCode)return;navigator.clipboard?.writeText(roomCode).then(()=>{document.getElementById('copyBtn').textContent='已复制';setTimeout(()=>document.getElementById('copyBtn').textContent='复制',1400)}).catch(()=>{})};
leaveBtn.onclick=leaveOnline;
document.getElementById('aiBtn').onclick=leaveOnline;
document.getElementById('rematchBtn').onclick=()=>resetBoard(true);
if(window.DelphiGame&&window.DelphiGame.room){
  window.DelphiGame.room.on('player_joined',d=>{oppOnline=(d.players||[]).length>=2;updateStatus()});
  window.DelphiGame.room.on('player_left',d=>{oppOnline=(d.players||[]).length>=2;statusEl.textContent='对手已离开房间，可继续等待或切回单人 AI'});
  window.DelphiGame.room.on('game_msg',d=>{const p=d&&d.payload;if(!p)return;if(p.kind==='move')place(p.r,p.c,p.col,false);else if(p.kind==='reset')resetBoard(false)});
  window.DelphiGame.room.on('disconnected',()=>{if(mode==='online'){oppOnline=false;statusEl.textContent='联机连接已断开'}});
}
loadWins();resetBoard(false);
</script></body></html>"""

_SEED_SNAKE_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>星际霓虹贪吃蛇</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#12131a;color:#eef2ff;font-family:system-ui,sans-serif;min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:12px}
.hud{display:flex;gap:12px;font-size:13.5px;align-items:center;flex-wrap:wrap;justify-content:center}.pill{background:#1e2230;border:1px solid #303750;padding:5px 12px;border-radius:999px}
canvas{background:#0b0d14;border:2px solid #2e3857;border-radius:12px;box-shadow:0 0 30px rgba(80,140,255,.18);width:min(360px,56vh,90vw);height:min(360px,56vh,90vw);touch-action:none}
.btns{display:flex;gap:8px}button{background:#252b40;color:#eef2ff;border:1px solid #3c4669;padding:6px 13px;border-radius:8px;cursor:pointer;font-size:12.5px}
button:hover{background:#313954}.pad{display:grid;grid-template-columns:repeat(3,48px);gap:6px;margin-top:2px}.pad button{height:38px;font-weight:700}
.hint{font-size:11.5px;color:#8f9bb8}
@media (hover:hover) and (pointer:fine){.pad{display:none}}
</style></head><body>
<div class="hud"><span class="pill">得分 <b id="sc">0</b></span><span class="pill">最高 <b id="hi">0</b></span><button id="rst">重新开始</button></div>
<canvas id="c" width="360" height="360"></canvas>
<div class="hint">方向键 / WASD 转向 · 空格暂停或重开</div>
<div class="pad"><div></div><button onclick="dir(0,-1)">↑</button><div></div><button onclick="dir(-1,0)">←</button><button onclick="dir(0,1)">↓</button><button onclick="dir(1,0)">→</button></div>
<script>
const cv=document.getElementById('c'),ctx=cv.getContext('2d'),G=18,S=20;
let snake,food,dx,dy,nx,ny,score,over,started,hi=0;try{hi=+localStorage.getItem('delphi_seed_snake_hi')||0}catch(_){}
document.getElementById('hi').textContent=hi;
function spawn(){do{food={x:Math.floor(Math.random()*G),y:Math.floor(Math.random()*G)}}while(snake.some(s=>s.x===food.x&&s.y===food.y))}
function init(){snake=[{x:9,y:9},{x:8,y:9},{x:7,y:9}];dx=1;dy=0;nx=1;ny=0;score=0;over=false;started=false;document.getElementById('sc').textContent=0;spawn()}
function dir(x,y){if(over)return;if(!started){started=true;if(x===-1&&y===0)return}else if(x===-dx&&y===-dy)return;nx=x;ny=y}
document.addEventListener('keydown',e=>{const c=e.code||'',k=e.key||'';if(['ArrowUp','ArrowDown','ArrowLeft','ArrowRight','Space',' '].includes(c)||['ArrowUp','ArrowDown','ArrowLeft','ArrowRight',' '].includes(k))e.preventDefault();if(c==='ArrowUp'||c==='KeyW'||k==='ArrowUp'||k==='w'||k==='W')dir(0,-1);else if(c==='ArrowDown'||c==='KeyS'||k==='ArrowDown'||k==='s'||k==='S')dir(0,1);else if(c==='ArrowLeft'||c==='KeyA'||k==='ArrowLeft'||k==='a'||k==='A')dir(-1,0);else if(c==='ArrowRight'||c==='KeyD'||k==='ArrowRight'||k==='d'||k==='D')dir(1,0);else if(c==='Space'||k===' '){if(over)init();else started=!started}});
document.getElementById('rst').onclick=()=>{init();started=true};
function step(){if(started&&!over){dx=nx;dy=ny;const h={x:snake[0].x+dx,y:snake[0].y+dy};
if(h.x<0||h.y<0||h.x>=G||h.y>=G||snake.some(s=>s.x===h.x&&s.y===h.y)){over=true;if(score>0&&window.DelphiGame)window.DelphiGame.submitScore(score,{unit:'分'}).catch(()=>{})}else{snake.unshift(h);if(h.x===food.x&&h.y===food.y){score+=10;document.getElementById('sc').textContent=score;if(score>hi){hi=score;try{localStorage.setItem('delphi_seed_snake_hi',hi)}catch(_){}document.getElementById('hi').textContent=hi;if(window.DelphiGame)window.DelphiGame.submitScore(score,{unit:'分'}).catch(()=>{})}spawn()}else snake.pop()}}
ctx.fillStyle='#0b0d14';ctx.fillRect(0,0,360,360);
ctx.strokeStyle='#151a28';for(let i=0;i<=G;i++){ctx.beginPath();ctx.moveTo(i*S,0);ctx.lineTo(i*S,360);ctx.moveTo(0,i*S);ctx.lineTo(360,i*S);ctx.stroke()}
ctx.fillStyle='#f4b942';ctx.beginPath();ctx.arc(food.x*S+10,food.y*S+10,7,0,Math.PI*2);ctx.fill();
snake.forEach((s,i)=>{ctx.fillStyle=i===0?'#6ee7b7':'#34d399';ctx.fillRect(s.x*S+2,s.y*S+2,S-4,S-4)});
if(!started&&!over){ctx.fillStyle='rgba(11,13,20,.58)';ctx.fillRect(0,0,360,360);ctx.fillStyle='#eef2ff';ctx.font='bold 18px system-ui';ctx.textAlign='center';ctx.fillText('按方向键 / WASD 或空格开始',180,185)}
if(over){ctx.fillStyle='rgba(11,13,20,.72)';ctx.fillRect(0,0,360,360);ctx.fillStyle='#fff';ctx.font='bold 22px system-ui';ctx.textAlign='center';ctx.fillText('游戏结束 · 按空格重开',180,185)}}
init();setInterval(step,125);
</script></body></html>"""

_SEED_2048_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>古卷 2048</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#f7f2e7;color:#2e251c;font-family:system-ui,sans-serif;min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:12px}
.top{width:min(320px,56vh,88vw);display:flex;justify-content:space-between;align-items:center}.sc{background:#ebe1cf;padding:6px 14px;border-radius:10px;font-size:13px}
button{background:#8c3b2b;color:#fff;border:none;padding:7px 14px;border-radius:8px;cursor:pointer;font-size:13px}
.grid{width:min(320px,56vh,88vw);height:min(320px,56vh,88vw);background:#d6c7ae;border-radius:12px;padding:10px;display:grid;grid-template-columns:repeat(4,1fr);gap:10px;touch-action:none}
.cell{border-radius:8px;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:24px;background:#e8decb;transition:transform .12s}
.hint{font-size:12px;color:#7a6a57}
</style></head><body>
<div class="top"><div class="sc">分数 <b id="s">0</b></div><button onclick="init()">新局</button></div>
<div class="grid" id="g"></div><div class="hint">方向键 / WASD / 手机滑动合并数字</div>
<script>
const C={0:'#e8decb',2:'#fbf6ea',4:'#f3e4c8',8:'#e6b97a',16:'#dc965a',32:'#cf7347',64:'#b94d34',128:'#d9b659',256:'#cfa440',512:'#c0902d',1024:'#a47521',2048:'#8c3b2b'};
let b,sc,sx,sy;
function add(){const e=[];for(let r=0;r<4;r++)for(let c=0;c<4;c++)if(!b[r][c])e.push([r,c]);if(e.length){const[r,c]=e[Math.floor(Math.random()*e.length)];b[r][c]=Math.random()<.9?2:4}}
function draw(){const g=document.getElementById('g');g.innerHTML='';b.flat().forEach(v=>{const d=document.createElement('div');d.className='cell';d.style.background=C[v]||'#2b221a';d.style.color=v>=8?'#fff':'#3a2e22';d.style.fontSize=v>=1000?'18px':'24px';d.textContent=v||'';g.appendChild(d)});document.getElementById('s').textContent=sc}
function slide(row){let a=row.filter(Boolean);for(let i=0;i<a.length-1;i++)if(a[i]===a[i+1]){a[i]*=2;sc+=a[i];a.splice(i+1,1)}while(a.length<4)a.push(0);return a}
function move(d){const old=JSON.stringify(b);for(let i=0;i<4;i++){if(d==='L')b[i]=slide(b[i]);if(d==='R')b[i]=slide([...b[i]].reverse()).reverse();if(d==='U'){const col=slide([0,1,2,3].map(r=>b[r][i]));col.forEach((v,r)=>b[r][i]=v)}if(d==='D'){const col=slide([3,2,1,0].map(r=>b[r][i])).reverse();col.forEach((v,r)=>b[r][i]=v)}}if(JSON.stringify(b)!==old){add();draw();if(sc>0&&window.DelphiGame){clearTimeout(window._dg2048T);window._dg2048T=setTimeout(()=>window.DelphiGame.submitScore(sc,{unit:'分'}).catch(()=>{}),900)}}}
function init(){b=Array.from({length:4},()=>[0,0,0,0]);sc=0;add();add();draw()}
document.addEventListener('keydown',e=>{const mc={ArrowLeft:'L',KeyA:'L',ArrowRight:'R',KeyD:'R',ArrowUp:'U',KeyW:'U',ArrowDown:'D',KeyS:'D'};const mk={ArrowLeft:'L',a:'L',A:'L',ArrowRight:'R',d:'R',D:'R',ArrowUp:'U',w:'U',W:'U',ArrowDown:'D',s:'D',S:'D'};const mv=mc[e.code]||mk[e.key];if(mv){e.preventDefault();move(mv)}});
document.getElementById('g').addEventListener('touchstart',e=>{sx=e.touches[0].clientX;sy=e.touches[0].clientY});
document.getElementById('g').addEventListener('touchend',e=>{const dx=e.changedTouches[0].clientX-sx,dy=e.changedTouches[0].clientY-sy;if(Math.max(Math.abs(dx),Math.abs(dy))>24)move(Math.abs(dx)>Math.abs(dy)?(dx>0?'R':'L'):(dy>0?'D':'U'))});
init();
</script></body></html>"""

_SEED_BRICK_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>雅典娜打砖块</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#191614;color:#f5ebd6;font-family:system-ui,sans-serif;min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:12px}
.bar{width:min(420px,92vw);display:flex;justify-content:space-between;font-size:13px;align-items:center}button{background:#8c3b2b;color:#fff;border:none;padding:5px 12px;border-radius:6px;cursor:pointer}
canvas{background:#231e19;border:1px solid #4d3f2e;border-radius:12px;width:min(420px,92vw);height:auto;aspect-ratio:400/320;touch-action:none}
.hint{font-size:11.5px;color:#a89a84}
</style></head><body>
<div class="bar"><span>得分 <b id="sc">0</b> · 生命 <b id="lf">3</b></span><button onclick="reset()">重置</button></div>
<canvas id="c" width="400" height="320"></canvas>
<div class="hint">鼠标 / 手指拖动或方向键 / A·D 控制挡板</div>
<script>
const cv=document.getElementById('c'),ctx=cv.getContext('2d');let px,bx,by,vx,vy,bricks,sc,lf,submitted=false,keys={};
function reset(){px=160;bx=200;by=240;vx=3.1;vy=-3.2;sc=0;lf=3;submitted=false;bricks=[];const cols=['#c99c4a','#b3663e','#8c3b2b','#5d7a5e'];
for(let r=0;r<4;r++)for(let c=0;c<7;c++)bricks.push({x:18+c*53,y:28+r*24,w:46,h:16,alive:true,col:cols[r]});sync()}
function sync(){document.getElementById('sc').textContent=sc;document.getElementById('lf').textContent=lf}
cv.addEventListener('pointermove',e=>{const r=cv.getBoundingClientRect();px=Math.max(0,Math.min(320,(e.clientX-r.left)*(400/r.width)-40))});
document.addEventListener('keydown',e=>{if(['ArrowLeft','ArrowRight','KeyA','KeyD'].includes(e.code)){e.preventDefault();keys[e.code]=true}});
document.addEventListener('keyup',e=>{delete keys[e.code]});
function loop(){ctx.fillStyle='#231e19';ctx.fillRect(0,0,400,320);
if(keys.ArrowLeft||keys.KeyA)px=Math.max(0,px-6);if(keys.ArrowRight||keys.KeyD)px=Math.min(320,px+6);
const won=bricks.every(b=>!b.alive);
if(lf>0&&!won){bx+=vx;by+=vy;if(bx<7||bx>393)vx=-vx;if(by<7)vy=-vy;
if(by>290&&by<304&&bx>=px&&bx<=px+80){vy=-Math.abs(vy);vx=((bx-(px+40))/40)*4.2}
if(by>325){lf--;sync();bx=200;by=240;vx=3;vy=-3.2}
bricks.forEach(b=>{if(b.alive&&bx>b.x&&bx<b.x+b.w&&by>b.y&&by<b.y+b.h){b.alive=false;vy=-vy;sc+=10;sync()}})}
bricks.forEach(b=>{if(b.alive){ctx.fillStyle=b.col;ctx.fillRect(b.x,b.y,b.w,b.h)}});
ctx.fillStyle='#e5c47a';ctx.fillRect(px,296,80,10);ctx.beginPath();ctx.arc(bx,by,7,0,Math.PI*2);ctx.fillStyle='#fbf7ee';ctx.fill();
if(lf<=0||won){if(!submitted&&sc>0&&window.DelphiGame){submitted=true;window.DelphiGame.submitScore(sc,{unit:'分'}).catch(()=>{})}ctx.fillStyle='rgba(25,22,20,.72)';ctx.fillRect(0,0,400,320);ctx.fillStyle='#f5ebd6';ctx.font='bold 20px system-ui';ctx.textAlign='center';ctx.fillText(lf>0?'全部击破！成绩已记入全服榜':'挑战结束，点重置再战',200,165)}
requestAnimationFrame(loop)}
reset();loop();
</script></body></html>"""

_SEED_MEMORY_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>记忆翻牌神殿</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#faf6ee;color:#2b221a;font-family:system-ui,sans-serif;min-height:100dvh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:12px}
.top{width:min(320px,56vh,88vw);display:flex;justify-content:space-between;align-items:center;font-size:14px}button{background:#2b221a;color:#e5ca8e;border:none;padding:6px 14px;border-radius:8px;cursor:pointer}
.grid{width:min(320px,56vh,88vw);display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.card{aspect-ratio:1;border-radius:10px;border:1px solid #d7c9b1;background:#efe6d4;display:flex;align-items:center;justify-content:center;font-size:24px;font-family:Georgia,serif;cursor:pointer;transition:all .18s;user-select:none}
.card.open{background:#fff;border-color:#b69148;color:#8c3b2b;transform:scale(1.03)}.card.done{background:#eef4ee;border-color:#98b69b;color:#3d5e41}
</style></head><body>
<div class="top"><span>步数 <b id="mv">0</b> · 配对 <b id="mt">0</b>/8</span><button onclick="init()">重洗</button></div>
<div class="grid" id="g"></div>
<script>
const syms=['Α','Ω','Δ','Φ','Ψ','Λ','Σ','Θ'];let deck,open,lock,mv,mt;
function init(){deck=[...syms,...syms].sort(()=>Math.random()-.5);open=[];lock=false;mv=0;mt=0;render()}
function render(){document.getElementById('mv').textContent=mv;document.getElementById('mt').textContent=mt;const g=document.getElementById('g');g.innerHTML='';
deck.forEach((s,i)=>{const d=document.createElement('div');d.className='card';d.dataset.i=i;d.textContent='?';d.onclick=()=>flip(d,i);g.appendChild(d)})}
function flip(el,i){if(lock||el.classList.contains('open')||el.classList.contains('done'))return;
el.classList.add('open');el.textContent=deck[i];open.push({el,i});
if(open.length===2){mv++;document.getElementById('mv').textContent=mv;const[a,b]=open;
if(deck[a.i]===deck[b.i]){a.el.classList.replace('open','done');b.el.classList.replace('open','done');mt++;document.getElementById('mt').textContent=mt;open=[];if(mt===8&&window.DelphiGame)window.DelphiGame.submitScore(mv,{unit:'步',lowerIsBetter:true}).catch(()=>{})}
else{lock=true;setTimeout(()=>{a.el.classList.remove('open');a.el.textContent='?';b.el.classList.remove('open');b.el.textContent='?';open=[];lock=false},650)}}}
init();
</script></body></html>"""

_SEED_POMODORO_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>德尔斐番茄专注钟</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#faf8f3;color:#261f18;font-family:system-ui,sans-serif;min-height:100dvh;display:flex;align-items:center;justify-content:center;padding:16px}
.box{width:min(420px,94vw);background:#fff;border:1px solid #e7dfd1;border-radius:16px;padding:22px;box-shadow:0 8px 24px rgba(38,31,24,.05);text-align:center}
.tabs{display:flex;gap:6px;justify-content:center;margin-bottom:16px}.tabs button{background:#f3ede0;border:none;padding:6px 14px;border-radius:999px;font-size:12px;cursor:pointer;color:#6c5d4b}
.tabs button.on{background:#261f18;color:#f5ebd6}.time{font-size:50px;font-weight:700;letter-spacing:2px;font-variant-numeric:tabular-nums;margin:8px 0 16px}
.ctrl{display:flex;gap:10px;justify-content:center;margin-bottom:18px}.ctrl button{padding:9px 22px;border-radius:10px;border:1px solid #d7cbb6;background:#fff;cursor:pointer;font-size:13px}
.ctrl .go{background:#8c3b2b;border-color:#8c3b2b;color:#fff}.todo{text-align:left;border-top:1px solid #efe7da;padding-top:14px}
.row{display:flex;gap:6px;margin-bottom:10px}input{flex:1;border:1px solid #dfd4c0;border-radius:8px;padding:7px 10px;font-size:13px;outline:none}
ul{list-style:none;display:flex;flex-direction:column;gap:6px;max-height:160px;overflow-y:auto}li{display:flex;align-items:center;gap:8px;font-size:13px;padding:6px 8px;background:#faf7f0;border-radius:8px;cursor:pointer}
li.done{text-decoration:line-through;opacity:.5}
</style></head><body>
<div class="box"><div class="tabs"><button class="on" onclick="setM(25,this)">专注 25 分钟</button><button onclick="setM(5,this)">短休 5 分钟</button></div>
<div class="time" id="t">25:00</div>
<div class="ctrl"><button class="go" id="btn" onclick="toggle()">开始专注</button><button onclick="reset()">重置</button></div>
<div class="todo"><div class="row"><input id="inp" placeholder="写下当前要完成的小目标…"><button onclick="add()" style="background:#261f18;color:#f5ebd6;border:none;border-radius:8px;padding:0 12px;cursor:pointer">添加</button></div><ul id="ul"></ul></div></div>
<script>
let base=1500,left=1500,tid=null,todos=['完成今天的核心开发任务','整理项目演示文档'];
try{const raw=localStorage.getItem('delphi_seed_pomo');if(raw)todos=JSON.parse(raw)}catch(_){}
function persistTodos(){try{localStorage.setItem('delphi_seed_pomo',JSON.stringify(todos))}catch(_){}if(window.DelphiApp&&window.DelphiApp.storage)window.DelphiApp.storage.set('todos',todos).catch(()=>{})}
function fmt(s){return String(Math.floor(s/60)).padStart(2,'0')+':'+String(s%60).padStart(2,'0')}
function sync(){document.getElementById('t').textContent=fmt(left)}
function setM(m,b){clearInterval(tid);tid=null;base=m*60;left=base;document.getElementById('btn').textContent='开始专注';document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('on'));b.classList.add('on');sync()}
function toggle(){if(tid){clearInterval(tid);tid=null;document.getElementById('btn').textContent='继续'}else{document.getElementById('btn').textContent='暂停';tid=setInterval(()=>{if(left>0){left--;sync()}else{clearInterval(tid);tid=null;document.getElementById('btn').textContent='完成'}},1000)}}
function reset(){clearInterval(tid);tid=null;left=base;document.getElementById('btn').textContent='开始专注';sync()}
function renderTodos(){const ul=document.getElementById('ul');ul.innerHTML='';todos.forEach((x,i)=>{const li=document.createElement('li');if(x.startsWith('✓ '))li.className='done';li.textContent=x;li.onclick=()=>{todos[i]=x.startsWith('✓ ')?x.slice(2):'✓ '+x;persistTodos();renderTodos()};ul.appendChild(li)})}
function add(){const v=document.getElementById('inp').value.trim();if(!v)return;todos.unshift(v);document.getElementById('inp').value='';persistTodos();renderTodos()}
sync();renderTodos();
if(window.DelphiApp&&window.DelphiApp.storage){window.DelphiApp.storage.get('todos',null).then(list=>{if(Array.isArray(list)&&list.length){todos=list;renderTodos()}}).catch(()=>{})}
</script></body></html>"""

_SEED_WHEEL_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>今日灵感决策转盘</title><style>
*{box-sizing:border-box;margin:0;padding:0}body{background:#faf8f3;color:#261f18;font-family:system-ui,sans-serif;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;padding:16px}
.wrap{position:relative;display:flex;align-items:center;justify-content:center}.ptr{position:absolute;top:-6px;width:0;height:0;border-left:10px solid transparent;border-right:10px solid transparent;border-top:18px solid #8c3b2b;z-index:2}
button{background:#8c3b2b;color:#fff;border:none;padding:10px 26px;border-radius:999px;font-size:14px;font-weight:600;cursor:pointer}
.res{font-size:16px;font-weight:600;min-height:24px;color:#8c3b2b}
</style></head><body>
<div class="wrap"><div class="ptr"></div><canvas id="c" width="300" height="300"></canvas></div>
<button onclick="spin()">转动转盘</button><div class="res" id="res">点击转动，交给命运决定</div>
<script>
const opts=['日式拉面','轻食沙拉','川味小炒','意面披萨','广式烧腊','火锅冒菜'],cols=['#e8dcc4','#dfd0b2','#d5c39f','#e5d4b4','#d9c7a6','#efe5d2'];
const cv=document.getElementById('c'),ctx=cv.getContext('2d');let ang=0,vel=0;
function draw(){ctx.clearRect(0,0,300,300);const n=opts.length,arc=Math.PI*2/n;
for(let i=0;i<n;i++){const a=ang+i*arc;ctx.beginPath();ctx.moveTo(150,150);ctx.arc(150,150,138,a,a+arc);ctx.fillStyle=cols[i%cols.length];ctx.fill();ctx.strokeStyle='#c7b493';ctx.stroke();
ctx.save();ctx.translate(150,150);ctx.rotate(a+arc/2);ctx.fillStyle='#2b221a';ctx.font='600 13px system-ui';ctx.textAlign='right';ctx.fillText(opts[i],120,5);ctx.restore()}
ctx.beginPath();ctx.arc(150,150,18,0,Math.PI*2);ctx.fillStyle='#261f18';ctx.fill()}
function spin(){if(vel>0.01)return;vel=0.28+Math.random()*0.18;document.getElementById('res').textContent='旋转中…';
(function anim(){ang+=vel;vel*=0.982;draw();if(vel>0.002)requestAnimationFrame(anim);else{const n=opts.length,arc=Math.PI*2/n,norm=((Math.PI*1.5-ang)%(Math.PI*2)+Math.PI*2)%(Math.PI*2);document.getElementById('res').textContent='结果：'+opts[Math.floor(norm/arc)%n]}})()}
draw();
</script></body></html>"""


def _build_seed_comments(seed_id: str, now: str) -> list[dict[str, Any]]:
    presets: dict[str, list[dict[str, Any]]] = {
        "seed-olympus-gomoku": [
            {
                "id": "sc_gomoku_1",
                "author_id": "seed-hypatia",
                "author_name": "Hypatia",
                "author_color": "#2E4A62",
                "content": "点「创建房间」把 4 位房间号发给舍友，手机和电脑直接跨设备联机下棋，延迟超低！",
                "created_at": now,
                "base_likes": 9,
                "likes": [],
            },
            {
                "id": "sc_gomoku_2",
                "author_id": "seed-aurelius",
                "author_name": "Aurelius",
                "author_color": "#8C3B2B",
                "content": "一个人的时候也能切单人 AI 练习，胜场还会自动同步到全服排行榜。",
                "created_at": now,
                "base_likes": 5,
                "likes": [],
            },
        ],
        "seed-neon-snake": [
            {
                "id": "cmt-seed-snake-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-hypatia",
                "author_name": "Hypatia",
                "author_color": "#426348",
                "content": "方向键响应特别跟手，手机上用底部按键也很顺滑！我刚打到 160 分。",
                "created_at": now,
                "base_likes": 5,
                "likes": [],
            },
            {
                "id": "cmt-seed-snake-2",
                "parent_id": "cmt-seed-snake-1",
                "reply_to_name": "Hypatia",
                "author_id": "seed-aurelius",
                "author_name": "Aurelius",
                "author_color": "#3B526B",
                "content": "谢谢试玩！可以点右上角「基于此作品改编」加个穿墙模式试试。",
                "created_at": now,
                "base_likes": 3,
                "likes": [],
            },
        ],
        "seed-parchment-2048": [
            {
                "id": "cmt-seed-2048-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-clio",
                "author_name": "Clio",
                "author_color": "#8D6A2E",
                "content": "羊皮纸色调看着好舒服，玩久了也不刺眼，已经收藏了。",
                "created_at": now,
                "base_likes": 4,
                "likes": [],
            },
        ],
        "seed-athena-brick": [
            {
                "id": "cmt-seed-brick-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-seneca",
                "author_name": "Seneca",
                "author_color": "#63466B",
                "content": "古铜色砖块配反弹角度手感很稳，如果再加多球掉落就更爽了！",
                "created_at": now,
                "base_likes": 3,
                "likes": [],
            },
        ],
        "seed-memory-temple": [
            {
                "id": "cmt-seed-mem-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-socrates",
                "author_name": "Socrates",
                "author_color": "#8C3B2B",
                "content": "用希腊字母做翻牌符号很有 Delphi 的味道，14 步通关！",
                "created_at": now,
                "base_likes": 2,
                "likes": [],
            },
        ],
        "seed-delphi-pomodoro": [
            {
                "id": "cmt-seed-pomo-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-aurelius",
                "author_name": "Aurelius",
                "author_color": "#3B526B",
                "content": "简洁又实用，写作业的时候直接开一个新窗口挂在旁边很合适。",
                "created_at": now,
                "base_likes": 4,
                "likes": [],
            },
        ],
        "seed-decision-wheel": [
            {
                "id": "cmt-seed-wheel-1",
                "parent_id": None,
                "reply_to_name": "",
                "author_id": "seed-hypatia",
                "author_name": "Hypatia",
                "author_color": "#426348",
                "content": "中午纠结吃什么转了一下，直接选中日式拉面，完美解决选择困难症。",
                "created_at": now,
                "base_likes": 3,
                "likes": [],
            },
        ],
    }
    return [dict(c) for c in presets.get(seed_id, [])]


_SEED_CATALOG: list[dict[str, Any]] = [
    {
        "id": "seed-olympus-gomoku",
        "title": "奥林匹斯联机五子棋",
        "description": "支持 4 位房间号跨设备双人在线实时对战，也内置单人 AI 练习与全服胜场排行榜。",
        "category": "game",
        "tag": "双人联机",
        "accent": "#5C4328",
        "cover_url": "/assets/covers/game-gomoku.svg",
        "author_id": "seed-aurelius",
        "author_name": "Aurelius",
        "plays": 142,
        "base_likes": 29,
        "html": _SEED_GOMOKU_HTML,
    },
    {
        "id": "seed-neon-snake",
        "title": "星际霓虹贪吃蛇",
        "description": "支持键盘 WASD / 方向键与手机触控按键的流畅贪吃蛇，自带最高分记录。",
        "category": "game",
        "tag": "街机",
        "accent": "#263344",
        "cover_url": "/assets/covers/game-snake.jpg",
        "author_id": "seed-aurelius",
        "author_name": "Aurelius",
        "plays": 128,
        "base_likes": 24,
        "html": _SEED_SNAKE_HTML,
    },
    {
        "id": "seed-parchment-2048",
        "title": "古卷 2048",
        "description": "羊皮纸暖色系 2048 数字合成，适配桌面键盘和手机端滑动手势。",
        "category": "game",
        "tag": "益智",
        "accent": "#6E4B2A",
        "cover_url": "/assets/covers/game-2048.jpg",
        "author_id": "seed-hypatia",
        "author_name": "Hypatia",
        "plays": 96,
        "base_likes": 19,
        "html": _SEED_2048_HTML,
    },
    {
        "id": "seed-athena-brick",
        "title": "雅典娜打砖块",
        "description": "指针丝滑控制挡板的复古古铜配色打砖块，支持鼠标与触屏拖动。",
        "category": "game",
        "tag": "街机",
        "accent": "#6C3227",
        "cover_url": "/assets/covers/game-brick.jpg",
        "author_id": "seed-archimedes",
        "author_name": "Archimedes",
        "plays": 84,
        "base_likes": 15,
        "html": _SEED_BRICK_HTML,
    },
    {
        "id": "seed-memory-temple",
        "title": "记忆翻牌神殿",
        "description": "希腊字母 4×4 翻牌记忆挑战，记录翻牌步数与实时配对进度。",
        "category": "game",
        "tag": "益智",
        "accent": "#4A3C4C",
        "cover_url": "/assets/covers/game-flip.jpg",
        "author_id": "seed-clio",
        "author_name": "Clio",
        "plays": 71,
        "base_likes": 12,
        "html": _SEED_MEMORY_HTML,
    },
    {
        "id": "seed-delphi-pomodoro",
        "title": "德尔斐番茄专注钟",
        "description": "专注 25 分钟 / 短休 5 分钟计时器与本地持久化待办列表。",
        "category": "app",
        "tag": "效率",
        "accent": "#3C5242",
        "cover_url": "/assets/covers/app-focus.jpg",
        "author_id": "seed-seneca",
        "author_name": "Seneca",
        "plays": 112,
        "base_likes": 21,
        "html": _SEED_POMODORO_HTML,
    },
    {
        "id": "seed-decision-wheel",
        "title": "今日灵感决策转盘",
        "description": "物理减速动效 Canvas 转盘，帮你一秒解决「今天吃什么」。",
        "category": "app",
        "tag": "生活",
        "accent": "#7A5228",
        "cover_url": "/assets/covers/app-wheel.svg",
        "author_id": "seed-socrates",
        "author_name": "Socrates",
        "plays": 65,
        "base_likes": 14,
        "html": _SEED_WHEEL_HTML,
    },
]

_SEED_COVER_MAP = {s["id"]: s["cover_url"] for s in _SEED_CATALOG}

_SEED_AUTHOR_PROFILES: dict[str, dict[str, str]] = {
    "seed-aurelius": {"display_name": "奥勒留", "avatar_color": "#8C3B2B", "avatar_url": "preset:laurel"},
    "seed-hypatia": {"display_name": "希帕提娅", "avatar_color": "#2E4A62", "avatar_url": "preset:owl"},
    "seed-archimedes": {"display_name": "阿基米德", "avatar_color": "#9A7634", "avatar_url": "preset:sun"},
    "seed-clio": {"display_name": "克利俄", "avatar_color": "#5E476B", "avatar_url": "preset:lyre"},
    "seed-seneca": {"display_name": "塞涅卡", "avatar_color": "#426348", "avatar_url": "preset:laurel"},
    "seed-socrates": {"display_name": "苏格拉底", "avatar_color": "#6E4B2A", "avatar_url": "preset:owl"},
}


def get_seed_author_profile(author_id: str) -> dict[str, Any] | None:
    prof = _SEED_AUTHOR_PROFILES.get((author_id or "").strip())
    if not prof:
        return None
    return {
        "id": author_id,
        "display_name": prof["display_name"],
        "avatar_color": prof["avatar_color"],
        "avatar_url": prof["avatar_url"],
        "is_seed": True,
        "can_dm": False,
    }


class MarketManager:
    """Delphi 作品市场管理器（作品、自动封面、评论区互动与通知中心，后端磁盘持久化）。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self.root_dir = Path(root_dir) if root_dir is not None else WORKSPACES_DIR
        self.market_dir = self.root_dir / "_market"
        self.apps_dir = self.market_dir / "apps"
        self.covers_dir = self.market_dir / "covers"
        self.db_path = self.market_dir / "market.json"
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ensure_seeded()

    def _ensure_seeded(self) -> None:
        if self.db_path.is_file():
            return
        now = _now_iso()
        items: list[dict[str, Any]] = []
        for seed in _SEED_CATALOG:
            html_path = self.apps_dir / f"{seed['id']}.html"
            html_path.write_text(seed["html"], encoding="utf-8")
            items.append(
                {
                    "id": seed["id"],
                    "title": seed["title"],
                    "description": seed["description"],
                    "category": seed["category"],
                    "tag": seed["tag"],
                    "accent": seed["accent"],
                    "cover_url": seed["cover_url"],
                    "cover_source": "seed",
                    "author_id": seed["author_id"],
                    "author_name": seed["author_name"],
                    "source_project_id": None,
                    "created_at": now,
                    "updated_at": now,
                    "plays": seed["plays"],
                    "base_likes": seed["base_likes"],
                    "likes": [],
                    "favorites": [],
                    "comments": _build_seed_comments(seed["id"], now),
                    "is_seed": True,
                }
            )
        self._save(
            {
                "seed_version": _SEED_SCHEMA_VERSION,
                "items": items,
                "history": {},
                "notifications": {},
                "notified_users": [],
            }
        )

    def _load(self) -> dict[str, Any]:
        self._ensure_seeded()
        try:
            data = json.loads(self.db_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                dirty = False
                if "items" not in data:
                    data["items"] = []
                    dirty = True
                if "history" not in data:
                    data["history"] = {}
                    dirty = True
                if "notifications" not in data:
                    data["notifications"] = {}
                    dirty = True
                if "notified_users" not in data:
                    data["notified_users"] = []
                    dirty = True

                # 兼容旧版 market.json：自动补全预置封面、初始评论，并在 seed_version 升级时刷新内置种子 HTML 与新预置作品
                now = _now_iso()
                seed_by_id = {s["id"]: s for s in _SEED_CATALOG}
                need_seed_upgrade = int(data.get("seed_version") or 1) < _SEED_SCHEMA_VERSION
                existing_ids: set[str] = set()
                for it in data["items"]:
                    if not isinstance(it, dict):
                        continue
                    sid = it.get("id", "")
                    existing_ids.add(sid)
                    if not it.get("cover_url") and sid in _SEED_COVER_MAP:
                        it["cover_url"] = _SEED_COVER_MAP[sid]
                        it["cover_source"] = "seed"
                        dirty = True
                    if "comments" not in it:
                        it["comments"] = _build_seed_comments(sid, now) if sid in _SEED_COVER_MAP else []
                        dirty = True
                    if need_seed_upgrade and sid in seed_by_id:
                        (self.apps_dir / f"{sid}.html").write_text(seed_by_id[sid]["html"], encoding="utf-8")

                if need_seed_upgrade:
                    new_seeds: list[dict[str, Any]] = []
                    for seed in _SEED_CATALOG:
                        if seed["id"] not in existing_ids:
                            (self.apps_dir / f"{seed['id']}.html").write_text(seed["html"], encoding="utf-8")
                            new_seeds.append(
                                {
                                    "id": seed["id"],
                                    "title": seed["title"],
                                    "description": seed["description"],
                                    "category": seed["category"],
                                    "tag": seed["tag"],
                                    "accent": seed["accent"],
                                    "cover_url": seed["cover_url"],
                                    "cover_source": "seed",
                                    "author_id": seed["author_id"],
                                    "author_name": seed["author_name"],
                                    "source_project_id": None,
                                    "created_at": now,
                                    "updated_at": now,
                                    "plays": seed["plays"],
                                    "base_likes": seed["base_likes"],
                                    "likes": [],
                                    "favorites": [],
                                    "comments": _build_seed_comments(seed["id"], now),
                                    "is_seed": True,
                                }
                            )
                    if new_seeds:
                        data["items"] = new_seeds + data["items"]
                    data["seed_version"] = _SEED_SCHEMA_VERSION
                    dirty = True
                if dirty:
                    self._save(data)
                return data
        except (json.JSONDecodeError, OSError):
            pass
        return {"items": [], "history": {}, "notifications": {}, "notified_users": []}

    def _save(self, data: dict[str, Any]) -> None:
        self.market_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        with self._lock:
            tmp = self.db_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.db_path)

    def _validate_id(self, item_id: str) -> str:
        if not item_id or not _ITEM_ID_RE.match(item_id):
            raise WorkspaceError(f"非法的市场作品 ID: {item_id!r}")
        return item_id

    def _push_notification(
        self,
        data: dict[str, Any],
        *,
        recipient_id: str,
        kind: str,
        actor_id: str,
        actor_name: str,
        actor_color: str = "#8C3B2B",
        item_id: str = "",
        item_title: str = "",
        comment_id: str = "",
        message: str = "",
        snippet: str = "",
    ) -> None:
        if not recipient_id:
            return
        notif_map: dict[str, list[dict[str, Any]]] = data.setdefault("notifications", {})
        user_list = notif_map.setdefault(recipient_id, [])
        user_list.insert(
            0,
            {
                "id": f"ntf-{uuid.uuid4().hex[:10]}",
                "kind": kind,
                "actor_id": actor_id,
                "actor_name": (actor_name or "Delphi 创作者")[:32],
                "actor_color": actor_color or "#8C3B2B",
                "item_id": item_id,
                "item_title": item_title[:48],
                "comment_id": comment_id,
                "message": message[:120],
                "snippet": snippet[:140],
                "read": False,
                "created_at": _now_iso(),
            },
        )
        notif_map[recipient_id] = user_list[:60]

    def _format_item(self, item: dict[str, Any], user_id: str, visited_at: str | None = None) -> dict[str, Any]:
        likes = item.get("likes", [])
        favs = item.get("favorites", [])
        comments = item.get("comments", [])
        return {
            "id": item["id"],
            "title": item.get("title", "未命名作品"),
            "description": item.get("description", ""),
            "category": item.get("category", "game"),
            "tag": item.get("tag", "原创"),
            "accent": item.get("accent", "#5D4B3A"),
            "cover_url": item.get("cover_url") or "",
            "cover_source": item.get("cover_source") or "",
            "author_id": item.get("author_id", ""),
            "author_name": item.get("author_name", "Delphi 创作者"),
            "author_color": item.get("author_color") or _SEED_AUTHOR_PROFILES.get(item.get("author_id", ""), {}).get("avatar_color", "#8C3B2B"),
            "author_avatar": item.get("author_avatar") or _SEED_AUTHOR_PROFILES.get(item.get("author_id", ""), {}).get("avatar_url", ""),
            "is_seed": bool(item.get("is_seed", False)),
            # 仅对作品作者本人暴露内部源项目 ID，避免他人借此关联私有工作区
            "source_project_id": item.get("source_project_id") if (user_id and item.get("author_id") == user_id) else None,
            "created_at": item.get("created_at", ""),
            "updated_at": item.get("updated_at", ""),
            "plays": int(item.get("plays", 0)),
            "likes_count": int(item.get("base_likes", 0)) + len(likes),
            "favorites_count": len(favs),
            "comments_count": len(comments),
            "liked": bool(user_id and user_id in likes),
            "favorited": bool(user_id and user_id in favs),
            "is_mine": bool(user_id and item.get("author_id") == user_id),
            "has_icon_png": (self.covers_dir / f"{item['id']}_icon.png").is_file(),
            "play_url": f"/market-play/{item['id']}/",
            "visited_at": visited_at,
        }

    def save_cover_svg(self, item_id: str, svg_content: str) -> str:
        clean_id = self._validate_id(item_id)
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        path = self.covers_dir / f"{clean_id}.svg"
        path.write_text(svg_content, encoding="utf-8")
        return f"/api/market/covers/{clean_id}.svg?v={int(time.time())}"

    def save_cover_icon_png(self, item_id: str, data_url_or_b64: str) -> bool:
        """校验并保存前端从封面 SVG 渲染出的 512x512 真实封面 PNG，用作 PWA 手机/电脑桌面图标。"""
        clean_id = self._validate_id(item_id)
        raw_str = (data_url_or_b64 or "").strip()
        if not raw_str:
            return False
        if "," in raw_str and raw_str.lower().startswith("data:image/png;base64,"):
            raw_str = raw_str.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(raw_str, validate=True)
        except Exception:
            return False
        if len(raw_bytes) < 64 or len(raw_bytes) > 700 * 1024:
            return False
        if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            return False
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        target = self.covers_dir / f"{clean_id}_icon.png"
        tmp = target.with_suffix(".png.tmp")
        tmp.write_bytes(raw_bytes)
        os.replace(tmp, target)
        return True

    def get_cover_icon_png_path(self, item_id: str) -> Path | None:
        try:
            clean_id = self._validate_id(item_id)
        except WorkspaceError:
            return None
        target = (self.covers_dir / f"{clean_id}_icon.png").resolve()
        if target.parent == self.covers_dir.resolve() and target.is_file():
            return target
        return None

    def get_cover_svg_text(self, item_id: str) -> str | None:
        try:
            clean_id = self._validate_id(item_id)
        except WorkspaceError:
            return None
        target = (self.covers_dir / f"{clean_id}.svg").resolve()
        if target.parent == self.covers_dir.resolve() and target.is_file():
            return target.read_text(encoding="utf-8")
        return None

    def find_item_by_source_project(self, project_id: str) -> dict[str, Any] | None:
        if not project_id:
            return None
        data = self._load()
        item = next((it for it in data.get("items", []) if it.get("source_project_id") == project_id), None)
        return dict(item) if item else None

    def get_cover_path(self, filename: str) -> Path:
        if not filename or not _COVER_FILENAME_RE.match(filename):
            raise WorkspaceError("非法的封面文件名")
        target = (self.covers_dir / filename).resolve()
        if target.parent != self.covers_dir.resolve() or not target.is_file():
            raise FileNotFoundError("封面图不存在")
        return target

    def list_items(
        self,
        *,
        user_id: str = "",
        tab: str = "recommend",
        q: str = "",
        category: str = "all",
    ) -> list[dict[str, Any]]:
        data = self._load()
        items: list[dict[str, Any]] = data.get("items", [])
        history_map: dict[str, list[dict[str, str]]] = data.get("history", {})
        user_hist = history_map.get(user_id, []) if user_id else []
        hist_lookup = {h["item_id"]: h["visited_at"] for h in user_hist if isinstance(h, dict) and "item_id" in h}

        query = (q or "").strip().lower()
        cat = (category or "all").strip().lower()

        filtered: list[dict[str, Any]] = []
        if tab == "history":
            item_by_id = {it["id"]: it for it in items}
            for rec in user_hist:
                it = item_by_id.get(rec.get("item_id", ""))
                if not it:
                    continue
                if cat in {"game", "app"} and it.get("category") != cat:
                    continue
                if query and query not in f"{it.get('title','')} {it.get('description','')} {it.get('author_name','')} {it.get('tag','')}".lower():
                    continue
                filtered.append(self._format_item(it, user_id, visited_at=rec.get("visited_at")))
            return filtered

        for it in items:
            if tab == "mine" and (not user_id or it.get("author_id") != user_id):
                continue
            if tab == "favorites" and (not user_id or user_id not in it.get("favorites", [])):
                continue
            if tab == "likes" and (not user_id or user_id not in it.get("likes", [])):
                continue
            if cat in {"game", "app"} and it.get("category") != cat:
                continue
            if query and query not in f"{it.get('title','')} {it.get('description','')} {it.get('author_name','')} {it.get('tag','')}".lower():
                continue
            filtered.append(self._format_item(it, user_id, visited_at=hist_lookup.get(it["id"])))

        if tab == "recommend":
            filtered.sort(key=lambda x: (not x["is_mine"], -(x["likes_count"] * 3 + x["plays"])))
        else:
            filtered.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return filtered

    def get_item(self, item_id: str, user_id: str = "") -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        return self._format_item(item, user_id)

    def publish_from_workspace(
        self,
        workspace_mgr: WorkspaceManager,
        *,
        project_id: str,
        author_id: str,
        author_name: str,
        title: str = "",
        description: str = "",
        category: str = "game",
        tag: str = "原创",
        cover_svg: str | None = None,
        cover_source: str = "",
        target_item_id: str | None = None,
        publish_as_new: bool = False,
    ) -> dict[str, Any]:
        code = workspace_mgr.read_code(project_id, with_line_numbers=False)
        if not code.strip():
            raise FileNotFoundError("当前项目尚未生成可发布的作品代码")
        meta = workspace_mgr.get_meta(project_id)
        data = self._load()
        items: list[dict[str, Any]] = data.get("items", [])

        clean_cat = category if category in {"game", "app"} else (meta.get("mode") if meta.get("mode") in {"game", "app"} else "game")
        clean_title = (title or meta.get("title") or "未命名作品").strip()[:48]
        clean_desc = (description or "由 Delphi · Pythia 构建的在线互动作品，点击即可直接试玩。").strip()[:160]
        clean_author = (author_name or "Delphi 创作者").strip()[:32]
        clean_tag = (tag or ("小游戏" if clean_cat == "game" else "应用")).strip()[:12]
        now = _now_iso()

        existing: dict[str, Any] | None = None
        if target_item_id and not publish_as_new:
            clean_tid = self._validate_id(target_item_id)
            existing = next((it for it in items if it["id"] == clean_tid), None)
            if not existing:
                raise FileNotFoundError("目标市场作品不存在")
            if existing.get("author_id") != author_id:
                raise WorkspaceError("仅作品发布者可以更新该作品")
        elif not publish_as_new:
            existing = next(
                (it for it in items if it.get("source_project_id") == project_id and it.get("author_id") == author_id),
                None,
            )

        is_update = existing is not None
        if existing:
            item_id = existing["id"]
            existing.update(
                {
                    "title": clean_title,
                    "description": clean_desc,
                    "category": clean_cat,
                    "tag": clean_tag,
                    "author_name": clean_author,
                    "source_project_id": project_id,
                    "updated_at": now,
                }
            )
            target = existing
        else:
            item_id = f"mkt-{uuid.uuid4().hex[:10]}"
            accents = ["#3C5242", "#6C3227", "#2B3A4D", "#6E4B2A", "#4A3C4C", "#5B4A36"]
            target = {
                "id": item_id,
                "title": clean_title,
                "description": clean_desc,
                "category": clean_cat,
                "tag": clean_tag,
                "accent": accents[len(items) % len(accents)],
                "cover_url": "",
                "cover_source": "",
                "author_id": author_id,
                "author_name": clean_author,
                "source_project_id": project_id,
                "created_at": now,
                "updated_at": now,
                "plays": 1,
                "base_likes": 0,
                "likes": [],
                "favorites": [],
                "comments": [],
                "is_seed": False,
            }
            items.insert(0, target)

        if cover_svg:
            target["cover_url"] = self.save_cover_svg(item_id, cover_svg)
            target["cover_source"] = cover_source or "auto"

        html_path = self.apps_dir / f"{item_id}.html"
        html_path.write_text(code, encoding="utf-8")

        self._push_notification(
            data,
            recipient_id=author_id,
            kind="publish",
            actor_id="system-delphi",
            actor_name="Delphi 市场",
            actor_color="#B68E40",
            item_id=item_id,
            item_title=clean_title,
            message="作品已更新（保留全部赞与评论）" if is_update else "作品已自动生成封面并上架市场",
            snippet=f"《{clean_title}》最新版本已同步至社区市场",
        )
        self._save(data)
        formatted = self._format_item(target, author_id)
        formatted["is_update"] = is_update
        return formatted

    def find_existing_for_project(self, project_id: str, author_id: str) -> dict[str, Any] | None:
        if not project_id or not author_id:
            return None
        data = self._load()
        item = next(
            (it for it in data.get("items", []) if it.get("source_project_id") == project_id and it.get("author_id") == author_id),
            None,
        )
        return self._format_item(item, author_id) if item else None

    def open_for_edit(
        self,
        workspace_mgr: WorkspaceManager,
        *,
        item_id: str,
        author_id: str,
    ) -> dict[str, Any]:
        """作者从「我的发布」一键回到工作区编辑更新：原项目仍在则直接打开，否则自动拉回可编辑项目并重新绑定。"""
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data.get("items", []) if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        if item.get("author_id") != author_id:
            raise WorkspaceError("仅作品发布者可以编辑更新该作品")

        src_pid = str(item.get("source_project_id") or "").strip()
        if src_pid:
            try:
                if workspace_mgr.can_access_project(src_pid, author_id):
                    return {"project_id": src_pid, "item_id": clean_id, "reused": True}
            except (WorkspaceError, FileNotFoundError):
                pass

        html = self.get_item_html(clean_id)
        meta = workspace_mgr.create_project(
            title=item.get("title", "未命名作品"),
            mode=item.get("category", "game"),
            owner_id=author_id,
        )
        new_pid = meta["id"]
        workspace_mgr.write_code(new_pid, html, summary=f"从市场拉回编辑《{item.get('title', '未命名作品')}》")
        workspace_mgr.append_message(
            new_pid,
            "assistant",
            f"已为你载入已发布作品 **《{item.get('title', '未命名作品')}》** 的线上版本。改完后点右上角「发布」，即可原地更新市场作品（原有赞、收藏与评论都会保留）。",
        )
        item["source_project_id"] = new_pid
        self._save(data)
        return {"project_id": new_pid, "item_id": clean_id, "reused": False}

    def list_items_by_author(self, author_id: str, viewer_id: str = "") -> list[dict[str, Any]]:
        clean_aid = (author_id or "").strip()
        if not clean_aid:
            return []
        data = self._load()
        items = [it for it in data.get("items", []) if it.get("author_id") == clean_aid]
        items.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
        return [self._format_item(it, viewer_id) for it in items]

    def update_item_cover(self, item_id: str, author_id: str, cover_svg: str, cover_source: str = "ai") -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        if item.get("author_id") != author_id:
            raise WorkspaceError("仅作品发布者可以更换封面")
        item["cover_url"] = self.save_cover_svg(clean_id, cover_svg)
        item["cover_source"] = cover_source
        item["updated_at"] = _now_iso()
        self._save(data)
        return self._format_item(item, author_id)

    def unpublish(self, item_id: str, author_id: str) -> bool:
        clean_id = self._validate_id(item_id)
        data = self._load()
        items: list[dict[str, Any]] = data.get("items", [])
        idx = next((i for i, it in enumerate(items) if it["id"] == clean_id), -1)
        if idx == -1:
            return False
        if items[idx].get("author_id") != author_id:
            raise WorkspaceError("仅作品发布者可以下架该作品")
        items.pop(idx)
        html_path = self.apps_dir / f"{clean_id}.html"
        if html_path.is_file():
            html_path.unlink()
        cover_path = self.covers_dir / f"{clean_id}.svg"
        if cover_path.is_file():
            cover_path.unlink()
        self._save(data)
        return True

    def list_all_items_admin(self) -> list[dict[str, Any]]:
        data = self._load()
        items: list[dict[str, Any]] = data.get("items", [])
        likes_map: dict[str, list[str]] = data.get("likes", {})
        result: list[dict[str, Any]] = []
        for it in items:
            iid = it["id"]
            liked_users = likes_map.get(iid, [])
            result.append(
                {
                    "id": iid,
                    "title": it.get("title", "未命名作品"),
                    "description": it.get("description", ""),
                    "category": it.get("category", "game"),
                    "author_id": it.get("author_id", ""),
                    "author_name": it.get("author_name", "匿名"),
                    "is_seed": bool(it.get("is_seed", False)),
                    "plays": int(it.get("plays", 0) or 0),
                    "likes": int(it.get("base_likes", 0) or 0) + len(liked_users),
                    "comments_count": len(it.get("comments", []) or []),
                    "cover_url": it.get("cover_url", ""),
                    "created_at": it.get("created_at", ""),
                }
            )
        result.sort(key=lambda x: (x["is_seed"], x["created_at"]), reverse=False)
        # 用户发布排在最前，按创建时间倒序；内置种子作品排在后面
        user_items = sorted([x for x in result if not x["is_seed"]], key=lambda x: x["created_at"], reverse=True)
        seed_items = [x for x in result if x["is_seed"]]
        return user_items + seed_items

    def admin_unpublish(self, item_id: str) -> bool:
        clean_id = self._validate_id(item_id)
        data = self._load()
        items: list[dict[str, Any]] = data.get("items", [])
        idx = next((i for i, it in enumerate(items) if it["id"] == clean_id), -1)
        if idx == -1:
            return False
        items.pop(idx)
        html_path = self.apps_dir / f"{clean_id}.html"
        if html_path.is_file():
            html_path.unlink()
        cover_path = self.covers_dir / f"{clean_id}.svg"
        if cover_path.is_file():
            cover_path.unlink()
        self._save(data)
        return True

    def toggle_like(
        self,
        item_id: str,
        user_id: str,
        *,
        actor_name: str = "Delphi 创作者",
        actor_color: str = "#8C3B2B",
    ) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        if not user_id:
            raise WorkspaceError("缺少用户标识")
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        likes: list[str] = item.setdefault("likes", [])
        if user_id in likes:
            likes.remove(user_id)
        else:
            likes.append(user_id)
            if item.get("author_id") and item["author_id"] != user_id:
                self._push_notification(
                    data,
                    recipient_id=item["author_id"],
                    kind="item_like",
                    actor_id=user_id,
                    actor_name=actor_name,
                    actor_color=actor_color,
                    item_id=clean_id,
                    item_title=item.get("title", ""),
                    message=f"{actor_name} 赞了你的作品",
                    snippet=f"《{item.get('title', '')}》收获了新的赞",
                )
        self._save(data)
        return self._format_item(item, user_id)

    def toggle_favorite(
        self,
        item_id: str,
        user_id: str,
        *,
        actor_name: str = "Delphi 创作者",
        actor_color: str = "#8C3B2B",
    ) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        if not user_id:
            raise WorkspaceError("缺少用户标识")
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        favs: list[str] = item.setdefault("favorites", [])
        if user_id in favs:
            favs.remove(user_id)
        else:
            favs.append(user_id)
            if item.get("author_id") and item["author_id"] != user_id:
                self._push_notification(
                    data,
                    recipient_id=item["author_id"],
                    kind="item_favorite",
                    actor_id=user_id,
                    actor_name=actor_name,
                    actor_color=actor_color,
                    item_id=clean_id,
                    item_title=item.get("title", ""),
                    message=f"{actor_name} 收藏了你的作品",
                    snippet=f"《{item.get('title', '')}》已被加入收藏夹",
                )
        self._save(data)
        return self._format_item(item, user_id)

    def record_visit(self, item_id: str, user_id: str) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        item["plays"] = int(item.get("plays", 0)) + 1
        now = _now_iso()
        if user_id:
            hist_map: dict[str, list[dict[str, str]]] = data.setdefault("history", {})
            user_hist = [h for h in hist_map.get(user_id, []) if h.get("item_id") != clean_id]
            user_hist.insert(0, {"item_id": clean_id, "visited_at": now})
            hist_map[user_id] = user_hist[:50]
        self._save(data)
        return self._format_item(item, user_id, visited_at=now)

    def get_item_html(self, item_id: str) -> str:
        clean_id = self._validate_id(item_id)
        html_path = self.apps_dir / f"{clean_id}.html"
        if not html_path.is_file():
            raise FileNotFoundError("作品文件不存在")
        return html_path.read_text(encoding="utf-8")

    def remix_to_workspace(
        self,
        workspace_mgr: WorkspaceManager,
        item_id: str,
        owner_id: str = "",
    ) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        html = self.get_item_html(clean_id)
        meta = workspace_mgr.create_project(
            title=f"{item.get('title', '作品')}（复刻）",
            mode=item.get("category", "game"),
            owner_id=owner_id,
        )
        workspace_mgr.write_code(meta["id"], html, summary=f"从市场复刻《{item.get('title', '')}》")
        return workspace_mgr.get_project(meta["id"])

    # -----------------------------------------------------------------------
    # 作品评论区与评论互动（发表 / 楼中楼回复 / 评论点赞 / 排序 / 删除）
    # -----------------------------------------------------------------------
    def _format_comment(self, cmt: dict[str, Any], item: dict[str, Any], user_id: str) -> dict[str, Any]:
        likes = cmt.get("likes", [])
        item_owner = item.get("author_id", "")
        cmt_author = cmt.get("author_id", "")
        return {
            "id": cmt["id"],
            "parent_id": cmt.get("parent_id"),
            "reply_to_name": cmt.get("reply_to_name") or "",
            "author_id": cmt_author,
            "author_name": cmt.get("author_name") or "Delphi 创作者",
            "author_color": cmt.get("author_color") or "#8C3B2B",
            "author_avatar": cmt.get("author_avatar") or "",
            "is_author": bool(item_owner and cmt_author == item_owner),
            "is_mine": bool(user_id and cmt_author == user_id),
            "can_delete": bool(user_id and (cmt_author == user_id or item_owner == user_id)),
            "content": cmt.get("content", ""),
            "created_at": cmt.get("created_at", ""),
            "likes_count": int(cmt.get("base_likes", 0)) + len(likes),
            "liked": bool(user_id and user_id in likes),
        }

    def list_comments(self, item_id: str, *, user_id: str = "", sort: str = "hot") -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")

        raw_comments: list[dict[str, Any]] = item.get("comments", [])
        roots: list[dict[str, Any]] = []
        replies_by_parent: dict[str, list[dict[str, Any]]] = {}

        for raw in raw_comments:
            formatted = self._format_comment(raw, item, user_id)
            pid = formatted["parent_id"]
            if pid:
                replies_by_parent.setdefault(pid, []).append(formatted)
            else:
                formatted["replies"] = []
                roots.append(formatted)

        for root in roots:
            reps = replies_by_parent.get(root["id"], [])
            reps.sort(key=lambda r: r.get("created_at", ""))
            root["replies"] = reps

        if sort == "new":
            roots.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        else:
            roots.sort(
                key=lambda r: (r["likes_count"] * 2 + len(r["replies"]), r.get("created_at", "")),
                reverse=True,
            )

        return {
            "item_id": clean_id,
            "total_count": len(raw_comments),
            "comments": roots,
        }

    def add_comment(
        self,
        item_id: str,
        *,
        user_id: str,
        author_name: str,
        author_color: str = "#8C3B2B",
        author_avatar: str = "",
        content: str,
        parent_id: str | None = None,
        reply_to_comment_id: str | None = None,
    ) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        if not user_id:
            raise WorkspaceError("缺少用户标识")
        clean_content = (content or "").strip()
        if not clean_content:
            raise WorkspaceError("评论内容不能为空")
        if len(clean_content) > 500:
            clean_content = clean_content[:500]

        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")

        comments: list[dict[str, Any]] = item.setdefault("comments", [])
        resolved_parent_id: str | None = None
        reply_to_name = ""
        reply_target_author_id = ""

        lookup_id = reply_to_comment_id or parent_id
        if lookup_id:
            target_cmt = next((c for c in comments if c["id"] == lookup_id), None)
            if not target_cmt:
                raise FileNotFoundError("回复的原评论不存在")
            resolved_parent_id = target_cmt.get("parent_id") or target_cmt["id"]
            reply_to_name = target_cmt.get("author_name") or "Delphi 创作者"
            reply_target_author_id = target_cmt.get("author_id") or ""

        clean_author = (author_name or "Delphi 创作者").strip()[:32]
        new_cmt = {
            "id": f"cmt-{uuid.uuid4().hex[:10]}",
            "parent_id": resolved_parent_id,
            "reply_to_name": reply_to_name,
            "author_id": user_id,
            "author_name": clean_author,
            "author_color": author_color or "#8C3B2B",
            "author_avatar": author_avatar or "",
            "content": clean_content,
            "created_at": _now_iso(),
            "base_likes": 0,
            "likes": [],
        }
        comments.append(new_cmt)

        notified_ids: set[str] = set()
        # 1. 回复通知：提醒被回复的评论作者
        if reply_target_author_id and reply_target_author_id != user_id:
            self._push_notification(
                data,
                recipient_id=reply_target_author_id,
                kind="reply",
                actor_id=user_id,
                actor_name=clean_author,
                actor_color=author_color,
                item_id=clean_id,
                item_title=item.get("title", ""),
                comment_id=new_cmt["id"],
                message=f"{clean_author} 回复了你的评论",
                snippet=clean_content,
            )
            notified_ids.add(reply_target_author_id)

        # 2. 作品评论通知：提醒作品作者（避免重复发）
        item_owner = item.get("author_id") or ""
        if item_owner and item_owner != user_id and item_owner not in notified_ids:
            self._push_notification(
                data,
                recipient_id=item_owner,
                kind="comment",
                actor_id=user_id,
                actor_name=clean_author,
                actor_color=author_color,
                item_id=clean_id,
                item_title=item.get("title", ""),
                comment_id=new_cmt["id"],
                message=f"{clean_author} 评论了你的作品《{item.get('title', '')}》",
                snippet=clean_content,
            )

        self._save(data)
        return {
            "comment": self._format_comment(new_cmt, item, user_id),
            "comments_count": len(comments),
        }

    def toggle_comment_like(
        self,
        item_id: str,
        comment_id: str,
        *,
        user_id: str,
        actor_name: str = "Delphi 创作者",
        actor_color: str = "#8C3B2B",
    ) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        if not user_id:
            raise WorkspaceError("缺少用户标识")
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")
        cmt = next((c for c in item.get("comments", []) if c["id"] == comment_id), None)
        if not cmt:
            raise FileNotFoundError("评论不存在")

        likes: list[str] = cmt.setdefault("likes", [])
        if user_id in likes:
            likes.remove(user_id)
        else:
            likes.append(user_id)
            cmt_owner = cmt.get("author_id") or ""
            if cmt_owner and cmt_owner != user_id:
                self._push_notification(
                    data,
                    recipient_id=cmt_owner,
                    kind="comment_like",
                    actor_id=user_id,
                    actor_name=actor_name,
                    actor_color=actor_color,
                    item_id=clean_id,
                    item_title=item.get("title", ""),
                    comment_id=comment_id,
                    message=f"{actor_name} 赞了你的评论",
                    snippet=cmt.get("content", ""),
                )
        self._save(data)
        return {"comment": self._format_comment(cmt, item, user_id)}

    def delete_comment(self, item_id: str, comment_id: str, *, user_id: str) -> dict[str, Any]:
        clean_id = self._validate_id(item_id)
        if not user_id:
            raise WorkspaceError("缺少用户标识")
        data = self._load()
        item = next((it for it in data["items"] if it["id"] == clean_id), None)
        if not item:
            raise FileNotFoundError("市场作品不存在")

        comments: list[dict[str, Any]] = item.get("comments", [])
        target = next((c for c in comments if c["id"] == comment_id), None)
        if not target:
            raise FileNotFoundError("评论不存在")
        if target.get("author_id") != user_id and item.get("author_id") != user_id:
            raise WorkspaceError("仅评论作者或作品发布者可以删除该评论")

        item["comments"] = [c for c in comments if c["id"] != comment_id and c.get("parent_id") != comment_id]
        self._save(data)
        return {"ok": True, "comments_count": len(item["comments"])}

    # -----------------------------------------------------------------------
    # 通知中心（互动通知 / 未读计数 / 已读 / 清空）
    # -----------------------------------------------------------------------
    def list_notifications(self, *, user_id: str, kind: str = "all") -> dict[str, Any]:
        if not user_id:
            return {"notifications": [], "unread_count": 0}
        data = self._load()
        notified_users: list[str] = data.setdefault("notified_users", [])
        notif_map: dict[str, list[dict[str, Any]]] = data.setdefault("notifications", {})

        if user_id not in notified_users:
            notified_users.append(user_id)
            if not notif_map.get(user_id):
                self._push_notification(
                    data,
                    recipient_id=user_id,
                    kind="welcome",
                    actor_id="system-delphi",
                    actor_name="Delphi 通知",
                    actor_color="#8C3B2B",
                    item_id="seed-neon-snake",
                    item_title="星际霓虹贪吃蛇",
                    message="欢迎来到 Delphi 社区",
                    snippet="市场作品的评论、回复与点赞提醒都会实时汇总在这里，点击可直达对应作品。",
                )
            self._save(data)

        all_notifs = list(notif_map.get(user_id, []))
        unread_count = sum(1 for n in all_notifs if not n.get("read"))

        if kind == "comment":
            filtered = [n for n in all_notifs if n.get("kind") in {"comment", "reply"}]
        elif kind == "like":
            filtered = [n for n in all_notifs if n.get("kind") in {"comment_like", "item_like", "item_favorite"}]
        else:
            filtered = all_notifs

        return {"notifications": filtered, "unread_count": unread_count}

    def mark_notifications_read(
        self,
        *,
        user_id: str,
        notification_id: str | None = None,
        mark_all: bool = False,
    ) -> dict[str, Any]:
        if not user_id:
            return {"ok": True, "unread_count": 0}
        data = self._load()
        user_list = data.setdefault("notifications", {}).get(user_id, [])
        changed = False
        for n in user_list:
            if mark_all or (notification_id and n.get("id") == notification_id):
                if not n.get("read"):
                    n["read"] = True
                    changed = True
        if changed:
            self._save(data)
        unread_count = sum(1 for n in user_list if not n.get("read"))
        return {"ok": True, "unread_count": unread_count}

    def clear_notifications(self, *, user_id: str) -> dict[str, Any]:
        if not user_id:
            return {"ok": True, "unread_count": 0}
        data = self._load()
        data.setdefault("notifications", {})[user_id] = []
        self._save(data)
        return {"ok": True, "unread_count": 0}
