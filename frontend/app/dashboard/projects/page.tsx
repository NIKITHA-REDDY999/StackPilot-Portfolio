import Projects from "../projects";

export default async function ProjectsPage({ searchParams }: { searchParams: Promise<{ import?: string }> }) {
  return <main className="workspace-page"><Projects autoImport={(await searchParams).import === "1"} /></main>;
}
