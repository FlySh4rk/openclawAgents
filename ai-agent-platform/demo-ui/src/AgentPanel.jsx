import React, { useEffect, useMemo, useState } from "react";

function AgentPanel({ title, agentId, note, children }) {
  const [online, setOnline] = useState(false);
  const [logs, setLogs] = useState([]);

  const gatewayBase =
    process.env.REACT_APP_GATEWAY_URL || "http://localhost:8000";

  useEffect(() => {
    let active = true;
    const poll = async () => {
      try {
        const response = await fetch(`${gatewayBase}/agents`);
        const payload = await response.json();
        const target = (payload.agents || []).find((agent) => agent.name === agentId);
        if (active) {
          setOnline(Boolean(target && target.online));
        }
      } catch (_error) {
        if (active) {
          setOnline(false);
        }
      }
    };

    poll();
    const interval = setInterval(poll, 5000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, [agentId, gatewayBase]);

  useEffect(() => {
    const source = new EventSource(`${gatewayBase}/events`);
    source.onmessage = (event) => {
      try {
        const payload = JSON.parse(event.data);
        if (payload.agent !== agentId) {
          return;
        }
        setLogs((prev) => {
          const next = [...prev, payload];
          return next.slice(-50);
        });
      } catch (_error) {
        // Ignora eventi non parsabili.
      }
    };
    source.addEventListener("log", (event) => {
      try {
        const payload = JSON.parse(event.data);
        if (payload.agent !== agentId && payload.agent !== "api-gateway") {
          return;
        }
        setLogs((prev) => {
          const next = [...prev, payload];
          return next.slice(-50);
        });
      } catch (_error) {
        // Ignora eventi non parsabili.
      }
    });
    return () => {
      source.close();
    };
  }, [agentId, gatewayBase]);

  const dotColor = useMemo(() => (online ? "#22c55e" : "#ef4444"), [online]);

  return (
    <section
      style={{
        backgroundColor: "#111827",
        color: "#f8fafc",
        borderRadius: "10px",
        padding: "1rem",
        minHeight: "420px",
        display: "flex",
        flexDirection: "column",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
        <span
          style={{
            width: "10px",
            height: "10px",
            borderRadius: "999px",
            backgroundColor: dotColor,
            display: "inline-block",
          }}
        />
        <h2 style={{ margin: 0, fontSize: "1.1rem" }}>{title}</h2>
      </div>
      <p style={{ marginTop: "0.4rem", color: "#94a3b8", fontSize: "0.88rem" }}>
        {note}
      </p>
      <div>{children}</div>
      <div
        style={{
          marginTop: "1rem",
          border: "1px solid #334155",
          borderRadius: "8px",
          padding: "0.6rem",
          backgroundColor: "#0b1220",
          height: "220px",
          overflowY: "auto",
          fontSize: "0.82rem",
        }}
      >
        {logs.length === 0 ? (
          <p style={{ color: "#64748b", margin: 0 }}>Nessun log ricevuto.</p>
        ) : (
          logs.map((item, index) => (
            <p key={`${item.ts}-${index}`} style={{ margin: "0 0 0.45rem 0" }}>
              <strong>[{item.ts}]</strong> {item.msg}
            </p>
          ))
        )}
      </div>
    </section>
  );
}

export default AgentPanel;

