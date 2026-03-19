import React, { useState } from "react";

function DemoButton({ label, endpoint, payload, disabled = false }) {
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");

  const gatewayBase =
    process.env.REACT_APP_GATEWAY_URL || "http://localhost:8000";

  const handleClick = async () => {
    setLoading(true);
    setMessage("");
    try {
      const response = await fetch(`${gatewayBase}${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const text = await response.text();
      if (!response.ok) {
        setMessage(`Errore: ${text}`);
        return;
      }
      setMessage("Richiesta avviata con successo.");
    } catch (error) {
      setMessage(`Errore rete: ${String(error)}`);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div style={{ marginTop: "0.75rem" }}>
      <button
        type="button"
        onClick={handleClick}
        disabled={disabled || loading}
        style={{
          width: "100%",
          padding: "0.6rem 0.8rem",
          borderRadius: "8px",
          border: "1px solid #334155",
          backgroundColor: disabled ? "#334155" : "#0f172a",
          color: "#f8fafc",
          cursor: disabled ? "not-allowed" : "pointer",
        }}
      >
        {loading ? "⏳ Avvio..." : label}
      </button>
      {message ? (
        <p style={{ marginTop: "0.5rem", fontSize: "0.85rem", color: "#94a3b8" }}>
          {message}
        </p>
      ) : null}
    </div>
  );
}

export default DemoButton;

