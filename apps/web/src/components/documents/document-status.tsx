import type { DocumentStatus } from "@/lib/api/document-schemas";
import { STATUS_LABELS, statusView } from "@/lib/documents/messages";

/** The status in words (never colour alone). */
export function DocumentStatusLabel({
  status,
  errorCode,
}: {
  status: DocumentStatus;
  errorCode: string | null;
}) {
  return <span data-status={statusView(status, errorCode)}>{STATUS_LABELS[statusView(status, errorCode)]}</span>;
}
