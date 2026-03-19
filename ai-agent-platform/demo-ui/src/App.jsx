import React from "react";

import AgentPanel from "./AgentPanel";
import DemoButton from "./DemoButton";

function App() {
  return (
    <main
      style={{
        minHeight: "100vh",
        backgroundColor: "#020617",
        color: "#f8fafc",
        padding: "1.2rem",
        fontFamily: "Inter, system-ui, sans-serif",
      }}
    >
      <header style={{ marginBottom: "1rem" }}>
        <h1 style={{ margin: 0, fontSize: "1.4rem" }}>
          AI Agent Stack Demo Dashboard
        </h1>
        <p style={{ marginTop: "0.4rem", color: "#94a3b8" }}>
          Monitor stato agenti e log live in tempo reale.
        </p>
      </header>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(3, minmax(260px, 1fr))",
          gap: "1rem",
        }}
      >
        <AgentPanel
          title="Project Setup Agent"
          agentId="agent-project-setup"
          note="Provisioning demo con mock realistico (DEMO_MODE)."
        >
          <DemoButton
            label="▶ Avvia Project Setup"
            endpoint="/setup-project"
            payload={{
              project_name: "payment-service",
              stack_type: "python-fastapi",
              region: "eu-west-1",
            }}
          />
        </AgentPanel>

        <AgentPanel
          title="Time Tracking Agent"
          agentId="agent-time-tracking"
          note="Per tracciare ore usa Discord: /track-hours e /download-from-jira."
        >
          <div
            style={{
              marginTop: "0.75rem",
              padding: "0.7rem",
              borderRadius: "8px",
              border: "1px solid #334155",
              color: "#cbd5e1",
            }}
          >
            Questo agente viene usato dal bot Discord. Nessun trigger diretto da UI.
          </div>
        </AgentPanel>

        <AgentPanel
          title="Code Review Agent"
          agentId="agent-code-review"
          note="Analisi PR in DEMO_MODE con GPT-4o reale."
        >
          <DemoButton
            label="▶ Avvia Code Review"
            endpoint="/code-review"
            payload={{
              pr_number: 42,
              repo: "team/payment-service",
            }}
          />
        </AgentPanel>
      </div>
    </main>
  );
}

export default App;

