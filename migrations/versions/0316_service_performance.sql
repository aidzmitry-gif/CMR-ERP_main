CREATE FUNCTION sales.check_service_performance() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    inv sales.deal_document;
    issue sales.invoice_issuance_receipt;
    e accounting.entry;
    policy accounting.policy;
    agreement sales.deal_document;
    command jsonb := NEW.snapshot::jsonb->'command';
    result jsonb := NEW.snapshot::jsonb->'result';
    requested jsonb;
    performed jsonb;
    original jsonb;
    buyer jsonb;
    detail jsonb;
    settings jsonb;
    expected_lines jsonb := '[]'::jsonb;
    actual_lines jsonb;
    n integer;
    last_n integer := 0;
    v date;
    qty numeric;
    already numeric;
    last_performed date;
    ordered numeric;
    line_gross numeric;
    line_net numeric;
    old_gross numeric;
    new_gross numeric;
    gross numeric;
    net numeric;
    vat numeric;
    net_total numeric := 0;
    vat_total numeric := 0;
    gross_total numeric := 0;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE check_violation USING MESSAGE = 'Service act requires READ COMMITTED';
    END IF;
    PERFORM 1 FROM accounting.organization WHERE id = NEW.organization_id FOR UPDATE;
    SELECT * INTO inv FROM sales.deal_document WHERE id = NEW.document_id FOR UPDATE;
    SELECT * INTO issue FROM sales.invoice_issuance_receipt WHERE document_id = inv.id;
    IF issue.document_id IS NULL OR inv.kind <> 'invoice' OR inv.status NOT IN ('issued','paid','posted')
       OR inv.superseded_by_id IS NOT NULL OR inv.snapshot_json->>'currency' IS DISTINCT FROM 'BYN'
       OR issue.deal_id IS DISTINCT FROM inv.deal_id OR issue.organization_id IS DISTINCT FROM NEW.organization_id
       OR issue.document_version IS DISTINCT FROM inv.version OR inv.version IS DISTINCT FROM NEW.document_version
       OR issue.content_sha256 IS DISTINCT FROM inv.content_sha256
       OR inv.content_sha256 IS DISTINCT FROM NEW.content_sha256
       OR encode(sha256(convert_to(inv.original_html,'UTF8')),'hex') IS DISTINCT FROM issue.content_sha256
       OR encode(sha256(convert_to(sales.invoice_original_json(inv.snapshot_json),'UTF8')),'hex')
           IS DISTINCT FROM issue.snapshot_digest THEN
        RAISE check_violation USING MESSAGE = 'Service act requires its verified active invoice';
    END IF;
    IF encode(sha256(convert_to(sales.invoice_original_json(command::json),'UTF8')),'hex')
          IS DISTINCT FROM NEW.request_digest
       OR command->>'expected_content_sha256' IS DISTINCT FROM NEW.content_sha256
       OR command->'expected_version' IS DISTINCT FROM to_jsonb(NEW.document_version)
       OR command->>'request_key' IS DISTINCT FROM NEW.request_key
       OR command->>'act_number' IS DISTINCT FROM NEW.act_number
       OR (command->>'performed_on' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$') IS NOT TRUE
       OR length(btrim(NEW.act_number)) = 0 OR length(coalesce(command->>'evidence','')) NOT BETWEEN 3 AND 500
       OR result->>'id' IS DISTINCT FROM NEW.id
       OR result->'document_id' IS DISTINCT FROM to_jsonb(NEW.document_id)
       OR result->'entry_id' IS DISTINCT FROM to_jsonb(NEW.entry_id)
       OR result->>'act_number' IS DISTINCT FROM NEW.act_number
       OR result->>'performed_on' IS DISTINCT FROM command->>'performed_on'
       OR result->>'currency' IS DISTINCT FROM 'BYN'
       OR jsonb_typeof(command->'lines') IS DISTINCT FROM 'array'
       OR jsonb_typeof(result->'lines') IS DISTINCT FROM 'array'
       OR jsonb_array_length(command->'lines') NOT BETWEEN 1 AND 250
       OR jsonb_array_length(command->'lines') <> jsonb_array_length(result->'lines') THEN
        RAISE check_violation USING MESSAGE = 'Service act command and response do not match';
    END IF;
    v := (command->>'performed_on')::date;
    IF v < (inv.snapshot_json->>'document_date')::date OR v > (now() AT TIME ZONE 'Europe/Minsk')::date THEN
        RAISE check_violation USING MESSAGE = 'Service act date is outside invoice bounds';
    END IF;
    SELECT * INTO e FROM accounting.entry WHERE id = NEW.entry_id FOR UPDATE;
    SELECT * INTO policy FROM accounting.policy p WHERE p.organization_id = NEW.organization_id AND p.effective_from <= v
        ORDER BY p.effective_from DESC LIMIT 1;
    settings := policy.document_posting::jsonb->'sales';
    IF e.id IS NULL OR e.organization_id IS DISTINCT FROM NEW.organization_id
       OR policy.id IS NULL OR settings IS NULL OR e.policy_id IS DISTINCT FROM policy.id
       OR e.source IS DISTINCT FROM 'sales:service-performance:'||NEW.id
       OR e.rule_version <> 'customer-service-sale-v1' OR e.operation <> 'customer_service_sale'
       OR e.source_version <> 1 OR e.correction_of IS NOT NULL OR e.opening
       OR e.document_date <> v OR e.operation_date <> v OR e.posting_date <> v
       OR e.explanation IS DISTINCT FROM 'Акт '||NEW.act_number||'. '||(command->>'evidence') THEN
        RAISE check_violation USING MESSAGE = 'Service act must match its exact automatic accounting entry';
    END IF;
    buyer := jsonb_build_object('counterparty', inv.snapshot_json->'buyer'->>'name',
        'counterparty_id', inv.snapshot_json->'buyer'->>'counterparty_id');
    IF coalesce(inv.snapshot_json->'buyer'->>'unp','') <> '' THEN
        buyer := buyer || jsonb_build_object('counterparty_unp', inv.snapshot_json->'buyer'->>'unp');
    END IF;
    IF NEW.snapshot::jsonb->'buyer_dimensions' ? 'contract_id' THEN
        SELECT * INTO agreement FROM sales.deal_document d
            WHERE d.id = (NEW.snapshot->'buyer_dimensions'->>'contract_id')::integer AND d.deal_id = inv.deal_id
            AND d.kind = 'contract' AND d.status IN ('issued','paid','posted') AND d.superseded_by_id IS NULL
            AND (d.snapshot_json::jsonb->'invoice_reference' = jsonb_build_object('document_id', inv.id,'version',inv.version)
                 OR d.snapshot_json::jsonb->'invoice_basis' = jsonb_build_object('document_id', inv.id,'version',inv.version))
            AND d.snapshot_json::jsonb->'party'->'legal_entity_id' = inv.snapshot_json::jsonb->'party'->'legal_entity_id'
            AND d.snapshot_json->'seller'->>'unp' = inv.snapshot_json->'seller'->>'unp'
            AND encode(sha256(convert_to(d.original_html,'UTF8')),'hex') = d.content_sha256;
        IF NOT FOUND THEN
            RAISE check_violation USING MESSAGE = 'Service act refers to an unrelated contract';
        END IF;
        buyer := buyer || jsonb_build_object('contract',agreement.number,'contract_id',agreement.id::text,
            'contract_version',agreement.version::text,'contract_source','sales','contract_title','Договор продажи');
    END IF;
    IF NEW.snapshot::jsonb->'buyer_dimensions' IS DISTINCT FROM buyer THEN
        RAISE check_violation USING MESSAGE = 'Service act buyer dimensions do not match invoice';
    END IF;
    buyer := buyer || jsonb_build_object('settlement_document', 'sales:document:'||inv.id);
    FOR requested, performed IN
        SELECT r.value, a.value FROM jsonb_array_elements(command->'lines') WITH ORDINALITY r
        JOIN jsonb_array_elements(result->'lines') WITH ORDINALITY a USING (ordinality) ORDER BY r.ordinality
    LOOP
        IF jsonb_typeof(requested->'line_no') IS DISTINCT FROM 'number'
           OR (requested->>'line_no' ~ '^[1-9][0-9]{0,3}$') IS NOT TRUE
           OR (requested->>'quantity' ~ '^(0|[1-9][0-9]{0,11})[.][0-9]{2}$') IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Invalid service act quantity or line';
        END IF;
        n := (requested->>'line_no')::integer;
        qty := (requested->>'quantity')::numeric * 100;
        original := inv.snapshot_json::jsonb->'lines'->(n-1);
        IF n <= last_n OR qty <= 0 OR original->'line_no' IS DISTINCT FROM to_jsonb(n)
           OR original->>'line_kind' IS DISTINCT FROM 'service' OR original ? 'sku_code' THEN
            RAISE check_violation USING MESSAGE = 'Service act must refer to a distinct invoice service line';
        END IF;
        last_n := n;
        SELECT coalesce(sum((l->>'quantity')::numeric * 100),0), max((a.snapshot->'result'->>'performed_on')::date)
            INTO already, last_performed
            FROM sales.service_performance a CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'result'->'lines') l
            WHERE a.organization_id = NEW.organization_id AND a.document_id = inv.id AND l->'line_no' = to_jsonb(n);
        IF last_performed > v THEN
            RAISE check_violation USING MESSAGE = 'Service act precedes a posted act for this line';
        END IF;
        ordered := (original->>'qty')::numeric * 100;
        line_gross := (original->>'total')::numeric * 100;
        line_net := (original->>'net')::numeric * 100;
        IF already + qty > ordered THEN
            RAISE check_violation USING MESSAGE = 'Service act exceeds quantity in invoice';
        END IF;
        old_gross := div(2*line_gross*already+ordered,2*ordered);
        new_gross := div(2*line_gross*(already+qty)+ordered,2*ordered);
        gross := round((new_gross-old_gross)/100,2);
        net := CASE WHEN line_gross=0 THEN 0.00 ELSE
            round((div(2*line_net*new_gross+line_gross,2*line_gross)
                 - div(2*line_net*old_gross+line_gross,2*line_gross))/100,2) END;
        vat := gross-net;
        IF performed IS DISTINCT FROM requested || jsonb_build_object(
           'service_id',original->'service_id','service_code',original->'service_code',
           'vat_rate',original->'vat_rate','vat_basis',original->'vat_basis',
           'gross',gross::text,'net',net::text,'tax',vat::text) THEN
            RAISE check_violation USING MESSAGE = 'Service act commercial amounts do not match frozen invoice';
        END IF;
        detail := jsonb_build_object('service_id',original->>'service_id','service_code',original->>'service_code',
            'line_no',n::text,'vat_rate',original->>'vat_rate','vat_basis',original->>'vat_basis');
        IF gross > 0 THEN
            expected_lines := expected_lines || jsonb_build_array(
                jsonb_build_array(settings->>'buyer_account','debit',gross,buyer),
                jsonb_build_array(settings->>'revenue_account','credit',gross,detail));
        END IF;
        IF vat > 0 THEN
            expected_lines := expected_lines || jsonb_build_array(
                jsonb_build_array(settings->>'vat_revenue_account','debit',vat,detail),
                jsonb_build_array(settings->>'vat_payable_account','credit',vat,detail));
        END IF;
        net_total := net_total+net; vat_total := vat_total+vat; gross_total := gross_total+gross;
    END LOOP;
    IF gross_total <= 0 OR result->'totals' IS DISTINCT FROM
            jsonb_build_object('gross',gross_total::text,'net',net_total::text,'tax',vat_total::text) THEN
        RAISE check_violation USING MESSAGE = 'Service act totals do not match invoice allocations';
    END IF;
    IF EXISTS (SELECT 1 FROM accounting.line WHERE entry_id=e.id AND
            (currency <> 'BYN' OR cash OR quantity IS NOT NULL OR original_amount IS NOT NULL)) THEN
        RAISE check_violation USING MESSAGE = 'Service act ledger contains incompatible lines';
    END IF;
    SELECT jsonb_agg(val ORDER BY val) INTO actual_lines FROM (
        SELECT jsonb_build_array(account_code,side,amount,dimensions) val FROM accounting.line WHERE entry_id=e.id
    ) l;
    IF actual_lines IS DISTINCT FROM (SELECT jsonb_agg(val ORDER BY val) FROM jsonb_array_elements(expected_lines) t(val)) THEN
        RAISE check_violation USING MESSAGE = 'Service act ledger does not match the frozen amounts and configured accounts';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER check_service_performance BEFORE INSERT ON sales.service_performance
FOR EACH ROW EXECUTE FUNCTION sales.check_service_performance();
CREATE TRIGGER immutable_service_performance BEFORE UPDATE OR DELETE ON sales.service_performance
FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
CREATE TRIGGER no_truncate_service_performance BEFORE TRUNCATE ON sales.service_performance
FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();

CREATE FUNCTION sales.require_service_performance() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.correction_of IS NOT NULL AND EXISTS (
        SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.correction_of
    ) THEN
        RAISE check_violation USING MESSAGE = 'Service act posting cannot use a generic correction';
    END IF;
    IF (NEW.operation='customer_service_sale' OR NEW.rule_version='customer-service-sale-v1'
        OR lower(btrim(NEW.source)) LIKE 'sales:service-performance:%')
       AND NOT EXISTS (SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.id) THEN
        RAISE check_violation USING MESSAGE = 'Service sale posting requires its verified act';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER require_service_performance AFTER INSERT ON accounting.entry
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (NEW.operation='customer_service_sale' OR NEW.rule_version='customer-service-sale-v1'
      OR lower(btrim(NEW.source)) LIKE 'sales:service-performance:%' OR NEW.correction_of IS NOT NULL)
EXECUTE FUNCTION sales.require_service_performance();

CREATE FUNCTION sales.prevent_service_entry_line_addition() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM accounting.entry WHERE id=NEW.entry_id AND operation='customer_service_sale' FOR UPDATE;
    IF FOUND AND EXISTS (SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.entry_id) THEN
        RAISE check_violation USING MESSAGE = 'Service act lines are immutable';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER prevent_service_entry_line_addition BEFORE INSERT ON accounting.line
FOR EACH ROW EXECUTE FUNCTION sales.prevent_service_entry_line_addition();

CREATE FUNCTION sales.prevent_service_invoice_cancellation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF ((NEW.status='cancelled' AND OLD.status IS DISTINCT FROM 'cancelled')
        OR (NEW.superseded_by_id IS DISTINCT FROM OLD.superseded_by_id AND NEW.superseded_by_id IS NOT NULL))
       AND OLD.snapshot_json::jsonb @> '{"lines":[{"line_kind":"service"}]}' THEN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE check_violation USING MESSAGE = 'Service invoice invalidation requires READ COMMITTED';
        END IF;
        IF EXISTS (SELECT 1 FROM sales.service_performance WHERE document_id=OLD.id) THEN
            RAISE check_violation USING MESSAGE = 'A posted service act blocks invalidation of its invoice';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER prevent_service_invoice_cancellation BEFORE UPDATE OF status,superseded_by_id ON sales.deal_document
FOR EACH ROW WHEN (OLD.kind='invoice') EXECUTE FUNCTION sales.prevent_service_invoice_cancellation();
