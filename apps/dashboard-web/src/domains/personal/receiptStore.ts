import type { ContextTarget } from "@/app/contextTarget";

export type ReceiptTarget = ContextTarget & Readonly<{ workItemId: string }>;
