"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { api, type User } from "@/lib/api";
import { Brand } from "../interface";
import { Palette, ThemeSwitch } from "../studio";
import { LayoutDashboard, FolderGit2, Rocket, Boxes, Activity, Siren, Wrench, Sparkles, Settings2, PanelLeft, Bell } from "lucide-react";

const icons=[LayoutDashboard,FolderGit2,Rocket,Boxes,Activity,Siren,Wrench,Sparkles,Settings2];

const navigation = [
  ["/dashboard", "Overview"],
  ["/dashboard/projects", "Projects"],
  ["/dashboard/deployments", "Deployments"],
  ["/dashboard/containers", "Containers"],
  ["/dashboard/monitoring", "Monitoring"],
  ["/dashboard/incidents", "Incidents"],
  ["/dashboard/troubleshooting", "Troubleshooting"],
  ["/dashboard/assistant", "AI Assistant"],
  ["/dashboard/settings", "Settings"],
] as const;

export default function WorkspaceLayout({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [error, setError] = useState("");
  const [logout, setLogout] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [names,setNames]=useState<Record<string,string>>({});

  useEffect(() => {
    let active = true;
    api.me().then(({ data, error }) => {
      if (!active) return;
      if (error?.status === 401) router.replace("/");
      else if (error) setError("Could not verify the session. Check that StackPilot is running.");
      else {
        setUser(data);
        api.projects().then(r=>{if(active&&r.data)setNames(Object.fromEntries(r.data.map(p=>["Project / "+p.name,"/dashboard/projects/"+p.id]))) }).catch(()=>{});
      }
    }).catch(() => { if (active) setError("Could not reach StackPilot."); });
    return () => { active = false; };
  }, [router]);

  async function signOut() {
    setLogout(true);
    setError("");
    try {
      const result = await api.logout();
      if (result.error && result.error.status !== 401) throw new Error(result.error.message);
      router.replace("/login");
    } catch {
      setError("Sign-out failed. Try again.");
      setLogout(false);
    }
  }

  return <div className={`workspace${collapsed ? " workspace-compact" : ""}`}>
    <a className="skip-link" href="#workspace-main">Skip to content</a>
    <aside className="sidebar">
      <div className="sidebar-head">
        <Link href="/dashboard" aria-label="StackPilot overview"><Brand /></Link>
        <button className="icon-button" type="button" aria-expanded={!collapsed} aria-controls="workspace-nav"
          aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}
          onClick={() => setCollapsed(!collapsed)}><PanelLeft size={18}/></button>
      </div>
      <div className="studio-bar"><span className="live-dot"/>Local workspace
        <Palette items={[...navigation.map(n=>n[1]), ...Object.keys(names)]} choose={item=>router.push(names[item]??navigation.find(n=>n[1]===item)![0])}/>
        <Link href="/dashboard/notifications" aria-label="Notifications"><Bell size={18}/></Link><ThemeSwitch/></div>
      <nav id="workspace-nav" aria-label="Workspace">
        {navigation.map(([href, label],i) => {
          const Icon=icons[i];
          const active = pathname === href || (href !== "/dashboard" && pathname.startsWith(href + "/"));
          return <Link key={href} href={href} title={label} aria-current={active ? "page" : undefined}>
            <Icon size={18}/><span className="nav-label">{label}</span>
          </Link>;
        })}
      </nav>
      <div className="sidebar-footer">
        <Link className="system-link" href="/dashboard/notifications">Notifications</Link>
        <Link className="system-link" href="/dashboard/settings#system-health">System status</Link>
        {user && !user.local_session && <div className="profile">
          <span id="dashboard-username">{user.username}</span>
          <button id="logout-btn" type="button" disabled={logout} onClick={signOut}>{logout ? "Signing out…" : "Sign out"}</button>
        </div>}
      </div>
    </aside>
    <div className="workspace-content" id="workspace-main" tabIndex={-1}>
      {error && <p role="alert" className="message error">{error}</p>}
      {user ? children : !error && <p role="status">Checking your session…</p>}
    </div>
  </div>;
}
