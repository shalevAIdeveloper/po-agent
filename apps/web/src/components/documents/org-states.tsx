import { SignOutButton } from "@/components/auth/sign-out-button";
import { ErrorState } from "@/components/states/error-state";
import { Button } from "@/components/ui/button";
import type { ErrorMessage } from "@/lib/api/errors";
import type { OrgContext } from "@/lib/documents/load";

// The states every documents page shares before it has an organization (M1 PR 15).

export function OrgContextState({
  context,
  pickPath,
  retryPath,
}: {
  context: Exclude<OrgContext, { kind: "ok" }>;
  /** Where each organization in the pick list links to. */
  pickPath: (orgId: string) => string;
  retryPath: string;
}) {
  switch (context.kind) {
    case "pick":
      return (
        <section aria-labelledby="pick-org-heading" className="flex flex-col gap-3">
          <h2 id="pick-org-heading" className="text-lg font-medium">
            Choose an organization
          </h2>
          <ul className="flex flex-col gap-2">
            {context.organizations.map((org) => (
              <li key={org.id}>
                <a className="rounded-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring" href={pickPath(org.id)}>
                  {org.name}
                </a>
              </li>
            ))}
          </ul>
        </section>
      );
    case "not_found":
      return (
        <ErrorState
          title="Not found"
          description="This organization doesn't exist, or you're not a member of it."
          action={
            <Button variant="outline" nativeButton={false} render={<a href="/app" />}>
              Back to your organizations
            </Button>
          }
        />
      );
    case "session_ended":
      return (
        <ErrorState
          title="Your session has ended"
          description="Sign in again to continue."
          action={<SignOutButton label="Sign in again" />}
        />
      );
    case "error":
      return <RetryError message={context.message} retryPath={retryPath} />;
  }
}

export function RetryError({ message, retryPath }: { message: ErrorMessage; retryPath: string }) {
  return (
    <ErrorState
      title={message.title}
      description={message.description}
      action={
        // A full reload re-runs the request; no client JS needed.
        <Button variant="outline" nativeButton={false} render={<a href={retryPath} />}>
          Try again
        </Button>
      }
    />
  );
}
