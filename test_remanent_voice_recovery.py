"""A quick count must survive a failed recount and loss of the local database."""
from contextlib import closing
import socket

import pytest

import app as backend
import business_operations as operations
import human_approval
import remanent_remote
from test_business_operations import isolated, _owner
from test_count_lifecycle47 import ai, count, operation, start
from test_remanent_remote import remote_store, _product


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("The recovery test must not use a network connection")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(backend, "supabase_enabled", lambda: False)


def _check_progress(db, sid, cid, approval_id=None):
    session = db.execute(
        "SELECT status,inventory_year,conversation_id,created_by,pending_approval_id,voice_state "
        "FROM internal_inventory_count_sessions WHERE session_id=?", (sid,)
    ).fetchone()
    state = "WAIT_APPROVAL" if approval_id else "WAIT_PRODUCT"
    assert tuple(session) == ("OPEN", None, cid, _owner().actor_id, approval_id, state)
    rows = db.execute(
        "SELECT expected_quantity,counted_quantity,difference,status,adjusted_at "
        "FROM internal_inventory_count_items WHERE session_id=? AND product_id=1", (sid,)
    ).fetchall()
    assert [tuple(row) for row in rows] == [(3, 2, -1, "PENDING_ADJUSTMENT", None)]
    assert db.execute("SELECT qty FROM stock WHERE product_id=1").fetchone()[0] == 3


def test_quick_count_recovers_last_saved_observation_after_interruption(remote_store, tmp_path, monkeypatch):
    store, calls = remote_store
    with closing(backend.conn()) as db:
        _product(db)
    cid, opened = start()
    assert opened.status == "SUCCESS"
    sid = opened.data["count_id"]
    observed = count(sid, 2, product=1)
    assert observed.status == "SUCCESS"
    pending = operation("inventory.adjust", {
        "count_session_id": sid, "product_id": 1, "expected_version": observed.data["version"],
        "idempotency_key": "test-pending-adjustment",
    })
    assert pending.status == "PENDING_APPROVAL"
    human_approval.bind(operations, pending.approval_id, cid, _owner(), "test-run")
    operations.set_inventory_count_voice_state(ai(), _owner(), cid, "WAIT_APPROVAL", pending.approval_id)
    revision = store["session:" + sid]["revision"]

    # A failed retry on the same SKU must not supersede the confirmed observation.
    calls["fail"] = True
    writes = calls["persist"]
    assert count(sid, 1, product=1).status != "SUCCESS"
    assert calls["persist"] > writes
    assert store["session:" + sid]["revision"] == revision
    with closing(backend.conn()) as db:
        _check_progress(db, sid, cid, pending.approval_id)

    # Restore the catalogue only. The count must come from the simulated remote store.
    calls["fail"] = False
    reads = calls["select"]
    monkeypatch.setattr(backend, "DB_PATH", str(tmp_path / "after-restart.db"))
    remanent_remote.reset_runtime_state()
    backend.init_db()
    with closing(backend.conn()) as db:
        _product(db)
        assert db.execute("SELECT COUNT(*) FROM internal_inventory_count_sessions").fetchone()[0] == 0

    client = backend.app.test_client()
    with client.session_transaction() as session:
        session.update(admin_authenticated=True, internal_actor_id=_owner().actor_id, csrf_token="test")
    index = client.get("/remanent")
    assert index.status_code == 200
    assert calls["select"] > reads
    with closing(backend.conn()) as db:
        # A lost local approval must not become consent, or block the recovered count.
        _check_progress(db, sid, cid)
    review_url = f"/remanent/{sid}/przeglad"
    resume_url = f"/ai-assistant?spis={sid}"
    html = index.get_data(as_text=True)
    assert review_url in html
    assert resume_url in html
    review = client.get(review_url)
    assert review.status_code == 200
    assert "REMOTE-1" in review.get_data(as_text=True)

    # No chat was restored. Reconnect the original count, even if the request repeats.
    reconnect_url = f"/remanent/{sid}/odzyskaj"
    assert reconnect_url in review.get_data(as_text=True)
    resumed = client.post(reconnect_url, data={"csrf_token": "test"})
    assert resumed.status_code == 302 and resumed.headers["Location"] == resume_url
    with closing(backend.conn()) as db:
        new_cid = db.execute(
            "SELECT conversation_id FROM internal_inventory_count_sessions WHERE session_id=?", (sid,)
        ).fetchone()[0]
    assert new_cid and new_cid != cid
    assert client.post(reconnect_url, data={"csrf_token": "test"}).status_code == 302
    with closing(backend.conn()) as db:
        _check_progress(db, sid, new_cid)
        assert db.execute("SELECT COUNT(*) FROM internal_inventory_count_sessions").fetchone()[0] == 1
    assistant = client.get(resume_url)
    assert assistant.status_code == 200
    page = assistant.get_data(as_text=True)
    assert new_cid in page and "REMOTE-1" in page and "2 szt." in page
