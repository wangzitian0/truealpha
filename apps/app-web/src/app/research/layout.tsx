import { redirect } from "next/navigation";
import { ResearchNav } from "@/components/research-nav";
import { getServerPrincipal } from "@/server/auth/request-context";

export const dynamic = "force-dynamic";

export default async function ResearchLayout({ children }: { children: React.ReactNode }) {
  const principal = await getServerPrincipal();
  if (!principal) {
    redirect("/login?from=%2Fresearch");
  }

  return (
    <div className="flex flex-col gap-6 md:gap-8">
      <ResearchNav />
      {children}
    </div>
  );
}
