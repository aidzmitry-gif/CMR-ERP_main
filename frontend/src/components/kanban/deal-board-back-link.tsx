"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { hasEarlyBoardReturn, prepareDealBoardReturn, repeatOrderSourceOnArrival } from "@/lib/deal-board-return";
import { acknowledgeRepeatOrder } from "@/lib/repeat-order";
import { workReturnPath } from "@/lib/sales-work-return";

export function DealBoardBackLink({ dealId, token, workToken }: { dealId: string; token?: string; workToken?: string }) {
  const router = useRouter();
  useEffect(() => {
    if (hasEarlyBoardReturn(dealId, token)) {
      // The browser traversed to the board before Next installed its listener.
      window.location.reload();
      return;
    }
    const sourceDealId = repeatOrderSourceOnArrival(dealId, token);
    if (sourceDealId) acknowledgeRepeatOrder(sourceDealId, dealId);
  }, [dealId, token]);
  return (
    <Link
      href={workToken ? "/crm/work" : "/crm/deals"}
      onNavigate={(event) => {
        const href = workToken ? workReturnPath(dealId, workToken) : prepareDealBoardReturn(dealId, token);
        if (!href) return;
        event.preventDefault();
        router.push(href);
      }}
      className="mb-3 inline-flex items-center gap-1 text-[12.5px] font-semibold text-muted hover:text-ink"
    >
      <ArrowLeft size={14} /> {workToken ? "К моей работе" : "К сделкам"}
    </Link>
  );
}
