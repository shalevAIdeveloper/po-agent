import type { Metadata } from "next";
import { Suspense } from "react";

import { DocumentsWorkspace } from "@/components/documents/documents-workspace";
import { LoadingState } from "@/components/states/loading-state";

export const metadata: Metadata = { title: "Documents · PO Agent" };

export default function DocumentsPage({ searchParams }: PageProps<"/app/documents">) {
  return (
    <main className="mx-auto flex max-w-2xl flex-col gap-6 p-8">
      <nav aria-label="Breadcrumb" className="text-sm">
        <a href="/app" className="rounded-sm text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
          Your organizations
        </a>
      </nav>
      {/* Static, so the page has its heading while the data loads. */}
      <h1 className="text-2xl font-semibold">Documents</h1>
      <Suspense fallback={<LoadingState label="Loading documents" lines={4} />}>
        <Workspace searchParams={searchParams} />
      </Suspense>
    </main>
  );
}

async function Workspace({ searchParams }: Pick<PageProps<"/app/documents">, "searchParams">) {
  const { org } = await searchParams;
  return <DocumentsWorkspace org={org} />;
}
