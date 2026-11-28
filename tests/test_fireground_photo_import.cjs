const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('member_tools/fireground_studio/app.js', 'utf8');
const code = source.slice(source.indexOf('function decodePhotoElement('), source.indexOf("$('#importBtn').onclick="));
// Limit evaluation to the importer; later handlers depend on the full editor.
const importer = code.slice(0, code.indexOf("$('#exportBtn').onclick="));
function setup({bitmap, elementResult='success'}={}) {
  const view = {id:'v1',image:'original',effects:[{id:'effect'}]};
  const input = {files:[],value:'selected'};
  const elements = {'#photoInput':input,'#photoBtn':{},'#headerPhotoBtn':{}};
  let snapshots=0, changes=0, revoked=0, closed=0, sceneClicks=0;
  const toasts=[];
  const context = {
    project:{views:[view]}, viewId:'v1', photoLoadSerial:0, images:new Map(),
    $:selector=>elements[selector], view:()=>view,
    snapshot:()=>snapshots++, changed:()=>changes++, toast:s=>toasts.push(s),
    URL:{createObjectURL:()=> 'blob:test', revokeObjectURL:()=>revoked++},
    Image:class { constructor(){this.naturalWidth=4000;this.naturalHeight=2000;} set src(value){queueMicrotask(()=>elementResult==='success'?this.onload():this.onerror());} },
    document:{body:{dataset:{pane:'views'}},querySelector:()=>({click:()=>sceneClicks++}),createElement:()=>({getContext:()=>({fillRect(){},drawImage(){}}),toDataURL:()=> 'data:image/jpeg;base64,test'})},
    matchMedia:()=>({matches:true}),
    createImageBitmap:bitmap===undefined?async()=>({width:4000,height:2000,close:()=>closed++}):bitmap,
    exportName:()=>'',
  };
  vm.createContext(context); vm.runInContext(importer,context);
  return {context,input,view,elements,toasts,counts:()=>({snapshots,changes,revoked,closed,sceneClicks})};
}
async function choose(s,file={name:'camera.heic',type:'',size:10}){s.input.files=[file];await s.input.onchange();}
test('imports a camera-roll image locally and preserves effects',async()=>{
 const s=setup(); await choose(s); assert.equal(s.view.image,'data:image/jpeg;base64,test'); assert.equal(s.view.effects.length,1); assert.deepEqual(s.counts(),{snapshots:1,changes:1,revoked:0,closed:1,sceneClicks:1});
});
test('falls back to image-element decoder and revokes URL',async()=>{
 const s=setup({bitmap:async()=>{throw Error('unsupported')}}); await choose(s); assert.equal(s.view.image,'data:image/jpeg;base64,test'); assert.equal(s.counts().revoked,1);
});
test('stale scenario does not receive a decoded photo',async()=>{
 let finish; const s=setup({bitmap:()=>new Promise(resolve=>finish=resolve)}); const pending=choose(s); s.context.project={views:[{id:'v1',image:'new scenario'}]}; finish({width:10,height:10,close(){}}); await pending; assert.equal(s.view.image,'original'); assert.equal(s.counts().snapshots,0);
});
test('decoder failure revokes URL and leaves photo and history untouched',async()=>{
 const s=setup({bitmap:async()=>{throw Error('unsupported')},elementResult:'failure'}); await choose(s); assert.equal(s.view.image,'original'); assert.equal(s.counts().revoked,1); assert.equal(s.counts().snapshots,0); assert.match(s.toasts[0],/JPEG/);
});
