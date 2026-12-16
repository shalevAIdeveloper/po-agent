import { DocumentStatusLabel } from "@/components/documents/document-status";
import { OrgContextState, RetryError } from "@/components/documents/org-states";
import { UploadForm } from "@/components/documents/upload-form";
import { EmptyState } from "@/components/states/empty-state";
import { api } from "@/lib/api/client";
import type { DocumentList } from "@/lib/api/document-schemas";
import { describeApiError, type ErrorMessage } from "@/lib/api/errors";
import { loadOrgContext } from "@/lib/documents/load";
import { documentPath, documentsPath } from "@/lib/documents/org";

// /app/documents (M1 PR 15, Q14): the upload form and a bare list, enough to reach a
// document's JSON view. Filenames are document content: rendered as text in <bdi>.

const RECEIVED = new Intl.DateTimeFormat("en-US", {
  dateStyle: "medium",
  timeStyle: "short",
  timeZone: "UTC",
});

export async function DocumentsWorkspace({ org }: { org: string | string[] | undefined }) {
  const context = await loadOrgContext(org);
  if (context.kind !== "ok") {
    return <OrgContextState context={context} pickPath={documentsPath} retryPath="/app/documents" />;
  }
  const orgId = context.org.id;
  let list: DocumentList | null = null;
  let failure: ErrorMessage | null = null;
  try {
    list = await api.listDocuments(context.accessToken, orgId);
  } catch (error) {
    failure = describeApiError(error);
  }

  return (
    <>
      <p className="text-sm text-muted-foreground">
        <span className="sr-only">Organization: </span>
        {context.org.name}
      </p>
      <section aria-labelledby="upload-heading" className="flex flex-col gap-3">
        <h2 id="upload-heading" className="text-lg font-medium">
          Upload a purchase order
        </h2>
        <UploadForm orgId={orgId} />
      </section>
      <section aria-labelledby="list-heading" className="flex flex-col gap-3">
        <h2 id="list-heading" className="text-lg font-medium">
          Uploaded documents
        </h2>
        {failure ? <RetryError message={failure} retryPath={documentsPath(orgId)} /> : null}
        {list && list.documents.length === 0 ? (
          <EmptyState title="No documents yet" description="Upload a purchase order above to start." />
        ) : null}
        {list && list.documents.length > 0 ? (
          <ul className="flex flex-col gap-2">
            {list.documents.map((document) => (
              <li key={document.id} className="flex flex-wrap items-center justify-between gap-2 rounded-lg border p-4">
                <a
                  href={documentPath(orgId, document.id)}
                  className="rounded-sm min-w-0 font-medium break-all text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring"
                >
                  <bdi>{document.original_filename}</bdi>
                </a>
                <span className="flex items-center gap-3 text-sm text-muted-foreground">
                  <span>
                    <span className="sr-only">Status: </span>
                    <DocumentStatusLabel status={document.status} errorCode={document.error_code} />
                  </span>
                  <time dateTime={document.received_at}>{RECEIVED.format(new Date(document.received_at))} UTC</time>
                </span>
              </li>
            ))}
          </ul>
        ) : null}
      </section>
    </>
  );
}
