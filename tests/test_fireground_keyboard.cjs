const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('member_tools/fireground_studio/app.js','utf8');
const start=source.indexOf("document.addEventListener('keydown',ev=>");
const end=source.indexOf("window.addEventListener('beforeunload'",start);
function handler(focused){let callback,plays=0,prevented=0;const context={document:{activeElement:{closest:selector=>focused && (focused!=="summary" || selector.includes("summary"))},addEventListener:(name,fn)=>callback=fn},$:()=>({open:false}),togglePlay:()=>plays++,presenting:false,maskPoints:null,project:{views:[]}};vm.runInNewContext(source.slice(start,end),context);callback({key:' ',preventDefault:()=>prevented++});return {plays,prevented};}
test('space on interactive control is left to the browser',()=>assert.deepEqual(handler(true),{plays:0,prevented:0}));
test('space on disclosure summary is left to the browser',()=>assert.deepEqual(handler('summary'),{plays:0,prevented:0}));
test('space elsewhere toggles playback',()=>assert.deepEqual(handler(false),{plays:1,prevented:1}));
test('candidate code is fetched once and retained in page memory',async()=>{const code=fs.readFileSync('member_tools/fireground_studio/candidate.js','utf8');const start=code.indexOf('let playerSources;'),end=code.indexOf('async function exportCandidate',start);let calls=0;const context={fetch:async()=>{calls++;return {ok:true,text:async()=> 'source'}}};vm.createContext(context);vm.runInContext(code.slice(start,end),context);await context.preparePlayerSources();await context.preparePlayerSources();assert.equal(calls,3);});
