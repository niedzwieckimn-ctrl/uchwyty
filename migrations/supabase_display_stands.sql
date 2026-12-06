-- Display equipment uses the existing orders and order_items reservations.
begin;

alter table public.orders add column order_type text not null default 'sale'
    check (order_type in ('sale','display_stand'));
alter table public.orders add constraint display_reservation_stays_open
    check (order_type='sale' or (status is not distinct from 'new' and warehouse_issued is not distinct from 0));
create index display_reservation_orders on public.orders(id)
    where order_type='display_stand';

-- Keep the existing customer policies and hide internal reservations from the Data API.
create policy orders_hide_display_stands on public.orders as restrictive for all
    to anon,authenticated using (order_type='sale') with check (order_type='sale');
create policy order_items_hide_display_stands on public.order_items as restrictive for all
    to anon,authenticated using (exists(select 1 from public.orders o where o.id=order_id and o.order_type='sale'))
    with check (exists(select 1 from public.orders o where o.id=order_id and o.order_type='sale'));


create table public.display_stands (
    id bigint generated always as identity primary key,
    reservation_order_id bigint not null unique references public.orders(id),
    name text not null check (length(name) between 1 and 160),
    description text not null default '',
    notes text not null default '',
    construction_value numeric(12,2) not null check (construction_value >= 0),
    status text not null default 'preparing' check (status in
        ('preparing','ready','assigned','returned','service','retired')),
    customer_id bigint references public.customers(id) on delete restrict,
    location text not null default '',
    country text not null default '',
    handed_on date,
    version integer not null default 1,
    created_at timestamptz not null default now()
);

create table public.display_stand_item_details (
    stand_id bigint not null references public.display_stands(id),
    product_id bigint not null references public.products(id),
    damaged integer not null default 0 check (damaged >= 0),
    missing integer not null default 0 check (missing >= 0),
    custody_unit_value numeric(12,2) not null check (custody_unit_value >= 0),
    finish text not null default '',
    spacing text not null default '',
    primary key(stand_id,product_id)
);

create view public.display_stand_items with (security_invoker=true) as
select d.*, i.qty-d.damaged-d.missing as mounted
from public.display_stand_item_details d
join public.display_stands s on s.id=d.stand_id
join public.order_items i on i.order_id=s.reservation_order_id and i.product_id=d.product_id;

create table public.display_stand_events (
    id bigint generated always as identity primary key,
    stand_id bigint not null references public.display_stands(id),
    request_id uuid not null unique,
    actor_id uuid not null,
    operation text not null,
    request_data jsonb not null,
    customer_id bigint,
    snapshot jsonb not null,
    document_type text check (document_type in ('handover','return','change')),
    created_at timestamptz not null default now(),
    unique(id,stand_id)
);

create index display_events_stand on public.display_stand_events(stand_id,id desc);
create index display_events_customer on public.display_stand_events(customer_id,id desc);

create table public.display_stand_files (
    id bigint generated always as identity primary key,
    stand_id bigint not null references public.display_stands(id),
    event_id bigint,
    kind text not null check (kind in ('photo','protocol','signed')),
    mime text not null check (mime in ('application/pdf','image/jpeg','image/png')),
    body text not null check (length(body) between 1 and 11000000),
    actor_id uuid not null,
    created_at timestamptz not null default now(),
    foreign key(event_id,stand_id) references public.display_stand_events(id,stand_id),
    check ((event_id is null) = (kind = 'photo'))
);
create unique index display_stand_one_protocol on public.display_stand_files(event_id)
    where kind='protocol';
create unique index display_stand_one_signed on public.display_stand_files(event_id)
    where kind='signed';
create unique index display_stand_one_photo on public.display_stand_files(stand_id)
    where kind='photo';

create function public.reject_display_document_update() returns trigger
language plpgsql security invoker set search_path = '' as $$
begin
    if old.kind <> 'photo' or new.kind <> 'photo' or new.stand_id <> old.stand_id then
        raise exception 'Protokół i podpisany załącznik są niezmienne';
    end if;
    return new;
end
$$;
create trigger reject_display_document_update before update on public.display_stand_files
for each row execute function public.reject_display_document_update();
revoke all on function public.reject_display_document_update() from public, anon, authenticated;

alter table public.display_stands enable row level security;
alter table public.display_stand_item_details enable row level security;
alter table public.display_stand_events enable row level security;
alter table public.display_stand_files enable row level security;
revoke all on public.display_stands, public.display_stand_items, public.display_stand_item_details,
    public.display_stand_events, public.display_stand_files from public, anon, authenticated, service_role;
grant select on public.display_stands, public.display_stand_items, public.display_stand_item_details,
    public.display_stand_events, public.display_stand_files to service_role;
grant insert,update on public.display_stands, public.display_stand_item_details to service_role;
grant delete on public.display_stand_item_details to service_role;
grant insert on public.display_stand_events,public.display_stand_files to service_role;
grant update on public.display_stand_files to service_role;
grant usage on sequence public.display_stands_id_seq, public.display_stand_events_id_seq,
    public.display_stand_files_id_seq to service_role;

-- Same rules as stock_availability.py: remaining active order items after invoice allocations.
create function public.display_stand_reserved(p_product bigint) returns bigint
language sql stable security invoker set search_path = '' as $$
    select coalesce(sum(greatest(0,i.qty - coalesce(a.qty,0))),0)::bigint
    from public.order_items i join public.orders o on o.id=i.order_id
    left join lateral (
        select sum(x.qty) qty from public.invoice_allocations x where x.order_item_id=i.id
    ) a on true
    where i.product_id=p_product and coalesce(o.warehouse_issued,0)=0
      and lower(coalesce(o.status,'')) in
        ('new','pending','unconfirmed','confirmed','packed','packed_partial','in_delivery','shipped','partially_shipped')
$$;

create function public.display_stand_contents(p_stand bigint) returns jsonb
language sql stable security invoker set search_path = '' as $$
    select coalesce(jsonb_agg(to_jsonb(d) || jsonb_build_object(
        'sku',p.sku,'model',p.model,'name',p.name
    ) order by p.sku),'[]'::jsonb)
    from public.display_stand_items d join public.products p on p.id=d.product_id
    where d.stand_id=p_stand
$$;

create function public.display_stand_write(
    p_request uuid,p_actor uuid,p_stand bigint,p_version integer,p_operation text,p_data jsonb
) returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    stand public.display_stands%rowtype;
    event public.display_stand_events%rowtype;
    old_event public.display_stand_events%rowtype;
    item public.display_stand_items%rowtype;
    source public.display_stand_items%rowtype;
    customer public.customers%rowtype;
    company public.company_profile%rowtype;
    prior_customer bigint;
    prior_location text;
    product bigint;
    add_qty integer;
    good integer;
    bad integer;
    absent integer;
    main_qty integer;
    reservation_id bigint;
    stamp text;
    total_qty integer;
    movement jsonb;
    changes jsonb := '[]'::jsonb;
    seen_products bigint[] := '{}';
    snapshot jsonb;
    before_contents jsonb := '[]'::jsonb;
    doc text;
begin
    if p_request is null or p_actor is null or jsonb_typeof(p_data) is distinct from 'object' then
        raise exception 'Brak identyfikatora, użytkownika lub danych operacji';
    end if;
    perform pg_advisory_xact_lock(hashtextextended(p_request::text,0));
    select * into old_event from public.display_stand_events where request_id=p_request;
    if found then
        if old_event.actor_id<>p_actor or old_event.operation<>p_operation
           or old_event.request_data<>p_data or (p_stand is not null and old_event.stand_id<>p_stand) then
            raise exception 'Identyfikator operacji został już użyty z innymi danymi';
        end if;
        return jsonb_build_object('stand_id',old_event.stand_id,'event_id',old_event.id,
            'document_type',old_event.document_type,'snapshot',old_event.snapshot,
            'reservation_order_id',(select reservation_order_id from public.display_stands where id=old_event.stand_id));
    end if;

    if p_operation='create' then
        if p_stand is not null then raise exception 'Nieprawidłowy identyfikator ekspozytora'; end if;
        stamp := to_char(now() at time zone 'Europe/Warsaw','YYYY-MM-DD HH24:MI:SS');
        if p_data->>'customer_id' is not null then
            select * into strict customer from public.customers where id=(p_data->>'customer_id')::bigint;
        end if;
        insert into public.orders(order_no,order_type,status,warehouse_issued,customer_id,customer_name,created_at)
        values('EXP-'||p_request,'display_stand','new',0,customer.id,coalesce(customer.name,'Ekspozytor'),stamp)
        returning id into reservation_id;
        insert into public.display_stands(reservation_order_id,customer_id,name,description,notes,construction_value)
        values(reservation_id,customer.id,trim(p_data->>'name'),coalesce(p_data->>'description',''),coalesce(p_data->>'notes',''),
               (p_data->>'construction_value')::numeric) returning * into stand;
        changes := coalesce(p_data->'items','[]'::jsonb);
        if p_data->>'copy_from' is not null then
            perform 1 from public.display_stands where id=(p_data->>'copy_from')::bigint for share;
            if not found then raise exception 'Brak ekspozytora źródłowego'; end if;
            for source in select * from public.display_stand_items where stand_id=(p_data->>'copy_from')::bigint and mounted>0
                order by product_id
            loop
                changes := changes || jsonb_build_array(jsonb_build_object('product_id',source.product_id,
                    'add',source.mounted,'value',source.custody_unit_value,'finish',source.finish,'spacing',source.spacing));
            end loop;
        end if;
    else
        select * into stand from public.display_stands where id=p_stand for update;
        if not found then raise exception 'Nie znaleziono ekspozytora'; end if;
        if stand.version is distinct from p_version then raise exception 'Ekspozytor zmienił się. Odśwież formularz.'; end if;
        if stand.status='retired' then raise exception 'Ekspozytor został wycofany'; end if;
        prior_customer := stand.customer_id;
        prior_location := stand.location;
        before_contents := public.display_stand_contents(stand.id);
        case p_operation
            when 'edit' then
                update public.display_stands set name=trim(p_data->>'name'),description=coalesce(p_data->>'description',''),
                    notes=coalesce(p_data->>'notes',''),construction_value=(p_data->>'construction_value')::numeric
                where id=stand.id returning * into stand;
            when 'status' then
                if stand.status='assigned' or coalesce(p_data->>'status','') not in ('preparing','ready','service','retired')
                   or (p_data->>'status'='retired' and before_contents<>'[]'::jsonb) then
                    raise exception 'Niedozwolona zmiana statusu';
                end if;
                update public.display_stands set status=p_data->>'status' where id=stand.id returning * into stand;
            when 'handover' then
                if stand.status not in ('ready','returned') or coalesce(p_data->>'complete','') <> 'yes'
                   or not exists(select 1 from public.display_stand_items where stand_id=stand.id and mounted>0)
                   or exists(select 1 from public.display_stand_items where stand_id=stand.id and damaged+missing>0) then
                    raise exception 'Przekazanie wymaga kompletnego, gotowego ekspozytora';
                end if;
                select * into strict customer from public.customers where id=(p_data->>'customer_id')::bigint;
                if nullif(trim(p_data->>'location'),'') is null or nullif(trim(p_data->>'place'),'') is null
                   or nullif(trim(p_data->>'condition'),'') is null or nullif(trim(p_data->>'terms'),'') is null
                   or p_data->>'date' is null or coalesce(p_data->>'country','') !~ '^[A-Z]{2}$' then
                    raise exception 'Uzupełnij adres, kraj, datę, miejsce, stan i warunki';
                end if;
                update public.display_stands set status='assigned',customer_id=customer.id, location=trim(p_data->>'location'),
                    country=p_data->>'country',handed_on=(p_data->>'date')::date where id=stand.id returning * into stand;
                update public.orders set customer_id=customer.id,customer_name=customer.name
                where id=stand.reservation_order_id;
                doc := 'handover';
            when 'change' then
                changes := p_data->'items';
                doc := 'change';
            when 'return' then
                if stand.status<>'assigned' then raise exception 'Ekspozytor nie jest u dystrybutora'; end if;
                changes := p_data->'items';
                doc := 'return';
            when 'resolve' then
                changes := p_data->'items';
                doc := 'change';
            else raise exception 'Nieznana operacja';
        end case;
    end if;

    if p_operation in ('change','return','resolve') and (
        jsonb_typeof(changes) is distinct from 'array'
        or (p_operation<>'return' and jsonb_array_length(changes)=0)
        or nullif(trim(p_data->>'condition'),'') is null or p_data->>'date' is null
        or nullif(trim(p_data->>'place'),'') is null
    ) then raise exception 'Uzupełnij ilości, datę, miejsce i opis stanu'; end if;

    for movement in select value from jsonb_array_elements(changes)
                    order by (value->>'product_id')::bigint
    loop
        product := (movement->>'product_id')::bigint;
        if product is null or product=any(seen_products) then raise exception 'Powtórzony lub niepoprawny produkt'; end if;
        seen_products := array_append(seen_products,product);
        add_qty := coalesce((movement->>'add')::integer,0);
        good := coalesce((movement->>'good')::integer,0);
        bad := coalesce((movement->>'damaged')::integer,0);
        absent := coalesce((movement->>'missing')::integer,0);
        if least(add_qty,good,bad,absent)<0 or greatest(add_qty,good,bad,absent)>100000
           or (add_qty+good+bad+absent=0) or (add_qty>0 and good+bad+absent>0)
           or (p_operation in ('return','resolve') and add_qty>0) then raise exception 'Nieprawidłowe ilości'; end if;

        select * into item from public.display_stand_items where stand_id=stand.id and product_id=product;
        if not found then
            item.mounted := 0; item.damaged := 0; item.missing := 0;
            item.custody_unit_value := null;
        end if;
        select s.qty into main_qty from public.stock s where s.product_id=product for update;
        if add_qty>0 then
            perform 1 from public.products where id=product and not coalesce(archived,false);
            if not found then raise exception 'Produkt jest niedostępny w katalogu'; end if;
            if main_qty is null or main_qty-public.display_stand_reserved(product)<add_qty then
                raise exception 'Za mało niezarezerwowanych sztuk produktu %',product;
            end if;
            if item.custody_unit_value is null then
                item.custody_unit_value := (movement->>'value')::numeric;
                item.finish := coalesce(movement->>'finish','');
                item.spacing := coalesce(movement->>'spacing','');
            end if;
            item.mounted := item.mounted+add_qty;
        elsif p_operation='resolve' then
            -- Release only physically recovered equipment. A missing unit
            -- remains held because the display module does not write off stock.
            if bad<>0 or absent<>0 or good>item.damaged+item.missing then
                raise exception 'Można zwolnić tylko odzyskane sztuki';
            end if;
            item.missing := item.missing-greatest(0,good-item.damaged);
            item.damaged := greatest(0,item.damaged-good);
        else
            if good+bad+absent>item.mounted then raise exception 'Ilość przekracza wyposażenie'; end if;
            item.mounted := item.mounted-good-bad-absent;
            item.damaged := item.damaged+bad;
            item.missing := item.missing+absent;
        end if;
        total_qty := item.mounted+item.damaged+item.missing;
        if total_qty=0 then
            delete from public.display_stand_item_details where stand_id=stand.id and product_id=product;
            -- Keep the zero-quantity row so existing incremental order sync can release the reservation.
            update public.order_items set qty=0 where order_id=stand.reservation_order_id and product_id=product;
        else
            update public.order_items set qty=total_qty where order_id=stand.reservation_order_id and product_id=product;
            if not found then
                insert into public.order_items(order_id,product_id,sku,qty,unit_net_price,unit_gross_price,created_at)
                select stand.reservation_order_id,p.id,p.sku,total_qty,0,0,
                    to_char(now() at time zone 'Europe/Warsaw','YYYY-MM-DD HH24:MI:SS')
                from public.products p where p.id=product;
            end if;
            insert into public.display_stand_item_details(stand_id,product_id,damaged,missing,custody_unit_value,finish,spacing)
            values(stand.id,product,item.damaged,item.missing,item.custody_unit_value,item.finish,item.spacing)
            on conflict(stand_id,product_id) do update set damaged=excluded.damaged,missing=excluded.missing;
        end if;
    end loop;

    if p_operation='return' then
        if exists(select 1 from public.display_stand_items where stand_id=stand.id and mounted>0) then
            raise exception 'Rozlicz wszystkie zamontowane sztuki w zwrocie całego ekspozytora';
        end if;
        update public.display_stands set status='returned',customer_id=null,location='',country='',handed_on=null
        where id=stand.id returning * into stand;
        update public.orders set customer_id=null,customer_name='Ekspozytor'
        where id=stand.reservation_order_id;
    end if;
    if p_operation<>'create' then
        update public.display_stands set version=version+1 where id=stand.id returning * into stand;
    end if;
    select * into customer from public.customers where id=coalesce(stand.customer_id,prior_customer);
    select * into company from public.company_profile where id=1;
    snapshot := jsonb_build_object('stand',to_jsonb(stand),'customer',jsonb_build_object(
        'name',customer.name,'address',customer.address,'nip',customer.nip,'language',customer.language),
        'company',jsonb_build_object('name',company.company_name,'address',company.address,'nip',company.nip),
        'items',public.display_stand_contents(stand.id),'previous_items',before_contents,'changes',changes,
        'details',p_data - 'items','previous_location',prior_location);
    insert into public.display_stand_events(stand_id,request_id,actor_id,operation,request_data,customer_id,snapshot,document_type)
    values(stand.id,p_request,p_actor,p_operation,p_data,coalesce(stand.customer_id,prior_customer),snapshot,doc)
    returning * into event;
    return jsonb_build_object('stand_id',stand.id,'event_id',event.id,'document_type',doc,'snapshot',snapshot,'reservation_order_id',stand.reservation_order_id);
end
$$;

revoke all on function public.display_stand_write(uuid,uuid,bigint,integer,text,jsonb),
    public.display_stand_reserved(bigint),public.display_stand_contents(bigint) from public,anon,authenticated;
grant execute on function public.display_stand_write(uuid,uuid,bigint,integer,text,jsonb),
    public.display_stand_reserved(bigint),public.display_stand_contents(bigint) to service_role;
-- The display balance is a subset of the owned stock.
create function public.display_stand_owned_balances() returns jsonb
language sql stable security invoker set search_path = '' as $$
    with display_balance as (
        select product_id, sum(mounted + damaged + missing) as qty
        from public.display_stand_items group by product_id
    ), balances as (
        select coalesce(s.product_id,d.product_id) as product_id,
               coalesce(s.qty,0)-least(greatest(coalesce(s.qty,0),0),coalesce(d.qty,0)) as main_qty,
               least(greatest(coalesce(s.qty,0),0),coalesce(d.qty,0)) as display_qty
        from public.stock s full join display_balance d on d.product_id=s.product_id
        where coalesce(s.qty,0)<>0 or coalesce(d.qty,0)<>0
    )
    select coalesce(jsonb_agg(to_jsonb(b) order by product_id),'[]'::jsonb) from balances b
$$;
revoke all on function public.display_stand_owned_balances() from public,anon,authenticated;
grant execute on function public.display_stand_owned_balances() to service_role;

-- Scope the additional checks to sales and sample issues.
create function public.display_reserved_units(p_product bigint) returns bigint
language sql stable security invoker set search_path='' as $$
    select coalesce(sum(i.qty),0)
    from public.orders o join public.order_items i on i.order_id=o.id
    where o.order_type='display_stand' and o.status='new'
      and coalesce(o.warehouse_issued,0)=0 and i.product_id=p_product and i.qty>0
$$;
revoke all on function public.display_reserved_units(bigint) from public,anon,authenticated;
grant execute on function public.display_reserved_units(bigint) to service_role;

create function public.architect_sample_available_stock(p_products bigint[])
returns table(product_id bigint, qty bigint)
language sql stable security invoker set search_path='' as $$
    select s.product_id, greatest(0, s.qty-public.display_reserved_units(s.product_id))
    from public.stock s where s.product_id=any(p_products)
$$;
revoke all on function public.architect_sample_available_stock(bigint[]) from public,anon,authenticated;
grant execute on function public.architect_sample_available_stock(bigint[]) to service_role;

alter function public.apply_invoice_stock(bigint,jsonb) rename to apply_invoice_stock_base_before_display;
revoke all on function public.apply_invoice_stock_base_before_display(bigint,jsonb)
    from public,anon,authenticated,service_role;

create function public.apply_invoice_stock(p_invoice bigint,p_items jsonb)
returns jsonb language plpgsql security definer set search_path='' as $$
declare
    issued record;
    held bigint;
begin
    perform 1 from public.invoices where id=p_invoice for update;
    if exists(select 1 from public.orders o join public.invoices inv on inv.order_id=o.id
              where inv.id=p_invoice and o.order_type='display_stand') then
        raise exception 'Ekspozytor nie podlega fakturowaniu';
    end if;
    perform i.id from public.order_items i
      where i.id in (
          select (x->>'order_item_id')::bigint from jsonb_array_elements(p_items) x
          union select order_item_id from public.invoice_stock_applied where invoice_id=p_invoice
      ) order by i.id for update;
    if exists(select 1 from jsonb_array_elements(p_items) x
              join public.order_items i on i.id=(x->>'order_item_id')::bigint
              join public.orders o on o.id=i.order_id where o.order_type='display_stand') then
        raise exception 'Ekspozytor nie podlega fakturowaniu';
    end if;
    for issued in
        with current_items as (
            select i.product_id, sum((x->>'qty')::bigint) qty
            from jsonb_array_elements(p_items) x
            join public.order_items i on i.id=(x->>'order_item_id')::bigint
            group by i.product_id
        ), prior_items as (
            select product_id,sum(qty) qty from public.invoice_stock_applied
            where invoice_id=p_invoice group by product_id
        ), deltas as (
            select coalesce(c.product_id,p.product_id) product_id, coalesce(c.qty,0)-coalesce(p.qty,0) delta
            from current_items c full join prior_items p using(product_id)
        )
        select s.product_id,s.qty,d.delta from public.stock s join deltas d using(product_id)
        order by s.product_id for update of s
    loop
        if issued.delta>0 then
            held := public.display_reserved_units(issued.product_id);
            if held>0 and issued.delta>issued.qty-held then raise exception 'Insufficient stock'; end if;
        end if;
    end loop;
    return public.apply_invoice_stock_base_before_display(p_invoice,p_items);
end
$$;
revoke all on function public.apply_invoice_stock(bigint,jsonb) from public,anon,authenticated;
grant execute on function public.apply_invoice_stock(bigint,jsonb) to service_role;

create function public.reject_display_invoice_or_allocation() returns trigger
language plpgsql security invoker set search_path='' as $$
begin
    if exists(select 1 from public.orders where id=new.order_id and order_type='display_stand') then
        raise exception 'Ekspozytor nie podlega fakturowaniu';
    end if;
    return new;
end
$$;
create trigger reject_display_invoice before insert or update of order_id on public.invoices
for each row execute function public.reject_display_invoice_or_allocation();
create trigger reject_display_allocation before insert or update of order_id on public.invoice_allocations
for each row execute function public.reject_display_invoice_or_allocation();

create function public.reject_sample_issue_into_display_reservation() returns trigger
language plpgsql security invoker set search_path='' as $$
declare held bigint;
begin
    held := public.display_reserved_units(new.product_id);
    if held>0 and new.new_stock_qty<held then
        raise exception 'Towar zarezerwowany na ekspozytor';
    end if;
    return new;
end
$$;
create trigger reject_sample_issue_into_display_reservation before insert on public.architect_sample_stock_issues
for each row execute function public.reject_sample_issue_into_display_reservation();

revoke all on function public.reject_display_invoice_or_allocation(),
    public.reject_sample_issue_into_display_reservation() from public,anon,authenticated;
commit;
