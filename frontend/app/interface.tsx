export function Brand() {
  return <span className="brand"><svg viewBox="0 0 36 36" width="33" height="33" fill="currentColor" aria-hidden="true">
    <path d="M2 11 18 2l16 9-16 9zM2 19l5-3 11 6 11-6 5 3-16 9zM2 27l5-3 11 6 11-6 5 3-16 9z"/>
  </svg><span className="brand-name">StackPilot</span></span>;
}

export function AuthSurface({ title, description, children }: {
  title: string; description: string; children: React.ReactNode;
}) {
  return <main className="auth-surface">
    <div className="auth-card">
      <Brand />
      <header>
        <h1>{title}</h1>
        <p>{description}</p>
      </header>
      {children}
    </div>
  </main>;
}
