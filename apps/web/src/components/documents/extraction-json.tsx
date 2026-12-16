import type { ExtractionResult } from "@/lib/api/document-schemas";

// M1 PR 15 (Q-PR15-7): the extraction as plain text. Everything here is document
// content (untrusted, principle 3): React text nodes only. No HTML, no Markdown, no
// auto-linking, no re-formatting: decimals stay the API's strings, null stays null.

export function ExtractionJson({ extraction }: { extraction: ExtractionResult }) {
  if (extraction.status !== "succeeded" || extraction.parsed === null) {
    // `ux-ui` L-3: never a silent "Read" with nothing under it.
    return <p className="text-sm text-muted-foreground">The extracted data isn&apos;t available.</p>;
  }
  return (
    <section aria-labelledby="extraction-heading" className="flex flex-col gap-3">
      <h2 id="extraction-heading" className="text-lg font-medium">
        Extracted data
      </h2>
      <p className="text-sm text-muted-foreground">
        As read from the document. A value the document doesn&apos;t show is null.
      </p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt className="text-muted-foreground">Grounding check</dt>
        <dd>{extraction.grounding_checked === true ? "Checked against the document text" : "Not checked"}</dd>
        <dt className="text-muted-foreground">Warnings</dt>
        <dd>{extraction.warnings.length === 0 ? "None" : extraction.warnings.length}</dd>
      </dl>
      {extraction.warnings.length > 0 ? (
        <ul aria-label="Warnings" className="flex flex-col gap-1 text-sm">
          {extraction.warnings.map((warning, index) => (
            <li key={index} className="font-mono">
              {warning.code}
              {warning.path ? ` at ${warning.path}` : null}
            </li>
          ))}
        </ul>
      ) : null}
      <pre
        tabIndex={0}
        // A named <pre> is a generic element, whose name screen readers drop (`ux-ui` M-2).
        role="region"
        aria-label="Extracted data as JSON"
        className="max-h-96 overflow-auto rounded-lg border bg-muted p-4 font-mono text-xs break-words whitespace-pre-wrap focus-visible:ring-3 focus-visible:ring-ring focus-visible:outline-none"
      >
        {JSON.stringify(extraction.parsed, null, 2)}
      </pre>
    </section>
  );
}
