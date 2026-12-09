import importlib.util
import io
from pathlib import Path
import sys
import time
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from eth_account import Account
from eth_account.messages import encode_defunct
from hexbytes import HexBytes

sys.path.insert(0,str(Path(__file__).parents[1]))
import app as module

ORIGIN={'Origin':'http://localhost:8800'}

@pytest.fixture
def context(tmp_path):
    root=tmp_path/'inbox';root.mkdir();(root/'notes.txt').write_text('server-only data')
    wallet=Account.create();application=module.create_app(root=root,runtime=tmp_path/'runtime',allowed=[wallet.address])
    with TestClient(application,base_url='http://localhost:8800') as client:
        service=application.state.service
        service.upstream=Mock(return_value={'token':'backend-test-token','expires':int(time.time())+3600})
        yield client,service,wallet,root


def login(client,service,wallet):
    c=client.post('/api/challenge',headers=ORIGIN,json={'address':wallet.address}).json()
    body={'challenge':c['challenge'],'signature':Account.sign_message(encode_defunct(text=c['message']),wallet.key).signature.hex(),'backend_signature':Account.sign_message(encode_defunct(text=c['backend_message']),wallet.key).signature.hex()}
    response=client.post('/api/login',headers=ORIGIN,json=body)
    assert response.status_code==200
    return body


def test_browsing_requires_session(context):
    client,service,wallet,root=context
    assert client.get('/api/files').status_code==401
    login(client,service,wallet)
    assert client.get('/api/files').json()['entries'][0]['name']=='notes.txt'
    cookie=client.cookies.get(module.COOKIE)
    assert cookie and cookie!='backend-test-token'


def test_login_challenge_is_one_use_and_wallet_allowlisted(context):
    client,service,wallet,root=context
    assert client.post('/api/challenge',headers=ORIGIN,json={'address':Account.create().address}).status_code==403
    body=login(client,service,wallet)
    assert client.post('/api/login',headers=ORIGIN,json=body).status_code==401


def test_signature_cannot_impersonate_allowed_wallet(context):
    client,service,wallet,root=context
    c=client.post('/api/challenge',headers=ORIGIN,json={'address':wallet.address}).json()
    wrong=Account.create()
    response=client.post('/api/login',headers=ORIGIN,json={'challenge':c['challenge'],'signature':Account.sign_message(encode_defunct(text=c['message']),wrong.key).signature.hex(),'backend_signature':'0x00'})
    assert response.status_code==401
    service.upstream.assert_not_called()


def test_csrf_and_unexpected_hosts_rejected(context):
    client,service,wallet,root=context
    assert client.post('/api/challenge',json={'address':wallet.address},headers={'Origin':'https://example.com'}).status_code==403
    assert client.post('/api/challenge',json={'address':wallet.address}).status_code==403
    assert client.get('/api/config',headers={'Host':'evil.example'}).status_code==400


@pytest.mark.parametrize('path',['../secret','/etc/passwd','a/../../b','./notes.txt','a//b','notes.txt\x00'])
def test_paths_cannot_escape_approved_root(context,path):
    client,service,wallet,root=context
    with pytest.raises(HTTPException):service.read_file(path)


def test_symlinks_and_non_regular_files_are_rejected(context,tmp_path):
    client,service,wallet,root=context
    (root/'link').symlink_to('/etc/passwd')
    (root/'dirlink').symlink_to(tmp_path,target_is_directory=True)
    import os
    os.mkfifo(root/'fifo')
    for path in ['link','dirlink/inbox/notes.txt','fifo']:
        with pytest.raises(HTTPException):service.read_file(path)
    assert [e['name'] for e in service.listing('')]==['notes.txt']


def test_file_size_limit_leaves_original_intact(context):
    client,service,wallet,root=context
    service.max_bytes=2
    with pytest.raises(HTTPException) as err:service.read_file('notes.txt')
    assert err.value.status_code==413
    assert (root/'notes.txt').read_text()=='server-only data'


def test_job_reads_local_bytes_and_waits_before_next_file(context):
    client,service,wallet,root=context;login(client,service,wallet)
    (root/'second.txt').write_text('second')
    tx={'chainId':20260928,'to':'0x'+'11'*20,'data':'0x1234','gas':21000,'gasPrice':0,'nonce':0,'value':0}
    service.upstream=Mock(return_value={'cid':'testcid','transaction':tx})
    response=client.post('/api/jobs',headers=ORIGIN,json={'paths':['notes.txt','second.txt'],'destination':'/My imports'})
    assert response.status_code==200
    jid=response.json()['id']
    for _ in range(100):
        job=service.job(jid,wallet.address.lower())
        if job['state']=='awaiting_approval':break
        time.sleep(.01)
    assert job['state']=='awaiting_approval' and job['index']==0
    assert job['files'][1]['state']=='queued'
    args=service.upstream.call_args.kwargs
    assert args['files']['file'][1]==b'server-only data'
    assert args['data']['user_address']==wallet.address.lower()
    assert (root/'notes.txt').read_text()=='server-only data'
    assert client.post('/api/jobs',headers=ORIGIN,json={'paths':['notes.txt']}).status_code==409
    assert client.post(f'/api/jobs/{jid}/cancel',headers=ORIGIN).json()['state']=='cancelled'


def test_job_access_is_scoped_to_wallet(context):
    client,service,wallet,root=context
    doc={'id':'example','owner':wallet.address.lower(),'state':'complete','files':[]};service._save(doc)
    with pytest.raises(HTTPException) as err:service.job('example',Account.create().address.lower())
    assert err.value.status_code==404


def test_signatures_match_exact_prepared_transaction(context):
    client,service,wallet,root=context
    tx={'chainId':20260928,'nonce':0,'gas':60000,'gasPrice':0,'value':0,'to':'0x'+'11'*20,'data':'0x1234'}
    raw=Account.sign_transaction(tx,wallet.key).rawTransaction.hex()
    assert service.check_signed(raw,tx,wallet.address.lower()).startswith('0x')
    for changed in [{'data':'0x9876'},{'chainId':1},{'nonce':2},{'to':'0x'+'22'*20}]:
        forged={**tx,**changed}
        bad=Account.sign_transaction(forged,wallet.key).rawTransaction.hex()
        with pytest.raises(HTTPException):service.check_signed(bad,tx,wallet.address.lower())
    with pytest.raises(HTTPException):service.check_signed(raw,tx,Account.create().address.lower())


def test_confirmation_requires_matching_receipt_and_then_completes(context):
    client,service,wallet,root=context
    owner=wallet.address.lower();tx={'to':'0x'+'11'*20,'data':'0x1234','nonce':0}
    doc={'id':'check','owner':owner,'state':'confirming','index':0,'files':[{'path':'notes.txt','state':'confirming','tx_hash':'0xabc','transaction':tx}],'error':None}
    service._save(doc);service.rpc_call=Mock(side_effect=[{'status':'0x1'},{'from':owner,'to':tx['to'],'input':'0xWRONG'}])
    with pytest.raises(HTTPException):service.confirm('check',owner,'token')
    assert service.job('check',owner)['state']=='confirming'
    service.rpc_call=Mock(side_effect=[{'status':'0x1'},{'from':owner,'to':tx['to'],'input':tx['data']}])
    assert service.confirm('check',owner,'token')['state']=='complete'


def test_unmined_and_reverted_transactions_are_not_reported_as_registered(context):
    client,service,wallet,root=context;owner=wallet.address.lower();tx={'to':'0x'+'11'*20,'data':'0x1234','nonce':0}
    service._save({'id':'wait','owner':owner,'state':'confirming','index':0,'files':[{'state':'confirming','tx_hash':'0xabc','transaction':tx}],'error':None})
    service.rpc_call=Mock(side_effect=[None,'0x0'])
    assert service.confirm('wait',owner,'token')['state']=='confirming'
    service.rpc_call=Mock(side_effect=[{'status':'0x0'},{'from':owner,'to':tx['to'],'input':tx['data']}])
    assert service.confirm('wait',owner,'token')['state']=='failed'


def test_real_directory_requires_wallet_allowlist(tmp_path):
    with pytest.raises(RuntimeError,match='IMPORT_ALLOWED_WALLETS'):
        module.create_app(root=tmp_path,runtime=tmp_path/'runtime',allowed=[])


def test_typed_transaction_cannot_add_fees(context):
    client,service,wallet,root=context
    expected={'chainId':20260928,'nonce':0,'gas':60000,'gasPrice':0,'value':0,'to':'0x'+'11'*20,'data':'0x1234'}
    typed={k:v for k,v in expected.items() if k!='gasPrice'}
    typed.update(type=2,maxFeePerGas=0,maxPriorityFeePerGas=0)
    raw=Account.sign_transaction(typed,wallet.key).rawTransaction.hex()
    assert service.check_signed(raw,expected,wallet.address.lower()).startswith('0x')
    typed['maxFeePerGas']=123
    raw=Account.sign_transaction(typed,wallet.key).rawTransaction.hex()
    with pytest.raises(HTTPException):service.check_signed(raw,expected,wallet.address.lower())


def test_expired_challenge_cannot_log_in(context):
    client,service,wallet,root=context
    c=client.post('/api/challenge',headers=ORIGIN,json={'address':wallet.address}).json()
    service.challenges[c['challenge']]['expires']=time.time()-1
    body={'challenge':c['challenge'],'signature':'0x00','backend_signature':'0x00'}
    assert client.post('/api/login',headers=ORIGIN,json=body).status_code==401
    service.upstream.assert_not_called()


def test_jobs_require_session(context):
    client,service,wallet,root=context
    assert client.get('/api/jobs').status_code==401
    assert client.post('/api/jobs',headers=ORIGIN,json={'paths':['notes.txt']}).status_code==401


def test_hidden_files_not_exposed(context):
    client,service,wallet,root=context
    (root/'.env').write_text('hidden sample')
    with pytest.raises(HTTPException):service.read_file('.env')
    assert all(not e['name'].startswith('.') for e in service.listing(''))


def test_restart_does_not_repeat_interrupted_operation(tmp_path):
    root=tmp_path/'source';root.mkdir();runtime=tmp_path/'runtime'
    service=module.Importer(root,runtime,'http://localhost:1','http://localhost:2')
    service._save({'id':'interrupted','owner':'test','state':'importing','index':0,'files':[{'path':'file.txt','state':'importing'}],'error':None})
    service.close()
    service=module.Importer(root,runtime,'http://localhost:1','http://localhost:2')
    try:
        assert service.job('interrupted','test')['state']=='interrupted'
        assert 'restarted' in service.job('interrupted','test')['error']
    finally:service.close()


def test_retry_sends_identical_approved_bytes_and_hides_them_from_ui(context):
    client,service,wallet,root=context;login(client,service,wallet)
    owner=wallet.address.lower()
    tx={'chainId':20260928,'nonce':0,'gas':60000,'gasPrice':0,'value':0,'to':'0x'+'11'*20,'data':'0x1234'}
    raw=Account.sign_transaction(tx,wallet.key).rawTransaction.hex()
    expected_hash=service.check_signed(raw,tx,owner)
    service._save({'id':'retry','owner':owner,'state':'awaiting_approval','index':0,'files':[{'name':'notes.txt','path':'notes.txt','state':'awaiting_approval','transaction':tx}],'error':None})
    service.upstream=Mock(return_value={'tx_hash':expected_hash})
    service.rpc_call=Mock(side_effect=[None,'0x0',None,'0x0',{'status':'0x1'},{'from':owner,'to':tx['to'],'input':tx['data']}])
    response=client.post('/api/jobs/retry/submit',headers=ORIGIN,json={'raw_transaction':raw})
    assert response.status_code==200 and response.json()['state']=='confirming'
    assert '_raw_transaction' not in response.json()['files'][0]
    response=client.post('/api/jobs/retry/resend',headers=ORIGIN)
    assert response.status_code==200 and response.json()['state']=='complete'
    assert [c.kwargs['json']['raw_transaction'] for c in service.upstream.call_args_list]==[raw,raw]
    assert '_raw_transaction' not in client.get('/api/jobs').json()[0]['files'][0]


def test_used_nonce_does_not_stay_waiting_forever(context):
    client,service,wallet,root=context;owner=wallet.address.lower()
    service._save({'id':'nonce','owner':owner,'state':'confirming','index':0,'files':[{'state':'confirming','tx_hash':'0xabc','transaction':{'nonce':0}}],'error':None})
    service.rpc_call=Mock(side_effect=[None,'0x1'])
    result=service.confirm('nonce',owner,'token')
    assert result['state']=='failed' and 'another transaction' in result['error']


def test_restart_preserves_possible_broadcast_as_pending(tmp_path):
    root=tmp_path/'source';root.mkdir();runtime=tmp_path/'runtime'
    service=module.Importer(root,runtime,'http://localhost:1','http://localhost:2')
    service._save({'id':'signed','owner':'test','state':'submitting','index':0,'files':[{'path':'file.txt','state':'submitting','tx_hash':'0x123','_raw_transaction':'0x123'}],'error':None})
    service.close()
    service=module.Importer(root,runtime,'http://localhost:1','http://localhost:2')
    try:assert service.job('signed','test')['state']=='confirming'
    finally:service.close()


def test_health_distinguishes_besu_backend_from_old_app(context):
    client,service,wallet,root=context;login(client,service,wallet)
    service.rpc_call=Mock(return_value=hex(20260928))
    service.upstream=Mock(return_value={'paths':{'/auth/token':{}}})
    assert client.get('/api/health').json()['ok'] is False
    service.upstream=Mock(return_value={'paths':{'/broadcast':{}}})
    assert client.get('/api/health').json()['ok'] is True
