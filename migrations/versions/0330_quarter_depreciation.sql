CREATE FUNCTION accounting.verify_quarter_depreciation(
    q accounting.financial_quarter_close_receipt, month_code text, reviewed jsonb
) RETURNS integer[]
LANGUAGE plpgsql AS $$
DECLARE
    plan jsonb := coalesce(reviewed #> '{automatic_checks,depreciation_plan}', '[]');
    published jsonb;
    package jsonb;
    linked jsonb;
    receipt accounting.fixed_asset_depreciation_receipt;
    asset accounting.fixed_asset_register_entry;
    posting accounting.entry;
    first_day date := (month_code||'-01')::date;
    last_day date := (first_day+interval '1 month - 1 day')::date;
    before_amount numeric;
    expected_amount numeric;
    dims jsonb;
    ids integer[] := '{}';
BEGIN
    SELECT coalesce(jsonb_agg(value), '[]') INTO published
    FROM jsonb_array_elements(coalesce(q.snapshot::jsonb->'depreciation_postings', '[]'))
    WHERE value->>'month'=month_code;
    IF jsonb_array_length(plan)<>jsonb_array_length(published)
       OR (plan<>'[]' AND (q.command::jsonb->'automatic_evidence') IS DISTINCT FROM 'true'::jsonb) THEN
        RAISE EXCEPTION 'Quarter depreciation postings must match the reviewed plan';
    END IF;
    FOR package IN SELECT value FROM jsonb_array_elements(plan) LOOP
        SELECT value INTO linked FROM jsonb_array_elements(published)
        WHERE value->'asset_id'=package #> '{command,asset_id}';
        SELECT * INTO receipt FROM accounting.fixed_asset_depreciation_receipt
        WHERE entry_id=(linked->>'entry_id')::integer AND organization_id=q.organization_id;
        IF receipt.entry_id IS NULL OR receipt.entry_id=ANY(ids)
           OR receipt.month IS DISTINCT FROM month_code OR receipt.actor IS DISTINCT FROM q.actor
           OR to_jsonb(receipt.asset_id) IS DISTINCT FROM package #> '{command,asset_id}'
           OR receipt.digest IS DISTINCT FROM package->>'digest'
           OR receipt.digest IS DISTINCT FROM linked->>'digest'
           OR receipt.command::jsonb IS DISTINCT FROM ((package->'command') || jsonb_build_object('digest',receipt.digest))
           OR receipt.calculation::jsonb IS DISTINCT FROM package->'calculation'
           OR linked->>'amount' IS DISTINCT FROM receipt.calculation->>'amount'
           OR NOT EXISTS (SELECT 1 FROM accounting.entry_transaction stamp
              WHERE stamp.entry_id=receipt.entry_id AND stamp.root_transaction=txid_current()) THEN
            RAISE EXCEPTION 'Quarter depreciation requires the exact posted receipt in this transaction';
        END IF;
        SELECT * INTO STRICT asset FROM accounting.fixed_asset_register_entry
        WHERE id=receipt.asset_id AND organization_id=q.organization_id;
        SELECT * INTO STRICT posting FROM accounting.entry
        WHERE id=receipt.entry_id AND organization_id=q.organization_id;
        SELECT coalesce(sum((r.calculation->>'amount')::numeric),0) INTO before_amount
        FROM accounting.fixed_asset_depreciation_receipt r
        WHERE r.organization_id=q.organization_id AND r.asset_id=asset.id AND r.month<month_code;
        expected_amount:=least(round((asset.cost-asset.residual_value)/asset.useful_life_months,2),
                               asset.cost-asset.residual_value-before_amount);
        dims:=asset.dimensions::jsonb||jsonb_build_object('asset',asset.asset_key);
        IF expected_amount<=0 OR asset.depreciation_start>last_day OR asset.depreciation_method<>'straight_line'
           OR receipt.command->>'expected_asset_digest' IS DISTINCT FROM asset.digest
           OR receipt.command->>'posting_date' IS DISTINCT FROM last_day::text
           OR (receipt.command::jsonb->'dimensions') IS DISTINCT FROM '{}'::jsonb
           OR (receipt.command::jsonb->'policy_id') IS DISTINCT FROM reviewed->'policy_id'
           OR to_jsonb(posting.policy_id) IS DISTINCT FROM reviewed->'policy_id'
           OR NOT EXISTS (SELECT 1 FROM accounting.policy effective
               WHERE effective.id=posting.policy_id AND effective.organization_id=q.organization_id
                 AND effective.normative_verified AND effective.effective_from<=last_day
                 AND effective.depreciation_method=asset.depreciation_method)
           OR posting.operation IS DISTINCT FROM 'fixed_asset_depreciation'
           OR posting.rule_version IS DISTINCT FROM 'fixed-asset-straight-line-v1:'||asset.digest
           OR posting.document_date IS DISTINCT FROM last_day OR posting.operation_date IS DISTINCT FROM last_day
           OR posting.posting_date IS DISTINCT FROM last_day OR posting.actor IS DISTINCT FROM q.actor
           OR (receipt.calculation->>'amount')::numeric IS DISTINCT FROM expected_amount
           OR (receipt.calculation->>'accumulated_before')::numeric IS DISTINCT FROM before_amount
           OR (receipt.calculation->>'accumulated_after')::numeric IS DISTINCT FROM before_amount+expected_amount
           OR (receipt.calculation->>'remaining_value')::numeric IS DISTINCT FROM asset.cost-before_amount-expected_amount
           OR (receipt.calculation->>'depreciable_base')::numeric IS DISTINCT FROM asset.cost-asset.residual_value
           OR (receipt.calculation->>'useful_life_months')::integer IS DISTINCT FROM asset.useful_life_months
           OR EXISTS (
                SELECT 1 FROM generate_series(date_trunc('month',asset.depreciation_start::timestamp),
                                              first_day-interval '1 month',interval '1 month') due(day)
                WHERE NOT EXISTS (SELECT 1 FROM accounting.fixed_asset_depreciation_receipt earlier
                    WHERE earlier.organization_id=q.organization_id AND earlier.asset_id=asset.id
                      AND earlier.month=to_char(due.day,'YYYY-MM')))
           OR (SELECT count(*) FROM accounting.line WHERE entry_id=posting.id)<>2
           OR (SELECT count(*) FROM accounting.line WHERE entry_id=posting.id
               AND amount=expected_amount
               AND dimensions::jsonb=dims AND currency='BYN' AND NOT cash AND quantity IS NULL
               AND ((side='debit' AND account_code=asset.expense_account)
                    OR (side='credit' AND account_code=asset.accumulated_account)))<>2
           OR (SELECT count(*) FROM accounting.line WHERE entry_id=posting.id AND side='debit')<>1 THEN
            RAISE EXCEPTION 'Quarter depreciation differs from the fixed-asset basis';
        END IF;
        ids:=array_append(ids,receipt.entry_id);
    END LOOP;
    RETURN ids;
END $$;
