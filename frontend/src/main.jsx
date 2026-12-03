import React, {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import {PrivyProvider, usePrivy, useWallets, toViemAccount} from '@privy-io/react-auth';
import './style.css';
import {refreshJobs} from './jobs.js';

const bytes = n => n >= 1048576 ? `${(n/1048576).toFixed(1)} MB` : n >= 1024 ? `${(n/1024).toFixed(1)} KB` : `${n || 0} B`;
const short = x => x ? `${x.slice(0,6)}…${x.slice(-4)}` : '';
const names = {queued:'Queued', importing:'Reading & storing', awaiting_approval:'Needs approval', submitting:'Sending signed transaction', confirming:'Confirming on Besu', complete:'Registered', failed:'Needs attention', interrupted:'Interrupted', cancelled:'Cancelled'};
async function api(path, method='GET', body) {
  const res = await fetch(`/api${path}`, {method, credentials:'same-origin', headers: body ? {'Content-Type':'application/json'} : {}, body: body ? JSON.stringify(body) : undefined});
  const data = await res.json();
  if(!res.ok) {const error=new Error(typeof data.detail === 'string' ? data.detail : 'Request failed. Check the local service.');error.status=res.status;throw error;}
  return data;
}
const Icon = ({name, size=20}) => <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{({
 folder:<path d="M3 7V5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v11H3V7Z"/>,
 file:<><path d="M6 3h8l4 4v14H6Z"/><path d="M14 3v5h4M9 12h6m-6 4h5"/></>,
 server:<><rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><path d="M7 6.5h.01M7 17.5h.01M12 6.5h5m-5 11h5"/></>,
 import:<><path d="M12 3v12m-4-4 4 4 4-4M4 15v5h16v-5"/></>,
 grid:<><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></>,
 check:<path d="m5 12 4 4L19 6"/>, lock:<><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/></>,
 clock:<><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></>,
 chevron:<path d="m9 5 7 7-7 7"/>, refresh:<><path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 7a7 7 0 0 1 12-1l2 6M4 12l2 6a7 7 0 0 0 12-1"/></>,
 logout:<><path d="M9 4H4v16h5m6-12 4 4-4 4m-7-4h11"/></>,
})[name] || <circle cx="12" cy="12" r="8"/>}</svg>;

function App({config}) {
 const {ready,authenticated,login,logout}=usePrivy();
 const {wallets}=useWallets(); const wallet=wallets.find(w=>w.walletClientType==='privy') || wallets[0];
 const address=wallet?.address?.toLowerCase();
 const [session,setSession]=useState(null), [tab,setTab]=useState('files'), [path,setPath]=useState(''), [entries,setEntries]=useState([]), [selection,setSelection]=useState({}), [destination,setDestination]=useState('/Server imports'), [jobs,setJobs]=useState([]), [error,setError]=useState(''), [busy,setBusy]=useState(''), [loading,setLoading]=useState(false), [health,setHealth]=useState(null);
 const selected=Object.values(selection), active=jobs.find(j=>['queued','importing','awaiting_approval','confirming','submitting'].includes(j.state));
 useEffect(()=> {let live=true; if(!address){setSession(null);return;} api('/session').then(async s=>{if(!live)return; if(s.address===address)setSession(s);else{await api('/logout','POST');setSession(null);}}).catch(()=>{}); return()=>{live=false;};},[address]);
 const loadFiles=async()=>{if(!session)return;setLoading(true);try{const data=await api(`/files?path=${encodeURIComponent(path)}`);setEntries(data.entries);}catch(e){setError(e.message);if(e.status===401)setSession(null);}finally{setLoading(false);}};
 useEffect(()=>{loadFiles();},[session,path]);
 useEffect(()=>{if(!session)return;let live=true; let polling=false; const poll=async()=>{if(polling)return;polling=true;try{const data=await refreshJobs(api,()=>live);if(live)setJobs(data);}catch(e){if(live){setError(e.message);if(e.status===401)setSession(null);}}finally{polling=false;}};poll();const timer=setInterval(poll,2000);api('/health').then(h=>live&&setHealth(h)).catch(()=>{});return()=>{live=false;clearInterval(timer);};},[session]);
 const perform=async(key,fn)=>{setBusy(key);setError('');try{await fn();}catch(e){setError(e.message);if(e.status===401)setSession(null);}finally{setBusy('');}};
 const signMessage=async message=>{const provider=await wallet.getEthereumProvider();const hex='0x'+Array.from(new TextEncoder().encode(message)).map(x=>x.toString(16).padStart(2,'0')).join('');return provider.request({method:'personal_sign',params:[hex,wallet.address]});};
 const verify=()=>perform('login',async()=>{const c=await api('/challenge','POST',{address});const signature=await signMessage(c.message);const backend_signature=await signMessage(c.backend_message);setSession(await api('/login','POST',{challenge:c.challenge,signature,backend_signature}));});
 const disconnect=()=>perform('logout',async()=>{await api('/logout','POST');setSession(null);setSelection({});setJobs([]);await logout();});
 const toggle=e=>setSelection(s=>{const next={...s};if(next[e.path])delete next[e.path];else next[e.path]=e;return next;});
 const start=()=>perform('import',async()=>{await api('/jobs','POST',{paths:selected.map(e=>e.path),destination});setSelection({});setJobs(await api('/jobs'));setTab('imports');});
 const action=(job,kind)=>perform(job.id,async()=>{await api(`/jobs/${job.id}/${kind}`,'POST');setJobs(await api('/jobs'));});
 const approve=job=>perform(job.id,async()=>{
   const tx={...job.files[job.index].transaction}; if(BigInt(tx.chainId)!==20260928n)throw new Error('Wrong blockchain in prepared transaction.');
   for(const key of ['gas','gasPrice','maxFeePerGas','maxPriorityFeePerGas','nonce','chainId','value'])if(typeof tx[key]==='number')tx[key]='0x'+tx[key].toString(16);
   tx.value=tx.value || '0x0';if(tx.gas && !tx.gasLimit)tx.gasLimit=tx.gas;
   const signer=await toViemAccount({wallet}); const raw_transaction=await signer.signTransaction(tx);
   await api(`/jobs/${job.id}/submit`,'POST',{raw_transaction});setJobs(await api('/jobs'));
 });
 const visibleFiles=entries.filter(e=>!e.directory&&!e.too_large), allSelected=visibleFiles.length>0 && visibleFiles.every(e=>selection[e.path]);
 return <div className="shell">
  <aside className="sidebar">
   <a className="brand" href="/" aria-label="Web3FS"><span className="brandmark">W3</span><span>Web3FS</span></a>
   <nav aria-label="Import navigation">
    <button className={'nav '+(tab==='files'?'active':'')} onClick={()=>setTab('files')}><Icon name="server" size={18}/>Server files</button>
    <button className={'nav '+(tab==='imports'?'active':'')} onClick={()=>setTab('imports')}><Icon name="import" size={18}/>Imports{active&&<span className="nav-badge">1</span>}</button>
   </nav>
   <p className="sidebar-footer">{bytes(config.max_bytes)} per file</p>
  </aside>
  <main>
   <header className="topbar"><span>Server import</span><div className="top-actions">{authenticated?<><span className="wallet">{short(address)||'Connecting…'}</span><button className="icon-button" onClick={disconnect} disabled={!!busy} title="Sign out" aria-label="Sign out"><Icon name="logout" size={19}/></button></>:<button className="button" onClick={login} disabled={!ready}>Sign in</button>}</div></header>
   <section className="workspace">
    <div className="page-heading"><h1>{tab==='files'?'Server files':'Imports'}</h1>{session&&<button className="icon-button" title="Refresh" aria-label="Refresh" disabled={!!busy||loading} onClick={()=>{loadFiles();api('/jobs').then(setJobs).catch(e=>setError(e.message));api('/health').then(setHealth).catch(()=>{});}}><Icon name="refresh" size={19}/></button>}</div>
    {error&&<div className="notice error" role="alert"><span>{error}</span><button className="dismiss" onClick={()=>setError('')} aria-label="Dismiss error">×</button></div>}
    {!session&&<div className="sign-in"><Icon name="lock" size={22}/><div><strong>{authenticated?'Verify access':'Sign in to view server files'}</strong>{authenticated&&<p>Two sign-in messages. No transaction.</p>}</div><button className="button" disabled={!ready||!!busy||(authenticated&&!wallet)} onClick={authenticated?verify:login}>{busy==='login'?'Verifying…':authenticated?'Verify':'Sign in'}</button></div>}
    {session&&health&&!health.ok&&<div className="notice connection"><span>{health.error||'Backend unavailable. Check the running services.'}</span><button className="text-button" disabled={!!busy} onClick={()=>perform('health',async()=>setHealth(await api('/health')))}>Retry</button></div>}
    {tab==='files'?<>
     <div className="file-toolbar"><div className="breadcrumbs"><button onClick={()=>setPath('')} disabled={!session}><Icon name="folder" size={18}/>{session?.root||'Server'}</button>{path.split('/').filter(Boolean).map((p,i)=><React.Fragment key={i}><Icon name="chevron" size={13}/><button onClick={()=>setPath(path.split('/').slice(0,i+1).join('/'))}>{p}</button></React.Fragment>)}</div>{session&&<span className="item-count">{entries.length} items</span>}</div>
     <div className="file-table">
      <div className="file-head"><input type="checkbox" aria-label="Select all available files" disabled={!session||!visibleFiles.length} checked={allSelected} onChange={()=>setSelection(s=>{const n={...s};visibleFiles.forEach(e=>{if(allSelected)delete n[e.path];else n[e.path]=e;});return n;})}/><span>Name</span><span>File size</span><span>Modified</span></div>
      {!session?<div className="empty"><Icon name="folder" size={42}/><p>Your server files appear here after sign-in.</p></div>:loading?<div className="empty"><div className="spinner"/><p>Loading files…</p></div>:entries.length?entries.map(e=><div className={'file-row '+(selection[e.path]?'selected':'')} key={e.path}><input type="checkbox" aria-label={`Select ${e.name}`} disabled={e.directory||e.too_large} checked={!!selection[e.path]} onChange={()=>toggle(e)}/><button className="file-name" onClick={()=>e.directory?setPath(e.path):!e.too_large&&toggle(e)}><span className={'file-icon '+(e.directory?'folder':'')}><Icon name={e.directory?'folder':'file'} size={21}/></span><span>{e.name}{e.too_large&&<small>Over {bytes(config.max_bytes)} limit</small>}</span></button><span>{e.directory?'—':bytes(e.size)}</span><span>{new Date(e.modified*1000).toLocaleDateString(undefined,{month:'short',day:'numeric',year:'numeric'})}</span></div>):<div className="empty"><Icon name="folder" size={42}/><p>No files in this folder.</p></div>}
     </div>
     {active&&<div className="notice active-import"><span>An import is in progress.</span><button className="text-button" onClick={()=>setTab('imports')}>View import</button></div>}
     <div className="import-bar"><div className="selection-total"><strong>{selected.length} selected</strong>{selected.length>0&&<><span>· {bytes(selected.reduce((n,e)=>n+e.size,0))}</span><button className="text-button" onClick={()=>setSelection({})}>Clear</button></>}</div><label className="destination" htmlFor="destination"><span>Destination</span><input id="destination" value={destination} onChange={e=>setDestination(e.target.value)} disabled={!!busy}/></label><button className="button" disabled={!session||!health?.ok||!selected.length||!!busy||!!active} onClick={start}><Icon name="import" size={17}/>{busy==='import'?'Importing…':'Import'}</button></div>
    </>:<div className="jobs">{jobs.length?jobs.map(j=><article className="job" key={j.id}><div className="job-header"><span className="job-icon"><Icon name={j.state==='complete'?'check':'file'} size={23}/></span><div className="job-title"><h2>{j.files.length===1?j.files[0].name:`${j.files.length} files`}</h2><span>{j.files.filter(f=>f.state==='complete').length}/{j.files.length} registered · /{j.destination}</span></div><span className={'status '+j.state}>{names[j.state]||j.state}</span></div><div className="progress"><span style={{width:`${100*j.files.filter(f=>f.state==='complete').length/j.files.length}%`}}/></div>{j.error&&<p className="job-error">{j.error}</p>}<div className="job-actions">{j.state==='awaiting_approval'&&<><button className="button" disabled={!!busy} onClick={()=>approve(j)}>{busy===j.id?'Waiting for wallet…':'Approve'}</button><span>Approve to register on Besu.</span></>}{j.state==='confirming'&&<><button className="button" disabled={!!busy} onClick={()=>action(j,'confirm')}>Check confirmation</button><button className="text-button" disabled={!!busy} onClick={()=>action(j,'resend')}>Retry sending</button></>}{['failed','interrupted'].includes(j.state)&&<button className="button" disabled={!!busy} onClick={()=>action(j,'retry')}>Retry</button>}{['awaiting_approval','failed','interrupted'].includes(j.state)&&<button className="text-button" disabled={!!busy} onClick={()=>action(j,'cancel')}>Cancel</button>}</div><details className="job-details"><summary>Details</summary>{j.files.map(f=><div className="job-file" key={f.path}><span>{f.name}</span><span>{names[f.state]||f.state}</span>{f.cid&&<code title={f.cid}>{f.cid}</code>}</div>)}</details></article>):<div className="empty"><Icon name="import" size={42}/><h2>No imports yet</h2><button className="text-button" onClick={()=>setTab('files')}>Select server files</button></div>}</div>}
   </section>
  </main>
 </div>;
}
async function boot(){try{const cfg=await api('/config');if(!cfg.app_id){createRoot(document.getElementById('root')).render(<div className="setup"><Icon name="server" size={40}/><h1>Server Import</h1><p>Set the public PRIVY_APP_ID in .env, then restart the local service.</p><p>See README.md for the two-minute setup.</p></div>);return;}const chain={id:20260928,name:'DSP Besu',nativeCurrency:{name:'Ether',symbol:'ETH',decimals:18},rpcUrls:{default:{http:['http://127.0.0.1:1']}},testnet:true};createRoot(document.getElementById('root')).render(<PrivyProvider appId={cfg.app_id} config={{loginMethods:['email','google','wallet'],embeddedWallets:{ethereum:{createOnLogin:'users-without-wallets'}},defaultChain:chain,supportedChains:[chain],appearance:{theme:'light',accentColor:'#1A73E8'}}}><App config={cfg}/></PrivyProvider>);}catch{document.getElementById('root').textContent='Local importer could not load. Check its terminal and refresh.';}}
boot();
