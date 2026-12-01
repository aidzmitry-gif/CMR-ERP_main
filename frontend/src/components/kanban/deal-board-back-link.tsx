"use client";

import { ArrowLeft } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { hasEarlyBoardReturn, prepareDealBoardReturn, repeatOrderSourceOnArrival } from "@/lib/deal-board-return";
import { acknowledgeRepeatOrder } from "@/lib/repeat-order";

export function DealBoardBackLink({ dealId, token }: { dealId: string; token?: string }) {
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
      href="/crm/deals"
      onNavigate={(event) => {
        const href = prepareDealBoardReturn(dealId, token);
        if (!href) return;
        event.preventDefault();
        router.push(href);
      }}
      className="mb-3 inline-flex items-center gap-1 text-[12.5px] font-semibold text-muted hover:text-ink"
    >
      <ArrowLeft size={14} /> К сделкам
    </Link>
  );
}
