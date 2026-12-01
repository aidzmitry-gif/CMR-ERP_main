CREATE FUNCTION sales.assert_service_invoice_lines(snapshot jsonb, org integer, supply_mode text, reservation text)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    lines jsonb := snapshot->'lines';
    items jsonb := snapshot->'items';
    row_entry record;
    line jsonb;
    service_no integer;
    seen integer[] := ARRAY[]::integer[];
    card record;
    price sales.customer_service_price;
    price_facts jsonb;
    currency_code text := snapshot->>'currency';
    invoice_day date;
    qty numeric;
    gross numeric;
    net numeric;
    rate_factor numeric;
    gross_total numeric := 0.00;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(
            (CASE WHEN jsonb_typeof(lines) = 'array' THEN lines ELSE '[]'::jsonb END)
            || (CASE WHEN jsonb_typeof(items) = 'array' THEN items ELSE '[]'::jsonb END)
        ) l
        WHERE l->>'line_kind' = 'service' OR l ?| ARRAY['service_id', 'service_code', 'service', 'service_price_version']
    ) THEN
        RETURN false;
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed'
       OR supply_mode IS DISTINCT FROM 'stock' OR reservation IS NULL
       OR snapshot @> '{"additional":true}'::jsonb
       OR snapshot->'organization_id' IS DISTINCT FROM to_jsonb(org)
       OR jsonb_typeof(lines) IS DISTINCT FROM 'array' OR items IS DISTINCT FROM lines
       OR (snapshot->>'document_date' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$') IS NOT TRUE
       OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(lines) l WHERE coalesce(l->>'sku_code', '') <> '')
       OR jsonb_array_length(lines) > 1000 THEN
        RAISE check_violation USING MESSAGE = 'Invalid mixed service invoice scope';
    END IF;
    invoice_day := (snapshot->>'document_date')::date;
    PERFORM 1 FROM accounting.organization WHERE id = org FOR UPDATE;
    PERFORM 1 FROM public.ref_currency WHERE code = currency_code AND is_active FOR SHARE;
    IF NOT FOUND THEN
        RAISE check_violation USING MESSAGE = 'Service invoice currency is inactive';
    END IF;
    FOR row_entry IN SELECT value, ordinality FROM jsonb_array_elements(lines) WITH ORDINALITY LOOP
        line := row_entry.value;
        IF line->'line_no' IS DISTINCT FROM to_jsonb(row_entry.ordinality)
           OR (line->>'total' ~ '^(0|[1-9][0-9]{0,11})[.][0-9]{2}$') IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Invalid mixed service invoice line numbering';
        END IF;
        gross_total := gross_total + (line->>'total')::numeric;
        IF line->>'line_kind' IS DISTINCT FROM 'service' THEN
            IF cardinality(seen) > 0 OR coalesce(line->>'sku_code', '') = ''
               OR line ?| ARRAY['service_id', 'service_code', 'service', 'service_price_version'] THEN
                RAISE check_violation USING MESSAGE = 'Invalid mixed goods invoice line';
            END IF;
            CONTINUE;
        END IF;
        IF line ?| ARRAY['sku_code', 'sku_id', 'item_id']
           OR jsonb_typeof(line->'service_id') IS DISTINCT FROM 'number'
           OR (line->>'service_id' ~ '^[1-9][0-9]{0,9}$') IS NOT TRUE
           OR (line->>'qty' ~ '^(0|[1-9][0-9]{0,11})[.][0-9]{2}$') IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Invalid service invoice line identity or quantity';
        END IF;
        service_no := (line->>'service_id')::integer;
        qty := (line->>'qty')::numeric;
        IF service_no = ANY(seen) OR qty <= 0 THEN
            RAISE check_violation USING MESSAGE = 'Duplicate customer service or nonpositive quantity';
        END IF;
        seen := array_append(seen, service_no);
        SELECT s.id, s.code, s.title, u.id AS unit_id, u.code AS unit_code, u.title AS unit_title
          INTO card FROM sales.customer_service s JOIN public.ref_unit u ON u.id = s.unit_id
          WHERE s.id = service_no AND s.organization_id = org AND u.is_active FOR SHARE;
        IF NOT FOUND OR line->'service' IS DISTINCT FROM jsonb_build_object(
            'id', card.id, 'code', card.code, 'title', card.title, 'organization_id', org,
            'unit_id', card.unit_id, 'unit_code', card.unit_code, 'unit_title', card.unit_title
        ) OR line->>'service_code' IS DISTINCT FROM card.code OR line->>'name' IS DISTINCT FROM card.title
          OR line->>'unit' IS DISTINCT FROM card.unit_code THEN
            RAISE check_violation USING MESSAGE = 'Service invoice does not match its organization and unit';
        END IF;
        SELECT * INTO price FROM sales.customer_service_price p
          WHERE p.service_id = service_no AND p.currency = currency_code AND p.effective_from <= invoice_day
          ORDER BY p.effective_from DESC, p.revision DESC LIMIT 1;
        price_facts := jsonb_build_object(
            'id', price.id, 'service_id', service_no, 'organization_id', org, 'revision', price.revision,
            'currency', price.currency, 'effective_from', to_char(price.effective_from, 'YYYY-MM-DD'),
            'state', price.state, 'gross_unit', price.gross_unit::text, 'vat_rate', price.vat_rate::text,
            'vat_basis', price.vat_basis, 'source_evidence', price.source_evidence, 'actor', price.actor
        );
        IF price.state IS DISTINCT FROM 'active'
           OR line->'service_price_version' IS DISTINCT FROM
                 price_facts || jsonb_build_object('content_digest', accounting.financial_sha(price_facts))
           OR line->>'currency' IS DISTINCT FROM currency_code
             OR line->>'gross_unit' IS DISTINCT FROM price.gross_unit::text
             OR line->>'vat_rate' IS DISTINCT FROM price.vat_rate::text
             OR line->>'vat_basis' IS DISTINCT FROM price.vat_basis
             OR line->>'algorithm' IS DISTINCT FROM 'gross_net_first_half_up_v1' THEN
            RAISE check_violation USING MESSAGE = 'Service invoice price is stale or inconsistent';
        END IF;
        gross := round(qty * price.gross_unit, 2);
        -- Work in cents and hundredths of VAT percent before rounding the net.
        rate_factor := 10000 + price.vat_rate * 100;
        net := round(div(2 * gross * 1000000 + rate_factor, 2 * rate_factor) / 100, 2);
        IF gross >= 1000000000000 OR line->>'total' IS DISTINCT FROM gross::text
           OR line->>'net' IS DISTINCT FROM net::text OR line->>'tax' IS DISTINCT FROM (gross-net)::text THEN
            RAISE check_violation USING MESSAGE = 'Service invoice amounts do not match its price and VAT';
        END IF;
    END LOOP;
    IF gross_total >= 1000000000000 OR snapshot->>'amount' IS DISTINCT FROM gross_total::text THEN
        RAISE check_violation USING MESSAGE = 'Mixed invoice total does not match its lines';
    END IF;
    RETURN true;
END $$;

CREATE FUNCTION sales.verify_service_invoice_receipt()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    invoice sales.deal_document;
BEGIN
    SELECT * INTO invoice FROM sales.deal_document WHERE id = NEW.document_id;
    IF sales.assert_service_invoice_lines(
        invoice.snapshot_json::jsonb, NEW.organization_id,
        CASE WHEN invoice.reserve_status = 'reserved' THEN coalesce(invoice.snapshot_json->>'reserve_mode', 'stock') END,
        NEW.reservation_digest
    ) THEN
        IF invoice.kind IS DISTINCT FROM 'invoice' OR invoice.deal_id IS DISTINCT FROM NEW.deal_id
           OR invoice.amount IS DISTINCT FROM (invoice.snapshot_json->>'amount')::numeric THEN
            RAISE check_violation USING MESSAGE = 'Mixed service receipt does not match its invoice';
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER verify_service_invoice_receipt
BEFORE INSERT ON sales.invoice_issuance_receipt
FOR EACH ROW EXECUTE FUNCTION sales.verify_service_invoice_receipt();
