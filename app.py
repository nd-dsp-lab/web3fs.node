"""Local server-file importer. File bytes never travel through the browser."""
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import RLock
from urllib.parse import urlparse
import json
import logging
import os
import secrets
import sqlite3
import stat
import time
import uuid

import requests
import rlp
from dotenv import load_dotenv
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_account._utils.legacy_transactions import Transaction
from eth_account._utils.typed_transactions import TypedTransaction
from hexbytes import HexBytes
from eth_utils import keccak
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / '.env')
log = logging.getLogger('server-import')
ACTIVE = ('queued', 'importing', 'awaiting_approval', 'submitting', 'confirming')
COOKIE = 'web3fs_import_session'


class Login(BaseModel):
    challenge: str
    signature: str = Field(max_length=1024)
    backend_signature: str = Field(max_length=1024)


class NewJob(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=100)
    destination: str = Field(default='/Server imports', max_length=512)


class Signed(BaseModel):
    raw_transaction: str = Field(max_length=100000)


def safe_parts(value, allow_empty=False):
    if not isinstance(value, str) or len(value) > 2048 or '\x00' in value:
        raise HTTPException(400, 'Invalid relative path')
    if value == '' and allow_empty:
        return []
    parts = value.split('/')
    if not parts or any(p in ('', '.', '..') or p.startswith('.') for p in parts):
        raise HTTPException(400, 'Use a relative path inside the import directory')
    return parts


class Importer:
    def __init__(self, root, runtime, backend, rpc, allowed=(), max_bytes=16*1024*1024):
        self.root = Path(root).resolve(strict=True)
        self.root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.runtime = Path(runtime); self.runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.backend = backend.rstrip('/'); self.rpc = rpc
        self.allowed = {x.lower() for x in allowed}; self.max_bytes = max_bytes
        self.lock = RLock(); self.sessions = {}; self.challenges = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='local-import')
        self.db = sqlite3.connect(self.runtime/'jobs.sqlite', check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, owner TEXT, document TEXT)')
        # Never repeat a possibly completed storage/broadcast operation after restart.
        for jid, raw in self.db.execute('SELECT id, document FROM jobs').fetchall():
            doc = json.loads(raw)
            if doc['state']=='submitting' and doc['files'][doc['index']].get('tx_hash'):
                doc['state']='confirming'
                doc['error']='Service restarted after signing. Check confirmation before retrying sending.'
                self._save(doc)
            elif doc['state'] in ('queued', 'importing', 'submitting'):
                doc['state'] = 'interrupted'
                doc['error'] = 'Service restarted. Review the current file, then retry preparation.'
                self._save(doc)

    def close(self):
        self.executor.shutdown(wait=True)
        self.db.close(); os.close(self.root_fd)

    def open_path(self, value, directory=False):
        parts = safe_parts(value, allow_empty=directory)
        fd = os.dup(self.root_fd)
        try:
            for i, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if i < len(parts)-1 or directory: flags |= os.O_DIRECTORY
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd); fd = child
            mode = os.fstat(fd).st_mode
            if directory and not stat.S_ISDIR(mode): raise OSError('Not a directory')
            if not directory and not stat.S_ISREG(mode): raise OSError('Not a regular file')
            return fd
        except OSError:
            os.close(fd)
            raise HTTPException(400, 'Path is unavailable; symlinks and special files are not allowed')

    def listing(self, path):
        fd = self.open_path(path, directory=True)
        try:
            entries = []
            with os.scandir(fd) as it:
                for entry in it:
                    if entry.name.startswith('.'): continue
                    try: info = entry.stat(follow_symlinks=False)
                    except OSError: continue
                    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)): continue
                    entries.append({'name': entry.name, 'path': '/'.join(filter(None,[path,entry.name])),
                                    'directory': stat.S_ISDIR(info.st_mode), 'size': info.st_size,
                                    'modified': int(info.st_mtime), 'too_large': info.st_size > self.max_bytes})
            return sorted(entries, key=lambda e:(not e['directory'],e['name'].lower()))
        finally: os.close(fd)

    def read_file(self, path):
        fd = self.open_path(path)
        try:
            if os.fstat(fd).st_size > self.max_bytes: raise HTTPException(413, 'File exceeds the import limit')
            with os.fdopen(fd, 'rb', closefd=False) as stream: content = stream.read(self.max_bytes+1)
            if len(content) > self.max_bytes: raise HTTPException(413, 'File grew beyond the import limit')
            return content
        finally: os.close(fd)

    def upstream(self, method, path, token=None, **kwargs):
        headers = {'x-auth-token':token} if token else {}
        try:
            response = requests.request(method, self.backend+path, headers=headers, timeout=150,
                                        allow_redirects=False, **kwargs)
            data = response.json()
        except (requests.RequestException, ValueError):
            raise HTTPException(502, 'SGX backend is unavailable or returned an invalid response. Check its terminal.')
        if not response.ok:
            raise HTTPException(response.status_code, str(data.get('error') or data.get('detail') or 'Backend request failed')[:500])
        return data

    def rpc_call(self, method, params):
        try:
            data = requests.post(self.rpc, json={'jsonrpc':'2.0','id':1,'method':method,'params':params}, timeout=15).json()
            if 'error' in data: raise ValueError()
            return data['result']
        except (requests.RequestException, ValueError, KeyError):
            raise HTTPException(502, 'Besu RPC is unavailable. Keep the 03 → 06 SSH tunnel open.')

    def _save(self, doc):
        with self.lock:
            self.db.execute('INSERT OR REPLACE INTO jobs VALUES(?,?,?)', (doc['id'],doc['owner'],json.dumps(doc)))
            self.db.commit()

    def job(self, jid, owner):
        with self.lock: row = self.db.execute('SELECT document FROM jobs WHERE id=? AND owner=?',(jid,owner)).fetchone()
        if not row: raise HTTPException(404, 'Import not found')
        return json.loads(row[0])

    def jobs(self, owner):
        with self.lock: rows = self.db.execute('SELECT document FROM jobs WHERE owner=? ORDER BY rowid DESC LIMIT 30',(owner,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def new_job(self, owner, token, body):
        destination = body.destination.strip('/')
        if destination: safe_parts(destination)
        paths = list(dict.fromkeys(body.paths))
        for path in paths:
            fd = self.open_path(path)
            try:
                if os.fstat(fd).st_size > self.max_bytes: raise HTTPException(413, 'A selected file exceeds the import limit')
            finally: os.close(fd)
        with self.lock:
            if any(j['state'] in ACTIVE for j in self.jobs(owner)):
                raise HTTPException(409, 'Finish or cancel the active import first')
            doc={'id':str(uuid.uuid4()),'owner':owner,'created':int(time.time()),'destination':destination,
                 'state':'queued','index':0,'error':None,'files':[{'path':p,'name':PurePosixPath(p).name,'state':'queued'} for p in paths]}
            self._save(doc)
        self.executor.submit(self.prepare, doc['id'], owner, token)
        return doc

    def prepare(self, jid, owner, token):
        doc = self.job(jid, owner)
        try:
            while doc['index'] < len(doc['files']):
                item=doc['files'][doc['index']]; doc['state']=item['state']='importing'; doc['error']=None; self._save(doc)
                content=self.read_file(item['path']);item['size']=len(content)
                data=self.upstream('POST','/upload',token, data={'user_address':owner,'folder_path':doc['destination']},
                                   files={'file':(item['name'],content,'application/octet-stream')})
                if not data.get('cid') or not data.get('transaction'): raise HTTPException(502,'Backend did not return a CID and transaction')
                tx_chain=data['transaction'].get('chainId')
                if (int(tx_chain,16) if isinstance(tx_chain,str) and tx_chain.startswith('0x') else int(tx_chain or 0)) != 20260928:
                    raise HTTPException(502,'Backend prepared a transaction for a different chain; nothing was signed')
                item.pop('_raw_transaction',None);item.pop('tx_hash',None)
                item.update(cid=data['cid'],transaction=data['transaction'],state='awaiting_approval')
                doc['state']='awaiting_approval'; self._save(doc)
                # Prepare only one file at a time: later transactions need the next confirmed nonce.
                return
            doc['state']='complete'; self._save(doc)
        except Exception as exc:
            doc['state']='failed';doc['files'][doc['index']]['state']='failed'
            doc['error']=exc.detail if isinstance(exc,HTTPException) else 'Import failed. Check the importer terminal.'
            self._save(doc);log.warning('Import preparation failed job=%s type=%s',jid,type(exc).__name__)

    def check_signed(self, raw, expected, owner):
        try:
            encoded=HexBytes(raw)
            if Account.recover_transaction(encoded).lower()!=owner: raise ValueError()
            if encoded[0] < 0x80: fields=TypedTransaction.from_bytes(encoded).as_dict()
            else:
                fields=Transaction.from_bytes(encoded).as_dict();fields['chainId']=(fields['v']-35)//2
            integer=lambda x:int(x,16) if isinstance(x,str) and x.startswith('0x') else int(x)
            if fields['chainId'] != 20260928: raise ValueError()
            for key in ['nonce','gas','gasPrice','maxFeePerGas','maxPriorityFeePerGas','value']:
                if integer(fields.get(key,0)) != integer(expected.get(key,0)): raise ValueError()
            if HexBytes(fields['to'])!=HexBytes(expected['to']) or HexBytes(fields['data'])!=HexBytes(expected['data']): raise ValueError()
        except Exception: raise HTTPException(400,'Signed transaction does not match this import, wallet, or Besu chain')
        return '0x'+keccak(encoded).hex()

    def submit(self,jid,owner,token,raw):
        with self.lock:
            doc=self.job(jid,owner)
            if doc['state']!='awaiting_approval': raise HTTPException(409,'This import is not awaiting a signature')
            item=doc['files'][doc['index']];tx_hash=self.check_signed(raw,item['transaction'],owner)
            item.update(tx_hash=tx_hash,state='submitting',_raw_transaction=raw);doc['state']='submitting';doc['error']=None;self._save(doc)
        try:
            result=self.upstream('POST','/broadcast',token,json={'raw_transaction':raw})
            if str(result.get('tx_hash','')).lower()!=tx_hash.lower(): raise HTTPException(502,'Relay returned an unexpected transaction hash')
        except HTTPException as exc:
            # Signed bytes and hash are persisted before sending. A retry can resend only those exact bytes.
            doc['state']=item['state']='confirming'
            doc['error']='Broadcast is not confirmed. Check confirmation before retrying: '+str(exc.detail)
            self._save(doc);return doc
        doc['state']=item['state']='confirming';self._save(doc)
        return self.confirm(jid,owner,token)

    def confirm(self,jid,owner,token):
        with self.lock:
            doc=self.job(jid,owner)
            if doc['state']!='confirming':raise HTTPException(409,'No transaction awaiting confirmation')
            item=doc['files'][doc['index']];receipt=self.rpc_call('eth_getTransactionReceipt',[item['tx_hash']])
            if not receipt:
                current_nonce=int(self.rpc_call('eth_getTransactionCount',[owner,'latest']),16)
                expected_nonce=doc['files'][doc['index']]['transaction']['nonce']
                expected_nonce=int(expected_nonce,16) if isinstance(expected_nonce,str) and expected_nonce.startswith('0x') else int(expected_nonce)
                if current_nonce>expected_nonce:
                    doc['state']=item['state']='failed';doc['error']='Wallet nonce was used by another transaction. Retry preparation.';self._save(doc)
                return doc
            tx=self.rpc_call('eth_getTransactionByHash',[item['tx_hash']]);expected=item['transaction']
            if not tx or tx.get('from','').lower()!=owner or tx.get('to','').lower()!=expected['to'].lower() or tx.get('input','').lower()!=expected['data'].lower():
                raise HTTPException(502,'Receipt does not match this import')
            if int(receipt['status'],16)!=1:
                doc['state']=item['state']='failed';doc['error']='The transaction reverted. The IPFS pin may still exist.';self._save(doc);return doc
            item['state']='complete';doc['index']+=1;doc['error']=None
            doc['state']='complete' if doc['index']==len(doc['files']) else 'queued';self._save(doc)
        if doc['state']=='queued':self.executor.submit(self.prepare,jid,owner,token)
        return doc


    def resend(self,jid,owner,token):
        # First look for the existing hash; do not send another transaction.
        doc=self.confirm(jid,owner,token)
        if doc['state']!='confirming':return doc
        with self.lock:
            doc=self.job(jid,owner)
            if doc['state']!='confirming':return doc
            item=doc['files'][doc['index']];raw=item.get('_raw_transaction')
            if not raw:raise HTTPException(409,'Signed bytes are unavailable; review this job manually')
            self.check_signed(raw,item['transaction'],owner)
            doc['state']=item['state']='submitting';self._save(doc)
        try:
            result=self.upstream('POST','/broadcast',token,json={'raw_transaction':raw})
            if str(result.get('tx_hash','')).lower()!=item['tx_hash'].lower():raise HTTPException(502,'Unexpected relay hash')
            doc['error']=None
        except HTTPException as exc:doc['error']=str(exc.detail)
        doc['state']=item['state']='confirming';self._save(doc)
        return self.confirm(jid,owner,token)


def public_job(doc):
    # An approved raw transaction is a persistent send capability, not UI data.
    return {**doc,'files':[{k:v for k,v in item.items() if not k.startswith('_')} for item in doc['files']]}


def create_app(root=None,runtime=None,backend=None,rpc=None,allowed=None):
    root=Path(root or os.getenv('IMPORT_ROOT',HERE/'samples'))
    allowed=allowed if allowed is not None else [a.strip() for a in os.getenv('IMPORT_ALLOWED_WALLETS','').split(',') if a.strip()]
    if root.resolve()!= (HERE/'samples').resolve() and not allowed:
        raise RuntimeError('Set IMPORT_ALLOWED_WALLETS before exposing a real server directory')
    for a in allowed:
        try: bytes.fromhex(a.removeprefix('0x'))
        except ValueError:raise RuntimeError('Invalid allowed wallet address')
        if len(a)!=42 or not a.startswith('0x'):raise RuntimeError('Invalid allowed wallet address')
    service=Importer(root,runtime or os.getenv('IMPORT_RUNTIME',HERE/'runtime'),backend or os.getenv('WEB3FS_BACKEND_URL','http://127.0.0.1:8091'),rpc or os.getenv('BESU_RPC_URL','http://127.0.0.1:18545'),allowed,int(os.getenv('IMPORT_MAX_BYTES',16*1024*1024)))
    @asynccontextmanager
    async def lifespan(app):
        yield
        service.close()
    app=FastAPI(title='Web3FS Server Import',lifespan=lifespan);app.state.service=service
    app.add_middleware(TrustedHostMiddleware,allowed_hosts=['localhost','127.0.0.1'])

    @app.middleware('http')
    async def origin_guard(request,call_next):
        if request.url.path.startswith('/api/') and request.method not in ['GET','HEAD','OPTIONS']:
            from starlette.responses import JSONResponse
            origin=request.headers.get('origin','')
            if origin!=str(request.base_url).rstrip('/'):
                return JSONResponse({'detail':'Use this local website to make changes'},status_code=403)
        return await call_next(request)

    def session(request):
        entry=service.sessions.get(request.cookies.get(COOKIE,''))
        if not entry or entry['expires']<time.time():raise HTTPException(401,'Sign in to access server files')
        return entry

    @app.get('/api/config')
    def config():
        return {'app_id':os.getenv('PRIVY_APP_ID',''),'chain_id':20260928,'max_bytes':service.max_bytes,'sample':service.root==(HERE/'samples').resolve()}

    @app.get('/api/session')
    def current(request:Request):
        s=session(request);return {'address':s['address'],'root':service.root.name}

    @app.post('/api/challenge')
    def challenge(body:dict,request:Request):
        address=str(body.get('address','')).lower()
        if len(address)!=42:raise HTTPException(400,'Invalid wallet address')
        if service.allowed and address not in service.allowed:raise HTTPException(403,'This wallet is not allowed to read the configured directory')
        now=int(time.time());nonce=secrets.token_urlsafe(24)
        message=f'Web3FS Server Import\nHost: {request.headers["host"]}\nAddress: {address}\nNonce: {nonce}\nTimestamp: {now}'
        backend_message=f'Web3FS sign-in\nAddress: {address}\nTimestamp: {now}'
        with service.lock:
            service.challenges={k:v for k,v in service.challenges.items() if v['expires']>time.time()}
            if len(service.challenges)>1000:raise HTTPException(429,'Too many login attempts')
            service.challenges[nonce]={'address':address,'timestamp':now,'message':message,'expires':now+120}
        return {'challenge':nonce,'message':message,'backend_message':backend_message}

    @app.post('/api/login')
    def login(body:Login,response:Response):
        with service.lock:challenge=service.challenges.pop(body.challenge,None)
        if not challenge or challenge['expires']<time.time():raise HTTPException(401,'Login challenge expired; try again')
        try:recovered=Account.recover_message(encode_defunct(text=challenge['message']),signature=body.signature)
        except Exception:raise HTTPException(401,'Invalid login signature')
        if recovered.lower()!=challenge['address']:raise HTTPException(401,'Signature does not match wallet')
        data=service.upstream('POST','/auth/token',json={'address':recovered,'timestamp':challenge['timestamp'],'signature':body.backend_signature})
        if not data.get('token'):raise HTTPException(502,'Backend did not issue an auth token')
        sid=secrets.token_urlsafe(32);expires=min(time.time()+8*3600,data.get('expires',0))
        service.sessions[sid]={'address':recovered.lower(),'token':data['token'],'expires':expires}
        response.set_cookie(COOKIE,sid,httponly=True,samesite='strict',max_age=int(expires-time.time()))
        return {'address':recovered.lower(),'root':service.root.name}

    @app.post('/api/logout')
    def logout(request:Request,response:Response):
        service.sessions.pop(request.cookies.get(COOKIE,''),None);response.delete_cookie(COOKIE);return {'ok':True}

    @app.get('/api/files')
    def files(request:Request,path:str=''):
        session(request);return {'path':path,'entries':service.listing(path)}

    @app.get('/api/health')
    def health(request:Request):
        session(request)
        try:
            chain=service.rpc_call('eth_chainId',[]);backend=service.upstream('GET','/openapi.json')
            compatible='/broadcast' in backend.get('paths',{})
            ok=int(chain,16)==20260928 and compatible
            return {'ok':ok,'chain_id':int(chain,16),'backend':compatible,
                    'error':None if ok else 'Start the Besu Web3FS backend (with /broadcast) and its matching tunnel.'}
        except HTTPException as exc:return {'ok':False,'error':exc.detail}

    @app.get('/api/jobs')
    def jobs(request:Request):return [public_job(j) for j in service.jobs(session(request)['address'])]

    @app.post('/api/jobs')
    def new_job(body:NewJob,request:Request):
        s=session(request);return service.new_job(s['address'],s['token'],body)

    @app.post('/api/jobs/{jid}/submit')
    def submit(jid:str,body:Signed,request:Request):
        s=session(request);return public_job(service.submit(jid,s['address'],s['token'],body.raw_transaction))

    @app.post('/api/jobs/{jid}/confirm')
    def confirm(jid:str,request:Request):
        s=session(request);return public_job(service.confirm(jid,s['address'],s['token']))

    @app.post('/api/jobs/{jid}/resend')
    def resend(jid:str,request:Request):
        s=session(request);return public_job(service.resend(jid,s['address'],s['token']))

    @app.post('/api/jobs/{jid}/retry')
    def retry(jid:str,request:Request):
        s=session(request)
        with service.lock:
            doc=service.job(jid,s['address'])
            if doc['state'] not in ['failed','interrupted','awaiting_approval']:raise HTTPException(409,'Import cannot be prepared again right now')
            if any(j['id']!=jid and j['state'] in ACTIVE for j in service.jobs(s['address'])):raise HTTPException(409,'Another import is active')
            doc['state']='queued';doc['error']=None;service._save(doc)
        service.executor.submit(service.prepare,jid,s['address'],s['token']);return public_job(doc)

    @app.post('/api/jobs/{jid}/cancel')
    def cancel(jid:str,request:Request):
        s=session(request)
        with service.lock:
            doc=service.job(jid,s['address'])
            if doc['state'] not in ['awaiting_approval','failed','interrupted']:raise HTTPException(409,'Wait for current storage/confirmation to finish')
            doc['state']='cancelled';doc['error']='Cancelled. Already stored files may remain pinned; originals are unchanged.';service._save(doc)
        return public_job(doc)

    dist=HERE/'frontend/dist'
    if (dist/'assets').exists():app.mount('/assets',StaticFiles(directory=dist/'assets'),name='assets')
    @app.get('/')
    def index():
        if not (dist/'index.html').exists():raise HTTPException(503,'Build frontend first: cd frontend && npm ci && npm run build')
        return FileResponse(dist/'index.html')
    return app


app=create_app()
