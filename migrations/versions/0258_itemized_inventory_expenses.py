"""Tie each inventory expense row to authenticated acquisitions and its posted pool package."""

from alembic import op

revision = "0258"
down_revision = "0257"
branch_labels = None
depends_on = None

DDL = """
CREATE FUNCTION procurement.inventory_expense_rows_valid(doc jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $source$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
                   WHERE r.line ? 'inventory_allocation') THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
        CROSS JOIN LATERAL (SELECT r.line->'inventory_allocation' AS a) allocation
        WHERE r.line ? 'inventory_allocation' AND (
            jsonb_typeof(a) IS DISTINCT FROM 'object'
            OR a-ARRAY['basis','targets'] <> '{}'::jsonb
            OR coalesce(a->>'basis','') NOT IN ('direct','quantity','received_value','weight','equal','manual')
            OR jsonb_typeof(a->'targets') IS DISTINCT FROM 'array'
            OR (r.line->>'net_amount')::numeric<=0
            OR CASE WHEN jsonb_typeof(a->'targets')='array' THEN
                jsonb_array_length(a->'targets') NOT BETWEEN 1 AND 300
                OR (a->>'basis'='direct' AND jsonb_array_length(a->'targets')<>1)
               ELSE false END
        )
    ) THEN RETURN false; END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
        CROSS JOIN LATERAL jsonb_array_elements(r.line #> '{inventory_allocation,targets}') AS t(target)
        WHERE jsonb_typeof(t.target) IS DISTINCT FROM 'object'
          OR t.target-ARRAY['receipt_id','version','line_number','amount'] <> '{}'::jsonb
          OR EXISTS (SELECT 1 FROM unnest(ARRAY['receipt_id','version','line_number']) AS k(name)
                     WHERE jsonb_typeof(t.target->k.name) IS DISTINCT FROM 'number'
                       OR coalesce(t.target->>k.name,'') !~ '^[1-9][0-9]{0,9}$')
          OR (t.target ? 'amount') IS DISTINCT FROM (r.line #>> '{inventory_allocation,basis}'='manual')
          OR ((t.target ? 'amount') AND (
              jsonb_typeof(t.target->'amount') IS DISTINCT FROM 'string'
              OR (t.target->>'amount')::numeric<=0 OR (t.target->>'amount')::numeric>=1e18
              OR scale(trim_scale((t.target->>'amount')::numeric))>2
          ))
    ) OR EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
        CROSS JOIN LATERAL (
            SELECT count(*) AS entries,count(DISTINCT t.target-'amount') AS unique_entries,
                   sum((t.target->>'amount')::numeric) AS total
            FROM jsonb_array_elements(r.line #> '{inventory_allocation,targets}') AS t(target)
        ) s
        WHERE s.entries<>s.unique_entries
           OR (r.line #>> '{inventory_allocation,basis}'='manual'
               AND s.total IS DISTINCT FROM (r.line->>'net_amount')::numeric)
    ) THEN RETURN false; END IF;

    RETURN NOT EXISTS (
        WITH wanted AS (
            SELECT DISTINCT t.target-'amount' AS ref FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
            CROSS JOIN LATERAL jsonb_array_elements(r.line #> '{inventory_allocation,targets}') AS t(target)
        ), supplied AS (SELECT ref FROM jsonb_array_elements(doc->'receipt_lines') AS r(ref))
        (SELECT * FROM wanted EXCEPT ALL SELECT * FROM supplied)
        UNION ALL
        (SELECT * FROM supplied EXCEPT ALL SELECT * FROM wanted)
    );
END $source$;

CREATE FUNCTION accounting.itemized_inventory_plan(org integer, expense integer, revision integer)
RETURNS jsonb LANGUAGE sql STABLE AS $plan$
    WITH primary_source AS (
        SELECT d.document::jsonb AS doc FROM procurement.additional_expense_revision d
        JOIN procurement.additional_expense_document h ON h.id=d.expense_id
        WHERE h.organization_id=org AND d.expense_id=expense AND d.version=revision
          AND d.document->>'expense_scope'='itemized_inventory'
    ), requested AS (
        SELECT (r.line->>'line_number')::integer AS expense_line_number,
            (r.line->>'net_amount')::numeric*100 AS cents, r.line #>> '{inventory_allocation,basis}' AS basis,
            (t.target->>'receipt_id')::bigint AS receipt_id,(t.target->>'version')::bigint AS version,
            (t.target->>'line_number')::bigint AS line_number,(t.target->>'amount')::numeric*100 AS manual_cents
        FROM primary_source s CROSS JOIN LATERAL jsonb_array_elements(s.doc->'expense_lines') AS r(line)
        CROSS JOIN LATERAL jsonb_array_elements(r.line #> '{inventory_allocation,targets}') AS t(target)
    ), evidence AS (
        SELECT t.*,l.entry_id AS source_entry_id,l.id AS source_line_id,
            CASE t.basis WHEN 'quantity' THEN l.quantity WHEN 'received_value' THEN l.amount
                WHEN 'weight' THEN l.quantity * (source.item #>> '{lot_metadata,measured_packed_unit_mass_g}')::numeric
                ELSE 1 END AS weight
        FROM requested t JOIN procurement.receipt_document rd ON rd.id=t.receipt_id AND rd.organization_id=org
        JOIN procurement.receipt_posting p ON p.receipt_id=rd.id AND p.version=t.version
        JOIN procurement.receipt_revision rr ON rr.receipt_id=rd.id AND rr.version=p.version
        JOIN accounting.entry e ON e.id=p.entry_id AND e.organization_id=org AND e.digest=p.digest
          AND e.operation='inventory_purchase' AND e.source_version=rr.version AND p.actor=e.actor
          AND e.source=('procurement:receipt:'||rd.id)
        CROSS JOIN LATERAL (SELECT rr.document::jsonb->'items'->(t.line_number::integer-1) AS item) source
        JOIN LATERAL (
            SELECT l.* FROM accounting.line l WHERE l.entry_id=e.id ORDER BY l.id
            OFFSET (SELECT coalesce(sum(1+((i.item->>'vat_amount')::numeric>0)::integer),0)
                    FROM jsonb_array_elements(rr.document::jsonb->'items') WITH ORDINALITY AS i(item,n)
                    WHERE i.n<t.line_number)
            LIMIT 1
        ) l ON l.side='debit' AND l.category='asset' AND l.quantity>0 AND l.currency='BYN'
             AND l.account_code ~ '^(10|41)([.]|$)'
        WHERE l.account_code=p.options->'inventory_accounts'->>(t.line_number::integer-1) AND NOT l.cash
          AND l.quantity=(source.item->>'quantity')::numeric AND l.amount=(source.item->>'net_amount')::numeric
          AND l.dimensions->>'sku'=source.item->>'sku' AND l.dimensions->>'lot'=source.item->>'lot'
          AND l.dimensions->>'warehouse'=rr.document->>'warehouse'
    ), weighted AS (
        SELECT *,sum(weight) OVER (PARTITION BY expense_line_number) AS total_weight FROM evidence
    ), floors AS (
        SELECT *,CASE WHEN basis='manual' THEN manual_cents ELSE div(cents*weight,nullif(total_weight,0)) END AS floor_cents,
                 mod(cents*weight,nullif(total_weight,0)) AS remainder
        FROM weighted
    ), apportioned AS (
        SELECT *,CASE WHEN basis='manual' THEN floor_cents ELSE floor_cents + (
            row_number() OVER (PARTITION BY expense_line_number ORDER BY remainder DESC,receipt_id,version,line_number)
            <= cents-sum(floor_cents) OVER (PARTITION BY expense_line_number)
        )::integer END AS used
        FROM floors
    ), origins AS (
        SELECT receipt_id,version,line_number,source_entry_id,source_line_id,sum(used) AS cents
        FROM apportioned GROUP BY receipt_id,version,line_number,source_entry_id,source_line_id
    )
    SELECT CASE
        WHEN NOT EXISTS (SELECT 1 FROM primary_source) OR NOT EXISTS (SELECT 1 FROM requested)
          OR (SELECT count(*) FROM evidence)<>(SELECT count(*) FROM requested)
          THEN jsonb_build_object('error','Every inventory expense target requires an authentic acquisition line')
        WHEN EXISTS (SELECT 1 FROM evidence WHERE weight IS NULL OR weight<=0)
          THEN jsonb_build_object('error','Selected allocation basis is missing or zero on an acquisition')
        ELSE jsonb_build_object(
           'row_apportionment',(SELECT jsonb_agg(jsonb_build_object(
              'expense_line_number',expense_line_number,'receipt_id',receipt_id,'version',version,'line_number',line_number,
              'source_entry_id',source_entry_id,'source_line_id',source_line_id,
              'amount_byn',(used*0.01)::numeric(20,2)::text
           ) ORDER BY expense_line_number,receipt_id,version,line_number) FROM apportioned),
           'source_apportionment',(SELECT jsonb_agg(jsonb_build_object(
              'receipt_id',receipt_id,'version',version,'line_number',line_number,
              'source_entry_id',source_entry_id,'source_line_id',source_line_id,
              'amount_byn',(cents*0.01)::numeric(20,2)::text
           ) ORDER BY receipt_id,version,line_number) FROM origins),
           'capitalizable_byn',(SELECT (sum(cents)*0.01)::numeric(20,2)::text FROM origins),
           'excluded_byn',(SELECT ((doc->>'amount')::numeric-(SELECT sum(cents)*0.01 FROM origins))::numeric(20,2)::text
                           FROM primary_source)
        ) END
$plan$;

CREATE FUNCTION accounting.redistribute_itemized_pool(layers jsonb, before_cents numeric, after_cents numeric,
                                                       selected_lot text) RETURNS jsonb
LANGUAGE sql IMMUTABLE AS $shares$
    WITH rows AS (
        SELECT layer, ord, (layer->>'qty')::numeric AS qty,
               selected_lot='' OR layer #>> '{dimensions,lot}'=selected_lot AS selected
        FROM jsonb_array_elements(layers) WITH ORDINALITY AS s(layer,ord)
    ), totals AS (
        SELECT sum(qty) FILTER (WHERE selected) AS qty FROM rows
    ), floors AS (
        SELECT rows.*, div(before_cents*rows.qty,nullif(t.qty,0)) AS before_floor,
             div(after_cents*rows.qty,nullif(t.qty,0)) AS after_floor,
             mod(before_cents*rows.qty,nullif(t.qty,0)) AS before_remainder,
             mod(after_cents*rows.qty,nullif(t.qty,0)) AS after_remainder
        FROM rows CROSS JOIN totals t WHERE selected AND rows.qty>0
    ), ranked AS (
        SELECT *,before_floor+(row_number() OVER (ORDER BY before_remainder DESC,ord)
                   <=before_cents-sum(before_floor) OVER ())::integer AS before_value,
                 after_floor+(row_number() OVER (ORDER BY after_remainder DESC,ord)
                   <=after_cents-sum(after_floor) OVER ())::integer AS after_value
        FROM floors
    )
    SELECT coalesce(jsonb_agg(CASE WHEN r.selected THEN r.layer||jsonb_build_object(
       'before',coalesce(f.before_value,0),'after',coalesce(f.after_value,0)) ELSE r.layer END ORDER BY r.ord),'[]'::jsonb)
    FROM rows r LEFT JOIN ranked f USING(ord)
$shares$;

CREATE FUNCTION accounting.round_itemized_cost(cents numeric, take numeric, available numeric) RETURNS numeric
LANGUAGE sql IMMUTABLE STRICT AS $round$
    SELECT div(2*cents*take+available,2*available)
$round$;

CREATE FUNCTION accounting.itemized_decimal_quotient(n numeric, d numeric) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE STRICT AS $round$
DECLARE n_scale integer; d_scale integer; guess integer; unit numeric; divisor numeric; whole numeric; rest numeric;
BEGIN
    IF n=0 THEN RETURN 0; END IF;
    n_scale := scale(trim_scale(n));
    d_scale := scale(trim_scale(d));
    guess := length(trunc(n*('1e'||n_scale)::numeric)::text)-n_scale
           - length(trunc(d*('1e'||d_scale)::numeric)::text)+d_scale;
    unit := ('1e'||(guess-63-(n<d*('1e'||guess)::numeric)::integer))::numeric;
    divisor := d*unit;
    whole := div(n,divisor);
    rest := mod(n,divisor)*2;
    RETURN (whole+(rest>divisor OR rest=divisor AND mod(whole,2)=1)::integer)*unit;
END $round$;

CREATE FUNCTION accounting.round_itemized_average(cents numeric, take numeric, available numeric) RETURNS numeric
LANGUAGE sql IMMUTABLE STRICT AS $round$
    -- Historical allocation uses Decimal precision 64 for the rate and its product.
    SELECT round(accounting.itemized_decimal_quotient(accounting.itemized_decimal_quotient(cents,available)*take,1),0)
$round$;

CREATE FUNCTION accounting.itemized_pool_destinations(org integer, cutoff date, before_entry integer,
    inventory_code text, site text, product text, method text, origin_shares jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $replay$
DECLARE layers jsonb := '[]'; destinations jsonb := '[]'; ev record; portion record; layer jsonb;
    idx integer; available numeric; source_cents numeric; extra_cents numeric; stable_take numeric;
    new_take numeric; delta numeric; taken numeric; intended_qty numeric;
    before_total numeric; after_total numeric; pool_qty numeric;
BEGIN
    IF EXISTS (
        SELECT 1 FROM accounting.inventory_zero_value_disposal_receipt z
        CROSS JOIN LATERAL jsonb_array_elements(z.command::jsonb->'inventory_layers') AS s(value)
        WHERE z.organization_id=org AND z.registration_token<before_entry
          AND coalesce(z.command->>'command_version','') NOT IN ('4','5')
          AND s.value->>'inventory_account'=inventory_code
          AND s.value #>> '{inventory_dimensions,warehouse}'=site
          AND s.value #>> '{inventory_dimensions,sku}'=product
    ) THEN RAISE EXCEPTION 'Itemized cost requires proven zero-value disposition origins'; END IF;
    FOR ev IN
        WITH ledger AS MATERIALIZED (
            SELECT e.id AS token,e.posting_date,l.id AS line_id,l.side,l.quantity,l.amount,l.dimensions::jsonb,l.currency,
                   l.category,l.cash,v.acquisition_line_id,v.acquisition_entry_id,
                   CASE WHEN l.quantity IS NOT NULL THEN true
                     WHEN e.operation='inventory_late_cost' AND e.rule_version='late-cost-pool-v3' THEN EXISTS (
                       SELECT 1 FROM accounting.late_pool_package p WHERE p.id=v.package_id
                         AND p.organization_id=org AND p.late_entry_id=e.id AND v.value_entry_id=e.id
                         AND p.digest=e.digest AND p.actor=e.actor)
                     WHEN e.operation='inventory_late_cost' AND l.side='debit' THEN EXISTS (
                       SELECT 1 FROM accounting.late_cost_receipt r WHERE r.entry_id=e.id AND r.organization_id=org
                         AND r.source_version=e.source_version AND r.digest=e.digest AND r.actor=e.actor)
                     WHEN e.operation='production_output_cost_correction' AND e.rule_version='production-output-cost-revision-v1'
                       THEN EXISTS (SELECT 1 FROM accounting.production_output_cost_revision r
                         WHERE r.entry_id=e.id AND r.organization_id=org AND r.posting IS NOT NULL AND r.actor=e.actor)
                     ELSE false END AS verified_value
            FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
            LEFT JOIN accounting.late_pool_inventory_value_link v ON v.value_line_id=l.id
            WHERE e.organization_id=org AND e.id<before_entry AND l.account_code=inventory_code
              AND l.dimensions->>'warehouse'=site AND l.dimensions->>'sku'=product
        ), dispositions AS MATERIALIZED (
            SELECT a.disposition_entry_id AS token,a.posting_date,'entry' AS kind,a.disposition_entry_id AS identity,
                a.valuation_method,a.destination_account,a.destination_dimensions AS dimensions,
                CASE WHEN method='fifo' THEN coalesce(c.doc->>'lot','') ELSE '' END AS lot,
                jsonb_agg(jsonb_build_object('line',a.source_line_id,'entry',a.source_entry_id,
                    'qty',a.quantity,'book',a.book*100) ORDER BY a.ordinal) AS portions
            FROM accounting.inventory_allocation_cost_stream(org,inventory_code,site,product,cutoff,before_entry) a
            CROSS JOIN LATERAL (SELECT coalesce(
                (SELECT command::jsonb FROM accounting.inventory_issue_receipt WHERE entry_id=a.disposition_entry_id),
                (SELECT command::jsonb FROM accounting.inventory_sale_receipt WHERE entry_id=a.disposition_entry_id)
            ) AS doc) c
            GROUP BY a.disposition_entry_id,a.posting_date,a.valuation_method,a.destination_account,a.destination_dimensions,
                     CASE WHEN method='fifo' THEN coalesce(c.doc->>'lot','') ELSE '' END
            UNION ALL
            SELECT z.registration_token,z.posting_date,'zero_receipt',z.receipt_id,r.command->>'valuation_method',
                z.destination_account,z.destination_dimensions,
                CASE WHEN method='fifo' THEN coalesce(r.command #>> '{document,lot}','') ELSE '' END,
                jsonb_agg(jsonb_build_object('line',z.source_line_id,'entry',z.source_entry_id,
                    'qty',z.quantity,'book',0) ORDER BY z.ordinal)
            FROM accounting.zero_allocation_cost_stream(org,inventory_code,site,product,cutoff,before_entry) z
            JOIN accounting.inventory_zero_value_disposal_receipt r ON r.id=z.receipt_id
            GROUP BY z.registration_token,z.posting_date,z.receipt_id,r.command->>'valuation_method',
                     z.destination_account,z.destination_dimensions,
                     CASE WHEN method='fifo' THEN coalesce(r.command #>> '{document,lot}','') ELSE '' END
        )
        SELECT l.token,l.posting_date,l.line_id,CASE WHEN l.quantity IS NULL THEN 'value' ELSE 'stock' END AS kind,
            NULL::integer AS identity,NULL::text AS valuation_method,NULL::text AS destination_account,l.dimensions,
            '' AS lot,NULL::jsonb AS portions,l.side,l.quantity,l.amount,l.acquisition_line_id,l.acquisition_entry_id,
            l.currency,l.category,l.cash,l.verified_value
        FROM ledger l WHERE l.quantity IS NULL OR l.side='debit'
          OR NOT EXISTS (SELECT 1 FROM dispositions d WHERE d.kind='entry' AND d.token=l.token)
        UNION ALL
        SELECT d.token,d.posting_date,NULL,d.kind,d.identity,d.valuation_method,d.destination_account,d.dimensions,
               d.lot,d.portions,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL FROM dispositions d
        ORDER BY posting_date,token,line_id
    LOOP
        IF ev.posting_date>cutoff THEN RAISE EXCEPTION 'Itemized cost history has a later movement'; END IF;
        IF ev.kind IN ('stock','value') AND (
            ev.currency IS DISTINCT FROM 'BYN' OR ev.category IS DISTINCT FROM 'asset' OR ev.cash
            OR coalesce(ev.dimensions->>'lot','')='' OR ev.side NOT IN ('debit','credit')
        ) THEN RAISE EXCEPTION 'Itemized cost requires owned BYN inventory'; END IF;
        IF ev.kind='stock' THEN
            IF ev.side<>'debit' OR ev.quantity<=0 THEN
                RAISE EXCEPTION 'Itemized cost requires proven disposition origins';
            END IF;
            SELECT coalesce(sum((s.value->>'amount_byn')::numeric*100),0) INTO extra_cents
            FROM jsonb_array_elements(origin_shares) AS s(value)
            WHERE (s.value->>'source_line_id')::integer=ev.line_id AND (s.value->>'source_entry_id')::integer=ev.token;
            layers := layers||jsonb_build_object('line',ev.line_id,'entry',ev.token,'dimensions',ev.dimensions,
                'qty',ev.quantity,'before',ev.amount*100,'after',ev.amount*100+extra_cents);
        ELSIF ev.kind='value' THEN
            IF NOT ev.verified_value THEN
                RAISE EXCEPTION 'Itemized cost history requires verified inventory value corrections';
            END IF;
            SELECT (s.ord-1)::integer,s.value INTO STRICT idx,layer
            FROM jsonb_array_elements(layers) WITH ORDINALITY AS s(value,ord)
            WHERE (s.value->>'qty')::numeric>0 AND s.value->'dimensions'=ev.dimensions
              AND (ev.acquisition_line_id IS NULL OR (s.value->>'line')::integer=ev.acquisition_line_id
                   AND (s.value->>'entry')::integer=ev.acquisition_entry_id);
            extra_cents := CASE WHEN ev.side='debit' THEN ev.amount*100 ELSE -ev.amount*100 END;
            IF least((layer->>'before')::numeric,(layer->>'after')::numeric)+extra_cents<0 THEN
                RAISE EXCEPTION 'Itemized cost history makes an acquisition value negative';
            END IF;
            layers := jsonb_set(layers,ARRAY[idx::text],layer||jsonb_build_object(
                'before',(layer->>'before')::numeric+extra_cents,'after',(layer->>'after')::numeric+extra_cents));
            IF method='weighted_average' AND ev.acquisition_line_id IS NULL THEN
                SELECT sum((value->>'before')::numeric),sum((value->>'after')::numeric) INTO before_total,after_total
                FROM jsonb_array_elements(layers);
                layers := accounting.redistribute_itemized_pool(layers,before_total,after_total,'');
            END IF;
        ELSE
            IF ev.valuation_method IS DISTINCT FROM method THEN
                RAISE EXCEPTION 'Itemized cost history differs from the selected valuation method';
            END IF;
            SELECT coalesce(sum((value->>'qty')::numeric),0),coalesce(sum((value->>'before')::numeric),0),
                coalesce(sum((value->>'after')::numeric),0) INTO pool_qty,before_total,after_total
            FROM jsonb_array_elements(layers) WHERE ev.lot='' OR value #>> '{dimensions,lot}'=ev.lot;
            taken := 0;
            stable_take := 0;
            new_take := 0;
            SELECT sum((value->>'qty')::numeric) INTO STRICT intended_qty FROM jsonb_array_elements(ev.portions);
            IF intended_qty IS NULL OR intended_qty<=0 OR intended_qty>pool_qty THEN
                RAISE EXCEPTION 'Itemized cost exceeds its available pool';
            END IF;
            IF method='weighted_average' AND EXISTS (
                WITH amounts AS (
                    SELECT ord,(value->>'book')::numeric AS saved,(value->>'qty')::numeric AS qty,
                        accounting.round_itemized_average(before_total,(value->>'qty')::numeric,pool_qty) AS rounded,
                        accounting.round_itemized_average(before_total,intended_qty,pool_qty) AS total
                    FROM jsonb_array_elements(ev.portions) WITH ORDINALITY AS s(value,ord)
                ), exact AS (
                    SELECT *,CASE WHEN ord=jsonb_array_length(ev.portions)
                        THEN total-coalesce(sum(rounded) OVER (ORDER BY ord ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0)
                        ELSE rounded END AS residual_rounded,
                        div(total*qty,intended_qty) AS floor,mod(total*qty,intended_qty) AS fraction
                    FROM amounts
                )
                SELECT 1 FROM (
                    SELECT saved, CASE WHEN min(residual_rounded) OVER ()<0
                         THEN floor+(row_number() OVER (ORDER BY fraction DESC,ord)<=total-sum(floor) OVER ())::integer
                         ELSE residual_rounded END AS expected
                    FROM exact
                ) parts WHERE saved IS DISTINCT FROM expected
            ) THEN RAISE EXCEPTION 'Itemized cost history differs from the saved average acquisition shares'; END IF;
            FOR portion IN
                SELECT p.* FROM jsonb_array_elements(ev.portions) WITH ORDINALITY AS s(value,ord)
                CROSS JOIN LATERAL jsonb_to_record(s.value) AS p(line integer, entry integer, qty numeric, book numeric)
                ORDER BY s.ord
            LOOP
                SELECT (s.ord-1)::integer,s.value INTO STRICT idx,layer
                FROM jsonb_array_elements(layers) WITH ORDINALITY AS s(value,ord)
                WHERE (s.value->>'qty')::numeric>0 AND (ev.lot='' OR s.value #>> '{dimensions,lot}'=ev.lot)
                ORDER BY s.ord LIMIT 1;
                available := (layer->>'qty')::numeric;
                IF (layer->>'line')::integer IS DISTINCT FROM portion.line
                    OR (layer->>'entry')::integer IS DISTINCT FROM portion.entry
                    OR portion.qty IS DISTINCT FROM least(available,intended_qty-taken) THEN
                    RAISE EXCEPTION 'Itemized cost differs from the policy-selected acquisition';
                END IF;
                IF ev.valuation_method='fifo' THEN
                    source_cents := (layer->>'before')::numeric;
                    extra_cents := (layer->>'after')::numeric;
                    IF accounting.round_itemized_cost(source_cents,portion.qty,available)<>portion.book THEN
                        RAISE EXCEPTION 'Itemized cost history differs from the saved disposition';
                    END IF;
                    extra_cents := accounting.round_itemized_cost(extra_cents,portion.qty,available);
                    layer := layer||jsonb_build_object('before',source_cents-portion.book,
                        'after',(layer->>'after')::numeric-extra_cents);
                    new_take := new_take+extra_cents;
                END IF;
                layers := jsonb_set(layers,ARRAY[idx::text],layer||jsonb_build_object('qty',available-portion.qty));
                stable_take := stable_take+portion.book;
                taken := taken+portion.qty;
            END LOOP;
            IF ev.valuation_method='weighted_average' THEN
                IF accounting.round_itemized_average(before_total,taken,pool_qty)<>stable_take THEN
                    RAISE EXCEPTION 'Itemized cost history differs from the saved average disposition';
                END IF;
                new_take := accounting.round_itemized_average(after_total,taken,pool_qty);
                layers := accounting.redistribute_itemized_pool(layers,before_total-stable_take,after_total-new_take,ev.lot);
            END IF;
            delta := new_take-stable_take;
            destinations := destinations||jsonb_build_object('kind',ev.kind,'identity',ev.identity,'account',
                ev.destination_account,'dimensions',ev.dimensions,'delta_byn',(delta*0.01)::numeric(20,2)::text);
        END IF;
    END LOOP;
    IF method='weighted_average' THEN
        SELECT coalesce(sum((value->>'before')::numeric),0),coalesce(sum((value->>'after')::numeric),0)
            INTO before_total,after_total FROM jsonb_array_elements(layers);
        layers := accounting.redistribute_itemized_pool(layers,before_total,after_total,'');
    END IF;
    RETURN destinations||coalesce((SELECT jsonb_agg(jsonb_build_object('kind','inventory','source_entry_id',value->'entry',
        'source_line_id',value->'line','account',inventory_code,'dimensions',value->'dimensions',
        'delta_byn',(((value->>'after')::numeric-(value->>'before')::numeric)*0.01)::numeric(20,2)::text) ORDER BY ord)
        FROM jsonb_array_elements(layers) WITH ORDINALITY AS s(value,ord) WHERE (value->>'qty')::numeric>0),'[]'::jsonb);
END $replay$;

CREATE FUNCTION accounting.verify_itemized_inventory_package(target integer, check_classification boolean,
    replay_costs boolean DEFAULT true) RETURNS void
LANGUAGE plpgsql AS $guard$
DECLARE p accounting.late_pool_package; e accounting.entry; primary_doc jsonb; expense integer;
    plan jsonb; allocation jsonb; classified jsonb; issue text; method text; rule jsonb; pool record;
    destinations jsonb := '[]';
BEGIN
    SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=target;
    SELECT * INTO STRICT e FROM accounting.entry WHERE id=p.late_entry_id;
    SELECT d.document::jsonb,h.id INTO primary_doc,expense FROM procurement.additional_expense_revision d
    JOIN procurement.additional_expense_document h ON h.id=d.expense_id AND h.organization_id=e.organization_id
    WHERE e.source=('procurement:additional-expense:'||h.id) AND d.version=e.source_version;
    IF primary_doc->>'expense_scope' IS DISTINCT FROM 'itemized_inventory' THEN
        IF EXISTS (
            SELECT 1 FROM procurement.additional_expense_document h JOIN procurement.additional_expense_revision d
              ON d.expense_id=h.id
            WHERE h.organization_id=e.organization_id AND d.document->>'expense_scope'='itemized_inventory'
              AND h.id::text IN (p.preview->>'expense_id',p.calculation->>'expense_id')
              AND (primary_doc IS NULL OR e.source IS DISTINCT FROM ('procurement:additional-expense:'||h.id)
                   OR d.version::text IN (p.calculation->>'source_version',
                                          p.command #>> '{allocation,expected_version}'))
        ) THEN RAISE EXCEPTION 'Itemized expense package requires the exact ledger source'; END IF;
        RETURN;
    END IF;
    allocation := p.command->'allocation';
    IF p.calculation->'document' IS DISTINCT FROM primary_doc
       OR p.calculation->>'expense_id' IS DISTINCT FROM expense::text
       OR p.preview->>'expense_id' IS DISTINCT FROM expense::text
       OR p.calculation->>'source_version' IS DISTINCT FROM e.source_version::text
       OR e.source_version::text IS DISTINCT FROM allocation->>'expected_version'
       OR e.document_date::text IS DISTINCT FROM primary_doc->>'document_date'
       OR e.operation_date::text IS DISTINCT FROM primary_doc->>'operation_date'
       OR e.posting_date::text IS DISTINCT FROM allocation->>'posting_date'
       OR e.policy_id::text IS DISTINCT FROM allocation->>'policy_id' THEN
        RAISE EXCEPTION 'Itemized expense package requires the exact ledger source';
    END IF;
    IF NOT replay_costs THEN RETURN; END IF;

    plan := accounting.itemized_inventory_plan(e.organization_id,expense,e.source_version);
    classified := p.command #> '{accounts,excluded_costs}';
    IF check_classification THEN
        issue := accounting.period_expense_rows_issue(e.organization_id,primary_doc,classified,e.posting_date);
        IF issue IS NOT NULL THEN RAISE EXCEPTION '%', issue; END IF;
    END IF;
    IF plan ? 'error' OR p.calculation->'row_apportionment' IS DISTINCT FROM plan->'row_apportionment'
       OR p.calculation->'source_apportionment' IS DISTINCT FROM plan->'source_apportionment'
       OR (allocation->>'capitalizable_amount_byn')::numeric IS DISTINCT FROM (plan->>'capitalizable_byn')::numeric
       OR (allocation->>'excluded_amount_byn')::numeric IS DISTINCT FROM (plan->>'excluded_byn')::numeric
       OR (SELECT count(*) FROM accounting.line l WHERE l.entry_id=e.id AND l.category='liability')<>1
       OR NOT EXISTS (
           SELECT 1 FROM accounting.line l WHERE l.entry_id=e.id AND l.side='credit' AND l.category='liability'
             AND l.account_code=p.command #>> '{accounts,settlement_account}' AND l.account_code ~ '^60([.]|$)'
             AND l.amount=(primary_doc->>'amount')::numeric
             AND l.dimensions::jsonb=jsonb_build_object('counterparty',primary_doc->'supplier',
                   'contract',primary_doc->'contract','settlement_document',primary_doc->'invoice_reference')
       ) OR EXISTS (
           SELECT 1 FROM accounting.line l WHERE l.entry_id=e.id AND (l.currency<>'BYN' OR l.cash
               OR l.quantity IS NOT NULL OR (l.dimensions::jsonb ? 'expense_source_line' AND NOT
                   (l.account_code ~ '^18([.]|$)' AND l.category='asset'
                    OR l.account_code ~ '^(44|90|91)([.]|$)' AND l.category='expense')))
       ) THEN
        RAISE EXCEPTION 'Itemized inventory pool must match its supplier rows and exact acquisition allocations';
    END IF;
    SELECT inventory_method,late_cost_allocation::jsonb INTO STRICT method,rule FROM accounting.policy
      WHERE id=e.policy_id AND organization_id=e.organization_id AND effective_from<=e.posting_date;
    IF method NOT IN ('fifo','weighted_average') OR method IS DISTINCT FROM p.calculation->>'inventory_method'
        OR rule IS NULL OR rule IS DISTINCT FROM p.calculation->'rule'
        OR coalesce(rule->>'basis','') NOT IN ('quantity','received_value')
        OR rule->>'rounding' IS DISTINCT FROM 'largest_remainder_cent' THEN
        RAISE EXCEPTION 'Itemized inventory pool must use its reviewed valuation policy';
    END IF;
    FOR pool IN
        SELECT DISTINCT l.account_code,l.dimensions->>'warehouse' AS site,l.dimensions->>'sku' AS product
        FROM jsonb_array_elements(plan->'source_apportionment') AS s(value)
        JOIN accounting.line l ON l.id=(s.value->>'source_line_id')::integer
        WHERE (s.value->>'amount_byn')::numeric>0
    LOOP
        destinations := destinations||accounting.itemized_pool_destinations(e.organization_id,e.posting_date,e.id,
            pool.account_code,pool.site,pool.product,method,plan->'source_apportionment');
    END LOOP;
    IF EXISTS (
        (SELECT value FROM jsonb_array_elements(destinations)
          EXCEPT ALL SELECT value FROM jsonb_array_elements(p.calculation->'destinations'))
        UNION ALL
        (SELECT value FROM jsonb_array_elements(p.calculation->'destinations')
          EXCEPT ALL SELECT value FROM jsonb_array_elements(destinations))
    ) OR EXISTS (
        WITH expected AS (
            SELECT d.account,CASE WHEN d.delta_byn>0 THEN 'debit' ELSE 'credit' END AS side,
                   abs(d.delta_byn) AS amount,d.dimensions
            FROM jsonb_to_recordset(destinations) AS d(account text,delta_byn numeric,dimensions jsonb)
            WHERE d.delta_byn<>0
            UNION ALL
            SELECT c.account,'debit',c.amount_byn,c.dimensions
            FROM jsonb_to_recordset(classified) AS c(account text,amount_byn numeric,dimensions jsonb)
        ), posted AS (
            SELECT l.account_code,l.side,l.amount,l.dimensions::jsonb
            FROM accounting.line l WHERE l.entry_id=e.id AND l.category<>'liability'
        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM posted)
        UNION ALL
        (SELECT * FROM posted EXCEPT ALL SELECT * FROM expected)
    ) THEN
        RAISE EXCEPTION 'Itemized inventory posting differs from replayed acquisition costs and destinations';
    END IF;
END $guard$;

CREATE FUNCTION accounting.require_itemized_inventory_classification() RETURNS trigger
LANGUAGE plpgsql AS $guard$
BEGIN
    PERFORM accounting.verify_itemized_inventory_package(NEW.id,true);
    RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER verified_itemized_inventory_classification AFTER INSERT ON accounting.late_pool_package
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.calculation #>> '{document,expense_scope}'='itemized_inventory')
    EXECUTE FUNCTION accounting.require_itemized_inventory_classification();
"""


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected itemized inventory SQL definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def _patches():
    primary = "procurement.period_expense_primary_rows_valid(jsonb)"
    source = "procurement.guard_additional_expense_revision()"
    classified = "accounting.period_expense_rows_issue(integer,jsonb,jsonb,date)"
    legacy = "accounting.guard_period_expense_row_allocations()"
    marker = "accounting.require_itemized_expense_source()"
    pool = "accounting.verify_late_pool_package(integer)"
    legacy_scope = """NEW.document->>'expense_scope' <> 'period' OR NEW.document->>'currency' IS DISTINCT FROM 'BYN'
        OR jsonb_array_length(NEW.document::jsonb->'receipt_lines') <> 0"""
    mixed_scope = """NEW.document->>'expense_scope' NOT IN ('period','itemized_inventory')
        OR NEW.document->>'currency' IS DISTINCT FROM 'BYN'
        OR CASE WHEN NEW.document->>'expense_scope'='period' THEN
          jsonb_array_length(NEW.document::jsonb->'receipt_lines') <> 0
        ELSE NOT (NEW.document::jsonb ? 'expense_lines')
        END"""
    marker_end = """    ) THEN
        RAISE EXCEPTION 'Expense source lines require their confirmed supplier primary document';"""
    return (
        (source, legacy_scope, mixed_scope),
        (primary, "doc->>'expense_scope' IS DISTINCT FROM 'period'", "coalesce(doc->>'expense_scope','') NOT IN ('period','itemized_inventory')"),
        (primary, "'net_amount','input_vat']", "'net_amount','input_vat','inventory_allocation']"),
        (primary, "    RETURN NOT EXISTS (", """    IF doc->>'expense_scope'='period' AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line) WHERE r.line ? 'inventory_allocation'
    ) THEN RETURN false; END IF;
    IF doc->>'expense_scope'='itemized_inventory' AND NOT procurement.inventory_expense_rows_valid(doc)
    THEN RETURN false; END IF;
    RETURN NOT EXISTS ("""),
        (classified, "AS r(line_number integer,net_amount numeric,input_vat numeric)",
         "AS r(line_number integer,net_amount numeric,input_vat numeric,inventory_allocation jsonb)"),
        (classified, "b.net IS DISTINCT FROM r.net_amount OR b.vat IS DISTINCT FROM r.input_vat",
         """coalesce(b.net,0) IS DISTINCT FROM CASE WHEN r.inventory_allocation IS NULL THEN r.net_amount ELSE 0 END
           OR coalesce(b.vat,0) IS DISTINCT FROM r.input_vat"""),
        (legacy, "IF NOT (primary_doc ? 'expense_lines')", """IF primary_doc->>'expense_scope'='itemized_inventory' THEN
        RAISE EXCEPTION 'Itemized inventory expenses require their reviewed pool posting';
    END IF;
    IF NOT (primary_doc ? 'expense_lines')"""),
        (marker, marker_end, """    ) AND NOT EXISTS (
        SELECT 1 FROM accounting.entry e JOIN accounting.late_pool_package p
          ON p.late_entry_id=e.id AND p.organization_id=e.organization_id
        JOIN procurement.additional_expense_document h ON h.organization_id=e.organization_id
          AND e.source=('procurement:additional-expense:'||h.id)
        JOIN procurement.additional_expense_revision d ON d.expense_id=h.id AND d.version=e.source_version
        WHERE e.id=NEW.entry_id AND d.document->>'expense_scope'='itemized_inventory'
    ) THEN
        RAISE EXCEPTION 'Expense source lines require their confirmed supplier primary document';"""),
        (pool, "IF p.id IS NULL THEN RAISE EXCEPTION 'V3 pool package is missing'; END IF;",
         """IF p.id IS NULL THEN RAISE EXCEPTION 'V3 pool package is missing'; END IF;
      PERFORM accounting.verify_itemized_inventory_package(target,false,false);"""),
    )


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(DDL)
        for function, old, new in _patches():
            _replace(function, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision WHERE document->>'expense_scope'='itemized_inventory') THEN
          RAISE EXCEPTION 'Cannot downgrade with itemized inventory expense history';
        END IF;
      END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    op.execute("""
        DROP TRIGGER verified_itemized_inventory_classification ON accounting.late_pool_package;
        DROP FUNCTION accounting.require_itemized_inventory_classification();
        DROP FUNCTION accounting.verify_itemized_inventory_package(integer,boolean,boolean);
        DROP FUNCTION accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb);
        DROP FUNCTION accounting.round_itemized_average(numeric,numeric,numeric);
        DROP FUNCTION accounting.itemized_decimal_quotient(numeric,numeric);
        DROP FUNCTION accounting.round_itemized_cost(numeric,numeric,numeric);
        DROP FUNCTION accounting.redistribute_itemized_pool(jsonb,numeric,numeric,text);
        DROP FUNCTION accounting.itemized_inventory_plan(integer,integer,integer);
        DROP FUNCTION procurement.inventory_expense_rows_valid(jsonb);
    """)
