"""Resume the operator's own counts and review them without writing stock."""
from contextlib import closing
import os
import uuid

from flask import abort, redirect, render_template, request, Response, url_for

import business_operations as ops
import inventory_count_lifecycle as lifecycle
from inventory_count_review import changes_csv, missing_products, review_id
from internal_rbac import current_actor_context, require_permission
import remanent_remote
from stock_availability import display_reserved_quantities


def quick_sessions(db, actor_id):
    return [dict(row) for row in db.execute("""
        SELECT s.session_id,s.status,s.created_at,s.completed_at,s.phase,s.conversation_id,
               COUNT(i.item_id) counted,
               SUM(CASE WHEN i.status='PENDING_ADJUSTMENT' THEN 1 ELSE 0 END) pending,
               (SELECT p.sku FROM internal_inventory_count_items last
                LEFT JOIN products p ON p.id=last.product_id WHERE last.session_id=s.session_id
                AND last.status<>'SUPERSEDED' ORDER BY last.item_id DESC LIMIT 1) last_sku
        FROM internal_inventory_count_sessions s
        LEFT JOIN internal_inventory_count_items i ON i.session_id=s.session_id AND i.status<>'SUPERSEDED'
        WHERE s.created_by=? AND s.inventory_year IS NULL AND s.status IN ('OPEN','COMPLETED')
        GROUP BY s.session_id ORDER BY s.status='OPEN' DESC,s.created_at DESC
    """, (actor_id,))]


def _owned(db, sid):
    row = db.execute("""SELECT * FROM internal_inventory_count_sessions
        WHERE session_id=? AND created_by=? AND status IN ('OPEN','COMPLETED')""",
        (sid, current_actor_context().actor_id)).fetchone()
    if not row:
        abort(404)
    return dict(row)


def _observations(db, sid):
    return [dict(row) for row in db.execute("""
        SELECT i.item_id,i.product_id,i.expected_quantity,i.counted_quantity,i.status,i.stock_version,
               i.created_at,p.sku,p.model,p.name
        FROM internal_inventory_count_items i LEFT JOIN products p ON p.id=i.product_id
        WHERE i.session_id=? AND i.status<>'SUPERSEDED' ORDER BY i.item_id DESC
    """, (sid,))]


def _unseen(db, session):
    sid = session['session_id']
    if session['inventory_year'] is None:
        return missing_products(db, sid)
    # A yearly inventory has a frozen scope; do not extend it to new products.
    displays = display_reserved_quantities(db)
    return [dict(row, display_qty=displays.get(row['product_id'], 0)) for row in db.execute("""
        SELECT sn.product_id,sn.sku,sn.model,sn.name,sn.system_stock_at_start qty
        FROM internal_remanent_snapshots sn
        WHERE sn.session_id=? AND sn.system_stock_at_start>0 AND NOT EXISTS (
            SELECT 1 FROM internal_inventory_count_items i WHERE i.session_id=sn.session_id
            AND i.product_id=sn.product_id AND i.status<>'SUPERSEDED')
        ORDER BY sn.sku""", (sid,))]


def _resume_info(db, sid):
    session = _owned(db, sid)
    cid = session['conversation_id']
    active = ops._open_count_session(db, session['created_by'], cid) if cid else None
    if not active or active['session_id'] != sid or session['status'] != 'OPEN':
        abort(409, 'Nie można wznowić tego spisu w tej rozmowie. Otwórz ponownie zakładkę Remanent.')
    items = _observations(db, sid)
    paused = lifecycle.timing(db, sid)['paused']
    info = dict(session_id=sid, conversation_id=cid, inventory_year=session['inventory_year'],
                review_url=url_for('count_review', session_id=sid), paused=paused,
                counted=len(items), pending=sum(i['status']=='PENDING_ADJUSTMENT' for i in items),
                last_sku=items[0]['sku'] if items else '', last_quantity=items[0]['counted_quantity'] if items else None)
    if 'produkt' in request.args and not paused:
        pid = request.args.get('produkt', type=int)
        product = next((p for p in _unseen(db, session) if p['product_id']==pid), None)
        if not product:
            product = next((p for p in items if p['product_id']==pid and p['status']=='PENDING_ADJUSTMENT'), None)
        if not product or not product['sku']:
            abort(409, 'Pozycja zmieniła się. Wróć do przeglądu remanentu.')
        on_display = display_reserved_quantities(db).get(pid, 0)
        qty = product.get('counted_quantity')
        if request.args.get('zero') == '1' and not on_display and 'qty' in product:
            qty = 0
        if on_display and qty is not None and qty < on_display:
            qty = None
        info['prefill'] = product['sku'] + ' mam ' + (f'{qty} sztuk' if qty is not None else '')
        info['product_hint'] = (f"Na ekspozytorach jest {on_display} szt. Uwzględnij je w podanym stanie łącznym."
                                if on_display else 'To propozycja wpisu do remanentu.')
    return info


def register_routes(app, deps):
    @app.context_processor
    def resume_selected_count():
        if request.endpoint != 'ai_assistant' or 'spis' not in request.args:
            return {}
        with closing(deps['conn']()) as db:
            try:
                remanent_remote.ensure_ready(db)
            except ValueError as exc:
                abort(503, str(exc))
            return {'count_resume': _resume_info(db, request.args['spis'])}

    @app.get('/remanent/<session_id>/zmiany.csv')
    @require_permission('inventory.read')
    def count_changes(session_id):
        with closing(deps['conn']()) as db:
            session = _owned(db, session_id)
            output = changes_csv(db, session_id)
        filename = f"remanent-{session['created_at'][:10]}-{session_id[:8]}-zmiany.csv"
        return Response(output, content_type='text/csv; charset=utf-8', headers={
            'Content-Disposition': f'attachment; filename="{filename}"', 'Cache-Control':'private, no-store'})

    def review(session_id, error=''):
        with closing(deps['conn']()) as db:
            session = _owned(db, session_id)
            opened = session['status']=='OPEN'
            items = _observations(db, session_id)
            missing = _unseen(db, session) if opened else []
            pending = [i for i in items if i['status']=='PENDING_ADJUSTMENT']
            displays = display_reserved_quantities(db)
            missing_chat = not db.execute("""SELECT 1 FROM internal_agent_conversations
                WHERE human_actor_id=? AND conversation_id=?""", (session['created_by'],session['conversation_id'])).fetchone()
            paused = lifecycle.timing(db, session_id)['paused']
        return render_template('remanent_review.html', title='Przegląd remanentu', spis=session,
            opened=opened, paused=paused, missing=missing, items=items, pending=pending, displays=displays,
            review_id=review_id(session_id, missing), missing_chat=missing_chat, error=error,
            base_url=deps['BASE_URL'], db_path=deps['DB_PATH'])

    @app.get('/remanent/<session_id>/przeglad')
    @require_permission('inventory.read')
    def count_review(session_id):
        return review(session_id)

    @app.post('/remanent/<session_id>/decyzja')
    @require_permission('inventory.discrepancy_report')
    def count_review_decision(session_id):
        with closing(deps['conn']()) as db:
            session = _owned(db, session_id)
            if session['status']!='OPEN' or session['inventory_year'] is not None:
                abort(409)
            action = request.form.get('action')
            payload = {'count_session_id':session_id, 'idempotency_key':str(uuid.uuid4())}
            if action == 'keep_result':
                item = db.execute("""SELECT product_id,stock_version FROM internal_inventory_count_items
                    WHERE session_id=? AND item_id=? AND status='PENDING_ADJUSTMENT'""",
                    (session_id,request.form.get('item_id',type=int))).fetchone()
                if not item:
                    abort(409, 'Zmieniono pomiar. Odśwież spis.')
                payload.update(product_id=item['product_id'], expected_version=item['stock_version'])
            elif action == 'complete':
                if request.form.get('confirmed') != 'yes':
                    return review(session_id, 'Potwierdź zamknięcie spisu.'),409
                if request.form.get('partial') == 'yes':
                    payload['reviewed_omissions'] = request.form.get('review_id','')
            else:
                abort(400)
        result = ops.execute_business_operation(current_actor_context(), 'inventory.count.'+action, payload)
        if result.status != 'SUCCESS':
            return review(session_id, result.safe_error_message or 'Nie zapisano decyzji. Sprawdź spis.'),409
        return redirect(url_for('count_review',session_id=session_id))

    @app.post('/remanent/<session_id>/odzyskaj')
    @require_permission('inventory.discrepancy_report')
    def count_reconnect(session_id):
        # The count can outlive the chat history. Only bind a new conversation on
        # explicit request if the original one cannot be restored by the assistant.
        import agent_conversation
        from internal_audit import record_audit_event
        from internal_rbac import load_actor_context, AI_OWNER_ASSISTANT_ACTOR_ID
        human = current_actor_context()
        ai = load_actor_context(os.environ.get('AI_OWNER_ACTOR_ID', AI_OWNER_ASSISTANT_ACTOR_ID).strip(),
                                delegated_by_actor_id=human.actor_id)
        if not ai or ai.actor_type != 'AI_AGENT' or 'AI_OWNER_ASSISTANT' not in ai.roles:
            abort(403)
        with closing(deps['conn']()) as db:
            session = _owned(db, session_id)
            old = session['conversation_id']
            if session['status']!='OPEN' or session['inventory_year'] is not None or not old:
                abort(409)
            target = url_for('ai_assistant', spis=session_id)
            try:
                agent_conversation.open_conversation(human, ai, old)
                return redirect(target)
            except agent_conversation.ConversationAccessDenied:
                pass
            if db.execute('SELECT 1 FROM internal_agent_conversations WHERE conversation_id=?',(old,)).fetchone():
                abort(409)
            if lifecycle.unresolved(db, session_id)[1]:
                return review(session_id,'Najpierw rozstrzygnij oczekującą korektę.'),409
            cid, _, _ = agent_conversation.open_conversation(human, ai)
            db.execute('BEGIN IMMEDIATE')
            if lifecycle.unresolved(db,session_id)[1]:
                abort(409)
            changed = db.execute("""UPDATE internal_inventory_count_sessions
                SET conversation_id=?,pending_approval_id=NULL,active_product_id=NULL,voice_state='WAIT_PRODUCT'
                WHERE session_id=? AND conversation_id=? AND created_by=? AND status='OPEN'""",
                (cid,session_id,old,human.actor_id))
            if changed.rowcount != 1:
                abort(409)
            db.execute('DELETE FROM internal_inventory_voice_clarifications WHERE session_id=?',(session_id,))
            record_audit_event('inventory.count.conversation.select',result='SUCCESS',actor_context=human,
                entity_type='inventory_count_session',entity_id=session_id,
                before_state={'conversation_id':old},after_state={'conversation_id':cid},transaction_connection=db)
            db.commit()
            return redirect(target)
