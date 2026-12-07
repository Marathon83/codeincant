import { useState, useRef, useEffect, useCallback } from "react";
import { streamRequest } from "../api/client";
import { useTabCtx } from "../context/TabContext";
import CodeBlock from "../components/CodeBlock";
import SendTo from "../components/SendTo";
import useVoice from "../hooks/useVoice";

const LANGS = ["bash", "zsh", "powershell", "python", "javascript", "ruby", "go", "sql"];

const CONCEPTS_COLOR = {
  "variable":        "var(--green)",
  "loop":            "var(--amber)",
  "function call":   "#7b9fff",
  "conditional":     "#cc88ff",
  "pipe":            "var(--green-dim)",
  "redirection":     "var(--amber)",
  "array":           "#ff9966",
  "string":          "var(--green)",
  "import":          "#7b9fff",
  "error handling":  "var(--red)",
};

function ConceptTag({ concept }) {
  const color = Object.entries(CONCEPTS_COLOR).find(([k]) =>
    concept.toLowerCase().includes(k)
  )?.[1] || "var(--text-dim)";
  return (
    <span style={{
      background: `${color}18`, border: `1px solid ${color}44`,
      borderRadius: 3, color, fontSize: 10, letterSpacing: 1,
      padding: "2px 6px", textTransform: "uppercase", whiteSpace: "nowrap",
    }}>
      {concept}
    </span>
  );
}

export default function TutorTab({ isActive = false }) {
  const [code, setCode]       = useState("");
  const [language, setLang]   = useState("bash");
  const [level, setLevel]     = useState("beginner");
  const [result, setResult]         = useState(null);
  const [streamText, setStreamText] = useState("");
  const [loading, setLoading]       = useState(false);
  const [error, setError]           = useState("");

  const abortRef = useRef(null);
  const runRef   = useRef(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  const onVoiceResult = useCallback((text) => setCode(p => p ? `${p} ${text}` : text), []);
  const { recording, supported: voiceOk, toggle: toggleVoice, voiceError } = useVoice(onVoiceResult);

  const { inbox, consume } = useTabCtx();
  const incoming = inbox["tutor"];
  useEffect(() => {
    if (!incoming) return;
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (incoming.code)     setCode(incoming.code);
     
    if (incoming.language) setLang(incoming.language);
    consume("tutor");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [incoming]);

  const explain = async () => {
    if (!code.trim() || loading) return;
    abortRef.current?.abort();
    abortRef.current = new AbortController();
    setLoading(true);
    setError("");
    setResult(null);
    setStreamText("");
    try {
      for await (const chunk of streamRequest("/tutor/stream",
        { code, language, level },
        abortRef.current.signal
      )) {
        if (chunk.error) { setError(chunk.error); break; }
        if (chunk.done)  { setResult(chunk.result); setStreamText(""); }
        else             { setStreamText(prev => prev + chunk.text); }
      }
    } catch (e) {
      if (e.name !== "AbortError") setError(e.message || "Backend error — is the server running?");
    }
    setLoading(false);
  };

  useEffect(() => { runRef.current = explain; });
  useEffect(() => {
    if (!isActive) return;
    const h = (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); runRef.current(); } };
    window.addEventListener("keydown", h);
    return () => window.removeEventListener("keydown", h);
  }, [isActive]);

  return (
    <div>
      <div className="panel">
        <div className="panel-title">AI Tutor</div>

        <div className="form-inline">
          <div className="form-row">
            <label>Language</label>
            <select value={language} onChange={(e) => setLang(e.target.value)} style={{ width: "auto" }}>
              {LANGS.map((l) => <option key={l}>{l}</option>)}
            </select>
          </div>
          <div className="form-row">
            <label>Level</label>
            <div style={{ display: "flex", gap: 6 }}>
              {["beginner", "intermediate", "expert"].map((lv) => (
                <button
                  key={lv}
                  className={`os-chip${level === lv ? " active" : ""}`}
                  onClick={() => setLevel(lv)}
                >
                  {lv}
                </button>
              ))}
            </div>
          </div>
        </div>

        <div className="form-row">
          <label>Paste code to learn from</label>
          <CodeBlock code={code} language={language} readOnly={false} onChange={setCode} height={220} />
        </div>

        <div className="btn-group">
          <button className="btn btn-primary" onClick={explain} disabled={loading || !code.trim()}>
            {loading
              ? <><span className="spinner" /> Analyzing…</>
              : <>🎓 Explain This <span style={{ color: "var(--green-dim)", fontSize: 10, marginLeft: 6 }}>Ctrl+↵</span></>}
          </button>
          {voiceOk && (
            <button className={`btn btn-voice${recording ? " recording" : ""}`} onClick={toggleVoice}>
              {recording ? "⏹ Stop" : "🎤 Voice"}
            </button>
          )}
          {loading && (
            <button className="btn btn-danger btn-icon" onClick={() => abortRef.current?.abort()}>
              ✕ Cancel
            </button>
          )}
        </div>

        {voiceError && (
          <div className="error-msg mt-12">{voiceError}</div>
        )}

        {error && (
          <div className="error-msg mt-12" style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
            <span>{error}</span>
            <button className="btn btn-secondary btn-icon" style={{ flexShrink: 0 }} onClick={() => runRef.current?.()}>
              ↺ Retry
            </button>
          </div>
        )}
      </div>

      {streamText && (
        <div className="panel stream-panel">
          <span className="spinner" style={{ flexShrink: 0 }} />
          <span className="panel-title" style={{ marginBottom: 0 }}>Analyzing…</span>
          <span style={{ color: "var(--text-dim)", fontSize: 11, marginLeft: "auto" }}>
            {streamText.length.toLocaleString()} chars
          </span>
        </div>
      )}

      {result && (
        <>
          <div className="panel">
            <div className="panel-title">{result.title}</div>
            <p style={{ fontSize: 13, lineHeight: 1.8 }}>{result.overview}</p>
            <SendTo code={code} language={language} />
          </div>

          {result.annotated_lines?.length > 0 && (
            <div className="panel">
              <div className="panel-title">Line-by-Line Breakdown</div>
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {result.annotated_lines.map((item, i) => (
                  <div key={i} style={{
                    background: "var(--bg3)", borderRadius: 4,
                    border: "1px solid var(--border)", overflow: "hidden",
                  }}>
                    <div style={{
                      background: "#0d0d0d", borderBottom: "1px solid var(--border)",
                      padding: "6px 12px", display: "flex", alignItems: "center",
                      justifyContent: "space-between", gap: 8,
                    }}>
                      <code style={{ color: "var(--green)", fontSize: 12, fontFamily: "var(--font-mono)", flex: 1 }}>
                        {item.code}
                      </code>
                      {item.concept && <ConceptTag concept={item.concept} />}
                    </div>
                    <div style={{ padding: "8px 12px", fontSize: 13, lineHeight: 1.7, color: "var(--text)" }}>
                      {item.explanation}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
            {result.key_concepts?.length > 0 && (
              <div className="panel" style={{ flex: 1, minWidth: 220 }}>
                <div className="panel-title">Key Concepts</div>
                <ul className="result-list">
                  {result.key_concepts.map((c, i) => <li key={i}>{c}</li>)}
                </ul>
              </div>
            )}
            {result.common_mistakes?.length > 0 && (
              <div className="panel" style={{ flex: 1, minWidth: 220 }}>
                <div className="panel-title">Common Mistakes</div>
                <ul className="result-list">
                  {result.common_mistakes.map((m, i) => <li key={i} className="warn">⚠ {m}</li>)}
                </ul>
              </div>
            )}
          </div>

          <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
            {result.exercises?.length > 0 && (
              <div className="panel" style={{ flex: 1, minWidth: 220 }}>
                <div className="panel-title">Practice Exercises</div>
                <ol className="result-list">
                  {result.exercises.map((ex, i) => <li key={i}>{ex}</li>)}
                </ol>
              </div>
            )}
            {result.next_steps?.length > 0 && (
              <div className="panel" style={{ flex: 1, minWidth: 220 }}>
                <div className="panel-title">What to Learn Next</div>
                <ul className="result-list">
                  {result.next_steps.map((s, i) => <li key={i}>{s}</li>)}
                </ul>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
