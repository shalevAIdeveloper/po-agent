import type { Metadata } from "next";
import { Suspense } from "react";

import { DocumentDetail } from "@/components/documents/document-detail";
import { LoadingState } from "@/components/states/loading-state";

export const metadata: Metadata = { title: "Document · PO Agent" };

export default function DocumentPage({ params, searchParams }: PageProps<"/app/documents/[id]">) {
  return (
    <main className="mx-auto flex max-w-3xl flex-col gap-6 p-8">
      <nav aria-label="Breadcrumb" className="text-sm">
        <a href="/app" className="rounded-sm text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
          Your organizations
        </a>
      </nav>
      <h1 className="text-2xl font-semibold">Document</h1>
      <Suspense fallback={<LoadingState label="Loading the document" lines={4} />}>
        <Detail params={params} searchParams={searchParams} />
      </Suspense>
    </main>
  );
}

async function Detail({ params, searchParams }: Pick<PageProps<"/app/documents/[id]">, "params" | "searchParams">) {
  const [{ id }, query] = await Promise.all([params, searchParams]);
  return <DocumentDetail id={id} org={query.org} duplicate={query.duplicate === "1"} />;
}
