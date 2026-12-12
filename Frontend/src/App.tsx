import { useState, useRef, useEffect } from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import './index.css';

interface Message {
  id: string;
  role: 'user' | 'ai' | 'system';
  content: string;
  diff?: string;
  /** Identifies the exact diff shown, so approving cannot publish a different one. */
  approvalId?: string;
  canPublish?: boolean;
  repoName?: string;
  request?: string;
  resolved?: boolean;
}

const API_URL = (import.meta.env.VITE_API_URL || 'http://127.0.0.1:8001').replace(/\/+$/, '');

// Answers quote untrusted repository content. A remote image would load without a
// click and could carry data out in its URL, so show images as text.
const MARKDOWN_COMPONENTS: Components = {
  img: ({ alt }) => <span>[image: {alt || 'no description'}]</span>,
  a: ({ href, children }) => (
    <a href={href} target="_blank" rel="noopener noreferrer nofollow">{children}</a>
  ),
};

const uid = () => crypto.randomUUID();

const repoNameFromUrl = (url: string) =>
  url.trim().replace(/\/+$/, '').split('/').pop()?.replace(/\.git$/i, '') || '';

const errorDetail = (data: { detail?: unknown }, fallback: string) =>
  typeof data.detail === 'string' ? data.detail : fallback;

const parseHistory = (history: unknown): Message[] => {
  try {
    const parsed: unknown = JSON.parse(typeof history === 'string' ? history : '[]');
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (m): m is Message => typeof m?.id === 'string' && typeof m?.content === 'string',
    );
  } catch {
    return [];
  }
};

/** Read the user id from a JWT. For display paths only; the server verifies the token. */
const getUserIdFromToken = (token: string): string => {
  try {
    const payload = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(payload)).sub || '';
  } catch {
    return '';
  }
};

const HINT_QUERIES = [
  "Where is get_db_session defined?",
  "What depends on UserModel?",
  "Rename create_user to register_user",
];

function App() {
  const [repoUrl, setRepoUrl] = useState(
    () => localStorage.getItem('repoUrl') || 'https://github.com/akashp2002/demo',
  );
  const [query, setQuery] = useState('');
  const [messages, setMessages] = useState<Message[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isCloning, setIsCloning] = useState(false);
  const [isDeleting, setIsDeleting] = useState(false);
  const [isPublishing, setIsPublishing] = useState(false);
  const [repoReady, setRepoReady] = useState(false);
  const [authToken, setAuthToken] = useState(localStorage.getItem('authToken') || '');
  const [authEmail, setAuthEmail] = useState('');
  const [authPassword, setAuthPassword] = useState('');
  const [authLoading, setAuthLoading] = useState(false);
  const [authError, setAuthError] = useState('');
  const [isRegistering, setIsRegistering] = useState(false);
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem('theme');
    return (saved as 'light' | 'dark') || 'dark';
  });
  const userId = getUserIdFromToken(authToken);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const signOut = () => {
    setAuthToken('');
    localStorage.removeItem('authToken');
    setMessages([]);
    setRepoReady(false);
  };

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('theme', theme);
  }, [theme]);

  useEffect(() => {
    localStorage.setItem('repoUrl', repoUrl);
  }, [repoUrl]);

  const toggleTheme = () => setTheme(t => (t === 'dark' ? 'light' : 'dark'));

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' });

    // Save history shortly after the last change; status updates arrive in bursts.
    if (!authToken || messages.length === 0) return;
    const timer = window.setTimeout(() => {
      fetch(`${API_URL}/history`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'Authorization': `Bearer ${authToken}`
        },
        body: JSON.stringify({ history: JSON.stringify(messages.slice(-200)) })
      }).catch(console.error);
    }, 800);
    return () => window.clearTimeout(timer);
  }, [messages, authToken]);

  // Load history on login/mount
  useEffect(() => {
    if (!authToken) return;
    let current = true;
    fetch(`${API_URL}/history`, {
      headers: { 'Authorization': `Bearer ${authToken}` }
    })
      .then(async res => {
        if (!current) return;
        if (res.status === 401) {
          signOut();
          setAuthError('Your session has expired. Please sign in again.');
          return;
        }
        const saved = parseHistory((await res.json()).history);
        if (current && saved.length > 0) setMessages(saved);
      })
      .catch(console.error);
    return () => { current = false; };
  }, [authToken]);

  // ─── Auth Handlers ───
  const handleAuth = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthLoading(true);
    setAuthError('');
    try {
      const formData = new URLSearchParams();
      formData.append('username', authEmail);
      formData.append('password', authPassword);
      
      const endpoint = isRegistering ? `${API_URL}/register` : `${API_URL}/login`;
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formData
      });
      const data = await res.json();
      if (res.ok) {
        setAuthToken(data.access_token);
        localStorage.setItem('authToken', data.access_token);
      } else {
        setAuthError(errorDetail(data, isRegistering ? 'Registration failed' : 'Login failed'));
      }
    } catch {
      setAuthError('Network error connecting to server');
    }
    setAuthLoading(false);
  };

  const handleGuest = async () => {
    setAuthLoading(true);
    setAuthError('');
    try {
      const res = await fetch(`${API_URL}/guest`, { method: 'POST' });
      const data = await res.json();
      if (res.ok) {
        setAuthToken(data.access_token);
        localStorage.setItem('authToken', data.access_token);
      } else {
        setAuthError(errorDetail(data, 'Failed to start guest session'));
      }
    } catch {
      setAuthError('Network error connecting to server');
    }
    setAuthLoading(false);
  };

  // ─── API Handlers ───
  const handleClone = async () => {
    if (!repoUrl) return;
    setIsCloning(true);
    setRepoReady(false);
    const messageId = addMessage('system', 'Submitting repository clone and indexing job…');

    try {
      const res = await fetch(`${API_URL}/clone`, {
        method: 'POST',
        headers: { 
          'Content-Type': 'application/json',
          ...(authToken ? { 'Authorization': `Bearer ${authToken}` } : {})
        },
        body: JSON.stringify({ github_url: repoUrl }),
      });
      const data = await res.json();
      if (!res.ok) {
        throw new Error(errorDetail(data, 'Could not queue repository cloning.'));
      }
      if (typeof data.status_url !== 'string') {
        throw new Error('The server did not return a job status URL.');
      }

      updateMessage(messageId, 'Repository job queued. Waiting for the worker…');
      while (true) {
        await new Promise(resolve => window.setTimeout(resolve, 1_000));
        const statusResponse = await fetch(
          new URL(data.status_url, API_URL).toString(),
          { headers: authToken ? { 'Authorization': `Bearer ${authToken}` } : {} },
        );
        const job = await statusResponse.json();
        if (!statusResponse.ok) {
          throw new Error(errorDetail(job, 'Could not retrieve repository job status.'));
        }
        if (job.status === 'succeeded') {
          updateMessage(messageId, 'Repository cloned and indexed successfully. Ready for analysis.');
          setRepoReady(true);
          break;
        }
        if (job.status === 'failed') {
          throw new Error(job.error || 'The repository job failed.');
        }
        updateMessage(messageId, `Repository job: ${job.stage || job.status}…`);
      }
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Unexpected error';
      updateMessage(messageId, `Clone failed: ${message}`);
    } finally {
      setIsCloning(false);
    }
  };

  const handleDeleteRepo = async () => {
    if (!repoUrl) return;
    setIsDeleting(true);
    const repoName = repoNameFromUrl(repoUrl);

    try {
      const res = await fetch(`${API_URL}/delete-repository`, {
        method: 'POST',
        headers: { 
          'Content-Type': 'application/json',
          ...(authToken ? { 'Authorization': `Bearer ${authToken}` } : {})
        },
        body: JSON.stringify({ repo_path: `repos/${userId}/${repoName}` }),
      });
      if (res.ok) {
        addMessage('system', `Repository "${repoName}" removed.`);
        setRepoReady(false);
      } else {
        const data = await res.json();
        addMessage('system', `Delete failed: ${errorDetail(data, 'Unknown error')}`);
      }
    } catch {
      addMessage('system', 'Network error connecting to server');
    } finally {
      setIsDeleting(false);
    }
  };

  const handleQuery = (overrideQuery?: string) => {
    const q = overrideQuery ?? query;
    if (!q.trim() || isLoading) return;

    const userMsgId = uid();
    const statusMsgId = uid();
    setMessages(prev => [
      ...prev,
      { id: userMsgId, role: 'user', content: q },
      { id: statusMsgId, role: 'system', content: 'Thinking…' },
    ]);
    if (!overrideQuery) setQuery('');
    setIsLoading(true);

    const ws = new WebSocket(`${API_URL.replace(/^http/, 'ws')}/ws/query`);
    const selectedRepo = repoNameFromUrl(repoUrl);
    let finished = false;
    const finish = (message: Omit<Message, 'id'>) => {
      if (finished) return;
      finished = true;
      setMessages(prev => [...prev.filter(m => m.id !== statusMsgId), { id: uid(), ...message }]);
      setIsLoading(false);
      ws.close();
    };

    // The token goes in the message, not the URL, because URLs are written to logs.
    ws.onopen = () =>
      ws.send(JSON.stringify({ token: authToken, question: q, repo_name: selectedRepo }));

    ws.onmessage = (event) => {
      const data = JSON.parse(event.data);

      if (data.type === 'status' || data.type === 'heartbeat') {
        setMessages(prev =>
          prev.map(m => (m.id === statusMsgId ? { ...m, content: data.message } : m))
        );
      } else if (data.type === 'result') {
        finish({
          role: 'ai',
          content: data.answer,
          diff: data.diff_data ?? undefined,
          approvalId: data.approval_id ?? undefined,
          canPublish: Boolean(data.can_publish),
          repoName: selectedRepo,
          request: q,
        });
      } else if (data.type === 'error') {
        finish({ role: 'system', content: `Error: ${data.message}` });
      }
    };

    ws.onerror = () =>
      finish({ role: 'system', content: 'WebSocket connection failed. Is the backend running?' });
    ws.onclose = (event) =>
      finish({
        role: 'system',
        content: event.code === 1008
          ? 'Your session is no longer valid. Sign out and sign in again.'
          : 'The connection closed before an answer arrived. Please try again.',
      });
  };

  const resolveProposal = (id: string) =>
    setMessages(prev => prev.map(m => (m.id === id ? { ...m, resolved: true } : m)));

  const handleApprovePR = async (proposal: Message) => {
    addMessage('system', 'Creating pull request…');
    setIsPublishing(true);
    try {
      const res = await fetch(`${API_URL}/create-pr`, {
        method: 'POST',
        headers: { 
          'Content-Type': 'application/json',
          ...(authToken ? { 'Authorization': `Bearer ${authToken}` } : {})
        },
        body: JSON.stringify({
          prompt: proposal.request || 'Apply approved refactor',
          repo_name: proposal.repoName,
          approval_id: proposal.approvalId,
        }),
      });
      const data = await res.json();
      if (res.ok) {
        resolveProposal(proposal.id);
        addMessage('system', data.message);
      } else {
        addMessage('system', `PR creation failed: ${errorDetail(data, 'Unknown error')}`);
      }
    } catch {
      addMessage('system', 'Network error connecting to server');
    } finally {
      setIsPublishing(false);
    }
  };

  // ─── Helpers ───
  const addMessage = (role: Message['role'], content: string) => {
    const id = uid();
    setMessages(prev => [...prev, { id, role, content }]);
    return id;
  };
  const updateMessage = (id: string, content: string) => {
    setMessages(prev => prev.map(message => message.id === id ? { ...message, content } : message));
  };

  // ─── Render ───
  return (
    <div className="app-container">
      {/* ─── Sidebar ─── */}
      <aside className="sidebar">
        <div className="sidebar-header">
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
            <div className="sidebar-logo">
              <div className="logo-icon">CS</div>
              <h1>CodeSense</h1>
            </div>
            <button 
              onClick={toggleTheme} 
              className="btn btn-ghost" 
              style={{ padding: '0.25rem 0.5rem', flex: 'none', fontSize: '1rem' }}
              title="Toggle Theme"
            >
              {theme === 'dark' ? '☀️' : '🌙'}
            </button>
          </div>
          <p className="sidebar-subtitle">AI-powered codebase analysis & refactoring</p>
        </div>

        {authToken && (
          <div className="sidebar-section" style={{ marginTop: 'auto', borderTop: '1px solid var(--border-subtle)', paddingTop: '1rem' }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <div style={{ display: 'flex', flexDirection: 'column' }}>
                <span style={{ fontSize: '0.75rem', color: 'var(--text-tertiary)', textTransform: 'uppercase', letterSpacing: '0.5px', fontWeight: 600 }}>Account</span>
                <span style={{ fontSize: '0.85rem', color: 'var(--text-primary)', marginTop: '2px' }}>Active Session</span>
              </div>
              <button 
                onClick={signOut} 
                className="btn btn-secondary" 
                style={{ padding: '0.4rem 0.8rem', fontSize: '0.8rem', borderRadius: 'var(--radius-sm)', border: '1px solid var(--border-subtle)' }}
              >
                Sign Out
              </button>
            </div>
          </div>
        )}

        <div className="sidebar-section">
          <p className="sidebar-section-title">Repository</p>
          <div className="repo-input-group">
            <input
              type="text"
              value={repoUrl}
              onChange={(e) => setRepoUrl(e.target.value)}
              placeholder="https://github.com/user/repo"
              disabled={isCloning}
              spellCheck={false}
            />
            <div className="repo-actions">
              <button
                className="btn btn-primary"
                onClick={handleClone}
                disabled={isCloning || isDeleting}
              >
                {isCloning ? '⏳ Cloning…' : '↓ Clone'}
              </button>
              <button
                className="btn btn-danger"
                onClick={handleDeleteRepo}
                disabled={isCloning || isDeleting || !repoUrl}
              >
                {isDeleting ? '⏳' : '✕ Remove'}
              </button>
            </div>
          </div>
        </div>

        <div className="sidebar-status">
          <div className="status-badge">
            <span className="status-dot" />
            <span>{repoReady ? 'Repository indexed' : 'Waiting for repository'}</span>
          </div>
        </div>
      </aside>

      {/* ─── Chat ─── */}
      <main className="chat-area">
        <div className="chat-header">
          <span className="chat-header-icon">💬</span>
          <span className="chat-header-title">Chat</span>
          <span className="chat-header-subtitle">
            {messages.filter(m => m.role === 'user').length} queries
          </span>
        </div>

        <div className="messages">
          {messages.length === 0 ? (
            <div className="empty-state">
              <div className="empty-state-icon">🔍</div>
              <h3>Ask anything about your codebase</h3>
              <p>
                Clone a repository, then ask questions, trace dependencies, or request refactors.
              </p>
              <div className="empty-hints">
                {HINT_QUERIES.map((hint) => (
                  <button
                    key={hint}
                    className="hint-chip"
                    onClick={() => handleQuery(hint)}
                    disabled={isLoading}
                  >
                    {hint}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            messages.map((msg) => (
              <div key={msg.id} className={`message-row ${msg.role}`}>
                <div className="message-avatar">
                  {msg.role === 'user' ? 'U' : msg.role === 'ai' ? 'CS' : '⚙'}
                </div>
                <div className="message-body">
                  <div className="message-content">
                    {msg.role === 'system' && isLoading && msg === messages[messages.length - 1] ? (
                      <>
                        <ReactMarkdown components={MARKDOWN_COMPONENTS}>{msg.content}</ReactMarkdown>
                        <div className="typing-indicator">
                          <span className="typing-dot" />
                          <span className="typing-dot" />
                          <span className="typing-dot" />
                        </div>
                      </>
                    ) : (
                      <ReactMarkdown components={MARKDOWN_COMPONENTS}>{msg.content}</ReactMarkdown>
                    )}
                  </div>

                  {msg.diff && (
                    <div className="diff-container">
                      <div className="diff-header">
                        <span>Proposed Changes</span>
                        <span>diff</span>
                      </div>
                      <div className="diff-block">{msg.diff}</div>
                      {msg.approvalId && !msg.resolved && (
                        <div className="diff-actions">
                          {msg.canPublish ? (
                            <button
                              className="btn btn-success"
                              disabled={isPublishing}
                              onClick={() => handleApprovePR(msg)}
                            >
                              ✓ Approve & Create PR
                            </button>
                          ) : (
                            <span>This account can preview changes but not publish them.</span>
                          )}
                          <button
                            className="btn btn-danger"
                            disabled={isPublishing}
                            onClick={() => {
                              resolveProposal(msg.id);
                              addMessage('system', 'Refactor rejected. No changes were applied.');
                            }}
                          >
                            ✕ Reject
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            ))
          )}
          <div ref={messagesEndRef} />
        </div>

        <div className="input-area">
          <div className="input-container">
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && handleQuery()}
              placeholder="Ask about the codebase…"
              disabled={isLoading}
            />
            <button
              className="send-btn"
              onClick={() => handleQuery()}
              disabled={isLoading || !query.trim()}
              title="Send"
            >
              ↑
            </button>
          </div>
          <p className="input-hint">
            Search · Impact Analysis · Refactoring — powered by CodeSense
          </p>
        </div>
      </main>

      {/* ─── Auth Modal ─── */}
      {!authToken && (
        <div className="auth-overlay">
          <div className="auth-modal">
            <div className="auth-header" style={{ textAlign: 'center', marginBottom: '0.5rem' }}>
              <h2 style={{ fontSize: '1.75rem', letterSpacing: '-0.5px' }}>CodeSense</h2>
              <p style={{ marginTop: '0.25rem' }}>{isRegistering ? 'Create a new account' : 'Welcome back, sign in to continue'}</p>
            </div>
            
            <div style={{ display: 'flex', gap: '0.5rem', marginBottom: '1rem', background: 'var(--bg-elevated)', padding: '0.25rem', borderRadius: 'var(--radius-md)' }}>
              <button 
                type="button" 
                onClick={() => {setIsRegistering(false); setAuthError('');}}
                style={{ flex: 1, padding: '0.5rem', borderRadius: 'var(--radius-sm)', border: 'none', background: !isRegistering ? 'var(--bg-surface)' : 'transparent', color: !isRegistering ? 'var(--text-primary)' : 'var(--text-secondary)', boxShadow: !isRegistering ? '0 1px 3px rgba(0,0,0,0.1)' : 'none', cursor: 'pointer', fontWeight: 500, transition: 'all 0.2s' }}
              >
                Sign In
              </button>
              <button 
                type="button" 
                onClick={() => {setIsRegistering(true); setAuthError('');}}
                style={{ flex: 1, padding: '0.5rem', borderRadius: 'var(--radius-sm)', border: 'none', background: isRegistering ? 'var(--bg-surface)' : 'transparent', color: isRegistering ? 'var(--text-primary)' : 'var(--text-secondary)', boxShadow: isRegistering ? '0 1px 3px rgba(0,0,0,0.1)' : 'none', cursor: 'pointer', fontWeight: 500, transition: 'all 0.2s' }}
              >
                Register
              </button>
            </div>

            <form onSubmit={handleAuth} className="auth-form">
              <input 
                type="email" 
                placeholder="Email address" 
                value={authEmail} 
                onChange={e => setAuthEmail(e.target.value)} 
                required 
              />
              <input 
                type="password" 
                placeholder={isRegistering ? 'Password (at least 8 characters)' : 'Password'}
                autoComplete={isRegistering ? 'new-password' : 'current-password'}
                minLength={isRegistering ? 8 : undefined}
                value={authPassword} 
                onChange={e => setAuthPassword(e.target.value)} 
                required 
              />
              {authError && <div className="auth-error">{authError}</div>}
              
              <button type="submit" className="btn btn-primary auth-submit" disabled={authLoading} style={{ padding: '0.85rem', marginTop: '0.5rem', borderRadius: 'var(--radius-sm)' }}>
                {authLoading ? (isRegistering ? 'Registering...' : 'Signing in...') : (isRegistering ? 'Create Account' : 'Sign In')}
              </button>
            </form>
            
            <div className="auth-divider" style={{ margin: '1.25rem 0' }}><span>or continue without an account</span></div>
            
            <button onClick={handleGuest} className="btn btn-secondary auth-guest" disabled={authLoading} style={{ width: '100%', padding: '0.85rem', borderRadius: 'var(--radius-sm)' }}>
              Proceed as Guest
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export default App;
