import { DocumentStatusLabel } from "@/components/documents/document-status";
import { ExtractionJson } from "@/components/documents/extraction-json";
import { OrgContextState, RetryError } from "@/components/documents/org-states";
import { StatusPoller } from "@/components/documents/status-poller";
import { ErrorState } from "@/components/states/error-state";
import { ApiError, api } from "@/lib/api/client";
import type { DocumentView, ExtractionResult } from "@/lib/api/document-schemas";
import { describeApiError, type ErrorMessage } from "@/lib/api/errors";
import { loadOrgContext } from "@/lib/documents/load";
import { DUPLICATE_NOTICE, STATUS_LABELS, statusView } from "@/lib/documents/messages";
import { documentPath, documentsPath } from "@/lib/documents/org";

// /app/documents/<id>?org=<uuid> (M1 PR 15): the status, the API's sentence when it
// failed or is paused, and the extraction JSON once read. Polls until a final state.

type Props = {
  id: string;
  org: string | string[] | undefined;
  duplicate: boolean;
};

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function isNotFound(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

function NotFound() {
  return <ErrorState title="Not found" description="This document doesn't exist, or you don't have access to it." />;
}

export async function DocumentDetail({ id, org, duplicate }: Props) {
  const context = await loadOrgContext(org);
  if (context.kind !== "ok") {
    return (
      <OrgContextState
        context={context}
        pickPath={(orgId) => documentPath(orgId, id)}
        retryPath={`/app/documents/${encodeURIComponent(id)}`}
      />
    );
  }
  const orgId = context.org.id;
  const here = documentPath(orgId, id);
  if (!UUID.test(id)) {
    return <NotFound />;
  }

  let document: DocumentView;
  try {
    document = await api.getDocument(context.accessToken, orgId, id);
  } catch (error) {
    if (isNotFound(error)) {
      return <NotFound />;
    }
    return <RetryError message={describeApiError(error)} retryPath={here} />;
  }

  let extraction: ExtractionResult | null = null;
  let extractionError: ErrorMessage | null = null;
  if (document.status === "extracted") {
    try {
      extraction = await api.getExtraction(context.accessToken, orgId, id);
    } catch (error) {
      extractionError = describeApiError(error);
    }
  }

  const view = statusView(document.status, document.error_code);
  const active = view === "received" || view === "extracting";

  return (
    <>
      {duplicate ? (
        <p role="status" className="rounded-md border p-3 text-sm">
          {DUPLICATE_NOTICE}
        </p>
      ) : null}
      <section aria-labelledby="document-heading" className="flex flex-col gap-2">
        <h2 id="document-heading" className="text-lg font-medium break-all">
          <bdi>{document.original_filename}</bdi>
        </h2>
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
          <dt className="text-muted-foreground">Organization</dt>
          <dd>{context.org.name}</dd>
          <dt className="text-muted-foreground">Status</dt>
          <dd>
            <DocumentStatusLabel status={document.status} errorCode={document.error_code} />
          </dd>
        </dl>
        {document.error_message && (view === "failed" || view === "paused") ? (
          <p className="text-sm">{document.error_message}</p>
        ) : null}
        {view === "awaiting_upload" ? (
          // `ux-ui` L-4: the same file deduplicates and resumes by SHA-256 (PR 13).
          <p className="text-sm">The file didn&apos;t finish uploading. Upload it again to continue.</p>
        ) : null}
        <StatusPoller active={active} statusText={STATUS_LABELS[view]} checkAgainHref={here} />
      </section>
      {extractionError ? <RetryError message={extractionError} retryPath={here} /> : null}
      {extraction ? <ExtractionJson extraction={extraction} /> : null}
      <p className="text-sm">
        <a href={documentsPath(orgId)} className="rounded-sm text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
          All documents
        </a>
      </p>
    </>
  );
}
