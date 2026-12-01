"use client";

import { useCallback, useState } from "react";

import { DealDocumentRegister } from "@/components/deal-document-register";
import { DealDocuments } from "@/components/deal-documents";

export function DealDocumentWorkspace({ dealId, org, initialDocumentId }: {
  dealId: string;
  org?: string;
  initialDocumentId?: number;
}) {
  const [contractRevision, setContractRevision] = useState(0);
  const [preparationRevision, setPreparationRevision] = useState(0);
  const refreshContracts = useCallback(() => setContractRevision(previous => previous + 1), []);
  const refreshPreparation = useCallback(() => setPreparationRevision(previous => previous + 1), []);

  return <>
    <div id="deal-documents"><DealDocuments dealId={dealId} onContractChanged={refreshContracts} onScopeConfirmed={refreshPreparation} /></div>
    <div id="document-register">
      <div id="shipment-acts" tabIndex={-1}>
        <DealDocumentRegister dealId={dealId} org={org} initialDocumentId={initialDocumentId}
          contractRevision={contractRevision} preparationRevision={preparationRevision} />
      </div>
    </div>
  </>;
}
