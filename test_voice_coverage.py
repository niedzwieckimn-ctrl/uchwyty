"""End-to-end quick count with real local operations, UI, approval and CSV."""
from contextlib import closing
import csv
import io
import re
import uuid

import pytest

import app as backend
import agent_runtime as runtime
import business_operations as ops
import internal_rbac as rbac
from test_agent_runtime import isolated, owner, tool, respond
from test_business_operations import _actor


@pytest.fixture
def shelf(isolated, monkeypatch):
    monkeypatch.setattr(backend,'maybe_pull_shared_from_supabase',lambda **kwargs: None)
    with closing(backend.conn()) as db:
        db.execute('UPDATE stock SET qty=0')
        db.execute('UPDATE stock SET qty=5 WHERE product_id=1')
        db.execute("INSERT INTO products(id,sku,model,name,created_at) VALUES(907,'CH100-BB-128150','Brink','Brink',?)",
                   (backend.now_iso(),))
        db.execute('INSERT INTO stock(product_id,qty) VALUES(907,12)')
        db.commit()
    opened = runtime.run_agent_turn(owner(),'Robimy remanent',runtime.FakeModelProvider([
        tool('inventory.count.session.start',{}), respond('Rozpoczęto liczenie.')]))
    cid = opened['conversation_id']
    assert opened['status']=='SUCCESS'
    with closing(backend.conn()) as db:
        sid = db.execute('SELECT session_id FROM internal_inventory_count_sessions WHERE conversation_id=?',(cid,)).fetchone()[0]
    client = backend.app.test_client()
    with client.session_transaction() as sess:
        sess.update(admin_authenticated=True, internal_actor_id=owner().actor_id, csrf_token='test')
    def turn(text, spoken=True):
        provider = runtime.FakeModelProvider([])
        result = runtime.run_agent_turn(owner(),text,provider,conversation_id=cid,voice_fast_mode=spoken)
        assert not provider.calls
        assert result['status']=='SUCCESS',result
        return result
    turn('Brink BB 128 mam 12 sztuk')
    return client,sid,cid,turn


def state(sid):
    with closing(backend.conn()) as db:
        return tuple(db.execute("""SELECT status,phase,(SELECT qty FROM stock WHERE product_id=1)
            FROM internal_inventory_count_sessions WHERE session_id=?""",(sid,)).fetchone())


def test_empty_shelf_is_reviewed_then_adjusted_only_on_approval(shelf):
    client,sid,cid,turn = shelf
    review = f'/remanent/{sid}/przeglad'
    report = f'/remanent/{sid}/zmiany.csv'
    ended = turn('koniec remanentu')
    assert review in [a['url'] for a in ended['artifacts']]
    assert '1 SKU' in ended['message']
    assert state(sid)==('OPEN','IN_PROGRESS',5)
    assert 'niepoliczone' in turn('zakończ remanent')['message']
    html = client.get(review).get_data(as_text=True)
    assert 'CH101-BLK-160' in html and 'CH101-BLK-128' not in html
    assert 'Wpisz 0' in html and 'Wznów remanent' in html
    assert len(client.get(report).data.splitlines())==1
    form = client.get(f'/ai-assistant?spis={sid}&produkt=1&zero=1')
    assert form.status_code==200
    assert 'microphone=(self)' in form.headers['Permissions-Policy']
    html = form.get_data(as_text=True)
    assert f'data-count-conversation="{cid}"' in html
    phrase = re.search(r'<textarea[^>]*id="aiInput"[^>]*>(.*?)</textarea>',html).group(1)
    assert phrase=='CH101-BLK-160 mam 0 sztuk'
    assert state(sid)[2]==5
    pending = turn(phrase, spoken=False)
    assert pending['approvals'][0]['to_quantity']==0
    assert review in [a['url'] for a in turn('koniec remanentu')['artifacts']]
    assert state(sid)[2]==5
    assert len(client.get(report).data.splitlines())==1
    turn('tak')
    assert state(sid)[2]==0
    done = turn('koniec remanentu')
    assert 'Remanent zakończony' in done['message']
    assert report in [a['url'] for a in done['artifacts']]
    assert state(sid)[0]=='COMPLETED'
    assert client.get(f'/ai-assistant?spis={sid}').status_code==409
    download = client.get(report)
    assert download.headers['Content-Disposition'].startswith('attachment;')
    lines = list(csv.reader(io.StringIO(download.data.decode('utf-8-sig')),delimiter=';'))
    assert len(lines)==2 and lines[1][1]=='CH101-BLK-160'
    assert lines[1][4:7]==['5','0','-5']
    assert report in client.get('/remanent').get_data(as_text=True)


def test_partial_is_explicit_human_only_and_bound_to_current_list(shelf):
    client,sid,cid,turn = shelf
    decision = f'/remanent/{sid}/decyzja'
    def token():
        html = client.get(f'/remanent/{sid}/przeglad').get_data(as_text=True)
        return re.search(r'name="review_id" value="([a-f0-9]+)"',html).group(1)
    data = dict(action='complete',review_id=token(),partial='yes',csrf_token='test')
    assert client.post(decision,data=data).status_code==409
    data['confirmed']='yes'
    ai = rbac.load_actor_context(rbac.AI_OWNER_ASSISTANT_ACTOR_ID,delegated_by_actor_id=owner().actor_id)
    denied = ops.execute_business_operation(ai,'inventory.count.complete',dict(count_session_id=sid,
            reviewed_omissions=data['review_id'],idempotency_key=str(uuid.uuid4())))
    assert denied.error_code=='UNCOUNTED_STOCK'
    with closing(backend.conn()) as db:
        db.execute('UPDATE stock SET qty=1 WHERE product_id=2')
        db.commit()
    assert client.post(decision,data=data).status_code==409
    assert state(sid)[0]=='OPEN'
    data['review_id']=token()
    assert client.post(decision,data=data).status_code==302
    assert state(sid)==('COMPLETED','PARTIAL',5)
    assert 'częściowy' in client.get('/remanent').get_data(as_text=True)
    assert len(client.get(f'/remanent/{sid}/zmiany.csv').data.splitlines())==1


def test_retake_keep_and_session_ownership(shelf):
    client,sid,cid,turn = shelf
    review = f'/remanent/{sid}/przeglad'
    decision = f'/remanent/{sid}/decyzja'
    turn('Avery 160 mam zero sztuk')
    page = client.get(review).get_data(as_text=True)
    item = re.search(r'name="item_id" value="(\d+)"',page).group(1)
    keep = dict(action='keep_result',item_id=item,csrf_token='test')
    turn('Avery 160 mam 2 sztuki')
    assert client.post(decision,data=keep).status_code==409
    page = client.get(review).get_data(as_text=True)
    keep['item_id']=re.search(r'name="item_id" value="(\d+)"',page).group(1)
    assert client.post(decision,data=keep).status_code==302
    assert state(sid)[2]==5
    assert len(client.get(f'/remanent/{sid}/zmiany.csv').data.splitlines())==1
    other = _actor('HUMAN','OWNER')
    with client.session_transaction() as sess:
        sess['internal_actor_id']=other.actor_id
    assert sid not in client.get('/remanent').get_data(as_text=True)
    for url in (review,f'/remanent/{sid}/zmiany.csv',f'/ai-assistant?spis={sid}'):
        assert client.get(url).status_code==404
    assert client.post(decision,data=keep).status_code==404
    assert client.post(f'/remanent/{sid}/odzyskaj',data={'csrf_token':'test'}).status_code==404


def test_display_is_not_automatically_zeroed(shelf):
    client,sid,cid,turn = shelf
    with closing(backend.conn()) as db:
        db.execute("UPDATE orders SET status='new',order_type='display_stand',warehouse_issued=0 WHERE id=10")
        db.execute("INSERT INTO order_items(order_id,product_id,sku,qty,created_at) VALUES(10,1,'CH101-BLK-160',2,?)",
                   (backend.now_iso(),))
        db.commit()
    html=client.get(f'/remanent/{sid}/przeglad').get_data(as_text=True)
    assert 'Na ekspozytorach 2 szt.' in html and 'zero=1' not in html
    form=client.get(f'/ai-assistant?spis={sid}&produkt=1&zero=1').get_data(as_text=True)
    assert 'CH101-BLK-160 mam 0 sztuk' not in form
    assert 'Na ekspozytorach jest 2 szt.' in form
    refused = turn('Avery 160 mam zero sztuk')
    assert refused['inventory_fast_failure']=='below_display_quantity'
    assert not refused['approvals'] and 'Na ekspozytorach jest 2 szt.' in refused['message']
    turn('tak')
    assert state(sid)[2]==5
    turn('Avery 160 mam 2 sztuki')
    turn('tak')
    assert state(sid)[2]==2


def test_voice_finish_over_chat_http_and_approval_on_screen(shelf,monkeypatch):
    from test_agent_streaming import frames
    client,sid,cid,_ = shelf
    provider = runtime.FakeModelProvider([])
    monkeypatch.setattr(backend,'AGENT_MODEL_PROVIDER',provider)

    def send(message):
        response = client.post('/api/internal/ai/chat', headers={'Accept':'text/event-stream'},
            json={'message':message, 'conversation_id':cid, 'voice_fast_mode':True})
        try:
            events = list(frames(response))
        finally:
            response.close()
        assert events[-1][0]=='done'
        return events[-1][1]

    assert send('koniec remanentu')['artifacts'][0]['url']==f'/remanent/{sid}/przeglad'
    pending = send('Avery 160 mam zero sztuk')['approvals'][0]
    assert state(sid)[2]==5
    response = client.post(f"/api/internal/ai/approvals/{pending['approval_id']}/approve",
                           json={'conversation_id':cid})
    assert response.status_code==200
    assert state(sid)[2]==0
    assert send('koniec remanentu')['artifacts'][0]['url']==f'/remanent/{sid}/zmiany.csv'
    assert not provider.calls


def test_display_assigned_while_waiting_for_approval_is_also_protected(shelf):
    client,sid,cid,turn = shelf
    assert turn('Avery 160 mam zero sztuk')['approvals'][0]['to_quantity']==0
    with closing(backend.conn()) as db:
        db.execute("UPDATE orders SET status='new',order_type='display_stand',warehouse_issued=0 WHERE id=10")
        db.execute("INSERT INTO order_items(order_id,product_id,sku,qty,created_at) VALUES(10,1,'CH101-BLK-160',2,?)",
                   (backend.now_iso(),))
        db.commit()
    assert turn('tak')['inventory_fast_failure']=='adjust_not_saved'
    assert state(sid)[2]==5
    assert len(client.get(f'/remanent/{sid}/zmiany.csv').data.splitlines())==1


def test_annual_review_keeps_the_frozen_scope_and_returns_to_sheet(shelf):
    client,sid,cid,turn = shelf
    with closing(backend.conn()) as db:
        db.execute("UPDATE internal_inventory_count_sessions SET inventory_year=2026 WHERE session_id=?",(sid,))
        db.commit()
    assert 'Roczny spis pozostaje otwarty' in turn('koniec remanentu')['message']
    review = client.get(f'/remanent/{sid}/przeglad').get_data(as_text=True)
    assert 'Wróć do arkusza rocznego' in review and 'CH101-BLK-160' not in review
    assert client.post(f'/remanent/{sid}/decyzja',data=dict(
        csrf_token='test',action='complete',confirmed='yes')).status_code==409
    assert state(sid)[0]=='OPEN'
