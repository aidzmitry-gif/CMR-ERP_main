LOCK TABLE wms.physical_shipment_act, wms.paper_waybill_registration,
           wms.electronic_waybill_submission, wms.electronic_waybill_receipt IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS(SELECT 1 FROM wms.electronic_waybill_submission) THEN
        RAISE EXCEPTION 'Cannot remove electronic TTN transmission history';
    END IF;
END $$;

DROP TRIGGER a_bind_electronic_waybill_at_issue ON wms.physical_shipment_act;
DROP TRIGGER no_paper_during_electronic ON wms.paper_waybill_registration;
ALTER TABLE wms.physical_shipment_act DROP COLUMN electronic_waybill_receipt_id;
DROP TABLE wms.electronic_waybill_receipt;
DROP TABLE wms.electronic_waybill_submission;
DROP FUNCTION wms.bind_electronic_waybill_at_issue();
DROP FUNCTION wms.validate_electronic_waybill_receipt();
DROP FUNCTION wms.validate_electronic_waybill_submission();
DROP FUNCTION wms.check_paper_electronic_exclusivity();
DROP FUNCTION wms.has_active_electronic_waybill(integer);

LOCK TABLE wms.physical_shipment_act, wms.paper_waybill_registration, wms.paper_waybill_cancellation
IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS(SELECT 1 FROM wms.paper_waybill_registration) THEN
        RAISE EXCEPTION 'Cannot remove paper waybill registration history';
    END IF;
END $$;

DROP TRIGGER bind_paper_waybill_at_issue ON wms.physical_shipment_act;
ALTER TABLE wms.physical_shipment_act DROP COLUMN paper_waybill_id;
DROP TABLE wms.paper_waybill_cancellation;
DROP TABLE wms.paper_waybill_registration;
DROP FUNCTION wms.bind_paper_waybill_at_issue();
DROP FUNCTION wms.validate_paper_waybill_cancellation();
DROP FUNCTION wms.validate_paper_waybill_registration();

LOCK TABLE wms.invoice_cargo_confirmation IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS(SELECT 1 FROM wms.invoice_cargo_confirmation) THEN
        RAISE EXCEPTION 'Cannot remove warehouse cargo confirmation history';
    END IF;
END $$;

DROP TABLE wms.invoice_cargo_confirmation;
DROP FUNCTION wms.validate_invoice_cargo_confirmation();
DROP FUNCTION wms.keep_invoice_cargo_confirmation();
