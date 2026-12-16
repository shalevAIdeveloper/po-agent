import { logout } from "@/app/app/actions";
import { Button } from "@/components/ui/button";

// Signs this browser out and lands on /login. Also "Sign in again" after a session ends:
// a plain link to /login would bounce a still-cookied user back to /app.
export function SignOutButton({ label = "Sign out" }: { label?: string }) {
  return (
    <form action={logout}>
      <Button type="submit" variant="outline">
        {label}
      </Button>
    </form>
  );
}
